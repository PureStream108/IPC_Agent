"""The skills store: installation, catalogue, folder placement and reads.

The Member-facing half of skills (the prompt block and skill_read dispatch)
lives with the Member tests; this file keeps the store contract they rely on.
"""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from pathlib import Path

import pytest

from backend.members.base_member import build_native_system_prompt, render_skills_block
from backend.skills.store import (
    DEFAULT_REPOSITORY,
    DEFAULT_REVISION,
    FOLDERS,
    SkillStore,
)


def archive(files):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as output:
        for name, content in files.items():
            output.writestr(name, content)
    return stream.getvalue()


class Response:
    def __init__(self, content):
        self.content = content

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def raise_for_status(self):
        pass

    def iter_content(self, size):
        yield self.content


def test_versioned_install_offline_bootstrap_and_disable(tmp_path, monkeypatch):
    content = archive({"repo/ctf-web/SKILL.md": "# Web\nEvidence first", "repo/LICENSE": "license"})
    calls = []
    monkeypatch.setattr("backend.skills.store.requests.get", lambda *a, **kw: calls.append(a[0]) or Response(content))
    bundled = SkillStore(tmp_path / "bundled")
    bundled.install(DEFAULT_REPOSITORY, DEFAULT_REVISION)
    installed = SkillStore(tmp_path / "installed", tmp_path / "bundled")
    installed.bootstrap()
    installed.bootstrap()
    assert len(calls) == 1
    assert installed.for_category("web")[0]["skills"] == ["ctf-web/SKILL.md"]
    installed.enable(DEFAULT_REPOSITORY, False)
    assert installed.snapshot() == []
    assert "Evidence" in installed.read(DEFAULT_REPOSITORY, DEFAULT_REVISION, "ctf-web/SKILL.md")
    installed.install(DEFAULT_REPOSITORY, DEFAULT_REVISION)
    assert len(calls) == 1
    assert installed.snapshot()

def test_skill_archive_path_escape_is_rejected(tmp_path, monkeypatch):
    content = archive({"repo/../../escape/SKILL.md": "bad"})
    monkeypatch.setattr("backend.skills.store.requests.get", lambda *a, **kw: Response(content))
    store = SkillStore(tmp_path / "installed")
    with pytest.raises(ValueError, match="path"):
        store.install(DEFAULT_REPOSITORY, DEFAULT_REVISION)
    assert store.packages() == []


def test_install_requires_immutable_commit(tmp_path):
    with pytest.raises(ValueError, match="commit"):
        SkillStore(tmp_path).install(DEFAULT_REPOSITORY, "main")


def _sorted_bundle(tmp_path, monkeypatch):
    content = archive({
        "repo/ctf-web/SKILL.md": "# Web",
        "repo/ctf-pwn/SKILL.md": "# Pwn",
        "repo/ctf-crypto/SKILL.md": "# Crypto",
        "repo/ctf-reverse/SKILL.md": "# Reverse",
        "repo/ctf-ai-ml/SKILL.md": "# AI",
        "repo/ctf-misc/SKILL.md": "# Misc",
        "repo/solve-challenge/SKILL.md": "# Solve",
    })
    monkeypatch.setattr("backend.skills.store.requests.get", lambda *a, **kw: Response(content))
    store = SkillStore(tmp_path / "installed")
    store.install(DEFAULT_REPOSITORY, DEFAULT_REVISION)
    return store


def test_bundled_package_is_pre_sorted_by_challenge_type(tmp_path, monkeypatch):
    tree = _sorted_bundle(tmp_path, monkeypatch).tree()
    assert [item["name"] for item in tree["Web"]] == ["ctf-web"]
    assert [item["name"] for item in tree["Pwn"]] == ["ctf-pwn"]
    assert [item["name"] for item in tree["Crypto"]] == ["ctf-crypto"]
    assert [item["name"] for item in tree["Reverse"]] == ["ctf-reverse"]
    assert [item["name"] for item in tree["AI"]] == ["ctf-ai-ml"]
    assert sorted(item["name"] for item in tree["Misc"]) == ["ctf-misc", "solve-challenge"]
    assert tree["Custom"] == []


def test_uploaded_skill_lands_in_custom_and_reaches_every_category(tmp_path, monkeypatch):
    store = _sorted_bundle(tmp_path, monkeypatch)
    store.upload("House Style.md", "# House style\nalways verify the flag")
    assert [item["name"] for item in store.tree()["Custom"]] == ["House-Style"]
    for category in ("web", "pwn", "crypto", "ai", "misc"):
        distributed = {s for package in store.for_category(category) for s in package["skills"]}
        assert "House-Style/SKILL.md" in distributed
    with pytest.raises(ValueError, match="already exists"):
        store.upload("House Style.md", "# duplicate")
    with pytest.raises(ValueError, match="empty"):
        store.upload("Blank", "   ")


