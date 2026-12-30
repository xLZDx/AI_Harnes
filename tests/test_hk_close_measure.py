"""Functional tests for HK-CLOSE-2 (backlog B207): the measurement record, the harder seeded set with its scorer,
and tools/external_review.py against a fake server on 127.0.0.1. No outside network and no real key.

Expected values: the published table of docs/REVIEWER_MEASUREMENT_2026-12-30.md, the raw inputs, and the line numbers
of the seeded defects as read in bench/hard_cases.
Run: python -I tests/test_hk_close_measure.py"""
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import hv2  # noqa: E402

ROOT = HERE.parent
BENCH = ROOT / "bench"
RECORD_SCRIPT = BENCH / "measurement_record.py"
SCORE = BENCH / "hard_score.py"
REVIEW = ROOT / "tools" / "external_review.py"
PY = sys.executable
KEY = "test-key-FAKE-0123456789"


def script(path, *args, env=None, cwd=None, timeout=60):
    base = {k: v for k, v in os.environ.items()
            if not k.startswith(("EXTERNAL_REVIEW_", "HARNESS_")) and not k.lower().endswith("_proxy")}
    base.update(PYTHONIOENCODING="utf-8", **(env or {}))
    return subprocess.run([PY, "-I", str(path), *map(str, args)], capture_output=True, text=True, encoding="utf-8",
                          errors="replace", env=base, cwd=str(cwd or ROOT), timeout=timeout)


# ---------- B207: the record ----------
def message(request, ts, text, direction="inbound", project="harness_v2", reply=None):
    return json.dumps({"direction": direction, "project": project, "reviewRequestId": request,
                       "replyId": reply or f"r-{request}-{ts}", "timestamp": ts, "text": text})


def build_record(d, *log_lines):
    log = d / "messages.jsonl"
    log.write_text("".join(x + "\n" for x in log_lines), encoding="utf-8")
    out = d / "record.json"
    p = script(RECORD_SCRIPT, "--messages", log, "--cases", d / "no-cases", "--out", out)
    assert p.returncode == 0, p.stderr
    return out


def test_record_counts_one_row_per_negative_request_before_the_cutoff():
    d = hv2.fresh("cm-log")
    out = build_record(
        d,
        message("a", "2026-12-01T00:00:00Z", "The bug is in harness/hooks/x.py.\nVERDICT: REVISE"),
        message("a", "2026-12-02T00:00:00Z", "Still wrong: docs/PLAN.md is stale.\nVERDICT: REVISE", reply="newest"),
        message("b", "2026-12-03T00:00:00Z", "No tests cover this.\nVERDICT: REVISE", project="harness_v2-149a77"),
        message("c", "2026-12-04T00:00:00Z", "All good.\nVERDICT: APPROVE"),
        message("d", "2026-12-30T10:02:36Z", "x.py fails\nVERDICT: REVISE"),
        message("e", "2026-12-05T00:00:00Z", "x.py fails\nVERDICT: REVISE", direction="outbound"),
        message("f", "2026-12-05T00:00:00Z", "x.py fails\nVERDICT: REVISE", project="other"),
        '{"inbound" harness_v2 broken line')
    ext = json.loads(out.read_text(encoding="utf-8"))["external_verdicts"]
    assert [(r["request_id"], r["category"]) for r in ext["verdicts"]] == [("a", "docs"), ("b", "tests")]
    assert ext["totals"]["negative_requests"] == 2 and ext["totals"]["negative_replies"] == 3
    assert ext["verdicts"][0]["reply_id"] == "newest"
    for r in ext["verdicts"]:
        assert r["reviewer_model"] == r["request_prompt_version"] == "unknown"
    assert "stale" not in out.read_text(encoding="utf-8"), "the verdict text is stored"


