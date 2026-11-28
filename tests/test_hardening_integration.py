"""Tests for the setup, coordinator and frontend fixes of the hardening pass."""

from __future__ import annotations

from datetime import timedelta
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.json import JSONEncoder
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.uconnect import frontend_cards
from custom_components.uconnect.const import CONF_UNLOCK_REQUIRES_PIN, DOMAIN
from custom_components.uconnect.diagnostics import async_get_config_entry_diagnostics
from custom_components.uconnect.pyuconnect.api import AuthenticationError

from .conftest import VIN

LOGIN = "custom_components.uconnect.config_flow.API.login"
SETUP = "custom_components.uconnect.async_setup_entry"


# --- Config flows -------------------------------------------------------


@pytest.mark.parametrize("username", ["User@Example.com", "  user@example.com  "])
async def test_same_account_cannot_be_added_twice(hass, config_entry, username):
    config_entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    with patch(LOGIN) as login:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                "username": username,
                "password": "secret",
                "brand_region": 1,
                "pin": "1234",
                "disable_tls_verification": False,
            },
        )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    # Refused before logging in
    login.assert_not_called()


async def test_new_entry_stores_the_trimmed_username(hass):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    with patch(LOGIN), patch(SETUP, return_value=True):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                "username": " user@example.com ",
                "password": "secret",
                "brand_region": 1,
                "pin": "1234",
                "disable_tls_verification": False,
            },
        )
    assert result["data"]["username"] == "user@example.com"


@pytest.mark.parametrize("source", ["reauth", "reconfigure"])
async def test_new_pin_also_replaces_the_options_pin(hass, config_entry, source):
    config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        config_entry, options={**config_entry.options, "pin": "1111"}
    )
    if source == "reauth":
        result = await config_entry.start_reauth_flow(hass)
        data = {"password": "secret", "pin": "9999"}
    else:
        result = await config_entry.start_reconfigure_flow(hass)
        data = {"password": "secret", "pin": "9999", "disable_tls_verification": False}

    with patch(LOGIN), patch(SETUP, return_value=True):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], data)
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert config_entry.data["pin"] == "9999"
    assert config_entry.options["pin"] == "9999"


async def test_options_offer_the_unlock_pin(hass, config_entry):
    config_entry.add_to_hass(hass)
    with patch(SETUP, return_value=True):
        result = await hass.config_entries.options.async_init(config_entry.entry_id)
        schema = result["data_schema"].schema
        key = next(k for k in schema if k == CONF_UNLOCK_REQUIRES_PIN)
        # On unless turned off
        assert key.default() is True


# --- Coordinator --------------------------------------------------------


async def test_rejected_login_later_stops_commands(hass, setup_integration, mock_client):
    coordinator = setup_integration.runtime_data
    mock_client.refresh.side_effect = AuthenticationError("account login failed")

    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.auth_failed is True
    flows = hass.config_entries.flow.async_progress()
    assert any(f["context"]["source"] == "reauth" for f in flows)

    with pytest.raises(HomeAssistantError, match="rejected"):
        await hass.services.async_call(DOMAIN, "doors_lock", {}, blocking=True)
    mock_client.command_verify.assert_not_called()


async def test_login_backoff_is_shortened_only_while_setting_up(
    hass, config_entry, mock_client
):
    seen = []
    mock_client.refresh.side_effect = lambda: seen.append(mock_client.api.setting_up)
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    await config_entry.runtime_data.async_refresh()
    assert seen == [True, False]
    assert mock_client.api.setting_up is False


async def test_pin_is_read_without_surrounding_spaces(hass, config_entry, mock_client):
    from custom_components.uconnect.coordinator import UconnectDataUpdateCoordinator

    config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        config_entry, options={**config_entry.options, "pin": " 1234 "}
    )
    assert UconnectDataUpdateCoordinator._read_pin(config_entry) == "1234"


async def test_failing_health_report_is_not_asked_every_poll(
    hass, setup_integration, mock_client
):
    coordinator = setup_integration.runtime_data
    mock_client.get_vehicle_health_report.side_effect = Exception("HTTP 500")
    calls = mock_client.get_vehicle_health_report.call_count

    for _ in range(5):
        await coordinator.async_refresh()
    assert mock_client.get_vehicle_health_report.call_count == calls


async def test_no_v4_schedule_requests_for_combustion_cars(
    hass, config_entry, mock_client, vehicle
):
    vehicle.state_of_charge = None
    vehicle.charge_schedules = []
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    mock_client.get_charge_schedules.assert_not_called()


async def test_no_v4_schedule_requests_for_emea_cars(hass, setup_integration, mock_client):
    mock_client.get_charge_schedules.assert_not_called()


async def test_commands_need_a_pin(hass, setup_integration, mock_client):
    mock_client.api.pin = ""
    with pytest.raises(HomeAssistantError, match="PIN"):
        await hass.services.async_call(DOMAIN, "doors_lock", {}, blocking=True)
    mock_client.command_verify.assert_not_called()


async def test_user_commands_may_bypass_the_login_backoff(
    hass, setup_integration, mock_client
):
    seen = []
    mock_client.command_verify.side_effect = lambda vin, cmd: seen.append(
        mock_client.api.bypass_login_backoff
    ) or True
    await hass.services.async_call(DOMAIN, "doors_lock", {}, blocking=True)
    assert seen == [True]
    # Back to normal afterwards, polling keeps the backoff
    assert mock_client.api.bypass_login_backoff is False


# --- Frontend -----------------------------------------------------------


async def test_card_resource_removed_with_the_last_entry_still_listed(hass, config_entry):
    # Older Home Assistant versions call async_remove_entry while the entry
    # is still listed
    config_entry.add_to_hass(hass)
    with patch.object(
        frontend_cards, "_async_find_lovelace_resource", AsyncMock(return_value="res1")
    ), patch.object(
        frontend_cards, "_async_unregister_lovelace_resource", AsyncMock()
    ) as unregister:
        await frontend_cards.async_remove_frontend_cards_if_last_entry(hass, config_entry)
    unregister.assert_awaited_once_with(hass, "res1")


