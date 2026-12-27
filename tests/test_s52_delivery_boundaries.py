"""S52: delivery-boundary contracts.

A  rules_gate: a literal push URL must belong to exactly one remote, as that remote's only push URL.
B  ledger verify drops the sprint's regression and the approval that names this sprint.
C  approve --target / check-approval refuse outgoing code of a CLOSED sprint.
D  _pm_approval: any other verdict anywhere in a reply refuses it.
E  build.emit_cline writes the managed manifest last.
F  ask_routing_gate logs length and sha256 of a routed question, never its text.
G  agent_visibility: a failing `git config core.filemode` gives no evidence.

Everything runs in temporary repositories and folders.
Usage: python tests/test_s52_delivery_boundaries.py [prefix ...]"""
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path
from unittest import mock


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


HERE = Path(__file__).resolve().parent
s51 = _load("s52_s51", HERE / "test_s51_sprint_set.py")
s46 = _load("s52_s46", HERE / "test_s46_source_rules_gate.py")
s49, hkd, h, ok, refused, build = s51.s49, s51.hkd, s51.h, s51.ok, s51.refused, s51.build
HOOKS = h.SRC / "harness" / "hooks"
sys.path.insert(0, str(HOOKS))


# ---- A. push URL ownership --------------------------------------------------

ONE_URL = "single push URL of exactly one configured remote"


def _add_remote(fx, name, *push_urls):
    ok(h.git(fx.repo, "remote", "add", name, push_urls[0]))
    for url in push_urls:
        ok(h.git(fx.repo, "remote", "set-url", "--add", "--push", name, url))


def test_a_url_shared_with_a_multi_url_remote_is_refused_in_either_listing_order():
    for name in ("aaa", "zzz"):  # listed before and after origin
        for order in ("a_first", "a_last"):
            fx = s46.Fx("s52_shared")
            _, b = s46._bare("s52_b")
            fx.allowed()
            _add_remote(fx, name, *((fx.url, b) if order == "a_first" else (b, fx.url)))
            fx.refused(ONE_URL)


def test_a_multi_url_remote_without_the_url_does_not_refuse():
    fx = s46.Fx("s52_unrelated")
    _, b = s46._bare("s52_b")
    _, c = s46._bare("s52_c")
    _add_remote(fx, "other", b, c)
    fx.allowed()


def test_a_origin_with_two_push_urls_is_refused():
    fx = s46.Fx("s52_origin2")
    _, b = s46._bare("s52_b")
    ok(h.git(fx.repo, "remote", "set-url", "--add", "--push", "origin", fx.url))
    fx.allowed()  # control: one explicit push URL
    ok(h.git(fx.repo, "remote", "set-url", "--add", "--push", "origin", b))
    fx.refused(ONE_URL)


# ---- B. a new verify drops regression and approval ---------------------------

def _approved(name):
    d = s49.Sprint(name)
    d.verify()
    d.agent()
    ok(d.regression())
    d.receipts()
    d.assert_delivers()
    ok(d.manual_check())
    return d


def _push_refused(d):
    for result in (d.push(), d.push("main"), d.manual_check()):
        # not hkd.refused: its "approval bound" marker also occurs in the refusal text "needs an approval bound to ..."
        assert result.rc != 0, result.all
        assert "push blocked" in result.all or "approval check blocked" in result.all, result.all
        assert "approval ok" not in result.all and "Traceback" not in result.all, result.all


def test_b_new_passing_verify_drops_regression_and_own_approval_and_push_is_refused():
    d = _approved("s52_reverify")
    d.verify()
    data = d.data()
    assert "regression" not in data["sprints"][0], data["sprints"][0].get("regression")
    assert data["approval"] is None, data["approval"]
    _push_refused(d)


def test_b_new_failing_verify_drops_them_too():
    d = _approved("s52_fail")
    ok(d.ledger("verify", "S1-T1", "--result", "fail", "--evidence", "broken"))
    data = d.data()
    assert "regression" not in data["sprints"][0] and data["approval"] is None, data
    _push_refused(d)


def test_b_approval_of_another_sprint_and_its_regression_stay():
    d = _approved("s52_other")
    ok(d.ledger("sprint-add", "--id", "S2", "--title", "two", "--branch", "sprint/s2"))
    data = d.data()
    data["approval"]["sprint"] = "S2"
    data["sprints"][1]["regression"] = {"head": "f" * 40, "marker": "S2"}
    d.write(data)
    before = data["approval"]
    d.verify()
    data = d.data()
    assert data["approval"] == before, data["approval"]
    assert data["sprints"][1]["regression"]["marker"] == "S2"
    assert "regression" not in data["sprints"][0]


