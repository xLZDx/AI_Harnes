"""S49: a task's passing verify counts only while it still covers the task's code.

A pass is stale when the task has a product-code commit recorded after verify.task_commit; later docs-only or
tests-only commits keep it fresh. The three delivery gates (`sprint-regression`, `approve --sprint`,
`check-approval`) must refuse a stale pass with their own message.

Repositories are temporary. Verify and regression are recorded by the real CLI from agent runs of the real
agent_visibility hook. Two states the current CLI cannot produce are written into the temporary ledger: a regression
on a HEAD whose task is stale (criterion 2, so that only the stale pass can refuse) and an approval over a stale pass
(criterion 3, the state an approval recorded before this rule leaves behind)."""
import hashlib
import importlib.util
import json
import time
from pathlib import Path


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).resolve().parent / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


hkd = _load("s49_hkd02", "test_hkd02_delivery_refusals.py")
s45 = _load("s49_s45", "test_s45_origin_url_approve.py")
h, ok, refused = hkd.h, hkd.ok, hkd.refused

ROLE = s45.ROLE
HINT = "; a pass recorded before the task's latest product code does not count, verify the task again"
REG_REFUSAL = "sprint-regression requires all non-blocked tasks verified pass first (pending: {})" + HINT
APPROVE_REFUSAL = "sprint S1 has task(s) without a passing verify: {}" + HINT
PUSH_REFUSAL = "push blocked: sprint S1 has task(s) without a passing verify: {}" + HINT
NOT_BOUND = "agent run bound to "


class Sprint(hkd.Delivery):
    """HKD-02's repository (sprint S1, task S1-T1 with one product commit) whose evidence comes from the real CLI."""

    def __init__(self, name):
        super().__init__("s49_" + name)
        # ledger state is not product code: without this the run snapshot would count it as an uncommitted change
        (self.repo / ".git" / "info" / "exclude").write_text(".harness/\n", encoding="utf-8")
        self.env["HARNESS_HOOK_STATE"] = str(h.fresh("s49_state_" + name))
        self.runs = 0
        self.reviewed = set()

    def agent(self):
        """One usable agent run. On a loaded machine the hook's git lookup of the project can time out and record an
        empty project, which is evidence for no repository; such a run is repeated (never edited), up to 3 times."""
        for _ in range(3):
            self.runs += 1
            s45.RealFx.agent_run(self, f"s49-{self.runs}")
            if self.last_run().get("project"):
                return
            print(f"note: agent run s49-{self.runs} recorded no project, repeating")
        raise AssertionError("agent_visibility recorded no project for the run")

    def last_run(self):
        """The recorded entry of the latest agent run, which must be a usable one (snapshot_ok true)."""
        state = Path(self.env["HARNESS_HOOK_STATE"]) / "agents" / "active.json"
        entries = [e for e in json.loads(state.read_text(encoding="utf-8"))["agents"]
                   if str(e.get("agent_id")).startswith(f"s49-{self.runs}-")]
        assert entries and entries[-1].get("snapshot_ok") is True, entries
        return entries[-1]

    def claim_pass(self, tid="S1-T1"):
        return self.ledger("verify", tid, "--result", "pass", "--by", ROLE, "--evidence", "task run")

    def verify(self, tid="S1-T1"):
        self.agent()
        ok(self.claim_pass(tid))

    def regression(self, covered="S1-T1"):
        return self.ledger("sprint-regression", "S1", "--by", ROLE, "--covered-tasks", covered,
                           "--evidence", "sprint run")

    def receipts(self):
        for task in self.data()["sprints"][0]["tasks"]:
            for sha in task["commits"]:
                if sha not in self.reviewed:
                    rid = self.reply(f"COMMIT {task['id']}", sha)
                    ok(self.ledger("review-commit", task["id"], "--head", sha, "--request-id", rid))
                    self.reviewed.add(sha)

        data = self.data()  # the accepted internal review a sprint approval also needs, on each task's latest commit
        for task in data["sprints"][0]["tasks"]:
            if task["commits"]:
                task["review"] = {"result": "accepted", "findings": 0, "at": "2026-01-01T00:00:00Z",
                                  "task_commit": task["commits"][-1]}
        self.write(data)

    def add_task(self, tid):
        ok(self.ledger("task-add", "--sprint", "S1", "--id", tid, "--title", "u", "--risk", "local"))

    def recorded_regression_head(self):
        return (self.data()["sprints"][0].get("regression") or {}).get("head")


# ---- 1. sprint-regression --------------------------------------------------

def test_control_fresh_pass_is_accepted_by_all_three_gates():
    d = Sprint("control")
    d.verify()
    d.agent()
    ok(d.regression())
    assert d.recorded_regression_head() == h.head(d.repo)
    d.receipts()
    d.assert_delivers()
    ok(d.manual_check())


def test_sprint_regression_refuses_a_stale_pass_and_names_the_task():
    d = Sprint("reg_stale")
    d.verify()
    d.task_commit("a.py", "value = 2\n")
    d.agent()  # a valid run on the new HEAD: only the stale pass is left to refuse
    refused(d.regression(), REG_REFUSAL.format("S1-T1"))
    assert d.recorded_regression_head() is None


