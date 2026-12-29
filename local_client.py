"""Read-only Samsung OCF client for the Domoticz plugin (Python >= 3.11).

Uses the documented smartthings-local transport, not its MQTT demo internals.
This module is also a standalone, read-only compatibility probe.
"""
import argparse
import contextlib
import ipaddress
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PREFIX = "x.com.samsung.da."
PATHS = ("/power/vs/0", "/power/0", "/operational/state/vs/0",
         "/operational/state/0")


def endpoint(value):
    """Only explicit IPv4 LAN addresses, optionally with a secure UDP port."""
    host, sep, port_text = value.strip().partition(":")
    try:
        addr = ipaddress.IPv4Address(host)
        if not (addr.is_private and not addr.is_loopback and not addr.is_unspecified
                and not addr.is_link_local and not addr.is_reserved):
            raise ValueError()
        port = int(port_text) if sep else None
        if port is not None and not 1 <= port <= 65535:
            raise ValueError()
    except ValueError:
        raise ValueError("Use a private IPv4 address, optionally :DTLS_port") from None
    return str(addr), port


def field(rep, name):
    return rep.get(PREFIX + name, rep.get(name))


def index_tree(tree):
    if not isinstance(tree, list):
        raise ValueError("Expected OCF collection list")
    return {entry["href"]: entry["rep"] for entry in tree
            if isinstance(entry, dict) and isinstance(entry.get("href"), str)
            and isinstance(entry.get("rep"), dict)}


def token(value):
    return value.strip().lower() if isinstance(value, str) else None


def minutes(value):
    # The Samsung OCF fixtures express duration as HH:MM:SS.
    # Do NOT guess units for undocumented numeric values.
    if not isinstance(value, str) or not re.fullmatch(r"\d{1,4}:\d{2}:\d{2}", value):
        raise ValueError("Missing or unsupported OCF remainingTime; expected HH:MM:SS")
    h, m, s = map(int, value.split(":"))
    if m >= 60 or s >= 60:
        raise ValueError("Invalid OCF duration")
    return (h * 3600 + m * 60 + s + 59) // 60


class TransientStateError(ValueError):
    """Explicitly inconsistent, potentially transitional appliance snapshot."""


def parse_state(resources):
    vendor_power = resources.get("/power/vs/0", {})
    std_power = resources.get("/power/0", {})
    power = token(field(vendor_power, "power"))
    if power not in ("on", "off"):
        value = std_power.get("value")
        if type(value) is not bool:
            raise ValueError("Missing or unsupported OCF power value")
        power = "on" if value else "off"

    vendor = resources.get("/operational/state/vs/0", {})
    standard = resources.get("/operational/state/0", {})
    # Prefer the vendor representation; fall back to standard if unavailable.
    progress = token(field(vendor, "progress"))
    if not progress:
        progress = token(standard.get("currentJobState"))
        remaining = standard.get("remainingTime")
        machine = token(standard.get("currentMachineState"))
    else:
        remaining = field(vendor, "remainingTime")
        machine = token(field(vendor, "state"))
    if not machine:
        machine = token(standard.get("currentMachineState"))
    if not progress or progress in ("unknown", "unavailable", "null", "undefined"):
        raise ValueError("Missing or unsupported OCF cycle state")

    # A running machine can publish a transient 'None'; never trigger a false finish.
    if progress == "none" and machine in ("run", "running", "active", "pause", "paused"):
        raise TransientStateError("Active machine with job=None (power=%s, machine=%s)" % (power, machine))
    if not re.fullmatch(r"[a-z0-9_ -]{1,64}", progress):
        raise ValueError("Unsupported OCF cycle state")
    job = "finished" if progress in ("finish", "finished") else progress
    remaining_minutes = 0 if job in ("none", "finished") else minutes(remaining)
    return {"power": power, "job": job, "remaining": remaining_minutes}


def selected_resources(resources):
    # Keep diagnostic output restricted to the known appliance state fields.
    result = {}
    for href in PATHS:
        if href in resources:
            rep = resources[href]
            names = ("power", "value", "state", "progress", "remainingTime",
                     "currentMachineState", "currentJobState", "supportedProgress", "jobStates")
            result[href] = {k: v for k, v in rep.items()
                            if k in names or k in {PREFIX + name for name in names}}
    # Error/maintenance resources are intentionally not interpreted in this beta.
    return result


