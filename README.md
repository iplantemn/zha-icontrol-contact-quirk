# ZHA quirk for SMC / iControl contact sensors (SMCDW02-Z, Xfinity Home)

[![Tests](https://github.com/iplantemn/zha-icontrol-contact-quirk/actions/workflows/test.yml/badge.svg?branch=main)](https://github.com/iplantemn/zha-icontrol-contact-quirk/actions/workflows/test.yml)
[![Coverage: 100%](https://img.shields.io/badge/coverage-100%25-brightgreen)](https://github.com/iplantemn/zha-icontrol-contact-quirk/actions/workflows/test.yml)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE)

**Experimental.** Tested on one sensor.

## What it fixes

An SMCDW02-Z door/window sensor joins ZHA as `unk_model` by `unk_manufacturer`, has no useful entities, leaves after about 5 seconds, and keeps rejoining (as observed on one sensor). It is waiting for an iControl pairing reply that a normal Zigbee hub never sends. This quirk sends it, and translates the sensor's messages into Home Assistant entities. In ZHA the device appears as **iControl / Contact sensor (SMC/Visonic)**.

## Compatibility

| | |
|---|---|
| Tested | One SMCDW02-Z, firmware 4.0.1, Home Assistant 2026.12, Silicon Labs (EZSP) radio |
| Untested, same protocol | SMCDW01-Z, SMCUD01-Z, MCT-320 SMA, MCT-302 SMA; other firmware, Home Assistant versions and radios |
| Not covered | Motion, smoke, water and other iControl devices; Zigbee2MQTT |

## Entities

| Entity | Notes |
|---|---|
| Opening | Open / closed |
| Tamper | |
| Battery low | The sensor is told to use a 2.4 V threshold |
| Problem | Diagnostic |
| Battery | Percentage, estimated from voltage (2.1 to 3.0 V); voltage is included |
| Temperature | Measured inside the case, so approximate |

## Install

Manual install only; it isn't available through HACS.

1. Copy `custom_quirks/smc_icontrol.py` to `/config/custom_quirks/`.
2. Add this to `configuration.yaml`. If you already have a `zha:` block, add the line to it instead of adding a second block.
   ```yaml
   zha:
     custom_quirks_path: /config/custom_quirks/
   ```
3. Check the configuration, then restart Home Assistant.
4. If the sensor is already in ZHA as an unknown device, delete it.
5. In ZHA, start **Add device**.
6. Hold the tamper switch while inserting the battery, and release it after about 1 second. This is what worked on the one sensor tested.

The sensor may join, drop once and rejoin within about 10 seconds before it settles. That was observed on the one sensor tested, and is normal.

After the restart, `Loaded custom quirks` in the log shows that ZHA read your custom quirks folder. If you have other custom quirks, it doesn't prove that this file loaded; check that there is no `Unexpected exception importing custom quirk 'smc_icontrol'` error.

**Updating:** replace the file and restart Home Assistant.

**Uninstalling:** delete the sensor from ZHA, delete the file, restart. Leave `custom_quirks_path` if you use other custom quirks.

## Known limits

- **Don't install this alongside [ScanuNicco/visonic-icontrol-quirk](https://github.com/ScanuNicco/visonic-icontrol-quirk).** Both match the same devices: an iControl sensor can't be identified until after ZHA has picked a quirk.
- For the same reason, a motion or other iControl sensor added while this quirk is installed is claimed by it, but not paired.
- Temperature and battery percentage are approximations.
- Home Assistant updates can break custom quirks.
- This is a hobby project. Don't rely on it for life safety, or as a replacement for a monitored alarm.

## Troubleshooting

Turn on debug logging (menu path as of Home Assistant 2026.12): **Settings > Devices & services > Zigbee Home Automation > menu > Enable debug logging**.

A good handshake, in the `zhaquirks.smc_icontrol` lines:

1. Command `0x01` received, then `0x02` sent
2. Command `0x03` received, then `SMCDW02-Z firmware 4.0.1`
3. `0x25`, `0x23`, `0x24`, `0x22` sent
4. Command `0x04` received on each open or close

**Before sharing logs:** a full Home Assistant debug log contains the sensor's serial number and IEEE address, because zigpy logs raw radio frames. This quirk only redacts the serial in its own lines. Share only the `zhaquirks.smc_icontrol` lines, and mask the IEEE address at the start of them.

## Protocol

Everything is carried in manufacturer-specific frames (code `0x10A0`) on the IAS Zone cluster (`0x0500`), which the sensor does not list in its descriptors.

| Command | Direction | Meaning |
|---|---|---|
| `0x01` | sensor to hub | Announce |
| `0x02` | hub to sensor | Announce reply |
| `0x03` | sensor to hub | Device info (type, firmware, status) |
| `0x25` | hub to sensor | Device number |
| `0x23` | hub to sensor | Configuration |
| `0x24` | hub to sensor | Paired |
| `0x22` | hub to sensor | OK to sleep |
| `0x04` | sensor to hub | Status (open/closed, tamper, battery, temperature) |
| `0x05` | sensor to hub | Check-in |

## Tests

Python 3.14:

```sh
pip install -r requirements-test.txt
pytest
```

For coverage, add `--cov=custom_quirks --cov-branch`. CI fails if it falls below 100% (lines and branches).

The tests use a simulated radio, so they can't show that a real sensor accepts the handshake. If you try one, please open a device report.

## Credits and license

- Adapted from [ScanuNicco/visonic-icontrol-quirk](https://github.com/ScanuNicco/visonic-icontrol-quirk), the motion sensor quirk and its tests.
- Protocol details from Comcast's [zilker-sdk](https://github.com/rdkcentral/zilker-sdk).

Apache-2.0; see [LICENSE](LICENSE) and [NOTICE](NOTICE).

Not affiliated with or endorsed by Comcast, Xfinity, SMC or Visonic. Names are used only to identify hardware.
