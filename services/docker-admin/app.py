#!/usr/bin/env python3
"""docker-admin — narrow, token-authenticated Docker administration helper.

Phase 3 (KORA/Hermes controlled homelab administration).

This is the only container on the KORA/Hermes administration path that receives
``/var/run/docker.sock``. Hermes and KORA never receive the socket; they can
only call the whitelisted HTTP operations below. (Several unrelated host
services such as portainer/traefik already mount the socket for their own
purposes; Phase 3 does not change those.) There is deliberately **no generic
Docker proxy**: the helper builds fixed ``docker`` / ``docker compose`` argv
from validated arguments.

Exposed (all require ``Authorization: Bearer <token>`` except ``/healthz``):

  GET  /healthz
  GET  /containers
  GET  /containers/<name>
  GET  /containers/<name>/logs?tail=N
  GET  /images/<ref>
  GET  /networks
  GET  /networks/<name>
  GET  /volumes
  GET  /volumes/<name>
  POST /containers/<name>/restart    {"confirm": true}
  POST /compose/validate             {"project": "...", "service": "..." (optional)}
  POST /compose/up                   {"project": "...", "service": "..." (optional), "confirm": true}
  GET  /audit/compose                read-only Compose-project vs container drift audit
  GET  /repo/services                list project dirs with a Compose file (no contents)
  GET  /repo/service/<project>/<file>  raw allowlisted file (Compose or .env.example)
  POST /repo/service/<project>/<file>  {"content": "...", "confirm": true}
  POST /repo/service/<project>/<file>/restore  {"backup": "<name>", "confirm": true}
  POST /repo/project/<project>/rename  {"new_name": "...", "confirm": true}
  POST /containers/<name>/start      {"confirm": true}
  POST /containers/<name>/stop       {"confirm": true, "timeout": 20}
  POST /jobs/novelas/<job-id>/cancel {"confirm": true}
  POST /jobs/novelas                 {"mode": "1|2|3", "batch": "...", "preset": "...",
                                      "library": "...", "filter_user": "...",
                                      "dry_run": false, "confirm": true}
  GET  /jobs/novelas                 recent Novelas jobs
  GET  /jobs/novelas/<job-id>        one job: state, logs tail, result JSON

Intentionally NOT exposed: rm/delete, rmi, volume/network removal, prune,
exec, attach, kill, build, pull, push, arbitrary ``docker <anything>``, or
arbitrary Docker API paths.

``/jobs/novelas`` is a single named operation, not a general exec: the pipeline
argv is built here from validated enums, the mounts and image are fixed in this
file, and the request never reaches a shell.
"""

from __future__ import annotations

import difflib
import hmac
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

VERSION = "1.5.2"

PORT = int(os.environ.get("DOCKER_ADMIN_PORT", "8765"))
REPO = os.environ.get("DOCKER_ADMIN_REPO", "/repo")
SERVICES_DIR = os.path.join(REPO, "services")
DOCKER = os.environ.get("DOCKER_ADMIN_DOCKER", "/usr/local/bin/docker")
TOKEN = os.environ.get("DOCKER_ADMIN_TOKEN", "").strip()

if not TOKEN:
    print("FATAL: DOCKER_ADMIN_TOKEN is not set", file=sys.stderr, flush=True)
    raise SystemExit(2)

COMPOSE_FILES = ("compose.yaml", "compose.yml", "docker-compose.yml")
# The only files KORA may read or write under services/<project>/. `.env` is
# deliberately absent: the helper can read it for Compose substitution, but the
# HTTP API must never return it or accept it as a write target.
SERVICE_FILE_ALLOWLIST = COMPOSE_FILES + (".env.example",)
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
PROJECT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/@-]*$")
BACKUP_FILENAME_RE = re.compile(r"^.+\.bak-\d{14}-[a-f0-9]{4}$")

CMD_TIMEOUT = int(os.environ.get("DOCKER_ADMIN_TIMEOUT", "90"))
MAX_LOG_TAIL = 1000
DEFAULT_LOG_TAIL = 100
MAX_OUTPUT_BYTES = 200_000
MAX_SERVICE_FILE_BYTES = 200_000
MAX_BODY_BYTES = 400_000
BACKUP_DIR_NAME = ".kora-backups"

# Control-plane / self-reference protection. These must not be lifecycle-managed
# through this helper (a model must not restart the brain or its own tool).
DENY_RESTART = {"hermes", "docker-admin"}
DENY_DEPLOY_PROJECTS = {"hermes", "docker-admin", "taskbridge"}
DENY_WRITE_PROJECTS = DENY_DEPLOY_PROJECTS

# --- Novelas job runner ---------------------------------------------------- #
# One named operation, not a general exec. The caller may pick a mode, a batch
# name, a library name and a filter user; image, mounts, entrypoint and argv
# shape are fixed here. Nothing is passed through a shell.
NOVELAS_IMAGE = os.environ.get(
    "DOCKER_ADMIN_NOVELAS_IMAGE", "lscr.io/linuxserver/calibre:latest"
)
NOVELAS_SCRIPT_DIR = os.path.join(REPO, "scripts", "kavita-import")
# Host-side path of the same directory. The helper sees /repo, but the Docker
# daemon resolves -v sources on the host, so job mounts must use this path.
NOVELAS_HOST_REPO = os.environ.get(
    "DOCKER_ADMIN_HOST_REPO", "/home/fatherfrank/projects/homelab"
)
NOVELAS_SCRIPT_DIR_HOST = os.path.join(NOVELAS_HOST_REPO, "scripts", "kavita-import")
NOVELAS_FANFIC = "/hive/library/Kavita/fanfic"
# Mount the whole config dir: SQLite needs the -wal/-shm siblings.
NOVELAS_DB_DIR = "/ssd/appdata/kavita/config"
NOVELAS_NC_DATA = "/hive/cloud/data/fatherfranku/files"
NOVELAS_RESULT_DIR = NOVELAS_FANFIC + "/_kavita-import/jobs"
NOVELAS_LABEL = "com.homelab.job=novelas"
NOVELAS_JOB_PREFIX = "novelas-job-"
NOVELAS_MODES = {"1", "2", "3"}
NOVELAS_KEEP_EXITED = 25
# Optional Discord webhook. This container sits on an internal-only network,
# so it never posts the notification itself; it passes the URL to the job
# container, which has normal egress and reports its own result.
NOVELAS_WEBHOOK = os.environ.get("NOVELAS_NOTIFY_WEBHOOK", "").strip()

JOB_ID_RE = re.compile(r"^[a-f0-9]{12}$")
JOB_NAME_RE = re.compile(r"^novelas-job-[a-f0-9]{12}$")
BATCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
PRESET_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
NAME_ARG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}$")


class AdminError(Exception):
    def __init__(self, status: int, message: str, **extra):
        super().__init__(message)
        self.status = status
        self.message = message
        self.extra = extra


def _run(argv, timeout: int = CMD_TIMEOUT, cwd=None):
    """Run a fixed argv (never a shell string). Returns (rc, stdout, stderr)."""
    try:
        proc = subprocess.run(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            text=True,
            cwd=cwd,
        )
    except FileNotFoundError:
        return 127, "", "docker-cli-not-found"
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"
    out = proc.stdout or ""
    err = proc.stderr or ""
    if len(out) > MAX_OUTPUT_BYTES:
        out = out[:MAX_OUTPUT_BYTES] + "\n...[truncated]"
    if len(err) > MAX_OUTPUT_BYTES:
        err = err[:MAX_OUTPUT_BYTES] + "\n...[truncated]"
    return proc.returncode, out, err


SECRET_MARKERS = ("password", "passwd", "token", "secret", "api_key", "apikey", "credential")


