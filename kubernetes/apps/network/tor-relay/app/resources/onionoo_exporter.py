"""Prometheus exporter for this bridge's Onionoo record.

Bridges are not in the public consensus, so tor's own tor_relay_flag is always 0.
The bridge authority's view (flags, running, bandwidth) is only published via Onionoo.
"""

import json
import os
import threading
import time
import urllib.parse
import urllib.request
from calendar import timegm
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ONIONOO_URL = os.environ.get("ONIONOO_URL", "https://onionoo.torproject.org/details")
FINGERPRINT_FILE = os.environ.get("FINGERPRINT_FILE", "/tor/hashed-fingerprint")
INTERVAL = int(os.environ.get("POLL_INTERVAL_SECONDS", "1800"))
PORT = int(os.environ.get("LISTEN_PORT", "9036"))
# Flags a bridge can get from the bridge authority; always exported so absent flags read 0.
KNOWN_FLAGS = ["Fast", "Guard", "HSDir", "Running", "Stable", "StaleDesc", "V2Dir", "Valid"]
FIELDS = ",".join([
    "nickname", "hashed_fingerprint", "running", "flags", "last_seen", "first_seen",
    "last_restarted", "advertised_bandwidth", "version", "version_status",
    "recommended_version", "transports", "bridgedb_distributor", "overload_general_timestamp",
])

state = {"metrics": "", "lock": threading.Lock()}


def ts(value):
    if not value:
        return None
    return timegm(time.strptime(value, "%Y-%m-%d %H:%M:%S"))


def esc(value):
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


def read_fingerprint():
    # File format: "<nickname> <hashed fingerprint>"
    with open(FINGERPRINT_FILE) as f:
        return f.read().split()[-1]


def fetch(fingerprint):
    query = urllib.parse.urlencode({"type": "bridge", "lookup": fingerprint, "fields": FIELDS})
    req = urllib.request.Request(f"{ONIONOO_URL}?{query}", headers={"User-Agent": "onionoo-exporter"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.load(resp)


def render(doc, ok, fetched_at):
    lines = []
    seen = set()

    def metric(name, help_, value, labels=None, mtype="gauge"):
        if value is None:
            return
        if name not in seen:
            seen.add(name)
            lines.append(f"# HELP {name} {help_}")
            lines.append(f"# TYPE {name} {mtype}")
        lbl = ""
        if labels:
            lbl = "{" + ",".join(f'{k}="{esc(v)}"' for k, v in labels.items()) + "}"
        lines.append(f"{name}{lbl} {value}")

    metric("tor_bridge_onionoo_up", "1 if the last Onionoo fetch succeeded.", int(ok))
    metric("tor_bridge_onionoo_last_fetch_timestamp_seconds", "Time of the last Onionoo fetch attempt.", fetched_at)
    bridges = (doc or {}).get("bridges") or []
    metric("tor_bridge_onionoo_found", "1 if Onionoo has a record for this bridge.", int(bool(bridges)) if ok else None)
    if doc:
        metric("tor_bridge_onionoo_published_timestamp_seconds", "When Onionoo last imported bridge data.",
               ts(doc.get("bridges_published")))
    if not bridges:
        return "\n".join(lines) + "\n"

    b = bridges[0]
    flags = set(b.get("flags") or [])
    for flag in sorted(flags | set(KNOWN_FLAGS)):
        metric("tor_bridge_onionoo_flag", "1 if the bridge authority assigned this flag.", int(flag in flags),
               {"flag": flag})
    metric("tor_bridge_onionoo_running", "1 if the bridge was running in the last bridge network status.",
           int(bool(b.get("running"))))
    metric("tor_bridge_onionoo_advertised_bandwidth_bytes", "Advertised bandwidth in bytes per second.",
           b.get("advertised_bandwidth"))
    metric("tor_bridge_onionoo_recommended_version", "1 if the bridge runs a recommended tor version.",
           None if b.get("recommended_version") is None else int(b["recommended_version"]))
    metric("tor_bridge_onionoo_last_seen_timestamp_seconds", "Last time the bridge was seen in a network status.",
           ts(b.get("last_seen")))
    metric("tor_bridge_onionoo_first_seen_timestamp_seconds", "First time the bridge was seen in a network status.",
           ts(b.get("first_seen")))
    metric("tor_bridge_onionoo_last_restarted_timestamp_seconds", "Last tor restart reported by the bridge.",
           ts(b.get("last_restarted")))
    metric("tor_bridge_onionoo_overload_general_timestamp_seconds", "Last general overload reported by the bridge.",
           None if b.get("overload_general_timestamp") is None else b["overload_general_timestamp"] // 1000)
    metric("tor_bridge_onionoo_info", "Bridge metadata from Onionoo.", 1, {
        "nickname": b.get("nickname", ""),
        "version": b.get("version", ""),
        "version_status": b.get("version_status", ""),
        "distributor": b.get("bridgedb_distributor", ""),
        "transports": ",".join(b.get("transports") or []),
    })
    return "\n".join(lines) + "\n"


def poll():
    while True:
        now = int(time.time())
        try:
            doc = fetch(read_fingerprint())
            text = render(doc, True, now)
        except Exception as e:  # keep serving; surface failure via tor_bridge_onionoo_up
            print(f"onionoo fetch failed: {e}", flush=True)
            text = render(None, False, now)
        with state["lock"]:
            state["metrics"] = text
        time.sleep(INTERVAL)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/metrics":
            with state["lock"]:
                body = state["metrics"].encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4")
        elif self.path == "/healthz":
            body = b"ok\n"
            self.send_response(200)
        else:
            body = b"not found\n"
            self.send_response(404)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    threading.Thread(target=poll, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
