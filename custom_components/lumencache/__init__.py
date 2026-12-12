"""LumenCache ReNetA lighting."""
from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import voluptuous as vol
from homeassistant.components.frontend import add_extra_js_url
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, Platform
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse, callback
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store
from pylumencache import (
    AssignGid,
    Category,
    Change,
    DeviceQuery,
    LumenCache,
    NotConnectedError,
    SystemModel,
    UnsupportedError,
    ZoneMembership,
)

from .connection import cache_from
from .const import (
    ATTR_COMMAND,
    ATTR_SYSTEM,
    CONF_ZONES,
    CONNECT_TIMEOUT,
    DOMAIN,
    NO_DEVICES_DELAY,
    SAVE_DELAY,
    SERVICE_SEND_RAW,
)
from .helpers import parse_zones
from .presets import PresetStore, async_register

_LOGGER = logging.getLogger(__name__)
PLATFORMS = [Platform.BINARY_SENSOR, Platform.LIGHT]
CARD_FILE = Path(__file__).parent / "frontend" / "lumencache-card.js"
CARD_URL = f"/{DOMAIN}/lumencache-card.js"


@dataclass
class LumenCacheData:
    cache: LumenCache
    model: SystemModel
    signal: str   # dispatcher signal for model changes of this entry
    connection_signal: str


type LumenCacheConfigEntry = ConfigEntry[LumenCacheData]


CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
SEND_RAW_SCHEMA = vol.Schema({
    vol.Required(ATTR_COMMAND): vol.All(dict, vol.Schema({vol.Required("e"): vol.Coerce(int)}, extra=vol.ALLOW_EXTRA)),
    vol.Optional(ATTR_SYSTEM): cv.string,
})
DISCOVER_SCHEMA = vol.Schema({vol.Optional(ATTR_SYSTEM): cv.string})
ASSIGN_GID_SCHEMA = vol.Schema({
    vol.Required("serial_number"): vol.All(cv.string, vol.Strip, vol.Length(min=1)),
    vol.Required("gid"): vol.All(vol.Coerce(int), vol.Range(min=1, max=65534)),
    vol.Required("confirm"): vol.In([True]),
    vol.Optional(ATTR_SYSTEM): cv.string,
})
GID = vol.All(vol.Coerce(int), vol.Range(min=1, max=65534))
INVENTORY_SCHEMA = vol.Schema({vol.Optional("pdm_gid"): GID, vol.Optional(ATTR_SYSTEM): cv.string})
MEMBERSHIP_SCHEMA = vol.Schema({
    vol.Required("gid"): GID,
    vol.Required("zone_id"): GID,
    vol.Required("action"): vol.In(["add", "remove"]),
    vol.Required("confirm"): vol.In([True]),
    vol.Optional(ATTR_SYSTEM): cv.string,
})
QUERY_SCHEMA = vol.Schema({
    vol.Required("gid"): GID,
    vol.Required("query"): vol.In(["ping", "config", "heartbeat", "status", "zones"]),
    vol.Optional(ATTR_SYSTEM): cv.string,
})


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    def selected_entry(call: ServiceCall) -> LumenCacheConfigEntry:
        entries = hass.config_entries.async_loaded_entries(DOMAIN)
        if ATTR_SYSTEM in call.data:
            entries = [e for e in entries if e.entry_id == call.data[ATTR_SYSTEM]]
        if len(entries) != 1:
            raise ServiceValidationError(
                "Give the system (config entry id) to send to" if entries else "No LumenCache system is loaded"
            )
        return entries[0]

    async def send_raw(call: ServiceCall) -> None:
        """Send any command to a system: the one given, or the only one set up."""
        try:
            await selected_entry(call).runtime_data.cache.send_raw(call.data[ATTR_COMMAND])
        except NotConnectedError as err:
            raise HomeAssistantError("Not connected to the LumenCache system") from err
        except UnsupportedError as err:
            raise HomeAssistantError("This connection does not take raw commands") from err

    async def discover(call: ServiceCall) -> dict[str, Any]:
        """Hail GID 0 and collect socket card responses without changing devices."""
        cache = selected_entry(call).runtime_data.cache
        try:
            replies = await cache.discover()
        except NotConnectedError as err:
            raise HomeAssistantError("Not connected to the LumenCache system") from err
        except UnsupportedError as err:
            raise HomeAssistantError("This connection does not support discovery") from err
        return {"socket_cards": [
            {"serial_number": reply.hsn, "model": reply.model}
            for reply in replies if reply.category == 37 and reply.hsn
        ]}

    async def require_admin(call: ServiceCall) -> None:
        if call.context.user_id:
            user = await hass.auth.async_get_user(call.context.user_id)
            if user is None or not user.is_admin:
                raise ServiceValidationError("Only administrators can change device configuration")

    async def send_typed(entry: LumenCacheConfigEntry, command: Any) -> None:
        try:
            await entry.runtime_data.cache.send(command)
        except NotConnectedError as err:
            raise HomeAssistantError("Not connected to the LumenCache system") from err
        except UnsupportedError as err:
            raise HomeAssistantError("This connection does not support this command") from err

    async def assign_gid(call: ServiceCall) -> None:
        """Assign a persistent GID, without assuming cached inventory is complete."""
        await require_admin(call)
        entry = selected_entry(call)
        gid = call.data["gid"]
        serial = call.data["serial_number"]
        model = entry.runtime_data.model
        if gid in model.devices or gid in parse_zones(entry.options.get(CONF_ZONES, "")):
            raise ServiceValidationError("GID is already present in the cached inventory or configured zones")
        if any(device.hsn == serial for device in model.devices.values()):
            raise ServiceValidationError("Serial number is already present in the cached inventory")
        await send_typed(entry, AssignGid(serial, gid, persist=True))

    async def socket_inventory(call: ServiceCall) -> dict[str, Any]:
        """Return the remembered hierarchy, not a live occupancy check."""
        model = selected_entry(call).runtime_data.model
        pdms = sorted(
            (d for d in model.devices.values() if d.category == Category.PDM
             and (call.data.get("pdm_gid") is None or d.gid == call.data["pdm_gid"])),
            key=lambda d: d.gid,
        )
        placed = {
            card.gid for pdm in model.devices.values() if pdm.category == Category.PDM
            for socket in model.pdm_sockets(pdm.gid) for card in socket.cards
        }
        unplaced = sorted(
            (d for d in model.devices.values() if d.category == Category.SOCKET_CARD and d.gid not in placed),
            key=lambda d: d.gid,
        ) if "pdm_gid" not in call.data else []
        return {"source": "cached", "unplaced_cards": [
            {"gid": card.gid, "name": card.name, "serial_number": card.hsn, "parent_gid": card.parent}
            for card in unplaced
        ], "pdms": [
            {"gid": pdm.gid, "name": pdm.name, "sockets": [
                {"gid": item.socket.gid, "name": item.socket.name, "cards": [
                    {"gid": card.gid, "name": card.name, "serial_number": card.hsn}
                    for card in item.cards
                ]}
                for item in model.pdm_sockets(pdm.gid)
            ]}
            for pdm in pdms
        ]}

    async def zone_membership(call: ServiceCall) -> None:
        await require_admin(call)
        entry = selected_entry(call)
        device = entry.runtime_data.model.devices.get(call.data["gid"])
        if device is None or device.category != Category.SOCKET_CARD:
            raise ServiceValidationError("GID is not a socket card in the cached inventory")
        await send_typed(entry, ZoneMembership(call.data["gid"], call.data["action"], call.data["zone_id"], True))

    async def query_device(call: ServiceCall) -> None:
        entry = selected_entry(call)
        gid, query = call.data["gid"], call.data["query"]
        command = ZoneMembership(gid, "list") if query == "zones" else DeviceQuery(gid, query)
        await send_typed(entry, command)

    hass.services.async_register(DOMAIN, SERVICE_SEND_RAW, send_raw, schema=SEND_RAW_SCHEMA)
    hass.services.async_register(
        DOMAIN, "discover_socket_cards", discover, schema=DISCOVER_SCHEMA, supports_response=SupportsResponse.ONLY
    )
    hass.services.async_register(DOMAIN, "assign_gid", assign_gid, schema=ASSIGN_GID_SCHEMA)
    hass.services.async_register(
        DOMAIN, "socket_inventory", socket_inventory, schema=INVENTORY_SCHEMA, supports_response=SupportsResponse.ONLY
    )
    hass.services.async_register(DOMAIN, "zone_membership", zone_membership, schema=MEMBERSHIP_SCHEMA)
    hass.services.async_register(DOMAIN, "query_device", query_device, schema=QUERY_SCHEMA)
    presets = PresetStore(hass)
    await presets.async_load()
    async_register(hass, presets)
    await hass.http.async_register_static_paths([StaticPathConfig(CARD_URL, str(CARD_FILE), cache_headers=False)])
    # The version in the address makes browsers fetch the card again after an update, not keep the old one.
    digest = await hass.async_add_executor_job(lambda: hashlib.sha256(CARD_FILE.read_bytes()).hexdigest()[:10])
    add_extra_js_url(hass, f"{CARD_URL}?v={digest}")
    return True