def test_b_refused_verify_keeps_regression_and_approval():
    d = _approved("s52_refused")
    before = d.data()
    result = d.ledger("verify", "S1-T1", "--result", "pass", "--evidence", "no roles")
    assert result.rc != 0, result.all
    after = d.data()
    assert after["approval"] == before["approval"]
    assert after["sprints"][0]["regression"] == before["sprints"][0]["regression"]


# ---- C. closed sprint with undelivered code ----------------------------------

def _closed_refusal(result, sid="S1"):
    refused(result, "closed sprint", "reopen")
    line = next(ln for ln in result.all.splitlines() if "closed sprint" in ln)
    assert line.rstrip().endswith(sid), line


def _close(d, sid="S1"):
    ok(d.ledger("sprint-close", sid, "--force"))


def test_c_approve_scoped_and_unscoped_name_the_closed_sprint():
    d = hkd.Delivery("s52_closed_approve")
    d.evidence()
    _close(d)
    for sprint in (True, False):
        _closed_refusal(d.approve(sprint=sprint))
        d.assert_not_approved()


def test_c_approve_of_another_open_sprint_names_the_closed_one():
    d = hkd.Delivery("s52_closed_other")
    _close(d)
    ok(d.ledger("sprint-add", "--id", "S2", "--title", "two", "--branch", "sprint/s1"))
    ok(d.ledger("task-add", "--sprint", "S2", "--id", "S2-T1", "--title", "u", "--risk", "local"))
    d.task_commit("b.py", "other = 1\n", "S2-T1")
    sha, marker = h.head(d.repo), d.marker()
    rid = d.reply("SPRINT S2", sha, marker)
    _closed_refusal(d.ledger("approve", "--head", sha, "--request-id", rid, "--sprint", "S2", "--target", "main"))
    d.assert_not_approved()


def test_c_check_approval_refuses_a_stored_approval_after_the_sprint_is_closed_until_reopen():
    for scoped in (True, False):
        d = hkd.Delivery(f"s52_closed_push{int(scoped)}")
        d.evidence()
        d.assert_delivers()
        ok(d.manual_check())
        _close(d)
        if not scoped:  # an approval that names no sprint; only legal once no open sprint owns the commits
            data = d.data()
            del data["approval"]["sprint"]
            d.write(data)
        for result in (d.push(), d.push("main"), d.manual_check()):
            _closed_refusal(result)
        ok(d.ledger("reopen", "S1", "--reason", "deliver it", "--keep-evidence"))
        result = d.manual_check()
        assert "closed sprint" not in result.all, result.all


def test_c_closed_sprint_already_on_origin_main_does_not_refuse():
    d = hkd.Delivery("s52_published")
    _close(d)
    ok(h.git(d.repo, "push", "-q", "origin", "HEAD:main"))
    ok(h.git(d.repo, "fetch", "-q", "origin"))
    d.commit("later.py", "later = 1\n")  # operator fix, no sprint
    ok(d.approve(sprint=False))
    assert d.data()["approval"]["head"] == h.head(d.repo)
    ok(d.push("main"))
    ok(d.manual_check())


def test_c_closed_sprint_with_only_document_commits_does_not_refuse():
    d = hkd.Delivery("s52_docs", sprint=False)
    ok(d.ledger("sprint-add", "--id", "S1", "--title", "one", "--branch", "sprint/s1"))
    ok(d.ledger("task-add", "--sprint", "S1", "--id", "S1-T1", "--title", "t", "--risk", "local"))
    sha = d.task_commit("docs/note.md", "note\n")
    assert h.task(d.repo, "S1-T1")["commits"] == [sha]
    _close(d)
    ok(d.approve(sprint=False))
    ok(d.push("main"))
    ok(d.manual_check())


def test_c_published_code_plus_outgoing_document_of_a_closed_sprint_does_not_refuse():
    d = hkd.Delivery("s52_mixed")
    ok(h.git(d.repo, "push", "-q", "origin", "HEAD:main"))
    ok(h.git(d.repo, "fetch", "-q", "origin"))
    d.task_commit("docs/note.md", "note\n")
    _close(d)
    ok(d.approve(sprint=False))
    ok(d.manual_check())


