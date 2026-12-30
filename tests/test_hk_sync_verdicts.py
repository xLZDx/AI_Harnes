"""HK-SYNC: which GPT-PM verdicts the ledger records and which open delivery. Expected values are the task's
specification V1-V7.

The many text variants drive `find_pm_review`/`reply_verdicts` of tools/ledger.py with a temporary PM Bridge log;
review-commit, approve, record-supersession and check-approval are real commands in temporary repositories. To show that
the cases can fail, set HKSV_TOOLS to a copy of tools/ that holds an older ledger.py."""
import importlib.util
import itertools
import json
import os
import random
import re
import sys
import uuid
from pathlib import Path

_HERE = Path(__file__).resolve().parent


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


h = _load("hv2", _HERE / "hv2.py")
hkd = _load("hkd02", _HERE / "test_hkd02_delivery_refusals.py")
ok, refused = hkd.ok, hkd.refused
if os.environ.get("HKSV_TOOLS"):
    h.TOOLS = hkd.h.TOOLS = Path(os.environ["HKSV_TOOLS"])  # the fixture module holds its own copy of hv2
sys.path.insert(0, str(h.TOOLS))
ledger_mod = _load("ledger_under_test", h.TOOLS / "ledger.py")

SHA = "a" * 40
ALL = ("APPROVE", "PARTIAL_APPROVE", "REVISE", "BLOCKED")
SPELLINGS = {
    "APPROVE": ("APPROVE", "APPROVED"),
    "PARTIAL_APPROVE": ("PARTIAL_APPROVE", "PARTIAL APPROVE", "PARTIALLY APPROVED", "PARTIAL_APPROVAL"),
    "REVISE": ("REVISE", "CHANGES_REQUESTED", "CHANGES REQUESTED", "REQUEST_CHANGES", "REQUEST CHANGES"),
    "BLOCKED": ("BLOCKED", "BLOCKER", "BLOCK"),
}
FORMS = ("VERDICT: {}", "{}", "**VERDICT: {}**", "**{}**", "## VERDICT: {}", "> VERDICT: {}", "VERDICT: {}.", "{}.",
         "  verdict : {}  ")
BACKTICK_FORMS = ("`VERDICT: {}`", "`{}`")
# the reader of commit 94feff8, written out here and independent of tools/ledger.py
PRE_APPROVE = re.compile(r"^[\s*#>_]*(?:VERDICT\s*:\s*)?APPROVE[D]?[\s*_.]*$", re.I)
PRE_NEGATIVE = re.compile(r"^[\s*#>_]*(?:VERDICT\s*:\s*)?(?:REVISE|REQUEST[_ ]CHANGES|MODIFY|REJECT|RESEND\b|NOT APPROVED)",
                          re.I)
PRE_BLOCKED = re.compile(r"^[\s*#>_]*VERDICT\s*:\s*(?:RESEND|BLOCKED)[\s*_.]*$", re.I)


def _pre_sprint_approves(text):
    lines = text.splitlines()
    return (any(PRE_APPROVE.match(x) for x in lines)
            and not any(PRE_NEGATIVE.match(x) or PRE_BLOCKED.match(x) for x in lines))


def _find(body, verdicts=ALL, sha=SHA):
    """find_pm_review on a log that holds one request and one correlated reply: `body` plus the HEAD line."""
    log = h.fresh("verdict_log") / "pm.jsonl"
    rid = str(uuid.uuid4())
    rows = [{"direction": "outbound", "reviewRequestId": rid, "project": "p", "text": "review\n"},
            {"direction": "inbound", "reviewRequestId": rid, "project": "p", "correlated": True, "replyId": "r1",
             "text": f"{body}\nHEAD: {sha}\n"}]
    log.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    os.environ["HARNESS_PM_BRIDGE_MESSAGES"] = str(log)
    return ledger_mod.find_pm_review(rid, sha, "p", verdicts=verdicts)


LIST_ITEM = re.compile(r"^[\s>#]*(?:[-+]|\d{1,3}[.)]|\*(?=\s))(?=\s)")


def _applies(name, word, form):
    """b09d176: BLOCKER and BLOCK count only behind the VERDICT label; a list item is never an approve line."""
    if word in ("BLOCKER", "BLOCK") and "verdict" not in form.lower():
        return False
    return not (name == "APPROVE" and LIST_ITEM.match(form))


def _check_forms(forms):
    wrong = []
    for name, words in SPELLINGS.items():
        for word, form in itertools.product(words, forms):
            if not _applies(name, word, form):
                continue
            body = "The review.\n" + form.format(word)
            reply, why, verdict = _find(body)
            if name == "APPROVE" and not _pre_sprint_approves(body):  # c2686d3: fails closed, as before the sprint
                if reply is not None:
                    wrong.append((form.format(word), "must not approve", verdict))
            elif (reply, verdict) != ("r1", name):
                wrong.append((form.format(word), name, verdict, why.rsplit(": ", 1)[-1]))
    assert not wrong, f"{len(wrong)} spelling(s) not read:\n" + "\n".join(map(str, wrong))


# ---- V1 ---------------------------------------------------------------

def test_v1_every_spelling_and_decoration_is_read_as_its_canonical_verdict():
    _check_forms(FORMS)


def test_v1_backtick_decoration_is_allowed_for_every_verdict():
    _check_forms(BACKTICK_FORMS)


