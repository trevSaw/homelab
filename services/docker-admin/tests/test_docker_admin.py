"""Unit tests for the docker-admin helper's safety-critical pure logic.

These tests never touch Docker and never perform writes; they exercise the
argument validation, path-traversal guard, and secret redaction that the
whitelist depends on.

Run:  python3 -m pytest services/docker-admin/tests -q
"""

from __future__ import annotations

import importlib.util
import os
import pathlib

import pytest

APP = pathlib.Path(__file__).resolve().parents[1] / "app.py"


@pytest.fixture(scope="module")
def mod():
    os.environ.setdefault("DOCKER_ADMIN_TOKEN", "test-token-not-real")
    spec = importlib.util.spec_from_file_location("docker_admin_app", APP)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_refuses_to_start_without_token(tmp_path):
    env = dict(os.environ)
    env.pop("DOCKER_ADMIN_TOKEN", None)
    spec = importlib.util.spec_from_file_location("docker_admin_notok", APP)
    module = importlib.util.module_from_spec(spec)
    old = os.environ.pop("DOCKER_ADMIN_TOKEN", None)
    try:
        with pytest.raises(SystemExit):
            spec.loader.exec_module(module)
    finally:
        if old is not None:
            os.environ["DOCKER_ADMIN_TOKEN"] = old


def test_container_name_validation(mod):
    assert mod.NAME_RE.match("sonarr")
    assert mod.NAME_RE.match("my_container-1.2")
    for bad in ["", "../etc", "a/b", "-leadingdash", "white space", "a;b", "$(id)"]:
        assert not mod.NAME_RE.match(bad), bad


def test_project_path_traversal_rejected(mod, tmp_path, monkeypatch):
    services = tmp_path / "services"
    (services / "sonarr").mkdir(parents=True)
    (services / "sonarr" / "compose.yml").write_text("services: {}\n")
    monkeypatch.setattr(mod, "SERVICES_DIR", str(services))
    assert mod._compose_file("sonarr").endswith("compose.yml")
    for bad in ["../", "../..", "sonarr/../..", "/etc", "does-not-exist", "nope;rm"]:
        with pytest.raises(mod.AdminError):
            mod._compose_file(bad)


def test_sanitize_labels_redacts_secrets(mod):
    out = mod._sanitize_labels(
        {"com.homelab.service": "sonarr", "db_password": "hunter2", "MY_TOKEN": "abc"}
    )
    assert out["com.homelab.service"] == "sonarr"
    assert out["db_password"] == "***redacted***"
    assert out["MY_TOKEN"] == "***redacted***"


def test_sanitize_inspect_never_returns_env_values(mod):
    raw = {
        "Id": "a" * 64,
        "Name": "/sonarr",
        "Config": {
            "Image": "linuxserver/sonarr:4.0",
            "Env": ["PUID=1000", "API_KEY=super-secret", "TZ=UTC"],
            "Labels": {"org": "homelab"},
        },
        "State": {"Status": "running", "Running": True, "Health": {"Status": "healthy"}},
        "HostConfig": {"RestartPolicy": {"Name": "unless-stopped"}},
        "NetworkSettings": {"Networks": {"proxy": {}}, "Ports": {}},
        "Mounts": [],
    }
    out = mod._sanitize_inspect(raw)
    assert out["env_keys"] == ["API_KEY", "PUID", "TZ"]  # keys only, no values
    assert "super-secret" not in repr(out)
    assert out["state"]["health"] == "healthy"
    assert out["networks"] == ["proxy"]


def test_control_plane_protected(mod):
    assert "hermes" in mod.DENY_RESTART
    assert "docker-admin" in mod.DENY_RESTART
    assert "hermes" in mod.DENY_DEPLOY_PROJECTS
    assert "docker-admin" in mod.DENY_DEPLOY_PROJECTS


# --- Novelas job endpoint ------------------------------------------------- #

def test_novelas_argv_is_enum_only(mod):
    argv, meta = mod._novelas_argv(
        {"mode": "3", "batch": "wife-20261104", "library": "Novelas",
         "filter_user": "Crazytchic", "confirm": True}
    )
    assert argv[:4] == ["run", "--json", "--mode", "3"]
    assert "--yes" in argv
    assert "--dry-run" not in argv
    assert meta["batch"] == "wife-20261104"
    # fixed shape: nothing free-form reaches a shell
    assert all(isinstance(part, str) for part in argv)
    for forbidden in ("sh", "-c", ";", "&&", "|", "$("):
        assert forbidden not in argv


def test_novelas_argv_dry_run_skips_confirmation(mod):
    argv, _ = mod._novelas_argv({"mode": "2", "preset": "wife", "dry_run": True})
    assert "--dry-run" in argv
    assert "--yes" not in argv


def test_novelas_rejects_bad_input(mod):
    bad = [
        {"mode": "4", "batch": "x"},              # mode not in 1|2|3
        {"mode": "3", "batch": "../etc"},          # traversal
        {"mode": "3", "batch": "a/b"},             # path separator
        {"mode": "3", "batch": "_done"},           # reserved prefix
        {"mode": "3", "batch": "a;rm -rf /"},      # shell metacharacters
        {"mode": "3"},                             # neither batch nor preset
        {"mode": "3", "preset": "Wife Mode"},      # preset charset
        {"mode": "3", "batch": "ok", "library": "Novelas;id"},
        {"mode": "3", "batch": "ok", "filter_user": "$(id)"},
    ]
    for body in bad:
        with pytest.raises(mod.AdminError):
            mod._novelas_argv(body)


def test_novelas_requires_confirmation_for_real_runs(mod):
    with pytest.raises(mod.AdminError):
        mod._novelas_start({"mode": "3", "batch": "wife-test"})


def test_novelas_job_id_validation(mod):
    assert mod.JOB_ID_RE.match("0123456789ab")
    for bad in ["", "0123", "0123456789AB", "../x", "0123456789ab;x"]:
        assert not mod.JOB_ID_RE.match(bad), bad
    assert mod.JOB_NAME_RE.match("novelas-job-0123456789ab")
    assert not mod.JOB_NAME_RE.match("sonarr")
    assert not mod.JOB_NAME_RE.match("novelas-job-0123456789ab-extra")
