"""Tests for setup, polling, options and the entities built on top."""

from __future__ import annotations

from datetime import timedelta

import pytest
import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    async_capture_events,
    async_fire_time_changed,
)

from custom_components.uconnect.const import CONF_ADD_COMMAND_ENTITIES, DOMAIN
from custom_components.uconnect.pyuconnect.api import AuthenticationError

from .conftest import VIN

PREFIX = "sensor.fiat_500e"


def entity_id(hass, platform: str, key: str) -> str | None:
    return er.async_get(hass).async_get_entity_id(platform, DOMAIN, f"{DOMAIN}_{VIN}_{key}")


async def test_setup_creates_entities(hass, setup_integration):
    assert setup_integration.state is ConfigEntryState.LOADED

    odometer = hass.states.get(entity_id(hass, "sensor", "odometer"))
    assert odometer.state == "12345"
    assert odometer.attributes["unit_of_measurement"] == "km"

    # New 500e values parsed from the v3 status
    assert hass.states.get(entity_id(hass, "sensor", "trip_a_distance")).state == "1013"
    assert hass.states.get(entity_id(hass, "sensor", "trip_b_distance")).state == "14"
    assert hass.states.get(entity_id(hass, "sensor", "battery_soh")).state == "97"
    ev_ts = er.async_get(hass).async_get(entity_id(hass, "sensor", "timestamp_ev_info"))
    assert ev_ts.entity_category == "diagnostic"

    # Command entities and the EMEA schedules
    assert entity_id(hass, "lock", "lock_doors") or entity_id(hass, "lock", "doors")
    schedule = hass.states.get(entity_id(hass, "select", "charge_schedule_1"))
    assert schedule.state == "on"
    assert schedule.attributes["days"] == [
        "monday",
        "tuesday",
        "wednesday",
        "thursday",
        "friday",
    ]
    start = hass.states.get(entity_id(hass, "time", "charge_schedule_1_start_time"))
    assert start.state == "01:00:00"

    # Charging level select maps the integer preference back to a name
    select = hass.states.get(
        entity_id(hass, "select", "charging_level_preference")
    )
    assert select.state == "LEVEL_THREE"


async def test_unload_and_reload(hass, setup_integration, mock_client):
    assert await hass.config_entries.async_reload(setup_integration.entry_id)
    await hass.async_block_till_done()
    assert setup_integration.state is ConfigEntryState.LOADED

    assert await hass.config_entries.async_unload(setup_integration.entry_id)
    await hass.async_block_till_done()
    assert setup_integration.state is ConfigEntryState.NOT_LOADED

    # Actions stay registered so automations keep validating, and explain
    # themselves when nothing is loaded
    assert hass.services.has_service(DOMAIN, "update")
    with pytest.raises(ServiceValidationError, match="not loaded"):
        await hass.services.async_call(DOMAIN, "update", {}, blocking=True)


async def test_setup_retries_when_cloud_down(hass, config_entry, mock_client):
    mock_client.vehicles.clear()
    mock_client.refresh.side_effect = Exception("Read timed out")
    config_entry.add_to_hass(hass)

    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.SETUP_RETRY


async def test_setup_starts_reauth_on_rejected_login(hass, config_entry, mock_client):
    mock_client.refresh.side_effect = AuthenticationError("account login failed: x")
    config_entry.add_to_hass(hass)

    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress()
    assert any(f["context"]["source"] == "reauth" for f in flows)


async def test_entities_turn_unavailable_after_repeated_failures(
    hass, setup_integration, mock_client
):
    coordinator = setup_integration.runtime_data
    odometer_id = entity_id(hass, "sensor", "odometer")
    mock_client.refresh.side_effect = Exception("Read timed out")
    calls_before = mock_client.get_vehicle_health_report.call_count

    # Polls are triggered directly: the scheduled ones carry a random offset
    # of up to a second, which makes stepping the clock racy
    for _ in range(2):
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        # Two failures keep the cached values
        assert hass.states.get(odometer_id).state == "12345"

    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(odometer_id).state == STATE_UNAVAILABLE

    # No extra data is requested while the cloud is down
    assert mock_client.get_vehicle_health_report.call_count == calls_before

    # Recovers on the next good poll
    mock_client.refresh.side_effect = None
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(odometer_id).state == "12345"
    assert coordinator.consecutive_failures == 0


