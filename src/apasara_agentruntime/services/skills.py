# -*- coding: utf-8 -*-
"""Skills service: consume the platform-injected skill manifest safely.

The platform writes ``SKILL_CONFIG_PATH`` (see harness-integration-spec §4) and
the SDK loads it, validates paths against the allowed roots and the owning
skill directory, exposes the catalog on demand and runs skill scripts only
inside a caller-provided sandbox. ``snapshot()`` binds one immutable effective
set for a run so catalog, reads and script checks stay on the same version.
"""
from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import stat as stat_module
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ..bootstrap import BootstrapLoader
from ..config import RuntimeConfig
from ..errors import (
    ConfigurationError,
    NotFoundError,
    NotSupportedError,
    PermissionDeniedError,
    ValidationError,
)
from ..transport import Transport

logger = logging.getLogger("apasara_agentruntime.skills")

SKILL_CONFIG_ENV = "SKILL_CONFIG_PATH"
SKILL_ROOTS_ENV = "AGENTRUNTIME_SKILL_ROOTS"
SKILL_CONFIG_VERSION = 1
SKILL_FILE = "SKILL.md"
REQUIRED_FRONTMATTER = ("name", "description")


@dataclass(frozen=True)
class Skill:
    """One effective skill entry."""

    name: str
    description: str
    path: Path
    version: Optional[str] = None
    enabled: bool = True
    directory: Optional[Path] = None
    roots: Tuple[Path, ...] = ()
    digest: Optional[str] = None


def parse_frontmatter(text: str) -> Dict[str, str]:
    """Parse the ``---`` frontmatter subset used by ``SKILL.md`` files.

    Only ``key: value`` lines are supported; malformed or unterminated blocks
    return an empty mapping so the caller can skip the skill.
    """
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    meta: Dict[str, str] = {}
    for line in lines[1:]:
        if line.strip() == "---":
            return meta
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if ":" not in line:
            return {}
        key, _, value = line.partition(":")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key:
            meta[key] = value
    return {}


def _within(path: Path, roots: Sequence[Path]) -> bool:
    for root in roots:
        try:
            path.relative_to(root)
            return True
        except ValueError:
            continue
    return False


_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_O_BINARY = getattr(os, "O_BINARY", 0)


