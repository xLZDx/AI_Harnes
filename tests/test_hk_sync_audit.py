"""HK-SYNC.2 / HK-SYNC.3 after the sprint review: own files inside shipped Codex skills, refusals before any change, and
what the drift check compares. Expected values come from the task's acceptance list.

The build, the temporary homes and the audit runner are those of test_hk_sync_install.py. No real home is touched."""
import importlib.util
import json
import os
import shutil
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent


def _load(name, file):
    spec = importlib.util.spec_from_file_location(name, _HERE / file)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


S = _load("hk_sync_install", "test_hk_sync_install.py")
h = S.h


def _run_install(client, home, snap, build=None):
    """The installer of `build` without an assertion on its exit code."""
    build = build or S._built()
    return h.run([h.PY, "-I", str(build / "tools" / f"install_{client}.py"), "--home", str(home / f".{client}"),
                  "--snapshot", str(snap), "--source", str(build / "out" / client)], build)


def _new_home(client):
    home, snap = h.fresh("au_h"), h.fresh("au_s") / "snap"
    (S._claude_home if client == "claude" else S._codex_home)(home)
    return home, snap


def _skill_with_subfolder():
    """(skill, subfolder) of a shipped Codex skill that has both SKILL.md and a subfolder with files."""
    skills = S._built() / "out" / "codex" / "skills"
    for d in sorted(skills.iterdir()):
        subs = sorted(p for p in d.iterdir() if p.is_dir() and p.name != "__pycache__" and any(p.iterdir()))
        if (d / "SKILL.md").is_file() and subs:
            return d.name, subs[0].name
    raise AssertionError("no shipped skill with a subfolder in the build")


# ---- I1 -------------------------------------------------------------------

def test_i1_codex_install_keeps_own_files_inside_shipped_skills():
    home, snap = _new_home("codex")
    skill, sub = _skill_with_subfolder()
    built = S._built() / "out" / "codex" / "skills" / skill
    shipped_sub = sorted(p for p in (built / sub).rglob("*") if p.is_file() and "__pycache__" not in p.parts)[0]
    folder = home / ".codex" / "skills" / skill
    old = {"SKILL.md": "older shipped text\n", shipped_sub.relative_to(built).as_posix(): "older reference\n"}
    own = {"my-notes.txt": "mine\n", f"{sub}/my-ref.md": "mine too\n", "my-sub/deep/data.bin": "\x01own\x02"}
    for rel, text in {**old, **own}.items():
        S._w(folder / rel, text)
    for attempt in (snap, snap.parent / "again"):  # a second installation keeps them as well
        r = _run_install("codex", home, attempt)
        assert r.rc == 0, r.all
        for rel, text in own.items():
            assert (folder / rel).is_file(), ("own file removed", rel)
            assert (folder / rel).read_bytes() == text.encode(), ("own file changed", rel)
        for p in built.rglob("*"):
            if p.is_file() and "__pycache__" not in p.parts:
                assert (folder / p.relative_to(built)).read_bytes() == p.read_bytes(), ("shipped file", p)
    for rel, text in {**old, **own}.items():
        assert (snap / "skills" / skill / rel).read_bytes() == text.encode(), ("not in the first snapshot", rel)


# ---- I2 -------------------------------------------------------------------

def _previous_state(home):
    """Things an installation would change, so that "before any change" can be seen to fail."""
    agent, skill = S._dropped()
    for rel, text in {"AGENTS.md": "old rules\n", f"agents/{agent}.toml": "dropped\n",
                      f"skills/{skill}/SKILL.md": "dropped\n", "prompts/own.md": "mine\n"}.items():
        S._w(home / ".codex" / rel, text)


def _expect_refusal(client, home, snap, *needles, build=None):
    before = S._listing(home)
    r = _run_install(client, home, snap, build)
    assert r.rc == 1, r.all
    assert "Traceback" not in r.all and "stopped before any change" in r.all, r.all
    for needle in needles:
        assert needle in r.all, (needle, r.all)
    assert S._listing(home) == before, "the home was changed"
    assert not snap.exists(), "a snapshot folder was made"


