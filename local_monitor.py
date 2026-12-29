"""One persistent read-only Samsung DTLS monitor per appliance.

Independent appliance polling, optional OBSERVE acceleration, JSON Lines IPC.
The Domoticz process never imports third-party protocol dependencies.
"""
import argparse
import contextlib
import json
import signal
import sys
import threading
import time

from local_client import (ROOT, PREFIX, endpoint, read_config, auth_for,
                          discover_port, index_tree, parse_state, TransientStateError)

OBSERVES = (("power", "vs", "0"), ("operational", "state", "vs", "0"))
PUSH_GAP = 5.0
PING_INTERVAL = 25.0
HEALTH_INTERVAL = 10.0
REFRESH_INTERVAL = 21600.0
TRANSIENT_RETRY_DELAY = 5.0
TRANSIENT_MAX_RETRIES = 3
NEVER = float("inf")


def diagnostics(resources):
    course = resources.get("/course/vs/0", {})
    options = course.get(PREFIX + "options", [])
    if not isinstance(options, list):
        options = []
    # Only relevant flags, not course tables, serials, Wi-Fi information or logs.
    selected = [s for s in options if isinstance(s, str) and
                len(s) <= 128 and s.startswith(("EmptyingTheBucket_", "WashingTimes_", "DrumCleanProposal_"))][:20]
    alarms = resources.get("/alarms/vs/0", {})
    if len(json.dumps(alarms, default=str)) > 1500:
        alarms = "Diagnostic too large; use a separate read"
    return {"options": selected, "alarms": alarms}


