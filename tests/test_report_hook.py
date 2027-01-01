"""Tests for the pre-commit report hook and report.py --stage (S6-T2). Temp git repos only; real repos and ~/.claude untouched.
Run: python -I tests/test_report_hook.py"""
import contextlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = "C:/Python314/python.exe"
REPORT = "reports/HookProj_PROGRAM_STATUS_LIVE.ru.html"
_TMPS = []
FAILS = []
ENV = dict(os.environ, HARNESS_PYTHON=PY)
ENV.pop("HARNESS_LEDGER", None)
_REPORT_SPEC = importlib.util.spec_from_file_location("report_hook_under_test", ROOT / "tools" / "report.py")
REPORT_MODULE = importlib.util.module_from_spec(_REPORT_SPEC)
_REPORT_SPEC.loader.exec_module(REPORT_MODULE)


def sh(args, cwd, check=True, env=None):
    r = subprocess.run(args, cwd=cwd, env=ENV if env is None else env,
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    if check and r.returncode != 0:
        raise AssertionError(f"{args} -> {r.returncode}: {r.stdout} {r.stderr}")
    return r


def git(repo, *a, check=True):
    return sh(["git", *a], repo, check)


def ledger_dict():
    return {"version": 1, "project": "HookProj", "approval": None, "events": [], "sprints": [
        {"id": "S1", "title": "S", "state": "open", "tasks": [
            {"id": "X-T1", "title": "t1", "state": "todo", "criteria": ["c"], "commits": []}]}]}


def repo(with_ledger=True):
    d = Path(tempfile.mkdtemp(prefix="rph_"))
    _TMPS.append(d)
    git(d, "init", "-q")
    git(d, "config", "user.name", "T")
    git(d, "config", "user.email", "t@example.invalid")
    git(d, "config", "commit.gpgsign", "false")
    if with_ledger:
        (d / ".harness").mkdir()
        (d / ".harness" / "ledger.json").write_text(json.dumps(ledger_dict()), encoding="utf-8")
    return d


def installed():
    d = repo(with_ledger=False)
    sh([PY, "-I", str(ROOT / "tools" / "build.py"), "--install-project", str(d), "--force"], ROOT)
    (d / ".harness" / "ledger.json").write_text(json.dumps(ledger_dict()), encoding="utf-8")
    return d


def stage(d):
    return sh([PY, "-I", str(ROOT / "tools" / "report.py"), "--stage"], d, check=False)


def commit(d, name, text, msg="change\n\nTask: X-T1"):
    (d / name).write_text(text, encoding="utf-8")
    git(d, "add", name)
    return git(d, "commit", "-q", "-m", msg, check=False)


def files_of(d, rev="HEAD"):
    return git(d, "show", "--name-only", "--format=", rev).stdout.split()


def t_stage_writes_and_stages():
    d = repo()
    r = stage(d)
    assert r.returncode == 0, r.stderr
    assert (d / REPORT).is_file()
    assert REPORT in git(d, "diff", "--cached", "--name-only").stdout.split()


def t_real_commit_includes_report():
    d = installed()
    r = commit(d, "a.txt", "1")
    assert r.returncode == 0, r.stderr
    assert REPORT in files_of(d), files_of(d)
    assert "a.txt" in files_of(d)


def t_handmade_untouched():
    d = installed()
    p = d / REPORT
    p.parent.mkdir()
    p.write_text("<html>mine</html>", encoding="utf-8")
    r = commit(d, "a.txt", "1")
    assert r.returncode == 0, r.stderr
    assert p.read_text(encoding="utf-8") == "<html>mine</html>"
    assert REPORT not in files_of(d)


def t_failure_never_blocks():
    # reports is a plain file -> the report cannot be written
    d = installed()
    (d / "reports").write_text("not a dir", encoding="utf-8")
    assert stage(d).returncode == 1  # real failure is reported (exit 1) but never blocks the commit
    r = commit(d, "a.txt", "1")
    assert r.returncode == 0, r.stderr
    assert git(d, "rev-parse", "--verify", "HEAD", check=False).returncode == 0
    assert "report.py --stage exit 1" in hook_log(d)
    # corrupt ledger
    d2 = installed()
    (d2 / ".harness" / "ledger.json").write_text("{not json", encoding="utf-8")
    assert stage(d2).returncode == 1
    r = commit(d2, "a.txt", "1")
    assert r.returncode == 0, r.stderr
    assert git(d2, "rev-parse", "--verify", "HEAD", check=False).returncode == 0


def t_busy_state_skipped():
    d = repo()
    (d / ".git" / "MERGE_HEAD").write_text("0" * 40 + "\n")
    r = stage(d)
    assert r.returncode == 0
    assert "skipped" in r.stdout, r.stdout
    assert not (d / "reports").exists()
    assert git(d, "diff", "--cached", "--name-only").stdout.strip() == ""


def t_second_commit_updates_same_file():
    d = installed()
    assert commit(d, "a.txt", "1").returncode == 0
    assert commit(d, "a.txt", "2", "second\n\nTask: X-T1").returncode == 0
    assert REPORT in files_of(d)
    first = git(d, "show", f"HEAD~1:{REPORT}").stdout
    second = git(d, "show", f"HEAD:{REPORT}").stdout
    assert first != second
    tracked = [f for f in git(d, "ls-files").stdout.split() if f.startswith("reports/")]
    assert tracked == [REPORT], tracked


def t_post_commit_no_report():
    text = (ROOT / "tools" / "githooks" / "post-commit").read_text(encoding="utf-8")
    assert "report.py" not in text


def hook_log(d):
    p = d / ".harness" / "hook-error.log"
    return p.read_text(encoding="utf-8") if p.exists() else ""


def t_corrupt_ledger_keeps_existing_report():
    d = repo()
    assert stage(d).returncode == 0
    git(d, "commit", "-q", "-m", "base", "--no-verify")
    p = d / REPORT
    before = p.read_bytes()
    (d / ".harness" / "ledger.json").write_text("{not json", encoding="utf-8")
    r = stage(d)
    assert r.returncode == 1, (r.returncode, r.stderr)
    assert "not readable" in r.stderr, r.stderr
    assert p.read_bytes() == before
    assert REPORT not in git(d, "diff", "--cached", "--name-only").stdout.split()


def t_corrupt_ledger_no_report_writes_nothing_and_exit_1():
    d = repo()
    (d / ".harness" / "ledger.json").write_text("{not json", encoding="utf-8")
    r = stage(d)
    assert r.returncode == 1, (r.returncode, r.stderr)
    assert "not readable" in r.stderr
    assert not (d / "reports").exists()
    assert git(d, "diff", "--cached", "--name-only").stdout.strip() == ""


def t_hook_corrupt_ledger_commit_ok_old_report_kept():
    d = installed()
    assert commit(d, "a.txt", "1").returncode == 0
    old = git(d, "show", f"HEAD:{REPORT}").stdout
    (d / ".harness" / "ledger.json").write_text("{not json", encoding="utf-8")
    r = commit(d, "b.txt", "2", "second\n\nTask: X-T1")
    assert r.returncode == 0, r.stderr
    assert git(d, "show", f"HEAD:{REPORT}").stdout == old
    assert "report.py --stage exit 1" in hook_log(d), hook_log(d)


def t_handmade_exit_1_and_logged():
    d = repo()
    p = d / REPORT
    p.parent.mkdir()
    p.write_text("<html>mine</html>", encoding="utf-8")
    r = stage(d)
    assert r.returncode == 1, (r.returncode, r.stderr)
    assert p.read_text(encoding="utf-8") == "<html>mine</html>"
    d2 = installed()
    p2 = d2 / REPORT
    p2.parent.mkdir()
    p2.write_text("<html>mine</html>", encoding="utf-8")
    assert commit(d2, "a.txt", "1").returncode == 0
    assert p2.read_text(encoding="utf-8") == "<html>mine</html>"
    assert "report.py --stage exit 1" in hook_log(d2), hook_log(d2)


def t_git_add_failure_exit_1_and_logged():
    d = installed()
    (d / ".gitignore").write_text("reports/\n", encoding="utf-8")
    r = stage(d)
    assert r.returncode == 1 and "git add failed" in r.stderr, (r.returncode, r.stderr)
    d2 = installed()
    (d2 / ".gitignore").write_text("reports/\n", encoding="utf-8")
    assert commit(d2, ".gitignore", "reports/\n").returncode == 0
    assert "report.py --stage exit 1" in hook_log(d2), hook_log(d2)
    assert REPORT not in files_of(d2)


def t_busy_state_exit_0_no_log():
    d = installed()
    (d / ".git" / "MERGE_HEAD").write_text("0" * 40 + "\n")
    r = stage(d)
    assert r.returncode == 0 and "skipped" in r.stdout
    assert hook_log(d) == ""


def t_token_not_in_committed_report():
    d = installed()
    git(d, "remote", "add", "origin", "https://user:ghp_SYNTHETICTOKEN123@example.com/o/r.git?token=SECRET2#frag")
    assert commit(d, "a.txt", "1").returncode == 0
    page = git(d, "show", f"HEAD:{REPORT}").stdout
    assert "SYNTHETICTOKEN123" not in page and "SECRET2" not in page and "user:" not in page
    assert "example.com/o/r.git" in page


def t_scp_remote_query_not_in_committed_report():
    d = installed()
    git(d, "remote", "add", "origin", "git@example.com:org/repo.git?token=SYNTHETIC_SECRET_SCP")
    assert commit(d, "a.txt", "1").returncode == 0
    assert REPORT in files_of(d), files_of(d)
    page = git(d, "show", f"HEAD:{REPORT}").stdout
    assert "SYNTHETIC_SECRET_SCP" not in page
    assert "example.com:org/repo.git" in page


def _write_indexed_catalog(d, source="docs/BACKLOG.md"):
    catalog = {"required_documents": [], "available_documents": [{"kind": "backlog", "source": source}]}
    (d / ".harness").mkdir(exist_ok=True)
    (d / ".harness" / "report-documents.json").write_text(json.dumps(catalog), encoding="utf-8")
    git(d, "add", ".harness/report-documents.json")


def t_stage_uses_index_catalog_and_document_blob_bytes():
    d = repo()
    source = d / "docs" / "BACKLOG.md"
    source.parent.mkdir()
    source.write_text("# INDEX VERSION\n", encoding="utf-8")
    _write_indexed_catalog(d)
    git(d, "add", "docs/BACKLOG.md")
    source.write_text("# WORKTREE VERSION\n", encoding="utf-8")
    (d / ".harness" / "report-documents.json").write_text(
        json.dumps({"required_documents": [], "available_documents": [{"kind": "supporting", "source": "docs/OTHER.md"}]}),
        encoding="utf-8")
    r = stage(d)
    assert r.returncode == 0, r.stdout + r.stderr
    report_text = (d / REPORT).read_text(encoding="utf-8")
    assert "Бэклог" in report_text and "BACKLOG.md" in report_text
    assert "OTHER.md" not in report_text
    copy = d / (REPORT + ".docs") / "docs" / "BACKLOG.md.html"
    assert "INDEX VERSION" in copy.read_text(encoding="utf-8")
    assert "WORKTREE VERSION" not in copy.read_text(encoding="utf-8")
    assert REPORT in git(d, "diff", "--cached", "--name-only").stdout.split()
    assert (REPORT + ".docs/docs/BACKLOG.md.html") in git(d, "diff", "--cached", "--name-only").stdout.split()


def t_stage_absent_index_catalog_does_not_fall_back_to_worktree_catalog():
    d = repo()
    source_rel = "docs/UNINDEXED.md"
    source = d / source_rel
    source.parent.mkdir()
    source.write_text("UNINDEXED_DOCUMENT_SENTINEL", encoding="utf-8")
    catalog = {
        "required_documents": [],
        "available_documents": [{"kind": "supporting", "source": source_rel,
                                  "label": "UNINDEXED_CATALOG_ONLY_LABEL"}],
    }
    catalog_path = d / ".harness" / "report-documents.json"
    catalog_path.write_text(json.dumps(catalog), encoding="utf-8")
    assert git(d, "ls-files", "--stage", "--", ":(literal).harness/report-documents.json").stdout == ""

    result = stage(d)
    assert result.returncode == 0, result.stdout + result.stderr
    report_path = d / REPORT
    report_text = report_path.read_text(encoding="utf-8")
    assert "UNINDEXED_CATALOG_ONLY_LABEL" not in report_text, report_text
    assert "UNINDEXED.md" not in report_text, report_text
    assert not (d / (REPORT + ".docs")).exists(), "working-tree-only catalog generated document copies"
    staged = git(d, "diff", "--cached", "--name-only").stdout.split()
    assert staged == [REPORT], staged


def t_stage_rejects_intent_to_add_document_source_before_writing():
    d = repo()
    source_rel = "docs/INTENT_SOURCE.md"
    source = d / source_rel
    source.parent.mkdir()
    source.write_text("WORKTREE_ONLY_INTENT_SOURCE", encoding="utf-8")
    _write_indexed_catalog(d, source_rel)
    git(d, "add", "-N", "--", source_rel)
    staged_before = git(d, "diff", "--cached", "--name-only").stdout.split()

    result = stage(d)

    assert result.returncode == 1, (result.returncode, result.stdout, result.stderr)
    assert "staged document catalog" in result.stderr.lower(), result.stderr
    assert not (d / REPORT).exists(), "intent-to-add source generated a report"
    assert not (d / (REPORT + ".docs")).exists(), "intent-to-add source generated a document copy"
    assert git(d, "diff", "--cached", "--name-only").stdout.split() == staged_before


def t_stage_treats_intent_to_add_catalog_as_absent_without_worktree_fallback():
    d = repo()
    source_rel = "docs/INTENT_CATALOG_SOURCE.md"
    source = d / source_rel
    source.parent.mkdir()
    source.write_text("SOURCE_MUST_NOT_APPEAR", encoding="utf-8")
    git(d, "add", "--", source_rel)
    catalog = {
        "required_documents": [],
        "available_documents": [{"kind": "supporting", "source": source_rel,
                                  "label": "INTENT_CATALOG_WORKTREE_ONLY"}],
    }
    catalog_path = d / ".harness" / "report-documents.json"
    catalog_path.write_text(json.dumps(catalog), encoding="utf-8")
    git(d, "add", "-N", "--", ".harness/report-documents.json")
    staged_before = git(d, "diff", "--cached", "--name-only").stdout.split()

    result = stage(d)

    assert result.returncode == 0, result.stdout + result.stderr
    report_text = (d / REPORT).read_text(encoding="utf-8")
    assert "INTENT_CATALOG_WORKTREE_ONLY" not in report_text, report_text
    assert "INTENT_CATALOG_SOURCE.md" not in report_text, report_text
    assert not (d / (REPORT + ".docs")).exists(), "intent-to-add catalog fell back to working-tree document copies"
    staged_after = git(d, "diff", "--cached", "--name-only").stdout.split()
    assert staged_after == sorted([*staged_before, REPORT]), staged_after


def t_stage_preserves_legitimately_staged_empty_document():
    d = repo()
    source_rel = "docs/EMPTY.md"
    source = d / source_rel
    source.parent.mkdir()
    source.write_bytes(b"")
    _write_indexed_catalog(d, source_rel)
    git(d, "add", "--", source_rel)

    result = stage(d)

    assert result.returncode == 0, result.stdout + result.stderr
    copy_rel = REPORT + ".docs/docs/EMPTY.md.html"
    copy = d / copy_rel
    assert copy.is_file(), "staged empty document was treated as missing"
    assert "<main><pre></pre></main>" in copy.read_text(encoding="utf-8"), copy.read_text(encoding="utf-8")
    staged = git(d, "diff", "--cached", "--name-only").stdout.split()
    assert REPORT in staged and copy_rel in staged, staged


def t_stage_refuses_untracked_ignored_missing_and_symlink_sources_before_outputs():
    for kind in ("untracked", "ignored", "missing", "symlink"):
        d = repo()
        rel = "docs/BACKLOG.md"
        source = d / rel
        source.parent.mkdir()
        if kind in ("untracked", "ignored"):
            source.write_text("# Not in index\n", encoding="utf-8")
        if kind == "ignored":
            (d / ".gitignore").write_text("docs/BACKLOG.md\n", encoding="utf-8")
            git(d, "add", ".gitignore")
        _write_indexed_catalog(d, rel)
        if kind == "symlink":
            blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=d, input=b"TARGET.md",
                                  capture_output=True, env=ENV)
            assert blob.returncode == 0, blob.stderr.decode("utf-8", errors="replace")
            git(d, "update-index", "--add", "--cacheinfo", f"120000,{blob.stdout.decode().strip()},{rel}")
        before = git(d, "diff", "--cached", "--name-only").stdout.split()
        r = stage(d)
        assert r.returncode == 1, (kind, r.stdout, r.stderr)
        assert "staged document catalog" in r.stderr
        assert git(d, "diff", "--cached", "--name-only").stdout.split() == before
        assert not (d / REPORT).exists(), f"{kind} source produced a report"
        assert not (d / (REPORT + ".docs")).exists(), f"{kind} source produced document copies"