def test_i2_codex_stops_for_a_folder_or_file_of_the_wrong_kind_in_a_shipped_skill():
    skill, sub = _skill_with_subfolder()
    for case, rel, is_dir, word in (("folder for a file", f"skills/{skill}/SKILL.md", True, "is a folder"),
                                    ("file for a subfolder", f"skills/{skill}/{sub}", False, "is a file"),
                                    ("file for the skill folder", f"skills/{skill}", False, "is a file")):
        home, snap = _new_home("codex")
        _previous_state(home)
        target = home / ".codex" / rel
        if is_dir:
            S._w(target / "inside.txt", "x\n")
        else:
            S._w(target, "x\n")
        _expect_refusal("codex", home, snap, str(target.resolve()) + " " + word)


def test_i2_codex_stops_for_a_linked_folder_inside_a_shipped_skill():
    skill, sub = _skill_with_subfolder()
    for rel in (f"skills/{skill}", f"skills/{skill}/{sub}"):
        home, snap = _new_home("codex")
        _previous_state(home)
        outside = h.fresh("au_outside")
        S._w(outside / "SKILL.md", "outside\n")
        link = home / ".codex" / rel
        link.parent.mkdir(parents=True, exist_ok=True)
        if S._link(outside, link) is None:
            raise h.Skip("neither a symlink nor a junction can be made")
        try:
            _expect_refusal("codex", home, snap, f"{link.parent.resolve() / link.name} is a link")
            assert S._listing(outside) == {"SKILL.md": S._listing(outside)["SKILL.md"]}
            assert (outside / "SKILL.md").read_bytes() == b"outside\n", "wrote through the link"
        finally:
            os.rmdir(link)


def test_i2_codex_stops_for_a_linked_file_inside_a_shipped_skill():
    skill, _ = _skill_with_subfolder()
    for exists in (True, False):  # a link to a file, and a link that points nowhere
        home, snap = _new_home("codex")
        _previous_state(home)
        outside = h.fresh("au_outside") / "target.md"
        if exists:
            S._w(outside, "outside\n")
        link = home / ".codex" / "skills" / skill / "SKILL.md"
        link.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.symlink(outside, link)
        except OSError as e:
            raise h.Skip(f"no privilege for a file symlink: {e}")
        before = os.readlink(link)
        r = _run_install("codex", home, snap)
        assert r.rc == 1 and "is a link" in r.all and not snap.exists(), r.all
        assert os.readlink(link) == before and outside.exists() == exists
        assert (home / ".codex" / "AGENTS.md").read_bytes() == b"old rules\n"
        assert not exists or outside.read_bytes() == b"outside\n"


# ---- I3 -------------------------------------------------------------------

BAD_NAMES = ["../x", "a/b", "", "C:x", "..", "a\\b", 5]


def test_i3_both_installers_refuse_a_dropped_name_that_is_not_one_plain_name():
    build = h.fresh("au_b")
    shutil.copytree(S._built(), build, dirs_exist_ok=True)
    manifest = build / "harness" / "manifest.json"
    good = json.loads(manifest.read_text(encoding="utf-8-sig"))
    homes = {}
    for client in ("claude", "codex"):
        home, snap = _new_home(client)
        S._w(home / f".{client}" / "agents" / ("x.md" if client == "claude" else "x.toml"), "own\n")
        S._w(home / "x" / "keep.txt", "outside the client folder\n")
        S._w(home / f".{client}" / "x" / "keep.txt", "outside skills and agents\n")
        homes[client] = home, snap
    for key in ("dropped_agents", "dropped_skills"):
        for name in BAD_NAMES:
            manifest.write_text(json.dumps({**good, key: [*good[key], name]}), encoding="utf-8")
            for client, (home, snap) in homes.items():
                try:
                    _expect_refusal(client, home, snap, "harness/manifest.json", "not a plain name", repr(name),
                                    build=build)
                except AssertionError as e:
                    raise AssertionError((client, key, name, str(e))) from e
    manifest.write_text(json.dumps(good), encoding="utf-8")  # control: the same copy with plain names installs
    for client, (home, snap) in homes.items():
        r = _run_install(client, home, snap, build)
        assert r.rc == 0, (client, r.all)