async def test_card_resource_kept_while_another_entry_exists(hass, config_entry):
    config_entry.add_to_hass(hass)
    MockConfigEntry(domain=DOMAIN, unique_id="other").add_to_hass(hass)
    with patch.object(
        frontend_cards, "_async_unregister_lovelace_resource", AsyncMock()
    ) as unregister:
        await frontend_cards.async_remove_frontend_cards_if_last_entry(hass, config_entry)
    unregister.assert_not_awaited()


async def test_device_of_an_unloaded_entry_can_be_removed(hass, config_entry):
    from custom_components.uconnect import async_remove_config_entry_device

    config_entry.add_to_hass(hass)
    device = SimpleNamespace(identifiers={(DOMAIN, VIN)})
    assert await async_remove_config_entry_device(hass, config_entry, device) is True


# --- Diagnostics --------------------------------------------------------


async def test_diagnostics_show_the_wake_ups(hass, setup_integration, mock_client):
    mock_client._last_status = {}
    await hass.services.async_call(DOMAIN, "doors_lock", {}, blocking=True)
    result = await async_get_config_entry_diagnostics(hass, setup_integration)
    dumped = json.dumps(result, cls=JSONEncoder)

    vehicle = result["vehicles"][0]
    assert [w["command"] for w in vehicle["wake_ups"]] == ["RDL"]
    assert vehicle["wake_ups"][0]["confirmed"] is True
    assert result["coordinator"]["unlock_requires_pin"] is True
    assert VIN not in dumped


async def test_saving_unchanged_options_does_not_reload(hass, setup_integration):
    coordinator = setup_integration.runtime_data
    # The unlock option was never stored, saving the form stores its default
    hass.config_entries.async_update_entry(
        setup_integration,
        options={**setup_integration.options, CONF_UNLOCK_REQUIRES_PIN: True},
    )
    await hass.async_block_till_done()
    assert setup_integration.runtime_data is coordinator


# --- Home Assistant compatibility ---------------------------------------


async def test_reauth_of_a_loaded_entry_reloads_it(
    hass, setup_integration, mock_client, caplog
):
    entry = setup_integration
    coordinator = entry.runtime_data
    result = await entry.start_reauth_flow(hass)
    with patch(LOGIN):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"password": "new-secret"}
        )
        await hass.async_block_till_done()

    assert result["reason"] == "reauth_successful"
    assert entry.data["password"] == "new-secret"
    # Set up again with the new login, without the 2026.10 deprecation
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data is not coordinator
    assert "update listener" not in caplog.text


async def test_failed_first_poll_with_a_listed_vehicle_retries_setup(
    hass, config_entry, mock_client
):
    # The client lists the vehicle before its status fails
    mock_client.refresh.side_effect = Exception("status timed out")
    config_entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(config_entry.entry_id)
    assert config_entry.state is ConfigEntryState.SETUP_RETRY


async def test_display_precision_and_state_classes(hass, setup_integration):
    from homeassistant.helpers import entity_registry as er

    registry = er.async_get(hass)

    def entry(key):
        return registry.async_get(
            registry.async_get_entity_id("sensor", DOMAIN, f"{DOMAIN}_{VIN}_{key}")
        )

    # 14.55 V shows as 14.6 V, not 15 V
    assert entry("battery_voltage").options["sensor"]["suggested_display_precision"] == 1
    # The same state classes as the original integration, so switching in
    # either direction keeps the long-term statistics visible
    state = hass.states.get(entry("distance_to_empty").entity_id)
    assert state.attributes["state_class"] == "total"


async def test_numeric_model_reaches_the_device_registry_as_text(
    hass, config_entry, mock_client, vehicle, caplog
):
    from homeassistant.helpers import device_registry as dr

    vehicle.model = 1500
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    device = dr.async_entries_for_config_entry(dr.async_get(hass), config_entry.entry_id)[0]
    assert device.model == "1500"
    # Home Assistant converts it itself for now, but warns that it stops
    assert "non-string" not in caplog.text


async def test_liftgate_sensor(hass, config_entry, mock_client, vehicle):
    vehicle.liftgate_locked = True
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    from homeassistant.helpers import entity_registry as er

    entity_id = er.async_get(hass).async_get_entity_id(
        "binary_sensor", DOMAIN, f"{DOMAIN}_{VIN}_liftgate_locked"
    )
    # Locked is "off" for a lock binary sensor
    assert hass.states.get(entity_id).state == "off"


async def test_diagnostics_of_an_entry_that_is_not_loaded(hass, config_entry):
    config_entry.add_to_hass(hass)
    result = await async_get_config_entry_diagnostics(hass, config_entry)
    assert result["coordinator"] is None
    assert result["entry"]["data"]["password"] == "**REDACTED**"


async def test_card_is_served_while_the_entry_waits_for_the_cloud(
    hass, config_entry, mock_client
):
    mock_client.refresh.side_effect = Exception("cloud down")
    config_entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(config_entry.entry_id)
    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    assert hass.data[DOMAIN][frontend_cards._DATA_KEY] is True