def t_report_output_under_junction_is_untouched():
    if os.name != "nt" or not (shutil.which("powershell.exe") or shutil.which("pwsh.exe")):
        raise unittest.SkipTest("Windows PowerShell unavailable for report output junction test")
    d = repo()
    outside = Path(tempfile.mkdtemp(prefix="report-outside-"))
    _TMPS.append(outside)
    (outside / "sentinel.html").write_text("OUTSIDE SENTINEL", encoding="utf-8")
    reports = d / "reports"
    envp = os.environ.copy()
    envp.update({"HARNESS_TEST_REPORTS": str(reports), "HARNESS_TEST_OUTSIDE": str(outside)})
    shell = shutil.which("powershell.exe") or shutil.which("pwsh.exe")
    fixture = subprocess.run([shell, "-NoProfile", "-Command",
                              "New-Item -ItemType Junction -Path $env:HARNESS_TEST_REPORTS -Target $env:HARNESS_TEST_OUTSIDE | Out-Null"],
                             env=envp, capture_output=True, text=True, timeout=15)
    assert fixture.returncode == 0, fixture.stdout + fixture.stderr
    before = git(d, "diff", "--cached", "--name-only").stdout
    r = stage(d)
    assert r.returncode == 1, (r.returncode, r.stdout, r.stderr)
    assert (outside / "sentinel.html").read_text(encoding="utf-8") == "OUTSIDE SENTINEL"
    assert list(outside.iterdir()) == [outside / "sentinel.html"]
    assert git(d, "diff", "--cached", "--name-only").stdout == before