def _sanitize_labels(labels):
    """Redact label VALUES whose key name looks secret-bearing."""
    if not isinstance(labels, dict):
        return {}
    out = {}
    for k, v in labels.items():
        if isinstance(k, str) and any(m in k.lower() for m in SECRET_MARKERS):
            out[k] = "***redacted***"
        else:
            out[k] = v
    return out


def _sanitize_inspect(obj: dict) -> dict:
    state = obj.get("State") or {}
    host = obj.get("HostConfig") or {}
    nets = (obj.get("NetworkSettings") or {}).get("Networks") or {}
    cfg = obj.get("Config") or {}
    mounts = []
    for m in obj.get("Mounts") or []:
        mounts.append(
            {
                "type": m.get("Type"),
                "source": m.get("Source"),
                "destination": m.get("Destination"),
                "mode": m.get("Mode"),
                "rw": m.get("RW"),
            }
        )
    health = None
    if isinstance(state.get("Health"), dict):
        health = state["Health"].get("Status")
    return {
        "id": (obj.get("Id") or "")[:12],
        "name": (obj.get("Name") or "").lstrip("/"),
        "created": obj.get("Created"),
        "image": cfg.get("Image"),
        "image_id": (obj.get("Image") or "")[:19],
        "state": {
            "status": state.get("Status"),
            "running": state.get("Running"),
            "restarting": state.get("Restarting"),
            "exit_code": state.get("ExitCode"),
            "started_at": state.get("StartedAt"),
            "finished_at": state.get("FinishedAt"),
            "health": health,
            "dead": state.get("Dead"),
        },
        "restart_policy": (host.get("RestartPolicy") or {}).get("Name"),
        "networks": sorted(nets.keys()),
        "ports": (obj.get("NetworkSettings") or {}).get("Ports") or {},
        "mounts": mounts,
        "labels": _sanitize_labels(cfg.get("Labels")),
        # Env VALUES are never returned; only the keys (names).
        "env_keys": sorted(
            [(e.split("=", 1)[0]) for e in (cfg.get("Env") or []) if e]
        ),
        "cmd": cfg.get("Cmd"),
        "entrypoint": cfg.get("Entrypoint"),
    }


def _list_containers() -> dict:
    fmt = "{{.Names}}\t{{.State}}\t{{.Status}}\t{{.Image}}\t{{.Networks}}\t{{.Ports}}"
    rc, out, err = _run([DOCKER, "ps", "--all", "--format", fmt])
    if rc != 0:
        raise AdminError(502, "docker-unavailable", detail=err.strip()[:500])
    items = []
    for line in out.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        while len(parts) < 6:
            parts.append("")
        items.append(
            {
                "name": parts[0],
                "state": parts[1],
                "status": parts[2],
                "image": parts[3],
                "networks": [n for n in parts[4].split(",") if n],
                "ports": parts[5],
            }
        )
    return {"service": "docker-admin", "count": len(items), "containers": items}


def _inspect_container(name: str) -> dict:
    rc, out, err = _run([DOCKER, "inspect", name])
    if rc != 0:
        # Do NOT translate "inspect failed" into "container does not exist".
        raise AdminError(502, "inspect-failed", target=name, detail=err.strip()[:500])
    try:
        data = json.loads(out)
    except Exception:
        raise AdminError(502, "inspect-unparseable", target=name)
    if not data:
        raise AdminError(404, "container-not-found", target=name)
    return {"service": "docker-admin", "container": _sanitize_inspect(data[0])}


def _container_logs(name: str, tail: int) -> dict:
    rc, out, err = _run(
        [DOCKER, "logs", "--tail", str(tail), "--timestamps", name], timeout=30
    )
    if rc != 0:
        raise AdminError(502, "logs-unavailable", target=name, detail=err.strip()[:500])
    # Docker writes container stderr to our stderr; treat both as logs.
    text = (out + err).strip()
    return {
        "service": "docker-admin",
        "container": name,
        "tail": tail,
        "lines": len(text.splitlines()) if text else 0,
        "logs": text,
    }


def _image_info(ref: str) -> dict:
    rc, out, err = _run([DOCKER, "image", "inspect", ref])
    if rc != 0:
        # Try resolving a container name -> its image, then inspect that.
        rc2, out2, _ = _run([DOCKER, "inspect", ref])
        if rc2 == 0:
            try:
                cfg = json.loads(out2)[0].get("Config") or {}
                image_ref = cfg.get("Image")
            except Exception:
                image_ref = None
            if image_ref and REF_RE.match(image_ref):
                return _image_info(image_ref)
        raise AdminError(502, "image-inspect-failed", target=ref, detail=err.strip()[:500])
    try:
        data = json.loads(out)
    except Exception:
        raise AdminError(502, "image-unparseable", target=ref)
    if not data:
        raise AdminError(404, "image-not-found", target=ref)
    img = data[0]
    return {
        "service": "docker-admin",
        "image": {
            "id": (img.get("Id") or "")[:19],
            "tags": img.get("RepoTags") or [],
            "digests": img.get("RepoDigests") or [],
            "size": img.get("Size"),
            "created": img.get("Created"),
            "architecture": img.get("Architecture"),
            "os": img.get("Os"),
            "labels": _sanitize_labels(img.get("Config", {}).get("Labels")),
        },
    }


def _list_networks() -> dict:
    rc, out, err = _run(
        [DOCKER, "network", "ls", "--format", "{{.Name}}\t{{.Driver}}\t{{.Scope}}"]
    )
    if rc != 0:
        raise AdminError(502, "docker-unavailable", detail=err.strip()[:500])
    items = []
    for line in out.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        while len(parts) < 3:
            parts.append("")
        items.append({"name": parts[0], "driver": parts[1], "scope": parts[2]})
    return {"service": "docker-admin", "count": len(items), "networks": items}


def _inspect_network(name: str) -> dict:
    rc, out, err = _run([DOCKER, "network", "inspect", name])
    if rc != 0:
        raise AdminError(502, "network-inspect-failed", target=name, detail=err.strip()[:500])
    try:
        data = json.loads(out)[0]
    except Exception:
        raise AdminError(502, "network-unparseable", target=name)
    containers = []
    for cname, c in (data.get("Containers") or {}).items():
        containers.append({"name": cname, "ipv4": (c or {}).get("IPv4Address")})
    return {
        "service": "docker-admin",
        "network": {
            "name": data.get("Name"),
            "id": (data.get("Id") or "")[:12],
            "driver": data.get("Driver"),
            "scope": data.get("Scope"),
            "internal": data.get("Internal"),
            "subnets": [i.get("Subnet") for i in ((data.get("IPAM") or {}).get("Config") or [])],
            "containers": containers,
        },
    }


def _list_volumes() -> dict:
    rc, out, err = _run(
        [DOCKER, "volume", "ls", "--format", "{{.Name}}\t{{.Driver}}\t{{.Scope}}"]
    )
    if rc != 0:
        raise AdminError(502, "docker-unavailable", detail=err.strip()[:500])
    items = []
    for line in out.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        while len(parts) < 3:
            parts.append("")
        items.append({"name": parts[0], "driver": parts[1], "scope": parts[2]})
    return {"service": "docker-admin", "count": len(items), "volumes": items}


def _inspect_volume(name: str) -> dict:
    rc, out, err = _run([DOCKER, "volume", "inspect", name])
    if rc != 0:
        raise AdminError(502, "volume-inspect-failed", target=name, detail=err.strip()[:500])
    try:
        data = json.loads(out)[0]
    except Exception:
        raise AdminError(502, "volume-unparseable", target=name)
    return {
        "service": "docker-admin",
        "volume": {
            "name": data.get("Name"),
            "driver": data.get("Driver"),
            "scope": data.get("Scope"),
            "mountpoint": data.get("Mountpoint"),
            "labels": _sanitize_labels(data.get("Labels")),
        },
    }