async def test_last_charge_is_kept_over_a_restart(
    hass, hass_storage, config_entry, mock_client
):
    from custom_components.uconnect.coordinator import (
        LAST_CHARGE_SAVE_DELAY,
        LAST_CHARGE_STORAGE_KEY,
    )

    saved = {VIN: {"state_of_charge": 72, "time_to_fully_charge_l1": None,
                   "time_to_fully_charge_l2": 205, "time_to_fully_charge_l3": None,
                   "uploaded": None}}
    hass_storage[LAST_CHARGE_STORAGE_KEY] = {
        "version": 1, "minor_version": 1, "key": LAST_CHARGE_STORAGE_KEY, "data": saved
    }
    mock_client.last_charges.return_value = saved
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    mock_client.restore_last_charges.assert_called_once_with(saved)

    coordinator = config_entry.runtime_data
    with patch.object(coordinator._last_charge._store, "async_delay_save") as save:
        # Nothing new: nothing written
        await coordinator.async_refresh()
        save.assert_not_called()

        newer = {VIN: dict(saved[VIN], state_of_charge=80)}
        mock_client.last_charges.return_value = newer
        await coordinator.async_refresh()
        await coordinator.async_refresh()
        save.assert_called_once()
        assert save.call_args.args[0]() == newer
        assert save.call_args.args[1] == LAST_CHARGE_SAVE_DELAY


async def test_last_charge_reaches_storage(
    hass, hass_storage, freezer, config_entry, mock_client
):
    from custom_components.uconnect.coordinator import (
        LAST_CHARGE_SAVE_DELAY,
        LAST_CHARGE_STORAGE_KEY,
    )

    charge = {VIN: {"state_of_charge": 75, "time_to_fully_charge_l1": None,
                    "time_to_fully_charge_l2": 65, "time_to_fully_charge_l3": 27,
                    "uploaded": "2026-10-28T18:45:33+01:00"}}
    mock_client.last_charges.return_value = charge
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    freezer.tick(LAST_CHARGE_SAVE_DELAY + 1)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert hass_storage[LAST_CHARGE_STORAGE_KEY]["data"] == charge


async def test_confirmed_states_are_kept_over_a_restart(
    hass, hass_storage, config_entry, mock_client
):
    from custom_components.uconnect.coordinator import CONFIRMED_STATES_STORAGE_KEY

    saved = {VIN: {"lock:x": {"value": {"door_driver_locked": True}, "at": "2026-10-22T20:10:00+00:00"}}}
    hass_storage[CONFIRMED_STATES_STORAGE_KEY] = {
        "version": 1, "minor_version": 1, "key": CONFIRMED_STATES_STORAGE_KEY, "data": saved
    }
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    mock_client.restore_confirmed_states.assert_called_once_with(saved)

    mock_client.confirmed_states.return_value = saved
    await hass.services.async_call(DOMAIN, "doors_lock", {}, blocking=True)
    await hass.async_block_till_done()
    assert hass_storage[CONFIRMED_STATES_STORAGE_KEY]["data"] == saved


async def test_command_with_an_unknown_outcome_is_saved_and_read_again(
    hass, hass_storage, config_entry, mock_client
):
    """The vehicle may still carry it out, e.g. an unlock the client now shows
    as unknown."""
    import requests

    from custom_components.uconnect.coordinator import CONFIRMED_STATES_STORAGE_KEY
    from homeassistant.helpers import entity_registry as er

    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    unknown = {VIN: {"lock:x": {"value": {"door_driver_locked": None}, "at": "2026-10-22T20:10:00+00:00"}}}

    def timed_out(vin, cmd):
        mock_client.confirmed_states.return_value = unknown
        raise Exception("unable to obtain execution status: timed out")

    mock_client.command_verify.side_effect = timed_out
    polls = mock_client.refresh.call_count
    with pytest.raises(HomeAssistantError, match="timed out"):
        await hass.services.async_call(DOMAIN, "doors_lock", {}, blocking=True)
    await hass.async_block_till_done()
    assert hass_storage[CONFIRMED_STATES_STORAGE_KEY]["data"] == unknown
    assert mock_client.refresh.call_count == polls + 1

    # Refused outright, nothing reached the vehicle and nothing is read again
    answer = requests.Response()
    answer.status_code = 400
    mock_client.command_verify.side_effect = requests.HTTPError("400", response=answer)
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(DOMAIN, "doors_lock", {}, blocking=True)
    await hass.async_block_till_done()
    assert mock_client.refresh.call_count == polls + 1

    # A schedule write whose answer was lost is read again as well
    mock_client.send_charge_schedules_emea.side_effect = requests.exceptions.ReadTimeout("x")
    device_id = next(iter(er.async_get(hass).entities.values())).device_id
    with pytest.raises(HomeAssistantError, match="schedule failed"):
        await hass.services.async_call(
            DOMAIN,
            "set_charge_schedule_slot",
            {"device_id": device_id, "slot": 3, "start_time": "22:15"},
            blocking=True,
        )
    # After the cooldown of the requested refreshes
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=15))
    await hass.async_block_till_done()
    assert mock_client.refresh.call_count == polls + 2


async def test_command_not_confirmed_is_saved_when_the_poll_fails(
    hass, hass_storage, config_entry, mock_client
):
    """An unlock the cloud reports as timed out may still go through: the doors
    shown unknown are kept, so a restart does not bring back locked."""
    from custom_components.uconnect.coordinator import CONFIRMED_STATES_STORAGE_KEY

    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    unknown = {VIN: {"lock:x": {"value": {"door_driver_locked": None}, "at": "2026-10-22T20:10:00+00:00"}}}

    def timed_out(vin, cmd):
        mock_client.confirmed_states.return_value = unknown
        return False

    mock_client.command_verify.side_effect = timed_out
    mock_client.refresh.side_effect = Exception("cloud slow")
    with pytest.raises(HomeAssistantError, match="not confirmed"):
        await hass.services.async_call(DOMAIN, "doors_lock", {}, blocking=True)
    await hass.async_block_till_done()
    assert hass_storage[CONFIRMED_STATES_STORAGE_KEY]["data"] == unknown