def test_v1_reply_verdicts_reports_one_recordable_verdict():
    for name, words in SPELLINGS.items():
        for word in words:
            if word in ("BLOCKER", "BLOCK") :
                word = "VERDICT: " + word
            got = ledger_mod.reply_verdicts(f"Text.\n{word}\nHEAD: {SHA}\n") if word.startswith("VERDICT") else \
                ledger_mod.reply_verdicts(f"Text.\nVERDICT: {word}\nHEAD: {SHA}\n")
            assert got == ({name}, False), (word, got)


# ---- V4 ---------------------------------------------------------------

def _all_refused(bodies):
    wrong = []
    for body in bodies:
        for verdicts in (ALL, ("APPROVE",)):
            reply, why, verdict = _find(body, verdicts)
            if reply is not None or "not a bare" not in why:
                wrong.append((body, verdicts, reply, verdict, why))
    assert not wrong, "not refused:\n" + "\n".join(map(str, wrong))


def test_v4_two_different_verdicts_are_refused_in_either_order():
    _all_refused([f"VERDICT: {a}\nSome text.\nVERDICT: {b}" for a, b in itertools.permutations(ALL, 2)]
                 + [f"{a}\n{b}" for a, b in itertools.permutations(ALL, 2)])


def test_v4_a_verdict_line_with_text_after_the_word_is_refused_alone_and_next_to_approve():
    lines = ["VERDICT: BLOCKED - x", "VERDICT: APPROVE with notes", "VERDICT: REVISE - see findings",
             "VERDICT: PARTIAL_APPROVE (two findings)", "VERDICT: CHANGES_REQUESTED: two", "VERDICT: RESEND",
             "VERDICT: UNKNOWN", "VERDICT:"]
    _all_refused(lines + [f"VERDICT: APPROVE\n{x}" for x in lines] + [f"{x}\nVERDICT: APPROVE" for x in lines])


def test_v4_a_reply_without_a_verdict_line_is_refused():
    _all_refused(["", "Looks fine to me, approve it later.", "The verdict is that this is APPROVE material."])


def test_v4_a_line_that_begins_with_a_negative_word_refuses_an_approve():
    lines = ["Reject the change", "REVISE the helper", "NOT APPROVED", "RESEND: the diff is cut", "Modify line 3"]
    _all_refused([f"VERDICT: APPROVE\n{x}" for x in lines] + [f"{x}\nVERDICT: APPROVE" for x in lines])


# ---- V5 ---------------------------------------------------------------

def test_v5_prose_does_not_change_an_approve():
    for line in ("Blocked items: none", "Blocker findings: 0", "Partial approval was considered",
                 "Block size is fine", "Blockers", "No changes were requested."):
        for body in (f"VERDICT: APPROVE\n{line}", f"{line}\nVERDICT: APPROVE"):
            reply, why, verdict = _find(body, ("APPROVE",))
            assert (reply, verdict) == ("r1", "APPROVE"), (body, verdict, why)


# ---- commands ---------------------------------------------------------

def _say(d, scope, body, marker="", sha=None, rid=None):
    """Append a request of the given scope (first time) and a correlated reply with `body` and the HEAD line."""
    new = rid is None
    rid = rid or str(uuid.uuid4())
    rows = []
    if new:
        rows.append({"direction": "outbound",
                     "text": f"HARNESS_REVIEW_SCOPE: {scope}\n" + marker + f"HEAD: {sha or h.head(d.repo)}\n"})
    rows.append({"direction": "inbound", "correlated": True, "replyId": "r-" + str(uuid.uuid4()),
                 "text": f"{body}\nHEAD: {sha or h.head(d.repo)}\n"})
    with open(d.pm, "a", encoding="utf-8") as f:
        f.write("".join(json.dumps({"reviewRequestId": rid, "project": d.repo.name, **r}) + "\n" for r in rows))
    return rid


def _reviews(d):
    return d.data()["sprints"][0]["tasks"][0].get("commit_reviews", {})


def _evidence(d):
    data = d.data()
    sprint = data["sprints"][0]
    for t in sprint["tasks"]:
        t["verify"] = {"result": "pass", "run_start": 100.0, "run_stop": 101.0, "task_commit": t["commits"][-1]}
        t["review"] = {"result": "accepted", "findings": 0, "at": "2026-01-01T00:00:00Z",
                       "task_commit": t["commits"][-1]}
    sprint["regression"] = {"head": h.head(d.repo), "run_starts": {"functional-test-reviewer": 200.0},
                            "oldest_run_start": 200.0, "declared_covered_tasks": [t["id"] for t in sprint["tasks"]]}
    d.write(data)


def _approve(d, rid):
    return d.ledger("approve", "--sprint", "S1", "--target", "main", "--head", h.head(d.repo), "--request-id", rid)


def _record(d, sha, rid):
    return d.ledger("review-commit", "S1-T1", "--head", sha, "--request-id", rid)


def _check_recorded(name, body):
    d = hkd.Delivery("v2_" + name.lower())
    rid = _say(d, "COMMIT S1-T1", body, sha=d.code)
    result = _record(d, d.code, rid)
    assert result.rc == 0 and f"review={name} " in result.out, result.all
    assert _reviews(d)[d.code]["verdict"] == name, _reviews(d)
    assert _reviews(d)[d.code]["request_id"] == rid


def test_v2_review_commit_records_approve():
    _check_recorded("APPROVE", "**VERDICT: APPROVED**")


def test_v2_review_commit_records_partial_approve():
    _check_recorded("PARTIAL_APPROVE", "One finding remains.\nVERDICT: PARTIALLY APPROVED")


def test_v2_review_commit_records_changes_requested_as_revise():
    _check_recorded("REVISE", "## VERDICT: CHANGES_REQUESTED")


