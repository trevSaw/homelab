# docker-admin

Narrow, token-authenticated Docker administration helper for KORA/Hermes
(Phase 3).

## Overview
- Purpose: let KORA inspect live Docker state and perform controlled
  restart/start/stop/recreate/deploy **without** giving Hermes the Docker socket.
- Category: AI / Administration Boundary
- Current lifecycle state: Production
- Importance level: High
- Canonical documentation: `services/docker-admin/README.md`
- Decision: `Architecture/decisions/ADR-0012-KORA-Controlled-Docker-Administration.md`
- Phase report: `Documentation/Phase3/KORA_Controlled_Administration.md`

## Repository Location
- Service directory: `services/docker-admin/`
- Compose file: `services/docker-admin/compose.yaml`
- Environment template: `services/docker-admin/.env.example`
- Implementation: `services/docker-admin/app.py`

## Runtime Information
- Container name: `docker-admin`
- Image: `homelab/docker-admin:1.3.0` (built from `Dockerfile`, `python:3.12-slim`)
- User: `1000:1000` (repo owner, reads `/repo` 0600 `.env` for Compose) + group `999` (host `docker` gid)
- Ports: none published (`8765` on internal `kora-admin` network only)
- Networks: `kora-admin` (internal)
- Volumes: `/var/run/docker.sock` (rw — the only socket on the KORA admin
  path), `/home/fatherfrank/projects/homelab:/repo:ro`, host Docker CLI +
  compose plugin (ro), and `/hive`, `/ssd`, `/mnt` mounted **read-only** for
  `statvfs` capacity/inode numbers only (no file-reading endpoint exists)
- Restart policy: `unless-stopped`
- Hardening: read-only rootfs, `cap_drop: [ALL]`, `no-new-privileges`

## Secrets
- `DOCKER_ADMIN_TOKEN` — bearer token in the gitignored `.env`; the same value
  is written to the Hermes volume file `/opt/data/docker-admin.token`. Never
  committed, logged, or returned.

## Diagnostics (Phase 2)
- Read-only endpoints: `GET /diagnostics/overview`, `/diagnostics/host`,
  `/diagnostics/containers/<name>`, `/diagnostics/containers/<name>/logs`,
  `/diagnostics/ports?port=N`, `/diagnostics/compose/<project>`.
- KORA reaches them through one tool, `kora.diagnostics`, with an `op` enum.
- Log filtering is literal substring matching in Python — the caller's text is
  never used as a regex, a shell string, or a Docker format template.
- Purpose: answer "why is this broken?" (crashed, OOM, unhealthy, disk full)
  before KORA proposes a restart or deploy.
