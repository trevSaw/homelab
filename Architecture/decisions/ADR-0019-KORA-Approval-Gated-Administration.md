---
title: ADR-0019 KORA Approval-Gated Administration
document_type: ADR
service: kora
owner: Homelab
status: Accepted
version: 1.0.0
last_reviewed: 2026-11-04
related_documents:
  - Architecture/decisions/ADR-0012-KORA-Controlled-Docker-Administration.md
  - Architecture/decisions/ADR-0004-KORA-Orchestration-Hermes.md
  - Architecture/standards/SecurityStandard.md
  - services/docker-admin/README.md
  - services/hermes/plugin/kora/plugin.yaml
---

# ADR-0019 — KORA Approval-Gated Administration

## Status

**Accepted** (Phase 2, 2026-11-04).

## Context

ADR-0012 gave KORA a narrow administration path: `docker-admin`, the only
container on the KORA path with `/var/run/docker.sock`, exposing a whitelisted
HTTP API. Phase 1 added one named job operation (`/jobs/novelas`) and Phase 2
added read-only diagnostics (`/diagnostics/*`).

That left a gap. State-changing tools (`docker_restart`, `docker_compose_up`,
`novelas_job_start`) required only `confirm: true` **in the tool arguments** —
a value the model writes. "Confirmation" was therefore self-issued: a
misunderstanding, an over-eager plan, or a prompt-injected instruction could
restart or redeploy a service with no human in the loop, while the transcript
still looked deliberate.

A second problem was subtler: KORA's `pre_tool_call` hook could already *block*
things, but blocking is not the same as asking. The operator wanted a decision
point with a time limit and a durable record, not a silent refusal.

## Decision

State-changing KORA tools are escalated to **Hermes' human approval gate** from
the plugin's `pre_tool_call` hook, and the gate is fail-closed.

1. **Who decides.** The hook returns
   `{"action": "approve", "message": "<target>", "rule_key": "<tool>:<target>"}`.
   Hermes resolves it through `tools.approval.request_tool_approval`, the same
   gate used for dangerous shell commands: the prompt goes to the channel the
   user is talking in (Discord), with **once / session / always / deny**.
   The model cannot answer it. There is no code path where KORA approves KORA.
2. **What is gated.**
   - `kora.docker_restart` — restart one container.
   - `kora.docker_compose_up` — recreate/deploy one canonical project (or service).
   - `kora.novelas_job_start` — real runs only; `dry_run: true` stays ungated
     because it changes nothing.
   Read-only calls (`kora.diagnostics`, `kora.docker_compose_validate`, all
   inspect/log/image/network/volume reads, Novelas dry runs) never prompt.
3. **Two independent requirements.** `confirm: true` must still be present in
   the arguments *and* a human must approve. The first is intent; the second is
   authority. A missing `confirm` blocks before the prompt is shown, so the user
   is never asked to approve a malformed request.
4. **Time limit.** `approvals.timeout: 600` (10 minutes) in the Hermes config.
   Silently approving or proceeding after a timeout is not possible: no answer
   is a denial.
5. **Grain of "always".** `rule_key` is `<tool>:<concrete target>`, e.g.
   `docker_restart:kavita` or `novelas_job_start:wife-20261104`. An allowlist
   entry covers that container, project or batch — not "all restarts forever".
6. **Destructive verbs stay absent.** `pre_tool_call` still blocks
   delete/remove/prune/wipe/kill/exec/rm/rmi/rmdir tokens outright. They are not
   gated, they are unexposed; there is nothing to approve because the operation
   does not exist in `docker-admin`.
7. **Denials are respected.** The directive tells KORA not to retry a denied
   action, not to rephrase it to slip past a block, and not to report an action
   as done when the gate blocked or timed out. The hook records
   `approval-requested`, `blocked` or `allowed` in the explainability record.

## Alternatives Considered

| Option | Pros | Cons | Verdict |
| --- | --- | --- | --- |
| Keep `confirm: true` only | No friction | Self-issued consent; no human, no record, no expiry | Rejected: the gap this ADR closes |
| Custom approval tokens in `docker-admin` | Enforced below the agent | Whoever mints tokens is the real gate; if KORA can mint, it is theatre, and if the operator must run a host CLI, every restart needs a shell | Rejected: worse UX, weaker boundary |
| Discord reactions handled by a bespoke listener | Native feel | New service, new secret, new failure mode, duplicates Hermes' gateway | Rejected: reinvents an existing gate |
| Block writes entirely | Simplest | KORA becomes read-only; the original objective was controlled administration | Rejected |
| **Hermes human gate via `pre_tool_call`** | Uses a supported extension point; real human; fail-closed; audited; 10-min expiry; scoped allowlists | Depends on the gateway being reachable; a blocked action costs a turn | **Accepted** |

## Consequences

**Positive**
- No state change happens on KORA's judgement alone; the user sees the exact
  target ("restart container 'kavita'") before anything moves.
- Approval is auditable: hook records plus Hermes' approval history.
- Fail-closed: no human, no gateway, gate error, or timeout all block.
- Read-only work (the majority of questions) is unhindered.
- No new secret, service or network path. `docker-admin` keeps its closed
  posture: internal network, no egress, no generic exec.

**Negative / risks**
- A restart or deploy now needs a human reply; unattended automation of those
  actions is impossible by design (`approvals.cron_mode: deny`).
- The prompt is delivered by the gateway: if Discord is down, writes are
  blocked. Accepted: the alternative is silent consent.
- A caller holding `DOCKER_ADMIN_TOKEN` can still call `docker-admin` directly,
  bypassing the gate. This is deliberate — the token is the operator's, not the
  agent's. The gate governs the agent path, not the operator's own tooling.
- `[a]lways` can over-approve within one target; the scoped `rule_key` limits
  the blast radius to that container/project/batch.

## Implementation Notes

- Hook: `services/hermes/plugin/kora/__init__.py` → `pre_tool_call`,
  `APPROVAL_REQUIRED_TOOLS`, `_approval_target`, `_approval_rule_key`.
- Gate resolution and fail-closed behaviour: Hermes
  `hermes_cli/plugins.py::_resolve_block_from_details` and
  `tools/approval.py::request_tool_approval` (upstream, unmodified).
- Config: `approvals.timeout: 600` in the Hermes volume `config.yaml`.
  Backup written before the change (`config.yaml.bak-approvals-<timestamp>`).
- Deploy: copy `__init__.py` + `plugin.yaml` into `/opt/data/plugins/kora/`,
  `hermes plugins doctor kora`, restart Hermes, verify the tool count.
- Subagents cannot approve: Hermes children run with task ids `sa-…` /
  `subagent-…` and have no approval prompt, so `pre_tool_call` blocks every
  state-changing tool there and tells the child to re-issue it from the head
  agent. Without this, a delegated write fails closed with a confusing
  "asking the user for approval" message that reaches no human.
- Verify end to end by asking KORA to restart a service and choosing **Deny**:
  the container's start time must not change and Hermes must log the block.
- Rollback: restore the `*.bak-approvals-*` plugin copy and `config.yaml`
  backup, then restart Hermes.
