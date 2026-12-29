"""
<plugin key="SmartThingsWasherDryer" name="Samsung SmartThings Washer/Dryer Local" author="csutihu" version="5.0.4" wikilink="https://github.com/csutihu/Domoticz_plugin_for_Smasung_Washer_Dryer">
    <description>
        <h2>Samsung SmartThings Washer/Dryer Local (beta 4)</h2>
        <p>Read-only monitoring of compatible Samsung appliances over local CoAP/DTLS using smartthings-local. No SmartThings Cloud API, OAuth or MQTT required at runtime.</p>
        <h3>Operating modes</h3>
        <ul>
            <li>Washer only: enter the washer IP; leave dryer empty.</li>
            <li>Dryer only: enter the dryer IP; leave washer empty.</li>
            <li>Both: enter both IP addresses.</li>
        </ul>
        <p>Use a private IPv4 address, optionally followed by :DTLS port. Empty or None disables that appliance. See README.txt for certificate setup and compatibility testing.</p>
        <p>The existing ON/OFF, cycle and remaining time devices are preserved when upgrading the existing hardware in place.</p>
        <p>One shared ON and OFF interval setting, applied independently to each appliance. A persistent DTLS session reduces handshakes. Pull uses scheduled GETs; Hybrid adds OBSERVE with periodic GET fallback. A failed read retains the last valid values; contradictory active-machine/idle-job states are retried up to three times.</p>
    </description>
    <params>
        <param field="Mode4" label="Washer local IP[:port] (optional)" width="300px" required="false"/>
        <param field="Mode6" label="Dryer local IP[:port] (optional)" width="300px" required="false"/>
        <param field="Mode1" label="ON State Polling Interval (sec)" width="60px" required="true" default="60"/>
        <param field="Mode5" label="OFF State Polling Interval (sec)" width="60px" required="true" default="600"/>
        <param field="Mode2" label="Update mode" width="220px">
            <options>
                <option label="Pull only (default)" value="pull" default="true"/>
                <option label="Hybrid (push + pull, recommended)" value="hybrid"/>
            </options>
        </param>
        <param field="Port" label="Debug (0 = off, 1 = on)" width="40px" required="true" default="0"/>
    </params>
</plugin>
"""

import ipaddress
import json
import os
import subprocess
import time
from pathlib import Path

import Domoticz

# Preserve v4.1 Units, DeviceIDs, names, types and texts for existing automations.
DEVICES = {
    "washer": ((1, "WM_Power", "Washer Status (ON/OFF)"),
               (2, "WM_JobState", "Washing Cycle"),
               (3, "WM_Remaining", "Washer Remaining Time (min)")),
    "dryer": ((4, "DR_Power", "Dryer Status (ON/OFF)"),
              (5, "DR_JobState", "Drying Cycle"),
              (6, "DR_Remaining", "Dryer Remaining Time (min)")),
}
IDLE = {"washer": "No active wash", "dryer": "No active dry"}
HEARTBEAT = 5
WORKER_TIMEOUT = 90
RESTART_DELAY = 30
MAX_BUFFER = 65536


def normalize_endpoint(text):
    text = (text or "").strip()
    if not text or text.lower() == "none":
        return ""
    # Fail closed on old SmartThings UUIDs instead of using them as hostnames.
    host, sep, port_text = text.partition(":")
    addr = ipaddress.IPv4Address(host)
    if not (addr.is_private and not addr.is_loopback and not addr.is_unspecified
            and not addr.is_link_local and not addr.is_reserved):
        raise ValueError("Only private IPv4 addresses are accepted")
    if sep and not 1 <= int(port_text) <= 65535:
        raise ValueError("Invalid UDP port")
    return text


def interval(value, default):
    try:
        return max(60, int(value))
    except (TypeError, ValueError):
        return default


