---
title: docker-admin Service README
document_type: README
service: docker-admin
owner: Homelab
status: Active
version: 1.1.0
last_reviewed: 2026-11-05
related_documents:
  - Architecture/decisions/ADR-0012-KORA-Controlled-Docker-Administration.md
  - Documentation/Phase3/KORA_Controlled_Administration.md
  - services/hermes/README.md
---

# docker-admin (KORA controlled administration boundary)

`docker-admin` is the **narrow, token-authenticated administration helper** that
lets KORA/Hermes inspect and (in a limited way) manage the homelab without
Hermes ever receiving the Docker socket.

```text
KORA (policy/orchestration)
   ↓ Hermes plugin tools (kora.docker_*)
Hermes (execution harness, uid 10000, NO docker.sock)
   ↓ HTTP + bearer token over internal `kora-admin` network
docker-admin (whitelist HTTP API, uid 1000, has docker.sock)
   ↓ fixed `docker` / `docker compose` argv
Docker daemon
```

## Why this exists

Phase 1 required *truthful* live-state reasoning; Phase 2 added narrow read-only
qBittorrent inspection. Phase 3 adds controlled homelab administration. The
Docker socket is effectively host-level privilege, so it is **not** given to
Hermes. Instead a single dedicated helper owns the socket and exposes only the
operations KORA actually needs, each built from validated arguments.

The helper is **not a generic Docker proxy**. There is no "run arbitrary docker
command" or "call arbitrary Docker API path" endpoint.

## Exposed operations

All endpoints require `Authorization: Bearer $DOCKER_ADMIN_TOKEN` except
`/healthz`.

| Method | Path | Purpose | Type |
| --- | --- | --- | --- |
| GET | `/healthz` | Liveness/version | read |
| GET | `/containers` | List containers (state/health/image/networks/ports) | read |
| GET | `/containers/<name>` | Inspect one container (state, health, networks, mounts, restart policy, env **keys only**) | read |
| GET | `/containers/<name>/logs?tail=N` | Recent logs | read |
| GET | `/images/<ref>` | Image info (tags/id/size/created/digests); accepts a container name | read |
| GET | `/networks` · `/networks/<name>` | Network list / inspect | read |
| GET | `/volumes` · `/volumes/<name>` | Volume list / inspect | read |
| POST | `/containers/<name>/restart` | Restart one container, then verify | **write** |
| POST | `/containers/<name>/start` | Start one stopped container, then verify | **write** |
| POST | `/containers/<name>/stop` | Stop one container (`timeout` 1-120s), then verify | **write** |
| POST | `/jobs/novelas/<job-id>/cancel` | Stop a running Novelas job | **write** |
| POST | `/compose/validate` | `docker compose config --quiet` for one project | read |
| POST | `/compose/up` | `docker compose up -d --no-build` for one project (recreate/deploy), then report | **write** |
| GET | `/audit/compose` | One read-only drift audit: Compose services vs running containers | read |
| GET | `/repo/services` | List project dirs with a Compose file (names only) | read |
| GET | `/repo/service/<project>/<file>` | Raw allowlisted Compose/`.env.example` text | read |
| POST | `/repo/service/<project>/<file>` | Validate, back up and atomically write one allowlisted file | **write** |
| POST | `/repo/service/<project>/<file>/restore` | Restore a named `.kora-backups/` backup, revalidate | **write** |
| POST | `/repo/project/<project>/rename` | Rename one project directory | **write** |
| POST | `/jobs/novelas` | Start one Novelas pipeline job (fixed argv, fixed mounts) | **write** |
| GET | `/jobs/novelas` | Recent Novelas jobs (state, age) | read |
| GET | `/jobs/novelas/<job-id>` | One job: container state, log tail, machine-readable result | read |
| GET | `/diagnostics/overview` | Container counts, unhealthy/restarting/crashed lists, Docker disk usage, free space | read |
| GET | `/diagnostics/host` | Load average, memory, uptime, filesystem and inode usage | read |
| GET | `/diagnostics/containers/<name>` | State, restarts, OOM flag, health output, ports, mounts, findings | read |
| GET | `/diagnostics/containers/<name>/logs?pattern=&tail=` | Literal substring filter over recent logs | read |
| GET | `/diagnostics/ports?port=N` | Which containers publish or expose a port | read |
| GET | `/diagnostics/compose/<project>` | Per-project service state (`compose ps`) | read |

**Never exposed:** delete/remove (containers, images, volumes, networks), prune,
exec, attach, kill, build, pull, push, arbitrary `docker <anything>`, arbitrary
Docker API paths, raw `docker compose config` output (would resolve secrets).

