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


# --- Diagnostics (read-only) ---------------------------------------------- #

def test_log_filter_is_literal_not_regex(mod):
    text = "2026-11-04 start ok\n2026-11-04 ERROR a.*b\n2026-11-04 error lower case\n"
    hit = mod._filter_log_lines(text, "error")
    assert hit["matched_lines"] == 2          # case-insensitive by default
    assert hit["total_lines"] == 3
    assert all("ERROR" in line or "error" in line for line in hit["lines"])
    # "a.*b" must be treated as text, never as a pattern
    assert mod._filter_log_lines(text, "a.*b")["matched_lines"] == 1
    assert mod._filter_log_lines(text, "error", ignore_case=False)["matched_lines"] == 1
    assert mod._filter_log_lines("", "")["matched_lines"] == 0


def test_log_filter_caps_output(mod):
    text = "\n".join(f"line {i}" for i in range(500))
    out = mod._filter_log_lines(text, "", max_lines=10)
    assert out["truncated"] is True
    assert len(out["lines"]) == 10
    assert out["lines"][-1] == "line 499"


def test_port_matching_is_exact(mod):
    text = "0.0.0.0:8080->80/tcp, :::8080->80/tcp"
    assert mod._port_matches(text, 8080)
    assert not mod._port_matches(text, 808)      # not a prefix match
    assert not mod._port_matches(text, 80800)
    assert mod._port_matches("9000/tcp", 9000)


def test_system_df_parsing(mod):
    raw = (
        '{"Type":"Images","TotalCount":"12","Active":"4","Size":"5.1GB","Reclaimable":"2GB (39%)"}\n'
        'garbage line\n'
        '{"Type":"Containers","TotalCount":"9","Active":"9","Size":"1GB","Reclaimable":"0B"}\n'
    )
    rows = mod._parse_system_df(raw)
    assert [r["type"] for r in rows] == ["Images", "Containers"]
    assert rows[0]["size"] == "5.1GB"


def test_container_name_rejects_flags(mod):
    assert mod._valid_container_name("kavita") == "kavita"
    for bad in ["", "-H", "--format", "a/b", "a b", "x;rm"]:
        with pytest.raises(mod.AdminError):
            mod._valid_container_name(bad)


def test_exit_hints(mod):
    assert "OOM" in mod._exit_hint(137)
    assert "SIGTERM" in mod._exit_hint(143)
    assert mod._exit_hint(0) == "exited cleanly"
    assert mod._exit_hint(None) == "not exited"


# --- Act layer (Phase 4) --------------------------------------------------- #

def test_lifecycle_refuses_control_plane(mod):
    for target in ("hermes", "docker-admin"):
        for action in ("start", "stop"):
            with pytest.raises(mod.AdminError) as err:
                mod._container_lifecycle(target, action, 20)
            assert err.value.status == 403


def test_lifecycle_validates_name_before_docker(mod):
    with pytest.raises(mod.AdminError) as err:
        mod._container_lifecycle("--help", "stop", 20)
    assert err.value.status == 400


def test_novelas_cancel_validates_job_id(mod):
    for bad in ("", "abc", "0123456789AB", "../x", "0123456789ab;ls"):
        with pytest.raises(mod.AdminError):
            mod._novelas_cancel(bad)


# --- Compose read/write projection (ADR-0021/0022) ------------------------ #

def _services_fixture(tmp_path, mod):
    services = tmp_path / "services"
    (services / "alpha").mkdir(parents=True)
    (services / "alpha" / "compose.yaml").write_text("services: {}\n")
    (services / "alpha" / ".env").write_text("SECRET=do-not-read\n")
    (services / "alpha" / "app.py").write_text("print('source')\n")
    (services / "beta").mkdir()
    (services / "beta" / "compose.yml").write_text("services: {}\n")
    (services / "beta" / ".env.example").write_text("EXAMPLE=1\n")
    (services / "noise").mkdir()
    (services / "noise" / "README.md").write_text("not a project\n")
    return services


