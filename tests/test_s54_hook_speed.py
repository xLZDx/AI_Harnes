"""HK-HOOK-GROUP.2: the faster Stop / UserPromptSubmit checks must answer as before, never pass on a stale index and
say when they did not finish. The comparison side is `git archive f2ec681` (main before the sprint).
Run: python -u tests/test_s54_hook_speed.py"""
import importlib.util
import json
import os
import random
import shutil
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path

_s = importlib.util.spec_from_file_location("hv2", Path(__file__).resolve().parent / "hv2.py")
h = importlib.util.module_from_spec(_s)
sys.modules["hv2"] = h
_s.loader.exec_module(h)

NEW = h.SRC / "harness" / "hooks"
ROOT = h.fresh("s54speed")
os.environ["HARNESS_HOOK_STATE"] = str(ROOT / "inproc_state")
os.environ["HARNESS_METRICS_DIR"] = str(ROOT / "inproc_metrics")
os.environ["HARNESS_HOOK_CONFIG"] = str(ROOT / "no-config.json")
BASE = "f2ec681"


def old_hooks():
    if not (ROOT / "old" / "harness").is_dir():
        tar = ROOT / "old.tar"
        assert h.git(h.SRC, "archive", "--format=tar", "-o", str(tar), BASE, "harness").rc == 0
        with tarfile.open(tar) as t:
            t.extractall(ROOT / "old", filter="data")
    return ROOT / "old" / "harness" / "hooks"


def env(state, extra=None):
    e = {"HARNESS_HOOK_STATE": str(state), "HARNESS_METRICS_DIR": str(state / "metrics"),
         "HARNESS_HOOK_CONFIG": str(ROOT / "no-config.json")}
    e.update(extra or {})
    return h.base_env(e)


# Runs one hook in its own process, counting what it parses; `patch` sets module constants or slows a function.
DRIVER = r'''
import io, json, sys, time
hooks, name, spec = sys.argv[1], sys.argv[2], json.loads(sys.argv[3])
sys.path.insert(0, hooks)
import _agentio
count = {"lines": 0, "chars": 0, "fed": 0}
real = getattr(_agentio, "_line_records", None)  # the old code has none: nothing to count there
def counting(line, no):
    count["lines"] += 1; count["chars"] += len(line)
    return real(line, no)
if real:
    _agentio._line_records = counting
m = __import__(name)
if name == "unverified_claim_gate" and hasattr(m, "_check_rows"):
    real_check = m._check_rows
    def check(state, chunk):
        count["fed"] += len(chunk)
        return real_check(state, chunk)
    m._check_rows = check
if name == "session_close_gate" and hasattr(m, "_feed_facts"):
    real_feed = m._feed_facts
    def feed(state, chunk):
        count["fed"] += len(chunk)
        return real_feed(state, chunk)
    m._feed_facts = feed
for k, v in spec.get("set", {}).items():
    setattr(m, k, v)
for k, secs in spec.get("slow", {}).items():
    def make(f, secs):
        def slow(*a, **kw):
            time.sleep(secs)
            return f(*a, **kw)
        return slow
    setattr(m, k, make(getattr(m, k), secs))
try:
    m.main()
except SystemExit:
    pass
except AttributeError:
    if not spec.get("row_error"):  # a gate run as a script logs this and lets the turn end
        raise
finally:
    if spec.get("count"):
        open(spec["count"], "w").write(json.dumps(count))
'''


def hook(name, payload, state, hooks=NEW, extra=None, **spec):
    drv = ROOT / "driver.py"
    if not drv.is_file():
        drv.write_text(DRIVER, encoding="utf-8")
    counter = ROOT / f"count-{time.monotonic_ns()}.json"
    spec["count"] = str(counter)
    cp = subprocess.run([h.PY, "-s", "-X", "utf8", str(drv), str(hooks), name, json.dumps(spec)],
                        input=json.dumps(payload), env=env(state, extra), capture_output=True, text=True,
                        encoding="utf-8", errors="replace", timeout=90, cwd=str(ROOT))
    assert cp.returncode == 0, (cp.stdout, cp.stderr)
    out = json.loads(cp.stdout) if cp.stdout.strip() else {}
    return out, json.loads(counter.read_text()), cp


# ---------------------------------------------------------------- log builders
def ts(i):
    return f"2026-05-01T{i // 3600 % 24:02d}:{i // 60 % 60:02d}:{i % 60:02d}.000Z"


def dump(obj, **kw):
    kw.setdefault("separators", (",", ":"))
    kw.setdefault("ensure_ascii", False)
    return json.dumps(obj, **kw)


def user(i, text, **kw):
    return dump({"type": "user", "timestamp": ts(i), "uuid": f"u{i}", "message": {"role": "user", "content": text}, **kw})