**Control-plane protection:** the helper refuses to restart `hermes` or
`docker-admin`, and refuses to `compose up`, write or rename `hermes`,
`docker-admin` or the deprecated `taskbridge`. Write endpoints require
`{"confirm": true}`.

### Compose read/authoring (ADR-0021/0022)

The `/repo/service/...` endpoints are a **filename allowlist**, not a directory
mount. Only `compose.yaml`, `compose.yml`, `docker-compose.yml` and
`.env.example` under `services/<project>/` are reachable. `.env`, source,
scripts, `.git` and `Personal/` are never returned or accepted as write
targets. Reads are capped at 200 KB and reject symlinks; `.env.example` hard
links are rejected.

Writes validate Compose with `docker compose config -q` before touching the
canonical file, copy the current file to
`services/<project>/.kora-backups/<file>.bak-<ts>-<hex>` (gitignored), then
replace atomically and return a unified diff. `restore` reads a named backup,
revalidates and backs up the current file first. `rename` moves one project
directory and refuses an existing destination. There is no delete/remove.

The helper mounts `/repo` read-only and adds a nested read-write mount of
`services/` only. It runs as uid 1000 (repo owner), so it can read `.env` for
Compose substitution; the HTTP API never returns it.

`GET /audit/compose` is a read-only, one-call audit. For each project it runs
`docker compose config --services` for the declared services and
`docker compose ps --all --format json` for the actual containers, then reports
`missing`, `extra`, `not-running`, `unhealthy` and `project-not-running`.
It returns service names and container state only — never environment values.
KORA reaches it through `kora.audit op=compose`; it is not approval-gated
because it changes nothing.

### The Novelas job

`POST /jobs/novelas` is a single named operation, not a general exec. The
caller chooses an enum and a batch name; everything else is fixed in `app.py`:

```json
{"mode": "1|2|3", "batch": "wife-20261104", "preset": "wife",
 "library": "Novelas", "filter_user": "Crazytchic",
 "dry_run": false, "confirm": true}
```

- `mode`: `1` import into Kavita, `2` PDFs only, `3` both.
- `batch` or `preset` is required. `batch` must match
  `^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$` and must exist in the Nextcloud inbox.
- `library` / `filter_user` must match `^[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}$` and
  are validated against the Kavita database by the pipeline itself.
- `confirm: true` is required unless `dry_run: true`.

The job runs in the pinned Calibre image with these fixed mounts: the fanfic
library (rw), the Kavita config directory (ro, needed for `-wal`/`-shm`),
the Nextcloud data directory (rw), the script directory (ro), and the Docker
socket (the pipeline runs its own calibre/nextcloud steps). Argv is built as
a list — there is no shell — and the request never reaches a shell string.

Results are mirrored to a per-job JSON file inside the container and copied out
on `GET /jobs/novelas/<job-id>`, so callers read structured counts rather than
prose. Exited job containers are pruned by count (25 newest kept); the only
`docker rm` in the helper targets container names matching
`novelas-job-[a-f0-9]{12}`.

### Act layer (Phase 4)

Beyond restart, the helper can start and stop one container, and cancel a running
Novelas job. Same rules as restart: fixed argv, `confirm: true`, no wildcards, and
the control plane (`hermes`, `docker-admin`) is refused.

- `start` / `stop` verify the resulting state before answering. A stop reports the
  exit code Docker returned (`137` means SIGKILL after the timeout elapsed).
- `cancel` only acts on a job container that is running, and says so plainly when
  it is not. A cancelled run leaves its batch in the Nextcloud inbox, so nothing
  is silently lost; a partially imported book may need review.
- Removing containers is still not exposed. Job containers are pruned by count,
  and only names matching `novelas-job-[a-f0-9]{12}`.

Every one of these, plus `restart` and `compose up`, is escalated by KORA to the
human approval gate (ADR-0019) before it is called.

### Completion notifier (optional)

Set `NOVELAS_NOTIFY_WEBHOOK` in `.env` to a Discord webhook URL and every job
posts one summary message on completion (mode, library, batch, imported /
duplicates / pdfs / failed, any `Other` routing, and a dry-run marker).

The helper itself never makes the HTTP call: it sits on the internal-only
`kora-admin` network with no egress and no DNS, so it only forwards the URL to
the job container, which has normal networking. The pipeline posts after writing
`result.json`, in a `finally` block, so failures and aborted runs report too.
A failed post is logged and never fails the run. Unset means no notifier —
callers such as KORA poll `GET /jobs/novelas/<job-id>` instead.

