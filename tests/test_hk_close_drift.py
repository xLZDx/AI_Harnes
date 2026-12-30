"""HK-CLOSE-4 (backlog B205): the drift command cannot report a broken installation as intact.

"Each case gives exit 2 or a difference": unreadable paths, an incomplete build output, a project that lost both
markers, a duplicate Antigravity registration; --json and --project work or are refused. Projects and clients are
installed by the real installers into temporary folders; no real home or project is read or written."""
import contextlib
import ctypes
import importlib.util
import json
import os
import shutil
import sys
from pathlib import Path

_spec = importlib.util.spec_from_file_location("hk_drift_helpers", Path(__file__).resolve().parent / "test_hk_drift.py")
d = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(d)
s, h = d.s, d.h


def _audit(*args):
    built = s._built()
    return h.run([h.PY, "-I", str(built / "tools" / "audit_projects.py"), *map(str, args)], built)


def _cannot_read(r, *names):
    """Exit 2, nothing that could be taken for a result, and the message names the path."""
    assert r.rc == 2 and r.out == "" and "audit_projects:" in r.err and "Traceback" not in r.err, (r.rc, r.all)
    for name in names:
        assert name.lower() in r.err.lower(), (name, r.err)


def _dangling(link):
    """Turn `link` into a junction whose target is gone."""
    import _winapi
    target = h.fresh("gone")
    link.parent.mkdir(parents=True, exist_ok=True)
    _winapi.CreateJunction(str(target), str(link))
    target.rmdir()
    assert os.path.lexists(link) and not os.path.isdir(link)


@contextlib.contextmanager
def _locked_folder(path):
    """A folder held open with no sharing: it is there, but cannot be listed (Windows)."""
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateFileW.restype = ctypes.c_void_p
    handle = k.CreateFileW(str(path), 0x80000000, 0, None, 3, 0x02000000, None)  # backup semantics: a directory
    assert handle and handle != ctypes.c_void_p(-1).value, ctypes.get_last_error()
    try:
        try:
            os.listdir(path)
        except OSError:
            pass
        else:
            raise AssertionError(f"the lock does not stop a listing of {path}")
        yield
    finally:
        k.CloseHandle(ctypes.c_void_p(handle))


# ---- unreadable paths ---------------------------------------------------------------------------------------------

def test_b205_a_tools_folder_that_links_to_nothing_exits_2():
    root, p = d._project()
    shutil.rmtree(p / ".harness-tools")
    _dangling(p / ".harness-tools")
    _cannot_read(d._drift(root, h.fresh("dh")), ".harness-tools")


def test_b205_a_client_home_that_links_to_nothing_exits_2_and_is_not_read_as_absent():
    for folder in (".claude", ".codex", ".cline", ".gemini/config"):
        home = h.fresh("dh")
        _dangling(home / folder)
        _cannot_read(d._drift(h.fresh("dr"), home), Path(folder).name)
    home = h.fresh("dh")
    _dangling(home / ".claude")
    r = _audit("--clients", "--build", s._built() / "out", "--home", home)
    _cannot_read(r, ".claude")


def test_b205_a_client_folder_that_cannot_be_listed_exits_2():
    home, _hooks = s._home()
    for folder in (home / ".claude" / "skills", home / ".codex" / "prompts"):
        with _locked_folder(folder):
            _cannot_read(d._drift(h.fresh("dr"), home), folder.name)
    assert d._drift(h.fresh("dr"), home).rc == 0, "control: the same home is clean when it can be read"


def test_b205_a_client_path_that_is_a_file_is_not_read_as_absent():
    home = h.fresh("dh")
    (home / ".claude").write_text("x", encoding="utf-8")
    _cannot_read(d._drift(h.fresh("dr"), home), ".claude")


# ---- incomplete build output ---------------------------------------------------------------------------------------

def _short_build(change):
    build = h.fresh("short") / "out"
    shutil.copytree(s._built() / "out", build)
    change(build)
    return build


