# docker-admin — Image Versions (Phase 3)

| Component | Image / Tag | Notes |
| --- | --- | --- |
| docker-admin | `homelab/docker-admin:1.5.2` | Locally built (`Dockerfile`); stdlib-only whitelist HTTP server, Novelas job endpoint, read-only diagnostics, act layer, sanitized Compose read/authoring, one-call drift audit |
| Base image | `python:3.12-slim` | Pinned major/minor (build pulls latest patch) |
| Docker CLI | host `/usr/bin/docker` | Bind-mounted read-only at runtime (`v29.5.3`) |
| docker compose plugin | host `/usr/libexec/docker/cli-plugins/docker-compose` | Bind-mounted read-only at runtime (`v5.1.4`) |
| Image ID | `sha256:9ada391e95801b9b1a66a8c9f124986c89adae6026a5eb2be574e3f690441112` | Rebuild on `app.py` change |

## Changes

### 1.5.2 — 2026-11-05

- Audit response adds `report_text`: the exact headline plus only drift rows,
  ready for the model to return verbatim. Prevents truncation/regrouping.

### 1.5.1 — 2026-11-05

- Audit response includes `summary.headline` with exact counts, so the model
  quotes one line instead of inventing percentages.
- Audit directive: report only findings; remediation must use KORA tools
  (`kora.docker_logs`/`kora.docker_inspect`/`kora.docker_restart`/
  `kora.docker_start`/`kora.docker_compose_up`), never shell docker commands.

### 1.5.0 — 2026-11-05

- ADR-0021 amendment: read-only `GET /audit/compose`. One call compares every
  project's declared services (`compose config --services`) with its actual
  containers (`compose ps --all --format json`) and reports missing, extra,
  not-running, unhealthy and project-not-running. Service names + state only;
  no env values. Replaces model-driven 49-project loops/scripts.

### 1.4.0 — 2026-11-05

- ADR-0021: sanitized read projection — `GET /repo/services`,
  `GET /repo/service/<project>/<file>`. Filename allowlist (Compose +
  `.env.example` only), symlink/hard-link rejection, 200 KB cap.
- ADR-0022: approval-gated authoring — `POST /repo/service/<project>/<file>`,
  `/restore`, `POST /repo/project/<project>/rename`. Compose validation before
  replace, `.kora-backups/` backup, atomic replace, unified diff. `.env` is not
  readable or writable through the API; control-plane projects are refused.
- Nested read-write mount of `services/` only; `/repo` remains read-only.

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