async def test_scheduled_polling_runs(hass, config_entry, mock_client, vehicle):
    # Not charging, so no deep refresh adds its own poll
    vehicle.charging = False
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    calls = mock_client.refresh.call_count
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=6))
    await hass.async_block_till_done()
    assert mock_client.refresh.call_count == calls + 1
    mock_client.command_verify.assert_not_called()


async def test_vehicle_dropping_out_makes_entities_unavailable(
    hass, setup_integration, mock_client, vehicle
):
    coordinator = setup_integration.runtime_data
    odometer_id = entity_id(hass, "sensor", "odometer")
    mock_client.vehicles.clear()

    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(odometer_id).state == STATE_UNAVAILABLE

    mock_client.vehicles[VIN] = vehicle
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(odometer_id).state == "12345"


async def test_disabling_command_entities_removes_them(hass, setup_integration):
    registry = er.async_get(hass)
    switch_id = entity_id(hass, "select", "charge_schedule_1")
    assert switch_id is not None

    hass.config_entries.async_update_entry(
        setup_integration,
        options={**setup_integration.options, CONF_ADD_COMMAND_ENTITIES: False},
    )
    await hass.async_block_till_done()

    assert setup_integration.state is ConfigEntryState.LOADED
    assert registry.async_get(switch_id) is None
    assert hass.states.get(switch_id) is None
    # The battery learning reset is not a command and stays
    assert entity_id(hass, "button", "reset_battery_learning") is not None
    # Sensors are untouched
    assert hass.states.get(entity_id(hass, "sensor", "odometer")).state == "12345"

    hass.config_entries.async_update_entry(
        setup_integration,
        options={**setup_integration.options, CONF_ADD_COMMAND_ENTITIES: True},
    )
    await hass.async_block_till_done()
    assert hass.states.get(entity_id(hass, "select", "charge_schedule_1")).state == "on"


async def test_interval_change_applies_without_reload(hass, setup_integration, mock_client):
    coordinator = setup_integration.runtime_data
    hass.config_entries.async_update_entry(
        setup_integration, options={**setup_integration.options, "scan_interval": 15}
    )
    await hass.async_block_till_done()

    # Same coordinator, new interval
    assert setup_integration.runtime_data is coordinator
    assert coordinator.update_interval == timedelta(minutes=15)


async def test_schedule_select_writes_full_list(
    hass, setup_integration, mock_client, cloud_status
):
    # Days set in the app, without enabling the slot
    cloud_status["evInfo"]["schedules"][1]["scheduledDays"]["saturday"] = True
    select_id = entity_id(hass, "select", "charge_schedule_2")
    await hass.services.async_call(
        "select", "select_option", {"entity_id": select_id, "option": "on"}, blocking=True
    )

    vin, schedules, verify = mock_client.send_charge_schedules_emea.call_args.args
    assert vin == VIN and verify is True
    assert [s["enableScheduleType"] for s in schedules] == [True, True, False]
    # The first slot went back unchanged
    assert schedules[0]["startTime"] == "01:00"
    assert schedules[0]["scheduledDays"]["monday"] is True
    # An unused slot gets the charge type, the vehicle ignores NONE
    assert schedules[1]["scheduleType"] == "CHARGE"
    assert schedules[2]["scheduleType"] == "NONE"


async def test_schedule_time_entity(hass, setup_integration, mock_client):
    time_id = entity_id(hass, "time", "charge_schedule_1_end_time")
    await hass.services.async_call(
        "time", "set_value", {"entity_id": time_id, "time": "06:30:00"}, blocking=True
    )

    schedules = mock_client.send_charge_schedules_emea.call_args.args[1]
    assert schedules[0]["endTime"] == "06:30"
    assert schedules[0]["startTime"] == "01:00"


