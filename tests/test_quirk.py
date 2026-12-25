"""Offline tests: real zigpy, zha and zhaquirks with a simulated radio and sensor.

Adapted from the tests of the motion sensor quirk by ScanuNicco (Apache-2.0):
    https://github.com/ScanuNicco/visonic-icontrol-quirk
Changes: contact sensor device types, zone type, DEVICE_CONFIG values and battery range;
a replay of an SMCDW02-Z session; tests for the serial number redaction, the device name,
the accepted device types and the alarm bits. Serial numbers and addresses are made up.

These tests cannot show that a real sensor accepts the handshake.
"""

import asyncio
import collections
import logging
import pathlib
from unittest.mock import AsyncMock, MagicMock

import pytest
import zhaquirks
import zigpy.device
import zigpy.endpoint
import zigpy.types as t
import zigpy.zdo.types as zdo_t
from zha.quirks import DEVICE_REGISTRY
from zha.zigbee.device import Device

QUIRKS = str(pathlib.Path(__file__).resolve().parents[1] / "custom_quirks")
QUIRK_LOGGER = "zhaquirks.smc_icontrol"
IEEE = t.EUI64.convert("00:0d:6f:00:11:22:33:44")
COORDINATOR_IEEE = t.EUI64.convert("00:00:00:00:00:00:00:01")

PAIRING_COMMANDS = [0x25, 0x23, 0x24, 0x22]
CONFIG = bytes([0, 0, 0, 0, 0x60, 0x09, 1, 0x96, 0x08, 0x07, 1, 0, 0])
FAKE_SERIAL = b"0000T00000000000"
SERIAL_PAYLOAD = b"\x01" + FAKE_SERIAL + b"\x00"


@pytest.fixture(scope="session", autouse=True)
def load():
    zhaquirks.setup(QUIRKS)


def raw(manuf=0x10A0, dtype=0xFFFF, model=None, clusters=(0,)):
    """Return a zigpy device as it looks before any quirk is applied."""
    app = MagicMock()
    app._req_listeners = collections.defaultdict(list)
    app.request = AsyncMock(return_value=(0, "ok"))
    app.config = {}
    app._dblistener = None
    app._packet_priority_var.get.return_value = 0
    device = zigpy.device.ZigbeeDevice(app, IEEE, t.NWK(0xBE97))
    device.node_desc = zdo_t.NodeDescriptor(2, 64, 128, manuf, 82, 82, 0, 82, 0)
    device.model = model
    endpoint = device.add_endpoint(1)
    endpoint.profile_id = 260
    endpoint.device_type = dtype
    endpoint.status = zigpy.endpoint.Status.ZDO_INIT
    for cluster in clusters:
        endpoint.add_input_cluster(cluster)
    device.status = zigpy.device.Status.ENDPOINTS_INIT
    return device


def resolve():
    """Return a sensor with the quirk applied."""
    return DEVICE_REGISTRY.resolve(raw())


def receive(device, data, src_ep=1):
    """Deliver a raw ZCL frame to the IAS Zone cluster."""
    device.packet_received(
        t.ZigbeePacket(
            tsn=77,
            profile_id=260,
            cluster_id=0x0500,
            src_ep=src_ep,
            dst_ep=1,
            lqi=170,
            rssi=-57,
            src=t.AddrModeAddress(addr_mode=t.AddrMode.NWK, address=device.nwk),
            data=t.SerializableBytes(data),
        )
    )


def send(device, cmd, payload, fc=0x05, mfg=0x10A0, src_ep=1, tsn=[0]):
    """Deliver a manufacturer-specific frame with a fresh sequence number."""
    tsn[0] += 1
    header = bytes([fc]) + mfg.to_bytes(2, "little") + bytes([tsn[0], cmd])
    receive(device, header + payload, src_ep)


def info(device_type=0x11):
    return bytes([1, 2, 3, device_type, 0, 0] + [0] * 12)


def status(b1, mv=2940, temp=(21, 5)):
    return (
        bytes([1, b1, 0])
        + mv.to_bytes(2, "big")
        + bytes([200, 170, temp[0] & 0xFF, temp[1]])
    )


def sent(device):
    return [call.kwargs["data"] for call in device._application.request.call_args_list]


def sent_commands(device):
    return [frame[4] for frame in sent(device)]


async def zha_device(device):
    """Wrap a quirked zigpy device in a ZHA device with its entities."""
    gateway = MagicMock()
    gateway.state.node_info.ieee = COORDINATOR_IEEE
    zha = Device.new(device, gateway)
    await zha.async_configure()
    await zha.async_initialize()
    await asyncio.sleep(0.05)
    return zha


@pytest.mark.parametrize(
    "kwargs",
    [
        dict(manuf=0x1234),
        dict(dtype=0x0402),
        dict(model="MCT-340 E"),
        dict(clusters=(0, 0x500)),
    ],
)
def test_other_devices_untouched(kwargs):
    entry = DEVICE_REGISTRY.match_entry(raw(**kwargs))
    assert entry is None or entry.source.module != "smc_icontrol"


