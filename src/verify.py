#!/usr/bin/env python3
"""Exercise Quota Guard with isolated 9Router containers and synthetic quotas."""

import argparse
import concurrent.futures
import json
import logging
import os
import re
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from urllib.error import URLError

from quota_guard import DEFAULTS, INTERVAL, Guard, Router, paused_by_guard

IMAGE_PATTERN = r"(?:docker\.io/)?decolua/9router@sha256:[0-9a-f]{64}"
LIVE_DATA = Path(os.environ.get("QG_DATA_DIR", "/var/lib/9router-quota-protection/data"))
LIVE_URL = os.environ.get("QG_ROUTER_URL", "http://127.0.0.1:20128")
ACTIVE = "quota-guard-active-fixture"
CUSTOM = "quota-guard-custom-fixture"
MANUAL = "quota-guard-manual-fixture"
STALE = "quota-guard-stale-fixture"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def docker(*args):
    return subprocess.check_output(["docker", *args], text=True).strip()


class FixtureRouter(Router):
    def __init__(self, base_url, data_dir):
        super().__init__(base_url, data_dir)
        self.windows = {
            ACTIVE: {"session": 2, "weekly": 10},
            CUSTOM: {"session": 10, "weekly": 10},
        }

    def request(self, path, **kwargs):
        if path.startswith("/api/usage/"):
            account_id = path.removeprefix("/api/usage/").removesuffix("?force=1")
            require(account_id in self.windows, "Queried an unexpected account")
            return {"quotas": {
                name: {"total": 100, "remaining": number}
                for name, number in self.windows[account_id].items()
            }}
        return super().request(path, **kwargs)

    def verify_state(self, active, custom_active, manual_active=False):
        connection = self.request("/api/providers/" + ACTIVE)["connection"]
        require(connection["isActive"] is active and paused_by_guard(connection) is (not active),
                "Unexpected state of the global-limit fixture")
        custom = self.request("/api/providers/" + CUSTOM)["connection"]
        require(custom["isActive"] is custom_active and paused_by_guard(custom) is (not custom_active),
                "Unexpected state of the per-account fixture")
        manual = self.request("/api/providers/" + MANUAL)["connection"]
        require(manual["isActive"] is manual_active and not paused_by_guard(manual),
                "A manually disabled fixture changed")
        for account in (connection, custom):
            require(account["providerSpecificData"]["fixture"] == "preserve", "Provider metadata was lost")


def boot(image, name, data_dir, environment=()):
    env_args = [arg for value in environment for arg in ("--env", value)]
    docker(
        "run", "--detach", "--name", name, "--user", "1000:1000", "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges:true", "--publish", "127.0.0.1::20128",
        "--env", "PORT=20128", "--env", "HOSTNAME=0.0.0.0", "--env", "DATA_DIR=/app/data",
        "--volume", str(data_dir) + ":/app/data", *env_args, "--entrypoint", "node", image, "custom-server.js",
    )
    address = docker("port", name, "20128/tcp")
    router = FixtureRouter("http://" + address, data_dir)
    deadline = time.monotonic() + 55
    while time.monotonic() < deadline:
        try:
            if router.request("/api/health", cookie="", timeout=2).get("ok"):
                return router
        except (URLError, OSError):
            pass
        time.sleep(1)
    raise RuntimeError("The isolated 9Router container did not become ready")


def seed(router):
    fixtures = [
        {"id": key, "provider": "codex", "authType": "oauth", "isActive": active,
         "name": key, "priority": priority, "providerSpecificData": {"fixture": "preserve"}}
        for priority, (key, active) in enumerate(((ACTIVE, True), (CUSTOM, True), (MANUAL, False)), 1)
    ]
    database = router.request("/api/settings/database")
    database["providerConnections"] = fixtures
    require(router.request("/api/settings/database", method="POST", data=database).get("success"),
            "Could not seed the isolated database")


