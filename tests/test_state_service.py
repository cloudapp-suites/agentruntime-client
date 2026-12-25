# -*- coding: utf-8 -*-
"""State service: checkpoint store on the mount and the scale-in probe."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from apasara_agentruntime import ConfigurationError, ValidationError


def test_missing_mount_is_an_error(make_runtime):
    runtime = make_runtime()
    with pytest.raises(ConfigurationError, match="mount is not configured"):
        runtime.state.checkpoint(user_id="u_1", session_id="s_1", run_id="run-1")


def test_mount_must_be_an_existing_writable_directory(make_runtime, tmp_path):
    missing = tmp_path / "absent"
    runtime = make_runtime(mount_dir=str(missing))
    with pytest.raises(ConfigurationError, match="unavailable"):
        runtime.state.checkpoint(user_id="u_1", session_id="s_1", run_id="run-1")

    a_file = tmp_path / "file"
    a_file.write_text("x", encoding="utf-8")
    runtime = make_runtime(mount_dir=str(a_file))
    with pytest.raises(ConfigurationError, match="unavailable"):
        runtime.state.checkpoint(user_id="u_1", session_id="s_1", run_id="run-1")


def test_mount_can_come_from_the_environment(make_runtime, tmp_path):
    runtime = make_runtime(env={"AGENTRUNTIME_SESSION_MOUNT": str(tmp_path)})
    checkpoint = runtime.state.checkpoint(user_id="u_1", session_id="s_1", run_id="run-1")
    assert checkpoint.path == tmp_path / "sessions" / "u_1" / "s_1" / "checkpoint.json"


def test_constructor_mount_dir_wins_over_env(make_runtime, tmp_path):
    env_mount = tmp_path / "env"
    env_mount.mkdir()
    direct = tmp_path / "direct"
    direct.mkdir()
    runtime = make_runtime(
        mount_dir=str(direct), env={"AGENTRUNTIME_SESSION_MOUNT": str(env_mount)}
    )
    checkpoint = runtime.state.checkpoint(user_id="u_1", session_id="s_1", run_id="run-1")
    assert str(checkpoint.path).startswith(str(direct))


def test_commit_writes_an_atomic_checkpoint_and_load_reads_it(make_runtime, tmp_path):
    runtime = make_runtime(mount_dir=str(tmp_path))
    checkpoint = runtime.state.checkpoint(user_id="u_1", session_id="s_1", run_id="run-1")

    assert checkpoint.exists() is False
    assert checkpoint.load() is None

    record = checkpoint.commit(1, {"step": 1, "items": ["a"]})
    assert record.run_id == "run-1"
    assert record.checkpoint_seq == 1
    assert record.checkpoint == {"step": 1, "items": ["a"]}
    assert record.updated_at
    assert checkpoint.exists() is True

    raw = json.loads(checkpoint.path.read_text(encoding="utf-8"))
    assert raw["run_id"] == "run-1"
    assert raw["checkpoint_seq"] == 1
    assert raw["checkpoint"] == {"step": 1, "items": ["a"]}

    reloaded = runtime.state.checkpoint(
        user_id="u_1", session_id="s_1", run_id="run-1"
    ).load()
    assert reloaded == record
    # no temp files left behind
    assert [p.name for p in checkpoint.directory.iterdir()] == ["checkpoint.json"]


def test_commit_requires_a_strictly_increasing_seq(make_runtime, tmp_path):
    runtime = make_runtime(mount_dir=str(tmp_path))
    checkpoint = runtime.state.checkpoint(user_id="u_1", session_id="s_1", run_id="run-1")
    checkpoint.commit(1, {"step": 1})

    with pytest.raises(ValidationError, match="greater than"):
        checkpoint.commit(1, {"step": 1})
    with pytest.raises(ValidationError, match="greater than"):
        checkpoint.commit(0, {"step": 0})
    with pytest.raises(ValidationError, match="non-negative"):
        checkpoint.commit(-1, {"step": 0})
    with pytest.raises(ValidationError, match="dict"):
        checkpoint.commit(2, "not-a-dict")  # type: ignore[arg-type]

    checkpoint.commit(2, {"step": 2})
    assert checkpoint.load().checkpoint_seq == 2


def test_checkpoint_rejects_a_different_run_id(make_runtime, tmp_path):
    runtime = make_runtime(mount_dir=str(tmp_path))
    runtime.state.checkpoint(user_id="u_1", session_id="s_1", run_id="run-1").commit(
        1, {"step": 1}
    )
    other = runtime.state.checkpoint(user_id="u_1", session_id="s_1", run_id="run-2")
    with pytest.raises(ConfigurationError, match="another run"):
        other.load()


def test_checkpoint_rejects_path_segments(make_runtime, tmp_path):
    runtime = make_runtime(mount_dir=str(tmp_path))
    write = runtime.state.checkpoint
    for bad in ("..", "a/b", "a\\b", " "):
        with pytest.raises(ValidationError):
            write(user_id=bad, session_id="s_1", run_id="run-1")
        with pytest.raises(ValidationError):
            write(user_id="u_1", session_id=bad, run_id="run-1")
        with pytest.raises(ValidationError):
            write(user_id="u_1", session_id="s_1", run_id=bad)


def test_malformed_checkpoint_raises(make_runtime, tmp_path):
    runtime = make_runtime(mount_dir=str(tmp_path))
    checkpoint = runtime.state.checkpoint(user_id="u_1", session_id="s_1", run_id="run-1")
    checkpoint.directory.mkdir(parents=True)
    checkpoint.path.write_text("{broken", encoding="utf-8")
    with pytest.raises(ConfigurationError, match="unreadable"):
        checkpoint.load()


# ── scale-in ready ──────────────────────────────────────────────────


def test_scale_in_ready_returns_status_codes(make_runtime):
    runtime = make_runtime()
    active = {"count": 2}
    probe = runtime.state.scale_in_ready(active_runs=lambda: active["count"])

    assert probe.handle() == (409, {"status": "busy", "active_runs": 2})

    active["count"] = 0
    assert probe.handle() == (200, {"status": "idle", "active_runs": 0})
    # read-only and repeatable
    assert probe.handle() == (200, {"status": "idle", "active_runs": 0})


def test_scale_in_ready_reports_initializing_as_503(make_runtime):
    runtime = make_runtime()
    state = {"initializing": True, "active": 3}
    probe = runtime.state.scale_in_ready(
        active_runs=lambda: state["active"],
        initializing=lambda: state["initializing"],
    )

    assert probe.handle() == (503, {"status": "initializing", "active_runs": 0})
    state["initializing"] = False
    assert probe.handle() == (409, {"status": "busy", "active_runs": 3})
    state["active"] = 0
    assert probe.handle() == (200, {"status": "idle", "active_runs": 0})


def test_scale_in_ready_rejects_non_callables(make_runtime):
    runtime = make_runtime()
    with pytest.raises(ValidationError, match="callable"):
        runtime.state.scale_in_ready(active_runs=3)  # type: ignore[arg-type]
    with pytest.raises(ValidationError, match="callable"):
        runtime.state.scale_in_ready(active_runs=lambda: 0, initializing=True)  # type: ignore[arg-type]


def test_scale_in_ready_fails_closed_on_invalid_readings(make_runtime):
    runtime = make_runtime()

    for bad in (-1, True, "2", 1.5):
        probe = runtime.state.scale_in_ready(active_runs=lambda bad=bad: bad)
        assert probe.handle() == (503, {"status": "initializing", "active_runs": 0})

    def raises():
        raise RuntimeError("state lock broken")

    probe = runtime.state.scale_in_ready(active_runs=raises)
    assert probe.handle() == (503, {"status": "initializing", "active_runs": 0})

    probe = runtime.state.scale_in_ready(active_runs=lambda: 0, initializing=lambda: "yes")
    assert probe.handle() == (503, {"status": "initializing", "active_runs": 0})

    probe = runtime.state.scale_in_ready(active_runs=lambda: 0, initializing=raises)
    assert probe.handle() == (503, {"status": "initializing", "active_runs": 0})


def test_checkpoint_path_must_not_traverse_symlinks(make_runtime, tmp_path):
    runtime = make_runtime(mount_dir=str(tmp_path))
    checkpoint = runtime.state.checkpoint(user_id="u_1", session_id="s_1", run_id="run-1")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    checkpoint.directory.parent.mkdir(parents=True)
    os.symlink(elsewhere, checkpoint.directory)

    with pytest.raises(ConfigurationError, match="symlink"):
        checkpoint.load()
    with pytest.raises(ConfigurationError, match="symlink"):
        checkpoint.commit(1, {"step": 1})


def test_checkpoint_file_must_not_be_a_symlink(make_runtime, tmp_path):
    runtime = make_runtime(mount_dir=str(tmp_path))
    checkpoint = runtime.state.checkpoint(user_id="u_1", session_id="s_1", run_id="run-1")
    checkpoint.directory.mkdir(parents=True)
    target = tmp_path / "target.json"
    target.write_text('{"run_id": "run-1", "checkpoint_seq": 1, "checkpoint": {}}', encoding="utf-8")
    os.symlink(target, checkpoint.path)

    with pytest.raises(ConfigurationError, match="symlink"):
        checkpoint.load()


def test_checkpoint_requires_run_id_and_non_negative_seq(make_runtime, tmp_path):
    runtime = make_runtime(mount_dir=str(tmp_path))
    checkpoint = runtime.state.checkpoint(user_id="u_1", session_id="s_1", run_id="run-1")
    checkpoint.directory.mkdir(parents=True)
    checkpoint.path.write_text(
        json.dumps({"checkpoint_seq": 1, "checkpoint": {}}), encoding="utf-8"
    )
    with pytest.raises(ConfigurationError, match="missing run_id"):
        checkpoint.load()

    checkpoint.path.write_text(
        json.dumps({"run_id": "run-1", "checkpoint_seq": -1, "checkpoint": {}}),
        encoding="utf-8",
    )
    with pytest.raises(ConfigurationError, match="malformed"):
        checkpoint.load()


def test_another_run_cannot_overwrite_or_resume_the_session_file(make_runtime, tmp_path):
    runtime = make_runtime(mount_dir=str(tmp_path))
    runtime.state.checkpoint(user_id="u_1", session_id="s_1", run_id="run-1").commit(
        3, {"step": 3}
    )
    other = runtime.state.checkpoint(user_id="u_1", session_id="s_1", run_id="run-2")
    with pytest.raises(ConfigurationError, match="another run"):
        other.commit(1, {"step": 1})