def test_reload_does_not_duplicate():
    zhaquirks.setup(QUIRKS)
    matches = [
        entry
        for entry in DEVICE_REGISTRY
        if entry.source is not None and entry.source.module == "smc_icontrol"
    ]
    assert len(matches) == 1


# Cluster-specific, general-type (as in the hub's 0x14 frames) and server-to-client frames
@pytest.mark.parametrize("fc", [0x05, 0x04, 0x14, 0x0D, 0x1D, 0x0C])
@pytest.mark.parametrize("mfg", [0x10A0, 0x4256])
async def test_alarm_battery_temperature(fc, mfg):
    device = resolve()
    endpoint = device.endpoints[1]

    send(device, 4, status(0x01), fc, mfg)
    assert endpoint.ias_zone.get("zone_status") == 1
    assert endpoint.power.get("battery_voltage") == 29
    assert endpoint.power.get("battery_percentage_remaining") == 187
    assert endpoint.temperature.get("measured_value") == 2150

    send(device, 4, status(0x30, temp=(-5, 5)), fc, mfg)
    zone_status = endpoint.ias_zone.get("zone_status")
    assert not zone_status & 1
    assert zone_status & 4
    assert zone_status & 8
    assert endpoint.temperature.get("measured_value") == -550


async def test_info_runs_hub_pairing():
    device = resolve()
    send(device, 3, info(), fc=0x14)
    await asyncio.sleep(0.05)

    frames = sent(device)
    assert sent_commands(device) == PAIRING_COMMANDS
    assert all(frame[:3] == b"\x15\xa0\x10" for frame in frames)
    assert frames[1][5:] == CONFIG


async def test_announce_is_answered():
    device = resolve()
    send(device, 1, b"", fc=0x14)
    await asyncio.sleep(1)
    assert [(frame[0], frame[4]) for frame in sent(device)] == [(0x14, 2)]


async def test_captured_frames():
    """Captured info and status frames; the status messages come from endpoint 2."""
    device = resolve()
    endpoint = device.endpoints[1]

    receive(
        device,
        bytes.fromhex("14a010010304000b1100000015001d8c0a0012080701000000000004"),
    )
    await asyncio.sleep(0.05)
    assert len(sent(device)) == 4

    receive(device, bytes.fromhex("14a0100208") + SERIAL_PAYLOAD)

    for data, alarm, volts in (
        ("14a01003040101000bb8deff15050000000000", 1, 30),
        ("14a01004040100000ab7deff15050000000000", 0, 27),
        ("14a01005040101000ab9deff15050000000000", 1, 27),
        ("14a01006040100000ab8deff15050000000000", 0, 27),
    ):
        receive(device, bytes.fromhex(data), src_ep=2)
        assert endpoint.ias_zone.get("zone_status") == alarm
        assert endpoint.power.get("battery_voltage") == volts
        assert endpoint.temperature.get("measured_value") == 2150


async def test_smcdw02z_session_replay():
    device = resolve()
    endpoint = device.endpoints[1]

    send(device, 0x01, b"", fc=0x14)
    assert sent(device) == []
    await asyncio.sleep(1)
    assert [(frame[0], frame[4]) for frame in sent(device)] == [(0x14, 0x02)]
    device._application.request.reset_mock()

    send(
        device,
        0x03,
        bytes.fromhex("04 00 01 11 01 00 00 13 00 1d 60 09 00 12 3c 00 01 00 00 00 00 00"),
        fc=0x14,
    )
    await asyncio.sleep(0.05)
    assert sent_commands(device) == PAIRING_COMMANDS
    assert endpoint.ias_zone.get("zone_status") == 1
    device._application.request.reset_mock()

    send(device, 0x08, SERIAL_PAYLOAD, fc=0x14)

    for payload, is_open, volts, temperature in (
        ("01 00 00 0b b8 00 00 19 00 00 00 00 00 00", 0, 30, 2500),
        ("01 01 00 0b e4 00 00 19 00 00 00 00 00 00", 1, 30, 2500),
        ("01 00 00 0b e1 00 00 19 00 00 00 00 00 00", 0, 30, 2500),
        ("01 01 00 0b e1 00 00 19 00 00 00 00 00 00", 1, 30, 2500),
        ("01 00 00 0b e1 00 00 18 09 00 00 00 00 00", 0, 30, 2490),
    ):
        send(device, 0x04, bytes.fromhex(payload), fc=0x14, src_ep=2)
        assert endpoint.ias_zone.get("zone_status") == is_open
        assert endpoint.power.get("battery_voltage") == volts
        assert endpoint.temperature.get("measured_value") == temperature
    assert sent(device) == []


async def test_serial_number_is_not_logged(caplog):
    """Covers this quirk's logger only; zigpy logs raw frames by itself."""
    caplog.set_level(logging.DEBUG, logger=QUIRK_LOGGER)
    device = resolve()

    send(device, 0x03, info(), fc=0x14)
    send(device, 0x08, SERIAL_PAYLOAD, fc=0x14)
    send(device, 0x04, status(1), fc=0x14, src_ep=2)
    await asyncio.sleep(0.05)

    log = "\n".join(
        record.getMessage() for record in caplog.records if record.name == QUIRK_LOGGER
    )
    assert "command 0x08" in log
    assert "<redacted>" in log
    assert FAKE_SERIAL.decode() not in log
    assert FAKE_SERIAL.hex() not in log
    assert FAKE_SERIAL.hex(" ") not in log
    assert info().hex(" ") in log
    assert status(1).hex(" ") in log


