"""Install the built Codex harness (out/codex) into a Codex home, with a full snapshot and a restore script.

  python tools/build.py --python <interpreter>                   # builds out/codex
  python tools/install_codex.py --home ~/.codex --snapshot <new folder>

What it does (nothing is deleted without a copy in the snapshot folder):
  AGENTS.md, config.toml, hooks.json, agents/, skills/, prompts/, hooks/  -> copied to <snapshot> first, with restore.ps1
  AGENTS.md, agents/*.toml, skills/<name>, prompts/*.md, hooks/*          -> overwritten from out/codex
  agents and skills listed as dropped in harness/manifest.json           -> moved to <snapshot>/moved-out/
      (any other agent or skill the harness does not ship is the operator's own and stays in place)
  hooks.json                                                              -> merged: entries running a script the
      harness replaces are dropped, every other entry (for example a SessionEnd hook) is kept, harness entries added
It never edits config.toml and never writes a hook trust hash: Codex runs new or changed hooks only after the
operator approves them (CLI: /hooks or the startup screen "Hooks need review"; app: Settings -> Hooks or "Review hooks"). Before touching anything it checks: the snapshot folder does not exist,
out/codex is complete, harness/manifest.json is readable, hooks.json (old and new) has the expected shape and the merge works, and config.toml has
`hooks = true` under [features]. restore.ps1 does not restore config.toml (the install never changes it, and Codex
may have changed it since: trust state).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ITEMS = ("AGENTS.md", "config.toml", "hooks.json", "agents", "skills", "prompts", "hooks")
RESTORE_ITEMS = tuple(i for i in ITEMS if i != "config.toml")
SCRIPT_RE = re.compile(r"[\w.-]+\.py\b")


def _rm_readonly(func, path, _exc):
    os.chmod(path, stat.S_IWRITE)
    func(path)


_FAIL_AFTER = None  # test seam: raise OSError after the n-th write step (set from HARNESS_INSTALL_FAIL_AFTER in install())
_STEPS = 0


def _tick() -> None:
    """Count one write step (a copied file, then the written hooks.json.tmp); fail on the n-th if the seam is set."""
    global _STEPS
    _STEPS += 1
    if _FAIL_AFTER is not None and _STEPS == _FAIL_AFTER:
        raise OSError(f"simulated failure after write step {_STEPS} (HARNESS_INSTALL_FAIL_AFTER)")


def _copy_file(src: Path, dst: Path) -> None:
    if dst.exists():
        os.chmod(dst, stat.S_IWRITE)
    shutil.copy2(src, dst)
    _tick()


def _move_out(src: Path, dst: Path) -> None:
    """Copy into the snapshot (which may be on another drive), then remove the original, read-only files included."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.is_dir():
        shutil.copytree(src, dst, symlinks=True)
        shutil.rmtree(src, onexc=_rm_readonly)
    else:
        shutil.copy2(src, dst)
        os.chmod(src, stat.S_IWRITE)
        src.unlink()


def _copy_tree(src: Path, dst: Path) -> None:
    dst.mkdir(parents=True, exist_ok=True)
    for p in src.iterdir():
        if p.is_dir():
            if p.name == "__pycache__":
                continue
            _copy_tree(p, dst / p.name)
        else:
            _copy_file(p, dst / p.name)


def _scripts(h: dict) -> set[str]:
    return set(SCRIPT_RE.findall(str(h.get("command", "")) + " " + str(h.get("commandWindows", ""))))


def _check_shape(cfg: object, what: str) -> dict:
    if not isinstance(cfg, dict) or not isinstance(cfg.get("hooks", {}), dict):
        raise ValueError(f"{what}: top level and 'hooks' must be objects")
    for ev, groups in cfg.get("hooks", {}).items():
        if not isinstance(groups, list) or not all(isinstance(g, dict) and isinstance(g.get("hooks", []), list)
                                                   and all(isinstance(h, dict) for h in g.get("hooks", []))
                                                   for g in groups):
            raise ValueError(f"{what}: hooks.{ev} must be a list of groups with a list of hook objects")
    return cfg