def t_stage_rejects_explicit_output_outside_repo_before_writing():
    d = repo()
    outside = Path(tempfile.mkdtemp(prefix="report-output-outside-"))
    _TMPS.append(outside)
    target = outside / "report.html"
    staged_before = git(d, "diff", "--cached", "--name-only").stdout
    result = sh([PY, "-I", str(ROOT / "tools" / "report.py"), "--stage", "--out", str(target)], d, check=False)
    assert result.returncode == 1, result.stdout + result.stderr
    assert not target.exists(), "report wrote outside the repository before rejecting the target"
    assert not (d / REPORT).exists(), "report wrote the default output before rejecting the outside target"
    assert git(d, "diff", "--cached", "--name-only").stdout == staged_before


def t_stage_uses_literal_pathspec_for_bracketed_generated_copy():
    d = repo()
    source_rel = "docs/Guide[1].md"
    neighbor_rel = REPORT + ".docs/docs/Guide1.md.html"
    generated_rel = REPORT + ".docs/docs/Guide[1].md.html"
    neighbor = d / neighbor_rel
    neighbor.parent.mkdir(parents=True)
    neighbor.write_text("NEIGHBOR INDEX VERSION", encoding="utf-8")
    git(d, "add", "--", f":(literal){neighbor_rel}")
    git(d, "commit", "-q", "-m", "baseline neighbor")

    source = d / source_rel
    source.parent.mkdir(parents=True)
    source.write_text("GUIDE SOURCE VERSION", encoding="utf-8")
    _write_indexed_catalog(d, source_rel)
    git(d, "add", "--", f":(literal){source_rel}")
    neighbor.write_text("NEIGHBOR WORKTREE MODIFICATION", encoding="utf-8")

    result = stage(d)
    assert result.returncode == 0, result.stdout + result.stderr
    staged_names = git(d, "diff", "--cached", "--name-only").stdout.split()
    assert REPORT in staged_names, staged_names
    assert generated_rel in staged_names, staged_names
    index_blob = git(d, "rev-parse", f":{neighbor_rel}").stdout.strip()
    assert index_blob
    indexed_neighbor = git(d, "cat-file", "blob", index_blob).stdout
    assert indexed_neighbor == "NEIGHBOR INDEX VERSION", indexed_neighbor
    assert neighbor.read_text(encoding="utf-8") == "NEIGHBOR WORKTREE MODIFICATION"
    assert neighbor_rel not in staged_names, staged_names


