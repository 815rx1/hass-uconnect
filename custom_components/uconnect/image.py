"""Image platform for Uconnect integration."""

from __future__ import annotations

import asyncio
from datetime import timedelta
import ipaddress
import logging
from pathlib import Path

import aiohttp
import yarl

from homeassistant.components.image import ImageEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from .pyuconnect.client import Vehicle

from .const import DOMAIN, masked_vin
from .coordinator import UconnectDataUpdateCoordinator
from .entity import UconnectEntity, was_added

_LOGGER = logging.getLogger(__name__)

CACHE_DIR = ".storage/uconnect"
IMAGE_RETRY_AFTER = timedelta(hours=1)
# Home Assistant gives up on an image after 10 s and cancels the download, so
# the cached image and the retry pause above would never apply. Both header
# sets together stay below that.
IMAGE_FETCH_TIMEOUT = 8

# The image CDNs are fronted by Akamai, which rejects some User-Agents with a
# 403: the Ram one blocks non-browser agents (#116), the Fiat one blocks the
# browser agent (#127). Each set of headers is tried until one is accepted,
# the empty one sending the default Home Assistant User-Agent.
BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "image/avif,image/webp,image/png,image/*,*/*",
}
FETCH_HEADERS: tuple[dict[str, str], ...] = (BROWSER_HEADERS, {})

# The pictures are a few hundred kilobytes. Larger ones are refused rather
# than held in memory: the URL and what it serves are not under our control
MAX_IMAGE_BYTES = 10 * 1024 * 1024

# The types a picture is served with as the server sent them, others are
# taken from the file itself. An SVG can hold script, which would run on Home
# Assistant's origin when the picture is opened
RASTER_TYPES = frozenset(
    {"image/avif", "image/gif", "image/jpeg", "image/png", "image/webp"}
)

# Redirects are followed here rather than by aiohttp, so where each one
# points is checked before anything is sent there
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
MAX_IMAGE_REDIRECTS = 5


def _redirect_target(current: str, location: str | None) -> str | None:
    """The URL a redirect from current points to, None if it names none"""

    if not location:
        return None
    try:
        return str(yarl.URL(current).join(yarl.URL(location)))
    except (ValueError, UnicodeError):
        return None


def _sniff_content_type(data: bytes) -> str | None:
    """Return the image type from the first bytes of a file, None if it is
    not one of the raster types."""
    if data.startswith(bytes.fromhex("89504e47")):  # PNG
        return "image/png"
    if data.startswith(bytes.fromhex("ffd8")):  # JPEG
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[4:12] in (b"ftypavif", b"ftypavis"):
        return "image/avif"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    # Anything else, an SVG or a web page among them, is not served at all
    return None


def _safe_image_url(url: object) -> bool:
    """Whether the picture may be fetched from url.

    The URL comes from the cloud and is fetched by Home Assistant, inside the
    home network. Only https to a host name is taken: never plain http, and
    never an address such as 192.168.1.1 or 127.0.0.1, which would point the
    download at a device in the home. Any host name is allowed, the picture
    servers differ between brands and change.
    """

    if not isinstance(url, str):
        return False
    try:
        # Parsed as aiohttp parses it: the host as it goes to the resolver,
        # so a spelling with other dots or full-width digits is seen as the
        # address it stands for
        parts = yarl.URL(url.strip())
        host = parts.raw_host
    except (ValueError, UnicodeError):
        return False
    if (parts.scheme or "").lower() != "https" or not host:
        return False
    host = host.strip("[]").rstrip(".")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return False
    # Spellings of an address that are not dotted quads, like 2130706433 or
    # 0x7f.1, which some resolvers still take. No real top level domain is a
    # number.
    last = host.rsplit(".", 1)[-1].lower()
    if not last or last.isdigit() or last.startswith("0x"):
        return False
    return host.lower() != "localhost" and not host.lower().endswith(".localhost")


def _plain_vin(vin: object) -> bool:
    """Whether a VIN can name a cache file: it comes from the API, and one
    holding a path separator would name a file outside the cache directory"""

    return isinstance(vin, str) and vin.isascii() and vin.isalnum()


PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Uconnect image entities."""
    coordinator: UconnectDataUpdateCoordinator = config_entry.runtime_data

    entities = []
    for vehicle in coordinator.client.get_vehicles().values():
        if not _plain_vin(vehicle.vin):
            _LOGGER.warning("No image for a vehicle with an unexpected VIN")
            continue

        image_url = getattr(vehicle, "image_url", None)

        if not image_url:
            # Try the dedicated image API endpoint
            try:
                result = await coordinator.async_run(
                    coordinator.client.get_vehicle_image, vehicle.vin
                )
                if isinstance(result, dict):
                    items = result.get("items")
                    if isinstance(items, list) and items:
                        image_url = items[0].get("preciseImageURL")
                _LOGGER.debug(
                    "Vehicle image of %s: %s",
                    masked_vin(vehicle.vin),
                    "found" if image_url else "none",
                )
            except Exception as err:
                response = getattr(err, "response", None)
                status = getattr(response, "status_code", None)
                if status in (400, 404):
                    _LOGGER.debug(
                        "Vehicle image unavailable for %s: HTTP %s",
                        masked_vin(vehicle.vin),
                        status,
                    )
                else:
                    _LOGGER.error(
                        "Error calling get_vehicle_image for %s: %s: %s",
                        masked_vin(vehicle.vin),
                        type(err).__name__,
                        err,
                    )

        if image_url or was_added(hass, "image", vehicle.vin, "image"):
            entities.append(
                UconnectVehicleImage(coordinator, vehicle, hass, image_url or "")
            )

    async_add_entities(entities)


async def _read_limited(resp: aiohttp.ClientResponse) -> bytes | None:
    """Read the body, None if it is larger than MAX_IMAGE_BYTES."""

    length = resp.content_length
    if length is not None and length > MAX_IMAGE_BYTES:
        return None
    chunks: list[bytes] = []
    size = 0
    async for chunk in resp.content.iter_chunked(64 * 1024):
        size += len(chunk)
        if size > MAX_IMAGE_BYTES:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


class UconnectVehicleImage(UconnectEntity, ImageEntity):
    """Representation of a Uconnect vehicle image."""

    def __init__(
        self,
        coordinator: UconnectDataUpdateCoordinator,
        vehicle: Vehicle,
        hass: HomeAssistant,
        image_url: str,
    ) -> None:
        """Initialize the image entity."""
        UconnectEntity.__init__(self, coordinator, vehicle)
        ImageEntity.__init__(self, hass)
        self._attr_unique_id = f"{DOMAIN}_{vehicle.vin}_image"
        self._attr_name = f"{vehicle.make} {vehicle.nickname or vehicle.model} Image"
        self._attr_icon = "mdi:car"
        self._image_url = image_url
        cache_dir = Path(hass.config.path(CACHE_DIR))
        self._cache_path = cache_dir / f"{vehicle.vin}.img"
        self._url_path = cache_dir / f"{vehicle.vin}.url"
        self._cached_url: str | None = None
        self._failed_at = None

    async def async_added_to_hass(self) -> None:
        """Restore cached image state on startup."""
        await super().async_added_to_hass()
        cached_url, mtime = await self.hass.async_add_executor_job(
            self._read_cache_info
        )
        # Without a URL at startup, because the image service failed then,
        # the image downloaded before is still shown
        if cached_url and not self._image_url:
            self._image_url = cached_url
        if cached_url and cached_url == self._image_url:
            self._cached_url = cached_url
        # The cached file's age, so a restart is not recorded as a new image
        self._attr_image_last_updated = (
            dt_util.utc_from_timestamp(mtime) if mtime else dt_util.utcnow()
        )

    @callback
    def _handle_coordinator_update(self) -> None:
        """Pick up a changed image URL from the vehicle list."""
        url = getattr(self.vehicle, "image_url", None)
        if url and url != self._image_url:
            self._image_url = url
            self._failed_at = None
            self._attr_image_last_updated = dt_util.utcnow()
        super()._handle_coordinator_update()

    async def async_image(self) -> bytes | None:
        """Return vehicle image bytes, downloading and caching as needed."""
        url = self._image_url
        if not url:
            return None

        # Serve from disk cache if URL matches
        if url == self._cached_url:
            data = await self.hass.async_add_executor_job(self._read_cache)
            if data is not None:
                return data

        # A refused download is not retried on every dashboard view
        if self._failed_at and dt_util.utcnow() - self._failed_at < IMAGE_RETRY_AFTER:
            return await self.hass.async_add_executor_job(self._read_cache)

        # Download and cache
        data = await self._fetch_image(url)
        if data is not None:
            written = await self.hass.async_add_executor_job(
                self._write_cache, data, url
            )
            # Not cached, the picture is fetched again on the next view
            # rather than an older file being served
            self._cached_url = url if written else None
            self._failed_at = None
            return data

        # Fall back to stale cache on download failure
        self._failed_at = dt_util.utcnow()
        return await self.hass.async_add_executor_job(self._read_cache)

    async def _fetch_image(self, url: str) -> bytes | None:
        """Download image from URL."""
        if not _safe_image_url(url):
            _LOGGER.warning(
                "Vehicle image not fetched: only https to a host name is allowed"
            )
            return None
        try:
            session = async_get_clientsession(self.hass)
            async with asyncio.timeout(IMAGE_FETCH_TIMEOUT):
                for headers in FETCH_HEADERS:
                    outcome, data = await self._fetch_with(session, url, headers)
                    if outcome == "forbidden":
                        _LOGGER.debug(
                            "Vehicle image rejected with HTTP 403 for User-Agent %s",
                            headers.get("User-Agent", "default"),
                        )
                        continue
                    return data
        except Exception as err:
            # Not the traceback: the error of a failed connection names the
            # URL, which the cloud chose
            _LOGGER.warning("Error fetching vehicle image: %s", type(err).__name__)
            return None

        _LOGGER.warning("Failed to fetch vehicle image: HTTP 403")
        return None

    async def _fetch_with(
        self, session: aiohttp.ClientSession, url: str, headers: dict[str, str]
    ) -> tuple[str, bytes | None]:
        """Download the picture with one set of headers.

        Returns "forbidden" for a 403, to try the next set, otherwise "done"
        with the picture or None. Redirects are followed here, each one only
        once its target passed the same check as the URL itself: aiohttp would
        send the request first and tell where it went afterwards.
        """

        current = url
        for _ in range(MAX_IMAGE_REDIRECTS + 1):
            async with session.get(
                current,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=30),
                allow_redirects=False,
            ) as resp:
                if resp.status in REDIRECT_STATUSES:
                    target = _redirect_target(current, resp.headers.get("Location"))
                    if target is None or not _safe_image_url(target):
                        _LOGGER.warning(
                            "Vehicle image not fetched: redirected to a URL "
                            "other than https to a host name"
                        )
                        return "done", None
                    current = target
                    continue
                if resp.status == 403:
                    return "forbidden", None
                if resp.status != 200:
                    _LOGGER.warning(
                        "Failed to fetch vehicle image: HTTP %s", resp.status
                    )
                    return "done", None
                data = await _read_limited(resp)
                if data is None:
                    _LOGGER.warning(
                        "Vehicle image larger than %d bytes, not fetched",
                        MAX_IMAGE_BYTES,
                    )
                    return "done", None
                sniffed = _sniff_content_type(data)
                if sniffed is None:
                    _LOGGER.warning(
                        "Vehicle image not taken: not a known picture format"
                    )
                    return "done", None
                # Missing headers are reported as application/octet-stream
                if resp.content_type in RASTER_TYPES:
                    self._attr_content_type = resp.content_type
                else:
                    self._attr_content_type = sniffed
                return "done", data

        _LOGGER.warning(
            "Vehicle image not fetched: more than %d redirects", MAX_IMAGE_REDIRECTS
        )
        return "done", None

    def _cache_error(self, what: str, err: OSError) -> None:
        """Logs a failed access to the cache files. Not the error itself: it
        names the file, whose name is the full VIN."""

        _LOGGER.warning(
            "Cannot %s the cached image of %s: %s",
            what,
            masked_vin(self._cache_path.stem),
            err.strerror or type(err).__name__,
        )

    def _read_cache(self) -> bytes | None:
        """Read cached image from disk."""
        try:
            return self._read_cache_file()
        except OSError as err:
            self._cache_error("read", err)
            return None

    def _read_cache_file(self) -> bytes | None:
        if self._cache_path.is_file():
            # Earlier versions kept a picture of any size
            with self._cache_path.open("rb") as file:
                data = file.read(MAX_IMAGE_BYTES + 1)
            if len(data) > MAX_IMAGE_BYTES:
                return None
            # The content type is only known from a download, so after a
            # restart it is taken from the file itself. Earlier versions
            # kept files of any kind, those are not served.
            sniffed = _sniff_content_type(data)
            if sniffed is None:
                return None
            self._attr_content_type = sniffed
            return data
        return None

    def _read_cache_info(self) -> tuple[str | None, float | None]:
        """Read the URL and modification time of the cached image."""
        try:
            mtime = (
                self._cache_path.stat().st_mtime if self._cache_path.is_file() else None
            )
            return self._read_cached_url(), mtime
        except OSError as err:
            self._cache_error("read", err)
            return None, None

    def _read_cached_url(self) -> str | None:
        """Read the URL of the cached image."""
        if self._url_path.is_file():
            return self._url_path.read_text().strip()
        return None

    def _write_cache(self, data: bytes, url: str) -> bool:
        """Write image and its source URL to disk, whether that worked."""
        try:
            self._cache_path.parent.mkdir(parents=True, exist_ok=True)
            self._cache_path.write_bytes(data)
            self._url_path.write_text(url)
        except OSError as err:
            self._cache_error("write", err)
            # An older or half written file must not be served for this URL
            for path in (self._cache_path, self._url_path):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
            return False
        return True