def replaced_scripts(new: dict) -> set[str]:
    return set().union(*(_scripts(h) for v in new.get("hooks", {}).values() for g in v for h in g.get("hooks", [])), set())


def merge_hooks(old: dict, new: dict) -> dict:
    """Keep old entries that run a script the new file does not replace; append the new entries."""
    old, new = _check_shape(old, "existing hooks.json"), _check_shape(new, "built hooks.json")
    if "hooks" not in new:
        raise ValueError("built hooks.json has no 'hooks'")
    replaced = set().union(*(_scripts(h) for v in new["hooks"].values() for g in v for h in g.get("hooks", [])), set())
    out: dict[str, list] = {}
    for event, groups in (old.get("hooks") or {}).items():
        for g in groups:
            kept = [h for h in g.get("hooks", []) if not (_scripts(h) & replaced)]
            if kept:
                out.setdefault(event, []).append({**{k: v for k, v in g.items() if k != "hooks"}, "hooks": kept})
    for event, groups in new["hooks"].items():
        out.setdefault(event, []).extend(groups)
    return {**{k: v for k, v in old.items() if k != "hooks"}, **{k: v for k, v in new.items() if k != "hooks"},
            "hooks": out}


def _features_hooks_on(config: str) -> bool:
    m = re.search(r"^\[features\][ \t]*(?:#.*)?\r?\n((?:(?!\[).*\r?\n?)*)", config, re.M)
    return bool(m and re.search(r"^\s*hooks\s*=\s*true\b", m.group(1), re.M))


def _ps(s: object) -> str:
    return "'" + str(s).replace("'", "''") + "'"


def restore_script(home: Path, snap: Path) -> str:
    lines = ["# Restores the Codex home items from this snapshot (the main settings file is left alone). Generated by tools/install_codex.py.",
             "# Items the install replaced are kept next to the restored ones as <item>.replaced-by-restore-<time>.",
             "$ErrorActionPreference = 'Stop'", f"$home_ = {_ps(home)}", f"$snap = {_ps(snap)}",
             "$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'"]
    for it in RESTORE_ITEMS:
        lines += [f"$item = {_ps(it)}",
                  "$cur = Join-Path $home_ $item; $old = Join-Path $snap $item",
                  "if (Test-Path -LiteralPath $cur) { Move-Item -LiteralPath $cur -Destination \"$cur.replaced-by-restore-$stamp\" }",
                  "if (Test-Path -LiteralPath $old) { Copy-Item -LiteralPath $old -Destination $cur -Recurse }"]
    lines.append("Write-Output 'restored'")
    return "\n".join(lines) + "\n"


def _skill_conflicts(source: Path, home: Path) -> list[str]:
    """Places where writing the shipped skills, agents, prompts and hooks file by file would leave the home through a
    link or hit a file where a folder belongs (or the reverse)."""
    bad = []
    for src in (q for sub in ("skills", "agents", "prompts", "hooks") if (source / sub).is_dir()
                for q in (source / sub, *(source / sub).rglob("*"))):
        if "__pycache__" in src.parts:
            continue
        dst = home / src.relative_to(source)
        if dst.is_symlink() or dst.is_junction():
            bad.append(f"{dst} is a link")
        elif dst.exists() and dst.is_dir() != src.is_dir():
            bad.append(f"{dst} is a {'folder' if dst.is_dir() else 'file'}")
    for dst in (home / n for n in ("AGENTS.md", "hooks.json", "hooks.json.tmp")):  # written whole: plain files only
        if dst.is_symlink() or dst.is_junction():
            bad.append(f"{dst} is a link")
        elif dst.exists() and not dst.is_file():
            bad.append(f"{dst} is not a plain file")
    return bad


def _holds_link(path: Path) -> bool:
    """A link, or a folder with a link or junction anywhere inside. A folder that cannot be listed raises."""
    def stop(error: OSError):
        raise error
    if path.is_symlink() or path.is_junction() or not path.is_dir():
        return path.is_symlink() or path.is_junction()
    return any((Path(folder) / n).is_symlink() or (Path(folder) / n).is_junction()
               for folder, dirs, names in os.walk(path, onerror=stop) for n in (*dirs, *names))


