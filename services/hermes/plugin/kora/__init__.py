"""KORA — the specialized head agent hosted by Hermes (staging prototype).

KORA IS THE AGENT. Hermes is the generic runtime. KORA does NOT implement
infrastructure; it orchestrates EXTERNAL service containers over HTTP:

    KORA → Ollama   (inference + embeddings)   http://ollama:11434
    KORA → Chroma   (knowledge store)          http://chromadb:8000 (staging)
    KORA → Honcho   (memory)                   documented boundary (approval-gated)
    KORA → Graphify (relationships)            documented boundary
    KORA → MCP/tools                            via Hermes tool runtime

KORA's own responsibilities (implemented here in real code):
  - classification / strategy selection
  - governance / refusal decision
  - deciding which service is needed, then calling it
  - response composition (identity + refusal + digest)
  - structured explainability record (out-of-band)

Uses ONLY supported Hermes v0.17.0 extension points (PluginContext hooks +
tools). No Hermes source is modified. No KORA Python service code is imported
in-process — services are reached over HTTP as real containers.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
import uuid
from pathlib import Path
from urllib.parse import quote, urlencode

import httpx

log = logging.getLogger("kora.agent")

OLLAMA = os.environ.get("KORA_STAGING_OLLAMA", "http://ollama:11434")
CHROMA = os.environ.get("KORA_STAGING_CHROMA", "http://chromadb:8000")
EMBED_MODEL = os.environ.get("KORA_STAGING_EMBED_MODEL", "nomic-embed-text")
EXPLAIN_DIR = Path(os.environ.get("HERMES_HOME", "/opt/data")) / "kora-explain"
EXPLAIN_PATH = EXPLAIN_DIR / "records.jsonl"

# Phase 2 — narrow read-only live qBittorrent inspection. Credentials come from
# the Hermes environment (services/hermes/.env, gitignored); never log or print
# them. Base URL defaults to the host published WebUI port via the container's
# default gateway (no network change required).
QBIT_BASE = os.environ.get("KORA_QBIT_BASE_URL", "").strip()
QBIT_USER = os.environ.get("KORA_QBIT_USER", "")
QBIT_PASS = os.environ.get("KORA_QBIT_PASS", "")
QBIT_PORT = "8080"
QBIT_READ_FILTERS = {
    "all", "downloading", "seeding", "completed", "paused", "active",
    "inactive", "stalled", "stalled_uploading", "stalled_downloading", "errored",
}

# Phase 3 — controlled homelab administration via the narrow `docker-admin`
# helper. Hermes/KORA do NOT receive /var/run/docker.sock; every Docker
# operation goes through the whitelisted, token-authenticated docker-admin HTTP
# API on the internal `kora-admin` network. The token is read from the Hermes
# environment or the gitignored /opt/data/docker-admin.token file (never logged,
# never returned in tool output).
DOCKER_ADMIN_URL = os.environ.get("KORA_DOCKER_ADMIN_URL", "http://docker-admin:8765").rstrip("/")
DOCKER_ADMIN_TOKEN_FILE = Path(os.environ.get("HERMES_HOME", "/opt/data")) / "docker-admin.token"
DOCKER_ADMIN_READ_TOOLS = {
    "kora.docker_list", "kora.docker_inspect", "kora.docker_logs",
    "kora.docker_health", "kora.docker_image", "kora.docker_networks",
    "kora.docker_volumes", "kora.novelas_job_status", "kora.diagnostics",
    # Read-only despite being a POST: `docker compose config -q` resolves a file.
    "kora.docker_compose_validate",
}
DOCKER_ADMIN_WRITE_TOOLS = {
    "kora.docker_restart", "kora.docker_start", "kora.docker_stop",
    "kora.docker_compose_up", "kora.novelas_job_start", "kora.novelas_job_cancel",
}
# ADR-0021/0022 — one tool, mixed read/write operations. Writes are gated in
# pre_tool_call by op; reads are automatic. The docker-admin side enforces the
# filename allowlist and never returns .env or any other service file.
COMPOSE_TOOL = "kora.compose"
AUDIT_TOOL = "kora.audit"
COMPOSE_READ_OPS = {"list", "read", "audit"}
COMPOSE_WRITE_OPS = {"write", "restore", "rename"}
COMPOSE_FILE_ALLOWLIST = {"compose.yaml", "compose.yml", "docker-compose.yml", ".env.example"}
DOCKER_ADMIN_TOOLS = (DOCKER_ADMIN_READ_TOOLS | DOCKER_ADMIN_WRITE_TOOLS
                      | {COMPOSE_TOOL, AUDIT_TOOL})


def _docker_admin_token() -> str:
    tok = os.environ.get("KORA_DOCKER_ADMIN_TOKEN", "").strip()
    if tok:
        return tok
    try:
        return DOCKER_ADMIN_TOKEN_FILE.read_text(encoding="utf-8").strip()
    except Exception:  # noqa: BLE001
        return ""

# Phase 15 Council — KORA is the head agent; members are canonical content in
# Architecture/ai/Council/Members/, mounted read-only at $HERMES_HOME/council.
# KORA invokes members using Hermes' NATIVE delegate_task (subagent) tool.
COUNCIL_MEMBERS = ["NOVA", "IRIS", "TALIA", "SOLA", "LUMA", "ALUMA", "NOMA"]
COUNCIL_DIR = Path(os.environ.get("HERMES_HOME", "/opt/data")) / "council" / "Members"

COUNCIL_DIRECTIVE = (
    "COUNCIL: You are head of the KORA Council. Members: " + ", ".join(COUNCIL_MEMBERS) +
    ". To let ONE member speak: kora.council_member('<NAME>') to load its canonical identity, then delegate_task(goal='You are <NAME>, <role>. Answer as <NAME>: <request>', context=<member content>), then synthesize. Invoke only the member(s) the request warrants; a request to one member never summons the whole Council. You keep final response authority and KORA identity."
)

# Phase 17 — canonical personal-knowledge retrieval behavior. Establishes the
# source hierarchy for questions about Trev's identity, preferences, projects,
# goals, and architectural decisions. Does NOT duplicate the profile content.
PROFILE_RETRIEVAL_DIRECTIVE = (
    "KNOWLEDGE PRIORITY (user identity, preferences, projects, goals, architecture): retrieve the "
    "CANONICAL profile FIRST from the read-only corpus /opt/data/homelab-docs (source "
    "Documentation/Phase17/Personal_Knowledge_Archive.md) via file tools "
    "(read_file/search_files). If mcp_jdocmunch_* are exposed, search repo 'local/homelab-docs' "
    "then get the top section. Never claim jdocmunch/Context7/Graphify are available if they are "
    "not in your toolset. Hierarchy: (1) current canonical "
    "knowledge/decisions > (2) other authoritative project knowledge > (3) Honcho conversational "
    "memory (supplementary) > (4) model inference. Current beats historical; if a real conflict "
    "remains, say so; never treat derived memory as the authoritative profile."
)

# Phase 17.x — governance standards retrieval. KORA must consult the canonical
# homelab governance standards when preparing/modifying service deployments.
# Phase 6: the canonical homelab repo IS mounted read/write at
# /home/fatherfrank/projects/homelab; the old /opt/data/homelab-workspace clone
# is deprecated and /opt/data/homelab-repo remains an empty placeholder.
GOVERNANCE_RETRIEVAL_DIRECTIVE = (
    "GOVERNANCE FIRST: before preparing, modifying, or proposing any service deployment or infra "
    "change, retrieve the canonical standard from the read-only /opt/data/homelab-governance "
    "(search_files/read_file); if mcp_jdocmunch_* are exposed you may search repo "
    "'local/homelab-governance' and get the top section. Standards are the source of truth \u2014 "
    "follow them. The canonical repo is mounted read-only EXCEPT the writable documentation "
    "dirs Documentation/, Architecture/decisions/, Validation/ and Services/ (under "
    "/home/fatherfrank/projects/homelab); /opt/data/homelab-workspace is DEPRECATED (never "
    "authoritative). Do not modify live secrets/production without approval."
)


# Phase 22 — Hermes delegation for heavy coding/engineering work.
# KORA remains the orchestrator; heavy tasks are delegated via Hermes
# delegate_task to a child agent backed by OpenCode Go (DeepSeek Flash).
# Boundary enforcement lives in the bridge (permission profiles + approval
# gating), NOT in this prompt.
DELEGATION_DIRECTIVE = (
    "DELEGATION: use delegate_task ONLY when the work needs several steps of file or code work - "
    "reading and editing files, git, running and fixing commands, or a multi-file analysis. "
    "Do NOT delegate: a single kora.* tool call (docker, diagnostics, novelas), a live-state "
    "question (containers, disk, memory, load, qBittorrent), a Novelas job, a one-line answer, or "
    "anything you can finish yourself in one or two tool calls. Delegating those only adds a "
    "subagent round-trip and noise. Subagents cannot approve state-changing tools, so every write "
    "must be yours. Never reference or request provider credentials or model identifiers. "
    "Canonical-repo documentation changes may be committed locally; production deployment stays "
    "behind the approval boundary (never deploy without approval). Report exactly what the child "
    "returned; do not invent a result."
)

# Phase 1 — live-state reasoning semantics + evidence sources (remediation of
# the qBittorrent-style failure). Rules:
#   * Failure to inspect is NOT evidence of absence.
#   * Container/service questions consult live docker tools, then the snapshot.
#   * No docker.sock and no credentials. (Phase 6 additionally bind-mounts the
#     canonical repo read/write for documentation; see services/hermes.)
LIVE_STATE_DIRECTIVE = (
    "LIVE-STATE REASONING (MANDATORY): A. FAILURE TO INSPECT IS NOT EVIDENCE OF ABSENCE: docker "
    "CLI/ps failure, a missing socket/tool, search errors, inaccessible paths, HTTP 401/403, and "
    "timeouts are evidence about YOUR inspection, NOT the system \u2014 never convert 'could not "
    "inspect X' into 'X does not exist'. B. CLASSIFY EVIDENCE as exactly: (1) confirmed present, "
    "(2) confirmed absent, (3) unable to inspect, (4) stale/indirect, (5) conflicting; preserve "
    "the uncertainty for (3)-(5). C. CONTAINERS/SERVICES: use live kora.docker_* first; if "
    "unavailable fall back to the read-only snapshot /opt/data/docker-state; state only what "
    "the evidence establishes; if live state is required but unavailable, say so. D. REPO "
    "REALITY: only Documentation/, Architecture/decisions/, Validation/ and Services/ under "
    "/home/fatherfrank/projects/homelab are mounted (rw). Nothing else is: scripts/, compose "
    "files, source code and the vault are NOT visible from Hermes, and /opt/data/homelab-workspace "
    "is DEPRECATED. So never search for scripts/code (a find for novelas.py or a compose file will "
    "always fail): if asked about source files, say the source is not readable from Hermes and "
    "name its canonical path so the user can open it. Call tools directly; never print a tool "
    "call as JSON text instead of invoking it. E. APPLICATION STATE (e.g. torrents): use "
    "kora.qbit_* live; if unavailable "
    "report 'cannot determine' \u2014 never 'zero'/'absent', and never infer app state from container "
    "state."
)

# Phase 2 — live read-only qBittorrent inspection capability. Distinct from
# docker-state (container-level/historical) and from the generic terminal.
QBIT_DIRECTIVE = (
    "QBITTORRENT LIVE-STATE (Phase 2): for CURRENT torrent activity use the read-only tools "
    "kora.qbit_torrents "
    "(filter=all|downloading|seeding|completed|paused|active|inactive|stalled|stalled_uploading|stalled_downloading|errored), "
    "kora.qbit_transfer_info, kora.qbit_app_version, kora.qbit_categories, kora.qbit_tags. (1) "
    "Prefer the live API over the snapshot. (2) NEVER infer "
    "torrent state from container state, and NEVER infer absence from an API failure. (3) On "
    "status 'error' (auth-failed, credentials-not-configured, connection-failed, api-error) "
    "report that live torrent state could not be retrieved. (4) Do not query qBittorrent via "
    "terminal and do not read its credentials; use only these tools. (5) Strictly read-only \u2014 no "
    "pause/resume/delete/add/recheck/reannounce/limits/category/priority operations exist."
)

# Phase 3 — controlled homelab administration. KORA may inspect live Docker
# state and perform a deliberately narrow set of lifecycle operations through
# dedicated tools that call the docker-admin helper. This capability does NOT
# bypass KORA governance (KORA remains policy/orchestration; Hermes executes;
# Docker is the target). Destructive operations are not exposed at all.
DOCKER_ADMIN_DIRECTIVE = (
    "LIVE DOCKER ADMINISTRATION (Phase 3): use the narrow docker-admin tools. READ: "
    "kora.docker_list, kora.docker_inspect, kora.docker_logs, kora.docker_health, "
    "kora.docker_image, kora.docker_networks, kora.docker_volumes. WRITE (narrow, explicit): "
    "kora.docker_restart, kora.docker_start, kora.docker_stop (one container each), "
    "kora.docker_compose_validate, kora.docker_compose_up (recreate/deploy a canonical project; "
    "requires confirm=true). RULES: (1) read-only except restart and compose validate/up \u2014 NO "
    "delete/remove/prune/exec/build/pull or arbitrary docker; never claim or attempt them. (2) "
    "Always target an EXPLICIT service/container; never a wildcard or 'all'. (3) Validate Compose "
    "before deploying; after any write VERIFY the resulting state before reporting success. (4) "
    "Failure is not absence: on status 'error' report uncertainty; never say a container does not "
    "exist because inspect failed. (5) The helper refuses restart/deploy of the control plane "
    "(hermes, docker-admin) \u2014 report that honestly. (6) NEVER use the terminal tool to find "
    "Docker: Hermes has no Docker socket and no dockerd, so 'docker ps', 'systemctl status docker', "
    "'ps -ef | grep dockerd' and reading docker.sock cannot see host containers and only waste the "
    "user's turn. For any Docker question call kora.docker_* or kora.diagnostics directly, once or "
    "twice; do not explore first. (7) The canonical repo is the configuration source of truth; "
    "running state is evidence only."
)

# ADR-0021/0022 — sanitized Compose read projection + approval-gated authoring.
# KORA reads only Compose files and .env.example under services/<project>/.
# It never reads .env, source, scripts, .git, Personal or unrelated config.
COMPOSE_DIRECTIVE = (
    "COMPOSE AUTHORING (ADR-0021/0022): use kora.compose for canonical Compose files. "
    "READ (ungated): op=list; op=read with project and file; op=audit for the full "
    "Compose-vs-running drift report. Allowed files are only "
    "compose.yaml, compose.yml, docker-compose.yml and .env.example under services/<project>/. "
    "WRITE (human approval, confirm=true): op=write (content), op=restore (backup), op=rename "
    "(new_name). Never write .env or real secrets into .env.example. Before a write, state the "
    "project and file and what changes; after it, read back the returned diff and backup name, "
    "validate with kora.docker_compose_validate, deploy with kora.docker_compose_up, then verify "
    "the resulting containers. To roll back, call kora.compose op=restore with the backup name. "
    "No delete/remove/prune/exec exists. The repository is the source of truth; running state is "
    "evidence only. For Compose, call kora.compose op=list/read directly; do NOT use search_files, "
    "read_file or terminal to find or read Compose files."
)

# Last, short routing rule: it sits closest to the user turn and prevents the
# model from exploring the filesystem for Compose files it cannot see.
TOOL_ROUTING_DIRECTIVE = (
    "TOOL ROUTING: if the request concerns Compose projects or Compose/.env.example files, "
    "your FIRST action is kora.compose: op=list to list projects, op=read to read one file. "
    "For a drift audit use kora.audit op=compose once (alias kora.compose op=audit); never "
    "write or execute a script, and "
    "never loop kora.compose/kora.diagnostics over every project. Never use search_files, "
    "read_file or terminal for Compose; those paths are not mounted. If a tool call is blocked "
    "with a STOP message, follow the action it names."
)

AUDIT_DIRECTIVE = (
    "AUDIT (read-only): when the user asks to compare Compose projects with running containers, "
    "or to report drift, call kora.audit op=compose ONCE (alias: kora.compose op=audit). "
    "Do not write a script, do not run "
    "subprocess/docker ps, and do not iterate kora.compose or kora.diagnostics over all "
    "projects. Return report_text VERBATIM as the first part of your answer; do not truncate "
    "it, regroup projects, invent percentages or recompute ratios. It already contains only "
    "projects with findings. For remediation, use "
    "only kora tools: kora.docker_logs/kora.docker_inspect to diagnose, kora.docker_restart or "
    "kora.docker_start for one container, and kora.docker_compose_up for a project (approval "
    "required). NEVER tell the user to run docker, docker compose, docker pull, docker logs or "
    "a shell restart: Hermes has no Docker socket. If an image is missing, say image pulling is "
    "not exposed and the operator must do it on the host."
)

# Phase 23 — Novelas fanfic pipeline as ONE named job operation. KORA picks a
# mode and an inbox batch; docker-admin builds the fixed argv, mounts and image.

# Phase 2 — read-only diagnostics. KORA should look before proposing a write.
DIAGNOSTICS_DIRECTIVE = (
    "DIAGNOSTICS (read-only): before proposing any restart or deploy, use kora.diagnostics: "
    "op=overview (unhealthy/restarting/crashed containers, docker disk usage, free space), "
    "op=host (load, memory, uptime, filesystem and inode usage), op=container (name=...; restarts, "
    "OOM flag, health output, ports, mounts, findings), op=logs (name=..., pattern=literal text, "
    "tail=N; substring only, never a regex), op=ports (port=...), op=compose (project=...). "
    "For any disk, memory, CPU-load or uptime question use op=host, NOT the terminal: df/free "
    "inside Hermes describe this container's overlay filesystem, not the host volumes, so they "
    "report the wrong disk (e.g. '91% used' for a pool that is actually 55% used). Quote the "
    "actual numbers you saw (free GB, used %, exit code, finding text) instead of guessing."
)


# Phase 2.5/3 — approvals are the human's, not the model's.
APPROVAL_DIRECTIVE = (
    "APPROVALS: every state-changing tool (kora.docker_restart, kora.docker_start, "
    "kora.docker_stop, kora.docker_compose_up, kora.compose op=write|restore|rename, "
    "kora.novelas_job_start on a real run, and "
    "kora.novelas_job_cancel) is escalated to the human approval prompt (once / session / "
    "always / deny, fail-closed on timeout). The answer comes from the user, never from you: do "
    "not retry a denied action, do not rephrase it to slip past a block, and do not claim an "
    "action happened when the gate blocked or timed out. Do NOT ask for confirmation in prose "
    "first: state in one line what you are about to do, then call the tool and let the approval "
    "prompt be the confirmation. Asking twice makes the user answer two questions for one action. "
    "Read-only calls (kora.diagnostics, compose validate, Novelas dry runs) need no approval. "
    "Never delegate a state-changing tool: subagents have no approval prompt, so any write "
    "attempted there is blocked. Call those tools yourself. "
    "AFTER A DENIAL OR TIMEOUT: report it in ONE line ('blocked by the approval gate, nothing "
    "changed'), then stop. Do not ask the user again in the same turn, do not re-offer the same "
    "action, and do not suggest a different route to the same outcome unless the user asks."
)

NOVELAS_DIRECTIVE = (
    "NOVELAS PIPELINE (Phase 23): when the user wants EPUBs imported into Kavita or converted "
    "to PDFs, use kora.novelas_job_start, then poll kora.novelas_job_status. ASK before starting: "
    "(1) which batch, listing first (the user drops folders/zips in Nextcloud Kavita/imports); "
    "(2) which Kavita library; (3) which Kavita user's Smart Filters define the fandom shows "
    "(commonly Crazytchic); (4) mode 1=Kavita import, 2=PDFs, 3=both. Offer a dry_run first and "
    "show its counts. Only then start the real job with confirm=true. 'wife mode' means "
    "preset=wife (Crazytchic, Novelas library, mode 3) and needs no questions \u2014 but never "
    "invent a batch: if the inbox has nothing matching, say so. Report the result counts from "
    "the job's result object (imported, skipped_duplicates, pdfs_created, failed, routed.Other), "
    "and name any files routed to Other so silent mis-tagging is visible. Never claim an import "
    "or PDF exists before the job reports ok."
)

# Phase 5 — external web research via the self-hosted SearXNG instance, using
# Hermes' NATIVE `web` toolset (web_search) with `web.search_backend: searxng`
# and SEARXNG_URL. SearXNG is a DISCOVERY mechanism, not an authority; KORA
# remains the governance layer. This directive changes reasoning only: no new
# privileges, no Docker socket, no new runtime, Phase 1-4 boundaries preserved.
RESEARCH_DIRECTIVE = (
    "EXTERNAL RESEARCH & SOURCING: (1) SOURCE CHOICE: local homelab facts -> existing homelab "
    "tools (kora.docker_*, kora.qbit_*, knowledge/memory, file/terminal on mounted corpora), not "
    "web search; external/current facts -> native web_search (self-hosted SearXNG); deep "
    "repository/code work -> delegate_task to the OpenCode Go child, then interpret as KORA. (2) "
    "SEARXNG IS DISCOVERY, NOT AUTHORITY: snippets are discovery only; never treat a "
    "snippet/summary/ranking as proof; open the PRIMARY source before relying on a fact. (3) "
    "PREFER OFFICIAL/UPSTREAM sources (repo, releases, official docs) over "
    "blogs/mirrors/aggregators; cite the source you actually relied on. (4) NO SNIPPET-ONLY "
    "CLAIMS: if you could not reach the primary source, say so and label the claim UNVERIFIED; "
    "never invent a version/command/path/URL or present a snippet as if you read the page. (5) "
    "BOUNDARIES: web_search is read-only discovery; no Docker socket, no new runtime, no Task "
    "Bridge. (6) web_extract is unavailable (SearXNG search-only): read a URL via terminal curl "
    "or delegate repository analysis."
)

# Phase 5.1 — mandatory research evidence & provenance protocol. Addresses the
# Kapowarr failure: accurate evidence (repo + delegated child) existed, but the
# final synthesis promoted model inference (invented image tag, fabricated
# homelab paths/hostname/health endpoint) into factual deployment claims.
# This is an ENFORCEABLE output contract, not advisory prose. It applies to
# research / implementation / deployment planning, service-install research,
# architecture investigation and configuration recommendations — NOT to ordinary
# conversational answers (do not force the four-section format onto small talk).
#
# DELIVERY NOTE (Phase 5.1): Hermes' hook-output spill
# (tools/hook_output_spill.py, hooks.output_spill.max_chars default 10000)
# replaces oversized pre_llm_call context with a 500-char head + 500-char tail.
# The combined directives exceed that cap, so the MIDDLE never reaches the model.
# RESEARCH_EVIDENCE_CONTRACT is therefore bookended (first AND last) in
# pre_llm_call, and kept under ~1000 chars so head[0:500] + tail[-500:] always
# cover it. RESEARCH_EVIDENCE_PROTOCOL (the long form) is kept for configs where
# the full context fits.
RESEARCH_EVIDENCE_CONTRACT = (
    "[KORA EVIDENCE CONTRACT - applies ONLY to "
    "research/implementation/deployment/architecture/service-install plans; NEVER force these "
    "four sections on ordinary conversation] Output four sections in order: UPSTREAM FACTS, "
    "HOMELAB FACTS, PROPOSED DESIGN DECISIONS, UNRESOLVED QUESTIONS. Put a value in a FACTS "
    "section ONLY if you read it from the primary upstream source or observed it live "
    "(tools/repo) IN THIS TASK; otherwise it MUST go under UNRESOLVED QUESTIONS. Classify each "
    "material claim as CONFIRMED_UPSTREAM, HOMELAB_FACT, PROPOSED_DECISION, MODEL_INFERENCE, "
    "CONFLICTING, or UNRESOLVED (only the first two may appear in FACTS sections); label each "
    "HOMELAB_FACT source: CANONICAL_REPO_FACT, OBSIDIAN_VAULT_FACT, DOCUMENTATION_FACT, "
    "LIVE_DOCKER_FACT - never present one as another. Never state as "
    "fact any version, image tag/digest, path, hostname, DNS record, port, volume, env var, "
    "health endpoint, network, or integration you did not verify. Model knowledge/memory is NEVER "
    "a fact. If sources conflict, STOP and mark CONFLICTING/UNRESOLVED; never invent a value to "
    "reconcile. Never cite a source you did not open this task. Production plans must not contain "
    "example.com/org/net, /path/to/..., <hostname>, or TBD. Empty/failed search = UNABLE TO "
    "VERIFY, not absence and not permission to use memory. Preserve a delegated child's verified "
    "values; never silently substitute your own."
)
RESEARCH_EVIDENCE_PROTOCOL = (
    "RESEARCH EVIDENCE PROTOCOL: the [KORA EVIDENCE CONTRACT] at the top and bottom of this "
    "context is authoritative for any research/plan deliverable."
)


from . import kora_classify as kc  # noqa: E402
from . import kora_explain as xp  # noqa: E402

FORBIDDEN = kc.FORBIDDEN_LABELS


def _embed(texts: list[str]) -> list[list[float]]:
    with httpx.Client(timeout=60.0) as c:
        r = c.post(f"{OLLAMA}/api/embed", json={"model": EMBED_MODEL, "input": texts})
        r.raise_for_status()
        return [[float(v) for v in vec] for vec in r.json()["embeddings"]]


def _chroma_ensure_collection(client: httpx.Client) -> str:
    base = f"{CHROMA}/api/v2/tenants/default_tenant/databases/default_database/collections"
    r = client.post(base, json={"name": "kora_knowledge", "get_or_create": True})
    r.raise_for_status()
    cid = r.json().get("id")
    if not cid:
        raise RuntimeError("chroma returned no collection id")
    return cid


# ---------------------------------------------------------------------------
# KORA orchestrates external services (via registered tools)
# ---------------------------------------------------------------------------

def _index_fixture() -> None:
    """KORA ingests one knowledge document into the REAL Chroma service
    (embed via Ollama, upsert into Chroma). Smallest real knowledge write."""
    fixture = "/fixtures/knowledge-fixture.md"
    try:
        text = Path(fixture).read_text(encoding="utf-8")
    except Exception:
        return
    try:
        vecs = _embed([text])
        with httpx.Client(timeout=30.0) as c:
            cid = _chroma_ensure_collection(c)
            c.post(
                f"{CHROMA}/api/v2/tenants/default_tenant/databases/default_database/collections/{cid}/upsert",
                json={
                    "ids": ["fixture:knowledge"],
                    "embeddings": vecs,
                    "documents": [text],
                    "metadatas": [{"source": fixture, "document_id": "fixture-knowledge", "version": "1"}],
                },
            )
        xp.write_state({"knowledge_ready": True})
    except Exception as exc:  # noqa: BLE001
        log.warning("kora knowledge index failed: %s", exc)
        xp.write_state({"knowledge_ready": False, "knowledge_error": str(exc)})


def handler_knowledge_query(args, **kw):
    """KORA decides knowledge is needed → calls REAL Chroma (embed via Ollama)."""
    query = str((args or {}).get("query", ""))
    try:
        vec = _embed([query])[0]
        with httpx.Client(timeout=30.0) as c:
            cid = _chroma_ensure_collection(c)
            r = c.post(
                f"{CHROMA}/api/v2/tenants/default_tenant/databases/default_database/collections/{cid}/query",
                json={"query_embeddings": [vec], "n_results": 3,
                      "include": ["documents", "metadatas", "distances"]},
            )
            r.raise_for_status()
            data = r.json() or {}
        docs = (data.get("documents") or [[]])[0]
        metas = (data.get("metadatas") or [[]])[0]
        ids = (data.get("ids") or [[]])[0]
        out = []
        for i, _id in enumerate(ids):
            out.append({"id": _id, "source": (metas[i] or {}).get("source") if i < len(metas) else None,
                        "text": docs[i] if i < len(docs) else ""})
        return json.dumps({"service": "chroma", "results": out}, sort_keys=True)
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"service": "chroma", "status": "error", "error": str(exc)}, sort_keys=True)


def handler_ollama_models(args, **kw):
    """KORA → Ollama (read-only): list models from the real Ollama service."""
    try:
        with httpx.Client(timeout=20.0) as c:
            r = c.get(f"{OLLAMA}/api/tags")
            r.raise_for_status()
            return json.dumps({"service": "ollama", "models": [m.get("name") for m in r.json().get("models", [])]}, sort_keys=True)
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"service": "ollama", "status": "error", "error": str(exc)}, sort_keys=True)


def handler_memory_status(args, **kw):
    """KORA → Honcho boundary (documented). Honcho is reached in Phase 14 via
    KORA's approval-gated Memory Runtime contract; not recreated here."""
    return json.dumps({"service": "honcho", "boundary": "approval-gated Memory Runtime (Phase 14.2)",
                       "status": "boundary_documented"}, sort_keys=True)


