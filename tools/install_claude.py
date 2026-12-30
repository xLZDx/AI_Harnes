"""Install the generated Claude Code rules, agents, skills and hooks with a snapshot and restore script.

  python tools/build.py --python <interpreter>                      # builds out/claude
  python tools/install_claude.py --home ~/.claude --snapshot <new folder>

What it does (custom files are kept; every replaced file is copied to the snapshot first):
  CLAUDE.md              -> copied from out/claude/CLAUDE.md when present.
  agents/*.md            -> copied from out/claude/agents; custom files with other names are left in place.
  commands/*.md          -> copied from out/claude/commands; custom files with other names are left in place.
  dropped items           -> agents and skills listed in dropped_agents / dropped_skills of harness/manifest.json
                             are moved into the snapshot (restore.ps1 brings them back); linked ones are left in place.
  skills/<skill>/**       -> copied file by file from out/claude/skills; extra files inside a skill are left in place.
  settings.json "hooks"   -> the harness groups are replaced by the "hooks" of out/claude/settings.hooks.json.
                             Foreign groups (none of their hooks calls run_hook.py, run_hook_group.py or a file in <home>/hooks,
                             current or retired) are kept under their event, after the harness groups, in their old order; an
                             identical group is never added twice, so a second install gives the same hooks.
                             Every other key of settings.json (permissions, env, model ...) is kept as it is.
  hooks/*.py, *.json      -> the built hook files are copied over the files of the same name in <home>/hooks.
                             Hook files that the new set does not use are left in place (just not called).
Before touching anything it checks: the snapshot folder does not exist, out/claude is complete, settings.json is
valid JSON with a "hooks" object (or has none), harness/manifest.json is readable, and every hook command in the new set points at a file that will exist
in <home>/hooks after the copy. restore.ps1 puts settings.json back first and then CLAUDE.md, agents, skills and hook
files (and commands); it leaves run_hook_group.py in place even when the install added it.
The settings file is written atomically (temp file + replace). Hooks of the OLD set that are not in the new set
(for example the retired af_cli, rosetta and report hooks) are listed in the output.
"""
from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
import re
import shutil
import shlex
import stat
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Callable

ROOT = Path(__file__).absolute().parent.parent
HOOK_FILE_RE = re.compile(r"[\w.-]+\.py\b")


_FAIL_AFTER = None  # test seam: raise OSError after the n-th write step (set from HARNESS_INSTALL_FAIL_AFTER in install())
_STEPS = 0
INSTALL_LOCK_TIMEOUT_S = 30.0
RETIRED_HARNESS_HOOKS = {"af_cli.py", "rosetta.py", "report.py"}
SOURCE_FREEZE_OWNER_FILE = ".harness-v2-source-freeze-owner"
MANAGED_HOOKS_MANIFEST = ".harness-v2-managed-hooks.json"


def _tick() -> None:
    """Count a copied output file or the written temp settings file; fail on the n-th if the seam is set."""
    global _STEPS
    _STEPS += 1
    if _FAIL_AFTER is not None and _STEPS == _FAIL_AFTER:
        raise OSError(f"simulated failure after write step {_STEPS} (HARNESS_INSTALL_FAIL_AFTER)")


def _ps(s: object) -> str:
    return "'" + str(s).replace("'", "''") + "'"


@contextmanager
def _install_lock(home: Path, home_key: str | None = None):
    """Serialize installs targeting the same Claude home; the OS releases the lock after process exit."""
    key = home_key or _install_home_key(home)
    # Use the user's stable profile, not TEMP/TMP: installs and restore scripts
    # launched with different temporary directories must contend on one inode.
    lock_path = Path.home() / ".harness-v2-claude-install" / f"{key}.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as fh:
        deadline = time.monotonic() + INSTALL_LOCK_TIMEOUT_S
        if os.name == "nt":
            import msvcrt
            while True:
                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as e:
                    if e.errno not in (errno.EACCES, errno.EDEADLK, errno.EAGAIN):
                        raise
                    if time.monotonic() >= deadline:
                        raise TimeoutError("another Claude install is still running")
                    time.sleep(0.1)
            try:
                yield
            finally:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            while True:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("another Claude install is still running")
                    time.sleep(0.1)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _copy_file(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dst.name}.harness-", suffix=".tmp", dir=dst.parent)
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        shutil.copy2(src, tmp)
        if dst.exists():
            os.chmod(dst, stat.S_IWRITE)
        os.replace(tmp, dst)
        _tick()
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def _generated_payloads(source: Path) -> tuple[list[tuple[Path, Path]], list[tuple[Path, Path]], list[str]]:
    """Return generated agents and skills as (source, home-relative path) pairs; report incomplete or unsafe output."""
    errors = []
    agents_dir, skills_dir = source / "agents", source / "skills"
    agents = sorted(p for p in agents_dir.glob("*.md") if p.is_file()) if agents_dir.is_dir() else []
    skill_entries = list(skills_dir.iterdir()) if skills_dir.is_dir() else []
    skill_dirs = sorted((p for p in skill_entries if p.is_dir() and not p.is_symlink()), key=lambda p: p.name)
    errors.extend(f"symlink skill directory {p.name}" for p in skill_entries if p.is_symlink())
    if not agents:
        errors.append("agents/*.md")
    if not skill_dirs or any(not (p / "SKILL.md").is_file() for p in skill_dirs):
        errors.append("skills/*/SKILL.md")
    base = source.resolve()
    agent_files = []
    for p in agents:
        if p.is_symlink() or base not in p.resolve().parents:
            errors.append(f"unsafe agent source {p.name}")
            continue
        agent_files.append((p, Path("agents") / p.name))
    skill_files = []
    for d in skill_dirs:
        for p in sorted(d.rglob("*")):
            if p.is_symlink():
                errors.append(f"symlink in skill source {p.relative_to(source).as_posix()}")
            elif p.is_file():
                resolved = p.resolve()
                if base not in resolved.parents:
                    errors.append(f"unsafe skill source {p.relative_to(source).as_posix()}")
                else:
                    skill_files.append((p, Path("skills") / d.name / p.relative_to(d)))
    return agent_files, skill_files, errors


def _generated_commands(source: Path) -> list[tuple[Path, Path]]:
    """Return the built command files as (source, home-relative path) pairs."""
    return [(p, Path("commands") / p.name) for p in sorted((source / "commands").glob("*.md")) if p.is_file()]


def _raise_listing(error: OSError):
    raise error  # an unlisted folder would be skipped silently: the install stops before any change


def _empty_dropped(home: Path, payloads: list[tuple[Path, Path]]) -> list[str]:
    """Skills the manifest lists as dropped that hold no file at all, only (empty) folders, and no link."""
    manifest = json.loads((ROOT / "harness" / "manifest.json").read_text(encoding="utf-8-sig"))
    shipped = {rel.parts[:2] for _, rel in payloads}
    out = []
    for name in manifest.get("dropped_skills", []):
        path = home / "skills" / name
        if (("skills", name) in shipped or _destination_link_kind(home / "skills") or _destination_link_kind(path)
                or not path.is_dir()):
            continue
        empty = True
        for root, dirs, names in os.walk(path, onerror=_raise_listing):
            if names or any(_destination_link_kind(Path(root) / d) for d in dirs):
                empty = False
                break
        if empty:
            out.append((Path("skills") / name).as_posix())
    return out


def _remove_empty_tree(path: Path) -> None:
    """Remove a folder and its subfolders when none holds anything; a folder that holds something stays."""
    for root, _, _ in os.walk(path, topdown=False, onerror=_raise_listing):
        if not any(Path(root).iterdir()):
            os.chmod(root, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
            os.rmdir(root)


def _dropped_files(home: Path, payloads: list[tuple[Path, Path]]) -> tuple[list[Path], list[str]]:
    """Home-relative files of agents and skills the manifest lists as dropped, and the linked items left in place."""
    manifest = json.loads((ROOT / "harness" / "manifest.json").read_text(encoding="utf-8-sig"))
    shipped = {rel.parts[:2] for _, rel in payloads}
    bad = [repr(n) for key in ("dropped_agents", "dropped_skills") for n in manifest.get(key, [])
           if not isinstance(n, str) or not re.fullmatch(r"[A-Za-z0-9][\w.-]*", n)]
    if bad:  # it would point outside agents/ or skills/
        raise ValueError("harness/manifest.json: not a plain name: " + ", ".join(bad))
    files, linked = [], []
    items = ([Path("agents") / f"{n}.md" for n in manifest.get("dropped_agents", [])]
             + [Path("skills") / n for n in manifest.get("dropped_skills", [])])
    for item in items:
        path = home / item
        if item.parts in shipped or not os.path.lexists(path):
            continue
        entries = [home / item.parts[0], path]
        if not any(map(_destination_link_kind, entries)) and path.is_dir():
            for root, dirs, names in os.walk(path, onerror=_raise_listing):
                found = [Path(root) / n for n in (*dirs, *names)]
                entries += found
                dirs[:] = [d for d in dirs if not _destination_link_kind(Path(root) / d)]
        if any(map(_destination_link_kind, entries)) or (item.parts[0] == "agents" and not path.is_file()):
            linked.append(item.as_posix())
            continue
        files += [p.relative_to(home) for p in (entries if path.is_dir() else [path]) if p.is_file()]
    return files, linked


def _payload_destination_errors(home: Path, payloads: list[tuple[Path, Path]]) -> list[str]:
    errors = []
    for _, rel in payloads:
        dst = home / rel
        parent = dst.parent
        while parent != home and home in parent.parents:
            link_kind = _destination_link_kind(parent)
            if link_kind:
                errors.append(f"{parent.relative_to(home)} is a {link_kind}")
                break
            if parent.exists() and not parent.is_dir():
                errors.append(f"{parent.relative_to(home)} is not a directory")
                break
            parent = parent.parent
        link_kind = _destination_link_kind(dst)
        if link_kind:
            errors.append(f"{rel.as_posix()} is a {link_kind}")
        if dst.exists() and not dst.is_file():
            errors.append(f"{rel.as_posix()} is not a file")
    return sorted(set(errors))


def _destination_link_kind(path: Path) -> str | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode):
        return "symlink"
    attributes = getattr(info, "st_file_attributes", 0)
    is_junction = getattr(path, "is_junction", None)
    if is_junction is not None and is_junction():
        return "junction"
    if attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
        return "reparse point"
    return None


