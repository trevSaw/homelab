# Hermes — Image Versions (Phase 22)

| Component | Image / Tag | Notes |
| --- | --- | --- |
| Hermes Agent | `nousresearch/hermes-agent@sha256:6bece0644e29a347e5ae17db43c36938c86f171c6f5e0cef18aa2075d331f3a3` | **v0.21.4 (2026.9.21)** · upstream `d337b736` · digest-pinned |
| KORA plugin | `services/hermes/plugin/kora/` (runtime `/opt/data/plugins/kora`, `plugin.yaml` v0.6.6) | v0.6.6 returns the audit `report_text` verbatim; v0.6.5 tightens audit remediation guidance; v0.6.4 adds `kora.audit op=compose` (one-call read-only drift audit, ADR-0021 amendment); v0.6.3 suppresses the plan-evidence warning for verbatim `kora.compose` reads/lists; v0.6.2 adds TOOL ROUTING; v0.6.1 adds the file-tool guard; v0.6.0 adds `kora.compose` (ADR-0021/0022) |
| docker-admin | `homelab/docker-admin:1.5.2` | Sanitized Compose read projection + approval-gated authoring + one-call drift audit (ADR-0021/0022) |
| Discord platform (native) | `plugins/platforms/discord/` (in-image); `discord.py 2.7.1` | Phase 4 transport; enabled by `DISCORD_BOT_TOKEN`; `platform_toolsets.discord` = api_server parity |

**Upgrade rationale (Phase 22):** Hermes ≥ v0.21.1 is required for OpenCode Go
(`x-opencode-session` header, PR #101864). v0.21.4 is the current stable
release containing it.

Last reviewed: 2026-11-04