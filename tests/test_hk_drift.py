"""HK-V1: `audit_projects.py --drift` over every file tools/build.py installs into a project, and the installed clients.

Projects are made by the real `build.py --install-project`, clients by the real installers, both from a copy of tools/
and harness/ in a temporary folder. Roots and homes are temporary; no real home or project is read or written."""
import contextlib
import ctypes
import importlib.util
import shutil
import sys
from pathlib import Path

_spec = importlib.util.spec_from_file_location("sync_install", Path(__file__).resolve().parent / "test_hk_sync_install.py")
s = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(s)
h = s.h


def _drift(root, home, build=None):
    built = s._built()
    return h.run([h.PY, "-I", str(built / "tools" / "audit_projects.py"), "--drift", "--root", str(root),
                  "--build", str(build or built / "out"), "--home", str(home)], built)


def _installed(root, name):
    p = h.new_repo(root / name)
    built = s._built()
    r = h.run([h.PY, str(built / "tools" / "build.py"), "--install-project", str(p)], built)
    assert r.rc == 0, r.all
    return p


def _project(name="proj"):
    root = h.fresh("dr")
    return root, _installed(root, name)


def _files(project):
    """What the real installer put under .harness-tools, as posix names."""
    t = project / ".harness-tools"
    return sorted(p.relative_to(t).as_posix() for p in t.rglob("*") if p.is_file() and "__pycache__" not in p.parts)


def _change(path):
    path.write_bytes(path.read_bytes() + b"\n# drifted\n")


def _says(out, project, kind):
    """The names after `kind` ("stale"/"missing") in the line of `project`."""
    line = next(ln for ln in out.splitlines() if ln.startswith(project + ": "))
    for part in line[len(project) + 2:].split("; "):
        if part.startswith(kind + " "):
            return set(part[len(kind) + 1:].split(", "))
    return set()


def _listing(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() if p.is_file() else None for p in sorted(root.rglob("*"))}


# ---- no difference --------------------------------------------------------

def test_fresh_project_and_fresh_clients_print_nothing_and_exit_0():
    root, _ = _project()
    home, _hooks = s._home()
    r = _drift(root, home)
    assert (r.rc, r.out) == (0, ""), r.all


def test_empty_root_and_home_without_clients_exit_0():
    r = _drift(h.fresh("dr"), h.fresh("dh"))
    assert (r.rc, r.out) == (0, ""), r.all


# ---- project files --------------------------------------------------------

def test_every_installed_file_is_named_when_changed():
    root, p = _project()
    names = _files(p)
    assert {"ledger.py", "_lessons.py", "secret_policy.py", "report/report.css", "report/copy.js",
            "harness/routing.json", "githooks/pre-push"} <= set(names)
    for n in names:
        _change(p / ".harness-tools" / n)
    r = _drift(root, h.fresh("dh"))
    assert r.rc == 1, r.all
    assert _says(r.out, "proj", "stale") == set(names), r.out


def test_every_installed_file_is_named_when_removed():
    root, p = _project()
    names = _files(p)
    for n in names:
        (p / ".harness-tools" / n).unlink()
    r = _drift(root, h.fresh("dh"))
    assert r.rc == 1, r.all
    assert _says(r.out, "proj", "missing") == set(names), r.out


def test_one_changed_report_asset_alone_exits_1():
    root, p = _project()
    _change(p / ".harness-tools" / "report" / "filter.js")
    r = _drift(root, h.fresh("dh"))
    assert (r.rc, r.out.splitlines()) == (1, ["proj: stale report/filter.js"]), r.all


def _one_changed(rel):
    root, p = _project()
    assert rel in _files(p), "the installer does not install this file"
    _change(p / ".harness-tools" / rel)
    r = _drift(root, h.fresh("dh"))
    assert r.rc == 1 and rel in r.out, (rel, r.rc, r.all)


def test_changed_installed_routing_json_is_reported():
    _one_changed("harness/routing.json")


def test_changed_installed_manifest_json_is_reported():
    _one_changed("harness/manifest.json")


def test_changed_installed_pre_commit_hook_is_reported():
    _one_changed("githooks/pre-commit")


def test_changed_installed_post_commit_hook_is_reported():
    _one_changed("githooks/post-commit")


def test_changed_installed_pre_push_hook_is_reported():
    _one_changed("githooks/pre-push")


def test_changed_installed_post_merge_hook_is_reported():
    _one_changed("githooks/post-merge")


