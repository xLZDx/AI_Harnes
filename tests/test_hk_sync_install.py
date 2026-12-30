"""HK-SYNC.1 criterion 6 and HK-SYNC.2 / HK-SYNC.3: the built rules size, the installers and the installed-state check.

A copy of tools/ and harness/ in a temporary folder is built once, the real installers put it into temporary homes, and
the audit compares these homes with that build. No real home is read or written."""
import hashlib
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

_spec = importlib.util.spec_from_file_location("hv2", Path(__file__).resolve().parent / "hv2.py")
h = importlib.util.module_from_spec(_spec)
sys.modules["hv2"] = h
_spec.loader.exec_module(h)

IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc", "*.hkc")
PYTHON = Path(h.PY).as_posix()  # the interpreter the built hooks name: it has to exist on the machine that runs this


def _copy_source(dst):
    for name in ("tools", "harness"):
        shutil.copytree(h.SRC / name, dst / name, ignore=IGNORE)


def _built():
    """<folder> with tools/, harness/ and out/, built once per run with the command of criterion 1.6."""
    whole = h.TMP / "st-sync-build"
    if not whole.is_dir():
        made = h.fresh("sb")
        _copy_source(made)
        r = h.run([h.PY, str(made / "tools" / "build.py"), "--python", PYTHON], made)
        assert r.rc == 0, r.all
        try:
            made.rename(whole)
        except OSError:
            if not whole.is_dir():
                whole = made
    return whole


def _dropped():
    m = json.loads((h.SRC / "harness" / "manifest.json").read_text(encoding="utf-8"))
    return m["dropped_agents"][0], m["dropped_skills"][0]