def _install_home_key(home: Path) -> str:
    """Key the lock by filesystem identity so aliases contend on one lock."""
    home = Path(os.path.abspath(home))
    errors = _root_path_errors(home, "Claude home")
    if errors:
        raise ValueError("; ".join(errors))

    candidate = home
    suffix = []
    while True:
        try:
            info = candidate.stat()
            break
        except FileNotFoundError:
            if candidate == candidate.parent:
                raise ValueError(f"Claude home has no existing filesystem ancestor: {home}")
            suffix.append(candidate.name)
            candidate = candidate.parent
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"Claude home path ancestor is not a directory: {candidate}")
    # On Windows, st_dev/st_ino are the volume serial and file index from the
    # filesystem. They make long and 8.3 spellings of the same directory share
    # one key. Refuse filesystems that cannot supply a stable file index.
    if not getattr(info, "st_ino", 0):
        raise ValueError(f"filesystem did not provide a stable Claude home identity: {candidate}")
    identity = f"{info.st_dev}:{info.st_ino}"
    if suffix:
        remainder = os.path.normcase(os.path.join(*reversed(suffix)))
        identity = f"{identity}:{remainder}"
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def _source_freeze_root(home: Path, key: str | None = None) -> Path:
    """Return the per-Claude-home directory for temporary frozen generated sources."""
    key = key or _install_home_key(home)
    return Path.home() / ".harness-v2-claude-install" / f"{key}.source-freezes"


def _make_freeze_entry_writable(path: Path, expected_type: Callable[[int], bool]) -> None:
    """Clear Windows' read-only bit only after confirming an owned ordinary entry."""
    kind = _destination_link_kind(path)
    info = path.lstat()
    if kind or not expected_type(info.st_mode):
        raise ValueError(f"source freeze entry changed before permission update: {path}")
    if os.name != "nt" or not (getattr(info, "st_file_attributes", 0) &
                                getattr(stat, "FILE_ATTRIBUTE_READONLY", 0x1)):
        return
    # Windows does not consistently implement follow_symlinks=False for
    # chmod. The path was just verified as an owned ordinary entry above.
    os.chmod(path, info.st_mode | stat.S_IWRITE)
    kind = _destination_link_kind(path)
    after = path.lstat()
    if kind or not expected_type(after.st_mode):
        raise ValueError(f"source freeze entry changed during permission update: {path}")
    if getattr(after, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_READONLY", 0x1):
        raise PermissionError(f"read-only attribute remains on owned freeze entry: {path}")


def _remove_freeze_entry(path: Path) -> None:
    """Remove one ordinary file or directory, rechecking paths immediately before each mutation."""
    kind = _destination_link_kind(path)
    if kind:
        raise ValueError(f"source freeze contains a {kind}: {path}")
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISDIR(info.st_mode):
        kind = _destination_link_kind(path)
        try:
            current = path.lstat()
        except FileNotFoundError:
            return
        if kind or not stat.S_ISDIR(current.st_mode):
            raise ValueError(f"source freeze directory changed during cleanup: {path}")
        with os.scandir(path) as children:
            child_paths = [Path(child.path) for child in children]
        for child in child_paths:
            _remove_freeze_entry(child)
        kind = _destination_link_kind(path)
        try:
            current = path.lstat()
        except FileNotFoundError:
            return
        if kind or not stat.S_ISDIR(current.st_mode):
            raise ValueError(f"source freeze directory changed before removal: {path}")
        try:
            _make_freeze_entry_writable(path, stat.S_ISDIR)
            path.rmdir()
        except FileNotFoundError:
            pass
        return
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"source freeze contains an unsupported entry: {path}")
    kind = _destination_link_kind(path)
    try:
        current = path.lstat()
    except FileNotFoundError:
        return
    if kind or not stat.S_ISREG(current.st_mode):
        raise ValueError(f"source freeze file changed before removal: {path}")
    try:
        _make_freeze_entry_writable(path, stat.S_ISREG)
        path.unlink()
    except FileNotFoundError:
        pass


def _remove_owned_source_freeze(root: Path, key: str) -> None:
    """Delete owned payload first, leaving its marker until all payload is gone."""
    kind = _destination_link_kind(root)
    if kind or not root.is_dir():
        raise ValueError(f"source freeze root is not a safe directory: {root}")
    owner = root / SOURCE_FREEZE_OWNER_FILE
    kind = _destination_link_kind(owner)
    if kind:
        raise ValueError(f"source freeze ownership marker is missing or changed: {owner}")
    try:
        owner_info = owner.lstat()
    except FileNotFoundError:
        _remove_unmarked_source_freeze(root)
        return
    if not stat.S_ISREG(owner_info.st_mode):
        raise ValueError(f"source freeze ownership marker is missing or changed: {owner}")
    try:
        owner_key = owner.read_text(encoding="ascii").strip()
    except FileNotFoundError:
        _remove_unmarked_source_freeze(root)
        return
    if owner_key != key:
        raise ValueError(f"source freeze ownership marker is missing or changed: {owner}")

    payloads = list(root.iterdir())
    for payload in payloads:
        if payload.name != SOURCE_FREEZE_OWNER_FILE:
            _remove_freeze_entry(payload)

    kind = _destination_link_kind(owner)
    if kind:
        raise ValueError(f"source freeze owner marker changed during cleanup: {owner}")
    try:
        owner_info = owner.lstat()
    except FileNotFoundError:
        # Payload cleanup has completed. A prior interrupted cleanup may have
        # removed the marker already, so finishing the empty directory is safe.
        owner_info = None
    if owner_info is not None:
        if not stat.S_ISREG(owner_info.st_mode):
            raise ValueError(f"source freeze owner marker changed during cleanup: {owner}")
        try:
            owner_key = owner.read_text(encoding="ascii").strip()
        except FileNotFoundError:
            owner_key = None
        if owner_key not in (None, key):
            raise ValueError(f"source freeze owner marker changed during cleanup: {owner}")
        if owner_key == key:
            try:
                _make_freeze_entry_writable(owner, stat.S_ISREG)
                owner.unlink()
            except FileNotFoundError:
                # Another cleanup pass may remove the marker after payload
                # deletion has completed. The keyed directory is now safe to
                # finish removing below.
                pass
    kind = _destination_link_kind(root)
    if kind or not root.is_dir():
        raise ValueError(f"source freeze directory changed before removal: {root}")
    _make_freeze_entry_writable(root, stat.S_ISDIR)
    root.rmdir()


def _remove_unmarked_source_freeze(root: Path) -> None:
    """Remove only regular payload under a per-home keyed freeze directory without a valid marker."""
    kind = _destination_link_kind(root)
    if kind or not root.is_dir():
        raise ValueError(f"unmarked source freeze is not a safe directory: {root}")
    owner = root / SOURCE_FREEZE_OWNER_FILE
    for payload in list(root.iterdir()):
        if payload != owner:
            _remove_freeze_entry(payload)
    kind = _destination_link_kind(root)
    if kind or not root.is_dir():
        raise ValueError(f"unmarked source freeze changed before removal: {root}")
    owner_kind = _destination_link_kind(owner)
    if owner_kind:
        raise ValueError(f"source freeze owner marker is a {owner_kind}: {owner}")
    try:
        owner_info = owner.lstat()
    except FileNotFoundError:
        owner_info = None
    if owner_info is not None:
        if not stat.S_ISREG(owner_info.st_mode):
            raise ValueError(f"source freeze owner marker is not a regular file: {owner}")
        try:
            _make_freeze_entry_writable(owner, stat.S_ISREG)
            owner.unlink()
        except FileNotFoundError:
            # The marker can disappear between lstat and chmod/unlink. Payload
            # cleanup is already complete, so treat that race as idempotent.
            pass
    _make_freeze_entry_writable(root, stat.S_ISDIR)
    root.rmdir()


def _remove_keyed_source_freeze(root: Path, key: str) -> None:
    """Clean only this home’s keyed freeze; valid markers are removed after payload."""
    expected_parent = _source_freeze_root(Path.home(), key)
    if root.parent != expected_parent or not root.name.startswith("freeze-"):
        raise ValueError(f"source freeze name is not owned by this Claude home: {root}")
    kind = _destination_link_kind(root)
    if kind or not root.is_dir():
        raise ValueError(f"keyed source freeze is not a safe directory: {root}")
    owner = root / SOURCE_FREEZE_OWNER_FILE
    owner_kind = _destination_link_kind(owner)
    if owner_kind:
        raise ValueError(f"source freeze owner marker is a {owner_kind}: {owner}")
    if owner.is_file():
        try:
            owner_key = owner.read_text(encoding="ascii").strip()
        except (OSError, UnicodeError) as exc:
            raise ValueError(f"source freeze owner marker unreadable: {owner}") from exc
        if owner_key != key:
            raise ValueError(f"source freeze owner marker mismatch ({owner_key!r} != {key!r}): {owner}")
        _remove_owned_source_freeze(root, key)
        return
    if owner.exists():
        raise ValueError(f"source freeze owner marker is not a regular file: {owner}")
    if any(root.iterdir()):
        raise ValueError(f"refusing recursive cleanup of nonempty unmarked freeze directory: {root}")
    root.rmdir()


def _clean_stale_source_freezes(home: Path, key: str | None = None) -> Path:
    """Clean this home’s keyed freeze directories left by an interrupted install."""
    key = key or _install_home_key(home)
    root = _source_freeze_root(home, key)
    lock_dir = root.parent
    for path in (lock_dir, root):
        kind = _destination_link_kind(path)
        if kind:
            raise ValueError(f"source freeze parent is a {kind}: {path}")
        if path.exists() and not path.is_dir():
            raise ValueError(f"source freeze parent is not a directory: {path}")
    root.mkdir(parents=True, exist_ok=True)

    prefix = "freeze-"
    for stale in list(root.iterdir()):
        if not stale.name.startswith(prefix):
            continue
        kind = _destination_link_kind(stale)
        if kind:
            raise ValueError(f"stale source freeze is a {kind}: {stale}")
        if not stale.is_dir():
            continue
        _remove_keyed_source_freeze(stale, key)
    return root