# ---- only what differs ----------------------------------------------------

def test_only_the_differing_project_and_client_are_printed_with_file_names():
    root, _ = _project("clean")
    bad = _installed(root, "drifted")
    _change(bad / ".harness-tools" / "report.py")
    home, _hooks = s._home()
    command = sorted((home / ".claude" / "commands").glob("*.md"))[0]
    _change(command)
    r = _drift(root, home)
    assert r.rc == 1, r.all
    lines = r.out.splitlines()
    assert [ln.split(":", 1)[0] for ln in lines] == ["drifted", "claude"], r.out
    assert lines[0] == "drifted: stale report.py", r.out
    assert f"differs commands/{command.name}" in lines[1], r.out


def test_client_drift_alone_exits_1_and_names_the_missing_file():
    root, _ = _project()
    home, _hooks = s._home()
    prompt = sorted((home / ".codex" / "prompts").glob("*.md"))[0]
    prompt.unlink()
    r = _drift(root, home)
    assert r.rc == 1, r.all
    assert [ln.split(":", 1)[0] for ln in r.out.splitlines()] == ["codex"], r.out
    assert f"missing prompts/{prompt.name}" in r.out, r.out


def test_drift_writes_nothing():
    root, p = _project()
    _change(p / ".harness-tools" / "usage.py")
    home, _hooks = s._home()
    before = _listing(root), _listing(home)
    assert _drift(root, home).rc == 1
    assert (_listing(root), _listing(home)) == before


def test_antigravity_skills_registered_for_another_version_is_reported():
    home, _hooks = s._home()
    skills = home / ".gemini" / "config" / "skills.json"
    text = skills.read_text(encoding="utf-8")
    assert "harness-v2-antigravity-versions/v-" in text.replace("\\\\", "/"), text
    skills.write_text(text.replace("antigravity-versions", "antigravity-versions-old"), encoding="utf-8")
    r = _drift(h.fresh("dr"), home)
    assert r.rc == 1 and [ln.split(":", 1)[0] for ln in r.out.splitlines()] == ["antigravity"], r.all
    assert "skills.json" in r.out, r.out


# ---- cannot be read: exit 2 -----------------------------------------------

def _unreadable(r):
    assert r.rc == 2 and r.out == "" and "audit_projects:" in r.err and "Traceback" not in r.err, (r.rc, r.all)


def test_absent_build_output_exits_2():
    root, _ = _project()
    home, _hooks = s._home()
    _unreadable(_drift(root, home, build=h.fresh("nobuild")))


def test_broken_built_hook_registration_exits_2():
    root, _ = _project()
    home, _hooks = s._home()
    build = h.fresh("badbuild") / "out"
    shutil.copytree(s._built() / "out", build)
    (build / "claude" / "settings.hooks.json").write_text("{not json", encoding="utf-8")
    _unreadable(_drift(root, home, build=build))


def test_root_that_does_not_exist_or_is_a_file_exits_2():
    base = h.fresh("dr")
    (base / "file").write_text("x", encoding="utf-8")
    for root in (base / "nowhere", base / "file"):
        _unreadable(_drift(root, h.fresh("dh")))


def test_home_that_does_not_exist_exits_2():
    root, _ = _project()
    _unreadable(_drift(root, h.fresh("dh") / "nowhere"))


@contextlib.contextmanager
def _locked(path):
    """Open with no sharing: the file exists, but no other process can read it (Windows)."""
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateFileW.restype = ctypes.c_void_p
    handle = k.CreateFileW(str(path), 0x80000000, 0, None, 3, 0, None)
    assert handle and handle != ctypes.c_void_p(-1).value, ctypes.get_last_error()
    try:
        yield
    finally:
        k.CloseHandle(ctypes.c_void_p(handle))


def test_project_file_that_cannot_be_read_exits_2():
    root, p = _project()
    for rel in ("ledger.py", "report/report.css"):
        with _locked(p / ".harness-tools" / rel):
            _unreadable(_drift(root, h.fresh("dh")))


def test_installed_client_file_that_cannot_be_read_exits_2():
    home, _hooks = s._home()
    for path in (home / ".claude" / "settings.json", sorted((home / ".claude" / "commands").glob("*.md"))[0],
                 home / ".gemini" / "config" / "skills.json"):
        with _locked(path):
            _unreadable(_drift(h.fresh("dr"), home))


if __name__ == "__main__":
    sys.exit(h.run_all(globals(), workers=8))
