# Novelas import pipeline

One command that takes AO3 EPUBs and does any of:

1. **Kavita import** — add to Calibre, tag with fandom/pairing genres, export to the
   Kavita-facing folder, rescan Kavita library `Novelas`.
2. **PDF conversion** — convert EPUBs to A4 PDFs with page numbers and metadata,
   file them in Nextcloud under `Kavita/Books/Novelas PDF/<Parent>/<series>/`.
3. **Both** — import first, then convert the exported EPUBs.

The source is never modified. Calibre and Kavita databases are backed up before
an import.

## Inbox workflow

Drop a folder or a `.zip` into Nextcloud `Kavita/imports`, then run:

```sh
./novelas.py inbox                 # what's waiting
./novelas.py run --batch wife-20261104 --mode 3
```

Successful batches move to `Kavita/imports/_done/<batch>`, failures to
`Kavita/imports/_failed/<batch>`. Nothing is deleted.

```
Kavita/imports/
├── wife-20261104/          ← yours, drained by the pipeline
├── another-batch.zip
├── _done/                  ← processed, kept for audit
└── _failed/                ← failed, with the error in the run report
```

Create the inbox if it is missing:

```sh
./novelas.py inbox --init
```

## Quick start

```sh
cd /home/fatherfrank/projects/homelab/scripts/kavita-import

# interactive menu (1/2/3)
./novelas.py run

# inbox batch, both steps
./novelas.py run --batch wife-20261104 --mode 3

# PDFs only: every export that has no PDF yet
./novelas.py run --mode 2

# ad-hoc folder or zip anywhere
./novelas.py run --mode 3 --source /mnt/some/ao3/export

# what exists right now
./novelas.py status
./novelas.py libraries
./novelas.py users
./novelas.py filters --filter-user Crazytchic
```

`--source` accepts a host path, a Nextcloud path relative to `Kavita/Books`,
that whole path, or a name inside the inbox.

## Options

| Flag | Meaning |
| --- | --- |
| `--mode 1\|2\|3` | Import / PDFs / both. Omit for a prompt. |
| `--batch NAME` | A folder or `.zip` in `Kavita/imports`. |
| `--source PATH` | Ad-hoc host or Nextcloud path. |
| `--library NAME` | Kavita library by name or id (default `Novelas`). |
| `--filter-user NAME` | Whose Smart Filters define the shows (default `Crazytchic`). |
| `--preset NAME` | Named preset from `config.json` (`wife`). |
| `--any-batch` | Ignore the preset's batch prefix/age guard. |
| `--tags "A\|B"` | Fallback tags for EPUBs with no `<dc:subject>`. |
| `--force` | Rebuild PDFs that already exist. |
| `--dry-run` | Stage and analyze, print the plan, change nothing. |
| `--yes` | Skip the interactive confirmation. |
| `--json` | Machine-readable result on stdout (logs go to stderr). |

## Presets

`config.json` → `presets.wife`:

```json
"wife": {
  "mode": "3",
  "library": "Novelas",
  "filter_user": "Crazytchic",
  "yes": true,
  "batch_prefix": "wife-",
  "max_age_hours": 12
}
```

`--preset wife` answers every question: Crazytchic's filters, Novelas library,
import plus PDFs, newest eligible batch. The guard means a stray zip is not
silently processed: the batch must be named `wife-*` or be newer than 12 hours,
otherwise the run stops and lists what it found.

Explicit flags win over the preset, so `--preset wife --mode 2` is a PDF-only
wife run.

The library is checked against that user's `AppUserLibrary` rows before anything
starts; a library the user cannot see is refused rather than half-imported.

## Tags

Kavita maps `<dc:subject>` (AO3 fandoms and pairings) to **Genres**. The script
reads those tags from the EPUB automatically.

If a batch has no tags (bare EPUBs from a scraper), pass `--tags` or add a
`tags.tsv` next to the EPUBs:

