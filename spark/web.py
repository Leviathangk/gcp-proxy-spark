"""web.py serves traffic reports and authenticated subscriptions on loopback.
Nginx terminates TLS and rate-limits incoming requests. Subscription responses
use the same monthly report for readable node labels and quota headers, leaving
the persisted manifest and its protocol credentials unchanged between refreshes.
"""
import base64
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .core import load, subscription
from .traffic import public_report


def subscription_display(m, report):
    """subscription_display returns request-local names and client-readable quota headers.
    The caller supplies one fresh monthly report and a validated manifest. The
    returned shallow manifest copy adds only a display mapping; existing nested
    node records remain read-only and retain their original identities.

    Protocol totals include imported historical traffic for that protocol, so a
    refresh cannot erase usage when a legacy node becomes a Spark node. Header
    counters remain integer bytes for clients, while node labels use decimal
    units matching the legacy exporter. The next UTC reset is reported as the
    subscription expiry, matching the former monthly display convention.
    """
    aliases = {"hysteria2": "hy2", "tuic": "tuic5"}
    labels = {"vless": "稳定优化", "hysteria2": "速度优化", "anytls": "延迟优化", "tuic": "备用速度"}
    # Use the configured machine region rather than a client's mutable GeoIP database.
    flag = {"美国": "🇺🇸", "韩国": "🇰🇷"}.get(m["region"].split("·", 1)[0], "")
    names = {}
    for n in m["nodes"]:
        usage = report["protocols"].get(n["protocol"], {})
        count = usage.get("upload", 0) + usage.get("download", 0)
        # Match legacy decimal MB below 0.1 GB, then display one decimal GB.
        amount = f"{count / 1e6:.1f}MB" if count < 1e8 else f"{count / 1e9:.1f}GB"
        label = labels.get(n["protocol"])
        suffix = f"-{label}" if label else ""
        names[n["id"]] = (flag + " " if flag else "") + f'{aliases.get(n["protocol"], n["protocol"])}{suffix}-{amount}'
    total = m.get("cutoff_bytes") or m["quota_bytes"]
    reset = int(report["next_reset_at"])
    title = base64.b64encode(m["region"].encode()).decode()
    headers = {"subscription-userinfo": f'upload={report["upload"]}; download={report["download"]}; total={total}; expire={reset}',
               "profile-title": "base64:" + title, "profile-update-interval": "1",
               "Content-Disposition": 'attachment; filename="spark-subscription"',
               "X-Traffic-Reset-At": str(reset)}
    return dict(m, _traffic_names=names), headers


def handler(manifest, state_path, status=None):
    class Handler(BaseHTTPRequestHandler):
        server_version = "Spark"
        sys_version = ""

        def log_message(self, *args):
            pass  # URL contains a bearer credential; never log it.

        def setup(self):
            super().setup()
            self.connection.settimeout(10)

        def reply(self, code, body=b"", mime="application/json", extra=None):
            self.send_response(code)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; object-src 'none'; frame-ancestors 'none'")
            for key, value in (extra or {}).items():
                self.send_header(key, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            url = urlsplit(self.path)
            assets = {"/traffic": ("traffic.html", "text/html; charset=utf-8"),
                      "/traffic.js": ("traffic.js", "application/javascript"),
                      "/traffic.css": ("traffic.css", "text/css")}
            if url.path in assets:
                filename, mime = assets[url.path]
                self.reply(200, Path(__file__).with_name("assets").joinpath(filename).read_bytes(), mime)
                return
            is_sub = url.path.startswith("/sub/")
            if not is_sub and url.path != "/api/traffic":
                self.reply(404, b'{"error":"not found"}')
                return
            try:
                m = load(manifest)
                if is_sub:
                    token = url.path[len("/sub/"):]
                    if not hmac.compare_digest(token.encode(), m["subscription_token"].encode()):
                        self.reply(404, b'{"error":"not found"}')
                        return
                    query = parse_qs(url.query, keep_blank_values=True)
                    fmt = query.get("format", [m["mode"]])
                    if len(fmt) != 1 or fmt[0] not in ("singbox", "clash", "shadowrocket"):
                        self.reply(400, b'{"error":"invalid format"}')
                        return
                state = json.loads(Path(state_path).read_text())
                # The unprivileged web process never needs access to system D-Bus.
                # Root collector samples the service state alongside the counters.
                report = public_report(state, m, service_active=status() if status else state.get("service_active"))
                if not is_sub:
                    self.reply(200, json.dumps(report).encode())
                elif report["stale"] or report["service_active"] is not True:
                    self.reply(503, b'{"error":"service or accounting not ready"}')
                else:
                    display, headers = subscription_display(m, report)
                    body, mime = subscription(display, fmt[0], report["exhausted"])
                    self.reply(200, body, mime, headers)
            except (OSError, ValueError, KeyError, TypeError):
                self.reply(503, b'{"error":"not ready"}')
    return Handler


def serve(manifest, state, port=9105):
    server = ThreadingHTTPServer(("127.0.0.1", port), handler(manifest, state))
    server.daemon_threads = True
    server.serve_forever()