async def test_reload_waits_for_a_command_still_running(
    hass, config_entry, mock_client
):
    """Set up again with the states from before the command, the new client
    would show those and save them over what the command confirmed."""
    import asyncio

    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    confirmed = {VIN: {"lock:x": {"value": {"door_driver_locked": False}, "at": "2026-10-22T20:10:00+00:00"}}}
    started = asyncio.Event()
    confirm = asyncio.Event()

    coordinator = config_entry.runtime_data
    run = coordinator._async_run_locked

    async def slow(func, *args, **kwargs):
        if func is not mock_client.command_verify:
            return await run(func, *args, **kwargs)
        started.set()
        await confirm.wait()
        mock_client.confirmed_states.return_value = confirmed
        return True

    restored = []
    mock_client.restore_confirmed_states.side_effect = lambda states: restored.append(
        json.loads(json.dumps(states))
    )
    with patch.object(coordinator, "_async_run_locked", side_effect=slow):
        action = hass.async_create_task(
            hass.services.async_call(DOMAIN, "doors_lock", {}, blocking=True)
        )
        await started.wait()
        reload = hass.async_create_task(
            hass.config_entries.async_reload(config_entry.entry_id)
        )
        # Without waiting, the entry would be set up again in the meantime
        for _ in range(50):
            if restored:
                break
            await asyncio.sleep(0.01)
        confirm.set()
        await action
        assert await reload
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.LOADED
    assert restored == [confirmed]


async def test_stores_keep_the_vehicles_of_other_entries(
    hass, hass_storage, freezer, config_entry, mock_client
):
    from custom_components.uconnect.coordinator import (
        CONFIRMED_STATES_SAVE_DELAY,
        CONFIRMED_STATES_STORAGE_KEY,
    )

    other = {"ZFAOTHERCAR0000001": {"lock:x": {"value": {"door_driver_locked": True}, "at": "2026-10-22T20:10:00+00:00"}}}
    hass_storage[CONFIRMED_STATES_STORAGE_KEY] = {
        "version": 1, "minor_version": 1, "key": CONFIRMED_STATES_STORAGE_KEY, "data": other
    }
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    mine = {VIN: {"lock:y": {"value": {"door_driver_locked": True}, "at": "2026-10-31T08:00:00+00:00"}}}
    mock_client.confirmed_states.return_value = mine
    await hass.services.async_call(DOMAIN, "doors_lock", {}, blocking=True)
    await hass.async_block_till_done()
    assert hass_storage[CONFIRMED_STATES_STORAGE_KEY]["data"] == {**other, **mine}

    # Replaced by a newer status: dropped after the next poll, while the
    # vehicle of the other entry stays
    mock_client.confirmed_states.return_value = {}
    await config_entry.runtime_data.async_refresh()
    freezer.tick(CONFIRMED_STATES_SAVE_DELAY + 1)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert hass_storage[CONFIRMED_STATES_STORAGE_KEY]["data"] == other


async def test_vehicle_store_is_read_once_and_survives_damage(hass, hass_storage):
    from custom_components.uconnect.coordinator import VehicleStore

    key = f"{DOMAIN}.test"
    hass_storage[key] = {"version": 1, "minor_version": 1, "key": key, "data": ["damaged"]}
    store = VehicleStore.shared(hass, key)
    assert VehicleStore.shared(hass, key) is store
    assert await store.async_load() == {}

    assert store.update([VIN], {VIN: {"a": 1}})
    assert not store.update([VIN], {VIN: {"a": 1}})
    # What one entry changed is not lost to another entry loading later
    assert await store.async_load() == {VIN: {"a": 1}}


async def test_rejected_pin_is_kept_over_a_restart(
    hass, hass_storage, config_entry, mock_client
):
    from custom_components.uconnect.coordinator import PIN_REJECTION_STORAGE_KEY

    other = {"pin": "0123456789abcdef", "locked": False}
    mine = {"pin": "fp", "locked": True}
    hass_storage[PIN_REJECTION_STORAGE_KEY] = {
        "version": 1, "minor_version": 1, "key": PIN_REJECTION_STORAGE_KEY,
        "data": {config_entry.entry_id: mine, "other_entry": other},
    }

    def restore(fingerprint, locked, salt):
        mock_client.api.pin_rejected = fingerprint == "fp"
        mock_client.api.pin_locked = locked

    mock_client.api.restore_pin_rejection.side_effect = restore
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    mock_client.api.restore_pin_rejection.assert_called_once_with(
        "fp", True, config_entry.entry_id
    )
    assert hass_storage[PIN_REJECTION_STORAGE_KEY]["data"] == {
        config_entry.entry_id: mine, "other_entry": other
    }

    # Saving the options unchanged sends it again, e.g. once unlocked in the
    # app. The rejection of the other entry stays.
    mock_client.api.pin_rejected = False
    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    await hass.config_entries.options.async_configure(
        result["flow_id"], {**config_entry.options, "pin": "1234"}
    )
    await hass.async_block_till_done()
    mock_client.api.clear_pin_rejection.assert_called_once()
    assert hass_storage[PIN_REJECTION_STORAGE_KEY]["data"] == {"other_entry": other}


async def test_new_pin_in_the_options_does_not_release_the_old_one_early(
    hass, config_entry, mock_client
):
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    await hass.config_entries.options.async_configure(
        result["flow_id"], {**config_entry.options, "pin": "5678"}
    )
    await hass.async_block_till_done()
    # The new PIN takes the place of the rejected one when the options apply;
    # released before, the old one could have gone out once more
    mock_client.api.clear_pin_rejection.assert_not_called()
    mock_client.set_pin.assert_called_with("5678")


def pin_rejections(mock_client, hass_storage, config_entry, stored: dict | None):
    """Let the mocked API reject PINs by fingerprint, as the real one does."""
    from custom_components.uconnect.coordinator import PIN_REJECTION_STORAGE_KEY

    if stored is not None:
        hass_storage[PIN_REJECTION_STORAGE_KEY] = {
            "version": 1, "minor_version": 1, "key": PIN_REJECTION_STORAGE_KEY,
            "data": {config_entry.entry_id: stored},
        }
    api = mock_client.api
    api.pin_rejection_fingerprint.side_effect = lambda salt: f"fp-{api.pin}"

    def restore(fingerprint, locked, salt):
        if fingerprint == f"fp-{api.pin}":
            api.pin_rejected = True
            api.pin_locked = locked is True

    def set_pin(pin):
        if pin != api.pin:
            api.pin = pin
            api.pin_rejected = api.pin_locked = False

    api.restore_pin_rejection.side_effect = restore
    mock_client.set_pin.side_effect = set_pin


