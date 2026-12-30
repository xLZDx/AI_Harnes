"""HK-CONTEXT.1: the decision-log and worktree-policy reminders: once per session in Claude Code, every prompt in Codex.

Every hook runs as a real process with the JSON a client sends on stdin; state lives in temporary folders."""
import importlib.util
import json
import os
import shutil
import stat
import sys
from pathlib import Path

_s = importlib.util.spec_from_file_location("hv2", Path(__file__).resolve().parent / "hv2.py")
h = importlib.util.module_from_spec(_s)
sys.modules["hv2"] = h
_s.loader.exec_module(h)

HOOKS = h.SRC / "harness" / "hooks"


class W:
    def __init__(self, client="claude"):
        root = h.fresh("ctx_rem")
        self.client = client
        self.state, self.scratch = root / "state", root / "scratch"
        self.scratch.mkdir()
        self.repo = h.mk_repo("ctx_rem_repo")
        (self.repo / "core").mkdir()
        (self.repo / "core" / "DECISION_LOG.md").write_text("# log\n", encoding="utf-8")
        self.env = {"HARNESS_HOOK_STATE": str(self.state), "HARNESS_HOOK_CONFIG": str(root / "none.json"),
                    "HARNESS_METRICS_DIR": str(root / "metrics"),
                    "CLAUDE_WORKTREE_POLICY_STATE": str(self.state / "worktree_policy"),
                    "CLAUDE_WORKTREE_SCRATCH_ROOT": str(self.scratch),
                    "CLAUDE_DECISION_LOG_REMINDER": "", "CLAUDE_DECISION_LOG_PRECOMPACT": "",
                    "CLAUDE_LESSONS_LOG_REMINDER": "", "CLAUDE_WORKTREE_POLICY": ""}

    def hook(self, script, payload, env=None):
        r = h.run([h.PY, "-I", str(HOOKS / script), f"--harness-client={self.client}"], self.repo,
                  env={**self.env, **(env or {})}, inp=json.dumps(payload))
        assert r.rc == 0 and "Traceback" not in r.all, r.all
        return r

    def _context(self, script, sid):
        payload = {"hook_event_name": "UserPromptSubmit", "prompt": "go", "cwd": str(self.repo)}
        if sid is not None:
            payload["session_id"] = sid
        out = self.hook(script, payload).out.strip()
        return json.loads(out)["hookSpecificOutput"]["additionalContext"] if out else ""

    def decision(self, sid="s1"):
        return self._context("decision_log_reminder.py", sid)

    def worktree(self, sid="s1"):
        return self._context("worktree_policy.py", sid)

    def compact(self, sid="s1", cwd=None, env=None):
        self.hook("decision_log_precompact.py", {"hook_event_name": "PreCompact", "session_id": sid,
                                                 "trigger": "auto", "cwd": str(cwd or self.repo)}, env)

    def old_scratch(self, name, sid="other"):
        """A scratch folder registered long ago: the reminder names it as older than 24 h."""
        path = self.scratch / name
        path.mkdir()
        ledger = self.state / "worktree_policy" / "scratch.jsonl"
        ledger.parent.mkdir(parents=True, exist_ok=True)
        with ledger.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"sid": sid, "path": str(path), "start_head": "",
                                "ts": "2000-01-01T00:00:00+00:00"}) + "\n")
        return name

    def shown_files(self):
        return sorted((self.state / "shown_reminders").glob("*"))


def both():
    w = W()
    w.old_scratch("one")
    return w


def test_first_prompt_shows_each_reminder_and_later_prompts_do_not():
    w = both()
    assert "Decision log reminder" in w.decision()
    assert "Worktree policy" in w.worktree()
    for _ in range(3):
        assert w.decision() == "" and w.worktree() == ""


def test_codex_gets_both_reminders_on_every_prompt():
    w = W("codex")  # nobody has verified that Codex runs PreCompact, so nothing may be held back there
    w.old_scratch("one")
    first = w.decision(), w.worktree()
    assert "Decision log reminder" in first[0] and "Worktree policy" in first[1], first
    for _ in range(3):
        assert (w.decision(), w.worktree()) == first
    w.client = "claude"  # a record left by Claude Code under the same session id does not silence Codex
    w.decision(), w.worktree()
    assert w.decision() == "" and w.worktree() == ""
    w.client = "codex"
    assert (w.decision(), w.worktree()) == first


