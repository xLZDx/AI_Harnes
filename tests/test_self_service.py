"""Acceptance tests for S9 self-service ladder (criteria A-D). Expected values come from the sprint plan criteria.
Run: C:\\Python314\\python.exe -I -X utf8 tests/test_self_service.py"""
import functools
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hv2  # noqa: E402  (first: it puts temporary files, metrics and hook state into the folder of this run)

ROOT = Path(__file__).resolve().parent.parent
PY = sys.executable
HOOK = ROOT / "harness" / "hooks" / "ask_last_gate.py"
STORE = ROOT / "tools" / "secret_store.py"
DUMMY1 = "dummy-first-value-AAA111"
DUMMY2 = "dummy-second-value-BBB222"


def read(p):
    return Path(p).read_text(encoding="utf-8")


def new_dir():
    return Path(tempfile.mkdtemp(prefix="t_"))


def cases(fn, **inputs):
    """One case per input, named after it, so a failure says which input it was."""
    for label, value in inputs.items():
        def case(value=value):
            try:
                fn(value)
            except BaseException as e:
                e.add_note(f"input: {value!r}")
                raise
        name = f"test{fn.__name__}__{label}"
        assert name not in globals(), name
        globals()[name] = case


# ---------- A ----------
def test_a_core_has_ladder_and_operator_only_list():
    t = read(ROOT / "harness/rules/CORE.md")
    assert "Self-service ladder" in t
    low = t.lower()
    for word in ("money", "captcha", "creat", "production data"):
        assert word in low
    assert re.search(r"operator-only", low)
    assert "account" in low


@functools.cache
def built():
    r = subprocess.run([PY, "-I", str(ROOT / "tools" / "build.py")], capture_output=True, text=True, cwd=ROOT, timeout=300)
    assert r.returncode == 0, r.stdout[-500:] + r.stderr[-500:]
    return ROOT / "out"


def test_a_build_outputs_contain_ladder():
    built_dir = built()
    assert "Self-service ladder" in read(built_dir / "claude/CLAUDE.md")
    assert "Self-service ladder" in read(built_dir / "codex/AGENTS.md")


# ---------- B ----------
def test_b_unblock_exists_and_built():
    built_dir = built()
    assert (ROOT / "harness/commands/unblock.md").is_file()
    assert (built_dir / "claude/commands/unblock.md").is_file()
    assert (built_dir / "codex/prompts/unblock.md").is_file()


def test_b_unblock_text_contract():
    t = read(ROOT / "harness/commands/unblock.md").lower()
    assert "tried" in t and "result" in t and "stored where" in t
    # no placeholder that invites a secret value
    assert not re.search(r"(api[_-]?key|token|password|secret)\s*[=:]\s*\S{6,}", t)
    assert "never print a secret value" in t


# ---------- C ----------
TMP = Path(tempfile.mkdtemp(prefix="selfsvc_"))


def transcript(calls=()):
    rows = [{"type": "user", "message": {"role": "user", "content": "Deploy the stack"}, "timestamp": "2026-11-12T10:00:00Z"}]
    for cmd, result, err in calls:
        tid = "toolu_" + uuid.uuid4().hex[:10]
        rows.append({"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "tool_use", "id": tid, "name": "Bash", "input": {"command": cmd}}]}})
        rows.append({"type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": tid, "content": result, "is_error": err}]}})
    p = TMP / (uuid.uuid4().hex[:8] + ".jsonl")
    p.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8", newline="\n")
    return str(p)


def hook(question, tp):
    env = {k: v for k, v in os.environ.items() if not k.startswith("HARNESS_")}
    env["HARNESS_HOOK_STATE"] = str(TMP / ("st_" + uuid.uuid4().hex[:6]))
    env["HARNESS_METRICS_DIR"] = str(TMP / "metrics")
    env["PYTHONIOENCODING"] = "utf-8"
    payload = {"hook_event_name": "PreToolUse", "tool_name": "AskUserQuestion", "transcript_path": tp,
               "tool_input": {"questions": [{"question": question, "options": []}]}}
    p = subprocess.run([PY, "-I", "-s", "-X", "utf8", str(HOOK), "--harness-client=claude"], input=json.dumps(payload),
                       capture_output=True, text=True, encoding="utf-8", env=env, timeout=60)
    out = p.stdout.strip()
    h = (json.loads(out).get("hookSpecificOutput") or {}) if out else {}
    return p.returncode, out, h.get("permissionDecision"), h.get("permissionDecisionReason", "")