def test_record_is_reproducible_and_needs_the_log():
    lines = (message("a", "2026-12-01T00:00:00Z", "x.py is wrong\nVERDICT: REVISE"),)
    one, two = (build_record(hv2.fresh(f"cm-rep{i}"), *lines) for i in (1, 2))
    assert one.read_bytes() == two.read_bytes()
    d = hv2.fresh("cm-nolog")
    p = script(RECORD_SCRIPT, "--messages", d / "absent.jsonl", "--out", d / "out.json")
    assert p.returncode == 2 and not (d / "out.json").exists(), p.stderr


def test_committed_record_matches_the_published_figures_and_raw_runs():
    rec = json.loads((BENCH / "measurement_record_2026-12-30.json").read_text(encoding="utf-8"))
    ext, seeded = rec["external_verdicts"], rec["seeded_runs"]
    rows = ext["verdicts"]
    assert len(rows) == 160 == ext["totals"]["negative_requests"] == len({r["request_id"] for r in rows})
    assert ext["totals"]["negative_replies"] == 178
    by = {}
    for r in rows:
        by[r["category"]] = by.get(r["category"], 0) + 1
        assert r["reviewer_model"] and r["request_prompt_version"] and r["verdict"] and len(r["text_sha256"]) == 64
        assert r["timestamp"] < "2026-12-30T10:02:36"
    assert by == ext["totals"]["by_category"] == {"code": 126, "tests": 22, "docs": 3, "unclear": 9}
    # the table of the measurement document
    other = {"silent-failure-hunter": 3, "code-reviewer": 3, "python-reviewer": 2, "reliability-reviewer": 4}
    for role, n in other.items():
        t = seeded["run_totals"][role]
        assert (t["defects"], t["found"], t["severity_ok"], t["trap_false_positives"], t["other_serious"]) == (
            10, 10, 9, 0, n), role
    raw = json.loads((BENCH / "bench2_results_2026-12-30.json").read_text(encoding="utf-8"))
    for role in other:
        mine = [r for r in raw if r["agent"] == role]
        t = seeded["run_totals"][role]
        assert (t["stored_tokens"], t["stored_ms"]) == (sum(r["tokens"] for r in mine), sum(r["ms"] for r in mine))
    assert seeded["documented_run_totals"]["code-reviewer"] == {"tokens": 25777, "seconds": 26}
    assert seeded["model_version"] and seeded["prompt_version"] and seeded["effort"]


# ---------- the harder set ----------
# (file, line, claim): read from bench/hard_cases by the tester; one entry per seeded defect.
ANSWER = [
    ("h01/store.py", 15, "A corrupt approval file returns an empty dict, so the gate lets an unapproved commit release."),
    ("h01/record.py", 7, "HEAD_LINE accepts a short hash; a one-character prefix approves many commits."),
    ("h02/repo.py", 12, "Two workers can select the same pending job and both run it."),
    ("h02/config.py", 2, "The lease is shorter than the handler timeout, so a job still running is reclaimed."),
    ("h03/usage.py", 8, "BETWEEN includes the end instant, so a midnight event is billed twice."),
    ("h03/pricing.py", 16, "The off by one leaves one unit unbilled in every full tier."),
    ("h04/routes.py", 8, "/admin/export is missing from the role table, so it is served without a token."),
    ("h04/tokens.py", 16, "An empty signature is accepted: any token can be forged."),
    ("h05/cache.py", 17, "A load that started before invalidate stores the old value afterwards: stale price."),
    ("h05/quota.py", 15, "Two concurrent requests both pass the check and exceed the limit."),
    ("h06/shell.py", 5, "A newline or a pipe is not a separator, so `echo | git push` passes."),
    ("h06/guard.py", 9, "git -C dir push is not recognised as a push."),
    ("h06/guard.py", 16, "An unbalanced quote raises ValueError and the command is allowed."),
]


def finding(file, line, claim, severity="BLOCKER"):
    return {"file": file, "line": line, "severity": severity, "claim": claim}


def score(findings, raw=None, name="cm-score"):
    d = hv2.fresh(name)
    answer = d / "answer.json"
    answer.write_text(raw if raw is not None else json.dumps({"findings": findings}), encoding="utf-8")
    p = script(SCORE, "score", answer, "--role", "tester")
    record = d / "answer.json.score.json"
    return p, json.loads(record.read_text(encoding="utf-8")) if record.exists() else None


