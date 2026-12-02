"""Tests for the hardening taken over from upstream 1.1.2: who may call the
actions, the vehicle picture, what the debug log holds and numbers the cloud
sends that are none."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
from homeassistant.core import Context
from homeassistant.exceptions import Unauthorized, UnknownUser
from pytest_homeassistant_custom_component.common import MockUser

from custom_components.uconnect.const import DOMAIN
from custom_components.uconnect.image import (
    MAX_IMAGE_BYTES,
    UconnectVehicleImage,
    _plain_vin,
    _sniff_content_type,
)
from custom_components.uconnect.pyuconnect.api import _owner_names, _redact
from custom_components.uconnect.pyuconnect.client import _ms_timestamp, convert, sg_num

from .conftest import VIN
from .test_command_safety import setup
from .test_frontend import PNG, FakeResponse, fetch, image_entity
from .test_pyuconnect import logged_in_api, response


def commanded(mock_client) -> list[str]:
    return [call.args[1].name for call in mock_client.command_verify.call_args_list]


# --- who may call the actions -------------------------------------------------


async def call_lights_horn(hass, context=None):
    await hass.services.async_call(
        DOMAIN, "lights_horn", {}, blocking=True, context=context
    )


async def test_read_only_user_may_not_command_the_car(
    hass, config_entry, mock_client, hass_read_only_user
):
    await setup(hass, config_entry)
    with pytest.raises(Unauthorized):
        await call_lights_horn(hass, Context(user_id=hass_read_only_user.id))
    assert commanded(mock_client) == []


async def test_read_only_user_may_not_change_the_charge_schedule(
    hass, config_entry, mock_client, hass_read_only_user
):
    await setup(hass, config_entry)
    context = Context(user_id=hass_read_only_user.id)
    with (
        patch.object(
            type(hass.config_entries.async_entries(DOMAIN)[0].runtime_data),
            "async_set_emea_charge_schedule",
        ) as slot,
        patch.object(
            type(hass.config_entries.async_entries(DOMAIN)[0].runtime_data),
            "async_set_charge_schedule",
        ) as schedule,
    ):
        with pytest.raises(Unauthorized):
            await hass.services.async_call(
                DOMAIN,
                "set_charge_schedule_slot",
                {"slot": 1, "enabled": False},
                blocking=True,
                context=context,
            )
        with pytest.raises(Unauthorized):
            await hass.services.async_call(
                DOMAIN,
                "set_charge_schedule",
                {"schedule": {}},
                blocking=True,
                context=context,
            )
    slot.assert_not_called()
    schedule.assert_not_called()


async def test_read_only_user_may_not_refresh(
    hass, config_entry, mock_client, hass_read_only_user
):
    await setup(hass, config_entry)
    before = mock_client.refresh.call_count
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN,
            "update",
            {},
            blocking=True,
            context=Context(user_id=hass_read_only_user.id),
        )
    assert mock_client.refresh.call_count == before


async def test_admin_and_automations_may_command(
    hass, config_entry, mock_client, hass_admin_user
):
    await setup(hass, config_entry)
    await call_lights_horn(hass, Context(user_id=hass_admin_user.id))
    # No user, as from an automation
    await call_lights_horn(hass)
    assert commanded(mock_client) == ["HBLF", "HBLF"]


async def test_user_allowed_to_control_may_command(hass, config_entry, mock_client):
    await setup(hass, config_entry)
    user = MockUser().add_to_hass(hass)
    user.mock_policy({"entities": {"all": True}})
    await call_lights_horn(hass, Context(user_id=user.id))
    assert commanded(mock_client) == ["HBLF"]


async def test_user_allowed_to_read_only_some_entities(
    hass, config_entry, mock_client
):
    await setup(hass, config_entry)
    user = MockUser().add_to_hass(hass)
    lock = next(
        e.entity_id
        for e in hass.data["entity_registry"].entities.values()
        if e.unique_id == f"{DOMAIN}_{VIN}_lock_doors"
    )
    # Control of every entity of the car but one is not enough
    user.mock_policy(
        {
            "entities": {
                "all": {"read": True, "control": True},
                "entity_ids": {lock: {"read": True, "control": False}},
            }
        }
    )
    with pytest.raises(Unauthorized):
        await call_lights_horn(hass, Context(user_id=user.id))
    assert commanded(mock_client) == []


async def test_unknown_user_is_refused(hass, config_entry, mock_client):
    await setup(hass, config_entry)
    with pytest.raises(UnknownUser):
        await call_lights_horn(hass, Context(user_id="gone"))
    assert commanded(mock_client) == []


# --- the vehicle picture ------------------------------------------------------


StreamedResponse = FakeResponse


async def test_image_above_the_limit_is_refused(hass):
    big = PNG + b"x" * MAX_IMAGE_BYTES
    _, _, data = await fetch(hass, [StreamedResponse(200, big, "image/png")])
    assert data is None


async def test_image_announced_above_the_limit_is_not_read(hass):
    response_ = StreamedResponse(
        200, PNG, "image/png", content_length=MAX_IMAGE_BYTES + 1
    )
    _, _, data = await fetch(hass, [response_])
    assert data is None


async def test_image_at_the_limit_is_taken(hass):
    exact = PNG + b"x" * (MAX_IMAGE_BYTES - len(PNG))
    _, _, data = await fetch(hass, [StreamedResponse(200, exact, "image/png")])
    assert data == exact


async def test_svg_is_never_served_as_svg(hass):
    svg = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
    entity, _, data = await fetch(hass, [StreamedResponse(200, svg, "image/svg+xml")])
    assert data == svg
    assert entity._attr_content_type == "image/png"


async def test_raster_type_from_the_server_is_kept(hass):
    entity, _, _ = await fetch(hass, [StreamedResponse(200, PNG, "image/gif")])
    assert entity._attr_content_type == "image/gif"


def test_gif_is_sniffed():
    assert _sniff_content_type(b"GIF89a....") == "image/gif"
    assert _sniff_content_type(b"<svg") == "image/png"


async def test_oversized_cache_file_is_not_served(hass, tmp_path: Path):
    entity = image_entity(hass)
    entity._cache_path = tmp_path / "car.img"
    entity._cache_path.write_bytes(PNG + b"x" * MAX_IMAGE_BYTES)
    assert entity._read_cache() is None
    entity._cache_path.write_bytes(PNG)
    assert entity._read_cache() == PNG


@pytest.mark.parametrize(
    ("vin", "plain"),
    [
        (VIN, True),
        ("../../configuration", False),
        ("ABC/DEF", False),
        ("ABC\\DEF", False),
        ("ÄBC", False),
        ("", False),
        (None, False),
    ],
)
def test_only_plain_vins_name_cache_files(vin, plain):
    assert _plain_vin(vin) is plain


async def test_vehicle_with_odd_vin_gets_no_image(
    hass, config_entry, mock_client, vehicle
):
    vehicle.vin = "../../evil"
    vehicle.image_url = "https://example.invalid/a.png"
    with patch.object(UconnectVehicleImage, "__init__") as init:
        from custom_components.uconnect import image

        added = []
        config_entry.runtime_data = type(
            "C", (), {"client": mock_client, "async_run": None}
        )()
        mock_client.get_vehicles.return_value = {vehicle.vin: vehicle}
        await image.async_setup_entry(hass, config_entry, added.extend)
    init.assert_not_called()
    assert added == []


# --- the debug log ------------------------------------------------------------

NOTIFICATION = (
    '{"notification":{"context":{"brandMarketingName":"FIAT","firstName":"Kai",'
    '"model":"500","nickname":"Flitzer"},"data":{"vehicleLocation":'
    '{"positionLatitude":52.37,"positionLongitude":"9.73","positionAltitude":55}},'
    '"body":"Hallo Kai, der Standort deines Kaiserwagens"}}'
)


def test_names_and_positions_are_removed():
    text = _redact(NOTIFICATION, names=_owner_names(NOTIFICATION))
    assert "Kai," not in text and "Hallo *," in text
    # Only whole words
    assert "Kaiserwagens" in text
    assert "Flitzer" not in text
    assert "52.37" not in text and "9.73" not in text
    # Other fields stay readable
    assert '"brandMarketingName":"FIAT"' in text
    assert '"positionAltitude":55' in text


@pytest.mark.parametrize("ensure_ascii", [True, False])
@pytest.mark.parametrize(
    ("first", "body", "kept"),
    [
        # After a line break or tab, which JSON writes as \n and \t
        ("Kai", "Gute Fahrt!\nKai", "Gute Fahrt!"),
        ("Kai", "Wo ist\tKai", "Wo ist"),
        # After a quote mark that JSON may write as „
        ("Kai", "Hallo „Kai“", "Hallo"),
        # A name JSON may write with escapes
        ("Jörg", "Hallo Jörg, dein Auto", "dein Auto"),
        # A part of a name of several words
        ("Anna Maria", "Hallo Anna, dein Auto", "dein Auto"),
    ],
)
def test_names_are_found_however_json_writes_them(first, body, kept, ensure_ascii):
    import json

    raw = json.dumps({"firstName": first, "body": body}, ensure_ascii=ensure_ascii)
    text = _redact(raw, names=_owner_names(raw))
    decoded = json.loads(text)
    assert decoded["firstName"] == "<redacted>"
    for part in first.split():
        assert part not in decoded["body"]
    assert kept in decoded["body"]


def test_personal_fields_with_escaped_quotes():
    text = _redact('{"licensePlate":"H-\\"AB\\" 1","city":"Hannover","x":1}')
    assert "AB" not in text and "Hannover" not in text
    assert '"x":1' in text


@pytest.mark.parametrize("shift", range(0, 40))
def test_value_cut_by_the_log_limit_is_not_logged(caplog, shift):
    import logging

    api = logged_in_api()
    item = (
        '{"context":{"firstName":"Kai","nickname":"Flitzer",'
        '"street":"Musterstrasse 12"},"body":"Hallo Kai, dein Auto"}'
    )
    r = response(200, {})
    r._content = ('{"pad":"' + "x" * shift + '","items":[' + ",".join([item] * 60) + "]}").encode()
    with caplog.at_level(logging.DEBUG, logger="custom_components.uconnect.pyuconnect.api"):
        api._log_response("test", r)
    for leak in ("Ka", "Flitz", "Muster", "Hallo K"):
        assert leak not in caplog.text.replace("Kai", "")
        assert "Kai" not in caplog.text


def test_logged_answer_has_no_name_even_past_the_cut(caplog):
    api = logged_in_api()
    # The name field comes after the part that is logged, its text before
    body = '"' + "Hallo Kai " + "x" * 4100 + '"'
    r = response(200, {})
    r._content = ('{"body":' + body + ',"firstName":"Kai"}').encode()
    import logging

    with caplog.at_level(logging.DEBUG, logger="custom_components.uconnect.pyuconnect.api"):
        api._log_response("test", r)
    assert "Kai" not in caplog.text
    assert "Hallo *" in caplog.text


# --- numbers that are none ----------------------------------------------------


@pytest.mark.parametrize("value", ["NaN", "nan", "inf", "-Infinity", float("nan"), float("inf")])
def test_non_finite_numbers_are_missing(value):
    assert convert(value) is None
    assert sg_num({"a": value}, "a") is None


def test_finite_numbers_are_kept():
    assert convert("12.5") == 12.5
    assert convert("7") == 7
    assert convert(3.0) == 3.0
    assert convert("NA") == "NA"


@pytest.mark.parametrize("value", ["soon", "NaN", 1e30, None, {"x": 1}])
def test_odd_report_times_do_not_fail(value):
    assert _ms_timestamp(convert(value)) is None


async def test_report_sensors_survive_an_unreadable_time(
    hass, config_entry, mock_client
):
    from homeassistant.helpers import entity_registry as er

    from .test_hardening_integration import _vhr

    await setup(hass, config_entry)
    coordinator = config_entry.runtime_data
    registry = er.async_get(hass)

    coordinator.vhr_data[VIN] = _vhr({})
    coordinator.maintenance_data[VIN] = {
        "serviceHistory": [{"date": 1795781531735, "mileage": 1}]
    }
    coordinator.async_update_listeners()
    await hass.async_block_till_done()
    vhr = registry.async_get_entity_id("sensor", DOMAIN, f"{DOMAIN}_{VIN}_vhr")
    service = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{DOMAIN}_{VIN}_maintenance"
    )
    assert vhr and service
    assert hass.states.get(vhr).state == "2026-11-27T12:12:11+00:00"
    assert hass.states.get(service).state == "2026-11-27T12:12:11+00:00"

    coordinator.vhr_data[VIN]["reportCard"]["timestamp"] = "soon"
    coordinator.maintenance_data[VIN]["serviceHistory"][0]["date"] = "NaN"
    coordinator.async_update_listeners()
    await hass.async_block_till_done()
    assert hass.states.get(vhr).state == "unknown"
    assert hass.states.get(service).state == "unknown"


async def test_vehicle_without_entities_is_left_to_administrators(
    hass, config_entry, mock_client
):
    from homeassistant.helpers import entity_registry as er

    await setup(hass, config_entry)
    registry = er.async_get(hass)
    for entry in list(registry.entities.values()):
        if entry.config_entry_id == config_entry.entry_id:
            registry.async_remove(entry.entity_id)
    await hass.async_block_till_done()
    user = MockUser().add_to_hass(hass)
    user.mock_policy({"entities": {"all": True}})
    with pytest.raises(Unauthorized):
        await call_lights_horn(hass, Context(user_id=user.id))
    assert commanded(mock_client) == []
