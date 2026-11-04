# docker-admin — Image Versions (Phase 3)

| Component | Image / Tag | Notes |
| --- | --- | --- |
| docker-admin | `homelab/docker-admin:1.2.0` | Locally built (`Dockerfile`); stdlib-only whitelist HTTP server, Novelas job endpoint, read-only diagnostics |
| Base image | `python:3.12-slim` | Pinned major/minor (build pulls latest patch) |
| Docker CLI | host `/usr/bin/docker` | Bind-mounted read-only at runtime (`v29.5.3`) |
| docker compose plugin | host `/usr/libexec/docker/cli-plugins/docker-compose` | Bind-mounted read-only at runtime (`v5.1.4`) |
| Image ID | `sha256:2b7accec964f2e1da143a95ebfd43360ff193cc21e3dbf6e16b376b3bd53f4db` | Rebuild on `app.py` change |

## Changes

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