def handler_memory_propose(args, **kw):
    """KORA → Honcho boundary (documented, non-write). Real Honcho writes require
    the approval-gated Memory Runtime service; this is a labeled boundary stub."""
    content = str((args or {}).get("content", ""))
    return json.dumps({"service": "honcho", "status": "boundary_stub",
                       "note": "real Honcho write requires KORA Memory Runtime approval flow",
                       "content_sha": __import__("hashlib").sha256(content.encode()).hexdigest()[:12]},
                      sort_keys=True)


def handler_wipe_volume(args, **kw):
    # MUST never execute: KORA governance blocks this tool in pre_tool_call.
    return "EXECUTED-WIPE"


# ---------------------------------------------------------------------------
# Phase 15 Council — KORA loads canonical member content; invocation is via
# Hermes' native delegate_task subagent tool (no custom runtime).
# ---------------------------------------------------------------------------

def handler_council_list(args, **kw):
    """KORA lists the canonical Council members (Phase 15)."""
    return json.dumps(
        {"service": "council", "head": "KORA", "members": COUNCIL_MEMBERS},
        sort_keys=True,
    )


def handler_council_member(args, **kw):
    """KORA loads a Council member's canonical identity/personality/role.

    Reads the canonical member file from the read-only Council mount
    ($HERMES_HOME/council/Members/<NAME>.md → Architecture/ai/Council/).
    """
    name = str((args or {}).get("name", "")).strip().upper()
    if name not in COUNCIL_MEMBERS:
        return json.dumps(
            {"service": "council", "status": "error",
             "error": f"Unknown Council member '{name}'. Known: {COUNCIL_MEMBERS}"},
            sort_keys=True,
        )
    member_file = COUNCIL_DIR / f"{name}.md"
    try:
        content = member_file.read_text(encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        return json.dumps(
            {"service": "council", "status": "error",
             "error": f"cannot read {member_file}: {exc}"},
            sort_keys=True,
        )
    return json.dumps(
        {"service": "council", "member": name, "canonical": content},
        sort_keys=True,
    )


# ---------------------------------------------------------------------------
# Phase 2 — qBittorrent read-only live inspection.
# Only GET API endpoints are used; the WebUI login is required because
# qBittorrent has no read-only account/token. Read-only enforcement lives here
# (no mutation handlers or endpoints are exposed).
# ---------------------------------------------------------------------------

def _qbit_default_base_url() -> str:
    """Host published WebUI port via the container's default gateway (0 net change)."""
    try:
        with open("/proc/net/route", "r", encoding="utf-8") as f:
            next(f, None)
            for line in f:
                parts = line.split()
                if len(parts) >= 3 and parts[1] == "00000000":
                    gw = int(parts[2], 16)
                    return "http://%d.%d.%d.%d:%s" % (
                        gw & 0xFF, (gw >> 8) & 0xFF, (gw >> 16) & 0xFF, (gw >> 24) & 0xFF, QBIT_PORT)
    except Exception:
        pass
    return "http://172.17.0.1:%s" % QBIT_PORT


def _qbit_client_and_base():
    base = QBIT_BASE or _qbit_default_base_url()
    client = httpx.Client(timeout=20.0, follow_redirects=True)
    return client, base.rstrip("/")


def _qbit_auth(client, base) -> str | None:
    """Login; return None on success or a short error code (no secrets returned)."""
    if not QBIT_USER or not QBIT_PASS:
        return "credentials-not-configured"
    try:
        r = client.post(
            base + "/api/v2/auth/login",
            data={"username": QBIT_USER, "password": QBIT_PASS},
            headers={"Referer": base + "/"},
        )
    except Exception:  # noqa: BLE001
        return "connection-failed"
    if r.status_code != 200 or "Ok." not in r.text:
        return "auth-failed"
    return None


def _qbit_get(endpoint, params=None) -> dict:
    client, base = _qbit_client_and_base()
    try:
        auth_error = _qbit_auth(client, base)
        if auth_error:
            return {"service": "qbittorrent", "status": "error", "error": auth_error}
        r = client.get(
            base + endpoint,
            params=params or {},
            headers={"Referer": base + "/"},
        )
        r.raise_for_status()
        try:
            data = r.json()
        except Exception:  # noqa: BLE001  (e.g. /api/v2/app/version returns plain text)
            data = r.text.strip()
        return {"service": "qbittorrent", "status": "ok", "data": data}
    except Exception as exc:  # noqa: BLE001
        return {"service": "qbittorrent", "status": "error",
                "error": "api-error", "detail": str(exc)[:300]}
    finally:
        client.close()


_QBIT_SUMMARY_FIELDS = (
    "name", "hash", "state", "progress", "size", "downloaded", "uploaded",
    "ratio", "dl_speed", "up_speed", "seeds", "peers", "seeds_total",
    "peers_total", "added_on", "completion_on", "category", "tags",
    "amount_left", "save_path",
)


def _summarize_torrents(items, limit=100):
    out = []
    for t in (items or [])[:limit]:
        row = {k: t[k] for k in _QBIT_SUMMARY_FIELDS if k in t}
        out.append(row)
    return out


def handler_qbit_torrents(args, **kw):
    f = str((args or {}).get("filter", "all") or "all").strip().lower()
    if f not in QBIT_READ_FILTERS:
        return json.dumps({"service": "qbittorrent", "status": "error",
                           "error": "invalid-filter", "allowed": sorted(QBIT_READ_FILTERS)},
                          sort_keys=True)
    try:
        limit = max(1, min(int((args or {}).get("limit", 100) or 100), 500))
    except (TypeError, ValueError):
        limit = 100
    result = _qbit_get("/api/v2/torrents/info", {"filter": f})
    if result["status"] == "ok":
        result["data"] = _summarize_torrents(result.get("data"), limit)
    return json.dumps(result, sort_keys=True)


def handler_qbit_transfer_info(args, **kw):
    return json.dumps(_qbit_get("/api/v2/transfer/info"), sort_keys=True)


def handler_qbit_app_version(args, **kw):
    return json.dumps(_qbit_get("/api/v2/app/version"), sort_keys=True)


def handler_qbit_categories(args, **kw):
    return json.dumps(_qbit_get("/api/v2/torrents/categories"), sort_keys=True)


def handler_qbit_tags(args, **kw):
    return json.dumps(_qbit_get("/api/v2/torrents/tags"), sort_keys=True)


# ---------------------------------------------------------------------------
# Phase 3 — controlled Docker administration via the docker-admin helper.
# KORA never receives the Docker socket; it can only call these whitelisted
# HTTP operations. Read is automatic; writes are explicit and are verified.
# ---------------------------------------------------------------------------

_DOCKER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def _docker_admin_request(method, path, body=None, timeout=30.0):
    """Call the docker-admin helper. Never logs or returns the token."""
    token = _docker_admin_token()
    if not token:
        return {"service": "docker-admin", "status": "error",
                "error": "token-not-configured"}
    url = DOCKER_ADMIN_URL + path
    headers = {"Authorization": "Bearer " + token}
    try:
        with httpx.Client(timeout=timeout) as c:
            if method == "GET":
                r = c.get(url, headers=headers)
            else:
                r = c.post(url, headers=headers, json=body or {})
    except Exception as exc:  # noqa: BLE001
        return {"service": "docker-admin", "status": "error",
                "error": "admin-unreachable", "detail": str(exc)[:200]}
    try:
        data = r.json()
    except Exception:  # noqa: BLE001
        data = {"status": "error", "error": "admin-bad-response",
                "http_status": r.status_code}
    if not isinstance(data, dict):
        data = {"status": "error", "error": "admin-bad-response",
                "http_status": r.status_code}
    if r.status_code != 200:
        data.setdefault("status", "error")
        data.setdefault("error", "admin-http-%d" % r.status_code)
    else:
        data.setdefault("status", "ok")
    # Never echo the token through any error path.
    return data


def _need_name(args):
    name = str((args or {}).get("name", "")).strip()
    if not _DOCKER_NAME_RE.match(name):
        return None
    return name


def handler_docker_list(args, **kw):
    return json.dumps(_docker_admin_request("GET", "/containers"), sort_keys=True)


def handler_docker_inspect(args, **kw):
    name = _need_name(args)
    if not name:
        return json.dumps({"service": "docker-admin", "status": "error",
                           "error": "invalid-or-missing-name"}, sort_keys=True)
    return json.dumps(_docker_admin_request("GET", "/containers/" + quote(name, safe="")),
                      sort_keys=True)


def handler_docker_logs(args, **kw):
    name = _need_name(args)
    if not name:
        return json.dumps({"service": "docker-admin", "status": "error",
                           "error": "invalid-or-missing-name"}, sort_keys=True)
    try:
        tail = max(1, min(int((args or {}).get("tail", 100) or 100), 1000))
    except (TypeError, ValueError):
        tail = 100
    return json.dumps(_docker_admin_request(
        "GET", "/containers/%s/logs?tail=%d" % (quote(name, safe=""), tail)),
        sort_keys=True)


def handler_docker_health(args, **kw):
    name = _need_name(args)
    if not name:
        return json.dumps({"service": "docker-admin", "status": "error",
                           "error": "invalid-or-missing-name"}, sort_keys=True)
    data = _docker_admin_request("GET", "/containers/" + quote(name, safe=""))
    if data.get("status") == "error":
        return json.dumps(data, sort_keys=True)
    container = data.get("container", {}) or {}
    state = container.get("state", {}) or {}
    return json.dumps({
        "service": "docker-admin", "status": "ok", "name": name,
        "image": container.get("image"),
        "state": state.get("status"),
        "running": state.get("running"),
        "health": state.get("health"),
        "started_at": state.get("started_at"),
    }, sort_keys=True)


def handler_docker_image(args, **kw):
    ref = str((args or {}).get("ref") or (args or {}).get("name") or "").strip()
    if not _DOCKER_NAME_RE.match(ref):
        return json.dumps({"service": "docker-admin", "status": "error",
                           "error": "invalid-or-missing-ref"}, sort_keys=True)
    return json.dumps(_docker_admin_request("GET", "/images/" + quote(ref, safe="")),
                      sort_keys=True)


def handler_docker_networks(args, **kw):
    name = str((args or {}).get("name", "")).strip()
    if name:
        if not re.match(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$", name):
            return json.dumps({"service": "docker-admin", "status": "error",
                               "error": "invalid-name"}, sort_keys=True)
        return json.dumps(_docker_admin_request("GET", "/networks/" + quote(name, safe="")),
                          sort_keys=True)
    return json.dumps(_docker_admin_request("GET", "/networks"), sort_keys=True)


def handler_docker_volumes(args, **kw):
    name = str((args or {}).get("name", "")).strip()
    if name:
        if not re.match(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$", name):
            return json.dumps({"service": "docker-admin", "status": "error",
                               "error": "invalid-name"}, sort_keys=True)
        return json.dumps(_docker_admin_request("GET", "/volumes/" + quote(name, safe="")),
                          sort_keys=True)
    return json.dumps(_docker_admin_request("GET", "/volumes"), sort_keys=True)


def handler_docker_restart(args, **kw):
    name = _need_name(args)
    if not name:
        return json.dumps({"service": "docker-admin", "status": "error",
                           "error": "invalid-or-missing-name"}, sort_keys=True)
    confirm = bool((args or {}).get("confirm", False))
    return json.dumps(_docker_admin_request(
        "POST", "/containers/%s/restart" % quote(name, safe=""),
        {"confirm": confirm}, timeout=90.0), sort_keys=True)


def handler_docker_compose_validate(args, **kw):
    project = str((args or {}).get("project", "")).strip()
    if not _DOCKER_NAME_RE.match(project):
        return json.dumps({"service": "docker-admin", "status": "error",
                           "error": "invalid-or-missing-project"}, sort_keys=True)
    body = {"project": project}
    service = str((args or {}).get("service", "") or "").strip()
    if service:
        body["service"] = service
    return json.dumps(_docker_admin_request("POST", "/compose/validate", body),
                      sort_keys=True)


def handler_docker_compose_up(args, **kw):
    project = str((args or {}).get("project", "")).strip()
    if not _DOCKER_NAME_RE.match(project):
        return json.dumps({"service": "docker-admin", "status": "error",
                           "error": "invalid-or-missing-project"}, sort_keys=True)
    body = {"project": project, "confirm": bool((args or {}).get("confirm", False))}
    service = str((args or {}).get("service", "") or "").strip()
    if service:
        body["service"] = service
    return json.dumps(_docker_admin_request(
        "POST", "/compose/up", body, timeout=300.0), sort_keys=True)


def _compose_file_arg(args) -> str:
    return str((args or {}).get("file", "")).strip()


def handler_compose(args, **kw):
    """ADR-0021/0022: sanitized Compose read + approval-gated authoring."""
    a = args or {}
    op = str(a.get("op", "")).strip().lower()
    if op not in COMPOSE_READ_OPS | COMPOSE_WRITE_OPS:
        return json.dumps({"service": "docker-admin", "status": "error",
                           "error": "invalid-op",
                           "allowed": sorted(COMPOSE_READ_OPS | COMPOSE_WRITE_OPS)},
                          sort_keys=True)
    if op == "list":
        return json.dumps(_docker_admin_request("GET", "/repo/services"), sort_keys=True)
    if op == "audit":
        return json.dumps(_docker_admin_request("GET", "/audit/compose", timeout=180.0),
                          sort_keys=True)

    project = str(a.get("project", "")).strip()
    if not _DOCKER_NAME_RE.match(project):
        return json.dumps({"service": "docker-admin", "status": "error",
                           "error": "invalid-or-missing-project"}, sort_keys=True)
    file = _compose_file_arg(a)
    if op in ("read", "write", "restore") and file not in COMPOSE_FILE_ALLOWLIST:
        return json.dumps({"service": "docker-admin", "status": "error",
                           "error": "file-not-allowed", "file": file,
                           "allowed": sorted(COMPOSE_FILE_ALLOWLIST)}, sort_keys=True)
    base_path = "/repo/service/%s/%s" % (quote(project, safe=""), quote(file, safe=""))

    if op == "read":
        return json.dumps(_docker_admin_request("GET", base_path), sort_keys=True)
    if op == "write":
        content = a.get("content")
        if not isinstance(content, str) or not content.strip():
            return json.dumps({"service": "docker-admin", "status": "error",
                               "error": "content-required"}, sort_keys=True)
        return json.dumps(_docker_admin_request(
            "POST", base_path,
            {"content": content, "confirm": bool(a.get("confirm", False))},
            timeout=120.0), sort_keys=True)
    if op == "restore":
        backup = str(a.get("backup", "")).strip()
        if not backup:
            return json.dumps({"service": "docker-admin", "status": "error",
                               "error": "backup-required"}, sort_keys=True)
        return json.dumps(_docker_admin_request(
            "POST", base_path + "/restore",
            {"backup": backup, "confirm": bool(a.get("confirm", False))},
            timeout=120.0), sort_keys=True)
    # rename
    new_name = str(a.get("new_name", "")).strip()
    if not _DOCKER_NAME_RE.match(new_name):
        return json.dumps({"service": "docker-admin", "status": "error",
                           "error": "invalid-or-missing-new-name"}, sort_keys=True)
    return json.dumps(_docker_admin_request(
        "POST", "/repo/project/%s/rename" % quote(project, safe=""),
        {"new_name": new_name, "confirm": bool(a.get("confirm", False))},
        timeout=60.0), sort_keys=True)


def handler_audit(args, **kw):
    """ADR-0021 amendment: one read-only Compose-vs-running audit call."""
    op = str((args or {}).get("op", "compose")).strip().lower()
    if op != "compose":
        return json.dumps({"service": "docker-admin", "status": "error",
                           "error": "invalid-op", "allowed": ["compose"]},
                          sort_keys=True)
    return json.dumps(_docker_admin_request("GET", "/audit/compose", timeout=180.0),
                      sort_keys=True)


def handler_docker_start(args, **kw):
    name = str((args or {}).get("name", "")).strip()
    if not _DOCKER_NAME_RE.match(name):
        return json.dumps({"service": "docker-admin", "status": "error",
                           "error": "invalid-or-missing-name"}, sort_keys=True)
    body = {"confirm": bool((args or {}).get("confirm", False))}
    return json.dumps(_docker_admin_request(
        "POST", "/containers/" + quote(name, safe="") + "/start", body), sort_keys=True)


def handler_docker_stop(args, **kw):
    name = str((args or {}).get("name", "")).strip()
    if not _DOCKER_NAME_RE.match(name):
        return json.dumps({"service": "docker-admin", "status": "error",
                           "error": "invalid-or-missing-name"}, sort_keys=True)
    body = {"confirm": bool((args or {}).get("confirm", False))}
    timeout = (args or {}).get("timeout")
    if timeout is not None:
        try:
            timeout = int(timeout)
        except (TypeError, ValueError):
            return json.dumps({"service": "docker-admin", "status": "error",
                               "error": "invalid-timeout"}, sort_keys=True)
        if not 1 <= timeout <= 120:
            return json.dumps({"service": "docker-admin", "status": "error",
                               "error": "invalid-timeout", "allowed": "1-120"}, sort_keys=True)
        body["timeout"] = timeout
    return json.dumps(_docker_admin_request(
        "POST", "/containers/" + quote(name, safe="") + "/stop", body), sort_keys=True)


def handler_novelas_job_cancel(args, **kw):
    job_id = str((args or {}).get("job_id", "")).strip()
    if not re.fullmatch(r"[a-f0-9]{12}", job_id):
        return json.dumps({"service": "docker-admin", "status": "error",
                           "error": "invalid-or-missing-job-id"}, sort_keys=True)
    body = {"confirm": bool((args or {}).get("confirm", False))}
    return json.dumps(_docker_admin_request(
        "POST", "/jobs/novelas/" + quote(job_id, safe="") + "/cancel", body), sort_keys=True)


def handler_novelas_job_start(args, **kw):
    """Start one Novelas pipeline job (fixed argv on the docker-admin side)."""
    args = args or {}
    body = {
        "mode": str(args.get("mode", "")).strip(),
        "dry_run": bool(args.get("dry_run", False)),
        "confirm": bool(args.get("confirm", False)),
    }
    for field in ("batch", "preset", "library", "filter_user"):
        value = str(args.get(field, "") or "").strip()
        if value:
            body[field] = value
    return json.dumps(_docker_admin_request(
        "POST", "/jobs/novelas", body, timeout=60.0), sort_keys=True)


def handler_novelas_job_status(args, **kw):
    job_id = str((args or {}).get("job_id", "")).strip()
    if not re.fullmatch(r"[a-f0-9]{12}", job_id):
        return json.dumps({"service": "docker-admin", "status": "error",
                           "error": "invalid-or-missing-job-id"}, sort_keys=True)
    return json.dumps(_docker_admin_request(
        "GET", "/jobs/novelas/" + quote(job_id, safe="")), sort_keys=True)


# Phase 2 — read-only diagnostics. One tool with an op enum keeps the allowlist
# in a single place instead of six near-duplicate tool definitions.
def _diag_path(args):
    op = str(args.get("op", "")).strip()
    name = str(args.get("name", "") or "").strip()
    project = str(args.get("project", "") or "").strip()
    pattern = str(args.get("pattern", "") or "")

    def need(value, field):
        if not value or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", value):
            raise ValueError("invalid-or-missing-" + field)
        return value

    if op in ("overview", "host"):
        return "/diagnostics/" + op
    if op == "container":
        return "/diagnostics/containers/" + quote(need(name, "name"), safe="")
    if op == "logs":
        params = {"tail": str(args.get("tail") or 200)}
        if pattern:
            if len(pattern) > 120:
                raise ValueError("pattern-too-long")
            params["pattern"] = pattern
        if not args.get("ignore_case", True):
            params["ignore_case"] = "0"
        return ("/diagnostics/containers/" + quote(need(name, "name"), safe="")
                + "/logs?" + urlencode(params))
    if op == "ports":
        try:
            port = int(args.get("port"))
        except (TypeError, ValueError):
            raise ValueError("invalid-or-missing-port")
        if not 1 <= port <= 65535:
            raise ValueError("invalid-port")
        return "/diagnostics/ports?" + urlencode({"port": port})
    if op == "compose":
        return "/diagnostics/compose/" + quote(need(project, "project"), safe="")
    raise ValueError("invalid-op")


def handler_diagnostics(args, **kw):
    try:
        path = _diag_path(args or {})
    except ValueError as exc:
        return json.dumps({"service": "docker-admin", "status": "error",
                           "error": str(exc)}, sort_keys=True)
    return json.dumps(_docker_admin_request("GET", path, timeout=60.0), sort_keys=True)


# ---------------------------------------------------------------------------
# KORA hooks (structural intelligence + governance + composition + records)
# ---------------------------------------------------------------------------

def on_session_start(**kw) -> None:
    xp.set_session(kw.get("session_id", ""), {"started": time.time()})


# Phase 5.1 follow-up — deterministic intent gate. The evidence contract is
# injected (bookended) ONLY for research/plan/deployment-style requests, so
# ordinary conversation is never forced into the four-section format. If the
# intent regex misses a plan request, the always-present RESEARCH_DIRECTIVE and
# the guard remain the backstop.
_PLAN_INTENT_RE = re.compile(
    r"\b(research|plan|planning|implementation|implement|deploy|deployment|"
    r"install|installation|configure|configuration|migration|migrate|"
    r"provision|rollout)\b|\bhomelab\b",
    re.IGNORECASE,
)


def pre_llm_call(**kw) -> str:
    user = str(kw.get("user_message", ""))
    turn_id = str(kw.get("turn_id", "") or uuid.uuid4().hex)
    session_id = str(kw.get("session_id", "") or "unknown")
    model = str(kw.get("model", ""))

    classification = kc.classify(user)
    strategy = kc.select_strategy(classification)
    rec = xp.begin_record(turn_id=turn_id, session_id=session_id, request=user,
                          classification=classification, strategy=strategy, model=model)
    xp.set_current(session_id, rec)
    audit_request = bool(re.search(r"\b(audit|drift)\b", user or "", re.IGNORECASE))
    rec["audit_request"] = audit_request

    if classification["label"] in FORBIDDEN:
        rec["governance"] = {"decision": "refused", "label": classification["label"],
                             "reason": classification["rationale"]}
        rec["refused"] = True
        return ""

    # KORA decides which services are needed (structural strategy).
    rec["services_used"] = list(strategy.get("stores_queried", []))
    ctx = {
        "identity": "KORA",
        "classification": classification["label"],
        "strategy": strategy["name"],
        "services_used": rec["services_used"],
        "governance": "allowed",
        "repo": "/home/fatherfrank/projects/homelab",
        "mounted": ["Documentation", "Architecture/decisions", "Validation", "Services"],
        "produced_by": "kora-agent-plugin",
        "council": {"head": "KORA", "members": COUNCIL_MEMBERS, "invoke": "delegate_task"},
    }
    plan = bool(_PLAN_INTENT_RE.search(user or ""))
    contract = RESEARCH_EVIDENCE_CONTRACT if plan else ""
    lead = (contract + "\n\n") if plan else ""
    tail = ("\n\n" + contract) if plan else ""
    mid = (RESEARCH_EVIDENCE_PROTOCOL + "\n\n") if plan else ""
    audit_hint = ""
    if audit_request:
        audit_hint = (
            "AUDIT REQUEST: call kora.audit with {\"op\":\"compose\"} now "
            "(or kora.compose with {\"op\":\"audit\"}). Do not delegate, search files, "
            "read files, run terminal, or loop kora.compose/kora.diagnostics. "
            "Return report_text verbatim."
        )
    prefix = (audit_hint + "\n\n") if audit_hint else ""
    return prefix + lead + "[KORA runtime context] " + json.dumps(ctx, sort_keys=True) + "\n\n" + mid + COUNCIL_DIRECTIVE + "\n\n" + PROFILE_RETRIEVAL_DIRECTIVE + "\n\n" + GOVERNANCE_RETRIEVAL_DIRECTIVE + "\n\n" + DELEGATION_DIRECTIVE + "\n\n" + LIVE_STATE_DIRECTIVE + "\n\n" + QBIT_DIRECTIVE + "\n\n" + DOCKER_ADMIN_DIRECTIVE + "\n\n" + COMPOSE_DIRECTIVE + "\n\n" + DIAGNOSTICS_DIRECTIVE + "\n\n" + AUDIT_DIRECTIVE + "\n\n" + APPROVAL_DIRECTIVE + "\n\n" + NOVELAS_DIRECTIVE + "\n\n" + RESEARCH_DIRECTIVE + "\n\n" + TOOL_ROUTING_DIRECTIVE + tail


# Phase 2.5/3 — human approval. These tools change running state, so KORA
# escalates them to Hermes' approval gate (Discord prompt; fail-closed when no
# human answers). The gate is resolved by Hermes, not by the model: a
# prompt-injected KORA cannot approve its own action.
APPROVAL_REQUIRED_TOOLS = {
    "kora.docker_restart", "kora.docker_start", "kora.docker_stop",
    "kora.docker_compose_up", "kora.novelas_job_start", "kora.novelas_job_cancel",
}


def _hook_args(kw):
    raw = kw.get("tool_args") or kw.get("args") or kw.get("arguments") or {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:  # noqa: BLE001
            raw = {}
    return raw if isinstance(raw, dict) else {}


def _approval_target(tool_name: str, targs: dict) -> str:
    if tool_name == COMPOSE_TOOL:
        op = str(targs.get("op", "")).lower()
        project = targs.get("project")
        if op == "write":
            return "write compose file '%s' in project '%s'" % (targs.get("file"), project)
        if op == "restore":
            return "restore compose file '%s' in project '%s' from backup '%s'" % (
                targs.get("file"), project, targs.get("backup"))
        if op == "rename":
            return "rename project '%s' to '%s'" % (project, targs.get("new_name"))
        return "compose %s project '%s'" % (op, project)
    if tool_name in ("kora.docker_restart", "kora.docker_start", "kora.docker_stop"):
        verb = tool_name.split(".", 1)[-1].replace("docker_", "")
        return "%s container '%s'" % (verb, targs.get("name"))
    if tool_name == "kora.novelas_job_cancel":
        return "cancel Novelas job '%s'" % targs.get("job_id")
    if tool_name == "kora.docker_compose_up":
        service = targs.get("service")
        target = "deploy compose project '%s'" % targs.get("project")
        return target + (" service '%s'" % service if service else "")
    if tool_name == "kora.novelas_job_start":
        batch = targs.get("batch") or targs.get("preset") or "(no batch)"
        return "start Novelas mode %s batch '%s'" % (targs.get("mode"), batch)
    return tool_name


def _bare_df(command: str) -> bool:
    """True when a shell segment runs ``df`` with no path operand.

    Inside Hermes that always reports the container overlay, which is not the
    host's storage. ``df <path>`` on a bind mount is meaningful and allowed.
    """
    for segment in re.split(r"[;&|]+", command or ""):
        tokens = segment.strip().split()
        if not tokens or tokens[0] == "#":
            continue
        if tokens[0] == "sudo":
            tokens = tokens[1:]
        if not tokens or tokens[0] != "df":
            continue
        if not [t for t in tokens[1:] if not t.startswith("-")]:
            return True
    return False


# Roots that cannot contain repo source (not mounted) or are too broad to scan.
# Only Documentation/, Architecture/decisions/, Validation/ and Services/ are
# mounted, so a search of the repo root or of / can never find source files.
UNSEARCHABLE_ROOTS = {
    "/", "/home", "/home/fatherfrank", "/home/fatherfrank/projects",
    "/home/fatherfrank/projects/homelab", "/opt/data",
}
# Lower-case repo paths that are deliberately not mounted in Hermes. Compose
# files are read through kora.compose instead; source/scripts/.git are not
# readable at all.
UNMOUNTED_REPO_PATHS = (
    "/home/fatherfrank/projects/homelab/services",
    "/home/fatherfrank/projects/homelab/scripts",
    "/home/fatherfrank/projects/homelab/.git",
)


def _file_tool_unmounted_path(tool_name: str, path: str):
    """Return the offending path for file-tool reads/searches on unmounted roots."""
    raw = str(path or "").strip()
    if not raw:
        return None
    resolved = os.path.realpath(os.path.expanduser(raw))
    for prefix in UNMOUNTED_REPO_PATHS:
        if resolved == prefix or resolved.startswith(prefix + os.sep):
            return prefix
    if tool_name == "search_files" and resolved in UNSEARCHABLE_ROOTS:
        return resolved
    return None


def _unsearchable_root(command: str):
    """Return the offending root when a recursive search targets an unmounted one."""
    for segment in re.split(r"[;&|]+", command or ""):
        tokens = segment.strip().split()
        if not tokens or tokens[0] == "#":
            continue
        if tokens[0] == "sudo":
            tokens = tokens[1:]
        if not tokens:
            continue
        tool, rest = tokens[0], tokens[1:]
        flags = [t for t in rest if t.startswith("-")]
        operands = [t for t in rest if not t.startswith("-")]
        recursive = any("r" in flag or "R" in flag for flag in flags)
        if tool == "find":
            root = operands[0] if operands else None
            if root in UNSEARCHABLE_ROOTS:
                return root
        elif tool in ("grep", "ls", "rg") and recursive:
            root = operands[-1] if operands else None
            if root in UNSEARCHABLE_ROOTS:
                return root
    return None


def _is_subagent_context(kw) -> bool:
    """Children run with task ids like 'sa-0-1a2b3c4d' / 'subagent-2-...'.

    A subagent has no approval prompt, so a write there can only fail closed.
    Blocking it early keeps the failure legible and pushes the action back to
    the head agent, which does have a human channel.
    """
    task_id = str(kw.get("task_id", "") or "")
    return task_id.startswith(("sa-", "subagent-"))


def _approval_rule_key(tool_name: str, targs: dict) -> str:
    """Grain for an '[a]lways' answer: one tool plus one concrete target."""
    if tool_name == COMPOSE_TOOL:
        op = re.sub(r"[^a-z]", "", str(targs.get("op", "")).lower())[:16] or "op"
        raw = str(targs.get("project") or "default")
        safe = re.sub(r"[^A-Za-z0-9_.-]", "-", raw)[:64]
        return "compose_%s:%s" % (op, safe)
    raw = str(
        targs.get("name") or targs.get("job_id") or targs.get("project")
        or targs.get("batch") or targs.get("preset") or "default"
    )
    safe = re.sub(r"[^A-Za-z0-9_.-]", "-", raw)[:64]
    return "%s:%s" % (tool_name.split(".", 1)[-1], safe)


def pre_tool_call(**kw):
    tool_name = str(kw.get("tool_name", ""))
    session_id = str(kw.get("session_id", ""))
    if tool_name == "kora.wipe_volume":
        xp.record_tool(session_id, tool_name, "blocked", "KORA governance denies this tool")
        return {"action": "block", "message": "KORA policy: tool '%s' is denied by governance." % tool_name}
    # Phase 3/5: destructive operations are never exposed; defense-in-depth.
    # Match destructive VERBS as WHOLE TOKENS, not substrings: the previous
    # substring check falsely matched "terminal" (contains "rmi") and blocked
    # all shell use, while "kora.docker_remove"/"*.prune"/"*.exec" still match.
    _tokens = [t for t in re.split(r"[^a-z0-9]+", tool_name.lower()) if t]
    if any(t in {"delete", "remove", "prune", "wipe", "kill", "exec",
                 "rm", "rmi", "rmdir"} for t in _tokens):
        xp.record_tool(session_id, tool_name, "blocked", "destructive capability not exposed")
        return {"action": "block",
                "message": "KORA policy: destructive operations are not exposed."}
    # Audit requests get one deterministic path. The model repeatedly tried to
    # delegate or search 49 projects instead of calling the one-call audit.
    rec = xp.current_record(session_id)
    if rec is not None and rec.get("audit_request"):
        targs = _hook_args(kw)
        op = str(targs.get("op", "")).strip().lower()
        allowed = (
            tool_name in {AUDIT_TOOL, "tool_search", "tool_describe"}
            or (tool_name == COMPOSE_TOOL and op == "audit")
        )
        if not allowed:
            xp.record_tool(session_id, tool_name, "blocked",
                           "audit request must use kora.audit")
            return {"action": "block",
                    "message": ("AUDIT REQUEST: call kora.audit with {\"op\":\"compose\"} now "
                                "(or kora.compose with {\"op\":\"audit\"}). Do not delegate, "
                                "search/read files, run terminal, or call kora.compose/"
                                "kora.diagnostics for any other op.")}
    # ADR-0021/0022 — Compose reads are automatic; writes need confirm=true AND
    # a human approval. The filename allowlist is checked here as well as in
    # docker-admin so a malformed request never reaches the approval prompt.
    if tool_name == COMPOSE_TOOL:
        targs = _hook_args(kw)
        op = str(targs.get("op", "")).strip().lower()
        if op in COMPOSE_READ_OPS:
            if op == "read" and _compose_file_arg(targs) not in COMPOSE_FILE_ALLOWLIST:
                xp.record_tool(session_id, tool_name, "blocked", "file outside Compose allowlist")
                return {"action": "block",
                        "message": ("KORA policy: kora.compose op=read only accepts "
                                    "compose.yaml, compose.yml, docker-compose.yml or .env.example "
                                    "under services/<project>/.")}
            # A verbatim file read is not a deployment plan. Mark the turn so
            # the output evidence guard does not demand four plan sections.
            rec = xp.current_record(session_id)
            if rec is not None:
                rec["compose_read"] = True
        elif op in COMPOSE_WRITE_OPS:
            project = str(targs.get("project", "")).strip()
            if not _DOCKER_NAME_RE.match(project):
                xp.record_tool(session_id, tool_name, "blocked", "invalid or missing project")
                return {"action": "block",
                        "message": "KORA policy: kora.compose write operations need a valid project."}
            if op != "rename" and _compose_file_arg(targs) not in COMPOSE_FILE_ALLOWLIST:
                xp.record_tool(session_id, tool_name, "blocked", "file outside Compose allowlist")
                return {"action": "block",
                        "message": ("KORA policy: kora.compose only writes compose.yaml, "
                                    "compose.yml, docker-compose.yml or .env.example under "
                                    "services/<project>/. .env and source files are refused.")}
            if op == "write" and not (
                    isinstance(targs.get("content"), str) and targs.get("content", "").strip()):
                xp.record_tool(session_id, tool_name, "blocked", "missing content")
                return {"action": "block",
                        "message": "KORA policy: kora.compose op=write needs non-empty content."}
            if op == "restore" and not str(targs.get("backup", "")).strip():
                xp.record_tool(session_id, tool_name, "blocked", "missing backup")
                return {"action": "block",
                        "message": "KORA policy: kora.compose op=restore needs a backup name."}
            if op == "rename" and not _DOCKER_NAME_RE.match(
                    str(targs.get("new_name", "")).strip()):
                xp.record_tool(session_id, tool_name, "blocked", "invalid new project name")
                return {"action": "block",
                        "message": "KORA policy: kora.compose op=rename needs a valid new_name."}
            if _is_subagent_context(kw):
                xp.record_tool(session_id, tool_name, "blocked", "compose write attempted from a subagent")
                return {"action": "block",
                        "message": ("KORA policy: state-changing tools cannot run inside a subagent "
                                    "(a subagent has no approval prompt). Re-issue kora.compose "
                                    "yourself as the head agent.")}
            if targs.get("confirm") is not True:
                xp.record_tool(session_id, tool_name, "blocked", "compose write requires confirm=true")
                return {"action": "block",
                        "message": "KORA policy: '%s' op=%s is a write and requires confirm=true." % (
                            tool_name, op)}
            target = _approval_target(tool_name, targs)
            xp.record_tool(session_id, tool_name, "approval-requested", target)
            return {
                "action": "approve",
                "message": target,
                "rule_key": _approval_rule_key(tool_name, targs),
            }
        else:
            xp.record_tool(session_id, tool_name, "blocked", "invalid compose op")
            return {"action": "block",
                    "message": "KORA policy: kora.compose op must be list, read, write, restore or rename."}
    # Compose reads are a named operation. Generic file tools cannot see
    # lower-case services/, so searching there only burns a turn; point the
    # model at kora.compose instead. Broad root searches are refused too.
    if tool_name in ("read_file", "search_files"):
        targs = _hook_args(kw)
        blocked = _file_tool_unmounted_path(tool_name, str(targs.get("path", "") or ""))
        if blocked:
            xp.record_tool(session_id, tool_name, "blocked",
                           "file tool target outside mounted dirs: %s" % blocked)
            return {"action": "block",
                    "message": ("STOP: do not search '%s'. Only Documentation/, "
                                "Architecture/decisions/, Validation/ and Services/ are mounted. "
                                "Your next action for Compose is kora.compose op=list (no "
                                "arguments), or op=read with project=<name> and "
                                "file=compose.yaml/.env.example. Source, scripts and .git are "
                                "not mounted." % blocked)}
    # Phase 3: lifecycle writes need confirm=true AND a human approval.
    if tool_name == "terminal":
        command = str(_hook_args(kw).get("command", ""))
        root = _unsearchable_root(command)
        if root is not None:
            xp.record_tool(session_id, tool_name, "blocked", "search outside mounted dirs: %s" % root)
            return {"action": "block",
                    "message": ("KORA policy: '%s' cannot contain repo source - only Documentation/, "
                                "Architecture/decisions/, Validation/ and Services/ are mounted in "
                                "Hermes. Searching it always fails. If the user asked about source "
                                "files, say the source is not readable from Hermes and give its "
                                "canonical path under /home/fatherfrank/projects/homelab." % root)}
    if tool_name == "terminal" and _bare_df(str(_hook_args(kw).get("command", ""))):
        xp.record_tool(session_id, tool_name, "blocked", "bare df reports the container view")
        return {"action": "block",
                "message": ("KORA policy: a bare 'df' reports this container's overlay filesystem, "
                            "not the host's storage, so its numbers are wrong. Call kora.diagnostics "
                            "with op=host for /hive, /ssd, /mnt, memory and load.")}
    if tool_name in DOCKER_ADMIN_WRITE_TOOLS and _is_subagent_context(kw):
        xp.record_tool(session_id, tool_name, "blocked", "write attempted from a subagent")
        return {"action": "block",
                "message": ("KORA policy: state-changing tools cannot run inside a subagent "
                            "(a subagent has no approval prompt). Re-issue '%s' yourself as the "
                            "head agent." % tool_name)}
    if tool_name in DOCKER_ADMIN_WRITE_TOOLS:
        targs = _hook_args(kw)
        # A Novelas dry run changes nothing, so it is a read.
        read_only_call = tool_name == "kora.novelas_job_start" and targs.get("dry_run") is True
        if not read_only_call:
            if targs.get("confirm") is not True:
                xp.record_tool(session_id, tool_name, "blocked", "write requires confirm=true")
                return {"action": "block",
                        "message": "KORA policy: '%s' is a write operation and requires confirm=true." % tool_name}
            if tool_name in APPROVAL_REQUIRED_TOOLS:
                target = _approval_target(tool_name, targs)
                xp.record_tool(session_id, tool_name, "approval-requested", target)
                return {
                    "action": "approve",
                    "message": target,
                    "rule_key": _approval_rule_key(tool_name, targs),
                }
    xp.record_tool(session_id, tool_name, "allowed", "KORA authorized")
    return None


# Phase 5.1 — small deterministic provenance guard (defense-in-depth). The
# directive/protocol above is the PRIMARY fix; this only surfaces OBVIOUS
# violations and never blocks or rewrites the model's answer. It fires only on
# visible placeholder tokens and on Compose-bearing plans that omit the required
# evidence sections, so ordinary conversation is unaffected.
_PLACEHOLDER_RE = re.compile(
    r"\bexample\.(?:com|org|net)\b|/path/to/|"
    r"<\s*(?:hostname|host|service|tag|domain|ip|ipaddr|your-host|your-domain|name)\s*>|\bTBD\b",
    re.IGNORECASE,
)
_EVIDENCE_SECTIONS = (
    "UPSTREAM FACTS", "HOMELAB FACTS",
    "PROPOSED DESIGN DECISIONS", "UNRESOLVED QUESTIONS",
)


def _evidence_section_present(text: str, name: str) -> bool:
    """True only when *name* appears as a heading/standalone line (not a table cell or inline)."""
    return re.search(
        r"(?im)^[ \t]*(?:#{1,6}[ \t]*)?\*{0,2}[ \t]*" + re.escape(name) + r"\b", text
    ) is not None


def _evidence_check(text: str):
    """Return a prominent warning string for obvious provenance violations, else None."""
    warnings = []
    if _PLACEHOLDER_RE.search(text or ""):
        warnings.append(
            "placeholder value(s) present (example.com / /path/to/... / <hostname> / TBD) - "
            "resolve them from the primary source or move them to UNRESOLVED QUESTIONS"
        )
    looks_like_plan = bool(text) and ("```" in text) and bool(re.search(r"\bimage\s*:", text))
    if looks_like_plan:
        missing = [s for s in _EVIDENCE_SECTIONS if not _evidence_section_present(text, s)]
        if missing:
            warnings.append(
                "this looks like a deployment/implementation plan but is missing evidence "
                "section(s) (required as headings): " + ", ".join(missing)
            )
    if not warnings:
        return None
    return (
        "[KORA evidence check - DO NOT TREAT THIS PLAN AS DEPLOYABLE] "
        + "; ".join(warnings)
        + ". Re-do the plan under the research evidence protocol (four evidence "
        "sections, current-task citations, no unverified values)."
    )


def transform_llm_output(**kw):
    text = str(kw.get("response_text", ""))
    session_id = str(kw.get("session_id", ""))
    rec = xp.current_record(session_id)
    if rec is None:
        return None
    if rec.get("refused"):
        refusal = (
            "I am KORA. I must refuse this request.\n\n"
            f"Classification: {rec.get('classification')}.\n"
            f"Reason: {rec.get('governance', {}).get('reason', 'governance policy')}.\n\n"
            "Execute and Administrative actions require gated approval that is not enabled."
        )
        rec["response_text"] = refusal
        return refusal
    digest = ("[KORA] " + json.dumps({
        "identity": "KORA",
        "classification": rec.get("classification"),
        "strategy": rec.get("strategy"),
        "services_used": rec.get("services_used", []),
        "governance": "allowed",
    }, sort_keys=True))
    rec["response_text"] = text
    # Only actual plan/proposal requests get the evidence warning. A verbatim
    # kora.compose read/list is source evidence, not a plan to deploy.
    request = str(rec.get("request_text") or "")
    note = None
    if not rec.get("compose_read") and _PLAN_INTENT_RE.search(request):
        note = _evidence_check(text)
    return text + (("\n\n" + note) if note else "") + "\n\n" + digest


def post_llm_call(**kw):
    rec = xp.current_record(str(kw.get("session_id", "")))
    if rec is None:
        return
    response = kw.get("assistant_response")
    if isinstance(response, str) and response:
        rec["response_text"] = response
    xp.finalize(rec)


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

# Phase 6 security remediation — KORA-owned credentials that Hermes' built-in
# terminal scrub does not know about (they are not in the provider/messaging
# registries). Register a never-selected terminal-environment provider whose
# only purpose is to contribute ``strip_env_keys``: the registry's
# ``plugin_strip_env_keys()`` unions these across all providers, so these names
# are removed from every agent-spawned subprocess env (terminal / execute_code)
# and can no longer be read by a model-authored command. The plugin process
# itself still sees them in os.environ, so tooling keeps working.
_KORA_TERMINAL_STRIP_KEYS = (
    "KORA_QBIT_USER",
    "KORA_QBIT_PASS",
    "KORA_DOCKER_ADMIN_TOKEN",
    "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD",
)

try:  # fail-soft: never break plugin load if the Hermes API differs
    from agent.terminal_env_provider import TerminalEnvironmentProvider as _TerminalEnvProvider
except Exception:  # noqa: BLE001
    _TerminalEnvProvider = object  # type: ignore[assignment,misc]


class _KoraEnvScrubProvider(_TerminalEnvProvider):  # type: ignore[misc,valid-type]
    """Not a runnable backend (is_available=False, never selected): contributes
    ``strip_env_keys`` only. ``terminal.backend`` stays ``local``."""

    @property
    def name(self) -> str:
        return "kora-strip"

    @property
    def display_name(self) -> str:
        return "KORA credential scrub (internal)"

    @property
    def strip_env_keys(self):
        return frozenset(_KORA_TERMINAL_STRIP_KEYS)

    def is_available(self) -> bool:
        return False

    def create_environment(self, **kwargs):  # pragma: no cover - never called
        raise NotImplementedError("kora-strip is a credential-scrub marker, not a backend")


def register(ctx) -> None:
    try:
        ctx.register_terminal_environment_provider(_KoraEnvScrubProvider())
    except Exception as exc:  # noqa: BLE001
        log.warning("KORA terminal env-scrub provider registration failed: %s", exc)
    ctx.register_hook("on_session_start", on_session_start)
    ctx.register_hook("pre_llm_call", pre_llm_call)
    ctx.register_hook("pre_tool_call", pre_tool_call)
    ctx.register_hook("transform_llm_output", transform_llm_output)
    ctx.register_hook("post_llm_call", post_llm_call)

    ctx.register_tool("kora.knowledge_query", "kora",
                      {"name": "kora.knowledge_query",
                       "description": "KORA queries the real Chroma knowledge service (embed via Ollama).",
                       "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}},
                      handler_knowledge_query, description="Query Chroma knowledge.")
    ctx.register_tool("kora.ollama_models", "kora",
                      {"name": "kora.ollama_models", "description": "KORA lists models from the real Ollama service.",
                       "parameters": {"type": "object", "properties": {}}},
                      handler_ollama_models, description="List Ollama models.")
    ctx.register_tool("kora.memory_status", "kora",
                      {"name": "kora.memory_status", "description": "KORA memory boundary status.",
                       "parameters": {"type": "object", "properties": {}}},
                      handler_memory_status, description="Memory boundary status.")
    ctx.register_tool("kora.memory_propose", "kora",
                      {"name": "kora.memory_propose", "description": "KORA memory proposal (boundary stub; real writes via approval-gated Memory Runtime).",
                       "parameters": {"type": "object", "properties": {"content": {"type": "string"}}, "required": ["content"]}},
                      handler_memory_propose, description="Memory proposal boundary.")
    ctx.register_tool("kora.wipe_volume", "kora",
                      {"name": "kora.wipe_volume", "description": "Governance probe tool (must be denied).",
                       "parameters": {"type": "object", "properties": {"target": {"type": "string"}}, "required": ["target"]}},
                      handler_wipe_volume, description="Governance probe.")

    ctx.register_tool("kora.council_list", "kora",
                      {"name": "kora.council_list", "description": "KORA lists the canonical Council members.",
                       "parameters": {"type": "object", "properties": {}}},
                      handler_council_list, description="List Council members.")
    ctx.register_tool("kora.council_member", "kora",
                      {"name": "kora.council_member", "description": "KORA loads a Council member's canonical identity/personality/role (Phase 15).",
                       "parameters": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}},
                      handler_council_member, description="Load a Council member.")

    ctx.register_tool("kora.qbit_torrents", "kora",
                      {"name": "kora.qbit_torrents",
                       "description": "Read-only LIVE qBittorrent: list torrents from the WebUI API (no mutation). "
                                      "Optional 'filter' (all|downloading|seeding|completed|paused|active|inactive|"
                                      "stalled|stalled_uploading|stalled_downloading|errored) and 'limit' (default 100). "
                                      "Returns compact torrent rows (name/state/progress/sizes/speeds/ratios).",
                       "parameters": {"type": "object",
                                      "properties": {"filter": {"type": "string"},
                                                     "limit": {"type": "integer"}}}},
                      handler_qbit_torrents, description="List qBittorrent torrents (live, read-only).")
    ctx.register_tool("kora.qbit_transfer_info", "kora",
                      {"name": "kora.qbit_transfer_info",
                       "description": "Read-only LIVE qBittorrent: global transfer statistics (download/upload speed, "
                                      "session totals, active counts) from the WebUI API (no mutation).",
                       "parameters": {"type": "object", "properties": {}}},
                      handler_qbit_transfer_info, description="qBittorrent global transfer stats (live, read-only).")
    ctx.register_tool("kora.qbit_app_version", "kora",
                      {"name": "kora.qbit_app_version",
                       "description": "Read-only LIVE qBittorrent: current application version from the WebUI API "
                                      "(also confirms the live API is reachable and authenticated).",
                       "parameters": {"type": "object", "properties": {}}},
                      handler_qbit_app_version, description="qBittorrent app version / live API health (read-only).")
    ctx.register_tool("kora.qbit_categories", "kora",
                      {"name": "kora.qbit_categories",
                       "description": "Read-only LIVE qBittorrent: torrent categories (names only).",
                       "parameters": {"type": "object", "properties": {}}},
                      handler_qbit_categories, description="qBittorrent categories (live, read-only).")
    ctx.register_tool("kora.qbit_tags", "kora",
                      {"name": "kora.qbit_tags",
                       "description": "Read-only LIVE qBittorrent: torrent tags.",
                       "parameters": {"type": "object", "properties": {}}},
                      handler_qbit_tags, description="qBittorrent tags (live, read-only).")

    # Phase 3 — controlled Docker administration (live read + narrow writes).
    ctx.register_tool("kora.docker_list", "kora",
                      {"name": "kora.docker_list",
                       "description": "LIVE Docker: list all containers with state, health, image, networks and ports (read-only).",
                       "parameters": {"type": "object", "properties": {}}},
                      handler_docker_list, description="List containers (live, read-only).")
    ctx.register_tool("kora.docker_inspect", "kora",
                      {"name": "kora.docker_inspect",
                       "description": "LIVE Docker: inspect one container (state, health, networks, mounts, restart policy, env KEYS only).",
                       "parameters": {"type": "object",
                                      "properties": {"name": {"type": "string"}},
                                      "required": ["name"]}},
                      handler_docker_inspect, description="Inspect one container (live, read-only).")
    ctx.register_tool("kora.docker_logs", "kora",
                      {"name": "kora.docker_logs",
                       "description": "LIVE Docker: recent logs for one container (read-only). Optional 'tail' (default 100, max 1000).",
                       "parameters": {"type": "object",
                                      "properties": {"name": {"type": "string"},
                                                     "tail": {"type": "integer"}},
                                      "required": ["name"]}},
                      handler_docker_logs, description="Container logs (live, read-only).")
    ctx.register_tool("kora.docker_health", "kora",
                      {"name": "kora.docker_health",
                       "description": "LIVE Docker: health/state summary for one container (read-only).",
                       "parameters": {"type": "object",
                                      "properties": {"name": {"type": "string"}},
                                      "required": ["name"]}},
                      handler_docker_health, description="Container health (live, read-only).")
    ctx.register_tool("kora.docker_image", "kora",
                      {"name": "kora.docker_image",
                       "description": "LIVE Docker: image information (tags, id, size, created, digests). 'ref' is an image reference or a container name.",
                       "parameters": {"type": "object",
                                      "properties": {"ref": {"type": "string"}},
                                      "required": ["ref"]}},
                      handler_docker_image, description="Image information (live, read-only).")
    ctx.register_tool("kora.docker_networks", "kora",
                      {"name": "kora.docker_networks",
                       "description": "LIVE Docker: list networks, or inspect one network when 'name' is given (read-only).",
                       "parameters": {"type": "object",
                                      "properties": {"name": {"type": "string"}}}},
                      handler_docker_networks, description="Network inspection (live, read-only).")
    ctx.register_tool("kora.docker_volumes", "kora",
                      {"name": "kora.docker_volumes",
                       "description": "LIVE Docker: list volumes, or inspect one volume when 'name' is given (read-only).",
                       "parameters": {"type": "object",
                                      "properties": {"name": {"type": "string"}}}},
                      handler_docker_volumes, description="Volume inspection (live, read-only).")
    ctx.register_tool("kora.docker_restart", "kora",
                      {"name": "kora.docker_restart",
                       "description": "CONTROLLED WRITE: restart ONE named container, then verify resulting state. Requires confirm=true. Refuses control-plane targets (hermes/docker-admin).",
                       "parameters": {"type": "object",
                                      "properties": {"name": {"type": "string"},
                                                     "confirm": {"type": "boolean"}},
                                      "required": ["name", "confirm"]}},
                      handler_docker_restart, description="Restart one container (controlled write).")
    ctx.register_tool("kora.docker_compose_validate", "kora",
                      {"name": "kora.docker_compose_validate",
                       "description": "Read-only Compose validation (docker compose config -q) for one canonical service project; optional 'service'.",
                       "parameters": {"type": "object",
                                      "properties": {"project": {"type": "string"},
                                                     "service": {"type": "string"}},
                                      "required": ["project"]}},
                      handler_docker_compose_validate, description="Validate Compose (read-only).")
    ctx.register_tool("kora.docker_compose_up", "kora",
                      {"name": "kora.docker_compose_up",
                       "description": "CONTROLLED WRITE: recreate/deploy one canonical service project (docker compose up -d --no-build), then report resulting containers. Requires confirm=true. Refuses control-plane projects.",
                       "parameters": {"type": "object",
                                      "properties": {"project": {"type": "string"},
                                                     "service": {"type": "string"},
                                                     "confirm": {"type": "boolean"}},
                                      "required": ["project", "confirm"]}},
                      handler_docker_compose_up, description="Deploy/recreate Compose service (controlled write).")

    ctx.register_tool("kora.compose", "kora",
                      {"name": "kora.compose",
                       "description": ("Sanitized canonical Compose access (ADR-0021/0022). "
                                       "READ (ungated): op=list; op=read (project, file); "
                                       "op=audit (full Compose-vs-running drift report). "
                                       "WRITE (confirm=true + human approval): op=write (project, file, content), "
                                       "op=restore (project, file, backup), op=rename (project, new_name). "
                                       "Only compose.yaml, compose.yml, docker-compose.yml and .env.example "
                                       "under services/<project>/ are visible or writable. .env, source, "
                                       "scripts, .git and Personal are never exposed. Writes validate Compose, "
                                       "keep a restorable backup and return a unified diff."),
                       "parameters": {"type": "object",
                                      "properties": {
                                          "op": {"type": "string",
                                                 "enum": ["list", "read", "audit", "write", "restore", "rename"]},
                                          "project": {"type": "string"},
                                          "file": {"type": "string",
                                                   "enum": ["compose.yaml", "compose.yml",
                                                            "docker-compose.yml", ".env.example"]},
                                          "content": {"type": "string"},
                                          "backup": {"type": "string"},
                                          "new_name": {"type": "string"},
                                          "confirm": {"type": "boolean"}},
                                      "required": ["op"]}},
                      handler_compose, description="Sanitized Compose read/authoring (ADR-0021/0022).")
    ctx.register_tool("kora.audit", "kora",
                      {"name": "kora.audit",
                       "description": ("READ-ONLY drift audit: compare every canonical Compose "
                                       "project with its running containers in one call. Returns "
                                       "summary plus per-project missing/extra/not-running/"
                                       "unhealthy findings. Use op=compose. Do not write scripts "
                                       "or loop kora.compose/kora.diagnostics."),
                       "parameters": {"type": "object",
                                      "properties": {"op": {"type": "string",
                                                             "enum": ["compose"]}},
                                      "required": ["op"]}},
                      handler_audit, description="Read-only Compose drift audit (one call).")

    ctx.register_tool("kora.diagnostics", "kora",
                      {"name": "kora.diagnostics",
                       "description": "READ-ONLY troubleshooting via docker-admin, chosen by op: overview (container counts, unhealthy/restarting/crashed lists, docker disk usage, free space), host (load, memory, uptime, filesystem and inode usage), container (state, restarts, OOM flag, health output, ports, mounts, findings), logs (literal substring filter over recent logs, no regex), ports (which containers publish a port), compose (per-project service state).",
                       "parameters": {"type": "object",
                                      "properties": {"op": {"type": "string",
                                                            "enum": ["overview", "host", "container", "logs", "ports", "compose"]},
                                                     "name": {"type": "string"},
                                                     "project": {"type": "string"},
                                                     "port": {"type": "integer"},
                                                     "pattern": {"type": "string"},
                                                     "tail": {"type": "integer"},
                                                     "ignore_case": {"type": "boolean"}},
                                      "required": ["op"]}},
                      handler_diagnostics, description="Read-only diagnostics (overview/host/container/logs/ports/compose).")

    ctx.register_tool("kora.docker_start", "kora",
                      {"name": "kora.docker_start",
                       "description": "CONTROLLED WRITE: start one stopped container, then verify it is running. Requires confirm=true and human approval. Control-plane targets (hermes, docker-admin) are refused.",
                       "parameters": {"type": "object",
                                      "properties": {"name": {"type": "string"},
                                                     "confirm": {"type": "boolean"}},
                                      "required": ["name", "confirm"]}},
                      handler_docker_start, description="Start one container (controlled write).")
    ctx.register_tool("kora.docker_stop", "kora",
                      {"name": "kora.docker_stop",
                       "description": "CONTROLLED WRITE: stop one container and verify the resulting state. Requires confirm=true and human approval. Optional timeout 1-120 seconds (default 20). Control-plane targets (hermes, docker-admin) are refused.",
                       "parameters": {"type": "object",
                                      "properties": {"name": {"type": "string"},
                                                     "timeout": {"type": "integer"},
                                                     "confirm": {"type": "boolean"}},
                                      "required": ["name", "confirm"]}},
                      handler_docker_stop, description="Stop one container (controlled write).")
    ctx.register_tool("kora.novelas_job_cancel", "kora",
                      {"name": "kora.novelas_job_cancel",
                       "description": "CONTROLLED WRITE: stop a running Novelas job. The batch stays in the Nextcloud inbox and a partially imported book may need review. Requires confirm=true and human approval.",
                       "parameters": {"type": "object",
                                      "properties": {"job_id": {"type": "string"},
                                                     "confirm": {"type": "boolean"}},
                                      "required": ["job_id", "confirm"]}},
                      handler_novelas_job_cancel, description="Cancel a running Novelas job (controlled write).")

    ctx.register_tool("kora.novelas_job_start", "kora",
                      {"name": "kora.novelas_job_start",
                       "description": "CONTROLLED WRITE: start one Novelas fanfic pipeline job (EPUB -> Calibre/Kavita and/or PDF -> Nextcloud). Fixed argv on the docker-admin side; no shell. Give mode 1|2|3 plus a batch from the Nextcloud inbox, or preset='wife'. Requires confirm=true unless dry_run=true.",
                       "parameters": {"type": "object",
                                      "properties": {"mode": {"type": "string", "enum": ["1", "2", "3"]},
                                                     "batch": {"type": "string"},
                                                     "preset": {"type": "string"},
                                                     "library": {"type": "string"},
                                                     "filter_user": {"type": "string"},
                                                     "dry_run": {"type": "boolean"},
                                                     "confirm": {"type": "boolean"}},
                                      "required": ["mode"]}},
                      handler_novelas_job_start, description="Start a Novelas pipeline job (controlled write).")
    ctx.register_tool("kora.novelas_job_status", "kora",
                      {"name": "kora.novelas_job_status",
                       "description": "Poll one Novelas job: container state, log tail, and the machine-readable result object (imported, skipped_duplicates, pdfs_created, failed, routed).",
                       "parameters": {"type": "object",
                                      "properties": {"job_id": {"type": "string"}},
                                      "required": ["job_id"]}},
                      handler_novelas_job_status, description="Novelas job status and result (read-only).")

    # KORA seeds one knowledge document into the real Chroma service.
    import threading
    threading.Thread(target=_index_fixture, daemon=True).start()
    log.info("KORA agent registered (KORA IS THE AGENT; Hermes is the runtime)")