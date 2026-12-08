"""Cloud-free local-device entries against an emulated CS-T30 smart plug (loopback only)."""

import asyncio
import json
import socket
import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock

from pyezvizapi.push.longlink import codec as client
import pytest

import custom_components
from custom_components.ezviz_cloud import (
    config_flow as flow,
    diagnostics,
    local_device,
    media_source,
    views,
)
from custom_components.ezviz_cloud.const import (
    ATTR_TYPE_CLOUD,
    ATTR_TYPE_LOCAL_DEVICE,
    DOMAIN,
)
from homeassistant import loader
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr

SERIAL = "Z00000001"
CODE = "ABCDEF"
SHARED = client.share_key(CODE.encode(), SERIAL.encode())

_real_connect = socket.socket.connect
_real_getaddrinfo = socket.getaddrinfo


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Like the shared guard, but allow loopback for the emulated device."""

    def connect(sock, address):
        if isinstance(address, tuple) and address[0] == "127.0.0.1":
            return _real_connect(sock, address)
        raise AssertionError("Native runtime controls must not access the network")

    def getaddrinfo(host, *args, **kwargs):
        if host in ("127.0.0.1", None):
            return _real_getaddrinfo("127.0.0.1", *args, **kwargs)
        raise AssertionError("Native runtime controls must not access the network")

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)


@pytest.fixture(autouse=True)
def integration(hass, monkeypatch):
    """Load the real handler without starting platforms or dependencies."""
    loader.async_setup(hass)
    component = loader.Integration.resolve_from_root(hass, custom_components, DOMAIN)
    assert component is not None
    hass.data[loader.DATA_INTEGRATIONS][DOMAIN] = component
    hass.data[loader.DATA_COMPONENTS][f"{DOMAIN}.config_flow"] = flow
    monkeypatch.setattr(hass.config_entries, "async_setup", AsyncMock(return_value=True))


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture
def ports(monkeypatch):
    lbs, das = _free_port(), _free_port()
    monkeypatch.setattr(local_device, "LOCAL_SERVER_HOST", "127.0.0.1")
    monkeypatch.setattr(local_device, "LOCAL_LBS_PORT", lbs)
    monkeypatch.setattr(local_device, "LOCAL_DAS_PORT", das)
    return lbs, das


# ------------------------------------------------------------------ config flow


async def test_menu_offers_cloud_and_local(hass):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert result["type"] is FlowResultType.MENU
    assert result["menu_options"] == ["cloud_account", "local_device"]


async def _local_form(hass, monkeypatch):
    monkeypatch.setattr(
        "custom_components.ezviz_cloud.local_device_flow._source_ip", lambda: "192.0.2.50"
    )
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "local_device"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "local_device"
    return result


async def test_local_flow_validates_and_creates_entry(hass, monkeypatch):
    result = await _local_form(hass, monkeypatch)
    defaults = {
        key.schema: key.default() for key in result["data_schema"].schema if callable(key.default)
    }
    assert defaults["local_server_address"] == "192.0.2.50"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"serial": "q-1", "verification_code": "abc", "local_server_address": "nope"},
    )
    assert result["errors"] == {
        "serial": "invalid_serial",
        "verification_code": "invalid_verification_code",
        "local_server_address": "invalid_server_address",
    }

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            "serial": f" {SERIAL.lower()} ",
            "verification_code": CODE.lower(),
            "local_server_address": "192.0.2.50",
            "name": "Christmas tree",
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry = result["result"]
    assert entry.title == "Christmas tree"
    assert entry.unique_id == f"local:{SERIAL}"
    assert entry.data == {
        "type": ATTR_TYPE_LOCAL_DEVICE,
        "serial": SERIAL,
        "verification_code": CODE,
        "local_server_address": "192.0.2.50",
    }
    assert entry.options == {}
    assert not flow.EzvizConfigFlow.async_supports_options_flow(entry)

    result = await _local_form(hass, monkeypatch)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"serial": SERIAL, "verification_code": CODE, "local_server_address": "192.0.2.50"},
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


def test_cloud_entries_keep_their_options_flow():
    entry = ConfigEntry(
        data={"type": ATTR_TYPE_CLOUD},
        discovery_keys={},
        domain=DOMAIN,
        minor_version=2,
        options={},
        source="user",
        subentries_data=(),
        title="cloud",
        unique_id="cloud",
        version=5,
    )
    assert flow.EzvizConfigFlow.async_supports_options_flow(entry)


# --------------------------------------------------------------- emulated plug


def _mqtt_string(value: bytes) -> bytes:
    return struct.pack(">H", len(value)) + value


async def _read(reader: asyncio.StreamReader) -> tuple[int, bytes]:
    first = (await reader.readexactly(1))[0]
    length, shift = 0, 0
    while True:
        digit = (await reader.readexactly(1))[0]
        length |= (digit & 127) << shift
        shift += 7
        if not digit & 128:
            return first, await reader.readexactly(length)


class Plug:
    """Full-auth, DAS connect and switch handling as a CS-T30 does it."""

    def __init__(self, lbs_port: int) -> None:
        self.lbs_port = lbs_port
        self.relay = True
        self.session_key = b""
        self.reader: asyncio.StreamReader
        self.writer: asyncio.StreamWriter
        self.task: asyncio.Task | None = None
        self.mid = 0

    async def start(self) -> None:
        reader, writer = await asyncio.open_connection("127.0.0.1", self.lbs_port)
        body = bytes([1, 1, 0, len(SERIAL)]) + SERIAL.encode() + b"\x21"
        body += client.signature(SERIAL.encode() + b"\x21", SHARED)
        writer.write(client.header(1, len(body)) + body)
        _, payload = await _read(reader)
        random_2 = client.authentication_ii(payload, SERIAL.encode(), SHARED, 0x21)
        writer.write(client.authentication_iii_create(SERIAL.encode(), SHARED, random_2, 0x23))
        _, payload = await _read(reader)
        device_id, _, self.session_key = client.authentication_iv_create(
            payload, SERIAL.encode(), SHARED, bytes([0x21, random_2, 0x23])
        )
        body = b"\x01\x01\x00" + client.encrypt(
            self.session_key, json.dumps({"DevSerial": SERIAL, "Type": "DAS"}).encode()
        )
        writer.write(client.header(10, len(body)) + body)
        _, payload = await _read(reader)
        das = client.das_response(payload, self.session_key)
        writer.close()

        self.reader, self.writer = await asyncio.open_connection(das["Address"], das["Port"])
        info = json.dumps({"DevType": "CS-T30-10A-EU", "FirmwareVersion": "V1.0.1"}).encode()
        body = _mqtt_string(b"MQTT") + bytes([4, 0xEE]) + struct.pack(">H", 30)
        body += _mqtt_string(device_id)
        body += _mqtt_string(f"/Basic/pu2cenplt/{SERIAL}/devinfo".encode().ljust(128, b"\0"))
        body += _mqtt_string(client.encrypt(self.session_key, info))
        body += _mqtt_string(SERIAL.encode()) + _mqtt_string(b"test")
        self.writer.write(client.header(1, len(body)) + body)
        assert await _read(self.reader) == (0x20, b"\x01\x00")
        await self.publish("/1100/12355", 1, self.report())
        self.task = asyncio.get_running_loop().create_task(self.serve())

    def report(self) -> str:
        return (
            f"<Request><DevSerial>{SERIAL}</DevSerial><Type>SWITCHENABLE</Type><Params>"
            f'<Switch Channel="0" Type="14" Enable="{int(self.relay)}"></Switch>'
            '<Switch Channel="0" Type="3" Enable="1"></Switch></Params></Request>'
        )

    async def publish(self, topic: str, sequence: int, text: str) -> None:
        meta = json.dumps({"CmdVer": "1000", "Seq": sequence}).encode()
        cipher = client.encrypt(
            self.session_key, struct.pack(">H", len(meta)) + meta + text.encode()
        )
        self.mid += 1
        variable = _mqtt_string(topic.encode()) + struct.pack(">H", self.mid)
        self.writer.write(
            bytes([0x33]) + client.header(3, len(variable) + len(cipher))[1:] + variable + cipher
        )
        await self.writer.drain()

    async def serve(self) -> None:
        while True:
            first, payload = await _read(self.reader)
            if first >> 4 != 3:
                continue
            size = struct.unpack_from(">H", payload)[0]
            topic = payload[2 : 2 + size].decode()
            plain = client.decrypt(self.session_key, payload[2 + size :])
            meta_size = int.from_bytes(plain[:2], "big")
            sequence = json.loads(plain[2 : 2 + meta_size])["Seq"]
            if topic.endswith("/1100/18699"):
                self.relay = b'Enable="1"' in plain and b'Type="14"' in plain
                await self.publish(
                    "/1100/18700", sequence, "<Response><Result>0</Result></Response>"
                )
                await self.publish("/1100/12355", 99, self.report())

    async def stop(self) -> None:
        if self.task:
            self.task.cancel()
        self.writer.close()


def _local_entry(hass) -> ConfigEntry:
    entry = ConfigEntry(
        data={
            "type": ATTR_TYPE_LOCAL_DEVICE,
            "serial": SERIAL,
            "verification_code": CODE,
            "local_server_address": "127.0.0.1",
        },
        discovery_keys={},
        domain=DOMAIN,
        minor_version=2,
        options={},
        source="user",
        subentries_data=(),
        title="Tree",
        unique_id=f"local:{SERIAL}",
        version=5,
    )
    hass.config_entries._entries[entry.entry_id] = entry
    return entry


async def _until(predicate) -> None:
    async with asyncio.timeout(5):
        while not predicate():
            await asyncio.sleep(0.01)


async def test_local_entry_serves_plug_and_switches_relay(hass, ports, monkeypatch):
    monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", AsyncMock())
    monkeypatch.setattr(hass.config_entries, "async_unload_platforms", AsyncMock(return_value=True))
    entry = _local_entry(hass)
    from custom_components import ezviz_cloud  # noqa: PLC0415 - patched attributes above

    assert await ezviz_cloud.async_setup_entry(hass, entry)
    added = []
    await local_device.async_setup_local_switches(hass, entry, added.extend)
    relay, led = added
    assert relay.unique_id == f"local_{SERIAL}_relay"
    assert led.unique_id == f"local_{SERIAL}_status_led"
    assert not relay.available

    with pytest.raises(HomeAssistantError):
        await relay.async_turn_off()

    registry = dr.async_get(hass)
    device = registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, f"local:{SERIAL}")}
    )
    # Deprecated in HA 2026.12: identifiers are no longer unique across entries.
    monkeypatch.setattr(
        dr.DeviceRegistry,
        "async_get_device",
        lambda *_a, **_k: pytest.fail("use async_get_device_by_identifier"),
    )
    plug = Plug(ports[0])
    try:
        await plug.start()
        await _until(lambda: relay.available)
        device = registry.async_get(device.id)
        assert (device.model, device.sw_version) == ("CS-T30-10A-EU", "V1.0.1")
        assert relay.is_on is True
        assert led.is_on is True
        await relay.async_turn_off()
        assert plug.relay is False
        assert relay.is_on is False
        await relay.async_turn_on()
        assert plug.relay is True
        assert entry.runtime_data.state.info["DevType"] == "CS-T30-10A-EU"
        await _check_diagnostics(hass, entry)
    finally:
        await plug.stop()
    await _until(lambda: not relay.available)

    assert await ezviz_cloud.async_unload_entry(hass, entry)
    assert local_device._HUB_KEY not in hass.data[DOMAIN]
    with socket.socket() as sock:  # listeners released
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", ports[0]))


async def _check_diagnostics(hass, entry) -> None:
    """Local entries export link state only, never serial, code or addresses."""
    registry = dr.async_get(hass)
    own = registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, f"local:{SERIAL}")}
    )
    other = registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, "local:OTHER")}
    )
    result = await diagnostics.async_get_config_entry_diagnostics(hass, entry)
    assert result["runtime_available"] is True
    assert result["local_server"]["lbs_port"] == local_device.LOCAL_LBS_PORT
    (record,) = result["devices"]
    assert record["device"] == "device_1"
    assert record["kind"] == "local_device"
    assert record["connected"] is True
    assert record["details"] == {"model": "CS-T30-10A-EU", "firmware": "V1.0.1"}
    assert record["switches"] == {"3": True, "14": True}
    assert record["wifi_signal"] is None
    assert record["last_seen_age_seconds"] >= 0
    exported = json.dumps(result)
    for private in (SERIAL, CODE, "127.0.0.1", "local_server_address"):
        assert private not in exported
    own_result = await diagnostics.async_get_device_diagnostics(hass, entry, own)
    assert [item["kind"] for item in own_result["devices"]] == ["local_device"]
    other_result = await diagnostics.async_get_device_diagnostics(hass, entry, other)
    assert other_result["devices"] == []
    entry.runtime_data.state.last_seen = None
    no_contact = await diagnostics.async_get_config_entry_diagnostics(hass, entry)
    assert no_contact["devices"][0]["last_seen_age_seconds"] is None


# ------------------------------------------------- cloud-only code paths skip us


async def test_media_source_and_image_view_skip_local_entries(hass):
    """A loaded local entry has no coordinator: media browsing must ignore it."""
    entry = _local_entry(hass)
    entry.runtime_data = local_device.LocalDeviceRuntime(AsyncMock(), SERIAL)
    entry._async_set_state(hass, ConfigEntryState.LOADED, None)
    source = media_source.EzvizMediaSource(hass)

    root = await source.async_browse_media(SimpleNamespace(identifier=""))
    assert root.children == []
    camera = await source.async_browse_media(
        SimpleNamespace(identifier=f"CAM|{entry.entry_id}|{SERIAL}|10")
    )
    assert camera.children == []
    image = media_source._b64e("https://images.example.invalid/a.jpg")
    with pytest.raises(media_source.Unresolvable):
        await source.async_resolve_media(
            SimpleNamespace(identifier=f"EIMG|{entry.entry_id}|{SERIAL}|{image}")
        )
    response = await views.ImageProxyView(hass).get(AsyncMock(), entry.entry_id, SERIAL, image)
    assert response.status == 503


async def test_local_entry_options_flow_aborts(hass):
    """Hidden in the UI, but a direct options-flow call must not reach cloud code."""
    entry = _local_entry(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "local_device_no_options"


@pytest.mark.parametrize("error", [RuntimeError("platform"), asyncio.CancelledError()])
async def test_failed_platform_setup_releases_device_and_ports(hass, ports, monkeypatch, error):
    monkeypatch.setattr(
        hass.config_entries, "async_forward_entry_setups", AsyncMock(side_effect=error)
    )
    entry = _local_entry(hass)
    from custom_components import ezviz_cloud  # noqa: PLC0415 - patched attributes above

    with pytest.raises(type(error)):
        await ezviz_cloud.async_setup_entry(hass, entry)
    hub = entry.runtime_data.hub
    assert local_device._HUB_KEY not in hass.data[DOMAIN]
    assert hub.entries == set()
    assert SERIAL not in hub.server.subserials
    assert hub.listeners.get(SERIAL, set()) == set()
    assert hub.remove_stop_listener is None
    for port in ports:  # listeners released, a retry can bind again
        with socket.socket() as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", port))