async def async_setup_entry(hass: HomeAssistant, entry: LumenCacheConfigEntry) -> bool:
    store: Store[dict[str, Any]] = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}")
    saved = await store.async_load()
    model = SystemModel.from_dict(saved) if saved else SystemModel()

    cache = cache_from(entry.data, model)
    data = LumenCacheData(cache, model, f"{DOMAIN}_{entry.entry_id}_model", f"{DOMAIN}_{entry.entry_id}_connection")

    @callback
    def model_changed(change: Change) -> None:
        if change.kind in ("device", "zone", "fixture"):
            store.async_delay_save(model.to_dict, SAVE_DELAY)
        async_dispatcher_send(hass, data.signal, change)

    @callback
    def connection_changed(connected: bool) -> None:
        async_dispatcher_send(hass, data.connection_signal, connected)

    entry.async_on_unload(model.add_listener(model_changed))
    entry.async_on_unload(cache.add_connection_listener(connection_changed))
    entry.runtime_data = data

    await cache.start()
    try:
        await cache.wait_connected(CONNECT_TIMEOUT)
    except TimeoutError as err:
        await cache.stop()
        raise ConfigEntryNotReady(f"Could not connect to {entry.data[CONF_HOST]}") from err

    _watch_for_no_devices(hass, entry, data)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_options_updated))
    return True


def _watch_for_no_devices(hass: HomeAssistant, entry: LumenCacheConfigEntry, data: LumenCacheData) -> None:
    """Raise a repair issue when connected but no device has been announced for a while.

    The usual cause is a wrong Prefix Topic: the broker accepts the login but nothing arrives under it.
    """
    issue_id = f"no_devices_{entry.entry_id}"

    @callback
    def check(_now: Any = None) -> None:
        if data.model.devices:
            ir.async_delete_issue(hass, DOMAIN, issue_id)
        elif data.cache.connected:
            ir.async_create_issue(
                hass, DOMAIN, issue_id, is_fixable=False, severity=ir.IssueSeverity.WARNING,
                translation_key="no_devices",
            )

    @callback
    def model_changed(change: Change) -> None:
        if change.kind == "device":
            check()

    entry.async_on_unload(async_call_later(hass, NO_DEVICES_DELAY, check))
    entry.async_on_unload(data.model.add_listener(model_changed))
    entry.async_on_unload(lambda: ir.async_delete_issue(hass, DOMAIN, issue_id))


async def _options_updated(hass: HomeAssistant, entry: LumenCacheConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: LumenCacheConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.cache.stop()
        store = Store[dict[str, Any]](hass, 1, f"{DOMAIN}.{entry.entry_id}")
        await store.async_save(entry.runtime_data.model.to_dict())
    return unloaded