### Diagnostics

Read-only troubleshooting, added so KORA can answer "why is this broken?" before
proposing a restart or a deploy. Same rules as everything else: fixed argv, no
shell, bounded output.

- `overview` — totals, plus names of unhealthy, restarting, and non-zero-exited
  containers, `docker system df`, and free space/inodes per data mount.
- `host` — load average, memory, uptime, filesystems (from `/proc` and
  `statvfs`; no host mounts beyond `/hive`, `/ssd`, `/mnt`, `/repo`, all `:ro`).
- `containers/<name>` — the "why did it die" view: exit code with a plain-language
  hint, OOM flag, restart count, last healthcheck output, ports, mounts, and a
  `findings` list.
- `containers/<name>/logs?pattern=ERROR&tail=200` — **literal substring** filter
  applied in Python. Over-long patterns are rejected; output is capped at 200
  lines. Never a regex, never a Docker format template.
- `ports?port=8080` — exact port-token matching (8080 does not match 80800).
- `compose/<project>` — `docker compose ps` for one canonical project, using the
  same project-name guard as `/compose/up`.

## Security posture

| Item | Value |
| --- | --- |
| Docker socket | Mounted here only (on the KORA admin path). Unrelated host services (portainer/traefik/beszel-agent/authentik-worker) already mount it for their own purposes; Phase 3 changes none of them. |
| Docker TCP | Never enabled (`/etc/docker/daemon.json` has no TCP; no 2375/2376 listener). |
| Published ports | None (`8765` is exposed only on the internal `kora-admin` network). |
| Hermes socket | Absent (`/var/run/docker.sock` does not exist in Hermes). |
| Container user | `1000:1000` (host repo owner, so read-only `/repo` `0600` `.env` files are readable for Compose substitution) + supplementary group `999` (host `docker` group) for socket access. Not root. |
| Hardening | `read_only` rootfs, `cap_drop: [ALL]`, `no-new-privileges`, tmpfs `/tmp`. |
| Repo mount | `/home/fatherfrank/projects/homelab` → `/repo:ro` (Compose validation/deploy needs `.env` substitution; the API never returns file contents). |
| Secret handling | The bearer token is generated once and stored in the gitignored `.env` here and in the Hermes volume file `/opt/data/docker-admin.token`. It is never logged, printed, or returned by any endpoint. Container env **values** are never returned (keys only). |

## Operate

```sh
cd services/docker-admin
printf 'DOCKER_ADMIN_TOKEN=%s\nTZ=Asia/Tokyo\n' "$(openssl rand -hex 32)" > .env
docker compose up -d --build
docker compose logs -f
```

Generate the shared token once, put the same value in
`services/docker-admin/.env` and write it to the Hermes volume file:

```sh
docker exec hermes sh -c 'umask 077; cat > /opt/data/docker-admin.token' <<<"$TOKEN"
```

Hermes joins the internal `kora-admin` network (see
`services/hermes/compose.yaml`). Bring `docker-admin` up before (re)creating
Hermes so the network exists.

### Deploy path constraint (bind mounts)

`/compose/up` runs `docker compose --project-directory /repo/services/<project>`,
where `/repo` is the canonical repo mounted **inside this helper**. The Docker
**daemon** resolves compose bind-mount sources on the **host**, not inside the
helper. Therefore compose files deployed through `docker-admin` **must use
absolute host bind paths** (e.g. `/mnt/monarch/appdata/...`,
`/home/fatherfrank/projects/homelab/...`). A relative source such as `./config`
is resolved to `/repo/services/<project>/config`, which does not exist on the
host — Docker silently creates a stray host `/repo/...` **directory**, and the
mount is empty/wrong. Verify with `docker inspect <container>` and remove any
stray host `/repo` tree. See `services/searxng/compose.yaml` for the pattern.

## Validation

Unit tests (no Docker, no writes):

```sh
python3 -m pytest services/docker-admin/tests -q
```

Live read check (runs inside Hermes, exercising the plugin path):

```sh
docker exec hermes /opt/hermes/.venv/bin/python3 -c \
  'import sys,json; sys.path.insert(0,"/opt/data/plugins"); import kora;
   print(json.loads(kora.handler_docker_list({}))["count"])'
```

The full Phase 3 validation transcript (read, write, and failure semantics) is
in `Documentation/Phase3/KORA_Controlled_Administration.md`.

## Deferred

Container/volume/network/image deletion, `docker system prune`, arbitrary exec
or shell, and Docker TCP/public exposure are intentionally **not** implemented.
Discord integration is deferred to Phase 4.
