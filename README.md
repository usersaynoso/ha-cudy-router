# Cudy Router for Home Assistant

[![HACS Custom](https://img.shields.io/badge/HACS-Custom-blue.svg)](https://github.com/usersaynoso/ha-cudy-router)
[![Version](https://img.shields.io/github/v/release/usersaynoso/ha-cudy-router?label=version)](https://github.com/usersaynoso/ha-cudy-router/releases)
[![License: GPL v3](https://img.shields.io/badge/License-GPLv3-green.svg)](LICENSE.md)

<a href="https://my.home-assistant.io/redirect/hacs_repository/?owner=usersaynoso&repository=ha-cudy-router&category=integration" target="_blank" rel="noopener noreferrer">
  <img alt="Open your Home Assistant instance and open this repository in HACS" src="https://my.home-assistant.io/badges/hacs_repository.svg">
</a>

`cudy_router` is a community-built Home Assistant integration for Cudy routers that expose a LuCI-based web interface.

It connects directly to the router over your local network, reads the same status and configuration pages you see in the browser, and turns them into Home Assistant entities, devices, and services.

![Cudy Router device page in Home Assistant](docs/images/router-device.png)

## Why use it?

- **See what your network is doing:** signal strength, WAN status, traffic, CPU/RAM, and who is connected.
- **Control it from automations:** pause a device's internet access, switch Wi-Fi or VPN, or reboot the router on a schedule.
- **Stay on top of mobile broadband:** get notified when the 5G signal drops, restart the connection, or switch bands.
- **Handle SMS in Home Assistant:** read and send messages from a built-in panel or from automations.

## Highlights

- Local polling integration with config flow and options flow. No cloud, no account.
- Router-wide sensors for modem/cellular, WAN, LAN, DHCP, VPN, load balancing, Wi-Fi, SMS, traffic, and system status, including CPU/RAM usage when the router reports it.
- Writable router settings as `switch` and `select` entities, where the router supports them.
- Mesh node support with separate devices, per-node LED control, and per-node reboot.
- Connected client devices with per-client controls and optional `device_tracker` entities.
- WISP uplink scan and connect on supported models.
- Reboot buttons and services for SMS, AT commands, 5G connection restart, and band switching.
- Automatic config entry migration from older versions.

## Current Status

| Level | Models |
| --- | --- |
| Tested on real hardware | Cudy P5, Cudy P4, Cudy LT700 |
| Mapped from emulator or firmware page behavior | Several other routers, 4G/5G routers, mesh devices, and extenders |
| Unknown models | Best-effort dynamic detection |

The **Cudy P5** and **Cudy P4** have been tested on real hardware.

The **Cudy LT700** (V1.0, firmware 2.4.21) has also been tested on real hardware with a 4G SIM, including the cellular and Wi-Fi sensors, mesh devices, and sending, reading and deleting SMS.

The integration includes a model capability map so unsupported module families stay hidden instead of showing dead or non-functional entities.

Other mapped models have **not** been tested on real hardware yet. See the [supported routers and compatibility guide](https://github.com/usersaynoso/ha-cudy-router/wiki/Supported-Routers-and-Compatibility) for the full list. If you try one, please share a [compatibility report](https://github.com/usersaynoso/ha-cudy-router/wiki/Router-Compatibility-Reports).

## Requirements

- A Cudy router with the LuCI web interface, reachable from Home Assistant on your local network.
- The router's admin username and password. They are stored in Home Assistant and only sent to your router; see [Privacy and Security](https://github.com/usersaynoso/ha-cudy-router/wiki/Privacy-and-Security).

## Installation

### HACS

Use the button above to open this repository directly in HACS, then download **Cudy Router** and restart Home Assistant.

If the button does not work:

1. Open **HACS** in Home Assistant.
2. Open the menu in the top-right corner.
3. Choose **Custom repositories**.
4. Add `https://github.com/usersaynoso/ha-cudy-router` as an **Integration** repository.
5. Search for **Cudy Router** in HACS and install it.
6. Restart Home Assistant.

### Manual

1. Copy `custom_components/cudy_router` into your Home Assistant `custom_components` directory.
2. Restart Home Assistant.

## Setup

1. Go to **Settings > Devices & Services**.
2. Add the **Cudy Router** integration.
3. Enter the router IP address, username, and password.
4. Your router appears as a device within a minute, with its entities grouped underneath.

The integration normalizes the host automatically. If you enter `192.168.10.1`, it will probe the router and store the working scheme as either `http://192.168.10.1` or `https://192.168.10.1`.

![Cudy Router setup dialog](docs/images/setup-dialog.png)

![Cudy Router integration card](docs/images/integration-card.png)

## Options

Open **Settings > Devices & Services > Cudy Router > Configure** to change:

| Option | Default | What it does |
| --- | --- | --- |
| Automatically add connected devices | Off | Creates client devices and live per-client entities for every connected device. When off, pick specific clients manually. |
| Automatically add device trackers | Off | Creates `device_tracker` entities for connected devices with a MAC address. Automatic connected-device cleanup does not remove trackers. |
| Track guest Wi-Fi clients | Off | Adds a **Guest network clients** sensor and a **Guests present** binary sensor for the router's guest Wi-Fi, including guests joined through a mesh unit. It only adds the count and does not change client device or tracker creation. |
| Show Cudy SMS in sidebar | On | Shows the SMS panel link in the sidebar. The panel stays available by URL when off. |
| Update interval | 60 seconds | How often the router is polled, in seconds. |
| Strict HTTPS | Off | Only talks to the router over HTTPS, never plain HTTP. Turn on HTTPS in the router first. Also offered during setup. |
| HTTPS certificate fingerprint (SHA-256) | Empty | Pins the router's self-signed certificate: the connection is refused, before anything is sent, if the certificate changes. Update it after a firmware update or new certificate. Also offered during setup. |

![Cudy Router options](docs/images/options-dialog.png)

## What It Creates

The integration creates entities on these Home Assistant platforms: `sensor`, `binary_sensor`, `switch`, `select`, `button`, `text`, and `device_tracker`.

Entity availability depends on the router model and firmware. Not every router exposes every page or field.

- **Main router device:** modem/cellular, WAN, traffic, system, CPU/RAM usage when supported, SMS, Wi-Fi, LAN, DHCP, VPN, load balancing, Mesh devices connected, settings, diagnostics, and reboot controls.
- **Mesh node devices:** node identity, firmware, status, IP address, backhaul, connected-device count (with the node's clients as a `clients` attribute), LED control, and reboot controls.
- **Connected client devices:** IP address, connection type, signal, online time, internet access, DNS filter, VPN control, and optional tracking. On a mesh, trackers show which node the client is on as `mesh_node` (and `mesh_node_mac` for a satellite).
- **Guest Wi-Fi (optional):** with **Track guest Wi-Fi clients** on, a guest client count (with guest hostnames as attributes) and a **Guests present** occupancy sensor for "nobody home" automations. A guest has to appear in both the router's device list and its ARP table to count, because the router keeps departed guests in its device list for several minutes.
- **SMS panel:** SMS-capable routers expose an admin-only sidebar panel at `/cudy-router-sms` for inbox, outbox, replies, and composing SMS messages.
- **Cellular band selection (4G/5G models whose settings page has a band picker):** one switch per LTE band (`LTE band B8`) and 5G band (`5G band N78`) the router offers, showing whether the modem may use it. They are disabled by default; enable the ones you want under the router device's entities. Each change saves and applies the router's own settings and restarts the mobile connection for about 15 seconds, and the last band in each list cannot be switched off. To change several bands with one restart, use `cudy_router.set_cellular_bands`. The bands actually in use are shown by the existing band sensor.
- **WISP (supported models):** a **WISP scan** button, a **WISP network** picker, a write-only **WISP password** field, and a **WISP connect** button.

<details>
<summary>Screenshots: mesh node, connected client, and SMS panel</summary>

![Mesh node device page](docs/images/entities-mesh.png)

![Connected client device page](docs/images/entities-client.png)

![Cudy Router SMS panel](docs/images/sms-panel.png)

</details>

## Services

- `cudy_router.reboot_router`
- `cudy_router.restart_5g_connection`
- `cudy_router.switch_5g_band` (network mode: auto, LTE only, 5G NSA)
- `cudy_router.set_cellular_bands` (allowed LTE/5G bands in one save: `enable: [B8, N78]`, `disable: [B20]`, or exact `lte_bands` / `nr5g_bands` lists)
- `cudy_router.send_sms`
- `cudy_router.get_sms` (returns messages with their full text as a response)
- `cudy_router.delete_sms` (deletes messages by their `cfg` id)
- `cudy_router.send_at_command`
- `cudy_router.generate_debug_report` (diagnostics; see Troubleshooting)

SMS-capable routers also fire a `cudy_router_sms_received` event for each new inbox message, with `entry_id`, `cfg`, `phone`, `text`, `timestamp` and `received_at`, so an automation can react to an SMS with an event trigger. Messages already in the inbox when Home Assistant starts are not reported.

Use the optional `entry_id` field to target a specific router when you have multiple Cudy Router entries. See [Services and Example Calls](https://github.com/usersaynoso/ha-cudy-router/wiki/Services-and-Example-Calls) for examples.

![Send SMS action in Developer Tools](docs/images/service-call.png)

## Full Documentation

The detailed user guide lives in the [GitHub wiki](https://github.com/usersaynoso/ha-cudy-router/wiki):

- **Getting started:** [Installation and Setup](https://github.com/usersaynoso/ha-cudy-router/wiki/Installation-and-Setup), [First Run Checklist](https://github.com/usersaynoso/ha-cudy-router/wiki/First-Run-Checklist), [Updating, Removing, and Reinstalling](https://github.com/usersaynoso/ha-cudy-router/wiki/Updating-Removing-and-Reinstalling)
- **Daily use:** [Entities and Device Model](https://github.com/usersaynoso/ha-cudy-router/wiki/Entities-and-Device-Model), [Entity Naming and Finding Entities](https://github.com/usersaynoso/ha-cudy-router/wiki/Entity-Naming-and-Finding-Entities), [Options and Device Trackers](https://github.com/usersaynoso/ha-cudy-router/wiki/Options-and-Device-Trackers), [Connected Devices Explained](https://github.com/usersaynoso/ha-cudy-router/wiki/Connected-Devices-Explained), [Services and Example Calls](https://github.com/usersaynoso/ha-cudy-router/wiki/Services-and-Example-Calls), [Common Automations](https://github.com/usersaynoso/ha-cudy-router/wiki/Common-Automations), [Dashboard Examples](https://github.com/usersaynoso/ha-cudy-router/wiki/Dashboard-Examples), [SMS Panel](https://github.com/usersaynoso/ha-cudy-router/wiki/SMS-Panel)
- **Support:** [Troubleshooting and Diagnostics](https://github.com/usersaynoso/ha-cudy-router/wiki/Troubleshooting-and-Diagnostics), [Troubleshooting by Symptom](https://github.com/usersaynoso/ha-cudy-router/wiki/Troubleshooting-by-Symptom), [Error Messages and Repairs](https://github.com/usersaynoso/ha-cudy-router/wiki/Error-Messages-and-Repairs), [FAQ](https://github.com/usersaynoso/ha-cudy-router/wiki/FAQ), [Known Limitations and Firmware Quirks](https://github.com/usersaynoso/ha-cudy-router/wiki/Known-Limitations-and-Firmware-Quirks), [Privacy and Security](https://github.com/usersaynoso/ha-cudy-router/wiki/Privacy-and-Security)
- **Compatibility and releases:** [Supported Model Matrix](https://github.com/usersaynoso/ha-cudy-router/wiki/Supported-Model-Matrix), [Supported Routers and Compatibility](https://github.com/usersaynoso/ha-cudy-router/wiki/Supported-Routers-and-Compatibility), [Router Compatibility Reports](https://github.com/usersaynoso/ha-cudy-router/wiki/Router-Compatibility-Reports), [Network Setup Examples](https://github.com/usersaynoso/ha-cudy-router/wiki/Network-Setup-Examples), [Release Notes and Upgrade Guide](https://github.com/usersaynoso/ha-cudy-router/wiki/Release-Notes-and-Upgrade-Guide), [Maintainer and Contributor Guide](https://github.com/usersaynoso/ha-cudy-router/wiki/Maintainer-and-Contributor-Guide)

## Known Limitations

- Not every model or firmware exposes every page, so some entities will not appear on every router.
- Some controls only exist on specific models (for example SMS, 5G band switching, WISP, and mesh).
- See [Known Limitations and Firmware Quirks](https://github.com/usersaynoso/ha-cudy-router/wiki/Known-Limitations-and-Firmware-Quirks) for details.

## Troubleshooting

If entities are missing, check that your router model exposes the relevant page or control and that the integration options for automatic or manual client creation are set correctly.

For router-specific entity, WAN, VPN, SMS, mesh, or settings issues, run the `cudy_router.generate_debug_report` action from Home Assistant Developer Tools when a maintainer asks for a live endpoint probe report. It can take a few minutes on some routers, returns a redacted Markdown report, and writes the same report to the Home Assistant log between `CUDY_ROUTER_DEBUG_REPORT_START` and `CUDY_ROUTER_DEBUG_REPORT_END`.

Please use the [bug report form](https://github.com/usersaynoso/ha-cudy-router/issues/new?template=bug_report.yml) and attach the Home Assistant diagnostics file for the Cudy Router integration.

To download diagnostics, open Home Assistant and go to **Settings > Devices & services > Cudy Router**, use the three-dot menu on the affected Cudy Router entry, then choose **Download diagnostics**. Keep the Home Assistant tab open and avoid opening the diagnostics download URL in a new tab, because that can return `401: Unauthorized`. Standard diagnostics use cached integration data so the download can return quickly.

![Download diagnostics menu](docs/images/download-diagnostics.png)

## Contributing

Issues and pull requests are welcome at [github.com/usersaynoso/ha-cudy-router](https://github.com/usersaynoso/ha-cudy-router).

When changing behavior, update the tests and keep the README or wiki in sync with the actual entity surface, options flow, and service list.

## License and Disclaimer

This project is licensed under the [GNU General Public License v3.0](LICENSE.md).

This project is not endorsed, maintained, or supported by Cudy.