def _first(folder):
    return sorted(p for p in folder.rglob("*") if p.is_file())[0]


def _drop_hook_entry(path):
    def change(build):
        cfg = json.loads((build / path).read_text(encoding="utf-8"))
        hooks = cfg.get("hooks", cfg.get("harness-v2"))
        hooks["PreToolUse"] = hooks["PreToolUse"][1:]
        (build / path).write_text(json.dumps(cfg), encoding="utf-8")
    return change


AG = "antigravity/.agents"
SHORT = {
    "claude hook": lambda b: (b / "claude" / "hooks" / "evidence_guard.py").unlink(),
    "claude agent": lambda b: _first(b / "claude" / "agents").unlink(),
    "claude command": lambda b: _first(b / "claude" / "commands").unlink(),
    "claude skill file": lambda b: _first(b / "claude" / "skills").unlink(),
    "codex hook": lambda b: (b / "codex" / "hooks" / "evidence_guard.py").unlink(),
    "codex prompt": lambda b: _first(b / "codex" / "prompts").unlink(),
    "cline skill": lambda b: _first(b / "cline" / "skills").unlink(),
    "antigravity module": lambda b: (b / AG / "harness-hooks" / "rules_gate.py").unlink(),
    "claude registration": _drop_hook_entry("claude/settings.hooks.json"),
    "codex registration": _drop_hook_entry("codex/hooks.json"),
    "antigravity registration": _drop_hook_entry(AG + "/hooks.json"),
}


def test_b205_an_incomplete_build_output_exits_2():
    root, _ = d._project()
    home, _hooks = s._home()
    control = d._drift(root, home, build=_short_build(lambda b: None))
    assert (control.rc, control.out) == (0, ""), control.all
    wrong = []
    for name, change in SHORT.items():
        build = _short_build(change)
        for r in (d._drift(root, home, build=build), _audit("--clients", "--build", build, "--home", home)):
            if not (r.rc == 2 and r.out == "" and "build output incomplete" in r.err):
                wrong.append((name, r.rc, r.all[-300:]))
    assert not wrong, wrong


# ---- a project that lost both markers -----------------------------------------------------------------------------

def _strip_markers(project):
    shutil.rmtree(project / ".harness-tools")
    (project / ".harness" / "ledger.json").unlink()


def _reported_missing(r, name="proj"):
    assert r.rc == 1, (r.rc, r.all)
    assert "ledger.py" in d._says(r.out, name, "missing"), r.out


def test_b205_a_project_with_only_its_profile_left_is_audited():
    root, p = d._project()
    _strip_markers(p)
    assert h.git(p, "config", "--unset", "core.hooksPath").rc == 0
    (p / ".harness" / "profile.json").write_text("{}", encoding="utf-8")
    _reported_missing(d._drift(root, h.fresh("dh")))


def test_b205_a_project_with_only_its_hooks_path_left_is_audited():
    root, p = d._project()
    _strip_markers(p)
    shutil.rmtree(p / ".harness")
    assert h.git(p, "config", "--get", "core.hooksPath").rc == 0, "the installer sets core.hooksPath"
    _reported_missing(d._drift(root, h.fresh("dh")))


def test_b205_an_unreadable_git_config_of_a_stripped_project_exits_2():
    root, p = d._project()
    _strip_markers(p)
    shutil.rmtree(p / ".harness")
    with d._locked(p / ".git" / "config"):
        _cannot_read(d._drift(root, h.fresh("dh")), "proj")


def test_b205_folders_that_never_had_the_harness_are_not_reported():
    root = h.fresh("dr")
    (root / "notes").mkdir()
    h.new_repo(root / "plain")
    own = h.new_repo(root / "own-hooks")
    assert h.git(own, "config", "core.hooksPath", ".husky").rc == 0
    r = d._drift(root, h.fresh("dh"))
    assert (r.rc, r.out) == (0, ""), r.all


# ---- duplicate Antigravity registration ----------------------------------------------------------------------------