def _root_path_errors(path: Path, label: str) -> list[str]:
    """Reject redirects in the supplied lexical path before any path is resolved or used."""
    path = Path(path)
    if ".." in path.parts:
        return [f"{label} path contains a parent traversal component: {path}"]
    absolute = Path(os.path.abspath(path))
    errors = []
    for item in [*reversed(absolute.parents), absolute]:
        try:
            kind = _destination_link_kind(item)
            if kind:
                errors.append(f"{label} path contains a {kind}: {item}")
                break
            if item != absolute and item.exists() and not item.is_dir():
                errors.append(f"{label} path parent is not a directory: {item}")
                break
        except OSError as e:
            errors.append(f"{label} path cannot be inspected ({item}): {e}")
            break
    return errors


def _claude_home_errors(home: Path) -> list[str]:
    """Reject a missing or non-directory Claude home without creating it."""
    errors = _root_path_errors(home, "Claude home")
    if errors:
        return errors
    try:
        info = Path(home).stat()
    except FileNotFoundError:
        return [f"Claude home does not exist: {home}"]
    except OSError as error:
        return [f"Claude home cannot be inspected ({home}): {error}"]
    if not stat.S_ISDIR(info.st_mode):
        return [f"Claude home is not a directory: {home}"]
    return []


def _path_preflight(home: Path, relatives: list[Path]) -> list[str]:
    """Validate every existing component and destination before any home write."""
    errors = []
    for rel in relatives:
        target = home / rel
        chain = [target, *target.parents]
        for item in chain:
            try:
                if item != home and home not in item.parents:
                    break
                kind = _destination_link_kind(item)
                if kind:
                    errors.append(f"{item}: {kind}")
                    break
                if item.exists() and item != target and not item.is_dir():
                    errors.append(f"{item}: parent is not a directory")
                    break
                if item == target and item.exists():
                    want_dir = rel.as_posix().endswith("/")
                    if want_dir and not item.is_dir():
                        errors.append(f"{item}: not a directory")
                    elif not want_dir and not item.is_file():
                        errors.append(f"{item}: not a file")
            except OSError as e:
                errors.append(f"{item}: cannot inspect ({e})")
    return sorted(set(errors))


class _CheckedSourceTree:
    """Pin checked source directories and open files without following reparse points."""

    def __init__(self, source: Path):
        self.source = Path(os.path.abspath(source))
        self.entries: list[tuple[Path, int]] = []
        self.info: dict[Path, os.stat_result] = {}
        self.file_identities: dict[Path, tuple[int, bytes]] = {}
        self._dir_fds: dict[Path, int] = {}
        self._dir_handles: dict[Path, int] = {}
        self._dir_identities: dict[Path, tuple[int, bytes]] = {}
        self._kernel32 = None
        self._file_info_type = None

    def __enter__(self):
        try:
            errors = _root_path_errors(self.source, "generated source")
            if errors:
                raise ValueError("; ".join(errors))
            if os.name == "nt":
                self._open_windows_ancestor_chain()
            else:
                self._open_posix_ancestor_chain()
            self._walk()
            return self
        except BaseException:
            self._close()
            raise

    def __exit__(self, exc_type, exc, tb):
        self._close()

    def _close(self) -> None:
        for fd in reversed(list(self._dir_fds.values())):
            try:
                os.close(fd)
            except OSError:
                pass
        if self._kernel32 is not None:
            for handle in reversed(list(self._dir_handles.values())):
                try:
                    self._kernel32.CloseHandle(handle)
                except OSError:
                    pass

    def _open_posix_directory(self, path: Path) -> tuple[int, os.stat_result]:
        if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
            raise ValueError("safe generated-source traversal is unavailable: O_NOFOLLOW/O_DIRECTORY are missing")
        if os.open not in os.supports_dir_fd or os.scandir not in os.supports_fd:
            raise ValueError("safe generated-source traversal is unavailable: descriptor-relative APIs are missing")
        if path in self._dir_fds:
            fd = self._dir_fds[path]
            return fd, os.fstat(fd)
        if path == Path(path.anchor):
            fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        else:
            parent = self._dir_fds.get(path.parent)
            if parent is None:
                raise ValueError(f"generated source parent was not pinned before traversal: {path.parent}")
            fd = os.open(path.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode):
            os.close(fd)
            raise ValueError(f"generated source contains a non-directory path component: {path}")
        self._dir_fds[path] = fd
        return fd, info

    def _open_posix_file(self, path: Path) -> tuple[int, os.stat_result]:
        parent = self._dir_fds.get(path.parent)
        if parent is None:
            raise ValueError(f"generated source parent was not pinned before file access: {path.parent}")
        fd = os.open(path.name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=parent)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            os.close(fd)
            raise ValueError(f"generated source contains a non-regular file: {path}")
        return fd, info

    def _windows_api(self) -> None:
        import ctypes
        from ctypes import wintypes

        class ByHandleFileInformation(ctypes.Structure):
            _fields_ = [
                ("dwFileAttributes", wintypes.DWORD),
                ("ftCreationTimeLow", wintypes.DWORD), ("ftCreationTimeHigh", wintypes.DWORD),
                ("ftLastAccessTimeLow", wintypes.DWORD), ("ftLastAccessTimeHigh", wintypes.DWORD),
                ("ftLastWriteTimeLow", wintypes.DWORD), ("ftLastWriteTimeHigh", wintypes.DWORD),
                ("dwVolumeSerialNumber", wintypes.DWORD),
                ("nFileSizeHigh", wintypes.DWORD), ("nFileSizeLow", wintypes.DWORD),
                ("nNumberOfLinks", wintypes.DWORD),
                ("nFileIndexHigh", wintypes.DWORD), ("nFileIndexLow", wintypes.DWORD),
            ]

        class FileIdExtdDirInfo(ctypes.Structure):
            _fields_ = [
                ("NextEntryOffset", wintypes.DWORD), ("FileIndex", wintypes.DWORD),
                ("CreationTime", ctypes.c_longlong), ("LastAccessTime", ctypes.c_longlong),
                ("LastWriteTime", ctypes.c_longlong), ("ChangeTime", ctypes.c_longlong),
                ("EndOfFile", ctypes.c_longlong), ("AllocationSize", ctypes.c_longlong),
                ("FileAttributes", wintypes.DWORD), ("FileNameLength", wintypes.DWORD),
                ("EaSize", wintypes.DWORD), ("ReparsePointTag", wintypes.DWORD),
                ("FileId", ctypes.c_ubyte * 16), ("FileName", wintypes.WCHAR * 1),
            ]

        class FileIdInfo(ctypes.Structure):
            _fields_ = [("VolumeSerialNumber", ctypes.c_ulonglong),
                        ("FileId", ctypes.c_ubyte * 16)]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                         wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
                                         wintypes.HANDLE]
        kernel32.CreateFileW.restype = wintypes.HANDLE
        kernel32.GetFileInformationByHandle.argtypes = [wintypes.HANDLE,
                                                        ctypes.POINTER(ByHandleFileInformation)]
        kernel32.GetFileInformationByHandle.restype = wintypes.BOOL
        kernel32.GetFileInformationByHandleEx.argtypes = [wintypes.HANDLE, ctypes.c_int,
                                                           wintypes.LPVOID, wintypes.DWORD]
        kernel32.GetFileInformationByHandleEx.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        self._kernel32 = kernel32
        self._file_info_type = ByHandleFileInformation
        self._file_id_extd_dir_info_type = FileIdExtdDirInfo
        self._file_id_info_type = FileIdInfo

    def _open_windows_handle(self, path: Path, want_dir: bool, read: bool = False,
                             enumerate_dir: bool = False,
                             expected_identity: tuple[int, bytes] | None = None) -> tuple[int, tuple[int, bytes]]:
        import ctypes
        from ctypes import wintypes

        if self._kernel32 is None:
            self._windows_api()
        access = 0x80000000 if read else (0x00000081 if enumerate_dir else 0x00000080)
        # FILE_LIST_DIRECTORY + FILE_READ_ATTRIBUTES when enumerating; otherwise
        # FILE_READ_ATTRIBUTES or GENERIC_READ for the exact file read.
        share_read_only = 0x00000001  # allow readers; reject writers and deletion while pinned
        flags = 0x00200000 | (0x02000000 if want_dir else 0)  # OPEN_REPARSE_POINT, BACKUP_SEMANTICS
        handle = self._kernel32.CreateFileW(str(path), access, share_read_only, None, 3, flags, None)
        invalid = wintypes.HANDLE(-1).value
        if handle == invalid:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            data = self._file_info_type()
            if not self._kernel32.GetFileInformationByHandle(handle, ctypes.byref(data)):
                raise ctypes.WinError(ctypes.get_last_error())
            attributes = data.dwFileAttributes
            if attributes & 0x00000400:  # FILE_ATTRIBUTE_REPARSE_POINT
                raise ValueError(f"generated source contains a link or reparse point: {path}")
            if bool(attributes & 0x00000010) != want_dir:  # FILE_ATTRIBUTE_DIRECTORY
                kind = "directory" if want_dir else "regular file"
                raise ValueError(f"generated source path is not a {kind}: {path}")
            identity_data = self._file_id_info_type()
            if not self._kernel32.GetFileInformationByHandleEx(
                    handle, 18, ctypes.byref(identity_data), ctypes.sizeof(identity_data)):
                raise ctypes.WinError(ctypes.get_last_error())
            identity = (identity_data.VolumeSerialNumber, bytes(identity_data.FileId))
            if not any(identity[1]):
                raise ValueError(f"filesystem did not provide a stable source identity: {path}")
            if expected_identity is not None and identity != expected_identity:
                raise ValueError(f"generated source entry identity changed after enumeration: {path}")
            return handle, identity
        except BaseException:
            self._kernel32.CloseHandle(handle)
            raise

    def _open_windows_ancestor_chain(self) -> None:
        lexical_source = self.source
        parts = lexical_source.parts
        if not parts or not lexical_source.is_absolute():
            raise ValueError(f"generated source path is not absolute: {lexical_source}")

        # The volume/share root is the trust anchor. Resolve each later
        # component from its already-verified parent handle instead of opening
        # a full lexical path that could follow a newly inserted ancestor link.
        current = Path(lexical_source.anchor)
        handle, identity = self._open_windows_handle(current, True, enumerate_dir=True)
        self._dir_handles[current] = handle
        self._dir_identities[current] = identity
        self.info[current] = current.stat()
        for part in parts[1:]:
            if part in ("", lexical_source.anchor):
                continue
            matches = [entry for entry in self._windows_directory_entries(current)
                       if entry[0].casefold() == part.casefold()]
            if len(matches) != 1:
                raise ValueError(f"generated source component is missing or ambiguous under its checked parent: {part}")
            name, expected_identity, attributes = matches[0]
            if attributes & 0x00000400 or not attributes & 0x00000010:
                raise ValueError(f"generated source ancestor is not a safe directory: {current / name}")
            child = current / name
            handle, identity = self._open_windows_handle(
                child, True, enumerate_dir=True, expected_identity=expected_identity)
            self._dir_handles[child] = handle
            self._dir_identities[child] = identity
            self.info[child] = child.stat()
            current = child

        if current == Path(lexical_source.anchor) and len(parts) > 1:
            raise ValueError(f"could not resolve generated source below its volume/share root: {lexical_source}")
        if not stat.S_ISDIR(self.info[current].st_mode):
            raise ValueError(f"generated source root is not a directory: {current}")
        # Retain the canonical names returned by handle enumeration. Unresolved
        # aliases (including 8.3 names absent from the long-name listing) fail closed.
        self.source = current

    def _open_posix_ancestor_chain(self) -> None:
        if not self.source.is_absolute():
            raise ValueError(f"generated source path is not absolute: {self.source}")
        current = Path(self.source.anchor)
        self._open_posix_directory(current)
        for part in self.source.parts[1:]:
            if part in ("", self.source.anchor):
                continue
            current = current / part
            self._open_posix_directory(current)
        if current != self.source:
            raise ValueError(f"could not pin generated source root: {self.source}")
        self.info[self.source] = os.fstat(self._dir_fds[self.source])

    def _inspect_child(self, path: Path, directory: bool,
                       expected_identity: tuple[int, bytes] | None = None) -> os.stat_result:
        if os.name == "nt":
            handle, identity = self._open_windows_handle(
                path, directory, enumerate_dir=directory, expected_identity=expected_identity)
            if directory:
                self._dir_handles[path] = handle
                self._dir_identities[path] = identity
                info = path.stat()
            else:
                try:
                    info = path.stat()
                finally:
                    self._kernel32.CloseHandle(handle)
        elif directory:
            _fd, info = self._open_posix_directory(path)
        else:
            fd, info = self._open_posix_file(path)
            os.close(fd)
        if directory and not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"generated source directory changed during enumeration: {path}")
        if not directory and not stat.S_ISREG(info.st_mode):
            raise ValueError(f"generated source file changed during enumeration: {path}")
        return info

    def _walk(self) -> None:
        if self.source not in self.info:
            if os.name == "nt":
                self._open_windows_ancestor_chain()
            else:
                self._open_posix_ancestor_chain()
        if not stat.S_ISDIR(self.info[self.source].st_mode):
            raise ValueError(f"generated source root is not a directory: {self.source}")
        pending = [self.source]
        while pending:
            directory = pending.pop()
            if os.name == "nt":
                children = self._windows_directory_entries(directory)
            else:
                with os.scandir(self._dir_fds[directory]) as children:
                    names = sorted(child.name for child in children)
                children = [(name, None, None) for name in names]
            for name, expected_identity, attributes in children:
                path = directory / name
                rel = path.relative_to(self.source).as_posix()
                if os.name == "nt":
                    if attributes & 0x00000400:  # FILE_ATTRIBUTE_REPARSE_POINT
                        raise ValueError(f"generated source contains a reparse point: {rel}")
                    is_dir = bool(attributes & 0x00000010)  # FILE_ATTRIBUTE_DIRECTORY
                    info = self._inspect_child(path, is_dir, expected_identity)
                    self.entries.append((path, info.st_mode))
                    self.info[path] = info
                    self.file_identities[path] = expected_identity
                    if is_dir:
                        pending.append(path)
                    continue
                try:
                    info = self._inspect_child(path, False)
                except (OSError, ValueError) as file_error:
                    # Windows requires BACKUP_SEMANTICS to open directories;
                    # retry through the checked directory path. Both opens
                    # use OPEN_REPARSE_POINT, so redirects still fail closed.
                    try:
                        info = self._inspect_child(path, True)
                    except (OSError, ValueError):
                        raise ValueError(f"generated source contains a link, reparse point, or unsupported entry: {rel}") from file_error
                    self.entries.append((path, info.st_mode))
                    self.info[path] = info
                    pending.append(path)
                else:
                    self.entries.append((path, info.st_mode))
                    self.info[path] = info
        self.entries.sort(key=lambda item: item[0].relative_to(self.source).as_posix())

    def _windows_directory_entries(self, directory: Path) -> list[tuple[str, tuple[int, bytes], int]]:
        """Enumerate a checked handle and bind every returned name to its file identity."""
        import ctypes

        handle = self._dir_handles.get(directory)
        if handle is None:
            raise ValueError(f"generated source directory was not pinned before enumeration: {directory}")
        record_type = self._file_id_extd_dir_info_type
        file_name_offset = record_type.FileName.offset
        volume_serial = self._dir_identities[directory][0]
        buffer_size = 64 * 1024
        result = []
        first = True
        while True:
            buffer = ctypes.create_string_buffer(buffer_size)
            info_class = 0x14 if first else 0x13  # ExtdRestartInfo, then continue by the same handle
            first = False
            ok = self._kernel32.GetFileInformationByHandleEx(handle, info_class, buffer, buffer_size)
            if not ok:
                error = ctypes.get_last_error()
                if error == 18:  # ERROR_NO_MORE_FILES
                    break
                raise ctypes.WinError(error)
            offset = 0
            batch_count = 0
            while True:
                if offset + file_name_offset > buffer_size:
                    raise ValueError(f"invalid directory record from checked handle: {directory}")
                record = record_type.from_buffer(buffer, offset)
                name_length = int(record.FileNameLength)
                next_offset = int(record.NextEntryOffset)
                record_end = offset + (next_offset if next_offset else buffer_size - offset)
                name_end = offset + file_name_offset + name_length
                if (name_length == 0 or name_length % 2 or name_end > record_end or record_end > buffer_size
                        or (next_offset and (next_offset < file_name_offset or next_offset % 8))):
                    raise ValueError(f"invalid directory record bounds from checked handle: {directory}")
                raw_name = ctypes.string_at(ctypes.addressof(buffer) + offset + file_name_offset, name_length)
                try:
                    name = raw_name.decode("utf-16-le")
                except UnicodeDecodeError as error:
                    raise ValueError(f"invalid directory name from checked handle: {directory}") from error
                if name not in (".", ".."):
                    result.append((name, (volume_serial, bytes(record.FileId)), int(record.FileAttributes)))
                batch_count += 1
                if not next_offset:
                    break
                offset += next_offset
            if not batch_count:
                raise ValueError(f"empty directory batch from checked handle: {directory}")
        return sorted(result, key=lambda child: child[0])

    def read_file(self, path: Path, consume: Callable[[bytes], None]) -> int:
        expected = self.info.get(path)
        if expected is None:
            raise ValueError(f"generated source file was not enumerated: {path}")
        if os.name == "nt":
            expected_identity = self.file_identities.get(path)
            if expected_identity is None:
                raise ValueError(f"generated source file has no enumerated identity: {path}")
            handle, _ = self._open_windows_handle(
                path, False, read=True, expected_identity=expected_identity)
            import msvcrt
            try:
                fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | getattr(os, "O_BINARY", 0))
            except BaseException:
                self._kernel32.CloseHandle(handle)
                raise
        else:
            fd, _ = self._open_posix_file(path)
        try:
            opened = os.fstat(fd)
            if not stat.S_ISREG(opened.st_mode) or not _same_file_identity(expected, opened):
                raise ValueError(f"generated source changed while opening: {path}")
            size = 0
            with os.fdopen(fd, "rb", closefd=False) as stream:
                while chunk := stream.read(1024 * 1024):
                    consume(chunk)
                    size += len(chunk)
            return size
        finally:
            os.close(fd)


