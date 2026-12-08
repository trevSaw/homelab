# KORA user profile — seed facts about Trevor

Curated from OpenCode conversation history (2026-08-05 → 2026-12-08).
`kora-memory-import.py seed-profile` posts the **Core** list (25 facts, one
per line) as Honcho conclusions; `--all` posts Core + Extended.

The Core list matches Honcho's default working-representation window
(`WORKING_REPRESENTATION_MAX_OBSERVATIONS = 25`), so seeding exactly 25 core
facts fills the injected block with stable, high-signal material. The peer
card (set via `set-card`) is injected separately and is not windowed.

## Core

- IDENTITY: The user is Trevor, usually called Trev; GitHub handle trevSaw; homelab Linux user fatherfrank; lives and works in Japan (JST).
- IDENTITY: Trevor works at Mujin (robotics) and previously at ClinImmune; background in IT infrastructure, automation, databases, and troubleshooting.
- RELATIONSHIP: Trevor's wife Tracy uses Open WebUI (qwen3:8b / gpt-oss:20b-cloud) but must never have access to KORA; KORA is Trevor-only and its memory is personal.
- HARDWARE: Main host "mocha" is Ubuntu 22.04, Intel i5-11400, 64 GB RAM, NVIDIA T400 4 GB, ZFS RAIDZ1 of 3x12 TB (~22 TB usable), Docker Compose.
- HARDWARE: Desktop is Ryzen 9 5900X + RTX 3080 10 GB + 32 GB DDR4; future target is a Framework Desktop with Ryzen AI Max+ 395 and 128 GB unified memory.
- NETWORK: Homelab domain is fatherfankscloud.uk; Traefik v3 is the only reverse proxy, using wildcard Let's Encrypt certs via Cloudflare DNS-01 and no published host ports.
- NETWORK: Technitium DNS runs with split-horizon answers (LAN vs Tailscale); Pi-hole is retired and must not be restored.
- NETWORK: Services stay LAN- and Tailscale-only; no public exposure and no public Cloudflare DNS records for private services.
- STORAGE: Persistent config in /mnt/monarch/appdata, vault data under /mnt/monarch, media under /hive, Ollama models in /hive/ollama; he dislikes inventing new paths.
- REPO: ~/projects/homelab is the source of truth; layout is services/<service>/{compose.yaml,.env.example,README.md,Versions.md} plus Documentation and ADRs.
- SERVICES: Runs Jellyfin, Sonarr, Radarr, Bazarr, Prowlarr, Jellyseerr, qBittorrent, NZBGet, Kavita, Audiobookshelf, Chaptarr, and Home Assistant (Docker + HACS).
- MEDIA: Downloads go through Windscribe WireGuard in a shared hotio netns; torrents seed ~2 weeks; NZB is preferred first, then iptorrents.
- PERSONAL: Heavy Obsidian user with work and personal vaults synced via self-hosted LiveSync on CouchDB; reads manga/manhwa/webtoons and wants offline iPhone reading.
- AI STACK: Main project is "Brainiac"; KORA (Knowledge-Oriented Response Assistant) is its assistant persona: Open WebUI -> Hermes v0.17.0 -> KORA -> Ollama + Honcho (memory) + Chroma (knowledge) + Graphify + MCP.
- AI STACK: KORA chat model is gpt-oss:20b-cloud; qwen3:8b is superseded (failed structured tool calls, slow); heavy coding goes to OpenCode Go deepseek-v4-flash.
- AI STACK: The standalone KORA Runtime is retired; recreating it or any parallel orchestration/runtime layer is prohibited.
- ENGINEERING: Strongly prefers native, upstream-supported configuration over custom code; forbids new bridges, adapters, proxies, wrappers, or extra runtimes/MCP servers.
- ENGINEERING: Pins exact versions and rejects "latest"; expects healthchecks, resource limits, and log rotation (10m x 3) where sensible.
- SECURITY: No Docker socket in agent containers; Docker writes only via the docker-admin boundary; destructive operations blocked; default-deny allowlists.
- SECURITY: Secrets live only in gitignored .env files with placeholders in .env.example; never in compose, docs, logs, diffs, model output, or chat.
- WORKFLOW: Read-only investigation -> written plan -> explicit approval -> implement -> verify -> report; he approves each phase and expects the agent to STOP at boundaries.
- WORKFLOW: Backups, a git checkpoint, and a documented rollback path are required before consequential changes; minimal reversible diffs; no unrelated cleanup.
- EVIDENCE: Success is never inferred from exit code 0, config, or container health; he wants real end-to-end checks, PASS/FAIL/BLOCKED labels, and "tool failure is not system absence".
- DATA SAFETY: Never deletes, moves, or dedupes files without a recoverable copy and explicit approval; never resets volumes, Chroma, memory, or knowledge stores.
- STYLE: Writes terse, lowercase, typo-heavy messages ("approved", "continue") but also long structured prompts with ALL-CAPS headings and ASCII diagrams; wants the concrete next step and the reasoning behind it.

## Extended