class SmartThingsWMPlugin:
    def __init__(self):
        self.endpoints = {}
        self.workers = {}
        self.ready = False
        self.restart_due = {}
        self.last_diagnostics = {}
        self.mode = "pull"
        self.debug = False
        self.poll_on_sec = 60
        self.poll_off_sec = 600
        self.root = Path(__file__).resolve().parent
        self.python = Path("/usr/bin/python3")
        self.pythonlibs = self.root / "pythonlibs"
        self.worker = self.root / "local_monitor.py"

    def _find(self, device_id):
        return next((unit for unit in Devices if Devices[unit].DeviceID == device_id), None)

    def _create_devices(self, kind):
        for index, (unit, ident, name) in enumerate(DEVICES[kind]):
            if self._find(ident) is not None:
                continue
            if unit in Devices:
                raise ValueError("Unit %d is already occupied by another device" % unit)
            params = dict(Unit=unit, Name=name, DeviceID=ident)
            if index == 0:
                params.update(Type=244, Subtype=73, Switchtype=0)
            else:
                params["TypeName"] = "Text"
            Domoticz.Device(**params).Create()

    def onStart(self):
        self.ready = False
        self.endpoints = {}
        self.restart_due = {}
        self.last_diagnostics = {}
        mode = str(Parameters.get("Mode2", "pull")).strip().lower()
        # v5.0.3 briefly offered push-only; migrate any saved selection safely.
        if mode == "push":
            Domoticz.Log("Former Push-only mode is no longer available; using Hybrid. Select Hybrid and save the hardware configuration.")
            mode = "hybrid"
        self.mode = mode if mode in ("pull", "hybrid") else "pull"
        self.debug = Parameters.get("Port", "0") == "1"
        Domoticz.Debugging(1 if self.debug else 0)
        self.poll_on_sec = interval(Parameters.get("Mode1"), 60)
        self.poll_off_sec = interval(Parameters.get("Mode5"), 600)
        for kind, field in (("washer", "Mode4"), ("dryer", "Mode6")):
            try:
                ep = normalize_endpoint(Parameters.get(field, ""))
                if ep:
                    self.endpoints[kind] = ep
            except (ValueError, TypeError):
                Domoticz.Error("[%s] Invalid local IPv4[:port] in %s. Replace any old cloud Device ID." % (kind, field))
        if not self.endpoints:
            Domoticz.Log("No local appliance configured; polling disabled.")
            return
        if len(self.endpoints) == 2 and len({v.split(":")[0] for v in self.endpoints.values()}) != 2:
            Domoticz.Error("Washer and dryer must be two separate physical appliances.")
            return
        if not self.python.is_file() or not os.access(self.python, os.X_OK) or not self.worker.is_file() or not self.pythonlibs.is_dir():
            Domoticz.Error("System Python, pythonlibs or local_monitor.py missing; see README.txt")
            return
        for kind in tuple(self.endpoints):
            try:
                self._create_devices(kind)
            except Exception as exc:
                Domoticz.Error("[%s] Device creation failed: %s" % (kind, exc))
                self.endpoints.pop(kind)
        if not self.endpoints:
            return
        Domoticz.Heartbeat(HEARTBEAT)
        self.ready = True
        Domoticz.Log("Samsung Local beta 4: %s; ON=%ds OFF=%ds; mode=%s" %
                    (", ".join(self.endpoints), self.poll_on_sec, self.poll_off_sec,
                     self.mode))

    def _start_worker(self, kind, now):
        proc = None
        try:
            env = os.environ.copy()
            env.pop("PYTHONHOME", None)
            env["PYTHONPATH"] = str(self.pythonlibs)
            env["PYTHONNOUSERSITE"] = "1"
            command = [str(self.python), "-u", str(self.worker), "--kind", kind,
                       "--endpoint", self.endpoints[kind],
                       "--on-interval", str(self.poll_on_sec),
                       "--off-interval", str(self.poll_off_sec)]
            if self.mode == "hybrid":
                command.append("--observe")
            if self.debug:
                command.append("--debug")
            proc = subprocess.Popen(command, cwd=str(self.root), env=env,
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, bufsize=0)
            os.set_blocking(proc.stdout.fileno(), False)
            self.workers[kind] = {"proc": proc, "seen": now, "buffer": b""}
        except Exception as exc:
            if proc is not None:
                self._kill(proc)
            self.restart_due[kind] = now + RESTART_DELAY
            Domoticz.Error("[%s] Worker launch failed: %s" % (kind, exc))

    @staticmethod
    def _kill(proc):
        try:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=1)
        except Exception:
            pass
        try:
            proc.stdout.close()
        except Exception:
            pass

    def _update(self, ident, n, s):
        unit = self._find(ident)
        if unit is None:
            return
        dev = Devices[unit]
        if dev.sValue != s or (ident.endswith("_Power") and dev.nValue != n):
            dev.Update(nValue=n, sValue=s)
            Domoticz.Log("[Update] %s: %s" % (ident, s))

    def _apply(self, kind, state):
        power, job, remaining = state["power"], state["job"], state["remaining"]
        if (power not in ("on", "off") or not isinstance(job, str) or not job
                or type(remaining) is not int or remaining < 0):
            raise ValueError("Invalid normalized snapshot")
        if job in ("none", "finished") and remaining != 0:
            raise ValueError("Invalid inactive duration")
        ids = DEVICES[kind]
        Domoticz.Log("[%s] Power=%s, Job=%s, Remaining=%d" %
                    (kind.upper(), power, job, remaining))
        # Publish time before JobState so the washer's dzVents start event can read it.
        self._update(ids[0][1], int(power == "on"), "On" if power == "on" else "Off")
        self._update(ids[2][1], remaining, "%d min" % remaining)
        self._update(ids[1][1], 0, IDLE[kind] if job == "none" else job)

    def _handle_event(self, kind, event):
        typ = event.get("type")
        if typ == "snapshot":
            self._apply(kind, event["state"])
            if self.debug:
                Domoticz.Log("[%s] Source=%s, DTLS port=%s" %
                            (kind, event.get("source"), event.get("port")))
                diag = event.get("diagnostics")
                if diag is not None and diag != self.last_diagnostics.get(kind):
                    self.last_diagnostics[kind] = diag
                    Domoticz.Log("[%s] Diagnostics: %s" %
                                (kind, json.dumps(diag, ensure_ascii=True)[:3000]))
        elif typ in ("error", "fatal"):
            Domoticz.Error("[%s] %s; retaining last valid status" %
                           (kind, str(event.get("message", "Local monitor error"))[:500]))
        elif typ == "info":
            Domoticz.Log("[%s] %s" % (kind, str(event.get("message", ""))[:500]))
        elif typ != "health":
            raise ValueError("Invalid local monitor event")

    def _collect(self, now):
        for kind, worker in tuple(self.workers.items()):
            proc = worker["proc"]
            eof = False
            try:
                # A nonblocking pipe avoids running protocol code or waiting
                # for a child on the Domoticz heartbeat thread.
                remaining = MAX_BUFFER
                while remaining:
                    try:
                        chunk = os.read(proc.stdout.fileno(), min(remaining, 8192))
                    except BlockingIOError:
                        break
                    if not chunk:
                        eof = True
                        break
                    remaining -= len(chunk)
                    worker["buffer"] += chunk
                    while b"\n" in worker["buffer"]:
                        line, worker["buffer"] = worker["buffer"].split(b"\n", 1)
                        event = json.loads(line.decode("utf-8"))
                        self._handle_event(kind, event)
                        worker["seen"] = now
                    if len(worker["buffer"]) > MAX_BUFFER:
                        raise ValueError("Local monitor JSON line too large")
                if eof or proc.poll() is not None:
                    raise RuntimeError("Local monitor stopped")
                if now - worker["seen"] >= WORKER_TIMEOUT:
                    raise TimeoutError("Local monitor watchdog expired")
            except Exception as exc:
                self.workers.pop(kind, None)
                self._kill(proc)
                self.restart_due[kind] = now + RESTART_DELAY
                Domoticz.Error("[%s] %s; retaining last valid status, restarting monitor" %
                               (kind, exc))

    def onHeartbeat(self):
        if not self.ready:
            return
        now = time.monotonic()
        self._collect(now)
        for kind in self.endpoints:
            if kind not in self.workers and now >= self.restart_due.get(kind, 0):
                self._start_worker(kind, now)

    def onStop(self):
        self.ready = False
        for worker in self.workers.values():
            proc = worker["proc"]
            try:
                if proc.poll() is None:
                    proc.terminate()
            except Exception:
                pass
        deadline = time.monotonic() + 5.0
        for worker in self.workers.values():
            proc = worker["proc"]
            try:
                proc.wait(timeout=max(0.0, deadline - time.monotonic()))
            except Exception:
                pass
            self._kill(proc)
        self.workers.clear()
        Domoticz.Log("Samsung Local stopped.")


_plugin = SmartThingsWMPlugin()


def onStart():
    _plugin.onStart()


def onStop():
    _plugin.onStop()


def onHeartbeat():
    _plugin.onHeartbeat()


def onCommand(Unit, Command, Level, Hue):
    # Read-only, identical to v4.1 behavior.
    return
