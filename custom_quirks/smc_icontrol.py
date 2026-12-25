"""ZHA quirk for SMC / iControl door and window sensors (SMCDW02-Z, Xfinity Home).

These sensors join as normal Zigbee devices, but everything useful is carried in
manufacturer-specific (0x10A0) frames on the IAS Zone cluster, which they do not list in
their descriptors. They leave after about 5 seconds unless the hub answers their announce
and runs a short pairing exchange.

Adapted from the motion sensor quirk by ScanuNicco (Apache-2.0):
    https://github.com/ScanuNicco/visonic-icontrol-quirk
Changes: contact sensor device types, zone type, DEVICE_CONFIG values and battery range;
only the primary alarm bit counts as open, as in Comcast's hub; a neutral device name,
because the model is not yet known when ZHA names the device; the serial number message
is redacted from this module's debug log.

Protocol reference (Apache-2.0): https://github.com/rdkcentral/zilker-sdk
    source/services/device/core/deviceDrivers/zigbeeClusters/legacySecurityCluster.c
    source/services/device/core/deviceDrivers/zigbeeLegacySecurityCommon/uc_common.c

The original hub delivers some replies inside the APS acknowledgement. Zigpy has no API
for that; the motion sensor also accepts them as ordinary commands.
"""

import asyncio
import dataclasses
import logging

from zha.application import EntityType
from zha.application.platforms.binary_sensor.device_class import BinarySensorDeviceClass
from zha.quirks import DEVICE_REGISTRY, DeviceMatch, DeviceRegistry
from zhaquirks import LocalDataCluster
from zhaquirks.builder import QuirkBuilder
from zhaquirks.device import CustomZigpyDevice
from zigpy.zcl import foundation
from zigpy.zcl.clusters.general import PowerConfiguration
from zigpy.zcl.clusters.measurement import TemperatureMeasurement
from zigpy.zcl.clusters.security import IasZone

# Named so that ZHA's "Enable debug logging" button covers it
_LOGGER = logging.getLogger("zhaquirks.smc_icontrol")

MFG_CODE = 0x10A0
MFG_CODES = (MFG_CODE, 0x4256)  # some firmware sends the second one by mistake
DEVICE_TYPE_ICONTROL = 0xFFFF

# Sensor -> hub
DEVICE_ANNOUNCE = 0x01
DEVICE_INFO = 0x03
DEVICE_STATUS = 0x04
DEVICE_CHECKIN = 0x05
DEVICE_SERIAL = 0x08

# Hub -> sensor
ANNOUNCE_REPLY = 0x02
OK_TO_SLEEP = 0x22
DEVICE_CONFIG = 0x23
DEVICE_PAIRED = 0x24
DEVICE_NUMBER = 0x25

# Frame control bytes: the sensor's own style, and the hub's for ordinary commands
FC_GENERAL = 0x14
FC_CLUSTER = 0x15

# Contact sensors in the iControl device list. SMCDW02-Z is 0x11.
CONTACT_TYPES = {
    0x01: "SMCDW01-Z",
    0x0D: "SMCUD01-Z",
    0x11: "SMCDW02-Z",
    0x20: "MCT-320 SMA",
    0x24: "MCT-302 SMA",
}

# Only has to be unique per hub in the original system; ZHA tells devices apart by IEEE.
DEVICE_NUM = 1
LOW_BATTERY_MV = 2400  # the hub's threshold for this model
FULL_BATTERY_MV = 3000
EMPTY_BATTERY_MV = 2100
HIBERNATE_SECONDS = 30 * 60
NAP_SECONDS = 1
ENABLE_MAGNET_SWITCH = 0x02
ENABLE_EXT_CONTACT = 0x04
ENABLE_ARMED = 0x10
ENABLE_PAIRED = 0x80
ENABLES = ENABLE_MAGNET_SWITCH | ENABLE_EXT_CONTACT | ENABLE_ARMED | ENABLE_PAIRED

# First status byte
STATUS_ALARM = 0x01
STATUS_TAMPER = 0x10
STATUS_LOW_BATTERY = 0x20
STATUS_TROUBLE = 0x40


def config_payload() -> bytes:
    """Build the 13 byte DEVICE_CONFIG payload."""
    return (
        bytes(4)  # low and high temperature limits, unused
        + LOW_BATTERY_MV.to_bytes(2, "little")
        + bytes([DEVICE_NUM, ENABLES])
        + HIBERNATE_SECONDS.to_bytes(2, "little")
        + NAP_SECONDS.to_bytes(2, "little")
        + bytes([0])  # region
    )


