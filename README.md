# evcc-huawei-scharger-ocpp-bridge

Use a Huawei SCharger wallbox with [evcc](https://evcc.io) through a small OCPP bridge.

evcc has [deprecated](https://github.com/evcc-io/evcc/pull/37385) its own template for this charger. The bridge
speaks OCPP 1.6 with the charger, works around its quirks, and offers evcc a plain HTTP interface that is used as a
*user-defined device*.

```
charger ──OCPP 1.6, port 8890──> bridge ──HTTP, port 8891──> evcc (type: custom)
```

> **Unofficial project.** Not affiliated with or endorsed by Huawei or evcc. Names are used only to describe
> compatibility. **Use at your own risk:** this software controls a high-power electrical load. It does not replace
> any protective device. Set `max_power` so that it never exceeds your fuse, your wiring and the approval of your
> grid operator. The limit configured in the charger itself must be correct as well.

## What it does

- starts, pauses, resumes and controls the charging power, without replugging the cable
- starts only after the charger has confirmed the power limit
- retries failed starts a limited number of times, and restarts transactions that deliver no power
- drops implausible meter readings
- survives restarts of the bridge and reconnects of the charger

## Tested with

| | |
|---|---|
| Works | SCharger-22KT-S0, firmware V100R023C10SPC220, three phases, 4.2 to 11 kW, evcc 0.321.1, Ubuntu 24.04 |
| Not tested | SCharger-7KS-S0, other firmware, single-phase installations, 22 kW, `pause_mode = zero` with a real charger, username and password with a real charger, Docker with a real charger (simulator only) |
| Does not work | switching between one and three phases (the charger ignores or rejects it) |

So far this has been tested on **one** charger. Reports about other models and firmware versions are welcome.

## Installation

For Docker see [below](#docker). Otherwise you need a Linux machine with systemd and Python 3.8 or newer, ideally the one that runs evcc. On Debian and Ubuntu
the installer fetches the only dependency, `python3-aiohttp`.

```bash
git clone https://github.com/hpoeppel/evcc-huawei-scharger-ocpp-bridge.git
cd evcc-huawei-scharger-ocpp-bridge
sudo ./install.sh
```

This installs to `/opt/evcc-huawei-scharger-ocpp-bridge` and creates the service `evcc-huawei-scharger-ocpp-bridge` and the system user
`evcc-scharger`. For another directory use `sudo ./install.sh /your/path`. To update, run `git pull` and
`sudo ./install.sh` again; your configuration is kept.

Then check `/opt/evcc-huawei-scharger-ocpp-bridge/evcc-huawei-scharger-ocpp-bridge.conf`, **above all `max_power`**, and restart the service:

```bash
sudo systemctl restart evcc-huawei-scharger-ocpp-bridge
```

## Docker

The bridge needs no systemd, it also runs as a container. Do not run it as a service and in Docker at the same time.

```bash
git clone https://github.com/hpoeppel/evcc-huawei-scharger-ocpp-bridge.git
cd evcc-huawei-scharger-ocpp-bridge
cp evcc-huawei-scharger-ocpp-bridge.conf bridge.conf    # then check max_power in bridge.conf
docker compose up --build --detach
```

After changing `bridge.conf`: `docker compose restart`. To update: `git pull`, then
`docker compose up --build --detach`. The log is shown by `docker compose logs -f`. The settings `host` and `port` in
section `[api]` and `port` in section `[ocpp]` stay as they are; change the published ports in `compose.yaml` instead.
In the FusionSolar app enter the IP address of the **Docker host**.

How evcc reaches the bridge depends on where both run. Replace the address in `evcc-charger.yaml` accordingly:

| Bridge | evcc | Address in `evcc-charger.yaml` |
|---|---|---|
| Docker | installed directly, or container with `network_mode: host` | `127.0.0.1` (unchanged) |
| Docker | container in the same Compose file | `scharger-bridge` |
| systemd service | container with `network_mode: host` | `127.0.0.1` (unchanged) |
| systemd service | container with its own network | `host.docker.internal`, see below |

**Both in one Compose file:** copy the service `scharger-bridge` and the volume from [`compose.yaml`](compose.yaml)
into the Compose file of evcc, set `build:` to the directory of this repository and adjust the path of `bridge.conf`.
The line that publishes port 8891 can be removed. This prints the matching evcc configuration:

```bash
sed 's/127.0.0.1/scharger-bridge/' evcc-charger.yaml
```

**Bridge as service, evcc in its own Docker network:** set `host = 172.17.0.1` in section `[api]` (the usual address
of the Docker bridge, check with `ip addr show docker0`), restart the bridge and add this to the evcc service:

```yaml
    extra_hosts:
      - "host.docker.internal:host-gateway"
```

A firewall on the host may have to allow port 8891 from the Docker networks.

## Setting up the charger

All settings are made in the FusionSolar app. Names may differ slightly between app versions. The orange frames mark
what matters here.

### 1. Charging mode

Open the charger in the app, select **Charge Now** instead of *Scheduled Charging*, and leave **Green Power
Preferred** off, because evcc takes care of PV surplus. Then open the menu at the top right.

In the settings, open **Scheduled Charging** and delete or switch off every schedule. While a schedule is active, even
one from 00:00 to 23:59, the charger rejects every new start after a pause until the cable is replugged.

<p>
  <img src="docs/images/charger.png" width="230" alt="Charger page with Charge Now selected and Green Power Preferred off">
  <img src="docs/images/settings.png" width="230" alt="Settings page with Scheduled Charging and Advanced Settings">
  <img src="docs/images/scheduled-charging.png" width="230" alt="Scheduled Charging without any schedule">
</p>

### 2. Identity authentication

Under **Advanced Settings**, switch on **Identity Authentication**. Otherwise the charger starts by itself for a few
seconds whenever you plug in. You do not need a card or Bluetooth for charging: the bridge releases each charge
automatically.

<p><img src="docs/images/advanced-settings.png" width="230" alt="Advanced Settings with Identity Authentication switched on"></p>

### 3. OCPP connection

The OCPP settings are in the installer menu of the charger. To get there:

1. In the app, open the tab **Services** and tap **Device Commissioning**.
2. Tap **Connect to another WLAN** and connect your phone to the WLAN of the charger. Its name is `SCharger-` followed
   by model and serial number.
3. Tap **Log in** next to that WLAN, switch the user to **Installer** and enter the password. If you do not have it,
   ask the company that installed your charger.

<p>
  <img src="docs/images/services.png" width="230" alt="Services tab with Device Commissioning">
  <img src="docs/images/connect-device.png" width="230" alt="Connect Device page with the WLAN of the charger and Log in">
</p>

Then open **Maintenance > Third-party management system > OCPP Settings**:

<p>
  <img src="docs/images/maintenance.png" width="230" alt="Maintenance tab with Third-party management system">
  <img src="docs/images/third-party-system.png" width="230" alt="Third-party management system with OCPP Settings">
  <img src="docs/images/ocpp-settings.png" width="230" alt="OCPP Settings with Comm. parameters and Authentication Mode">
</p>

Set **Authentication Mode** to *Insecure transmission with basic authentication*. The bridge does not support
certificates. Then open **Comm. parameters**:

| Field | Value |
|---|---|
| Connect to Business Platform | `IP` |
| Business platform vendor | `evcc` |
| IP address | address of the machine that runs the bridge |
| Path | a short name such as `wallbox`, without `ws://` or slashes |
| Port | `8890` |
| Username, Password | may stay empty; optional protection, see [Security](#security) |

On the same *Maintenance* tab, check that **Maximum Power**, **Derated charge current** and **Rated current of main
circuit breaker** match your installation. These limits protect you even if the bridge or evcc fails. Have an
electrician check them if you are unsure.

If a firewall is active on the machine: `sudo ufw allow from <charger IP> to any port 8890 proto tcp`

After a few minutes `curl http://127.0.0.1:8891/` should show `"connected": true`.

## Setting up evcc

Add a charger as *user-defined device*, paste the content of [`evcc-charger.yaml`](evcc-charger.yaml) and assign it
to your loadpoint. In `evcc.yaml` it looks like this:

```yaml
chargers:
  - name: scharger
    type: custom
    # followed by the content of evcc-charger.yaml, indented by four spaces
```

Settings of the loadpoint: fixed to three phases, 6 A minimum, maximum according to your installation. The charger
needs 4.2 kW to start, so the bridge raises 6 A (4.14 kW) to that value. Every pause switches the contactor, so
choose generous enable and disable delays for PV charging, for example 5 and 10 minutes.

evcc is funded by its [sponsors](https://docs.evcc.io/en/sponsorship). Please consider supporting it.

## Security

- **Never expose ports 8890 and 8891 to the internet.** The traffic is not encrypted.
- Port 8890 is open in your home network. Without a password any device there can pose as the charger. To prevent
  this, restrict the port to the charger with a firewall, or set `username` and `password` in the configuration of the
  bridge and enter the same values in the app. If they do not match, the charger cannot connect and the log shows
  `rejected charger login`.
- The HTTP API has no login. By default it is reachable from the local machine only. Keep it that way, or limit it to
  the Docker network.

## Operation

```bash
curl http://127.0.0.1:8891/                      # overview, look at "problem" first
journalctl -u evcc-huawei-scharger-ocpp-bridge -f            # live log
journalctl -u evcc-huawei-scharger-ocpp-bridge --since "15 min ago" --no-pager
journalctl -u evcc-huawei-scharger-ocpp-bridge --since today > bridge.log
```

By default the log shows only what matters: connections, status changes, starts, stops and power limits. For
troubleshooting set `ocpp = true` in section `[log]` of the configuration and restart the bridge. It then logs every
OCPP message. Card ids and serial numbers are masked. Host name, IP address and station id are not.

- Stop charging in evcc. If you stop in the app while evcc wants to charge, the bridge starts again after a minute.
- If evcc or the bridge fails, the charger continues with the last limit. With Identity Authentication on, new charges
  then have to be released by app or card.

| Symptom | Likely cause |
|---|---|
| `Power limit … rejected` | The firmware does not accept power control. With `require_profile = false` you can still switch on and off; the limit in the app then applies. |
| Status `Unavailable`, starts are rejected | *Scheduled Charging* is active |
| Charger starts by itself when plugged in | *Identity Authentication* is off |
| `"connected": false` | Wrong address, port or password in the app, or a firewall |

## HTTP API

| Request | Result |
|---|---|
| `GET /` | overview as JSON |
| `GET /status` | `A` not connected, `B` connected, `C` charging, `F` error |
| `GET /enabled` | `true` or `false` |
| `GET /power`, `/energy`, `/current/1` to `/current/3` | W, kWh, A |
| `POST /enable` | body `true` or `false` |
| `POST /maxcurrent` | body in A per phase, for example `10.5` |

While the charger is not connected, requests are answered with status 503.

## Uninstall

```bash
sudo systemctl disable --now evcc-huawei-scharger-ocpp-bridge
sudo rm /etc/systemd/system/evcc-huawei-scharger-ocpp-bridge.service
sudo rm -r /opt/evcc-huawei-scharger-ocpp-bridge
sudo userdel evcc-scharger
```

## Development

The bridge is a single file. The tests run it against a simulated charger that reproduces the quirks seen in the
field:

```bash
pip install aiohttp
python3 tests/test_bridge.py
```

## Made with AI

Code, tests and documentation of this project were written largely by Claude, an AI assistant made by Anthropic,
guided by the maintainer, who tested the bridge on his own charger. Please keep this in mind when you review or rely
on it.

## Support

This is a spare-time project, offered as it is. Issues and pull requests are welcome, but there is no promise of an
answer or a fix.

## Thanks

To the evcc project, and to U3mi1988 and the testers of [evcc PR #35985](https://github.com/evcc-io/evcc/pull/35985),
whose analysis of the pause behaviour inspired the resume logic.

## License

[MIT](LICENSE)

The screenshots show the FusionSolar app by Huawei and serve only to explain the settings. They are not covered by the
MIT license.
