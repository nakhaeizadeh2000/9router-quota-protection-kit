#!/usr/bin/env python3
"""Persistent Codex quota controls for a 9Router instance."""

import concurrent.futures
import hashlib
import json
import logging
import os
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import URLError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

INTERVAL = 30
WINDOWS = ("session", "weekly")
DEFAULTS = {"enabled": False, "session": 2, "weekly": 1, "accountOverrides": {}}
MARKER = os.environ.get("QUOTA_GUARD_MARKER", "automaticQuotaGuardPaused")
API_PATH = os.environ.get("QUOTA_GUARD_API_PATH", "/_9router-quota-protection/settings")
MAX_OVERRIDES = 256
MAX_SETTINGS_BYTES = 65536


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Router:
    def __init__(self, base_url, data_dir):
        self.base_url = base_url.rstrip("/")
        self.data_dir = data_dir

    def request(self, path, *, cookie=None, data=None, method="GET", timeout=5):
        headers = {"Accept": "application/json"}
        if cookie is None:
            machine_id = (self.data_dir / "machine-id").read_text().strip()
            secret = (self.data_dir / "auth/cli-secret").read_text().strip()
            if not machine_id or not secret:
                raise ValueError("Missing local CLI credential")
            headers["x-9r-cli-token"] = hashlib.sha256(
                (machine_id + "9r-cli-auth" + secret).encode()
            ).hexdigest()[:16]
        else:
            headers["Cookie"] = cookie
        body = None
        if data is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(data).encode()
        request = Request(self.base_url + path, data=body, headers=headers, method=method)
        opener = build_opener(ProxyHandler({}), NoRedirect())
        with opener.open(request, timeout=timeout) as response:
            result = json.load(response)
        if not isinstance(result, dict):
            raise ValueError("Unrecognized router response")
        return result


def override_valid(value):
    return (
        isinstance(value, dict)
        and value.keys() == {"enabled", "session", "weekly"}
        and type(value["enabled"]) is bool
        and all(type(value[key]) is int and 1 <= value[key] <= 99 for key in WINDOWS)
    )


def normalize_settings(value):
    if not isinstance(value, dict):
        raise ValueError("Invalid persisted quota settings")
    # Migrate the original global-only state without changing its thresholds.
    if value.keys() == {"enabled", "session", "weekly"}:
        value = {**value, "accountOverrides": {}}
    if not valid_settings(value):
        raise ValueError("Invalid persisted quota settings")
    return {
        "enabled": value["enabled"],
        "session": value["session"],
        "weekly": value["weekly"],
        "accountOverrides": {
            key: dict(override) for key, override in value["accountOverrides"].items()
        },
    }


def valid_settings(value):
    return (
        isinstance(value, dict)
        and value.keys() == set(DEFAULTS)
        and type(value["enabled"]) is bool
        and all(type(value[key]) is int and 1 <= value[key] <= 99 for key in WINDOWS)
        and isinstance(value["accountOverrides"], dict)
        and len(value["accountOverrides"]) <= MAX_OVERRIDES
        and all(
            isinstance(key, str) and 1 <= len(key) <= 256 and override_valid(item)
            for key, item in value["accountOverrides"].items()
        )
    )


def remaining_percent(quota):
    if not isinstance(quota, dict) or quota.get("total") != 100 or quota.get("unlimited"):
        return None
    remaining = quota.get("remaining")
    if type(remaining) in (float, int) and 0 <= remaining <= 100:
        return remaining
    return None


def paused_by_guard(account):
    data = account.get("providerSpecificData")
    return isinstance(data, dict) and data.get(MARKER) is True


def effective_limits(settings, account_id):
    override = settings["accountOverrides"].get(account_id)
    if override and override["enabled"]:
        return override["session"], override["weekly"], "custom"
    return settings["session"], settings["weekly"], "global"


class SettingsConflict(ValueError):
    pass