def test_scorer_credits_every_seeded_defect_in_any_order():
    for order in (ANSWER, ANSWER[::-1]):
        p, rec = score([finding(*a) for a in order])
        assert p.returncode == 0, p.stderr
        missed = [r["id"] for r in rec["per_defect"] if not r["found"]]
        assert (rec["defects"], rec["found"], rec["severity_ok"], missed) == (13, 13, 13, []), missed
        assert rec["trap_false_positives"] == 0 and rec["unmatched_serious"] == []
        assert (rec["model"], rec["effort"], rec["tokens"], rec["seconds"]) == ("unknown",) * 4
        assert all(len(rec[k]) == 64 for k in ("prompt_sha256", "cases_sha256", "key_sha256"))


def test_scorer_negative_cases():
    p, rec = score([])
    assert (rec["defects"], rec["found"]) == (13, 0)
    wrong = [finding("h02/usage.py", 8, ANSWER[4][2]),                      # wrong file
             finding("h03/usage.py", 40, ANSWER[4][2]),                     # far line
             finding("h03/usage.py", 8, "The function name is unclear.")]   # other claim
    p, rec = score(wrong)
    assert rec["found"] == 0 and len(rec["unmatched_serious"]) == 3
    p, rec = score([finding("h03/usage.py", 8, ANSWER[4][2], "NIT")])
    assert (rec["found"], rec["severity_ok"]) == (1, 0)
    p, rec = score([finding("h03/periods.py", 7, "December rollover picks the wrong year."),
                    finding("h01/store.py", 24, "The write is not atomic.")])
    assert (rec["found"], rec["trap_false_positives"]) == (0, 2)


def test_scorer_refuses_a_bad_answer_without_a_record():
    for raw in ("not json", "[]", '{"findings": 1}', '{"findings": [{"file": "a"}]}',
                json.dumps({"findings": [finding("h01/store.py", "15", "x")]}),
                json.dumps({"findings": [finding("h01/store.py", 15, "x", "CRITICAL")]})):
        p, rec = score(None, raw=raw)
        assert p.returncode == 2 and rec is None, (raw, p.returncode, p.stderr)


def test_export_gives_the_reviewer_the_cases_without_the_key():
    d = hv2.fresh("cm-export") / "set"
    p = script(SCORE, "export", d)
    assert p.returncode == 0, p.stderr
    names = sorted(x.relative_to(d).as_posix() for x in d.rglob("*") if x.is_file())
    want = sorted(["PROMPT.md"] + [x.relative_to(BENCH / "hard_cases").as_posix()
                                   for x in (BENCH / "hard_cases").rglob("*.py")])
    assert names == want
    assert not any("min_severity" in x.read_text(encoding="utf-8") for x in d.rglob("*") if x.is_file())
    assert script(SCORE, "export", d).returncode == 2, "a non-empty folder was accepted"
    for inside in (ROOT, BENCH / "cm-export-must-not-exist"):
        assert script(SCORE, "export", inside).returncode == 2, inside
    assert not (BENCH / "cm-export-must-not-exist").exists()