def _c_ask_without_attempts_denied_with_unblock(q):
    rc, out, dec, why = hook(q, transcript())
    assert rc == 0 and dec == "deny", out
    assert "/unblock" in why


cases(_c_ask_without_attempts_denied_with_unblock, api_key="Please give me the API key for the deploy",
      terraform="Please create the terraform state file")


def test_c_ask_after_real_failed_attempt_allowed():
    calls = [
        ("printenv | cut -d= -f1 | grep -i -E 'github|gh_|token|key'", "", False),
        ("find . -maxdepth 3 -name '.env*' -o -name '*token*'", "find: no such file or directory: token not found", False),
        ("gh auth status", "You are not logged in to any GitHub hosts. Run gh auth login to authenticate.", True),
    ]
    rc, out, dec, why = hook("Please give me the GitHub API token", transcript(calls))
    assert rc == 0 and out == "", out


def _c_money_and_password_never_denied(q):
    rc, out, dec, why = hook(q, transcript())
    assert rc == 0 and out == "", out


cases(_c_money_and_password_never_denied, invoice="Please pay the invoice for the cloud billing",
      password="Please enter your password to authorize the login",
      subscription="Please purchase the subscription and send the API key")


# ---------- D ----------
def run_store(args, stdin="", d=None, env_extra=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("HARNESS_")}
    env["HARNESS_SECRET_DIR"] = str(d)
    env.update(env_extra or {})
    return subprocess.run([PY, "-I", str(STORE)] + args, input=stdin, capture_output=True, text=True, env=env, timeout=60)


def new_sdir():
    return Path(tempfile.mkdtemp(prefix="secrets_")) / "store"


def test_d_put_created_then_exists_keeps_first():
    sdir = new_sdir()
    r1 = run_store(["put", "MY_KEY"], DUMMY1, sdir)
    assert r1.returncode == 0 and r1.stdout.strip() == "created"
    r2 = run_store(["put", "MY_KEY"], DUMMY2, sdir)
    assert r2.returncode == 0 and r2.stdout.strip() == "exists"
    assert (sdir / "MY_KEY").read_text(encoding="utf-8").strip() == DUMMY1
    for r in (r1, r2):
        assert DUMMY1 not in r.stdout + r.stderr and DUMMY2 not in r.stdout + r.stderr


def test_d_names_lists_name_not_value():
    sdir = new_sdir()
    run_store(["put", "LISTED_NAME"], DUMMY1, sdir)
    r = run_store(["names"], "", sdir)
    assert r.returncode == 0
    assert "LISTED_NAME" in r.stdout.split()
    assert DUMMY1 not in r.stdout + r.stderr


def test_d_dir_inside_git_refused():
    inside = ROOT / "tests" / "_secret_dir_should_not_exist"
    try:
        r = run_store(["put", "X_KEY"], DUMMY1, inside)
        assert r.returncode != 0
        assert not (inside / "X_KEY").exists()
        assert DUMMY1 not in r.stdout + r.stderr
    finally:
        if inside.exists():
            import shutil
            shutil.rmtree(inside, ignore_errors=True)


def _d_bad_name_refused(bad):
    sdir = new_sdir()
    r = run_store(["put", bad], DUMMY1, sdir)
    assert r.returncode != 0
    assert "created" not in r.stdout
    parent_escape = sdir.parent / "x"
    assert not parent_escape.exists()


cases(_d_bad_name_refused, parent="../x", slash="a/b", dots="..", digit_first="1abc", space="a b", empty="")