# ---- A1 / A2 --------------------------------------------------------------

REGS = {"claude": ".claude/settings.json", "codex": ".codex/hooks.json", "antigravity": ".gemini/config/hooks.json"}


def _entries(client, cfg):
    """(group, hook entry) of every command entry, in file order."""
    tables = list(cfg.values()) if client == "antigravity" else [cfg["hooks"]]
    found = []
    for table in tables:
        for groups in table.values() if isinstance(table, dict) else ():
            for group in groups if isinstance(groups, list) else ():
                if isinstance(group, dict):
                    found += [(group, x) for x in (group["hooks"] if "hooks" in group else [group])
                              if isinstance(x, dict) and isinstance(x.get("command"), str)]
    assert found, (client, "no hook entry installed")
    return found


def _lines(out, label):
    return [l for l in out.splitlines() if l.startswith(f"    {label}: ")]


def _only_stale(r, client):
    status = S._counts(r.out)
    assert r.rc == 1, (client, r.all)
    assert [c for c, (s, _) in status.items() if s == "stale"] == [client], (client, r.out)


def test_a1_a_changed_timeout_or_type_is_missing_and_stale():
    for client, rel in REGS.items():
        for field, value in (("timeout", 9999), ("type", "prompt")):
            home, _ = S._home()
            was = {}

            def change(cfg):
                entry = _entries(client, cfg)[0][1]
                was.update(entry)
                assert entry.get(field) != value
                entry[field] = value

            S._edit_json(home / rel, change)
            r = S._audit_readonly(home)
            _only_stale(r, client)
            source, same, missing = S._reg(r.out)[client]
            assert (missing, same) == (1, source - 1), (client, field, r.out)
            named = _lines(r.out, "missing")
            expected = f"(type {was.get('type')}, timeout {was.get('timeout')})"
            assert len(named) == 1 and named[0].endswith(expected), (client, field, expected, named)


def _twice(client, cfg, as_new_group):
    group, entry = _entries(client, cfg)[0]
    if client == "antigravity" and "hooks" not in group:  # a flat entry: repeated in its own list
        for table in cfg.values():
            for groups in table.values() if isinstance(table, dict) else ():
                if isinstance(groups, list) and group in groups:
                    groups.append(dict(entry))
                    return
    if not as_new_group:
        group["hooks"].append(dict(entry))
        return
    tables = list(cfg.values()) if client == "antigravity" else [cfg["hooks"]]
    for table in tables:
        for groups in table.values() if isinstance(table, dict) else ():
            if isinstance(groups, list) and group in groups:
                groups.append({**group, "hooks": [dict(entry)]})
                return


def test_a2_a_harness_entry_registered_twice_is_stale_and_named_repeated():
    for client, rel in REGS.items():
        for as_new_group in (False, True):
            home, _ = S._home()
            S._edit_json(home / rel, lambda c: _twice(client, c, as_new_group))
            r = S._audit_readonly(home)
            _only_stale(r, client)
            source, same, missing = S._reg(r.out)[client]
            assert (same, missing) == (source, 0), (client, r.out)
            assert len(_lines(r.out, "repeated")) == 1, (client, as_new_group, r.out)


