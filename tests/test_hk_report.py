"""HK-REPORT-1: program report from the ledger when the plan has no sprint sections; an oversized catalog source is an error
on its own row; an unreadable ledger or plan writes and stages nothing. Temp git repos only; real repos and ~/.claude untouched.
Run: C:\\Python314\\python.exe -I tests/test_hk_report.py"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = "C:/Python314/python.exe"
REPORT = "reports/HookProj_PROGRAM_STATUS_LIVE.ru.html"
LIMIT = 2_000_000  # acceptance criterion 2
TOO_BIG = "файл больше допустимого размера"
PLAN_NOT_USED = "план не использован"
_TMPS = []
FAILS = []


def _tmp(prefix):
    d = Path(tempfile.mkdtemp(prefix=prefix))
    _TMPS.append(d)
    return d


_HOME = _tmp("hkr_home_")  # hooks and tools must never reach the real ~/.claude
ENV = dict(os.environ, HARNESS_PYTHON=PY, HOME=str(_HOME), USERPROFILE=str(_HOME))
ENV.pop("HARNESS_LEDGER", None)


def sh(args, cwd, check=True):
    r = subprocess.run(args, cwd=cwd, env=ENV, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if check and r.returncode != 0:
        raise AssertionError(f"{args} -> {r.returncode}: {r.stdout} {r.stderr}")
    return r


def git(repo, *a, check=True):
    return sh(["git", *a], repo, check)


def ledger_dict(sprints=None):
    if sprints is None:
        sprints = [{"id": "S1", "title": "S", "state": "open", "tasks": [
            {"id": "X-T1", "title": "LEDGER_TASK_TITLE", "state": "todo", "criteria": ["c"], "commits": []}]}]
    return {"version": 1, "project": "HookProj", "approval": None, "events": [], "sprints": sprints}


def write(d, rel, text):
    p = d / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(text if isinstance(text, bytes) else text.encode("utf-8"))
    return p


def write_ledger(d, data=None):
    write(d, ".harness/ledger.json", json.dumps(ledger_dict() if data is None else data))


def init(d):
    git(d, "init", "-q")
    git(d, "config", "user.name", "T")
    git(d, "config", "user.email", "t@example.invalid")
    git(d, "config", "commit.gpgsign", "false")
    git(d, "config", "core.autocrlf", "false")


def repo():
    d = _tmp("hkr_")
    init(d)
    write_ledger(d)
    return d


def installed():
    d = _tmp("hkr_")
    init(d)
    sh([PY, "-I", str(ROOT / "tools" / "build.py"), "--install-project", str(d), "--force"], ROOT)
    write_ledger(d)
    return d


def report(d, *args):
    return sh([PY, "-I", str(ROOT / "tools" / "report.py"), *args], d, check=False)


def tree(d):
    """Every file outside .git with its bytes."""
    return {p.relative_to(d).as_posix(): p.read_bytes() for p in sorted(d.rglob("*"))
            if p.is_file() and ".git" not in p.relative_to(d).parts}


def index(d):
    return git(d, "ls-files", "--stage").stdout


def staged(d):
    return git(d, "diff", "--cached", "--name-only").stdout.split()


PLAN_NO_SECTIONS = "---\nproject: HookProj\n---\n# Plan\n\nNotes only, no sprint sections.\n"
PLAN_ROADMAP_NO_PLACEMENTS = (PLAN_NO_SECTIONS + "\n## Roadmap\n| Sprint | Title | Status | Goal |\n|---|---|---|---|\n"
                              "| S01 | Five | NOT_STARTED | make it work |\n")
PLAN_ANNOUNCED = (PLAN_NO_SECTIONS + "\n## Roadmap\n| Sprint | Title | Status | Goal |\n|---|---|---|---|\n"
                  "| S01 | Five | NOT_STARTED | 5 task placements, task list not expanded here |\n")
PLAN_BAD_STATUS = ("---\nproject: HookProj\n---\n## Sprint S1 - a\n\n| Task | Title | Status |\n|---|---|---|\n"
                   "| P-1 | a | WHATEVER |\n")
PLAN_EMPTY_SECTION = "---\nproject: HookProj\n---\n## Sprint S1 - a\n\nNo table here.\n"


# ---------- criterion 1 ----------
def t_plan_without_sections_renders_from_ledger():
    for label, text in (("notes", PLAN_NO_SECTIONS), ("roadmap without placements", PLAN_ROADMAP_NO_PLACEMENTS),
                        ("empty file", "")):
        d = repo()
        write(d, "PROJECT_PLAN.md", text)
        r = report(d, "--stage")
        assert r.returncode == 0, (label, r.stdout, r.stderr)
        page = (d / REPORT).read_text(encoding="utf-8")
        assert "X-T1" in page and "LEDGER_TASK_TITLE" in page, label
        assert staged(d) == [REPORT], (label, staged(d))


def t_plan_without_sections_renders_without_stage():
    d = repo()
    write(d, "PROJECT_PLAN.md", PLAN_NO_SECTIONS)
    r = report(d)
    assert r.returncode == 0, r.stderr
    assert "LEDGER_TASK_TITLE" in (d / REPORT).read_text(encoding="utf-8")
    assert staged(d) == []


def t_plan_without_sections_is_said_on_the_page_and_stderr():
    for args in (("--stage",), ()):
        d = repo()
        write(d, "PROJECT_PLAN.md", PLAN_NO_SECTIONS)
        r = report(d, *args)
        assert r.returncode == 0, (args, r.stderr)
        assert "PROJECT_PLAN.md has no '## Sprint' sections" in r.stderr, (args, r.stderr)
        assert "only the ledger was used" in r.stderr, (args, r.stderr)
        assert PLAN_NOT_USED in (d / REPORT).read_text(encoding="utf-8"), args


def t_used_or_absent_plan_is_not_reported_as_unused():
    used = "---\nproject: HookProj\n---\n## Sprint S2 - a\n\n| Task | Title | Status |\n|---|---|---|\n| P-1 | a | NOT_STARTED |\n"
    for label, text in (("plan with sections", used), ("no plan file", None)):
        d = repo()
        if text is not None:
            write(d, "PROJECT_PLAN.md", text)
        r = report(d, "--stage")
        assert r.returncode == 0, (label, r.stderr)
        assert "only the ledger was used" not in r.stderr, (label, r.stderr)
        assert PLAN_NOT_USED not in (d / REPORT).read_text(encoding="utf-8"), label


def _assert_read_error(d, *args, label=""):
    before, idx = tree(d), index(d)
    r = report(d, *args)
    assert r.returncode == 1, (label, r.returncode, r.stdout, r.stderr)
    assert "not readable" in r.stderr, (label, r.stderr)
    assert "an existing one was left as it is" in r.stderr, (label, r.stderr)
    assert tree(d) == before, (label, sorted(set(tree(d)) ^ set(before)))
    assert index(d) == idx, (label, index(d))


def t_plan_without_sections_and_ledger_without_tasks_is_read_error():
    for label, data in (("no ledger file", "absent"), ("no sprints", ledger_dict([])),
                        ("sprint without tasks", ledger_dict([{"id": "S1", "title": "S", "state": "open", "tasks": []}]))):
        d = repo()
        if data == "absent":
            (d / ".harness" / "ledger.json").unlink()
        else:
            write_ledger(d, data)
        write(d, "PROJECT_PLAN.md", PLAN_NO_SECTIONS)
        _assert_read_error(d, "--stage", label=label)


def t_announced_placements_without_sections_is_read_error_even_with_ledger_tasks():
    d = repo()
    write(d, "PROJECT_PLAN.md", PLAN_ANNOUNCED)
    _assert_read_error(d, "--stage")


def t_sprint_section_with_no_tasks_stays_read_error():
    d = repo()
    write(d, "PROJECT_PLAN.md", PLAN_EMPTY_SECTION)
    _assert_read_error(d, "--stage")


PLAN_OPEN_FRONT_MATTER = ("---\nproject: HookProj\n# Plan\n\n## Sprint S2 - a\n\n| Task | Title | Status |\n|---|---|---|\n"
                          "| P-1 | a | NOT_STARTED |\n")


def t_unclosed_front_matter_is_read_error():
    for label, text in (("with sprint sections", PLAN_OPEN_FRONT_MATTER), ("without sections", "---\nproject: HookProj\n"),
                        ("only the opening line", "---\n")):
        for args in (("--stage",), ()):
            d = repo()
            write(d, "PROJECT_PLAN.md", text)
            _assert_read_error(d, *args, label=f"{label} {args}")
            assert "front matter" in report(d, *args).stderr, (label, args)


# ---------- criterion 2 ----------
def _catalog(d, required, available):
    data = {"required_documents": [{"kind": k, "source": s} for k, s in required],
            "available_documents": [{"kind": k, "source": s} for k, s in available]}
    write(d, ".harness/report-documents.json", json.dumps(data))
    git(d, "add", ".harness/report-documents.json")


def _source(d, rel, marker, size):
    write(d, rel, (marker + "\n").encode("ascii").ljust(size, b"a"))
    assert (d / rel).stat().st_size == size
    git(d, "add", rel)


def t_stage_oversized_source_is_error_on_its_own_row_only():
    for section in ("required", "available"):
        d = repo()
        _source(d, "docs/BIG.md", "BIG_MARKER", LIMIT + 1)
        _source(d, "docs/EXACT.md", "EXACT_MARKER", LIMIT)
        _source(d, "docs/SMALL.md", "SMALL_MARKER", 100)
        rows = [("backlog", "docs/BIG.md"), ("supporting", "docs/EXACT.md"), ("supporting", "docs/SMALL.md")]
        _catalog(d, rows if section == "required" else [], rows if section == "available" else [])
        r = report(d, "--stage")
        assert r.returncode == 0, (section, r.stdout, r.stderr)
        page = (d / REPORT).read_text(encoding="utf-8")
        assert page.count(TOO_BIG) == 1, (section, page.count(TOO_BIG))
        assert f"{TOO_BIG}: docs/BIG.md" in page, section  # the row names the file
        copies = REPORT + ".docs/docs/"
        assert not (d / (copies + "BIG.md.html")).exists(), section
        assert "EXACT_MARKER" in (d / (copies + "EXACT.md.html")).read_text(encoding="utf-8"), section
        assert "SMALL_MARKER" in (d / (copies + "SMALL.md.html")).read_text(encoding="utf-8"), section
        names = staged(d)
        for rel in (REPORT, copies + "EXACT.md.html", copies + "SMALL.md.html"):
            assert rel in names, (section, rel, names)
        assert copies + "BIG.md.html" not in names, (section, names)


def t_stage_source_exactly_at_limit_is_accepted():
    d = repo()
    _source(d, "docs/EXACT.md", "EXACT_MARKER", LIMIT)
    _catalog(d, [], [("supporting", "docs/EXACT.md")])
    r = report(d, "--stage")
    assert r.returncode == 0, r.stderr
    assert TOO_BIG not in (d / REPORT).read_text(encoding="utf-8")
    assert REPORT + ".docs/docs/EXACT.md.html" in staged(d)


# ---------- criterion 3 ----------
def _break(d, how):
    ledger = d / ".harness" / "ledger.json"
    if how == "ledger bad json":
        ledger.write_bytes(b"{not json")
    elif how == "ledger bad utf-8":
        ledger.write_bytes(b"\xff\xfe\x00")
    elif how == "ledger is a directory":
        ledger.unlink()
        ledger.mkdir()
    elif how == "plan unknown status":
        write(d, "PROJECT_PLAN.md", PLAN_BAD_STATUS)
    elif how == "plan bad utf-8":
        write(d, "PROJECT_PLAN.md", b"## Sprint S1\n\xff\xfe\n")
    elif how == "plan open front matter":
        write(d, "PROJECT_PLAN.md", PLAN_OPEN_FRONT_MATTER)


BREAKS = ("ledger bad json", "ledger bad utf-8", "ledger is a directory", "plan unknown status", "plan bad utf-8",
          "plan open front matter")


def t_unreadable_input_without_report_writes_and_stages_nothing():
    for how in BREAKS:
        for args in (("--stage",), (), ("--out", "custom/out.html")):
            d = repo()
            write(d, "docs/A.md", "A")
            git(d, "add", "docs/A.md")
            _catalog(d, [], [("supporting", "docs/A.md")])
            _break(d, how)
            _assert_read_error(d, *args, label=f"{how} {args}")
            assert not (d / "reports").exists(), (how, args)


def t_unreadable_input_leaves_existing_report_and_copies_byte_identical():
    for how in BREAKS:
        d = repo()
        write(d, "docs/A.md", "OLD")
        git(d, "add", "docs/A.md")
        _catalog(d, [], [("supporting", "docs/A.md")])
        r = report(d, "--stage")
        assert r.returncode == 0, r.stderr
        git(d, "commit", "-q", "-m", "base", "--no-verify")
        write(d, "docs/A.md", "NEW")
        git(d, "add", "docs/A.md")
        assert (d / (REPORT + ".docs/docs/A.md.html")).is_file()
        _break(d, how)
        _assert_read_error(d, "--stage", label=how)


def _linked(with_report):
    """Main checkout with the installed hooks plus a linked worktree on its own branch."""
    main = installed()
    write(main, "base.txt", "base")
    git(main, "add", "base.txt")
    git(main, "commit", "-q", "-m", "base\n\nTask: X-T1", *([] if with_report else ["--no-verify"]))
    assert (REPORT in git(main, "ls-files").stdout.split()) is with_report
    wt = _tmp("hkr_wt_") / "wt"
    git(main, "worktree", "add", "-q", "-b", "side", str(wt))
    return main, wt


def t_linked_worktree_hook_unreadable_input_commit_has_only_user_files():
    for how, with_report in (("ledger bad json", True), ("ledger bad json", False),
                             ("plan unknown status", True), ("plan unknown status", False)):
        label = (how, with_report)
        main, wt = _linked(with_report)
        # the ledger is the main checkout's one; the plan is read from the worktree being committed
        _break(main if how.startswith("ledger") else wt, how)
        write(wt, "user.txt", "mine")
        git(wt, "add", "user.txt")
        before = tree(wt)
        log = main / ".harness" / "hook-error.log"
        log.unlink(missing_ok=True)
        r = git(wt, "commit", "-q", "-m", "side\n\nTask: X-T1", check=False)
        assert r.returncode == 0, (label, r.stderr)
        files = git(wt, "show", "--name-only", "--format=", "HEAD").stdout.split()
        assert files == ["user.txt"], (label, files)
        assert tree(wt) == before, (label, sorted(set(tree(wt)) ^ set(before)))
        assert staged(wt) == [], (label, staged(wt))
        assert "report.py --stage exit 1" in log.read_text(encoding="utf-8"), label


def t_linked_worktree_hook_healthy_control_stages_report():
    """Control for the test above: with readable inputs the same hook does put the report into the commit."""
    main, wt = _linked(False)
    write(wt, "user.txt", "mine")
    git(wt, "add", "user.txt")
    r = git(wt, "commit", "-q", "-m", "side\n\nTask: X-T1", check=False)
    assert r.returncode == 0, r.stderr
    assert REPORT in git(wt, "show", "--name-only", "--format=", "HEAD").stdout.split()


def main():
    for name, fn in list(globals().items()):
        if name.startswith("t_"):
            try:
                fn()
                print(f"PASS {name}")
            except Exception as e:  # noqa: BLE001
                FAILS.append(name)
                print(f"FAIL {name}: {type(e).__name__}: {str(e)[:400]}")
    for p in _TMPS:
        shutil.rmtree(p, ignore_errors=True)
    print("OK: 0 failing" if not FAILS else f"FAILED: {len(FAILS)} failing")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
