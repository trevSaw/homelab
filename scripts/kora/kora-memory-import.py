#!/usr/bin/env python3
"""Import OpenCode conversation history and a curated profile into KORA's Honcho memory.

Subcommands
-----------
  export          Read ~/.local/share/opencode/opencode.db (read-only) and write
                  <data-dir>/opencode-history.jsonl.
  import-history  Post user messages into the Honcho session 'opencode-history',
                  batched (default 10 messages / 24k chars per post) so the
                  deriver runs ~1 task per post instead of per message.
  seed-profile    Post curated facts from profile.md as conclusions about the
                  user (observer=user, observed=user = the self-representation
                  Hermes injects). Core list by default, --all for everything.
  set-card        Replace the user peer card with the Core profile facts.
  status          Print Honcho queue progress and a representation preview.

Why batching: Honcho creates one deriver task per message. On the homelab's
qwen3:8b (~6 tok/s) that is 2-4 min per task, so 330 raw messages would cost
11-22 h of GPU. Batched, the same content costs ~2-3 h.

Run inside the Honcho network (recommended):
  docker run --rm --network ollama_ollama-net -v ~/.cache/kora-import:/data \\
    --entrypoint python honcho-api:latest /scripts/kora-memory-import.py status

Or from the host against the Traefik endpoint:
  KORA_HONCHO_BASE=https://honcho.fatherfankscloud.uk scripts/kora/kora-memory-import.py status

Env
---
  KORA_HONCHO_BASE   API base (default http://honcho-api:8000)
  KORA_WORKSPACE     Honcho workspace (default kora)
  KORA_USER_PEER     user peer id (default user)
  KORA_AI_PEER       ai peer id (default kora)
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

BASE = os.environ.get("KORA_HONCHO_BASE", "http://honcho-api:8000").rstrip("/")
WORKSPACE = os.environ.get("KORA_WORKSPACE", "kora")
USER_PEER = os.environ.get("KORA_USER_PEER", "user")
AI_PEER = os.environ.get("KORA_AI_PEER", "kora")

DEFAULT_DATA_DIR = Path(os.environ.get("KORA_IMPORT_DIR", "/tmp/opencode/kora-import"))
DEFAULT_DB = Path.home() / ".local/share/opencode/opencode.db"
SESSION = "opencode-history"
MSGS_PER_POST = 10
MAX_POST_CHARS = 24000
ASSISTANT_MAX = 1500
MIN_USER_CHARS = 15


# --------------------------------------------------------------------------- http
def call(method: str, path: str, body: dict | None = None, timeout: int = 180):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, headers={"Content-Type": "application/json"}, method=method
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()[:400]


# ------------------------------------------------------------------------- profile
def read_profile(path: Path) -> tuple[list[str], list[str]]:
    """Return (core, extended) bullet lists from profile.md."""
    core: list[str] = []
    extended: list[str] = []
    section = None
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line.startswith("## "):
            section = line[3:].strip().lower()
            continue
        if not line.startswith("- ") or section not in ("core", "extended"):
            continue
        fact = line[2:].strip()
        (core if section == "core" else extended).append(fact)
    return core, extended


# -------------------------------------------------------------------------- export
def cmd_export(args) -> int:
    db, out = Path(args.db), Path(args.data_dir) / "opencode-history.jsonl"
    if not db.exists():
        print(f"database not found: {db}", file=sys.stderr)
        return 1
    out.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    rows = con.execute(
        "SELECT m.session_id, m.time_created, m.data, p.data "
        "FROM message m JOIN part p ON p.message_id = m.id "
        "ORDER BY m.session_id, m.time_created, p.id"
    ).fetchall()
    titles = dict(con.execute("SELECT id, title FROM session").fetchall())

    counts = {"user": 0, "assistant": 0}
    with out.open("w", encoding="utf-8") as fh:
        for sid, created_ms, mdata, pdata in rows:
            if not pdata:
                continue
            try:
                msg, part = json.loads(mdata), json.loads(pdata)
            except json.JSONDecodeError:
                continue
            role = msg.get("role")
            if part.get("type") != "text" or role not in counts:
                continue
            text = (part.get("text") or "").strip()
            if not text or (role == "user" and len(text) < MIN_USER_CHARS):
                continue
            if role == "assistant" and len(text) > ASSISTANT_MAX:
                text = text[:ASSISTANT_MAX] + " [...truncated]"
            fh.write(json.dumps({
                "session": sid,
                "session_title": titles.get(sid, ""),
                "ts": datetime.fromtimestamp(created_ms / 1000, tz=timezone.utc).isoformat(),
                "role": role,
                "text": text,
            }, ensure_ascii=False) + "\n")
            counts[role] += 1
    print(f"wrote {out} user={counts['user']} assistant={counts['assistant']}")
    return 0


# ------------------------------------------------------------------------ history
def load_user_messages(path: Path) -> list[dict]:
    recs = [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]
    return sorted((r for r in recs if r["role"] == "user"), key=lambda r: (r["ts"], r["session"]))


def build_posts(msgs: list[dict], per_post: int, max_chars: int) -> list[list[str]]:
    posts, cur = [], []
    for m in msgs:
        block = f"[{m['ts'][:10]} | {m['session_title'] or m['session']}]\n{m['text'].strip()}\n"
        if cur and (len(cur) >= per_post or sum(map(len, cur)) + len(block) > max_chars):
            posts.append(cur)
            cur = []
        cur.append(block)
    if cur:
        posts.append(cur)
    return posts


def cmd_import_history(args) -> int:
    src = Path(args.data_dir) / "opencode-history.jsonl"
    msgs = load_user_messages(src)[args.skip:]
    posts = build_posts(msgs, args.msgs_per_post, args.max_chars)
    print(f"{len(msgs)} messages -> {len(posts)} posts (base {BASE})")
    if args.dry_run:
        for p in posts[:3]:
            print(f"  {len(''.join(p))} chars, starts {p[0][:70]!r}")
        return 0

    st, _ = call("POST", f"/v3/workspaces/{WORKSPACE}/sessions", {
        "id": SESSION,
        "peers": {USER_PEER: {"observe_me": True}, AI_PEER: {"observe_me": False}},
        "metadata": {"source": "opencode-history", "imported": True},
    })
    if st not in (200, 201, 409):
        print(f"session create failed: {st} {_}", file=sys.stderr)
        return 1
    if st == 409:
        print("session already exists; appending")

    sent = 0
    for i, post in enumerate(posts, 1):
        st, resp = call("POST", f"/v3/workspaces/{WORKSPACE}/sessions/{SESSION}/messages", {
            "messages": [{"peer_id": USER_PEER, "content": "".join(post)[:args.max_chars]}]
        })
        if st not in (200, 201):
            print(f"post {i} failed: {st} {resp}", file=sys.stderr)
            return 1
        sent += 1
        if args.verbose:
            print(f"  {sent}/{len(posts)} ({len(post)} msgs)")
    print(f"queued {sent} posts for derivation")
    return 0


# ------------------------------------------------------------------------- seeding
def cmd_seed_profile(args) -> int:
    core, extended = read_profile(Path(args.profile))
    facts = core + (extended if args.all else [])
    if args.limit:
        facts = facts[: args.limit]
    print(f"seeding {len(facts)} facts (base {BASE})")
    if args.dry_run:
        for f in facts[:5]:
            print("  -", f[:100])
        return 0

    for i in range(0, len(facts), 100):
        batch = facts[i : i + 100]
        st, resp = call("POST", f"/v3/workspaces/{WORKSPACE}/conclusions", {
            "conclusions": [
                {"content": f, "observer_id": USER_PEER, "observed_id": USER_PEER}
                for f in batch
            ]
        })
        if st not in (200, 201):
            print(f"batch at {i} failed: {st} {resp}", file=sys.stderr)
            return 1
        print(f"  {min(i + 100, len(facts))}/{len(facts)}")
    print("done")
    return 0


def cmd_set_card(args) -> int:
    core, _ = read_profile(Path(args.profile))
    card = core
    if args.limit:
        card = card[: args.limit]
    print(f"setting peer card with {len(card)} entries (base {BASE})")
    if args.dry_run:
        for c in card[:3]:
            print("  -", c[:100])
        return 0
    req = urllib.request.Request(
        f"{BASE}/v3/workspaces/{WORKSPACE}/peers/{USER_PEER}/card",
        data=json.dumps({"peer_card": card}).encode(),
        headers={"Content-Type": "application/json"},
        method="PUT",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            print("status", r.status)
    except urllib.error.HTTPError as e:
        print("failed:", e.code, e.read().decode()[:200], file=sys.stderr)
        return 1
    return 0


# -------------------------------------------------------------------------- status
def cmd_status(args) -> int:
    st, q = call("GET", f"/v3/workspaces/{WORKSPACE}/queue/status")
    if st != 200:
        print(f"queue status failed: {st} {q}", file=sys.stderr)
        return 1
    print(f"queue: pending={q['pending_work_units']} "
          f"in_progress={q['in_progress_work_units']} "
          f"completed={q['completed_work_units']} total={q['total_work_units']}")

    st, r = call("POST", f"/v3/workspaces/{WORKSPACE}/peers/{USER_PEER}/representation", {})
    if st == 200:
        rep = r["representation"]
        print(f"representation: {len(rep)} chars, "
              f"{len([l for l in rep.splitlines() if l.strip().startswith('[')])} observations")
        if args.show:
            print(rep[: args.show])
    else:
        print(f"representation failed: {st} {r}", file=sys.stderr)
        return 1

    try:
        with urllib.request.urlopen(
            f"{BASE}/v3/workspaces/{WORKSPACE}/peers/{USER_PEER}/card", timeout=30
        ) as resp:
            card = json.load(resp).get("peer_card") or []
        print(f"card: {len(card)} entries")
    except Exception as e:  # noqa: BLE001 - status is best effort
        print(f"card: unavailable ({e})")
    return 0


# ---------------------------------------------------------------------------- main
def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data-dir", default=str(DEFAULT_DATA_DIR),
                    help=f"work directory for exports (default {DEFAULT_DATA_DIR})")
    ap.add_argument("--profile", default=str(Path(__file__).with_name("profile.md")),
                    help="profile.md path (default next to this script)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("export", help="export OpenCode history to JSONL")
    p.add_argument("--db", default=str(DEFAULT_DB))
    p.set_defaults(func=cmd_export)

    p = sub.add_parser("import-history", help="post batched user messages to Honcho")
    p.add_argument("--skip", type=int, default=0, help="skip the first N messages (already imported)")
    p.add_argument("--msgs-per-post", type=int, default=MSGS_PER_POST)
    p.add_argument("--max-chars", type=int, default=MAX_POST_CHARS)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("-v", "--verbose", action="store_true")
    p.set_defaults(func=cmd_import_history)

    p = sub.add_parser("seed-profile", help="post curated facts as conclusions")
    p.add_argument("--all", action="store_true", help="include the Extended section")
    p.add_argument("--limit", type=int, default=0, help="cap the number of facts")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_seed_profile)

    p = sub.add_parser("set-card", help="replace the user peer card")
    p.add_argument("--limit", type=int, default=0)
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_set_card)

    p = sub.add_parser("status", help="queue + representation summary")
    p.add_argument("--show", type=int, default=0, help="print N chars of the representation")
    p.set_defaults(func=cmd_status)

    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