def _w(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _listing(root):
    return {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else "dir"
            for p in sorted(root.rglob("*"))}


def _install(client, home, snap):
    build = _built()
    r = h.run([h.PY, "-I", str(build / "tools" / f"install_{client}.py"), "--home", str(home / f".{client}"),
               "--snapshot", str(snap), "--source", str(build / "out" / client)], build)
    assert r.rc == 0, r.all
    return r


def _claude_home(home):
    _w(home / ".claude" / "settings.json", "{}")


def _codex_home(home):
    _w(home / ".codex" / "config.toml", "[features]\nhooks = true\n")


# ---- HK-SYNC.1 criterion 6 ------------------------------------------------

def test_antigravity_rules_build_is_under_24000_bytes():
    size = (_built() / "out" / "antigravity" / ".agents" / "rules" / "harness.md").stat().st_size
    assert 1000 < size < 24000, size


# ---- HK-SYNC.2 ------------------------------------------------------------

def test_claude_install_copies_every_command_and_keeps_the_replaced_one():
    home, snap = h.fresh("sync_h"), h.fresh("sync_s") / "snap"
    _claude_home(home)
    dst = home / ".claude"
    _w(dst / "commands" / "next.md", "old next\n")
    _w(dst / "commands" / "my-command.md", "mine\n")
    _install("claude", home, snap)
    built = sorted((_built() / "out" / "claude" / "commands").glob("*.md"))
    assert {p.name for p in built} >= {"next.md", "ship.md", "verify.md"}, built
    for p in built:
        assert (dst / "commands" / p.name).read_bytes() == p.read_bytes(), p.name
    assert (snap / "commands" / "next.md").read_bytes() == b"old next\n"
    assert (dst / "commands" / "my-command.md").read_bytes() == b"mine\n"


def _operator_files(dst, ext):
    """Own items the build does not ship, and one dropped agent and skill of the manifest."""
    agent, skill = _dropped()
    own = {f"agents/my-own.{ext}": "own agent\n", "skills/my-own-skill/SKILL.md": "own skill\n",
           "skills/my-own-skill/ref/data.txt": "own data\n"}
    gone = {f"agents/{agent}.{ext}": "dropped agent\n", f"skills/{skill}/SKILL.md": "dropped skill\n",
            f"skills/{skill}/ref/x.txt": "dropped ref\n"}
    for rel, text in {**own, **gone}.items():
        _w(dst / rel, text)
    return own, gone


def _check_moved(dst, snap, own, gone, moved_root):
    for rel, text in own.items():
        assert (dst / rel).read_bytes() == text.encode(), ("own file changed or gone", rel)
    for rel, text in gone.items():
        assert not (dst / rel).exists(), ("dropped item still installed", rel)
        assert (moved_root / rel).read_bytes() == text.encode(), ("dropped item not kept in the snapshot", rel)
    assert not (dst / "skills" / _dropped()[1]).exists()


def test_claude_install_moves_dropped_items_to_the_snapshot_and_keeps_own_ones():
    home, snap = h.fresh("sync_h"), h.fresh("sync_s") / "snap"
    _claude_home(home)
    own, gone = _operator_files(home / ".claude", "md")
    _w(home / ".claude" / "commands" / "my-command.md", "mine\n")
    own["commands/my-command.md"] = "mine\n"
    _install("claude", home, snap)
    _check_moved(home / ".claude", snap, own, gone, snap)


def test_codex_install_moves_only_dropped_items_and_keeps_own_ones():
    home, snap = h.fresh("sync_h"), h.fresh("sync_s") / "snap"
    _codex_home(home)
    own, gone = _operator_files(home / ".codex", "toml")
    _w(home / ".codex" / "prompts" / "my-prompt.md", "mine\n")
    own["prompts/my-prompt.md"] = "mine\n"
    _install("codex", home, snap)
    _check_moved(home / ".codex", snap, own, gone, snap / "moved-out")


# ---- HK-SYNC.3 ------------------------------------------------------------

def _all_clients():
    """All four clients installed from the build into one temporary home, once per run."""
    whole = h.TMP / "st-sync-home"
    if not whole.is_dir():
        build = _built()
        home, work = h.fresh("sm"), h.fresh("sw")
        _claude_home(home)
        _codex_home(home)
        _install("claude", home, work / "claude")
        _install("codex", home, work / "codex")
        r = h.run([h.PY, str(build / "tools" / "build.py"), "--cline-home", str(home / ".cline")], build)
        assert r.rc == 0, r.all
        (work / "root").mkdir()
        r = h.run([h.PY, str(build / "tools" / "build.py"), "--antigravity-root", str(work / "root"), "--backup",
                   str(work / "ag"), "--python", PYTHON], build,
                  {"USERPROFILE": str(home), "HOME": str(home)})
        assert r.rc == 0, r.all
        assert (home / ".gemini" / "config" / "hooks.json").is_file(), "antigravity did not install into the temp home"
        try:
            home.rename(whole)
        except OSError:
            if not whole.is_dir():
                whole = home
    return whole


def _home():
    """A private copy; the Antigravity hooks.json names the folder it was installed into, so it is rewritten."""
    src = _all_clients()
    dst = h.fresh("sc")
    shutil.copytree(src, dst, dirs_exist_ok=True)
    hooks = dst / ".gemini" / "config" / "hooks.json"
    text = hooks.read_text(encoding="utf-8")
    recorded = set(re.findall(r'([A-Za-z]:/[^"\\ ]+?)/\.gemini/config/', text))
    assert len(recorded) == 1, ("the Antigravity registration names another layout", recorded)
    old = recorded.pop() + "/.gemini/"
    hooks.write_text(text.replace(old, dst.as_posix() + "/.gemini/"), encoding="utf-8", newline="\n")
    skills = hooks.with_name("skills.json")  # HK-V1: the audit compares its folder with the one hooks.json runs
    registered = skills.read_text(encoding="utf-8")
    assert old in registered, ("skills.json names another layout", registered)
    skills.write_text(registered.replace(old, dst.as_posix() + "/.gemini/"), encoding="utf-8", newline="\n")
    return dst, hooks


def _audit(home, *extra):
    build = _built()
    return h.run([h.PY, "-I", str(build / "tools" / "audit_projects.py"), "--clients", "--build", str(build / "out"),
                  "--home", str(home), *extra], build)


def _counts(out):
    """{client: (status, {group: (source, same, differs, missing)})} read from the printed text."""
    result, client = {}, None
    for line in out.splitlines():
        m = re.match(r"(claude|codex|cline|antigravity): (\w+)$", line)
        if m:
            client = m.group(1)
            result[client] = (m.group(2), {})
        m = re.match(r"  ([\w-]+): source (\d+), same (\d+), differs (\d+), missing (\d+)", line)
        if m:
            result[client][1][m.group(1)] = tuple(map(int, m.groups()[1:]))
    return result


GROUPS = {"claude": {"hooks", "agents", "skills", "commands", "rules"},
          "codex": {"hooks", "agents", "skills", "prompts", "rules"},
          "antigravity": {"hooks", "skills", "rules"},
          "cline": {"skills", "rules"}}


def _ag_active(home):
    text = (home / ".gemini" / "config" / "hooks.json").read_text(encoding="utf-8").replace("\\\\", "/").replace("\\", "/")
    rel = re.search(r"harness-v2-antigravity-versions/v-[\w.-]+(?=/antigravity_adapter\.py)", text).group(0)
    return home / ".gemini" / "config" / rel


def test_fresh_installs_of_all_four_clients_are_current_and_the_audit_changes_no_file():
    home, _ = _home()
    build = _built() / "out"
    before = _listing(home), _listing(build)
    r = _audit(home)
    assert (_listing(home), _listing(build)) == before, "the audit changed a file"
    got = _counts(r.out)
    assert r.rc == 0, r.all
    assert set(got) == set(GROUPS), r.out
    for client, (status, groups) in got.items():
        assert status == "current" and set(groups) == GROUPS[client], (client, status, groups)
        for name, (source, same, differs, missing) in groups.items():
            assert source > 0 and same == source and differs == 0 and missing == 0, (client, name, groups[name])


def _first(folder, pattern="*"):
    return sorted(p for p in folder.glob(pattern) if p.is_file() and "__pycache__" not in p.parts)[0]


def test_every_group_of_every_client_reports_a_changed_and_a_removed_file():
    home, _ = _home()
    c, x, l, ag = home / ".claude", home / ".codex", home / ".cline", _ag_active(home)
    out = _built() / "out"
    built = lambda root, pattern: [p.relative_to(root) for p in sorted(root.glob(pattern))
                                   if p.is_file() and "__pycache__" not in p.parts]
    change = {("claude", "hooks"): c / "hooks" / built(out / "claude" / "hooks", "*.py")[0],
              ("claude", "agents"): c / "agents" / built(out / "claude" / "agents", "*.md")[0],
              ("claude", "skills"): c / "skills" / built(out / "claude" / "skills", "*/SKILL.md")[0],
              ("claude", "commands"): c / "commands" / built(out / "claude" / "commands", "*.md")[0],
              ("claude", "rules"): c / "CLAUDE.md",
              ("codex", "hooks"): x / "hooks" / built(out / "codex" / "hooks", "*.py")[0],
              ("codex", "agents"): x / "agents" / built(out / "codex" / "agents", "*.toml")[0],
              ("codex", "skills"): x / "skills" / built(out / "codex" / "skills", "*/SKILL.md")[0],
              ("codex", "prompts"): x / "prompts" / built(out / "codex" / "prompts", "*.md")[0],
              ("codex", "rules"): x / "AGENTS.md",
              ("cline", "skills"): l / "skills" / built(out / "cline" / "skills", "*/SKILL.md")[0],
              ("cline", "rules"): l / "rules" / "harness-v2.md",
              ("antigravity", "hooks"): ag / "antigravity_adapter.py",
              ("antigravity", "skills"): ag / "skills" / built(out / "antigravity" / ".agents" / "skills", "*/SKILL.md")[0],
              ("antigravity", "rules"): ag / "CORE.md"}
    for path in change.values():
        assert path.is_file(), path
        with open(path, "ab") as f:
            f.write(b"\n")  # one byte is a difference
    before = _listing(home)
    r = _audit(home)
    assert r.rc == 1, r.all
    got = _counts(r.out)
    for client, group in change:
        source, same, differs, missing = got[client][1][group]
        assert (differs, missing, same) == (1, 0, source - 1), (client, group, got[client][1][group])
        assert got[client][0] == "stale", client
    assert _listing(home) == before, "the audit changed a file"
    for path in change.values():
        path.unlink()
    r = _audit(home)
    assert r.rc == 1, r.all
    got = _counts(r.out)
    for client, group in change:
        source, same, differs, missing = got[client][1][group]
        assert (differs, missing, same) == (0, 1, source - 1), (client, group, got[client][1][group])


def test_one_stale_file_alone_gives_exit_1():
    home, _ = _home()
    (home / ".claude" / "commands" / "ship.md").write_text("old\n", encoding="utf-8")
    r = _audit(home)
    assert r.rc == 1, r.all
    assert [c for c, (s, _) in _counts(r.out).items() if s == "stale"] == ["claude"], r.out


def test_further_rule_copies_are_listed_as_equal_or_differs():
    home, _ = _home()
    ag = _ag_active(home)
    config = home / ".gemini" / "config"
    plugin = config / "plugins" / "harness-v2" / "rules" / "AGENTS.md"
    legacy = config / "harness-v2-antigravity" / "CORE.md"
    for copy in (plugin, legacy):
        copy.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ag / "CORE.md", copy)
    r = _audit(home)
    assert r.rc == 0, r.all
    for copy in (plugin, legacy):
        line = [l for l in r.out.splitlines() if str(copy) in l]
        assert len(line) == 1 and "copy equal" in line[0], (copy, r.out)
    for copy in (plugin, legacy):
        copy.write_text("older rules\n", encoding="utf-8")
        before = _listing(home)
        r = _audit(home)
        assert r.rc == 1, r.all
        line = [l for l in r.out.splitlines() if str(copy) in l]
        assert len(line) == 1 and "copy differs" in line[0], (copy, r.out)
        assert _listing(home) == before
        shutil.copyfile(ag / "CORE.md", copy)