def test_v2_review_commit_records_blocked():
    _check_recorded("BLOCKED", "The diff is unreadable.\nVERDICT: BLOCKER.")


def test_v4_review_commit_records_nothing_from_an_unrecordable_reply():
    d = hkd.Delivery("v4_commit")
    for body in ("VERDICT: APPROVE\nVERDICT: BLOCKED", "VERDICT: BLOCKED\nVERDICT: APPROVE",
                 "VERDICT: BLOCKED - x", "VERDICT: RESEND", "no verdict here", "Reject the change\nVERDICT: APPROVE"):
        refused(_record(d, d.code, _say(d, "COMMIT S1-T1", body, sha=d.code)), "commit review refused", "not a bare")
        assert _reviews(d) == {}, (body, _reviews(d))


def test_v3_v4_sprint_approve_opens_only_on_approve():
    d = hkd.Delivery("v3_sprint")
    _evidence(d)
    for body, needle in (("VERDICT: BLOCKED", "its verdict is BLOCKED"),
                         ("VERDICT: PARTIAL_APPROVE", "its verdict is PARTIAL_APPROVE"),
                         ("VERDICT: CHANGES_REQUESTED", "its verdict is REVISE"),
                         ("VERDICT: APPROVE\nVERDICT: BLOCKED", "several verdicts"),
                         ("VERDICT: BLOCKED\nVERDICT: APPROVE", "several verdicts"),
                         ("VERDICT: APPROVE with notes", "refusal or cannot record"),
                         ("REVISE the helper\nVERDICT: APPROVE", "not a bare APPROVE")):
        refused(_approve(d, _say(d, "SPRINT S1", body, d.marker())), "approval refused", needle)
        d.assert_not_approved()
    refused(d.push("main"), "push blocked")
    ok(_approve(d, _say(d, "SPRINT S1", "VERDICT: APPROVE\nBlocked items: none", d.marker())))  # control
    ok(d.push("main"))


def test_v3_a_later_blocked_reply_to_the_sprint_request_closes_delivery():
    d = hkd.Delivery("v3_revoke")
    _evidence(d)
    rid = _say(d, "SPRINT S1", "VERDICT: APPROVE", d.marker())
    ok(_approve(d, rid))
    ok(d.push("main"))
    for word in ("BLOCKED", "PARTIAL_APPROVE"):
        _say(d, "SPRINT S1", f"VERDICT: {word}", rid=rid)
        result = d.push("main")
        assert result.rc != 0 and "approval ok" not in result.all, (word, result.all)


def test_v3_supersession_needs_an_approve():
    d = hkd.Delivery("v3_supersede")
    ok(h.git(d.repo, "checkout", "-q", "-b", "side"))
    lost = d.task_commit("lost.py", "lost = 1\n")
    ok(h.git(d.repo, "checkout", "-q", "sprint/s1"))
    replacement = d.task_commit("new.py", "new = 1\n")
    ok(h.git(d.repo, "push", "-q", "origin", f"{replacement}:refs/heads/main"))
    ok(h.git(d.repo, "fetch", "-q", "origin"))
    d.task_commit("tip.py", "tip = 1\n")
    scope = f"SUPERSEDE S1-T1 {lost} {replacement}"
    record = ["record-supersession", "S1-T1", "--old", lost, "--replacement", replacement, "--target", "main",
              "--request-id"]
    echo = f"SUPERSEDE: {lost} \u2192 {replacement}"
    for word in ("BLOCKED", "PARTIAL_APPROVE", "REVISE"):
        result = d.ledger(*record, _say(d, scope, f"VERDICT: {word}\n{echo}", d.marker()))
        refused(result, "supersession refused", f"its verdict is {word}")
        assert not d.data()["sprints"][0]["tasks"][0].get("commit_supersessions")
    ok(d.ledger(*record, _say(d, scope, f"VERDICT: APPROVE\n{echo}", d.marker())))  # control


# ---- V6 ---------------------------------------------------------------

def test_v6_recorded_non_approve_commit_reviews_do_not_block_the_sprint():
    d = hkd.Delivery("v6")
    commits = [d.code, d.task_commit("a.py", "value = 2\n"), d.task_commit("a.py", "value = 3\n")]
    words = ("BLOCKED", "PARTIAL_APPROVE", "REVISE")
    for sha, word in zip(commits, words):
        ok(_record(d, sha, _say(d, "COMMIT S1-T1", f"VERDICT: {word}", sha=sha)))
    _evidence(d)
    ok(_approve(d, _say(d, "SPRINT S1", "VERDICT: APPROVE", d.marker())))
    ok(d.push())
    ok(d.push("main"))
    assert [_reviews(d)[s]["verdict"] for s in commits] == list(words), _reviews(d)


# ---- V7 ---------------------------------------------------------------

def test_v7_the_gate_skill_names_the_four_verdict_lines_and_only_approve_opens_delivery():
    text = (h.SRC / "harness" / "skills" / "gpt-pm-gate" / "SKILL.md").read_text(encoding="utf-8")
    for name in ALL:
        assert f"`VERDICT: {name}`" in text, name
    assert "Only APPROVE opens delivery" in text


# ---- round 4: V1 decoration and structure, V4, V5, V7 ------------------

