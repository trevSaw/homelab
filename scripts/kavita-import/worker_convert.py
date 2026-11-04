#!/usr/bin/env python3
"""PDF worker: converts EPUBs to A4 PDFs and writes metadata.

Runs inside the linuxserver/calibre container.

Job format:
{
  "items": [
    {
      "epub": "/fanfic/.../book.epub",
      "pdf": "/work/pdf/Series/book.pdf",
      "title": "...",
      "authors": "...",
      "series": "...",
      "index": "1.0",
      "summary": "...",
      "language": "en"
    }
  ],
  "force": false,
  "result": "/work/convert-result.json"
}
"""
import json
import os
import subprocess
import sys
import time


def run(cmd):
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    return p.returncode, p.stdout


def main():
    job = json.load(open(sys.argv[1], encoding="utf-8"))
    items = job["items"]
    force = bool(job.get("force"))
    results = []
    failures = 0

    for position, item in enumerate(items, 1):
        epub = item["epub"]
        pdf = item["pdf"]
        os.makedirs(os.path.dirname(pdf), exist_ok=True)
        record = dict(item, status="pending")
        print(f"[{position}/{len(items)}] {os.path.basename(epub)}", flush=True)

        if os.path.exists(pdf) and os.path.getsize(pdf) > 0 and not force:
            record["status"] = "skipped-existing"
        else:
            started = time.time()
            rc, out = run([
                "ebook-convert", epub, pdf,
                "--paper-size", "a4",
                "--pdf-page-numbers",
            ])
            record["seconds"] = round(time.time() - started, 1)
            if rc != 0 or not os.path.exists(pdf) or os.path.getsize(pdf) == 0:
                record["status"] = "convert-failed"
                record["error"] = out[-2000:]
                failures += 1
            else:
                meta_cmd = [
                    "ebook-meta", pdf,
                    "--title", item.get("title") or "",
                    "--authors", item.get("authors") or "",
                    "--series", item.get("series") or item.get("title") or "",
                    "--index", str(item.get("index") or "1.0"),
                    "--comments", item.get("summary") or "",
                    "--language", item.get("language") or "en",
                ]
                mrc, mout = run(meta_cmd)
                record["status"] = "ok" if mrc == 0 else "ok-metadata-warn"
                record["metadata_output"] = mout[-500:]

        results.append(record)
        print(f"  -> {record['status']}", flush=True)
        with open(job["result"], "w", encoding="utf-8") as fh:
            json.dump(results, fh, ensure_ascii=False, indent=2)

    ok = sum(1 for r in results if r["status"] in ("ok", "ok-metadata-warn"))
    skipped = sum(1 for r in results if r["status"] == "skipped-existing")
    print(f"PDF DONE ok={ok} skipped={skipped} failed={failures} total={len(results)}")
    return 0 if failures == 0 else 2


if __name__ == "__main__":
    sys.exit(main())
