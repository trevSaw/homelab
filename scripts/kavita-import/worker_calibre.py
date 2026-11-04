#!/usr/bin/env python3
"""Calibre worker: adds EPUBs, writes metadata, exports EPUBs.

Runs inside the linuxserver/calibre container. Reads a job JSON, writes a
result JSON. No third-party dependencies.

Job format:
{
  "library": "/books",
  "export": "/export",
  "template": "{series}/{title} - {authors} [{id}]",
  "add": ["/import/a.epub", ...],
  "metadata": [
    {"title": "...", "author": "...", "tags": ["..."], "series": "...", "index": 1.0}
  ]
}
"""
import json
import os
import re
import sqlite3
import subprocess
import sys


def run(cmd):
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    return p.returncode, p.stdout


def norm(value):
    return re.sub(r"[^a-z0-9]+", "", (value or "").casefold())


def load_index(db_path):
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    rows = con.execute(
        """
        select b.id, b.title, a.name
        from books b
        join books_authors_link l on l.book = b.id
        join authors a on a.id = l.author
        """
    ).fetchall()
    con.close()
    by_pair = {}
    for bid, title, author in rows:
        by_pair.setdefault((norm(title), norm(author)), bid)
    return by_pair


def find_export_map(export_root):
    """Map calibre book id -> exported EPUB path (single walk)."""
    mapping = {}
    pattern = re.compile(r"\[(\d+)\]\.epub$")
    for dirpath, _dirnames, filenames in os.walk(export_root):
        for name in filenames:
            match = pattern.search(name)
            if match:
                mapping[int(match.group(1))] = os.path.join(dirpath, name)
    return mapping


def main():
    job = json.load(open(sys.argv[1], encoding="utf-8"))
    library = job["library"]
    export_root = job["export"]
    result = {"added": [], "add_output": "", "records": [], "errors": []}

    if job.get("add"):
        cmd = ["calibredb", "add", "--library-path", library] + job["add"]
        rc, out = run(cmd)
        result["add_output"] = out[-4000:]
        if rc != 0:
            result["errors"].append("calibredb add exited %d" % rc)

    index = load_index(os.path.join(library, "metadata.db"))

    ids = []
    for rec in job.get("metadata", []):
        book_id = index.get((norm(rec["title"]), norm(rec["author"])))
        rec["id"] = book_id
        if book_id is None:
            result["errors"].append(f"not found in calibre: {rec['title']} / {rec['author']}")
            result["records"].append({**rec, "status": "missing"})
            continue

        fields = [
            "tags:" + ",".join(rec.get("tags") or []),
            "series:" + (rec.get("series") or rec["title"]),
            "series_index:" + str(rec.get("index") or "1.0"),
        ]
        cmd = ["calibredb", "set_metadata", "--library-path", library, str(book_id)]
        for field in fields:
            cmd += ["--field", field]
        rc, out = run(cmd)
        rec["status"] = "ok" if rc == 0 else "metadata-failed"
        rec["metadata_output"] = out[-1500:]
        if rc != 0:
            result["errors"].append(f"set_metadata failed for id {book_id}: {out[-500:]}")
        ids.append(book_id)
        result["records"].append(rec)

    if ids:
        id_arg = ",".join(str(i) for i in ids)
        cmd = [
            "calibredb", "export", "--library-path", library,
            "--to-dir", export_root, "--template", job["template"],
            "--formats", "epub", id_arg,
        ]
        rc, out = run(cmd)
        result["export_rc"] = rc
        result["export_output"] = out[-3000:]
        if rc != 0:
            result["errors"].append(f"export exited {rc}")
        exported = find_export_map(export_root)
        for rec in result["records"]:
            if rec.get("id") is None:
                continue
            rec["exported"] = exported.get(rec["id"])

    with open(job["result"], "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=2)

    ok = sum(1 for r in result["records"] if r.get("status") == "ok")
    print(f"CALIBRE DONE ok={ok} total={len(result['records'])} errors={len(result['errors'])}")
    for err in result["errors"]:
        print("ERROR:", err)
    return 0 if not result["errors"] else 1


if __name__ == "__main__":
    sys.exit(main())
