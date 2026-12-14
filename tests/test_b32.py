"""Tests for b32 (from upstream issue #159): no automatic wake-up on charge
data carried over from an earlier poll, the VIN shortened in the log and in
error messages, the picture URL checked, and account ids left out of the
debug log."""

from __future__ import annotations

import logging
from unittest.mock import patch

import pytest
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.util import dt as dt_util

from custom_components.uconnect.const import DOMAIN, masked_vin
from custom_components.uconnect.image import _safe_image_url, _sniff_content_type
from custom_components.uconnect.pyuconnect.api import _redact
from custom_components.uconnect.pyuconnect.client import STATUS_BLOCK_MAX_AGE

from .conftest import VIN, load_fixture
from .test_command_safety import entity_id
from .test_frontend import PNG, FakeResponse, FakeSession, image_entity
from .test_pyuconnect_hardening import make_client
from .test_wake_guard import at, new_guard
from .test_wakeups import (
    charging_car,
    deep_refreshes,
    run_for,
    setup,
    stop_charging,
)


# --- the library tells whether the charge data came with the last poll ---------


def test_charge_data_is_fresh_only_when_it_came_with_the_poll():
    full = load_fixture("status_500e.json")
    charging = {**full, "evInfo": {**full["evInfo"]}}
    charging["evInfo"]["battery"] = {
        **full["evInfo"]["battery"],
        "chargingStatus": "CHARGING",
        "plugInStatus": True,
    }
    client = make_client(
        [charging, {}, {"vehicleInfo": full["vehicleInfo"]}, charging]
    )

    client.refresh()
    vehicle = client.vehicles[VIN]
    assert vehicle.ev_info_fresh is True
    assert vehicle.charging is True

    # Both status endpoints failed: the charge data is carried over, charging
    # included, but marked as not fresh
    client.refresh()
    assert vehicle.charging is True
    assert vehicle.ev_info_fresh is False

    # An answer without the charge data in it is no fresher
    client.refresh()
    assert vehicle.charging is True
    assert vehicle.ev_info_fresh is False

    client.refresh()
    assert vehicle.ev_info_fresh is True


def test_charge_data_stays_fresh_while_the_next_poll_waits():
    """The checks before an automatic wake-up run on the event loop while a
    poll may be waiting for the cloud: they must see the last poll's state,
    not a flag cleared for the duration of the request."""
    full = load_fixture("status_500e.json")
    seen = []
    client = None

    def answer(vin):
        if client.vehicles.get(VIN) is not None:
            seen.append(client.vehicles[VIN].ev_info_fresh)
        return full

    client = make_client(answer)
    client.refresh()
    client.refresh()
    # The first poll found nothing yet; during the second one the first
    # one's charge data still counts
    assert seen == [False, True]
    assert client.vehicles[VIN].ev_info_fresh is True


def test_vehicle_without_detailed_status_still_loads():
    """A vehicle that never had a v3/v4 status stays in the account and its
    poll still works, it is only never woken automatically."""
    client = make_client([{}, {}, {}])
    for _ in range(3):
        client.refresh()
    vehicle = client.vehicles[VIN]
    assert vehicle.ev_info_fresh is False
    assert vehicle.charging is None
    # The remote status and the location still come in
    assert vehicle.door_driver_locked is True
    assert vehicle.location is not None


def test_carried_charge_data_stays_stale_until_it_expires():
    full = load_fixture("status_500e.json")
    client = make_client([full, {}])
    clock = [1000.0]
    with patch(
        "custom_components.uconnect.pyuconnect.client.monotonic", lambda: clock[0]
    ):
        client.refresh()
        clock[0] += STATUS_BLOCK_MAX_AGE - 10
        client.refresh()
    vehicle = client.vehicles[VIN]
    assert vehicle.ev_info_fresh is False
    assert vehicle.state_of_charge is not None


# --- no automatic deep refresh on carried charge data -------------------------


async def test_charge_start_refresh_waits_for_fresh_charge_data(
    hass, freezer, config_entry, mock_client, vehicle
):
    charging_car(mock_client, vehicle)
    # Both status endpoints failing since: charging=True is carried over
    vehicle.ev_info_fresh = False
    await setup(hass, config_entry, 30)
    await run_for(hass, freezer, 60)
    assert deep_refreshes(mock_client) == 0

    # The cloud answers with charge data again
    vehicle.ev_info_fresh = True
    vehicle.timestamp_ev_info = dt_util.utcnow()
    await run_for(hass, freezer, 20)
    assert deep_refreshes(mock_client) >= 1