def _bad_names(manifest: dict) -> list[str]:
    """Dropped entries that are not one plain file or folder name: they would point outside agents/ or skills/."""
    return [repr(n) for key in ("dropped_agents", "dropped_skills") for n in manifest.get(key, [])
            if not isinstance(n, str) or not re.fullmatch(r"[A-Za-z0-9][\w.-]*", n)]


def _complete(source: Path) -> list[str]:
    bad = []
    for name, ok in (("AGENTS.md", (source / "AGENTS.md").is_file()),
                     ("agents/*.toml", any((source / "agents").glob("*.toml"))),
                     ("skills/*/SKILL.md", any((source / "skills").glob("*/SKILL.md"))),
                     ("prompts/*.md", any((source / "prompts").glob("*.md"))),
                     ("hooks/*.py", any((source / "hooks").glob("*.py"))),
                     ("hooks.json", (source / "hooks.json").is_file())):
        if not ok:
            bad.append(name)
    return bad


def install(home: Path, snap: Path, source: Path) -> int:
    if not source.is_dir() or _complete(source):
        print("install stopped, build output incomplete (run tools/build.py first): "
              + (", ".join(_complete(source)) if source.is_dir() else f"{source} missing"))
        return 1
    if snap.exists():
        print(f"install stopped: snapshot folder {snap} already exists; use a new one "
              "(after a failed install the FIRST snapshot is the one to restore from)")
        return 1
    cfg_path = home / "config.toml"
    if not cfg_path.is_file() or not _features_hooks_on(cfg_path.read_text(encoding="utf-8-sig")):
        print(f"install stopped: {cfg_path} must contain `hooks = true` under [features] (not edited by this tool)")
        return 1
    try:  # pre-flight: everything that can fail on content fails before the first write
        new_cfg = json.loads((source / "hooks.json").read_text(encoding="utf-8-sig"))
        hp = home / "hooks.json"
        old_cfg = json.loads(hp.read_text(encoding="utf-8-sig")) if hp.is_file() else {"hooks": {}}
        merged = merge_hooks(old_cfg, new_cfg)
        manifest = json.loads((ROOT / "harness" / "manifest.json").read_text(encoding="utf-8-sig"))
        if _bad_names(manifest):
            raise ValueError("harness/manifest.json: not a plain name: " + ", ".join(_bad_names(manifest)))
        if _skill_conflicts(source, home):
            raise ValueError("; ".join(_skill_conflicts(source, home)))
        linked_skills = {n for n in manifest.get("dropped_skills", []) if _holds_link(home / "skills" / n)}
    except (ValueError, OSError) as e:
        print(f"install stopped before any change: {e}")
        return 1
    try:
        snap.mkdir(parents=True)
        (snap / "restore.ps1").write_text(restore_script(home, snap), encoding="utf-8-sig", newline="\n")
        for it in ITEMS:  # the snapshot is complete before the first write
            p = home / it
            if p.is_dir():
                shutil.copytree(p, snap / it)
            elif p.is_file():
                shutil.copy2(p, snap / it)
    except OSError as e:
        shutil.rmtree(snap, onexc=_rm_readonly, ignore_errors=True)
        print(f"install stopped, the snapshot could not be written ({e}); nothing was changed")
        return 1
    global _FAIL_AFTER, _STEPS
    _STEPS = 0
    env_n = os.environ.get("HARNESS_INSTALL_FAIL_AFTER", "").strip()
    if env_n.isdigit():
        _FAIL_AFTER = int(env_n)
    moved, linked = [], []
    try:
        _copy_file(source / "AGENTS.md", home / "AGENTS.md")
        (home / "agents").mkdir(exist_ok=True)
        ship = {p.name for p in (source / "agents").glob("*.toml")}
        dropped_agents = set(manifest.get("dropped_agents", []))
        for p in sorted((home / "agents").glob("*.toml")):
            if p.stem in dropped_agents and p.name not in ship:
                if p.is_symlink() or p.is_junction() or not p.is_file():  # only a plain file is an agent
                    linked.append(f"agents/{p.name}")
                    continue
                _move_out(p, snap / "moved-out" / "agents" / p.name)
                moved.append(f"agents/{p.name}")
        for p in (source / "agents").glob("*.toml"):
            _copy_file(p, home / "agents" / p.name)
        (home / "skills").mkdir(exist_ok=True)
        for d in (source / "skills").iterdir():
            if d.is_dir():  # file by file: the operator's own files inside a shipped skill folder stay
                _copy_tree(d, home / "skills" / d.name)
        for name in manifest.get("dropped_skills", []):
            p = home / "skills" / name
            if (source / "skills" / name).exists():
                continue
            if name in linked_skills or _holds_link(p):  # asked again right before the move
                linked.append(f"skills/{name}")  # a link, or a folder with a link inside: left in place
            elif p.exists() and not p.is_dir():
                linked.append(f"skills/{name}")  # a file where the dropped folder was: the operator's
            elif p.is_dir():
                _move_out(p, snap / "moved-out" / "skills" / name)
                moved.append(f"skills/{name}")
        (home / "prompts").mkdir(exist_ok=True)
        for p in (source / "prompts").glob("*.md"):
            _copy_file(p, home / "prompts" / p.name)
        _copy_tree(source / "hooks", home / "hooks")
        tmp = home / "hooks.json.tmp"
        tmp.write_text(json.dumps(merged, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
        _tick()
        for attempt in range(8):  # Windows may refuse the replace for a moment (antivirus, indexer)
            try:
                os.replace(tmp, home / "hooks.json")
                break
            except PermissionError:
                if attempt == 7:
                    raise
                time.sleep(0.2)
    except BaseException as e:  # any failure after the first write (also Ctrl+C): say how to go back
        try:
            (home / "hooks.json.tmp").unlink()
        except OSError:
            pass
        print(f"install FAILED half-way ({type(e).__name__}: {e})\n  the Codex home is mixed; run {snap / 'restore.ps1'} "
              "to go back (config.toml was not touched)")
        return 1
    skills_dir = home / "skills"
    extra_skills = sorted(p.name for p in skills_dir.iterdir()
                          if p.is_dir() and not p.name.startswith(".") and not (source / "skills" / p.name).is_dir()) \
        if skills_dir.is_dir() else []
    n_hooks = sum(len(g["hooks"]) for v in merged["hooks"].values() for g in v)
    print(f"installed into {home}: {len(ship)} agents, {len(list((source / 'skills').iterdir()))} skills, "
          f"{len(list((source / 'prompts').glob('*.md')))} prompts, hooks.json with {n_hooks} hook entries.")
    print(f"snapshot and restore script: {snap}")
    for name in moved:
        print(f"moved into the snapshot (dropped from the harness): {name}")
    for name in linked:
        print(f"dropped from the harness but left in place (not a plain file, or a link or holds one): {name}")
    old_hooks = (old_cfg.get("hooks") or {})
    dropped = [f"{ev}: {h.get('command') or h.get('commandWindows')}" for ev, gs in old_hooks.items() for g in gs
               for h in g.get("hooks", []) if _scripts(h) & replaced_scripts(new_cfg)]
    if dropped:
        print(f"old hook entries replaced by harness entries ({len(dropped)}; matched by script file name):")
        for d in dropped:
            print("  - " + d[:160])
    if extra_skills:
        print("skills in the Codex home that the harness does not ship (left alone): " + ", ".join(extra_skills))
    print('NEXT: open a NEW Codex session (AGENTS.md and hooks are read at session start, a running session keeps the old ones), '
          'then review the hooks: in the Codex CLI type /hooks (or choose "Trust all and continue" on the startup screen '
          '"Hooks need review"); in the Codex app use Settings -> Hooks or the "Review hooks" button. '
          "This tool never writes trust hashes.")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--home", type=Path, default=Path.home() / ".codex")
    ap.add_argument("--snapshot", type=Path, required=True)
    ap.add_argument("--source", type=Path, default=ROOT / "out" / "codex")
    a = ap.parse_args(argv)
    return install(a.home.resolve(), a.snapshot.resolve(), a.source.resolve())


if __name__ == "__main__":
    sys.exit(main())