def test_d_concurrent_put_exactly_one_created():
    sdir = new_sdir()
    sdir.mkdir(parents=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith("HARNESS_")}
    env["HARNESS_SECRET_DIR"] = str(sdir)
    procs = []
    for i in range(8):
        p = subprocess.Popen([PY, "-I", str(STORE), "put", "RACE_KEY"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, env=env)
        procs.append((p, "dummy-race-value-%d" % i))
    outs = []
    for p, v in procs:
        o, e = p.communicate(v, timeout=120)
        outs.append(o.strip())
    assert outs.count("created") == 1, outs
    assert outs.count("exists") == 7, outs


# ---------- E: ledger block --class OPERATOR needs --case (S9-T6) ----------
LEDGER = ROOT / "tools" / "ledger.py"
ALL_CASES = ["prohibition", "money", "personal-secret", "captcha", "account", "irreversible-delete", "force-push", "production-data"]


def ledger_env():
    tmp_path = hv2.new_repo(new_dir())  # sprint-add records the HEAD of the repository as the sprint base
    lp = tmp_path / "ledger.json"
    env = {**os.environ, "HARNESS_LEDGER": str(lp), "PYTHONIOENCODING": "utf-8"}

    def run(*args):
        return subprocess.run([PY, str(LEDGER), *args], capture_output=True, text=True, encoding="utf-8",
                              errors="replace", cwd=str(tmp_path), env=env)

    assert run("sprint-add", "--id", "ST", "--title", "t").returncode == 0
    r = run("task-add", "--sprint", "ST", "--id", "ST-T1", "--title", "x")
    assert r.returncode == 0, r.stderr

    def blocked():
        d = json.loads(lp.read_text(encoding="utf-8"))
        for s in d["sprints"]:
            for t in s["tasks"]:
                if t["id"] == "ST-T1":
                    return t.get("blocked")
        raise AssertionError("task missing")

    return run, blocked


def test_e_operator_without_case_refused():
    run, blocked = ledger_env()
    r = run("block", "ST-T1", "--class", "OPERATOR", "--cause", "needs the operator to decide")
    assert r.returncode != 0
    assert blocked() is None


def _e_operator_unknown_case_refused(bad):
    run, blocked = ledger_env()
    r = run("block", "ST-T1", "--class", "OPERATOR", "--case", bad, "--cause", "needs the operator to decide")
    assert r.returncode != 0
    assert blocked() is None


cases(_e_operator_unknown_case_refused, foo="foo", capital="Money", empty="", decision="decision", prohibited="prohibited")


def test_e_operator_money_accepted():
    run, blocked = ledger_env()
    r = run("block", "ST-T1", "--class", "OPERATOR", "--case", "money", "--cause", "real trading order needs the operator")
    assert r.returncode == 0, r.stderr
    b = blocked()
    assert b and b["class"] == "OPERATOR" and b["case"] == "money"


def _e_operator_each_nonprohibition_case_accepted(case):
    run, blocked = ledger_env()
    r = run("block", "ST-T1", "--class", "OPERATOR", "--case", case, "--cause", "only the operator can do this")
    assert r.returncode == 0, r.stderr
    assert blocked()["class"] == "OPERATOR"


cases(_e_operator_each_nonprohibition_case_accepted,
      **{c.replace("-", "_"): c for c in ALL_CASES if c != "prohibition"})


def test_e_prohibition_without_quoted_error_refused():
    run, blocked = ledger_env()
    r = run("block", "ST-T1", "--class", "OPERATOR", "--case", "prohibition", "--cause", "the tool was prohibited by policy")
    assert r.returncode != 0
    assert blocked() is None


def test_e_prohibition_with_quoted_error_accepted():
    run, blocked = ledger_env()
    r = run("block", "ST-T1", "--class", "OPERATOR", "--case", "prohibition",
            "--cause", 'tool said "permission denied by policy X"')
    assert r.returncode == 0, r.stderr
    b = blocked()
    assert b["class"] == "OPERATOR" and b["case"] == "prohibition"


def _e_other_classes_work_without_case(klass):
    run, blocked = ledger_env()
    r = run("block", "ST-T1", "--class", klass, "--cause", "service returned HTTP 503 twice")
    assert r.returncode == 0, r.stderr
    b = blocked()
    assert b["class"] == klass and "case" not in b


cases(_e_other_classes_work_without_case, external="EXTERNAL", prohibited="PROHIBITED")


# ---------- F: put leaves no temp file; device names; ledger case rules ----------
def _race(sdir, name, n=6):
    env = {k: v for k, v in os.environ.items() if not k.startswith("HARNESS_")}
    env["HARNESS_SECRET_DIR"] = str(sdir)
    procs = [subprocess.Popen([PY, "-I", str(STORE), "put", name], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True, env=env) for _ in range(n)]
    return [p.communicate("dummy-race-value-%d" % i, timeout=120)[0].strip() for i, p in enumerate(procs)]


def test_f_no_temp_file_left_after_put_and_second_batch_one_created():
    sdir = new_sdir()
    r = run_store(["put", "TMP_KEY"], DUMMY1, sdir)
    assert r.stdout.strip() == "created"
    assert sorted(os.listdir(sdir)) == ["TMP_KEY"]
    first = _race(sdir, "BATCH_ONE")
    second = _race(sdir, "BATCH_TWO")
    assert first.count("created") == 1 and first.count("exists") == 5, first
    assert second.count("created") == 1 and second.count("exists") == 5, second
    assert _race(sdir, "BATCH_ONE").count("created") == 0
    assert sorted(os.listdir(sdir)) == ["BATCH_ONE", "BATCH_TWO", "TMP_KEY"]
    assert not [n for n in os.listdir(sdir) if n.startswith(".put-")]


def _f_device_and_newline_names_refused_create_nothing(bad):
    sdir = new_sdir()
    r = run_store(["put", bad], DUMMY1, sdir)
    assert r.returncode != 0
    assert "created" not in r.stdout
    assert DUMMY1 not in r.stdout + r.stderr
    assert not sdir.exists() or os.listdir(sdir) == []
    assert not (sdir.parent / "NUL.txt").exists()


cases(_f_device_and_newline_names_refused_create_nothing, nul_upper="NUL", nul_lower="nul", con="CON", com1="COM1",
      lf="KEY\n", crlf="KEY\r\n", leading_space=" KEY")


def test_f_operator_prohibition_lone_apostrophe_refused():
    run, blocked = ledger_env()
    r = run("block", "ST-T1", "--class", "OPERATOR", "--case", "prohibition", "--cause", "operator's approval needed here")
    assert r.returncode != 0
    assert blocked() is None


def test_f_external_with_case_refused():
    run, blocked = ledger_env()
    r = run("block", "ST-T1", "--class", "EXTERNAL", "--case", "money", "--cause", "service returned HTTP 503 twice")
    assert r.returncode != 0
    assert blocked() is None


# ---------- G: secret_store without os.link, git errors, log, crash, non-ASCII ----------
def _load_store():
    import importlib.util
    spec = importlib.util.spec_from_file_location("secret_store_under_test", str(STORE))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _run_store_cwd(args, d, cwd, stdin=b""):
    env = {k: v for k, v in os.environ.items() if not k.startswith("HARNESS_")}
    env["HARNESS_SECRET_DIR"] = str(d)
    return subprocess.run([PY, "-I", str(STORE)] + args, input=stdin, capture_output=True, env=env, cwd=str(cwd), timeout=60)


def test_g_put_without_os_link_still_publishes_and_never_overwrites():
    sdir = new_sdir()
    mod = _load_store()

    def no_link(*a, **k):
        raise OSError("link not supported")
    with mock.patch.dict(os.environ, {"HARNESS_SECRET_DIR": str(sdir)}), mock.patch.object(os, "link", no_link):
        assert mod.put("NOLINK_KEY", DUMMY1) == "created"
        assert mod.put("NOLINK_KEY", DUMMY2) == "exists"
    assert (sdir / "NOLINK_KEY").read_bytes() == DUMMY1.encode("utf-8")
    assert not [n for n in os.listdir(sdir) if n.startswith(".put-")]


def test_g_git_error_other_than_not_a_repo_refuses_and_writes_nothing():
    sdir = new_sdir()
    mod = _load_store()

    def fake_run(*a, **k):
        return subprocess.CompletedProcess(a[0], 128, stdout="", stderr="fatal: detected dubious ownership")
    with mock.patch.dict(os.environ, {"HARNESS_SECRET_DIR": str(sdir)}), mock.patch.object(subprocess, "run", fake_run):
        try:
            mod.put("GITERR_KEY", DUMMY1)
        except SystemExit as e:
            assert e.code not in (0, None), e.code
        else:
            raise AssertionError("put did not exit")
    assert not sdir.exists() or os.listdir(sdir) == []


def test_g_log_unknown_name_fails_and_leaves_decision_log_untouched():
    sdir, tmp_path = new_sdir(), new_dir()
    (tmp_path / "core").mkdir()
    log = tmp_path / "core" / "DECISION_LOG.md"
    log.write_bytes(b"# Decisions\n")
    r = _run_store_cwd(["log", "NEVER_STORED"], sdir, tmp_path)
    assert r.returncode != 0
    assert log.read_bytes() == b"# Decisions\n"


def test_g_log_twice_on_stored_name_appends_exactly_one_line():
    sdir, tmp_path = new_sdir(), new_dir()
    (tmp_path / "core").mkdir()
    log = tmp_path / "core" / "DECISION_LOG.md"
    log.write_bytes(b"# Decisions\n")
    assert _run_store_cwd(["put", "LOGGED_KEY"], sdir, tmp_path, DUMMY1.encode()).stdout.strip() == b"created"
    assert _run_store_cwd(["log", "LOGGED_KEY"], sdir, tmp_path).returncode == 0
    assert _run_store_cwd(["log", "LOGGED_KEY"], sdir, tmp_path).returncode == 0
    lines = [l for l in log.read_text(encoding="utf-8").splitlines() if "LOGGED_KEY" in l]
    assert len(lines) == 1, lines
    assert DUMMY1 not in log.read_text(encoding="utf-8")


def test_g_crash_between_temp_write_and_publish_leaves_nothing():
    sdir = new_sdir()
    mod = _load_store()

    def boom(*a, **k):
        raise RuntimeError("simulated crash")
    with mock.patch.dict(os.environ, {"HARNESS_SECRET_DIR": str(sdir)}):
        with mock.patch.object(os, "link", boom), mock.patch.object(os, "rename", boom):
            try:
                mod.put("CRASH_KEY", DUMMY1)
            except RuntimeError:
                pass
            else:
                raise AssertionError("the simulated crash did not reach the caller")
        assert os.listdir(sdir) == []
        assert mod.put("CRASH_KEY", DUMMY2) == "created"
    assert (sdir / "CRASH_KEY").read_bytes() == DUMMY2.encode("utf-8")


def test_g_non_ascii_utf8_value_stored_byte_exact_and_not_printed():
    sdir, tmp_path = new_sdir(), new_dir()
    raw = "секрет-ключ-ÄÖ-日本語-\u20ac".encode("utf-8")
    r = _run_store_cwd(["put", "UNI_KEY"], sdir, tmp_path, raw + b"\n")
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == b"created"
    assert (sdir / "UNI_KEY").read_bytes() == raw
    assert raw not in r.stdout + r.stderr
    assert "секрет".encode("utf-8") not in r.stdout + r.stderr


# ---------- H: no-hardlink race, git not startable, stale lock (GPT-PM F1-F3) ----------
WRAPPER_TMPL = '''import importlib.util, os, subprocess, sys
{patch}
spec = importlib.util.spec_from_file_location("secret_store_wrapped", {store!r})
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
sys.exit(mod.main(sys.argv[1:]))
'''
PATCH_NO_LINK = '''def _nolink(*a, **k):
    raise OSError("hard links not supported")
os.link = _nolink'''
PATCH_NO_GIT = '''def _nogit(*a, **k):
    raise FileNotFoundError("git not found")
subprocess.run = _nogit'''


def _wrapper(patch):
    d = Path(tempfile.mkdtemp(prefix="h_wrapper_"))
    w = d / "wrapper.py"
    w.write_text(WRAPPER_TMPL.format(patch=patch, store=str(STORE)), encoding="utf-8")
    return w


def _wenv(sdir):
    env = {k: v for k, v in os.environ.items() if not k.startswith("HARNESS_")}
    env["HARNESS_SECRET_DIR"] = str(sdir)
    return env


def _wrun(w, args, sdir, value=""):
    return subprocess.run([PY, "-I", str(w)] + args, input=value, capture_output=True, text=True, env=_wenv(sdir), timeout=60)


def test_h1_no_hardlink_eight_concurrent_puts_one_created_value_matches_winner():
    w = _wrapper(PATCH_NO_LINK)
    sdir = Path(tempfile.mkdtemp(prefix="h1_secrets_")) / "store"
    sdir.mkdir()
    values = ["dummy-h1-value-%d-XYZ" % i for i in range(8)]
    procs = [subprocess.Popen([PY, "-I", str(w), "put", "SAMEKEY"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True, env=_wenv(sdir)) for _ in values]
    results = []
    for p, v in zip(procs, values):
        o, e = p.communicate(v, timeout=120)
        results.append((v, o.strip(), p.returncode, e))
    outs = [r[1] for r in results]
    assert all(r[2] == 0 for r in results), results
    assert outs.count("created") == 1, outs
    assert outs.count("exists") == 7, outs
    winner = [r[0] for r in results if r[1] == "created"][0]
    assert (sdir / "SAMEKEY").read_bytes() == winner.encode("utf-8")
    left = sorted(os.listdir(sdir))
    assert left == ["SAMEKEY"], left
    assert not [n for n in left if n.startswith(".put-") or n.endswith(".lock")]


def test_h2_git_not_startable_inside_git_marker_refused_creates_nothing():
    w = _wrapper(PATCH_NO_GIT)
    base = Path(tempfile.mkdtemp(prefix="h2_repo_"))
    (base / ".git").mkdir()
    sdir = base / "sub" / "store"
    r = _wrun(w, ["put", "GITLESS_KEY"], sdir, DUMMY1)
    assert r.returncode != 0
    assert "created" not in r.stdout
    assert not sdir.exists()
    assert not (base / "sub").exists()
    assert sorted(os.listdir(base)) == [".git"]
    assert DUMMY1 not in r.stdout + r.stderr


def _no_marker_base(prefix):
    base = Path(tempfile.mkdtemp(prefix=prefix))
    assert not any((q / ".git").exists() for q in (base, *base.parents)), "temp dir lies inside a git work tree"
    return base


def test_h2_git_not_startable_no_marker_custom_dir_refused_creates_nothing():
    w = _wrapper(PATCH_NO_GIT)
    base = _no_marker_base("h2_plain_")
    sdir = base / "store"
    r = _wrun(w, ["put", "PLAIN_KEY"], sdir, DUMMY1)
    assert r.returncode != 0
    assert "created" not in r.stdout
    assert not sdir.exists()
    assert os.listdir(base) == []
    assert DUMMY1 not in r.stdout + r.stderr


def test_h2_empty_path_no_marker_custom_dir_refused_creates_nothing():
    base = _no_marker_base("h2_plainpath_")
    sdir = base / "store"
    env = _wenv(sdir)
    env["PATH"] = ""
    r = subprocess.run([PY, "-I", str(STORE), "put", "PLAIN_KEY"], input=DUMMY1, capture_output=True, text=True, env=env, timeout=60)
    assert r.returncode != 0
    assert "created" not in r.stdout
    assert not sdir.exists()


def _home_env(home):
    env = {k: v for k, v in os.environ.items() if not k.startswith("HARNESS_") and not k.startswith("GIT_")}
    env["USERPROFILE"] = str(home)
    env["HOME"] = str(home)
    env.pop("HOMEDRIVE", None)
    env.pop("HOMEPATH", None)
    return env


def test_h2_git_not_startable_default_dir_refused_creates_nothing():
    w = _wrapper(PATCH_NO_GIT)
    home = _no_marker_base("h2_home_")
    r = subprocess.run([PY, "-I", str(w), "put", "DEF_KEY"], input=DUMMY1, capture_output=True, text=True, env=_home_env(home), timeout=60)
    assert r.returncode != 0
    assert "created" not in r.stdout
    assert not (home / ".harness-secrets").exists()
    assert os.listdir(home) == []
    assert DUMMY1 not in r.stdout + r.stderr


def test_h2_empty_path_default_dir_refused_creates_nothing():
    home = _no_marker_base("h2_homepath_")
    env = _home_env(home)
    env["PATH"] = ""
    r = subprocess.run([PY, "-I", str(STORE), "put", "DEF_KEY"], input=DUMMY1, capture_output=True, text=True, env=env, timeout=60)
    assert r.returncode != 0
    assert "created" not in r.stdout
    assert os.listdir(home) == []


def test_h2_default_dir_outside_any_repo_with_working_git_still_created():
    if not shutil.which("git"):
        raise hv2.Skip("git not installed")
    home = _no_marker_base("h2_homegit_")
    r = subprocess.run([PY, "-I", str(STORE), "put", "DEF_KEY"], input=DUMMY1, capture_output=True, text=True, env=_home_env(home), timeout=60)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "created"
    assert (home / ".harness-secrets" / "DEF_KEY").read_bytes() == DUMMY1.encode("utf-8")


def test_h2_gptpm_default_dir_is_external_git_work_tree_git_not_startable_refused():
    git = shutil.which("git")
    if not git:
        raise hv2.Skip("git not installed, cannot create the external bare repository")
    w = _wrapper(PATCH_NO_GIT)
    home = _no_marker_base("h2_gptpm_home_")
    bare_base = _no_marker_base("h2_gptpm_bare_")
    bare = bare_base / "bare.git"
    subprocess.run([git, "init", "--bare", str(bare)], check=True, capture_output=True, timeout=60)
    tree = home / ".harness-secrets"
    env = _home_env(home)
    env["GIT_DIR"] = str(bare)
    env["GIT_WORK_TREE"] = str(tree)
    assert not any((q / ".git").exists() for q in (tree, *tree.parents))
    r = subprocess.run([PY, "-I", str(w), "put", "GPTPM_KEY"], input=DUMMY1, capture_output=True, text=True, env=env, timeout=60)
    assert r.returncode != 0
    assert "created" not in r.stdout
    assert not tree.exists() or os.listdir(tree) == []
    assert DUMMY1 not in r.stdout + r.stderr


def test_h2_external_git_dir_work_tree_git_not_startable_refused():
    git = shutil.which("git")
    if not git:
        raise hv2.Skip("git not installed, cannot create the external bare repository")
    w = _wrapper(PATCH_NO_GIT)
    base = _no_marker_base("h2_ext_")
    bare = base / "bare.git"
    work = base / "work"
    work.mkdir()
    subprocess.run([git, "init", "--bare", str(bare)], check=True, capture_output=True, timeout=60)
    assert not (work / ".git").exists()
    sdir = work / "sub" / "store"
    env = _wenv(sdir)
    env["GIT_DIR"] = str(bare)
    env["GIT_WORK_TREE"] = str(work)
    r = subprocess.run([PY, "-I", str(w), "put", "EXT_KEY"], input=DUMMY1, capture_output=True, text=True, env=env, timeout=60)
    assert r.returncode != 0
    assert "created" not in r.stdout
    assert not (work / "sub").exists()
    assert DUMMY1 not in r.stdout + r.stderr


def test_h2_empty_path_inside_git_marker_refused():
    base = Path(tempfile.mkdtemp(prefix="h2_path_"))
    (base / ".git").mkdir()
    sdir = base / "store"
    env = _wenv(sdir)
    env["PATH"] = ""
    r = subprocess.run([PY, "-I", str(STORE), "put", "PATHLESS_KEY"], input=DUMMY1, capture_output=True, text=True, env=env, timeout=60)
    assert r.returncode != 0
    assert "created" not in r.stdout
    assert not sdir.exists()


def test_h3_leftover_lock_of_any_age_is_never_taken_over_then_deleted_lock_allows_put():
    import time
    w = _wrapper(PATCH_NO_LINK)
    sdir = Path(tempfile.mkdtemp(prefix="h3_secrets_")) / "store"
    sdir.mkdir()
    lock = sdir / "STALE_KEY.lock"
    lock.write_bytes(b"")
    old = lock.stat().st_mtime - 40
    os.utime(lock, (old, old))
    t0 = time.monotonic()
    r = _wrun(w, ["put", "STALE_KEY"], sdir, DUMMY1)
    elapsed = time.monotonic() - t0
    assert r.returncode != 0
    assert "STALE_KEY.lock" in r.stdout + r.stderr
    assert "created" not in r.stdout
    assert 5 <= elapsed < 50, elapsed
    assert not (sdir / "STALE_KEY").exists()
    assert lock.exists()
    lock.unlink()
    r2 = _wrun(w, ["put", "STALE_KEY"], sdir, DUMMY1)
    assert r2.returncode == 0, r2.stderr
    assert r2.stdout.strip() == "created"
    assert (sdir / "STALE_KEY").read_bytes() == DUMMY1.encode("utf-8")
    assert sorted(os.listdir(sdir)) == ["STALE_KEY"]


def test_h3_paused_owner_lock_not_deleted_by_b_and_resumed_owner_does_not_publish():
    w = _wrapper(PATCH_NO_LINK)
    sdir = Path(tempfile.mkdtemp(prefix="h3_pause_")) / "store"
    sdir.mkdir()
    lock = sdir / "PAUSE_KEY.lock"
    lock.write_text("owner-a-token-dummy", encoding="utf-8")
    r = _wrun(w, ["put", "PAUSE_KEY"], sdir, DUMMY2)
    assert r.returncode != 0
    assert "created" not in r.stdout
    assert not (sdir / "PAUSE_KEY").exists()
    assert lock.read_text(encoding="utf-8") == "owner-a-token-dummy"
    # A resumes: its lock now holds somebody else's token, target absent -> A must not publish.
    mod = _load_store()
    d = Path(tempfile.mkdtemp(prefix="h3_resume_"))
    target = d / "RES_KEY"
    tmp = d / ".put-manual"
    tmp.write_bytes(DUMMY2.encode("utf-8"))
    mod._read = lambda p: "another-owner-token"
    orig = os.link
    def no_link(*a, **k):
        raise OSError("link not supported")
    os.link = no_link
    try:
        assert mod._publish(str(tmp), target) == "exists"
    finally:
        os.link = orig
    assert not target.exists()
    assert (d / "RES_KEY.lock").exists()  # not ours any more: left alone
    # target already exists and the lock is foreign: nothing replaced
    target.write_bytes(DUMMY1.encode("utf-8"))
    os.link = no_link
    try:
        assert mod._publish(str(tmp), target) == "exists"
    finally:
        os.link = orig
    assert target.read_bytes() == DUMMY1.encode("utf-8")


def test_h3_fresh_lock_with_existing_target_returns_exists_and_keeps_value():
    w = _wrapper(PATCH_NO_LINK)
    sdir = Path(tempfile.mkdtemp(prefix="h3_fresh_")) / "store"
    sdir.mkdir()
    (sdir / "HELD_KEY").write_bytes(DUMMY1.encode("utf-8"))
    (sdir / "HELD_KEY.lock").write_bytes(b"")
    r = _wrun(w, ["put", "HELD_KEY"], sdir, DUMMY2)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "exists"
    assert (sdir / "HELD_KEY").read_bytes() == DUMMY1.encode("utf-8")
    assert not [n for n in os.listdir(sdir) if n.startswith(".put-")]


def test_h3_fresh_lock_reaches_publish_and_returns_exists_without_overwrite():
    # put() short-circuits on an existing target, so call the publish step directly to exercise the lock branch.
    mod = _load_store()
    sdir = Path(tempfile.mkdtemp(prefix="h3_pub_"))
    target = sdir / "PUB_KEY"
    target.write_bytes(DUMMY1.encode("utf-8"))
    (sdir / "PUB_KEY.lock").write_bytes(b"")
    tmp = sdir / ".put-manual"
    tmp.write_bytes(DUMMY2.encode("utf-8"))

    def no_link(*a, **k):
        raise OSError("link not supported")
    orig = os.link
    os.link = no_link
    try:
        assert mod._publish(str(tmp), target) == "exists"
    finally:
        os.link = orig
    assert target.read_bytes() == DUMMY1.encode("utf-8")


if __name__ == "__main__":
    raise SystemExit(hv2.run_all(globals()))