def _source_tree_entries(source: Path) -> list[tuple[Path, int]]:
    """Enumerate a source tree through pinned, no-follow directory handles."""
    with _CheckedSourceTree(source) as tree:
        return tree.entries.copy()


def _source_fingerprint(source: Path) -> str:
    digest = hashlib.sha256()
    digest.update(b"harness-claude-source-v1\0")
    with _CheckedSourceTree(source) as tree:
        for path, mode in tree.entries:
            rel_bytes = path.relative_to(tree.source).as_posix().encode("utf-8")
            digest.update(len(rel_bytes).to_bytes(8, "big"))
            digest.update(rel_bytes)
            if stat.S_ISDIR(mode):
                digest.update(b"D")
            else:
                digest.update(b"F")
                expected_size = tree.info[path].st_size
                digest.update(expected_size.to_bytes(8, "big"))
                size = tree.read_file(path, digest.update)
                if size != expected_size:
                    raise ValueError(f"generated source changed size while fingerprinting: {path}")
    return digest.hexdigest()


def _same_file_identity(left: os.stat_result, right: os.stat_result) -> bool:
    if stat.S_IFMT(left.st_mode) != stat.S_IFMT(right.st_mode):
        return False
    for name in ("st_dev", "st_ino"):
        first, second = getattr(left, name, 0), getattr(right, name, 0)
        if first and second and first != second:
            return False
    return True


def _assert_source_path_safe(path: Path, source: Path, want_dir: bool) -> os.stat_result:
    """Check a source path while every ancestor is pinned against redirection."""
    try:
        path.relative_to(source)
    except ValueError as error:
        raise ValueError(f"generated source path escapes its root: {path}") from error
    with _CheckedSourceTree(source) as tree:
        info = tree.info.get(path)
        if info is None:
            raise ValueError(f"generated source path is not a regular entry: {path}")
        if want_dir != stat.S_ISDIR(info.st_mode) or (not want_dir and not stat.S_ISREG(info.st_mode)):
            raise ValueError(f"generated source contains a link, reparse point, or changed entry: {path}")
        return info


