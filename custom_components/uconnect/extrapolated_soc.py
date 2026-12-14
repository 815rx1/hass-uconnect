"""Extrapolated State of Charge sensor for Uconnect integration.

This sensor predicts the battery charge level even when no data is received
from the vehicle, based on charging status and time-to-full estimates.
"""

from __future__ import annotations

import logging
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.event import (
    async_call_later,
    async_track_time_interval,
)
from homeassistant.helpers.restore_state import RestoredExtraData, RestoreEntity

from .pyuconnect.client import Vehicle
from .pyuconnect.command import COMMAND_DEEP_REFRESH

from .const import DOMAIN, masked_vin
from .coordinator import (
    PinRejected,
    UconnectDataUpdateCoordinator,
    UconnectRequestError,
    _refused_before_queued,
)
from .wake_guard import (
    AUTO_REFRESH_FIRST_STEP,
    AUTO_REFRESH_MAX_FAILURES,
    AUTO_REFRESH_MAX_WITHOUT_PROGRESS,
    Blocked,
    Decision,
    WakeRecord,
    async_get_wake_guard,
)
from .entity import UconnectEntity

_LOGGER = logging.getLogger(__name__)

# Constants for SOC estimation
EXTRAPOLATION_UPDATE_INTERVAL = timedelta(
    minutes=1
)  # Update extrapolated value every minute
DEFAULT_CORRECTION_FACTOR = 1.0  # Default correction factor (no correction)
MIN_CORRECTION_FACTOR = 0.5  # Minimum allowed correction factor
MAX_CORRECTION_FACTOR = 1.5  # Maximum allowed correction factor
CORRECTION_EMA_ALPHA = 0.3  # Exponential moving average factor for correction learning
MIN_TIME_FOR_LEARNING_HOURS = 0.05  # Minimum 3 minutes for learning
MIN_SOC_CHANGE_FOR_LEARNING = 0.5  # Minimum 0.5% SOC change for learning
# The same reading uploaded again while charging, when by the charging rate
# this much more was due since it, is held back until it comes once more
REPEAT_DUE_PERCENT = 1.5
CHARGING_RATE_WINDOW = timedelta(minutes=60)  # Sliding window for rate computation

# Constants for idle drain estimation
DEFAULT_IDLE_DRAIN_RATE = 0.006  # Default 0.006%/hour ≈ 1%/week ≈ 4%/month
MIN_IDLE_DRAIN_RATE = 0.0  # Minimum drain rate
MAX_IDLE_DRAIN_RATE = 0.04  # Maximum drain rate (0.04%/hour ≈ 1%/day)
MIN_IDLE_TIME_FOR_LEARNING_HOURS = 1.0  # Minimum 1 hour idle for learning drain rate
# Each drain sample is weighted by the time it spans, a window this long
# counts for half. With whole-percent readings a short window that happens to
# catch a step reads many times the real drain, and even a long one holds a
# single step, so no window replaces the learned rate outright
IDLE_DRAIN_TIME_CONSTANT_HOURS = 72.0

# Constants for deep refresh scheduling. The limits on how often the vehicle
# may be woken are kept per vehicle in wake_guard, this only schedules.
# The vehicle settles on a time-to-full for the connected charger only a
# couple of minutes after being plugged in
CHARGE_START_REFRESH_DELAY = timedelta(minutes=3)
# When the conditions for a refresh do not hold, they are looked at again
# after this long, which costs no request
DEEP_REFRESH_RECHECK = timedelta(minutes=15)
# Charge data the vehicle uploaded longer ago than this is not taken as proof
# that it is still charging
EV_DATA_MAX_AGE = timedelta(hours=12)
# The first refresh of a charge needs charge data this fresh. The vehicle
# uploads when a charge begins, so a charge that really began has it; one
# reported long ago may have ended without the end reaching the cloud, and
# waking the vehicle for it would be for nothing. Later refreshes renew the
# data themselves, as long as they keep coming.
FIRST_REFRESH_MAX_DATA_AGE = timedelta(minutes=60)
# A charge reported as stopped while the cable is still in is refreshed once
# this long after: a public charger can drop a charge for a moment, on 06.11.
# right after the charging level changed, and the vehicle charged on without
# uploading for 45 minutes while it was shown as not charging
AFTER_STOP_REFRESH_DELAY = timedelta(minutes=5)


