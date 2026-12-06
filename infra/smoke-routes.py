#!/usr/bin/env python3
"""Read-only smoke of the existing site and the mounted Schedule release."""

import argparse
import hashlib
import http.client
import ipaddress
import json
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

BASELINE_PATHS = ("/", "/schedulefoo", "/healthz", "/readyz")
MAX_BODY = 4 * 1024 * 1024
ASSET = re.compile(rb'["\'](/schedule/assets/[A-Za-z0-9._-]+\.(?:js|css))["\']')


class SmokeError(Exception):
    pass


def require(condition, label):
    if not condition:
        raise SmokeError(label)


class Origin:
    def __init__(self, value):
        url = urlsplit(value)
        require(url.scheme in {"http", "https"} and url.hostname and url.path in {"", "/"}
                and not (url.username or url.password or url.query or url.fragment), "invalid origin")
        if url.scheme == "http":
            try:
                loopback = ipaddress.ip_address(url.hostname).is_loopback
            except ValueError:
                loopback = False
            require(loopback, "HTTP smoke is loopback-only")
        self.scheme = url.scheme
        self.host = url.hostname
        self.port = url.port or (443 if self.scheme == "https" else 80)

    def get(self, path):
        connection = (http.client.HTTPSConnection if self.scheme == "https" else http.client.HTTPConnection)(
            self.host, self.port, timeout=5
        )
        try:
            connection.request("GET", path, headers={"Accept-Encoding": "identity"})
            response = connection.getresponse()
            body = response.read(MAX_BODY + 1)
            require(len(body) <= MAX_BODY, f"response too large: {path}")
            return response.status, {key.lower(): value for key, value in response.getheaders()}, body
        except (OSError, http.client.HTTPException):
            raise SmokeError(f"request failed: {path}") from None
        finally:
            connection.close()


def digest(value):
    return hashlib.sha256(value).hexdigest()


def existing_site(origin, marker):
    signatures = {}
    for path in BASELINE_PATHS:
        status, headers, body = origin.get(path)
        if path == "/":
            require(status == 200 and b"<title>Schedule</title>" not in body, "existing home missing or replaced")
            if marker is not None:
                require(marker in body, "existing home marker missing")
                body = marker
        else:
            require(b"<title>Schedule</title>" not in body, f"Schedule shell leaked: {path}")
        signatures[path] = [status, digest(headers.get("location", "").encode()), digest(body)]
    return signatures


def no_public_cache(headers, label):
    require("no-store" in headers.get("cache-control", "") and
            "noindex" in headers.get("x-robots-tag", "") and "nofollow" in headers.get("x-robots-tag", ""),
            f"privacy headers missing: {label}")


def check_schedule(origin, published):
    status, headers, _ = origin.get("/schedule")
    require(status == 308 and headers.get("location") == "/schedule/", "canonical /schedule redirect failed")
    status, headers, body = origin.get("/schedule/")
    require(status == 200 and b"<title>Schedule</title>" in body, "built Schedule shell missing")
    no_public_cache(headers, "public shell")
    require(b'href="/assets/images/favicon.png"' in body, "portfolio favicon missing")
    linked = set(ASSET.findall(body))
    require(any(asset.endswith(b".js") for asset in linked), "compiled public script missing")

    status, headers, body = origin.get("/schedule/mini/")
    require(status == 200 and body == b"Telegram Mini App is no longer available."
            and headers.get("content-type", "").startswith("text/plain"), "Mini App is still accessible")
    no_public_cache(headers, "retired Mini App")
    for asset in sorted(linked):
        status, headers, body = origin.get(asset.decode("ascii"))
        expected = "css" if asset.endswith(b".css") else "javascript"
        require(status == 200 and expected in headers.get("content-type", "") and body,
                "bundled asset missing or served as HTML")

    status, headers, body = origin.get("/schedule/api/public/calendar")
    no_public_cache(headers, "public calendar")
    data = json.loads(body)
    if published:
        require(status == 200 and isinstance(data, dict) and
                set(data) == {"timezone", "server_now", "range_start", "range_end", "busy"} and
                data["timezone"] == "Europe/Moscow" and isinstance(data["busy"], list) and all(
                    isinstance(row, dict) and set(row) == {"start", "end", "label", "color"} and row["label"] == "Busy"
                    for row in data["busy"]
                ), "published calendar schema changed or exposes private fields")
    else:
        require(status == 503 and data == {"detail": "Schedule unavailable"}, "calendar not paused")

    status, headers, body = origin.get("/schedule/api/owner/calendar")
    require(status == 401 and json.loads(body) == {"detail": "Authentication required"}, "owner API not isolated")
    no_public_cache(headers, "owner API")
    for path in ("/schedule/api/sync", "/schedule/data/smoke.sqlite3", "/schedule/private-input/smoke.pdf",
                 "/schedule/assets/smoke-missing.js"):
        status, _, body = origin.get(path)
        require(status == 404 and json.loads(body) == {"detail": "Not Found"}, f"unexpected route: {path}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--origin", required=True, help="HTTPS origin (HTTP permitted on loopback only)")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--capture-baseline", type=Path)
    mode.add_argument("--check-baseline", type=Path)
    mode.add_argument("--baseline", type=Path, help="compare existing site and verify Schedule")
    parser.add_argument("--root-marker-file", type=Path, help="stable existing homepage substring, for dynamic pages")
    parser.add_argument("--publication", choices=("paused", "published"), default="paused")
    args = parser.parse_args()
    try:
        origin = Origin(args.origin)
        marker = None
        if args.root_marker_file is not None:
            with args.root_marker_file.open("rb") as file:
                marker = file.read(4097).rstrip(b"\r\n")
            require(8 <= len(marker) <= 4096, "homepage marker must be 8–4096 bytes")
        actual = {"origin": [origin.scheme, origin.host, origin.port], "routes": existing_site(origin, marker)}
        if args.capture_baseline is not None:
            fd = os.open(args.capture_baseline, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                json.dump(actual, file)
                file.write("\n")
            print("Existing-site baseline captured")
            return
        baseline = args.check_baseline or args.baseline
        require(actual == json.loads(baseline.read_text(encoding="utf-8")), "existing-site baseline changed")
        if args.baseline is not None:
            check_schedule(origin, args.publication == "published")
        print("Existing-site and Schedule routes verified" if args.baseline else "Existing-site baseline verified")
    except SmokeError as error:
        parser.exit(1, f"Route smoke failed: {error}\n")
    except (OSError, ValueError):
        parser.exit(1, "Route smoke failed: invalid origin, baseline or response (details suppressed)\n")


if __name__ == "__main__":
    main()
