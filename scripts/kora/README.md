# KORA memory import

Bring OpenCode conversation history and a curated profile into KORA's Honcho
memory (`workspace=kora`, peers `user`/`kora`) so KORA starts a conversation
already knowing Trevor's setup, preferences, and rules.

```text
OpenCode SQLite  ──export──>  opencode-history.jsonl  ──import──>  Honcho session
profile.md                                                  ──seed──>  conclusions
profile.md                                                  ──card──>  peer card
```

## What goes where

| Target | Written by | Injected into KORA? |
|---|---|---|
| Peer card (`user`) | `set-card` | Yes, every turn (stable, not windowed) |
| Conclusions (`observer=user`) | `seed-profile` | Yes, newest 25 by default |
| Session `opencode-history` | `import-history` | Via deriver-generated observations |

Honcho's default working-representation window is 25 observations
(`DERIVER.WORKING_REPRESENTATION_MAX_OBSERVATIONS`). `profile.md` therefore has
a **Core** list of exactly 25 facts plus an **Extended** list for search.

## Quick start

```sh
# 1. Export history (host, read-only on opencode.db)
python3 scripts/kora/kora-memory-import.py export

# 2. Set the stable profile and seed the 25 core facts
KORA_HONCHO_BASE=https://honcho.fatherfankscloud.uk \
  python3 scripts/kora/kora-memory-import.py set-card
KORA_HONCHO_BASE=https://honcho.fatherfankscloud.uk \
  python3 scripts/kora/kora-memory-import.py seed-profile

# 3. Import history, batched to limit deriver tasks
KORA_HONCHO_BASE=https://honcho.fatherfankscloud.uk \
  python3 scripts/kora/kora-memory-import.py import-history --dry-run
python3 scripts/kora/kora-memory-import.py import-history --skip 0

# 4. Watch progress
python3 scripts/kora/kora-memory-import.py status --show 800
```

Inside the Honcho network instead of HTTPS:

```sh
docker run --rm --network ollama_ollama-net \
  -v /tmp/opencode/kora-import:/data \
  -v "$PWD/scripts/kora:/scripts" \
  --entrypoint python honcho-api:latest \
  /scripts/kora-memory-import.py status
```

`--data-dir` (or `KORA_IMPORT_DIR`) defaults to `/tmp/opencode/kora-import`.

## Cost note

Honcho creates one deriver task per message. The homelab deriver runs
`qwen3:8b` at roughly 6 tok/s, so a task takes 2–4 minutes:

- 330 raw messages (one task each) = 11–22 h of GPU
- 330 messages batched 10-per-post (~80 tasks) = 2–3 h

Use `--dry-run` to see the post count before committing. The deriver queue is
shared with live KORA chat; imports pause naturally when Ollama is busy.

## Scope caveat

Conclusions must be written with `observer=user, observed=user`. That is the
**self-representation** Hermes injects (`peerName: user`). Facts written as
`observer=kora` land in a different scope and never reach the prompt.

## Files

- `kora-memory-import.py` — all subcommands (`export`, `import-history`,
  `seed-profile`, `set-card`, `status`).
- `profile.md` — curated profile; edit this to change what KORA learns.
