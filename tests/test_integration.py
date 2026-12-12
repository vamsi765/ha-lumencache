"""The integration running in Home Assistant on a fake ReNetA system (needs pytest-homeassistant-custom-component)."""
import json
from unittest.mock import AsyncMock, patch

import aiomqtt
import pytest
import voluptuous as vol
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT, CONF_USERNAME
from homeassistant.data_entry_flow import FlowResultType
from pylumencache.transports.mqtt import MqttTransport
from pylumencache.transports.mqtt.fake import FakeController
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.lumencache.const import (
    CONF_KELVIN_STEPS,
    CONF_MAX_KELVIN,
    CONF_MIN_KELVIN,
    CONF_PREFIX,
    CONF_VERIFY_TLS,
    CONF_ZONES,
    DOMAIN,
)

PREFIX = "platform:na/test"
DATA = {
    CONF_HOST: "broker.test", CONF_PORT: 8883, CONF_USERNAME: "u", CONF_PASSWORD: "p",
    CONF_PREFIX: PREFIX, CONF_VERIFY_TLS: True,
}
RECORDS = [
    {"topic": "dev/pp:1", "payload": {"gid": 1, "name": "Reneta PP", "cat": 32, "parent": 65535}},
    {"topic": "dev/pp:1/pdm:2", "payload": {"gid": 2, "hsn": "HSN2", "name": "PDM_RJ", "cat": 35, "parent": 1}},
    {"topic": "dev/pp:1/pdm:2/skt:4/scard:14",
     "payload": {"gid": 14, "hsn": "HSN14", "name": "SC-CC2-50W", "cat": 37, "parent": 4}},
    {"topic": "dev/pp:1/pdm:2/skt:6/scard:15",
     "payload": {"gid": 15, "hsn": "HSN15", "name": "SC-PV2-50W", "cat": 37, "parent": 6}},
]


@pytest.fixture
def controller():
    """The fake system; every connection the integration makes is one of its replays."""
    fake = FakeController(RECORDS, PREFIX)
    connections = []

    def factory():
        connection = fake.factory()
        connections.append(connection)
        return connection

    def transport(*args, **kwargs):
        return MqttTransport(*args, **{**kwargs, "client_factory": factory})

    with patch("pylumencache.transports.mqtt.MqttTransport", transport):
        fake.connections = connections
        yield fake


async def setup(hass, options=None):
    entry = MockConfigEntry(domain=DOMAIN, data=DATA, options=options or {CONF_ZONES: "250: Living room"})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def wait_for(hass, predicate):
    for _ in range(100):
        await hass.async_block_till_done()
        if predicate():
            return
        await hass.async_add_executor_job(lambda: None)
        import asyncio
        await asyncio.sleep(0.01)
    raise AssertionError("condition not reached")


async def test_config_flow_creates_an_entry(hass, controller):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(result["flow_id"], DATA)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_PREFIX] == PREFIX


async def test_config_flow_reports_a_failed_connection(hass):
    class Refusing:
        async def __aenter__(self):
            raise aiomqtt.MqttError("refused")

        async def __aexit__(self, *exc):
            return False

    def transport(*args, **kwargs):
        return MqttTransport(*args, **{**kwargs, "client_factory": Refusing, "reconnect_delays": (0.01,)})

    with patch("pylumencache.transports.mqtt.MqttTransport", transport), \
            patch("custom_components.lumencache.config_flow.CONNECT_TIMEOUT", 0.2):
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
        result = await hass.config_entries.flow.async_configure(result["flow_id"], DATA)
    assert result["type"] is FlowResultType.FORM and result["errors"] == {"base": "cannot_connect"}


async def test_entities_are_created_from_the_inventory_and_the_options(hass, controller):
    await setup(hass)
    await wait_for(hass, lambda: hass.states.get("light.sc_cc2_50w") is not None)
    assert hass.states.get("binary_sensor.lumencache_connection").state == "on"
    assert hass.states.get("light.lumencache_living_room") is not None            # a zone, from the options
    assert hass.states.get("light.sc_cc2_50w").attributes["supported_color_modes"] == ["color_temp"]
    assert hass.states.get("light.sc_pv2_50w").attributes["supported_color_modes"] == ["color_temp"]   # 2-channel card