def test_list_projects_only_returns_compose_projects(mod, tmp_path, monkeypatch):
    services = _services_fixture(tmp_path, mod)
    monkeypatch.setattr(mod, "SERVICES_DIR", str(services))
    out = mod._list_projects()
    assert [p["name"] for p in out["projects"]] == ["alpha", "beta"]
    assert out["projects"][0]["compose_file"] == "compose.yaml"
    assert out["projects"][1]["has_env_example"] is True


def test_service_file_allowlist_rejects_env_source_and_traversal(mod, tmp_path, monkeypatch):
    services = _services_fixture(tmp_path, mod)
    monkeypatch.setattr(mod, "SERVICES_DIR", str(services))
    assert mod._read_service_file("alpha", "compose.yaml")["content"] == "services: {}\n"
    for bad in (".env", "app.py", "README.md", "../alpha/compose.yaml"):
        with pytest.raises(mod.AdminError):
            mod._read_service_file("alpha", bad)
    with pytest.raises(mod.AdminError):
        mod._read_service_file("../alpha", "compose.yaml")


def test_env_example_symlink_to_env_is_rejected(mod, tmp_path, monkeypatch):
    services = _services_fixture(tmp_path, mod)
    (services / "beta" / "compose.yml").unlink()
    (services / "beta" / ".env").write_text("SECRET=1\n")
    (services / "beta" / ".env.example").unlink()
    (services / "beta" / ".env.example").symlink_to(".env")
    monkeypatch.setattr(mod, "SERVICES_DIR", str(services))
    with pytest.raises(mod.AdminError) as err:
        mod._read_service_file("beta", ".env.example")
    assert err.value.message == "symlink-rejected"


def test_write_validates_backs_up_and_diff_does_not_touch_env(mod, tmp_path, monkeypatch):
    services = _services_fixture(tmp_path, mod)
    monkeypatch.setattr(mod, "SERVICES_DIR", str(services))
    monkeypatch.setattr(mod, "_run", lambda *a, **k: (0, "", ""))
    new = "services:\n  web:\n    image: nginx:1.27\n"
    out = mod._write_service_file("alpha", "compose.yaml", new)
    assert (services / "alpha" / "compose.yaml").read_text() == new
    assert out["backup"]
    assert (services / "alpha" / mod.BACKUP_DIR_NAME / out["backup"]).is_file()
    assert "image: nginx" in out["diff"]
    # The .env is untouched and still unreadable through the API.
    assert (services / "alpha" / ".env").read_text() == "SECRET=do-not-read\n"
    with pytest.raises(mod.AdminError):
        mod._read_service_file("alpha", ".env")


def test_invalid_compose_does_not_replace_canonical_file(mod, tmp_path, monkeypatch):
    services = _services_fixture(tmp_path, mod)
    monkeypatch.setattr(mod, "SERVICES_DIR", str(services))
    monkeypatch.setattr(mod, "_run", lambda *a, **k: (1, "", "invalid yaml"))
    with pytest.raises(mod.AdminError) as err:
        mod._write_service_file("alpha", "compose.yaml", "services: [\n")
    assert err.value.message == "compose-invalid"
    assert (services / "alpha" / "compose.yaml").read_text() == "services: {}\n"


def test_control_plane_cannot_be_written_or_renamed(mod, tmp_path, monkeypatch):
    services = _services_fixture(tmp_path, mod)
    (services / "hermes").mkdir()
    (services / "hermes" / "compose.yaml").write_text("services: {}\n")
    monkeypatch.setattr(mod, "SERVICES_DIR", str(services))
    monkeypatch.setattr(mod, "_run", lambda *a, **k: (0, "", ""))
    with pytest.raises(mod.AdminError) as err:
        mod._write_service_file("hermes", "compose.yaml", "services: {}\n")
    assert err.value.status == 403
    with pytest.raises(mod.AdminError) as err:
        mod._rename_project("alpha", "hermes")
    assert err.value.status == 403