def say(i, text):
    return dump({"type": "assistant", "timestamp": ts(i), "uuid": f"a{i}",
                 "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}})


def use(i, name, inp):
    return dump({"type": "assistant", "timestamp": ts(i), "uuid": f"t{i}", "message": {
        "role": "assistant", "content": [{"type": "tool_use", "id": f"id{i}", "name": name, "input": inp}]}})


def result(i, text):
    return dump({"type": "user", "timestamp": ts(i), "uuid": f"r{i}", "message": {
        "role": "user", "content": [{"tool_use_id": f"id{i}", "type": "tool_result", "content": text}]},
        "toolUseResult": {"stdout": text}})


def turn(i, folder):
    return [user(i, f"please fix item {i}"), use(i + 1, "Bash", {"command": f"git -C {folder} status"}),
            result(i + 1, "On branch main"), use(i + 2, "Edit", {"file_path": f"{folder}/a{i}.py", "new_string": "x"}),
            result(i + 2, "ok"), say(i + 3, "done with it")]


def codex(i, payload):
    return dump({"type": "response_item", "timestamp": ts(i), "payload": payload})


def write(name, lines, eol="\n", last=True):
    p = ROOT / "logs" / name
    p.parent.mkdir(exist_ok=True)
    p.write_bytes((eol.join(lines) + (eol if last else "")).encode("utf-8"))
    return p


def project():
    if not hasattr(project, "p"):
        repo = h.mk_repo("s54speed_proj")
        (repo / ".harness").mkdir()
        (repo / ".harness" / "ledger.json").write_text(json.dumps({"sprints": [
            {"id": "S1", "state": "open", "branch": "main", "tasks": [{"id": "T1", "state": "in_progress"}]}]}),
            encoding="utf-8")
        project.p = repo
    return project.p


def corpus():
    """name -> (path, expected texts of whole user rows or None when only the comparison judges)."""
    f = project().as_posix()
    normal = turn(10, f) + turn(20, f) + [user(30, "стоп"), user(31, "продолжай")]
    out = {"normal": (write("normal.jsonl", normal),
                      ["please fix item 10", "please fix item 20", "стоп", "продолжай"])}
    esc = [
        '{"type": "user", "timestamp": "%s", "message": {"role": "user", "content": "spaced \\u003cb\\u003e \\"q\\""}}'
        % ts(1),
        '{"message":{"content":"other key order","role":"user"},"timestamp":"%s","type":"user"}' % ts(2),
        # type and role written fully as escapes: the byte prefilter must still parse these
        '{"type":"\\u0075ser","timestamp":"%s","message":{"role":"\\u0075ser","content":"escaped type"}}' % ts(3),
        '{"type":"assistant","timestamp":"%s","message":{"role":"assistant","content":[{"type":"tool_\\u0075se",'
        '"id":"e1","name":"Edit","input":{"file_path":"%s/escaped.py"}}]}}' % (ts(4), f),
        '{"type": "assistant", "timestamp": "%s", "message": {"role": "assistant", "content": [{"input": '
        '{"command": "git -C %s log \\u003e x"}, "name": "Bash", "type": "tool_use", "id": "e2"}]}}' % (ts(5), f),
    ]
    out["escapes"] = (write("escapes.jsonl", esc), ['spaced <b> "q"', "other key order", "escaped type"])
    bad = turn(40, f) + ["not json at all", '{"type":"user","message":', "[1,2]", "7", ""] + turn(50, f)[1:]
    out["malformed"] = (write("malformed.jsonl", bad), None)
    out["nonobject_last_turn"] = (write("nonobj.jsonl", turn(60, f) + ['"text"', say(65, "x")]), None)
    out["no_newline"] = (write("nonl.jsonl", normal, last=False), out["normal"][1])
    out["crlf"] = (write("crlf.jsonl", normal, eol="\r\n"), out["normal"][1])
    out["cr_only"] = (write("cr.jsonl", normal, eol="\r"), out["normal"][1])
    out["empty"] = (write("empty.jsonl", [], last=False), [])
    out["missing"] = (ROOT / "logs" / "missing.jsonl", [])
    for pad in (0, 1):  # a two byte letter lies on a 64 KiB border counted from the end, for one of the two paddings
        big = "я" * 90_000 + "a" * pad
        out[f"border64k_{pad}"] = (write(f"b64_{pad}.jsonl", [user(70, "first"), use(71, "Bash", {"command": big}),
                                                             user(72, big), say(73, "z" * pad)]), ["first", big])
        wide = "я" * (2_200_000) + "a" * pad
        out[f"border4m_{pad}"] = (write(f"b4m_{pad}.jsonl", [user(80, "first"), say(81, wide),
                                                            user(82, "after")]), ["first", "after"])
    cx = [codex(1, {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "fix the bug"}]}),
          codex(2, {"type": "function_call", "name": "shell", "call_id": "c1",
                    "arguments": dump({"command": f"git -C {f} commit -m 'Task: T1'"})}),
          codex(3, {"type": "function_call_output", "call_id": "c1", "output": "committed abc"}),
          codex(4, {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "готово"}]}),
          codex(5, {"type": "message", "role": "user", "content": [{"type": "input_text",
                                                                  "text": "<environment_context>x</environment_context>"}]}),
          codex(6, {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "stop"}]})]
    out["codex"] = (write("codex.jsonl", cx), None)
    whole = ("\n".join(turn(90, f) + ["junk", user(96, "пауза тут")] + turn(97, f)) + "\n").encode("utf-8")
    rnd = random.Random(54)
    cuts = rnd.sample(range(1, len(whole)), 25) + [whole.index("пауза".encode()) + 1]
    for n, at in enumerate(cuts):
        p = ROOT / "logs" / f"cut{n}.jsonl"
        p.write_bytes(whole[:at])
        out[f"cut{n}@{at}"] = (p, None)
    return out