def _project_dir(project: str, *, must_exist: bool = True) -> str:
    """Resolve one project directory, confined to SERVICES_DIR."""
    if not PROJECT_RE.match(project or ""):
        raise AdminError(400, "invalid-project", target=project)
    root = os.path.realpath(SERVICES_DIR)
    base = os.path.realpath(os.path.join(root, project))
    if not (base == root or base.startswith(root + os.sep)):
        raise AdminError(400, "project-outside-services", target=project)
    if must_exist and not os.path.isdir(base):
        raise AdminError(404, "project-not-found", target=project)
    return base


def _compose_file(project: str) -> str:
    base = _project_dir(project)
    for fname in COMPOSE_FILES:
        candidate = os.path.join(base, fname)
        if os.path.isfile(candidate) and not os.path.islink(candidate):
            return candidate
    raise AdminError(404, "compose-file-not-found", target=project)


def _service_file_path(project: str, filename: str, *, must_exist: bool = True,
                       allow_missing_dir: bool = False) -> str:
    """Resolve one allowlisted service file; reject symlinks and hardlinked templates."""
    if filename not in SERVICE_FILE_ALLOWLIST:
        raise AdminError(400, "file-not-allowed", file=filename,
                         allowed=list(SERVICE_FILE_ALLOWLIST))
    base = _project_dir(project, must_exist=not allow_missing_dir)
    path = os.path.join(base, filename)
    if os.path.islink(path):
        raise AdminError(400, "symlink-rejected", file=filename,
                         reason="service files must be regular files, not symlinks")
    if os.path.exists(path):
        if not os.path.isfile(path):
            raise AdminError(400, "not-a-file", file=filename)
        real = os.path.realpath(path)
        if not (real == base or real.startswith(base + os.sep)):
            raise AdminError(400, "file-outside-project", file=filename)
        if filename == ".env.example" and os.stat(path).st_nlink > 1:
            raise AdminError(400, "hardlink-rejected", file=filename,
                             reason=".env.example must not be a hard link")
    elif must_exist:
        raise AdminError(404, "file-not-found", file=filename)
    return path


def _list_projects() -> dict:
    """List project directories that contain a Compose file. No contents, no extra paths."""
    root = os.path.realpath(SERVICES_DIR)
    try:
        with os.scandir(root) as scan:
            entries = sorted(scan, key=lambda e: e.name)
    except OSError as exc:
        raise AdminError(500, "services-dir-unreadable", detail=str(exc)[:200])
    projects = []
    for entry in entries:
        if not entry.is_dir(follow_symlinks=False) or not PROJECT_RE.match(entry.name):
            continue
        try:
            compose = _compose_file(entry.name)
        except AdminError:
            continue
        has_env_example = False
        try:
            _service_file_path(entry.name, ".env.example", must_exist=True)
            has_env_example = True
        except AdminError:
            pass
        projects.append({
            "name": entry.name,
            "compose_file": os.path.basename(compose),
            "has_env_example": has_env_example,
        })
    return {"service": "docker-admin", "status": "ok",
            "count": len(projects), "projects": projects}


def _read_service_file(project: str, filename: str) -> dict:
    path = _service_file_path(project, filename, must_exist=True)
    size = os.path.getsize(path)
    if size > MAX_SERVICE_FILE_BYTES:
        raise AdminError(413, "file-too-large", file=filename,
                         max_bytes=MAX_SERVICE_FILE_BYTES)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            content = fh.read()
    except UnicodeDecodeError:
        raise AdminError(400, "not-utf8", file=filename)
    return {
        "service": "docker-admin", "status": "ok",
        "project": project, "file": filename,
        "bytes": size, "mtime": os.path.getmtime(path),
        "content": content,
    }


def _validate_compose_text(base: str, content: str) -> None:
    """Validate Compose text with the real plugin before replacing the canonical file."""
    fd, tmp = tempfile.mkstemp(prefix=".compose-check-", suffix=".yaml", dir=base)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        rc, out, err = _run(
            [DOCKER, "compose", "--project-directory", base,
             "-f", tmp, "config", "--quiet"],
            timeout=60, cwd=base,
        )
        if rc != 0:
            raise AdminError(400, "compose-invalid", exit_code=rc,
                             detail=(err or out).strip()[:2000])
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _write_service_file(project: str, filename: str, content: str) -> dict:
    """Validate, back up, then atomically replace one allowlisted service file."""
    if project in DENY_WRITE_PROJECTS:
        raise AdminError(403, "write-target-denied", target=project,
                         reason="control-plane project is not writable through this helper")
    if filename not in SERVICE_FILE_ALLOWLIST:
        raise AdminError(400, "file-not-allowed", file=filename,
                         allowed=list(SERVICE_FILE_ALLOWLIST))
    if not isinstance(content, str) or not content.strip():
        raise AdminError(400, "content-required")
    raw = content.encode("utf-8")
    if len(raw) > MAX_SERVICE_FILE_BYTES:
        raise AdminError(413, "content-too-large", max_bytes=MAX_SERVICE_FILE_BYTES)

    base = _project_dir(project, must_exist=False)
    created = not os.path.isdir(base)
    if created:
        try:
            os.makedirs(base, mode=0o775)
        except FileExistsError:
            created = False
    path = _service_file_path(project, filename, must_exist=False,
                              allow_missing_dir=True)
    if filename in COMPOSE_FILES:
        _validate_compose_text(base, content)

    old = ""
    backup_name = None
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                old = fh.read()
            backup_dir = os.path.join(base, BACKUP_DIR_NAME)
            os.makedirs(backup_dir, mode=0o775, exist_ok=True)
            backup_name = "%s.bak-%s-%s" % (
                filename, time.strftime("%Y%m%d%H%M%S"), secrets.token_hex(2))
            shutil.copy2(path, os.path.join(backup_dir, backup_name))
        except OSError as exc:
            raise AdminError(500, "backup-failed", detail=str(exc)[:200])

    fd, tmp = tempfile.mkstemp(prefix=".write-", suffix=".tmp", dir=base)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        mode = (os.stat(path).st_mode & 0o777) if os.path.exists(path) else 0o644
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass

    diff = "".join(difflib.unified_diff(
        old.splitlines(True), content.splitlines(True),
        fromfile=filename + ".before", tofile=filename + ".after",
    ))[:4000]
    return {
        "service": "docker-admin", "status": "ok",
        "project": project, "file": filename, "created": created,
        "bytes": len(raw), "backup": backup_name, "diff": diff,
        "compose_valid": True if filename in COMPOSE_FILES else None,
    }


def _restore_service_file(project: str, filename: str, backup: str) -> dict:
    if project in DENY_WRITE_PROJECTS:
        raise AdminError(403, "write-target-denied", target=project,
                         reason="control-plane project is not writable through this helper")
    if filename not in SERVICE_FILE_ALLOWLIST:
        raise AdminError(400, "file-not-allowed", file=filename,
                         allowed=list(SERVICE_FILE_ALLOWLIST))
    if not backup or os.path.basename(backup) != backup:
        raise AdminError(400, "invalid-backup", backup=backup)
    expected = re.compile(r"^%s\.bak-\d{14}-[a-f0-9]{4}$" % re.escape(filename))
    if not expected.match(backup):
        raise AdminError(400, "invalid-backup", backup=backup,
                         reason="backup must be <file>.bak-<14-digit-ts>-<4-hex>")
    base = _project_dir(project)
    backup_dir = os.path.join(base, BACKUP_DIR_NAME)
    src = os.path.join(backup_dir, backup)
    if os.path.islink(src) or not os.path.isfile(src):
        raise AdminError(404, "backup-not-found", backup=backup)
    real = os.path.realpath(src)
    if not real.startswith(os.path.realpath(backup_dir) + os.sep):
        raise AdminError(400, "backup-outside-project", backup=backup)
    size = os.path.getsize(src)
    if size > MAX_SERVICE_FILE_BYTES:
        raise AdminError(413, "backup-too-large", backup=backup,
                         max_bytes=MAX_SERVICE_FILE_BYTES)
    with open(src, "r", encoding="utf-8") as fh:
        content = fh.read()
    result = _write_service_file(project, filename, content)
    result["restored_from"] = backup
    return result


