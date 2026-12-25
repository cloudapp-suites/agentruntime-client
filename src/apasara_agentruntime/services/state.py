# -*- coding: utf-8 -*-
"""State service: checkpoints on the mounted session disk and scale-in readiness.

Long-running harnesses keep per-session state on the platform mount and answer
the platform's ``GET /scale-in-ready`` probe. The SDK owns the durable, atomic
pieces:

* :class:`Checkpoint` writes ``<mount>/sessions/<user_id>/<session_id>/checkpoint.json``
  with temp-file + fsync + replace semantics; shared-disk paths are checked so
  symlinks cannot redirect reads or writes outside the session directory.
* :class:`ScaleInReady` maps ``initializing`` / ``active_runs`` to the
  200/409/503 responses the platform accepts; the harness mounts
  :meth:`ScaleInReady.handle` on the route itself. The probe is read-only and
  never flips draining state; invalid readings fail closed with 503.
"""
from __future__ import annotations

import errno
import json
import logging
import os
import stat as stat_module
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Tuple

from ..bootstrap import BootstrapLoader
from ..config import RuntimeConfig
from ..errors import ConfigurationError, ValidationError
from ..transport import Transport

logger = logging.getLogger("apasara_agentruntime.state")

SESSION_MOUNT_ENV = "AGENTRUNTIME_SESSION_MOUNT"
SESSIONS_DIRNAME = "sessions"
CHECKPOINT_FILENAME = "checkpoint.json"

SCALE_IN_STATUS_IDLE = 200
SCALE_IN_STATUS_BUSY = 409
SCALE_IN_STATUS_INITIALIZING = 503

_path_locks: Dict[str, threading.Lock] = {}
_path_locks_guard = threading.Lock()


