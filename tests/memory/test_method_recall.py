"""Bounded method recall: what may surface, what must never surface, and the
layering boundaries that keep recall out of the wrong place."""

from types import SimpleNamespace

import pytest

from backend.competition.recall import recall_for_challenge
from backend.core.config import RuntimeConfig
from backend.foundation import store as foundation_store
from backend.foundation.models import OBS_EVIDENCE_RECORDED, SOURCE_TOOL
from backend.memory.memory_seed import load_seed_entries
from backend.memory.memory_store import Memory
from backend.memory.recall import format_method, recall_methods, recall_for_project
from backend.members.member_tools import tools_for_category
from backend.projects import store as project_store


def _memory(identifier, title, content, tags, project_id=None):
    return Memory(
        id=identifier,
        category="knowledge",
        title=title,
        content=content,
        tags=tags,
        project_id=project_id,
        source="diamond",
        created_at="2026-11-16T00:00:00Z",
    )


SQL = _memory(
    "learned-sql",
    "web：查询差异验证",
    "方法：比较查询条件与独立响应信号，先确认 SQL 解释差异。",
    ["sql", "sqli"],
    "previous-project",
)
TEMPLATE = _memory(
    "learned-template",
    "web：模板异常归因",
    "方法：通过不同输入与异常变化确认模板解释位置。",
    ["ssti", "template", "python"],
)


def _recall(items, facts=(), **kwargs):
    return recall_methods(
        {
            "project_id": "current",
            "metadata": {"title": "SQL assessment", "category": "web"},
        },
        store=SimpleNamespace(list=lambda _: items),
        facts=facts,
        **kwargs,
    )


def test_learned_non_seed_title_has_method_and_provenance():
    result = _recall([SQL])[0]
    assert result["memory_id"] == "learned-sql"
    assert result["source_project_id"] == "previous-project"
    assert result["preconditions"] and result["reason"]
    assert "比较查询" in result["method"]
    assert "当场验证" in result["direction"]


def test_latest_observations_override_old_title_and_alias_error_features():
    result = _recall(
        [SQL, TEMPLATE],
        [{"id": "f1", "description": "Jinja2 UndefinedError in python"}],
    )
    assert [r["memory_id"] for r in result] == ["learned-template"]
    assert "当前事实" in result[0]["reason"]


def test_short_method_prefers_method_paragraph_over_a_long_chain():
    item = SQL.model_copy(
        update={
            "content": "通用链条：" + "查询差异 → " * 40 + "方法：比较独立 SQL 响应。"
        }
    )
    result = _recall([item], item_chars=20)[0]
    assert result["method"].startswith("比较独立 SQL 响应")


def test_failed_direction_can_supply_query_when_there_are_no_observations():
    result = _recall(
        [TEMPLATE], attempts=[{"description": "已否证 Jinja2 模板猜测，需要独立验证"}]
    )
    assert result[0]["memory_id"] == "learned-template"
    assert "失败方向" in result[0]["reason"]


@pytest.mark.parametrize(
    "content", ["Contact 192.0.2.1", "read /flag", "payload: literal", "flag{secret}"]
)
def test_untransferable_memory_is_rejected(content):
    assert _recall([SQL.model_copy(update={"content": content})]) == []


def test_self_echo_duplicates_budget_and_tactic_style():
    assert _recall([SQL.model_copy(update={"project_id": "current"})]) == []
    result = _recall([SQL, SQL.model_copy(update={"id": "duplicate"})], item_chars=20)
    assert len(result) == 1 and len(result[0]["method"]) <= 20
    assert _recall([SQL], style="tactic") == [{"tactic": SQL.title}]


# --- layering boundaries ---------------------------------------------------


@pytest.mark.parametrize("category", ["web", "crypto", "pentest"])
def test_member_tools_never_advertise_memory(category):
    names = {tool["name"] for tool in tools_for_category(category)}
    assert not names.intersection({"memory_search", "memory_get"})


def test_recall_only_whitelisted_names_not_bodies():
    title = load_seed_entries()[0]["title"]
    mem = SimpleNamespace(
        title=title,
        category="knowledge",
        tags=["sql"],
        content="Compare independent observable signals.",
    )
    store = SimpleNamespace(list=lambda category: [mem])
    result = recall_for_challenge(
        {"metadata": {"title": "SQL", "category": "web"}}, store=store
    )
    assert result == [{"tactic": title}]
    assert "Compare" not in str(result)