def test_restore_uses_backup_and_revalidates(mod, tmp_path, monkeypatch):
    services = _services_fixture(tmp_path, mod)
    monkeypatch.setattr(mod, "SERVICES_DIR", str(services))
    monkeypatch.setattr(mod, "_run", lambda *a, **k: (0, "", ""))
    original = (services / "alpha" / "compose.yaml").read_text()
    written = mod._write_service_file("alpha", "compose.yaml", "services:\n  web:\n    image: nginx\n")
    assert (services / "alpha" / "compose.yaml").read_text() != original
    restored = mod._restore_service_file("alpha", "compose.yaml", written["backup"])
    assert (services / "alpha" / "compose.yaml").read_text() == original
    assert restored["restored_from"] == written["backup"]


def test_restore_rejects_path_traversal_and_bad_backup_name(mod, tmp_path, monkeypatch):
    services = _services_fixture(tmp_path, mod)
    monkeypatch.setattr(mod, "SERVICES_DIR", str(services))
    for bad in ("../compose.yaml", "compose.yaml.bak-20260101010101", "x/../compose.yaml.bak-20260101010101-abcd"):
        with pytest.raises(mod.AdminError):
            mod._restore_service_file("alpha", "compose.yaml", bad)


def test_rename_project_moves_directory(mod, tmp_path, monkeypatch):
    services = _services_fixture(tmp_path, mod)
    monkeypatch.setattr(mod, "SERVICES_DIR", str(services))
    out = mod._rename_project("alpha", "alpha-renamed")
    assert out["old"] == "alpha"
    assert (services / "alpha-renamed" / "compose.yaml").is_file()
    assert not (services / "alpha").exists()
    with pytest.raises(mod.AdminError):
        mod._rename_project("alpha-renamed", "beta")


# --- Read-only Compose drift audit (ADR-0021 amendment) -------------------- #

def test_compose_drift_detects_missing_extra_stopped_unhealthy(mod):
    expected = ["web", "db"]
    items = [
        {"Service": "web", "State": "running", "Health": "healthy"},
        {"Service": "old", "State": "running", "Health": ""},
        {"Service": "db", "State": "exited", "Health": "unhealthy"},
    ]
    out = mod._compose_drift(expected, items)
    assert out["missing"] == []
    assert out["extra"] == ["old"]
    assert out["not_running"] == ["db"]
    assert out["unhealthy"] == ["db"]
    assert out["drift"] is True


def test_compose_drift_clean(mod):
    out = mod._compose_drift(
        ["web"], [{"Service": "web", "State": "running", "Health": "healthy"}])
    assert out["drift"] is False
    assert out["findings"] == []


def test_compose_drift_reports_missing_services(mod):
    out = mod._compose_drift(["web", "db"], [{"Service": "web", "State": "running"}])
    assert out["missing"] == ["db"]
    assert "missing: db" in out["findings"]


def test_compose_audit_uses_compose_services_and_ps(mod, monkeypatch):
    projects = [
        {"name": "alpha", "compose_file": "compose.yaml"},
        {"name": "beta", "compose_file": "compose.yml"},
    ]
    monkeypatch.setattr(mod, "_list_projects", lambda: {"projects": projects})
    monkeypatch.setattr(mod, "_compose_file", lambda name: "/tmp/%s/compose.yaml" % name)

    def fake_run(argv, **kw):
        if "config" in argv:
            return 0, "web\ndb\n", ""
        if "ps" in argv:
            return 0, '{"Service":"web","State":"running","Health":"healthy"}\n', ""
        return 0, "", ""

    monkeypatch.setattr(mod, "_run", fake_run)
    out = mod._compose_audit()
    assert out["summary"]["projects"] == 2
    assert out["summary"]["projects_with_drift"] == 2
    assert out["summary"]["headline"].startswith("2 projects, 2 with drift")
    assert out["report_text"].startswith("2 projects, 2 with drift")
    assert "- alpha:" in out["report_text"]
    assert out["projects"][0]["missing"] == ["db"]
    assert out["projects"][0]["actual_services"] == ["web"]