def test_a2_the_operators_own_entry_twice_does_not_fail():
    home, _ = S._home()
    mine = {"type": "command", "command": "python my_own_hook.py", "timeout": 5}
    group = {"matcher": "Bash", "hooks": [dict(mine), dict(mine)]}
    for client in ("claude", "codex"):
        S._edit_json(home / REGS[client], lambda c: c["hooks"].setdefault("PreToolUse", []).extend([group, group]))
    S._edit_json(home / REGS["antigravity"],
                 lambda c: c.__setitem__("my-own-group", {"PreToolUse": [group, group]}))
    r = S._audit_readonly(home)
    assert r.rc == 0, r.all
    assert not _lines(r.out, "repeated") and not _lines(r.out, "missing"), r.out
    assert {s for s, _ in S._counts(r.out).values()} == {"current"}, r.out


# ---- A3 -------------------------------------------------------------------

def _replace_in_first(home, pick, new):
    """In the first Antigravity command that holds pick(tokens), replace that path by `new`."""
    done = {}

    def change(cfg):
        for _, entry in _entries("antigravity", cfg):
            tokens = [t.strip("\"'") for t in entry["command"].split()]
            old = pick(tokens)
            if old:
                entry["command"] = entry["command"].replace(old, new, 1)
                done["old"] = old
                return

    S._edit_json(home / REGS["antigravity"], change)
    assert done, "the installed Antigravity registration names no such path"
    return done["old"]


def _adapter(tokens):
    return next((t for t in tokens if t.endswith("/antigravity_adapter.py")), None)


def _rules_file(tokens):
    return next((b for a, b in zip(tokens, tokens[1:]) if a == "--rules-file"), None)


def test_a3_a_missing_or_outside_adapter_or_rules_path_is_stale_and_named():
    home, _ = S._home()
    r = S._audit_readonly(home)
    assert r.rc == 0 and S._counts(r.out)["antigravity"][0] == "current", r.all
    outside = h.fresh("au_out")
    S._w(outside / "antigravity_adapter.py", "# exists, outside config\n")
    S._w(outside / "CORE.md", "exists, outside config\n")
    config = home / ".gemini" / "config"
    cases = [("adapter missing", _adapter, (config / "harness-v2-gone" / "antigravity_adapter.py").as_posix()),
             ("adapter outside", _adapter, (outside / "antigravity_adapter.py").as_posix()),
             ("adapter climbs out", _adapter, config.as_posix() + "/../../antigravity_adapter.py"),
             ("rules missing", _rules_file, (config / "harness-v2-gone" / "CORE.md").as_posix()),
             ("rules outside", _rules_file, (outside / "CORE.md").as_posix())]
    S._w(home / "antigravity_adapter.py", "# exists, two levels up\n")
    for label, pick, new in cases:
        original = (home / REGS["antigravity"]).read_bytes()
        _replace_in_first(home, pick, new)
        r = S._audit_readonly(home)
        _only_stale(r, "antigravity")
        said = [l for l in r.out.splitlines() if "a registered hook points to" in l]
        assert len(said) == 1 and new in said[0] and "missing or outside" in said[0], (label, r.out)
        (home / REGS["antigravity"]).write_bytes(original)
    r = S._audit_readonly(home)
    assert r.rc == 0, r.all


def test_a3_a_correct_installation_in_a_home_with_a_space_stays_current():
    build = S._built()
    home = h.fresh("au sp") / "my home"
    root, backup = h.fresh("au root") / "my root", h.fresh("au_bk")
    home.mkdir()
    root.mkdir()
    r = h.run([h.PY, str(build / "tools" / "build.py"), "--antigravity-root", str(root), "--backup", str(backup / "b"),
               "--python", S.PYTHON], build, {"USERPROFILE": str(home), "HOME": str(home)})
    assert r.rc == 0, r.all
    r = S._audit_readonly(home)
    assert r.rc == 0 and S._counts(r.out)["antigravity"][0] == "current", r.all


def _antigravity_stale(r, *needles):
    _only_stale(r, "antigravity")
    said = [l for l in r.out.splitlines() if "a registered hook" in l]
    assert len(said) == 1 and all(n in said[0] for n in needles), (needles, r.out)