def test_moving_a_skill_changes_what_assignments_receive(tmp_path, monkeypatch):
    store = _sorted_bundle(tmp_path, monkeypatch)
    assert "ctf-pwn/SKILL.md" in {
        s for package in store.for_category("pwn") for s in package["skills"]
    }
    store.move(DEFAULT_REPOSITORY, "ctf-pwn/SKILL.md", "Web")
    assert "ctf-pwn/SKILL.md" in {
        s for package in store.for_category("web") for s in package["skills"]
    }
    assert "ctf-pwn/SKILL.md" not in {
        s for package in store.for_category("pwn") for s in package["skills"]
    }
    with pytest.raises(ValueError, match="folder"):
        store.move(DEFAULT_REPOSITORY, "ctf-web/SKILL.md", "Nonexistent")
    with pytest.raises(KeyError):
        store.move(DEFAULT_REPOSITORY, "ctf-absent/SKILL.md", "Web")


@pytest.mark.parametrize(
    "spec",
    ["", "rm -rf /", "a b", "http://x/y.git", "$(whoami)", "x/y; ls", "../../etc/passwd"],
)
def test_npx_spec_rejects_anything_but_a_slug_or_https_git_url(tmp_path, spec):
    with pytest.raises(ValueError):
        SkillStore(tmp_path).npx_spec(spec)


@pytest.mark.parametrize(
    "spec",
    ["ljagiello/ctf-skills", "https://github.com/ljagiello/ctf-skills.git"],
)
def test_npx_spec_accepts_a_slug_and_an_https_git_url(tmp_path, spec):
    assert SkillStore(tmp_path).npx_spec(spec) == spec


def test_install_with_npx_imports_the_cli_output(tmp_path, monkeypatch):
    recorded = {}

    class Completed:
        returncode = 0
        stdout = "added ctf-skills"
        stderr = ""

    def fake_run(command, **kwargs):
        recorded["command"] = command
        recorded["kwargs"] = kwargs
        skill = Path(kwargs["cwd"]) / ".agents" / "skills" / "ctf-web"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(
            "---\nname: ctf-web\ndescription: Web notes\n---\n# Web\n\nSource review.\n",
            encoding="utf-8",
        )
        (skill / "notes.txt").write_text("payload notes\n", encoding="utf-8")
        return Completed()

    monkeypatch.setattr("subprocess.run", fake_run)
    monkeypatch.setattr("backend.skills.store.shutil.which", lambda name: "npx")
    store = SkillStore(tmp_path / "installed")
    result = store.install_with_npx("ljagiello/ctf-skills")

    assert recorded["command"] == [
        "npx", "--yes", "skills", "add", "ljagiello/ctf-skills",
        "--json", "-y", "--copy", "--skill", "*",
    ]
    assert "shell" not in recorded["kwargs"]
    assert "added ctf-skills" in result["output"]
    assert result["repository"] == "ljagiello/ctf-skills"
    assert any(item["name"] == "ctf-web" for item in store.tree()["Web"])
    assert "Source review." in store.read_skill("ctf-web")["content"]


def test_install_with_npx_uses_json_path_when_canonical_copy_is_missing(tmp_path, monkeypatch):
    class Completed:
        returncode = 0
        stderr = ""

    def fake_run(command, **kwargs):
        skill = Path(kwargs["cwd"]) / ".claude" / "skills" / "custom-one"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("# Custom\n\nUse the custom path.\n", encoding="utf-8")
        Completed.stdout = json.dumps([
            {"name": "custom-one", "path": str(skill), "source": "acme/skills"}
        ])
        return Completed()

    monkeypatch.setattr("subprocess.run", fake_run)
    monkeypatch.setattr("backend.skills.store.shutil.which", lambda name: "npx")
    store = SkillStore(tmp_path / "installed")
    result = store.install_with_npx("acme/skills")

    assert result["repository"] == "acme/skills"
    assert any(item["name"] == "custom-one" for item in store.tree()["Misc"])
    assert "Use the custom path." in store.read_skill("custom-one")["content"]


def test_install_with_npx_reports_a_failed_cli(tmp_path, monkeypatch):
    class Failed:
        returncode = 1
        stdout = ""
        stderr = "clone failed"

    monkeypatch.setattr("subprocess.run", lambda *args, **kwargs: Failed())
    monkeypatch.setattr("backend.skills.store.shutil.which", lambda name: "npx")
    store = SkillStore(tmp_path / "installed")

    with pytest.raises(RuntimeError, match="clone failed"):
        store.install_with_npx("ljagiello/ctf-skills")
    assert store.packages() == []