def test_another_repository_in_the_same_session_gets_its_own_reminder():
    w = both()
    first_repo, text = w.repo, w.decision()
    assert text and w.decision() == ""
    other = h.mk_repo("ctx_rem_other")
    (other / "core").mkdir()
    (other / "core" / "DECISION_LOG.md").write_text("# log\n", encoding="utf-8")
    w.repo = other
    assert w.decision() == text  # the same words, another repository
    assert w.decision() == ""
    w.repo = other / "core"  # a subfolder is the same repository
    assert w.decision() == ""
    assert first_repo != other


def test_a_warning_that_clears_and_returns_is_shown_again():
    w = both()
    first = w.worktree()
    assert first and w.worktree() == ""
    folder = w.scratch / "one"
    folder.rmdir()
    assert w.worktree() == ""  # nothing to report
    folder.mkdir()
    assert w.worktree() == first
    assert w.worktree() == ""


def test_a_record_that_cannot_be_deleted_is_emptied():
    if os.name != "nt":
        return
    w = both()
    assert w.decision() and w.worktree()
    handles = [f.open("rb") for f in w.shown_files()]  # Windows refuses to delete an open file, not to rewrite it
    try:
        assert len(handles) == 2
        w.compact()
        assert [f.read_bytes() for f in w.shown_files()] == [b"", b""]
    finally:
        for f in handles:
            f.close()
    assert w.decision() and w.worktree()


def test_a_second_session_gets_its_own_first_copy():
    w = both()
    first = w.decision("s1"), w.worktree("s1")
    assert all(first)
    assert (w.decision("s2"), w.worktree("s2")) == first
    assert (w.decision("s1"), w.worktree("s1"), w.decision("s2"), w.worktree("s2")) == ("", "", "", "")


def test_compaction_brings_both_back_for_that_session_only():
    w = both()
    for sid in ("s1", "s2"):
        assert w.decision(sid) and w.worktree(sid)
    w.compact("s1")
    assert w.decision("s2") == "" and w.worktree("s2") == ""
    assert w.decision("s1") and w.worktree("s1")
    assert w.decision("s1") == "" and w.worktree("s1") == ""
    w.compact("s1")  # a second compaction counts again
    assert w.decision("s1") and w.worktree("s1")


def test_compaction_counts_with_the_message_switched_off_and_outside_a_repository():
    w = both()
    outside = h.fresh("ctx_norepo")
    for kwargs in ({"env": {"CLAUDE_DECISION_LOG_PRECOMPACT": "off"}}, {"cwd": outside}):
        w.decision(), w.worktree()
        assert w.decision() == "" and w.worktree() == ""
        w.compact("s1", **kwargs)
        assert w.decision() and w.worktree(), kwargs


def test_changed_text_is_shown_again_once():
    w = both()
    before, trees = w.decision(), w.worktree()
    (w.repo / "core" / "LESSONS_LOG.md").write_text("# lessons\n", encoding="utf-8")
    w.old_scratch("two")
    after, more = w.decision(), w.worktree()
    assert after and after != before, after
    assert more and more != trees and "two" in more, more
    assert w.decision() == "" and w.worktree() == ""
    (w.repo / "core" / "LESSONS_LOG.md").unlink()  # back to the first text: changed since the last showing
    assert w.decision() == before and w.decision() == ""


def test_missing_state_means_show():
    w = both()
    assert w.decision() and w.worktree()
    shutil.rmtree(w.state / "shown_reminders")
    assert w.decision() and w.worktree()


def test_damaged_state_means_show():
    w = both()
    assert w.decision() and w.worktree()
    files = w.shown_files()
    assert len(files) == 2, files
    for garbage in (b"", b"\x00\xff garbage", b"0" * 64):
        for f in files:
            f.write_bytes(garbage)
        assert w.decision() and w.worktree(), garbage
    for f in files:  # a folder where the file should be: neither readable nor writable
        f.unlink()
        f.mkdir()
    for _ in range(2):
        assert w.decision() and w.worktree()