def _rename_project(old: str, new: str) -> dict:
    if old in DENY_WRITE_PROJECTS or new in DENY_WRITE_PROJECTS:
        raise AdminError(403, "rename-target-denied", target=old,
                         reason="control-plane project is not renameable through this helper")
    if not PROJECT_RE.match(new or ""):
        raise AdminError(400, "invalid-new-name", target=new)
    old_dir = _project_dir(old)
    root = os.path.realpath(SERVICES_DIR)
    new_dir = os.path.join(root, new)
    if os.path.lexists(new_dir):
        raise AdminError(409, "destination-exists", target=new)
    compose = _compose_file(old)
    os.rename(old_dir, new_dir)
    return {
        "service": "docker-admin", "status": "ok",
        "old": old, "new": new,
        "compose_file": os.path.relpath(
            os.path.join(new_dir, os.path.basename(compose)), REPO),
    }


def _compose_validate(project: str) -> dict:
    path = _compose_file(project)
    rc, out, err = _run(
        [DOCKER, "compose", "--project-directory", os.path.dirname(path),
         "-f", path, "config", "--quiet"],
        timeout=60, cwd=os.path.dirname(path),
    )
    return {
        "service": "docker-admin",
        "project": project,
        "compose_file": os.path.relpath(path, REPO),
        "valid": rc == 0,
        "exit_code": rc,
        "detail": (err or out).strip()[:2000],
    }


def _compose_up(project: str, service: str | None) -> dict:
    if project in DENY_DEPLOY_PROJECTS:
        raise AdminError(403, "deploy-target-denied", target=project,
                         reason="control-plane service is not deployable through this helper")
    path = _compose_file(project)
    project_dir = os.path.dirname(path)
    argv = [DOCKER, "compose", "--project-directory", project_dir,
            "-f", path, "up", "-d", "--no-build"]
    if service:
        if not NAME_RE.match(service):
            raise AdminError(400, "invalid-service", target=service)
        argv.append(service)
    rc, out, err = _run(argv, timeout=CMD_TIMEOUT, cwd=project_dir)
    result = {
        "service": "docker-admin",
        "project": project,
        "compose_file": os.path.relpath(path, REPO),
        "service_name": service,
        "exit_code": rc,
        "ok": rc == 0,
        "output": (out + err).strip()[:4000],
    }
    if rc == 0:
        ps_rc, ps_out, _ = _run(
            [DOCKER, "compose", "--project-directory", project_dir,
             "-f", path, "ps", "--format", "json"],
            timeout=30, cwd=project_dir,
        )
        rows = []
        if ps_rc == 0:
            for line in ps_out.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except Exception:
                    pass
        result["containers"] = rows
    return result


def _restart_container(name: str) -> dict:
    if name in DENY_RESTART:
        raise AdminError(403, "restart-target-denied", target=name,
                         reason="control-plane/self target is not restartable through this helper")
    before = _inspect_container(name)["container"]
    rc, out, err = _run([DOCKER, "restart", "--time", "10", name], timeout=CMD_TIMEOUT)
    result = {
        "service": "docker-admin",
        "target": name,
        "issued": True,
        "exit_code": rc,
        "ok": rc == 0,
        "output": (out + err).strip()[:1000],
        "state_before": before.get("state"),
    }
    # Verify the resulting state; never assume success.
    deadline = time.time() + 30
    after = None
    while time.time() < deadline:
        try:
            after = _inspect_container(name)["container"]
        except AdminError:
            after = None
        status = (after or {}).get("state", {}).get("status")
        health = (after or {}).get("state", {}).get("health")
        if status == "running" and health in (None, "healthy"):
            break
        time.sleep(2)
    result["state_after"] = (after or {}).get("state")
    result["started_at_after"] = (after or {}).get("state", {}).get("started_at")
    return result


def _container_lifecycle(name: str, action: str, timeout: int = 20) -> dict:
    """Start or stop one container, then verify the resulting state."""
    _valid_container_name(name)
    if name in DENY_RESTART:
        raise AdminError(403, "lifecycle-target-denied", target=name,
                         reason="control-plane/self target is not manageable through this helper")
    argv = [DOCKER, action]
    if action == "stop":
        argv += ["--time", str(timeout)]
    argv.append(name)
    before = _inspect_container(name)["container"]
    rc, out, err = _run(argv, timeout=CMD_TIMEOUT)
    expected = "running" if action == "start" else "exited"
    deadline = time.time() + 30
    after = None
    while time.time() < deadline:
        try:
            after = _inspect_container(name)["container"]
        except AdminError:
            after = None
        status = (after or {}).get("state", {}).get("status")
        if status == expected:
            break
        if action == "stop" and status in ("exited", "created", "dead"):
            break
        time.sleep(2)
    state_after = (after or {}).get("state") or {}
    return {
        "service": "docker-admin",
        "action": action,
        "target": name,
        "issued": True,
        "exit_code": rc,
        "ok": rc == 0 and state_after.get("status") in (expected, "created", "dead"),
        "output": (out + err).strip()[:500],
        "state_before": before.get("state"),
        "state_after": state_after,
    }


def _novelas_cancel(job_id: str) -> dict:
    """Stop a running Novelas job container. The inbox batch is left in place."""
    if not JOB_ID_RE.match(job_id or ""):
        raise AdminError(400, "invalid-job-id")
    name = NOVELAS_JOB_PREFIX + job_id
    current = _novelas_job(job_id)  # 404 when the container does not exist
    state = current["state"]
    if not state.get("running"):
        return {
            "service": "docker-admin",
            "job_id": job_id,
            "cancelled": False,
            "reason": "job is not running",
            "state": state,
        }
    rc, out, err = _run([DOCKER, "stop", "--time", "20", name], timeout=CMD_TIMEOUT)
    deadline = time.time() + 30
    after = None
    while time.time() < deadline:
        try:
            after = _novelas_job(job_id)
        except AdminError:
            after = None
        if after and not after["state"].get("running"):
            break
        time.sleep(2)
    after_state = (after or {}).get("state") or {}
    return {
        "service": "docker-admin",
        "job_id": job_id,
        "cancelled": bool(rc == 0 and not after_state.get("running")),
        "exit_code": rc,
        "output": (out + err).strip()[:500],
        "state": after_state,
        "note": "a cancelled run leaves its batch in the Nextcloud inbox; "
                "a partially imported book may need manual review",
    }


def _novelas_argv(body: dict):
    """Validate a Novelas request and return (argv, meta). Enums only."""
    mode = str(body.get("mode") or "").strip()
    if mode not in NOVELAS_MODES:
        raise AdminError(400, "invalid-mode", allowed=sorted(NOVELAS_MODES))

    preset = body.get("preset")
    batch = body.get("batch")
    if preset is not None:
        preset = str(preset).strip()
        if not PRESET_RE.match(preset):
            raise AdminError(400, "invalid-preset")
    if batch is not None:
        batch = str(batch).strip()
        if not BATCH_RE.match(batch):
            raise AdminError(400, "invalid-batch")
    if not preset and not batch:
        raise AdminError(400, "batch-or-preset-required",
                         detail="give a batch name from the inbox, or a preset")

    dry_run = body.get("dry_run") is True
    argv = ["run", "--json", "--mode", mode]
    if preset:
        argv += ["--preset", preset]
    if batch:
        argv += ["--batch", batch]
    for field, flag in (("library", "--library"), ("filter_user", "--filter-user")):
        value = body.get(field)
        if value:
            value = str(value).strip()
            if not NAME_ARG_RE.match(value):
                raise AdminError(400, f"invalid-{field.replace('_', '-')}")
            argv += [flag, value]
    argv.append("--dry-run" if dry_run else "--yes")
    return argv, {
        "mode": mode,
        "preset": preset,
        "batch": batch,
        "dry_run": dry_run,
    }


