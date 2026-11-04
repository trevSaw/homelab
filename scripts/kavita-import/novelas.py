#!/usr/bin/env python3
"""Novelas pipeline: EPUBs -> Calibre -> Kavita, and EPUBs -> PDF -> Nextcloud.

Modes
  1  Import EPUBs into Calibre and scan them into Kavita (library "Novelas")
  2  Convert EPUBs to PDFs and file them under Nextcloud "Novelas PDF"
  3  Both (1 then 2)

Run as your normal user on the homelab host. Docker access is required.
The source directory is left untouched.

Examples
  ./novelas.py run --mode 1 --source Kavita/Books/Novelas_wave2
  ./novelas.py run --mode 2
  ./novelas.py run --mode 3 --source /mnt/some/ao3/export
  ./novelas.py status
"""
from __future__ import annotations

import argparse
import collections
import datetime
import fcntl
import html
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "config.json")
JSON_MODE = False

TAG_RE = re.compile(r"<[^>]+>")
TITLE_RE = re.compile(rb"<dc:title[^>]*>(.*?)</dc:title>", re.S | re.I)
CREATOR_RE = re.compile(rb"<dc:creator[^>]*>(.*?)</dc:creator>", re.S | re.I)
LANG_RE = re.compile(rb"<dc:language[^>]*>(.*?)</dc:language>", re.S | re.I)
DESC_RE = re.compile(rb"<dc:description[^>]*>(.*?)</dc:description>", re.S | re.I)
SUBJECT_RE = re.compile(rb"<dc:subject[^>]*>(.*?)</dc:subject>", re.S | re.I)
SERIES_RE = re.compile(rb'<meta\s+name="calibre:series"\s+content="([^"]*)"', re.I)
INDEX_RE = re.compile(rb'<meta\s+name="calibre:series_index"\s+content="([^"]*)"', re.I)
COLLECTION_RE = re.compile(rb'<meta[^>]+property="belongs-to-collection"[^>]*>(.*?)</', re.S | re.I)
POSITION_RE = re.compile(rb'<meta[^>]+property="group-position"[^>]*>(.*?)</', re.S | re.I)


# --------------------------------------------------------------------------- #
# basics
# --------------------------------------------------------------------------- #

def load_config() -> dict:
    with open(CONFIG_PATH, encoding="utf-8") as fh:
        cfg = json.load(fh)
    cfg.setdefault("fanfic_host", "/hive/library/Kavita/fanfic")
    cfg.setdefault("fanfic_container", "/fanfic")
    cfg.setdefault("curl_image", "curlimages/curl:latest")
    cfg.setdefault("nc_inbox", "Kavita/imports")
    cfg.setdefault("presets", {})
    return cfg


def log(message: str) -> None:
    stamp = datetime.datetime.now().strftime("%H:%M:%S")
    stream = sys.stderr if JSON_MODE else sys.stdout
    print(f"[{stamp}] {message}", file=stream, flush=True)


def sh(cmd, capture=False, check=True):
    if capture:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        if check and proc.returncode != 0:
            raise RuntimeError(f"command failed ({proc.returncode}): {' '.join(cmd)}\n{proc.stdout[-2000:]}")
        return proc.stdout
    # Keep stdout clean for --json: child output goes to stderr in that mode.
    stream = sys.stderr if JSON_MODE else None
    proc = subprocess.run(cmd, stdout=stream)
    if check and proc.returncode != 0:
        raise RuntimeError(f"command failed ({proc.returncode}): {' '.join(cmd)}")
    return ""


def docker(args, capture=False, check=True):
    return sh(["docker"] + args, capture=capture, check=check)


def in_container(cfg: dict, host_path: str) -> str:
    host_root = cfg["fanfic_host"].rstrip("/")
    container_root = cfg["fanfic_container"].rstrip("/")
    path = os.path.abspath(host_path)
    if not path.startswith(host_root):
        raise RuntimeError(f"path outside fanfic mount: {path}")
    return container_root + path[len(host_root):]


def norm(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (value or "").casefold())


def read_opf(epub: str) -> dict:
    with zipfile.ZipFile(epub) as archive:
        opf_name = next((n for n in archive.namelist() if n.lower().endswith(".opf")), None)
        if not opf_name:
            raise RuntimeError(f"no OPF in {epub}")
        raw = archive.read(opf_name)

    def text(pattern, default=""):
        match = pattern.search(raw)
        if not match:
            return default
        return html.unescape(match.group(1).decode("utf-8", "replace")).strip()

    description = text(DESC_RE)
    description = re.sub(r"\s+", " ", TAG_RE.sub(" ", description)).strip()
    creators = [html.unescape(x.decode("utf-8", "replace")).strip() for x in CREATOR_RE.findall(raw)]
    title = text(TITLE_RE) or os.path.splitext(os.path.basename(epub))[0]
    series = text(SERIES_RE) or text(COLLECTION_RE)
    index = text(INDEX_RE) or text(POSITION_RE) or "1.0"
    return {
        "title": title,
        "authors": creators,
        "author": creators[0] if creators else "Unknown",
        "language": text(LANG_RE) or "en",
        "summary": description[:4000],
        "subjects": [html.unescape(x.decode("utf-8", "replace")).strip() for x in SUBJECT_RE.findall(raw)],
        "series": series or title,
        "index": index,
    }


def find_files(root: str, suffix: str) -> list:
    found = []
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            if name.lower().endswith(suffix):
                found.append(os.path.join(dirpath, name))
    return sorted(found)


def sha256(path: str) -> str:
    import hashlib
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


# --------------------------------------------------------------------------- #
# database helpers (read-only)
# --------------------------------------------------------------------------- #

def kavita_conn(cfg: dict):
    return sqlite3.connect(f"file:{cfg['kavita_db']}?mode=ro", uri=True)


def kavita_counts(cfg: dict) -> dict:
    con = kavita_conn(cfg)
    try:
        lib = cfg["kavita_library_id"]
        series = con.execute("select count(*) from Series where LibraryId=?", (lib,)).fetchone()[0]
        files = con.execute(
            """
            select count(*) from MangaFile mf
            join Chapter c on mf.ChapterId = c.Id
            join Volume v on c.VolumeId = v.Id
            join Series s on v.SeriesId = s.Id
            where s.LibraryId = ?
            """, (lib,)
        ).fetchone()[0]
        errors = con.execute(
            "select count(*) from MediaError where FilePath like ?",
            (f"%{os.path.basename(cfg['kavita_export'].rstrip('/'))}%",)
        ).fetchone()[0]
    finally:
        con.close()
    return {"series": series, "files": files, "media_errors": errors}