def test_default_store_has_an_empty_catalog_and_rejects_reads(tmp_path):
    store = SkillStore(tmp_path / "skills")
    assert store.bundled is None

    # A store without a bundled source must not install or copy anything.
    store.bootstrap()
    assert not (tmp_path / "skills" / "state.json").exists()
    assert store.packages() == []
    assert store.snapshot() == []
    assert store.tree() == {folder: [] for folder in FOLDERS}
    for category in ("web", "pwn", "web+pwn", "misc"):
        assert store.catalog(category) == []
    with pytest.raises((KeyError, ValueError)):
        store.read_skill("ctf-web")


def test_web_pwn_assignments_see_both_skill_families(tmp_path):
    """The union category must receive Web and Pwn skills, not just Misc."""
    store = SkillStore(tmp_path / "skills")
    assert store._folders_for("web+pwn") == ["Web", "Pwn", "Misc", "Custom"]
    assert store._folders_for("web") == ["Web", "Misc", "Custom"]
    assert store._folders_for("pwn") == ["Pwn", "Misc", "Custom"]


def _write_package(root, repository, revision, files, *, uploaded=False):
    directory = hashlib.sha256(f"{repository}@{revision}".encode()).hexdigest()
    package = root / directory
    for relative, body in files.items():
        target = package / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8")
    manifest = {
        "repository": repository,
        "revision": revision,
        "skills": sorted(path for path in files if path.endswith("SKILL.md")),
        "archive_sha256": "0" * 64,
    }
    (package / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return {
        "revision": revision,
        "enabled": True,
        "directory": directory,
        **({"uploaded": True} if uploaded else {}),
    }


def _store(tmp_path):
    root = tmp_path / "skills"
    root.mkdir()
    packages = {
        "acme/skills": _write_package(
            root,
            "acme/skills",
            "a" * 40,
            {
                "ctf-web/SKILL.md": (
                    "---\n"
                    "name: web-expert\n"
                    "description: Web exploitation playbook for CTF tasks\n"
                    "---\n"
                    "# Web\n\nStart with source review.\n"
                ),
                "ctf-web/notes.txt": "payload notes\n",
                "ctf-web/scripts/async_fuzz.py": "print('fuzz')\n",
                "ctf-pwn/SKILL.md": "# Pwn\n\nCheck the binary mitigations first.\n",
            },
        ),
        "local/house": _write_package(
            root,
            "local/house",
            "b" * 40,
            {
                "house/SKILL.md": (
                    "---\n"
                    "name: house-style\n"
                    "description: Always verify the flag before submitting.\n"
                    "---\n"
                    "# House style\n"
                ),
            },
            uploaded=True,
        ),
    }
    (root / "state.json").write_text(
        json.dumps({"packages": packages}), encoding="utf-8"
    )
    return SkillStore(root)


def test_catalog_selects_by_category_and_always_carries_custom(tmp_path):
    store = _store(tmp_path)

    web = store.catalog("web")
    names = {entry["name"] for entry in web}
    assert "web-expert" in names
    assert "house-style" in names
    assert "ctf-pwn" not in names
    assert next(item for item in web if item["name"] == "web-expert")["description"] == (
        "Web exploitation playbook for CTF tasks"
    )

    pwn = store.catalog("pwn")
    pwn_names = {entry["name"] for entry in pwn}
    assert "ctf-pwn" in pwn_names
    assert "web-expert" not in pwn_names
    assert "house-style" in pwn_names


def test_catalog_falls_back_to_directory_and_first_body_line(tmp_path):
    store = _store(tmp_path)

    entry = next(item for item in store.catalog("pwn") if item["name"] == "ctf-pwn")

    assert entry["path"] == "ctf-pwn/SKILL.md"
    assert entry["description"] == "Check the binary mitigations first."


def test_read_skill_returns_body_and_confined_resource(tmp_path):
    store = _store(tmp_path)

    body = store.read_skill("web-expert")
    assert body["path"] == "ctf-web/SKILL.md"
    assert "Start with source review." in body["content"]

    notes = store.read_skill("ctf-web", "notes.txt")
    assert notes["content"].strip() == "payload notes"

    script = store.read_skill("ctf-web", "scripts/async_fuzz.py")
    assert script["content"].strip() == "print('fuzz')"

    with pytest.raises(ValueError, match="invalid skill resource path"):
        store.read_skill("web-expert", "../ctf-pwn/SKILL.md")
    with pytest.raises(KeyError, match="unknown skill"):
        store.read_skill("does-not-exist")


def test_native_prompt_injects_catalog_and_usage_hint(tmp_path):
    store = _store(tmp_path)
    entries = store.catalog("web")

    block = render_skills_block(entries, "web")
    assert "Skills assigned to this web task:" in block
    assert "web-expert" in block
    assert "目录式SKILLS可以根据需要查看具体内容" in block
    assert "skill_read" in block

    prompt = build_native_system_prompt("jade", "web solver", entries, "web")
    assert "You are Member jade" in prompt
    assert "web-expert" in prompt
    assert "目录式SKILLS可以根据需要查看具体内容" in prompt

    assert render_skills_block([], "web") == ""