def _antigravity_differs(home, what):
    r = d._drift(h.fresh("dr"), home)
    assert r.rc == 1 and [ln.split(":", 1)[0] for ln in r.out.splitlines()] == ["antigravity"], (what, r.rc, r.all)
    c = s._audit(home)
    assert c.rc == 1 and "antigravity: stale" in c.out, (what, c.rc, c.all)


def _group(cfg):
    """The one hook group the real installer writes, with its name."""
    (name, group), = cfg.items()
    return name, group


def _edit_json(path, change):
    data = json.loads(path.read_text(encoding="utf-8"))
    change(data)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def test_b205_an_antigravity_hook_entry_registered_twice_is_a_difference():
    home, hooks = s._home()

    def twice(cfg):
        entries = _group(cfg)[1]["PreToolUse"]
        entries.append(json.loads(json.dumps(entries[0])))
    _edit_json(hooks, twice)
    _antigravity_differs(home, "same entry twice")


def test_b205_a_second_antigravity_group_of_the_adapter_is_a_difference():
    home, hooks = s._home()
    _edit_json(hooks, lambda cfg: cfg.update({"harness-old": _group(cfg)[1]}))
    _antigravity_differs(home, "second group")


def test_b205_the_antigravity_group_name_written_twice_is_a_difference():
    home, hooks = s._home()
    text = hooks.read_text(encoding="utf-8").strip()
    name, group = _group(json.loads(text))
    hooks.write_text(f"{text[:-1].rstrip()}, {json.dumps(name)}: {json.dumps(group)}}}", encoding="utf-8")
    assert json.loads(hooks.read_text(encoding="utf-8"))
    _antigravity_differs(home, "duplicate JSON name")


def test_b205_a_plugin_registering_the_antigravity_adapter_again_is_a_difference():
    home, hooks = s._home()
    plugin = home / ".gemini" / "config" / "plugins" / "old-harness" / "hooks.json"
    plugin.parent.mkdir(parents=True)
    shutil.copyfile(hooks, plugin)
    _antigravity_differs(home, "plugin registration")


def test_b205_an_antigravity_skills_folder_registered_twice_is_a_difference():
    home, hooks = s._home()

    def twice(cfg):
        ours = [e for e in cfg["entries"] if "harness-v2-antigravity" in e["path"]]
        cfg["entries"].append(dict(ours[0]))
    _edit_json(hooks.with_name("skills.json"), twice)
    _antigravity_differs(home, "skills.json twice")


# ---- --json and --project work or are refused -----------------------------------------------------------------------

def test_b205_drift_refuses_json_and_project():
    root, p = d._project()
    d._change(p / ".harness-tools" / "usage.py")
    home = h.fresh("dh")
    base = ("--drift", "--root", root, "--build", s._built() / "out", "--home", home)
    for extra, named in ((("--json",), "--json"), (("--project", "proj"), "--project"),
                         (("--project", "nothing"), "--project"), (("--json", "--project", "proj"), "--project")):
        r = _audit(*base, *extra)
        assert r.rc == 2 and r.out == "" and named in r.err, (extra, r.rc, r.all)
    assert _audit(*base).rc == 1, "control: without them the difference is reported"


def test_b205_clients_refuses_project_and_prints_json():
    home, _hooks = s._home()
    base = ("--clients", "--build", s._built() / "out", "--home", home)
    r = _audit(*base, "--project", "claude-home")
    assert r.rc == 2 and r.out == "" and "--project" in r.err, r.all
    r = _audit(*base, "--json")
    assert r.rc == 0 and set(json.loads(r.out)) == {"claude", "codex", "cline", "antigravity"}, r.all
    d._change(sorted((home / ".claude" / "commands").glob("*.md"))[0])
    r = _audit(*base, "--json")
    assert r.rc == 1 and json.loads(r.out)["claude"]["status"] == "stale", r.all


if __name__ == "__main__":
    pick = sys.argv[1] if len(sys.argv) > 1 else ""
    sys.exit(h.run_all({n: f for n, f in globals().items() if pick in n}, workers=8))
