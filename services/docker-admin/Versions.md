# docker-admin — Image Versions (Phase 3)

| Component | Image / Tag | Notes |
| --- | --- | --- |
| docker-admin | `homelab/docker-admin:1.3.0` | Locally built (`Dockerfile`); stdlib-only whitelist HTTP server, Novelas job endpoint, read-only diagnostics, act layer |
| Base image | `python:3.12-slim` | Pinned major/minor (build pulls latest patch) |
| Docker CLI | host `/usr/bin/docker` | Bind-mounted read-only at runtime (`v29.5.3`) |
| docker compose plugin | host `/usr/libexec/docker/cli-plugins/docker-compose` | Bind-mounted read-only at runtime (`v5.1.4`) |
| Image ID | `sha256:ab4f59d9f448563d74c8e861d70225f47a6346a779fe67e0279dcd4517bfca13` | Rebuild on `app.py` change |

## Changes

### 1.3.0 — 2026-11-04

- Act layer: `POST /containers/<name>/start`, `/stop` (timeout 1-120s, default
  20), and `POST /jobs/novelas/<job-id>/cancel`. All verified against the
  resulting state; all refuse the control plane.
- Cancelling a job leaves the inbox batch in place rather than archiving or
  deleting it.

### 1.2.0 — 2026-11-04

- Read-only diagnostics: `/diagnostics/overview`, `/host`, `/containers/<name>`,
  `/containers/<name>/logs`, `/ports`, `/compose/<project>`.
- Container overview uses a compact fixed `docker inspect --format` template, so
  large inventories cannot overflow the output cap and truncate JSON.
- Log filtering is literal substring matching in Python (no regex, no shell,
  no attacker-controlled Docker format string); 200-line cap, 120-char pattern.
- `/hive`, `/ssd`, `/mnt` mounted read-only for `statvfs` capacity/inode
  numbers only. No endpoint reads file contents.

### 1.1.0 — 2026-11-04

- `POST /jobs/novelas`, `GET /jobs/novelas`, `GET /jobs/novelas/<job-id>`: one
  named Novelas pipeline operation with fixed image, mounts and argv (no shell,
  enums only).
- Exited job containers pruned by count (25 kept); only names matching
  `novelas-job-[a-f0-9]{12}` are removable.
- Optional Discord notifier: the job container posts its own run summary to
  `NOVELAS_NOTIFY_WEBHOOK` (set in `.env`); the helper only forwards the URL,
  keeping `docker-admin` without internet access. Disabled when unset.
- `DOCKER_ADMIN_HOST_REPO` so job bind mounts resolve on the host, not `/repo`.

### 1.0.0 — 2026-10-06

- Initial Phase 3 helper: container/image/network/volume inspection, restart,
  Compose validate/up, bearer-token auth, read-only rootfs.

Last reviewed: 2026-11-04