def test_a_missing_client_folder_is_absent_not_an_error():
    home, _ = _home()
    shutil.rmtree(home / ".cline")
    shutil.rmtree(home / ".gemini")
    r = _audit(home)
    got = _counts(r.out)
    assert r.rc == 0, r.all
    assert got["cline"] == ("absent", {}) and got["antigravity"] == ("absent", {}), r.out
    assert got["claude"][0] == got["codex"][0] == "current", r.out
    assert not (home / ".cline").exists() and not (home / ".gemini").exists()
    empty = h.fresh("sync_empty")
    r = _audit(empty)
    assert r.rc == 0 and [s for s, _ in _counts(r.out).values()] == ["absent"] * 4, r.all
    assert not list(empty.iterdir()), "the audit created something in an empty home"


# ---- round 4: A1-A4 hook registrations, I1-I2 installer output --------

def _reg(out):
    """{client: (source, same, missing)} of the `registration:` lines."""
    result, client = {}, None
    for line in out.splitlines():
        m = re.match(r"(claude|codex|cline|antigravity): (\w+)$", line)
        if m:
            client = m.group(1)
        m = re.match(r"  registration: source (\d+), same (\d+), missing (\d+)$", line)
        if m:
            result[client] = tuple(map(int, m.groups()))
    return result


