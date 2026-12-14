"""Actions for the Uconnect integration."""

from __future__ import annotations

import logging

import voluptuous as vol

from homeassistant.auth.permissions.const import POLICY_CONTROL
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import ATTR_DEVICE_ID
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import (
    ServiceValidationError,
    Unauthorized,
    UnknownUser,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .pyuconnect.command import (
    COMMAND_CABIN_VENTILATION,
    COMMAND_CHARGE,
    COMMAND_CHARGE_V4,
    COMMAND_COMFORT_OFF,
    COMMAND_COMFORT_ON,
    COMMAND_DEEP_REFRESH,
    COMMAND_DEEP_REFRESH_V2,
    COMMAND_DOORS_LOCK,
    COMMAND_DOORS_UNLOCK,
    COMMAND_ENGINE_OFF,
    COMMAND_ENGINE_ON,
    COMMAND_HVAC_OFF,
    COMMAND_HVAC_ON,
    COMMAND_LIFTGATE_LOCK,
    COMMAND_LIFTGATE_UNLOCK,
    COMMAND_LIGHTS,
    COMMAND_LIGHTS_HORN,
    COMMAND_PRECOND_OFF,
    COMMAND_PRECOND_ON,
    COMMAND_REFRESH_LOCATION,
    COMMAND_TRUNK_LOCK,
    COMMAND_TRUNK_UNLOCK,
    Command,
)

from .charge_schedule import WEEKDAYS, format_time, supports_emea_schedules
from .const import DOMAIN, masked_vin
from .coordinator import UconnectDataUpdateCoordinator
from .wake_guard import COMMAND_GROUPS, SECURING_COMMANDS

SERVICE_UPDATE = "update"

SERVICE_ENGINE_ON = "engine_on"
SERVICE_ENGINE_OFF = "engine_off"
SERVICE_COMFORT_ON = "comfort_on"
SERVICE_COMFORT_OFF = "comfort_off"
SERVICE_HVAC_ON = "hvac_on"
SERVICE_HVAC_OFF = "hvac_off"
SERVICE_PRECOND_ON = "precond_on"
SERVICE_PRECOND_OFF = "precond_off"
SERVICE_LIGHTS_HORN = "lights_horn"
SERVICE_LIGHTS = "lights"
SERVICE_DOORS_UNLOCK = "doors_unlock"
SERVICE_DOORS_LOCK = "doors_lock"
SERVICE_TRUNK_UNLOCK = "trunk_unlock"
SERVICE_TRUNK_LOCK = "trunk_lock"
SERVICE_LIFTGATE_UNLOCK = "liftgate_unlock"
SERVICE_LIFTGATE_LOCK = "liftgate_lock"
SERVICE_CABIN_VENTILATION = "cabin_ventilation"
SERVICE_CHARGE = "charge_now"
SERVICE_CHARGE_V4 = "charge_now_v4"
SERVICE_DEEP_REFRESH = "deep_refresh"
SERVICE_DEEP_REFRESH_V2 = "deep_refresh_v2"
SERVICE_REFRESH_LOCATION = "refresh_location"
SERVICE_SET_CHARGE_SCHEDULE = "set_charge_schedule"
SERVICE_SET_CHARGE_SCHEDULE_SLOT = "set_charge_schedule_slot"

SUPPORTED_SERVICES = [
    SERVICE_UPDATE,
    SERVICE_ENGINE_ON,
    SERVICE_ENGINE_OFF,
    SERVICE_COMFORT_ON,
    SERVICE_COMFORT_OFF,
    SERVICE_HVAC_ON,
    SERVICE_HVAC_OFF,
    SERVICE_PRECOND_ON,
    SERVICE_PRECOND_OFF,
    SERVICE_LIGHTS_HORN,
    SERVICE_LIGHTS,
    SERVICE_DOORS_UNLOCK,
    SERVICE_DOORS_LOCK,
    SERVICE_TRUNK_UNLOCK,
    SERVICE_TRUNK_LOCK,
    SERVICE_LIFTGATE_UNLOCK,
    SERVICE_LIFTGATE_LOCK,
    SERVICE_CABIN_VENTILATION,
    SERVICE_CHARGE,
    SERVICE_CHARGE_V4,
    SERVICE_DEEP_REFRESH,
    SERVICE_DEEP_REFRESH_V2,
    SERVICE_REFRESH_LOCATION,
]

SERVICES_COMMANDS: dict[str, Command] = {
    SERVICE_ENGINE_ON: COMMAND_ENGINE_ON,
    SERVICE_ENGINE_OFF: COMMAND_ENGINE_OFF,
    SERVICE_COMFORT_ON: COMMAND_COMFORT_ON,
    SERVICE_COMFORT_OFF: COMMAND_COMFORT_OFF,
    SERVICE_HVAC_ON: COMMAND_HVAC_ON,
    SERVICE_HVAC_OFF: COMMAND_HVAC_OFF,
    SERVICE_PRECOND_ON: COMMAND_PRECOND_ON,
    SERVICE_PRECOND_OFF: COMMAND_PRECOND_OFF,
    SERVICE_LIGHTS_HORN: COMMAND_LIGHTS_HORN,
    SERVICE_LIGHTS: COMMAND_LIGHTS,
    SERVICE_DOORS_UNLOCK: COMMAND_DOORS_UNLOCK,
    SERVICE_DOORS_LOCK: COMMAND_DOORS_LOCK,
    SERVICE_TRUNK_UNLOCK: COMMAND_TRUNK_UNLOCK,
    SERVICE_TRUNK_LOCK: COMMAND_TRUNK_LOCK,
    SERVICE_LIFTGATE_UNLOCK: COMMAND_LIFTGATE_UNLOCK,
    SERVICE_LIFTGATE_LOCK: COMMAND_LIFTGATE_LOCK,
    SERVICE_CABIN_VENTILATION: COMMAND_CABIN_VENTILATION,
    SERVICE_CHARGE: COMMAND_CHARGE,
    SERVICE_CHARGE_V4: COMMAND_CHARGE_V4,
    SERVICE_DEEP_REFRESH: COMMAND_DEEP_REFRESH,
    SERVICE_DEEP_REFRESH_V2: COMMAND_DEEP_REFRESH_V2,
    SERVICE_REFRESH_LOCATION: COMMAND_REFRESH_LOCATION,
}

# Home Assistant 2024.12 has no such state yet: an entry unloading is then
# not told apart, and a securing action waits for it like any other
_UNLOAD_IN_PROGRESS = getattr(ConfigEntryState, "UNLOAD_IN_PROGRESS", None)


_LOGGER = logging.getLogger(__name__)

DEVICE_SCHEMA = vol.Schema({vol.Optional(ATTR_DEVICE_ID): cv.string})

COMMAND_SCHEMA = DEVICE_SCHEMA

# Upstream 1.0.x takes a temperature, which this version cannot send. Taken
# and left out, so an automation made there still starts the climate.
HVAC_ON_SCHEMA = DEVICE_SCHEMA.extend({vol.Optional("temperature"): vol.Coerce(float)})

# Unlocking takes the Uconnect PIN as its code, see the coordinator
UNLOCK_SCHEMA = DEVICE_SCHEMA.extend({vol.Optional("code"): cv.string})
UNLOCK_SERVICES = frozenset(
    {SERVICE_DOORS_UNLOCK, SERVICE_TRUNK_UNLOCK, SERVICE_LIFTGATE_UNLOCK}
)

SET_CHARGE_SCHEDULE_SCHEMA = DEVICE_SCHEMA.extend(
    {vol.Required("schedule"): dict}
)

SET_CHARGE_SCHEDULE_SLOT_SCHEMA = DEVICE_SCHEMA.extend(
    {
        vol.Required("slot"): vol.All(vol.Coerce(int), vol.Range(min=1, max=3)),
        vol.Optional("enabled"): cv.boolean,
        vol.Optional("start_time"): cv.time,
        vol.Optional("end_time"): cv.time,
        vol.Optional("days"): vol.All(cv.ensure_list, [vol.In(WEEKDAYS)]),
        vol.Optional("charge_to_full"): cv.boolean,
        vol.Optional("cabin_priority"): cv.boolean,
    }
)


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register the actions once for the integration.

    They exist whether or not an entry is loaded, so automations that use
    them validate even while the cloud is unreachable at startup. Whether
    the targeted vehicle supports an action is checked when it is called.
    """

    async def async_call_command(call: ServiceCall) -> None:
        coordinator, vin = _resolve_target(
            hass,
            call,
            securing=call.service in SERVICES_COMMANDS
            and SERVICES_COMMANDS[call.service].name in SECURING_COMMANDS,
        )
        await _async_check_user(hass, call, coordinator, vin)

        if call.service == SERVICE_UPDATE:
            await coordinator.async_refresh()
            return

        cmd = SERVICES_COMMANDS[call.service]
        supported = coordinator.client.vehicles[vin].supported_commands
        # A securing command goes out as from its entity, which exists when
        # either direction is listed: the 500e lists ROTRUNKUNLOCK alone
        if cmd.name not in supported and not (
            cmd.name in SECURING_COMMANDS
            and any(
                COMMAND_GROUPS.get(name) == COMMAND_GROUPS[cmd.name]
                for name in supported
            )
        ):
            raise ServiceValidationError(
                f"Action {call.service} is not supported by vehicle {masked_vin(vin)}"
            )
        if "temperature" in call.data:
            _LOGGER.warning(
                "%s cannot set a temperature, it is sent without", call.service
            )
        await coordinator.async_command(vin, cmd, code=call.data.get("code"))

    async def async_set_charge_schedule(call: ServiceCall) -> None:
        coordinator, vin = _resolve_target(hass, call)
        await _async_check_user(hass, call, coordinator, vin)
        await coordinator.async_set_charge_schedule(vin, call.data["schedule"])

    async def async_set_charge_schedule_slot(call: ServiceCall) -> None:
        coordinator, vin = _resolve_target(hass, call)
        await _async_check_user(hass, call, coordinator, vin)
        if not supports_emea_schedules(
            coordinator.client, coordinator.client.vehicles[vin]
        ):
            raise ServiceValidationError(
                f"Vehicle {masked_vin(vin)} does not report charge schedule slots"
            )

        changes = {}
        if "enabled" in call.data:
            changes["enable"] = call.data["enabled"]
        for field in ("start_time", "end_time"):
            if field in call.data:
                changes[field] = format_time(call.data[field])
        if "days" in call.data:
            changes["days"] = list(call.data["days"])
        for field in ("charge_to_full", "cabin_priority"):
            if field in call.data:
                changes[field] = call.data[field]

        if not changes:
            raise ServiceValidationError("Nothing to change in the charge schedule")

        await coordinator.async_set_emea_charge_schedule(
            vin, call.data["slot"] - 1, **changes
        )

    for service in SUPPORTED_SERVICES:
        if service in UNLOCK_SERVICES:
            schema = UNLOCK_SCHEMA
        elif service == SERVICE_HVAC_ON:
            schema = HVAC_ON_SCHEMA
        else:
            schema = COMMAND_SCHEMA
        hass.services.async_register(DOMAIN, service, async_call_command, schema=schema)
    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_CHARGE_SCHEDULE,
        async_set_charge_schedule,
        schema=SET_CHARGE_SCHEDULE_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_CHARGE_SCHEDULE_SLOT,
        async_set_charge_schedule_slot,
        schema=SET_CHARGE_SCHEDULE_SLOT_SCHEMA,
    )


async def _async_check_user(
    hass: HomeAssistant,
    call: ServiceCall,
    coordinator: UconnectDataUpdateCoordinator,
    vin: str,
) -> None:
    """Refuse the users who may not control the entities of the vehicle.

    Home Assistant checks this for the actions of entities, the lock and the
    buttons, not for these: a user who may only read states could otherwise
    wake the car, start the climate or change the charge schedule. Calls
    without a user, like those of automations, and administrators are
    allowed; a script runs with the user who started it. A vehicle without
    entities yet, like one added to the account after the setup, is left to
    administrators.
    """

    if call.context.user_id is None:
        return

    user = await hass.auth.async_get_user(call.context.user_id)
    if user is None:
        raise UnknownUser(context=call.context, permission=POLICY_CONTROL)
    if user.is_admin:
        return

    entity_registry = er.async_get(hass)
    checked = False
    for device in dr.async_entries_for_config_entry(
        dr.async_get(hass), coordinator.config_entry.entry_id
    ):
        if (DOMAIN, vin) not in device.identifiers:
            continue
        for entity in er.async_entries_for_device(
            entity_registry, device.id, include_disabled_entities=True
        ):
            if not user.permissions.check_entity(entity.entity_id, POLICY_CONTROL):
                raise Unauthorized(
                    context=call.context,
                    entity_id=entity.entity_id,
                    permission=POLICY_CONTROL,
                )
            checked = True

    if not checked:
        raise Unauthorized(context=call.context, permission=POLICY_CONTROL)


def _resolve_target(
    hass: HomeAssistant, call: ServiceCall, securing: bool = False
) -> tuple[UconnectDataUpdateCoordinator, str]:
    """Return the coordinator and VIN an action call is meant for.

    Without a device the call is only unambiguous for a single vehicle. The
    vehicles are counted over every one Home Assistant knows, of entries that
    are loaded or not, and also one missing from the last update: otherwise a
    car that is briefly not reported, or an account that failed to load,
    would make the remaining car the target of an unlock meant for another.

    A securing command also goes to an entry being unloaded: the unload
    waits for the actions still running, which can take minutes, and the
    command queues behind them as one sent from its entity does.
    """

    loaded = [
        entry
        for entry in hass.config_entries.async_entries(DOMAIN)
        if entry.state is ConfigEntryState.LOADED
        or (
            securing
            and entry.state is _UNLOAD_IN_PROGRESS
            and getattr(entry, "runtime_data", None) is not None
        )
    ]
    if not loaded:
        raise ServiceValidationError("Uconnect is not loaded")

    device_id = call.data.get(ATTR_DEVICE_ID)
    if device_id is None:
        device_registry = dr.async_get(hass)
        known = {
            ident
            for entry in hass.config_entries.async_entries(DOMAIN)
            for device in dr.async_entries_for_config_entry(
                device_registry, entry.entry_id
            )
            for domain, ident in device.identifiers
            if domain == DOMAIN
        } | {vin for entry in loaded for vin in entry.runtime_data.client.vehicles}

        if not known:
            raise ServiceValidationError("No Uconnect vehicle is available")
        if len(known) > 1:
            raise ServiceValidationError(
                "There is more than one Uconnect vehicle, select one with device_id"
            )

        vin = next(iter(known))
        coordinator = _pick_coordinator(loaded, vin)
        if coordinator is None:
            raise ServiceValidationError(f"Vehicle {masked_vin(vin)} is currently not available")
        return coordinator, vin

    device = dr.async_get(hass).async_get(device_id)
    if device is None:
        raise ServiceValidationError(f"Device {device_id} not found")

    vin = next(
        (ident for domain, ident in device.identifiers if domain == DOMAIN), None
    )
    # Newer Home Assistant versions tie a device to a single entry and
    # deprecate the set, older ones only have the set
    if entry_id := getattr(device, "config_entry_id", None):
        entry_ids = {entry_id}
    else:
        entry_ids = set(device.config_entries)
    entries = [e for e in loaded if e.entry_id in entry_ids]
    if vin is None or not entries:
        raise ServiceValidationError(f"Device {device_id} is not a loaded Uconnect vehicle")

    coordinator = _pick_coordinator(entries, vin)
    if coordinator is None:
        raise ServiceValidationError(f"Vehicle {masked_vin(vin)} is currently not available")

    return coordinator, vin


def _pick_coordinator(
    entries: list, vin: str
) -> UconnectDataUpdateCoordinator | None:
    """Return the coordinator of the entries that has the vehicle.

    Two accounts can share a car. One that can send commands is preferred,
    so that a rejected login or PIN of the other does not keep a lock from
    going out; without one, the first says why nothing is sent.
    """

    candidates: list[UconnectDataUpdateCoordinator] = [
        entry.runtime_data
        for entry in entries
        if vin in entry.runtime_data.client.vehicles
    ]
    return next(
        (
            coordinator
            for coordinator in candidates
            if not coordinator.auth_failed
            and coordinator.client.api.pin
            and not coordinator.client.api.pin_rejected
        ),
        candidates[0] if candidates else None,
    )