async def test_rejection_of_a_replaced_pin_stays_for_that_pin(
    hass, hass_storage, config_entry, mock_client
):
    from custom_components.uconnect.coordinator import PIN_REJECTION_STORAGE_KEY

    # The PIN given at setup was rejected, the one in the options replaced it
    stored = {"pin": "fp-1234", "locked": True}
    pin_rejections(mock_client, hass_storage, config_entry, stored)
    mock_client.api.pin = "5678"
    config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        config_entry, options={**config_entry.options, "pin": "5678"}
    )
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert not mock_client.api.pin_rejected
    assert hass_storage[PIN_REJECTION_STORAGE_KEY]["data"] == {
        config_entry.entry_id: stored
    }

    # Clearing the option brings the setup PIN back, which is not sent again
    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    await hass.config_entries.options.async_configure(
        result["flow_id"], {**config_entry.options, "pin": ""}
    )
    await hass.async_block_till_done()
    mock_client.set_pin.assert_called_with("1234")
    assert mock_client.api.pin_rejected and mock_client.api.pin_locked
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(DOMAIN, "doors_lock", {}, blocking=True)
    mock_client.command_verify.assert_not_called()


async def test_second_rejected_pin_keeps_the_setup_pin_rejected(
    hass, hass_storage, config_entry, mock_client
):
    from custom_components.uconnect.coordinator import PIN_REJECTION_STORAGE_KEY

    stored = {"pin": "fp-1234", "locked": False}
    pin_rejections(mock_client, hass_storage, config_entry, stored)
    mock_client.api.pin = "5678"
    config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        config_entry, options={**config_entry.options, "pin": "5678"}
    )
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    # The PIN in the options is rejected too: both are kept
    mock_client.api.pin_rejected = mock_client.api.pin_locked = True
    await config_entry.runtime_data._async_save_pin_rejection()
    assert hass_storage[PIN_REJECTION_STORAGE_KEY]["data"] == {
        config_entry.entry_id: {"pin": "fp-5678", "locked": True, "earlier": [stored]}
    }

    # Clearing the option brings the setup PIN back, which is not sent again
    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    await hass.config_entries.options.async_configure(
        result["flow_id"], {**config_entry.options, "pin": ""}
    )
    await hass.async_block_till_done()
    mock_client.set_pin.assert_called_with("1234")
    assert mock_client.api.pin_rejected and not mock_client.api.pin_locked
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(DOMAIN, "doors_lock", {}, blocking=True)
    mock_client.command_verify.assert_not_called()

    # Saving it unchanged releases the setup PIN only
    mock_client.api.clear_pin_rejection.side_effect = lambda: setattr(
        mock_client.api, "pin_rejected", False
    )
    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    await hass.config_entries.options.async_configure(
        result["flow_id"], {**config_entry.options, "pin": ""}
    )
    await hass.async_block_till_done()
    assert hass_storage[PIN_REJECTION_STORAGE_KEY]["data"] == {
        config_entry.entry_id: {"pin": "fp-5678", "locked": True}
    }


@pytest.mark.parametrize("pin", ["", "1234"])
async def test_changing_another_option_does_not_send_a_rejected_pin_again(
    hass, hass_storage, config_entry, mock_client, pin
):
    from custom_components.uconnect.coordinator import PIN_REJECTION_STORAGE_KEY

    stored = {"pin": "fp-1234", "locked": True}
    pin_rejections(mock_client, hass_storage, config_entry, stored)
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert mock_client.api.pin_rejected

    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    await hass.config_entries.options.async_configure(
        result["flow_id"], {**config_entry.options, "pin": pin, "scan_interval": 17}
    )
    await hass.async_block_till_done()
    mock_client.api.clear_pin_rejection.assert_not_called()
    assert mock_client.api.pin_rejected
    assert hass_storage[PIN_REJECTION_STORAGE_KEY]["data"] == {
        config_entry.entry_id: stored
    }


async def test_rejection_known_only_in_memory_is_saved_at_setup(
    hass, hass_storage, config_entry, mock_client
):
    from custom_components.uconnect.coordinator import PIN_REJECTION_STORAGE_KEY

    # Rejected while the entry reloaded, or before it was removed and added
    # again: the API remembers it for the account, the store does not
    mock_client.api.pin_rejected = True
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert hass_storage[PIN_REJECTION_STORAGE_KEY]["data"] == {
        config_entry.entry_id: {"pin": "fp", "locked": False}
    }


async def test_failed_store_writes_are_tried_again(hass, config_entry, mock_client):
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    coordinator = config_entry.runtime_data

    # Home Assistant only logs a failed write, the caller learns nothing
    mock_client.api.pin_rejected = True
    mock_client.confirmed_states.return_value = {VIN: {"doors": "locked"}}
    for store in (coordinator._pin_rejection, coordinator._confirmed_states):
        with patch.object(store._store, "async_save", AsyncMock()) as save:
            for _ in range(2):
                await coordinator._async_save_pin_rejection()
                await coordinator._async_save_confirmed_states()
        assert save.call_count == 2

    # Also after a poll, which drops the states the vehicle has replaced
    with patch.object(coordinator._confirmed_states._store, "async_delay_save") as save:
        for _ in range(2):
            coordinator._save_vehicle_stores()
    assert save.call_count == 2