async def test_listed_temperatures_set_the_range_and_are_given_to_the_card(hass, controller):
    await setup(hass, {CONF_ZONES: "250: Living room", CONF_KELVIN_STEPS: "2700, 3000, 3500, 4000, 5000"})
    await wait_for(hass, lambda: hass.states.get("light.sc_cc2_50w") is not None)
    for entity in ("light.sc_cc2_50w", "light.lumencache_living_room"):
        attributes = hass.states.get(entity).attributes
        assert attributes["color_temp_steps"] == [2700, 3000, 3500, 4000, 5000]
        assert (attributes["min_color_temp_kelvin"], attributes["max_color_temp_kelvin"]) == (2700, 5000)


async def test_without_listed_temperatures_the_card_gets_no_steps(hass, controller):
    await setup(hass)
    await wait_for(hass, lambda: hass.states.get("light.sc_cc2_50w") is not None)
    assert "color_temp_steps" not in hass.states.get("light.sc_cc2_50w").attributes


async def test_options_take_listed_temperatures_and_refuse_bad_ones(hass, controller):
    entry = await setup(hass)
    options = {CONF_ZONES: "250: Living room", CONF_MIN_KELVIN: 2700, CONF_MAX_KELVIN: 6500}

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**options, CONF_KELVIN_STEPS: "2700"})
    assert result["type"] is FlowResultType.FORM and result["errors"] == {CONF_KELVIN_STEPS: "invalid_steps"}

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**options, CONF_KELVIN_STEPS: "5000, 2700, 3000"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_KELVIN_STEPS] == "2700, 3000, 5000"


async def test_turning_a_fixture_on_sends_a_command_and_follows_the_echo(hass, controller):
    await setup(hass)
    await wait_for(hass, lambda: hass.states.get("light.sc_cc2_50w") is not None)
    await hass.services.async_call(
        "light", "turn_on", {"entity_id": "light.sc_cc2_50w", "brightness": 128, "color_temp_kelvin": 4000,
                             "transition": 0.8}, blocking=True)
    await wait_for(hass, lambda: hass.states.get("light.sc_cc2_50w").state == "on")
    sent = [json.loads(p) for c in controller.connections for t, p in c.published if t.endswith("/cmd")]
    assert sent == [{"e": 57, "g": 14, "bri": 50.2, "cct": 4000, "fade": 800}]
    assert hass.states.get("light.sc_cc2_50w").attributes["brightness"] == 128


async def test_first_turn_on_uses_highest_brightness_and_off_sets_zero_for_a_zone(hass, controller):
    await setup(hass)
    await wait_for(hass, lambda: hass.states.get("light.lumencache_living_room") is not None)
    await hass.services.async_call("light", "turn_on", {"entity_id": "light.lumencache_living_room"}, blocking=True)
    await hass.services.async_call("light", "turn_off", {"entity_id": "light.lumencache_living_room"}, blocking=True)
    await wait_for(hass, lambda: hass.states.get("light.lumencache_living_room").state == "off")
    sent = [json.loads(p) for c in controller.connections for t, p in c.published if t.endswith("/cmd")]
    assert sent == [{"e": 56, "z": 250, "bri": 100.0, "cct": 6500}, {"e": 56, "z": 250, "bri": 0}]


async def test_entry_unloads(hass, controller):
    entry = await setup(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)


def _sent(controller):
    return [json.loads(p) for c in controller.connections for t, p in c.published if t.endswith("/cmd")]


async def test_set_light_service_sends_a_precise_brightness(hass, controller):
    await setup(hass)
    await wait_for(hass, lambda: hass.states.get("light.sc_cc2_50w") is not None)
    await hass.services.async_call(
        DOMAIN, "set_light", {"entity_id": "light.sc_cc2_50w", "brightness_pct": 0.3, "transition": 2}, blocking=True)
    await hass.services.async_call(
        DOMAIN, "set_light", {"entity_id": "light.lumencache_living_room", "brightness_pct": 0}, blocking=True)
    assert _sent(controller) == [
        {"e": 57, "g": 14, "bri": 0.3, "cct": 6500, "fade": 2000},
        {"e": 56, "z": 250, "bri": 0},
    ]