async def test_refreshes_during_a_charge_stop_when_the_status_fails(
    hass, freezer, config_entry, mock_client, vehicle
):
    charging_car(mock_client, vehicle)
    await setup(hass, config_entry, 30)
    await run_for(hass, freezer, 45)
    before = deep_refreshes(mock_client)
    assert before >= 1

    # From now on the status endpoints answer 502, the last charge data is
    # carried over and still says charging
    vehicle.ev_info_fresh = False
    await run_for(hass, freezer, 4 * 60, every=5.01)
    assert deep_refreshes(mock_client) == before


async def test_no_refresh_after_a_stop_without_fresh_charge_data(
    hass, freezer, config_entry, mock_client, vehicle
):
    charging_car(mock_client, vehicle)
    await setup(hass, config_entry, 30)
    await run_for(hass, freezer, 10)
    before = deep_refreshes(mock_client)

    await stop_charging(hass, freezer, vehicle)
    # The status endpoints fail before the refresh after the stop is due
    vehicle.ev_info_fresh = False
    await run_for(hass, freezer, 30)
    assert deep_refreshes(mock_client) == before


async def test_stale_charge_data_leaves_the_entities_available(
    hass, freezer, config_entry, mock_client, vehicle
):
    vehicle.ev_info_fresh = False
    await setup(hass, config_entry, 30)
    await run_for(hass, freezer, 30, every=5.01)
    for platform, key in (
        ("sensor", "extrapolated_soc"),
        ("sensor", "state_of_charge"),
        ("lock", "lock_doors"),
    ):
        eid = entity_id(hass, platform, key)
        if eid is None:
            continue
        assert hass.states.get(eid).state != "unavailable", eid


# --- the VIN is shortened in the log and in error messages ---------------------


def test_masked_vin():
    assert masked_vin(VIN) == "…" + VIN[-4:]
    assert masked_vin(None) == "?"
    assert masked_vin("") == "?"


def own_log(caplog) -> str:
    return "\n".join(
        r.getMessage()
        for r in caplog.records
        if r.name.startswith("custom_components.uconnect")
    )


async def test_failed_lock_logs_no_vin(hass, freezer, config_entry, mock_client, caplog):
    await setup(hass, config_entry, 0)
    lock = entity_id(hass, "lock", "lock_doors")
    coordinator = config_entry.runtime_data
    with (
        caplog.at_level(logging.DEBUG),
        patch.object(coordinator, "async_command", side_effect=RuntimeError("boom")),
        pytest.raises(HomeAssistantError),
    ):
        await hass.services.async_call(
            "lock", "lock", {"entity_id": lock}, blocking=True
        )
    log = own_log(caplog)
    assert "Failed to lock" in log
    assert VIN not in log and VIN[-4:] in log


async def test_unsupported_action_message_has_no_vin(hass, config_entry, mock_client):
    await setup(hass, config_entry, 0)
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(DOMAIN, "engine_on", {}, blocking=True)
    assert "not supported" in str(err.value)
    assert VIN not in str(err.value) and VIN[-4:] in str(err.value)


async def test_failed_deep_refresh_logs_no_vin(
    hass, freezer, config_entry, mock_client, vehicle, caplog
):
    charging_car(mock_client, vehicle)
    mock_client.command_verify.side_effect = RuntimeError("refused")
    with caplog.at_level(logging.DEBUG):
        await setup(hass, config_entry, 30)
        await run_for(hass, freezer, 30)
    log = own_log(caplog)
    assert "Deep refresh failed for" in log
    assert VIN not in log and VIN[-4:] in log


async def test_wake_history_warnings_log_no_vin(hass, caplog):
    guard = await new_guard(hass)
    guard.record_command(VIN, "DEEPREFRESH", at(36 * 60))
    with caplog.at_level(logging.WARNING):
        guard.auto_refreshes_last_day(VIN, at(0))
    log = own_log(caplog)
    assert "dated more than a day ahead" in log
    assert VIN not in log and VIN[-4:] in log