# each entry is a whole line; the expected value is the canonical name of the word it carries
DECORATED = ("**VERDICT:** {}", "`VERDICT: {}`", "VERDICT: **{}**", "VERDICT: `{}`", "- VERDICT: {}",
             "+ VERDICT: {}", "1. {}", "2) {}", "1. VERDICT: {}", "- {}", "> VERDICT: {}", "> - **{}**",
             "_VERDICT: {}_", "__{}__", "*{}*", "**Verdict:** `{}`.", "FINAL VERDICT: {}",
             "FINAL_VERDICT: {}", "final verdict: {}", "## FINAL VERDICT: {}", "  - > **FINAL_VERDICT:** **{}**")


def test_v1_r4_inline_decoration_and_leading_structure_are_removed_before_reading():
    _check_forms(DECORATED)


def test_v1_r4_the_word_case_is_free():
    _check_forms(("verdict: {}", "Verdict: {}"))
    for name, words in SPELLINGS.items():
        for word in words:
            line = f"verdict: {word}" if word in ("BLOCKER", "BLOCK") else word
            assert ledger_mod.reply_verdicts(f"{line.lower()}\n") == ({name}, False), word


def test_v4_r4_decorated_second_verdicts_still_conflict_with_approve():
    others = ["- VERDICT: BLOCKED", "1. BLOCKED", "**VERDICT:** REVISE", "> VERDICT: PARTIAL_APPROVE",
              "`BLOCKED`", "FINAL VERDICT: BLOCKED", "- REVISE"]
    _all_refused([f"VERDICT: APPROVE\n{x}" for x in others] + [f"{x}\nVERDICT: APPROVE" for x in others])


def _refused_with_and_without_approve(lines):
    wrong = []
    for line in lines:
        for body in (line, f"VERDICT: APPROVE\n{line}", f"{line}\nVERDICT: APPROVE"):
            reply, why, verdict = _find(body)
            if reply is not None or "not a bare" not in why or ("APPROVE" in body.split(line) and
                                                                "no verdict line" in why):
                wrong.append((body, reply, verdict, why.rsplit(": ", 1)[-1]))
    assert not wrong, f"{len(wrong)} case(s):\n" + "\n".join(map(str, wrong))


def test_v4_r4_a_label_line_that_is_not_one_known_word_refuses_the_reply():
    _refused_with_and_without_approve(
        ["VERDICT: BLOCKED - x", "VERDICT: APPROVE with notes", "Final verdict: BLOCKED because x", "VERDICT: RESEND",
         "**VERDICT:** BLOCKED - x", "- VERDICT: APPROVE, mostly", "> FINAL_VERDICT: no idea"])


def test_v4_r4_a_line_beginning_with_a_negative_word_after_decoration_quote_or_heading_refuses():
    words = ["REVISE the helper", "REQUEST CHANGES to a.py", "MODIFY line 3",
             "REJECT this", "RESEND the diff", "NOT APPROVED yet"]
    lines = [f"{lead}{w}" for lead in ("", "> ", "## ", "**") for w in words]
    lines += ["**REJECT** this", "`RESEND` please", "> ## Not approved"]
    _all_refused([f"VERDICT: APPROVE\n{x}" for x in lines] + [f"{x}\nVERDICT: APPROVE" for x in lines])


def test_v4_r4_qualified_blocked_partial_and_approve_with_lines_refuse():
    words = ["BLOCKED: could not read the diff", "BLOCKED - no access", "BLOCKER \u2014 the diff is cut",
             "PARTIAL APPROVE: two findings", "PARTIALLY APPROVED - see below", "PARTIAL APPROVAL \u2014 rest later",
             "APPROVE WITH CHANGES", "APPROVED WITH two nits"]
    lines = [f"{lead}{w}" for lead in ("", "> ", "## ") for w in words]
    lines += ["**BLOCKED:** could not read the diff", "**APPROVE WITH** changes"]
    _refused_with_and_without_approve(lines)


PROSE = ("Changes requested: none", "Blocked items: none", "Blocker findings: 0",
         "Partial approval was considered and rejected as an option", "## Blocker\nnone", "### Blocker\n\nnone",
         "- Modify the helper later", "1. Reject empty input", "- BLOCKED: no access", "2) Revise the docs next sprint",
         "+ Request changes are tracked in the backlog", "- Resend logic has no test", "> Changes requested: none")


def test_v5_r4_prose_headings_and_finding_bullets_do_not_refuse_an_approve():
    wrong = []
    for line in PROSE:
        for body in (f"VERDICT: APPROVE\n{line}", f"{line}\nVERDICT: APPROVE"):
            reply, why, verdict = _find(body, ("APPROVE",))
            if (reply, verdict) != ("r1", "APPROVE"):
                wrong.append((body, verdict, why.rsplit(": ", 1)[-1]))
    assert not wrong, f"{len(wrong)} case(s):\n" + "\n".join(map(str, wrong))


def test_v5_r4_prose_alone_is_no_verdict():
    for line in PROSE:
        found, _ = ledger_mod.reply_verdicts(line + "\n")
        assert found == set(), (line, found)


def test_v2_r4_review_commit_records_decorated_verdicts_under_the_canonical_name():
    d = hkd.Delivery("r4_canon")
    for body, name in (("- VERDICT: BLOCKED", "BLOCKED"), ("VERDICT: **REQUEST_CHANGES**", "REVISE"),
                       ("**FINAL VERDICT:** `PARTIAL APPROVAL`", "PARTIAL_APPROVE"), ("> APPROVED", "APPROVE")):
        sha = d.task_commit("a.py", f"value = {len(body)}\n")
        result = ok(_record(d, sha, _say(d, "COMMIT S1-T1", body, sha=sha)))
        assert f"review={name} " in result.out, result.all
        assert _reviews(d)[sha]["verdict"] == name, _reviews(d)