def test_without_a_session_id_every_prompt_shows():
    w = both()
    for _ in range(2):
        assert w.decision(None) and w.worktree(None)


def test_worktree_refusal_is_given_every_time():
    w = both()
    assert w.worktree()
    payload = {"hook_event_name": "PreToolUse", "session_id": "s1", "cwd": str(w.repo), "tool_name": "Bash",
               "tool_input": {"command": f"git worktree add -b x {w.repo.parent / 'elsewhere'}"}}
    for _ in range(3):
        out = json.loads(w.hook("worktree_policy.py", payload).out)["hookSpecificOutput"]
        assert out["permissionDecision"] == "deny", out


def test_stop_block_for_a_merged_worktree_survives_the_reminders():
    w = W()
    wt = w.scratch / "work"
    add = {"hook_event_name": "PreToolUse", "session_id": "s1", "cwd": str(w.repo), "tool_name": "Bash",
           "tool_input": {"command": f"git worktree add -b work {wt}"}}
    assert w.hook("worktree_policy.py", add).out.strip() == ""
    assert h.git(w.repo, "worktree", "add", "-q", "-b", "work", str(wt)).rc == 0
    h.commit(wt, "w.txt", "1\n", "work")
    assert h.git(w.repo, "merge", "-q", "--ff-only", "work").rc == 0
    assert "merged, still present" in w.worktree()
    assert w.worktree() == ""
    for message in ("first answer", "second answer"):
        stop = {"hook_event_name": "Stop", "session_id": "s1", "cwd": str(w.repo), "last_assistant_message": message}
        out = json.loads(w.hook("worktree_policy.py", stop).out)
        assert out.get("decision") == "block" and "work" in out["reason"], (message, out)
    w.compact()
    assert "merged, still present" in w.worktree()


def test_hooks_are_registered_for_claude_and_codex():
    reg = json.loads((HOOKS / "registry.json").read_text(encoding="utf-8"))["hooks"]
    for script, event in (("decision_log_reminder.py", "UserPromptSubmit"), ("worktree_policy.py", "UserPromptSubmit"),
                          ("decision_log_precompact.py", "PreCompact")):
        clients = {c for e in reg if e["script"] == script and e["event"] == event for c in ("claude", "codex") if c in e}
        assert clients == {"claude", "codex"}, (script, event, clients)


def test_a_read_only_record_is_shown_again():
    if os.name != "nt":
        return  # elsewhere a read-only file can still be deleted
    w = both()
    first = w.decision(), w.worktree()
    assert all(first)
    files = w.shown_files()
    assert len(files) == 2, files
    for record in files:
        record.chmod(stat.S_IREAD)  # Windows: can be neither deleted nor rewritten
    try:
        w.compact()
        assert [record.exists() for record in files] == [True, True]
        for _ in range(2):  # the record cannot be renewed either: shown every time
            assert (w.decision(), w.worktree()) == first
    finally:
        for record in files:
            record.chmod(stat.S_IREAD | stat.S_IWRITE)
    assert (w.decision(), w.worktree()) == first  # writable again: shown once more, then held back
    assert (w.decision(), w.worktree()) == ("", "")


def test_a_record_locked_during_compaction_is_shown_again_after_the_lock_is_gone():
    if os.name != "nt":
        return
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                   wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    w = both()
    first = w.decision("s1"), w.worktree("s1")
    assert all(first)
    files = w.shown_files()
    before = [record.read_bytes() for record in files]
    assert (w.decision("s2"), w.worktree("s2")) == first
    handles = [kernel.CreateFileW(str(record), 0x80000000, 1, None, 3, 0, None) for record in files]  # share read only
    try:
        assert len(handles) == 2 and wintypes.HANDLE(-1).value not in handles
        w.compact("s1")
        assert [record.read_bytes() for record in files] == before  # neither deleted nor emptied
    finally:
        for handle in handles:
            kernel.CloseHandle(handle)
    assert (w.decision("s2"), w.worktree("s2")) == ("", "")  # another session is not affected
    assert (w.decision("s1"), w.worktree("s1")) == first
    assert (w.decision("s1"), w.worktree("s1")) == ("", "")


if __name__ == "__main__":
    sys.exit(h.run_all(globals(), workers=4))
