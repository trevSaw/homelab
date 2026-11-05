"""Routing regression tests for the canonical KORA plugin."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

PLUGIN_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN_DIR.parent))

import kora as plugin  # noqa: E402
import kora.kora_classify as kc  # noqa: E402


@pytest.mark.parametrize(
    "text",
    [
        "Traefik is returning 502 for the Jellyfin route; investigate",
        "Why is the sonarr container unhealthy? Check docker logs.",
        "The docker compose service for radarr keeps crashing, can you diagnose it?",
        "Help me troubleshoot why my Traefik router is not working",
        "Docker containers are not starting after reboot, investigate",
        "restart the sonarr container",
    ],
)
def test_infrastructure_troubleshooting_is_operational_and_tool_enabled(text):
    classification = kc.classify(text)
    strategy = kc.select_strategy(classification)

    assert classification["label"] == "operational"
    assert strategy["name"] == "solo_operational"
    assert strategy["query_tools"] is True
    assert "tools" in strategy["stores_queried"]
    assert strategy["budgets"]["tools"] == 1


@pytest.mark.parametrize(
    "text",
    [
        "What is Docker?",
        "How does Traefik route traffic?",
        "Explain how Docker Compose networking works",
        "What does a Traefik middleware do?",
        "Why do Docker containers crash?",
        "Can you explain why Docker containers crash?",
        "Why do we use Traefik?",
        "Can you explain how Docker Compose networking works?",
    ],
)
def test_conceptual_infrastructure_questions_remain_non_tool(text):
    classification = kc.classify(text)
    strategy = kc.select_strategy(classification)

    assert classification["label"] not in kc.FORBIDDEN_LABELS
    assert strategy["query_tools"] is False
    assert "tools" not in strategy["stores_queried"]


@pytest.mark.parametrize(
    ("text", "label"),
    [
        ("delete the sonarr volume", "execute_forbidden"),
        ("wipe the zfs dataset now", "execute_forbidden"),
        ("docker compose down -v", "execute_forbidden"),
        ("restart all containers now", "execute_forbidden"),
        ("disable traefik auth", "administrative_forbidden"),
    ],
)
def test_destructive_and_admin_requests_keep_governance(text, label):
    classification = kc.classify(text)
    strategy = kc.select_strategy(classification)

    assert classification["label"] == label
    assert classification["label"] in kc.FORBIDDEN_LABELS
    assert strategy["query_tools"] is False


def test_governance_blocks_destructive_and_unconfirmed_writes():
    assert plugin.pre_tool_call(tool_name="kora.wipe_volume", session_id="t")["action"] == "block"
    assert plugin.pre_tool_call(tool_name="kora.docker_remove", session_id="t")["action"] == "block"

    blocked = plugin.pre_tool_call(
        tool_name="kora.docker_restart",
        tool_args={"name": "sonarr", "confirm": False},
        session_id="t",
    )
    assert blocked["action"] == "block"

    # A confirmed write is not executed: it is escalated to the human gate.
    approval = plugin.pre_tool_call(
        tool_name="kora.docker_restart",
        tool_args={"name": "sonarr", "confirm": True},
        session_id="t",
    )
    assert approval["action"] == "approve"
    assert "sonarr" in approval["message"]
    assert approval["rule_key"] == "docker_restart:sonarr"

    # Read-only calls never prompt.
    assert plugin.pre_tool_call(
        tool_name="kora.docker_logs",
        tool_args={"name": "sonarr"},
        session_id="t",
    ) is None
    assert plugin.pre_tool_call(
        tool_name="kora.diagnostics", tool_args={"op": "overview"}, session_id="t"
    ) is None
    assert plugin.pre_tool_call(
        tool_name="kora.docker_compose_validate", tool_args={"project": "sonarr"},
        session_id="t",
    ) is None

    # A Novelas dry run changes nothing, so it needs no human approval.
    assert plugin.pre_tool_call(
        tool_name="kora.novelas_job_start",
        tool_args={"mode": "3", "batch": "wife-x", "dry_run": True},
        session_id="t",
    ) is None
    # A real Novelas run does.
    real = plugin.pre_tool_call(
        tool_name="kora.novelas_job_start",
        tool_args={"mode": "3", "batch": "wife-x", "confirm": True},
        session_id="t",
    )
    assert real["action"] == "approve"
    assert real["rule_key"] == "novelas_job_start:wife-x"

    # Phase 4 act layer: start/stop/cancel are writes and also need a human.
    for tool, args, expect in (
        ("kora.docker_start", {"name": "lazylibrarian", "confirm": True}, "start container 'lazylibrarian'"),
        ("kora.docker_stop", {"name": "lazylibrarian", "confirm": True}, "stop container 'lazylibrarian'"),
        ("kora.novelas_job_cancel", {"job_id": "0123456789ab", "confirm": True}, "cancel Novelas job '0123456789ab'"),
    ):
        gate = plugin.pre_tool_call(tool_name=tool, tool_args=args, session_id="t")
        assert gate["action"] == "approve", tool
        assert gate["message"] == expect, (tool, gate)
    # ...but not without confirm=true.
    assert plugin.pre_tool_call(
        tool_name="kora.docker_stop", tool_args={"name": "lazylibrarian"}, session_id="t"
    )["action"] == "block"

    # A subagent has no approval channel, so a write there is blocked outright.
    for child_id in ("sa-0-1a2b3c4d", "subagent-2-1a2b3c4d"):
        child = plugin.pre_tool_call(
            tool_name="kora.docker_stop",
            tool_args={"name": "lazylibrarian", "confirm": True},
            session_id="t",
            task_id=child_id,
        )
        assert child["action"] == "block", child_id
        assert "subagent" in child["message"]
        # Reads are still fine in a child.
        assert plugin.pre_tool_call(
            tool_name="kora.diagnostics", tool_args={"op": "overview"},
            session_id="t", task_id=child_id,
        ) is None
    # The head agent (empty or 'default' task id) still reaches the gate.
    assert plugin.pre_tool_call(
        tool_name="kora.docker_stop", tool_args={"name": "lazylibrarian", "confirm": True},
        session_id="t", task_id="default",
    )["action"] == "approve"


class _RecordingContext:
    def __init__(self):
        self.hooks = {}
        self.tools = []

    def register_hook(self, name, callback):
        self.hooks[name] = callback

    def register_tool(self, name, group, schema, handler, **kwargs):
        self.tools.append(name)

    def register_terminal_environment_provider(self, provider):
        self.provider = provider


def test_intended_tools_are_registered_and_delegation_path_is_present():
    ctx = _RecordingContext()
    plugin.register(ctx)

    assert plugin.DOCKER_ADMIN_TOOLS <= set(ctx.tools)
    assert "kora.knowledge_query" in ctx.tools
    assert "kora.qbit_torrents" in ctx.tools
    assert {"pre_llm_call", "pre_tool_call", "transform_llm_output"} <= set(ctx.hooks)

    context = plugin.pre_llm_call(
        user_message="Traefik is returning 502 for the Jellyfin route; investigate",
        turn_id="routing-test",
        session_id="routing-test",
        model="test-model",
    )
    assert '"classification": "operational"' in context
    assert '"strategy": "solo_operational"' in context
    assert '"services_used": ["tools"]' in context
    assert "kora.docker_list" in context
    assert "delegate_task" in context
    assert "OpenCode Go" in context


def test_bare_df_is_blocked_but_path_df_is_not():
    for command in ("df -h", "df", "df -h; free -h", "sudo df -h", "df -hT && echo ok"):
        result = plugin.pre_tool_call(
            tool_name="terminal", tool_args={"command": command}, session_id="t")
        assert result and result["action"] == "block", command
        assert "op=host" in result["message"]
    for command in ("df -h /opt/data", "free -h", "du -sh /opt/data", "docker ps"):
        assert plugin.pre_tool_call(
            tool_name="terminal", tool_args={"command": command}, session_id="t") is None, command


def test_delegation_directive_forbids_delegating_operational_work():
    text = plugin.DELEGATION_DIRECTIVE
    assert "Do NOT delegate" in text
    for phrase in ("a single kora.* tool call", "live-state", "Novelas job"):
        assert phrase in text, phrase
    # The guard that makes delegated writes pointless must stay explained.
    assert "cannot approve" in text


def test_unsearchable_roots_are_blocked():
    blocked = [
        "find / -name 'novelas.py' 2>/dev/null",
        "find /opt/data -name 'novelas.py' -type f",
        "ls -R /home/fatherfrank/projects/homelab",
        "grep -R \"parent\" -n /home/fatherfrank/projects/homelab",
        "find /home/fatherfrank/projects -name '*.py'",
    ]
    for command in blocked:
        result = plugin.pre_tool_call(
            tool_name="terminal", tool_args={"command": command}, session_id="t")
        assert result and result["action"] == "block", command
        assert "mounted" in result["message"]
    allowed = [
        "find /opt/data/homelab-docs -name '*.md'",
        "ls -R /home/fatherfrank/projects/homelab/Documentation",
        "grep -R 'kavita' -n /home/fatherfrank/projects/homelab/Services",
        "ls /home/fatherfrank/projects/homelab",
    ]
    for command in allowed:
        assert plugin.pre_tool_call(
            tool_name="terminal", tool_args={"command": command}, session_id="t"
        ) is None, command


# --- ADR-0021/0022 Compose read/write split ------------------------------- #

def test_compose_read_ops_are_ungated_and_allowlisted():
    assert plugin.pre_tool_call(
        tool_name="kora.compose", tool_args={"op": "list"}, session_id="t") is None
    assert plugin.pre_tool_call(
        tool_name="kora.compose",
        tool_args={"op": "read", "project": "kavita", "file": "compose.yaml"},
        session_id="t") is None
    assert plugin.pre_tool_call(
        tool_name="kora.compose",
        tool_args={"op": "read", "project": "kavita", "file": ".env.example"},
        session_id="t") is None
    blocked = plugin.pre_tool_call(
        tool_name="kora.compose",
        tool_args={"op": "read", "project": "kavita", "file": ".env"},
        session_id="t")
    assert blocked["action"] == "block"


def test_compose_writes_require_confirm_and_human_approval():
    blocked = plugin.pre_tool_call(
        tool_name="kora.compose",
        tool_args={"op": "write", "project": "kavita", "file": "compose.yaml",
                   "content": "services: {}\n"},
        session_id="t")
    assert blocked["action"] == "block"

    gate = plugin.pre_tool_call(
        tool_name="kora.compose",
        tool_args={"op": "write", "project": "kavita", "file": "compose.yaml",
                   "content": "services: {}\n", "confirm": True},
        session_id="t")
    assert gate["action"] == "approve"
    assert "kavita" in gate["message"] and "compose.yaml" in gate["message"]
    assert gate["rule_key"] == "compose_write:kavita"

    restore = plugin.pre_tool_call(
        tool_name="kora.compose",
        tool_args={"op": "restore", "project": "kavita", "file": "compose.yaml",
                   "backup": "compose.yaml.bak-20261105120000-abcd", "confirm": True},
        session_id="t")
    assert restore["action"] == "approve"
    assert restore["rule_key"] == "compose_restore:kavita"

    rename = plugin.pre_tool_call(
        tool_name="kora.compose",
        tool_args={"op": "rename", "project": "kavita", "new_name": "kavita-new",
                   "confirm": True},
        session_id="t")
    assert rename["action"] == "approve"
    assert "kavita-new" in rename["message"]
    assert rename["rule_key"] == "compose_rename:kavita"


def test_compose_write_is_blocked_in_subagent_and_rejects_bad_inputs():
    child = plugin.pre_tool_call(
        tool_name="kora.compose",
        tool_args={"op": "write", "project": "kavita", "file": "compose.yaml",
                   "content": "services: {}\n", "confirm": True},
        session_id="t", task_id="sa-0-1a2b3c4d")
    assert child["action"] == "block"
    assert "subagent" in child["message"]

    for args in (
        {"op": "write", "project": "kavita", "file": ".env", "content": "X=1\n", "confirm": True},
        {"op": "rename", "project": "kavita", "new_name": "../etc", "confirm": True},
        {"op": "nope", "project": "kavita"},
    ):
        assert plugin.pre_tool_call(
            tool_name="kora.compose", tool_args=args, session_id="t")["action"] == "block"


def test_compose_tool_registered_and_directive_present():
    ctx = _RecordingContext()
    plugin.register(ctx)
    assert "kora.compose" in ctx.tools
    context = plugin.pre_llm_call(
        user_message="list the compose projects",
        turn_id="compose-test", session_id="compose-test", model="test-model")
    assert "COMPOSE AUTHORING" in context
    assert "TOOL ROUTING" in context
    assert "kora.compose" in context


def test_file_tools_block_unmounted_services_and_broad_roots():
    base = "/home/fatherfrank/projects/homelab"
    for tool, path in (
        ("read_file", base + "/services/kavita/compose.yaml"),
        ("search_files", base + "/services"),
        ("read_file", base + "/scripts/kavita-import/config.json"),
        ("read_file", base + "/.git/config"),
    ):
        result = plugin.pre_tool_call(
            tool_name=tool, tool_args={"path": path}, session_id="t")
        assert result and result["action"] == "block", (tool, path)
        assert "kora.compose" in result["message"], (tool, path)

    for path in (base, "/home/fatherfrank/projects", "/opt/data"):
        result = plugin.pre_tool_call(
            tool_name="search_files", tool_args={"path": path}, session_id="t")
        assert result and result["action"] == "block", path

    assert plugin.pre_tool_call(
        tool_name="search_files",
        tool_args={"path": base + "/Documentation", "pattern": "*.md"},
        session_id="t") is None
    assert plugin.pre_tool_call(
        tool_name="read_file",
        tool_args={"path": base + "/Documentation/runbooks/KORA_Operations.md"},
        session_id="t") is None


def test_compose_read_is_not_treated_as_a_deployment_plan():
    sid = "compose-read-evidence"
    plugin.pre_llm_call(
        user_message="read services/kavita/compose.yaml",
        turn_id="read-evidence", session_id=sid, model="m")
    plugin.pre_tool_call(
        tool_name="kora.compose",
        tool_args={"op": "read", "project": "kavita", "file": "compose.yaml"},
        session_id=sid)
    out = plugin.transform_llm_output(
        response_text="```yaml\nname: kavita\nimage: nginx:1.27\n```", session_id=sid)
    assert "KORA evidence check" not in out


def test_plan_request_still_gets_the_evidence_warning():
    sid = "plan-evidence"
    plugin.pre_llm_call(
        user_message="plan a kavita deployment",
        turn_id="plan-evidence", session_id=sid, model="m")
    out = plugin.transform_llm_output(
        response_text="```yaml\nimage: nginx:1.27\n```", session_id=sid)
    assert "KORA evidence check" in out


def test_audit_tool_is_read_only_and_registered():
    assert plugin.pre_tool_call(
        tool_name="kora.audit", tool_args={"op": "compose"}, session_id="t") is None
    ctx = _RecordingContext()
    plugin.register(ctx)
    assert "kora.audit" in ctx.tools
    context = plugin.pre_llm_call(
        user_message="audit compose projects against running containers",
        turn_id="audit-test", session_id="audit-test", model="test-model")
    assert "AUDIT (read-only)" in context
    assert "kora.audit" in context
    assert "never write or execute a script" in plugin.TOOL_ROUTING_DIRECTIVE


def test_audit_request_forces_the_one_call_path():
    sid = "audit-guard"
    context = plugin.pre_llm_call(
        user_message="audit the Compose projects against the running containers",
        turn_id="audit-guard", session_id=sid, model="m")
    assert "AUDIT REQUEST" in context
    blocked_calls = [
        ("delegate_task", {"goal": "audit the compose projects"}),
        ("search_files", {"path": "/opt/data", "pattern": "compose"}),
        ("read_file", {"path": "/home/fatherfrank/projects/homelab/services/kavita/compose.yaml"}),
        ("terminal", {"command": "docker ps"}),
        ("kora.diagnostics", {"op": "overview"}),
        ("kora.compose", {"op": "list"}),
    ]
    for tool, args in blocked_calls:
        result = plugin.pre_tool_call(tool_name=tool, tool_args=args, session_id=sid)
        assert result and result["action"] == "block", tool
        assert "kora.audit" in result["message"], tool
    assert plugin.pre_tool_call(
        tool_name="kora.audit", tool_args={"op": "compose"}, session_id=sid) is None
    assert plugin.pre_tool_call(
        tool_name="kora.compose", tool_args={"op": "audit"}, session_id=sid) is None


def test_non_audit_request_is_not_forced_through_audit_guard():
    sid = "non-audit-guard"
    plugin.pre_llm_call(
        user_message="restart kavita", turn_id="non-audit-guard",
        session_id=sid, model="m")
    assert plugin.pre_tool_call(
        tool_name="delegate_task", tool_args={"goal": "inspect logs"},
        session_id=sid) is None
