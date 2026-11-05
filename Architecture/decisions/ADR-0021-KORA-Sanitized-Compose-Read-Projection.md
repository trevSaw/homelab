---
title: ADR-0021 KORA Sanitized Compose Read Projection
document_type: ADR
service: kora
owner: Homelab
status: Accepted
version: 1.0.0
last_reviewed: 2026-11-05
related_documents:
  - Architecture/decisions/ADR-0012-KORA-Controlled-Docker-Administration.md
  - Architecture/decisions/ADR-0016-KORA-Canonical-Repo-RW-Access.md
  - Architecture/decisions/ADR-0019-KORA-Approval-Gated-Administration.md
  - Architecture/decisions/ADR-0020-Capability-Sourcing-Platform-First.md
  - Architecture/decisions/ADR-0022-KORA-Compose-Authoring-Boundary.md
  - services/docker-admin/README.md
  - Documentation/runbooks/KORA_Operations.md
---

# ADR-0021 — KORA Sanitized Compose Read Projection

## Status

**Accepted** (2026-11-05). Extends ADR-0012 (fixed docker-admin API) and
ADR-0020 (platform-first sourcing); does not change ADR-0016's write scope.

## Context

KORA needs to list canonical service projects and read their Compose files and
`.env.example` templates to audit drift, explain a service, and prepare a
change. It cannot currently do so: lower-case `services/` is not mounted in
Hermes, and `docker-admin` only validates/deploys a project whose name is
already known.

A read-only directory mount was evaluated and rejected. A mount cannot provide
confidentiality: it exposes every file the OS permits the agent user to read.
On 2026-11-05 `services/uchiyomi/.env` was mode 664, `scripts/kavita-import/
config.json` (Kavita API key) was mode 664, and `services/` also contains source
code. A ro mount of `homelab` would additionally expose `.git`, private session
transcripts and `Personal/`. File modes can regress silently.

The existing MCP servers do not help: `@modelcontextprotocol/server-filesystem`
filters by directory, not filename; `jdocmunch`/`graphify` are knowledge
indexes, not live file readers; `taskbridge` is deprecated and its worker runs
as uid 1000 with repo-wide read.

## Decision

Add a **sanitized read projection** to `docker-admin`, the already-approved
fixed-argv HTTP boundary. No new service, mount or MCP server.

1. `GET /repo/services` lists project directories under `services/` that
   contain a Compose file. It returns `name`, `compose_file` basename and
   `has_env_example` only — never file contents or other directory entries.
2. `GET /repo/service/<project>/<file>` returns one file only when `file` is
   exactly one of `compose.yaml`, `compose.yml`, `docker-compose.yml` or
   `.env.example`. The response is raw UTF-8 text, capped at 200 KB.
3. Path containment uses `PROJECT_RE` plus a realpath check under
   `SERVICES_DIR`. Symlinks are rejected. `.env.example` is rejected if it is a
   hard link (defence against a hard link to `.env`). `.env`, source files,
   scripts, `.git`, `Personal/` and unrelated configuration are not in the
   allowlist and cannot be requested.
4. KORA reaches the endpoints through one plugin tool, `kora.compose`, read
   operations `op=list` and `op=read`. These operations are ungated; they
   change nothing.

The read path is **content-selected**, not directory-mounted. The only way to
obtain `.env` would be a code change to the allowlist, which is reviewable and
tested.

## Amendment (2026-11-05) — one-call drift audit

The first real audit request showed that a 20B model cannot reliably iterate 49
projects with `kora.compose` + `kora.diagnostics`; it attempted a scratch script
that called a nonexistent `kora` CLI and `docker ps`. Add one read-only endpoint,
`GET /audit/compose`, inside the same boundary:

- For each project it runs `docker compose config --services` (declared service
  names) and `docker compose ps --all --format json` (actual containers).
- It reports `missing`, `extra`, `not-running`, `unhealthy`,
  `project-not-running` and `compose-config-failed`.
- It returns service names and container state only; no environment values,
  no resolved config, no writes.
- KORA reaches it through `kora.audit op=compose`, one call, ungated. The
  alias `kora.compose op=audit` exists for models that already know the Compose
  tool.
- On an audit request, `pre_tool_call` blocks delegation, file searches/reads,
  terminal and non-audit Compose calls, so the model has one deterministic path.

This does not add a new boundary or privilege; it replaces an unreliable
model-side loop with a read-only operation on the approved helper.

## Alternatives Considered

| Option | Pros | Cons | Verdict |
| --- | --- | --- | --- |
| Read-only mount of `services/` or `homelab` | Zero code | Exposes every readable file; confirmed world-readable `.env` and `config.json`; `.git`/transcripts/Personal exposed; modes can regress | **Rejected** |
| Per-file bind mounts (49 Compose + 41 `.env.example`) | Zero code; filename-selected | 90 static mounts; new/renamed project requires an operator edit and Hermes recreate; newly written file is unreadable until then | Rejected for maintenance cost |
| Filesystem MCP over a curated directory | Familiar tools | Directory-level only; adds a dependency; curated tree is stale or needs a generator | Rejected |
| `jdocmunch`/`graphify` | Already present | Not live file readers; stale index; cannot list projects | Rejected |
| `taskbridge` `read_only` | Already present | Runs as uid 1000; rules-only `.env` denial; repo-wide read; deprecated | Rejected |
| **docker-admin read endpoints** | Filename-level exclusion; dynamic; no mount; reuses existing boundary | ~60 lines of our code + tests | **Adopted** |

## Consequences

**Positive**
- KORA can audit Compose files and templates without any broad filesystem
  mount in Hermes.
- `.env`, source, scripts, `.git` and `Personal/` are excluded by construction,
  not by file permissions.
- New projects appear automatically; no projection regeneration step.
- The same validators are reused by the ADR-0022 write path.

**Negative / risks**
- Two new endpoints and a plugin tool are surface we own; covered by tests.
- `docker-admin` can still read `.env` internally for Compose substitution; the
  API must never return it. The allowlist and tests enforce that.
- `.env.example` is assumed to be a template. The 2026-11-05 check found 24
  secret-like keys, none matching the live `.env`; a future template containing
  a real secret would be exposed. Review templates before writing them.

## Security

- No new mount in Hermes; no Docker socket in Hermes.
- Bearer token required; internal `kora-admin` network only.
- Read endpoints are GET-only and return allowlisted text.
- Symlink and hard-link rejection; 200 KB cap; UTF-8 only.
- No `.env`, resolved Compose output, environment values or secret redaction
  bypass.

## Rollback

Remove the two routes and helper functions, rebuild `docker-admin` 1.3.0, and
remove `kora.compose` read operations from the plugin. No data is written by
this ADR, so no data restore is required.

## Implementation Notes

- Source: `services/docker-admin/app.py` (`_project_dir`, `_service_file_path`,
  `_list_projects`, `_read_service_file`, `GET /repo/services`,
  `GET /repo/service/<project>/<file>`).
- Plugin: `kora.compose` (`op=list`, `op=read`) in
  `services/hermes/plugin/kora/__init__.py`.
- Tests: `services/docker-admin/tests/test_docker_admin.py` (allowlist,
  traversal, symlink, list) and
  `services/hermes/plugin/kora/tests/test_kora_routing.py` (read ungated,
  allowlist rejection).
