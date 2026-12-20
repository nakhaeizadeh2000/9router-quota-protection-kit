---
name: 9router-quota-protection
description: Install, verify, repair, and upgrade the portable Automatic quota protection add-on on an existing 9Router server.
---

# 9Router Quota Guard

Read `AGENTS.md` and `README.md` from the kit before deploying. When the user supplies SSH access and requests the feature, use that authorization to inspect the target, install the feature and complete its acceptance checks.

## Execute

1. Run `python3 scripts/remote.py inspect --host HOST --user USER`. Supply the SSH authentication method, port and target details from the user. Discover the router's public dashboard origin and target container.
2. Run `python3 scripts/remote.py deploy --host HOST --user USER --origin https://...`. The host harness exercises the official current image in isolated containers, installs the sidecar and Nginx integration with rollback, and runs two live read-only quota checks.
3. If the deployment differs from the direct Docker Compose and host Nginx integration, follow the adaptation steps in `AGENTS.md`. Keep the persistent data and existing public interface. Do not copy deployment-specific passwords, addresses or policy settings from other instances.
4. Complete all acceptance checks in `AGENTS.md`, including the authenticated dashboard and a real model response when the customer has a working Codex connection. Diagnose and fix recoverable failures instead of stopping at a successful package copy.
5. For upgrades use `verify-upgrade --version X.Y.Z` and `upgrade --version X.Y.Z`; the harness resolves the official versioned platform manifest and tests the replacement with synthetic data before touching the selected service.

## Design requirements

- External Systemd service and frontend injection via reverse proxy. No application source or image edits.
- Pause only active Codex OAuth connections when either quota window reaches its configured remaining threshold. Resume only connections marked by the guard when both windows recover. Missing or invalid quota data preserves the existing state.
- Store settings in a private persistent state directory and pause markers in 9Router's persistent provider metadata.
- Keep existing endpoints, Docker data, Provider state and API Keys when updating. Back up before replacing the selected Compose service and verify SQLite and health before resuming the guard.
- Keep credentials in the provided session, and exclude them from output and the portable source tree.