def _audit_readonly(home):
    build = _built() / "out"
    before = _listing(home), _listing(build)
    r = _audit(home)
    assert (_listing(home), _listing(build)) == before, "the audit changed a file"
    return r


REG_FILES = {"claude": ".claude/settings.json", "codex": ".codex/hooks.json"}


def test_a1_every_hook_client_reports_a_complete_registration():
    home, _ = _home()
    r = _audit_readonly(home)
    got = _reg(r.out)
    assert r.rc == 0, r.all
    assert set(got) == {"claude", "codex", "antigravity"}, r.out
    for client, (source, same, missing) in got.items():
        assert source > 0 and same == source and missing == 0, (client, got[client])


def _edit_json(path, change):
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    change(data)
    path.write_text(json.dumps(data, indent=1), encoding="utf-8")


def _drop_one_entry(cfg):
    for groups in cfg["hooks"].values():
        for group in groups:
            if group.get("hooks"):
                del group["hooks"][0]
                return
    raise AssertionError("no hook entry installed")


def test_a2_one_removed_registration_entry_is_missing_1_and_exit_1():
    for client, rel in REG_FILES.items():
        home, _ = _home()
        _edit_json(home / rel, _drop_one_entry)
        r = _audit_readonly(home)
        assert r.rc == 1, (client, r.all)
        source, same, missing = _reg(r.out)[client]
        assert (missing, same) == (1, source - 1), (client, _reg(r.out))
        status = _counts(r.out)
        assert [c for c, (s, _) in status.items() if s == "stale"] == [client], r.out