```
# relative/path.epub <TAB> tag1|tag2
A_Practice_In_Restraint.epub	9-1-1 (tv)|Evan "buck" buckley/eddie diaz (9-1-1 tv)
```

Tags must match Kavita genre names exactly (case-insensitive) to be routed to a
show folder. Unmatched tags land in `Other`.

## PDF layout

```
Kavita/Books/Novelas PDF/
├── 9-1-1/
│   └── <series or title>/<title> - <author> [calibre-id].pdf
├── Star Wars/              # includes The Mandalorian
├── Marvel/                 # includes Falcon, Moon Knight
├── A Song of Ice and Fire/ # includes GoT, HotD, Knight of the Seven Kingdoms
├── Crossovers/             # two or more unrelated parent fandoms
└── Other/                  # no show match in the user's Smart Filters
```

Parent collapse lives in `config.json` → `parent_of`. Add an entry there to fold
a new show into an existing parent.

The show list comes from the Smart Filters of the Kavita user in `filter_user`.
Create a filter in Kavita and its shows are picked up on the next run; no code
change.

## How it works

1. Stage the batch into `_kavita-import/<timestamp>-modeN/epub` (zip extracted).
2. Skip exact duplicates (SHA-256) and same title+author books already in Calibre.
3. `calibredb add` → `set_metadata` (tags, series, index) → `export` to
   `novelas-kavita`.
4. Trigger a Kavita scan and wait until series/file counts settle.
5. Convert each EPUB with `ebook-convert` (A4, page numbers) and write PDF
   metadata with `ebook-meta`.
6. Route each PDF to its parent folder, copy to Nextcloud as `www-data`, run
   `occ files:scan`, verify the count.
7. Move the batch to `_done` or `_failed` and rescan the inbox path.

Steps 1, 3, 5 run in the `lscr.io/linuxserver/calibre` container; Nextcloud moves
run in `alpine` with the Nextcloud data volume mounted. No host-side Calibre
install is needed.

## Headless use (KORA / Discord)

`docker-admin` exposes one named operation, `POST /jobs/novelas`, which runs this
pipeline with a fixed argv. KORA's `kora.novelas_job_start` and
`kora.novelas_job_status` tools call it, so a Discord message can drive the whole
thing without a shell.

The contract and the fixed mounts are documented in
`services/docker-admin/README.md`. The pipeline is unchanged by it; the helper is
just a trigger.

### Discord notifications

Set `NOVELAS_NOTIFY_WEBHOOK` in `services/docker-admin/.env` to a channel webhook
URL. Each finished job then posts one summary (counts, `Other` routing, dry-run
marker) to that channel. The job container posts it — `docker-admin` has no
internet access by design.

Local CLI runs also notify when `NOVELAS_NOTIFY_WEBHOOK` is exported in the
shell; leave it unset for quiet local work.

## Idempotency

Re-running is safe:

- books already in Calibre are skipped by title+author
- PDFs already in Nextcloud are skipped by relative path
- a PDF with the same filename under a different parent is reported, not
  duplicated

## Reports and backups

Each run writes `report.txt` and `result.json` to its staging folder, and copies
the report to `_archive/<timestamp>-modeN/report.txt`.

Before mode 1/3, both databases are backed up to `_archive/<timestamp>-pre-import/`.

## Troubleshooting

- **"these EPUBs have no fandom tags"** — supply `--tags` or `tags.tsv`.
- **"inbox missing in Nextcloud"** — `./novelas.py inbox --init`.
- **"no batch matches preset guard"** — the batch is not `wife-*` and is older
  than 12 h; use `--batch` explicitly or `--any-batch`.
- **"cannot see library"** — the filter user's Kavita account lacks access; pick
  a library they can see.
- **Kavita scan timeout** — `docker logs kavita`; the script waits up to 15 min.
- **Run appears stuck** — another run holds `_kavita-import/.lock`.
- **PDF in `Other`** — the EPUB tags match no genre in a show filter. Add the
  genre to the filter, or map the show in `config.json`.