@dataclass
class SocEstimationState:
    """State for SOC estimation."""

    last_actual_soc: float | None = None
    last_actual_soc_time: datetime | None = None
    last_vehicle_soc: float | None = (
        None  # Raw SOC from vehicle (not adjusted by lock-in)
    )
    last_odometer: float | None = None  # Odometer at the baseline reading
    # When the vehicle last uploaded the baseline reading, by its own clock
    last_vehicle_soc_uploaded: datetime | None = None
    # When a newer upload confirmed the baseline reading during a charge
    soc_confirmed_time: datetime | None = None
    # A late repeat of the baseline reading was not taken yet, see
    # REPEAT_DUE_PERCENT
    soc_repeat_held: bool = False
    is_charging: bool = False
    is_idle: bool = False  # Not charging and ignition off
    charging_rate_pct_per_hour: float = 0.0
    has_measured_rate: bool = False  # Stored rate came from observed SOC changes
    measured_this_session: bool = False  # A rate was measured during this charge
    rate_baseline_stale: bool = False  # Baseline reading predates the charge
    charged_since_reading: bool = False  # A charge ended after the baseline reading
    idle_drain_rate_pct_per_hour: float = DEFAULT_IDLE_DRAIN_RATE
    learned_correction_factor: float = DEFAULT_CORRECTION_FACTOR
    target_soc: float = 100.0

    def to_dict(self) -> dict[str, Any]:
        """Convert state to dictionary for storage."""
        return {
            "last_actual_soc": self.last_actual_soc,
            "last_vehicle_soc": self.last_vehicle_soc,
            "last_odometer": self.last_odometer,
            "last_vehicle_soc_uploaded": (
                self.last_vehicle_soc_uploaded.isoformat()
                if self.last_vehicle_soc_uploaded
                else None
            ),
            "soc_confirmed_time": (
                self.soc_confirmed_time.isoformat()
                if self.soc_confirmed_time
                else None
            ),
            "soc_repeat_held": self.soc_repeat_held,
            "last_actual_soc_time": (
                self.last_actual_soc_time.isoformat()
                if self.last_actual_soc_time
                else None
            ),
            "is_charging": self.is_charging,
            "is_idle": self.is_idle,
            "charging_rate_pct_per_hour": self.charging_rate_pct_per_hour,
            "has_measured_rate": self.has_measured_rate,
            "measured_this_session": self.measured_this_session,
            "rate_baseline_stale": self.rate_baseline_stale,
            "charged_since_reading": self.charged_since_reading,
            "idle_drain_rate_pct_per_hour": self.idle_drain_rate_pct_per_hour,
            "learned_correction_factor": self.learned_correction_factor,
            "target_soc": self.target_soc,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SocEstimationState":
        """Create state from dictionary.

        Validates types to handle corrupted state gracefully.
        """
        if not isinstance(data, dict):
            return cls()

        # Parse last_actual_soc (must be float 0-100 or None)
        last_soc = data.get("last_actual_soc")
        if last_soc is not None and not isinstance(last_soc, (int, float)):
            last_soc = None
        if last_soc is not None:
            last_soc = max(0.0, min(100.0, last_soc))

        # Parse last_vehicle_soc (must be float 0-100 or None)
        last_vehicle_soc = data.get("last_vehicle_soc")
        if last_vehicle_soc is not None and not isinstance(
            last_vehicle_soc, (int, float)
        ):
            last_vehicle_soc = None
        if last_vehicle_soc is not None:
            last_vehicle_soc = max(0.0, min(100.0, last_vehicle_soc))

        # Parse odometer (must be a number or None)
        last_odometer = data.get("last_odometer")
        if not isinstance(last_odometer, (int, float)):
            last_odometer = None

        # Parse timestamp (must be timezone-aware for UTC arithmetic)
        last_time = data.get("last_actual_soc_time")
        last_time_parsed = None
        if isinstance(last_time, str):
            try:
                parsed = datetime.fromisoformat(last_time)
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                last_time_parsed = parsed
            except ValueError:
                pass

        # Handle migration from old "learned_efficiency" to new "learned_correction_factor"
        correction = data.get(
            "learned_correction_factor",
            data.get("learned_efficiency", DEFAULT_CORRECTION_FACTOR),
        )
        if not isinstance(correction, (int, float)):
            correction = DEFAULT_CORRECTION_FACTOR
        correction = max(MIN_CORRECTION_FACTOR, min(MAX_CORRECTION_FACTOR, correction))

        # Parse drain rate with validation
        drain_rate = data.get("idle_drain_rate_pct_per_hour", DEFAULT_IDLE_DRAIN_RATE)
        if not isinstance(drain_rate, (int, float)):
            drain_rate = DEFAULT_IDLE_DRAIN_RATE
        drain_rate = max(MIN_IDLE_DRAIN_RATE, min(MAX_IDLE_DRAIN_RATE, drain_rate))

        # Parse charging rate with validation
        charging_rate = data.get("charging_rate_pct_per_hour", 0.0)
        if not isinstance(charging_rate, (int, float)):
            charging_rate = 0.0
        charging_rate = max(0.0, min(300.0, charging_rate))

        # Parse target SOC with validation (must be between 0 and 100)
        target_soc = data.get("target_soc", 100.0)
        if (
            not isinstance(target_soc, (int, float))
            or target_soc <= 0
            or target_soc > 100
        ):
            target_soc = 100.0

        return cls(
            last_actual_soc=float(last_soc) if last_soc is not None else None,
            last_actual_soc_time=last_time_parsed,
            last_vehicle_soc=(
                float(last_vehicle_soc) if last_vehicle_soc is not None else None
            ),
            last_odometer=(float(last_odometer) if last_odometer is not None else None),
            last_vehicle_soc_uploaded=_parse_aware_datetime(
                data.get("last_vehicle_soc_uploaded")
            ),
            soc_confirmed_time=_parse_aware_datetime(data.get("soc_confirmed_time")),
            soc_repeat_held=data.get("soc_repeat_held") is True,
            is_charging=bool(data.get("is_charging", False)),
            is_idle=bool(data.get("is_idle", False)),
            charging_rate_pct_per_hour=float(charging_rate),
            has_measured_rate=bool(data.get("has_measured_rate", False)),
            measured_this_session=bool(
                data.get("measured_this_session", data.get("has_measured_rate", False))
            ),
            rate_baseline_stale=bool(data.get("rate_baseline_stale", False)),
            charged_since_reading=bool(data.get("charged_since_reading", False)),
            idle_drain_rate_pct_per_hour=float(drain_rate),
            learned_correction_factor=float(correction),
            target_soc=float(target_soc),
        )


def legacy_wake_times(data: Any) -> list[datetime]:
    """Return the wake-ups that versions 0.6.0b3 to b6 kept in the state.

    They are handed to the wake guard once, so its limits know about them.
    """
    if not isinstance(data, dict):
        return []
    times = [
        t
        for t in map(_parse_aware_datetime, data.get("deep_refresh_times") or [])
        if t is not None
    ]
    if not times and (last := _parse_aware_datetime(data.get("last_deep_refresh"))):
        times = [last]
    return sorted(times)


def _parse_aware_datetime(value: Any) -> datetime | None:
    """Parse an ISO timestamp, ignoring anything unusable."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def select_time_to_full(
    charging_level: int | None,
    time_l1: float | None,
    time_l2: float | None,
    time_l3: float | None,
) -> float | None:
    """Select the appropriate time-to-full value based on charging_level.

    The library reports the level as an integer: 1 for a domestic socket, 2
    for AC and 3 for DC. A level names the charger that is connected, so when
    it does and that charger has published nothing usable the answer is
    nothing: substituting another one can be an order of magnitude out, a
    domestic socket reading as DC being the case that prompted this. Only an
    unknown level falls back to the shortest value on offer, that being the
    most likely active charger. The library reports 0 for DEFAULT, which names
    no charger and so takes the fallback like a missing level does.
    """
    times: dict[int, float | None] = {1: time_l1, 2: time_l2, 3: time_l3}

    if charging_level in times:
        selected = times[charging_level]
        return selected if selected is not None and selected > 0 else None

    valid = [t for t in times.values() if t is not None and t > 0]
    return min(valid) if valid else None


def vehicle_time_to_full(vehicle: Vehicle) -> float | None:
    """Return the time-to-full for the charger the vehicle reports."""
    return select_time_to_full(
        getattr(vehicle, "charging_level", None),
        getattr(vehicle, "time_to_fully_charge_l1", None),
        getattr(vehicle, "time_to_fully_charge_l2", None),
        getattr(vehicle, "time_to_fully_charge_l3", None),
    )


def calculate_charging_rate(
    current_soc: float,
    time_to_full_minutes: float | None,
) -> float:
    """Calculate initial charging rate estimate in percentage per hour.

    Used as a fallback when no observed rate from consecutive SOC readings
    is available (e.g., at the start of a charging session).

    Note: This computes the average rate over the remaining charge time
    (current SOC to 100%), which underestimates the instantaneous rate
    during the CC (constant current) phase since the average includes
    the slower CV taper phase.
    """
    # Require at least 1 minute to avoid unrealistic rates from tiny values
    if time_to_full_minutes is None or time_to_full_minutes < 1.0:
        return 0.0

    remaining_soc = 100.0 - current_soc
    if remaining_soc <= 0:
        return 0.0

    time_to_full_hours = time_to_full_minutes / 60.0

    # Simple average rate: remaining SOC divided by time to reach 100%
    # The vehicle's time-to-full already accounts for taper behavior
    rate = remaining_soc / time_to_full_hours

    # Cap at 300%/hour (realistic max for fastest DC charging)
    return min(rate, 300.0)


class UconnectExtrapolatedSocSensor(RestoreEntity, SensorEntity, UconnectEntity):
    """Sensor that extrapolates battery SOC between updates."""

    # The learning state is only an attribute so it survives restarts through
    # the restore cache. It changes every minute while charging, and keeping
    # it out of the recorder saves a row of JSON each time.
    _unrecorded_attributes = frozenset({"estimation_state"})

    def __init__(
        self,
        coordinator: UconnectDataUpdateCoordinator,
        vehicle: Vehicle,
    ) -> None:
        """Initialize the sensor."""
        # Explicitly initialize UconnectEntity to ensure coordinator subscription
        UconnectEntity.__init__(self, coordinator, vehicle)

        self._attr_unique_id = f"{DOMAIN}_{vehicle.vin}_extrapolated_soc"
        self._attr_name = (
            f"{vehicle.make} {vehicle.nickname or vehicle.model} Extrapolated Battery"
        )
        self._attr_native_unit_of_measurement = PERCENTAGE
        self._attr_device_class = SensorDeviceClass.BATTERY
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_icon = "mdi:battery-sync"

        self._state = SocEstimationState()
        self._unsub_timer: Callable[[], None] | None = None
        self._unsub_deep_refresh: Callable[[], None] | None = None
        self._unsub_after_stop: Callable[[], None] | None = None
        # The charge session the refresh after a stop went out for: a wallbox
        # that follows solar surplus stops and starts all day in one session
        self._after_stop_session: datetime | None = None

    async def async_added_to_hass(self) -> None:
        """Restore state when added to hass."""
        await super().async_added_to_hass()

        # Registered here rather than at construction, so a disabled entity
        # that never joins Home Assistant is not handed work by the button or
        # the options listener
        self.coordinator.extrapolated_soc_sensors[self._vin] = self

        # Restore previous state. The extra data is stored whether or not the
        # sensor is available, the attribute only while it is; the attribute
        # is still read for states written by upstream and earlier versions
        last_state = await self.async_get_last_state()
        stored = None
        if (extra := await self.async_get_last_extra_data()) is not None:
            stored = extra.as_dict().get("estimation_state")
        if not stored and last_state is not None:
            stored = last_state.attributes.get("estimation_state")
        if stored:
            try:
                self._state = SocEstimationState.from_dict(stored)
                _LOGGER.debug(
                    "Restored SOC estimation state for %s: %s",
                    masked_vin(self.vehicle.vin),
                    self._state,
                )
            except (KeyError, TypeError, ValueError) as err:
                _LOGGER.warning("Failed to restore SOC estimation state: %s", err)
        if last_state is not None:
            if last_state.attributes.get("estimation_state"):
                async_get_wake_guard(self.hass).import_legacy(
                    self._vin,
                    legacy_wake_times(last_state.attributes["estimation_state"]),
                    self._state.is_charging,
                )

        # Initialize with current vehicle state
        self._update_from_vehicle()

        # The charging state carries over a restart, so no transition is seen.
        # The session is picked up from the wake guard, which also keeps the
        # schedule: the refresh below only fires when the guard says it is due.
        guard = async_get_wake_guard(self.hass)
        if self._state.is_charging:
            guard.charging_started(self._vin)
            self._schedule_deep_refresh(CHARGE_START_REFRESH_DELAY)
        elif getattr(self.vehicle, "charging", None) is False:
            guard.charging_stopped(self._vin)

        # Set up periodic timer for extrapolation updates
        self._unsub_timer = async_track_time_interval(
            self.hass,
            self._async_update_extrapolation,
            EXTRAPOLATION_UPDATE_INTERVAL,
        )

    async def async_will_remove_from_hass(self) -> None:
        """Clean up timers when entity is removed."""
        if self._unsub_timer:
            self._unsub_timer()
            self._unsub_timer = None
        self._cancel_deep_refresh()
        self._cancel_refresh_after_stop()
        # Disabling the entity leaves the config entry loaded, so drop the
        # registration too or the coordinator keeps handing work to an entity
        # that is no longer part of Home Assistant
        self.coordinator.extrapolated_soc_sensors.pop(self._vin, None)
        await super().async_will_remove_from_hass()

    @callback
    def reset_learning(self) -> None:
        """Reset the learned values, including the carried charging rate.

        The rate is kept across sessions so the next one can extrapolate from
        the first minute, which is exactly wrong after a charger swap, and
        this button is what a user reaches for then. Clearing it sends the
        next session back to the vehicle's own time-to-full.
        """
        self._state.learned_correction_factor = DEFAULT_CORRECTION_FACTOR
        self._state.idle_drain_rate_pct_per_hour = DEFAULT_IDLE_DRAIN_RATE
        self._state.charging_rate_pct_per_hour = 0.0
        self._state.has_measured_rate = False
        self._state.measured_this_session = False
        self.async_write_ha_state()

    @callback
    def _async_update_extrapolation(self, _now: datetime) -> None:
        """Periodically update the extrapolated value."""
        # Update if charging or idle (both need extrapolation)
        if (self._state.is_charging and self._state.charging_rate_pct_per_hour > 0) or (
            self._state.is_idle and self._state.idle_drain_rate_pct_per_hour > 0
        ):
            self.async_write_ha_state()

    async def _async_do_deep_refresh(self, record: WakeRecord | None) -> None:
        """Ask the vehicle to push fresh data.

        The wake guard has recorded the refresh already and the record is
        written to disk before the command goes out, so a crash right after
        cannot make the next start forget it.
        """
        guard = async_get_wake_guard(self.hass)
        await guard.async_flush()
        _LOGGER.info("Triggering deep refresh for %s", masked_vin(self._vin))
        try:
            await self.coordinator.async_command(
                self._vin,
                COMMAND_DEEP_REFRESH,
                automatic=True,
                blocker=lambda: self._refresh_blocker(record),
            )
        except ServiceValidationError as err:
            # Refused before anything reached the vehicle, so it does not
            # count. A rejected PIN ends the refreshes of this charge until it
            # is changed, which lets them start over.
            if record is not None:
                guard.forget(self._vin, record)
            if isinstance(err, PinRejected):
                guard.stop_session(self._vin)
            _LOGGER.warning("Deep refresh for %s not sent: %s", masked_vin(self._vin), err)
        except Exception as err:
            # Refused outright by the cloud, like a 500e that is not plugged
            # in, or stopped at the PIN authentication: nothing reached the
            # vehicle, so it holds back no manual refresh and uses up no daily
            # budget. It still counts as a failure, so a charge does not keep
            # trying forever
            if record is not None and _refused_before_queued(err.__cause__ or err):
                guard.forget(self._vin, record)
            failures = guard.auto_refresh_failed(self._vin)
            _LOGGER.warning(
                "Deep refresh failed for %s (%d/%d): %s",
                masked_vin(self._vin),
                failures,
                AUTO_REFRESH_MAX_FAILURES,
                err,
            )
            # A refusal is still an answer, and a command the vehicle
            # answered has already been followed by a read. Only one left
            # unanswered needs another: the status poll gives up after a
            # minute, which the vehicle can outlast, so a slow but successful
            # refresh would be wasted
            if not isinstance(err, HomeAssistantError) or isinstance(
                err, UconnectRequestError
            ):
                await self.coordinator.async_request_refresh()
        else:
            # Confirmed by the vehicle, like a command sent by hand
            if record is not None:
                guard.command_confirmed(record)
            vehicle = self.vehicle
            guard.auto_refresh_done(
                self._vin,
                getattr(vehicle, "state_of_charge", None),
                getattr(vehicle, "timestamp_ev_info", None),
            )
        self.async_write_ha_state()

    def _can_deep_refresh(self) -> bool:
        """Check whether an automatic deep refresh can reach the vehicle.

        The command is authenticated with the PIN, which is optional, and is
        not offered by every vehicle. Every other caller checks this, so
        without it a charge on an unsupported account queues a command that
        can only fail.
        """

        if not self.coordinator.client.api.pin:
            return False

        vehicle = self.coordinator.client.get_vehicles().get(self._vin)
        if vehicle is None:
            return False

        return COMMAND_DEEP_REFRESH.name in vehicle.supported_commands

    def _refresh_blocker(self, record: WakeRecord | None = None) -> str | None:
        """Return why the vehicle must not be woken now, None if it may.

        Judged on what the cloud reports right now, never on the state this
        sensor carried over: a charge that ended while Home Assistant was down,
        or a poll that failed, must not lead to a wake-up. record is the
        refresh being checked, when it has been recorded already.
        """
        coordinator = self.coordinator
        if coordinator.auth_failed:
            return "the login was rejected"
        # Cached data covers a failed poll or two, but whether the vehicle
        # still charges is only known from a poll that worked
        if not coordinator.last_update_success or coordinator.consecutive_failures:
            return "the last update failed"

        vehicle = coordinator.client.get_vehicles().get(self._vin)
        if vehicle is None:
            return "the vehicle is not in the account"
        if getattr(vehicle, "ev_info_fresh", False) is not True:
            return "the last update brought no charge data"
        if getattr(vehicle, "charging", None) is not True:
            return "the vehicle is not reported as charging"
        if getattr(vehicle, "plugged_in", None) is False:
            return "the vehicle is reported as unplugged"

        soc = getattr(vehicle, "state_of_charge", None)
        if soc is None:
            return "the state of charge is unknown"
        if soc >= 100:
            return "the battery is full"

        uploaded = getattr(vehicle, "timestamp_ev_info", None)
        if uploaded is None:
            return "the vehicle reports no time for its charge data"
        now = datetime.now(timezone.utc)
        age = now - uploaded
        if age > EV_DATA_MAX_AGE:
            return "the last charge data from the vehicle is too old"

        # Refreshes renew the data only while they keep coming. After a gap,
        # Home Assistant or the cloud having been down, the next one is a
        # first refresh again. Checked again once the client is free, the
        # refresh in question is recorded already and is not one before it
        guard = async_get_wake_guard(self.hass)
        session = guard.session(self._vin)
        earlier = [w for w in guard.wakes(self._vin) if w.automatic and w is not record]
        last = earlier[-1].at if earlier else None
        refreshes = session.auto_refreshes - (1 if record is not None else 0)
        interval = timedelta(minutes=coordinator.charging_refresh_interval)
        following = (
            refreshes > 0
            and session.started is not None
            and last is not None
            and last >= session.started
            and now - last
            <= max(interval, FIRST_REFRESH_MAX_DATA_AGE) + FIRST_REFRESH_MAX_DATA_AGE
        )
        if age > FIRST_REFRESH_MAX_DATA_AGE and not following:
            return "the charge was reported too long ago to be sure it still goes on"

        return None

    @callback
    def _cancel_deep_refresh(self) -> None:
        """Cancel a pending deep refresh."""
        if self._unsub_deep_refresh:
            self._unsub_deep_refresh()
            self._unsub_deep_refresh = None

    @callback
    def _schedule_deep_refresh(self, delay: timedelta) -> None:
        """Look at a deep refresh after the given delay.

        Firing does not mean waking the vehicle: the conditions are checked
        against the current data first, then the wake guard decides, and it
        says how long to wait when it is not yet time. A look that finds the
        refresh impossible for now, say with the vehicle briefly missing from
        the account, looks again later rather than giving up on the charge.
        """

        @callback
        def _fire(_now: datetime) -> None:
            self._unsub_deep_refresh = None
            if not self._state.is_charging:
                return

            if not self._can_deep_refresh():
                _LOGGER.debug(
                    "No deep refresh for %s now: no PIN, or not offered", masked_vin(self._vin)
                )
                self._schedule_deep_refresh(DEEP_REFRESH_RECHECK)
                return

            if (blocker := self._refresh_blocker()) is not None:
                _LOGGER.debug("No deep refresh for %s now: %s", masked_vin(self._vin), blocker)
                self._schedule_deep_refresh(DEEP_REFRESH_RECHECK)
                return

            interval = self.coordinator.charging_refresh_interval
            decision = async_get_wake_guard(self.hass).begin_auto_refresh(
                self._vin,
                COMMAND_DEEP_REFRESH.name,
                timedelta(minutes=interval) if interval else None,
            )

            if decision.decision is Decision.WAIT:
                _LOGGER.debug(
                    "Deep refresh for %s in %s: %s",
                    masked_vin(self._vin),
                    decision.wait,
                    decision.reason,
                )
                self._schedule_deep_refresh(decision.wait)
                return

            if decision.decision is Decision.SESSION_DONE:
                _LOGGER.info(
                    "No more deep refreshes for %s this charge: %s",
                    masked_vin(self._vin),
                    decision.reason,
                )
                self.async_write_ha_state()
                return

            # Looked at again after the shortest step, the guard says how much
            # longer to wait. Without an interval the refresh at the start of
            # the charge was the only one.
            if interval:
                self._schedule_deep_refresh(AUTO_REFRESH_FIRST_STEP)
            # Tied to the config entry so an unload cancels a refresh in flight
            self.coordinator.config_entry.async_create_background_task(
                self.hass,
                self._async_do_deep_refresh(decision.record),
                f"uconnect deep refresh {masked_vin(self._vin)}",
            )

        self._cancel_deep_refresh()
        self._unsub_deep_refresh = async_call_later(self.hass, delay, _fire)

    @callback
    def _cancel_refresh_after_stop(self) -> None:
        if self._unsub_after_stop:
            self._unsub_after_stop()
            self._unsub_after_stop = None

    @callback
    def _schedule_refresh_after_stop(self, stopped_upload: datetime | None) -> None:
        """Refresh once after a charge stopped with the cable still in.

        Only once per stop and never retried: whether the vehicle charges on
        is what the refresh shows, and if it does the refreshes of the charge
        take over again.
        """

        @callback
        def _fire(_now: datetime) -> None:
            self._unsub_after_stop = None
            self.coordinator.config_entry.async_create_background_task(
                self.hass,
                self._async_refresh_after_stop(stopped_upload),
                f"uconnect refresh after stop {masked_vin(self._vin)}",
            )

        self._cancel_refresh_after_stop()
        self._unsub_after_stop = async_call_later(
            self.hass, AFTER_STOP_REFRESH_DELAY, _fire
        )

    def _after_stop_blocker(self, stopped_upload: datetime | None) -> str | None:
        """Why the refresh after a stop must not go out now, None if it may."""

        coordinator = self.coordinator
        if coordinator.auth_failed:
            return "the login was rejected"
        if not coordinator.last_update_success or coordinator.consecutive_failures:
            return "the last update failed"
        if not coordinator.charging_refresh_interval:
            return "automatic refreshes are set to the start of a charge only"
        if not self._can_deep_refresh():
            return "no PIN, or the vehicle does not offer it"
        vehicle = coordinator.client.get_vehicles().get(self._vin)
        if vehicle is None:
            return "the vehicle is not in the account"
        # Charge data carried over from an earlier poll may show a stop that
        # is long over, or a cable long pulled
        if getattr(vehicle, "ev_info_fresh", False) is not True:
            return "the last update brought no charge data"
        if getattr(vehicle, "charging", None) is not False:
            return "the vehicle is not reported as stopped"
        if getattr(vehicle, "plugged_in", None) is not True:
            return "the cable is no longer reported in"
        soc = getattr(vehicle, "state_of_charge", None)
        if soc is None or soc >= 100:
            return "the state of charge is full or unknown"
        uploaded = getattr(vehicle, "timestamp_ev_info", None)
        if uploaded is None or (
            stopped_upload is not None and uploaded > stopped_upload
        ):
            return "the vehicle uploaded again since"
        return None

    async def _async_refresh_after_stop(
        self, stopped_upload: datetime | None, retry: bool = False
    ) -> None:
        self._unsub_after_stop = None
        if (reason := self._after_stop_blocker(stopped_upload)) is not None:
            _LOGGER.info("No refresh of %s after the charge stopped: %s", masked_vin(self._vin), reason)
            return
        guard = async_get_wake_guard(self.hass)
        session = guard.session(self._vin).started
        if session is not None and session == self._after_stop_session:
            _LOGGER.info(
                "No refresh of %s after the charge stopped: done once for this charge",
                masked_vin(self._vin),
            )
            return
        try:
            guard.check_automatic_command(self._vin, COMMAND_DEEP_REFRESH.name)
        except Blocked as err:
            # Held back by a refresh moments ago, often the one that showed the
            # stop: looked at once more when it may go out, all checks again
            if err.wait is not None and not retry:
                _LOGGER.debug(
                    "Refresh of %s after the charge stopped in %s: %s",
                    masked_vin(self._vin),
                    err.wait,
                    err,
                )

                @callback
                def _retry(_now: datetime) -> None:
                    self._unsub_after_stop = None
                    self.coordinator.config_entry.async_create_background_task(
                        self.hass,
                        self._async_refresh_after_stop(stopped_upload, retry=True),
                        f"uconnect refresh after stop {masked_vin(self._vin)}",
                    )

                self._unsub_after_stop = async_call_later(self.hass, err.wait, _retry)
                return
            _LOGGER.info("No refresh of %s after the charge stopped: %s", masked_vin(self._vin), err)
            return
        self._after_stop_session = session
        record = guard.record_command(self._vin, COMMAND_DEEP_REFRESH.name)
        await guard.async_flush()
        _LOGGER.info(
            "Refreshing %s once, the charge stopped with the cable still in", masked_vin(self._vin)
        )
        try:
            await self.coordinator.async_command(
                self._vin,
                COMMAND_DEEP_REFRESH,
                automatic=True,
                blocker=lambda: self._after_stop_blocker(stopped_upload),
            )
        except ServiceValidationError as err:
            guard.forget(self._vin, record)
            _LOGGER.info("Refresh of %s after the charge stopped not sent: %s", masked_vin(self._vin), err)
        except Exception as err:
            if _refused_before_queued(err.__cause__ or err):
                guard.forget(self._vin, record)
            _LOGGER.info("Refresh of %s after the charge stopped failed: %s", masked_vin(self._vin), err)
        else:
            guard.command_confirmed(record)

    @callback
    def resume_deep_refresh(self, pin_changed: bool = False) -> None:
        """Pick the deep refresh up again after the options changed.

        The next look is scheduled anew, the guard decides from the new
        interval whether and when it may wake the vehicle: a refresh pending
        under a shorter interval no longer comes early, and with the interval
        set to 0 none follows the one at the start of the charge. A new PIN,
        which is what failing refreshes usually failed over, lets them try
        again.
        """

        if pin_changed:
            async_get_wake_guard(self.hass).reset_failures(self._vin)

        if self._state.is_charging:
            self._schedule_deep_refresh(CHARGE_START_REFRESH_DELAY)

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self._update_from_vehicle()
        self.async_write_ha_state()

    def _update_from_vehicle(self) -> None:
        """Update estimation state from vehicle data."""
        current_soc = getattr(self.vehicle, "state_of_charge", None)
        # A status without the charging flag says nothing about it, and
        # reading that as "not charging" would end and restart the session
        # each time the flag goes missing
        reported_charging = getattr(self.vehicle, "charging", None)
        is_charging = (
            self._state.is_charging
            if reported_charging is None
            else bool(reported_charging)
        )
        ignition_on = getattr(self.vehicle, "ignition_on", False) or False
        time_to_full = vehicle_time_to_full(self.vehicle)

        now = datetime.now(timezone.utc)

        # Track if we're skipping due to stale charging data
        skip_stale_charging_data = False
        soc_changed = False
        new_charge = False
        uploaded = getattr(self.vehicle, "timestamp_ev_info", None)

        if current_soc is not None:
            # Only update baseline if SOC actually changed
            # This preserves extrapolation continuity across HA restarts
            soc_changed = (
                self._state.last_vehicle_soc is None
                or current_soc != self._state.last_vehicle_soc
            )

            is_idle = not is_charging and not ignition_on

            # Physical constraint: SOC cannot drop while already charging
            # Requires the stored state (was already charging) so that
            # idle→charging transitions with lower SOC from idle drain are
            # accepted, and the reported state (still charging) so that a drop
            # after the charger was unplugged is not rejected forever
            # A vehicle driven since the baseline reading is on a charge of
            # its own: the one that reading was taken in ended unseen, while
            # Home Assistant or the cloud was down, and the odometer does not
            # move during a charge. That holds whether it was plugged in again
            # below the old reading or above it, and the reading is taken as
            # the baseline of the new charge either way
            odometer = getattr(self.vehicle, "odometer", None)
            if (
                self._state.is_charging  # Was already charging
                and is_charging  # And still is
                and odometer is not None
                and self._state.last_odometer is not None
                and odometer != self._state.last_odometer
            ):
                _LOGGER.debug(
                    "New charge for %s at %.1f%%, driven since the last one",
                    masked_vin(self.vehicle.vin),
                    current_soc,
                )
                self._state.is_charging = False
                self._state.measured_this_session = False
                soc_changed = True
                new_charge = True
            elif (
                soc_changed
                and self._state.is_charging  # Was already charging
                and is_charging  # And still is
                and self._state.last_actual_soc is not None
                and current_soc < self._state.last_actual_soc
            ):
                _LOGGER.debug(
                    "Rejecting SOC drop during charging for %s: "
                    "reported %.1f%% but last known was %.1f%%",
                    masked_vin(self.vehicle.vin),
                    current_soc,
                    self._state.last_actual_soc,
                )
                soc_changed = False
                skip_stale_charging_data = True

            # A parked vehicle cannot gain charge, so a reading above the last
            # one it reported is stale. A lower reading is new data even when
            # it sits above the extrapolation: rejecting it there would keep
            # an overestimated drain from ever being corrected or unlearned.
            # Any state transition (idle to driving or back) means fresh data,
            # and so does a higher reading after a charge that ended without
            # one, the gain it brought having to arrive somehow. A last report
            # of 0 does not hold the next one back either: a vehicle that is
            # really empty is not parked somewhere it could report more, and
            # the cloud's placeholder 0 would otherwise stick for good. Nor
            # does one the vehicle uploaded after the last reading: that is
            # no stale one, whatever happened in between went unseen
            if soc_changed and self._state.is_idle and is_idle:
                if (
                    not self._state.last_vehicle_soc
                    or current_soc <= self._state.last_vehicle_soc
                    or self._state.charged_since_reading
                    or (
                        uploaded is not None
                        and self._state.last_vehicle_soc_uploaded is not None
                        and uploaded > self._state.last_vehicle_soc_uploaded
                    )
                ):
                    _LOGGER.debug(
                        "Accepting idle SOC update for %s: %.1f%% (last reported %s%%)",
                        masked_vin(self.vehicle.vin),
                        current_soc,
                        self._state.last_vehicle_soc,
                    )
                else:
                    _LOGGER.debug(
                        "Skipping idle SOC update for %s: "
                        "%.1f%% above last reported %.1f%% (stale data)",
                        masked_vin(self.vehicle.vin),
                        current_soc,
                        self._state.last_vehicle_soc,
                    )
                    soc_changed = False

        # Save previous state for learning and rate calculation
        was_charging = self._state.is_charging
        was_idle = self._state.is_idle
        prev_soc = self._state.last_actual_soc
        prev_soc_time = self._state.last_actual_soc_time

        # Update charging and idle state (unless we detected stale charging data)
        # Skip when current_soc is None to preserve restored state after reboot
        if current_soc is not None and not skip_stale_charging_data:
            self._state.is_charging = is_charging
            self._state.is_idle = not is_charging and not ignition_on

        # Learn from readings the vehicle actually published, which a deep
        # refresh makes sure of. A reading either guard rejected is stale by
        # definition, and it is also never consumed: the baseline does not
        # move, so the same one would be relearned on every poll until the
        # extrapolation happens to catch up with it, driving an average that
        # is meant to be slow straight to whatever that single sample says
        if (
            current_soc is not None
            and self._state.last_actual_soc is not None
            and soc_changed
        ):
            if current_soc != self._state.last_actual_soc:
                # Learn correction factor from actual vs predicted changes
                self._learn_correction_factor(current_soc, now, was_charging)
                # Learn drain rate from actual vs predicted changes when idle
                self._learn_drain_rate(current_soc, now, was_idle)

        # Only update baseline if soc_changed (respects skip logic above)
        if current_soc is not None and soc_changed:
            self._state.last_actual_soc = current_soc
            self._state.last_actual_soc_time = now
            self._state.last_vehicle_soc = current_soc
            self._state.last_odometer = getattr(self.vehicle, "odometer", None)
            self._state.last_vehicle_soc_uploaded = uploaded
            self._state.soc_confirmed_time = None
            self._state.soc_repeat_held = False
            self._state.charged_since_reading = False
        elif was_charging and not self._state.is_charging:
            self._state.charged_since_reading = True
        elif (
            current_soc is not None
            and current_soc == self._state.last_vehicle_soc
            and uploaded is not None
        ):
            # Uploaded again with the same value: during a charge the vehicle
            # was still below the next percent then, which the extrapolation
            # must not run past. Only the display starts from there, the rate
            # and the correction are measured from the reading that changed
            if (
                was_charging
                and self._state.is_charging
                and self._state.last_vehicle_soc_uploaded is not None
                and uploaded > self._state.last_vehicle_soc_uploaded
            ):
                # Right after a deep refresh the vehicle now and then uploads
                # its last values again first and the new ones seconds later.
                # A repeat coming later than the next percent was due is taken
                # only once it comes again: a charge that really stalled.
                expected = (
                    self._state.charging_rate_pct_per_hour
                    * (
                        1.0
                        if self._state.has_measured_rate
                        else self._state.learned_correction_factor
                    )
                    # Counted from the charge start at the earliest: parked
                    # before it, nothing was due
                    * (
                        uploaded
                        - max(
                            self._state.last_vehicle_soc_uploaded,
                            self._state.last_actual_soc_time or uploaded,
                        )
                    ).total_seconds()
                    / 3600.0
                )
                if expected < REPEAT_DUE_PERCENT or self._state.soc_repeat_held:
                    self._state.soc_confirmed_time = now
                    self._state.soc_repeat_held = False
                else:
                    self._state.soc_repeat_held = True
                    _LOGGER.debug(
                        "Same state of charge uploaded again for %s after %.1f%% "
                        "were due, waiting for the next upload",
                        masked_vin(self.vehicle.vin),
                        expected,
                    )
            if (
                self._state.last_vehicle_soc_uploaded is None
                or uploaded > self._state.last_vehicle_soc_uploaded
            ):
                self._state.last_vehicle_soc_uploaded = uploaded

        # When transitioning from idle to non-idle (car powers on) without
        # fresh SOC data, lock in the accumulated idle drain so native_value
        # doesn't jump back up to the pre-drain baseline
        if was_idle and not self._state.is_idle and not soc_changed:
            elapsed_hours = self._get_elapsed_hours(now)
            if (
                elapsed_hours is not None
                and elapsed_hours > 0
                and self._state.last_actual_soc is not None
            ):
                drain = self._state.idle_drain_rate_pct_per_hour * elapsed_hours
                if drain > 0:
                    old_soc = self._state.last_actual_soc
                    self._state.last_actual_soc = max(
                        0.0, self._state.last_actual_soc - drain
                    )
                    self._state.last_actual_soc_time = now
                    _LOGGER.debug(
                        "Locked in idle drain for %s: adjusted SOC %.1f%% -> %.1f%% "
                        "(%.3f%% over %.1fh)",
                        masked_vin(self.vehicle.vin),
                        old_soc,
                        self._state.last_actual_soc,
                        drain,
                        elapsed_hours,
                    )

        # Restart the measurement window when charging starts, so the first
        # observed rate is not diluted by the time that passed before the car
        # was plugged in. Driving to charging leaves the baseline stamped at
        # the last reading of the drive, which can be well over an hour old
        if (
            self._state.is_charging
            and not was_charging
            and self._state.last_actual_soc is not None
        ):
            # Only the time moves, so the state of charge paired with it can
            # be older than the timestamp now says. Coming from a drive, the
            # gain since that reading would all be credited to the short
            # window after the restamp. Coming from idle, the drain lock-in
            # above made the baseline an estimate, and any error in the drain
            # would be read as charging. Either way, wait for a reading taken
            # while charging before measuring
            self._state.rate_baseline_stale = not soc_changed
            self._state.last_actual_soc_time = now
            self._state.soc_confirmed_time = None
            self._state.soc_repeat_held = False
            # The odometer is uploaded apart from the charge data and can
            # arrive only with the charge, so a reading kept from the drive
            # would make the charge look like a new one at its next reading
            if (odometer := getattr(self.vehicle, "odometer", None)) is not None:
                self._state.last_odometer = odometer

        # Calculate charging rate if charging with valid data
        # Don't recalculate if we detected stale charging data
        # Skip when current_soc is None to preserve restored rate after reboot
        if current_soc is not None and not skip_stale_charging_data:
            if is_charging:
                # Prefer observed rate from consecutive SOC readings.
                # Require MIN_SOC_CHANGE_FOR_LEARNING so that only a real gain
                # is timed.
                if (
                    was_charging
                    and soc_changed
                    and not self._state.rate_baseline_stale
                    and prev_soc is not None
                    and prev_soc_time is not None
                    and current_soc - prev_soc >= MIN_SOC_CHANGE_FOR_LEARNING
                ):
                    elapsed = (now - prev_soc_time).total_seconds() / 3600.0
                    if elapsed >= MIN_TIME_FOR_LEARNING_HOURS:
                        self._state.charging_rate_pct_per_hour = min(
                            (current_soc - prev_soc) / elapsed, 300.0
                        )
                        self._state.has_measured_rate = True
                        self._state.measured_this_session = True
                elif not self._state.measured_this_session and time_to_full is not None:
                    # Track the time-to-full estimate until an observed rate is
                    # available. This also overrides any stale rate carried
                    # over from a previous session. The value the vehicle
                    # reports at plug-in is often a placeholder, so keep taking
                    # the latest one rather than locking in the first.
                    # Only accept a positive rate so that a zero return
                    # (e.g. time_to_full < 1 min) does not discard a usable
                    # stale fallback.
                    rate = calculate_charging_rate(current_soc, time_to_full)
                    if rate > 0:
                        self._state.charging_rate_pct_per_hour = rate
                        self._state.has_measured_rate = False

                # This reading was taken while charging, so it can be timed and
                # the next one measures a rate from it
                if soc_changed:
                    self._state.rate_baseline_stale = False
            else:
                # Reset the flag so the next charging session can pick up a
                # fresh time-to-full estimate. The rate itself is preserved
                # as a fallback for the next session, and stays marked with
                # where it came from so a carried over measurement is not
                # mistaken for an estimate and corrected
                self._state.measured_this_session = False

        # Default target SOC to 100% (no target SOC limit for this vehicle type)
        self._state.target_soc = 100.0

        # Deep refresh a few minutes after charging starts, once the vehicle
        # has settled on a time-to-full for the connected charger. Refreshing
        # at the very moment the charging flag appears returns the estimate
        # the vehicle held before the charger was negotiated
        # The wake guard decides whether this is a new charging session or the
        # same one resuming after a short break
        if self.hass is not None:
            guard = async_get_wake_guard(self.hass)
            if self._state.is_charging and not was_charging:
                self._cancel_refresh_after_stop()
                guard.charging_started(self._vin, resume=not new_charge)
                self._schedule_deep_refresh(CHARGE_START_REFRESH_DELAY)
            elif was_charging and not self._state.is_charging:
                guard.charging_stopped(self._vin)
                self._cancel_deep_refresh()
                if getattr(self.vehicle, "plugged_in", None) is True:
                    self._schedule_refresh_after_stop(
                        getattr(self.vehicle, "timestamp_ev_info", None)
                    )

    def _learn_correction_factor(
        self,
        current_soc: float,
        now: datetime,
        was_charging: bool,
    ) -> None:
        """Learn a correction factor by comparing actual vs predicted SOC changes.

        This helps account for discrepancies between the vehicle's time-to-full
        estimate and actual charging behavior. It only applies while the rate
        comes from that estimate, learning it from a measured rate would drive
        it towards 1.0 and leave nothing to correct the next estimate with.

        A baseline restamped at charging start is skipped while the charge
        goes on, for the same reason the rate measurement skips it: the change
        since the stored reading did not all happen inside the window the
        timestamp describes, and over the few minutes to the first deep
        refresh that error swamps the gain. The reading that ends the session
        is still used, its window spans the whole charge, and without deep
        refresh it is the only one the session ever gets.
        """
        if (
            self._state.last_actual_soc is None
            or not was_charging
            or (self._state.rate_baseline_stale and self._state.is_charging)
            or self._state.has_measured_rate
            or self._state.charging_rate_pct_per_hour <= 0
        ):
            return

        elapsed_hours = self._get_elapsed_hours(now)

        # Guard against clock drift (NTP adjustments, etc.)
        if elapsed_hours is None or elapsed_hours < MIN_TIME_FOR_LEARNING_HOURS:
            return

        actual_change = current_soc - self._state.last_actual_soc

        # Only learn from meaningful positive changes (charging)
        if actual_change < MIN_SOC_CHANGE_FOR_LEARNING:
            return

        # A charge that reached its target may have done so any time before
        # this reading, so the window says nothing about how fast it went
        if current_soc >= self._state.target_soc:
            return

        # Calculate what we expected based on the rate
        expected_change = self._state.charging_rate_pct_per_hour * elapsed_hours

        # Guard against division by zero and very small expected changes
        if expected_change < MIN_SOC_CHANGE_FOR_LEARNING or expected_change == 0:
            return

        # Calculate observed correction factor
        observed_correction = actual_change / expected_change

        # Clamp to reasonable bounds
        observed_correction = max(
            MIN_CORRECTION_FACTOR,
            min(MAX_CORRECTION_FACTOR, observed_correction),
        )

        # Update learned correction factor with exponential moving average
        self._state.learned_correction_factor = (
            CORRECTION_EMA_ALPHA * observed_correction
            + (1 - CORRECTION_EMA_ALPHA) * self._state.learned_correction_factor
        )

        _LOGGER.debug(
            "Updated correction factor to %.2f for %s (actual: %.1f%%, expected: %.1f%%)",
            self._state.learned_correction_factor,
            masked_vin(self.vehicle.vin),
            actual_change,
            expected_change,
        )

    def _learn_drain_rate(
        self,
        current_soc: float,
        now: datetime,
        was_idle: bool,
    ) -> None:
        """Learn idle drain rate by comparing actual vs predicted SOC changes.

        This helps estimate battery drain when the vehicle is idle (not charging,
        ignition off). The vehicle has to be idle at both ends of the window,
        since one that has since been driven spent the drop on moving, not on
        sitting still, and a single drive reads as hundreds of times the drain
        a parked car has. A window a charge ended in is skipped too, the gain
        hides the drain.
        """
        if (
            self._state.last_actual_soc is None
            or not was_idle
            or not self._state.is_idle
            or self._state.charged_since_reading
        ):
            return

        # Idle at both ends still leaves room for a drive in between when the
        # vehicle went quiet for a while, and the odometer is the only thing
        # that can tell. A vehicle that does not report one keeps the weaker
        # test rather than never learning a drain rate at all
        odometer = getattr(self.vehicle, "odometer", None)
        if (
            odometer is not None
            and self._state.last_odometer is not None
            and odometer != self._state.last_odometer
        ):
            return

        elapsed_hours = self._get_elapsed_hours(now)

        # Need sufficient idle time to learn drain rate accurately
        if elapsed_hours is None or elapsed_hours < MIN_IDLE_TIME_FOR_LEARNING_HOURS:
            return

        actual_change = self._state.last_actual_soc - current_soc  # Drain is positive

        # Only learn from meaningful drain (ignore small fluctuations or gains)
        if actual_change < MIN_SOC_CHANGE_FOR_LEARNING:
            return

        # Calculate observed drain rate
        observed_drain_rate = actual_change / elapsed_hours

        # Clamp to reasonable bounds
        observed_drain_rate = max(
            MIN_IDLE_DRAIN_RATE,
            min(MAX_IDLE_DRAIN_RATE, observed_drain_rate),
        )

        # Move towards the observed rate according to the time it covers
        weight = elapsed_hours / (elapsed_hours + IDLE_DRAIN_TIME_CONSTANT_HOURS)
        self._state.idle_drain_rate_pct_per_hour += weight * (
            observed_drain_rate - self._state.idle_drain_rate_pct_per_hour
        )

        _LOGGER.debug(
            "Updated idle drain rate to %.3f%%/h for %s (actual drain: %.1f%% over %.1fh)",
            self._state.idle_drain_rate_pct_per_hour,
            masked_vin(self.vehicle.vin),
            actual_change,
            elapsed_hours,
        )

    @property
    def available(self) -> bool:
        """Return if entity is available."""
        # Available if we have received at least one SOC reading, and the
        # vehicle is still in the account: one that was removed would keep
        # being extrapolated from its last state forever. A cloud outage does
        # not count, bridging those is what the extrapolation is for
        return (
            self._state.last_actual_soc is not None
            and self._vin in self.coordinator.client.get_vehicles()
        )

    def _get_elapsed_hours(self, now: datetime) -> float | None:
        """Get hours elapsed since last actual SOC update.

        Returns None if no previous update time is available.
        """
        if self._state.last_actual_soc_time is None:
            return None
        return (now - self._state.last_actual_soc_time).total_seconds() / 3600.0

    def _get_current_vehicle_soc(self) -> float | None:
        """Get current SOC from vehicle, with fallback to stored state."""
        current_soc = getattr(self.vehicle, "state_of_charge", None)
        if current_soc is not None:
            return current_soc
        return self._state.last_actual_soc

    @property
    def native_value(self) -> float | None:
        """Return the extrapolated SOC value."""
        # Always try to get fresh vehicle SOC first
        current_vehicle_soc = self._get_current_vehicle_soc()

        if current_vehicle_soc is None:
            return None

        now = datetime.now(timezone.utc)
        elapsed_hours = self._get_elapsed_hours(now)

        # Guard against missing timestamp or negative elapsed time (clock drift)
        if elapsed_hours is None or elapsed_hours < 0:
            return current_vehicle_soc

        base_soc = self._state.last_actual_soc
        if base_soc is None:
            return current_vehicle_soc

        # Handle idle drain extrapolation (no staleness limit - continue until deep refresh)
        if self._state.is_idle and self._state.idle_drain_rate_pct_per_hour > 0:
            extrapolated = base_soc - (
                self._state.idle_drain_rate_pct_per_hour * elapsed_hours
            )
            # Clamp to valid range (don't go below 0)
            extrapolated = max(0.0, extrapolated)
            return round(extrapolated, 1)

        # If not charging (and not idle), return last accepted SOC
        if not self._state.is_charging or self._state.charging_rate_pct_per_hour <= 0:
            return round(base_soc, 1)

        # If already at or above target, no need to extrapolate charging
        if base_soc >= self._state.target_soc:
            return round(base_soc, 1)

        # Calculate extrapolated SOC for charging. The correction factor
        # accounts for the vehicle's time-to-full being optimistic or
        # pessimistic, so it has nothing to correct on a measured rate
        rate = self._state.charging_rate_pct_per_hour
        correction = (
            1.0
            if self._state.has_measured_rate
            else self._state.learned_correction_factor
        )

        extrapolated = base_soc + (rate * correction * elapsed_hours)

        # A later upload of the same reading puts the vehicle back there.
        # Once the refreshes gave up because none brought a new percent, the
        # charge has stalled and it stays there until the vehicle uploads more
        confirmed = self._state.soc_confirmed_time
        if confirmed is not None and self._state.last_vehicle_soc is not None:
            since = max((now - confirmed).total_seconds() / 3600.0, 0.0)
            if (
                self.hass is not None
                and async_get_wake_guard(self.hass).session(self._vin).without_progress
                >= AUTO_REFRESH_MAX_WITHOUT_PROGRESS
            ):
                since = 0.0
            extrapolated = min(
                extrapolated,
                self._state.last_vehicle_soc + rate * correction * since,
            )

        # Clamp to target SOC and valid range
        extrapolated = min(extrapolated, self._state.target_soc)
        extrapolated = max(0.0, min(100.0, extrapolated))

        return round(extrapolated, 1)

    @property
    def extra_restore_state_data(self) -> RestoredExtraData:
        """Return the state to restore, kept also while unavailable."""
        return RestoredExtraData({"estimation_state": self._state.to_dict()})

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return extra state attributes."""
        attrs: dict[str, Any] = {
            "last_actual_soc": self._state.last_actual_soc,
            "last_update": (
                self._state.last_actual_soc_time.isoformat()
                if self._state.last_actual_soc_time
                else None
            ),
            "is_charging": self._state.is_charging,
            "is_idle": self._state.is_idle,
            "charging_rate_pct_per_hour": round(
                self._state.charging_rate_pct_per_hour, 2
            ),
            "idle_drain_rate_pct_per_hour": round(
                self._state.idle_drain_rate_pct_per_hour, 3
            ),
            "correction_factor": round(self._state.learned_correction_factor, 2),
            "target_soc": self._state.target_soc,
        }
        if self.hass is not None:
            guard = async_get_wake_guard(self.hass)
            last = guard.last_auto_refresh(self._vin)
            session = guard.session(self._vin)
            attrs |= {
                "last_deep_refresh": last.isoformat() if last else None,
                "deep_refreshes_this_session": session.auto_refreshes,
                "deep_refreshes_last_24h": guard.auto_refreshes_last_day(self._vin),
                "deep_refreshes_without_progress": session.without_progress,
            }
        # Include estimation state for restore
        attrs["estimation_state"] = self._state.to_dict()
        return attrs


class UconnectChargingRateSensor(SensorEntity, UconnectEntity):
    """Sensor showing current charging rate in %/hour."""

    def __init__(
        self,
        coordinator: UconnectDataUpdateCoordinator,
        vehicle: Vehicle,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, vehicle)

        self._attr_unique_id = f"{DOMAIN}_{vehicle.vin}_charging_rate"
        self._attr_name = (
            f"{vehicle.make} {vehicle.nickname or vehicle.model} Charging Rate"
        )
        self._attr_native_unit_of_measurement = "%/h"
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_icon = "mdi:battery-charging-high"

        self._soc_history: deque[tuple[datetime, float]] = deque()
        self._observed_rate: float | None = None
        self._observed_rate_time: datetime | None = None

    @callback
    def _handle_coordinator_update(self) -> None:
        """Track SOC changes to compute observed charging rate."""
        is_charging = getattr(self.vehicle, "charging", False) or False
        current_soc = getattr(self.vehicle, "state_of_charge", None)

        if not is_charging or current_soc is None:
            self._soc_history.clear()
            self._observed_rate = None
            self._observed_rate_time = None
            self.async_write_ha_state()
            return

        now = datetime.now(timezone.utc)
        self._soc_history.append((now, current_soc))

        # Trim entries outside the sliding window
        cutoff = now - CHARGING_RATE_WINDOW
        while self._soc_history and self._soc_history[0][0] < cutoff:
            self._soc_history.popleft()

        # Compute rate across the window span
        if len(self._soc_history) >= 2:
            oldest_time, oldest_soc = self._soc_history[0]
            elapsed_hours = (now - oldest_time).total_seconds() / 3600.0
            delta = current_soc - oldest_soc
            # A flat window means the API has not given us a new reading yet,
            # not that charging has stopped. Publishing the 0%/h it computes
            # would also suppress the time-to-full fallback below
            if elapsed_hours >= MIN_TIME_FOR_LEARNING_HOURS and delta > 0:
                self._observed_rate = min(delta / elapsed_hours, 300.0)
                self._observed_rate_time = now

        self.async_write_ha_state()

    @property
    def _measurement_is_current(self) -> bool:
        """Whether the observed rate still describes the window it was taken over.

        Past that it says nothing about the charge now, and a session held at
        its target would keep reporting the speed it last reached.
        """

        if self._observed_rate is None or self._observed_rate_time is None:
            return False

        age = datetime.now(timezone.utc) - self._observed_rate_time
        return age <= CHARGING_RATE_WINDOW

    @property
    def native_value(self) -> float | None:
        """Return the charging rate."""
        is_charging = getattr(self.vehicle, "charging", False)
        if not is_charging:
            return 0.0

        # Prefer observed rate from actual SOC changes
        if self._measurement_is_current:
            return round(self._observed_rate, 1)

        # Fall back to time-to-full estimate for initial reading, and again
        # once the last measurement has aged out
        current_soc = getattr(self.vehicle, "state_of_charge", None)
        time_to_full = vehicle_time_to_full(self.vehicle)

        if current_soc is not None and time_to_full is not None:
            return round(calculate_charging_rate(current_soc, time_to_full), 1)

        # Nothing current on offer. An aged measurement still beats going
        # unknown, which is what the vehicle leaves us with when it publishes
        # neither a new state of charge nor a time-to-full
        if self._observed_rate is not None:
            return round(self._observed_rate, 1)

        return None

    @property
    def available(self) -> bool:
        """Return if entity is available."""
        return (
            super().available
            and getattr(self.vehicle, "state_of_charge", None) is not None
        )