async def test_send_raw_service_sends_the_command(hass, controller):
    await setup(hass)
    await hass.services.async_call(DOMAIN, "send_raw", {"command": {"e": 10, "g": 12}}, blocking=True)
    assert _sent(controller) == [{"e": 10, "g": 12}]


async def test_send_raw_needs_a_loaded_system(hass):
    from homeassistant.exceptions import ServiceValidationError
    from homeassistant.setup import async_setup_component

    assert await async_setup_component(hass, DOMAIN, {})
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "send_raw", {"command": {"e": 10}}, blocking=True)


async def test_discover_socket_cards_returns_hail_replies(hass, controller):
    entry = await setup(hass)
    transport = entry.runtime_data.cache.transport
    original_send = transport.send_raw

    async def send_and_reply(command):
        await original_send(command)
        for reply in (
            {"e": 137, "g": 0, "hsn": "card1", "cat": 37, "hwm": "SC-PV2"},
            {"e": 137, "g": 0, "hsn": "card1", "cat": 37, "hwm": "SC-PV2"},
            {"e": 137, "g": 0, "hsn": "switch", "cat": 40},
        ):
            transport._dispatch(f"{PREFIX}/meta", json.dumps(reply))

    with patch.object(transport, "send_raw", side_effect=send_and_reply), \
            patch("pylumencache.api.asyncio.sleep", new_callable=AsyncMock):
        result = await hass.services.async_call(
            DOMAIN, "discover_socket_cards", {}, blocking=True, return_response=True
        )
    assert result == {"socket_cards": [{"serial_number": "card1", "model": "SC-PV2"}]}
    assert _sent(controller) == [{"e": 9, "g": 0}]


async def test_assign_gid_sends_persistent_assignment(hass, controller):
    await setup(hass)
    await hass.services.async_call(
        DOMAIN, "assign_gid", {"serial_number": "new-card", "gid": 60, "confirm": True}, blocking=True
    )
    assert _sent(controller) == [{"e": 32, "gid": 60, "hsn": "new-card", "store": 1}]


@pytest.mark.parametrize("fields", [
    {"serial_number": "new-card", "gid": 14, "confirm": True},
    {"serial_number": "new-card", "gid": 250, "confirm": True},
    {"serial_number": "HSN14", "gid": 60, "confirm": True},
])
async def test_assign_gid_rejects_conflicts_and_invalid_input(hass, controller, fields):
    from homeassistant.exceptions import HomeAssistantError

    await setup(hass)
    await wait_for(hass, lambda: hass.states.get("light.sc_cc2_50w") is not None)
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(DOMAIN, "assign_gid", fields, blocking=True)
    assert _sent(controller) == []


@pytest.mark.parametrize("fields", [
    {"serial_number": "new-card", "gid": 60, "confirm": False},
    {"serial_number": "new-card", "gid": 0, "confirm": True},
])
def test_assign_gid_schema_rejects_invalid_input(fields):
    from custom_components.lumencache import ASSIGN_GID_SCHEMA

    with pytest.raises(vol.Invalid):
        ASSIGN_GID_SCHEMA(fields)


async def test_socket_inventory_returns_cached_hierarchy(hass, controller):
    from pylumencache.domain.events import DeviceAnnounced

    entry = await setup(hass)
    await wait_for(hass, lambda: hass.states.get("light.sc_cc2_50w") is not None)
    entry.runtime_data.model.apply(DeviceAnnounced(4, "socket", "Socket_2", None, 36, 2))
    result = await hass.services.async_call(
        DOMAIN, "socket_inventory", {"pdm_gid": 2}, blocking=True, return_response=True
    )
    assert result == {"source": "cached", "unplaced_cards": [], "pdms": [{
        "gid": 2, "name": "PDM_RJ", "sockets": [{
            "gid": 4, "name": "Socket_2", "cards": [
                {"gid": 14, "name": "SC-CC2-50W", "serial_number": "HSN14"}
            ]
        }]
    }]}


