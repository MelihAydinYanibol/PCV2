"""Reads GET /api/tv/overview from the PCV2 server."""

from datetime import timedelta
import logging

from aiohttp import ClientError, ClientSession, ClientTimeout

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_TOKEN, CONF_URL
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

_LOGGER = logging.getLogger(__name__)


class Pcv2Error(Exception):
    """The message is one of the error keys in strings.json."""


async def fetch(session: ClientSession, url: str, token: str) -> dict:
    """What the TVs and kids are doing right now."""
    try:
        # The token must never follow a redirect to somewhere else
        async with session.get(
            f"{url}/api/tv/overview", headers={"Authorization": f"Bearer {token}"},
            allow_redirects=False, timeout=ClientTimeout(total=10),
        ) as response:
            if response.status in (401, 403):
                raise Pcv2Error("invalid_auth")
            if response.status != 200:
                raise Pcv2Error("not_pcv2")
            data = (await response.json())["data"]
            return {"tvs": {tv["device"]: tv for tv in data["tvs"]}, "kids": {k["name"]: k for k in data["kids"]}, "logins": data["logins"]}
    except (ClientError, TimeoutError) as error:
        raise Pcv2Error("cannot_connect") from error
    except (KeyError, TypeError, ValueError) as error:
        raise Pcv2Error("not_pcv2") from error


class Pcv2Coordinator(DataUpdateCoordinator[dict]):
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, _LOGGER, config_entry=entry, name="PCV2", update_interval=timedelta(seconds=30))

    async def _async_update_data(self) -> dict:
        data = self.config_entry.data
        try:
            return await fetch(async_get_clientsession(self.hass), data[CONF_URL], data[CONF_TOKEN])
        except Pcv2Error as error:
            raise UpdateFailed(f"PCV2 at {data[CONF_URL]}: {error}") from error