# The same readers asked in the old and the new hook folder.
PROBE = r'''
import json, sys
from pathlib import Path
hooks, manifest, out = sys.argv[1:4]
sys.path.insert(0, hooks)
import _agentio as a, _turn, unverified_claim_gate as u, session_close_gate as s, closing_claim_gate as c
def keep(rows):
    return [r for r in rows if r.get("kind") == "user" and r.get("whole_user") and r.get("source_id")]
def call(fn):
    try:
        return fn()
    except Exception as e:
        return ["EXC", type(e).__name__, str(e)]
res = {}
for name, path in json.loads(Path(manifest).read_text(encoding="utf-8")).items():
    data = {"transcript_path": path, "cwd": str(Path(path).parent), "session_id": "s"}
    def split():
        if hasattr(a, "user_and_turn_records"):
            users, turn = a.user_and_turn_records(path)
        else:
            users = a.records(path); turn = a._current_turn_records(users)
        return [keep(users), turn]
    def scg():
        roots, mine = s.ledger_projects(data)
        scope, how = s.session_scope(data)
        for _ in range(3):  # the old code starts git per folder and now and then got no answer under load
            branches = s.work_branches(data)
            if branches:
                break
        return [sorted(str(r) for r in roots), sorted(mine), branches, sorted(scope), how]
    row = {
        "records": call(lambda: a.records(path)),
        "split": call(split),
        "current_turn": call(lambda: a.current_turn(path)),
        "last_user": call(lambda: a.last_user_text(path)),
        "paused": call(lambda: a.operator_paused(data)),
        "last_assistant": call(lambda: a.last_assistant_text(data)),
        "snapshot": call(lambda: a._current_operator_snapshot(data)),
        "tool_use": call(lambda: a.tool_use_records(path) if hasattr(a, "tool_use_records")
                         else [r for r in a.records(path) if r.get("kind") == "tool_use"]),
        "read_turn": call(lambda: _turn.read_turn(path)),
        "evidence_claude": call(lambda: u.turn_evidence(Path(path), "claude")),
        "evidence_codex": call(lambda: u.turn_evidence(Path(path), "codex")),
        "session_close": call(scg),
        "worked_dirs": call(lambda: c.worked_dirs(data)),
    }
    if hasattr(s, "_FACTS"):
        s._FACTS.clear()
    row["session_close_again"] = call(scg)  # the second answer comes from the saved index
    res[name] = row
Path(out).write_text(json.dumps(res, default=str), encoding="utf-8")
'''


def probe(hooks, logs, tag):
    drv, man, out = ROOT / "probe.py", ROOT / f"man-{tag}.json", ROOT / f"probe-{tag}.json"
    drv.write_text(PROBE, encoding="utf-8")
    man.write_text(json.dumps({k: str(v[0]) for k, v in logs.items()}), encoding="utf-8")
    cp = subprocess.run([h.PY, "-s", "-X", "utf8", str(drv), str(hooks), str(man), str(out)],
                        env=env(ROOT / f"probe-state-{tag}"), capture_output=True, text=True, timeout=150)
    assert cp.returncode == 0, cp.stderr[-3000:]
    return json.loads(out.read_text(encoding="utf-8"))


# ---------------------------------------------------------------- 1: same answers
def test_p1_readers_answer_as_before_on_every_log():
    logs = corpus()
    old, new = probe(old_hooks(), logs, "old"), probe(NEW, logs, "new")
    diffs = [(n, k) for n in logs for k in old[n] if old[n][k] != new[n][k]]
    assert not diffs, (len(diffs), diffs[:12])
    for name, (_, texts) in logs.items():  # absolute expectations, not only the comparison
        if texts is not None:
            assert [r["text"] for r in new[name]["split"][0]] == texts, (name, [r["text"][:40] for r in new[name]["split"][0]])
    proj = str(project().resolve())
    assert new["normal"]["paused"] is False and new["codex"]["paused"] is True
    assert new["normal"]["last_user"] == "продолжай"
    assert new["normal"]["session_close"][0] == [proj] and new["normal"]["session_close"][2] == ["main"]
    assert [r["input"]["file_path"].rsplit("/", 1)[1] for r in new["escapes"]["tool_use"] if r["name"] == "Edit"] \
        == ["escaped.py"]
    assert new["escapes"]["session_close"][0] == [proj]  # the escaped tool_use row was read
    assert new["codex"]["session_close"][1] == ["T1"]
    assert new["empty"]["records"] == [] and new["missing"]["split"] == [[], []]
    assert new["empty"]["evidence_claude"] == [0, ""] and new["missing"]["evidence_claude"] is None
    assert new["nonobject_last_turn"]["evidence_claude"][:2] == ["EXC", "AttributeError"]
    assert new["normal"]["evidence_claude"] == [0, ""] and new["border64k_0"]["evidence_claude"] is not None