async def test_schedule_slot_service(hass, setup_integration, mock_client):
    device_id = next(iter(er.async_get(hass).entities.values())).device_id
    await hass.services.async_call(
        DOMAIN,
        "set_charge_schedule_slot",
        {
            "device_id": device_id,
            "slot": 3,
            "enabled": True,
            "start_time": "22:15",
            "end_time": "04:00:00",
            "days": ["saturday", "sunday"],
            "charge_to_full": True,
        },
        blocking=True,
    )

    slot = mock_client.send_charge_schedules_emea.call_args.args[1][2]
    assert slot["enableScheduleType"] and slot["chargeToFull"]
    assert (slot["startTime"], slot["endTime"]) == ("22:15", "04:00")
    days = slot["scheduledDays"]
    assert days["saturday"] and days["sunday"] and not days["monday"]


async def test_schedule_slot_service_rejects_bad_input(hass, setup_integration):
    device_id = next(iter(er.async_get(hass).entities.values())).device_id
    for data in (
        {"slot": 1, "days": ["someday"]},
        {"slot": 7, "enabled": True},
        {"slot": 1, "start_time": "25:99"},
    ):
        with pytest.raises(vol.Invalid):
            await hass.services.async_call(
                DOMAIN,
                "set_charge_schedule_slot",
                {"device_id": device_id, **data},
                blocking=True,
            )
    with pytest.raises(ServiceValidationError, match="Nothing to change"):
        await hass.services.async_call(
            DOMAIN,
            "set_charge_schedule_slot",
            {"device_id": device_id, "slot": 1},
            blocking=True,
        )


async def test_failed_command_raises_readable_error(hass, setup_integration, mock_client):
    mock_client.command_verify.side_effect = Exception("HTTP 500")
    lock_id = next(
        e.entity_id
        for e in er.async_get(hass).entities.values()
        if e.domain == "lock" and e.platform == DOMAIN
    )
    with pytest.raises(HomeAssistantError, match="HTTP 500"):
        await hass.services.async_call(
            "lock", "lock", {"entity_id": lock_id}, blocking=True
        )


async def test_refused_command_is_reported(hass, setup_integration, mock_client):
    mock_client.command_verify.return_value = False
    button_id = next(
        e.entity_id
        for e in er.async_get(hass).entities.values()
        if e.domain == "button" and e.unique_id.endswith("button_lights_horn")
    )
    with pytest.raises(HomeAssistantError, match="not confirmed"):
        await hass.services.async_call(
            "button", "press", {"entity_id": button_id}, blocking=True
        )


async def test_reset_battery_learning(hass, setup_integration):
    button_id = entity_id(hass, "button", "reset_battery_learning")
    await hass.services.async_call(
        "button", "press", {"entity_id": button_id}, blocking=True
    )


async def test_reset_battery_learning_without_sensor(hass, setup_integration):
    registry = er.async_get(hass)
    soc_id = next(
        e.entity_id
        for e in registry.entities.values()
        if e.unique_id.endswith("_extrapolated_soc") or "extrapolated" in e.unique_id
    )
    registry.async_update_entity(soc_id, disabled_by=er.RegistryEntryDisabler.USER)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_reload(setup_integration.entry_id)
    await hass.async_block_till_done()

    button_id = entity_id(hass, "button", "reset_battery_learning")
    with pytest.raises(HomeAssistantError, match="disabled"):
        await hass.services.async_call(
            "button", "press", {"entity_id": button_id}, blocking=True
        )


async def test_actions_exist_while_setup_retries(hass, config_entry, mock_client):
    mock_client.vehicles.clear()
    mock_client.refresh.side_effect = Exception("Read timed out")
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    for service in ("update", "doors_lock", "set_charge_schedule_slot"):
        assert hass.services.has_service(DOMAIN, service)


async def test_update_action_without_device(hass, setup_integration, mock_client):
    calls = mock_client.refresh.call_count
    await hass.services.async_call(DOMAIN, "update", {}, blocking=True)
    assert mock_client.refresh.call_count == calls + 1


async def test_unsupported_command_is_rejected(hass, setup_integration, mock_client):
    with pytest.raises(ServiceValidationError, match="not supported"):
        await hass.services.async_call(DOMAIN, "engine_on", {}, blocking=True)
    mock_client.command_verify.assert_not_called()


async def test_supported_command_action(hass, setup_integration, mock_client):
    await hass.services.async_call(DOMAIN, "doors_lock", {}, blocking=True)
    assert mock_client.command_verify.call_args.args[1].name == "RDL"