# --- the vehicle picture -------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "safe"),
    [
        ("https://cdn.example.com/car.png", True),
        ("HTTPS://cdn.example.com:8443/car.png?x=1", True),
        ("http://cdn.example.com/car.png", False),
        ("ftp://cdn.example.com/car.png", False),
        ("https://192.168.1.1/car.png", False),
        ("https://127.0.0.1:8123/api/states", False),
        ("https://[::1]/car.png", False),
        ("https://[fe80::1]/car.png", False),
        ("https://2130706433/car.png", False),
        ("https://0x7f.1/car.png", False),
        ("https://10.0.0.1./car.png", False),
        ("https://localhost/car.png", False),
        ("https://homeassistant.localhost/car.png", False),
        ("https:///car.png", False),
        ("https://user@/car.png", False),
        ("https://[bad/car.png", False),
        # Spellings the resolver takes for an address: full-width digits and
        # dots, an ideographic full stop
        ("https://\uff11\uff12\uff17\uff0e\uff10\uff0e\uff10\uff0e\uff11/x", False),
        ("https://127\u30020\u30020\u30021/x", False),
        ("https://localhost./car.png", False),
        # A host name in another script is a host name
        ("https://b\u00fccher.example/car.png", True),
        ("", False),
        (None, False),
    ],
)
def test_only_https_to_a_host_name(url, safe):
    assert _safe_image_url(url) is safe


class Redirect(FakeResponse):
    def __init__(self, location: str | None, status: int = 302):
        super().__init__(status)
        self.headers = {"Location": location} if location is not None else {}


class Served(FakeResponse):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.headers = {}


async def fetch_from(hass, url, responses):
    session = FakeSession(responses)
    entity = image_entity(hass)
    with patch(
        "custom_components.uconnect.image.async_get_clientsession", return_value=session
    ):
        data = await entity._fetch_image(url)
    return entity, session, data


async def test_unsafe_url_is_not_requested(hass):
    _, session, data = await fetch_from(
        hass, "http://192.168.1.1/car.png", [Served(200, PNG, "image/png")]
    )
    assert data is None
    assert session.urls == []


@pytest.mark.parametrize(
    "where",
    [
        "http://cdn.example.com/car.png",
        "https://192.168.1.20/car.png",
        "https://localhost/car.png",
        None,
    ],
)
async def test_redirect_to_an_unsafe_url_is_not_followed(hass, where):
    _, session, data = await fetch_from(
        hass,
        "https://cdn.example.com/car.png",
        [Redirect(where), Served(200, PNG, "image/png")],
    )
    assert data is None
    # Nothing was sent where the redirect pointed
    assert session.urls == ["https://cdn.example.com/car.png"]


async def test_unsafe_hop_in_between_is_not_followed(hass):
    _, session, data = await fetch_from(
        hass,
        "https://cdn.example.com/car.png",
        [
            Redirect("https://cdn2.example.com/bounce", 301),
            Redirect("https://10.0.0.5/final.png", 307),
            Served(200, PNG, "image/png"),
        ],
    )
    assert data is None
    assert session.urls == [
        "https://cdn.example.com/car.png",
        "https://cdn2.example.com/bounce",
    ]


async def test_redirect_to_another_https_host_is_followed(hass):
    _, session, data = await fetch_from(
        hass,
        "https://cdn.example.com/car.png",
        [Redirect("https://images.other-cdn.example/car.png"), Served(200, PNG, "image/png")],
    )
    assert data == PNG
    assert session.urls[-1] == "https://images.other-cdn.example/car.png"


async def test_relative_redirect_is_followed_on_the_same_host(hass):
    _, session, data = await fetch_from(
        hass,
        "https://cdn.example.com/a/car.png",
        [Redirect("/b/car.png", 303), Served(200, PNG, "image/png")],
    )
    assert data == PNG
    assert session.urls[-1] == "https://cdn.example.com/b/car.png"


async def test_redirect_loop_ends(hass):
    from custom_components.uconnect.image import MAX_IMAGE_REDIRECTS

    hops = [Redirect(f"https://cdn.example.com/{n}") for n in range(MAX_IMAGE_REDIRECTS + 1)]
    _, session, data = await fetch_from(hass, "https://cdn.example.com/car.png", hops)
    assert data is None
    assert len(session.urls) == MAX_IMAGE_REDIRECTS + 1