def t_stage_rejects_outputs_inside_worktree_and_common_git_dirs_before_write():
    d = repo()
    (d / "baseline.txt").write_text("BASELINE", encoding="utf-8")
    git(d, "add", "baseline.txt")
    git(d, "commit", "-q", "-m", "baseline")
    worktree = d.parent / f"{d.name}-linked"
    _TMPS.append(worktree)
    git(d, "worktree", "add", "-q", "-b", "test-linked-metadata", str(worktree))
    (worktree / ".harness").mkdir()
    (worktree / ".harness" / "ledger.json").write_text(json.dumps(ledger_dict()), encoding="utf-8")

    def absolute_git_directory(option):
        value = Path(git(worktree, "rev-parse", option).stdout.strip())
        return value if value.is_absolute() else (worktree / value).resolve()

    worktree_git_dir = absolute_git_directory("--git-dir")
    common_git_dir = absolute_git_directory("--git-common-dir")
    assert worktree_git_dir != common_git_dir, (worktree_git_dir, common_git_dir)
    outputs = (
        ("worktree", worktree_git_dir / "harness-output" / "nested" / "report.html"),
        ("common", common_git_dir / "harness-output" / "nested" / "report.html"),
    )

    for label, target in outputs:
        target.parent.mkdir(parents=True, exist_ok=True)
        assert not target.exists(), f"test target unexpectedly exists: {target}"
        staged_before = git(worktree, "diff", "--cached", "--name-only").stdout.split()
        result = sh([PY, "-I", str(ROOT / "tools" / "report.py"), "--stage", "--out", str(target)],
                    worktree, check=False)

        assert result.returncode == 1, (label, result.returncode, result.stdout, result.stderr)
        assert "git" in result.stderr.lower(), (label, result.stderr)
        assert not target.exists(), f"report wrote into {label} Git metadata before rejecting it"
        assert not (worktree / REPORT).exists(), f"report wrote its default output before rejecting {label} metadata"
        assert git(worktree, "diff", "--cached", "--name-only").stdout.split() == staged_before