def _prune_novelas_jobs(keep: int = NOVELAS_KEEP_EXITED) -> int:
    """Remove only this helper's own exited job containers, oldest first."""
    rc, out, _ = _run([
        DOCKER, "ps", "--all",
        "--filter", "label=" + NOVELAS_LABEL,
        "--filter", "status=exited",
        "--format", "{{.Names}}",
    ])
    if rc != 0:
        return 0
    names = [n for n in out.split() if JOB_NAME_RE.match(n)]
    removed = 0
    for name in names[keep:]:
        rm_rc, _, _ = _run([DOCKER, "rm", name], timeout=30)
        if rm_rc == 0:
            removed += 1
    return removed


def _novelas_start(body: dict) -> dict:
    dry_run = body.get("dry_run") is True
    if not dry_run and body.get("confirm") is not True:
        raise AdminError(400, "confirmation-required")
    argv, meta = _novelas_argv(body)
    if not os.path.isdir(NOVELAS_SCRIPT_DIR):
        raise AdminError(503, "pipeline-not-mounted", path=NOVELAS_SCRIPT_DIR)

    _prune_novelas_jobs()
    job_id = secrets.token_hex(6)
    name = NOVELAS_JOB_PREFIX + job_id
    result_path = f"{NOVELAS_RESULT_DIR}/{job_id}.json"
    cmd = [
        DOCKER, "run", "-d",
        "--name", name,
        "--label", NOVELAS_LABEL,
        "--label", "com.homelab.job.id=" + job_id,
        "--user", "1000:1000",
        "--group-add", "999",
        "-e", "HOME=/tmp",
        "-e", "NOVELAS_RESULT_PATH=" + result_path,
    ]
    if NOVELAS_WEBHOOK:
        cmd += ["-e", "NOVELAS_NOTIFY_WEBHOOK=" + NOVELAS_WEBHOOK]
    cmd += [
        "-v", f"{NOVELAS_FANFIC}:{NOVELAS_FANFIC}",
        "-v", f"{NOVELAS_DB_DIR}:{NOVELAS_DB_DIR}:ro",
        "-v", f"{NOVELAS_NC_DATA}:{NOVELAS_NC_DATA}",
        "-v", f"{NOVELAS_SCRIPT_DIR_HOST}:/app:ro",
        "-v", "/var/run/docker.sock:/var/run/docker.sock",
        "--entrypoint", "python3",
        NOVELAS_IMAGE,
        "/app/novelas.py",
    ] + argv
    rc, out, err = _run(cmd, timeout=60)
    if rc != 0:
        raise AdminError(502, "job-start-failed", detail=(err or out).strip()[:500])
    return {
        "service": "docker-admin",
        "job_id": job_id,
        "container": name,
        "status": "started",
        "request": meta,
        "argv": argv,
        "poll": f"/jobs/novelas/{job_id}",
    }


def _novelas_jobs(limit: int = 20) -> dict:
    fmt = "{{.Names}}\t{{.State}}\t{{.Status}}\t{{.CreatedAt}}"
    rc, out, err = _run([
        DOCKER, "ps", "--all",
        "--filter", "label=" + NOVELAS_LABEL,
        "--format", fmt,
    ])
    if rc != 0:
        raise AdminError(502, "job-list-failed", detail=err.strip()[:500])
    items = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) < 4 or not JOB_NAME_RE.match(parts[0]):
            continue
        items.append({
            "job_id": parts[0][len(NOVELAS_JOB_PREFIX):],
            "state": parts[1],
            "status": parts[2],
            "created": parts[3],
        })
    return {"service": "docker-admin", "count": len(items), "jobs": items[:limit]}


def _novelas_job(job_id: str) -> dict:
    if not JOB_ID_RE.match(job_id or ""):
        raise AdminError(400, "invalid-job-id")
    name = NOVELAS_JOB_PREFIX + job_id
    rc, out, err = _run([DOCKER, "inspect", name])
    if rc != 0:
        raise AdminError(404, "job-not-found", job_id=job_id)
    try:
        data = json.loads(out)[0]
    except Exception:
        raise AdminError(502, "job-inspect-unparseable", job_id=job_id)

    state = data.get("State") or {}
    started = state.get("StartedAt")
    finished = state.get("FinishedAt")
    payload = {
        "service": "docker-admin",
        "job_id": job_id,
        "container": name,
        "state": {
            "status": state.get("Status"),
            "running": state.get("Running"),
            "exit_code": state.get("ExitCode"),
            "started_at": started,
            "finished_at": finished,
        },
        "result": None,
        "logs": "",
    }

    # The pipeline mirrors its machine-readable result into a known path; copy
    # it out of the (stopped) job container rather than parsing prose logs.
    tmp = f"/tmp/novelas-{job_id}.json"
    cp_rc, _, _ = _run(
        [DOCKER, "cp", f"{name}:{NOVELAS_RESULT_DIR}/{job_id}.json", tmp], timeout=30
    )
    if cp_rc == 0 and os.path.isfile(tmp):
        try:
            with open(tmp, encoding="utf-8") as fh:
                payload["result"] = json.load(fh)
        except Exception:
            payload["result"] = None
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    log_rc, log_out, log_err = _run([DOCKER, "logs", "--tail", "40", name], timeout=30)
    if log_rc == 0:
        text = (log_out + log_err).strip()
        payload["logs"] = text[-8000:]
    return payload


# --- Diagnostics (read-only) ---------------------------------------------- #
# Troubleshooting reads that answer "why is this broken?" without adding a
# generic exec. Every call is fixed argv; log filtering happens in Python, so
# no caller string ever reaches a shell or a Docker format template.
DIAG_FS_PATHS = ("/hive", "/ssd", "/mnt", "/repo")
DIAG_MAX_CONTAINERS = 200
DIAG_DEFAULT_TAIL = 300
DIAG_MAX_TAIL = 2000
DIAG_MAX_LINES = 200
DIAG_MAX_PATTERN = 120

EXIT_HINTS = {
    0: "exited cleanly",
    1: "application error",
    2: "bad arguments or shell misuse",
    125: "docker run rejected the image or config",
    126: "command not executable",
    127: "command not found",
    134: "aborted (SIGABRT)",
    137: "SIGKILL - usually OOM or a stop timeout",
    139: "segmentation fault",
    143: "SIGTERM - normal stop",
}


def _exit_hint(code) -> str:
    if code is None:
        return "not exited"
    return EXIT_HINTS.get(int(code), "unknown exit code")


def _parse_percent(used: float, total: float) -> float:
    return round(used * 100.0 / total, 1) if total else 0.0


def _filesystem_rows(paths=DIAG_FS_PATHS) -> list:
    """statvfs for the data mounts this container already reads."""
    rows = []
    for path in paths:
        try:
            st = os.statvfs(path)
        except OSError:
            continue
        block = st.f_frsize or 512
        total = st.f_blocks * block
        free = st.f_bavail * block
        used = total - st.f_bfree * block
        row = {
            "path": path,
            "size_gb": round(total / 1e9, 1),
            "used_gb": round(used / 1e9, 1),
            "free_gb": round(free / 1e9, 1),
            "used_pct": _parse_percent(used, total),
        }
        if st.f_files:
            row["inodes_used_pct"] = _parse_percent(st.f_files - st.f_ffree, st.f_files)
        rows.append(row)
    return rows