- PERSONAL: Trevor is a fan of GraphicAudio dramatized audiobooks, especially Pierce Brown's Red Rising saga, and cares about correct part/track ordering.
- PERSONAL: Trevor pauses homelab AI work when Tracy is using Ollama or Open WebUI and avoids monopolizing shared inference.
- HARDWARE: Trevor also owns a ZimaBlade running CasaOS, which used to host Pi-hole before the DNS migration.
- NETWORK: Trevor wants one hostname and one certificate per service, working identically from LAN, Tailscale, and WAN.
- NETWORK: The ollama_ollama-net Docker network is shared infrastructure that must not be deleted casually.
- SERVICES: Arr-stack logins are consolidated into one shared account in Bitwarden, with Authentik SSO planned as the long-term login model.
- MEDIA: The media library uses three top-level groups: Anime under tv/anime_series, non-anime TV, and Movies.
- MEMORY MODEL: Distinguishes knowledge ("what exists"), memory ("what KORA remembers"), and tools ("what is true now") with no automatic promotion between them.
- MEMORY MODEL: Considers KORA/Council identity, personality, and relationship text canonical and never to be deleted or rewritten during code cleanup.
- ROADMAP: The Council of agents (NOVA, IRIS, TALIA, SOLA, LUMA, ALUMA, NOMA) exists in the repo but Phase 15 is paused until an explicit "Resume Phase 15".
- ROADMAP: Long-term goal is a proactive KORA covering calendar, email, tasks, server health, and briefings, with useful signals only and no notification spam.
- PRIVACY: Never stores passwords, API keys, or credentials in AI memory; tests use harmless preferences.
- PRIVACY: Uses Open WebUI's native permissions, groups, and model-access controls rather than custom auth, proxies, or identity services.
- ENGINEERING: States "we are explicitly trying to REMOVE architecture, not add architecture"; wants the smallest compatible change and reuse of existing abstractions.
- ENGINEERING: Never forks or patches Hermes; pins exact upstream versions and documents the version used.
- ENGINEERING: Refuses to mount the canonical repo or .env files into agent containers (a past audit leaked ~27 .env files into an agent container).
- ENGINEERING: Distinguishes /opt/data/homelab-repo (canonical, read-only) from /opt/data/homelab-workspace (writable copy) in Hermes.
- ENGINEERING: Works in numbered phases with rigid boundaries, never invents phase numbers, and expects superseded work marked retired rather than erased.
- ENGINEERING: Prefers read-only/report-only automation defaults with --apply requiring an explicit --confirm.
- ENGINEERING: Git discipline is conventional commit messages, one clean commit per phase, per-phase branches, never force-push, and push only when asked.
- ENGINEERING: Reports should be concise (summary, files changed, tests, validation evidence, known limitations, rollback, GO/CONDITIONAL GO/NO-GO); dislikes giant architecture docs.
- ENGINEERING: Intolerant of documentation drift and stale terminology; wants historical records to stay historically accurate.
- ENGINEERING: Prefers hardware-agnostic, portable architecture; cost- and hardware-constrained; rejects enterprise-grade recommendations that do not fit.
- ENGINEERING: Decision priorities are correctness, simplicity, maintainability, reliability, data ownership, security, performance: "useful simplicity".
- WORKFLOW: Prefers "STOP and report" over guessing when state is ambiguous or a deletion could be destructive.
- WORKFLOW: Runs sudo steps himself and wants explicit gates for destructive, irreversible, privileged, or ambiguous actions.
- EVIDENCE: Requires facts to be labelled (CONFIRMED_UPSTREAM, HOMELAB_FACT, PROPOSED_DECISION, MODEL_INFERENCE, CONFLICTING, UNRESOLVED) and bans placeholders in production plans.
- EVIDENCE: Believes model memory is never evidence and unverified items belong in UNRESOLVED QUESTIONS.
- STYLE: Dislikes repeated questions, lost context, and proposals that contradict earlier decisions; expects prior decisions acknowledged and reused.
- STYLE: Dislikes giant test frameworks and wants small, targeted, real end-to-end tests.
- STYLE: Sometimes asks for "explain it like I am 12" explanations, analogies, and a confidence rating per claim.
- STYLE: Dislikes dashboards being redesigned, unrelated integrations installed, and Traefik/DNS/Cloudflare changed as a shortcut.
- STYLE: Values honesty about limitations and blockers over optimistic completion claims.
- STYLE: Uses emoji status markers (✅ 🟡 🔵 ❌ 🟢 ⚪) to separate implemented, partial, planned, and legacy work.
- AI STACK: Firmly separates model provider from execution harness: Hermes owns tools, terminal, files, MCP, and delegation; OpenCode Go is only model intelligence.
- AI STACK: Automation tooling of choice is Ansible, Semaphore UI, Docker Compose, shell scripting, ZFS, and Synology backups.
- AI STACK: Planned integrations of interest are email, calendar, Discord, Obsidian, Home Assistant, infrastructure monitoring, and MCP servers like Context7.
- AI STACK: Wants KORA to eventually work like OpenCode for homelab deployment: inspect repo -> retrieve governance -> plan -> approval -> edit -> validate.
- AI STACK: Keeps explainability out-of-band as a structured record rather than adding fields to OpenAI-compatible responses.
