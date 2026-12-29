# Samsung SmartThings washer / dryer – Local Domoticz plugin

**Version 5.0.4 (beta) | December 2026**

A universal Domoticz Python plugin for monitoring compatible Samsung washers and dryers directly over the local network using [SmartThings-Local](https://github.com/QuiteYellow/SmartThings-Local).

**Version 5 replaces the SmartThings Cloud API with local CoAP/DTLS communication. No SmartThings API subscription, OAuth client ID, client secret, PAT or token refresh is required for normal local status monitoring.**

The previous cloud-based version 4.1 remains available in the repository's Git history. Version 5 is read-only and does not change the appliances' SmartThings registration.

## Features

- Supports a washer, a dryer, or both, in one Domoticz hardware entry.
- Power state, current cycle/job state and remaining time.
- Local DTLS authentication with a client certificate and private key.
- Persistent, independent sessions for each enabled appliance.
- Two update modes: **Pull** (periodic reads) and **Hybrid** (event-driven reads plus periodic polling, recommended).
- Configurable shared ON/OFF intervals, applied independently to each appliance.
- Automatic reconnect, bounded timeouts and retention of the last valid state on communication errors.
- Short, bounded retries for contradictory active-machine/idle-job states, without publishing a false finish.
- Existing device IDs, units, idle-state texts and user-defined names are preserved when upgrading in place.
- No separate Python virtual environment, MQTT broker or Home Assistant required.

### Current test status

The author has tested version 5.0.2 on a Samsung WW5000C-family washer and a Samsung DV90DG52A0TELE dryer (DV5000C-family controller), using Linux, Python 3.13.5 and smartthings-local 0.1.29.

| Test | Status |
| --- | --- |
| Local authentication and reading both appliances | Verified |
| Domoticz plugin and persistent DTLS sessions | Verified |
| Periodic polling, including both machines switched off | Verified |
| Hybrid-mode push on power ON and OFF, both appliances | Verified |
| Periodic polling after push and independent intervals | Verified |
| Identical snapshots skip unchanged device values | Offline verified; a duplicate dryer voice announcement is still under investigation |
| Remaining time reset to 0 min while idle | Verified |
| Complete running cycles, remaining-time accuracy and finish notifications | Live testing pending |
| Extended uptime and reconnect after appliance/network outages | Live testing pending |
| Several days of operation (v5.0.2) | Author reports working, with occasional contradictory washer states |
| Transient-state recovery in Pull and Hybrid (v5.0.4) | Offline verified; live appliance testing pending |
| Offline regression tests (v5.0.4) | 33 passed (mocked transport, mapping and sanitized real idle data) |

This is a **beta release**, not a claim of compatibility with every Samsung model or firmware. Please report your appliance model, Python/library version and relevant redacted logs when reporting compatibility issues.

## Requirements

- Domoticz on Linux with Python plugin support.
- System Python **3.11 or later**, available at `/usr/bin/python3`.
- Python pip, Git, the OpenSSL command-line tool, and local network access to each appliance.
- Compatible Samsung firmware and local DTLS credentials accepted by the devices.
- A stable private IPv4 address for each appliance (DHCP reservation recommended).

The tested Python library is pinned to `smartthings-local==0.1.29` in [requirements.txt](requirements.txt). The other required packages, including CBOR and OpenSSL bindings, are installed as dependencies. This plugin uses the system Python executable but loads its dependencies from a private `pythonlibs/` folder **only in the worker subprocesses**. It does not need a venv, and does not require modifying the operating system's Python packages.

## Installation

The following example assumes a Domoticz installation at `/home/domoticz/domoticz`. Adapt this path and the service account to your own system.

> **Upgrading from v4.1?** Read the migration section below before copying files or changing your existing hardware entry. Make a database backup. Do not delete the old devices.

### 1. Identify the Domoticz service account and Python

```bash
ps -eo user,pid,comm | grep '[d]omoticz'
/usr/bin/python3 --version
/usr/bin/python3 -m pip --version
openssl version
git --version
```

If pip, Git or OpenSSL is missing, install the corresponding distribution packages. On Debian-based systems, for example:

```bash
sudo apt install python3-pip git openssl
```

Run the following installation steps as the Domoticz service account, or ensure that account can access the installed files and credentials. If Domoticz runs inside a container, the interpreter, package files and certificates must be available inside that same container.

### 2. Install the plugin files

For a new installation, stop Domoticz using your normal service-control method and clone the repository into its plugins directory:

```bash
DOMOTICZ_HOME=/home/domoticz/domoticz
PLUGIN="$DOMOTICZ_HOME/plugins/SmartThings_Washer_Dryer"

git clone https://github.com/csutihu/Domoticz_plugin_for_Smasung_Washer_Dryer.git "$PLUGIN"
cd "$PLUGIN"
```

Alternatively, download the source archive and extract its contents into the plugin folder. Ensure that `plugin.py`, `local_client.py`, `local_monitor.py` and `requirements.txt` are directly inside the plugin folder, not in an additional nested directory.

For an existing installation, use the migration procedure below instead of cloning over an existing directory.

### 3. Install the Python dependencies (no venv)

Inside the plugin directory:

```bash
/usr/bin/python3 -m pip install --target ./pythonlibs -r requirements.txt
```

Verify that the packages can be imported:

```bash
PYTHONPATH="$PWD/pythonlibs" /usr/bin/python3 -c \
'from smartthings_local.protocol.dtls_session import DtlsCoapSession; import cbor2; import OpenSSL; print("OK")'
```

Expected output: `OK`.

The `--target` option installs the packages inside the plugin directory. Do not use a system-wide pip installation or `--break-system-packages`. If you already tested the pinned package set on the same host and interpreter, you can copy the tested `pythonlibs/` directory instead of reinstalling it.

### 4. Prepare the local client certificate

Local access requires a certificate/private key pair accepted by the appliance firmware. The procedure below is the upstream project's documented default for compatible legacy firmware and worked with both of the author's appliances. It creates certificate files locally, without modifying appliance settings or registration.

Read the upstream [certificate setup instructions](https://github.com/QuiteYellow/SmartThings-Local/blob/main/docs/certificates.md) and [appliance compatibility notes](https://github.com/QuiteYellow/SmartThings-Local/blob/main/docs/appliance-compatibility.md).

With the plugin directory as the current directory and as the Domoticz service user:

```bash
PLUGIN="$PWD"
BOOTSTRAP="$(mktemp -d)"

git clone https://github.com/QuiteYellow/SmartThings-Local.git "$BOOTSTRAP/SmartThings-Local"

umask 077
mkdir -p "$PLUGIN/certs"

OUT_DIR="$PLUGIN/certs" \
PYTHONPATH="$PLUGIN/pythonlibs" \
/usr/bin/python3 "$BOOTSTRAP/SmartThings-Local/setup_cert.py"

chmod 700 "$PLUGIN/certs"
chmod 600 "$PLUGIN/certs/client_fullchain.pem" "$PLUGIN/certs/client.key"
```

The required files are:

```text
SmartThings_Washer_Dryer/
├── plugin.py
├── local_client.py
├── local_monitor.py
├── requirements.txt
├── pythonlibs/
└── certs/
    ├── client_fullchain.pem
    └── client.key
```

Verify the file permissions and that the actual Domoticz service user can read both files. The temporary source checkout is not needed at runtime.

**Important:** this legacy certificate procedure is not a universal Samsung authentication method. Some newer OCF-PKI firmware requires a different, legitimately authorized per-device credential. If authentication fails, consult the [upstream compatibility documentation](https://github.com/QuiteYellow/SmartThings-Local/blob/main/docs/ocf-pki-laundry.md); do not reset or remove the appliance from SmartThings or alter its security resources to force compatibility.

The plugin uses the upstream library's legacy server-verification behavior by default. This is not equivalent to a pinned, independently verified hardware certificate. Use a trusted local network and never expose the appliance DTLS/CoAP ports to the Internet.

By default, both appliances use the same local certificate pair. To supply different credentials for each appliance, copy [local_credentials.example.json](local_credentials.example.json) to `local_credentials.json` and set the appropriate certificate and key paths. Paths are relative to the configuration file. Advanced per-device verification settings are possible through that file, as described in the [library API documentation](https://github.com/QuiteYellow/SmartThings-Local/blob/main/docs/api.md); these advanced authentication profiles have not been tested with this plugin.

### 5. Find the devices and run a test before starting Domoticz

Find each appliance's LAN IP address in your router's DHCP lease list and reserve the address. Switch the appliances on for the initial test; there is no need to run a program.

Replace the example addresses below with your own.

```bash
cd "$PLUGIN"

# Optional: discover the washer's advertised secure port
PYTHONPATH="$PWD/pythonlibs" /usr/bin/python3 local_client.py \
  --kind washer --endpoint 192.168.1.110 --discover

# Read washer status
PYTHONPATH="$PWD/pythonlibs" /usr/bin/python3 local_client.py \
  --kind washer --endpoint 192.168.1.110 --dump

# Read dryer status
PYTHONPATH="$PWD/pythonlibs" /usr/bin/python3 local_client.py \
  --kind dryer --endpoint 192.168.1.111 --dump
```

A successful query reports `"ok": true` and a normalized state, for example:

```json
{"ok": true, "port": 49154, "state": {"power": "off", "job": "none", "remaining": 0}}
```

A successful DTLS connection alone is not enough: the device must also return usable status data from `GET /device/0` (CoAP response 2.05).

If automatic port discovery is ambiguous, specify the verified secure port, e.g. `192.168.1.110:49154`. Port 49154 is not universal; ports may change after a device restart.

Do not run the standalone test simultaneously with the active Domoticz monitor of the same appliance.

### 6. Start Domoticz and configure the hardware

Start Domoticz again. For a service called `domoticz`, the command is usually:

```bash
sudo systemctl start domoticz
```

Open **Setup → Hardware** in Domoticz. For new installations, add a hardware instance of type **Samsung SmartThings Washer/Dryer Local**. For upgrades, edit the existing Samsung hardware entry instead.

| Field | Default / recommended value | Description |
| --- | --- | --- |
| Washer local IP[:port] | Empty | Washer IP; optional verified secure port |
| Dryer local IP[:port] | Empty | Dryer IP; optional verified secure port |
| ON State Polling Interval (sec) | 60 | Interval when that appliance is ON or reports an active cycle |
| OFF State Polling Interval (sec) | 600 | Interval when that appliance is OFF and idle |
| Update mode | Pull only (default) | Pull or Hybrid (recommended) |
| Debug (0 = off, 1 = on) | 0 | Set to 1 during initial tests |

Fill only the IP address for the appliance(s) you own. An empty field or `None` disables the corresponding device; both fields may be populated for combined monitoring. Intervals have a minimum of 60 seconds. Use `OFF=60` or `OFF=300` during testing for faster initial start detection if appropriate.

Select the update mode explicitly if the field is empty after an upgrade. Internally, an empty or unrecognized mode falls back to Pull. A saved experimental v5.0.3 Push selection is treated as Hybrid; select Hybrid and save the hardware configuration.

Save the hardware entry, enable it if necessary and check the Domoticz log.

## Update modes: Pull and Hybrid

Version 5 uses one sustained CoAP-over-DTLS session for each enabled appliance, rather than performing a new authentication for every read.

**Pull only:** the worker queries the current local status at the ON or OFF interval applicable to that appliance.

**Hybrid:** the client also subscribes to two Samsung vendor resources using CoAP OBSERVE:

- `/power/vs/0`
- `/operational/state/vs/0`

An unsolicited device notification triggers an authenticated status read; it is not directly treated as a complete state snapshot. Requests are coalesced with a five-second minimum gap. In Hybrid mode, periodic reads remain active as a fallback and are scheduled independently for each machine after its last read.

Both modes use short CoAP keepalives (25 seconds without a read). OBSERVE subscriptions are renewed every six hours in Hybrid. Keepalives and worker health messages do not prove that the appliance is still delivering notifications.

```mermaid
flowchart TD
    W[Samsung washer] <-->|CoAP / DTLS| WM[Washer monitor]
    D[Samsung dryer] <-->|CoAP / DTLS| DM[Dryer monitor]
    WM --> P[Domoticz plugin]
    DM --> P
    P --> S[Existing switch and text devices]
    S --> A[dzVents / notifications / Sonos]
```

The author's washer and dryer have both demonstrated power ON/OFF push notifications. Firmware behavior varies: some devices may not deliver notifications, or may stop sending them if Samsung cloud connectivity is unavailable. Hybrid is therefore recommended for completion notifications, because periodic GETs remain available if a notification is missed. Local GETs remain authoritative. The experimental standalone Push option from v5.0.3 has been removed.

With **Debug=1**, a true notification-triggered read is identifiable in the log:

```text
[washer] DTLS connected
[WASHER] Power=off, Job=none, Remaining=0
[washer] Source=initial, DTLS port=49154

[WASHER] Power=on, Job=none, Remaining=0
[Update] WM_Power: On
[washer] Source=push, DTLS port=49154

[WASHER] Power=on, Job=none, Remaining=0
[washer] Source=poll, DTLS port=49154
```

The internal `Power=on` and Domoticz switch text `On` intentionally differ in capitalization. Both update modes use the same mapping. If a read matches the current Domoticz device value, the plugin skips its update. This avoids unnecessary automation events but does not guarantee exactly one voice announcement for every appliance cycle.

With Debug=1, `Source=retry` identifies a successful retry after an inconsistent status reading.

## Updating from local v5.0.2 or v5.0.3

Stop Domoticz and back up the existing plugin files outside the plugins directory. Replace `plugin.py`, `local_client.py`, `local_monitor.py` and the documentation with the v5.0.4 files. Keep the existing `pythonlibs/`, `certs/` and any `local_credentials.json` unchanged. No new certificates or dependency installation are needed for this upgrade. Restart Domoticz and confirm the same hardware and device IDs are retained. The currently selected Pull or Hybrid mode continues to work. A saved experimental Push selection is treated as Hybrid; select Hybrid and save the hardware configuration.

## Migrating from the cloud plugin (v4.1)

The local release preserves the existing hardware key, `SmartThingsWasherDryer`, and the six device IDs and units. **Do not remove and re-add the hardware** if you want to keep idx values and existing dzVents bindings.

1. Back up the Domoticz database and the previous plugin directory. Keep the backup outside the plugins directory: duplicate plugin keys can disrupt plugin loading. Protect the backup because it may contain OAuth tokens or secrets.
2. Disable voice notifications temporarily while synchronizing the new plugin, particularly if your old cloud data may be stale.
3. Download or clone the new release into a separate staging directory. Install its Python libraries and generate/test certificates using the preceding steps.
4. Stop Domoticz. In the existing plugin folder, replace `plugin.py` and add `local_client.py`, `local_monitor.py`, `requirements.txt`, `README.md`, `README.txt` and the optional credentials example. Copy the tested `pythonlibs/` and `certs/` directories, preserving the necessary read permissions. The old `token_manager.py`, `st_tokens.json` and OAuth guide are no longer required at runtime; archive them securely rather than publishing private configuration.
5. Start Domoticz. If the previous configuration contained cloud Device IDs, replace them with LAN IP addresses in the same Washer/Dryer fields. Select Pull or Hybrid (recommended for initial testing; the previous Client ID field is now the update mode). Old OAuth fields are unused.
6. Verify that the existing device names, idx values and status updates are unchanged. Re-enable the voice scripts after confirming the initial state.

To roll back, restore the previous plugin files and hardware configuration from your backups. The old Cloud API may still require an available SmartThings API plan; the local plugin does not fall back automatically to it.

## Created Domoticz devices

| Unit | Device ID | Default name | Type |
| --- | --- | --- | --- |
| 1 | `WM_Power` | Washer Status (ON/OFF) | Switch |
| 2 | `WM_JobState` | Washing Cycle | Text |
| 3 | `WM_Remaining` | Washer Remaining Time (min) | Text |
| 4 | `DR_Power` | Dryer Status (ON/OFF) | Switch |
| 5 | `DR_JobState` | Drying Cycle | Text |
| 6 | `DR_Remaining` | Dryer Remaining Time (min) | Text |

Only configured appliances get new devices. Existing devices are reused by Device ID. Disabling an appliance does not delete its devices or their history. The integration is read-only; the Power switches display the physical state.

### Local data mapping

Status is read from the appliance's CBOR collection at `GET /device/0`. The plugin prefers the Samsung vendor representations and uses a standard OCF representation when the corresponding vendor state is missing.

| Data | Samsung resource/property | Standard OCF fallback |
| --- | --- | --- |
| Power | `/power/vs/0` → `x.com.samsung.da.power` | `/power/0` → `value` |
| Cycle state | `/operational/state/vs/0` → `x.com.samsung.da.progress` | `/operational/state/0` → `currentJobState` |
| Remaining time | `/operational/state/vs/0` → `x.com.samsung.da.remainingTime` | `/operational/state/0` → `remainingTime` |

Cycle names are converted to lower case; `Finish` becomes `finished`, and `None` becomes `No active wash` or `No active dry`. Remaining time uses HH:MM:SS rounded up to whole minutes; idle and finished states always report `0 min` even if an appliance returns a default program duration.

Missing, inconsistent or failed readings retain the last valid state; they are not converted to fabricated OFF or completion values. Each worker reconnects independently following communication errors. During an outage, previously shown values may be stale.

If the machine reports Run/Active/Paused while its job is None, v5.0.4 treats the reading as potentially transitional. It keeps all last valid values and retries up to three times, five seconds apart, on the same connection. Debug mode logs the first inconsistency and its resolution. If the contradiction persists through all three retries, the worker logs an error once per unresolved episode. Other invalid responses and communication failures remain errors. No OFF or finished state is inferred from this contradiction.

### Automation example: dzVents and voice notifications

The original v4.1 workflow remains supported: trigger on the Washing Cycle or Drying Cycle text device, detect a completion transition, then run a shell script that plays a prepared MP3 through Sonos or another audio system. Update your own automation only after testing a full natural program end.

A transition from active state to idle can also occur after cancellation. Do not assume every transition to idle proves a successful completion. The plugin updates remaining time before the cycle text, which supports the existing washer timing-based filter-cleaning heuristic. Full-cycle and voice-notification behavior has not yet been verified on live hardware in this beta.

Debug mode also logs changes in reported maintenance/alert information, including washer `WashingTimes_`, `DrumCleanProposal_` and dryer `EmptyingTheBucket_`, plus the `/alarms/vs/0` resource. Their meaning is still being investigated. This is not a confirmed water-full or filter-clogged notification implementation.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| Plugin does not appear in Hardware | Restart Domoticz, reload the browser, check Python plugin support and that plugin.py is directly in the plugin folder. Do not create two plugins with the same key. |
| Update mode field blank after migrating | Explicitly select Pull or Hybrid and save. |
| Old UUIDs appear in IP fields | Replace the previous cloud Device IDs with local IP addresses. |
| Worker cannot import a library | Verify pythonlibs/ and repeat the import test as the Domoticz service account. |
| Missing certificate or key | Confirm certs/ location and read permissions. |
| Authentication rejected / unknown CA | Check relevant upstream firmware compatibility. Do not try to force ownership changes. |
| Timeout or lost connection | Check device Wi-Fi, network segmentation, firewall and secure port. Last valid status is intentionally retained. |
| No push events | Enable Hybrid and Debug=1, switch an appliance on/off, and look for Source=push. Periodic reads still work in Hybrid if there are no events. |
| Active machine with job=None after 3 retries | Contradictory status persisted. Last valid values retained; share a redacted log and note the physical appliance state. |
| dzVents EventHelpers.lua: missing hardwareName | A separate Domoticz runtime error; inspect the surrounding event logs and Domoticz version. This plugin update does not modify dzVents. |
| Remaining time is 0 | Normal for idle/finished states. If active, check the reported job state and log errors. |

A Domoticz build may restrict spawning external Python worker processes. This design was verified on the author's Linux Domoticz server; other builds may require an alternate worker architecture.

For a separate diagnostic (stop the Domoticz monitor for that appliance first):

```bash
PYTHONPATH="$PWD/pythonlibs" /usr/bin/python3 local_monitor.py \
  --kind washer --endpoint 192.168.1.110 \
  --on-interval 60 --off-interval 60 --observe --debug
```

Press Ctrl+C to stop the diagnostic before restarting the Domoticz hardware. Share redacted logs only; never share private keys or real cloud credentials.

Offline tests:

```bash
/usr/bin/python3 -m unittest discover -s tests -v
```

## Security and privacy

No certificates, private keys, live cloud tokens, user-specific addresses, dependency directories or private logs are included in this repository. The `.gitignore` excludes runtime credentials and libraries. It does not remove a file that was previously tracked: review staged files before every commit. Keep a previously exposed credential revoked/rotated, since removing it from the latest commit does not erase Git history.

The local status-monitoring path does not call the paid SmartThings Cloud API. The appliances may still use Samsung cloud connectivity for their own functions, including firmware-dependent OBSERVE behavior.

## Changelog

- **v5.0.4 beta – December 2026:** Removed experimental standalone Push mode; retained Pull and Hybrid, bounded transient-state retries, existing device mappings, and compatibility with earlier configurations.
- v5.0.3 beta – December 2026: Added experimental Push-only mode; bounded retries for contradictory active-machine/None job snapshots; retained all existing device mappings and update modes.
- v5.0.2 beta – December 2026: Migration to local SmartThings-Local (CoAP/DTLS); persistent per-appliance workers; optional Hybrid push + pull; isolated dependencies without a venv; preserved existing Domoticz values; debug diagnostics.
- v4.1 – Cloud plugin stability and JobState-based remaining-time handling.
- v4.0 – Universal washer/dryer selection.
- v3.9 – Initial combined washer and dryer integration.

## Credits

- Original Domoticz plugin: **csutihu**.
- Protocol library: [QuiteYellow / SmartThings-Local](https://github.com/QuiteYellow/SmartThings-Local) (MIT).
- Additional OCF resource references: [mbillow / LocalThings](https://github.com/mbillow/localthings).
- Built for the [Domoticz](https://www.domoticz.com/) Python plugin framework.

This is an independent community project, not affiliated with Samsung or SmartThings. The upstream Python library is installed as an external dependency, not copied into this repository.