def _copy_frozen_metadata(path: Path, source_info: os.stat_result,
                          expected_type: Callable[[int], bool]) -> None:
    """Preserve mode/timestamps on a fresh ordinary frozen destination, including Windows."""
    def check() -> None:
        kind = _destination_link_kind(path)
        info = path.lstat()
        if kind or not expected_type(info.st_mode):
            raise ValueError(f"frozen destination changed before metadata copy: {path}")

    mode = stat.S_IMODE(source_info.st_mode)
    times = (source_info.st_atime_ns, source_info.st_mtime_ns)
    check()
    if os.name == "nt":
        # Windows does not implement no-follow utime for ordinary paths.
        os.chmod(path, mode)
        check()
        os.utime(path, ns=times)
        return
    try:
        os.chmod(path, mode, follow_symlinks=False)
    except (NotImplementedError, TypeError):
        check()
        os.chmod(path, mode)
    check()
    try:
        os.utime(path, ns=times, follow_symlinks=False)
    except (NotImplementedError, TypeError):
        check()
        os.utime(path, ns=times)


def _copy_source_tree_without_reparse(source: Path, destination: Path) -> None:
    """Copy from checked handles so source reads cannot escape through a link race."""
    with _CheckedSourceTree(source) as tree:
        root_info = tree.info[tree.source]
        destination.mkdir()
        directories = [(tree.source, destination, root_info)]
        for src, mode in tree.entries:
            rel = src.relative_to(tree.source)
            dst = destination / rel
            info = tree.info[src]
            if stat.S_ISDIR(mode):
                dst.mkdir()
                directories.append((src, dst, info))
                continue
            with dst.open("xb") as destination_stream:
                tree.read_file(src, destination_stream.write)
            _copy_frozen_metadata(dst, info, stat.S_ISREG)
        for _src, dst, info in reversed(directories):
            _copy_frozen_metadata(dst, info, stat.S_ISDIR)


def _commands(hooks: dict) -> list[str]:
    out = []
    for groups in hooks.values():
        for g in groups:
            for h in g.get("hooks", []):
                out.append(" ".join([str(h.get("command", "")), *map(str, h.get("args", []))]))
    return out


def _hook_text(h: dict) -> str:
    return " ".join([str(h.get("command", "")), *map(str, h.get("args", []))])


def _hook_identity(h: dict) -> str:
    return json.dumps({k: h[k] for k in sorted(h)}, sort_keys=True, ensure_ascii=False)


def _hook_tokens(h: dict) -> list[str]:
    command = h.get("command")
    if not isinstance(command, str):
        return []
    try:
        tokens = [token.strip("\"'") for token in shlex.split(command, posix=False)]
    except ValueError:
        tokens = [command.strip("\"'")]
    args = h.get("args")
    if isinstance(args, list):
        tokens.extend(str(arg).strip("\"'") for arg in args)
    return tokens


def _hook_file_under_home(token: str, home: Path) -> str | None:
    normalized = token.replace("\\", "/").strip("\"'").lower()
    prefixes = {str(home / "hooks").replace("\\", "/").lower().rstrip("/") + "/"}
    default_home = Path.home() / ".claude"
    if os.path.normcase(str(home.absolute())) == os.path.normcase(str(default_home.absolute())):
        prefixes.update({"~/.claude/hooks/", "%userprofile%/.claude/hooks/"})
    for prefix in prefixes:
        if normalized.startswith(prefix):
            name = normalized[len(prefix):]
            if name.endswith(".py") and "/" not in name:
                return name
    return None


def _managed_hook_target_path(token: str, home: Path) -> str | None:
    """Return a normalized home-relative identity for a wrapped hook under this home."""
    raw = token.strip("\"'").replace("\\", "/")
    default_home = Path.home() / ".claude"
    if os.path.normcase(str(home.absolute())) == os.path.normcase(str(default_home.absolute())):
        if raw.lower().startswith("~/.claude/hooks/"):
            raw = str(default_home / "hooks" / raw[len("~/.claude/hooks/"):])
        elif raw.lower().startswith("%userprofile%/.claude/hooks/"):
            raw = str(default_home / "hooks" / raw[len("%userprofile%/.claude/hooks/"):])
    target = Path(raw)
    if not target.is_absolute():
        target = home / "hooks" / target
    target = Path(os.path.abspath(target))
    hooks_root = Path(os.path.abspath(home / "hooks"))
    try:
        relative = target.relative_to(hooks_root)
    except ValueError:
        return None
    if (not relative.parts or relative.suffix.lower() != ".py"
            or any(part in ("", ".", "..") for part in relative.parts)):
        return None
    return "hooks/" + relative.as_posix().casefold()


def _managed_hook_targets(hooks: dict, home: Path) -> set[str]:
    targets = set()
    for groups in hooks.values():
        for group in groups:
            for hook in group.get("hooks", []):
                target = _managed_hook_target(hook, home)
                if target:
                    targets.add(target)
                targets |= _managed_hook_group_targets(hook, home)
    return targets


def _managed_hook_manifest_path(home: Path) -> Path:
    return home / "hooks" / MANAGED_HOOKS_MANIFEST


def _manifest_targets(values: object, path: Path, field: str) -> set[str]:
    if not isinstance(values, list):
        raise ValueError(f"managed-hook manifest is missing {field}: {path}")
    targets = set()
    for value in values:
        if (not isinstance(value, str) or not value.startswith("hooks/")
                or value != value.casefold() or value.endswith("/")
                or PurePosixPath(value).as_posix() != value
                or any(part in ("", ".", "..") for part in PurePosixPath(value).parts)
                or PurePosixPath(value).suffix != ".py"):
            raise ValueError(f"managed-hook manifest contains an invalid target: {value!r}")
        targets.add(value)
    return targets


def _settings_digest(home: Path) -> str | None:
    path = home / "settings.json"
    kind = _destination_link_kind(path)
    if kind:
        raise ValueError(f"Claude settings file is a {kind}: {path}")
    if not path.exists():
        return None
    if not path.is_file():
        raise ValueError(f"Claude settings path is not a regular file: {path}")
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError as error:
        raise ValueError(f"Claude settings file cannot be read for manifest recovery: {path}") from error


def _read_managed_hook_manifest(home: Path) -> set[str]:
    path = _managed_hook_manifest_path(home)
    kind = _destination_link_kind(path)
    if kind:
        raise ValueError(f"managed-hook manifest is a {kind}: {path}")
    if not path.exists():
        return set()
    if not path.is_file():
        raise ValueError(f"managed-hook manifest is not a regular file: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise ValueError(f"managed-hook manifest cannot be read safely: {path}") from error
    if not isinstance(data, dict) or data.get("version") not in (1, 2):
        raise ValueError(f"managed-hook manifest has an unsupported format: {path}")
    active = _manifest_targets(data.get("active_targets"), path, "active_targets")
    if data["version"] == 1:
        # Version 1 pending targets were not tied to a settings transaction;
        # they are not evidence that the harness owns an operator hook. Keep
        # the original manifest intact until the install snapshot is written.
        _manifest_targets(data.get("pending_targets"), path, "pending_targets")
        return active

    transaction = data.get("transaction")
    if transaction is None:
        return active
    if not isinstance(transaction, dict):
        raise ValueError(f"managed-hook manifest transaction is invalid: {path}")
    before = transaction.get("before_settings_sha256")
    after = transaction.get("after_settings_sha256")
    if before is not None and (not isinstance(before, str) or not re.fullmatch(r"[0-9a-f]{64}", before)):
        raise ValueError(f"managed-hook manifest before-settings digest is invalid: {path}")
    if not isinstance(after, str) or not re.fullmatch(r"[0-9a-f]{64}", after):
        raise ValueError(f"managed-hook manifest after-settings digest is invalid: {path}")
    pending = _manifest_targets(transaction.get("pending_targets"), path, "transaction.pending_targets")
    current = _settings_digest(home)
    if current == before:
        # Settings replacement never happened. Discard unproven pending owners.
        # Keep the original manifest intact until the caller snapshots it.
        return active
    if current == after:
        # Settings replacement happened; finish the interrupted manifest commit.
        # The caller will persist the recovered ownership after snapshotting.
        return pending
    raise ValueError(f"settings.json changed outside the managed-hook transaction; refusing to infer hook ownership: {path}")


def _write_managed_hook_manifest(home: Path, active: set[str], transaction: dict | None = None) -> None:
    path = _managed_hook_manifest_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.harness-", suffix=".tmp", dir=path.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump({"version": 2, "active_targets": sorted(active), "transaction": transaction},
                      stream, indent=2, ensure_ascii=False)
            stream.write("\n")
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def _python_script_index(tokens: list[str]) -> int | None:
    if not tokens:
        return None
    executable = tokens[0].replace("\\", "/").rsplit("/", 1)[-1].lower()
    if executable.endswith(".py"):
        return 0
    index = 1
    if executable in {"py", "py.exe"}:
        while index < len(tokens):
            token = tokens[index]
            if token == "--":
                return index + 1 if index + 1 < len(tokens) else None
            if re.fullmatch(r"-[23](?:\.\d+)?", token) or token == "-q" or re.fullmatch(r"-V:.+", token):
                index += 1
            elif token.startswith("-"):
                return None
            else:
                return index
        return None
    if not re.fullmatch(r"python(?:\d+(?:\.\d+)*)?(?:\.exe)?", executable):
        return None
    no_value_flags = {"-b", "-B", "-d", "-E", "-i", "-I", "-O", "-OO", "-P", "-q", "-R", "-s", "-S", "-u", "-v", "-x"}
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            return index + 1 if index + 1 < len(tokens) else None
        if token in ("-c", "-m", "-h", "-V", "--help", "--version"):
            return None
        if token in ("-X", "-W", "--check-hash-based-pycs"):
            index += 2
        elif token.startswith("-X") or token.startswith("-W"):
            index += 1
        elif token in no_value_flags:
            index += 1
        elif token.startswith("-"):
            return None
        else:
            return index
    return None


def _managed_hook_target(h: dict, home: Path) -> str | None:
    tokens = _hook_tokens(h)
    client_markers = {token.lower() for token in tokens if token.lower().startswith("--harness-client=")}
    if client_markers and client_markers != {"--harness-client=claude"}:
        return None
    runner_index = _python_script_index(tokens)
    if runner_index is None or runner_index + 1 >= len(tokens):
        return None
    if _hook_file_under_home(tokens[runner_index], home) != "run_hook.py":
        return None
    # Only the immediate argument is the wrapped target; later arguments are
    # user data. Preserve its full normalized path, not a colliding basename.
    return _managed_hook_target_path(tokens[runner_index + 1], home)