def _interpreter(tokens):
    return tokens[0] if _adapter(tokens) else None


def test_a3_an_antigravity_interpreter_that_does_not_exist_is_stale_and_named():
    home, _ = S._home()
    original = (home / REGS["antigravity"]).read_bytes()
    for new in ((h.fresh("au_py") / "python.exe").as_posix(), "no-such-python-hk"):
        _replace_in_first(home, _interpreter, new)
        r = S._audit_readonly(home)
        _antigravity_stale(r, f"a registered hook starts {new}, which is not there")
        (home / REGS["antigravity"]).write_bytes(original)
    r = S._audit_readonly(home)
    assert r.rc == 0, r.all


def test_a3_a_rules_file_that_exists_but_is_not_beside_the_adapter_is_stale_and_named():
    home, _ = S._home()
    elsewhere = home / ".gemini" / "config" / "elsewhere" / "CORE.md"
    S._w(elsewhere, "exists, inside config, not beside the adapter\n")
    _replace_in_first(home, _rules_file, elsewhere.as_posix())
    r = S._audit_readonly(home)
    _antigravity_stale(r, elsewhere.as_posix(), "not the rules file beside its adapter")


def test_a2_a_harness_call_registered_again_with_another_timeout_is_stale_and_named_repeated():
    for client, rel in REGS.items():
        for as_new_group in (False, True):
            home, _ = S._home()

            def change(cfg):
                before = [e for _, e in _entries(client, cfg)]  # several events may hold equal entries
                _twice(client, cfg, as_new_group)
                added = [e for _, e in _entries(client, cfg) if not any(e is b for b in before)]
                assert len(added) == 1, (client, as_new_group, added)
                added[0]["timeout"] = 9999

            S._edit_json(home / rel, change)
            r = S._audit_readonly(home)
            _only_stale(r, client)
            source, same, missing = S._reg(r.out)[client]
            assert (same, missing) == (source, 0), (client, as_new_group, r.out)
            assert len(_lines(r.out, "repeated")) == 1, (client, as_new_group, r.out)


# ---- I4: the skills folder itself and the dropped skills, before the first change --

def _rules_only(home):
    """A previous state with nothing under skills/, so that skills/ itself can be a file or a junction."""
    S._w(home / ".codex" / "AGENTS.md", "old rules\n")
    S._w(home / ".codex" / "prompts" / "own.md", "mine\n")


def test_i4_codex_stops_before_any_change_when_the_skills_folder_is_a_file():
    home, snap = _new_home("codex")
    _rules_only(home)
    S._w(home / ".codex" / "skills", "not a folder\n")
    _expect_refusal("codex", home, snap, str((home / ".codex" / "skills").resolve()) + " is a file")


def test_i4_codex_stops_before_any_change_when_the_skills_folder_is_a_junction():
    home, snap = _new_home("codex")
    _rules_only(home)
    outside = h.fresh("au_outside")
    S._w(outside / S._dropped()[1] / "SKILL.md", "dropped, outside\n")
    link = home / ".codex" / "skills"
    if S._link(outside, link) is None:
        raise h.Skip("neither a symlink nor a junction can be made")
    try:
        before = S._listing(outside)
        _expect_refusal("codex", home, snap, f"{link.parent.resolve() / link.name} is a link")
        assert S._listing(outside) == before, "wrote or moved through the link"
    finally:
        os.rmdir(link)


def test_i4_codex_installs_normally_when_no_dropped_skill_exists():
    for own in (False, True):  # no skills folder at all, and one with only the operator's own skill
        home, snap = _new_home("codex")
        if own:
            S._w(home / ".codex" / "skills" / "my-own-skill" / "SKILL.md", "own\n")
        r = _run_install("codex", home, snap)
        assert r.rc == 0, (own, r.all)
        skill = _skill_with_subfolder()[0]
        assert (home / ".codex" / "skills" / skill / "SKILL.md").is_file(), (own, r.all)
        assert not (home / ".codex" / "skills" / S._dropped()[1]).exists()
        assert not (snap / "moved-out" / "skills").exists(), (own, r.all)
        if own:
            assert (home / ".codex" / "skills" / "my-own-skill" / "SKILL.md").read_bytes() == b"own\n"