def read_config(path, kind):
    conf = {}
    if path.exists():
        with path.open(encoding="utf-8") as file:
            whole = json.load(file)
        if not isinstance(whole, dict) or not isinstance(whole.get(kind, {}), dict):
            raise ValueError("Invalid local credentials configuration")
        conf = whole.get(kind, {})
    return conf


def resolve_path(base, value):
    path = Path(value).expanduser()
    return path if path.is_absolute() else base / path


def auth_for(conf, base):
    from smartthings_local.protocol.auth import CertificateAuth
    cert = resolve_path(base, conf.get("certificate", "certs/client_fullchain.pem"))
    key = resolve_path(base, conf.get("private_key", "certs/client.key"))
    if not cert.is_file() or not key.is_file():
        raise ValueError("Client certificate or private key missing; see README.txt")
    profile = None
    if conf.get("server_certificate_uuid"):
        from smartthings_local.protocol.auth import SamsungServerProfile
        ca_path = conf.get("additional_ca")
        ca = resolve_path(base, ca_path).read_text(encoding="utf-8") if ca_path else None
        profile = SamsungServerProfile.bound_device(
            conf["server_certificate_uuid"], additional_ca_pem=ca)
    if conf.get("fragmenting_certificate", False):
        if profile is None:
            raise ValueError("Fragmenting certificate mode requires a verified server certificate UUID")
        from smartthings_local.protocol.auth import FragmentingCertificateAuth
        return FragmentingCertificateAuth.from_files(cert, key, server_profile=profile)
    return CertificateAuth.from_files(cert, key, server_profile=profile)


def discover_port(host):
    from smartthings_local.protocol.ocf_discovery import discover_ocf_secure_ports
    from smartthings_local.protocol.dtls_probe import probe_dtls_ports
    discovery = discover_ocf_secure_ports(host, timeout=3.0, retries=1)
    if len(discovery.ports) == 1:
        return discovery.ports[0]
    ports = discovery.ports or (49152, 49153, 49154, 49155, 49156, 49157, 5684)
    probe = probe_dtls_ports(host, ports, timeout=2.0, retries=1)
    if probe.selected_port is None:
        raise ValueError("No unique DTLS port discovered; specify the verified secure port explicitly")
    return probe.selected_port


def fetch(host, port, auth):
    import cbor2
    from smartthings_local.protocol.dtls_session import DtlsCoapSession
    sess = DtlsCoapSession(host, port, auth=auth)
    try:
        sess.connect(timeout=10.0)
        sess.start_reader()
        code, body = sess.get(["device", "0"], timeout=15.0,
                              max_payload_bytes=262144, max_blocks=256)
        if code != 0x45:  # CoAP 2.05 Content
            raise ValueError("GET /device/0 returned CoAP %d.%02d" % (code >> 5, code & 31))
        return index_tree(cbor2.loads(body))
    finally:
        sess.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kind", choices=("washer", "dryer"), required=True)
    parser.add_argument("--endpoint", required=True, help="Local IPv4[:DTLS port]")
    parser.add_argument("--config", type=Path, default=ROOT / "local_credentials.json")
    parser.add_argument("--discover", action="store_true", help="Only find a DTLS port")
    parser.add_argument("--dump", action="store_true", help="Include only power/cycle/time resources")
    args = parser.parse_args()
    port = None
    raw = None
    try:
        # Keep stdout exclusively for the JSON protocol with Domoticz.
        with contextlib.redirect_stdout(sys.stderr):
            host, port = endpoint(args.endpoint)
            if args.discover:
                if port is not None:
                    raise ValueError("For discovery omit the port; to test an explicit port run a normal read")
                port = discover_port(host)
                output = {"ok": True, "port": port}
            else:
                auth = auth_for(read_config(args.config, args.kind), args.config.resolve().parent)
                port = port or discover_port(host)
                resources = fetch(host, port, auth)
                raw = selected_resources(resources) if args.dump else None
                output = {"ok": True, "port": port, "state": parse_state(resources)}
    except Exception as exc:
        # Error message useful for diagnosis, with no credential contents.
        output = {"ok": False, "port": port,
                  "error": (type(exc).__name__ + ": " + str(exc))[:500]}
    if raw is not None:
        output["resources"] = raw
    print(json.dumps(output, ensure_ascii=True, default=str))
    return 0 if output["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