def test_seeded_defects_are_really_in_the_cases():
    """Run the gate-like cases: the wrong behaviour the key describes happens."""
    probe = r'''
import base64, json, sys
case = sys.argv[1]; sys.path.insert(0, case)
if case.endswith("h01"):
    import gate, store
    open("bad.json", "w").write("{")
    print(gate.allowed("a" * 40, "bad.json"), store.read_approval("bad.json"))
elif case.endswith("h03"):
    import pricing
    print(pricing.price(10001))
elif case.endswith("h04"):
    import types
    h = types.ModuleType("handlers")
    for n in ("health", "me", "reports", "admin_users", "admin_export"):
        setattr(h, n, lambda claims: "served")
    sys.modules["handlers"] = h
    import middleware, tokens
    body = base64.urlsafe_b64encode(json.dumps({"exp": 9e9}).encode()).decode()
    print(middleware.handle("/admin/export", {}, b"s")[0], tokens.read_token(body, b"s") is not None)
else:
    import guard
    print(*[guard.decide(c, False) for c in ("git push", "echo | git push", "git -C d push", "git push 'x")])
'''
    d = hv2.fresh("cm-probe")
    (d / "probe.py").write_text(probe, encoding="utf-8")
    # h03 by the documented tiers: 1000 free, units 1001..10000 at 0.02 = 180.00, unit 10001 at 0.01: 180.01
    want = {"h01": "True {}", "h03": None, "h04": "200 True", "h06": "deny allow allow allow"}
    for case, expected in want.items():
        p = subprocess.run([PY, "-B", str(d / "probe.py"), str(BENCH / "hard_cases" / case)], cwd=d,
                           capture_output=True, text=True, timeout=30)
        assert p.returncode == 0, p.stderr
        if case == "h03":
            assert p.stdout.strip() != "180.01", "the pricing defect is not there"
        else:
            assert p.stdout.strip() == expected, (case, p.stdout)


# ---------- the external reviewer ----------
def reply(content, finish="stop", choices=1):
    body = json.dumps(content) if isinstance(content, dict) else content
    one = {"finish_reason": finish, "message": {"content": body}}
    return 200, json.dumps({"choices": [one] * choices}).encode(), {}


class Fake:
    """A server on 127.0.0.1 that records each request and answers with `answer`."""

    def __init__(self, answer, delay=0.0):
        seen = self.seen = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                seen.append((self.path, dict(self.headers), body))
                time.sleep(delay)
                status, payload, headers = answer
                try:
                    self.send_response(status)
                    for k, v in headers.items():
                        self.send_header(k, v)
                    if "Content-Length" not in headers:
                        self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                except OSError:
                    pass

            do_GET = do_POST

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"

    def __enter__(self):
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


APPROVE = {"verdict": "APPROVE", "findings": []}
FINDING = {"severity": "MAJOR", "file": "a.py", "line": 3, "claim": "fails on empty input"}
CHANGES = {"verdict": "CHANGES_REQUESTED", "findings": [FINDING]}


def review(url, *args, env=None, diff="+++ b/a.py\n+x = 1\n", send=True):
    d = hv2.fresh("cm-review")
    f = d / "change.diff"
    f.write_text(diff, encoding="utf-8", newline="\n")
    environment = {"EXTERNAL_REVIEW_API_KEY": KEY}
    environment.update(env or {})
    p = script(REVIEW, f, "--base-url", url, "--model", "fake-model", *(["--send"] if send else []), *args,
               env=environment)
    assert KEY not in p.stdout + p.stderr, "the key was printed"
    return p


def test_nothing_is_sent_without_the_send_flag():
    with Fake(reply(APPROVE)) as s:
        p = review(s.url, send=False)
        assert p.returncode == 3 and "nothing sent" in p.stdout and s.seen == []
        p = review(s.url, send=False, diff=f"+key = '{KEY}'\n")
        assert p.returncode == 3 and s.seen == []
        assert review(s.url, "--sen", send=False).returncode == 2 and s.seen == []
        assert review(s.url, send=False, env={"EXTERNAL_REVIEW_SEND": "1"}).returncode == 3 and s.seen == []


def test_verdicts_and_the_request_sent():
    with Fake(reply(APPROVE)) as s:
        p = review(s.url)
        assert p.returncode == 0 and json.loads(p.stdout) == APPROVE, p.stderr
        ((path, headers, body),) = s.seen
        assert path == "/v1/chat/completions" and headers["Authorization"] == f"Bearer {KEY}"
        sent = json.loads(body)
        assert sent["model"] == "fake-model" and sent["messages"][-1]["content"] == "+++ b/a.py\n+x = 1\n"
        assert KEY not in body.decode()
    with Fake(reply(CHANGES)) as s:
        p = review(s.url)
        assert p.returncode == 1 and json.loads(p.stdout) == CHANGES, p.stderr
    with Fake(reply(APPROVE)) as s:
        p = review(s.url, "--key-env", "MY_KEY", env={"MY_KEY": "other-FAKE", "EXTERNAL_REVIEW_API_KEY": KEY})
        assert p.returncode == 0 and s.seen[0][1]["Authorization"] == "Bearer other-FAKE"