def test_v7_r4_full_successful_path_review_commit_supersession_and_sprint_approve():
    d = hkd.Delivery("r4_full")
    ok(h.git(d.repo, "checkout", "-q", "-b", "side"))
    lost = d.task_commit("lost.py", "lost = 1\n")
    ok(h.git(d.repo, "checkout", "-q", "sprint/s1"))
    replacement = d.task_commit("new.py", "new = 1\n")
    ok(h.git(d.repo, "push", "-q", "origin", f"{replacement}:refs/heads/main"))
    ok(h.git(d.repo, "fetch", "-q", "origin"))
    tip = d.task_commit("tip.py", "tip = 1\n")
    result = ok(_record(d, tip, _say(d, "COMMIT S1-T1", "**VERDICT: APPROVE**", sha=tip)))
    assert "review=APPROVE " in result.out, result.all
    ok(d.ledger("record-supersession", "S1-T1", "--old", lost, "--replacement", replacement, "--target", "main",
                "--request-id", _say(d, f"SUPERSEDE S1-T1 {lost} {replacement}",
                                     f"> VERDICT: APPROVE\nSUPERSEDE: {lost} \u2192 {replacement}", d.marker())))
    assert d.data()["sprints"][0]["tasks"][0].get("commit_supersessions")
    _evidence(d)
    result = ok(_approve(d, _say(d, "SPRINT S1", "VERDICT: APPROVE", d.marker())))
    assert "approval bound to" in result.all, result.all
    assert d.data()["approval"]["head"] == h.head(d.repo)
    ok(d.push())
    ok(d.push("main"))


# ---- round 5: the two questions of b09d176 ----------------------------

NBSP, ZW = "\xa0", ("\u200b", "\u200c", "\u200d", "\u200e", "\u200f", "\u2060", "\ufeff")


def _state(body):
    """('usable', NAME) when the reply has exactly one verdict and is not refused, else ('unusable', names)."""
    found, bad = ledger_mod.reply_verdicts(f"{body}\nHEAD: {SHA}\n")
    return ("usable", next(iter(found))) if len(found) == 1 and not bad else ("unusable", tuple(sorted(found)))


def _expect(bodies, want):
    wrong = [(b, _state(b)) for b in bodies if _state(b) != ("usable", want)]
    assert not wrong, f"{len(wrong)} case(s), want {want}:\n" + "\n".join(map(repr, wrong))


def _not_usable(bodies):
    wrong = [(b, _state(b)) for b in bodies if _state(b)[0] == "usable"]
    assert not wrong, f"{len(wrong)} case(s) usable:\n" + "\n".join(map(repr, wrong))


def _refuses_approve(lines):
    wrong = []
    for line in lines:
        for body in (f"VERDICT: APPROVE\n{line}", f"{line}\nVERDICT: APPROVE"):
            got = _state(body)
            if got == ("usable", "APPROVE"):
                wrong.append(body)
    assert not wrong, f"{len(wrong)} refusal(s) let an approve through:\n" + "\n".join(map(repr, wrong))


def test_q1_r5_the_accepted_approve_forms():
    good = ["VERDICT: APPROVE", "APPROVE", "APPROVED", "**VERDICT: APPROVE**", "### APPROVE",
            "> VERDICT: APPROVED.", "> APPROVE", "## VERDICT: APPROVED...", "~~x~~\nVERDICT: APPROVE",
            "VERDICT:" + NBSP + "APPROVE"]
    _expect(good, "APPROVE")
    wrong = [b for b in good if _find(b, ("APPROVE",))[0] != "r1"]  # each with its HEAD line, through the log
    assert not wrong, wrong


def test_q1_r6_decoration_inside_the_line_is_not_an_approval():
    _not_usable(["**VERDICT:** APPROVE", "VERDICT: **APPROVE**", "FINAL VERDICT: APPROVED.",
                 "FINAL_VERDICT: APPROVE"])


def test_q1_r6_a_struck_through_approve_does_not_approve():
    for body in ("~~APPROVE~~", "~~VERDICT: APPROVE~~", "VERDICT: ~~APPROVE~~", "> ~~VERDICT: APPROVE~~"):
        assert _state(body) != ("usable", "APPROVE"), body


def test_q1_r5_a_list_item_is_not_an_approve_line():
    for body in ("- VERDICT: APPROVE", "2. Approve.", "1. APPROVE", "+ VERDICT: APPROVED",
                 "2) APPROVE", "  - **VERDICT:** APPROVE", "> - APPROVE", "Findings:\n2. Approve."):
        assert "APPROVE" not in ledger_mod.reply_verdicts(body + "\n")[0], body


def test_q1_r5_another_verdict_on_its_own_line_refuses():
    _refuses_approve(["- VERDICT: BLOCKED", "1. BLOCKED", "## BLOCKED", "## Partial approve", "VERDICT: REVISE",
                      "**Verdict**: BLOCKED", "* VERDICT: PARTIAL\\_APPROVE", "## PARTIALLY APPROVED",
                      "VERDICT: CHANGES REQUESTED", "- REQUEST_CHANGES"])


def test_q1_r5_an_unknown_word_on_a_label_line_refuses():
    _refuses_approve(["VERDICT: BLOCKED - x", "VERDICT: RESEND", "VERDICT: APPROVE with notes", "VERDICT: LGTM",
                      "- VERDICT: maybe", "## Final verdict: no"])


