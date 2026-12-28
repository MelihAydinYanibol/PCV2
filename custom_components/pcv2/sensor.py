"""Sensors for every TV and every kid that PCV2 knows."""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorEntityDescription, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTime
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .coordinator import Pcv2Coordinator

NOBODY = "nobody"


@dataclass(frozen=True, kw_only=True)
class Pcv2Description(SensorEntityDescription):
    value: Callable[[dict], Any]
    attributes: Callable[[dict, list], dict] = field(default=lambda item, logins: {})


def _time(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _minutes(seconds: int | None) -> int | None:
    return None if seconds is None else seconds // 60


MINUTES = {
    "device_class": SensorDeviceClass.DURATION,
    "native_unit_of_measurement": UnitOfTime.MINUTES,
    "state_class": SensorStateClass.MEASUREMENT,
}

TV = (
    Pcv2Description(
        key="user", translation_key="user", icon="mdi:account-eye",
        value=lambda tv: tv["user"] or NOBODY,
        attributes=lambda tv, _: {"watching": tv["watching"], "kid": tv["kid"], "app": tv["app"], "signed_in_at": _time(tv["signed_in_at"])},
    ),
    Pcv2Description(
        key="watched", translation_key="watched", icon="mdi:television-play", **MINUTES,
        value=lambda tv: _minutes(tv["watched_seconds"]),
    ),
    Pcv2Description(
        key="last_login", translation_key="last_login", icon="mdi:login",
        value=lambda tv: tv["last_login"]["user"],
        attributes=lambda tv, logins: {"at": _time(tv["last_login"]["at"]), "recent": [
            {k: x[k] for k in ("user", "at", "until", "watched_seconds")} for x in logins if x["device"] == tv["device"]][:10]},
    ),
    Pcv2Description(
        key="last_login_at", translation_key="last_login_at", icon="mdi:clock-outline", device_class=SensorDeviceClass.TIMESTAMP,
        value=lambda tv: _time(tv["last_login"]["at"]),
        attributes=lambda tv, _: {"user": tv["last_login"]["user"]},
    ),
)

KID = (
    Pcv2Description(
        key="time_left", translation_key="time_left", icon="mdi:timer-sand", **MINUTES,
        value=lambda kid: _minutes(kid["remaining_seconds"]),
        attributes=lambda kid, _: {"allowed": kid["allowed"], "reason": kid["reason"], "unlimited": kid["remaining_seconds"] is None},
    ),
    Pcv2Description(
        key="used_today", translation_key="used_today", icon="mdi:television", **MINUTES,
        value=lambda kid: _minutes(kid["used_seconds"]),
    ),
)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, add: AddEntitiesCallback) -> None:
    coordinator: Pcv2Coordinator = entry.runtime_data
    known: set[tuple[str, str]] = set()

    @callback
    def add_new() -> None:
        """TVs and kids that appear later get their sensors without a restart."""
        found = {(group, name) for group in ("tvs", "kids") for name in coordinator.data[group]}
        add(
            Pcv2Sensor(coordinator, group, name, description)
            for group, name in sorted(found - known)
            for description in (TV if group == "tvs" else KID)
        )
        known.update(found)

    add_new()
    entry.async_on_unload(coordinator.async_add_listener(add_new))


class Pcv2Sensor(CoordinatorEntity[Pcv2Coordinator], SensorEntity):
    _attr_has_entity_name = True
    _unrecorded_attributes = frozenset({"recent"})
    entity_description: Pcv2Description

    def __init__(self, coordinator: Pcv2Coordinator, group: str, name: str, description: Pcv2Description) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._group, self._name = group, name
        entry = coordinator.config_entry
        device = f"{entry.entry_id}_{'tv' if group == 'tvs' else 'kid'}_{name}"
        self._attr_unique_id = f"{device}_{description.key}"
        self._attr_device_info = DeviceInfo(
            identifiers={("pcv2", device)}, name=name, manufacturer="PCV2", model="TV" if group == "tvs" else "Kid",
            entry_type=DeviceEntryType.SERVICE,
        )

    @property
    def _item(self) -> dict | None:
        return self.coordinator.data[self._group].get(self._name)

    @property
    def available(self) -> bool:
        return super().available and self._item is not None

    @property
    def native_value(self) -> Any:
        return self.entity_description.value(self._item) if self._item else None

    @property
    def extra_state_attributes(self) -> dict | None:
        return self.entity_description.attributes(self._item, self.coordinator.data["logins"]) if self._item else None