async def test_socket_inventory_includes_unplaced_cards_only_in_unfiltered_view(hass, controller):
    from pylumencache.domain.events import DeviceAnnounced

    entry = await setup(hass)
    await wait_for(hass, lambda: hass.states.get("light.sc_cc2_50w") is not None)
    entry.runtime_data.model.apply(DeviceAnnounced(11, "card", "SC-CC2-50W", "HSN11", 37, 0))
    result = await hass.services.async_call(DOMAIN, "socket_inventory", {}, blocking=True, return_response=True)
    assert {"gid": 11, "name": "SC-CC2-50W", "serial_number": "HSN11", "parent_gid": 0} in result["unplaced_cards"]
    filtered = await hass.services.async_call(
        DOMAIN, "socket_inventory", {"pdm_gid": 2}, blocking=True, return_response=True
    )
    assert filtered["unplaced_cards"] == []


@pytest.mark.parametrize(("action", "code"), [("add", 5), ("remove", 6)])
async def test_zone_membership_sends_typed_command(hass, controller, action, code):
    await setup(hass)
    await wait_for(hass, lambda: hass.states.get("light.sc_cc2_50w") is not None)
    await hass.services.async_call(
        DOMAIN, "zone_membership", {"gid": 14, "zone_id": 250, "action": action, "confirm": True}, blocking=True
    )
    assert _sent(controller) == [{"e": 49, "g": 14, "a": code, "zid": 250, "store": 1}]


async def test_zone_membership_rejects_non_card(hass, controller):
    from homeassistant.exceptions import ServiceValidationError

    await setup(hass)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, "zone_membership", {"gid": 2, "zone_id": 250, "action": "add", "confirm": True}, blocking=True
        )
    assert _sent(controller) == []


@pytest.mark.parametrize(("query", "code"), [
    ("ping", 8), ("config", 10), ("heartbeat", 11), ("status", 13), ("zones", 49),
])
async def test_query_device_sends_request(hass, controller, query, code):
    await setup(hass)
    await hass.services.async_call(DOMAIN, "query_device", {"gid": 14, "query": query}, blocking=True)
    expected = {"e": code, "g": 14}
    if query == "zones":
        expected["a"] = 9
    assert _sent(controller) == [expected]


async def test_diagnostics_hide_secrets(hass, controller):
    from custom_components.lumencache.diagnostics import async_get_config_entry_diagnostics

    entry = await setup(hass)
    await wait_for(hass, lambda: hass.states.get("light.sc_cc2_50w") is not None)
    result = await async_get_config_entry_diagnostics(hass, entry)
    text = json.dumps(result)
    for secret in ("broker.test", PREFIX, "HSN14", '"p"'):
        assert secret not in text
    assert result["connected"] is True
    assert {d["gid"] for d in result["model"]["devices"]} == {1, 2, 14, 15}


async def test_repair_issue_when_no_device_arrives(hass, controller):
    from homeassistant.helpers import issue_registry as ir

    from custom_components.lumencache.const import NO_DEVICES_DELAY

    controller._records = []   # a wrong Prefix Topic: connected, nothing announced
    entry = await setup(hass)
    registry = ir.async_get(hass)
    assert registry.async_get_issue(DOMAIN, f"no_devices_{entry.entry_id}") is None
    from datetime import timedelta

    from homeassistant.util import dt as dt_util
    from pytest_homeassistant_custom_component.common import async_fire_time_changed
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=NO_DEVICES_DELAY + 1))
    await hass.async_block_till_done()
    assert registry.async_get_issue(DOMAIN, f"no_devices_{entry.entry_id}") is not None


async def test_reconfigure_changes_the_prefix_and_reloads(hass, controller):
    entry = await setup(hass)
    result = await entry.start_reconfigure_flow(hass)
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "reconfigure"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**DATA, CONF_PREFIX: "platform:na/other/"})
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_PREFIX] == "platform:na/other"
