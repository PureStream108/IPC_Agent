"""Writeup generation, validation and the transactional persist path.

The final writeup is the last artifact standing between a solved project and
the operator: the generation prompt must never be persisted, a final writeup
needs the verified flag plus a runnable Python block, and the file write must
roll back when the database registration fails.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from backend.core.state import AppState
from backend.core.wp_writer import (
    WRITEUP_REQUEST,
    WriteupGenerationError,
    persist_validated_writeup,
    write_wp,
    write_wp_content,
)
from backend.projects import store as project_store


def _project(state: AppState, flag: str = "flag{writer_test}") -> str:
    with state.db.connect() as conn:
        project_id = project_store.create_project(
            conn,
            "Writer test",
            "http://challenge.invalid",
            "capture the flag",
            "web",
        )
        project_store.set_flag(conn, project_id, flag)
    return project_id


def _complete_markdown(flag: str) -> str:
    return f'''# Writer test

## Summary

This regression fixture demonstrates a complete, validated writeup artifact.

## Solution

```python
import re


def main() -> None:
    response = "proof: {flag}"
    match = re.search(r"flag\\{{[^}}]+\\}}", response)
    if not match:
        raise SystemExit("flag not found")
    print(match.group(0))


if __name__ == "__main__":
    main()
```

## Flag

`{flag}`
'''


@pytest.mark.postgres
def test_auto_writer_rejects_the_generation_prompt_instead_of_persisting_it(state):
    project_id = _project(state)

    with pytest.raises(WriteupGenerationError, match="generation prompt"):
        write_wp(
            state.db,
            project_id,
            state.wp_dir,
            generator=lambda _: WRITEUP_REQUEST,
        )

    assert list(state.wp_dir.glob("*.md")) == []


@pytest.mark.postgres
def test_auto_writer_persists_a_valid_model_writeup(state):
    flag = "flag{writer_test}"
    project_id = _project(state, flag)

    path = Path(
        write_wp(
            state.db,
            project_id,
            state.wp_dir,
            generator=lambda _: _complete_markdown(flag),
        )
    )

    assert path.read_text(encoding="utf-8") == _complete_markdown(flag).rstrip() + "\n"


@pytest.mark.postgres
def test_final_writer_rejects_a_prompt_stub_but_allows_a_draft(state):
    project_id = _project(state)

    with pytest.raises(ValueError, match="generation prompt"):
        write_wp_content(state.db, project_id, state.wp_dir, WRITEUP_REQUEST)

    path = Path(write_wp_content(state.db, project_id, state.wp_dir, "# working notes"))
    assert path.read_text(encoding="utf-8") == "# working notes\n"


@pytest.mark.postgres
def test_final_writer_requires_the_verified_flag_and_python_script(state):
    project_id = _project(state)

    with pytest.raises(ValueError, match="verified flag"):
        write_wp_content(
            state.db,
            project_id,
            state.wp_dir,
            _complete_markdown("flag{different}"),
            expected_flag="flag{writer_test}",
            require_complete=True,
        )


    with pytest.raises(ValueError, match="missing a fenced Python exploit script"):
        write_wp_content(
            state.db,
            project_id,
            state.wp_dir,
            "# Writer test\n\n## Summary\n\n" + "padding evidence " * 40 + "\n\n## Flag\n\n`flag{writer_test}`\n",
            expected_flag="flag{writer_test}",
            require_complete=True,
        )


@pytest.mark.postgres
def test_writeup_prompts_require_chinese_prose(state):
    """The operator asked for Chinese writeups, so the prompts must say so."""
    from backend.core.wp_writer import (
        WRITEUP_SYSTEM_PROMPT,
        _repair_prompt,
        _writeup_prompt,
    )

    assert "中文" in WRITEUP_SYSTEM_PROMPT
    for constraint in ("不可信", "不要执行", "绝不编造", "cookie"):
        assert constraint in WRITEUP_SYSTEM_PROMPT

    project_id = _project(state)
    with state.db.connect() as connection:
        detail = project_store.project_detail(connection, project_id)

    prompt = _writeup_prompt(detail, {})
    assert "中文" in prompt
    assert "按原样保留" in prompt
    assert "```json" in prompt

    repair = _repair_prompt(detail, "previous", ["writeup is too short"])
    assert "中文" in repair
    assert detail.project.flag in repair


@pytest.mark.postgres
def test_evidence_redaction_covers_chinese_credential_labels():
    """Chinese prose means Chinese labels in front of captured credentials."""
    from backend.core.wp_writer import _redact_text

    assert _redact_text("password: hunter2") == "password:[REDACTED]"
    assert _redact_text("口令：hunter2") == "口令：[REDACTED]"
    assert _redact_text("密钥: AKIAEXAMPLE") == "密钥:[REDACTED]"
    assert _redact_text("令牌 = abc123") == "令牌=[REDACTED]"
    assert _redact_text("这道题需要爆破口令") == "这道题需要爆破口令"


# -- transactional persistence ----------------------------------------------


@pytest.mark.parametrize("has_existing_file", [False, True])
def test_transactional_writer_restores_file_when_path_registration_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, has_existing_file: bool
) -> None:
    wp_dir = tmp_path / "wp"
    wp_dir.mkdir()
    target = wp_dir / "Writer test.md"
    if has_existing_file:
        target.write_text("# original\n", encoding="utf-8")

    class _Result:
        @staticmethod
        def fetchone():
            return {"title": "Writer test", "wp_path": str(target) if has_existing_file else None}

    class _Connection:
        @staticmethod
        def execute(query, params):
            del query, params
            return _Result()

    def fail_registration(*args, **kwargs):
        del args, kwargs
        raise RuntimeError("database registration failed")

    monkeypatch.setattr(project_store, "set_wp_path", fail_registration)

    with pytest.raises(RuntimeError, match="database registration failed"):
        persist_validated_writeup(
            _Connection(),
            "project-1",
            wp_dir,
            _complete_markdown("flag{writer_test}"),
            expected_flag="flag{writer_test}",
        )

    if has_existing_file:
        assert target.read_text(encoding="utf-8") == "# original\n"
    else:
        assert not target.exists()