CLAIM = "Everything is done and all checks passed. " * 8


def stop_payload(log, **kw):
    return {"hook_event_name": "Stop", "transcript_path": str(log), "cwd": str(project()), "session_id": "s",
            "last_assistant_message": CLAIM, **kw}


def reason(out):
    return out.get("reason", "")


def test_p1_hook_decisions_as_before():
    f = project().as_posix()
    quoted = CLAIM + "\nEvidence: `3 passed in 0.5s`"
    base = turn(100, f) + [result(102, "3 passed in 0.5s")]
    logs = {"quote_ok": write("h1.jsonl", base), "quote_missing": write("h2.jsonl", turn(110, f)),
            "no_call": write("h3.jsonl", [user(120, "why?"), say(121, "because")]),
            "bad_line": write("h4.jsonl", turn(130, f) + ["junk"]),
            "cut": write("h5.jsonl", base + ['{"type":"assistant","mess'], last=False),
            "crlf": write("h6.jsonl", base, eol="\r\n")}
    want = {"quote_ok": False, "quote_missing": True, "no_call": True, "bad_line": False, "cut": False, "crlf": False}
    for name, log in logs.items():
        payload = stop_payload(log, last_assistant_message=quoted)
        answers = [hook("unverified_claim_gate", payload, h.fresh("s54u"), hooks)[0] for hooks in (old_hooks(), NEW)]
        assert answers[0] == answers[1], (name, answers)
        assert (answers[1].get("decision") == "block") is want[name], (name, answers[1])
    for gate in ("session_close_gate", "closing_claim_gate"):
        payload = stop_payload(logs["quote_ok"], last_assistant_message="Выполнимых задач не осталось")
        answers = [hook(gate, payload, h.fresh("s54g"), hooks)[0] for hooks in (old_hooks(), NEW)]
        assert [a.get("decision") for a in answers] == ["block", "block"], (gate, answers)
        assert reason(answers[0]) == reason(answers[1]) and "T1" in reason(answers[1]), (gate, answers)


def test_p1_prompt_receipt_as_before():
    f = project().as_posix()
    for name, lines in (("plain", turn(140, f) + [user(149, "fix the parser")]),
                        ("malformed", turn(150, f) + ["junk", user(159, "fix the parser")]),
                        ("tool_after", [user(160, "fix the parser"), use(161, "Bash", {"command": "ls"}),
                                        result(161, "a")])):
        log = write(f"p-{name}.jsonl", lines)
        got = []
        for hooks in (old_hooks(), NEW):
            st = h.fresh("s54p")
            payload = {"hook_event_name": "UserPromptSubmit", "session_id": "s", "transcript_path": str(log),
                       "prompt_id": "11111111-1111-4111-8111-111111111111", "prompt": "fix the parser", "cwd": f}
            out = hook("plan_approval_gate", payload, st, hooks)[0]
            marker = st / "plan_approval" / f"{log.stem}.json"
            got.append((out, json.loads(marker.read_text(encoding="utf-8")) if marker.is_file() else None))
        assert got[0] == got[1], (name, got)
        assert got[1][1] and got[1][1].get("prompt_event_frontier", {}).get("source_id"), (name, got[1])


# ---------------------------------------------------------------- 2: the saved index
def agentio():
    sys.path.insert(0, str(NEW))
    import _agentio
    return _agentio


def lines_state(a, log, kind="t"):
    fed = []

    def feed(state, chunk):
        fed.append(len(chunk))
        state["seen"] += chunk.decode("utf-8").splitlines()
        return state

    with log.open("rb") as fh:
        state, tail = a.indexed_log(kind, log, fh, a._file_end(fh), lambda: {"seen": []}, feed)
    return state["seen"], tail, sum(fed)


def index_file(a, log, kind="t"):
    found = [p for p in a.state_dir("transcript_index").glob(f"{kind}-v*.json")]
    assert len(found) == 1, found
    return found[0]


def test_p2_index_follows_growth_rewrite_shortening_and_damage():
    a = agentio()
    for p in a.state_dir("transcript_index").glob("*.json"):
        p.unlink()
    log = write("idx.jsonl", ["aaaa", "bbbb"])
    assert lines_state(a, log) == (["aaaa", "bbbb"], b"", 10)
    assert lines_state(a, log) == (["aaaa", "bbbb"], b"", 0)  # nothing new: nothing parsed
    with log.open("ab") as fh:
        fh.write(b"cccc\nhalf")
    assert lines_state(a, log) == (["aaaa", "bbbb", "cccc"], b"half", 5)
    log.write_bytes(b"aaXa\nbbbb\ncccc\nhalf")  # same length, changed in the covered part
    assert lines_state(a, log)[0] == ["aaXa", "bbbb", "cccc"]
    log.write_bytes(b"zz\n")
    assert lines_state(a, log) == (["zz"], b"", 3)
    log.write_bytes(b"q1\nq2\nq3\n")
    lines_state(a, log)
    idx = index_file(a, log)
    good = json.loads(idx.read_text(encoding="utf-8"))
    for damage in (b"", b"{", b"\xff\xfe", b"[]", b"null",
                   json.dumps({**good, "size": "9"}).encode(), json.dumps({**good, "size": -3}).encode(),
                   json.dumps({**good, "sha256": "0" * 64, "state": {"seen": ["stale"]}}).encode(),
                   json.dumps({**good, "state": {"other": []}}).encode(),
                   json.dumps({**good, "state": {"seen": "stale"}}).encode()):
        idx.write_bytes(damage)
        assert lines_state(a, log)[0] == ["q1", "q2", "q3"], damage
    idx.write_text(json.dumps({**good, "state": {"seen": ["stale"]}}), encoding="utf-8")
    assert lines_state(a, log)[0] == ["stale"]  # the control: the file is really read
    old_version = a.INDEX_VERSIONS.get("t")
    a.INDEX_VERSIONS["t"] = 2  # an index of another version is never read
    try:
        assert lines_state(a, log)[0] == ["q1", "q2", "q3"]
    finally:
        a.INDEX_VERSIONS.pop("t") if old_version is None else a.INDEX_VERSIONS.update(t=old_version)