class IControlDevice(CustomZigpyDevice):
    """Accept status messages, which come from an endpoint the sensor never lists."""

    def packet_received(self, packet) -> None:
        """Treat iControl traffic from any endpoint as coming from endpoint 1."""
        if packet.cluster_id == IasZone.cluster_id and packet.src_ep not in (0, 1):
            packet = packet.replace(src_ep=1)
        super().packet_received(packet)


class IControlPower(LocalDataCluster, PowerConfiguration):
    """Battery values filled in from status messages."""

    _VALID_ATTRIBUTES = {
        PowerConfiguration.AttributeDefs.battery_voltage.id,
        PowerConfiguration.AttributeDefs.battery_percentage_remaining.id,
    }


class IControlTemperature(LocalDataCluster, TemperatureMeasurement):
    """Temperature filled in from status messages."""

    _VALID_ATTRIBUTES = {TemperatureMeasurement.AttributeDefs.measured_value.id}


class IControlIasZone(LocalDataCluster, IasZone):
    """Translate iControl frames into standard IAS Zone attributes."""

    _CONSTANT_ATTRIBUTES = {
        IasZone.AttributeDefs.zone_type.id: IasZone.ZoneType.Contact_Switch,
        IasZone.AttributeDefs.zone_state.id: IasZone.ZoneState.Enrolled,
    }
    _DEFAULT_VALUES = {IasZone.AttributeDefs.zone_status.id: IasZone.ZoneStatus(0)}

    def __init__(self, *args, **kwargs) -> None:
        """Initialize the cluster."""
        super().__init__(*args, **kwargs)
        self._handshake_task: asyncio.Task | None = None

    def deserialize(self, data: bytes):
        """Leave iControl payloads as bytes; their IDs overlap standard commands."""
        hdr, payload = foundation.ZCLHeader.deserialize(data)
        if hdr.manufacturer in MFG_CODES:
            return hdr, payload
        return super().deserialize(data)

    def handle_message(self, hdr, args) -> None:
        """Handle iControl frames and pass anything else on."""
        if hdr.manufacturer not in MFG_CODES:
            super().handle_message(hdr, args)
            return

        payload = bytes(args)
        _LOGGER.debug(
            "%s: iControl command 0x%02x (%s): %s",
            self.endpoint.device.ieee,
            hdr.command_id,
            hdr.frame_control,
            "<redacted>" if hdr.command_id == DEVICE_SERIAL else payload.hex(" "),
        )
        if hdr.command_id == DEVICE_INFO:
            self._handle_info(payload)
        elif hdr.command_id == DEVICE_ANNOUNCE:
            self._start(self._answer_announce())
        elif hdr.command_id in (DEVICE_STATUS, DEVICE_CHECKIN):
            self._handle_status(payload)

    def _handle_info(self, payload: bytes) -> None:
        if len(payload) < 6:
            _LOGGER.warning("Short iControl info message: %s", payload.hex(" "))
            return
        if payload[3] not in CONTACT_TYPES:
            _LOGGER.warning(
                "iControl device type 0x%02x is not a known contact sensor", payload[3]
            )
            return
        _LOGGER.debug(
            "%s firmware %d.%d.%d", CONTACT_TYPES[payload[3]], *payload[:3]
        )
        self._update_zone(payload[4])
        self._start(self._pair())

    def _handle_status(self, payload: bytes) -> None:
        if len(payload) < 9:
            _LOGGER.warning("Short iControl status message: %s", payload.hex(" "))
            return
        self._update_zone(payload[1])

        millivolts = int.from_bytes(payload[3:5], "big")
        if millivolts:
            span = FULL_BATTERY_MV - EMPTY_BATTERY_MV
            level = max(0.0, min(1.0, (millivolts - EMPTY_BATTERY_MV) / span))
            power = self.endpoint.power
            attrs = PowerConfiguration.AttributeDefs
            power.update_attribute(attrs.battery_voltage.id, round(millivolts / 100))
            power.update_attribute(
                attrs.battery_percentage_remaining.id, round(level * 200)
            )

        whole = int.from_bytes(payload[7:8], "big", signed=True) * 100
        fraction = payload[8] * 10
        self.endpoint.temperature.update_attribute(
            TemperatureMeasurement.AttributeDefs.measured_value.id,
            whole - fraction if whole < 0 else whole + fraction,
        )

    def _update_zone(self, status: int) -> None:
        zone = IasZone.ZoneStatus(0)
        for mask, flag in (
            (STATUS_ALARM, IasZone.ZoneStatus.Alarm_1),
            (STATUS_TAMPER, IasZone.ZoneStatus.Tamper),
            (STATUS_LOW_BATTERY, IasZone.ZoneStatus.Battery),
            (STATUS_TROUBLE, IasZone.ZoneStatus.Trouble),
        ):
            if status & mask:
                zone |= flag
        self.update_attribute(IasZone.AttributeDefs.zone_status.id, zone)

    def _start(self, coro) -> None:
        """Run one exchange at a time, with a newer one replacing the old."""
        if self._handshake_task is not None and not self._handshake_task.done():
            self._handshake_task.cancel()
        self._handshake_task = asyncio.create_task(coro)

    async def _answer_announce(self) -> None:
        """Answer the announce; the sensor sends its info next, or else gives up."""
        await asyncio.sleep(0.7)  # timing known to work
        await self._send(ANNOUNCE_REPLY, b"", FC_GENERAL)

    async def _pair(self) -> None:
        """Run the exchange the original hub performs after the info message."""
        for command, payload in (
            (DEVICE_NUMBER, bytes([DEVICE_NUM])),
            (DEVICE_CONFIG, config_payload()),
            (DEVICE_PAIRED, bytes([1])),
            (OK_TO_SLEEP, bytes([1, 0, 0, 0])),
        ):
            await self._send(command, payload, FC_CLUSTER)

    async def _send(self, command: int, payload: bytes, frame_control: int) -> None:
        """Send an ordinary command. Failures are logged, as later ones may still work."""
        device = self.endpoint.device
        sequence = device.get_sequence()
        header = bytes([frame_control]) + MFG_CODE.to_bytes(2, "little")
        try:
            await self.endpoint.request(
                cluster=self.cluster_id,
                sequence=sequence,
                data=header + bytes([sequence, command]) + payload,
                command_id=command,
                expect_reply=False,
                retries=0,  # the sensor is only awake briefly
            )
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug(
                "iControl 0x%02x (fc 0x%02x) failed: %r", command, frame_control, exc
            )
        else:
            _LOGGER.debug("iControl 0x%02x (fc 0x%02x) sent", command, frame_control)