async def test_cancelled_command_keeps_the_client_and_saves_the_rejection(
    hass, hass_storage, config_entry, mock_client
):
    import asyncio
    import threading

    from custom_components.uconnect.coordinator import PIN_REJECTION_STORAGE_KEY
    from custom_components.uconnect.pyuconnect.api import PinRejectedError

    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    coordinator = config_entry.runtime_data

    started, answered = threading.Event(), threading.Event()

    def rejected(*args):
        started.set()
        answered.wait(5)
        mock_client.api.pin_rejected = True
        raise PinRejectedError("rejected")

    # Not a mock, which the test harness would run in the event loop
    mock_client.command_verify = rejected
    # E.g. the script sending it was stopped while the PIN was posted
    call = asyncio.ensure_future(
        hass.services.async_call(DOMAIN, "doors_lock", {}, blocking=True)
    )
    while not started.is_set():
        await asyncio.sleep(0.01)
    call.cancel()
    for _ in range(5):
        await asyncio.sleep(0)
    # The thread still runs: nothing else may use the client meanwhile
    assert coordinator._client_lock.locked()

    answered.set()
    with pytest.raises(asyncio.CancelledError):
        await call
    assert not coordinator._client_lock.locked()
    assert hass_storage[PIN_REJECTION_STORAGE_KEY]["data"] == {
        config_entry.entry_id: {"pin": "fp", "locked": False}
    }


@pytest.mark.parametrize("new_pin", [None, "5678"])
async def test_options_of_an_entry_not_loaded_let_the_pin_go_out(
    hass, hass_storage, config_entry, new_pin
):
    from custom_components.uconnect.const import BRANDS
    from custom_components.uconnect.coordinator import PIN_REJECTION_STORAGE_KEY
    from custom_components.uconnect.pyuconnect.api import (
        _PIN_REJECTIONS,
        API,
        pin_rejection_fingerprint,
    )
    from custom_components.uconnect.pyuconnect.brands import BRANDS as BRANDS_BY_NAME

    fingerprint = pin_rejection_fingerprint(config_entry.entry_id, "1234")
    stored = {config_entry.entry_id: {"pin": fingerprint, "locked": True}}
    hass_storage[PIN_REJECTION_STORAGE_KEY] = {
        "version": 1, "minor_version": 1, "key": PIN_REJECTION_STORAGE_KEY, "data": stored,
    }
    brand = BRANDS_BY_NAME[BRANDS[config_entry.data["brand_region"]]]
    API("user@example.com", "pw", "1234", brand)._reject_pin(True)
    assert _PIN_REJECTIONS

    config_entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    options = dict(config_entry.options) | ({"pin": new_pin} if new_pin else {})
    with patch(SETUP, return_value=True):
        await hass.config_entries.options.async_configure(result["flow_id"], options)
        await hass.async_block_till_done()

    if new_pin:
        # Left as it is: the new PIN is not the rejected one, and the stored
        # rejection stays for the old one
        assert _PIN_REJECTIONS
        assert hass_storage[PIN_REJECTION_STORAGE_KEY]["data"] == stored
    else:
        assert not _PIN_REJECTIONS
        assert hass_storage[PIN_REJECTION_STORAGE_KEY]["data"] == {}


async def test_options_saved_unchanged_keep_the_rejected_setup_pin(
    hass, hass_storage, config_entry
):
    """Entry not loaded, setup PIN rejected and replaced in the options: the
    rejection must stay, a blank PIN field brings the setup PIN back."""
    from custom_components.uconnect.const import BRANDS
    from custom_components.uconnect.coordinator import PIN_REJECTION_STORAGE_KEY
    from custom_components.uconnect.pyuconnect.api import (
        _PIN_REJECTIONS,
        API,
        pin_rejection_fingerprint,
    )
    from custom_components.uconnect.pyuconnect.brands import BRANDS as BRANDS_BY_NAME

    fingerprint = pin_rejection_fingerprint(config_entry.entry_id, "1234")
    stored = {config_entry.entry_id: {"pin": fingerprint, "locked": True}}
    hass_storage[PIN_REJECTION_STORAGE_KEY] = {
        "version": 1, "minor_version": 1, "key": PIN_REJECTION_STORAGE_KEY, "data": stored,
    }
    brand = BRANDS_BY_NAME[BRANDS[config_entry.data["brand_region"]]]
    API("user@example.com", "pw", "1234", brand)._reject_pin(True)

    config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        config_entry, options={**config_entry.options, "pin": "5678"}
    )
    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    with patch(SETUP, return_value=True):
        await hass.config_entries.options.async_configure(
            result["flow_id"], dict(config_entry.options)
        )
        await hass.async_block_till_done()

    assert _PIN_REJECTIONS
    assert hass_storage[PIN_REJECTION_STORAGE_KEY]["data"] == stored


# --- Setup while the cloud is not fully there ----------------------------


async def test_entry_starts_without_status_once_its_entities_exist(
    hass, config_entry, mock_client, vehicle
):
    from homeassistant.helpers import entity_registry as er

    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()

    # Home Assistant starts while the status cannot be read: the vehicle is
    # listed, but nothing about it is known
    mock_client.refresh.side_effect = Exception("status timed out")
    for door in ("driver", "passenger", "rear_left", "rear_right"):
        setattr(vehicle, f"door_{door}_locked", None)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.LOADED

    lock = er.async_get(hass).async_get_entity_id(
        "lock", DOMAIN, f"{DOMAIN}_{VIN}_lock_doors"
    )
    assert hass.states.get(lock).state == "unknown"
    # An automation locking the car at night still can
    await hass.services.async_call("lock", "lock", {"entity_id": lock}, blocking=True)
    assert mock_client.command_verify.call_args.args[1].name == "RDL"
    # Once set up, failing polls count as failures again
    assert not config_entry.runtime_data.last_update_success


async def test_account_without_a_vehicle_at_setup_retries(hass, config_entry, mock_client):
    mock_client.vehicles = {}
    mock_client.get_vehicles.return_value = {}
    config_entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(config_entry.entry_id)
    assert config_entry.state is ConfigEntryState.SETUP_RETRY


# --- Entities -------------------------------------------------------------


