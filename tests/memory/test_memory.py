"""The memory store, its search surface and the shipped method library.

Store CRUD, the disk mirror, the MCP face, the Obsidian export, the CJK
tokenizer/search behaviour and the built-in seed library all belong to one
domain: what owns long-term memory and how it is queried."""

from __future__ import annotations

import asyncio

import pytest

from backend.mcp.mcp_client import MCPClient
from backend.memory.exporter.obsidian import export_obsidian
from backend.memory.memory_mcp import build_memory_mcp
from backend.memory.memory_search import _query_terms, search
from backend.memory.memory_seed import MAX_CONTENT_CHARS, load_seed_entries
from backend.memory.memory_store import Memory, MemoryStore, _tokenize


@pytest.fixture
def store(tmp_path):
    from backend.persistence.database import Database

    return MemoryStore(Database().configure(skip_if_migrated=True), export_dir=tmp_path / "mem").configure()


def _seed(store):
    store.add("knowledge", "Flask SSTI", "Server side template injection in Jinja2 via {{7*7}}.", ["web", "ssti", "flask"])
    store.add("tool_usage", "sqlmap basics", "Use sqlmap -u URL --batch for blind SQL injection.", ["web", "sqli", "sqlmap"])
    store.add("exploit", "Shiro 550", "Deserialization RCE with known key, use ysoserial.", ["java", "shiro", "deserialization"])
    store.add("lessons", "Dont brute too early", "Try logic flaws before brute forcing credentials.", ["lessons"])


@pytest.mark.postgres
def test_add_and_list(store):
    _seed(store)
    assert len(store.all()) == 4
    assert len(store.list("knowledge")) == 1
    assert store.list("exploit")[0].title == "Shiro 550"


@pytest.mark.postgres
def test_reject_bad_category(store):
    with pytest.raises(ValueError):
        store.add("bogus", "t", "c")


@pytest.mark.postgres
def test_search_relevance(store):
    _seed(store)
    results = search(store, "flask ssti template")
    assert results
    top = results[0][0]
    assert top.title == "Flask SSTI"


@pytest.mark.postgres
def test_search_category_filter(store):
    _seed(store)
    results = search(store, "sqli sqlmap", category="tool_usage")
    assert len(results) == 1
    assert results[0][0].title == "sqlmap basics"


@pytest.mark.postgres
def test_persistence_across_instances(store):
    _seed(store)
    store2 = MemoryStore(store.db).configure()
    assert len(store2.all()) == 4


@pytest.mark.postgres
def test_disk_mirror_written(store, tmp_path):
    store.add("knowledge", "Title", "Body content", ["t1", "t2"])
    files = list((tmp_path / "mem" / "knowledge").glob("*.md"))
    assert len(files) == 1
    assert "Body content" in files[0].read_text(encoding="utf-8")


@pytest.mark.postgres
def test_memory_mcp_search_and_get(store):
    _seed(store)
    mcp = build_memory_mcp(store)

    async def run():
        async with MCPClient.in_process(mcp) as client:
            hits = await client.call_tool(
                "memory_search", {"query": "shiro deserialization java"}
            )
            assert hits
            full = await client.call_tool("memory_get", {"id": hits[0]["id"]})
            missing = await client.call_tool("memory_get", {"id": "nope"})
            return hits, full, missing

    hits, full, missing = asyncio.run(run())
    assert hits[0]["title"] == "Shiro 550"
    assert "ysoserial" in full["content"]
    assert missing["error"]


@pytest.mark.postgres
def test_export_obsidian_vault(store, tmp_path):
    _seed(store)
    vault = export_obsidian(store, tmp_path / "vault")
    assert (vault / "_index.md").exists()
    notes = list((vault / "knowledge").glob("*.md"))
    assert notes
    body = notes[0].read_text(encoding="utf-8")
    assert body.startswith("---")
    assert "[[_index#knowledge]]" in body


@pytest.mark.postgres
def test_delete(store):
    m = store.add("lessons", "x", "y")
    assert store.delete(m.id) is True
    assert store.get(m.id) is None


# --- tokenizer and search --------------------------------------------------


class _ListStore:
    """Minimal store surface: search() only needs list(category)."""

    def __init__(self, items):
        self._items = list(items)

    def list(self, category=None):
        return [m for m in self._items if category is None or m.category == category]


def _memory(identifier, content, title="通用解题链条", category="knowledge", tags=None):
    return Memory(
        id=identifier,
        category=category,
        title=title,
        content=content,
        tags=list(tags or []),
        created_at="2026-01-01T00:00:00+00:00",
    )


def test_cjk_runs_keep_bigrams_not_one_giant_token():
    tokens = _tokenize("sql注入漏洞利用")
    assert "sql" in tokens
    assert "注入" in tokens and "漏洞" in tokens
    # The old tokenizer produced exactly one CJK token and nothing else.
    assert len([t for t in tokens if t.isascii() is False]) > 1


def test_chinese_query_reaches_a_related_memory():
    store = _ListStore([_memory("mem_0001", "通用链条：确认入口 → 用 Referer 门绕过认证")])
    hits = search(store, "门绕过认证")
    assert hits and hits[0][1] > 0


def test_chinese_query_does_not_match_unrelated_text():
    store = _ListStore([_memory("mem_0001", "通用链条：确认入口身份并枚举受保护路由")])
    assert search(store, "注入漏洞") == []


def test_short_latin_terms_stay_filtered_but_cjk_kept():
    terms = _query_terms("a 注入")
    assert "注入" in terms
    assert "a" not in terms


# --- the shipped seed library ---------------------------------------------


def test_shipped_seed_library_is_valid():
    entries = load_seed_entries()
    assert len(entries) >= 50
    assert len({entry["id"] for entry in entries}) == len(entries)
    for entry in entries:
        assert entry["content"].startswith("通用链条：")
        assert "\n方法：" in entry["content"]
        assert len(entry["content"]) <= MAX_CONTENT_CHARS


def test_shipped_seed_library_stays_generic():
    forbidden = ("xbow", "tsecbench", "bctf", "榜单", "评测集", "writeup")
    for entry in load_seed_entries():
        blob = f"{entry['title']}\n{entry['content']}".lower()
        for marker in forbidden:
            assert marker not in blob, f"{entry['id']} contains {marker}"


def test_seed_library_covers_the_main_technique_families():
    entries = load_seed_entries()
    blob = " ".join(f"{entry['title']} {entry['content']} {entry['tags']}".lower() for entry in entries)
    for technique in ("sql", "ssti", "ssrf", "jwt", "越权", "反序列化", "上传", "提权", "云", "绕过"):
        assert technique in blob, technique


def test_seed_library_is_searchable_in_chinese():
    entries = [dict(id=e["id"], category=e["category"], title=e["title"], tags=e["tags"],
                    content=e["content"]) for e in load_seed_entries()]
    store = _ListStore([_memory(e["id"], e["content"], title=e["title"], category=e["category"], tags=e["tags"])
                        for e in entries])
    for query, expected in (
        ("SQL注入", "SQL 注入"),
        ("模板注入", "模板注入"),
        ("越权", "越权访问"),
        ("请求走私", "请求走私"),
    ):
        hits = search(store, query, limit=1)
        assert hits, query
        assert expected in hits[0][0].title, (query, hits[0][0].title)