def decode_filter_ids(encoded: str) -> list:
    match = re.search(r"stmts=([^&]*)", encoded or "")
    if not match:
        return []
    statements = urllib.parse.unquote(match.group(1))
    ids = []
    for statement in statements.split("\ufffd"):
        statement = urllib.parse.unquote(statement)
        fields = dict(part.split("=", 1) for part in statement.split("¦") if "=" in part)
        if fields.get("field") == "18":
            try:
                ids.append(int(fields["value"]))
            except ValueError:
                pass
    return ids


def load_fandom_map(cfg: dict, user: str | None = None):
    """Return (genre_id -> {show}, lowercase genre title -> id)."""
    user = user or cfg["filter_user"]
    con = kavita_conn(cfg)
    try:
        row = con.execute("select Id from AspNetUsers where UserName=?", (user,)).fetchone()
        if not row:
            raise RuntimeError(f"Kavita user not found: {user}")
        user_id = row[0]
        filters = con.execute(
            "select Name, Filter from AppUserSmartFilter where AppUserId=? order by Id", (user_id,)
        ).fetchall()
        genre_titles = con.execute("select Id, Title from Genre").fetchall()
    finally:
        con.close()

    id_to_shows = collections.defaultdict(set)
    for name, encoded in filters:
        for genre_id in decode_filter_ids(encoded):
            id_to_shows[genre_id].add(name)
    title_to_id = collections.defaultdict(list)
    for genre_id, title in genre_titles:
        title_to_id[title.strip().lower()].append(genre_id)
    return id_to_shows, title_to_id


def series_genre_ids(cfg: dict, series_name: str) -> set:
    con = kavita_conn(cfg)
    try:
        rows = con.execute(
            """
            select g.Id from Genre g
            join GenreSeriesMetadata gsm on gsm.GenresId = g.Id
            join SeriesMetadata sm on gsm.SeriesMetadatasId = sm.Id
            join Series s on sm.SeriesId = s.Id
            where s.LibraryId = ? and lower(s.Name) = lower(?)
            """, (cfg["kavita_library_id"], series_name)
        ).fetchall()
    finally:
        con.close()
    return {row[0] for row in rows}


def list_libraries(cfg: dict) -> list:
    con = kavita_conn(cfg)
    try:
        rows = con.execute("select Id, Name from Library order by Id").fetchall()
    finally:
        con.close()
    return [{"id": library_id, "name": name} for library_id, name in rows]


def resolve_library(cfg: dict, spec) -> dict:
    libraries = list_libraries(cfg)
    if spec in (None, ""):
        for library in libraries:
            if library["id"] == cfg["kavita_library_id"]:
                return library
        raise SystemExit(f"configured library id not found: {cfg['kavita_library_id']}")
    text = str(spec).strip()
    if text.isdigit():
        for library in libraries:
            if library["id"] == int(text):
                return library
        raise SystemExit(f"no library with id {text}")
    matches = [lib for lib in libraries if lib["name"].lower() == text.lower()]
    if not matches:
        names = ", ".join(lib["name"] for lib in libraries)
        raise SystemExit(f"unknown library {text!r}; available: {names}")
    if len(matches) > 1:
        raise SystemExit(f"library name is ambiguous: {text!r}")
    return matches[0]


def list_filter_users(cfg: dict) -> list:
    """Kavita users that own Smart Filters, with the libraries they can see."""
    con = kavita_conn(cfg)
    try:
        rows = con.execute(
            """
            select u.Id, u.UserName, count(f.Id)
            from AspNetUsers u
            join AppUserSmartFilter f on f.AppUserId = u.Id
            group by u.Id
            order by u.UserName
            """
        ).fetchall()
        access = collections.defaultdict(list)
        for user_id, library_id, library_name in con.execute(
            """
            select ul.AppUsersId, l.Id, l.Name
            from AppUserLibrary ul
            join Library l on l.Id = ul.LibrariesId
            """
        ):
            access[user_id].append({"id": library_id, "name": library_name})
    finally:
        con.close()
    return [
        {"id": user_id, "name": name, "filters": count, "libraries": access.get(user_id, [])}
        for user_id, name, count in rows
    ]


def resolve_filter_user(cfg: dict, spec) -> dict:
    users = list_filter_users(cfg)
    if not users:
        raise SystemExit("no Kavita user has Smart Filters")
    text = str(spec or cfg["filter_user"] or "").strip()
    for user in users:
        if user["name"].lower() == text.lower():
            return user
    names = ", ".join(user["name"] for user in users)
    raise SystemExit(f"no Smart Filter user {text!r}; available: {names}")


def calibre_pairs(cfg: dict) -> dict:
    db_path = os.path.join(cfg["calibre_library"], "metadata.db")
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = con.execute(
            """
            select b.title, a.name from books b
            join books_authors_link l on l.book = b.id
            join authors a on a.id = l.author
            """
        ).fetchall()
    finally:
        con.close()
    return {(norm(title), norm(author)): (title, author) for title, author in rows}


def backup_databases(cfg: dict, archive_dir: str) -> None:
    os.makedirs(archive_dir, exist_ok=True)
    targets = [
        (os.path.join(cfg["calibre_library"], "metadata.db"), "metadata.db"),
        (cfg["kavita_db"], "kavita.db"),
    ]
    for source, name in targets:
        destination = os.path.join(archive_dir, name)
        src = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
        dst = sqlite3.connect(destination)
        try:
            with dst:
                src.backup(dst)
        finally:
            src.close()
            dst.close()
        log(f"backup: {destination}")


# --------------------------------------------------------------------------- #
# source handling
# --------------------------------------------------------------------------- #