async def test_unknown_device_is_rejected(hass, setup_integration):
    with pytest.raises(ServiceValidationError, match="not found"):
        await hass.services.async_call(
            DOMAIN, "update", {"device_id": "nope"}, blocking=True
        )


async def test_stale_vehicle_device_can_be_removed(hass, setup_integration, mock_client):
    from homeassistant.helpers import device_registry as dr
    from custom_components.uconnect import async_remove_config_entry_device

    device = dr.async_entries_for_config_entry(dr.async_get(hass), setup_integration.entry_id)[0]
    assert device is not None
    assert not await async_remove_config_entry_device(hass, setup_integration, device)

    mock_client.vehicles.clear()
    assert await async_remove_config_entry_device(hass, setup_integration, device)


async def test_image_follows_url_and_sniffs_type(hass, setup_integration, mock_client, vehicle):
    from custom_components.uconnect.image import _sniff_content_type

    assert _sniff_content_type(b"\x89PNG\r\n") == "image/png"
    assert _sniff_content_type(b"\xff\xd8\xff") == "image/jpeg"
    assert _sniff_content_type(b"RIFF\x00\x00\x00\x00WEBPVP8") == "image/webp"

    image_id = entity_id(hass, "image", "image")
    if image_id is None:
        vehicle.image_url = "https://example.invalid/a.png"
        assert await hass.config_entries.async_reload(setup_integration.entry_id)
        await hass.async_block_till_done()
        image_id = entity_id(hass, "image", "image")
    assert image_id is not None
    before = hass.states.get(image_id).state

    vehicle.image_url = "https://example.invalid/b.png"
    await setup_integration.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(image_id).state != before


async def test_registered_entities_survive_missing_values(
    hass, config_entry, mock_client, vehicle
):
    from custom_components.uconnect.pyuconnect.client import Location

    vehicle.location = Location(longitude=11.5, latitude=48.1)
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    setup_integration = config_entry
    registry = er.async_get(hass)
    keys = {
        ("sensor", "trip_a_distance"),
        ("sensor", "extrapolated_soc"),
        ("select", "charging_level_preference"),
        ("select", "charge_schedule_2"),
        ("time", "charge_schedule_2_start_time"),
        ("device_tracker", "location"),
    }
    ids = {k: entity_id(hass, *k) for k in keys}
    assert all(ids.values()), ids

    # The next start sees a vehicle whose status came back without values
    vehicle.trip_a_distance = None
    vehicle.state_of_charge = None
    vehicle.charging_level_preference = None
    vehicle.charge_schedules = []
    vehicle.location = None
    assert await hass.config_entries.async_reload(setup_integration.entry_id)
    await hass.async_block_till_done()

    for key, eid in ids.items():
        assert registry.async_get(eid) is not None, key
        # Provided by the integration again, not a placeholder Home Assistant
        # keeps for an entity nobody created
        state = hass.states.get(eid)
        assert state is not None and not state.attributes.get("restored"), key


async def test_unreported_entities_are_not_created(hass, config_entry, mock_client, vehicle):
    vehicle.trip_a_distance = None
    vehicle.charge_schedules = []
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert entity_id(hass, "sensor", "trip_a_distance") is None
    assert entity_id(hass, "switch", "charge_schedule_1") is None


async def test_placeholder_is_told_once_per_upload(hass, setup_integration, mock_client):
    events = async_capture_events(hass, "uconnect_placeholder_discarded")
    coordinator = setup_integration.runtime_data
    uploaded = dt_util.utcnow()
    mock_client.placeholders[VIN] = {"uploaded": uploaded, "range": 171}

    await coordinator.async_refresh()
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert len(events) == 1
    assert events[0].data == {
        "vin": VIN,
        "uploaded": uploaded.isoformat(),
        "range": 171,
    }

    mock_client.placeholders[VIN] = {
        "uploaded": uploaded + timedelta(hours=1),
        "range": 55,
    }
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert len(events) == 2


async def test_placeholder_is_not_told_again_after_a_reload(
    hass, setup_integration, mock_client
):
    events = async_capture_events(hass, "uconnect_placeholder_discarded")
    mock_client.placeholders[VIN] = {"uploaded": dt_util.utcnow(), "range": 171}
    await setup_integration.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert len(events) == 1

    # Reloading the entry, e.g. for changed options, is no new upload
    assert await hass.config_entries.async_reload(setup_integration.entry_id)
    await hass.async_block_till_done()
    await setup_integration.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert len(events) == 1


