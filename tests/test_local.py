"""Offline behavior/regression checks; no device access or real certificate used."""
import importlib.util
import json
import os
import sys
import types
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import local_client as lc
import local_monitor as lm


def collection(power="On", job="Drying", remaining="01:19:00", machine="Run"):
    return [
        {},
        {"href": "/power/vs/0", "rep": {lc.PREFIX + "power": power}},
        {"href": "/operational/state/vs/0", "rep": {
            lc.PREFIX + "state": machine, lc.PREFIX + "progress": job,
            lc.PREFIX + "remainingTime": remaining}},
    ]


class MappingTests(unittest.TestCase):
    def test_idle_ignores_default(self):
        for power in ("On", "Off"):
            with self.subTest(power=power):
                self.assertEqual(lc.parse_state(lc.index_tree(collection(power, "None", "03:40:00", "Ready"))),
                                 {"power": power.lower(), "job": "none", "remaining": 0})

    def test_phase_and_time(self):
        for phase in ("Wash", "Rinse", "Spin", "Drying", "Cooling", "Delaywash"):
            with self.subTest(phase=phase):
                self.assertEqual(lc.parse_state(lc.index_tree(collection(job=phase)))["job"], phase.lower())
        self.assertEqual(lc.parse_state(lc.index_tree(collection(remaining="01:19:01")))["remaining"], 80)

    def test_finish_is_legacy_finished(self):
        for phase in ("Finish", "Finished"):
            self.assertEqual(lc.parse_state(lc.index_tree(collection(job=phase, remaining="03:40:00")))["remaining"], 0)
            self.assertEqual(lc.parse_state(lc.index_tree(collection(job=phase)))["job"], "finished")

    def test_standard_resources(self):
        self.assertEqual(lc.parse_state({
            "/power/0": {"value": True},
            "/operational/state/0": {"currentMachineState": "Paused", "currentJobState": "Spin",
                                     "remainingTime": "00:07:00"}}),
            {"power": "on", "job": "spin", "remaining": 7})

    def test_missing_and_invalid_state_refused(self):
        for raw in ([], collection(job=None), collection(job="Unknown"),
                    collection(job="None", machine="Run"), collection(power=None),
                    collection(remaining=None), collection(remaining="00:70:00"),
                    collection(remaining=220)):
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    lc.parse_state(lc.index_tree(raw))

    def test_explicit_transient_state_has_specific_error(self):
        for machine in ("Run", "Active", "Paused"):
            with self.assertRaises(lc.TransientStateError):
                lc.parse_state(lc.index_tree(collection(job="None", machine=machine)))
        with self.assertRaises(ValueError) as err:
            lc.parse_state(lc.index_tree(collection(job=None)))
        self.assertNotIsInstance(err.exception, lc.TransientStateError)

    def test_diagnostics_do_not_include_identity(self):
        resources = lc.index_tree(collection())
        resources["/information/vs/0"] = {"serialNum": "hidden"}
        resources["/power/vs/0"]["serialNum"] = "hidden"
        self.assertNotIn("hidden", json.dumps(lc.selected_resources(resources)))

    def test_endpoint(self):
        self.assertEqual(lc.endpoint("192.168.17.10:49154"), ("192.168.17.10", 49154))
        for bad in ("8.8.8.8", "a-b-c-d", "192.168.1.1:0", "http://192.168.1.1"):
            with self.assertRaises(ValueError):
                lc.endpoint(bad)


class TransportTests(unittest.TestCase):
    def test_read_only_public_api_contract(self):
        calls = []
        class Session:
            def __init__(self, host, port, auth):
                calls.append(("session", host, port, auth))
            def connect(self, *, timeout):
                calls.append(("connect", timeout))
            def start_reader(self):
                calls.append(("reader",))
            def get(self, path, **kwargs):
                calls.append(("get", path, kwargs))
                return 0x45, b"encoded"
            def close(self):
                calls.append(("close",))
        simulated = {
            "smartthings_local": types.ModuleType("smartthings_local"),
            "smartthings_local.protocol": types.ModuleType("smartthings_local.protocol"),
            "smartthings_local.protocol.dtls_session": types.SimpleNamespace(DtlsCoapSession=Session),
            "cbor2": types.SimpleNamespace(loads=lambda body: collection()),
        }
        with patch.dict(sys.modules, simulated):
            state = lc.parse_state(lc.fetch("192.168.17.10", 49154, "dummy_auth"))
        self.assertEqual(state["remaining"], 79)
        self.assertEqual([x[0] for x in calls], ["session", "connect", "reader", "get", "close"])
        self.assertEqual(calls[3][1], ["device", "0"])

    def test_close_on_failed_read(self):
        closed = []
        class Session:
            def __init__(self, *args, **kwargs): pass
            def connect(self, **kwargs): pass
            def start_reader(self): pass
            def get(self, *args, **kwargs): return 0x81, b""
            def close(self): closed.append(True)
        with patch.dict(sys.modules, {
            "smartthings_local": types.ModuleType("smartthings_local"),
            "smartthings_local.protocol": types.ModuleType("smartthings_local.protocol"),
            "smartthings_local.protocol.dtls_session": types.SimpleNamespace(DtlsCoapSession=Session),
            "cbor2": types.SimpleNamespace(loads=lambda body: None),
        }):
            with self.assertRaisesRegex(ValueError, "4.01"):
                lc.fetch("192.168.17.10", 49154, "dummy_auth")
        self.assertEqual(closed, [True])


