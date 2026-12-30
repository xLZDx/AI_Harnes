"""HK-CONTEXT.4: worktree_gc leaves the quarantine alone; approve demands one full `HEAD:` line in one request."""
import importlib.util
import json
import sys
import uuid
from pathlib import Path


def _load(name):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).resolve().parent / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


h = _load("hv2")
D = _load("test_hkd02_delivery_refusals")  # the delivery repository fixture


# ---- worktree_gc ----------------------------------------------------------

def test_gc_removes_nothing_under_quarantine_and_says_why():
    main = h.mk_repo("ctx_gc")
    scratch = h.fresh("ctx_gc_scratch")
    kept = [scratch / "_quarantine" / "moved", scratch / "_quarantine" / "a" / "b" / "deep"]
    removed = [scratch / "plain", scratch / "_quarantine-not", scratch / "sub" / "_quarantine"]
    for i, path in enumerate(kept + removed):
        path.parent.mkdir(parents=True, exist_ok=True)
        r = h.git(main, "worktree", "add", "-q", "-b", f"b{i}", str(path))
        assert r.rc == 0, r.all
    env = {"HARNESS_SCRATCH_ROOT": str(scratch), "HARNESS_WORKTREE_MIN_AGE_H": "0"}
    for _ in range(2):  # a second run keeps them too
        res = h.tool(main, "worktree_gc.py", env=env)
        assert res.rc == 0, res.all
        listing = h.git(main, "worktree", "list", "--porcelain").out.replace("\\", "/")
        for path in kept:
            assert (path / "README.md").is_file() and path.as_posix() in listing, (path, res.all)
            line = [l for l in res.out.splitlines() if str(path).lower() in l.lower()]
            assert len(line) == 1 and line[0].startswith("keep ") and "quarantine" in line[0].split(": ", 1)[1], res.all
    for path in removed:
        assert not path.exists(), path


# ---- approve --------------------------------------------------------------

def _send(d, sha, texts):
    """One review id: a request record per entry of texts, then the APPROVE reply for sha."""
    rid = str(uuid.uuid4())
    rows = [{"direction": "outbound", "reviewRequestId": rid, "project": d.repo.name, "text": t} for t in texts]
    rows.append({"direction": "inbound", "reviewRequestId": rid, "project": d.repo.name, "correlated": True,
                 "replyId": "r-" + rid, "text": f"VERDICT: APPROVE\nHEAD: {sha}\n"})
    with open(d.pm, "a", encoding="utf-8") as f:
        f.write("".join(json.dumps(r) + "\n" for r in rows))
    return rid


def _cases(sha, scope, marker):
    other = ("0" if sha[0] != "0" else "1") + sha[1:]

    def text(*lines):
        return scope + "Please review.\n" + "".join(l + "\n" for l in lines) + marker

    good = text(f"HEAD: {sha}")
    return {"no HEAD line": [text()],
            "short sha": [text(f"HEAD: {sha[:12]}")],
            "39 characters": [text(f"HEAD: {sha[:39]}")],
            "the same line twice": [text(f"HEAD: {sha}", f"HEAD: {sha}")],
            "two different lines": [text(f"HEAD: {sha}", f"HEAD: {other}")],
            "another sha": [text(f"HEAD: {other}")],
            "two requests with one id": [good, good],
            "a second bare request": [good, "One more note on the same review.\n"]}, good


def _check(d, scope, args):
    sha = h.head(d.repo)
    marker = d.marker()
    cases, good = _cases(sha, scope, marker)
    for name, texts in cases.items():
        res = d.ledger("approve", "--head", sha, "--request-id", _send(d, sha, texts), *args)
        assert res.rc != 0 and "Traceback" not in res.all, (name, res.all)
        # two copies of the whole request also repeat its scope and range lines, which are refused on their own
        needle = "approval refused" if name == "two requests with one id" else "one review request naming exactly one full `HEAD:"
        assert needle in res.all, (name, res.all)
        assert not (d.repo / ".harness" / "ledger.json").is_file() or d.data().get("approval") is None, name
    res = d.ledger("approve", "--head", sha, "--request-id", _send(d, sha, [good]), *args)
    assert res.rc == 0, res.all
    assert d.data()["approval"]["head"] == sha


def test_sprint_approve_demands_exactly_one_full_head_line():
    d = D.Delivery("ctx_appr_sprint")
    d.evidence()
    _check(d, "HARNESS_REVIEW_SCOPE: SPRINT S1\n", ["--sprint", "S1", "--target", "main"])


def test_approve_without_a_sprint_demands_exactly_one_full_head_line():
    d = D.Delivery("ctx_appr_plain", sprint=False)
    d.commit("a.py", "value = 1\n")
    _check(d, "", ["--target", "main"])


if __name__ == "__main__":
    sys.exit(h.run_all(globals()))