def _managed_hook_group_targets(h: dict, home: Path) -> set[str]:
    """Wrapped targets of a generated `run_hook_group.py a.py b.py ...` command under this home, or an empty set when the
    command is anything else (another runner, another client, an argument the generator never writes)."""
    tokens = _hook_tokens(h)
    runner_index = _python_script_index(tokens)
    if runner_index is None or _hook_file_under_home(tokens[runner_index], home) != "run_hook_group.py":
        return set()
    targets = set()
    for token in tokens[runner_index + 1:]:
        if token.lower() == "--harness-client=claude" or re.fullmatch(r"--budget=\d+", token):
            continue
        target = None if token.startswith("-") else _managed_hook_target_path(token, home)
        if not target:
            return set()
        targets.add(target)
    return targets


def _executed_script_token(h: dict) -> str | None:
    tokens = _hook_tokens(h)
    index = _python_script_index(tokens)
    return tokens[index] if index is not None else None


def _is_retired_harness_hook(h: dict, home: Path) -> bool:
    script = _executed_script_token(h)
    return script is not None and _hook_file_under_home(script, home) in RETIRED_HARNESS_HOOKS


def _is_harness_hook(h: dict, home: Path, managed: set[str], managed_targets: set[str]) -> bool:
    """Match exact generated objects, previously installed wrapped targets, or retired harness paths."""
    if _hook_identity(h) in managed:
        return True
    target = _managed_hook_target(h, home)
    if target and target in managed_targets:
        return True
    retired = {f"hooks/{name}" for name in RETIRED_HARNESS_HOOKS}
    if target in retired:
        return True
    group = _managed_hook_group_targets(h, home)
    if group and group <= (managed_targets | retired):  # every wrapped check must be ours, not only some
        return True
    return _is_retired_harness_hook(h, home)


def _merge_hooks(new_hooks: dict, old_hooks: dict, home: Path,
                 previously_managed_targets: set[str] | None = None) -> tuple[dict, list[str], list[str]]:
    """New harness groups first, then the foreign hooks of the old settings, classified hook by hook: a group with only
    foreign hooks is kept as it is; a mixed group keeps its other keys (matcher ...) with only its foreign hooks. Old
    order, no identical duplicates. Returns the merged hooks, the kept foreign commands and the dropped harness commands."""
    key = lambda g: json.dumps(g, sort_keys=True, ensure_ascii=False)
    merged = {ev: list(groups) for ev, groups in new_hooks.items()}
    kept, dropped = [], []
    managed = {_hook_identity(h) for groups in new_hooks.values() for group in groups for h in group.get("hooks", [])}
    managed_targets = set(previously_managed_targets or ()) | _managed_hook_targets(new_hooks, home)
    for ev, groups in old_hooks.items():
        out = merged.setdefault(ev, [])
        seen = {key(g) for g in out}
        for g in groups:
            hooks = g.get("hooks", [])
            foreign = [h for h in hooks if not _is_harness_hook(h, home, managed, managed_targets)]
            dropped += [_hook_text(h) for h in hooks if _is_harness_hook(h, home, managed, managed_targets)]
            if hooks and not foreign:
                continue  # an empty group has no harness hook: kept as it is (S17 re-review)
            g2 = g if len(foreign) == len(hooks) else {**g, "hooks": foreign}
            if key(g2) not in seen:
                out.append(g2)
                seen.add(key(g2))
                kept += [f"{ev}: {_hook_text(h)}" for h in foreign]
        if not out:
            del merged[ev]
    return merged, kept, dropped