class FakeDevice:
    def __init__(self, collection, changes, **kwargs):
        self.__dict__.update(kwargs)
        self.collection = collection
        self.changes = changes
        self.nValue = 0
        self.sValue = ""
    def Create(self):
        self.collection[self.Unit] = self
    def Update(self, nValue, sValue):
        self.changes.append((self.DeviceID, nValue, sValue))
        self.nValue = nValue
        self.sValue = sValue


class FakeProcess:
    def __init__(self):
        rd, self.wr = os.pipe()
        self.stdout = os.fdopen(rd, "rb", buffering=0)
        self.returncode = None
        self.killed = False
        self.terminated = False
    def send(self, event):
        os.write(self.wr, (json.dumps(event) + "\n").encode())
    def poll(self):
        return self.returncode
    def kill(self):
        self.killed = True
        self._exit(-9)
    def terminate(self):
        self.terminated = True
        self._exit(0)
    def _exit(self, code):
        if self.returncode is None:
            self.returncode = code
            os.close(self.wr)
    def wait(self, timeout=None):
        return self.returncode


class MonitorTests(unittest.TestCase):
    def test_real_idle_snapshots(self):
        actual = json.loads((ROOT / "tests/observed_idle.json").read_text())
        self.assertEqual(set(actual), {"washer", "dryer"})
        for kind,state in actual.items():
            self.assertEqual(lc.parse_state(state), {"power":"off", "job":"none", "remaining":0})

    def test_independent_intervals(self):
        one = lm.Monitor("host", 1, None, 60, 600, False, False, lambda _: None)
        two = lm.Monitor("host", 1, None, 60, 600, False, False, lambda _: None)
        one.power, one.job = "on", "wash"
        two.power, two.job = "off", "none"
        self.assertEqual((one.period(), two.period()), (60, 600))
        one.power = "off"
        self.assertEqual(one.period(), 60)  # unresolved active cycle

    def simulate(self, observe, notify=None, end=71, frames=None, debug=False, refresh=None, fail=None):
        clock = [0.0]
        events = []
        actions = []
        class Stop:
            def is_set(self): return clock[0] >= end
            def wait(self, delay):
                before = clock[0]
                clock[0] += delay
                if notify is not None and before < 2 <= clock[0]:
                    mon.delivery(types.SimpleNamespace(registration=notify))
        stop = Stop()
        mon = lm.Monitor("host", 49154, None, 60, 600, observe, debug, events.append, stop)
        class Session:
            def get(self, path, **kwargs):
                actions.append(("get", clock[0], path))
                return 0x45, b"encoded"
            def subscribe(self, path):
                actions.append(("subscribe", path))
                if fail == "subscribe":
                    raise RuntimeError("simulated failure")
            def ping(self): actions.append(("ping", clock[0]))
            def refresh_observes(self, paths):
                actions.append(("refresh", clock[0]))
                if fail == "renew":
                    return [], list(paths)
                for _ in paths:
                    mon.delivery(types.SimpleNamespace(registration=True))
                return list(paths), []
        def decode(_):
            i = sum(a[0] == "get" for a in actions) - 1
            return frames[min(i, len(frames)-1)] if frames else collection()
        with patch.object(lm.time, "monotonic", lambda: clock[0]), patch.object(
            lm, "REFRESH_INTERVAL", refresh or lm.REFRESH_INTERVAL), patch.dict(sys.modules, {
            "cbor2": types.SimpleNamespace(loads=decode)}):
            mon.connected(Session(), 49154)
        return events, actions

    def test_pull_uses_same_session_and_keepalive(self):
        events, actions = self.simulate(False)
        reads = [(x["source"], x["state"]["job"]) for x in events if x["type"]=="snapshot"]
        self.assertEqual(reads, [("initial", "drying"), ("poll", "drying")])
        self.assertIn(("get", 60.0, ["device","0"]), actions)
        self.assertEqual(sum(a[0]=="ping" for a in actions), 2)
        self.assertFalse(any(a[0]=="subscribe" for a in actions))

    def test_hybrid_push_triggers_fresh_get_and_poll_fallback(self):
        events, actions = self.simulate(True, notify=False)
        self.assertEqual([x["source"] for x in events if x["type"]=="snapshot"],
                         ["initial", "push", "poll"])
        self.assertIn(("get", 5.0, ["device","0"]), actions)
        self.assertIn(("subscribe", ("power","vs","0")), actions)
        self.assertIn(("subscribe", ("operational","state","vs","0")), actions)

    def test_hybrid_polls_when_no_notifications_arrive(self):
        for power, job, machine, interval in [("On", "Drying", "Run", 60),
                                              ("Off", "None", "Ready", 600)]:
            with self.subTest(power=power):
                events, actions = self.simulate(True, end=interval*2+1,
                    frames=[collection(power=power, job=job, machine=machine)])
                self.assertEqual([x["source"] for x in events if x["type"]=="snapshot"],
                                 ["initial", "poll", "poll"])
                self.assertEqual([a[1] for a in actions if a[0]=="get"],
                                 [0,interval,interval*2])
                self.assertGreater(sum(a[0]=="ping" for a in actions), 0)

    def test_hybrid_renewal_does_not_disable_polling(self):
        events, actions = self.simulate(True, end=121, refresh=50)
        self.assertEqual([x["source"] for x in events if x["type"]=="snapshot"],
                         ["initial", "poll", "poll"])
        self.assertIn(("refresh", 50.0), actions)
        self.assertIn(("refresh", 100.0), actions)

    def test_hybrid_observe_failure_keeps_polling(self):
        for fail in ("subscribe", "renew"):
            with self.subTest(fail=fail):
                events, _ = self.simulate(True, fail=fail, refresh=30)
                self.assertEqual([x["source"] for x in events if x["type"]=="snapshot"],
                                 ["initial", "poll"])
                self.assertTrue(any("periodic GET remains active" in x.get("message","") for x in events))

    def test_transient_retries_without_false_idle(self):
        for observe, first_read in [(False,60), (True,5)]:
            with self.subTest(observe=observe):
                frames = [collection(job="Wash"), collection(job="None"),
                          collection(job="None"), collection(job="Rinse")]
                events, actions = self.simulate(observe, notify=False if observe else None,
                                                end=first_read+11, frames=frames, debug=True)
                self.assertEqual([(x["source"],x["state"]["job"]) for x in events if x["type"]=="snapshot"],
                                 [("initial", "wash"), ("retry", "rinse")])
                self.assertEqual([a[1] for a in actions if a[0]=="get"], [0,first_read,first_read+5,first_read+10])
                self.assertFalse(any(x["type"]=="error" for x in events))
                self.assertTrue(any("resolved" in x.get("message","") for x in events))

    def test_persistent_transient_emits_one_error_and_keeps_polling(self):
        for observe in (False,True):
            with self.subTest(observe=observe):
                events, actions = self.simulate(observe, end=136, frames=[collection(job="None")])
                self.assertEqual([a[1] for a in actions if a[0]=="get"], [0,5,10,15,75,135])
                self.assertEqual(sum(x["type"]=="error" for x in events), 1)
                self.assertFalse(any(x["type"]=="snapshot" for x in events))

    def test_transient_new_episode_after_recovery(self):
        frames = [collection(job="None"), collection(job="Rinse"),
                  collection(job="None"), collection(job="None"),
                  collection(job="None"), collection(job="None")]
        events, actions = self.simulate(False, end=81, frames=frames, debug=True)
        self.assertEqual([a[1] for a in actions if a[0]=="get"], [0,5,65,70,75,80])
        self.assertEqual(sum(x["type"]=="error" for x in events), 1)
        self.assertEqual([x["state"]["job"] for x in events if x["type"]=="snapshot"], ["rinse"])

    def test_invalid_state_does_not_close_or_overwrite(self):
        events = []
        m = lm.Monitor("host", 49154, None, 60, 600, False, False, events.append)
        m.power, m.job = "on", "wash"
        session = types.SimpleNamespace(get=lambda *a, **k: (0x45,b"encoded"))
        with patch.dict(sys.modules, {"cbor2": types.SimpleNamespace(loads=lambda _: collection(job=None))}):
            m.read(session,49154,"poll")
        self.assertEqual([x["type"] for x in events],["error"])
        self.assertEqual((m.power,m.job),("on","wash"))

    def test_registration_is_not_push(self):
        events, _ = self.simulate(True, notify=True)
        self.assertEqual([x["source"] for x in events if x["type"]=="snapshot"], ["initial", "poll"])

    def test_reconnect_after_failed_get(self):
        import threading
        events, closed, calls = [], [], []
        stop = threading.Event()
        def emit(event):
            events.append(event)
            if event["type"] == "snapshot": stop.set()
        class Session:
            def __init__(self, *a, **k):
                calls.append(1)
                self.number = len(calls)
            def connect(self, **kw): pass
            def start_reader(self): pass
            def get(self, *a, **k):
                if self.number == 1: raise TimeoutError("simulated")
                return 0x45, b"encoded"
            def close(self): closed.append(self.number)
        m = lm.Monitor("host", 49154, None, 60, 600, False, False, emit, stop)
        with patch.dict(sys.modules, {
            "smartthings_local": types.ModuleType("smartthings_local"),
            "smartthings_local.protocol": types.ModuleType("smartthings_local.protocol"),
            "smartthings_local.protocol.dtls_session": types.SimpleNamespace(DtlsCoapSession=Session),
            "cbor2": types.SimpleNamespace(loads=lambda _: collection())}), patch.object(m,"wait") as wait:
            m.run()
        self.assertEqual(closed, [1,2])
        self.assertEqual([e["type"] for e in events if e["type"] in ("error","snapshot")], ["error","snapshot"])
        wait.assert_called_once_with(5.0)

