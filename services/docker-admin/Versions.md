# docker-admin — Image Versions (Phase 3)

| Component | Image / Tag | Notes |
| --- | --- | --- |
| docker-admin | `homelab/docker-admin:1.1.0` | Locally built (`Dockerfile`); stdlib-only whitelist HTTP server + Novelas job endpoint |
| Base image | `python:3.12-slim` | Pinned major/minor (build pulls latest patch) |
| Docker CLI | host `/usr/bin/docker` | Bind-mounted read-only at runtime (`v29.5.3`) |
| docker compose plugin | host `/usr/libexec/docker/cli-plugins/docker-compose` | Bind-mounted read-only at runtime (`v5.1.4`) |
| Image ID | `sha256:68a9131db5e2ecfbf9469c221843a27e88d8be63aac7375330f503bdc1a61d74` | Rebuild on `app.py` change |

## Changes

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