def _check_hooks(obj: object, what: str) -> dict:
    if not isinstance(obj, dict):
        raise ValueError(f"{what}: top level is not an object")
    hooks = obj.get("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError(f"{what}: 'hooks' is not an object")
    for ev, groups in hooks.items():
        if not isinstance(groups, list) or not all(
                isinstance(g, dict) and isinstance(g.get("hooks", []), list)
                and all(isinstance(h, dict) for h in g.get("hooks", [])) for g in groups):
            raise ValueError(f"{what}: hooks.{ev} must be a list of groups with a list of hook objects")
    return obj


def restore_script(home: Path, snap: Path, hook_files: list[str], payload_files: list[str],
                   home_key: str) -> str:
    relatives = ["CLAUDE.md", *[f"hooks/{n}" for n in hook_files], *payload_files, "settings.json"]
    lock_path = Path.home() / ".harness-v2-claude-install" / f"{home_key}.lock"
    lines = ["# Restore files written by the matching Claude installer.", "$ErrorActionPreference = 'Stop'",
             f"$home_ = {_ps(home)}", f"$snap = {_ps(snap)}", f"$lockPath = {_ps(lock_path)}",
             "$homeIdentityHandle = $null",
             "$lockDir = Split-Path -Parent $lockPath; [System.IO.Directory]::CreateDirectory($lockDir) | Out-Null",
             "$deadline = [DateTime]::UtcNow.AddSeconds(30); $lock = [System.IO.File]::Open($lockPath, 'OpenOrCreate', 'ReadWrite', 'ReadWrite'); $lockHeld = $false",
             "try {",
             "while (-not $lockHeld) { try { $lock.Lock(0, 1); $lockHeld = $true } catch [System.IO.IOException] { if ([DateTime]::UtcNow -ge $deadline) { throw 'Timed out waiting for Claude install lock' }; Start-Sleep -Milliseconds 100 } }",
             "if (-not ('HarnessRestoreHomeIdentity' -as [type])) {",
             """Add-Type -TypeDefinition @'
using System;
using System.ComponentModel;
using System.Globalization;
using System.IO;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using Microsoft.Win32.SafeHandles;

public static class HarnessRestoreHomeIdentity {
    [StructLayout(LayoutKind.Sequential)]
    private struct ByHandleFileInformation {
        public uint FileAttributes;
        public uint CreationTimeLow;
        public uint CreationTimeHigh;
        public uint LastAccessTimeLow;
        public uint LastAccessTimeHigh;
        public uint LastWriteTimeLow;
        public uint LastWriteTimeHigh;
        public uint VolumeSerialNumber;
        public uint FileSizeHigh;
        public uint FileSizeLow;
        public uint NumberOfLinks;
        public uint FileIndexHigh;
        public uint FileIndexLow;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct FileIdInformation {
        public ulong VolumeSerialNumber;
        public long FileIdLow;
        public long FileIdHigh;
    }

    [DllImport("kernel32.dll", EntryPoint="CreateFileW", CharSet=CharSet.Unicode, SetLastError=true)]
    private static extern SafeFileHandle CreateFile(string path, uint access, uint share, IntPtr security,
        uint creation, uint flags, IntPtr template);

    [DllImport("kernel32.dll", SetLastError=true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool GetFileInformationByHandle(SafeFileHandle handle, out ByHandleFileInformation info);

    [DllImport("kernel32.dll", SetLastError=true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool GetFileInformationByHandleEx(SafeFileHandle handle, int infoClass,
        out FileIdInformation info, uint size);

    private static string UInt128ToDecimal(ulong low, ulong high) {
        char[] digits = new char[39];
        int position = digits.Length;
        do {
            uint[] words = new uint[] {
                (uint)low, (uint)(low >> 32), (uint)high, (uint)(high >> 32)
            };
            ulong remainder = 0;
            for (int index = words.Length - 1; index >= 0; index--) {
                ulong value = (remainder << 32) | words[index];
                words[index] = (uint)(value / 10);
                remainder = value % 10;
            }
            digits[--position] = (char)('0' + remainder);
            low = ((ulong)words[1] << 32) | words[0];
            high = ((ulong)words[3] << 32) | words[2];
        } while (low != 0 || high != 0);
        return new string(digits, position, digits.Length - position);
    }

    public static SafeFileHandle OpenHome(string path, out string key) {
        SafeFileHandle handle = CreateFile(path, 0x00000081, 0x00000001, IntPtr.Zero, 3,
            0x00200000 | 0x02000000, IntPtr.Zero);
        if (handle.IsInvalid) {
            int error = Marshal.GetLastWin32Error();
            handle.Dispose();
            throw new Win32Exception(error);
        }
        try {
            ByHandleFileInformation info;
            if (!GetFileInformationByHandle(handle, out info))
                throw new Win32Exception(Marshal.GetLastWin32Error());
            if ((info.FileAttributes & 0x00000400) != 0)
                throw new IOException("Claude home is a reparse point");
            if ((info.FileAttributes & 0x00000010) == 0)
                throw new IOException("Claude home is not a directory");
            ulong volumeSerial;
            ulong fileIdLow;
            ulong fileIdHigh;
            FileIdInformation idInfo;
            if (GetFileInformationByHandleEx(handle, 18, out idInfo,
                    (uint)Marshal.SizeOf(typeof(FileIdInformation)))) {
                volumeSerial = idInfo.VolumeSerialNumber;
                fileIdLow = unchecked((ulong)idInfo.FileIdLow);
                fileIdHigh = unchecked((ulong)idInfo.FileIdHigh);
                if (fileIdLow == 0 && fileIdHigh == 0) {
                    fileIdLow = ((ulong)info.FileIndexHigh << 32) | info.FileIndexLow;
                    fileIdHigh = 0;
                }
            } else {
                volumeSerial = info.VolumeSerialNumber;
                fileIdLow = ((ulong)info.FileIndexHigh << 32) | info.FileIndexLow;
                fileIdHigh = 0;
            }
            if (fileIdLow == 0 && fileIdHigh == 0)
                throw new IOException("Claude home has no stable file index");
            string identity = volumeSerial.ToString(CultureInfo.InvariantCulture) + ":" +
                UInt128ToDecimal(fileIdLow, fileIdHigh);
            using (SHA256 sha = SHA256.Create()) {
                byte[] digest = sha.ComputeHash(Encoding.UTF8.GetBytes(identity));
                StringBuilder hex = new StringBuilder(digest.Length * 2);
                foreach (byte value in digest)
                    hex.Append(value.ToString("x2", CultureInfo.InvariantCulture));
                key = hex.ToString();
            }
            return handle;
        } catch {
            handle.Dispose();
            throw;
        }
    }
}
'@""",
             "}",
             "$actualHomeKey = ''",
             "try { $homeIdentityHandle = [HarnessRestoreHomeIdentity]::OpenHome($home_, [ref]$actualHomeKey) } catch { throw \"Restore refused: cannot verify Claude home identity: $($_.Exception.Message)\" }",
             "$homeFull = [System.IO.Path]::GetFullPath($home_).TrimEnd('\\') + '\\'; $snapFull = [System.IO.Path]::GetFullPath($snap).TrimEnd('\\') + '\\'",
             "foreach ($root in @($home_, $snap)) { if (-not (Test-Path -LiteralPath $root)) { throw \"Restore root is missing: $root\" }; $ri = Get-Item -LiteralPath $root -Force; if (-not $ri.PSIsContainer) { throw \"Restore root is unsafe: $root\" }; $q = [System.IO.Path]::GetFullPath($root); while ($q) { $ancestor = Get-Item -LiteralPath $q -Force -ErrorAction Stop; if (($ancestor.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) { throw \"Restore root ancestor is a reparse point: $q\" }; $parent = Split-Path -Parent $q; if (-not $parent -or $parent -eq $q) { break }; $q = $parent } }",
             f"if ($actualHomeKey -cne {_ps(home_key)}) {{ throw 'Restore refused: Claude home identity changed since snapshot creation' }}",
             "$plan = @()"]
    for rel in relatives:
        lines += [f"$rel = {_ps(rel)}", "$cur = [System.IO.Path]::GetFullPath((Join-Path $home_ $rel)); $old = [System.IO.Path]::GetFullPath((Join-Path $snap $rel))",
                  "if (-not $cur.StartsWith($homeFull, [StringComparison]::OrdinalIgnoreCase) -or -not $old.StartsWith($snapFull, [StringComparison]::OrdinalIgnoreCase)) { throw 'Restore path escapes its root' }",
                  "foreach ($p in @($cur, (Split-Path -Parent $cur), $old, (Split-Path -Parent $old))) { $q = $p; while ($q -and ($q.StartsWith($homeFull, [StringComparison]::OrdinalIgnoreCase) -or $q.StartsWith($snapFull, [StringComparison]::OrdinalIgnoreCase))) { if (Test-Path -LiteralPath $q) { $i = Get-Item -LiteralPath $q -Force; if (($i.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) { throw \"Restore refuses reparse point: $q\" }; if ($q -ne $cur -and $q -ne $old -and -not $i.PSIsContainer) { throw \"Restore parent is not a directory: $q\" } }; $q = Split-Path -Parent $q } }",
                  "if (Test-Path -LiteralPath $cur) { $ci = Get-Item -LiteralPath $cur -Force; if ($ci.PSIsContainer) { throw \"Restore destination is a directory: $cur\" } }",
                  "if (Test-Path -LiteralPath $old) { $oi = Get-Item -LiteralPath $old -Force; if ($oi.PSIsContainer) { throw \"Restore source is a directory: $old\" } }",
                  "if (Test-Path -LiteralPath (Split-Path -Parent $cur)) { if (-not (Get-Item -LiteralPath (Split-Path -Parent $cur) -Force).PSIsContainer) { throw 'Restore destination parent is not a directory' } }",
                  "if (Test-Path -LiteralPath (Split-Path -Parent $old)) { if (-not (Get-Item -LiteralPath (Split-Path -Parent $old) -Force).PSIsContainer) { throw 'Restore snapshot parent is not a directory' } }",
                  "$plan += [pscustomobject]@{ Rel=$rel; Cur=$cur; Old=$old; Parent=(Split-Path -Parent $cur) }"]
    # settings.json goes back first: from then on nothing new names a runner that the next lines take away or replace.
    # run_hook_group.py is never taken away: a session opened before this restore may still start it.
    lines += ["$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'",
              "$x = $plan | Where-Object { $_.Rel -eq 'settings.json' }; if (Test-Path -LiteralPath $x.Old -PathType Leaf) { Copy-Item -LiteralPath $x.Old -Destination $x.Cur -Force } elseif (Test-Path -LiteralPath $x.Cur -PathType Leaf) { Move-Item -LiteralPath $x.Cur -Destination \"$($x.Cur).replaced-by-restore-$stamp\" }",
              "foreach ($x in $plan | Where-Object { $_.Rel -ne 'settings.json' }) { if (-not (Test-Path -LiteralPath $x.Parent)) { [System.IO.Directory]::CreateDirectory($x.Parent) | Out-Null }; if (Test-Path -LiteralPath $x.Old -PathType Leaf) { Copy-Item -LiteralPath $x.Old -Destination $x.Cur -Force } elseif ($x.Rel -ne 'hooks/run_hook_group.py' -and (Test-Path -LiteralPath $x.Cur -PathType Leaf)) { Move-Item -LiteralPath $x.Cur -Destination \"$($x.Cur).replaced-by-restore-$stamp\" } }",
              "Write-Output 'restored'", "} finally { if ($homeIdentityHandle) { $homeIdentityHandle.Dispose() }; if ($lock) { try { if ($lockHeld) { $lock.Unlock(0, 1) } } finally { $lock.Dispose() } } }"]
    return "\n".join(lines) + "\n"


def install(home: Path, snap: Path, source: Path) -> int:
    root_errors = [*_claude_home_errors(Path(home)),
                   *[error for label, path in (("snapshot", snap), ("generated source", source))
                     for error in _root_path_errors(Path(path), label)]]
    if root_errors:
        print("install stopped before any change: " + "; ".join(root_errors))
        return 1
    # abspath makes relative inputs stable without following any filesystem redirection.
    home, snap, source = (Path(os.path.abspath(path)) for path in (home, snap, source))
    root_errors = _claude_home_errors(home)
    if root_errors:
        print("install stopped before any change: " + "; ".join(root_errors))
        return 1
    home_key = _install_home_key(home)
    try:
        with _install_lock(home, home_key):
            return _install_locked(home, snap, source, home_key)
    except TimeoutError as e:
        print(f"install stopped before any change: {e}")
        return 1
    except OSError as e:
        print(f"install stopped on a filesystem error ({e}); inspect {snap} for a restore script before retrying")
        return 1


def _freeze_generated_source(home: Path, source: Path, home_key: str | None = None) -> Path:
    """Copy a stable build snapshot into a marked, retry-cleanable directory."""
    key = home_key or _install_home_key(home)
    freeze_root = _clean_stale_source_freezes(home, key)
    before = _source_fingerprint(source)
    # Keep nested skill paths below the Windows legacy path limit. Ownership is
    # bound by the full keyed parent and owner marker, not by a repeated key in
    # every temporary directory name.
    frozen_root = Path(tempfile.mkdtemp(prefix="freeze-", dir=freeze_root))
    owner = frozen_root / SOURCE_FREEZE_OWNER_FILE
    frozen = frozen_root / "claude"
    try:
        owner.write_text(key + "\n", encoding="ascii")
        _copy_source_tree_without_reparse(source, frozen)
        after = _source_fingerprint(source)
        frozen_fingerprint = _source_fingerprint(frozen)
    except Exception as error:
        try:
            _remove_keyed_source_freeze(frozen_root, key)
        except Exception as cleanup_error:
            raise ValueError(f"cannot freeze generated source ({error}); keyed cleanup is deferred: {cleanup_error}") from error
        # A source replacement can race the copy and make its original I/O
        # error point at the freeze marker. Reinspect the source after cleanup
        # so an unsafe junction/reparse replacement remains the reported cause.
        try:
            _source_tree_entries(source)
        except ValueError as source_error:
            raise source_error from error
        except OSError:
            pass
        raise
    if before != after or before != frozen_fingerprint:
        try:
            _remove_keyed_source_freeze(frozen_root, key)
        except Exception as cleanup_error:
            raise ValueError(f"generated source changed while it was being snapshotted; "
                             f"keyed cleanup is deferred: {cleanup_error}") from cleanup_error
        raise ValueError("generated source changed while it was being snapshotted")
    return frozen


def _install_locked(home: Path, snap: Path, source: Path, home_key: str) -> int:
    root_errors = [*_claude_home_errors(home),
                   *[error for label, path in (("snapshot", snap), ("generated source", source))
                     for error in _root_path_errors(Path(path), label)]]
    if root_errors or _install_home_key(home) != home_key:
        if not root_errors:
            root_errors.append("Claude home identity changed after acquiring the install lock")
        print("install stopped before any change: " + "; ".join(root_errors))
        return 1
    # Freeze the build output before planning writes. The build tool does not
    # share this target-home lock, so detect any replacement during the copy.
    try:
        source = _freeze_generated_source(home, source, home_key)
    except Exception as e:
        print(f"install stopped before any change: cannot freeze generated source ({e})")
        return 1
    freeze_root = source.parent
    key = home_key
    try:
        result = _install_frozen_source(home, snap, source, home_key)
    except BaseException as error:
        try:
            _remove_keyed_source_freeze(freeze_root, key)
        except (OSError, ValueError) as cleanup_error:
            print(f"install stopped after {type(error).__name__}; keyed source freeze cleanup is deferred: {cleanup_error}")
        raise
    try:
        _remove_keyed_source_freeze(freeze_root, key)
    except (OSError, ValueError) as e:
        print(f"install finished with status {result}, but keyed source freeze cleanup is deferred for retry: {e}")
        return 1
    return result


def _install_frozen_source(home: Path, snap: Path, source: Path, home_key: str) -> int:
    new_path = source / "settings.hooks.json"
    src_hooks = source / "hooks"
    if not new_path.is_file() or not src_hooks.is_dir() or not any(src_hooks.glob("*.py")):
        print("install stopped, build output incomplete (run tools/build.py first)")
        return 1
    try:
        agent_files, skill_files, payload_errors = _generated_payloads(source)
    except (OSError, RuntimeError) as e:
        print(f"install stopped before any change: cannot read generated agents and skills ({e})")
        return 1
    if payload_errors:
        print("install stopped, build output incomplete: " + ", ".join(payload_errors))
        return 1
    command_files = _generated_commands(source)
    settings_path = home / "settings.json"
    try:  # everything that can fail on content fails before the first write
        new_cfg = _check_hooks(json.loads(new_path.read_text(encoding="utf-8-sig")), "built settings.hooks.json")
        if not new_cfg.get("hooks"):
            raise ValueError("built settings.hooks.json has no hooks")
        settings_kind = _destination_link_kind(settings_path)
        if settings_kind:
            raise ValueError(f"existing settings.json is a {settings_kind}: {settings_path}")
        settings_before_bytes = settings_path.read_bytes() if settings_path.is_file() else None
        settings = json.loads(settings_before_bytes.decode("utf-8-sig")) if settings_before_bytes is not None else {}
        _check_hooks(settings, "existing settings.json")
        files = sorted(p.name for p in src_hooks.iterdir() if p.is_file() and p.suffix in (".py", ".json"))
        previous_managed_targets = _read_managed_hook_manifest(home)
        current_managed_targets = _managed_hook_targets(new_cfg["hooks"], home)
        missing = []
        for cmd in _commands(new_cfg["hooks"]):
            for name in HOOK_FILE_RE.findall(cmd):
                if name not in files and not (home / "hooks" / name).is_file():
                    missing.append(name)
        if missing:
            raise ValueError("the new set calls hook files that are not in the build: " + ", ".join(sorted(set(missing))))
        payloads = [*agent_files, *skill_files, *command_files]
        bad_destinations = _payload_destination_errors(home, payloads)
        if bad_destinations:
            raise ValueError("Claude home agent/skill/command destinations are not writable files: "
                             + ", ".join(bad_destinations))
        dropped_files, linked_dropped = _dropped_files(home, payloads)
        empty_dropped = _empty_dropped(home, payloads)
        all_relatives = ([Path("settings.json"), Path("CLAUDE.md"), Path("hooks"),
                          Path("hooks") / MANAGED_HOOKS_MANIFEST]
                         + [Path("hooks") / n for n in files] + [rel for _, rel in payloads] + dropped_files)
        # `hooks` is a directory; inspect it separately from file destinations.
        if _destination_link_kind(home / "hooks") or ((home / "hooks").exists() and not (home / "hooks").is_dir()):
            raise ValueError("Claude home hooks destination is not a safe directory")
        settings_tmp_name = f".settings.json.harness-{next(tempfile._get_candidate_names())}.tmp"
        all_relatives.append(Path(settings_tmp_name))
        bad = _path_preflight(home, [p for p in all_relatives if p != Path("hooks")])
        if bad:
            raise ValueError("Claude home write destinations are unsafe: " + ", ".join(bad))
        settings_tmp_path = home / settings_tmp_name
        if _destination_link_kind(settings_tmp_path) or settings_tmp_path.exists():
            raise ValueError(f"Claude settings temporary path already exists: {settings_tmp_path}")
        dest = snap
        while dest != dest.parent:
            if _destination_link_kind(dest):
                raise ValueError(f"snapshot path is a link or reparse point: {dest}")
            dest = dest.parent
        if snap.parent.exists() and not snap.parent.is_dir():
            raise ValueError("snapshot parent is not a directory")
        if snap.exists():
            raise ValueError(f"snapshot folder {snap} already exists; use a new one")
        merged_hooks, kept_foreign, dropped_cmds = _merge_hooks(
            new_cfg["hooks"], settings.get("hooks") or {}, home, previous_managed_targets)
        merged = {**settings, "hooks": merged_hooks}
        if "statusLine" not in settings and "agents_statusline.py" in files:  # never overwrite the operator's own
            py = Path(sys.executable).as_posix()
            merged["statusLine"] = {"type": "command", "command": f'"{py}" -s -X utf8 "{(home / "hooks" / "agents_statusline.py").as_posix()}"'}
        settings_after_bytes = (json.dumps(merged, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        settings_before_digest = (hashlib.sha256(settings_before_bytes).hexdigest()
                                  if settings_before_bytes is not None else None)
        settings_after_digest = hashlib.sha256(settings_after_bytes).hexdigest()
        if _settings_digest(home) != settings_before_digest:
            raise ValueError("settings.json changed while the installer was planning the managed-hook transaction")
    except (ValueError, OSError) as e:
        print(f"install stopped before any change: {e}")
        return 1
    old_cmds = _commands(settings.get("hooks") or {})
    payload_names = [rel.as_posix() for rel in [*(rel for _, rel in payloads), *dropped_files]]
    snapshot_hook_files = [*files, MANAGED_HOOKS_MANIFEST]
    snapshot_created = False
    try:
        snap.mkdir(parents=True)
        snapshot_created = True
        if settings_path.is_file():
            shutil.copy2(settings_path, snap / "settings.json")
        if (home / "CLAUDE.md").is_file():
            shutil.copy2(home / "CLAUDE.md", snap / "CLAUDE.md")
        (snap / "hooks").mkdir()
        for name in snapshot_hook_files:
            p = home / "hooks" / name
            if p.is_file():
                shutil.copy2(p, snap / "hooks" / name)
        for name in payload_names:
            p = home / Path(name)
            if p.is_file():
                backup = snap / Path(name)
                backup.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(p, backup)
        (snap / "restore.ps1").write_text(restore_script(home, snap, snapshot_hook_files, payload_names, home_key),
                                          encoding="utf-8-sig", newline="\n")
    except OSError as e:
        if snapshot_created:
            shutil.rmtree(snap, ignore_errors=True)
        print(f"install stopped, the snapshot could not be written ({e}); nothing was changed")
        return 1
    global _FAIL_AFTER, _STEPS
    _STEPS = 0
    env_n = os.environ.get("HARNESS_INSTALL_FAIL_AFTER", "").strip()
    _FAIL_AFTER = int(env_n) if env_n.isdigit() else None
    tmp_path = None
    tmp_created = False
    try:
        if _settings_digest(home) != settings_before_digest:
            raise ValueError("settings.json changed after the snapshot was created; refusing to replace it")
        (home / "hooks").mkdir(exist_ok=True)
        transaction = {
            "before_settings_sha256": settings_before_digest,
            "after_settings_sha256": settings_after_digest,
            "pending_targets": sorted(current_managed_targets),
        }
        _write_managed_hook_manifest(home, previous_managed_targets, transaction)
        for name in files:
            _copy_file(src_hooks / name, home / "hooks" / name)
        for src, rel in agent_files:
            _copy_file(src, home / rel)
        for src, rel in skill_files:
            _copy_file(src, home / rel)
        for src, rel in command_files:
            _copy_file(src, home / rel)
        for rel in dropped_files:  # the snapshot already holds a copy of each
            os.chmod(home / rel, stat.S_IWRITE)
            (home / rel).unlink()
            for parent in rel.parents:
                if len(parent.parts) < 2 or any((home / parent).iterdir()):
                    break
                (home / parent).rmdir()
        for name in sorted({"/".join(rel.parts[:2]) for rel in dropped_files if rel.parts[0] == "skills"}
                           | set(empty_dropped)):
            if (home / name).is_dir():  # only empty subfolders are left of it
                _remove_empty_tree(home / name)
        if (source / "CLAUDE.md").is_file():  # the core rules (harness/rules/CORE.md); before S13 only Codex got them
            _copy_file(source / "CLAUDE.md", home / "CLAUDE.md")
        tmp_path = home / settings_tmp_name
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        tmp_created = True
        with os.fdopen(fd, "wb") as stream:
            stream.write(settings_after_bytes)
        _tick()
        for attempt in range(8):  # Windows may refuse the replace for a moment (antivirus, indexer)
            if _settings_digest(home) != settings_before_digest:
                raise ValueError("settings.json changed during installation; refusing to replace it")
            try:
                os.replace(tmp_path, settings_path)
                break
            except PermissionError:
                if attempt == 7:
                    raise
                time.sleep(0.2)
        if _settings_digest(home) != settings_after_digest:
            raise ValueError("settings.json does not match the prepared managed-hook transaction")
        _write_managed_hook_manifest(home, current_managed_targets)
    except BaseException as e:
        try:
            if tmp_path and tmp_created:
                tmp_path.unlink()
        except OSError:
            pass
        print(f"install FAILED half-way ({type(e).__name__}: {e})\n  run {snap / 'restore.ps1'} to go back")
        return 1
    retired = sorted({n for c in dropped_cmds for n in HOOK_FILE_RE.findall(c)} -  # kept foreign hooks are still called
                     {n for c in _commands(new_cfg['hooks']) for n in HOOK_FILE_RE.findall(c)})
    n_new = sum(len(g["hooks"]) for v in new_cfg["hooks"].values() for g in v)
    print(f"installed into {home}: {len(agent_files)} agents, {len({rel.parts[1] for _, rel in skill_files})} skills, "
          f"{len(command_files)} commands, "
          f"settings.json hooks replaced ({len(old_cmds)} old entries -> {n_new} new), "
          f"{len(kept_foreign)} foreign hooks kept, "
          f"{len(files)} hook files copied" + (", CLAUDE.md replaced." if (source / "CLAUDE.md").is_file() else "."))
    print(f"snapshot and restore script: {snap}")
    for rel in dropped_files:
        print(f"moved into the snapshot (dropped from the harness): {rel.as_posix()}")
    for name in empty_dropped:
        print(f"removed, held only empty folders (dropped from the harness): {name}")
    for name in linked_dropped:
        print(f"dropped from the harness but left in place (not a plain file, or a link or holds one): {name}")
    for c in kept_foreign:
        print("kept (not a harness hook): " + c[:160])
    new_texts = {_hook_text(h) for v in new_cfg["hooks"].values() for g in v for h in g.get("hooks", [])}
    for c in sorted({c for c in dropped_cmds if c not in new_texts}):  # every removed command, also .ps1/.sh scripts
        print("removed (harness location, not in the new set): " + c[:160])
    if retired:
        print("no longer called (files left in place): " + ", ".join(retired))
    print("NEXT: start a new Claude session; hooks changed in settings.json apply to new sessions.")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--home", type=Path, default=Path.home() / ".claude")
    ap.add_argument("--snapshot", type=Path, required=True)
    ap.add_argument("--source", type=Path, default=ROOT / "out" / "claude")
    a = ap.parse_args(argv)
    return install(a.home, a.snapshot, a.source)


if __name__ == "__main__":
    sys.exit(main())