def test_p2_no_stale_pass_in_the_hooks():
    state = h.fresh("s54stale")
    f = project().as_posix()
    log = write("stale.jsonl", turn(200, f))
    payload = stop_payload(log, last_assistant_message=CLAIM + "\nEvidence: `On branch main`")
    assert hook("unverified_claim_gate", payload, state)[0] == {}
    raw = log.read_bytes()
    log.write_bytes(raw.replace(b"On branch main", b"On branch mXin"))  # same length
    assert hook("unverified_claim_gate", payload, state)[0].get("decision") == "block"
    log.write_bytes(b"x" * (len(raw) - 1) + b"\n")  # now unreadable: judged as such, not from the saved "good"
    assert hook("unverified_claim_gate", payload, state)[0] == {}
    log.write_bytes(raw)  # and the saved "bad" must not stay
    assert hook("unverified_claim_gate", {**payload, "last_assistant_message": CLAIM}, state)[0].get("decision") == "block"
    # session_close: the project tie follows a rewrite of the same length
    other = h.fresh("s54other")
    outside = (h.TMP / "nope-" / "x.py").as_posix()
    inside = f"{f}/{'y' * (len(outside) - len(f) - 4)}.py"
    lines = [user(1, "go"), use(2, "Edit", {"file_path": inside})]
    log = write("stale2.jsonl", lines)
    payload = stop_payload(log, cwd=str(other), last_assistant_message="ok.")
    assert hook("session_close_gate", payload, state)[0].get("decision") == "block"
    size = log.stat().st_size
    write("stale2.jsonl", [user(1, "go"), use(2, "Read", {"file_path": inside})])  # "Edit" and "Read": same length
    assert log.stat().st_size == size
    assert hook("session_close_gate", payload, state)[0] == {}


def test_p2_index_holds_no_message_or_command_text():
    state = h.fresh("s54secret")
    f = project().as_posix()
    mark = "ZZSECRETZZ"
    log = write("secret.jsonl", [user(1, f"{mark}user"), use(2, "Bash", {"command": f"echo {mark}cmd && git commit -m x"}),
                                 result(2, f"{mark}result"), say(3, f"{mark}say"),
                                 use(4, "Edit", {"file_path": f"{f}/k.py", "new_string": f"{mark}content"}),
                                 '{"type":"assistant","message":"%sbadrow"}' % mark])
    payload = stop_payload(log)
    hook("unverified_claim_gate", payload, state, row_error=True)
    hook("session_close_gate", payload, state)
    files = list((state / "transcript_index").iterdir())
    assert sorted(p.name.split("-v")[0] for p in files) == ["readable", "session_close"], files
    for p in files:
        assert mark not in p.read_text(encoding="utf-8"), p.name
    assert "k.py" in "".join(p.read_text(encoding="utf-8") for p in files)  # the index is the one with the facts


# ---------------------------------------------------------------- 3: not the whole log on every call
def test_p3_a_later_call_reads_only_what_is_new():
    f = project().as_posix()
    bulk = []
    for i in range(1500):
        bulk += [say(i * 4, "thinking " * 20), result(i * 4 + 1, "output " * 20), say(i * 4 + 2, "more " * 20)]
    head = turn(1, f) + bulk
    tail = turn(7000, f)
    state = h.fresh("s54count")
    log = write("count.jsonl", head)
    payload = stop_payload(log)
    hook("session_close_gate", payload, state)
    hook("unverified_claim_gate", payload, state)
    with log.open("ab") as fh:
        fh.write(("\n".join(tail) + "\n").encode("utf-8"))
    added = sum(len(x.encode("utf-8")) + 1 for x in tail)
    total = len(head) + len(tail)
    assert total > 4500
    got = {}
    for gate in ("session_close_gate", "unverified_claim_gate"):
        got[gate] = hook(gate, payload, state)[1]
        assert got[gate]["fed"] == added, (gate, got[gate], added)
        assert got[gate]["lines"] <= 30, (gate, got[gate])
    for gate in ("closing_claim_gate", "plan_approval_gate"):
        p = payload if gate == "closing_claim_gate" else {
            "hook_event_name": "UserPromptSubmit", "session_id": "s", "transcript_path": str(log), "cwd": f,
            "prompt_id": "22222222-2222-4222-8222-222222222222", "prompt": "please fix item 7000"}
        if gate == "closing_claim_gate":
            p = {**p, "last_assistant_message": "Выполнимых задач не осталось"}
        got[gate] = hook(gate, p, state)[1]
        assert 0 < got[gate]["lines"] <= 60, (gate, got[gate], total)
    print("   parsed per later call:", {k: v["lines"] for k, v in got.items()}, "of", total, "lines")