def test_docs_commit_on_top_of_a_later_code_commit_stays_stale():
    """Staleness looks at every commit after the verified one, not only the newest."""
    d = Sprint("reg_mixed")
    d.verify()
    d.task_commit("a.py", "value = 2\n")
    d.agent()
    d.task_commit("docs/note.md", "note\n")
    refused(d.regression(), REG_REFUSAL.format("S1-T1"))
    assert d.recorded_regression_head() is None


def test_only_the_stale_task_is_named():
    d = Sprint("reg_two")
    d.verify()
    d.add_task("S1-T2")
    d.task_commit("b.py", "other = 1\n", "S1-T2")
    d.verify("S1-T2")
    d.task_commit("b.py", "other = 2\n", "S1-T2")
    d.agent()
    refused(d.regression("S1-T1,S1-T2"), REG_REFUSAL.format("S1-T2"))


# ---- 2. approve --sprint ---------------------------------------------------

def test_approve_refuses_a_stale_pass_and_writes_no_approval():
    d = Sprint("approve_stale")
    d.verify()
    d.task_commit("a.py", "value = 2\n")
    d.receipts()
    data = d.data()
    later = time.time() + 1000
    data["sprints"][0]["regression"] = {"head": h.head(d.repo), "run_starts": {ROLE: later},
                                        "oldest_run_start": later, "declared_covered_tasks": ["S1-T1"]}
    d.write(data)
    refused(d.approve(), APPROVE_REFUSAL.format("S1-T1"))
    d.assert_not_approved()


# ---- 3. check-approval (pre-push) ------------------------------------------

def test_check_approval_refuses_a_stored_approval_over_a_stale_pass():
    d = Sprint("push_stale")
    first = d.code
    d.task_commit("a.py", "value = 2\n")
    d.verify()
    d.agent()
    ok(d.regression())
    d.receipts()
    d.assert_delivers()
    ok(d.manual_check())
    data = d.data()
    approval = data["approval"]
    data["sprints"][0]["tasks"][0]["verify"]["task_commit"] = first  # pass now predates a product commit
    d.write(data)
    for result in (d.push(), d.push("main"), d.manual_check()):
        refused(result, PUSH_REFUSAL.format("S1-T1"))
        assert "approval ok" not in result.all, result.all
    assert d.data()["approval"] == approval


# ---- 4. docs-only and tests-only commits -----------------------------------

def test_later_docs_and_tests_commits_keep_the_pass_fresh_in_all_three_gates():
    d = Sprint("fresh_docs_tests")
    d.verify()
    verified = d.data()["sprints"][0]["tasks"][0]["verify"]["task_commit"]
    d.agent()  # regression run on the last product commit, before the docs/tests commits
    d.task_commit("docs/note.md", "note\n")
    d.task_commit("tests/test_extra.py", "def test_x():\n    assert True\n")
    assert d.data()["sprints"][0]["tasks"][0]["verify"]["task_commit"] == verified != h.head(d.repo)
    ok(d.regression())
    assert d.recorded_regression_head() == h.head(d.repo)
    d.receipts()
    d.assert_delivers()
    ok(d.manual_check())


# ---- 5. blocked task -------------------------------------------------------

def _two_stale_tasks(name):
    d = Sprint(name)
    d.verify()
    d.add_task("S1-T2")
    d.task_commit("b.py", "other = 1\n", "S1-T2")
    d.verify("S1-T2")
    d.task_commit("a.py", "value = 2\n")
    d.task_commit("b.py", "other = 2\n", "S1-T2")
    d.agent()
    refused(d.regression("S1-T1,S1-T2"), REG_REFUSAL.format("S1-T1, S1-T2"))
    ok(d.ledger("block", "S1-T1", "--class", "EXTERNAL", "--cause", "waiting for a vendor"))
    return d


def test_blocked_task_with_a_stale_pass_is_not_listed_as_pending():
    d = _two_stale_tasks("blocked_listed")
    refused(d.regression("S1-T2"), REG_REFUSAL.format("S1-T2"))


def test_blocked_task_with_a_stale_pass_does_not_stop_the_regression():
    d = _two_stale_tasks("blocked_passes")
    d.verify("S1-T2")
    d.agent()
    ok(d.regression("S1-T2"))
    assert d.recorded_regression_head() == h.head(d.repo)


# ---- 6. a new verify clears the refusal ------------------------------------

def test_new_verify_on_the_latest_commit_clears_the_refusal():
    d = Sprint("reverify")
    d.verify()
    latest = d.task_commit("a.py", "value = 2\n")
    d.agent()
    refused(d.regression(), REG_REFUSAL.format("S1-T1"))
    d.verify()
    assert d.data()["sprints"][0]["tasks"][0]["verify"]["task_commit"] == latest
    d.agent()
    ok(d.regression())
    d.receipts()
    d.assert_delivers()
    ok(d.manual_check())


# ---- 7. a run on a docs-only or tests-only commit above the product commit (B117) ----

