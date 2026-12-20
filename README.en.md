# 9Router Automatic Quota Protection

A host-side add-on for the official `decolua/9router` Docker deployment. It adds global quota thresholds and optional per-account overrides for Codex OAuth connections without modifying the 9Router image.

## Features

- Global 5-hour and weekly remaining-quota limits
- Optional custom 5-hour and weekly limits for each Codex OAuth account
- Dynamic account list that follows the current 9Router provider list
- Automatic cleanup of overrides for removed accounts
- Pause and resume based on both quota windows
- Manual account disables are preserved
- Existing provider metadata is preserved when the guard writes its pause marker
- Persistent settings and a separate Systemd service
- Digest-pinned isolated upgrade tests with SQLite, provider, API key and rollback checks
- Dashboard panel injected through the existing Nginx HTTPS vhost
- Compact expandable per-account section with desktop and mobile layouts

## Install with Codex

Open the complete folder as a Codex project. Tell the agent the SSH destination and the HTTPS dashboard Origin, then ask it to deploy and verify the feature.

```text
Install Automatic quota protection on my existing 9Router server with this kit. Use the SSH access I provide, detect the correct Router container, run the isolated tests, install the service and complete the live HTTPS and dashboard checks.
```

The kit never includes a password, token, API key or private key.

## Direct commands

```bash
sudo ./scripts/install.sh --origin https://router.example.com
./scripts/test-isolated.sh
python3 scripts/test-panel.py
sudo ./scripts/check.sh
```

For remote deployment:

```bash
python3 scripts/remote.py deploy --host SERVER --user USER --origin https://router.example.com --ask-password
```

Use `--container` and `--site` when the host runs multiple Router instances. The installer records the selected Compose service and creates a backup before changing managed files.

## Upgrade behavior

Use a versioned official release and its platform manifest digest. The harness runs the candidate in isolated containers first, then changes only the selected Router service. It verifies health, version, SQLite, provider state, API keys, quota settings and pause markers. A failed operation restores the previous Compose file and persistent data.

## Test coverage

The isolated test covers migration from the old three-field settings, global limits, per-account limits, stale-account cleanup, metadata preservation, incomplete quota data, weekly and 5-hour recovery, switch-off recovery, manual disables and persistence across a Container replacement.

The panel acceptance test covers HTTPS injection, no-store responses, dashboard login, invalid sessions, Origin validation, threshold validation, save, reload, mobile layout and Chromium interaction.

## License

MIT. See [LICENSE](LICENSE).