def test_a2_a_removed_antigravity_registration_entry_is_missing_and_exit_1():
    home, hooks = _home()

    def drop(cfg):
        for table in cfg.values():
            for event, groups in table.items() if isinstance(table, dict) else ():
                if isinstance(groups, list) and len(groups) > 1:
                    del groups[-1]
                    return
        for table in cfg.values():
            for groups in table.values() if isinstance(table, dict) else ():
                if isinstance(groups, list) and groups and groups[0].get("hooks"):
                    del groups[0]["hooks"][0]
                    return
        raise AssertionError("no antigravity entry")

    _edit_json(hooks, drop)
    r = _audit_readonly(home)
    assert r.rc == 1 and _reg(r.out)["antigravity"][2] >= 1, r.all
    assert _counts(r.out)["antigravity"][0] == "stale", r.out


def test_a2_an_installed_registration_file_that_is_not_json_is_stale():
    for client, rel in {**REG_FILES, "antigravity": ".gemini/config/hooks.json"}.items():
        home, _ = _home()
        (home / rel).write_text("{ not json", encoding="utf-8")
        r = _audit_readonly(home)
        assert r.rc == 1 and "Traceback" not in r.all, (client, r.all)
        assert _counts(r.out)[client][0] == "stale", (client, r.out)


def test_a2_the_operators_own_extra_entry_does_not_fail():
    home, _ = _home()
    mine = {"matcher": "Bash", "hooks": [{"type": "command", "command": "python my_own_hook.py"}]}
    for rel in REG_FILES.values():
        _edit_json(home / rel, lambda c: c["hooks"].setdefault("PreToolUse", []).append(mine))
    r = _audit_readonly(home)
    assert r.rc == 0, r.all
    for client in REG_FILES:
        source, same, missing = _reg(r.out)[client]
        assert same == source and missing == 0, (client, r.out)


def test_a3_a_home_that_does_not_exist_is_exit_2_with_a_message():
    gone = h.fresh("sync_nohome") / "nowhere"
    r = _audit(gone)
    assert r.rc == 2 and str(gone) in r.err and "Traceback" not in r.all, r.all
    assert not gone.exists()
    home = h.fresh("sync_bare_home")
    (home / "notes.txt").write_text("x", encoding="utf-8")
    r = _audit_readonly(home)
    assert r.rc == 0 and [s for s, _ in _counts(r.out).values()] == ["absent"] * 4, r.all