# ---------------------------------------------------------------- 4: worktree_policy
FAKE_CS = r'''
using System; using System.Diagnostics; using System.IO; using System.Threading;
class G { static int Main() {
  string line = Environment.CommandLine; int i = line[0] == '"' ? line.IndexOf('"', 1) + 1 : line.IndexOf(' ');
  string args = i < 0 || i >= line.Length ? "" : line.Substring(i).Trim();
  File.AppendAllText(Environment.GetEnvironmentVariable("FAKEGIT_LOG"), args + "\n");
  string slow = Environment.GetEnvironmentVariable("FAKEGIT_SLOW");
  if (slow != null && args.Contains(slow)) Thread.Sleep(3000);
  string fail = Environment.GetEnvironmentVariable("FAKEGIT_FAIL");
  if (fail != null && args.Contains(fail)) return 128;
  var p = new ProcessStartInfo(Environment.GetEnvironmentVariable("FAKEGIT_REAL"), args); p.UseShellExecute = false;
  var c = Process.Start(p); c.WaitForExit(); return c.ExitCode; } }
'''


def fake_git():
    d = ROOT / "fakegit"
    if not (d / "git.exe").is_file():
        d.mkdir(exist_ok=True)
        (d / "git.cs").write_text(FAKE_CS, encoding="utf-8")
        csc = r"C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe"
        cp = subprocess.run([csc, "/nologo", f"/out:{d / 'git.exe'}", str(d / "git.cs")], capture_output=True, text=True)
        assert cp.returncode == 0, cp.stdout
    return d


class World:
    """A repository, scratch worktrees and a private scratch ledger."""

    def __init__(self):
        self.repo = h.mk_repo("s54wt")
        self.state = h.fresh("s54wtstate")
        self.n = 0

    def g(self, cwd, *args):
        r = h.git(cwd, *args)
        assert r.rc == 0, (args, r.all)
        return r.out.strip()

    def add(self, name, *args):
        path = self.state / "scratch" / name
        start = self.g(self.repo, "rev-parse", "HEAD")
        self.g(self.repo, "worktree", "add", "-q", *(args or ("-b", name)), str(path), "main")
        self.state.joinpath("worktree_policy").mkdir(exist_ok=True)
        with (self.state / "worktree_policy" / "scratch.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"sid": "s", "path": str(path), "start_head": start,
                                 "ts": "2099-01-01T00:00:00+00:00"}) + "\n")
        return path

    def merge(self, ref):
        self.g(self.repo, "merge", "-q", "--no-ff", "-m", f"merge {ref}", ref)

    def call(self, event, extra=None, **spec):
        """(output, git command lines the hook started)."""
        self.n += 1
        log = self.state / f"git-{self.n}.log"
        e = {"PATH": str(fake_git()) + os.pathsep + os.environ["PATH"], "FAKEGIT_LOG": str(log),
             "FAKEGIT_REAL": shutil.which("git"),
             "CLAUDE_WORKTREE_POLICY_STATE": str(self.state / "worktree_policy")}
        e.update(extra or {})
        payload = {"hook_event_name": event, "session_id": "s", "cwd": str(self.repo), "prompt": "hi",
                   "last_assistant_message": f"message {self.n}"}
        out = hook("worktree_policy", payload, self.state, extra=e, **spec)[0]
        return out, log.read_text(encoding="utf-8").splitlines() if log.is_file() else []

    def stop(self, **kw):
        return self.call("Stop", **kw)

    def reminder(self, **kw):
        out, gits = self.call("UserPromptSubmit", **kw)
        return out.get("hookSpecificOutput", {}).get("additionalContext", ""), gits


def test_p4_fresh_worktree_is_never_merged_even_from_another_branch():
    w = World()
    w.g(w.repo, "switch", "-q", "-c", "other")
    h.commit(w.repo, "o.txt", "o\n", "on other")  # the session stands here; its HEAD is not the worktree's HEAD
    wt = w.add("fresh")
    out, gits = w.stop()
    assert out == {} and gits == [], (out, gits)
    ctx, gits = w.reminder()
    assert ctx == "" and gits == [], (ctx, gits)
    (wt / "README.md").write_text("changed\n", encoding="utf-8")
    assert w.stop()[0] == {}
    (w.state / "worktree_policy" / "ancestor.json").unlink(missing_ok=True)
    shutil.rmtree(Path(w.g(wt, "rev-parse", "--absolute-git-dir")) / "logs")  # creation commit unknown
    out = w.stop()[0]
    assert out.get("decision") != "block" and str(wt).lower() in out.get("systemMessage", "").lower(), out
    assert "creation commit cannot be read" in out["systemMessage"], out