def _filter_log_lines(text: str, pattern: str, ignore_case: bool = True,
                      max_lines: int = DIAG_MAX_LINES) -> dict:
    """Literal substring filter (no regex) over already-fetched log text."""
    lines = text.splitlines()
    matched = lines
    if pattern:
        needle = pattern.lower() if ignore_case else pattern
        if ignore_case:
            matched = [line for line in lines if needle in line.lower()]
        else:
            matched = [line for line in lines if needle in line]
    return {
        "total_lines": len(lines),
        "matched_lines": len(matched),
        "truncated": len(matched) > max_lines,
        "lines": matched[-max_lines:],
    }


def _port_matches(ports_text: str, port: int) -> list:
    """Which published/exposed ports in `docker ps` output cover this number."""
    hits = []
    for token in re.split(r"[,\s]+", ports_text or ""):
        if not token:
            continue
        numbers = re.findall(r"\d+", token)
        if str(port) in numbers:
            hits.append(token)
    return hits


def _parse_system_df(raw: str) -> list:
    rows = []
    for line in raw.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            item = json.loads(line)
        except Exception:
            continue
        rows.append({
            "type": item.get("Type"),
            "total": item.get("TotalCount"),
            "active": item.get("Active"),
            "size": item.get("Size"),
            "reclaimable": item.get("Reclaimable"),
        })
    return rows


CONTAINER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


def _valid_container_name(name: str) -> str:
    """Reject anything that could be read as a docker CLI flag."""
    if not CONTAINER_NAME_RE.match(name or ""):
        raise AdminError(400, "invalid-container-name", target=name)
    return name


DIAG_INSPECT_TEMPLATE = (
    "{{.Name}}|{{.State.Status}}|{{.State.Running}}|{{.State.Restarting}}|"
    "{{.State.ExitCode}}|{{.State.OOMKilled}}|{{.RestartCount}}|"
    "{{if .State.Health}}{{.State.Health.Status}}{{else}}-{{end}}|{{.Config.Image}}"
)


def _parse_diag_lines(raw: str) -> list:
    """Parse the compact fixed template (never full JSON: it can be huge)."""
    entries = []
    for line in raw.splitlines():
        parts = line.split("|")
        if len(parts) != 9:
            continue
        name, status, running, restarting, code, oom, restarts, health, image = parts
        try:
            exit_code = int(code)
        except ValueError:
            exit_code = None
        entries.append({
            "name": name.lstrip("/"),
            "image": image,
            "status": status,
            "running": running == "true",
            "restarting": restarting == "true",
            "exit_code": exit_code,
            "exit_hint": _exit_hint(exit_code) if running != "true" else None,
            "oom_killed": oom == "true",
            "restarts": int(restarts) if restarts.isdigit() else 0,
            "health": None if health == "-" else health,
        })
    return entries


def _diag_containers() -> list:
    rc, out, _ = _run([DOCKER, "ps", "-aq"], timeout=30)
    if rc != 0 or not out.strip():
        return []
    ids = out.split()[:DIAG_MAX_CONTAINERS]
    rc, raw, err = _run(
        [DOCKER, "inspect", "--format", DIAG_INSPECT_TEMPLATE] + ids, timeout=60
    )
    if rc != 0:
        raise AdminError(502, "inspect-failed", detail=err.strip()[:300])
    return _parse_diag_lines(raw)


def _diag_entry(obj: dict) -> dict:
    state = obj.get("State") or {}
    health = (state.get("Health") or {}).get("Status") if isinstance(state.get("Health"), dict) else None
    health_log = (state.get("Health") or {}).get("Log") or []
    last_health = health_log[-1] if health_log else None
    return {
        "name": (obj.get("Name") or "").lstrip("/"),
        "image": (obj.get("Config") or {}).get("Image"),
        "status": state.get("Status"),
        "running": state.get("Running"),
        "restarting": state.get("Restarting"),
        "exit_code": state.get("ExitCode"),
        "exit_hint": _exit_hint(state.get("ExitCode")) if not state.get("Running") else None,
        "oom_killed": state.get("OOMKilled"),
        "restarts": obj.get("RestartCount"),
        "health": health,
        "last_health_output": (last_health or {}).get("Output", "").strip()[:400] or None,
        "started_at": state.get("StartedAt"),
        "finished_at": state.get("FinishedAt"),
    }


def _diag_overview() -> dict:
    entries = _diag_containers()
    unhealthy = [e["name"] for e in entries if e.get("health") == "unhealthy"]
    restarting = [e["name"] for e in entries if e.get("restarting")]
    crashed = [
        e["name"] for e in entries
        if not e.get("running") and (e.get("exit_code") or 0) not in (0, None)
    ]
    flapping = [e["name"] for e in entries if (e.get("restarts") or 0) > 0]
    rc, df_raw, _ = _run([DOCKER, "system", "df", "--format", "{{json .}}"], timeout=60)
    return {
        "service": "docker-admin",
        "containers": {
            "total": len(entries),
            "running": sum(1 for e in entries if e.get("running")),
            "exited": sum(1 for e in entries if e.get("status") == "exited"),
            "unhealthy": unhealthy,
            "restarting": restarting,
            "exited_nonzero": crashed[:10],
            "with_restarts": flapping[:10],
        },
        "docker_disk": _parse_system_df(df_raw) if rc == 0 else [],
        "filesystems": _filesystem_rows(),
    }


def _diag_host() -> dict:
    load = list(os.getloadavg())
    mem = {}
    try:
        with open("/proc/meminfo", encoding="utf-8") as fh:
            for line in fh:
                key, _, rest = line.partition(":")
                if key in ("MemTotal", "MemAvailable", "SwapTotal", "SwapFree"):
                    mem[key] = int(rest.split()[0]) * 1024
    except OSError:
        pass
    mem_out = {
        key: round(value / 1e9, 2)
        for key, value in mem.items()
    }
    if mem.get("MemTotal"):
        used = mem["MemTotal"] - mem.get("MemAvailable", 0)
        mem_out["used_pct"] = _parse_percent(used, mem["MemTotal"])
    uptime = None
    try:
        with open("/proc/uptime", encoding="utf-8") as fh:
            uptime = round(float(fh.read().split()[0]) / 3600.0, 1)
    except (OSError, ValueError):
        pass
    return {
        "service": "docker-admin",
        "note": "host /proc as seen from inside the container; load and memory are host-wide",
        "cpu_count": os.cpu_count(),
        "load_1_5_15": load,
        "uptime_hours": uptime,
        "memory_gb": mem_out,
        "filesystems": _filesystem_rows(),
    }