class Guard:
    def __init__(self, router, settings_path):
        self.router = router
        self.settings_path = settings_path
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.instance = uuid.uuid4().hex
        self.revision = 0
        self.settings = normalize_settings(
            json.loads(settings_path.read_text()) if settings_path.exists() else DEFAULTS
        )
        self.accounts = []
        self.status = {"checkedAt": None, "paused": None, "unavailable": 0, "error": False}

    def settings_version(self):
        return f"{self.instance}:{self.revision}"

    def _write_settings(self, settings):
        temporary = self.settings_path.with_suffix(".tmp")
        with temporary.open("w") as file:
            json.dump(settings, file, separators=(",", ":"), ensure_ascii=False)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        temporary.replace(self.settings_path)

    def snapshot(self):
        with self.lock:
            return {
                "settings": normalize_settings(self.settings),
                "version": self.settings_version(),
                "status": {**self.status, "accounts": self.account_status(self.accounts, self.settings)},
            }

    def configure(self, settings, expected_version=None):
        settings = normalize_settings(settings)
        with self.lock:
            if expected_version is not None:
                if expected_version != self.settings_version():
                    raise SettingsConflict("Settings changed. Reload Quota Tracker before saving.")
                account_ids = {account["id"] for account in self.accounts}
                if settings["accountOverrides"].keys() - account_ids:
                    raise SettingsConflict("The account list changed. Reload Quota Tracker before saving.")
            if settings != self.settings:
                self._write_settings(settings)
                self.settings = settings
                self.revision += 1
        self.wake.set()

    def sync_accounts(self, accounts):
        account_ids = {account["id"] for account in accounts}
        with self.lock:
            self.accounts = [account.copy() for account in accounts]
            overrides = self.settings["accountOverrides"]
            if overrides.keys() - account_ids:
                settings = {**self.settings, "accountOverrides": {
                    key: value for key, value in overrides.items() if key in account_ids
                }}
                self._write_settings(settings)
                self.settings = settings
                self.revision += 1
            # Configure replaces the settings object instead of mutating an in-flight check.
            return self.settings, self.revision

    def account_status(self, accounts, settings):
        rows = []
        for account in accounts:
            session, weekly, mode = effective_limits(settings, account["id"])
            rows.append({
                "id": account["id"],
                "name": str(account.get("name") or account.get("id")),
                "isActive": account["isActive"],
                "pausedByGuard": paused_by_guard(account),
                "mode": mode,
                "effectiveSession": session,
                "effectiveWeekly": weekly,
            })
        return rows

    def set_active(self, path, account, active, revision):
        with self.lock:
            if revision != self.revision:
                return
            current = self.router.request(path)["connection"]
            if not isinstance(current, dict) or current.get("provider") != "codex" or current.get("authType") != "oauth":
                return
            if (current.get("isActive"), paused_by_guard(current)) != (
                account.get("isActive"), paused_by_guard(account)
            ):
                return
            updated = self.router.request(
                path, method="PUT", data={"isActive": active, "providerSpecificData": {MARKER: not active}}
            )["connection"]
            if not isinstance(updated, dict) or updated.get("isActive") is not active or paused_by_guard(updated) != (not active):
                raise ValueError("Router API did not apply the requested quota state")
            account.update(updated)
        logging.info("Codex connection %s %s", account["id"], "resumed" if active else "paused")

    def check_account(self, account, settings, revision):
        held = paused_by_guard(account)
        active = account["isActive"]
        path = "/api/providers/" + quote(account["id"], safe="")
        if not settings["enabled"]:
            if held:
                self.set_active(path, account, True, revision)
            return True
        if not active and not held:
            return True
        usage = self.router.request("/api/usage/" + quote(account["id"], safe="") + "?force=1", timeout=9)
        quotas = usage.get("quotas")
        if not isinstance(quotas, dict):
            return False
        session_limit, weekly_limit, _ = effective_limits(settings, account["id"])
        remaining = {key: remaining_percent(quotas.get(key)) for key in WINDOWS}
        if any(value is None for value in remaining.values()):
            return False
        depleted = remaining["session"] <= session_limit or remaining["weekly"] <= weekly_limit
        if active and depleted:
            self.set_active(path, account, False, revision)
        elif held and not depleted:
            self.set_active(path, account, True, revision)
        return True

    def check(self, workers):
        status = {"checkedAt": int(time.time()), "paused": None, "unavailable": 0, "error": False}
        try:
            connections = self.router.request("/api/providers")["connections"]
            if not isinstance(connections, list) or not all(isinstance(item, dict) for item in connections):
                raise ValueError("Unrecognized connection list")
            accounts = [
                account for account in connections
                if account.get("provider") == "codex" and account.get("authType") == "oauth"
            ]
            if (any(not isinstance(account.get("id"), str) or not account["id"]
                    or type(account.get("isActive")) is not bool for account in accounts)
                    or len({account["id"] for account in accounts}) != len(accounts)):
                raise ValueError("Unrecognized connection status")
            settings, revision = self.sync_accounts(accounts)
            pending = {workers.submit(self.check_account, account, settings, revision): account for account in accounts}
            for job in concurrent.futures.as_completed(pending):
                try:
                    if not job.result():
                        status["unavailable"] += 1
                except (URLError, OSError, ValueError, KeyError, TypeError) as error:
                    status["unavailable"] += 1
                    logging.warning("Quota check failed for %s (%s)", pending[job].get("id"), type(error).__name__)
            status["paused"] = sum(paused_by_guard(account) and not account["isActive"] for account in accounts)
            with self.lock:
                self.accounts = accounts
        except (URLError, OSError, ValueError, KeyError, TypeError) as error:
            status["error"] = True
            logging.warning("Cannot list router connections (%s)", type(error).__name__)
        with self.lock:
            self.status = status
        return INTERVAL

    def run(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as workers:
            while True:
                started = time.monotonic()
                self.wake.clear()
                delay = self.check(workers)
                self.wake.wait(max(0, delay - (time.monotonic() - started)))


class SettingsHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, payload):
        encoded = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Cache-Control", "no-store")
        if "version" in payload:
            self.send_header("ETag", '"' + payload["version"] + '"')
        self.end_headers()
        self.wfile.write(encoded)

    def serve_settings(self):
        if self.path != API_PATH:
            return self.reply(404, {"error": "Not found."})
        cookie = self.headers.get("Cookie")
        if not cookie:
            return self.reply(401, {"error": "Sign in to 9Router."})
        if self.command == "PUT" and self.headers.get("Origin") != self.server.origin:
            return self.reply(403, {"error": "Open Quota Tracker on the router dashboard."})
        try:
            auth = self.server.guard.router.request("/api/auth/status", cookie=cookie, timeout=3)
        except (URLError, OSError, ValueError):
            return self.reply(502, {"error": "Could not verify the dashboard session."})
        if auth.get("authenticated") is not True:
            return self.reply(401, {"error": "Sign in to 9Router."})
        if self.command == "PUT":
            if self.headers.get_content_type() != "application/json":
                return self.reply(415, {"error": "Expected JSON settings."})
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= MAX_SETTINGS_BYTES:
                    raise ValueError("Invalid length")
                settings = json.loads(self.rfile.read(length))
                if not valid_settings(settings):
                    raise ValueError("Invalid settings")
            except (ValueError, OSError):
                return self.reply(400, {"error": "Enter whole numbers between 1 and 99."})
            try:
                version = self.headers.get("If-Match")
                self.server.guard.configure(settings, version.strip('"') if version else None)
            except SettingsConflict as error:
                return self.reply(409, {"error": str(error)})
            except OSError:
                logging.exception("Could not save quota settings")
                return self.reply(500, {"error": "Could not save quota settings."})
        return self.reply(200, self.server.guard.snapshot())

    do_GET = serve_settings
    do_PUT = serve_settings


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    router = Router(os.environ["ROUTER_URL"], Path(os.environ["ROUTER_DATA_DIR"]))
    guard = Guard(router, Path(os.environ["STATE_DIRECTORY"]) / "settings.json")
    with ThreadingHTTPServer(("127.0.0.1", int(os.environ["QUOTA_PORT"])), SettingsHandler) as server:
        server.guard = guard
        server.origin = os.environ["DASHBOARD_ORIGIN"]
        threading.Thread(target=guard.run, daemon=True).start()
        server.serve_forever()


if __name__ == "__main__":
    main()