def test_i1_codex_reports_each_moved_item_and_moves_a_read_only_agent():
    home, snap = h.fresh("sync_h"), h.fresh("sync_s") / "snap"
    _codex_home(home)
    agent, skill = _dropped()
    own, gone = _operator_files(home / ".codex", "toml")
    locked = home / ".codex" / "agents" / f"{agent}.toml"
    os.chmod(locked, stat.S_IREAD)
    os.chmod(home / ".codex" / "skills" / skill / "ref" / "x.txt", stat.S_IREAD)
    r = _install("codex", home, snap)
    lines = r.out.splitlines()
    for name in (f"agents/{agent}.toml", f"skills/{skill}"):
        assert [l for l in lines if l.endswith(name) and "moved into the snapshot" in l], (name, r.out)
    assert not [l for l in lines if "my-own" in l and "moved" in l], r.out
    assert not locked.exists()
    _check_moved(home / ".codex", snap, own, gone, snap / "moved-out")


def test_i2_claude_removes_and_reports_a_dropped_skill_of_empty_folders_only():
    home, snap = h.fresh("sync_h"), h.fresh("sync_s") / "snap"
    _claude_home(home)
    skill = _dropped()[1]
    skills = home / ".claude" / "skills"
    (skills / skill / "ref" / "deep").mkdir(parents=True)
    (skills / skill / "other").mkdir()
    (skills / "my-empty-skill" / "ref").mkdir(parents=True)
    r = _install("claude", home, snap)
    assert not (skills / skill).exists(), "the dropped folder is still there"
    assert [l for l in r.out.splitlines() if l.endswith(f"skills/{skill}") and "removed" in l], r.out
    assert (skills / "my-empty-skill" / "ref").is_dir(), "an own empty folder was removed"
    assert "my-empty-skill" not in r.out, r.out


# ---- round 5: b09d176 disableAllHooks, a link inside a dropped skill -----

def test_r5_disable_all_hooks_makes_an_intact_claude_registration_stale():
    home, _ = _home()
    _edit_json(home / ".claude" / "settings.json", lambda c: c.__setitem__("disableAllHooks", True))
    r = _audit_readonly(home)
    source, same, missing = _reg(r.out)["claude"]
    assert r.rc == 1 and source > 0 and (same, missing) == (0, source), (r.rc, r.all)
    assert [c for c, (s, _) in _counts(r.out).items() if s == "stale"] == ["claude"], r.out
    assert "disableAllHooks" in r.all, r.all
    _edit_json(home / ".claude" / "settings.json", lambda c: c.__setitem__("disableAllHooks", False))
    r = _audit_readonly(home)
    assert r.rc == 0 and _reg(r.out)["claude"] == (source, source, 0), r.all


def _link(target, link):
    """A directory symlink, or without the privilege a junction; None when the machine allows neither."""
    try:
        os.symlink(target, link, target_is_directory=True)
        return "symlink"
    except OSError as e:
        first = e
    r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True, text=True)
    if r.returncode == 0:
        return "junction"
    print(f"SKIP: no symlink ({first}) and no junction ({r.stderr.strip()})")
    return None


def test_r5_codex_leaves_a_dropped_skill_that_holds_a_link_and_reports_it():
    for depth in ("top", "nested"):
        home, snap = h.fresh("sync_h"), h.fresh("sync_s") / "snap"
        _codex_home(home)
        skill = _dropped()[1]
        folder = home / ".codex" / "skills" / skill
        _w(folder / "SKILL.md", "dropped skill\n")
        outside = h.fresh("sync_outside")
        _w(outside / "keep.txt", "operator data\n")
        parent = folder if depth == "top" else folder / "ref" / "deep"
        parent.mkdir(parents=True, exist_ok=True)
        if _link(outside, parent / "linked") is None:
            return
        r = _install("codex", home, snap)
        assert (folder / "SKILL.md").is_file() and (parent / "linked" / "keep.txt").is_file(), (depth, r.all)
        assert (outside / "keep.txt").read_text(encoding="utf-8") == "operator data\n"
        assert not (snap / "moved-out" / "skills" / skill).exists(), (depth, "moved")
        lines = [l for l in r.out.splitlines() if f"skills/{skill}" in l]
        assert lines and not [l for l in lines if "moved into the snapshot" in l], (depth, r.out)
        os.rmdir(parent / "linked")  # removes the link only


if __name__ == "__main__":
    sys.exit(h.run_all(globals(), workers=6))