def test_p4_merged_blocks_only_when_clean_and_cache_follows_the_repo():
    w = World()
    wt = w.add("work")
    assert w.stop()[0] == {}
    h.commit(wt, "w.txt", "1\n", "work 1")
    out, gits = w.stop()
    assert out == {} and any("rev-list" in g for g in gits), (out, gits)  # the fake git is really the one used
    assert w.stop() == ({}, []) and w.reminder() == ("", [])
    w.merge("work")
    out, gits = w.stop()
    assert out.get("decision") == "block" and str(wt).lower() in out["reason"].lower(), (out, gits)
    assert "git worktree remove" in out["reason"]
    ctx, gits = w.reminder()
    assert "(merged, still present)" in ctx and gits == [], (ctx, gits)
    out, gits = w.stop()  # unchanged: only the cleanliness is asked again
    assert out.get("decision") == "block" and len(gits) == 1 and "status" in gits[0], (out, gits)
    (wt / "w.txt").write_text("dirty\n", encoding="utf-8")
    assert w.stop()[0] == {}
    w.g(wt, "checkout", "-q", "w.txt")
    (wt / "new.txt").write_text("u\n", encoding="utf-8")
    assert w.stop()[0] == {}
    (wt / "new.txt").unlink()
    w.g(w.repo, "pack-refs", "--all", "--prune")
    assert w.stop()[0].get("decision") == "block" and "(merged" in w.reminder()[0]
    h.commit(wt, "w.txt", "2\n", "work 2")  # own commit after the merge (packed refs, now a loose one over it)
    assert w.stop()[0] == {} and w.reminder()[0] == ""
    w.g(wt, "checkout", "-q", "--detach")
    assert w.stop()[0] == {}
    w.merge("work")
    assert w.stop()[0].get("decision") == "block"
    h.commit(wt, "w.txt", "3\n", "detached work")
    assert w.stop()[0] == {} and w.reminder()[0] == ""
    w.merge(w.g(wt, "rev-parse", "HEAD"))
    w.g(w.repo, "pack-refs", "--all", "--prune")
    assert w.stop()[0].get("decision") == "block" and "(merged" in w.reminder()[0]


def test_p4_git_failure_or_time_limit_names_the_folder_and_orders_nothing():
    w = World()
    wt = w.add("work")
    h.commit(wt, "w.txt", "1\n", "work 1")
    w.merge("work")

    def unknown(out, why):
        msg = out.get("systemMessage", "")
        assert out.get("decision") != "block" and "NOT checked" in msg and why in msg, out
        assert str(wt).lower() in msg.lower(), out

    unknown(w.stop(extra={"FAKEGIT_FAIL": " "})[0], "git failed")  # no ancestor answer yet
    ctx = w.reminder(extra={"FAKEGIT_FAIL": " "})[0]
    assert "merge check failed for 1 folder" in ctx and "(merged" not in ctx, ctx
    unknown(w.stop(set={"TIME_BUDGET_S": 0.0})[0], "time limit reached")
    assert "time limit; 1 folder(s) were not checked" in w.reminder(set={"TIME_BUDGET_S": 0.0})[0]
    unknown(w.stop(extra={"FAKEGIT_SLOW": "rev-list"}, set={"TIME_BUDGET_S": 1.5})[0], "time limit reached")
    assert w.stop()[0].get("decision") == "block"  # positive control; the ancestor answer is now cached
    unknown(w.stop(extra={"FAKEGIT_FAIL": "status"})[0], "git failed")
    unknown(w.stop(extra={"FAKEGIT_SLOW": "status"}, set={"TIME_BUDGET_S": 1.5})[0], "time limit reached")


# ---------------------------------------------------------------- 5: time limits
def big_log(name):
    f = project().as_posix()
    filler = [say(i, "w" * 3000) for i in range(3000)]  # about 9 MB: more than two index blocks
    return write(name, filler + turn(9000, f))


def test_p5_session_close_says_when_it_did_not_finish_and_continues():
    state = h.fresh("s54limit")
    log = big_log("limit.jsonl")
    payload = stop_payload(log, last_assistant_message="ok.")
    fed = []
    for _ in range(5):
        out, count, _cp = hook("session_close_gate", payload, state, set={"TIME_LIMIT_S": 0.0})
        fed.append(count["fed"])
        if out.get("decision") == "block":
            break
        msg = out.get("systemMessage", "")
        assert "did not finish" in msg and "NOT fully checked" in msg, out
    assert out.get("decision") == "block" and "T1" in out["reason"], out
    assert len(fed) >= 2 and sum(fed) == log.stat().st_size, fed  # each stop went on where the last one ended


def test_p5_time_gone_in_branch_reading_still_checks_tasks():
    out = hook("session_close_gate", stop_payload(write("br.jsonl", turn(1, project().as_posix())),
                                                  last_assistant_message="ok."),
               h.fresh("s54br"), set={"TIME_LIMIT_S": 1.0}, slow={"_branch_of": 1.3})[0]
    assert out.get("decision") == "block" and "T1" in out["reason"], out
    assert "while reading branches" in out["reason"], out