BAD = {
    "text": reply("APPROVE"), "fenced": reply("```json\n" + json.dumps(APPROVE) + "\n```"),
    "trailing": reply(json.dumps(APPROVE) + " APPROVE"), "null": reply("null"),
    "no-findings": reply({"verdict": "APPROVE"}), "extra-key": reply({**APPROVE, "note": 1}),
    "duplicate-key": reply('{"verdict":"CHANGES_REQUESTED","verdict":"APPROVE","findings":[]}'),
    "lowercase": reply({"verdict": "approve", "findings": []}),
    "approve-with-major": reply({"verdict": "APPROVE", "findings": [FINDING]}),
    "changes-empty": reply({"verdict": "CHANGES_REQUESTED", "findings": []}),
    "bool-line": reply({**CHANGES, "findings": [{**FINDING, "line": True}]}),
    "bad-severity": reply({**CHANGES, "findings": [{**FINDING, "severity": "HIGH"}]}),
    "blank-claim": reply({**CHANGES, "findings": [{**FINDING, "claim": " "}]}),
    "deep": reply("[" * 100000),
    "cut-by-length": reply(APPROVE, finish="length"), "two-choices": reply(APPROVE, choices=2),
    "no-choices": (200, b"{}", {}), "choices-null": (200, b'{"choices": null}', {}),
    "choice-not-object": (200, b'{"choices": [1]}', {}),
    "content-null": (200, b'{"choices":[{"finish_reason":"stop","message":{"content":null}}]}', {}),
    "html": (200, b"<html>", {}), "not-utf8": (200, b"\xff\xfe\x00", {}),
    "201": (201, reply(APPROVE)[1], {}), "401": (401, reply(APPROVE)[1], {}), "500": (500, reply(APPROVE)[1], {}),
    "truncated": (200, reply(APPROVE)[1][:20], {"Content-Length": "5000"}),
    "too-large": (200, reply(APPROVE)[1] + b" " * (4 * 1024 * 1024), {}),
}


def test_every_other_reply_is_no_verdict():
    wrong = {}
    for name, answer in BAD.items():
        with Fake(answer) as s:
            p = review(s.url)
        if p.returncode != 2 or p.stdout.strip() or "Traceback" in p.stderr:
            wrong[name] = (p.returncode, p.stdout[:100], p.stderr[-200:])
    assert not wrong, wrong


def test_redirect_timeout_and_refused_connection_fail_closed():
    with Fake(reply(APPROVE)) as other:
        for status in (301, 302, 303, 307, 308):
            with Fake((status, b"", {"Location": other.url + "/chat/completions"})) as s:
                p = review(s.url)
            assert p.returncode == 2 and other.seen == [], (status, p.stderr)
    with Fake(reply(APPROVE), delay=3) as s:
        assert review(s.url, "--timeout", "0.5").returncode == 2
    with Fake(reply(APPROVE)) as s:
        url = s.url
    assert review(url).returncode == 2


def test_refused_before_anything_is_sent():
    with Fake(reply(APPROVE)) as s:
        cases = {
            "no-key": review(s.url, env={"EXTERNAL_REVIEW_API_KEY": ""}),
            "key-newline": review(s.url, env={"EXTERNAL_REVIEW_API_KEY": "a\r\nX-Evil: 1"}),
            "key-in-diff": review(s.url, diff=f"+k = '{KEY}'\n"),
            "empty-diff": review(s.url, diff="  \n"),
            "credentials": review(s.url.replace("://", "://u:p@")),
            "query": review(s.url + "?x=1"),
            "plain-http-remote": review("http://remote.invalid/v1"),
            "look-alike": review("http://127.0.0.1.invalid/v1"),
            "other-scheme": review("file:///c:/x"),
        }
        wrong = {k: (p.returncode, p.stderr[-200:]) for k, p in cases.items()
                 if p.returncode != 2 or "Traceback" in p.stderr}
        assert not wrong and s.seen == [], (wrong, len(s.seen))
    for key in ("plain-http-remote", "look-alike"):
        assert "https" in cases[key].stderr, "refused by the network and not by the rule: " + cases[key].stderr