class PluginTests(unittest.TestCase):
    def setUp(self):
        self.devices = {}
        self.changes = []
        self.errors = []
        fake = types.SimpleNamespace(
            Device=lambda **kw: FakeDevice(self.devices, self.changes, **kw),
            Error=self.errors.append, Log=lambda _: None, Debugging=lambda _: None,
            Heartbeat=lambda _: None)
        with patch.dict(sys.modules, {"Domoticz": fake}):
            spec = importlib.util.spec_from_file_location("plugin_under_test", ROOT / "plugin.py")
            self.module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(self.module)
        self.module.Devices = self.devices
        self.plugin = self.module.SmartThingsWMPlugin()
        self.plugin.python = Path(sys.executable)
        self.plugin.pythonlibs = ROOT  # test-only: do not need installed transport

    def start(self, washer="", dryer="", mode=None):
        self.module.Parameters = {"Mode4": washer, "Mode6": dryer, "Mode1": "60", "Mode5": "600"}
        if mode is not None:
            self.module.Parameters["Mode2"] = mode
        self.plugin.onStart()

    def test_xml_and_compatibility(self):
        xml = ET.fromstring(self.module.__doc__)
        self.assertEqual(xml.attrib["key"], "SmartThingsWasherDryer")
        fields = {e.attrib["field"]: e.attrib for e in xml.findall("./params/param")}
        self.assertEqual(fields["Mode4"]["required"], "false")
        self.assertEqual(fields["Mode6"]["required"], "false")
        self.assertEqual(xml.attrib["version"], "5.0.4")
        modes = xml.findall("./params/param[@field='Mode2']/options/option")
        self.assertEqual([option.attrib["value"] for option in modes], ["pull", "hybrid"])

    def test_all_modes(self):
        for a,b,units in [("", "None", []), ("192.168.17.10","","123"),
                          ("", "192.168.17.11:49154","456"),
                          ("192.168.17.10", "192.168.17.11","123456")]:
            with self.subTest(a=a,b=b):
                self.devices.clear()
                self.start(a,b)
                self.assertEqual(sorted(self.devices), [int(n) for n in units])
                self.assertEqual(self.plugin.ready, bool(units))

    def test_reuses_old_units_and_names(self):
        self.start("192.168.17.10", "192.168.17.11")
        self.devices[2].Name = "Mosási Ciklus"
        old = self.devices[2]
        self.start("192.168.17.10", "192.168.17.11")
        self.assertIs(self.devices[2], old)
        self.assertEqual(old.Name, "Mosási Ciklus")

    def test_persistent_workers_and_scoped_pythonpath(self):
        self.start("192.168.17.10", "192.168.17.11")
        self.plugin.mode = "hybrid"
        clients = []
        def launch(*args, **kwargs):
            client = FakeProcess()
            clients.append(client)
            return client
        with patch.object(self.module.subprocess, "Popen", side_effect=launch) as popen:
            with patch.object(self.module.time, "monotonic", return_value=100):
                self.plugin.onHeartbeat()
            self.assertEqual(popen.call_count, 2)
            for call in popen.call_args_list:
                self.assertIn("--observe", call.args[0])
                self.assertEqual(call.kwargs["env"]["PYTHONPATH"], str(ROOT))
            for client in clients:
                client.send({"type":"health"})
            with patch.object(self.module.time, "monotonic", return_value=160):
                self.plugin.onHeartbeat()
            self.assertEqual(popen.call_count, 2)
            self.plugin.onStop()
        self.assertTrue(all(c.terminated for c in clients))

    def test_update_mode_selection_and_worker_flags(self):
        for mode, expected, flag in [("pull","pull",None), ("hybrid","hybrid","--observe"),
                                     ("push","hybrid","--observe"), ("","pull",None),
                                     ("unknown","pull",None), (None,"pull",None)]:
            with self.subTest(mode=mode):
                self.start("192.168.17.10", mode=mode)
                self.assertEqual(self.plugin.mode, expected)
                proc = FakeProcess()
                with patch.object(self.module.subprocess, "Popen", return_value=proc) as popen:
                    self.plugin._start_worker("washer", 0)
                    flags = set(popen.call_args.args[0]) & {"--observe","--push-only"}
                    self.assertEqual(flags, {flag} if flag else set())
                    self.plugin.onStop()

    def test_legacy_values_and_update_order(self):
        self.start("192.168.17.10", "192.168.17.11")
        self.plugin._apply("washer", {"power": "on", "job": "wash", "remaining": 55})
        self.assertEqual(self.changes, [("WM_Power", 1, "On"), ("WM_Remaining", 55, "55 min"), ("WM_JobState", 0, "wash")])
        self.changes.clear()
        self.plugin._apply("washer", {"power": "on", "job": "wash", "remaining": 55})
        self.assertEqual(self.changes, [])
        self.plugin._apply("washer", {"power": "off", "job": "none", "remaining": 0})
        self.assertEqual(self.devices[2].sValue, "No active wash")
        self.plugin._apply("dryer", {"power": "on", "job": "finished", "remaining": 0})
        self.assertEqual(self.devices[5].sValue, "finished")
        self.plugin._apply("dryer", {"power": "off", "job": "none", "remaining": 0})
        self.assertEqual(self.devices[5].sValue, "No active dry")

    def add_process(self, kind, now=0):
        proc = FakeProcess()
        os.set_blocking(proc.stdout.fileno(), False)
        self.plugin.workers[kind] = {"proc":proc, "seen":now, "buffer":b""}
        self.addCleanup(self.plugin._kill, proc)
        return proc

    def test_failed_washer_does_not_stop_dryer(self):
        self.start("192.168.17.10", "192.168.17.11")
        self.plugin._apply("washer", {"power":"on","job":"wash","remaining":55})
        washer = self.add_process("washer")
        dryer = self.add_process("dryer")
        washer.send({"type":"error","message":"simulated timeout"})
        dryer.send({"type":"snapshot","state":{"power":"on","job":"drying","remaining":42}})
        self.plugin._collect(1)
        self.assertEqual(self.devices[2].sValue, "wash")
        self.assertEqual(self.devices[3].sValue, "55 min")
        self.assertEqual(self.devices[5].sValue, "drying")
        self.assertTrue(self.errors)

    def test_timeout_and_stop(self):
        self.start("192.168.17.10", "")
        p = self.add_process("washer")
        self.plugin._collect(100)
        self.assertTrue(p.killed)
        self.assertEqual(self.changes, [])
        self.assertEqual(self.plugin.restart_due["washer"], 130)
        p2 = self.add_process("washer", 101)
        self.plugin.onStop()
        self.assertTrue(p2.terminated)
        self.assertFalse(self.plugin.ready)

    def test_partial_json_frames(self):
        self.start("","192.168.17.11")
        proc=self.add_process("dryer")
        event=json.dumps({"type":"snapshot","state":{"power":"on","job":"drying","remaining":15}}).encode()+b"\n"
        os.write(proc.wr,event[:12])
        self.plugin._collect(1)
        self.assertEqual(self.changes, [])
        os.write(proc.wr,event[12:])
        self.plugin._collect(2)
        self.assertEqual(self.devices[5].sValue,"drying")

    def test_cloud_id_not_used_as_host(self):
        self.start("00000000-0000-4000-8000-000000000001", "")
        self.assertFalse(self.plugin.ready)
        self.assertTrue(self.errors)


if __name__ == "__main__":
    unittest.main()
