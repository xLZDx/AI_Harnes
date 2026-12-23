"""HK-D01: ledger_sync keeps a sprint closed by `ledger.py sprint close` (state closed + `closed` stamp) closed while the plan
adds no task the sprint did not hold. Real sync_project on temp git repos; the backup dir is patched to a temp folder."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import ledger_sync  # noqa: E402

STAMP = "2026-12-01T10:00:00+00:00"
C = "a" * 40


def _task(tid, state, genuine=False):
    t = {"id": tid, "title": "t " + tid, "criteria": [], "run": "", "risk": "local", "journey": False, "state": state,
         "commits": [], "verify": None, "review": None, "routing": None, "tokens": None}
    if genuine:
        t["commits"] = [C]
        t["verify"] = {"result": "pass", "task_commit": C}
    return t


def _plan(rows):
    out = ["---", "project: demo", "---", "# Plan", "", "## Sprint S01 - One", "Goal: g", "",
           "| Task | Title | Status | Owner |", "|---|---|---|---|"]
    out += [f"| {i} | title {i} | {st} | op |" for i, st in rows]
    return "\n".join(out) + "\n"


def _project(tmp_path, monkeypatch, plan_rows, state="closed", closed=STAMP):
    repo = tmp_path / "proj"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    (repo / "PROJECT_PLAN.md").write_text(_plan(plan_rows), encoding="utf-8", newline="\n")
    (repo / ".harness").mkdir()
    led = {"version": 1, "project": "demo", "approval": None, "events": [],
           "sprints": [{"id": "S01", "title": "One", "branch": "", "state": state, "opened": None, "closed": closed,
                        "tasks": [_task("S01-T1", "done", genuine=True), _task("S01-T2", "todo")]}]}
    (repo / ".harness" / "ledger.json").write_text(json.dumps(led, indent=2), encoding="utf-8", newline="\n")
    monkeypatch.setattr(ledger_sync, "BACKUP_DIR", tmp_path / "bk")
    return repo


def _sprint(repo):
    led = json.loads((repo / ".harness" / "ledger.json").read_text(encoding="utf-8"))
    return next(s for s in led["sprints"] if s["id"] == "S01")


@pytest.mark.parametrize("status", ["NOT_STARTED", "PARKED"])
def test_closed_sprint_with_stamp_stays_closed_with_open_task(tmp_path, monkeypatch, status):
    repo = _project(tmp_path, monkeypatch, [("S01-T1", "ACCEPTED"), ("S01-T2", status)])
    res = ledger_sync.sync_project(repo, False)
    assert not res["status"].startswith("ERROR"), res
    sp = _sprint(repo)
    assert sp["state"] == "closed" and sp["closed"] == STAMP, sp
    assert {t["id"] for t in sp["tasks"]} == {"S01-T1", "S01-T2"}
    assert next(t for t in sp["tasks"] if t["id"] == "S01-T2")["state"] != "done"


def test_second_sync_is_unchanged(tmp_path, monkeypatch):
    repo = _project(tmp_path, monkeypatch, [("S01-T1", "ACCEPTED"), ("S01-T2", "NOT_STARTED")])
    first = ledger_sync.sync_project(repo, False)
    assert not first["status"].startswith("ERROR"), first
    second = ledger_sync.sync_project(repo, False)
    assert second["status"] == "unchanged", second
    sp = _sprint(repo)
    assert sp["state"] == "closed" and sp["closed"] == STAMP


def test_plan_task_new_to_closed_sprint_opens_it(tmp_path, monkeypatch):
    repo = _project(tmp_path, monkeypatch,
                    [("S01-T1", "ACCEPTED"), ("S01-T2", "NOT_STARTED"), ("S01-T3", "NOT_STARTED")])
    res = ledger_sync.sync_project(repo, False)
    assert res["status"] == "changed", res
    sp = _sprint(repo)
    assert sp["state"] == "open", sp
    assert sp["closed"] is None, sp
    assert "S01-T3" in {t["id"] for t in sp["tasks"]}


def test_done_plan_task_new_to_closed_sprint_opens_it_and_clears_closed(tmp_path, monkeypatch):
    repo = _project(tmp_path, monkeypatch,
                    [("S01-T1", "ACCEPTED"), ("S01-T2", "NOT_STARTED"), ("S01-T3", "ACCEPTED")])
    res = ledger_sync.sync_project(repo, False)
    assert res["status"] == "changed", res
    sp = _sprint(repo)
    assert sp["state"] == "open", sp
    assert sp["closed"] is None, sp
    t3 = next(t for t in sp["tasks"] if t["id"] == "S01-T3")
    assert t3["state"] == "done", t3


def test_all_plan_derived_done_closed_sprint_with_added_done_task_is_stable(tmp_path, monkeypatch):
    # Regression (GPT-PM 33e2689e): every ledger task is a non-genuine plan-derived done task, so build() rebuilds the
    # sprint from the plan; the added done task clears `closed`, state is derived "closed" (all done), and a second
    # sync must be a no-op with the same state.
    repo = _project(tmp_path, monkeypatch, [("S01-T1", "ACCEPTED"), ("S01-T2", "ACCEPTED")])
    path = repo / ".harness" / "ledger.json"
    led = json.loads(path.read_text(encoding="utf-8"))
    led["sprints"][0]["tasks"] = [_task("S01-T1", "done", genuine=False)]
    path.write_text(json.dumps(led, indent=2), encoding="utf-8", newline="\n")
    first = ledger_sync.sync_project(repo, False)
    assert not first["status"].startswith("ERROR"), first
    sp = _sprint(repo)
    assert sp["closed"] is None, sp
    assert sp["state"] == "closed", sp
    assert {t["id"] for t in sp["tasks"]} == {"S01-T1", "S01-T2"}
    second = ledger_sync.sync_project(repo, False)
    assert second["status"] == "unchanged", second
    sp2 = _sprint(repo)
    assert sp2["state"] == "closed" and sp2["closed"] is None, sp2


@pytest.mark.parametrize("added_status,added_state", [("ACCEPTED", "done"), ("SUPERSEDED", "superseded")])
def test_genuine_done_closed_sprint_with_added_closed_task_drops_stamp_and_is_stable(
        tmp_path, monkeypatch, added_status, added_state):
    # Regression (python-reviewer MINOR): S01-T1 is GENUINE done, so the sprint is merged, not rebuilt from the plan. The
    # plan adds S01-T3 that is already done/superseded (no open task): the stale `closed` stamp is dropped, the state is
    # derived "closed" (every non-superseded task done), and a second sync is a no-op. Fails without the HK-D01 block.
    repo = _project(tmp_path, monkeypatch, [("S01-T1", "ACCEPTED"), ("S01-T3", added_status)])
    path = repo / ".harness" / "ledger.json"
    led = json.loads(path.read_text(encoding="utf-8"))
    led["sprints"][0]["tasks"] = [_task("S01-T1", "done", genuine=True)]
    path.write_text(json.dumps(led, indent=2), encoding="utf-8", newline="\n")
    first = ledger_sync.sync_project(repo, False)
    assert not first["status"].startswith("ERROR"), first
    sp = _sprint(repo)
    assert sp["closed"] is None, sp
    assert sp["state"] == "closed", sp
    assert {t["id"]: t["state"] for t in sp["tasks"]} == {"S01-T1": "done", "S01-T3": added_state}, sp
    second = ledger_sync.sync_project(repo, False)
    assert second["status"] == "unchanged", second
    sp2 = _sprint(repo)
    assert sp2["state"] == "closed" and sp2["closed"] is None, sp2


@pytest.mark.parametrize("closed", [None, ""])
def test_closed_without_stamp_opens_with_open_task(tmp_path, monkeypatch, closed):
    repo = _project(tmp_path, monkeypatch, [("S01-T1", "ACCEPTED"), ("S01-T2", "NOT_STARTED")], closed=closed)
    res = ledger_sync.sync_project(repo, False)
    assert not res["status"].startswith("ERROR"), res
    assert _sprint(repo)["state"] == "open"