def zone_flag(flag: IasZone.ZoneStatus):
    """Return a converter that reads one flag out of the zone status."""
    return lambda status: bool(IasZone.ZoneStatus(status) & flag)


def is_icontrol_sensor(device) -> bool:
    """Match on the descriptors, because the sensor reports no maker or model."""
    endpoint = device.endpoints.get(1)
    return (
        device.manufacturer_id == MFG_CODE
        and device.model is None
        and endpoint is not None
        and endpoint.device_type == DEVICE_TYPE_ICONTROL
        and IasZone.cluster_id not in endpoint.in_clusters
    )


# QuirkBuilder insists on a maker or model to match, so build the quirk in a throwaway
# registry and register it for real with the descriptor match instead.
_entry = (
    QuirkBuilder("SMC", "SMCDW02-Z", registry=DeviceRegistry())
    .friendly_name(manufacturer="iControl", model="Contact sensor (SMC/Visonic)")
    .zigpy_device_class(IControlDevice)
    .adds(IControlIasZone)
    .adds(IControlPower)
    .adds(IControlTemperature)
    .binary_sensor(
        attribute_name=IasZone.AttributeDefs.zone_status.name,
        cluster_id=IasZone.cluster_id,
        attribute_converter=zone_flag(IasZone.ZoneStatus.Tamper),
        device_class=BinarySensorDeviceClass.TAMPER,
        unique_id_suffix="tamper",
        fallback_name="Tamper",
    )
    .binary_sensor(
        attribute_name=IasZone.AttributeDefs.zone_status.name,
        cluster_id=IasZone.cluster_id,
        attribute_converter=zone_flag(IasZone.ZoneStatus.Battery),
        device_class=BinarySensorDeviceClass.BATTERY,
        unique_id_suffix="battery_low",
        fallback_name="Battery low",
    )
    .binary_sensor(
        attribute_name=IasZone.AttributeDefs.zone_status.name,
        cluster_id=IasZone.cluster_id,
        attribute_converter=zone_flag(IasZone.ZoneStatus.Trouble),
        device_class=BinarySensorDeviceClass.PROBLEM,
        entity_type=EntityType.DIAGNOSTIC,
        unique_id_suffix="trouble",
        fallback_name="Trouble",
    )
    .skip_configuration()
    .add_to_registry()
)
DEVICE_REGISTRY.register(
    dataclasses.replace(
        _entry,
        device_match=DeviceMatch(applies_to=(), filters=(is_icontrol_sensor,)),
    )
)