def t_stage_reads_and_updates_the_selected_alternate_index():
    d = repo()
    alternate = d / ".git" / "alternate.index"
    alternate_env = dict(ENV, GIT_INDEX_FILE=str(alternate))
    sh(["git", "read-tree", "--empty"], d, env=alternate_env)
    source = d / "docs" / "BACKLOG.md"
    source.parent.mkdir()
    source.write_text("# ALTERNATE INDEX VERSION\n", encoding="utf-8")
    (d / ".harness" / "report-documents.json").write_text(
        json.dumps({"required_documents": [], "available_documents": [{"kind": "backlog", "source": "docs/BACKLOG.md"}]}),
        encoding="utf-8")
    # Stage catalog and source only in the alternate index. The default repo index remains empty.
    alt_add = sh(["git", "add", ".harness/report-documents.json", "docs/BACKLOG.md"], d, env=alternate_env)
    assert alt_add.returncode == 0, alt_add.stderr
    source.write_text("# WORKTREE VERSION\n", encoding="utf-8")

    r = sh([PY, "-I", str(ROOT / "tools" / "report.py"), "--stage"], d, env=alternate_env)
    assert r.returncode == 0, r.stdout + r.stderr
    copy = d / (REPORT + ".docs") / "docs" / "BACKLOG.md.html"
    assert "ALTERNATE INDEX VERSION" in copy.read_text(encoding="utf-8")
    assert "WORKTREE VERSION" not in copy.read_text(encoding="utf-8")
    alt_paths = sh(["git", "diff", "--cached", "--name-only"], d, env=alternate_env).stdout.split()
    assert REPORT in alt_paths, alt_paths
    assert (REPORT + ".docs/docs/BACKLOG.md.html") in alt_paths, alt_paths
    real_paths = git(d, "diff", "--cached", "--name-only").stdout.split()
    assert REPORT not in real_paths and (REPORT + ".docs/docs/BACKLOG.md.html") not in real_paths, real_paths