def test_unload_waits_as_long_as_a_command_can_run():
    """Given up earlier, a reload would save the states from before an unlock
    over what it left, e.g. locked over doors that may be open."""
    from custom_components.uconnect import ACTIONS_UNLOAD_TIMEOUT
    from custom_components.uconnect.pyuconnect.api import DEFAULT_TIMEOUT
    from custom_components.uconnect.pyuconnect.client import COMMAND_STATUS_TIMEOUT

    # PIN authentication, the command and the last two status requests
    requests = 4 * sum(DEFAULT_TIMEOUT)
    longest = COMMAND_STATUS_TIMEOUT.total_seconds() + 5 + requests
    assert ACTIONS_UNLOAD_TIMEOUT >= longest


async def _flush_stores(hass) -> None:
    """Let delayed store writes run."""
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=1))
    await hass.async_block_till_done()


def _rejection_fingerprint(entry, password="secret") -> str:
    from custom_components.uconnect.pyuconnect.api import pin_rejection_fingerprint

    return pin_rejection_fingerprint(entry.entry_id, f"user@example.com\n{password}")


async def test_rejected_login_is_kept_over_a_restart(
    hass, hass_storage, config_entry, mock_client
):
    """Every failed login brings the account lock closer: a password the
    backend rejected is not sent again after a restart or reload."""
    from custom_components.uconnect.coordinator import (
        CREDENTIALS_REJECTION_STORAGE_KEY,
    )

    mock_client.refresh.side_effect = AuthenticationError("account login failed: x")
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.SETUP_ERROR
    await _flush_stores(hass)
    assert hass_storage[CREDENTIALS_REJECTION_STORAGE_KEY]["data"] == {
        config_entry.entry_id: {"credentials": _rejection_fingerprint(config_entry)}
    }

    # Set up again with the same password: no login, reauth asked for again
    mock_client.refresh.reset_mock()
    await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()

    mock_client.refresh.assert_not_called()
    assert config_entry.state is ConfigEntryState.SETUP_ERROR
    assert "rejected before" in str(config_entry.reason)


async def test_stored_rejection_blocks_login_after_restart(
    hass, hass_storage, config_entry, mock_client
):
    from custom_components.uconnect.coordinator import (
        CREDENTIALS_REJECTION_STORAGE_KEY,
    )

    hass_storage[CREDENTIALS_REJECTION_STORAGE_KEY] = {
        "version": 1,
        "minor_version": 1,
        "key": CREDENTIALS_REJECTION_STORAGE_KEY,
        "data": {
            config_entry.entry_id: {"credentials": _rejection_fingerprint(config_entry)}
        },
    }
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    mock_client.refresh.assert_not_called()
    assert config_entry.state is ConfigEntryState.SETUP_ERROR


async def test_new_password_is_tried_and_clears_the_rejection(
    hass, hass_storage, config_entry, mock_client
):
    from custom_components.uconnect.coordinator import (
        CREDENTIALS_REJECTION_STORAGE_KEY,
    )

    # Rejected was an older password, the one set now differs
    hass_storage[CREDENTIALS_REJECTION_STORAGE_KEY] = {
        "version": 1,
        "minor_version": 1,
        "key": CREDENTIALS_REJECTION_STORAGE_KEY,
        "data": {
            config_entry.entry_id: {
                "credentials": _rejection_fingerprint(config_entry, "old")
            }
        },
    }
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.LOADED
    assert mock_client.refresh.called
    await _flush_stores(hass)
    assert hass_storage[CREDENTIALS_REJECTION_STORAGE_KEY]["data"] == {}


async def test_login_rejected_while_running_is_stored(
    hass, hass_storage, setup_integration, mock_client
):
    from custom_components.uconnect.coordinator import (
        CREDENTIALS_REJECTION_STORAGE_KEY,
    )

    coordinator = setup_integration.runtime_data
    mock_client.refresh.side_effect = AuthenticationError("account login failed: x")
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.auth_failed
    await _flush_stores(hass)
    assert hass_storage[CREDENTIALS_REJECTION_STORAGE_KEY]["data"] == {
        setup_integration.entry_id: {
            "credentials": _rejection_fingerprint(setup_integration)
        }
    }