def _open_beneath(root: Path, relative: Path) -> int:
    """Open ``root / relative`` component by component without following links."""
    parts = relative.parts
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise PermissionDeniedError("path_escape")
    dir_fd = os.open(str(root), os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            next_fd = os.open(
                part,
                os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW,
                dir_fd=dir_fd,
            )
            os.close(dir_fd)
            dir_fd = next_fd
        file_fd = os.open(
            parts[-1],
            os.O_RDONLY | _O_NOFOLLOW | _O_BINARY,
            dir_fd=dir_fd,
        )
        try:
            mode = os.fstat(file_fd).st_mode
            if not stat_module.S_ISREG(mode):
                raise PermissionDeniedError("path_escape")
        except BaseException:
            os.close(file_fd)
            raise
        return file_fd
    finally:
        os.close(dir_fd)


def _read_beneath(roots: Sequence[Path], target: Path) -> bytes:
    """Read ``target`` through the first matching root without symlink traversal."""
    for root in roots:
        try:
            relative = target.relative_to(root)
        except ValueError:
            continue
        try:
            fd = _open_beneath(root, relative)
        except PermissionDeniedError:
            raise
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                raise PermissionDeniedError("path_escape") from exc
            if exc.errno == errno.ENOENT:
                raise NotFoundError(f"skill file not found: {target.name}") from exc
            raise NotFoundError(f"skill file not found: {target.name}") from exc
        with os.fdopen(fd, "rb") as handle:
            return handle.read()
    raise PermissionDeniedError("path_escape")


def _skill_roots(skill: Skill) -> Tuple[Path, ...]:
    directory = (skill.directory or skill.path.parent).resolve()
    roots = tuple(root.resolve() for root in skill.roots) or (directory,)
    if not _within(directory, roots):
        raise PermissionDeniedError("path_escape")
    return roots


def _verify_skill_document(skill: Skill) -> None:
    """Ensure the loaded markdown is still the version bound to this skill."""
    if not skill.digest:
        return
    data = _read_beneath(_skill_roots(skill), skill.path.resolve())
    if hashlib.sha256(data).hexdigest() != skill.digest:
        raise ConfigurationError(
            f"skill {skill.name!r} content changed after it was loaded; "
            "reload the manifest or bind a fresh snapshot"
        )


def _read_skill_text(skill: Skill, rel_path: Optional[str] = None) -> str:
    directory = (skill.directory or skill.path.parent).resolve()
    roots = _skill_roots(skill)
    if rel_path is None:
        # Default read is bound to the validated markdown document.
        candidate = skill.path.resolve()
    else:
        rel = Path(rel_path)
        if rel.is_absolute() or any(part == ".." for part in rel.parts):
            raise PermissionDeniedError("path_escape")
        candidate = (directory / rel).resolve()
    if not _within(candidate, (directory,)) or not _within(candidate, roots):
        raise PermissionDeniedError("path_escape")
    data = _read_beneath(roots, candidate)
    if rel_path is None and skill.digest:
        if hashlib.sha256(data).hexdigest() != skill.digest:
            raise ConfigurationError(
                f"skill {skill.name!r} content changed after it was loaded; "
                "reload the manifest or bind a fresh snapshot"
            )
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise NotFoundError(
            f"skill file is not valid UTF-8: {rel_path or skill.path.name}"
        ) from exc


def _run_skill_command(
    skill: Skill,
    command: str,
    *,
    sandbox: Any,
    timeout: Optional[float] = None,
) -> Any:
    if sandbox is None:
        raise ValidationError("sandbox is required for run_script")
    if not isinstance(command, str) or not command.strip():
        raise ValidationError("command is required for run_script")
    _verify_skill_document(skill)
    commands = getattr(sandbox, "commands", None)
    runner = getattr(commands, "run", None)
    if callable(runner):
        if timeout is None:
            return runner(command)
        return runner(command, timeout=timeout)
    shell = getattr(sandbox, "run_shell_command", None)
    if callable(shell):
        if timeout is not None:
            raise NotSupportedError(
                "AgentScope run_shell_command cannot enforce a timeout; "
                "drop timeout= or use a sandbox backend that supports one"
            )
        return shell(command)
    raise ValidationError(
        "sandbox must expose commands.run (e2b) or run_shell_command (AgentScope)"
    )


class SkillSnapshot:
    """Immutable effective skill set bound to one run."""

    def __init__(self, skills: Mapping[str, Skill]) -> None:
        self._skills: Dict[str, Skill] = dict(skills)

    def catalog(self) -> List[Skill]:
        return [self._skills[name] for name in sorted(self._skills)]

    def get(self, name: str) -> Skill:
        skill = self._skills.get(name)
        if skill is None:
            raise NotFoundError(f"unknown skill {name!r}")
        return skill

    def _require(self, name: str) -> Skill:
        skill = self._skills.get(name)
        if skill is None:
            raise PermissionDeniedError(f"skill_not_allowed: {name}")
        return skill

    def read(self, name: str, rel_path: Optional[str] = None) -> str:
        return _read_skill_text(self._require(name), rel_path)

    def run_script(
        self,
        name: str,
        command: str,
        *,
        sandbox: Any,
        timeout: Optional[float] = None,
    ) -> Any:
        return _run_skill_command(
            self._require(name), command, sandbox=sandbox, timeout=timeout
        )


class SkillService:
    """Load ``SKILL_CONFIG_PATH`` and expose safe reads and sandbox execution."""

    def __init__(
        self,
        config: RuntimeConfig,
        transport: Transport,
        bootstrap: BootstrapLoader,
        *,
        environment: Optional[Mapping[str, str]] = None,
        skill_roots: Optional[Sequence[str]] = None,
    ) -> None:
        self._config = config
        self._transport = transport
        self._bootstrap = bootstrap
        self._environment: Mapping[str, str] = (
            os.environ if environment is None else environment
        )
        self._skill_roots: Tuple[Path, ...] = tuple(
            Path(item).expanduser() for item in (skill_roots or []) if str(item).strip()
        )

        self._lock = threading.RLock()
        self._skills: Dict[str, Skill] = {}
        self._loaded = False
        self._ever_loaded = False
        self._stamp: Optional[tuple] = None
        self._last_reload_error: Optional[str] = None

    # ── configuration ───────────────────────────────────────────────

    @property
    def config_path(self) -> Optional[str]:
        raw = self._environment.get(SKILL_CONFIG_ENV)
        return raw.strip() if isinstance(raw, str) and raw.strip() else None

    @property
    def last_reload_error(self) -> Optional[str]:
        with self._lock:
            return self._last_reload_error

    def _allowed_roots(self, manifest_path: Path) -> Tuple[Path, ...]:
        if self._skill_roots:
            return tuple(root.resolve() for root in self._skill_roots)
        env_roots = self._environment.get(SKILL_ROOTS_ENV)
        if isinstance(env_roots, str) and env_roots.strip():
            roots = tuple(
                Path(part.strip()).expanduser().resolve()
                for part in env_roots.split(os.pathsep)
                if part.strip()
            )
            if roots:
                return roots
        return (manifest_path.parent.resolve(),)

    def _ensure_loaded(self) -> None:
        path_raw = self.config_path
        if not path_raw:
            with self._lock:
                self._skills = {}
                self._loaded = True
                self._stamp = None
                self._last_reload_error = None
            return
        path = Path(path_raw)
        try:
            stat = path.stat()
        except FileNotFoundError:
            # Missing manifest means no platform skills, not an error.
            with self._lock:
                self._skills = {}
                self._loaded = True
                self._stamp = None
                self._last_reload_error = None
            return
        except OSError as exc:
            # I/O failures keep the last good set and stay visible.
            with self._lock:
                self._last_reload_error = f"{type(exc).__name__}: {exc}"
            return
        stamp = (str(path), stat.st_mtime_ns, stat.st_size)
        with self._lock:
            if self._loaded and stamp == self._stamp:
                return
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            skills = self._parse_manifest(payload, path)
        except Exception as exc:
            with self._lock:
                self._last_reload_error = f"{type(exc).__name__}: {exc}"
                self._stamp = stamp
                self._loaded = True
                if not self._ever_loaded:
                    self._skills = {}
            return
        with self._lock:
            self._skills = skills
            self._stamp = stamp
            self._loaded = True
            self._ever_loaded = True
            self._last_reload_error = None

    def _parse_manifest(self, payload: Any, manifest_path: Path) -> Dict[str, Skill]:
        if not isinstance(payload, Mapping):
            raise ConfigurationError("skill config must be a JSON object")
        version = payload.get("version")
        if isinstance(version, bool) or not isinstance(version, int) or version != SKILL_CONFIG_VERSION:
            raise ConfigurationError(
                f"unsupported skill config version {version!r}; "
                f"expected {SKILL_CONFIG_VERSION}"
            )
        entries = payload.get("skills")
        if not isinstance(entries, list):
            raise ConfigurationError("skill config 'skills' must be a list")

        roots = self._allowed_roots(manifest_path)
        skills: Dict[str, Skill] = {}
        for item in entries:
            self._parse_entry(item, manifest_path, roots, skills)
        return skills

    def _parse_entry(
        self,
        item: Any,
        manifest_path: Path,
        roots: Tuple[Path, ...],
        skills: Dict[str, Skill],
    ) -> None:
        if not isinstance(item, Mapping):
            logger.warning("skill skipped: entry is not an object")
            return
        name = item.get("name")
        if not isinstance(name, str) or not name.strip():
            logger.warning("skill skipped: name must be a non-empty string")
            return
        name = name.strip()
        enabled = item.get("enabled", True)
        if not isinstance(enabled, bool):
            logger.warning("skill %r skipped: enabled must be a boolean", name)
            return
        if not enabled:
            return
        raw_path = item.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            logger.warning("skill %r skipped: path is required", name)
            return
        description_override = item.get("description")
        if description_override is not None and not isinstance(description_override, str):
            logger.warning("skill %r skipped: description must be a string", name)
            return
        try:
            candidate = Path(raw_path).expanduser()
            if not candidate.is_absolute():
                candidate = manifest_path.parent / candidate
            candidate = candidate.resolve()
            if not _within(candidate, roots):
                logger.warning("skill %r skipped: path_escape", name)
                return
            if candidate.is_dir():
                skill_dir = candidate
                md_path = (candidate / SKILL_FILE).resolve()
                # Guard against a SKILL.md symlink that points outside the skill dir.
                if not _within(md_path, (skill_dir,)) or not _within(md_path, roots):
                    logger.warning("skill %r skipped: symlink_escape", name)
                    return
            else:
                md_path = candidate
                skill_dir = md_path.parent
                if not _within(md_path, roots):
                    logger.warning("skill %r skipped: path_escape", name)
                    return
            raw = _read_beneath(roots, md_path)
            text = raw.decode("utf-8", errors="replace")
        except (OSError, PermissionDeniedError, NotFoundError) as exc:
            logger.warning("skill %r skipped: %s", name, type(exc).__name__ if not isinstance(exc, PermissionDeniedError) else "path_escape")
            return
        meta = parse_frontmatter(text)
        if any(not meta.get(field) for field in REQUIRED_FRONTMATTER):
            logger.warning("skill %r skipped: invalid frontmatter", name)
            return
        if name in skills:
            logger.warning("skill %r skipped: duplicate name", name)
            return
        description = description_override or meta["description"]
        version = item.get("version")
        if version is not None and not isinstance(version, (str, int, float)):
            logger.warning("skill %r skipped: version must be a string", name)
            return
        skills[name] = Skill(
            name=name,
            description=str(description).strip(),
            path=md_path,
            version=str(version) if version is not None else None,
            enabled=True,
            directory=skill_dir,
            roots=roots,
            digest=hashlib.sha256(raw).hexdigest(),
        )

    # ── operations ──────────────────────────────────────────────────

    def refresh(self) -> List[Skill]:
        with self._lock:
            self._loaded = False
            self._stamp = None
            self._ensure_loaded()
            return self._sorted()

    def catalog(self) -> List[Skill]:
        """Skill catalog (name + description), sorted by name."""
        with self._lock:
            self._ensure_loaded()
            return self._sorted()

    def snapshot(self) -> SkillSnapshot:
        """Bind the current effective skill set for one run.

        Catalog, reads and script checks performed through the snapshot stay
        on the same published entries even if the manifest reloads later.
        """
        with self._lock:
            self._ensure_loaded()
            return SkillSnapshot(self._skills)

    def _sorted(self) -> List[Skill]:
        return [self._skills[name] for name in sorted(self._skills)]

    def get(self, name: str) -> Skill:
        with self._lock:
            self._ensure_loaded()
            skill = self._skills.get(name)
        if skill is None:
            raise NotFoundError(f"unknown skill {name!r}")
        return skill

    def read(self, name: str, rel_path: Optional[str] = None) -> str:
        """Read a skill file; disabled/unknown skills and path escapes are refused."""
        with self._lock:
            self._ensure_loaded()
            skill = self._skills.get(name)
        if skill is None:
            raise PermissionDeniedError(f"skill_not_allowed: {name}")
        return _read_skill_text(skill, rel_path)

    def run_script(
        self,
        name: str,
        command: str,
        *,
        sandbox: Any,
        timeout: Optional[float] = None,
    ) -> Any:
        """Run a skill command inside a sandbox; host execution is never used."""
        with self._lock:
            self._ensure_loaded()
            skill = self._skills.get(name)
        if skill is None:
            raise PermissionDeniedError(f"skill_not_allowed: {name}")
        return _run_skill_command(skill, command, sandbox=sandbox, timeout=timeout)

    def __repr__(self) -> str:
        return (
            f"SkillService(config_path={self.config_path!r}, "
            f"skills={sorted(self._skills)!r})"
        )


__all__ = [
    "SKILL_CONFIG_ENV",
    "SKILL_CONFIG_VERSION",
    "SKILL_ROOTS_ENV",
    "Skill",
    "SkillService",
    "SkillSnapshot",
    "parse_frontmatter",
]
