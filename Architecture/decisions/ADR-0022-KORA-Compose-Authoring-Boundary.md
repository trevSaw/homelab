---
title: ADR-0022 KORA Compose Authoring Boundary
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
  - Architecture/decisions/ADR-0021-KORA-Sanitized-Compose-Read-Projection.md
  - services/docker-admin/README.md
  - Documentation/runbooks/KORA_Operations.md
---

# ADR-0022 — KORA Compose Authoring Boundary

## Status

**Accepted** (2026-11-05). Extends ADR-0012 (fixed docker-admin API), ADR-0019
(human approval gate) and ADR-0020 (platform-first sourcing). It does not
change ADR-0016's documentation write scope.

## Context

ADR-0021 gives KORA a sanitized read projection for Compose files and
`.env.example` templates. The operator also needs KORA to create and edit those
files, rename a project directory, validate the result, keep a way back, and
then use the existing approval-gated `docker compose up`.

Existing options fail:

- A read-write mount of `services/` or `homelab` exposes `.env`, source,
  scripts, `.git` and `Personal/`; the terminal can write anywhere in the mount.
  `HERMES_WRITE_SAFE_ROOT` is a write guard, not a confidentiality boundary.
- Per-file bind mounts are 90 static entries and cannot create a new project.
- The Filesystem MCP filters by directory, not filename; it has no Compose
  validation, backup or Hermes approval.
- Docker MCP servers require the Docker socket and expose generic/destructive
  operations; they do not edit canonical Compose files.
- The official `docker-management` skill is a prompt/CLI workflow requiring a
  Docker socket; it teaches `rm`, `prune`, `down -v` and `exec`.
- `taskbridge` is deprecated, repo-wide, runs as uid 1000 and its
  `approve_task` is callable by KORA, so it is not a trustworthy human gate.

## Decision

Extend `docker-admin` with a small, fixed-argv Compose authoring API. Only the
`services/` subtree is mounted read-write in the helper (the rest of `/repo`
stays read-only), and only allowlisted filenames are reachable.

1. `POST /repo/service/<project>/<file>` writes one allowlisted file:
   `compose.yaml`, `compose.yml`, `docker-compose.yml` or `.env.example`.
   - A new project directory may be created only from a valid project name.
   - Compose content is written to a temporary file and validated with
     `docker compose config -q` before the canonical file is touched.
   - The current file is copied to `<project>/.kora-backups/
     <file>.bak-<14-digit-ts>-<4-hex>`.
   - The replacement is atomic (`os.replace`), and the response includes a
     unified diff, the backup name and the byte count.
   - `.env` is not in the allowlist and cannot be written.
2. `POST /repo/service/<project>/<file>/restore` restores a named backup from
   `.kora-backups/`, re-validates Compose, and backs up the current file first.
3. `POST /repo/project/<project>/rename` renames one project directory. The
   destination must not exist, and control-plane projects are refused.
4. Every write requires `{"confirm": true}` **and** the Hermes human approval
   gate through the KORA plugin's `pre_tool_call` hook. Subagents are blocked.
5. No delete/remove/prune/exec/build/pull is exposed. Removing an empty project
   directory remains an operator/git action.
6. Backups live under `.kora-backups/`, which is gitignored. Git remains the
   long-term history; the backup is the immediate rollback.

KORA reaches the endpoints through the one `kora.compose` tool
(`op=write|restore|rename`). Read operations are ADR-0021.

## Alternatives Considered

| Option | Pros | Cons | Verdict |
| --- | --- | --- | --- |
| Read-write mount of `services/`/`homelab` + file tools | Zero new code | Exposes `.env`/source/`.git`/Personal; terminal bypasses file-tool guards; no validation/backup/approval | **Rejected** |
| Filesystem MCP with write access to `services/` | Standard tools | Directory-level, non-atomic writes, no Compose validation/backup/approval; exposes `.env` | Rejected |
| Docker MCP servers | Existing ecosystem | Docker socket, generic/destructive, no canonical file editing | Rejected |
| Official `docker-management` skill | Official, free | Prompt/CLI only, requires socket, dangerous verbs, no file editing | Rejected |
| Re-activate `taskbridge` `production_write` | Existing code | Deprecated; repo-wide; uid 1000; self-approvable; no filename allowlist | Rejected |
| **docker-admin write/restore/rename endpoints** | Filename allowlist, Compose validation, backup, reuses the approved boundary and human gate | ~130 lines + tests | **Adopted** |

## Consequences

**Positive**
- KORA can create/edit Compose files and templates under the canonical repo
  without a broad mount in Hermes.
- Bad Compose cannot replace a working file: validation happens first.
- Every change has an immediate backup and diff; restore is one approval away.
- `.env`, source, scripts, `.git` and `Personal/` remain inaccessible.
- Control-plane projects cannot be written or renamed through the helper.

**Negative / risks**
- `docker-admin` gains a file-write surface (inside `services/` only). It
  already holds the Docker socket; this does not add Docker capability.
- Compose validation uses the project's real `.env`; only `config -q` output is
  used, never the resolved configuration.
- Backups accumulate under `.kora-backups/` and are not automatically pruned.
  The operator can remove old backups; git is the durable history.
- Removing a project directory is deliberately not exposed; a rename is
  reversible, a delete is not.

## Security

- `.env` is not readable or writable through the API; the helper's uid-1000
  access is only used internally for Compose substitution.
- Symlinks and hard-linked `.env.example` files are rejected.
- Path traversal is blocked by `PROJECT_RE` and realpath containment.
- Content is capped at 200 KB; request bodies at 400 KB.
- Control-plane projects (`hermes`, `docker-admin`, `taskbridge`) are refused
  for write and rename.
- All writes are approval-gated, fail-closed, subagent-blocked and recorded in
  the KORA explainability record.

## Rollback

Restore the previous file with `kora.compose op=restore` and the returned
backup name, or `git checkout -- services/<project>/<file>` on the host. Then
`kora.docker_compose_up` (approval-gated) or `kora.docker_start` returns the
runtime. To remove the capability: drop the three write routes and helpers,
revert the nested `services/` mount, rebuild `docker-admin` 1.3.0, redeploy the
plugin without `kora.compose` write operations, and drop this ADR from the
index.

## Implementation Notes

- Source: `services/docker-admin/app.py` (`_validate_compose_text`,
  `_write_service_file`, `_restore_service_file`, `_rename_project`, POST
  routes).
- Compose mount: `services/docker-admin/compose.yaml` adds
  `/home/fatherfrank/projects/homelab/services:/repo/services:rw`; `/repo`
  remains read-only.
- Plugin: `kora.compose` (`op=write|restore|rename`) in
  `services/hermes/plugin/kora/__init__.py`; approval via `pre_tool_call`,
  `rule_key` `compose_<op>:<project>`.
- Tests: `services/docker-admin/tests/test_docker_admin.py` (validation,
  backup, restore, control-plane, rename, traversal) and
  `services/hermes/plugin/kora/tests/test_kora_routing.py` (confirm, approval,
  subagent block, allowlist).