async def test_rejection_is_stored_for_the_credentials_in_use(
    hass, hass_storage, setup_integration, mock_client
):
    """A reauth puts the new password into the entry while the old
    coordinator still runs: a rejection it meets then is the old one's."""
    from custom_components.uconnect.coordinator import (
        CREDENTIALS_REJECTION_STORAGE_KEY,
    )

    coordinator = setup_integration.runtime_data
    hass.config_entries.async_update_entry(
        setup_integration, data={**setup_integration.data, "password": "new"}
    )
    mock_client.refresh.side_effect = AuthenticationError("account login failed: x")
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    await _flush_stores(hass)
    assert hass_storage[CREDENTIALS_REJECTION_STORAGE_KEY]["data"] == {
        setup_integration.entry_id: {
            "credentials": _rejection_fingerprint(setup_integration, "secret")
        }
    }


async def test_only_the_first_rejection_is_stored(
    hass, hass_storage, setup_integration, mock_client
):
    from custom_components.uconnect.coordinator import (
        CREDENTIALS_REJECTION_STORAGE_KEY,
    )

    coordinator = setup_integration.runtime_data
    coordinator._note_credentials_rejected()
    await _flush_stores(hass)
    hass_storage.pop(CREDENTIALS_REJECTION_STORAGE_KEY)
    coordinator._note_credentials_rejected()
    await _flush_stores(hass)

    assert CREDENTIALS_REJECTION_STORAGE_KEY not in hass_storage


async def test_no_poll_after_a_command_met_the_rejection(
    hass, setup_integration, mock_client
):
    coordinator = setup_integration.runtime_data
    coordinator._note_credentials_rejected()
    mock_client.refresh.reset_mock()

    await coordinator.async_refresh()
    await hass.async_block_till_done()

    mock_client.refresh.assert_not_called()


async def test_poll_does_not_clear_a_rejection_met_meanwhile(
    hass, hass_storage, setup_integration, mock_client
):
    from custom_components.uconnect.coordinator import (
        CREDENTIALS_REJECTION_STORAGE_KEY,
    )

    coordinator = setup_integration.runtime_data
    # A command met the rejection and stored it while the poll ran
    coordinator._note_credentials_rejected()
    coordinator.auth_failed = False

    def refresh_while_a_command_is_rejected():
        coordinator.auth_failed = True

    mock_client.refresh.side_effect = refresh_while_a_command_is_rejected
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.auth_failed
    await _flush_stores(hass)
    assert hass_storage[CREDENTIALS_REJECTION_STORAGE_KEY]["data"] == {
        setup_integration.entry_id: {
            "credentials": _rejection_fingerprint(setup_integration)
        }
    }


async def test_rejection_met_by_a_call_that_swallows_it_is_stored(
    hass, hass_storage, setup_integration, mock_client
):
    """E.g. the health report, whose errors are only logged: the client's
    own refusal to log in again is what counts."""
    from custom_components.uconnect.coordinator import (
        CREDENTIALS_REJECTION_STORAGE_KEY,
    )

    coordinator = setup_integration.runtime_data
    mock_client.api.credentials_rejected = True
    await coordinator.async_run(lambda: None)

    assert coordinator.auth_failed
    await _flush_stores(hass)
    assert hass_storage[CREDENTIALS_REJECTION_STORAGE_KEY]["data"] == {
        setup_integration.entry_id: {
            "credentials": _rejection_fingerprint(setup_integration)
        }
    }


async def test_rejection_met_while_forgetting_stays_stored(
    hass, hass_storage, setup_integration, mock_client
):
    from custom_components.uconnect.coordinator import (
        CREDENTIALS_REJECTION_STORAGE_KEY,
    )

    coordinator = setup_integration.runtime_data
    coordinator._note_credentials_rejected()
    await coordinator._async_forget_credentials_rejection()

    await _flush_stores(hass)
    assert hass_storage[CREDENTIALS_REJECTION_STORAGE_KEY]["data"] == {
        setup_integration.entry_id: {
            "credentials": _rejection_fingerprint(setup_integration)
        }
    }