def test_q1_r5_a_line_beginning_with_a_negative_word_refuses():
    words = ("REVISE", "REQUEST CHANGES", "MODIFY", "REJECT", "RESEND", "NOT APPROVED")
    _refuses_approve([f"{lead}{w} the helper" for w in words for lead in ("", "> ", "## ")]
                     + [f"{w.lower()}: reason" for w in words]
                     + ["Reject the change", "> REVISE the helper", NBSP + "REJECT: reason", "REJECT" + NBSP + "this",
                        "RE\u200bJECT: reason", "REQUEST" + NBSP + "CHANGES now"])


def test_q1_r5_a_line_that_is_only_a_negative_word_refuses_behind_any_lead():
    words = ("REVISE", "REJECT", "REJECTED", "MODIFY", "RESEND", "BLOCKED", "REQUEST CHANGES", "CHANGES REQUESTED",
             "NOT APPROVED")
    _refuses_approve([f"{lead}{w}{end}" for w in words for lead in ("", "- ", "* ", "1. ", "\u274c ", "\u2014 ")
                      for end in ("", ".", "!", "!!", ":")] + ["## Changes requested", "- **REJECT**", "* reject"])


def test_q1_r5_blocker_and_blocked_with_content_refuse():
    _refuses_approve(["BLOCKED: no access", "BLOCKER: data loss in X", "BLOCKED \u2013 reason", "BLOCKED - reason",
                      "BLOCKER \u2014 reason", "Blocker: null dereference", "> BLOCKED: x", "## Blocker: x",
                      "**BLOCKER:** nothing checks the input", "Blocker: notable data loss", "BLOCKER: 0-day in x",
                      "BLOCKED because unreadable", "PARTIALLY APPROVED - two findings",
                      "APPROVE WITH changes", "Approved with nits", "> APPROVE WITH CHANGES"])


def test_q1_r5_content_that_only_begins_with_a_none_word_is_content():
    """Only `none`, `no`, `nil`, `n/a`, `0` or nothing as the whole content is no content."""
    _refuses_approve(["BLOCKER: no input validation in x", "Blocker: no authentication on the route",
                      "Blocked: no access to the diff", "BLOCKER - no tests for the delete path",
                      "BLOCKER: none of the callers check the result", "BLOCKER: n/a values crash the parser",
                      "BLOCKER: 0 rows are locked before the update"])


NOT_REFUSALS = ("Blocker: none", "BLOCKER: 0", "BLOCKER: no", "BLOCKER: nil", "BLOCKER: n/a", "BLOCKER:", "BLOCKER -",
                "Blocker \u2014 none", "**Blocker:** none.", "Blocked items: none", "Blocker findings: 0",
                "## Blocker\nnone", "- Modify the helper later", "1. Reject empty input",
                "- BLOCKED: no access", "Changes requested: none", "No changes requested.",
                "Partial approval was considered and rejected as an option", "| Reject stale | ok |",
                "Blockers: none", "BLOCKER: (none)", "BLOCKED: nothing", "BLOCKER: \u043d\u0435\u0442",
                "Blocker: None.", "BLOCKED - none", "BLOCKED: none", "`BLOCKED` is recorded and never opens delivery.",
                "PARTIAL_APPROVE is a new verdict.")


def test_q1_r5_these_lines_keep_the_approval():
    wrong = []
    for line in NOT_REFUSALS:
        for body in (f"VERDICT: APPROVE\n{line}", f"{line}\nVERDICT: APPROVE"):
            if _state(body) != ("usable", "APPROVE"):
                wrong.append((body, _state(body)))
    assert not wrong, f"{len(wrong)} case(s):\n" + "\n".join(map(repr, wrong))


def test_q1_r7_a_lower_case_partial_approval_with_a_reason_refuses_and_the_prose_about_it_does_not():
    _refuses_approve(["partial approval: authentication remains unresolved"])
    line = "Partial approval was considered and rejected as an option"
    for body in (f"VERDICT: APPROVE\n{line}", f"{line}\nVERDICT: APPROVE"):
        assert _state(body) == ("usable", "APPROVE"), (body, _state(body))


def test_q1_r5_a_refusal_line_without_an_approve_line_is_never_an_approval():
    for line in NOT_REFUSALS:
        assert "APPROVE" not in ledger_mod.reply_verdicts(line + "\n")[0], line


Q2_EXAMPLES = (("VERDICT: REVISE\nBLOCKER: null dereference in x", "REVISE"),
               ("VERDICT: REVISE\n## Changes requested\n- Modify the helper", "REVISE"),
               ("- VERDICT: BLOCKED\nBLOCKED: could not read", "BLOCKED"),
               ("VERDICT: PARTIAL_APPROVE\nReject the second part", "PARTIAL_APPROVE"))


def test_q2_r5_findings_are_prose_next_to_a_non_approve_verdict():
    for body, name in Q2_EXAMPLES:
        _expect([body], name)


def test_q2_r5_spellings_behind_any_structure():
    for name in ("REVISE", "BLOCKED", "PARTIAL_APPROVE"):
        words = [w for w in SPELLINGS[name] if w not in ("BLOCKER", "BLOCK")]
        if name == "PARTIAL_APPROVE":
            words.append("PARTIAL\\_APPROVE")
        _expect([f.format(w) for w in words for f in ("{}", "- {}", "1. {}", "> VERDICT: {}", "\u274c {}",
                                                      "## VERDICT: {}", "- **{}**")], name)
    _expect(["VERDICT: BLOCKER", "**VERDICT:** BLOCK", "- VERDICT: BLOCKER"], "BLOCKED")