def _docs_then_tests(d):
    docs = d.task_commit("docs/note.md", "note\n")
    tests = d.task_commit("tests/test_extra.py", "def test_x():\n    assert True\n")
    return docs, tests


def test_run_started_on_later_tests_commit_passes_all_three_gates():
    d = Sprint("b117_gates")
    d.verify()  # on the product commit
    _, tests = _docs_then_tests(d)
    d.agent()
    assert d.last_run()["head_at_stop"] == tests == h.head(d.repo)
    ok(d.regression())
    assert d.recorded_regression_head() == tests
    d.receipts()
    d.assert_delivers()
    ok(d.manual_check())


def test_verify_run_started_on_a_docs_commit_above_the_product_commit_is_accepted():
    d = Sprint("b117_verify")
    docs = d.task_commit("docs/note.md", "note\n")
    d.agent()
    assert d.last_run()["head_at_stop"] == docs != d.code
    ok(d.claim_pass())
    assert d.data()["sprints"][0]["tasks"][0]["verify"]["task_commit"] == docs


def _not_bound(d):
    refused(d.claim_pass(), NOT_BOUND)
    assert not d.data()["sprints"][0]["tasks"][0].get("verify")


def test_run_before_a_later_product_commit_is_refused():
    d = Sprint("b117_old_run")
    d.agent()
    assert d.last_run()["head_at_stop"] == d.code
    d.task_commit("a.py", "value = 2\n")
    d.task_commit("docs/note.md", "note\n")
    _not_bound(d)


def test_run_with_an_uncommitted_product_change_is_refused():
    d = Sprint("b117_dirty")
    _, tests = _docs_then_tests(d)
    (d.repo / "a.py").write_text("value = 3\n", encoding="utf-8", newline="\n")
    d.agent()
    run = d.last_run()
    assert run["head_at_stop"] == tests
    assert run["product_diff_hash"] != hashlib.sha256().hexdigest()  # the run recorded the uncommitted change
    ok(h.git(d.repo, "checkout", "--", "a.py"))  # the tree is clean again; only the run saw the change
    _not_bound(d)


def test_run_on_a_docs_commit_outside_the_task_history_is_refused():
    d = Sprint("b117_side")
    d.task_commit("docs/note.md", "note\n")
    ok(h.git(d.repo, "checkout", "-q", "-b", "side", d.code))
    side = d.commit("docs/side.md", "side\n")
    d.agent()
    assert d.last_run()["head_at_stop"] == side
    ok(h.git(d.repo, "checkout", "-q", "sprint/s1"))
    _not_bound(d)


# ---- 8. malformed verify records -------------------------------------------

def _forged_verifies():
    return [{"result": "pass", "run_start": 100.0},
            {"result": "pass", "run_start": 100.0, "task_commit": "f" * 40}]


def _forge_regression(d, data, covered):
    later = time.time() + 1000
    data["sprints"][0]["regression"] = {"head": h.head(d.repo), "run_starts": {ROLE: later},
                                        "oldest_run_start": later, "declared_covered_tasks": covered}


def test_malformed_verify_is_refused_by_regression_and_approve():
    d = Sprint("bad_record")
    d.receipts()
    for record in _forged_verifies():
        data = d.data()
        data["sprints"][0]["tasks"][0]["verify"] = record
        _forge_regression(d, data, ["S1-T1"])
        d.write(data)
        refused(d.regression(), REG_REFUSAL.format("S1-T1"))
        refused(d.approve(), APPROVE_REFUSAL.format("S1-T1"))
        d.assert_not_approved()


def test_malformed_verify_is_refused_by_check_approval():
    d = Sprint("bad_record_push")
    d.verify()
    d.agent()
    ok(d.regression())
    d.receipts()
    d.assert_delivers()
    for record in _forged_verifies():
        data = d.data()
        data["sprints"][0]["tasks"][0]["verify"] = record
        d.write(data)
        for result in (d.push(), d.push("main"), d.manual_check()):
            refused(result, PUSH_REFUSAL.format("S1-T1"))


def test_pass_on_a_task_without_commits_is_refused_by_all_three_gates():
    d = Sprint("no_commits")
    d.verify()
    d.agent()
    ok(d.regression())
    d.receipts()
    d.assert_delivers()
    d.add_task("S1-T2")
    data = d.data()
    data["sprints"][0]["tasks"][1]["verify"] = {"result": "pass", "run_start": 100.0, "task_commit": d.code}
    d.write(data)
    refused(d.regression("S1-T1,S1-T2"), REG_REFUSAL.format("S1-T2"))
    for result in (d.push(), d.push("main"), d.manual_check()):
        refused(result, PUSH_REFUSAL.format("S1-T2"))
    data = d.data()
    data["approval"] = None
    _forge_regression(d, data, ["S1-T1", "S1-T2"])
    d.write(data)
    refused(d.approve(), APPROVE_REFUSAL.format("S1-T2"))
    d.assert_not_approved()


if __name__ == "__main__":
    raise SystemExit(h.run_all(globals()))