def _nextcloud_exists(cfg: dict, rel: str) -> bool:
    """Probe a path inside the Nextcloud data dir without creating it."""
    root = cfg["nc_data_host"].rstrip("/")
    probe = subprocess.run(
        ["docker", "run", "--rm", "-v", f"{root}:/nc:ro", "alpine",
         "test", "-e", "/nc/" + rel.lstrip("/")],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    return probe.returncode == 0


INBOX_LIST_SCRIPT = r"""
cd /inbox || exit 1
for p in *; do
  case "$p" in _*|.*) continue;; esac
  if [ -d "$p" ]; then
    n=$(find "$p" -type f -iname '*.epub' | wc -l)
    b=$(du -sb "$p" 2>/dev/null | cut -f1)
    k=dir
  else
    case "$p" in *.zip|*.ZIP) ;; *) continue;; esac
    n=$(unzip -l "$p" 2>/dev/null | grep -ci '\.epub$')
    b=$(stat -c %s "$p")
    k=zip
  fi
  m=$(stat -c %Y "$p")
  echo "$k|$n|$b|$m|$p"
done
"""


def inbox_root(cfg: dict) -> str:
    return cfg["nc_inbox"].strip("/")


def ensure_inbox(cfg: dict, create: bool = False) -> str:
    root = inbox_root(cfg)
    if _nextcloud_exists(cfg, root):
        return root
    if not create:
        raise SystemExit(
            f"inbox missing in Nextcloud: {root}\n"
            f"  create it and drop a batch folder or .zip inside"
        )
    log(f"creating Nextcloud inbox: {root}")
    docker([
        "run", "--rm",
        "-v", f"{cfg['nc_data_host']}:/nc",
        "alpine",
        "sh", "-c",
        f'mkdir -p "/nc/{root}" && chown 33:33 "/nc/{root}"',
    ])
    return root


def inbox_entries(cfg: dict) -> list:
    """Batches waiting in the Nextcloud inbox: name, kind, EPUB count, bytes, mtime."""
    root = ensure_inbox(cfg)
    host = os.path.join(cfg["nc_data_host"], root)
    out = sh(
        ["docker", "run", "--rm", "-v", f"{host}:/inbox:ro", "alpine",
         "sh", "-c", INBOX_LIST_SCRIPT],
        capture=True, check=False,
    )
    entries = []
    for line in out.splitlines():
        parts = line.strip().split("|", 4)
        if len(parts) != 5:
            continue
        kind, count, size, modified, name = parts
        try:
            entries.append({
                "name": name,
                "kind": kind,
                "epubs": int(count),
                "bytes": int(size or 0),
                "modified": int(modified or 0),
                "modified_iso": datetime.datetime.fromtimestamp(
                    int(modified or 0)
                ).strftime("%Y-%m-%d %H:%M"),
            })
        except ValueError:
            continue
    return sorted(entries, key=lambda item: item["modified"], reverse=True)


def valid_batch_name(name: str) -> bool:
    if not name or name.startswith(("_", ".")):
        return False
    return bool(re.fullmatch(r"[A-Za-z0-9._-]+", name))


def resolve_source(cfg: dict, spec: str):
    """Return ('host', path) or ('nextcloud', relpath)."""
    candidate = os.path.abspath(os.path.expanduser(spec))
    if os.path.exists(candidate):
        return "host", candidate
    rel = spec.lstrip("/")
    if _nextcloud_exists(cfg, rel):
        return "nextcloud", rel
    rel_import = f"{cfg['nc_import_root'].rstrip('/')}/{spec.lstrip('/')}"
    if _nextcloud_exists(cfg, rel_import):
        return "nextcloud", rel_import
    rel_inbox = f"{inbox_root(cfg)}/{spec.lstrip('/')}"
    if _nextcloud_exists(cfg, rel_inbox):
        return "nextcloud", rel_inbox
    raise SystemExit(
        f"source not found: {spec}\n"
        f"  tried host path: {candidate}\n"
        f"  tried Nextcloud path: {rel}\n"
        f"  tried Nextcloud path: {rel_import}\n"
        f"  tried Nextcloud inbox: {rel_inbox}"
    )


def stage_source(cfg: dict, spec: str, run_dir: str) -> list:
    kind, value = resolve_source(cfg, spec)
    stage_dir = os.path.join(run_dir, "epub")
    os.makedirs(stage_dir, exist_ok=True)
    is_zip = value.lower().endswith(".zip")
    if kind == "host":
        log(f"staging from host: {value}")
        if is_zip:
            shutil.unpack_archive(value, stage_dir)
        else:
            shutil.copytree(value, stage_dir, dirs_exist_ok=True)
    else:
        log(f"staging from Nextcloud: {value}")
        host_source = os.path.join(cfg["nc_data_host"], value)
        if is_zip:
            docker([
                "run", "--rm",
                "-v", f"{host_source}:/src.zip:ro",
                "-v", f"{stage_dir}:/stage",
                "alpine",
                "sh", "-c", "unzip -q -o /src.zip -d /stage && chown -R 1000:1000 /stage",
            ])
        else:
            docker([
                "run", "--rm",
                "-v", f"{host_source}:/src:ro",
                "-v", f"{stage_dir}:/stage",
                "alpine",
                "sh", "-c", "cp -a /src/. /stage/ && chown -R 1000:1000 /stage",
            ])
    epubs = find_files(stage_dir, ".epub")
    log(f"staged EPUBs: {len(epubs)}")
    if not epubs:
        raise SystemExit(f"no EPUBs found in {spec}")
    return epubs


def archive_batch(cfg: dict, batch: str, bucket: str) -> None:
    """Move a processed inbox batch to _done or _failed, then rescan Nextcloud."""
    root = inbox_root(cfg)
    docker([
        "run", "--rm",
        "-v", f"{cfg['nc_data_host']}:/nc",
        "alpine",
        "sh", "-c",
        f'mkdir -p "/nc/{root}/{bucket}" && '
        f'mv "/nc/{root}/{batch}" "/nc/{root}/{bucket}/" && '
        f'chown -R 33:33 "/nc/{root}/{bucket}"',
    ])
    docker([
        "exec", "-u", "www-data", cfg["nextcloud_container"],
        "php", "occ", "files:scan", "--path", f"/{cfg['nc_user']}/files/{root}",
    ])
    log(f"batch archived to {root}/{bucket}/{batch}")


def pick_batch(cfg: dict, prefix: str, max_age_hours: int, allow_any: bool) -> dict:
    """Newest inbox batch eligible for an unattended run."""
    entries = inbox_entries(cfg)
    if not entries:
        raise SystemExit(f"inbox is empty: {inbox_root(cfg)}")
    cutoff = time.time() - max_age_hours * 3600
    eligible = [
        entry for entry in entries
        if (allow_any or entry["name"].startswith(prefix) or entry["modified"] >= cutoff)
        and entry["epubs"] > 0
    ]
    if not eligible:
        listing = "\n  ".join(
            f"{e['name']} ({e['epubs']} epub, {e['modified_iso']})" for e in entries
        )
        raise SystemExit(
            f"no batch matches preset guard (prefix {prefix!r} or newer than "
            f"{max_age_hours}h); pass --batch or --any-batch\n  " + listing
        )
    return eligible[0]



def read_tag_overrides(stage_dir: str) -> dict:
    """Optional tags.tsv in the source: <relative epub path> TAB <tag|tag|tag>."""
    path = os.path.join(stage_dir, "tags.tsv")
    overrides = {}
    if not os.path.isfile(path):
        return overrides
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.rstrip("\n")
            if not line or line.startswith("#") or "\t" not in line:
                continue
            name, tags = line.split("\t", 1)
            overrides[name.strip()] = [t.strip() for t in tags.split("|") if t.strip()]
    return overrides


def parse_tag_argument(value: str) -> list:
    if not value:
        return []
    separator = "|" if "|" in value else ","
    return [part.strip() for part in value.split(separator) if part.strip()]


# --------------------------------------------------------------------------- #
# mode 1: import into Calibre + Kavita
# --------------------------------------------------------------------------- #

def import_to_kavita(cfg: dict, run_dir: str, epubs: list, args) -> list:
    tag_overrides = read_tag_overrides(os.path.join(run_dir, "epub"))
    cli_tags = parse_tag_argument(args.tags)
    existing_pairs = calibre_pairs(cfg)

    log("hashing existing library for duplicate detection")
    existing_hashes = set()
    for root in (cfg["kavita_export"], cfg["calibre_library"]):
        for path in find_files(root, ".epub"):
            try:
                existing_hashes.add(sha256(path))
            except OSError:
                pass
    log(f"existing EPUB hashes: {len(existing_hashes)}")

    records = []
    skipped = []
    missing_tags = []
    for epub in epubs:
        meta = read_opf(epub)
        rel = os.path.relpath(epub, os.path.join(run_dir, "epub"))
        digest = sha256(epub)
        if digest in existing_hashes:
            skipped.append((rel, "duplicate file"))
            continue
        pair = (norm(meta["title"]), norm(meta["author"]))
        if pair in existing_pairs:
            title, author = existing_pairs[pair]
            skipped.append((rel, f"already in Calibre: {title} / {author}"))
            continue
        tags = meta["subjects"] or tag_overrides.get(rel) or cli_tags
        if not tags:
            missing_tags.append(rel)
            continue
        records.append({
            "epub": epub,
            "rel": rel,
            "title": meta["title"],
            "author": meta["author"],
            "authors": " & ".join(meta["authors"]) or meta["author"],
            "series": meta["series"],
            "index": meta["index"],
            "summary": meta["summary"],
            "language": meta["language"],
            "tags": tags,
        })

    for rel, reason in skipped:
        log(f"skip: {rel} ({reason})")

    if missing_tags:
        listing = "\n  ".join(missing_tags)
        raise SystemExit(
            "these EPUBs have no fandom tags (no <dc:subject>):\n  " + listing +
            "\nPass --tags \"Fandom (tv)|Pairing (Fandom)\" or add a tags.tsv next to the EPUBs."
        )

    log(f"to import: {len(records)} (skipped {len(skipped)})")
    if args.dry_run:
        for rec in records:
            log(f"DRY RUN import: {rec['rel']} -> tags={rec['tags']} series={rec['series']}")
        return records, skipped
    if not records:
        return [], skipped

    job = {
        "library": in_container(cfg, cfg["calibre_library"]),
        "export": in_container(cfg, cfg["kavita_export"]),
        "template": cfg["export_template"],
        "add": [in_container(cfg, rec["epub"]) for rec in records],
        "metadata": [
            {
                "title": rec["title"],
                "author": rec["author"],
                "tags": rec["tags"],
                "series": rec["series"],
                "index": rec["index"],
                "rel": rec["rel"],
            }
            for rec in records
        ],
        "result": "/work/calibre-result.json",
    }
    job_path = os.path.join(run_dir, "calibre-job.json")
    with open(job_path, "w", encoding="utf-8") as fh:
        json.dump(job, fh, ensure_ascii=False, indent=2)

    log("running Calibre add + metadata + export")
    docker([
        "run", "--rm", "--user", "1000:1000", "-e", "HOME=/tmp",
        "--entrypoint", "/bin/sh",
        "-v", f"{cfg['fanfic_host']}:{cfg['fanfic_container']}",
        "-v", f"{run_dir}:/work",
        "-v", f"{HERE}:/app:ro",
        cfg["calibre_image"],
        "-c", "python3 /app/worker_calibre.py /work/calibre-job.json",
    ])

    result_path = os.path.join(run_dir, "calibre-result.json")
    with open(result_path, encoding="utf-8") as fh:
        result = json.load(fh)
    if result.get("errors"):
        for error in result["errors"]:
            log(f"calibre error: {error}")

    by_rel = {rec["rel"]: rec for rec in records}
    imported = []
    for item in result.get("records", []):
        rec = by_rel.get(item.get("rel"))
        if not rec:
            continue
        if item.get("status") != "ok" or not item.get("exported"):
            log(f"import incomplete: {rec['rel']} ({item.get('status')})")
            continue
        exported_host = cfg["fanfic_host"] + item["exported"][len(cfg["fanfic_container"]):]
        if not os.path.exists(exported_host):
            log(f"exported file missing: {exported_host}")
            continue
        rec = dict(rec)
        rec["epub"] = exported_host
        rec["calibre_id"] = item["id"]
        imported.append(rec)
        log(f"imported id={item['id']} {rec['title']}")

    log(f"imported {len(imported)} of {len(records)}")

    before = kavita_counts(cfg)
    log(f"kavita before: series={before['series']} files={before['files']}")
    scan_kavita(cfg, expected_series=before["series"] + len(imported))
    after = kavita_counts(cfg)
    log(f"kavita after: series={after['series']} files={after['files']} media_errors={after['media_errors']}")

    return imported, skipped


def scan_kavita(cfg: dict, expected_series: int, timeout: int = 900) -> None:
    url = (
        f"http://localhost:5000/api/library/scan?libraryId={cfg['kavita_library_id']}"
        f"&apiKey={cfg['kavita_api_key']}"
    )
    log("triggering Kavita library scan")
    docker([
        "run", "--rm", "--network", f"container:{cfg['kavita_container']}",
        cfg["curl_image"], "-s", "-o", "/dev/null", "-w", "%{http_code}",
        "-X", "POST", url,
    ])
    deadline = time.time() + timeout
    last = None
    stable = 0
    while time.time() < deadline:
        current = kavita_counts(cfg)
        if current == last:
            stable += 1
        else:
            stable = 0
            last = current
        if stable >= 4 and current["series"] >= expected_series:
            return
        time.sleep(3)
    raise RuntimeError("Kavita scan did not settle in time; check `docker logs kavita`")


# --------------------------------------------------------------------------- #
# mode 2: PDFs
# --------------------------------------------------------------------------- #

def pdf_relpath(cfg: dict, parent: str, series: str, basename: str) -> str:
    return "/".join([parent, series, basename + ".pdf"])


def nextcloud_pdfs(cfg: dict) -> set:
    root = cfg["nc_data_container"].rstrip("/") + "/" + cfg["nc_pdf_dir"]
    out = docker(["exec", cfg["nextcloud_container"], "find", root, "-name", "*.pdf"], capture=True)
    prefix = root + "/"
    return {line[len(prefix):] for line in out.splitlines() if line.startswith(prefix)}


def choose_parent(cfg: dict, shows: set) -> str:
    if not shows:
        return cfg["other_parent"]
    parents = {cfg["parent_of"].get(show, show) for show in shows}
    if len(parents) == 1:
        return parents.pop()
    return cfg["crossovers_parent"]


def pdf_items_from_import(cfg: dict, records: list, fandom) -> list:
    items = []
    for rec in records:
        parent = choose_parent(cfg, shows_for_tags(cfg, rec["tags"], fandom))
        basename = os.path.splitext(os.path.basename(rec["epub"]))[0]
        series = os.path.basename(os.path.dirname(rec["epub"])) or rec["series"]
        items.append({
            "epub": rec["epub"],
            "epub_rel": rec["rel"],
            "title": rec["title"],
            "authors": rec["authors"],
            "series": series,
            "index": rec["index"],
            "summary": rec["summary"],
            "language": rec["language"],
            "tags": rec["tags"],
            "parent": parent,
            "rel_pdf": pdf_relpath(cfg, parent, series, basename),
        })
    return items


def shows_for_tags(cfg: dict, tags: list, fandom=None) -> set:
    id_to_shows, title_to_id = fandom or load_fandom_map(cfg)
    genre_ids = set()
    for tag in tags:
        genre_ids.update(title_to_id.get(tag.strip().lower(), []))
    shows = set()
    for genre_id in genre_ids:
        shows.update(id_to_shows.get(genre_id, set()))
    return shows


def shows_for_series(cfg: dict, series: str) -> set:
    id_to_shows, _title_to_id = load_fandom_map(cfg)
    shows = set()
    for genre_id in series_genre_ids(cfg, series):
        shows.update(id_to_shows.get(genre_id, set()))
    return shows


def collect_pdf_items(cfg: dict, run_dir: str, records, args) -> list:
    existing = nextcloud_pdfs(cfg)
    existing_by_name = {os.path.basename(path): path for path in existing}
    fandom = load_fandom_map(cfg)
    items = []

    if records is not None:
        candidates = pdf_items_from_import(cfg, records, fandom)
    else:
        cli_tags = parse_tag_argument(args.tags)
        candidates = []
        for epub in find_files(cfg["kavita_export"], ".epub"):
            meta = read_opf(epub)
            rel_dir = os.path.relpath(epub, cfg["kavita_export"])
            series = os.path.basename(os.path.dirname(epub)) or meta["series"]
            basename = os.path.splitext(os.path.basename(epub))[0]
            tags = meta["subjects"] or cli_tags
            shows = shows_for_tags(cfg, tags, fandom) if tags else set()
            if not shows:
                shows = shows_for_series(cfg, series)
            parent = choose_parent(cfg, shows)
            candidates.append({
                "epub": epub,
                "epub_rel": rel_dir,
                "title": meta["title"],
                "authors": " & ".join(meta["authors"]) or meta["author"],
                "series": series,
                "index": meta["index"],
                "summary": meta["summary"],
                "language": meta["language"],
                "tags": tags,
                "parent": parent,
                "rel_pdf": pdf_relpath(cfg, parent, series, basename),
            })

    for item in candidates:
        if item["rel_pdf"] in existing:
            continue
        name = os.path.basename(item["rel_pdf"])
        if name in existing_by_name:
            log(f"already in Nextcloud at a different parent: {existing_by_name[name]}")
            continue
        items.append(item)
    return items


def build_pdfs(cfg: dict, run_dir: str, records, args) -> dict:
    items = collect_pdf_items(cfg, run_dir, records, args)
    log(f"PDFs to create: {len(items)}")
    if args.dry_run:
        for item in items:
            log(f"DRY RUN convert: {item['epub_rel']} -> {item['rel_pdf']} [{item['parent']}]")
        return {"created": 0, "failed": [], "items": items}
    if not items:
        return {"created": 0, "failed": [], "items": []}

    pdf_stage = os.path.join(run_dir, "pdf")
    job = {
        "items": [
            {
                "epub": in_container(cfg, item["epub"]),
                "pdf": "/work/pdf/" + os.path.splitext(item["epub_rel"])[0] + ".pdf",
                "title": item["title"],
                "authors": item["authors"],
                "series": item["series"],
                "index": item["index"],
                "summary": item["summary"],
                "language": item["language"],
                "parent": item["parent"],
                "rel_pdf": item["rel_pdf"],
                "tags": item["tags"],
            }
            for item in items
        ],
        "force": bool(args.force),
        "result": "/work/convert-result.json",
    }
    job_path = os.path.join(run_dir, "pdf-job.json")
    with open(job_path, "w", encoding="utf-8") as fh:
        json.dump(job, fh, ensure_ascii=False, indent=2)

    log("converting EPUBs to PDF")
    docker([
        "run", "--rm", "--user", "1000:1000", "-e", "HOME=/tmp",
        "--entrypoint", "/bin/sh",
        "-v", f"{cfg['fanfic_host']}:{cfg['fanfic_container']}",
        "-v", f"{run_dir}:/work",
        "-v", f"{HERE}:/app:ro",
        cfg["calibre_image"],
        "-c", "python3 /app/worker_convert.py /work/pdf-job.json",
    ])

    result_path = os.path.join(run_dir, "convert-result.json")
    with open(result_path, encoding="utf-8") as fh:
        results = json.load(fh)

    organized = os.path.join(run_dir, "organized")
    placed = []
    failed = []
    for result in results:
        if result["status"] in ("convert-failed",):
            failed.append(result)
            continue
        if result["status"] == "skipped-existing" and not os.path.exists(result["pdf"]):
            failed.append(result)
            continue
        destination = os.path.join(organized, *result["rel_pdf"].split("/"))
        os.makedirs(os.path.dirname(destination), exist_ok=True)
        if os.path.exists(destination):
            os.remove(destination)
        shutil.move(result["pdf"], destination)
        placed.append(result)
        log(f"placed: {result['rel_pdf']}")

    for failure in failed:
        log(f"PDF FAILED: {failure.get('epub')} ({failure.get('status')})")

    if placed:
        log("copying PDFs into Nextcloud")
        docker([
            "run", "--rm",
            "-v", f"{organized}:/src:ro",
            "-v", f"{cfg['nc_data_host']}:/nc",
            "alpine",
            "sh", "-c",
            f'mkdir -p "/nc/{cfg["nc_pdf_dir"]}" && '
            f'cp -a /src/. "/nc/{cfg["nc_pdf_dir"]}/" && '
            f'chown -R 33:33 "/nc/{cfg["nc_pdf_dir"]}"',
        ])
        log("scanning Nextcloud")
        docker([
            "exec", "-u", "www-data", cfg["nextcloud_container"],
            "php", "occ", "files:scan",
            "--path", f"/{cfg['nc_user']}/files/{cfg['nc_pdf_dir']}",
        ])
        total = len(nextcloud_pdfs(cfg))
        log(f"Nextcloud PDFs now: {total}")

    return {"created": len(placed), "failed": failed, "items": items}


# --------------------------------------------------------------------------- #
# orchestration
# --------------------------------------------------------------------------- #

def acquire_lock(cfg: dict):
    os.makedirs(cfg["staging_root"], exist_ok=True)
    handle = open(os.path.join(cfg["staging_root"], ".lock"), "w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit("another Novelas pipeline run is already active")
    return handle


def ask_mode() -> str:
    print("Novelas pipeline")
    print("  1) Import EPUBs into Kavita only")
    print("  2) Create PDFs only")
    print("  3) Import + PDFs")
    try:
        answer = input("Choose [1/2/3]: ").strip()
    except EOFError:
        raise SystemExit("no mode given; use --mode 1|2|3")
    if answer not in ("1", "2", "3"):
        raise SystemExit("invalid choice")
    return answer


def write_report(run_dir: str, lines: list, cfg: dict) -> None:
    os.makedirs(run_dir, exist_ok=True)
    path = os.path.join(run_dir, "report.txt")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    archive = os.path.join(cfg["archive_root"], os.path.basename(run_dir))
    os.makedirs(archive, exist_ok=True)
    shutil.copy2(path, os.path.join(archive, "report.txt"))
    log(f"report: {path}")


def apply_preset(cfg: dict, args) -> dict:
    presets = cfg.get("presets") or {}
    if not args.preset:
        return {}
    if args.preset not in presets:
        known = ", ".join(sorted(presets)) or "none"
        raise SystemExit(f"unknown preset {args.preset!r}; configured: {known}")
    preset = presets[args.preset]
    log(f"preset {args.preset}: {preset.get('description', '')}".rstrip())
    for field in ("mode", "library", "filter_user", "tags"):
        if not getattr(args, field, None):
            setattr(args, field, preset.get(field))
    if preset.get("yes"):
        args.yes = True
    return preset


def select_batch(cfg: dict, args, preset: dict) -> str | None:
    """Pick the inbox batch for this run, or None when --source was given."""
    if args.batch:
        if not valid_batch_name(args.batch):
            raise SystemExit(f"invalid batch name: {args.batch!r}")
        return args.batch
    if args.source:
        return None
    if not _nextcloud_exists(cfg, inbox_root(cfg)):
        return None
    entry = pick_batch(
        cfg,
        prefix=preset.get("batch_prefix", "wife-"),
        max_age_hours=int(preset.get("max_age_hours", 12)),
        allow_any=bool(args.any_batch),
    )
    log(f"batch: {entry['name']} ({entry['epubs']} EPUBs, {entry['modified_iso']})")
    return entry["name"]


def notify_text(result: dict) -> str:
    if not result.get("ok"):
        return (
            f"Novelas run FAILED (mode {result.get('mode')}, batch {result.get('batch')}): "
            f"{result.get('error') or 'unknown error'}"
        )
    suffix = " (dry run - nothing changed)" if result.get("dry_run") else ""
    library = (result.get("library") or {}).get("name")
    lines = [
        f"Novelas run finished{suffix}",
        f"mode {result.get('mode')} | {library} | batch {result.get('batch')}",
        f"imported {result.get('imported')} | duplicates {result.get('skipped_duplicates')} "
        f"| pdfs {result.get('pdfs_created')} | failed {result.get('failed')}",
    ]
    other = (result.get("routed") or {}).get("Other") or []
    if other:
        shown = ", ".join(os.path.basename(path) for path in other[:5])
        more = f" (+{len(other) - 5} more)" if len(other) > 5 else ""
        lines.append(f"routed to Other: {shown}{more}")
    if result.get("error"):
        lines.append(f"error: {result['error']}")
    run_dir = os.path.basename(result.get("run_dir") or "")
    if run_dir:
        lines.append(f"run {run_dir}")
    return "\n".join(lines)


def notify_result(cfg: dict, result: dict) -> None:
    """Post the run summary to a Discord webhook. Never fails the run."""
    url = (os.environ.get("NOVELAS_NOTIFY_WEBHOOK") or cfg.get("notify_webhook") or "").strip()
    if not url:
        return
    host = urllib.parse.urlparse(url).hostname or ""
    if not (host == "discord.com" or host.endswith(".discord.com")
            or host == "discordapp.com" or host.endswith(".discordapp.com")):
        log("notify skipped: webhook host is not discord.com")
        return
    try:
        body = json.dumps({"content": notify_text(result)[:1900]}).encode("utf-8")
        request = urllib.request.Request(
            url, data=body,
            headers={
                "Content-Type": "application/json",
                # Cloudflare rejects Python's default UA with error 1010.
                "User-Agent": "DiscordBot (https://github.com/homelab/novelas, 1.1.0)",
            },
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=15) as response:  # noqa: S310
            ok = 200 <= response.status < 300
        log("notify sent" if ok else f"notify rejected: HTTP {response.status}")
    except Exception as exc:  # noqa: BLE001
        log(f"notify failed: {type(exc).__name__}: {exc}")


def cmd_run(args) -> int:
    global JSON_MODE
    JSON_MODE = bool(args.json)
    cfg = load_config()
    started = time.time()
    preset = apply_preset(cfg, args)

    mode = args.mode or ask_mode()
    for key in ("calibre_library", "kavita_export", "kavita_db"):
        if not os.path.exists(cfg[key]):
            raise SystemExit(f"missing path ({key}): {cfg[key]}")

    library = resolve_library(cfg, args.library)
    cfg["kavita_library_id"] = library["id"]
    filter_user = resolve_filter_user(cfg, args.filter_user)
    cfg["filter_user"] = filter_user["name"]
    visible = {entry["name"] for entry in filter_user["libraries"]}
    if visible and library["name"] not in visible:
        raise SystemExit(
            f"{filter_user['name']} cannot see library {library['name']!r} "
            f"(visible: {', '.join(sorted(visible))})"
        )

    batch_name = select_batch(cfg, args, preset)
    source = args.source or (f"{inbox_root(cfg)}/{batch_name}" if batch_name else None)

    lock_handle = acquire_lock(cfg)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    run_dir = os.path.join(cfg["staging_root"], f"{stamp}-mode{mode}")
    os.makedirs(run_dir, exist_ok=True)
    log(f"run directory: {run_dir}")

    lines = [
        f"Novelas pipeline run {stamp}",
        f"mode={mode}",
        f"library={library['name']} ({library['id']})",
        f"filter_user={filter_user['name']} ({filter_user['filters']} filters)",
        f"batch={batch_name or '(none)'}",
        f"source={source or '(none)'}",
        f"preset={args.preset or '(none)'}",
        f"dry_run={bool(args.dry_run)}",
    ]
    result = {
        "ok": False,
        "mode": mode,
        "batch": batch_name,
        "library": library,
        "filter_user": filter_user["name"],
        "dry_run": bool(args.dry_run),
        "imported": 0,
        "skipped_duplicates": 0,
        "pdfs_created": 0,
        "failed": 0,
        "routed": {"Other": [], "Crossovers": []},
        "run_dir": run_dir,
        "report": os.path.join(run_dir, "report.txt"),
        "error": None,
    }
    records = None
    exit_status = 0

    try:
        if mode in ("1", "3") and not args.dry_run:
            backup_databases(cfg, os.path.join(cfg["archive_root"], f"{stamp}-pre-import"))

        epubs = []
        if source:
            epubs = stage_source(cfg, source, run_dir)

        if mode in ("1", "3"):
            if not epubs:
                raise SystemExit("mode 1/3 needs --source, --batch or an inbox batch")
            imported, skipped = import_to_kavita(cfg, run_dir, epubs, args)
            result["imported"] = len(imported)
            result["skipped_duplicates"] = len(skipped)
            lines += [f"imported={len(imported)}", f"skipped={len(skipped)}"]
            lines += [f"skip: {name} ({reason})" for name, reason in skipped]
            if mode == "3":
                records = imported

        if mode in ("2", "3"):
            if source and mode == "2":
                synth = []
                cli_tags = parse_tag_argument(args.tags)
                fandom = load_fandom_map(cfg)
                for epub in epubs:
                    meta = read_opf(epub)
                    rel = os.path.relpath(epub, os.path.join(run_dir, "epub"))
                    shows = shows_for_tags(cfg, meta["subjects"] or cli_tags, fandom)
                    parent = choose_parent(cfg, shows)
                    synth.append({
                        "epub": epub,
                        "rel": rel,
                        "title": meta["title"],
                        "author": meta["author"],
                        "authors": " & ".join(meta["authors"]) or meta["author"],
                        "series": meta["series"],
                        "index": meta["index"],
                        "summary": meta["summary"],
                        "language": meta["language"],
                        "tags": meta["subjects"] or cli_tags,
                    })
                records = synth
            pdf_result = build_pdfs(cfg, run_dir, records, args)
            result["pdfs_created"] = pdf_result["created"]
            result["failed"] = len(pdf_result.get("failed") or [])
            lines.append(f"pdfs_created={pdf_result['created']}")
            for item in pdf_result.get("items", []):
                if item["parent"] in result["routed"]:
                    result["routed"][item["parent"]].append(item["rel_pdf"])
            if result["failed"]:
                exit_status = 2

        result["ok"] = True
        log(f"done: mode={mode}")

        if batch_name and not args.dry_run:
            archive_batch(cfg, batch_name, "_done")
    except SystemExit as exc:
        result["error"] = str(exc) or "aborted"
        lines.append(f"ERROR: {result['error']}")
        exit_status = 1
        log(f"aborted: {result['error']}")
        if batch_name and not args.dry_run:
            try:
                archive_batch(cfg, batch_name, "_failed")
            except Exception as archive_error:  # noqa: BLE001
                log(f"could not archive failed batch: {archive_error}")
    except Exception as exc:  # noqa: BLE001
        result["error"] = f"{type(exc).__name__}: {exc}"
        lines.append(f"ERROR: {result['error']}")
        exit_status = 1
        log(f"failed: {result['error']}")
        if batch_name and not args.dry_run:
            try:
                archive_batch(cfg, batch_name, "_failed")
            except Exception as archive_error:  # noqa: BLE001
                log(f"could not archive failed batch: {archive_error}")
    finally:
        result["duration_seconds"] = round(time.time() - started, 1)
        write_report(run_dir, lines, cfg)
        result_path = os.path.join(run_dir, "result.json")
        with open(result_path, "w", encoding="utf-8") as fh:
            json.dump(result, fh, ensure_ascii=False, indent=2)
        mirror = os.environ.get("NOVELAS_RESULT_PATH")
        if mirror:
            os.makedirs(os.path.dirname(mirror), exist_ok=True)
            shutil.copy2(result_path, mirror)
        lock_handle.close()
        try:
            notify_result(cfg, result)
        except Exception as notify_error:  # noqa: BLE001
            log(f"notify failed: {notify_error}")

    if JSON_MODE:
        print(json.dumps(result, ensure_ascii=False))
    return exit_status


def cmd_inbox(args) -> int:
    cfg = load_config()
    root = ensure_inbox(cfg, create=args.init)
    entries = inbox_entries(cfg) if not args.init else []
    if args.json:
        print(json.dumps({"inbox": root, "batches": entries}, ensure_ascii=False))
        return 0
    print(f"inbox: {root}")
    if not entries:
        print("  (empty)")
        return 0
    for entry in entries:
        size = entry["bytes"] / (1024 * 1024)
        print(
            f"  {entry['name']:<40} {entry['kind']:<4} "
            f"{entry['epubs']:>4} epub  {size:>7.1f} MiB  {entry['modified_iso']}"
        )
    return 0


def cmd_libraries(args) -> int:
    cfg = load_config()
    libraries = list_libraries(cfg)
    users = list_filter_users(cfg)
    if args.json:
        print(json.dumps({"libraries": libraries, "users": users}, ensure_ascii=False))
        return 0
    for library in libraries:
        marker = " *" if library["id"] == cfg["kavita_library_id"] else ""
        print(f"{library['id']:>3}  {library['name']}{marker}")
    return 0


def cmd_users(args) -> int:
    cfg = load_config()
    users = list_filter_users(cfg)
    if args.json:
        print(json.dumps({"users": users}, ensure_ascii=False))
        return 0
    if not users:
        print("no user owns Smart Filters")
        return 0
    for user in users:
        visible = ", ".join(lib["name"] for lib in user["libraries"]) or "no libraries"
        print(f"{user['name']}  filters={user['filters']}  libraries={visible}")
    return 0


def cmd_status(_args) -> int:
    cfg = load_config()
    book_count = 0
    db_path = os.path.join(cfg["calibre_library"], "metadata.db")
    if os.path.exists(db_path):
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            book_count = con.execute("select count(*) from books").fetchone()[0]
        finally:
            con.close()
    counts = kavita_counts(cfg)
    pdfs = len(nextcloud_pdfs(cfg))
    print(f"calibre books   : {book_count}")
    print(f"kavita series   : {counts['series']}")
    print(f"kavita files    : {counts['files']}")
    print(f"kavita errors   : {counts['media_errors']}")
    print(f"nextcloud pdfs  : {pdfs}")
    return 0


def cmd_filters(args) -> int:
    cfg = load_config()
    user = resolve_filter_user(cfg, getattr(args, "filter_user", None))
    id_to_shows, _ = load_fandom_map(cfg, user["name"])
    shows = sorted({show for group in id_to_shows.values() for show in group})
    for show in shows:
        parent = cfg["parent_of"].get(show)
        print(f"{show}" + (f"  -> {parent}" if parent else ""))
    print(f"{user['name']}: {len(shows)} shows")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Novelas import and PDF pipeline")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="run the pipeline")
    run.add_argument("--mode", choices=["1", "2", "3"], help="1=Kavita import, 2=PDFs, 3=both")
    run.add_argument("--source", help="host path, or Nextcloud path (Kavita/Books or the inbox)")
    run.add_argument("--batch", help="inbox batch name (folder or .zip) under Kavita/imports")
    run.add_argument("--library", help="Kavita library name or id (default from config)")
    run.add_argument("--filter-user", dest="filter_user", help="Kavita user whose Smart Filters define the shows")
    run.add_argument("--preset", help="named preset from config.json (e.g. wife)")
    run.add_argument("--any-batch", dest="any_batch", action="store_true",
                     help="ignore the preset's batch prefix/age guard")
    run.add_argument("--tags", help="fallback fandom tags for EPUBs without <dc:subject>")
    run.add_argument("--force", action="store_true", help="recreate PDFs that already exist")
    run.add_argument("--dry-run", action="store_true", help="analyze and report without changing anything")
    run.add_argument("--yes", action="store_true", help="skip the interactive confirmation")
    run.add_argument("--json", action="store_true", help="machine-readable result on stdout")
    run.set_defaults(func=cmd_run)

    inbox = sub.add_parser("inbox", help="list batches waiting in the Nextcloud inbox")
    inbox.add_argument("--init", action="store_true", help="create the inbox if missing")
    inbox.add_argument("--json", action="store_true")
    inbox.set_defaults(func=cmd_inbox)

    libraries = sub.add_parser("libraries", help="list Kavita libraries")
    libraries.add_argument("--json", action="store_true")
    libraries.set_defaults(func=cmd_libraries)

    users = sub.add_parser("users", help="list Kavita users that own Smart Filters")
    users.add_argument("--json", action="store_true")
    users.set_defaults(func=cmd_users)

    status = sub.add_parser("status", help="show current counts")
    status.set_defaults(func=cmd_status)

    filters = sub.add_parser("filters", help="list fandom shows and their parent folders")
    filters.add_argument("--filter-user", dest="filter_user", help="Kavita user (default from config)")
    filters.set_defaults(func=cmd_filters)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())

