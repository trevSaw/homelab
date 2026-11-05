---
title: ADR-0020 Capability Sourcing — Platform First, Custom Code Exception
document_type: ADR
service: kora
owner: Homelab
status: Accepted
version: 1.0.0
last_reviewed: 2026-11-05
related_documents:
  - Architecture/decisions/ADR-0012-KORA-Controlled-Docker-Administration.md
  - Architecture/decisions/ADR-0019-KORA-Approval-Gated-Administration.md
  - Architecture/standards/AI-Development-Standard.md
  - Documentation/runbooks/KORA_Operations.md
  - services/hermes/README.md
---

# ADR-0020 — Capability Sourcing: Platform First, Custom Code Exception

## Status

**Accepted** (2026-11-05). Applies to every future capability added to KORA,
Hermes, or `docker-admin`.

## Context

This workstream added a meaningful amount of our own code: `docker-admin`
(`app.py`, 1.3.0) and the KORA plugin (`__init__.py`, 0.5.16) — HTTP endpoints,
tool schemas, hooks, guards, directives. Each addition is surface area we now
own: it must be tested, documented, kept in sync with Hermes releases, and
reviewed for security. Twice in this very workstream a "custom" fix was needed
only because a *policy* was missing, not a capability (bare `df`, subagent
writes). Both were solved with a few lines in `pre_tool_call`, which is the
cheap end of the spectrum — but the pattern still argues for looking at existing
tooling first.

Meanwhile Hermes already ships a large capability surface: toolsets (`terminal`,
`file`, `code_execution`, `browser`, `web`, `skills`, `memory`, `cronjob`,
`delegation`, `clarify`, `todo`, `session_search`), a skills system, MCP servers,
cron, hooks, and per-platform toolsets. Most "we need this in KORA" requests can
be met by enabling, configuring or constraining something that already exists.

The operator's requirement, stated plainly: **do not create custom scripts or
services when an existing Hermes tool, approved skill, or approved MCP can do the
job; when custom code is genuinely unavoidable, it must be discussed, approved,
and documented so the operator understands what it does and why it exists.**

## Decision

Capability sourcing follows a strict order. A later step may only be used when
every earlier step has been shown, in writing, to be insufficient.

1. **Use an existing Hermes capability** — a built-in tool or toolset, a hook, a
   config option, per-platform toolset selection, cron, approval rules.
2. **Use an approved skill** — an installed skill, or a skill authored in the
   documented skill format (prompt + references, no service code).
3. **Use an approved MCP server** — existing ones first (`jdocmunch`,
   `graphify`, `context7`, `taskbridge`); adding a new MCP is itself a decision.
4. **Use an existing service API** — e.g. Kavita, Nextcloud `occ`, qBittorrent,
   Compose CLI — through a fixed, named operation rather than new code where
   possible.
5. **Configuration change** — enable/disable a toolset, adjust a policy, add an
   approval rule. No new code.
6. **Custom code — exception only.** Permitted only when steps 1–5 cannot meet a
   real, demonstrated need **and** the operator has approved it in advance.

### Requirements for any custom-code exception

All six are mandatory before the code is merged:

1. **Proposal first.** State in one message: the need, why steps 1–5 fail, the
   smallest possible shape, what it can change, and what could go wrong.
2. **Explicit approval** from the operator, in the conversation, before writing.
3. **Durability.** An ADR (next free number) or an entry in the service README
   under "Exceptions", naming the reason and the alternatives rejected.
4. **Least surface.** No generic exec, no arbitrary shell, no wildcard targets,
   no new secret store, no new network path unless the ADR argues for it.
5. **Tests** covering the safety-critical logic (argument validation, guards,
   refusal paths) and a documented rollback.
6. **Documentation** a non-author can follow: what it does, when it runs, what it
   touches, how to verify it, how to remove it.

### Standing preferences

- Deleting code or a tool is preferred to adding one; a smaller surface wins.
- A guard in `pre_tool_call` beats a new service; a directive beats a guard only
  when the model reliably follows it (it often does not — see the `df` case).
- Prefer making an existing capability *safe* (approval, allowlist, validation)
  over building a parallel capability.
- Never build a custom substitute for a feature Hermes already ships; enable it
  and constrain it instead.

## Alternatives Considered

| Option | Pros | Cons | Verdict |
| --- | --- | --- | --- |
| Build custom freely when useful | Fastest to a given feature | Unbounded surface, duplicated upstream features, maintenance and review debt, harder to explain | Rejected: this is what the rule exists to prevent |
| Absolute ban on custom code | Smallest surface | `docker-admin` itself is custom and necessary — Hermes must never hold the Docker socket (ADR-0012) | Rejected: unrealistic |
| Platform-first with a documented exception gate | Keeps surface small, every exception is explainable and reversible | Requires an approval round-trip per exception; some gaps stay open longer | **Accepted** |

## Consequences

**Positive**
- New capability usually means a config line or an enabled toolset, not a new
  service to maintain.
- Every piece of our own code has a written reason the operator can read.
- The repo stays smaller and the review burden stays bounded.
- Upstream improvements reach us by upgrading Hermes rather than merging forks.

**Negative / risks**
- Some desirable features are deliberately deferred rather than built.
- The approval step adds friction to genuinely needed work.
- Exceptions can still accumulate; the ADR registry must be reviewed, not just
  written.

## Implementation Notes

- Proposal template (paste into the conversation):

  ```
  NEED: <what the operator wants to do>
  WHY EXISTING OPTIONS FAIL: <toolset / skill / MCP / API / config, one line each>
  SMALLEST SHAPE: <endpoints, files, lines>
  BLAST RADIUS: <what it can read, change, reach>
  RISKS + MITIGATION: <...>
  ROLLBACK: <...>
  ```

- Where exceptions are recorded: `Architecture/decisions/` for boundary changes;
  `services/<name>/README.md` → "Exceptions" for small, local ones.
- Current approved exceptions in this workstream: `docker-admin` (ADR-0012,
  extended by ADR-0019) and the KORA plugin (ADR-0004/0011, extended by
  ADR-0019 and this ADR). Both are justified by the same fact: Hermes must not
  hold the Docker socket, and Hermes needs policies the model cannot override.
- Review this ADR whenever a new endpoint, tool, or service is proposed.