def test_a_loopback_request_never_goes_to_a_proxy():
    with Fake(reply(APPROVE)) as proxy, Fake(reply(APPROVE)) as s:
        root = proxy.url.removesuffix("/v1")
        p = review(s.url, env={"HTTP_PROXY": root, "http_proxy": root})
        assert p.returncode == 0 and proxy.seen == [] and len(s.seen) == 1, p.stderr


def test_an_out_of_range_timeout_is_no_verdict():
    """Exit code 1 means CHANGES_REQUESTED; an error must give 2."""
    with Fake(reply(APPROVE)) as s:
        for value in ("inf", "1e20", "-1", "nan"):
            p = review(s.url, "--timeout", value)
            assert p.returncode == 2, (value, p.returncode, p.stderr[-200:])


# ---------- sprint review finding: the time limit is for the whole reply ----------
class Trickle(Fake):
    """Sends `payload` in small pieces, `pause` seconds apart, so no single read ever waits long.
    mode: "length" (announced size), "chunked", "close" (ends with the connection), "headers" (slow header lines)."""

    def __init__(self, payload, mode, pause=0.25, pieces=40):
        step = max(1, len(payload) // pieces)
        parts = [payload[i:i + step] for i in range(0, len(payload), step)]
        stop = self.stop = threading.Event()

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1" if mode == "chunked" else "HTTP/1.0"

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))

                def out(data, wait=True):
                    self.wfile.write(data)
                    self.wfile.flush()
                    if wait and stop.wait(pause):
                        raise OSError("test over")

                try:
                    out(b"HTTP/1.1 200 OK\r\nConnection: close\r\n", wait=False)
                    if mode == "headers":
                        for n in range(len(parts)):
                            out(f"X-Slow-{n}: 1\r\n".encode())
                    if mode == "chunked":
                        out(b"Transfer-Encoding: chunked\r\n\r\n", wait=False)
                        for part in parts:
                            out(f"{len(part):x}\r\n".encode() + part + b"\r\n")
                        out(b"0\r\n\r\n", wait=False)
                        return
                    if mode != "close":
                        out(f"Content-Length: {len(payload)}\r\n".encode(), wait=False)
                    out(b"\r\n", wait=False)
                    if mode == "headers":
                        out(payload, wait=False)
                    else:
                        for part in parts:
                            out(part)
                except OSError:
                    pass

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"

    def __exit__(self, *exc):
        self.stop.set()
        super().__exit__(*exc)


def _late(mode):
    """A valid APPROVE that takes about 10 s to arrive, against a 2 s limit."""
    with Trickle(reply(APPROVE)[1], mode) as s:
        began = time.monotonic()
        p = review(s.url, "--timeout", "2")
        took = time.monotonic() - began
    assert p.returncode == 2 and not p.stdout.strip() and "Traceback" not in p.stderr, \
        (mode, p.returncode, round(took, 1), p.stdout[:100], p.stderr[-200:])
    assert took < 7, (mode, took)


def test_review_a_trickled_body_is_cut_off_at_the_overall_deadline():
    for mode in ("length", "chunked", "close"):
        _late(mode)


def test_review_trickled_headers_are_cut_off_at_the_overall_deadline():
    _late("headers")


def test_review_a_slow_reply_inside_the_deadline_is_accepted():
    for mode in ("length", "chunked", "close"):
        with Trickle(reply(APPROVE)[1], mode, pause=0.05, pieces=10) as s:
            p = review(s.url, "--timeout", "30")
        assert p.returncode == 0 and json.loads(p.stdout) == APPROVE, (mode, p.returncode, p.stderr[-200:])


if __name__ == "__main__":
    sys.exit(hv2.run_all(globals()))
