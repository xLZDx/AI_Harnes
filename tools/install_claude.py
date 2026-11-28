"""Install the generated Claude Code rules, agents, skills and hooks with a snapshot and restore script.

  python tools/build.py --python <interpreter>                      # builds out/claude
  python tools/install_claude.py --home ~/.claude --snapshot <new folder>

What it does (custom files are kept; every replaced file is copied to the snapshot first):
  CLAUDE.md              -> copied from out/claude/CLAUDE.md when present.
  agents/*.md            -> copied from out/claude/agents; custom files with other names are left in place.
  skills/<skill>/**       -> copied file by file from out/claude/skills; extra files inside a skill are left in place.
  settings.json "hooks"   -> the harness groups are replaced by the "hooks" of out/claude/settings.hooks.json.
                             Foreign groups (none of their hooks calls run_hook.py or a file in <home>/hooks, current or
                             retired) are kept under their event, after the harness groups, in their old order; an
                             identical group is never added twice, so a second install gives the same hooks.
                             Every other key of settings.json (permissions, env, model ...) is kept as it is.
  hooks/*.py, *.json      -> the built hook files are copied over the files of the same name in <home>/hooks.
                             Hook files that the new set does not use are left in place (just not called).
Before touching anything it checks: the snapshot folder does not exist, out/claude is complete, settings.json is
valid JSON with a "hooks" object (or has none), and every hook command in the new set points at a file that will exist
in <home>/hooks after the copy. restore.ps1 puts settings.json, CLAUDE.md, agents, skills and hook files back.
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
import stat
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HOOK_FILE_RE = re.compile(r"[\w.-]+\.py\b")


_FAIL_AFTER = None  # test seam: raise OSError after the n-th write step (set from HARNESS_INSTALL_FAIL_AFTER in install())
_STEPS = 0
INSTALL_LOCK_TIMEOUT_S = 30.0


def _tick() -> None:
    """Count a copied output file or the written temp settings file; fail on the n-th if the seam is set."""
    global _STEPS
    _STEPS += 1
    if _FAIL_AFTER is not None and _STEPS == _FAIL_AFTER:
        raise OSError(f"simulated failure after write step {_STEPS} (HARNESS_INSTALL_FAIL_AFTER)")


def _ps(s: object) -> str:
    return "'" + str(s).replace("'", "''") + "'"


@contextmanager
def _install_lock(home: Path):
    """Serialize installs targeting the same Claude home; the OS releases the lock after process exit."""
    key = hashlib.sha256(os.path.normcase(str(home.resolve())).encode("utf-8")).hexdigest()
    lock_path = Path(tempfile.gettempdir()) / "harness-v2-claude-install" / f"{key}.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as fh:
        deadline = time.monotonic() + INSTALL_LOCK_TIMEOUT_S
        if os.name == "nt":
            import msvcrt
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b"\0")
                fh.flush()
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
    if path.is_symlink():
        return "symlink"
    is_junction = getattr(path, "is_junction", None)
    if is_junction is not None:
        return "junction" if is_junction() else None
    try:
        attributes = getattr(path.lstat(), "st_file_attributes", 0)
    except FileNotFoundError:
        return None
    if attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
        return "reparse point (junction detection unavailable)"
    return None


def _commands(hooks: dict) -> list[str]:
    out = []
    for groups in hooks.values():
        for g in groups:
            for h in g.get("hooks", []):
                out.append(" ".join([str(h.get("command", "")), *map(str, h.get("args", []))]))
    return out


def _hook_text(h: dict) -> str:
    return " ".join([str(h.get("command", "")), *map(str, h.get("args", []))])


def _is_harness_hook(h: dict, home: Path) -> bool:
    """True when the hook runs a harness script: run_hook.py, or any script under <home>/hooks or a .claude/hooks folder
    (current and retired harness hooks live there, also when written with ~ or %USERPROFILE%). A script elsewhere is
    foreign even when its file name equals a harness hook (S17 review: a name-only match dropped operator hooks)."""
    folder = str(home / "hooks").replace("\\", "/").lower().rstrip("/") + "/"
    low = _hook_text(h).replace("\\", "/").lower()
    return "run_hook.py" in low or folder in low or "/.claude/hooks/" in low


def _merge_hooks(new_hooks: dict, old_hooks: dict, home: Path) -> tuple[dict, list[str], list[str]]:
    """New harness groups first, then the foreign hooks of the old settings, classified hook by hook: a group with only
    foreign hooks is kept as it is; a mixed group keeps its other keys (matcher ...) with only its foreign hooks. Old
    order, no identical duplicates. Returns the merged hooks, the kept foreign commands and the dropped harness commands."""
    key = lambda g: json.dumps(g, sort_keys=True, ensure_ascii=False)
    merged = {ev: list(groups) for ev, groups in new_hooks.items()}
    kept, dropped = [], []
    for ev, groups in old_hooks.items():
        out = merged.setdefault(ev, [])
        seen = {key(g) for g in out}
        for g in groups:
            hooks = g.get("hooks", [])
            foreign = [h for h in hooks if not _is_harness_hook(h, home)]
            dropped += [_hook_text(h) for h in hooks if _is_harness_hook(h, home)]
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


def restore_script(home: Path, snap: Path, hook_files: list[str], payload_files: list[str]) -> str:
    lines = ["# Restores the Claude home files replaced by this install. Generated by tools/install_claude.py.",
             "# Files the install added (not in the snapshot) are moved aside as <name>.replaced-by-restore-<time>.",
             "$ErrorActionPreference = 'Stop'", f"$home_ = {_ps(home)}", f"$snap = {_ps(snap)}",
             "$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'",
             "$cur = Join-Path $home_ 'settings.json'; $old = Join-Path $snap 'settings.json'",
             "if (Test-Path -LiteralPath $old -PathType Leaf) { Copy-Item -LiteralPath $old -Destination $cur -Force }",
             "elseif (Test-Path -LiteralPath $cur -PathType Leaf) { Move-Item -LiteralPath $cur -Destination \"${cur}.replaced-by-restore-${stamp}\" }",
             "$cur = Join-Path $home_ 'CLAUDE.md'; $old = Join-Path $snap 'CLAUDE.md'",
             "if (Test-Path -LiteralPath $old -PathType Leaf) { Copy-Item -LiteralPath $old -Destination $cur -Force }",
             "elseif (Test-Path -LiteralPath $cur -PathType Leaf) { Move-Item -LiteralPath $cur -Destination \"${cur}.replaced-by-restore-${stamp}\" }"]
    for name in hook_files:
        lines += [f"$f = {_ps(name)}",
                  "$cur = Join-Path (Join-Path $home_ 'hooks') $f; $old = Join-Path (Join-Path $snap 'hooks') $f",
                  "if (Test-Path -LiteralPath $old -PathType Leaf) { Copy-Item -LiteralPath $old -Destination $cur -Force }",
                  "elseif (Test-Path -LiteralPath $cur) { Move-Item -LiteralPath $cur -Destination \"${cur}.replaced-by-restore-${stamp}\" }"]
    for name in payload_files:
        lines += [f"$rel = {_ps(name)}",
                  "$cur = Join-Path $home_ $rel; $old = Join-Path $snap $rel",
                  "$parent = Split-Path -Parent $cur; if (-not (Test-Path -LiteralPath $parent)) { New-Item -ItemType Directory -Path $parent -Force | Out-Null }",
                  "if (Test-Path -LiteralPath $old -PathType Leaf) { Copy-Item -LiteralPath $old -Destination $cur -Force }",
                  "elseif (Test-Path -LiteralPath $cur -PathType Leaf) { Move-Item -LiteralPath $cur -Destination \"${cur}.replaced-by-restore-${stamp}\" }"]
    lines.append("Write-Output 'restored'")
    return "\n".join(lines) + "\n"


def install(home: Path, snap: Path, source: Path) -> int:
    try:
        with _install_lock(home):
            return _install_locked(home, snap, source)
    except TimeoutError as e:
        print(f"install stopped before any change: {e}")
        return 1
    except OSError as e:
        print(f"install stopped on a filesystem error ({e}); inspect {snap} for a restore script before retrying")
        return 1


def _install_locked(home: Path, snap: Path, source: Path) -> int:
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
    if snap.exists():
        print(f"install stopped: snapshot folder {snap} already exists; use a new one")
        return 1
    settings_path = home / "settings.json"
    try:  # everything that can fail on content fails before the first write
        new_cfg = _check_hooks(json.loads(new_path.read_text(encoding="utf-8-sig")), "built settings.hooks.json")
        if not new_cfg.get("hooks"):
            raise ValueError("built settings.hooks.json has no hooks")
        settings = json.loads(settings_path.read_text(encoding="utf-8-sig")) if settings_path.is_file() else {}
        _check_hooks(settings, "existing settings.json")
        files = sorted(p.name for p in src_hooks.iterdir() if p.is_file() and p.suffix in (".py", ".json"))
        missing = []
        for cmd in _commands(new_cfg["hooks"]):
            for name in HOOK_FILE_RE.findall(cmd):
                if name not in files and not (home / "hooks" / name).is_file():
                    missing.append(name)
        if missing:
            raise ValueError("the new set calls hook files that are not in the build: " + ", ".join(sorted(set(missing))))
        payloads = [(p, rel) for p, rel in agent_files] + [(p, rel) for p, rel in skill_files]
        bad_destinations = _payload_destination_errors(home, payloads)
        if bad_destinations:
            raise ValueError("Claude home agent/skill destinations are not writable files: " + ", ".join(bad_destinations))
        merged_hooks, kept_foreign, dropped_cmds = _merge_hooks(new_cfg["hooks"], settings.get("hooks") or {}, home)
    except (ValueError, OSError) as e:
        print(f"install stopped before any change: {e}")
        return 1
    old_cmds = _commands(settings.get("hooks") or {})
    payload_names = [rel.as_posix() for _, rel in payloads]
    snapshot_created = False
    try:
        snap.mkdir(parents=True)
        snapshot_created = True
        if settings_path.is_file():
            shutil.copy2(settings_path, snap / "settings.json")
        if (home / "CLAUDE.md").is_file():
            shutil.copy2(home / "CLAUDE.md", snap / "CLAUDE.md")
        (snap / "hooks").mkdir()
        for name in files:
            p = home / "hooks" / name
            if p.is_file():
                shutil.copy2(p, snap / "hooks" / name)
        for name in payload_names:
            p = home / Path(name)
            if p.is_file():
                backup = snap / Path(name)
                backup.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(p, backup)
        (snap / "restore.ps1").write_text(restore_script(home, snap, files, payload_names),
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
    tmp = home / "settings.json.tmp"
    try:
        (home / "hooks").mkdir(exist_ok=True)
        for name in files:
            _copy_file(src_hooks / name, home / "hooks" / name)
        for src, rel in agent_files:
            _copy_file(src, home / rel)
        for src, rel in skill_files:
            _copy_file(src, home / rel)
        if (source / "CLAUDE.md").is_file():  # the core rules (harness/rules/CORE.md); before S13 only Codex got them
            _copy_file(source / "CLAUDE.md", home / "CLAUDE.md")
        merged = {**settings, "hooks": merged_hooks}
        if "statusLine" not in settings and "agents_statusline.py" in files:  # S7-T6: never overwrite the operator's own
            py = Path(sys.executable).as_posix()
            merged["statusLine"] = {"type": "command", "command": f'"{py}" -s -X utf8 "{(home / "hooks" / "agents_statusline.py").as_posix()}"'}
        tmp.write_text(json.dumps(merged, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
        _tick()
        for attempt in range(8):  # Windows may refuse the replace for a moment (antivirus, indexer)
            try:
                os.replace(tmp, settings_path)
                break
            except PermissionError:
                if attempt == 7:
                    raise
                time.sleep(0.2)
    except BaseException as e:
        try:
            tmp.unlink()
        except OSError:
            pass
        print(f"install FAILED half-way ({type(e).__name__}: {e})\n  run {snap / 'restore.ps1'} to go back")
        return 1
    retired = sorted({n for c in dropped_cmds for n in HOOK_FILE_RE.findall(c)} -  # kept foreign hooks are still called
                     {n for c in _commands(new_cfg['hooks']) for n in HOOK_FILE_RE.findall(c)})
    n_new = sum(len(g["hooks"]) for v in new_cfg["hooks"].values() for g in v)
    print(f"installed into {home}: {len(agent_files)} agents, {len({rel.parts[1] for _, rel in skill_files})} skills, "
          f"settings.json hooks replaced ({len(old_cmds)} old entries -> {n_new} new), "
          f"{len(kept_foreign)} foreign hooks kept, "
          f"{len(files)} hook files copied" + (", CLAUDE.md replaced." if (source / "CLAUDE.md").is_file() else "."))
    print(f"snapshot and restore script: {snap}")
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
    return install(a.home.resolve(), a.snapshot.resolve(), a.source.resolve())


if __name__ == "__main__":
    sys.exit(main())
