"""Behavioral checks for remaining harness hook, evidence, report and install changes."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "harness" / "hooks"))
sys.path.insert(0, str(ROOT / "tools"))

import _agentio
import agent_visibility
import ledger
import report_documents
import report
import session_close_gate
import build


def _tmp(name):
    return Path(tempfile.mkdtemp(prefix="harness_" + name + "_"))


class _SkipTest(Exception):
    pass


def _transcript(path, messages):
    rows = []
    for role, text in messages:
        rows.append(json.dumps({"type": role, "message": {"role": role, "content": text}}))
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    return str(path)


def test_pause_resume_uses_latest_genuine_user_command():
    path = _tmp("pause") / "transcript.jsonl"
    transcript = _transcript(path, [("user", "pause"), ("assistant", "working"),
                                    ("user", "continue")])
    assert _agentio.operator_paused({"transcript_path": transcript}) is False
    transcript = _transcript(path, [("user", "continue"), ("user", "Пауза!")])
    assert _agentio.operator_paused({"transcript_path": transcript}) is True


def test_pause_resume_requires_a_complete_claude_message():
    path = _tmp("pause_blocks") / "transcript.jsonl"
    transcript = _transcript(path, [("user", "pause"), ("assistant", "working")])
    assert _agentio.operator_paused({"transcript_path": transcript}) is True
    rows = [
        {"type": "user", "message": {"role": "user", "content": "pause"}},
        {"type": "assistant", "message": {"role": "assistant", "content": "working"}},
        {"type": "user", "message": {"role": "user", "content": [
            {"type": "text", "text": "resume"},
            {"type": "tool_use", "name": "Bash", "input": {"command": "echo resume"}},
        ]}},
    ]
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
    assert _agentio.operator_paused({"transcript_path": transcript}) is True


def test_pause_resume_requires_a_complete_codex_message_and_valid_text():
    path = _tmp("pause_codex") / "transcript.jsonl"
    rows = [
        {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "pause"}]}},
        {"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "working"}]}},
        {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "resume please"}]}},
        {"type": "response_item", "payload": {"type": "function_call", "name": "shell", "arguments": "{bad"}},
    ]
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
    assert _agentio.operator_paused({"transcript_path": str(path), "turn_id": "t1"}) is True
    rows.append({"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "resume"}]}})
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
    assert _agentio.operator_paused({"transcript_path": str(path), "turn_id": "t1"}) is False


def test_injected_control_text_does_not_pause():
    path = _tmp("injected") / "transcript.jsonl"
    transcript = _transcript(path, [("user", "<hook_prompt>pause</hook_prompt>"),
                                    ("assistant", "stop"), ("user", "please pause the hook output")])
    assert _agentio.operator_paused({"transcript_path": transcript}) is False


def test_session_stop_records_pause_and_skips_continuation_gates():
    path = _tmp("stop") / "transcript.jsonl"
    transcript = _transcript(path, [("user", "stop")])
    state = _tmp("stop_state")
    old_log = session_close_gate.LOG
    session_close_gate.LOG = state / "close.jsonl"
    try:
        session_close_gate.on_stop({"transcript_path": transcript})
        rows = [json.loads(line) for line in session_close_gate.LOG.read_text(encoding="utf-8").splitlines()]
        assert any(row.get("event") == "stop" and row.get("verdict") == "operator-paused" for row in rows), rows
    finally:
        session_close_gate.LOG = old_log


def _agent_entry(i):
    return {"type": "functional-test-reviewer", "project": "p", "session": "s",
            "tool_use_id": str(i), "start": float(i), "stop": float(i + 1)}


def _install_agent_state(monkeypatch_path):
    folder = monkeypatch_path / "agents"
    folder.mkdir(parents=True, exist_ok=True)
    agent_visibility._state_file = lambda: folder / "active.json"
    return folder


def test_agent_evictions_are_archived_before_active_list_is_bounded():
    folder = _install_agent_state(_tmp("archive"))
    old_cap = agent_visibility.CAP
    agent_visibility.CAP = 2
    entries = [_agent_entry(i) for i in range(4)]
    try:
        agent_visibility.save({"agents": entries.copy()})
        active = json.loads((folder / "active.json").read_text(encoding="utf-8"))["agents"]
        history = [json.loads(line) for line in (folder / "history.jsonl").read_text(encoding="utf-8").splitlines()]
        assert [row["tool_use_id"] for row in active] == ["2", "3"], active
        assert [row["tool_use_id"] for row in history] == ["0", "1"], history
    finally:
        agent_visibility.CAP = old_cap


def test_archive_io_failure_keeps_evicted_evidence_in_active_file():
    folder = _install_agent_state(_tmp("archive_fail"))
    (folder / "history.jsonl").mkdir()
    old_cap = agent_visibility.CAP
    agent_visibility.CAP = 1
    entries = [_agent_entry(i) for i in range(3)]
    try:
        agent_visibility.save({"agents": entries.copy()})
        actual = json.loads((folder / "active.json").read_text(encoding="utf-8"))["agents"]
        assert [row["tool_use_id"] for row in actual] == ["0", "1", "2"], actual
    finally:
        agent_visibility.CAP = old_cap


def test_invalid_evicted_entry_cannot_be_silently_dropped():
    folder = _install_agent_state(_tmp("invalid_eviction"))
    old_cap = agent_visibility.CAP
    agent_visibility.CAP = 1
    entries = [_agent_entry(0), "malformed agent evidence", _agent_entry(2)]
    try:
        try:
            agent_visibility.save({"agents": entries.copy()})
        except (TypeError, ValueError):
            pass
        active_path = folder / "active.json"
        if active_path.exists():
            actual = json.loads(active_path.read_text(encoding="utf-8"))["agents"]
        else:
            actual = entries
        assert actual == entries, f"eviction lost or truncated malformed evidence: {actual!r}"
    finally:
        agent_visibility.CAP = old_cap


def test_unfinished_agent_limit_refuses_overflow_without_replacing_state():
    folder = _install_agent_state(_tmp("unfinished_limit"))
    old_cap = agent_visibility.CAP
    old_max = getattr(agent_visibility, "MAX_ACTIVE_ENTRIES", None)
    agent_visibility.CAP = 1
    agent_visibility.MAX_ACTIVE_ENTRIES = 3
    try:
        allowed = [_agent_entry(i) for i in range(3)]
        for entry in allowed:
            entry.pop("stop", None)
        agent_visibility.save({"agents": allowed.copy()})
        active_path = folder / "active.json"
        before = active_path.read_bytes()
        saved = json.loads(before.decode("utf-8"))["agents"]
        assert [entry["tool_use_id"] for entry in saved] == ["0", "1", "2"], saved

        overflow = allowed + [{**_agent_entry(3), "stop": None}]
        overflow[-1].pop("stop", None)
        try:
            agent_visibility.save({"agents": overflow})
        except ValueError:
            pass
        else:
            raise AssertionError("save accepted more unfinished agents than MAX_ACTIVE_ENTRIES")
        assert active_path.read_bytes() == before, "rejected overflow replaced the existing active state"
    finally:
        agent_visibility.CAP = old_cap
        if old_max is None:
            delattr(agent_visibility, "MAX_ACTIVE_ENTRIES")
        else:
            agent_visibility.MAX_ACTIVE_ENTRIES = old_max


def test_projected_active_overflow_rejects_before_archive_or_state_changes():
    folder = _install_agent_state(_tmp("projected_limit"))
    old_cap = agent_visibility.CAP
    old_max = getattr(agent_visibility, "MAX_ACTIVE_ENTRIES", None)
    agent_visibility.CAP = 1
    agent_visibility.MAX_ACTIVE_ENTRIES = 3
    active_path = folder / "active.json"
    history_path = folder / "history.jsonl"
    active_path.write_bytes(b'{"agents":[{"type":"preexisting"}]}\n')
    history_path.write_bytes(b'{"type":"prior-history"}\n')
    before_active = active_path.read_bytes()
    before_history = history_path.read_bytes()
    entries = [_agent_entry(i) for i in range(5)]
    for entry in entries:
        entry.pop("stop", None)
    entries[0]["stop"] = time.time()
    try:
        for attempt in range(2):
            try:
                agent_visibility.save({"agents": entries.copy()})
            except ValueError:
                pass
            else:
                raise AssertionError("save accepted projected active entries above MAX_ACTIVE_ENTRIES")
            assert active_path.read_bytes() == before_active, f"attempt {attempt + 1} changed active state"
            assert history_path.read_bytes() == before_history, f"attempt {attempt + 1} changed archive history"
    finally:
        agent_visibility.CAP = old_cap
        if old_max is None:
            delattr(agent_visibility, "MAX_ACTIVE_ENTRIES")
        else:
            agent_visibility.MAX_ACTIVE_ENTRIES = old_max


def test_legacy_over_limit_active_state_rejects_without_archive_changes():
    folder = _install_agent_state(_tmp("legacy_over_limit"))
    old_cap = agent_visibility.CAP
    old_max = getattr(agent_visibility, "MAX_ACTIVE_ENTRIES", None)
    agent_visibility.CAP = 1
    agent_visibility.MAX_ACTIVE_ENTRIES = 3
    entries = [_agent_entry(i) for i in range(4)]
    for entry in entries:
        entry.pop("stop", None)
    active_path = folder / "active.json"
    history_path = folder / "history.jsonl"
    active_path.write_text(json.dumps({"agents": entries}), encoding="utf-8")
    history_path.write_bytes(b'{"type":"preexisting-history"}\n')
    before_active, before_history = active_path.read_bytes(), history_path.read_bytes()
    try:
        for attempt in range(2):
            try:
                agent_visibility.save({"agents": entries.copy()})
            except ValueError:
                pass
            else:
                raise AssertionError("save accepted legacy active state above MAX_ACTIVE_ENTRIES")
            assert active_path.read_bytes() == before_active, f"attempt {attempt + 1} changed legacy active bytes"
            assert history_path.read_bytes() == before_history, f"attempt {attempt + 1} changed archive bytes"
    finally:
        agent_visibility.CAP = old_cap
        if old_max is None:
            delattr(agent_visibility, "MAX_ACTIVE_ENTRIES")
        else:
            agent_visibility.MAX_ACTIVE_ENTRIES = old_max


def test_subagent_stop_updates_evicted_agent_evidence():
    root = _tmp("archived_stop")
    folder = _install_agent_state(root)
    old_cap = agent_visibility.CAP
    old_state_file = agent_visibility._state_file
    old_ledger_base = ledger._hook_state_base
    agent_visibility.CAP = 1
    target = {key: value for key, value in _agent_entry(10).items() if key != "stop"}
    target["start"] = time.time() - 1
    target["agent_id"] = "agent-0"
    other = {**_agent_entry(20), "agent_id": "still-active"}
    try:
        agent_visibility.save({"agents": [target, other]})
        active = json.loads((folder / "active.json").read_text(encoding="utf-8"))["agents"]
        assert [row.get("agent_id") for row in active] == ["agent-0", "still-active"], active
        assert "stop" not in next(row for row in active if row.get("agent_id") == "agent-0"), active

        agent_visibility.announce_stop({"agent_type": target["type"], "agent_id": "agent-0"}, "codex")
        ledger._hook_state_base = lambda: root
        matching = [row for row in ledger._agents_state() if row.get("agent_id") == "agent-0"]
        assert len(matching) == 1 and isinstance(matching[0].get("stop"), (int, float)), matching
        assert matching[0]["stop"] > target["start"], matching
    finally:
        agent_visibility.CAP = old_cap
        agent_visibility._state_file = old_state_file
        ledger._hook_state_base = old_ledger_base


def test_stop_repairs_active_history_duplicate_and_retry_is_idempotent():
    root = _tmp("archive_stop_crash_window")
    folder = _install_agent_state(root)
    old_cap = agent_visibility.CAP
    old_state_file = agent_visibility._state_file
    old_ledger_base = ledger._hook_state_base
    agent_visibility.CAP = 1
    target = {key: value for key, value in _agent_entry(10).items() if key != "stop"}
    target["start"] = time.time() - 1
    target["agent_id"] = "agent-crash-window"
    active = [target, {**_agent_entry(20), "agent_id": "still-active"}]
    folder.joinpath("active.json").write_text(json.dumps({"agents": active}), encoding="utf-8")
    folder.joinpath("history.jsonl").write_text(
        json.dumps({**target, "archived": time.time() - 0.5}) + "\n", encoding="utf-8")
    try:
        stop_payload = {"agent_type": target["type"], "agent_id": "agent-crash-window"}
        agent_visibility.announce_stop(stop_payload, "codex")
        ledger._hook_state_base = lambda: root
        matching = [row for row in ledger._agents_state() if row.get("agent_id") == "agent-crash-window"]
        assert len(matching) == 1 and isinstance(matching[0].get("stop"), (int, float)), matching
        first_stop = matching[0]["stop"]

        agent_visibility.announce_stop(stop_payload, "codex")
        matching_after_retry = [row for row in ledger._agents_state()
                                if row.get("agent_id") == "agent-crash-window"]
        assert len(matching_after_retry) == 1, matching_after_retry
        assert matching_after_retry[0].get("stop") == first_stop, matching_after_retry
    finally:
        agent_visibility.CAP = old_cap
        agent_visibility._state_file = old_state_file
        ledger._hook_state_base = old_ledger_base


def test_stop_retry_after_archive_flush_crash_preserves_original_timestamp_and_archive():
    old_state_file = agent_visibility._state_file
    old_ledger_base = ledger._hook_state_base
    try:
        cases = (
            # A START whose identity was already recorded in both locations.
            ("recorded_id", "agent-flushed", "agent-flushed", "tool-30", "tool-30",
             {"agent_id": "agent-flushed"}),
            # An ID-less STOP still carries the persisted tool id and session.
            ("tool_id_stop", None, None, "tool-30", "tool-30",
             {"session_id": "session-flushed", "tool_use_id": "tool-30"}),
            # Explicit tool id disambiguates two active peers with the same role/session.
            ("tool_id_exact_match", None, None, "tool-30", "tool-30",
             {"session_id": "session-flushed", "tool_use_id": "tool-30"}),
            # At the crash boundary the old active copy has only tool_use_id while
            # the flushed archive already has the id learned by STOP.
            ("fallback_id", None, "agent-arrived-at-stop", "tool-30", "tool-30",
             {"agent_id": "agent-arrived-at-stop", "session_id": "session-flushed"}),
            # Legacy evidence has neither identifier; type/project/session/start
            # is the only available identity.
            ("legacy_no_ids", None, None, None, None,
             {"session_id": "session-flushed"}),
        )
        original_stop = 1001.25
        for case_name, active_agent_id, archive_agent_id, active_tool_id, archive_tool_id, payload_ids in cases:
            root = _tmp("archive_flush_crash_" + case_name)
            folder = _install_agent_state(root)
            agent_visibility._state_file = lambda folder=folder: folder / "active.json"
            target = {"type": "functional-test-reviewer", "project": str(root),
                      "session": "session-flushed", "start": 900.0,
                      "sources": ["pre"]}
            active = {**target}
            if active_agent_id:
                active["agent_id"] = active_agent_id
            if active_tool_id:
                active["tool_use_id"] = active_tool_id
            archived = {**target, "stop": original_stop, "archived": original_stop}
            if archive_agent_id:
                archived["agent_id"] = archive_agent_id
            if archive_tool_id:
                archived["tool_use_id"] = archive_tool_id
            peer = {"type": target["type"], "project": str(root), "session": "peer-session",
                    "tool_use_id": "tool-peer", "agent_id": "peer-agent", "start": 901.0,
                    "sources": ["pre"]}
            active_entries = [active, peer]
            same_session_peer = None
            if case_name == "tool_id_exact_match":
                same_session_peer = {"type": target["type"], "project": str(root),
                                     "session": target["session"], "tool_use_id": "tool-B",
                                     "start": 902.0, "sources": ["pre"]}
                active_entries.append(same_session_peer)
            (folder / "active.json").write_text(json.dumps({"agents": active_entries}), encoding="utf-8")
            archive = folder / "history.jsonl"
            archive.write_text(json.dumps(archived) + "\n", encoding="utf-8")
            archived_bytes = archive.read_bytes()
            stop_payload = {"agent_type": target["type"], **payload_ids}
            ledger._hook_state_base = lambda root=root: root

            for retry_number in range(2):
                agent_visibility.announce_stop(stop_payload, "codex")
                rows = [entry for entry in ledger._agents_state()
                        if (entry.get("tool_use_id") == active_tool_id if active_tool_id else
                            entry.get("type") == target["type"] and entry.get("session") == target["session"]
                            and entry.get("start") == target["start"])]
                assert len(rows) == 1, (case_name, rows)
                assert rows[0].get("stop") == original_stop, (case_name, rows)
                peer_rows = [entry for entry in ledger._agents_state()
                             if entry.get("tool_use_id") == "tool-peer"]
                assert len(peer_rows) == 1 and peer_rows[0].get("stop") is None, (case_name, peer_rows)
                assert archive.read_bytes() == archived_bytes, (case_name, "retry modified flushed archive")
                if same_session_peer is not None:
                    exact_peer_rows = [entry for entry in ledger._agents_state()
                                       if entry.get("tool_use_id") == "tool-B"]
                    assert len(exact_peer_rows) == 1 and exact_peer_rows[0].get("stop") is None, \
                        (case_name, exact_peer_rows)
                if case_name == "tool_id_stop" and retry_number == 0:
                    # The first replay repaired A and removed its stale active copy.
                    # A new same-role/session B appears before replaying STOP(A).
                    current = json.loads((folder / "active.json").read_text(encoding="utf-8"))["agents"]
                    assert not any(entry.get("tool_use_id") == "tool-30" for entry in current), current
                    current.append({"type": target["type"], "project": str(root),
                                   "session": target["session"], "tool_use_id": "tool-B",
                                   "start": 902.0, "sources": ["pre"]})
                    (folder / "active.json").write_text(json.dumps({"agents": current}), encoding="utf-8")
                if case_name == "tool_id_stop" and retry_number == 1:
                    current = json.loads((folder / "active.json").read_text(encoding="utf-8"))["agents"]
                    new_b = [entry for entry in current if entry.get("tool_use_id") == "tool-B"]
                    assert len(new_b) == 1 and new_b[0].get("stop") is None, new_b
            if case_name == "fallback_id":
                live = json.loads((folder / "active.json").read_text(encoding="utf-8"))["agents"]
                assert not any(entry.get("tool_use_id") == active_tool_id for entry in live), live
    finally:
        agent_visibility._state_file = old_state_file
        ledger._hook_state_base = old_ledger_base


def test_partial_history_tail_is_truncated_before_completed_eviction_append():
    root = _tmp("partial_archive_append")
    folder = _install_agent_state(root)
    old_state, old_cap = agent_visibility._state_file, agent_visibility.CAP
    agent_visibility._state_file = lambda: folder / "active.json"
    agent_visibility.CAP = 1
    complete = _agent_entry(90)
    history = folder / "history.jsonl"
    complete_line = (json.dumps(complete) + "\n").encode("utf-8")
    history.write_bytes(complete_line + b'{"partial":')
    evicted, retained = _agent_entry(1), _agent_entry(2)
    try:
        agent_visibility.save({"agents": [evicted, retained]})
        expected_append = (json.dumps({**evicted, "archived": evicted["stop"]}, ensure_ascii=False) + "\n").encode("utf-8")
        assert history.read_bytes() == complete_line + expected_append, \
            "archive append did not truncate the incomplete tail before adding the completed eviction"
        active = json.loads((folder / "active.json").read_text(encoding="utf-8"))["agents"]
        assert [entry["tool_use_id"] for entry in active] == [retained["tool_use_id"]], active
    finally:
        agent_visibility._state_file = old_state
        agent_visibility.CAP = old_cap

def test_ledger_reads_history_and_active_deduplicating_same_agent():
    root = _tmp("ledger_history")
    folder = root / "agents"
    folder.mkdir()
    old_base = ledger._hook_state_base
    ledger._hook_state_base = lambda: root
    archived, active = _agent_entry(1), _agent_entry(2)
    duplicate = dict(archived, archived=123.0)
    (folder / "active.json").write_text(json.dumps({"agents": [active, duplicate]}), encoding="utf-8")
    (folder / "history.jsonl").write_text(json.dumps(archived) + "\n", encoding="utf-8")
    try:
        rows = ledger._agents_state()
        assert [row["tool_use_id"] for row in rows] == ["2", "1"], rows
    finally:
        ledger._hook_state_base = old_base


def test_archived_completion_deduplicates_by_owner_without_completing_same_role_session_peer():
    root = _tmp("archive_owner_dedup")
    folder = root / "agents"
    folder.mkdir()
    old_base = ledger._hook_state_base
    ledger._hook_state_base = lambda: root
    common = {"type": "functional-test-reviewer", "project": str(root), "session": "same-session"}
    completed = {**common, "tool_use_id": "tool-A", "agent_id": "agent-A", "start": 996, "stop": 1002}
    duplicate = {**completed, "archived": 1003}
    unfinished_peer = {**common, "tool_use_id": "tool-B", "agent_id": "agent-B", "start": 997}
    (folder / "active.json").write_text(json.dumps({"agents": [duplicate, unfinished_peer]}), encoding="utf-8")
    (folder / "history.jsonl").write_text(json.dumps(completed) + "\n", encoding="utf-8")
    try:
        rows = ledger._agents_state()
        assert len(rows) == 2, rows
        by_tool = {row["tool_use_id"]: row for row in rows}
        assert by_tool["tool-A"].get("stop") == 1002, by_tool
        assert by_tool["tool-B"].get("stop") is None, by_tool
    finally:
        ledger._hook_state_base = old_base


def test_archived_start_and_stop_ids_do_not_claim_an_unfinished_peer():
    root = _tmp("archived_start_stop_id")
    folder = _install_agent_state(root)
    old_state_file, old_cap = agent_visibility._state_file, agent_visibility.CAP
    agent_visibility._state_file = lambda: folder / "active.json"
    agent_visibility.CAP = 10
    archived_a = {"type": "functional-test-reviewer", "project": str(root), "session": "session-A",
                  "tool_use_id": "tool-A", "agent_id": "agent-A", "start": time.time() - 10,
                  "stop": time.time() - 5}
    active_b = {"type": archived_a["type"], "project": str(root), "session": "session-A",
                "tool_use_id": "tool-B", "agent_id": "agent-B", "start": time.time() - 1}
    (folder / "active.json").write_text(json.dumps({"agents": [active_b]}), encoding="utf-8")
    (folder / "history.jsonl").write_text(json.dumps({**archived_a, "archived": archived_a["stop"]}) + "\n",
                                            encoding="utf-8")
    try:
        start_payload = {"cwd": str(root), "session_id": "session-A", "tool_use_id": "tool-A",
                         "tool_input": {"subagent_type": archived_a["type"]}}
        agent_visibility.announce_start(start_payload, "codex", agent_id="agent-A")
        agent_visibility.announce_stop({"agent_type": archived_a["type"], "agent_id": "agent-A"}, "codex")
        active = json.loads((folder / "active.json").read_text(encoding="utf-8"))["agents"]
        assert len(active) == 1 and active[0]["tool_use_id"] == "tool-B", active
        assert active[0].get("stop") is None, "archived A's STOP completed unfinished B"
        history = [json.loads(line) for line in (folder / "history.jsonl").read_text(encoding="utf-8").splitlines()]
        assert len(history) == 1 and history[0]["agent_id"] == "agent-A", history
    finally:
        agent_visibility._state_file, agent_visibility.CAP = old_state_file, old_cap


def test_agent_evidence_accepts_fresh_run_and_rejects_cross_owner_duplicate_borrowing():
    root = _tmp("evidence_owner")
    folder = root / "agents"
    folder.mkdir()
    old_base, old_root = ledger._hook_state_base, ledger.main_root
    old_git, old_docs = ledger.git, ledger._docs_or_tests_only
    ledger._hook_state_base = lambda: root
    ledger.main_root = lambda: root
    ledger.git = lambda *args, **kwargs: "1000"
    ledger._docs_or_tests_only = lambda _sha: False
    fresh = {"type": "functional-test-reviewer", "project": str(root), "session": "session-A",
             "tool_use_id": "tool-A", "agent_id": "agent-A", "start": 995, "stop": 1005}
    (folder / "active.json").write_text(json.dumps({"agents": [fresh]}), encoding="utf-8")
    (folder / "history.jsonl").write_text("", encoding="utf-8")
    try:
        ledger.require_agent_run("functional-test-reviewer", "commit", "verification")

        for conflicting in ({**fresh, "project": str(root) + "-other"},
                            {**fresh, "session": "session-B"}):
            (folder / "active.json").write_text(json.dumps({"agents": [fresh]}), encoding="utf-8")
            (folder / "history.jsonl").write_text(json.dumps(conflicting) + "\n", encoding="utf-8")
            try:
                ledger.require_agent_run("functional-test-reviewer", "commit", "verification")
            except (SystemExit, ValueError):
                pass
            else:
                raise AssertionError(f"duplicate completion borrowed across owner boundary: {conflicting!r}")
    finally:
        ledger._hook_state_base, ledger.main_root = old_base, old_root
        ledger.git, ledger._docs_or_tests_only = old_git, old_docs


def test_ledger_fails_closed_on_malformed_history():
    root = _tmp("bad_history")
    folder = root / "agents"
    folder.mkdir()
    old_base = ledger._hook_state_base
    ledger._hook_state_base = lambda: root
    (folder / "active.json").write_text('{"agents": []}', encoding="utf-8")
    (folder / "history.jsonl").write_text('{broken}\n', encoding="utf-8")
    try:
        try:
            ledger._agents_state()
        except ValueError:
            pass
        else:
            raise AssertionError("malformed agent history was silently accepted")
    finally:
        ledger._hook_state_base = old_base


def test_malformed_active_and_archive_runs_cannot_satisfy_ledger_evidence():
    root = _tmp("bad_agent_evidence")
    folder = root / "agents"
    folder.mkdir()
    old_base, old_root = ledger._hook_state_base, ledger.main_root
    old_git, old_docs = ledger.git, ledger._docs_or_tests_only
    ledger._hook_state_base = lambda: root
    ledger.main_root = lambda: root
    ledger.git = lambda *args, **kwargs: "1000"
    ledger._docs_or_tests_only = lambda _sha: False
    valid = {"type": "functional-test-reviewer", "project": str(root), "session": "s",
             "tool_use_id": "run", "start": 900, "stop": 950}
    malformed = [
        {**valid, "stop": "yes"},
        {**valid, "start": float("nan")},
        {**valid, "start": float("inf")},
        {**valid, "start": 10**1000},
        {**valid, "stop": float("inf")},
        {**valid, "stop": 899},
    ]
    try:
        for location in ("active", "archive"):
            for entry in malformed:
                (folder / "active.json").write_text(
                    json.dumps({"agents": [entry] if location == "active" else []}), encoding="utf-8")
                (folder / "history.jsonl").write_text(
                    (json.dumps(entry) + "\n") if location == "archive" else "", encoding="utf-8")
                try:
                    ledger.require_agent_run("functional-test-reviewer", "commit", "verification")
                except SystemExit:
                    continue
                raise AssertionError(f"malformed {location} evidence was accepted: {entry!r}")

        contradictory = {**valid, "stop": 950}
        active = {**valid, "stop": 0}
        (folder / "active.json").write_text(json.dumps({"agents": [active]}), encoding="utf-8")
        (folder / "history.jsonl").write_text(json.dumps(contradictory) + "\n", encoding="utf-8")
        try:
            ledger.require_agent_run("functional-test-reviewer", "commit", "verification")
        except SystemExit:
            pass
        else:
            raise AssertionError("contradictory duplicate agent evidence satisfied the ledger")
    finally:
        ledger._hook_state_base, ledger.main_root = old_base, old_root
        ledger.git, ledger._docs_or_tests_only = old_git, old_docs


def test_ledger_ignores_only_unterminated_final_history_record():
    root = _tmp("partial_history")
    folder = root / "agents"
    folder.mkdir()
    old_base = ledger._hook_state_base
    ledger._hook_state_base = lambda: root
    active, archived = _agent_entry(4), _agent_entry(5)
    (folder / "active.json").write_text(json.dumps({"agents": [active]}), encoding="utf-8")
    history_path = folder / "history.jsonl"
    history_path.write_text(json.dumps(archived) + "\n{" , encoding="utf-8")
    try:
        rows = ledger._agents_state()
        assert [row["tool_use_id"] for row in rows] == ["4", "5"], rows

        history_path.write_text(json.dumps(archived) + "\n{\n", encoding="utf-8")
        try:
            ledger._agents_state()
        except ValueError:
            pass
        else:
            raise AssertionError("malformed newline-terminated history row was silently ignored")
    finally:
        ledger._hook_state_base = old_base


def test_ledger_rejects_history_symlink_without_changing_outside_sentinel():
    root, outside = _tmp("history_link_root"), _tmp("history_link_outside")
    folder = root / "agents"
    folder.mkdir()
    outside.mkdir(exist_ok=True)
    sentinel = outside / "history.jsonl"
    sentinel.write_text(json.dumps(_agent_entry(99)) + "\n", encoding="utf-8")
    link = folder / "history.jsonl"
    try:
        link.symlink_to(sentinel)
    except OSError:
        return
    old_base = ledger._hook_state_base
    ledger._hook_state_base = lambda: root
    before = sentinel.read_bytes()
    try:
        try:
            ledger._agents_state()
        except (OSError, ValueError):
            pass
        else:
            raise AssertionError("ledger followed an agent history symlink outside its state directory")
        assert sentinel.read_bytes() == before, "reading history changed the outside sentinel"
    finally:
        ledger._hook_state_base = old_base


def test_ledger_rejects_symlinked_archive_parent_without_changing_sentinel():
    root, outside = _tmp("archive_parent_link_root"), _tmp("archive_parent_link_outside")
    outside.mkdir(exist_ok=True)
    sentinel = outside / "history.jsonl"
    sentinel.write_text(json.dumps(_agent_entry(99)) + "\n", encoding="utf-8")
    agents = root / "agents"
    linked = False
    if os.name == "nt":
        junction = subprocess.run(["cmd", "/c", "mklink", "/J", str(agents), str(outside)],
                                  capture_output=True, text=True)
        linked = junction.returncode == 0 and agents.is_dir()
    else:
        try:
            agents.symlink_to(outside, target_is_directory=True)
            linked = True
        except OSError:
            pass
    if not linked:
        raise _SkipTest("could not create a directory junction/symlink")
    old_base = ledger._hook_state_base
    old_state_file = agent_visibility._state_file
    ledger._hook_state_base = lambda: root
    agent_visibility._state_file = lambda: agents / "active.json"
    before = sentinel.read_bytes()
    try:
        try:
            ledger._agents_state()
        except (OSError, ValueError):
            pass
        else:
            raise AssertionError("ledger accepted an archive through a linked parent directory")
        assert sentinel.read_bytes() == before, "linked archive parent access changed the outside sentinel"
        try:
            agent_visibility.mutate(lambda data: data.update({"probe": True}) or True)
        except (OSError, ValueError):
            pass
        else:
            raise AssertionError("agent writer accepted a linked state parent directory")
        assert sentinel.read_bytes() == before, "agent writer changed the outside archive sentinel"
        assert not (outside / "active.json").exists(), "agent writer created active state through the junction"
    finally:
        ledger._hook_state_base = old_base
        agent_visibility._state_file = old_state_file


def test_shared_lock_does_not_steal_a_live_owner_lock_after_stale_age():
    target = _tmp("live_lock") / "state.json"
    lock = Path(str(target) + ".lock")
    target.parent.mkdir(parents=True, exist_ok=True)
    ready = target.with_name("owner-ready")
    # A separate process owns the OS lock for longer than the contender's stale age.
    source = (
        "import sys,time\nfrom pathlib import Path\n"
        "sys.path.insert(0,sys.argv[3])\nimport _agentio\n"
        "with _agentio.file_lock(Path(sys.argv[1]),wait=1,stale=.05) as got:\n"
        "    assert got\n    Path(sys.argv[2]).write_text('locked')\n    time.sleep(.5)\n"
    )
    owner = subprocess.Popen([sys.executable, "-I", "-c", source, str(target), str(ready),
                              str(ROOT / "harness" / "hooks")])
    try:
        deadline = time.monotonic() + 3
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(.01)
        assert lock.exists() and ready.exists(), "separate process did not acquire the OS lock"
        time.sleep(.12)
        with _agentio.file_lock(target, wait=.05, stale=.05) as got:
            assert got is False, "contender stole a lock from a live process after stale age"
    finally:
        owner.wait(timeout=3)


def test_dead_lock_owner_releases_lock_without_deleting_inode():
    target = _tmp("dead_lock") / "state.json"
    lock = Path(str(target) + ".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    ready = target.with_name("owner-ready")
    source = (
        "import os,sys\nfrom pathlib import Path\n"
        "sys.path.insert(0,sys.argv[3])\nimport _agentio\n"
        "ctx=_agentio.file_lock(Path(sys.argv[1]),wait=1)\n"
        "assert ctx.__enter__()\nPath(sys.argv[2]).write_text('locked')\n"
        "os._exit(0)\n"
    )
    owner = subprocess.run([sys.executable, "-I", "-c", source, str(target), str(ready),
                            str(ROOT / "harness" / "hooks")], capture_output=True, text=True, timeout=5)
    assert owner.returncode == 0, owner.stderr
    os_lock = Path(str(lock) + ".os")
    assert ready.exists() and lock.is_dir() and os_lock.exists(), "abrupt owner exit did not leave persistent lock artifacts"
    os_lock_inode = os_lock.stat().st_ino
    with _agentio.file_lock(target, wait=.2, stale=.01) as got:
        assert got is True, "abrupt process exit did not release the OS lock or reclaim its stale reservation"
    assert os_lock.exists() and os_lock.stat().st_ino == os_lock_inode, "recovery replaced the persistent OS lock inode"
    assert not lock.exists(), "recovery did not reclaim the stale reservation directory"


def test_legacy_file_lock_and_new_lock_exclude_each_other():
    target = _tmp("legacy_lock") / "state.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    lock = Path(str(target) + ".lock")
    with _agentio.file_lock(target, wait=.2) as acquired:
        assert acquired
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except (FileExistsError, IsADirectoryError, PermissionError):
            fd = None
        else:
            os.close(fd)
            raise AssertionError("legacy exclusive-create lock entered while new lock was held")
        try:
            lock.unlink()
        except (IsADirectoryError, PermissionError):
            pass
        assert lock.is_dir(), "legacy stale-lock cleanup removed the live reservation"

    lock.write_text("legacy owner", encoding="utf-8")
    with _agentio.file_lock(target, wait=.06, stale=.01) as acquired:
        assert acquired is False, "new lock entered while a legacy lock file existed"
    assert lock.read_text(encoding="utf-8") == "legacy owner", "new lock removed the legacy owner's file"


def test_document_manifest_rejects_traversal_and_symlink_escape():
    root, outside = _tmp("doc_root"), _tmp("doc_outside")
    (root / ".harness").mkdir()
    (root / ".harness" / "report-documents.json").write_text(
        json.dumps({"tdd": ["../outside.md"]}), encoding="utf-8")
    try:
        report_documents.catalog(root)
    except ValueError:
        pass
    else:
        raise AssertionError("parent traversal escaped the project document root")
    linked = root / "linked.md"
    try:
        linked.symlink_to(outside / "private.md")
    except OSError:
        return
    (root / ".harness" / "report-documents.json").write_text(
        json.dumps({"tdd": ["linked.md"]}), encoding="utf-8")
    try:
        report_documents.catalog(root)
    except ValueError:
        pass
    else:
        raise AssertionError("symlink escaped the project document root")


def test_report_keeps_missing_sources_visible_and_preserves_unmanaged_copy():
    root = _tmp("report_docs")
    (root / ".harness").mkdir()
    (root / ".harness" / "report-documents.json").write_text(
        json.dumps({"tdd": ["missing.md"]}), encoding="utf-8")
    groups = report_documents.catalog(root)
    page = root / "reports" / "status.html"
    section = report_documents.navigation(groups, {}, page)
    assert "missing.md" in section and "источник отсутствует" in section, section

    source = root / "guide.md"
    source.write_text("# guide\n", encoding="utf-8")
    (root / ".harness" / "report-documents.json").write_text(
        json.dumps({"support": ["guide.md"]}), encoding="utf-8")
    destination = page.parent / (page.name + ".docs") / "guide.md.html"
    destination.parent.mkdir(parents=True)
    destination.write_text("user-owned content", encoding="utf-8")
    try:
        report_documents.prepare(root, page, lambda path, text: path.write_text(text, encoding="utf-8"))
    except ValueError:
        pass
    else:
        raise AssertionError("report generation overwrote an unmanaged file")
    assert destination.read_text(encoding="utf-8") == "user-owned content"


def test_public_report_catalog_and_render_keep_missing_and_available_documents_visible():
    root = _tmp("public_report_catalog")
    (root / ".harness").mkdir()
    (root / "docs").mkdir()
    source = root / "docs" / "BACKLOG.md"
    source.write_text("# Backlog\n", encoding="utf-8")
    (root / ".harness" / "report-documents.json").write_text(json.dumps({
        "required_documents": [
            {"kind": "master_plan", "status": "missing", "source": None},
            {"kind": "tdd", "source": "docs/DOES_NOT_EXIST.md"},
        ],
        "available_documents": [{"kind": "backlog", "source": "docs/BACKLOG.md"}],
    }), encoding="utf-8")

    catalog = report.document_catalog(root)
    assert catalog is not None and catalog["error"] is None
    assert catalog["required"][0]["path"] is None
    assert catalog["required"][1]["path"] is None
    assert "файл не найден" in catalog["required"][1]["error"]
    assert catalog["available"][0]["path"] == source

    out = root / "reports" / "status.html"
    copies = report.document_copy_plan(catalog, out)
    assert len(copies) == 1
    rendered = report.render(
        {"project": "temporary", "sprints": [{"id": "S40", "title": "closed sprint", "tasks": [], "state": "closed"}]},
        root, out, catalog,
    )
    assert "Мастер-план" in rendered and "обязательный документ отмечен как отсутствующий" in rendered
    assert "Технический дизайн (TDD)" in rendered and "файл не найден" in rendered
    assert 'href="status.html.docs/docs/BACKLOG.md.html"' in rendered
    assert 'href="../docs/BACKLOG.md"' in rendered
    assert 'data-state="closed" id="sp-S40"' in rendered
    assert copies[0][0].as_posix().endswith("status.html.docs/docs/BACKLOG.md.html")
    assert "# Backlog" in copies[0][1]
    assert "../../../docs/BACKLOG.md" in copies[0][1]


def test_public_report_catalog_rejects_noncanonical_document_paths():
    root = _tmp("public_report_catalog_paths")
    (root / ".harness").mkdir()
    (root / ".harness" / "report-documents.json").write_text(json.dumps({
        "required_documents": [],
        "available_documents": [
            {"kind": "supporting", "source": "../outside.md"},
            {"kind": "supporting", "source": "docs\\BACKLOG.md"},
        ],
    }), encoding="utf-8")
    catalog = report.document_catalog(root)
    assert catalog is not None and catalog["error"] is None
    assert catalog["available"][0]["path"] is None
    assert "канонический относительный путь" in catalog["available"][0]["error"]
    assert catalog["available"][1]["path"] is None
    assert "прямые косые черты" in catalog["available"][1]["error"]


def test_staging_selects_only_clean_tracked_documents():
    root = _tmp("stage_docs")
    def git(*args):
        result = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
    git("init", "-q")
    git("config", "user.name", "test")
    git("config", "user.email", "test@example.invalid")
    (root / ".gitignore").write_text("ignored.md\n", encoding="utf-8")
    sources = {"clean.md": "clean", "dirty.md": "old", "ignored.md": "ignored"}
    for name, body in sources.items():
        (root / name).write_text(body, encoding="utf-8")
    git("add", ".gitignore", "clean.md", "dirty.md")
    git("commit", "-qm", "fixture")
    (root / "dirty.md").write_text("modified", encoding="utf-8")
    (root / "untracked.md").write_text("untracked", encoding="utf-8")
    (root / ".harness").mkdir()
    docs = ["clean.md", "dirty.md", "untracked.md", "ignored.md"]
    (root / ".harness" / "report-documents.json").write_text(
        json.dumps({"support": docs}), encoding="utf-8")
    git("add", ".harness/report-documents.json")
    _, generated, _ = report_documents.prepare(root, root / "reports" / "status.html",
                                            lambda path, text: path.parent.mkdir(parents=True, exist_ok=True)
                                            or path.write_text(text, encoding="utf-8"), stage=True)
    names = {path.name for path in generated}
    assert names == {"clean.md.html"}, names


def test_report_staging_uses_alternate_git_index_and_preserves_default_index():
    root = _tmp("alternate_index")
    def git(*args, env=None):
        result = subprocess.run(["git", "-C", str(root), *args], env=env,
                                capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        return result.stdout.strip()
    git("init", "-q")
    git("config", "user.name", "test")
    git("config", "user.email", "test@example.invalid")
    (root / "guide.md").write_text("tracked source", encoding="utf-8")
    git("add", "guide.md")
    git("commit", "-qm", "fixture")
    index = Path(git("rev-parse", "--path-format=absolute", "--git-path", "index"))
    alternate = root / "alternate.index"
    alternate.write_bytes(index.read_bytes())
    original_default = index.read_bytes()
    alternate_env = os.environ.copy()
    alternate_env["GIT_INDEX_FILE"] = "alternate.index"
    # Put one extra blob in this index so staging has a distinguishable target tree.
    blob_result = subprocess.run(["git", "-C", str(root), "hash-object", "-w", "--stdin"],
                                 input=b"alternate-only", capture_output=True)
    assert blob_result.returncode == 0, blob_result.stderr
    update = subprocess.run(["git", "-C", str(root), "update-index", "--add", "--cacheinfo",
                             "100644", blob_result.stdout.decode().strip(), "alternate-only.md"],
                            env=alternate_env, capture_output=True, text=True)
    assert update.returncode == 0, update.stderr
    expected_tree = git("write-tree", env=alternate_env)
    old_index_env = os.environ.get("GIT_INDEX_FILE")
    os.environ["GIT_INDEX_FILE"] = "alternate.index"
    try:
        report.stage_generated(root, {root / "reports" / "status.html": "alternate-index report"},
                               expected_tree=expected_tree)
    finally:
        if old_index_env is None:
            os.environ.pop("GIT_INDEX_FILE", None)
        else:
            os.environ["GIT_INDEX_FILE"] = old_index_env
    assert index.read_bytes() == original_default, "report staging modified the default Git index"
    staged = git("show", ":reports/status.html", env=alternate_env)
    assert staged == "alternate-index report", staged
    absent = subprocess.run(["git", "-C", str(root), "show", ":reports/status.html"],
                            capture_output=True, text=True)
    assert absent.returncode != 0, "report output was staged into the default index"


def test_report_staging_rejects_ignored_untracked_but_updates_tracked_ignored_output():
    root = _tmp("ignored_generated")
    def git(*args):
        result = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        return result.stdout.strip()
    git("init", "-q")
    git("config", "user.name", "test")
    git("config", "user.email", "test@example.invalid")
    (root / ".gitignore").write_text("reports/ignored.html\n", encoding="utf-8")
    git("add", ".gitignore")
    git("commit", "-qm", "fixture")
    index = Path(git("rev-parse", "--path-format=absolute", "--git-path", "index"))
    before = index.read_bytes()
    ignored = root / "reports" / "ignored.html"
    try:
        report.stage_generated(root, {ignored: "untracked ignored output"}, expected_tree=git("write-tree"))
    except OSError:
        pass
    else:
        raise AssertionError("report staging accepted an ignored untracked output")
    assert index.read_bytes() == before, "refusing ignored untracked output changed the index"
    assert subprocess.run(["git", "-C", str(root), "show", ":reports/ignored.html"],
                          capture_output=True).returncode != 0, "ignored untracked output was staged"

    ignored.parent.mkdir(parents=True, exist_ok=True)
    ignored.write_text("old tracked ignored output", encoding="utf-8")
    git("add", "-f", "reports/ignored.html")
    report.stage_generated(root, {ignored: "updated tracked ignored output"}, expected_tree=git("write-tree"))
    assert git("show", ":reports/ignored.html") == "updated tracked ignored output"


def test_staged_document_copy_uses_index_snapshot_when_worktree_is_assume_unchanged():
    root = _tmp("stage_snapshot")
    def git(*args):
        result = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
    git("init", "-q")
    git("config", "user.name", "test")
    git("config", "user.email", "test@example.invalid")
    source = root / "guide.md"
    source.write_text("index snapshot content", encoding="utf-8")
    git("add", "guide.md")
    git("commit", "-qm", "fixture")
    git("update-index", "--assume-unchanged", "guide.md")
    source.write_text("uncommitted worktree mutation", encoding="utf-8")
    (root / ".harness").mkdir()
    (root / ".harness" / "report-documents.json").write_text(
        json.dumps({"support": ["guide.md"]}), encoding="utf-8")
    git("add", ".harness/report-documents.json")
    writes = {}
    _, generated, _ = report_documents.prepare(root, root / "reports" / "status.html",
        lambda path, text: writes.setdefault(path, text), stage=True)
    assert len(generated) == 1, generated
    output = next(iter(generated.values()))
    assert "index snapshot content" in output, output
    assert "uncommitted worktree mutation" not in output, output


def test_staged_documents_share_one_immutable_index_tree_snapshot():
    root = _tmp("stage_consistent_snapshot")
    def git(*args):
        result = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        return result.stdout
    git("init", "-q")
    git("config", "user.name", "test")
    git("config", "user.email", "test@example.invalid")
    (root / "a.md").write_text("captured tree A", encoding="utf-8")
    (root / "b.md").write_text("captured tree B", encoding="utf-8")
    git("add", "a.md", "b.md")
    git("commit", "-qm", "snapshot A")
    (root / ".harness").mkdir()
    (root / ".harness" / "report-documents.json").write_text(
        json.dumps({"support": ["a.md", "b.md"]}), encoding="utf-8")
    git("add", ".harness/report-documents.json")

    real_check_output = report_documents.subprocess.check_output
    captured_blob_count = 0
    def change_index_after_first_blob(args, **kwargs):
        nonlocal captured_blob_count
        result = real_check_output(args, **kwargs)
        if args and "write-tree" in args and captured_blob_count == 0:
            captured_blob_count += 1
            (root / "a.md").write_text("later tree A", encoding="utf-8")
            (root / "b.md").write_text("later tree B", encoding="utf-8")
            git("add", "a.md", "b.md")
        return result

    writes = {}
    report_documents.subprocess.check_output = change_index_after_first_blob
    try:
        _, generated, _ = report_documents.prepare(root, root / "reports" / "status.html",
            lambda path, text: writes.setdefault(path, text), stage=True)
    finally:
        report_documents.subprocess.check_output = real_check_output
    assert captured_blob_count == 1, "test did not change the index after the first captured blob"
    assert {path.name for path in generated} == {"a.md.html", "b.md.html"}, generated
    rendered = "\n".join(generated.values())
    assert "captured tree A" in rendered and "captured tree B" in rendered, rendered
    assert "later tree A" not in rendered and "later tree B" not in rendered, rendered


def test_staging_bracket_path_does_not_select_glob_sibling():
    root = _tmp("stage_bracket_sibling")
    def git(*args):
        result = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
    git("init", "-q")
    git("config", "user.name", "test")
    git("config", "user.email", "test@example.invalid")
    for name in ("doc[1].md", "doc1.md"):
        (root / name).write_text(name, encoding="utf-8")
    git("add", "--", "doc[1].md", "doc1.md")
    git("commit", "-qm", "fixture")
    (root / ".harness").mkdir()
    (root / ".harness" / "report-documents.json").write_text(
        json.dumps({"support": ["doc[1].md"]}), encoding="utf-8")
    git("add", ".harness/report-documents.json")
    _, generated, _ = report_documents.prepare(root, root / "reports" / "status.html",
        lambda path, text: path.parent.mkdir(parents=True, exist_ok=True) or path.write_text(text, encoding="utf-8"),
        stage=True)
    assert [path.name for path in generated] == ["doc[1].md.html"], generated


def test_report_stage_literal_bracket_output_does_not_stage_glob_sibling():
    root = _tmp("report_stage_bracket")
    def git(*args):
        result = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        return result.stdout
    git("init", "-q")
    git("config", "user.name", "test")
    git("config", "user.email", "test@example.invalid")
    (root / ".harness").mkdir()
    (root / ".harness" / "ledger.json").write_text(
        json.dumps({"version": 1, "project": "stage-bracket", "sprints": [], "approval": None, "events": []}),
        encoding="utf-8")
    reports = root / "reports"
    reports.mkdir()
    sibling = reports / "status1.html"
    sibling.write_text("sibling must remain unstaged", encoding="utf-8")
    git("add", ".harness/ledger.json")
    git("commit", "-qm", "fixture")
    old_cwd = Path.cwd()
    try:
        os.chdir(root)
        result = report.main(["--stage", "--out", "reports/status[1].html"])
    finally:
        os.chdir(old_cwd)
    assert result == 0, result
    staged = git("ls-files", "--error-unmatch", "reports/status[1].html")
    assert "status[1].html" in staged, staged
    unstaged = subprocess.run(["git", "-C", str(root), "ls-files", "--error-unmatch", "reports/status1.html"],
                               capture_output=True, text=True)
    assert unstaged.returncode != 0, "Git staged the bracket-glob sibling"
    assert sibling.read_text(encoding="utf-8") == "sibling must remain unstaged"


def test_interactive_report_edit_during_stage_does_not_change_staged_snapshot():
    root = _tmp("report_stage_race")
    def git(*args):
        result = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        return result.stdout
    git("init", "-q")
    git("config", "user.name", "test")
    git("config", "user.email", "test@example.invalid")
    (root / ".harness").mkdir()
    (root / ".harness" / "ledger.json").write_text(
        json.dumps({"version": 1, "project": "stage-race", "sprints": [], "approval": None, "events": []}),
        encoding="utf-8")
    (root / "guide.md").write_text("snapshot guide", encoding="utf-8")
    (root / ".harness" / "report-documents.json").write_text(
        json.dumps({"required_documents": [], "available_documents": [
            {"kind": "supporting", "source": "guide.md"},
        ]}), encoding="utf-8")
    git("add", ".harness/ledger.json", ".harness/report-documents.json", "guide.md")
    git("commit", "-qm", "fixture")

    out = root / "reports" / "status.html"
    generated = out.with_name(out.name + ".docs") / "guide.md.html"
    written = {}
    real_writer = report.atomic_write_text
    real_run = report.subprocess.run
    def capture_writer(path, text, retries=5):
        written[Path(path).resolve()] = text
        return real_writer(path, text, retries)
    def race_before_git_add(args, *positional, **kwargs):
        if len(args) > 3 and args[0] == "git" and args[1] == "-C" and args[3] == "update-index":
            # Deterministically insert the competing UI save after report bytes are
            # rendered but immediately before the pre-commit staging operation.
            out.write_text("interactive report edit", encoding="utf-8")
        return real_run(args, *positional, **kwargs)

    old_cwd = Path.cwd()
    report.atomic_write_text = capture_writer
    report.subprocess.run = race_before_git_add
    try:
        os.chdir(root)
        result = report.main(["--stage", "--out", "reports/status.html"])
    finally:
        os.chdir(old_cwd)
        report.atomic_write_text = real_writer
        report.subprocess.run = real_run
    assert result == 0, result
    assert out.resolve() in written and generated.resolve() in written, list(written)
    staged_report = subprocess.run(["git", "-C", str(root), "show", ":reports/status.html"],
                                   capture_output=True, check=True).stdout
    assert staged_report == written[out.resolve()].encode("utf-8"), "interactive edit changed staged report bytes"
    staged_document = subprocess.run(
        ["git", "-C", str(root), "show", ":reports/status.html.docs/guide.md.html"],
        capture_output=True, check=True).stdout
    assert staged_document == written[generated.resolve()].encode("utf-8"), "interactive report race changed staged document bytes"


def test_report_refuses_unowned_file_created_after_initial_ownership_check():
    root = _tmp("report_owner_race")
    def git(*args):
        result = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
    git("init", "-q")
    git("config", "user.name", "test")
    git("config", "user.email", "test@example.invalid")
    (root / ".harness").mkdir()
    (root / ".harness" / "ledger.json").write_text(
        json.dumps({"version": 1, "project": "owner-race", "sprints": [], "approval": None, "events": []}),
        encoding="utf-8")
    git("add", ".harness/ledger.json")
    git("commit", "-qm", "fixture")
    out = root / "reports" / "status.html"
    sentinel = b"interactive user report sentinel\n"
    real_is_ours = report.is_ours
    injected = False
    def create_unowned_after_check(path, marker=report.MARKER):
        nonlocal injected
        result = real_is_ours(path, marker)
        if Path(path).resolve() == out.resolve() and not injected:
            injected = True
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(sentinel)
            return True
        return result

    old_cwd = Path.cwd()
    report.is_ours = create_unowned_after_check
    try:
        os.chdir(root)
        result = report.main(["--out", "reports/status.html"])
    finally:
        os.chdir(old_cwd)
        report.is_ours = real_is_ours
    assert injected, "test did not create the file after the first ownership check"
    assert result == 1, result
    assert out.read_bytes() == sentinel, "report writer replaced a concurrently created unowned report"


def test_document_copy_refuses_unowned_file_created_after_ownership_check():
    root = _tmp("document_owner_race")
    def git(*args):
        result = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
    git("init", "-q")
    git("config", "user.name", "test")
    git("config", "user.email", "test@example.invalid")
    (root / ".harness").mkdir()
    (root / ".harness" / "ledger.json").write_text(
        json.dumps({"version": 1, "project": "document-race", "sprints": [], "approval": None, "events": []}),
        encoding="utf-8")
    (root / ".harness" / "report-documents.json").write_text(
        json.dumps({"required_documents": [], "available_documents": [
            {"kind": "supporting", "source": "guide.md"},
        ]}), encoding="utf-8")
    (root / "guide.md").write_text("guide content", encoding="utf-8")
    git("add", ".harness/ledger.json", ".harness/report-documents.json", "guide.md")
    git("commit", "-qm", "fixture")
    out = root / "reports" / "status.html"
    destination = out.with_name(out.name + ".docs") / "guide.md.html"
    sentinel = b"interactive user document sentinel\n"
    real_writer = report.atomic_write_text
    injected = False
    def create_unowned_copy_after_check(path, text, retries=5):
        nonlocal injected
        if Path(path).resolve() == destination.resolve() and not injected:
            injected = True
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(sentinel)
        return real_writer(path, text, retries)

    old_cwd = Path.cwd()
    report.atomic_write_text = create_unowned_copy_after_check
    try:
        os.chdir(root)
        result = report.main(["--out", "reports/status.html"])
    finally:
        os.chdir(old_cwd)
        report.atomic_write_text = real_writer
    assert injected, "test did not create the document after its initial ownership check"
    assert result == 1, result
    assert destination.read_bytes() == sentinel, "document writer replaced a concurrently created unowned copy"


def test_index_change_during_document_render_aborts_report_staging():
    root = _tmp("report_stage_index_race")
    def git(*args):
        result = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        return result.stdout
    git("init", "-q")
    git("config", "user.name", "test")
    git("config", "user.email", "test@example.invalid")
    (root / ".harness").mkdir()
    (root / ".harness" / "ledger.json").write_text(
        json.dumps({"version": 1, "project": "stage-index-race", "sprints": [], "approval": None, "events": []}),
        encoding="utf-8")
    (root / ".harness" / "report-documents.json").write_text(
        json.dumps({"required_documents": [], "available_documents": [
            {"kind": "supporting", "source": "guide.md"},
        ]}), encoding="utf-8")
    guide = root / "guide.md"
    guide.write_text("snapshot input", encoding="utf-8")
    git("add", ".harness/ledger.json", ".harness/report-documents.json", "guide.md")
    git("commit", "-qm", "fixture")

    out = root / "reports" / "status.html"
    doc = out.with_name(out.name + ".docs") / "guide.md.html"
    real_writer = report.atomic_write_text
    changed = False
    def change_index_during_render(path, text, retries=5):
        nonlocal changed
        result = real_writer(path, text, retries)
        if Path(path).resolve() == doc.resolve() and not changed:
            changed = True
            guide.write_text("newer index input", encoding="utf-8")
            git("add", "guide.md")
        return result

    old_cwd = Path.cwd()
    report.atomic_write_text = change_index_during_render
    try:
        os.chdir(root)
        result = report.main(["--stage", "--out", "reports/status.html"])
    finally:
        os.chdir(old_cwd)
        report.atomic_write_text = real_writer
    assert changed, "test did not change the index during document rendering"
    assert result == 1, result
    assert out.is_file() and doc.is_file(), "report/document generation did not finish before detecting index drift"
    for path in ("reports/status.html", "reports/status.html.docs/guide.md.html"):
        staged = subprocess.run(["git", "-C", str(root), "ls-files", "--error-unmatch", path],
                                capture_output=True, text=True)
        assert staged.returncode != 0, f"index drift still staged generated path {path}"


def test_index_change_at_staging_boundary_is_blocked_or_refused_without_stale_report():
    root = _tmp("report_stage_commit_race")
    def git(*args):
        result = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        return result.stdout

    git("init", "-q")
    git("config", "user.name", "test")
    git("config", "user.email", "test@example.invalid")
    (root / ".harness").mkdir()
    (root / ".harness" / "ledger.json").write_text(
        json.dumps({"version": 1, "project": "stage-commit-race", "sprints": [], "approval": None, "events": []}),
        encoding="utf-8")
    (root / ".harness" / "report-documents.json").write_text(
        json.dumps({"required_documents": [], "available_documents": [
            {"kind": "supporting", "source": "guide.md"},
        ]}), encoding="utf-8")
    guide = root / "guide.md"
    guide.write_text("captured index content", encoding="utf-8")
    git("add", ".harness/ledger.json", ".harness/report-documents.json", "guide.md")
    git("commit", "-qm", "fixture")

    generated = ("reports/status.html", "reports/status.html.docs/guide.md.html")
    real_run = report.subprocess.run
    raced = False
    concurrent_add = None

    def change_index_after_final_check(args, **kwargs):
        nonlocal raced, concurrent_add
        if (not raced and isinstance(args, (list, tuple)) and "update-index" in args):
            raced = True
            guide.write_text("concurrent index content", encoding="utf-8")
            # This executes after the production code's final write-tree check and immediately
            # before its attempt to commit generated paths into the index.
            concurrent_add = real_run(
                ["git", "-C", str(root), "add", "--", "guide.md"], capture_output=True, text=True, timeout=5)
        return real_run(args, **kwargs)

    old_cwd = Path.cwd()
    report.subprocess.run = change_index_after_final_check
    try:
        os.chdir(root)
        result = report.main(["--stage", "--out", generated[0]])
    finally:
        os.chdir(old_cwd)
        report.subprocess.run = real_run

    assert raced, "test did not mutate the Git index at the staging boundary"
    assert concurrent_add is not None
    assert result == 1 or concurrent_add.returncode != 0, (
        "concurrent index update succeeded and report staging did not refuse")
    if result == 1:
        for path in generated:
            staged = subprocess.run(["git", "-C", str(root), "ls-files", "--error-unmatch", path],
                                    capture_output=True, text=True)
            assert staged.returncode != 0, f"refusal left stale generated output staged: {path}"
    else:
        # A blocked concurrent add leaves the captured index as the commit input. If it was
        # allowed through, the report operation must have refused instead of reaching here.
        indexed_source = git("show", ":guide.md")
        indexed_copy = git("show", f":{generated[1]}")
        assert "captured index content" in indexed_source, indexed_source
        assert "captured index content" in indexed_copy, indexed_copy
        assert "concurrent index content" not in indexed_copy, indexed_copy


def test_report_index_lock_fd_does_not_write_through_replaced_symlink():
    root = _tmp("report_index_lock_fd")
    def git(*args):
        result = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        return result.stdout

    git("init", "-q")
    git("config", "user.name", "test")
    git("config", "user.email", "test@example.invalid")
    (root / "tracked.md").write_text("tracked", encoding="utf-8")
    git("add", "tracked.md")
    git("commit", "-qm", "fixture")
    index_path = Path(git("rev-parse", "--path-format=absolute", "--git-path", "index").strip())
    lock_path = index_path.with_name(index_path.name + ".lock")
    external = _tmp("report_index_lock_external") / "sentinel.txt"
    external.write_bytes(b"external sentinel must remain unchanged")
    probe = root / "symlink-probe"
    try:
        probe.symlink_to(external)
    except OSError:
        return
    probe.unlink()

    index_before = index_path.read_bytes()
    expected_tree = git("write-tree").strip()
    generated_path = root / "reports" / "status.html"
    real_fdopen = report.os.fdopen
    swapped = False

    def replace_lock_path_after_open(fd, *args, **kwargs):
        nonlocal swapped
        if not swapped:
            swapped = True
            lock_path.unlink()
            lock_path.symlink_to(external)
        return real_fdopen(fd, *args, **kwargs)

    refused = False
    report.os.fdopen = replace_lock_path_after_open
    try:
        report.stage_generated(root, {generated_path: "generated report bytes"}, expected_tree=expected_tree)
    except OSError:
        refused = True
    finally:
        report.os.fdopen = real_fdopen

    assert swapped, "test did not replace the lock pathname after its file descriptor was opened"
    assert refused, "report staging accepted a lock pathname replaced by a symlink"
    assert external.read_bytes() == b"external sentinel must remain unchanged", \
        "report staging wrote through the substituted lock symlink"
    assert index_path.read_bytes() == index_before, "report staging changed the real index after lock substitution"
    assert not lock_path.exists() and not lock_path.is_symlink(), "report staging left the substituted lock behind"
    staged = subprocess.run(["git", "-C", str(root), "ls-files", "--error-unmatch", "reports/status.html"],
                            capture_output=True, text=True)
    assert staged.returncode != 0, "report staging recorded output after lock substitution"


def test_report_destination_is_derived_under_report_tree():
    root = _tmp("report_destination")
    (root / "guide.md").write_text("guide", encoding="utf-8")
    (root / ".harness").mkdir()
    (root / ".harness" / "report-documents.json").write_text(
        json.dumps({"support": ["guide.md"]}), encoding="utf-8")
    report = root / "reports" / "status.html"
    _, generated, _ = report_documents.prepare(root, report,
        lambda path, text: path.parent.mkdir(parents=True, exist_ok=True) or path.write_text(text, encoding="utf-8"))
    assert len(generated) == 1 and next(iter(generated)).is_relative_to(report.parent.resolve()), generated


def test_report_atomic_writer_refuses_existing_pid_temp_sentinel_and_symlink():
    target = _tmp("report_atomic") / "status.html"
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name(f"{target.name}.tmp{os.getpid()}")
    temp.write_text("unowned temp sentinel", encoding="utf-8")
    report.atomic_write_text(target, "new report")
    assert temp.read_text(encoding="utf-8") == "unowned temp sentinel"
    assert target.read_text(encoding="utf-8") == "new report", "unique temp writer failed to install its output"

    linked_target = target.with_name("linked-status.html")
    linked_temp = linked_target.with_name(f"{linked_target.name}.tmp{os.getpid()}")
    outside = _tmp("report_atomic_outside") / "sentinel.txt"
    outside.write_text("outside sentinel", encoding="utf-8")
    try:
        linked_temp.symlink_to(outside)
    except OSError:
        return
    report.atomic_write_text(linked_target, "new report")
    assert outside.read_text(encoding="utf-8") == "outside sentinel"
    assert linked_temp.is_symlink(), "writer removed/replaced the unowned PID temp symlink"
    assert linked_target.read_text(encoding="utf-8") == "new report"


def test_report_atomic_writer_does_not_replace_file_created_after_final_ownership_check():
    target = _tmp("report_atomic_race") / "status.html"
    target.parent.mkdir(parents=True, exist_ok=True)
    sentinel = b"concurrently created user-owned report\n"
    real_output_ownership = report._output_ownership
    injected = False

    def create_file_after_ownership_check(path, marker=report.MARKER):
        nonlocal injected
        result = real_output_ownership(path, marker)
        if Path(path).resolve() == target.resolve() and not injected:
            injected = True
            target.write_bytes(sentinel)
        return result

    report._output_ownership = create_file_after_ownership_check
    try:
        try:
            report.atomic_write_text(target, "generated report")
        except OSError:
            pass
        else:
            raise AssertionError("atomic writer replaced a file created after its final ownership check")
    finally:
        report._output_ownership = real_output_ownership

    assert injected, "test did not create the target after the final ownership check"
    assert target.read_bytes() == sentinel, "atomic writer replaced the concurrent user's bytes"
    assert list(target.parent.glob(f".{target.name}.*.tmp")) == [], "atomic writer left its temporary file"


def test_report_atomic_writer_does_not_replace_file_after_owned_target_disappears():
    target = _tmp("report_atomic_owned_race") / "status.html"
    target.parent.mkdir(parents=True, exist_ok=True)
    owned = f"<!doctype html>\n{report.MARKER}\nprevious generated report\n".encode("utf-8")
    target.write_bytes(owned)
    sentinel = b"concurrently created user-owned report\n"
    real_output_ownership = report._output_ownership
    injected = False

    def replace_owned_target_during_ownership_check(path, marker=report.MARKER):
        nonlocal injected
        if Path(path).resolve() == target.resolve() and not injected:
            injected = True
            target.unlink()
            result = real_output_ownership(path, marker)
            target.write_bytes(sentinel)
            return result
        return real_output_ownership(path, marker)

    report._output_ownership = replace_owned_target_during_ownership_check
    try:
        try:
            report.atomic_write_text(target, "new generated report")
        except OSError:
            pass
        else:
            raise AssertionError("atomic writer replaced a file created after an owned target disappeared")
    finally:
        report._output_ownership = real_output_ownership

    assert injected, "test did not remove the owned target during its final ownership check"
    assert target.read_bytes() == sentinel, "atomic writer replaced the concurrent user's bytes"
    assert list(target.parent.glob(f".{target.name}.*.tmp")) == [], "atomic writer left its temporary file"


def test_report_documents_reject_external_output_before_writing():
    root = _tmp("external_report_root")
    outside = _tmp("external_report_output") / "status.html"
    (root / "guide.md").write_text("guide", encoding="utf-8")
    (root / ".harness").mkdir()
    (root / ".harness" / "report-documents.json").write_text(
        json.dumps({"support": ["guide.md"]}), encoding="utf-8")
    writes = []
    try:
        report_documents.prepare(root, outside,
                                 lambda path, text: writes.append((path, text)))
    except ValueError:
        pass
    else:
        raise AssertionError("report generation accepted an output outside the repository")
    assert writes == [], f"writer was called before rejecting external output: {writes!r}"


def test_installer_refuses_to_overwrite_an_unowned_helper_destination():
    target = _tmp("install_owned")
    initialized = subprocess.run(["git", "-C", str(target), "init", "-q"], capture_output=True, text=True)
    assert initialized.returncode == 0, initialized.stderr
    destination = target / ".harness-tools" / "report_documents.py"
    destination.parent.mkdir(parents=True)
    destination.write_bytes(b"user-owned helper\n")
    try:
        result = build.install_project(target)
    except (OSError, ValueError):
        result = 1
    assert result != 0, "installer silently accepted a conflicting user-owned helper"
    assert destination.read_bytes() == b"user-owned helper\n"


def test_installer_refuses_helper_destination_symlink_without_touching_target():
    target = _tmp("install_link")
    initialized = subprocess.run(["git", "-C", str(target), "init", "-q"], capture_output=True, text=True)
    assert initialized.returncode == 0, initialized.stderr
    external = _tmp("install_link_external") / "helper.py"
    external.write_bytes(b"external helper sentinel\n")
    destination = target / ".harness-tools" / "report_documents.py"
    destination.parent.mkdir(parents=True)
    try:
        destination.symlink_to(external)
    except OSError:
        return
    result = build.install_project(target)
    assert result != 0, "installer accepted a helper destination symlink"
    assert destination.is_symlink(), "installer replaced the helper symlink"
    assert external.read_bytes() == b"external helper sentinel\n", "installer overwrote the symlink target"


def test_installer_copies_report_documents_tool():
    target = _tmp("install")
    initialized = subprocess.run(["git", "-C", str(target), "init", "-q"], capture_output=True, text=True)
    assert initialized.returncode == 0, initialized.stderr
    assert build.install_project(target) == 0
    installed = target / ".harness-tools" / "report_documents.py"
    assert installed.is_file(), f"installer omitted {installed}"
    assert installed.read_bytes() == (ROOT / "tools" / "report_documents.py").read_bytes()


def test_malformed_block_marker_does_not_hide_a_runnable_task():
    root = _tmp("malformed_block")
    (root / ".harness").mkdir()
    (root / ".harness" / "ledger.json").write_text(json.dumps({"sprints": [{
        "id": "S1", "state": "active", "tasks": [
            {"id": "S1-T1", "state": "todo", "blocked": "not a verified block"},
        ],
    }]}), encoding="utf-8")
    tasks = session_close_gate.ledger_open_tasks(root, set(), [])
    assert tasks == [("S1-T1", "todo")], tasks


def run_all():
    failures = 0
    skipped = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print("PASS", name)
            except _SkipTest as exc:
                skipped += 1
                print("SKIP", name, "-", exc)
            except Exception:
                failures += 1
                print("FAIL", name)
                traceback.print_exc()
    print(f"OK: {failures} failing, {skipped} skipped" if not failures
          else f"FAILED: {failures} failing, {skipped} skipped")
    return failures


if __name__ == "__main__":
    sys.exit(1 if run_all() else 0)