def _lock_for(path: Path) -> threading.Lock:
    key = str(path)
    with _path_locks_guard:
        lock = _path_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _path_locks[key] = lock
        return lock


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _safe_segment(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{field} is required")
    value = value.strip()
    if (
        value in (".", "..")
        or "/" in value
        or "\\" in value
        or "\x00" in value
    ):
        raise ValidationError(f"{field} must not contain path separators")
    return value


@dataclass(frozen=True)
class CheckpointRecord:
    """One committed checkpoint."""

    run_id: str
    checkpoint_seq: int
    checkpoint: Dict[str, Any]
    updated_at: str


_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_O_BINARY = getattr(os, "O_BINARY", 0)


def _open_dir_chain(root: Path, parts: Tuple[str, ...], *, create: bool) -> int:
    """Open ``root/a/b/...`` with O_NOFOLLOW at every step; optionally create."""
    fd = os.open(str(root), os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW)
    try:
        for part in parts:
            if create:
                try:
                    os.mkdir(part, dir_fd=fd)
                except FileExistsError:
                    pass
            try:
                next_fd = os.open(
                    part,
                    os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW,
                    dir_fd=fd,
                )
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise ConfigurationError(
                        f"checkpoint path must not traverse symlinks: {part}"
                    ) from exc
                raise
            os.close(fd)
            fd = next_fd
        return fd
    except BaseException:
        os.close(fd)
        raise


class Checkpoint:
    """Checkpoint handle for one run inside one session directory.

    File operations walk from the mount through directory fds with
    ``O_NOFOLLOW`` so a symlink cannot redirect reads or writes. The file
    backend assumes a single writer per session: cross-process ordering and
    lease handover are enforced by the platform / harness (see
    harness-integration-spec §3).
    """

    def __init__(
        self,
        mount: Path,
        *,
        user_id: str,
        session_id: str,
        run_id: str,
    ) -> None:
        self._user_id = _safe_segment(user_id, "user_id")
        self._session_id = _safe_segment(session_id, "session_id")
        self._run_id = _safe_segment(run_id, "run_id")
        self._mount = Path(mount).resolve()
        self.directory = self._mount / SESSIONS_DIRNAME / self._user_id / self._session_id
        self.path = self.directory / CHECKPOINT_FILENAME

    @property
    def run_id(self) -> str:
        return self._run_id

    def _open_session_dir(self, *, create: bool) -> int:
        return _open_dir_chain(
            self._mount,
            (SESSIONS_DIRNAME, self._user_id, self._session_id),
            create=create,
        )

    def _open_checkpoint(self, dir_fd: int) -> Optional[int]:
        try:
            file_fd = os.open(
                CHECKPOINT_FILENAME,
                os.O_RDONLY | _O_NOFOLLOW | _O_BINARY,
                dir_fd=dir_fd,
            )
        except FileNotFoundError:
            return None
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                raise ConfigurationError(
                    f"checkpoint file must not be a symlink: {self.path}"
                ) from exc
            raise ConfigurationError(
                f"checkpoint is unreadable: {self.path}"
            ) from exc
        try:
            if not stat_module.S_ISREG(os.fstat(file_fd).st_mode):
                raise ConfigurationError(
                    f"checkpoint is not a regular file: {self.path}"
                )
        except BaseException:
            os.close(file_fd)
            raise
        return file_fd

    def exists(self) -> bool:
        try:
            dir_fd = self._open_session_dir(create=False)
        except FileNotFoundError:
            return False
        try:
            file_fd = self._open_checkpoint(dir_fd)
            if file_fd is None:
                return False
            os.close(file_fd)
            return True
        finally:
            os.close(dir_fd)

    def _load_from_dir(self, dir_fd: int) -> Optional[CheckpointRecord]:
        file_fd = self._open_checkpoint(dir_fd)
        if file_fd is None:
            return None
        try:
            with os.fdopen(file_fd, "rb") as handle:
                data = handle.read()
        except OSError as exc:
            raise ConfigurationError(
                f"checkpoint is unreadable: {self.path}"
            ) from exc
        try:
            raw = json.loads(data.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise ConfigurationError(
                f"checkpoint is unreadable: {self.path}"
            ) from exc
        if not isinstance(raw, Mapping):
            raise ConfigurationError(f"checkpoint is malformed: {self.path}")
        stored_run = raw.get("run_id")
        if not isinstance(stored_run, str) or not stored_run:
            raise ConfigurationError(
                f"checkpoint is missing run_id: {self.path}"
            )
        if stored_run != self._run_id:
            raise ConfigurationError(
                f"checkpoint belongs to another run: {stored_run!r}; "
                "archive or clear it before starting a new run"
            )
        seq = raw.get("checkpoint_seq")
        state = raw.get("checkpoint")
        if (
            isinstance(seq, bool)
            or not isinstance(seq, int)
            or seq < 0
            or not isinstance(state, dict)
        ):
            raise ConfigurationError(f"checkpoint is malformed: {self.path}")
        return CheckpointRecord(
            run_id=self._run_id,
            checkpoint_seq=seq,
            checkpoint=dict(state),
            updated_at=str(raw.get("updated_at") or ""),
        )

    def load(self) -> Optional[CheckpointRecord]:
        """Return the committed checkpoint, or ``None`` when none exists."""
        with _lock_for(self.path):
            try:
                dir_fd = self._open_session_dir(create=False)
            except FileNotFoundError:
                return None
            try:
                return self._load_from_dir(dir_fd)
            finally:
                os.close(dir_fd)

    def commit(self, seq: int, state: Dict[str, Any]) -> CheckpointRecord:
        """Atomically commit ``state`` at ``seq``; ``seq`` must increase."""
        if isinstance(seq, bool) or not isinstance(seq, int) or seq < 0:
            raise ValidationError("seq must be a non-negative integer")
        if not isinstance(state, dict):
            raise ValidationError("state must be a dict")
        with _lock_for(self.path):
            try:
                dir_fd = self._open_session_dir(create=True)
            except OSError as exc:
                raise ConfigurationError(
                    f"checkpoint directory is unavailable: {self.directory}"
                ) from exc
            try:
                current = self._load_from_dir(dir_fd)
                if current is not None and seq <= current.checkpoint_seq:
                    raise ValidationError(
                        "seq must be greater than the committed checkpoint_seq "
                        f"({seq} <= {current.checkpoint_seq})"
                    )
                record = CheckpointRecord(
                    run_id=self._run_id,
                    checkpoint_seq=seq,
                    checkpoint=dict(state),
                    updated_at=_utc_now(),
                )
                payload = {
                    "run_id": record.run_id,
                    "checkpoint_seq": record.checkpoint_seq,
                    "checkpoint": record.checkpoint,
                    "updated_at": record.updated_at,
                }
                tmp_name = f".checkpoint-{uuid.uuid4().hex}.tmp"
                tmp_fd = -1
                try:
                    tmp_fd = os.open(
                        tmp_name,
                        os.O_WRONLY
                        | os.O_CREAT
                        | os.O_EXCL
                        | _O_NOFOLLOW
                        | _O_BINARY,
                        0o600,
                        dir_fd=dir_fd,
                    )
                    with os.fdopen(tmp_fd, "wb") as handle:
                        tmp_fd = -1
                        handle.write(
                            json.dumps(payload, ensure_ascii=False).encode("utf-8")
                        )
                        handle.flush()
                        os.fsync(handle.fileno())
                    os.replace(
                        tmp_name,
                        CHECKPOINT_FILENAME,
                        src_dir_fd=dir_fd,
                        dst_dir_fd=dir_fd,
                    )
                except OSError as exc:
                    try:
                        os.unlink(tmp_name, dir_fd=dir_fd)
                    except OSError:
                        pass
                    raise ConfigurationError(
                        f"checkpoint write failed: {self.path}"
                    ) from exc
                finally:
                    if tmp_fd != -1:
                        os.close(tmp_fd)
                try:
                    os.fsync(dir_fd)
                except OSError as exc:
                    raise ConfigurationError(
                        f"checkpoint directory fsync failed; commit durability is "
                        f"unknown: {self.directory}"
                    ) from exc
                return record
            finally:
                os.close(dir_fd)

    def __repr__(self) -> str:
        return f"Checkpoint(path={str(self.path)!r}, run_id={self._run_id!r})"


class ScaleInReady:
    """Answers ``GET /scale-in-ready`` with the 200/409/503 contract.

    The probe is read-only and repeatable: it never flips a draining flag.
    Readings must be strictly typed (``bool`` for ``initializing``,
    non-negative ``int`` for ``active_runs``); anything else, including an
    exception, fails closed with 503. If the harness wants draining semantics
    it must share one lock between its accept path, active-run accounting and
    this probe; until then it relies on the platform stopping new work after
    a 200.
    """

    def __init__(
        self,
        active_runs: Callable[[], int],
        *,
        initializing: Optional[Callable[[], bool]] = None,
    ) -> None:
        if not callable(active_runs):
            raise ValidationError("active_runs must be callable")
        if initializing is not None and not callable(initializing):
            raise ValidationError("initializing must be callable")
        self._active_runs = active_runs
        self._initializing = initializing
        self._lock = threading.Lock()

    def handle(self) -> Tuple[int, Dict[str, Any]]:
        """Return ``(status_code, payload)`` for ``GET /scale-in-ready``."""
        with self._lock:
            try:
                if self._initializing is not None:
                    initializing = self._initializing()
                    if not isinstance(initializing, bool):
                        raise ValueError("initializing() must return a bool")
                    if initializing:
                        return (
                            SCALE_IN_STATUS_INITIALIZING,
                            {"status": "initializing", "active_runs": 0},
                        )
                active = self._active_runs()
                if (
                    isinstance(active, bool)
                    or not isinstance(active, int)
                    or active < 0
                ):
                    raise ValueError(
                        "active_runs() must return a non-negative int"
                    )
            except Exception as exc:
                logger.warning(
                    "scale-in-ready read failed; failing closed: %s",
                    type(exc).__name__,
                )
                return (
                    SCALE_IN_STATUS_INITIALIZING,
                    {"status": "initializing", "active_runs": 0},
                )
            if active > 0:
                return (
                    SCALE_IN_STATUS_BUSY,
                    {"status": "busy", "active_runs": active},
                )
            return (
                SCALE_IN_STATUS_IDLE,
                {"status": "idle", "active_runs": 0},
            )

    def __repr__(self) -> str:
        return f"ScaleInReady(initializing={self._initializing is not None})"


class StateService:
    """Checkpoint storage and scale-in probe helpers for long-running work."""

    def __init__(
        self,
        config: RuntimeConfig,
        transport: Transport,
        bootstrap: BootstrapLoader,
        *,
        mount_dir: Optional[str] = None,
        environment: Optional[Mapping[str, str]] = None,
    ) -> None:
        self._config = config
        self._transport = transport
        self._bootstrap = bootstrap
        self._mount_dir = mount_dir
        self._environment: Mapping[str, str] = (
            os.environ if environment is None else environment
        )

    @property
    def mount(self) -> Path:
        """The session mount root, validated as a writable directory."""
        raw = self._mount_dir or self._environment.get(SESSION_MOUNT_ENV)
        if not raw or not str(raw).strip():
            raise ConfigurationError(
                "session mount is not configured; set mount_dir or "
                f"{SESSION_MOUNT_ENV}"
            )
        path = Path(str(raw)).expanduser().resolve()
        if not path.is_dir():
            raise ConfigurationError(f"session mount is unavailable: {path}")
        if not os.access(path, os.R_OK | os.W_OK | os.X_OK):
            raise ConfigurationError(f"session mount is not writable: {path}")
        return path

    def checkpoint(
        self, *, user_id: str, session_id: str, run_id: str
    ) -> Checkpoint:
        """Bind a checkpoint handle under the validated mount."""
        return Checkpoint(
            self.mount,
            user_id=user_id,
            session_id=session_id,
            run_id=run_id,
        )

    def scale_in_ready(
        self,
        active_runs: Callable[[], int],
        *,
        initializing: Optional[Callable[[], bool]] = None,
    ) -> ScaleInReady:
        """Build the probe helper; mount :meth:`ScaleInReady.handle` on ``GET /scale-in-ready``."""
        return ScaleInReady(active_runs, initializing=initializing)

    def __repr__(self) -> str:
        return f"StateService(mount={self._mount_dir!r})"


__all__ = [
    "CHECKPOINT_FILENAME",
    "SCALE_IN_STATUS_BUSY",
    "SCALE_IN_STATUS_IDLE",
    "SCALE_IN_STATUS_INITIALIZING",
    "SESSION_MOUNT_ENV",
    "SESSIONS_DIRNAME",
    "Checkpoint",
    "CheckpointRecord",
    "ScaleInReady",
    "StateService",
]