async def test_cache_errors_name_no_vin(hass, tmp_path, caplog):
    entity = image_entity(hass)
    # A directory where the file should be: reading and writing it fail
    entity._cache_path = tmp_path / f"{VIN}.img"
    entity._cache_path.mkdir()
    entity._url_path = tmp_path / f"{VIN}.url"
    with caplog.at_level(logging.WARNING):
        entity._write_cache(PNG, "https://cdn.example.com/car.png")
        assert entity._read_cache() is None
    log = own_log(caplog)
    assert "Cannot write the cached image" in log
    assert VIN not in log and VIN[-4:] in log


@pytest.mark.parametrize(
    "body",
    [
        b"<html><body>Access denied</body></html>",
        b'<svg xmlns="http://www.w3.org/2000/svg"></svg>',
        b"",
    ],
)
async def test_unknown_bytes_are_not_served(hass, body):
    _, _, data = await fetch_from(
        hass, "https://cdn.example.com/car.png", [FakeResponse(200, body, "image/png")]
    )
    assert data is None
    assert _sniff_content_type(body) is None


async def test_unknown_cache_file_is_not_served(hass, tmp_path):
    entity = image_entity(hass)
    entity._cache_path = tmp_path / "car.img"
    entity._cache_path.write_bytes(b"<html>")
    assert entity._read_cache() is None


# --- account ids in the debug log ----------------------------------------------


def test_user_id_and_other_addresses_are_removed():
    text = _redact(
        '{"userId":"a1b2c3","email":"second.driver@example.org",'
        '"owner":{"userId":12345,"email":"me@example.com"},"emailVerified":true}',
        "me@example.com",
    )
    assert "a1b2c3" not in text and "12345" not in text
    assert "second.driver" not in text and "me@example.com" not in text
    assert '"userId":"<redacted>"' in text
    assert '"emailVerified":true' in text


def test_failed_status_read_is_not_fresh():
    """A status read that raises leaves no fresh charge data behind, also not
    the flag of the poll before."""
    import requests

    full = load_fixture("status_500e.json")
    error = requests.HTTPError("HTTP 500")
    error.response = requests.Response()
    error.response.status_code = 500
    client = make_client([full, error])
    client.refresh()
    vehicle = client.vehicles[VIN]
    assert vehicle.ev_info_fresh is True
    with pytest.raises(requests.HTTPError):
        client.refresh()
    assert vehicle.ev_info_fresh is False


async def test_wake_history_clock_warning_logs_no_vin(hass, caplog):
    from custom_components.uconnect.wake_guard import WakeRecord

    clock = [1000.0]
    with patch("custom_components.uconnect.wake_guard.monotonic", lambda: clock[0]):
        guard = await new_guard(hass)
        guard._vehicle(VIN, at(36 * 60)).wakes.append(
            WakeRecord(at(36 * 60), "DEEPREFRESH", True)
        )
        guard.auto_refreshes_last_day(VIN, at(0))
        # The clock jumps half a day: the wake-up set aside was dated wrong
        clock[0] += 60
        with caplog.at_level(logging.WARNING):
            guard.auto_refreshes_last_day(VIN, at(13 * 60))
    log = own_log(caplog)
    assert "the clock was wrong" in log
    assert VIN not in log and VIN[-4:] in log


async def test_failed_cache_write_fetches_again(hass, tmp_path):
    """A picture that could not be cached is fetched again on the next view,
    not replaced by an older file left on disk."""
    old = PNG + b"old"
    new = PNG + b"new"
    entity = image_entity(hass)
    entity._cache_path = tmp_path / f"{VIN}.img"
    entity._url_path = tmp_path / f"{VIN}.url"
    entity._cache_path.write_bytes(old)
    entity._url_path.write_text("https://cdn.example.com/old.png")
    entity._cached_url = "https://cdn.example.com/old.png"
    entity._image_url = "https://cdn.example.com/new.png"
    entity._failed_at = None

    fetches = []

    async def fetch(url):
        fetches.append(url)
        return new

    def refuse(self, *args, **kwargs):
        raise PermissionError(13, "Permission denied")

    with (
        patch.object(entity, "_fetch_image", side_effect=fetch),
        patch("pathlib.Path.write_bytes", refuse),
    ):
        assert await entity.async_image() == new
        assert await entity.async_image() == new
    assert len(fetches) == 2
    assert entity._cached_url is None
