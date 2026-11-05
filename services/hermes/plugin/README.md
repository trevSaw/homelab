# KORA plugin (canonical source)

This directory is the **tracked canonical source** for the KORA Hermes plugin.
At runtime Hermes loads the plugin from the Hermes volume:

```
services/hermes/plugin/kora/   →   container: /opt/data/plugins/kora/
```

Editing the tracked copy alone does **not** change the running agent; deploy by
copying into the volume and restarting Hermes.

## Deploy

```sh
cd services/hermes
TS=$(date +%Y%m%d%H%M%S)
docker exec hermes sh -c "cd /opt/data/plugins/kora && \
  for f in __init__.py kora_classify.py kora_explain.py plugin.yaml; do \
    [ -f \"\$f\" ] && cp \"\$f\" \"\$f.bak-$TS\"; \
  done"
for f in __init__.py kora_classify.py kora_explain.py plugin.yaml; do
  docker cp "plugin/kora/$f" "hermes:/opt/data/plugins/kora/$f"
done
docker exec hermes sh -c 'chown hermes:hermes \
  /opt/data/plugins/kora/__init__.py \
  /opt/data/plugins/kora/kora_classify.py \
  /opt/data/plugins/kora/kora_explain.py \
  /opt/data/plugins/kora/plugin.yaml; rm -rf /opt/data/plugins/kora/__pycache__'
# Bind-mounted plugin files do not change the Compose config hash, so a plain
# `up -d` is a no-op. Force-recreate only the hermes service to reload the plugin.
docker compose -f compose.yaml up -d --force-recreate --no-deps hermes
docker logs hermes 2>&1 | grep -i 'KORA agent registered'
```

All Python modules in `plugin/kora/` must be deployed together; copying only
`__init__.py` leaves an older `kora_classify.py` in place.

Before deploying, run the plugin regression tests:

```sh
python3 -m pytest services/hermes/plugin/kora/tests -q
```

## Hard guards (enforced in `pre_tool_call`, not by prompt text alone)

Some behaviours are too important to leave to a small model's compliance, so the
hook blocks them outright and explains the alternative:

| Guard | Why |
| --- | --- |
| State-changing KORA tools inside a subagent (`task_id` `sa-…` / `subagent-…`) | A child has no approval prompt, so the write can only fail closed. Blocked, with "re-issue this yourself as the head agent". |
| `terminal` running a bare `df` (no path operand) | Inside Hermes this reports the container overlay, not the host pools — it produced "91 % used" for a pool that was 55 % used. Blocked, pointing at `kora.diagnostics op=host`. |
| `terminal` searching an unmounted root (`find /`, `find /opt/data`, `ls -R`/`grep -R` on the repo root) | Only four directories are mounted, so those searches can never find source and burn the turn. Blocked, pointing at the canonical path. |
| `kora.compose` write/restore/rename inside a subagent | A child has no approval prompt, so the write can only fail closed. |
| `kora.compose` on any file outside `compose.yaml`/`compose.yml`/`docker-compose.yml`/`.env.example` | The Compose projection is filename-selected; `.env`, source and scripts are not reachable. |

`df <path>`, `free`, `du` and normal shell use are still allowed.

## Compose read/authoring (ADR-0021/0022)

One tool, `kora.compose`, covers both sides:

| Op | Type | What it does |
| --- | --- | --- |
| `list` | read | List project dirs with a Compose file (names only) |
| `read` | read | Raw Compose or `.env.example` text, 200 KB cap |
| `write` | **write** | Validate -> backup -> atomic replace; returns diff + backup |
| `restore` | **write** | Restore a named `.kora-backups/` backup, revalidate |
| `rename` | **write** | Rename one project directory |

Writes require `confirm=true` and the human approval gate
(`compose_<op>:<project>`); they are blocked in subagents. The docker-admin side
enforces the filename allowlist, rejects symlinks and hard-linked
`.env.example` files, refuses control-plane projects, and never returns `.env`.
Backups live in `services/<project>/.kora-backups/` (gitignored).

`kora.audit op=compose` is the read-only drift audit: one call compares every
project's declared services with its actual containers and returns
missing/extra/not-running/unhealthy findings. `kora.compose op=audit` is an
alias for models that already know the Compose tool. An audit request is
guarded: delegation, file searches/reads, terminal and non-audit Compose calls
are blocked, so the model has one path.

Total: 30 tools, 5 hooks.

## Phase history

* Phase 1 — live-state reasoning semantics (`LIVE_STATE_DIRECTIVE`).
* Phase 2 — read-only live qBittorrent tools (`kora.qbit_*`, `QBIT_DIRECTIVE`).
* Phase 3 — controlled Docker administration (`kora.docker_*`,
  `DOCKER_ADMIN_DIRECTIVE`, `services/docker-admin/`).
* Phase 2 (KORA admin) — read-only diagnostics (`kora.diagnostics`,
  `DIAGNOSTICS_DIRECTIVE`) and the Novelas job tools (`kora.novelas_*`).
* Phase 2.5 — human approval gate: `pre_tool_call` escalates
  `kora.docker_restart`, `kora.docker_compose_up` and real
  `kora.novelas_job_start` runs to Hermes' approval prompt (once / session /
  always / deny, fail-closed, 10-minute window). See
  `Architecture/decisions/ADR-0019-KORA-Approval-Gated-Administration.md`.
* Phase 4 (act layer) — `kora.docker_start`, `kora.docker_stop` and
  `kora.novelas_job_cancel`, all behind the same approval gate.
* Phase 5 (hard guards) — bare `df`, searches of unmounted roots and writes from
  subagents are refused in `pre_tool_call`; the four mounted dirs and the repo
  root are stated in the runtime context. Operations runbook:
  `Documentation/runbooks/KORA_Operations.md`.
* Phase 6 (Compose projection) — ADR-0021 sanitized read (`kora.compose`
  `list`/`read`) and ADR-0022 approval-gated authoring (`write`/`restore`/
  `rename`); filename allowlist in `docker-admin`, no broad `services/` mount in
  Hermes.
* Phase 6.1 (file-tool guard) — `read_file`/`search_files` on lower-case
  `services/`, `scripts/` or `.git`, and `search_files` on the repo root or
  other unmounted roots, are refused with a pointer to `kora.compose`. This
  removes the wasted search attempts seen in the first Discord test.
* Phase 6.2 (routing) — a final short `TOOL ROUTING` directive and an imperative
  STOP/next-action block message, so a blocked search routes straight to
  `kora.compose op=list` instead of stalling.
* Phase 6.3 (evidence guard) — a verbatim `kora.compose` read/list no longer
  triggers the four-section plan warning; the warning remains for actual
  plan/proposal requests.
* Phase 6.4 (audit) — `kora.audit op=compose` is one read-only drift call
  (ADR-0021 amendment). The 49-project loop/script path is forbidden by
  directive.
* Phase 6.5 (audit reporting) — quote `summary.headline` exactly; remediation
  uses KORA tools only, never shell `docker`/`docker compose` commands.
* Phase 6.6 (audit report) — the server returns `report_text` (headline + only
  drift rows); the model returns it verbatim, so it cannot truncate or regroup.
* Phase 6.7 (audit routing) — `kora.compose op=audit` alias plus a deterministic
  audit-request guard: delegate/search/read/terminal/non-audit Compose calls are
  blocked, leaving `kora.audit` (or the alias) as the only path.

See `Documentation/Phase3/KORA_Controlled_Administration.md`.
