# kavita

Phase 10.75 repository import of the live deployment, plus the Phase 2 Uchiyomi
media integration (ADR-0018).

## Purpose
Comics/manga/ebook library and serving layer for mobile/offline reading.

## Runtime
- Container(s): `kavita`
- Image: `jvmilazz0/kavita@sha256:31181a32f0dda73cae68721867028a7253d57881b58bea5754cd9e578e75421a` (Kavita v0.9.1.4, pinned by digest)
- Compose: `services/kavita/compose.yaml`
- 2026-10-30: upgraded from v0.8.9.1 to v0.9.1.4 to fix the EPUB series
  scanner bug that collapsed new series into the first series. The Novelas
  library now ingests all 916 EPUBs as 723 series.
- Former source of truth: CasaOS `kavita (stale; live uses /hive/library/Kavita)`

## Storage
| Host path | Container path | Mode | Purpose |
| --- | --- | --- | --- |
| `/ssd/appdata/kavita/config` | `/kavita/config` | rw | Kavita DB, covers, cache |
| `/hive/library/Kavita/Books` | `/books` | rw | existing Books library |
| `/hive/library/Kavita/Comics` | `/comics` | rw | existing Comics library (shared with Kapowarr) |
| `/hive/library/Kavita/Manga` | `/manga` | rw | existing Manga library |
| `/hive/library/Kavita/fanfic` | `/fanfic` | rw | existing Novelas library |
| `/hive/comics/uchiyomi` | `/uchiyomi` | **ro** | Uchiyomi-acquired media (ADR-0018) |

## Uchiyomi integration (ADR-0018)
Uchiyomi is the **only writer** of `/hive/comics/uchiyomi` (uid/gid `1000`).
Kavita mounts it **read-only** at `/uchiyomi` and indexes it as the dedicated
**`Uchiyomi`** library (type Manga, root `/uchiyomi`, Archive + Images).

- Kavita never writes to the shared tree and never mounts Uchiyomi's database,
  config, cache or backups (those are on `/mnt/monarch/appdata/uchiyomi`).
- New Uchiyomi downloads become visible after a Kavita library scan (Kavita
  folder watching is disabled server-side).
- Mobile offline reading uses Kavita's OPDS catalog / PSE page streaming:
  `/api/opds/<apiKey>` exposes per-chapter CBZ acquisition links that iOS
  OPDS readers can cache locally.

## Operations
```bash
cd services/kavita
cp -n .env.example .env   # if required
docker compose -f compose.yaml config
docker compose up -d      # recreate only kavita
```

## Documentation
See `Documentation/services/kavita/` and
`Architecture/decisions/ADR-0018-Uchiyomi-Kavita-Shared-Library.md`.