class Monitor:
    def __init__(self, host, port, auth, on_interval, off_interval, observe,
                 debug, emit, stop=None):
        self.host = host
        self.port = port
        self.auth = auth
        self.on_interval = on_interval
        self.off_interval = off_interval
        self.observe = observe
        self.debug = debug
        self.emit = emit
        self.stop = stop if stop is not None else threading.Event()
        self.pending = threading.Event()
        self.transient_message = ""
        self.power = None
        self.job = None
        self.health_due = 0.0
        self.retry = 5.0

    def period(self):
        return self.off_interval if self.power == "off" and self.job in ("none", "finished") else self.on_interval

    def health(self):
        now = time.monotonic()
        if now >= self.health_due:
            self.emit({"type": "health"})
            self.health_due = now + HEALTH_INTERVAL

    def wait(self, duration):
        end = time.monotonic() + duration
        while not self.stop.is_set():
            self.health()
            remaining = end - time.monotonic()
            if remaining <= 0:
                return
            self.stop.wait(min(remaining, 1.0))

    def delivery(self, delivery):
        # Never count the response to registration as a spontaneous push.
        if not delivery.registration:
            self.pending.set()

    def read(self, session, port, source):
        import cbor2
        code, body = session.get(["device", "0"], timeout=15.0,
                                 max_payload_bytes=262144, max_blocks=256)
        if code != 0x45:
            raise ValueError("GET /device/0 returned CoAP %d.%02d" % (code >> 5, code & 31))
        try:
            resources = index_tree(cbor2.loads(body))
            state = parse_state(resources)
        except TransientStateError as exc:
            # The scheduler will retry this specific inconsistency in-place.
            self.transient_message = str(exc)
            return "transient"
        except Exception as exc:
            # Malformed state is still a genuine data error, not a DTLS failure.
            self.emit({"type": "error", "message":
                       ("Invalid state: " + type(exc).__name__ + ": " + str(exc))[:500]})
            return "invalid"
        self.power = state["power"]
        self.job = state["job"]
        self.retry = 5.0
        event = {"type": "snapshot", "state": state, "source": source, "port": port}
        if self.debug:
            event["diagnostics"] = diagnostics(resources)
        self.emit(event)
        return "ok"

    def connected(self, session, port):
        self.pending.clear()
        if self.stop.is_set():
            return

        last_read = next_ping = next_poll = 0.0
        retry_at = NEVER
        transient_count = 0

        def read_and_schedule(source):
            nonlocal last_read, next_ping, next_poll, retry_at, transient_count
            outcome = self.read(session, port, source)
            last_read = time.monotonic()
            next_poll = last_read + self.period()
            next_ping = last_read + PING_INTERVAL
            retry_at = NEVER
            if outcome == "transient":
                transient_count += 1
                if transient_count <= TRANSIENT_MAX_RETRIES:
                    retry_at = last_read + TRANSIENT_RETRY_DELAY
                    if transient_count == 1 and self.debug:
                        self.emit({"type": "info", "message":
                                   "%s; retrying in %ds (last valid status retained)" %
                                   (self.transient_message, TRANSIENT_RETRY_DELAY)})
                elif transient_count == TRANSIENT_MAX_RETRIES + 1:
                    self.emit({"type": "error", "message":
                               "%s after %d retries" %
                               (self.transient_message, TRANSIENT_MAX_RETRIES)})
                # Subsequent bad push/poll reads do not flood the error log.
                # A valid snapshot starts a new anomaly episode.
            elif outcome == "ok":
                if transient_count and self.debug:
                    self.emit({"type": "info", "message": "Transient status resolved"})
                transient_count = 0

        read_and_schedule("initial")
        next_refresh = last_read + REFRESH_INTERVAL
        if self.observe and not self.stop.is_set():
            for path in OBSERVES:
                try:
                    session.subscribe(path)
                except Exception as exc:
                    self.emit({"type": "info", "message":
                               "OBSERVE registration failed; periodic GET remains active (%s)" %
                               type(exc).__name__})
        while not self.stop.is_set():
            self.health()
            now = time.monotonic()
            can_read = now - last_read >= PUSH_GAP
            pushed = self.observe and self.pending.is_set() and can_read
            retry_due = now >= retry_at
            if now >= next_poll or pushed or retry_due:
                # A notification during this GET is retained for another read.
                self.pending.clear()
                source = "push" if pushed else "retry" if retry_due else "poll"
                read_and_schedule(source)
            elif now >= next_ping:
                session.ping()
                next_ping = time.monotonic() + PING_INTERVAL
            elif self.observe and now >= next_refresh:
                try:
                    _, failures = session.refresh_observes(OBSERVES)
                    if failures:
                        raise RuntimeError("One or more OBSERVE renewals failed")
                except Exception as exc:
                    self.emit({"type": "info", "message":
                               "OBSERVE renewal failed; periodic GET remains active (%s)" %
                               type(exc).__name__})
                next_refresh = time.monotonic() + REFRESH_INTERVAL
            else:
                self.stop.wait(0.5)

    def run(self):
        from smartthings_local.protocol.dtls_session import DtlsCoapSession
        while not self.stop.is_set():
            session = None
            self.health()
            try:
                port = self.port or discover_port(self.host)
                if self.stop.is_set():
                    break
                callbacks = {"on_observe_delivery": self.delivery} if self.observe else {}
                session = DtlsCoapSession(self.host, port, auth=self.auth, **callbacks)
                session.connect(timeout=10.0)
                session.start_reader()
                self.emit({"type": "info", "message": "DTLS connected", "port": port})
                self.connected(session, port)
            except Exception as exc:
                if not self.stop.is_set():
                    self.emit({"type": "error", "message":
                               (type(exc).__name__ + ": " + str(exc))[:500]})
            finally:
                if session is not None:
                    with contextlib.suppress(Exception):
                        session.close()
            if not self.stop.is_set():
                self.wait(min(self.retry, self.period()))
                self.retry = min(self.retry * 2, self.period())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kind", choices=("washer", "dryer"), required=True)
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--on-interval", type=int, default=60)
    parser.add_argument("--off-interval", type=int, default=600)
    parser.add_argument("--observe", action="store_true", help="Hybrid mode")
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args()
    output = sys.stdout

    def emit(event):
        print(json.dumps(event, ensure_ascii=True, default=str), file=output, flush=True)

    stop = threading.Event()
    def shutdown(*_):
        stop.set()
    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    try:
        with contextlib.redirect_stdout(sys.stderr):
            host, port = endpoint(args.endpoint)
            auth = auth_for(read_config(ROOT / "local_credentials.json", args.kind), ROOT)
            Monitor(host, port, auth, max(60, args.on_interval), max(60, args.off_interval),
                    args.observe, args.debug, emit, stop).run()
    except Exception as exc:
        emit({"type": "fatal", "message": (type(exc).__name__ + ": " + str(exc))[:500]})
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
