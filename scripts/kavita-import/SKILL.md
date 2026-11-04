---
name: novelas-import
description: 'Import AO3/EPUB fanfic into Calibre + Kavita and/or convert to A4 PDFs filed in Nextcloud. Ask the user for mode 1 (Kavita import only), 2 (PDF only) or 3 (both), then run the Novelas pipeline. Covers inbox batches, tagging, dedupe, parent folders, Crossovers, wife mode, and verification.'
license: MIT
metadata:
  tags: "Kavita, Calibre, EPUB, PDF, Nextcloud, fanfic, novelas, import"
  category: "media"
---

# Novelas import

Takes a folder, or a `.zip`, of EPUBs and either imports them into Kavita (via
Calibre) or turns them into PDFs in Nextcloud, or both.

The user drops batches in Nextcloud `Kavita/imports`. Everything else is
questions and verification. Do not rewrite the pipeline ad hoc.

- Script: `/home/fatherfrank/projects/homelab/scripts/kavita-import/novelas.py`
- Docs: `/home/fatherfrank/projects/homelab/scripts/kavita-import/README.md`

Each finished job posts one summary message to the Discord channel configured in
`services/docker-admin/.env` (`NOVELAS_NOTIFY_WEBHOOK`), so the user often sees
the result before you report it. That message is a convenience, not proof: still
read the job's `result` object and require `ok: true`.

## Where it runs

The pipeline needs the homelab Docker socket: it starts the Calibre container,
runs `docker exec` against Nextcloud, and calls the Kavita API.

Choose the path that matches your runtime:

1. **KORA (Hermes / Discord)** — use `kora.novelas_job_start` then
   `kora.novelas_job_status`. This is the normal path for chat requests.
2. **OpenCode / host shell** — run the CLI directly (below).
3. **Any container without the socket** — do not improvise. Hand the exact
   command to OpenCode on the host, or ask the user to run it.

Never claim an import or PDF exists before a job reports ok.

## Step 1 — Ask the mode

Ask, do not guess:

| Choice | Meaning | Needs a batch? |
| --- | --- | --- |
| 1 | Import EPUBs into Kavita only | Yes |
| 2 | Create PDFs only | No (scans the export folder) |
| 3 | Both: import, then PDF | Yes |

If the user already said a mode, skip the question.

**Wife mode** (`--preset wife`): Crazytchic's Smart Filters, Novelas library,
mode 3, newest `wife-*` batch, no questions. Only use it when the user says
"wife mode" or similar. It still refuses if no eligible batch exists.

## Step 2 — Show the batches

Run `novelas.py inbox` (or `kora.novelas_job_start` with `dry_run`). Show the
name, EPUB count, and age. Do not invent a batch name: pick from the listing or
ask.

## Step 3 — Ask about library and tag user

- Library: `novelas.py libraries` — default `Novelas` (id 6). Other libraries
  exist (Manga, Comics, Books, Uchiyomi); ask only if the request is ambiguous.
- Tag/show user: `novelas.py users` — normally `Crazytchic` (43 Smart Filters,
  and the only library her account can see is Novelas). Her filters define where
  PDFs get filed. A second filter owner appears automatically if one is added.

If the chosen library is not in that user's account, the run refuses. Report
that plainly instead of switching libraries on your own.

## Step 4 — Dry run, then confirm

Always preview before a real import:

```sh
./novelas.py run --mode <MODE> --batch "<BATCH>" --dry-run
```

Report: EPUBs staged, duplicates skipped, books to import, PDFs to create, and a
sample destination path. If everything is a duplicate, stop and say so.

Then run for real (add `--yes` to skip the CLI prompt):

```sh
./novelas.py run --mode <MODE> --batch "<BATCH>" --yes
```

KORA tool equivalent: `kora.novelas_job_start` with `mode`, `batch`,
`dry_run`, then again with `confirm: true`. A real run then waits for the user's
approval prompt in Discord (once / session / always / deny, 10-minute window);
a dry run does not. Never treat a timeout or a denial as a start.

A typical 15-book run takes 3–20 minutes depending on mode (Kavita scan plus PDF
conversion). It runs as a job; poll `kora.novelas_job_status` rather than
blocking. A second concurrent run is blocked by a lock file.

## Step 5 — Report

Read the result object, not the prose. Judge success only on `ok: true`.

```
imported            books added to Calibre/Kavita
skipped_duplicates  already present (hash or title+author)
pdfs_created        new PDFs in Nextcloud
failed              conversions that failed
routed.Other        files whose tags matched no show filter
routed.Crossovers   files with two unrelated parent fandoms
```

Always name the files routed to `Other` (max 5, then a count). Silent
mis-routing is the main failure mode of an unattended import.

Also report the run report path (`_archive/<timestamp>-modeN/report.txt`) and
check `./novelas.py status` — `kavita errors` must be 0.

## Layout rules the script enforces

```
Kavita/Books/Novelas PDF/<Parent>/<series>/<title> - <author> [calibre-id].pdf
```

Parent collapse (`config.json` → `parent_of`):

- The Mandalorian → Star Wars
- The Falcon and the Winter Soldier → Marvel
- Moon Knight → Marvel
- House of the Dragon → A Song of Ice and Fire
- Game of Thrones → A Song of Ice and Fire
- A Knight of the Seven Kingdoms → A Song of Ice and Fire

Two unrelated parents → one `Crossovers` folder. No show match → `Other`.

## Tags

The script reads `<dc:subject>` from each EPUB and uses those as Kavita genres.
If a batch has none it stops and lists the files. Then either pass:

```
--tags "9-1-1 (tv)|Evan \"buck\" buckley/eddie diaz (9-1-1 tv)"
```

or add a `tags.tsv` next to the EPUBs:

```
file.epub<TAB>show tag|pairing tag
```

Tags must match Kavita genre names (case-insensitive). Unmatched tags land in
`Other`.

## Dedupe

Re-running is safe:

- exact EPUB duplicates skipped by SHA-256
- same title + author already in Calibre skipped by name
- PDF already present under the same relative path skipped
- PDF with the same filename under a different parent reported, not duplicated

## When something fails

| Symptom | Cause | Fix |
| --- | --- | --- |
| `these EPUBs have no fandom tags` | no `<dc:subject>` | pass `--tags` or add `tags.tsv` |
| `inbox missing in Nextcloud` | not created yet | `./novelas.py inbox --init` |
| `no batch matches preset guard` | not `wife-*` and older than 12 h | use `--batch` or `--any-batch` |
| `cannot see library` | filter user's account lacks access | pick a library they can see |
| `another Novelas pipeline run is already active` | lock held | wait, do not delete the lock mid-run |
| `source not found` | wrong path | host path, or a name inside the inbox |
| Kavita scan timeout | scan running or broken | `docker logs kavita --tail 50` |
| PDF lands in `Other` | tags match no show filter | add the genre to a filter or map it in `config.json` |

## Do not

- do not rerun `--force` unless the user asks; it rebuilds existing PDFs
- do not edit the Calibre or Kavita database by hand
- do not delete batches from `Kavita/imports`; the pipeline moves them to `_done`
- do not invent fandom tags; unmatched tags silently send books to `Other`
- do not move or rename files inside `_done` / `_failed`