def verify_upgrade(old_image, new_image, expected_version):
    with tempfile.TemporaryDirectory(prefix="9router-quota-test-", dir="/var/tmp") as tmp:
        directory = Path(tmp)
        os.chmod(directory, 0o711)
        data = directory / "data"
        auth = data / "auth"
        auth.mkdir(parents=True)
        for file in (data / "machine-id", auth / "cli-secret"):
            file.write_text(os.urandom(32).hex())
            os.chmod(file, 0o600)
            os.chown(file, 1000, 1000)
        for folder in (auth, data):
            os.chown(folder, 1000, 1000)
            os.chmod(folder, 0o700)

        name = directory.name
        settings = directory / "settings.json"
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as workers:
            try:
                router = boot(old_image, name, data)
                seed(router)
                # Load the pre-feature state to exercise migration from the old kit.
                settings.write_text(json.dumps({"enabled": False, "session": 2, "weekly": 1}) + "\n")
                guard = Guard(router, settings)
                require(guard.snapshot()["settings"]["accountOverrides"] == {}, "Old settings did not migrate")
                enabled = {
                    **DEFAULTS,
                    "enabled": True,
                    "accountOverrides": {CUSTOM: {"enabled": True, "session": 20, "weekly": 5}, STALE: {
                        "enabled": True, "session": 40, "weekly": 40
                    }},
                }
                guard.configure(enabled)
                guard.check(workers)
                require(STALE not in guard.snapshot()["settings"]["accountOverrides"], "Stale override was not pruned")
                router.verify_state(False, False)
                print("Old image: global and per-account limits paused the correct fixtures.", flush=True)

                docker("rm", "--force", name)
                router = boot(new_image, name, data)
                version = router.request("/api/version", cookie="")["currentVersion"]
                require(version == expected_version, "Unexpected version in the new image")
                guard = Guard(router, settings)
                require(guard.snapshot()["settings"] == {
                    "enabled": True,
                    "session": 2,
                    "weekly": 1,
                    "accountOverrides": {CUSTOM: {"enabled": True, "session": 20, "weekly": 5}},
                }, "Guard settings changed during replacement")
                router.verify_state(False, False)
                print("After container replacement: global and custom settings and markers survived.", flush=True)

                router.windows[ACTIVE] = {"session": 100, "weekly": 100}
                router.windows[CUSTOM] = {"session": 15, "weekly": 100}
                guard.check(workers)
                router.verify_state(True, False)
                router.windows[CUSTOM] = {"session": 100, "weekly": 100}
                guard.check(workers)
                router.verify_state(True, True)
                router.windows[CUSTOM] = {"session": 100, "weekly": 1}
                guard.check(workers)
                router.verify_state(True, False)
                router.windows[CUSTOM] = {"session": 100, "weekly": 100}
                guard.check(workers)
                guard.configure({**guard.snapshot()["settings"], "enabled": False})
                guard.check(workers)
                router.verify_state(True, True)
                print("Custom threshold, recovery, weekly override, switch-off recovery and manual disable passed.")
            finally:
                subprocess.run(["docker", "rm", "--force", name], check=False, capture_output=True)


class ReadOnlyRouter(Router):
    def request(self, path, *, method="GET", **kwargs):
        require(method == "GET", "The production smoke test only permits GET requests")
        return super().request(path, method=method, **kwargs)


def verify_live(expected_version, url=LIVE_URL, data=LIVE_DATA):
    router = ReadOnlyRouter(url, data)
    version = router.request("/api/version", cookie="")["currentVersion"]
    require(version == expected_version, "The running version differs from the requested version")
    accounts = [
        item for item in router.request("/api/providers")["connections"]
        if item["provider"] == "codex" and item["authType"] == "oauth"
    ]
    require(bool(accounts), "There are no Codex OAuth connections to test")
    reports = []

    class ReadOnlyGuard(Guard):
        def set_active(self, path, account, active, revision):
            pass

        def check(self, workers):
            started = time.monotonic()
            delay = super().check(workers)
            reports.append((started, self.snapshot()["status"]))
            return delay

    with tempfile.TemporaryDirectory(prefix="9router-quota-read-") as directory:
        guard = ReadOnlyGuard(router, Path(directory) / "settings.json")
        guard.configure({**DEFAULTS, "enabled": True, "accountOverrides": {}})
        threading.Thread(target=guard.run, daemon=True).start()
        deadline = time.monotonic() + INTERVAL + 35
        while len(reports) < 2 and time.monotonic() < deadline:
            time.sleep(0.1)
        require(len(reports) >= 2, "Did not observe two complete live checks")
        (first, first_status), (second, second_status) = reports[:2]
        require(abs(second - first - INTERVAL) < 1, "The live worker interval was not 30 seconds")
        for status in (first_status, second_status):
            require(not status["error"] and status["unavailable"] == 0, "One or more quota reads failed")
    monitored = sum(account["isActive"] or paused_by_guard(account) for account in accounts)
    require(monitored > 0, "No active or guard-paused connections were eligible for quota checks")
    print("9Router {}: {} connections, two successful read-only cycles {:.1f}s apart.".format(
        version, monitored, second - first))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", required=True, help="Expected 9Router version")
    parser.add_argument("--live", action="store_true", help="Run a read-only check on the configured instance")
    parser.add_argument("--live-url", help="Router URL for a live read-only check")
    parser.add_argument("--data-dir", type=Path, help="Persistent data directory for a live read-only check")
    parser.add_argument("--from-image", help="Official old Docker image by digest")
    parser.add_argument("--to-image", help="Official new Docker image by digest")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    if args.live and args.from_image is None and args.to_image is None:
        verify_live(args.version, args.live_url or LIVE_URL, args.data_dir or LIVE_DATA)
    elif not args.live and all(re.fullmatch(IMAGE_PATTERN, image or "") for image in
                               (args.from_image, args.to_image)):
        verify_upgrade(args.from_image, args.to_image, args.version)
    else:
        parser.error("Provide either --live or both official images pinned by digest")


if __name__ == "__main__":
    main()