def _diag_container(name: str) -> dict:
    rc, out, err = _run([DOCKER, "inspect", name], timeout=30)
    if rc != 0:
        raise AdminError(404, "container-not-found", target=name)
    try:
        obj = json.loads(out)[0]
    except Exception:
        raise AdminError(502, "inspect-unparseable", target=name)

    host = obj.get("HostConfig") or {}
    entry = _diag_entry(obj)
    entry["restart_policy"] = host.get("RestartPolicy", {}).get("Name")
    entry["memory_limit_mb"] = (host.get("Memory") or 0) // (1024 * 1024) or None
    entry["nano_cpus"] = host.get("NanoCpus") or None
    entry["read_only_rootfs"] = bool(host.get("ReadonlyRootfs"))
    entry["networks"] = sorted(((obj.get("NetworkSettings") or {}).get("Networks") or {}).keys())
    entry["ports"] = {
        port: (cfg[0].get("HostPort") if cfg else None)
        for port, cfg in ((obj.get("NetworkSettings") or {}).get("Ports") or {}).items()
    }
    entry["mounts"] = [
        {
            "source": m.get("Source"),
            "destination": m.get("Destination"),
            "rw": m.get("RW"),
        }
        for m in obj.get("Mounts") or []
    ]
    findings = []
    if entry["oom_killed"]:
        findings.append("container was OOM-killed (raise the memory limit or fix the leak)")
    if entry["health"] == "unhealthy":
        findings.append("healthcheck is failing: " + (entry.get("last_health_output") or "no output"))
    if entry["health"] is None:
        findings.append("no healthcheck configured, so Docker cannot report liveness")
    if (entry["restarts"] or 0) >= 3:
        findings.append(f"restarted {entry['restarts']} times - flapping")
    if not entry["running"] and (entry["exit_code"] or 0) not in (0, None):
        findings.append(f"exited {entry['exit_code']}: {entry['exit_hint']}")
    entry["service"] = "docker-admin"
    entry["findings"] = findings
    return entry


def _diag_logs(name: str, tail: int, pattern: str, ignore_case: bool) -> dict:
    if len(pattern) > DIAG_MAX_PATTERN:
        raise AdminError(400, "pattern-too-long", max=DIAG_MAX_PATTERN)
    rc, out, err = _run(
        [DOCKER, "logs", "--tail", str(tail), "--timestamps", name], timeout=30
    )
    if rc != 0:
        raise AdminError(502, "logs-unavailable", target=name, detail=err.strip()[:300])
    result = _filter_log_lines(out + err, pattern, ignore_case=ignore_case)
    result.update({
        "service": "docker-admin",
        "container": name,
        "tail": tail,
        "pattern": pattern,
        "ignore_case": ignore_case,
    })
    return result


def _diag_ports(port: int) -> dict:
    rc, out, err = _run(
        [DOCKER, "ps", "-a", "--format", "{{.Names}}\t{{.Ports}}\t{{.Status}}"], timeout=30
    )
    if rc != 0:
        raise AdminError(502, "ps-failed", detail=err.strip()[:300])
    matches = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        hits = _port_matches(parts[1], port)
        if hits:
            matches.append({
                "container": parts[0],
                "ports": parts[1],
                "status": parts[2] if len(parts) > 2 else None,
            })
    return {
        "service": "docker-admin",
        "port": port,
        "count": len(matches),
        "containers": matches,
    }


def _compose_drift(expected, items, config_error=None, ps_error=None) -> dict:
    """Compare declared Compose services with the containers Compose reports."""
    expected = sorted({str(s) for s in (expected or []) if str(s).strip()})
    items = items or []
    actual_services = sorted({
        str(i.get("Service")) for i in items if i.get("Service")
    })
    missing = sorted(set(expected) - set(actual_services))
    extra = sorted(set(actual_services) - set(expected))
    not_running = sorted({
        str(i.get("Service")) for i in items
        if i.get("Service") and str(i.get("State") or "").lower() != "running"
    })
    unhealthy = sorted({
        str(i.get("Service")) for i in items
        if i.get("Service") and str(i.get("Health") or "").lower() not in ("", "healthy")
    })
    findings = []
    if config_error:
        findings.append("compose-config-failed: " + str(config_error)[:400])
    if ps_error:
        findings.append("compose-ps-failed: " + str(ps_error)[:400])
    if expected and not items:
        findings.append("project-not-running")
    if missing:
        findings.append("missing: " + ", ".join(missing))
    if extra:
        findings.append("extra: " + ", ".join(extra))
    if not_running:
        findings.append("not-running: " + ", ".join(not_running))
    if unhealthy:
        findings.append("unhealthy: " + ", ".join(unhealthy))
    return {
        "expected_services": expected,
        "actual_services": actual_services,
        "missing": missing,
        "extra": extra,
        "not_running": not_running,
        "unhealthy": unhealthy,
        "drift": bool(findings),
        "findings": findings,
    }


def _compose_audit() -> dict:
    """Read-only drift audit: every Compose project vs its running containers."""
    projects = _list_projects()["projects"]
    rows = []
    summary = {
        "projects": 0, "projects_with_drift": 0,
        "compose_services": 0, "containers": 0, "running": 0,
    }
    for project in projects:
        name = project["name"]
        try:
            path = _compose_file(name)
        except AdminError as exc:
            rows.append({
                "project": name, "compose_file": project.get("compose_file"),
                "drift": True, "findings": ["compose-file-error: " + exc.message],
            })
            summary["projects"] += 1
            summary["projects_with_drift"] += 1
            continue
        directory = os.path.dirname(path)
        rc, out, err = _run(
            [DOCKER, "compose", "--project-directory", directory, "-f", path,
             "config", "--services"],
            timeout=30, cwd=directory,
        )
        expected = [line.strip() for line in out.splitlines() if line.strip()] if rc == 0 else []
        config_error = None if rc == 0 else (err or out).strip()[:400]
        ps_rc, ps_out, ps_err = _run(
            [DOCKER, "compose", "--project-directory", directory, "-f", path,
             "ps", "--all", "--format", "json"],
            timeout=30, cwd=directory,
        )
        items = []
        if ps_rc == 0:
            text = ps_out.strip()
            if text.startswith("["):
                try:
                    items = json.loads(text)
                except Exception:
                    items = []
            else:
                for line in text.splitlines():
                    line = line.strip()
                    if line.startswith("{"):
                        try:
                            items.append(json.loads(line))
                        except Exception:
                            continue
        ps_error = None if ps_rc == 0 else (ps_err or ps_out).strip()[:400]
        drift = _compose_drift(expected, items, config_error, ps_error)
        row = {
            "project": name,
            "compose_file": project.get("compose_file"),
            "expected": len(expected),
            "containers": len(items),
        }
        row.update(drift)
        rows.append(row)
        summary["projects"] += 1
        summary["compose_services"] += len(expected)
        summary["containers"] += len(items)
        summary["running"] += sum(
            1 for i in items if str(i.get("State") or "").lower() == "running"
        )
        if drift["drift"]:
            summary["projects_with_drift"] += 1
    rows.sort(key=lambda r: r["project"])
    summary["headline"] = (
        "%d projects, %d with drift, %d declared services, %d containers (%d running)"
        % (summary["projects"], summary["projects_with_drift"],
           summary["compose_services"], summary["containers"], summary["running"])
    )
    report_lines = [summary["headline"]]
    drift_rows = [r for r in rows if r.get("drift")]
    if drift_rows:
        for row in drift_rows:
            report_lines.append("- %s: %s" % (
                row["project"], "; ".join(row.get("findings") or [])))
    else:
        report_lines.append("- No drift detected.")
    return {
        "service": "docker-admin", "status": "ok",
        "summary": summary,
        "report_text": "\n".join(report_lines),
        "projects": rows,
    }


