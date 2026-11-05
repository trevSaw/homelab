# KORA homelab operations (runbook)

How to ask KORA — the agent hosted by Hermes and reachable in Discord and Open
WebUI — to inspect and operate the homelab, and what it is not allowed to do.

Sourcing rule: before adding any capability, exhaust existing Hermes tools,
approved skills and approved MCPs. New custom code needs a proposal, the
operator's approval, and an ADR (see ADR-0020).

Related: `Architecture/decisions/ADR-0012-KORA-Controlled-Docker-Administration.md`,
`Architecture/decisions/ADR-0019-KORA-Approval-Gated-Administration.md`,
`services/docker-admin/README.md`, `services/hermes/plugin/README.md`.

## The shape of the boundary

KORA never receives the Docker socket. It calls `docker-admin`, a helper that
holds the socket and exposes a fixed, token-authenticated HTTP API on an
internal-only network. Every call is a fixed argv built in `app.py`; there is no
shell, no generic proxy, and no `docker <anything>`.

```
Discord / Open WebUI  ->  Hermes (KORA)  ->  docker-admin  ->  Docker
                              |                   |
                         approval gate      fixed argv, no shell
```

## What you can ask for

| Ask | What KORA uses | Changes state? |
| --- | --- | --- |
| "what's unhealthy / how full is the disk / what is using memory" | `kora.diagnostics` (`overview`, `host`) | no |
| "why did kavita die" | `kora.diagnostics` (`container`, `logs`) | no |
| "who publishes port 8096" | `kora.diagnostics` (`ports`) | no |
| "is the stack for kavita up" | `kora.diagnostics` (`compose`) | no |
| "what containers are running" | `kora.docker_list` / `kora.docker_inspect` | no |
| "list service projects / show the kavita compose file" | `kora.compose` (`list`, `read`) | no |
| "audit Compose projects against running containers" | `kora.audit` (`compose`) | no |
| "create/edit a compose file or `.env.example`" | `kora.compose` (`write`) | **yes** — approval |
| "rename the kavita project directory" | `kora.compose` (`rename`) | **yes** — approval |
| "roll back that compose edit" | `kora.compose` (`restore`) | **yes** — approval |
| "restart kavita" | `kora.docker_restart` | **yes** — approval |
| "stop / start lazylibrarian" | `kora.docker_stop` / `kora.docker_start` | **yes** — approval |
| "deploy the kavita compose project" | `kora.docker_compose_up` | **yes** — approval |
| "import this batch of EPUBs" | `kora.novelas_job_start` | **yes** — approval |
| "cancel that import" | `kora.novelas_job_cancel` | **yes** — approval |
| "how is the import going" | `kora.novelas_job_status` | no |

## Approvals

- State-changing calls raise a prompt in the channel: **once / session / always /
  deny**. The window is 10 minutes; no answer means no action.
- Approvals are scoped to one tool plus one target (`docker_restart:kavita`,
  `compose_write:kavita`). Approving a stop does not approve a restart,
  approving a write does not approve a rename, and approving one container or
  project does not approve another.
- The model cannot answer its own prompt, retry a denial, or rephrase the request
  to get past a block.
- Subagents cannot approve anything, so state-changing tools are refused inside
  a delegation. If you see "blocked in subagent", ask again — the head agent
  will call it directly.
- `hermes` and `docker-admin` are refused as targets (control plane). Removal,
  prune, exec and build are not exposed at all.

## Things KORA cannot do (and should say so)

- **Read repo source.** Only `Documentation/`, `Architecture/decisions/`,
  `Validation/` and `Services/` are mounted in Hermes. Compose files and
  `.env.example` under `services/<project>/` are available through
  `kora.compose` (filename allowlist). Source code, `scripts/`, `.git`,
  `Personal/` and `.env` are not visible, so questions about pipeline internals
  end with the canonical path, not the answer.
- **See host storage through the shell.** A bare `df` reports the container
  overlay. Disk questions must go through `kora.diagnostics op=host`, which
  covers `/hive`, `/ssd`, `/mnt` and `/repo`.
- **Reach the internet from docker-admin.** It is on an internal network; only
  job containers have egress (that is how Novelas notifications are posted).

## Verification after asking for something

```
# container state and health
docker ps --filter name=<container> --format '{{.Names}} {{.Status}}'

# KORA's view, from the host
docker exec hermes curl -s http://docker-admin:8765/diagnostics/overview \
  -H "Authorization: Bearer $(docker inspect docker-admin \
     --format '{{range .Config.Env}}{{println .}}{{end}}' | sed -n 's/^DOCKER_ADMIN_TOKEN=//p')" | jq .
```

Trust the `findings` array over prose, and never accept "restarted" without a
matching `started_at`.

## Troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| Prompt never appears | Request never reached the tool (KORA asked in prose first) | KORA 0.5.6+ calls the tool directly; if it recurs, check Hermes logs for `pre_tool_call` |
| "blocked by the approval gate" | You denied, or the 10-minute window expired | Ask again and approve |
| "blocked in subagent" | KORA delegated a write | Ask again; the head agent performs it |
| Answers about disk disagree with the host | Something ran `df` inside Hermes | KORA 0.5.12 blocks bare `df`; use `op=host` |
| "source is not readable from Hermes" | `scripts/` is not mounted | Read it through OpenCode, or mount it deliberately |
| `docker-admin` unreachable | Helper down | `docker compose -f services/docker-admin/compose.yaml up -d` |
| Gate unreachable / approval errors | Hermes gateway problem | `docker logs hermes --since 10m`; writes fail closed by design |

## Operating notes

- `docker-admin` health and version: `docker exec hermes curl -s http://docker-admin:8765/healthz`.
- KORA tool inventory: `docker exec hermes hermes plugins doctor kora` (30 tools currently).
- Model policy: delegation runs on `deepseek-v4.1-flash`; `deepseek-v4-pro` is
  forbidden (`services/hermes/README.md`, "Model policy").
- Discord currently gets the toolsets `connections, file, kora, taskbridge,
  terminal, delegation, web` — **not** `skills` or `code_execution`. Skills stored
  in `/opt/data/skills` (such as `novelas-import`) therefore need the `skills`
  toolset enabled for Discord before KORA can load them there.