def test_q2_r5_a_heading_without_label_states_the_verdict():
    """c2686d3: a REVISE-family heading without the label is a section title; BLOCKED and PARTIAL headings state one."""
    _expect(["## BLOCKED"], "BLOCKED")
    _expect(["## Partial approve"], "PARTIAL_APPROVE")
    for body in ("## REVISE", "### CHANGES REQUESTED", "## Request changes"):
        assert ledger_mod.reply_verdicts(body + "\n")[0] == set(), body


def test_q2_r5_not_recordable():
    _not_usable(["VERDICT: REVISE\nVERDICT: BLOCKED", "REVISE\nPARTIAL_APPROVE", "VERDICT: BLOCKED\n## Partial approve",
                 "VERDICT: REVISE\nVERDICT: BLOCKED - x", "VERDICT: BLOCKED - x\nVERDICT: REVISE",
                 "VERDICT: REVISE - see findings", "## Blocker\nnone", "Blocker", "BLOCK", "", "Looks fine.",
                 "BLOCKER: data loss in X"])


def test_q2_r5_review_commit_records_the_four_examples_under_their_names():
    d = hkd.Delivery("r5_examples")
    for n, (body, name) in enumerate(Q2_EXAMPLES):
        sha = d.task_commit("a.py", f"value = {n + 10}\n")
        result = ok(_record(d, sha, _say(d, "COMMIT S1-T1", body, sha=sha)))
        assert f"review={name} " in result.out, result.all
        assert _reviews(d)[sha]["verdict"] == name, _reviews(d)
    for body in ("VERDICT: REVISE\nVERDICT: BLOCKED - x", "VERDICT: REVISE - see findings", "## Blocker\nnone"):
        sha = d.task_commit("a.py", f"value = {len(body) + 100}\n")
        refused(_record(d, sha, _say(d, "COMMIT S1-T1", body, sha=sha)), "commit review refused", "not a bare")
        assert sha not in _reviews(d), _reviews(d)


def test_q_r5_sprint_approve_and_push_name_the_verdict_found():
    d = hkd.Delivery("r5_sprint")
    _evidence(d)
    for body, name in Q2_EXAMPLES:
        refused(_approve(d, _say(d, "SPRINT S1", body, d.marker())), "approval refused", f"its verdict is {name}")
        d.assert_not_approved()
    for body in ("- VERDICT: APPROVE", "2. Approve.", "## BLOCKED\nVERDICT: APPROVE"):
        refused(_approve(d, _say(d, "SPRINT S1", body, d.marker())), "approval refused")
        d.assert_not_approved()
    rid = _say(d, "SPRINT S1", "VERDICT: APPROVE\nBlocker: none", d.marker())
    ok(_approve(d, rid))
    ok(d.push("main"))
    for body, name in Q2_EXAMPLES:
        _say(d, "SPRINT S1", body, rid=rid)
        refused(d.push("main"), "push blocked", f"its verdict is {name}")


# ---- round 6: c2686d3 ---------------------------------------------------

P2_LINES = (
    "- VERDICT: BLOCKED", "1. BLOCKED", "## BLOCKED", "## Partial approve", "VERDICT: REVISE", "**Verdict**: BLOCKED",
    "\u200bVERDICT: BLOCKED", "VERDICT: BLOCKED - x", "VERDICT: RESEND",
    "REVISE the helper", "REQUEST CHANGES to a.py", "MODIFY line 3", "REJECT this", "RESEND the diff",
    "NOT APPROVED", "NOT  APPROVED", "* NOT APPROVED yet: the migration drops data", "* REVISE: add the null check",
    "* Modify the helper", "* **Reject** empty input", "> REVISE the helper", NBSP + "REJECT: reason",
    "Changes requested: fix the null check", "Changes requested for a.py", "CHANGES_REQUESTED - two items",
    "- REJECT", "- REJECT!!", "- REJECT:", "1. NOT APPROVED", "\u274c REJECT", "## Changes requested",
    "BLOCKER: no input validation in x", "Blocker: no authentication on the route",
    "Blocked: no access to the diff", "BLOCKER - no tests for the delete path",
    "BLOCKER: none of the callers check the result", "BLOCKER: none found", "BLOCKER: n/a values crash the parser",
    "BLOCKER: 0 rows are locked", "BLOCKER: 0-day in x", "BLOCKED: no access", "BLOCKED \u2013 reason",
    "BLOCKER \u2014 reason", "BLOCKED because unreadable", "BLOCKED (reason)", "BLOCKED. Cannot review",
    "PARTIALLY APPROVED - two findings", "APPROVE WITH CHANGES")


def test_q1_r6_every_refusal_line_of_the_specification_refuses_an_approve():
    _refuses_approve(P2_LINES)


NOT_APPROVALS_AS_ARRIVED = (
    "VERDICT: APPROVE\\.", "VERDICT\\: APPROVE", "APPR\\OVE", "VERDICT: APP\u200bROVE", "\ufeffVERDICT: APPROVE",
    "FINAL VERDICT: APPROVE", "FINAL_VERDICT: APPROVE", "**VERDICT:** APPROVE", "`VERDICT: APPROVE`")


def test_q1_r6_the_approve_line_is_read_exactly_as_it_arrived():
    _not_usable(list(NOT_APPROVALS_AS_ARRIVED))
    wrong = [b for b in NOT_APPROVALS_AS_ARRIVED if _find(b, ("APPROVE",))[0] is not None]
    assert not wrong, f"{len(wrong)} accepted through the log:\n" + "\n".join(map(ascii, wrong))