# ---- only a plain file is a dropped agent; agents/ and prompts/ are checked first -------------------------

def test_i5_both_installers_leave_a_folder_named_like_a_dropped_agent():
    names = json.loads((S._built() / "harness" / "manifest.json").read_text(encoding="utf-8-sig"))["dropped_agents"]
    folder_name, file_name = names[0], names[1]
    for client, ext in (("claude", "md"), ("codex", "toml")):
        home, snap = _new_home(client)
        agents = home / f".{client}" / "agents"
        S._w(agents / f"{folder_name}.{ext}" / f"inside.{ext}", "mine, inside a folder\n")
        S._w(agents / f"{file_name}.{ext}", "dropped plain agent\n")  # control in the same run: this one moves
        before = S._listing(agents / f"{folder_name}.{ext}")
        r = _run_install(client, home, snap)
        assert r.rc == 0, (client, r.all)
        assert (agents / f"{folder_name}.{ext}").is_dir(), (client, "the folder is gone", r.all)
        assert S._listing(agents / f"{folder_name}.{ext}") == before, (client, "the folder changed", r.all)
        moved_root = snap if client == "claude" else snap / "moved-out"
        assert not (moved_root / "agents" / f"{folder_name}.{ext}").exists(), (client, "moved out", r.all)
        left = [x for x in r.out.splitlines() if x.startswith("dropped from the harness but left in place")]
        assert [x.rsplit(": ", 1)[1] for x in left] == [f"agents/{folder_name}.{ext}"], (client, r.out)
        assert f"moved into the snapshot (dropped from the harness): agents/{folder_name}" not in r.out, r.out
        assert not (agents / f"{file_name}.{ext}").exists(), (client, "plain dropped agent not moved", r.all)
        assert (moved_root / "agents" / f"{file_name}.{ext}").read_bytes() == b"dropped plain agent\n", client
        assert f"moved into the snapshot (dropped from the harness): agents/{file_name}.{ext}" in r.out, r.out


def test_i5_codex_stops_before_any_change_when_the_agents_folder_is_a_junction():
    home, snap = _new_home("codex")
    _rules_only(home)
    outside = h.fresh("au_outside")
    S._w(outside / f"{S._dropped()[0]}.toml", "dropped, outside\n")
    link = home / ".codex" / "agents"
    if S._link(outside, link) is None:
        raise h.Skip("neither a symlink nor a junction can be made")
    try:
        before = S._listing(outside)
        _expect_refusal("codex", home, snap, f"{link.parent.resolve() / link.name} is a link")
        assert S._listing(outside) == before, "wrote or moved through the link"
    finally:
        os.rmdir(link)


def test_i5_codex_stops_before_any_change_when_prompts_or_hooks_is_a_file():
    for name in ("prompts", "hooks"):
        home, snap = _new_home("codex")
        S._w(home / ".codex" / "AGENTS.md", "old rules\n")
        S._w(home / ".codex" / name, "not a folder\n")
        _expect_refusal("codex", home, snap, str((home / ".codex" / name).resolve()) + " is a file")


# ---- files written whole: AGENTS.md, hooks.json and hooks.json.tmp must be plain files --------------------

def _refuses_wrong_kind(name, kind, build=None):
    home, snap = _new_home("codex")
    if name != "AGENTS.md":
        S._w(home / ".codex" / "AGENTS.md", "old rules\n")  # an installation would overwrite it
    target = home / ".codex" / name
    if kind == "folder":
        S._w(target / "inside.txt", "mine\n")
        _expect_refusal("codex", home, snap, f"{target.parent.resolve() / name} is not a plain file", build=build)
        return
    outside = h.fresh("au_outside")
    S._w(outside / "keep.txt", "outside\n")
    if S._link(outside, target) is None:
        raise h.Skip("neither a symlink nor a junction can be made")
    try:
        before = S._listing(outside)
        _expect_refusal("codex", home, snap, f"{target.parent.resolve() / name} is a link", build=build)
        assert S._listing(outside) == before, "wrote or moved through the link"
    finally:
        if os.path.lexists(target):  # a broken installer may remove the link itself
            os.rmdir(target)


