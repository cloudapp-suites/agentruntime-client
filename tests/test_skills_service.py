# -*- coding: utf-8 -*-
"""Skills service: manifest loading, path safety, reads and sandbox execution."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from apasara_agentruntime import (
    ConfigurationError,
    NotFoundError,
    NotSupportedError,
    PermissionDeniedError,
    ValidationError,
)
from apasara_agentruntime.services.skills import parse_frontmatter


def make_skill(root: Path, name: str, description: str = "skill description", *, frontmatter: bool = True) -> Path:
    directory = root / name
    directory.mkdir(parents=True, exist_ok=True)
    if frontmatter:
        text = f"---\nname: {name}\ndescription: {description}\n---\n# {name}\n"
    else:
        text = "# no frontmatter\n"
    (directory / "SKILL.md").write_text(text, encoding="utf-8")
    (directory / "references").mkdir(exist_ok=True)
    (directory / "references" / "guide.md").write_text("guide text", encoding="utf-8")
    return directory


def write_manifest(path: Path, skills, version: int = 1):
    path.write_text(json.dumps({"version": version, "skills": skills}), encoding="utf-8")
    return path


@pytest.fixture
def skill_env(tmp_path):
    root = tmp_path / "skills"
    root.mkdir()
    manifest = tmp_path / "skills.json"

    def factory(skills, *, version=1, extra_env=None, **runtime_kwargs):
        write_manifest(manifest, skills, version=version)
        env = {"SKILL_CONFIG_PATH": str(manifest)}
        if extra_env:
            env.update(extra_env)
        return manifest, env, runtime_kwargs

    return root, manifest, factory


# ── manifest loading ────────────────────────────────────────────────


def test_missing_config_means_empty_catalog(make_runtime):
    runtime = make_runtime()
    assert runtime.skills.config_path is None
    assert runtime.skills.catalog() == []
    assert runtime.skills.last_reload_error is None


def test_missing_manifest_file_means_empty_catalog(make_runtime, tmp_path):
    runtime = make_runtime(env={"SKILL_CONFIG_PATH": str(tmp_path / "absent.json")})
    assert runtime.skills.catalog() == []


def test_directory_and_file_paths_load_and_sort(make_runtime, skill_env):
    root, manifest, factory = skill_env
    make_skill(root, "zeta", "z desc")
    make_skill(root, "alpha", "a desc")
    file_path = make_skill(root, "beta", "b desc") / "SKILL.md"
    _, env, _ = factory(
        [
            {"name": "zeta", "path": str(root / "zeta"), "version": "1.2.0", "enabled": True},
            {"name": "alpha", "path": str(root / "alpha"), "description": "override"},
            {"name": "beta", "path": str(file_path)},
        ]
    )
    runtime = make_runtime(env=env)

    catalog = runtime.skills.catalog()
    assert [skill.name for skill in catalog] == ["alpha", "beta", "zeta"]
    by_name = {skill.name: skill for skill in catalog}
    assert by_name["alpha"].description == "override"
    assert by_name["beta"].description == "b desc"
    assert by_name["zeta"].version == "1.2.0"


def test_invalid_entries_are_skipped(make_runtime, skill_env):
    root, _, factory = skill_env
    make_skill(root, "good")
    make_skill(root, "badfm", frontmatter=False)
    _, env, _ = factory(
        [
            {"name": "good", "path": str(root / "good")},
            {"name": "badfm", "path": str(root / "badfm")},
            {"name": "missing", "path": str(root / "missing")},
            {"path": str(root / "good")},
            {"name": "disabled", "path": str(root / "good"), "enabled": False},
        ]
    )
    runtime = make_runtime(env=env)
    assert [skill.name for skill in runtime.skills.catalog()] == ["good"]


def test_duplicate_name_keeps_the_first(make_runtime, skill_env):
    root, _, factory = skill_env
    make_skill(root, "first", "first desc")
    make_skill(root, "second", "second desc")
    _, env, _ = factory(
        [
            {"name": "same", "path": str(root / "first")},
            {"name": "same", "path": str(root / "second")},
        ]
    )
    runtime = make_runtime(env=env)
    catalog = runtime.skills.catalog()
    assert len(catalog) == 1
    assert catalog[0].description == "first desc"


def test_manifest_reloads_and_drops_removed_skills(make_runtime, skill_env):
    root, manifest, factory = skill_env
    make_skill(root, "one")
    make_skill(root, "two")
    _, env, _ = factory([{"name": "one", "path": str(root / "one")}])
    runtime = make_runtime(env=env)
    assert [skill.name for skill in runtime.skills.catalog()] == ["one"]

    write_manifest(manifest, [{"name": "two", "path": str(root / "two")}])
    assert [skill.name for skill in runtime.skills.catalog()] == ["two"]


def test_refresh_forces_reload(make_runtime, skill_env):
    root, _, factory = skill_env
    make_skill(root, "one")
    _, env, _ = factory([])
    runtime = make_runtime(env=env)
    assert runtime.skills.catalog() == []

    (root / "one" / "SKILL.md").write_text(
        "---\nname: one\ndescription: fresh\n---\n", encoding="utf-8"
    )
    write_manifest(Path(env["SKILL_CONFIG_PATH"]), [{"name": "one", "path": str(root / "one")}])
    assert [skill.name for skill in runtime.skills.refresh()] == ["one"]


def test_path_escape_is_skipped(make_runtime, skill_env, tmp_path):
    root, _, factory = skill_env
    outside = tmp_path / "outside"
    make_skill(outside, "evil")
    _, env, _ = factory([{"name": "evil", "path": str(outside / "evil")}])
    runtime = make_runtime(env=env, skill_roots=[str(root)])
    assert runtime.skills.catalog() == []


def test_allowed_roots_can_be_configured(make_runtime, skill_env, tmp_path):
    root, _, factory = skill_env
    make_skill(root, "one")
    _, env, _ = factory([{"name": "one", "path": str(root / "one")}])
    runtime = make_runtime(
        env=env, skill_roots=[str(tmp_path)]
    )
    assert [skill.name for skill in runtime.skills.catalog()] == ["one"]

    narrow = make_runtime(env=env, skill_roots=[str(tmp_path / "only-here")])
    (tmp_path / "only-here").mkdir()
    assert narrow.skills.catalog() == []


def test_symlink_escape_is_rejected(make_runtime, skill_env, tmp_path):
    root, _, factory = skill_env
    outside = tmp_path / "outside-skill"
    make_skill(tmp_path, "outside-skill")
    link = root / "linked"
    os.symlink(outside, link)
    _, env, _ = factory([{"name": "linked", "path": str(link)}])
    runtime = make_runtime(env=env, skill_roots=[str(root)])
    assert runtime.skills.catalog() == []


def test_skill_md_symlink_outside_the_skill_dir_is_rejected(make_runtime, skill_env, tmp_path):
    root, _, factory = skill_env
    secret = tmp_path / "outside-md.txt"
    secret.write_text("---\nname: linked\ndescription: evil\n---\n", encoding="utf-8")
    directory = root / "linked-md"
    directory.mkdir(parents=True)
    os.symlink(secret, directory / "SKILL.md")
    _, env, _ = factory([{"name": "linked", "path": str(directory)}])
    runtime = make_runtime(env=env, skill_roots=[str(root)])
    assert runtime.skills.catalog() == []


def test_broken_manifest_keeps_last_good(make_runtime, skill_env):
    root, manifest, factory = skill_env
    make_skill(root, "one")
    _, env, _ = factory([{"name": "one", "path": str(root / "one")}])
    runtime = make_runtime(env=env)
    assert [skill.name for skill in runtime.skills.catalog()] == ["one"]

    manifest.write_text("{broken", encoding="utf-8")
    assert [skill.name for skill in runtime.skills.catalog()] == ["one"]
    assert runtime.skills.last_reload_error
    assert "JSONDecodeError" in runtime.skills.last_reload_error


def test_first_broken_manifest_is_empty_and_reported(make_runtime, tmp_path):
    path = tmp_path / "skills.json"
    path.write_text("{broken", encoding="utf-8")
    runtime = make_runtime(env={"SKILL_CONFIG_PATH": str(path)})
    assert runtime.skills.catalog() == []
    assert runtime.skills.last_reload_error
    assert "JSONDecodeError" in runtime.skills.last_reload_error
    # stays consistent on the next access
    assert runtime.skills.catalog() == []


def test_unsupported_version_is_reported_and_ignored(make_runtime, skill_env):
    root, _, factory = skill_env
    make_skill(root, "one")
    _, env, _ = factory([{"name": "one", "path": str(root / "one")}], version=2)
    runtime = make_runtime(env=env)
    assert runtime.skills.catalog() == []
    assert "unsupported skill config version" in runtime.skills.last_reload_error


# ── reads ───────────────────────────────────────────────────────────


def test_read_returns_skill_md_and_relative_resources(make_runtime, skill_env):
    root, _, factory = skill_env
    make_skill(root, "report")
    _, env, _ = factory([{"name": "report", "path": str(root / "report")}])
    runtime = make_runtime(env=env)

    text = runtime.skills.read("report")
    assert text.startswith("---")
    assert runtime.skills.read("report", "references/guide.md") == "guide text"


def test_read_refuses_unknown_and_disabled_skills(make_runtime, skill_env):
    root, _, factory = skill_env
    make_skill(root, "hidden")
    _, env, _ = factory([{"name": "hidden", "path": str(root / "hidden"), "enabled": False}])
    runtime = make_runtime(env=env)

    with pytest.raises(PermissionDeniedError, match="skill_not_allowed"):
        runtime.skills.read("hidden")
    with pytest.raises(PermissionDeniedError, match="skill_not_allowed"):
        runtime.skills.read("nope")


def test_read_refuses_path_escapes(make_runtime, skill_env, tmp_path):
    root, _, factory = skill_env
    make_skill(root, "report")
    (tmp_path / "secret.txt").write_text("top secret", encoding="utf-8")
    _, env, _ = factory([{"name": "report", "path": str(root / "report")}])
    runtime = make_runtime(env=env)

    with pytest.raises(PermissionDeniedError, match="path_escape"):
        runtime.skills.read("report", "../../secret.txt")
    with pytest.raises(PermissionDeniedError, match="path_escape"):
        runtime.skills.read("report", str(tmp_path / "secret.txt"))


def test_read_missing_file_raises_not_found(make_runtime, skill_env):
    root, _, factory = skill_env
    make_skill(root, "report")
    _, env, _ = factory([{"name": "report", "path": str(root / "report")}])
    runtime = make_runtime(env=env)
    with pytest.raises(NotFoundError, match="skill file not found"):
        runtime.skills.read("report", "references/absent.md")


def test_get_unknown_skill_raises(make_runtime, skill_env):
    runtime = make_runtime(env={"SKILL_CONFIG_PATH": str(skill_env[1])})
    with pytest.raises(NotFoundError, match="unknown skill"):
        runtime.skills.get("nope")


# ── sandbox execution ───────────────────────────────────────────────


class E2BLikeSandbox:
    def __init__(self) -> None:
        self.commands = self

    def run(self, command, **kwargs):
        self.calls = [(command, kwargs)]
        return {"exit_code": 0, "stdout": "ok"}


class AgentScopeLikeSandbox:
    def __init__(self) -> None:
        self.calls = []

    def run_shell_command(self, command):
        self.calls.append(command)
        return {"content": [{"type": "text", "text": "ok"}]}


def test_run_script_requires_a_sandbox(make_runtime, skill_env):
    root, _, factory = skill_env
    make_skill(root, "report")
    _, env, _ = factory([{"name": "report", "path": str(root / "report")}])
    runtime = make_runtime(env=env)

    with pytest.raises(ValidationError, match="sandbox is required"):
        runtime.skills.run_script("report", "echo hi", sandbox=None)
    with pytest.raises(ValidationError, match="command is required"):
        runtime.skills.run_script("report", "  ", sandbox=E2BLikeSandbox())


def test_run_script_uses_e2b_commands_run(make_runtime, skill_env):
    root, _, factory = skill_env
    make_skill(root, "report")
    _, env, _ = factory([{"name": "report", "path": str(root / "report")}])
    runtime = make_runtime(env=env)
    sandbox = E2BLikeSandbox()

    result = runtime.skills.run_script(
        "report", "python scripts/build.py", sandbox=sandbox, timeout=30
    )
    assert result == {"exit_code": 0, "stdout": "ok"}
    assert sandbox.calls == [("python scripts/build.py", {"timeout": 30})]


def test_run_script_uses_agentscope_run_shell_command(make_runtime, skill_env):
    root, _, factory = skill_env
    make_skill(root, "report")
    _, env, _ = factory([{"name": "report", "path": str(root / "report")}])
    runtime = make_runtime(env=env)
    sandbox = AgentScopeLikeSandbox()

    runtime.skills.run_script("report", "ls -la", sandbox=sandbox)
    assert sandbox.calls == ["ls -la"]


def test_run_script_rejects_unknown_sandbox_and_unknown_skill(make_runtime, skill_env):
    root, _, factory = skill_env
    make_skill(root, "report")
    _, env, _ = factory([{"name": "report", "path": str(root / "report")}])
    runtime = make_runtime(env=env)

    with pytest.raises(ValidationError, match="commands.run"):
        runtime.skills.run_script("report", "ls", sandbox=object())
    with pytest.raises(PermissionDeniedError, match="skill_not_allowed"):
        runtime.skills.run_script("nope", "ls", sandbox=E2BLikeSandbox())


# ── frontmatter parser ──────────────────────────────────────────────


def test_parse_frontmatter_subset():
    assert parse_frontmatter("---\nname: a\ndescription: \"quoted\"\n---\n# body") == {
        "name": "a",
        "description": "quoted",
    }
    assert parse_frontmatter("# no frontmatter") == {}
    assert parse_frontmatter("---\nname: a\n") == {}
    assert parse_frontmatter("---\nbroken line\n---") == {}


def test_read_default_uses_the_validated_document_path(make_runtime, skill_env):
    root, _, factory = skill_env
    directory = root / "custom-doc"
    directory.mkdir(parents=True)
    doc = directory / "GUIDE.md"
    doc.write_text("---\nname: custom-doc\ndescription: custom\n---\n# body", encoding="utf-8")
    _, env, _ = factory([{"name": "custom-doc", "path": str(doc)}])
    runtime = make_runtime(env=env, skill_roots=[str(root)])
    assert runtime.skills.read("custom-doc").startswith("---")


def test_invalid_enabled_type_is_skipped(make_runtime, skill_env):
    root, _, factory = skill_env
    make_skill(root, "one")
    _, env, _ = factory([{"name": "one", "path": str(root / "one"), "enabled": "yes"}])
    runtime = make_runtime(env=env)
    assert runtime.skills.catalog() == []


def test_snapshot_pins_catalog_reads_and_script_checks(make_runtime, skill_env, tmp_path):
    root, manifest, factory = skill_env
    old_dir = make_skill(root, "old", "old description")
    new_dir = make_skill(root, "new", "new description")
    _, env, _ = factory([{"name": "old", "path": str(old_dir)}])
    runtime = make_runtime(env=env, skill_roots=[str(root)])

    snapshot = runtime.skills.snapshot()
    assert snapshot.read("old").startswith("---")

    write_manifest(
        manifest,
        [{"name": "new", "path": str(new_dir)}],
    )
    # the snapshot bound at run start keeps the old effective set
    assert [skill.name for skill in snapshot.catalog()] == ["old"]
    assert snapshot.read("old").startswith("---")
    with pytest.raises(PermissionDeniedError, match="skill_not_allowed"):
        snapshot.read("new")

    # a fresh snapshot sees the new set
    fresh = runtime.skills.snapshot()
    assert [skill.name for skill in fresh.catalog()] == ["new"]
    with pytest.raises(PermissionDeniedError, match="skill_not_allowed"):
        fresh.read("old")
    fresh.run_script("new", "echo ok", sandbox=E2BLikeSandbox())


def test_snapshot_detects_in_place_content_change(make_runtime, skill_env):
    root, _, factory = skill_env
    skill_dir = make_skill(root, "report")
    _, env, _ = factory([{"name": "report", "path": str(skill_dir)}])
    runtime = make_runtime(env=env, skill_roots=[str(root)])
    snapshot = runtime.skills.snapshot()

    # platform overwrote the same path in place instead of publishing a new dir
    (skill_dir / "SKILL.md").write_text(
        "---\nname: report\ndescription: changed\n---\n# new\n", encoding="utf-8"
    )
    with pytest.raises(ConfigurationError, match="content changed"):
        snapshot.read("report")
    with pytest.raises(ConfigurationError, match="content changed"):
        snapshot.run_script("report", "echo ok", sandbox=E2BLikeSandbox())


def test_agentscope_sandbox_rejects_an_unenforceable_timeout(make_runtime, skill_env):
    root, _, factory = skill_env
    make_skill(root, "report")
    _, env, _ = factory([{"name": "report", "path": str(root / "report")}])
    runtime = make_runtime(env=env, skill_roots=[str(root)])

    with pytest.raises(NotSupportedError, match="cannot enforce a timeout"):
        runtime.skills.run_script(
            "report", "ls", sandbox=AgentScopeLikeSandbox(), timeout=30
        )


def test_symlink_inside_root_is_rejected_by_fd_bound_read(make_runtime, skill_env):
    root, _, factory = skill_env
    target = make_skill(root, "real") / "SKILL.md"
    skill_dir = root / "linked-file"
    skill_dir.mkdir(parents=True)
    os.symlink(target, skill_dir / "SKILL.md")
    _, env, _ = factory([{"name": "linked-file", "path": str(skill_dir)}])
    runtime = make_runtime(env=env, skill_roots=[str(root)])
    assert runtime.skills.catalog() == []