@pytest.mark.parametrize(
    "body",
    [
        "Contact 192.0.2.1",
        "Read /flag",
        "Inspect /etc/passwd",
        "payload: secret",
        "curl https://example.test",
        "flag{secret}",
        "xbow benchmark",
        "C:\\temp\\secret",
    ],
)
def test_recall_rejects_identity_paths_payloads(body):
    title = load_seed_entries()[0]["title"]
    mem = SimpleNamespace(title=title, category="knowledge", tags=["sql"], content=body)
    assert (
        recall_for_challenge(
            {"metadata": {"title": "SQL"}}, store=SimpleNamespace(list=lambda _: [mem])
        )
        == []
    )


def test_off_disables_scheduler_recall():
    from backend.competition.service import CompetitionService

    service = object.__new__(CompetitionService)
    service.state = SimpleNamespace(
        config=SimpleNamespace(runtime=SimpleNamespace(memory_inject_mode="off"))
    )
    assert service._recall_tactics({"metadata": {"title": "SQL"}}) == []


# --- recall over the durable project evidence -----------------------------


@pytest.mark.postgres
def test_pentest_board_evidence_changes_recall_without_publish_fact():
    from backend.persistence.database import Database
    from backend.pentest import store as board

    db = Database().configure()
    try:
        with db.connect() as conn:
            pid = project_store.create_project(
                conn, "Assessment", "SQL query", "Verify", "pentest"
            )
            store = SimpleNamespace(list=lambda _: [SQL, TEMPLATE])
            assert (
                recall_for_project(conn, pid, store, RuntimeConfig())[0]["memory_id"]
                == SQL.id
            )
            board.apply(
                conn,
                pid,
                "record_evidence",
                {
                    "path": "error.txt",
                    "summary": "Jinja2 UndefinedError traceback in python",
                },
                read_artifact=lambda _: b"error response",
            )
            assert (
                recall_for_project(conn, pid, store, RuntimeConfig())[0]["memory_id"]
                == TEMPLATE.id
            )
    finally:
        db.close()


@pytest.mark.postgres
def test_real_recall_does_not_acquire_a_second_pool_connection():
    from backend.persistence.database import Database
    from backend.memory.memory_store import MemoryStore

    db = Database(min_size=1, max_size=1).configure()
    try:
        store = MemoryStore(db)
        store.add("knowledge", SQL.title, SQL.content, SQL.tags)
        with db.connect() as conn:
            pid = project_store.create_project(
                conn, "Assessment", "SQL query", "Verify", "pentest"
            )
            foundation_store.record(
                conn,
                pid,
                kind=OBS_EVIDENCE_RECORDED,
                source_kind=SOURCE_TOOL,
                payload={"summary": "SQL independent response"},
            )
            assert recall_for_project(conn, pid, store, RuntimeConfig())
    finally:
        db.close()


@pytest.mark.postgres
def test_solved_writer_output_is_reused_by_another_pentest_project():
    from backend.core.memory_writer import write_memory
    from backend.persistence.database import Database
    from backend.memory.memory_store import MemoryStore

    db = Database().configure()
    try:
        store = MemoryStore(db)
        with db.connect() as conn:
            original = project_store.create_project(
                conn, "Earlier", "Input", "Verify", "web"
            )
            foundation_store.record(
                conn,
                original,
                kind=OBS_EVIDENCE_RECORDED,
                source_kind=SOURCE_TOOL,
                payload={
                    "summary": (
                        "SQL injection union select confirmed by independent "
                        "query response differences."
                    )
                },
            )
        written = write_memory(db, original, store)
        assert written
        with db.connect() as conn:
            pid = project_store.create_project(conn, "New", "Scope", "Verify", "pentest")
            foundation_store.record(
                conn,
                pid,
                kind=OBS_EVIDENCE_RECORDED,
                source_kind=SOURCE_TOOL,
                payload={"summary": "当前查询出现 SQL 语法错误，独立响应可比较。"},
            )
            runtime = RuntimeConfig()
            methods = recall_for_project(conn, pid, store, runtime)
            assert methods and methods[0]["source_project_id"] == original
            assert recall_for_project(conn, original, store, runtime) == []
            assert (
                recall_for_project(
                    conn, pid, store, RuntimeConfig(memory_inject_mode="off")
                )
                == []
            )
            rendered = format_method(methods[0])
            assert "历史方法" in rendered and methods[0]["memory_id"] in rendered
    finally:
        db.close()