def test_i6_codex_stops_before_any_change_when_a_whole_file_is_a_folder_or_a_link():
    for name in ("AGENTS.md", "hooks.json", "hooks.json.tmp"):
        for kind in ("folder", "link"):
            try:
                _refuses_wrong_kind(name, kind)
            except AssertionError as e:
                raise AssertionError((name, kind, str(e))) from e


def test_i6_codex_leaves_a_plain_file_named_like_a_dropped_skill_and_reports_it():
    home, snap = _new_home("codex")
    skill = S._dropped()[1]
    path = home / ".codex" / "skills" / skill
    S._w(path, "mine, a plain file\n")
    r = _run_install("codex", home, snap)
    assert r.rc == 0, r.all
    assert path.is_file() and path.read_bytes() == b"mine, a plain file\n", r.all
    assert not (snap / "moved-out" / "skills" / skill).exists(), r.all
    left = [x for x in r.out.splitlines() if x.startswith("dropped from the harness but left in place")]
    assert [x.rsplit(": ", 1)[1] for x in left] == [f"skills/{skill}"], r.out
    assert f"moved into the snapshot (dropped from the harness): skills/{skill}" not in r.out, r.out


# ---- A4 -------------------------------------------------------------------

DROPPED_LINE = "  dropped from the harness but still installed: "


def _dropped_listed(out):
    found, client = {}, None
    for line in out.splitlines():
        head = line.split(":")[0]
        if head in ("claude", "codex", "cline", "antigravity"):
            client = head
        if line.startswith(DROPPED_LINE):
            found[client] = sorted(line[len(DROPPED_LINE):].split(", "))
    return found


def test_a4_a_dropped_item_still_installed_is_stale_until_the_installer_ran():
    agent, skill = S._dropped()
    for client, ext in (("claude", "md"), ("codex", "toml")):
        for items in ((f"agents/{agent}.{ext}",), (f"skills/{skill}",), (f"agents/{agent}.{ext}", f"skills/{skill}")):
            home, _ = S._home()
            dst = home / f".{client}"
            for item in items:
                S._w(dst / item / "SKILL.md" if item.startswith("skills/") else dst / item, "old\n")
            r = S._audit_readonly(home)
            _only_stale(r, client)
            assert _dropped_listed(r.out) == {client: sorted(items)}, (client, items, r.out)
            done = _run_install(client, home, h.fresh("au_s") / "snap")
            assert done.rc == 0, done.all
            r = S._audit_readonly(home)
            assert r.rc == 0 and not _dropped_listed(r.out), (client, items, r.all)
            assert S._counts(r.out)[client][0] == "current", r.out


def test_a4_own_agents_and_skills_with_other_names_never_fail():
    home, _ = S._home()
    agent, skill = S._dropped()
    for client, ext in (("claude", "md"), ("codex", "toml")):
        dst = home / f".{client}"
        for rel in (f"agents/my-own.{ext}", f"agents/{agent}-mine.{ext}", f"agents/{agent}.txt",
                    "skills/my-own-skill/SKILL.md", f"skills/{skill}-mine/SKILL.md"):
            S._w(dst / rel, "own\n")
    r = S._audit_readonly(home)
    assert r.rc == 0 and not _dropped_listed(r.out), r.all
    assert S._counts(r.out)["claude"][0] == S._counts(r.out)["codex"][0] == "current", r.out


if __name__ == "__main__":
    sys.exit(h.run_all(globals(), workers=6))