def _diag_compose(project: str) -> dict:
    path = _compose_file(project)
    directory = os.path.dirname(path)
    rc, out, err = _run(
        [DOCKER, "compose", "--project-directory", directory, "-f", path,
         "ps", "--all", "--format", "json"],
        timeout=60, cwd=directory,
    )
    if rc != 0:
        raise AdminError(502, "compose-ps-failed", detail=err.strip()[:300])
    items = []
    text = out.strip()
    if text.startswith("["):
        try:
            items = json.loads(text)
        except Exception:
            items = []
    else:
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("{"):
                try:
                    items.append(json.loads(line))
                except Exception:
                    continue
    trimmed = [
        {
            "service": item.get("Service"),
            "name": item.get("Name"),
            "state": item.get("State"),
            "health": item.get("Health"),
            "status": item.get("Status"),
            "ports": item.get("Publishers") or item.get("Ports"),
        }
        for item in items
    ]
    return {
        "service": "docker-admin",
        "project": project,
        "count": len(trimmed),
        "services": trimmed,
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "docker-admin/" + VERSION

    def log_message(self, fmt, *args):  # noqa: A003 - silence default access log
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    # -- helpers -----------------------------------------------------------
    def _send(self, status: int, payload: dict):
        body = json.dumps(payload, sort_keys=True).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authed(self) -> bool:
        header = self.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            return False
        return hmac.compare_digest(header[7:].strip(), TOKEN)

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        if length > MAX_BODY_BYTES:
            raise AdminError(413, "body-too-large", max_bytes=MAX_BODY_BYTES)
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            raise AdminError(400, "invalid-json")
        if not isinstance(data, dict):
            raise AdminError(400, "json-object-required")
        return data

    # -- routing -----------------------------------------------------------
    def do_GET(self):  # noqa: N802
        parsed = urlparse(self.path)
        path = unquote(parsed.path).rstrip("/") or "/"
        query = parse_qs(parsed.query)
        if path == "/healthz":
            return self._send(200, {"service": "docker-admin", "status": "ok",
                                    "version": VERSION, "repo": REPO})
        if not self._authed():
            return self._send(401, {"status": "error", "error": "unauthorized"})
        try:
            parts = [p for p in path.split("/") if p]
            if path == "/containers":
                return self._send(200, _list_containers())
            if len(parts) == 2 and parts[0] == "containers":
                return self._send(200, _inspect_container(parts[1]))
            if len(parts) == 3 and parts[0] == "containers" and parts[2] == "logs":
                try:
                    tail = max(1, min(int((query.get("tail") or [DEFAULT_LOG_TAIL])[0]), MAX_LOG_TAIL))
                except (TypeError, ValueError):
                    tail = DEFAULT_LOG_TAIL
                return self._send(200, _container_logs(parts[1], tail))
            if len(parts) == 2 and parts[0] == "images":
                return self._send(200, _image_info(parts[1]))
            if path == "/networks":
                return self._send(200, _list_networks())
            if len(parts) == 2 and parts[0] == "networks":
                return self._send(200, _inspect_network(parts[1]))
            if path == "/volumes":
                return self._send(200, _list_volumes())
            if len(parts) == 2 and parts[0] == "volumes":
                return self._send(200, _inspect_volume(parts[1]))
            if path == "/jobs/novelas":
                return self._send(200, _novelas_jobs())
            if len(parts) == 3 and parts[0] == "jobs" and parts[1] == "novelas":
                return self._send(200, _novelas_job(parts[2]))
            if path == "/diagnostics/overview":
                return self._send(200, _diag_overview())
            if path == "/diagnostics/host":
                return self._send(200, _diag_host())
            if len(parts) == 3 and parts[0] == "diagnostics" and parts[1] == "containers":
                return self._send(200, _diag_container(_valid_container_name(parts[2])))
            if (len(parts) == 4 and parts[0] == "diagnostics"
                    and parts[1] == "containers" and parts[3] == "logs"):
                name = _valid_container_name(parts[2])
                try:
                    tail = int((query.get("tail") or [DIAG_DEFAULT_TAIL])[0])
                except (TypeError, ValueError):
                    tail = DIAG_DEFAULT_TAIL
                tail = max(1, min(tail, DIAG_MAX_TAIL))
                pattern = (query.get("pattern") or [""])[0]
                ignore_case = (query.get("ignore_case") or ["1"])[0] not in ("0", "false", "no")
                return self._send(200, _diag_logs(name, tail, pattern, ignore_case))
            if path == "/diagnostics/ports":
                try:
                    port = int((query.get("port") or [""])[0])
                except (TypeError, ValueError):
                    raise AdminError(400, "port-required", detail="pass ?port=<1-65535>")
                if not 1 <= port <= 65535:
                    raise AdminError(400, "invalid-port", target=port)
                return self._send(200, _diag_ports(port))
            if len(parts) == 3 and parts[0] == "diagnostics" and parts[1] == "compose":
                return self._send(200, _diag_compose(parts[2]))
            if path == "/audit/compose":
                return self._send(200, _compose_audit())
            if path == "/repo/services":
                return self._send(200, _list_projects())
            if len(parts) == 4 and parts[0] == "repo" and parts[1] == "service":
                return self._send(200, _read_service_file(parts[2], parts[3]))
            return self._send(404, {"status": "error", "error": "not-found", "path": path})
        except AdminError as e:
            return self._send(e.status, {"status": "error", "error": e.message, **e.extra})
        except Exception as e:  # noqa: BLE001
            return self._send(500, {"status": "error", "error": "internal", "detail": str(e)[:300]})

    def do_POST(self):  # noqa: N802
        parsed = urlparse(self.path)
        path = unquote(parsed.path).rstrip("/") or "/"
        if not self._authed():
            return self._send(401, {"status": "error", "error": "unauthorized"})
        try:
            body = self._body()
            parts = [p for p in path.split("/") if p]
            if len(parts) == 3 and parts[0] == "containers" and parts[2] in ("restart", "start", "stop"):
                if body.get("confirm") is not True:
                    raise AdminError(400, "confirmation-required")
                action = parts[2]
                if action == "restart":
                    return self._send(200, _restart_container(parts[1]))
                timeout = body.get("timeout", 20)
                try:
                    timeout = int(timeout)
                except (TypeError, ValueError):
                    raise AdminError(400, "invalid-timeout")
                if not 1 <= timeout <= 120:
                    raise AdminError(400, "invalid-timeout", allowed="1-120")
                return self._send(200, _container_lifecycle(parts[1], action, timeout))
            if (len(parts) == 4 and parts[0] == "jobs" and parts[1] == "novelas"
                    and parts[3] == "cancel"):
                if body.get("confirm") is not True:
                    raise AdminError(400, "confirmation-required")
                return self._send(200, _novelas_cancel(parts[2]))
            if (len(parts) == 5 and parts[0] == "repo" and parts[1] == "service"
                    and parts[4] == "restore"):
                if body.get("confirm") is not True:
                    raise AdminError(400, "confirmation-required")
                return self._send(200, _restore_service_file(
                    parts[2], parts[3], str(body.get("backup", ""))))
            if (len(parts) == 4 and parts[0] == "repo" and parts[1] == "project"
                    and parts[3] == "rename"):
                if body.get("confirm") is not True:
                    raise AdminError(400, "confirmation-required")
                return self._send(200, _rename_project(
                    parts[2], str(body.get("new_name", ""))))
            if len(parts) == 4 and parts[0] == "repo" and parts[1] == "service":
                if body.get("confirm") is not True:
                    raise AdminError(400, "confirmation-required")
                return self._send(200, _write_service_file(
                    parts[2], parts[3], body.get("content", "")))
            if path == "/compose/validate":
                project = str(body.get("project", "")).strip()
                if not project:
                    raise AdminError(400, "project-required")
                return self._send(200, _compose_validate(project))
            if path == "/compose/up":
                if body.get("confirm") is not True:
                    raise AdminError(400, "confirmation-required")
                project = str(body.get("project", "")).strip()
                if not project:
                    raise AdminError(400, "project-required")
                service = body.get("service")
                service = str(service).strip() if service else None
                return self._send(200, _compose_up(project, service))
            if path == "/jobs/novelas":
                return self._send(202, _novelas_start(body))
            return self._send(404, {"status": "error", "error": "not-found", "path": path})
        except AdminError as e:
            return self._send(e.status, {"status": "error", "error": e.message, **e.extra})
        except Exception as e:  # noqa: BLE001
            return self._send(500, {"status": "error", "error": "internal", "detail": str(e)[:300]})


def main():
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"docker-admin {VERSION} listening on 0.0.0.0:{PORT} (repo={REPO})", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