def t_report_cli_reports_final_git_add_timeout_cleanly():
    d = repo()
    lock_path = d / ".git" / "index.lock"
    lock_bytes = b"simulated Git index lock left after timeout"
    real_run = REPORT_MODULE.subprocess.run
    stdout, stderr = io.StringIO(), io.StringIO()

    def timeout_only_final_update_index(args, *positional, **kwargs):
        if isinstance(args, (list, tuple)) and len(args) > 1 and args[0] == "git" and args[1] == "-C":
            if "update-index" in args and "--index-info" in args:
                # The implementation prepares generated entries with Git against
                # its captured alternate index before acquiring the real index lock.
                lock_path.write_bytes(lock_bytes)
                raise subprocess.TimeoutExpired(args, timeout=30)
        return real_run(args, *positional, **kwargs)

    old_cwd = Path.cwd()
    REPORT_MODULE.subprocess.run = timeout_only_final_update_index
    try:
        os.chdir(d)
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            rc = REPORT_MODULE.main(["--stage"])
    finally:
        os.chdir(old_cwd)
        REPORT_MODULE.subprocess.run = real_run
    assert rc == 1, (rc, stdout.getvalue(), stderr.getvalue())
    error = stderr.getvalue()
    lowered = error.lower()
    assert "git add failed" in lowered, error
    assert any(term in lowered for term in ("timed out", "timeout", "таймаут", "превысил время")), error
    assert str(lock_path) in error, error
    assert any(term in lowered for term in ("git process", "git-процесс", "процесс git")), error
    assert any(term in lowered for term in ("manual cleanup", "manually remove", "ручн")), error
    assert "unexpected error" not in lowered, error
    assert lock_path.read_bytes() == lock_bytes, "report command should leave the lock untouched"


def main():
    for name, fn in list(globals().items()):
        if name.startswith("t_"):
            try:
                fn()
                print(f"PASS {name}")
            except unittest.SkipTest as e:
                print(f"SKIP {name}: {e}")
            except Exception as e:  # noqa: BLE001
                FAILS.append(name)
                print(f"FAIL {name}: {type(e).__name__}: {e}")
    for p in _TMPS:
        shutil.rmtree(p, ignore_errors=True)
    print("OK: 0 failing" if not FAILS else f"FAILED: {len(FAILS)} failing")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