# ---- D. one canonical verdict ------------------------------------------------

pm = _load("s52_pm", HOOKS / "_pm_approval.py")
SHA = "a" * 40


def _verdict(body):
    """(reply id or None, reason) of the real checker for a reply made of `body` and the HEAD line."""
    root = h.fresh("s52_pm")
    repo = h.fresh("s52_pm_repo")
    (root / "config").mkdir()
    (root / "state").mkdir()
    (root / "config" / "projects.json").write_text(
        json.dumps({"projects": [{"projectId": "proj", "repoRoots": [str(repo)]}]}), encoding="utf-8")
    rid = str(uuid.uuid4())
    rows = [{"direction": "outbound", "reviewRequestId": rid, "project": "proj", "text": f"review\nHEAD: {SHA}\n"},
            {"direction": "inbound", "reviewRequestId": rid, "project": "proj", "correlated": True,
             "replyId": "r1", "text": f"{body}\nHEAD: {SHA}\n"}]
    (root / "state" / "messages.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    with mock.patch.dict(os.environ, {"HARNESS_PM_BRIDGE_ROOT": str(root)}):
        reply, why, _ = pm.find_pm_approve(rid, SHA, "proj", repo)
    return reply, why


def _all_refused(extras):
    wrong = []
    for extra in extras:
        for body in (f"VERDICT: APPROVE\n{extra}", f"{extra}\nVERDICT: APPROVE"):
            reply, why = _verdict(body)
            if reply is not None or "not a bare APPROVE" not in why:
                wrong.append((body, reply, why))
    assert not wrong, wrong


def test_d_bare_approve_and_approved_are_accepted():
    for body in ("VERDICT: APPROVE", "VERDICT: APPROVED", "**VERDICT: APPROVE**"):
        assert _verdict(body) == ("r1", ""), (body, _verdict(body))


def test_d_another_verdict_elsewhere_in_a_line_is_refused():
    _all_refused(["[Review](#review) VERDICT: REJECT", "see VERDICT: REVISE", "see verdict: revise",
                  "Older round (VERDICT: REQUEST_CHANGES).", "note - VERDICT : BLOCKED",
                  "see **VERDICT**: **REJECT**", "see VERDICT: `MODIFY`", "see VERDICT: NOT APPROVED",
                  "see VERDICT: APPROVED_WITH_CHANGES"])


def test_d_another_final_verdict_elsewhere_in_a_line_is_refused():
    _all_refused(["[Review](#review) FINAL_VERDICT: REJECT", "see FINAL_VERDICT: REVISE"])


def test_d_quoted_or_decorated_other_verdicts_are_refused():
    _all_refused(['[Review](#review) VERDICT: "REJECT"', "VERDICT: -> REVISE", "VERDICT : (reject)",
                  "see VERDICT: 'REVISE'", "see VERDICT: [REJECT](#r)", "see VERDICT: _REJECT_", "see VERDICT:REJECT",
                  'x FINAL_VERDICT: "REVISE"', "see (VERDICT): REJECT"])


def test_d_bold_label_is_refused_and_a_fully_bold_line_is_accepted():
    for body in ("**VERDICT:** APPROVE", "**Verdict**: APPROVE", "VERDICT: **APPROVE**"):  # fail closed
        reply, why = _verdict(body)
        assert reply is None and "not a bare APPROVE" in why, (body, reply, why)
    assert _verdict("**VERDICT: APPROVE**") == ("r1", ""), _verdict("**VERDICT: APPROVE**")


def test_d_link_label_dash_and_hyphenated_verdicts_are_refused():
    _all_refused(["[VERDICT](#v): REJECT", "see VERDICT - REJECT", "see VERDICT: APPROVE-WITH-CHANGES"])


def test_d_prose_about_a_verdict_stays_harmless():
    for body in ("VERDICT: APPROVE\nThis verdict does not modify earlier approvals.",
                 "This verdict does not modify earlier approvals.\nVERDICT: APPROVE"):
        assert _verdict(body) == ("r1", ""), (body, _verdict(body))


# ---- E. the manifest is written last -----------------------------------------

def _cline(name):
    root, home, stale, source = s51._cline(name)
    rules = home / "rules" / "harness-v2.md"
    rules.parent.mkdir()
    rules.write_bytes(b"previous rules\n")
    return root, home, stale, source, rules, (home / ".harness-managed.json")


def _manifest_files(manifest):
    return set(json.loads(manifest.read_text(encoding="utf-8"))["files"])


def _interrupt_unlink(stale):
    real = Path.unlink

    def unlink(self, *args, **kwargs):
        if self == stale:
            raise KeyboardInterrupt
        return real(self, *args, **kwargs)

    return mock.patch.object(Path, "unlink", unlink)


def _interrupt_before_unlink(backup):
    real = build._validate_no_redirect

    def check(path, label):
        if label == "Cline stale target" and backup.exists():  # the backup exists only once planning is over
            raise KeyboardInterrupt
        return real(path, label)

    return mock.patch.object(build, "_validate_no_redirect", check)


def test_e_death_at_or_before_the_stale_unlink_keeps_the_old_manifest_and_a_rerun_cleans_up():
    for i, how in enumerate(("at", "before")):
        root, home, stale, source, rules, manifest = _cline(f"s52_die{i}")
        old = manifest.read_bytes()
        backup = root / "backup1"
        patch = _interrupt_unlink(stale) if how == "at" else _interrupt_before_unlink(backup)
        died = False
        with patch:
            try:
                s51._emit(source, home, backup)
            except KeyboardInterrupt:
                died = True
        assert died, how
        assert rules.read_bytes() == b"core\n", "control: the death happened after the writes started"
        assert stale.is_file() and manifest.read_bytes() == old, (how, manifest.read_bytes())
        s51._emit(source, home, root / "backup2")
        assert not stale.exists(), how
        files = _manifest_files(manifest)
        assert "skills/old/SKILL.md" not in files and {"skills/keep/SKILL.md", "rules/harness-v2.md"} <= files, files


def _assert_rolled_back(home, stale, rules, manifest, old):
    assert manifest.read_bytes() == old, manifest.read_bytes()
    assert stale.read_bytes() == s51.OLD
    assert rules.read_bytes() == b"previous rules\n"
    assert not (home / "skills" / "keep" / "SKILL.md").exists()


def test_e_oserror_from_the_stale_unlink_rolls_everything_back():
    root, home, stale, source, rules, manifest = _cline("s52_oserr_unlink")
    old = manifest.read_bytes()
    real = Path.unlink

    def unlink(self, *args, **kwargs):
        if self == stale:
            raise PermissionError("locked")
        return real(self, *args, **kwargs)

    with mock.patch.object(Path, "unlink", unlink):
        try:
            s51._emit(source, home, root / "backup")
        except OSError as e:
            assert "locked" in str(e), e
        else:
            raise AssertionError("no error")
    _assert_rolled_back(home, stale, rules, manifest, old)


def test_e_oserror_from_the_manifest_write_restores_the_removed_stale_file():
    root, home, stale, source, rules, manifest = _cline("s52_oserr_manifest")
    old = manifest.read_bytes()
    real = os.replace
    seen = []

    def replace(src, dst, *args, **kwargs):
        if Path(dst) == manifest and not seen:
            seen.append(stale.exists())
            raise OSError("disk full")
        return real(src, dst, *args, **kwargs)

    with mock.patch.object(build.os, "replace", replace):
        try:
            s51._emit(source, home, root / "backup")
        except OSError as e:
            assert "disk full" in str(e), e
        else:
            raise AssertionError("no error")
    assert seen == [False], "the manifest must be written after the stale removal"
    _assert_rolled_back(home, stale, rules, manifest, old)


# ---- F. routed question text stays out of the log ----------------------------

gate = _load("s52_ask", HOOKS / "ask_routing_gate.py")


def _gate(stdin_text):
    """(stdout, raw log) of one run of the real hook main() with its log redirected to a temporary folder."""
    state = h.fresh("s52_ask")
    out = io.StringIO()
    with mock.patch.object(gate, "STATE_DIR", state), mock.patch.object(gate, "DECISIONS_FILE", state / "d.jsonl"), \
            mock.patch.object(sys, "stdin", io.StringIO(stdin_text)), \
            mock.patch.dict(os.environ, {"CLAUDE_ASK_ROUTING_GATE": "on"}), contextlib.redirect_stdout(out):
        try:
            gate.main()
        except SystemExit:
            pass
    log_file = state / "d.jsonl"
    return out.getvalue(), log_file.read_text(encoding="utf-8") if log_file.is_file() else ""


# Built from parts so that no credential-shaped literal sits in the file.
CREDENTIAL = "sk-" + "FAKE" + "9q8w7e6r5t4y3u2i1o"


def _logged_only_as_digest(extra_words, decision, denied):
    question = f"Which zq7Layout {extra_words} {CREDENTIAL} ünïcode отчёт? " + "x" * 700 + " zq7Tail"
    header, label, description = "hdr-zq7Head", f"lbl-zq7Label {CREDENTIAL}", "dsc-zq7Desc"
    payload = {"tool_name": "AskUserQuestion", "tool_input": {"questions": [
        {"question": question, "header": header, "options": [{"label": label, "description": description}]}]}}
    expected = "\n".join([question, header, label, description])
    out, raw = _gate(json.dumps(payload))
    if denied:
        assert json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "deny", out
    else:
        assert not out.strip(), out
    rows = [json.loads(line) for line in raw.splitlines()]
    assert len(rows) == 1 and rows[0]["decision"] == decision, rows
    assert set(rows[0]) == {"decision", "reason", "question_chars", "question_sha256", "ts"}, rows
    assert rows[0]["question_chars"] == len(expected), rows
    assert rows[0]["question_sha256"] == hashlib.sha256(expected.encode("utf-8")).hexdigest(), rows
    for text in [CREDENTIAL, CREDENTIAL[:8], "zq7", "отчёт", "xxxxxxxx", "Which", "GPT-ASKED"] + extra_words.split():
        assert text.casefold() not in raw.casefold(), (text, raw)


def test_f_routed_question_is_logged_as_length_and_digest_only():
    _logged_only_as_digest("plain", "deny", True)


def test_f_gpt_asked_question_is_logged_as_length_and_digest_only():
    _logged_only_as_digest("[GPT-ASKED]", "allow", False)


def test_f_destructive_class_question_is_logged_as_length_and_digest_only():
    _logged_only_as_digest("wipeZZ deletes production", "allow", False)


def test_f_unreadable_stdin_does_not_put_its_text_in_the_log():
    out, raw = _gate('{"q": "' + CREDENTIAL)
    assert not out.strip() and "fail-open" in raw and CREDENTIAL[:8] not in raw, (out, raw)


# ---- G. core.filemode lookup failure ------------------------------------------

visibility = _load("s52_visibility", HOOKS / "agent_visibility.py")


def _snapshot(repo, code=None):
    """Snapshot of `repo`; with `code`, only the `config --bool core.filemode` call is made to exit with it."""
    real = subprocess.run
    faked = []

    def fake(cmd, *args, **kwargs):
        if code is not None and "core.filemode" in cmd:
            faked.append(cmd)
            return subprocess.CompletedProcess(cmd, code, "", "")
        return real(cmd, *args, **kwargs)

    import time
    with mock.patch.object(visibility.subprocess, "run", fake):
        result = visibility._product_diff_snapshot(str(repo), time.monotonic() + 120)
    assert code is None or len(faked) == 1 or not faked, faked
    return result, len(faked)


def test_g_unset_filemode_with_an_untracked_file_gives_a_snapshot():
    repo = h.mk_repo("s52_fm_unset")
    h.git(repo, "config", "--unset", "core.filemode")
    assert h.git(repo, "config", "--bool", "core.filemode").rc == 1
    (repo / "new.py").write_text("n = 1\n", encoding="utf-8", newline="\n")
    (head, digest), _ = _snapshot(repo)
    assert head == h.head(repo) and digest and digest != hashlib.sha256().hexdigest(), (head, digest)


def test_g_failing_filemode_lookup_is_not_evidence():
    repo = h.mk_repo("s52_fm_fail")
    (repo / "new.py").write_text("n = 1\n", encoding="utf-8", newline="\n")
    (_, control), _ = _snapshot(repo)
    assert control
    (_, one), calls = _snapshot(repo, 1)
    assert calls == 1 and one == control, (calls, one, control)
    for code in (2, 128, -1):
        (_, digest), calls = _snapshot(repo, code)
        assert calls == 1 and digest == "", (code, calls, digest)


if __name__ == "__main__":
    wanted = tuple(sys.argv[1:])
    raise SystemExit(h.run_all({k: v for k, v in globals().items() if not wanted or k.startswith(wanted)}))