async def test_update_button_stays_usable_while_polls_fail(
    hass, setup_integration, mock_client
):
    from homeassistant.helpers import entity_registry as er

    coordinator = setup_integration.runtime_data
    button = er.async_get(hass).async_get_entity_id(
        "button", DOMAIN, f"{DOMAIN}_{VIN}_update"
    )
    mock_client.refresh.side_effect = Exception("status down")
    for _ in range(3):
        await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert not coordinator.last_update_success
    assert hass.states.get(button).state != "unavailable"

    mock_client.refresh.side_effect = None
    await hass.services.async_call("button", "press", {"entity_id": button}, blocking=True)
    assert coordinator.last_update_success


async def test_lock_icons_follow_the_state(hass, config_entry, mock_client, vehicle):
    from homeassistant.helpers import entity_registry as er

    # Reported by the remote status, which the sample does not include
    vehicle.door_driver_locked = True
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    registry = er.async_get(hass)
    door = registry.async_get_entity_id(
        "binary_sensor", DOMAIN, f"{DOMAIN}_{VIN}_door_driver_locked"
    )
    lock = registry.async_get_entity_id("lock", DOMAIN, f"{DOMAIN}_{VIN}_lock_doors")
    coordinator = config_entry.runtime_data

    async def states():
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        return hass.states.get(door), hass.states.get(lock)

    vehicle.door_driver_locked = True
    door_state, _ = await states()
    assert (door_state.state, door_state.attributes["icon"]) == ("off", "mdi:car-door-lock")

    vehicle.door_driver_locked = False
    door_state, _ = await states()
    assert (door_state.state, door_state.attributes["icon"]) == (
        "on", "mdi:car-door-lock-open"
    )

    # Not known: a question mark, neither an open nor a closed lock
    vehicle.door_driver_locked = None
    door_state, _ = await states()
    assert (door_state.state, door_state.attributes["icon"]) == (
        "unknown", "mdi:lock-question"
    )
    vehicle.door_driver_locked = True
    _, lock_state = await states()
    assert lock_state.attributes["driver"] == "locked"
    assert lock_state.attributes["state_source"] == "report"

    # Confirmed from Home Assistant without a new report: says so, with when
    from datetime import datetime, timezone

    sent = datetime(2026, 11, 12, 10, 1, 14, tzinfo=timezone.utc)
    mock_client.lock_state_origin.return_value = ("command", sent)
    _, lock_state = await states()
    assert lock_state.attributes["state_source"] == "command"
    assert lock_state.attributes["state_time"] == sent.isoformat()
    mock_client.refresh.side_effect = Exception("status down")
    for _ in range(3):
        _, lock_state = await states()
    assert (lock_state.state, lock_state.attributes["icon"]) == (
        "unknown", "mdi:lock-question"
    )
    # The doors are not shown as locked either
    assert "driver" not in lock_state.attributes


async def test_sensors_of_states_unknown_at_setup_are_created(
    hass, config_entry, mock_client, vehicle
):
    from homeassistant.helpers import entity_registry as er

    # Reported by the vehicle, but unknown since it was switched off
    vehicle.door_driver_locked = None
    mock_client.reported_parts.return_value = {"door_driver_locked"}
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    door = er.async_get(hass).async_get_entity_id(
        "binary_sensor", DOMAIN, f"{DOMAIN}_{VIN}_door_driver_locked"
    )
    assert door is not None
    assert hass.states.get(door).state == "unknown"


async def test_unknown_states_show_no_closed_icon(hass, config_entry, mock_client, vehicle):
    from homeassistant.helpers import entity_registry as er

    # Unknown since the vehicle was switched off without reporting them again
    vehicle.window_driver_closed = None
    vehicle.ev_running = None
    mock_client.reported_parts.return_value = {"window_driver_closed", "ev_running"}
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    registry = er.async_get(hass)
    for key in ("window_driver_closed", "ev_running"):
        state = hass.states.get(
            registry.async_get_entity_id("binary_sensor", DOMAIN, f"{DOMAIN}_{VIN}_{key}")
        )
        assert (state.state, state.attributes["icon"]) == (
            "unknown", "mdi:help-circle-outline"
        )


async def test_hvac_active_sensor_as_in_upstream(hass, config_entry, mock_client, vehicle):
    from homeassistant.helpers import entity_registry as er

    vehicle.hvac_on = True
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    # The unique ID of upstream 1.0.x, so the entity carries over
    hvac = er.async_get(hass).async_get_entity_id(
        "binary_sensor", DOMAIN, f"{DOMAIN}_{VIN}_hvac_on"
    )
    state = hass.states.get(hvac)
    assert (state.state, state.attributes["icon"]) == ("on", "mdi:hvac")
    assert state.attributes["device_class"] == "running"


async def test_stolen_vehicle_status_reads_flags(hass, config_entry, mock_client):
    from homeassistant.helpers import entity_registry as er

    mock_client.get_stolen_vehicle_status.return_value = {
        "svlaStatus": "false",
        "activationTimestamp": "0",
    }
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    svla = er.async_get(hass).async_get_entity_id(
        "binary_sensor", DOMAIN, f"{DOMAIN}_{VIN}_svla"
    )
    coordinator = config_entry.runtime_data

    async def state():
        # Fetched hourly, see test_stolen_vehicle_status_is_fetched_hourly
        coordinator._last_svla_attempt.clear()
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        return hass.states.get(svla)

    # A string flag is no theft report, a string time no error
    assert hass.states.get(svla).state == "off"
    assert "activation_timestamp" not in hass.states.get(svla).attributes

    mock_client.get_stolen_vehicle_status.return_value = {
        "svlaStatus": True,
        "activationTimestamp": 1760000000000,
    }
    current = await state()
    assert current.state == "on" and "activation_timestamp" in current.attributes

    mock_client.get_stolen_vehicle_status.return_value = {"svlaStatus": "maybe"}
    assert (await state()).state == "unknown"

    # Reads failing: no longer shown as current
    mock_client.get_stolen_vehicle_status.return_value = {"svlaStatus": False}
    assert (await state()).state == "off"
    mock_client.get_stolen_vehicle_status.side_effect = Exception("HTTP 500")
    assert (await state()).state == "unknown"