def test_q1_r6_an_escaped_or_zero_width_resend_next_to_an_approve_refuses():
    _refuses_approve(["RESEND\\_REQUIRED: the diff was truncated", "RESEND\u200bnow"])


P4_EXAMPLES = (
    ("VERDICT: REVISE\nBLOCKER: null dereference in x", "REVISE"),
    ("VERDICT: REVISE\n## Changes requested\n- Modify the helper", "REVISE"),
    ("VERDICT: REVISE\n\u041d\u0435 BLOCKED.", "REVISE"), ("VERDICT: BLOCKED", "BLOCKED"),
    ("**VERDICT: BLOCKER**", "BLOCKED"), ("1. BLOCKED", "BLOCKED"), ("VERDICT: **BLOCKED**", "BLOCKED"),
    ("- VERDICT: BLOCKED\nBLOCKED: could not read", "BLOCKED"),
    ("VERDICT: PARTIAL_APPROVE\nReject the second part", "PARTIAL_APPROVE"),
    ("VERDICT: PARTIALLY APPROVED.", "PARTIAL_APPROVE"), ("PARTIAL\\_APPROVE", "PARTIAL_APPROVE"),
    ("VERDICT: CHANGES_REQUESTED", "REVISE"), ("> VERDICT: REVISE", "REVISE"))


def test_q2_r6_every_recording_example_of_the_specification():
    for body, name in P4_EXAMPLES:
        _expect([body], name)
        assert _find(body)[::2] == ("r1", name), (body, _find(body))


def test_q2_r6_bare_and_unrecordable_replies():
    for body in ("BLOCKER", "BLOCK", "## Blocker", "## REVISE"):
        assert ledger_mod.reply_verdicts(body + "\n")[0] == set(), body
    _not_usable(["VERDICT: REVISE\nVERDICT: BLOCKED", "VERDICT: BLOCKED\nVERDICT: PARTIAL_APPROVE",
                 "VERDICT: REVISE\nVERDICT: LGTM", "VERDICT: REVISE - see findings", "## Blocker\nnone",
                 "No verdict here."])


def test_p6_r6_the_texts_ask_for_the_head_line_and_an_undecorated_verdict():
    skill = (h.SRC / "harness" / "skills" / "gpt-pm-gate" / "SKILL.md").read_text(encoding="utf-8")
    line = next(x for x in skill.splitlines() if "without decoration" in x)
    assert "repeat the line `HEAD: <outgoing-sha>`" in line, line
    assert "end with one line of its own, without decoration" in line, line
    for name in ALL:
        assert f"`VERDICT: {name}`" in line, name
    verify = (h.SRC / "harness" / "commands" / "verify.md").read_text(encoding="utf-8")
    assert re.search(r"commit the tests and every fix, naming every task the tests cover in the last line "
                     r"\(`Tasks: <id>, <id>`\)", verify)


def test_p0_r6_nothing_the_reader_before_the_sprint_refused_is_a_usable_approve():
    forms = ["VERDICT: APPROVE", "APPROVE", "APPROVED", "**VERDICT: APPROVE**", "### APPROVE",
             "> VERDICT: APPROVED.", "- VERDICT: APPROVE", "2. Approve.", "* APPROVE", "**VERDICT:** APPROVE",
             "VERDICT: **APPROVE**", "`VERDICT: APPROVE`", "`APPROVE`", "~~APPROVE~~", "~~VERDICT: APPROVE~~",
             "FINAL VERDICT: APPROVE", "_VERDICT_: APPROVE", "VERDICT: APPROVE\\.",
             "VERDICT: APP\u200bROVE", "\ufeffVERDICT: APPROVE", "VERDICT: APPROVE\u200b",
             "VERDICT\\: APPROVE", "APPR\\OVE", "FINAL_VERDICT: APPROVE", "VERDICT\u200b: APPROVE"]
    lines = sorted(set(forms) | set(P2_LINES) | set(NOT_REFUSALS) | set(PROSE)
                   | {x for body, _ in P4_EXAMPLES for x in body.split("\n")}
                   | {"RESEND\u200bnow", "RESEND\\now", "RESEND\\_REQUIRED: the diff was truncated", "VERDICT: BLOCKED", "VERDICT: RESEND."})
    bodies = []
    for form in forms:
        bodies.append(form)
        for x in lines:
            bodies += [f"{form}\n{x}", f"{x}\n{form}"]
    rng = random.Random(6)  # fixed seed: the same two-line combinations in every run
    bodies += [f"{rng.choice(forms)}\n{rng.choice(lines)}\n{rng.choice(lines)}" for _ in range(3000)]
    bodies = list(dict.fromkeys(bodies))
    refused_before = [b for b in bodies if not _pre_sprint_approves(f"{b}\nHEAD: {SHA}\n")]
    opened = [b for b in refused_before if _state(b) == ("usable", "APPROVE")]
    print(f"P0: {len(bodies)} combinations checked, {len(refused_before)} refused by the reader of 94feff8, "
          f"{len(opened)} of those usable now")
    assert len(bodies) >= 150 and len(refused_before) >= 150
    by_form = {}
    for b in opened:
        for part in b.split("\n"):
            if part in forms or "RESEND" in part:
                by_form.setdefault(part, b)
    assert not opened, f"{len(opened)} reply(ies) refused before are usable now, e.g.:\n" + "\n".join(
        ascii(b) for b in by_form.values())


if __name__ == "__main__":
    raise SystemExit(h.run_all(globals(), workers=6))