async def test_standard_frames_are_passed_on():
    """A normal IAS Zone notification is not mistaken for an iControl message."""
    device = resolve()
    listener = MagicMock()
    device.endpoints[1].ias_zone.add_listener(listener)

    # Cluster command 0x00 (status change notification), no manufacturer code
    receive(device, bytes.fromhex("09 01 00 01 00 00 00 00 00"))
    await asyncio.sleep(0.05)

    listener.cluster_command.assert_called_once()
    assert listener.cluster_command.call_args.args[1] == 0x00
    # Only the standard default response goes out, nothing from the iControl handshake
    assert sent(device) == [bytes.fromhex("10 01 0b 00 00")]


async def test_zero_voltage_keeps_last_battery_reading():
    device = resolve()
    power = device.endpoints[1].power
    send(device, 4, status(0, mv=2940))
    send(device, 4, status(1, mv=0))
    assert device.endpoints[1].ias_zone.get("zone_status") == 1
    assert power.get("battery_voltage") == 29
    assert power.get("battery_percentage_remaining") == 187


async def test_repeated_announce_is_answered_once():
    """The sensor may rejoin before the first reply is due."""
    device = resolve()
    send(device, 1, b"", fc=0x14)
    await asyncio.sleep(0.2)
    send(device, 1, b"", fc=0x14)
    await asyncio.sleep(1)
    assert sent_commands(device) == [0x02]


async def test_bad_frames_are_harmless():
    device = resolve()
    for cmd in (1, 3, 4, 5, 0x0F, 0x40):
        send(device, cmd, b"")
    send(device, 3, bytes([1, 2, 3, 0x22, 0, 0]))
    await asyncio.sleep(0.05)
    assert device.endpoints[1].ias_zone.get("zone_status") == 0


async def test_zha_entities():
    device = resolve()
    zha = await zha_device(device)
    entities = {type(entity).__name__: entity for entity in zha.platform_entities.values()}

    zone = entities["IASZone"]
    assert str(zone.device_class) == "opening" or zone.device_class.value == "opening"
    assert "Battery" in entities
    assert "Temperature" in entities

    send(device, 4, status(1))
    assert zone.is_on is True
    send(device, 4, status(0))
    assert zone.is_on is False


async def test_zha_device_name_is_neutral():
    zha = await zha_device(resolve())
    assert zha.manufacturer == "iControl"
    assert zha.model == "Contact sensor (SMC/Visonic)"


async def test_one_failed_message_does_not_stop_pairing():
    device = resolve()
    device._application.request.side_effect = [RuntimeError("no ack"), None, None, None]
    send(device, 3, info())
    await asyncio.sleep(0.05)
    assert sent_commands(device) == PAIRING_COMMANDS


@pytest.mark.parametrize("device_type", [0x01, 0x0D, 0x11, 0x20, 0x24])
async def test_contact_types_are_paired(device_type):
    device = resolve()
    send(device, 3, info(device_type), fc=0x14)
    await asyncio.sleep(0.05)
    assert sent_commands(device) == PAIRING_COMMANDS


async def test_motion_type_is_not_paired(caplog):
    device = resolve()
    send(device, 3, info(0x22), fc=0x14)
    await asyncio.sleep(0.05)
    assert sent(device) == []
    assert any(
        record.name == QUIRK_LOGGER
        and record.levelno == logging.WARNING
        and "0x22" in record.getMessage()
        for record in caplog.records
    )


async def test_secondary_alarm_alone_is_not_open():
    device = resolve()
    send(device, 4, status(0x02))
    assert device.endpoints[1].ias_zone.get("zone_status") == 0


async def test_tamper_battery_trouble_entities():
    device = resolve()
    zha = await zha_device(device)
    entities = list(zha.platform_entities.values())
    contact = next(e for e in entities if type(e).__name__ == "IASZone")
    by_suffix = {
        e.unique_id.rsplit("-", 1)[-1]: e
        for e in entities
        if type(e).__name__ != "IASZone"
    }
    tamper = by_suffix["tamper"]
    low = by_suffix["battery_low"]
    trouble = by_suffix["trouble"]
    assert tamper.device_class == "tamper"
    assert low.device_class == "battery"
    assert trouble.device_class == "problem"

    for b1, expected in (
        (0x00, (False, False, False, False)),
        (0x10, (False, True, False, False)),
        (0x11, (True, True, False, False)),
        (0x20, (False, False, True, False)),
        (0x40, (False, False, False, True)),
        (0x00, (False, False, False, False)),
    ):
        send(device, 4, status(b1))
        state = (contact.is_on, tamper.is_on, low.is_on, trouble.is_on)
        assert state == expected, hex(b1)
