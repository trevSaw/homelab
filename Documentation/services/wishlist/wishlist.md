# wishlist

## Overview

- Purpose: Self-hosted wishlist/registry application for two independent household Registry groups.
- Category: Productivity.
- Current lifecycle state: Production (deployed 2026-11-01).
- Access model: LAN + Tailscale only; public Cloudflare/WAN access intentionally not enabled.

## Repository Location

- Service directory: `services/wishlist/`
- Compose file: `services/wishlist/compose.yaml`
- Documentation path: `Documentation/services/wishlist/wishlist.md`
- Image/version record: `services/wishlist/Versions.md`

## Runtime Information

- Container: `wishlist`
- Image: `ghcr.io/cmintey/wishlist:v0.69.0@sha256:a3c0482c5d55155a3aa96c4cbb63d2aa379f02ae3bbeb76909ffed2b15980f36`
- Internal port: `3280` (Caddy; Node backend on 3000)
- Restart policy: `unless-stopped`
- Networks: `proxy` (external, Traefik ingress only)
- Volumes: `/mnt/monarch/appdata/wishlist/{data,uploads}`
- Runtime user: root (upstream image has no `USER`; documented exception)
- Healthcheck: Node `fetch` against `http://127.0.0.1:3280/`
- Resource limits: 0.50 CPU, 512M memory

## Environment

| Variable | Value |
|---|---|
| `ORIGIN` | `https://wishlist.fatherfankscloud.uk` |
| `DEFAULT_CURRENCY` | `JPY` |
| `TOKEN_TIME` | `72` |
| `TZ` | `Asia/Tokyo` |

`ALLOWED_IPS` is deliberately unset to preserve upstream SSRF protection.

## Architecture Relationships

- Reverse proxy: Traefik `websecure` router `wishlist` on `proxy`.
- TLS: existing `*.fatherfankscloud.uk` wildcard certificate; no separate certificate requested.
- DNS: internal Technitium CNAME `wishlist.fatherfankscloud.uk -> mocha.fatherfankscloud.uk`.
- Database: SQLite at `/usr/src/app/data/prod.db`; no external database.
- No SMTP, OIDC, or additional services.

## Security Review

- Public signup must be disabled after account provisioning.
- Public Registry links grant view/claim only; no administrative access.
- Public claims cannot be undone by the claimant.
- No host ports, no SQLite/upload exposure, no additional proxy route.
- Product URL scraping uses upstream SSRF protection; private ranges are blocked.
- Backups contain personal data and are mode-restricted.
- Public WAN ingress is absent; adding it requires a separate approved design.

## Operational Notes

- Backup: `services/wishlist/scripts/backup.sh` writes to `/hive/backups/wishlist/` with 14-day retention. No cron schedule installed yet.
- Restore: stop the container, preserve the current `data/` directory, restore `prod.db` and `uploads/`, start, verify. Never delete production data before verification.
- Recovery test: restore into `/tmp/opencode/` and run a throwaway container; do not touch production mounts.
- Monitoring: container healthcheck + Traefik router reachability.
- Maintenance: pin image digests; review upstream release notes before upgrades.

## Governance Metadata

- ADR references: none (standard single-service deployment; no WAN ingress change).
- Migration priority: N/A (new deployment).
- Lifecycle: Production, restricted to LAN/Tailscale.

## Known Issues

- Public DNS currently returns the intentional blackhole `0.0.0.9`; no WAN ingress exists. Public Registry links do not work outside LAN/Tailscale.
- Upstream invitation UI requires selecting a group; Registry mode allows one member. Provision Tracy via a temporary group (see `services/wishlist/README.md`).
- Upstream image runs as root and has no built-in healthcheck.