async def test_charge_schedule_sensor_of_an_emea_vehicle(
    hass, config_entry, mock_client, vehicle
):
    from homeassistant.helpers import entity_registry as er

    # Created by upstream 1.0.x from the schedules reported inline
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    sensor = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{DOMAIN}_{VIN}_charge_schedule"
    )
    state = hass.states.get(sensor)
    assert state.state == str(len(vehicle.charge_schedules))
    assert state.attributes["schedules"] == [
        schedule.to_api() for schedule in vehicle.charge_schedules
    ]


async def test_entry_of_an_unknown_brand_says_why(hass, mock_client):
    # Upstream's LATAM brands, which this version does not know
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="FIAT_LATAM user@example.com",
        unique_id="latam",
        data={"username": "user@example.com", "password": "secret", "brand_region": 19},
    )
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert entry.error_reason_translation_key == "unsupported_brand"
    # Kept for a version that knows the brand
    assert entry.data["brand_region"] == 19


async def test_stolen_vehicle_status_is_fetched_hourly(
    hass, freezer, setup_integration, mock_client
):
    """It only changes once the vehicle is reported stolen: 24 reads a day
    instead of one on every poll."""
    coordinator = setup_integration.runtime_data
    calls = mock_client.get_stolen_vehicle_status.call_count
    assert calls >= 1

    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert mock_client.get_stolen_vehicle_status.call_count == calls

    freezer.tick(timedelta(minutes=61))
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert mock_client.get_stolen_vehicle_status.call_count == calls + 1

    # A failed read is asked again at the next poll
    mock_client.get_stolen_vehicle_status.side_effect = Exception("HTTP 500")
    freezer.tick(timedelta(minutes=61))
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    mock_client.get_stolen_vehicle_status.side_effect = None
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert mock_client.get_stolen_vehicle_status.call_count == calls + 3


def _vhr(lamps: dict, service="0.0") -> dict:
    return {
        "reportCard": {
            "timestamp": 1795781531735,
            "items": [
                {"itemKey": "isServiceNeeded", "value": service},
                {
                    "itemKey": "vehicleStatus",
                    "items": [{"itemKey": k, "value": v} for k, v in lamps.items()],
                },
            ],
        }
    }


async def test_health_report_warning_and_service_sensors(
    hass, config_entry, mock_client
):
    from homeassistant.helpers import entity_registry as er

    mock_client.get_vehicle_health_report.return_value = _vhr(
        {
            "ABSIndLampStatus": "0.0",
            "airbagIndLamp": "0.0",
            "milLampStat": "null",
            # Not a warning lamp, need not be 0 in normal use
            "HVBatCntctrStat": "1.0",
        }
    )
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    registry = er.async_get(hass)
    warning = registry.async_get_entity_id(
        "binary_sensor", DOMAIN, f"{DOMAIN}_{VIN}_vhr_warning"
    )
    service = registry.async_get_entity_id(
        "binary_sensor", DOMAIN, f"{DOMAIN}_{VIN}_vhr_service_needed"
    )
    assert hass.states.get(warning).state == "off"
    assert hass.states.get(warning).attributes["warnings"] == []
    assert hass.states.get(service).state == "off"

    coordinator = config_entry.runtime_data
    coordinator.vhr_data[VIN] = _vhr(
        {"ABSIndLampStatus": "0.0", "TurtleModeSts": "1.0"}, service="1.0"
    )
    coordinator.async_update_listeners()
    await hass.async_block_till_done()
    # The reduced power mode alone is no warning
    assert hass.states.get(warning).state == "off"
    assert hass.states.get(warning).attributes["reduced_power"] is True
    assert hass.states.get(service).state == "on"

    coordinator.vhr_data[VIN] = _vhr({"ABSIndLampStatus": "1.0"})
    coordinator.async_update_listeners()
    await hass.async_block_till_done()
    assert hass.states.get(warning).state == "on"
    assert hass.states.get(warning).attributes["warnings"] == ["ABSIndLampStatus"]

    # Nothing reported: unknown, not "no warning"
    coordinator.vhr_data[VIN] = _vhr({"milLampStat": "null"}, service="N/A")
    coordinator.async_update_listeners()
    await hass.async_block_till_done()
    assert hass.states.get(warning).state == "unknown"
    assert hass.states.get(service).state == "unknown"


async def test_tracker_tells_an_estimated_position(
    hass, config_entry, mock_client, vehicle
):
    from homeassistant.helpers import entity_registry as er

    from custom_components.uconnect.pyuconnect.client import Location

    vehicle.location = Location(
        latitude=48.1, longitude=11.5, altitude=448.3, is_approximate=True
    )
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    tracker = er.async_get(hass).async_get_entity_id(
        "device_tracker", DOMAIN, f"{DOMAIN}_{VIN}_location"
    )
    attributes = hass.states.get(tracker).attributes
    assert attributes["location_approximate"] is True
    assert attributes["altitude"] == 448.3
    # No accuracy: a larger one would make zones more likely to match
    assert attributes.get("gps_accuracy", 0) == 0


async def test_tracker_leaves_out_altitude_0_of_an_estimated_position(
    hass, config_entry, mock_client, vehicle
):
    from homeassistant.helpers import entity_registry as er

    from custom_components.uconnect.pyuconnect.client import Location

    vehicle.location = Location(
        latitude=48.1, longitude=11.5, altitude=0, is_approximate=True
    )
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    tracker = er.async_get(hass).async_get_entity_id(
        "device_tracker", DOMAIN, f"{DOMAIN}_{VIN}_location"
    )
    assert hass.states.get(tracker).attributes["altitude"] is None