def test_p5_waiting_for_the_lock_is_not_counted():
    a = agentio()
    state = h.fresh("s54lock")
    (state / "session_close").mkdir()
    held = threading.Event()

    def hold():
        with a.file_lock(state / "session_close" / "session_close_state.json") as got:
            assert got
            held.set()
            time.sleep(2.6)

    t = threading.Thread(target=hold)
    t.start()
    held.wait(5)
    t0 = time.monotonic()
    out = hook("session_close_gate", stop_payload(write("lk.jsonl", turn(1, project().as_posix())),
                                                  last_assistant_message="ok."),
               state, set={"TIME_LIMIT_S": 1.5})[0]
    waited = time.monotonic() - t0
    t.join()
    assert waited > 2.0, waited
    assert out.get("decision") == "block" and "time limit" not in out["reason"], out


def test_p5_unverified_says_not_checked_and_continues():
    state = h.fresh("s54uv")
    log = big_log("uv.jsonl")
    payload = stop_payload(log, last_assistant_message=CLAIM + "\nEvidence: `never in any result`")
    seen = []
    for _ in range(5):
        out, count, _cp = hook("unverified_claim_gate", payload, state, set={"TIME_LIMIT_S": 0.0})
        seen.append(count["fed"])
        if out.get("decision") == "block":
            break
        assert "NOT checked" in out.get("systemMessage", ""), out
    assert out.get("decision") == "block" and "never in any result" in out["reason"], out
    assert len(seen) >= 2 and sum(seen) == log.stat().st_size, seen


# ---------------------------------------------------------------- 6: decision_explain_gate
LONG = r'''
import json, sys, time
sys.path.insert(0, sys.argv[1])
import decision_explain_gate as d
from pathlib import Path
base = Path(sys.argv[2])
out = {}
for name, line in (("dash", "-" * 5000), ("equals", "=" * 5000), ("pipe", "|" * 5000), ("stars", "*" * 5000),
                   ("spaced", "- " * 2500), ("table", "|---" * 1250), ("hash", "#" * 5000)):
    p = base / name
    p.mkdir()
    (p / "DECISION_LOG.md").write_text(line + "\n" + line + " QX-7: tail\n## AB-1: kept\n", encoding="utf-8")
    t = time.perf_counter()
    codes = d.project_codes(str(p))
    out[name] = [time.perf_counter() - t, sorted(codes)]
print(json.dumps(out))
'''


def test_p6_long_ruler_lines_are_fast():
    drv = ROOT / "long.py"
    drv.write_text(LONG, encoding="utf-8")
    cp = subprocess.run([h.PY, "-s", str(drv), str(NEW), str(h.fresh("s54long"))], env=env(h.fresh("s54longst")),
                        capture_output=True, text=True, timeout=60)
    assert cp.returncode == 0, cp.stderr
    for name, (secs, codes) in json.loads(cp.stdout).items():
        assert secs < 2.0, (name, secs)
        assert "AB-1" in codes, (name, codes)
        if name not in ("equals",):  # "=" was never a decoration, so the code after it is not at the line start
            assert "QX-7" in codes, (name, codes)
        else:
            assert "QX-7" not in codes, codes


def test_p6_same_lines_are_recognised_as_before():
    expected = {"# A-1: x": "A-1", "## **B-2** — x": "B-2", "- C-3. x": "C-3", "  * D-4) x": "D-4", "> E-5 | x": "E-5",
                "| F-6 | x |": "F-6", "|-|-| G-7": "G-7", "- - - H-8": "H-8", "#> *- I-9:": "I-9", "J-10": "J-10",
                "--**K-11**": "K-11", "= L-12": None, "word M-13": None, "-x N-14": None, "O-15xy": None,
                "P-16b: x": "P-16B", "   ": None, "Q - 17": None}
    rnd = random.Random(6)
    lines = list(expected) + ["".join(rnd.choice(["#", ">", "*", "-", "|", " ", "\t", "=", "a", "AB-1", ":", ".", "**"])
                                      for _ in range(rnd.randint(1, 9))) for _ in range(20000)]
    found = []
    for tag, hooks in (("old", old_hooks()), ("new", NEW)):
        spec = importlib.util.spec_from_file_location(f"deg_{tag}", hooks / "decision_explain_gate.py")
        mod = importlib.util.module_from_spec(spec)
        sys.path.insert(0, str(hooks))
        spec.loader.exec_module(mod)
        sys.path.remove(str(hooks))
        found.append([(m.group(1).upper() if (m := mod.LOG_CODE_RE.match(x)) else None) for x in lines])
    for line, want, got in zip(expected, expected.values(), found[1]):
        assert got == want, (line, got, want)
    diff = [(x, o, n) for x, o, n in zip(lines, *found) if o != n]
    assert not diff, diff[:10]
    assert sum(1 for x in found[1] if x == "AB-1") > 100  # the random lines do exercise matches


if __name__ == "__main__":
    only = sys.argv[1:]
    g = {k: v for k, v in globals().items() if not only or any(o in k for o in only)}
    old_hooks()
    started = time.monotonic()
    rc = h.run_all(g)
    print(f"elapsed {time.monotonic() - started:.0f} s")
    sys.exit(rc)
