#!/usr/bin/env python3
"""The end of an Antigravity turn: a main conversation that works on a sprint goes on until the sprint is merged.

Antigravity calls its `Stop` hook when the agent wants to end the turn; the answer {"decision": "continue", "reason": ...}
sends it back to work with the reason as a message. hold_reason() gives that reason, or None to let the turn end.

Held: (1) the sprint this conversation worked on has an open task that is not validly blocked, or all its tasks are done and
the sprint is not closed; (2) the message says that nothing is left beside an open item of its own or an uncommitted change
of a tracked file that the conversation edited. The reason shows the whole sprint, because the agent often saw only its last step.
Never held: a subagent, a turn that failed or was cancelled, background work, a pause order, a conversation without work on
an open sprint. At most MAX_HOLDS holds without progress and MAX_CHAIN in one turn. An error lets the turn end and is logged.
Kill switch HARNESS_ANTIGRAVITY_STOP=off. Decisions: state folder antigravity_stop, one file per conversation for the count.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _agentio  # noqa: E402
import agent_visibility  # noqa: E402
import closing_claim_gate as claim  # noqa: E402
import rules_gate  # noqa: E402
import session_close_gate as close  # noqa: E402

MAX_HOLDS = 3  # in a row without progress
MAX_CHAIN = 10  # in one turn, whatever changed
BUDGET_S = 20.0  # the client stops the hook after 45 s
CHILD_MAX_AGE_S = 30 * 60  # a subagent without a recorded end is taken for running this long
EDIT_TOOLS = ("write_file", "edit_file", "write_to_file", "replace_file_content", "multi_replace_file_content")
PATH_ARGS = ("Path", "TargetFile", "AbsolutePath")
SPRINT_RE = re.compile(r"ledger\.py[\"']?\s+(?:sprint-regression\s+|approve\b[^;&|\n]*?--sprint[ =])[\"']?([\w.-]+)")
TASK_RE = re.compile(r"ledger\.py[\"']?\s+(?:start|verify|review|run-tests|link-commit|tokens|block)\s+[\"']?([\w.-]+)"
                     r"|\bTasks?:\s*([\w.-]+)")


def _state() -> Path:
    return _agentio.state_dir("antigravity_stop")


def log(rec: dict) -> None:
    try:
        with (_state() / "decisions.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), **rec}, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _arg(value) -> str:
    """A tool argument of the log: most are written as a JSON string inside the string."""
    text = value if isinstance(value, str) else ""
    if text.startswith('"'):
        try:
            text = json.loads(text)
        except ValueError:
            text = text.strip('"')
    return text if isinstance(text, str) else ""


def read_log(path: str) -> dict:
    """What the gate needs of the conversation's log: edited files, commit folders, ids of tasks and sprints (oldest
    first) and the text of the last answer."""
    out: dict = {"edits": [], "commits": [], "tasks": [], "sprints": [], "message": ""}
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                row = json.loads(line)
            except ValueError:
                continue  # the row being written
            if not isinstance(row, dict) or row.get("type") != "PLANNER_RESPONSE":
                continue
            calls = row.get("tool_calls") or []
            if not calls:
                out["message"] = str(row.get("content") or "")
            for call in calls if isinstance(calls, list) else []:
                args = call.get("args") if isinstance(call, dict) and isinstance(call.get("args"), dict) else {}
                name = call.get("name") if isinstance(call, dict) else ""
                if name in EDIT_TOOLS:
                    out["edits"] += [p for p in (_arg(args.get(k)) for k in PATH_ARGS) if p and Path(p).is_absolute()]
                elif name == "run_command":
                    command = _arg(args.get("CommandLine"))
                    out["tasks"] += [a or b for a, b in TASK_RE.findall(command)]
                    out["sprints"] += SPRINT_RE.findall(command)
                    if "commit" in command:
                        for rx in close.COMMIT_DIR_RES:
                            out["commits"] += [d for d in map(close._msys_path, rx.findall(command)) if Path(d).is_absolute()]
    return out


def _paused(payload: dict) -> bool:
    text = re.sub(r"<[^<>]*>", " ", str(payload.get("lastUserInput") or ""))
    return " ".join(text.strip().rstrip(".!…").casefold().split()) in _agentio._PAUSE_COMMANDS


def _child_runs(conversation: str) -> bool:
    now = time.time()
    return any(e.get("session") == conversation and not e.get("stop")
               and now - max(float(e.get("start") or 0), float(e.get("activity") or 0)) < CHILD_MAX_AGE_S
               for e in agent_visibility.load()["agents"])


def _folders(paths: list[str]) -> list[str]:
    """Existing folders of these paths, the latest first, each once; bounded, because each costs git calls."""
    out: dict[str, None] = {}
    for p in reversed(paths):
        d = Path(p)
        while not d.is_dir() and d.parent != d:
            d = d.parent
        if d.parent != d:
            out.setdefault(str(d))
        if len(out) >= 12:
            break
    return list(out)


def worked_sprints(facts: dict, cwd: str, deadline: float) -> tuple[list[tuple[Path, dict]], list[str]]:
    """([(project, sprint)], [worked repositories]): in each project the open sprint this conversation worked on, by the
    branch of a folder it edited or committed in, else by the last task or sprint id it gave to the ledger."""
    ledgers: dict[str, tuple[Path, list[str]]] = {}
    repos: dict[str, None] = {}
    worked = _folders(facts["edits"] + facts["commits"])
    for folder in [*worked, cwd]:
        if not folder or not Path(folder).is_dir():
            continue
        if time.monotonic() > deadline:
            log({"verdict": "time-limit", "folder": folder})
            break
        root = claim.git_root(folder) if folder in worked else None
        if root:
            repos.setdefault(str(root))
        path = rules_gate.find_ledger(folder)[0]
        if path:
            entry = ledgers.setdefault(os.path.normcase(str(path)), (Path(path), []))
            branch = close._branch_of(folder) if folder in worked else None
            if branch:
                entry[1].append(branch)
    found = []
    for path, branches in ledgers.values():
        unclosed = [s for s in json.loads(path.read_text(encoding="utf-8"))["sprints"] if s.get("state") != "closed"]
        hit = next((s for b in branches for s in unclosed if s.get("branch") == b), None)
        if hit is None:
            ids = [(i, s) for s in unclosed for i in [s["id"], *(t["id"] for t in s.get("tasks", []))]]
            named = {i: s for i, s in ids}
            last = next((i for i in reversed(facts["tasks"]) if i in named), None) \
                or next((i for i in reversed(facts["sprints"]) if i in named), None)
            hit = named[last] if last else None
        if hit:
            found.append((path.parent.parent, hit))
    return found, list(repos)


def sprint_items(root: Path, sprint: dict) -> list[str]:
    tasks = sprint.get("tasks") or []
    left = close.open_tasks_of(sprint, set())
    if left:
        titles = {str(t["id"]): str(t.get("title") or "")[:90] for t in tasks}
        listing = "; ".join(f"{i} [{s}] {titles.get(i, '')}".strip() for i, s in left)
        return [f"{root.name}, sprint {sprint['id']}: {len(tasks) - len(left)} of {len(tasks)} tasks closed, open: {listing}"]
    if tasks and not any(t.get("blocked") for t in tasks):
        return [f"{root.name}, sprint {sprint['id']}: all {len(tasks)} tasks are done, but the sprint is not merged and closed "
                "(regression, reviewers, GPT-PM APPROVE for the exact HEAD, push, PR, merge, installation, sprint-close)"]
    return []


def _hold(conversation: str, signature: str, fresh_turn: bool) -> bool:
    """Count this hold; False when the turn has to be let go."""
    path = _state() / (hashlib.sha256(conversation.encode("utf-8")).hexdigest()[:24] + ".json")
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
        same, chain = int(rec["same"]), int(rec["chain"])
    except (OSError, ValueError, KeyError, TypeError):
        rec, same, chain = {}, 0, 0
    if fresh_turn:
        rec, same, chain = {}, 0, 0
    same = same + 1 if rec.get("sig") == signature else 1
    chain += 1
    _agentio.atomic_write_text(path, json.dumps({"sig": signature, "same": same, "chain": chain, "at": time.time()}))
    return same <= MAX_HOLDS and chain <= MAX_CHAIN


def _check(payload: dict) -> str | None:
    conversation = str(payload.get("conversationId") or "")
    if (not conversation or payload.get("hookEventName") != "Stop" or payload.get("terminationReason") != "NO_TOOL_CALL"
            or payload.get("error") or payload.get("fullyIdle") is not True
            or (payload.get("rootConversationId") or conversation) != conversation):
        return None
    if _paused(payload):
        log({"verdict": "paused", "conversation": conversation})
        return None
    if agent_visibility.child_entry(conversation) or _child_runs(conversation):
        return None
    deadline = time.monotonic() + BUDGET_S
    facts = read_log(str(payload.get("transcriptPath") or ""))
    sprints, repos = worked_sprints(facts, str(payload.get("cwd") or ""), deadline)
    items = [item for root, sprint in sprints for item in sprint_items(root, sprint)]
    signature = list(items)
    if claim.CLAIM_RE.search(facts["message"]):
        phrases = claim.open_phrase_lines(facts["message"])
        items += [f"in your own message: «{line}»" for line in phrases]
        signature += ["phrases"] if phrases else []
        own = {os.path.normcase(os.path.normpath(p)) for p in facts["edits"]}  # not the changes of somebody else
        for repo in repos:
            dirty = claim.dirty_files(Path(repo)) if time.monotonic() < deadline else []
            dirty = [d for d in dirty if os.path.normcase(os.path.normpath(os.path.join(repo, d))) in own]
            if dirty:
                items.append(f"uncommitted changes in {Path(repo).name}: " + ", ".join(dirty[:5])
                             + (f" (+{len(dirty) - 5})" if len(dirty) > 5 else ""))
                signature.append(items[-1])
    if not items:
        log({"verdict": "pass", "conversation": conversation})
        return None
    for repo in repos[:3]:  # a new commit is progress
        if time.monotonic() < deadline:
            signature.append(_agentio.run_git(["-C", repo, "rev-parse", "HEAD"], timeout=5).stdout.strip())
    if not _hold(conversation, "|".join(signature), payload.get("continuationActive") is False):
        log({"verdict": "released", "conversation": conversation, "items": items})
        return None
    log({"verdict": "hold", "conversation": conversation, "items": items})
    return ("Ход не закончен, работа осталась: " + " | ".join(items) + ".\n"
            "Правило оператора: не останавливайся, пока текущий спринт не слит в main/master по всем правилам. Прочитай "
            "`ledger.py status`, возьми следующую открытую задачу и продолжай сейчас. То, что правда нельзя сделать, отметь "
            "`ledger.py block <ID> --class OPERATOR|EXTERNAL|PROHIBITED --cause \"<проверенная причина>\"`; остальные пункты "
            "сделай или запиши в backlog проекта. Не пиши «Выполнимых задач не осталось», пока это не так.\n"
            "The turn is not over: do the open items above, block what really cannot be done with a verified cause, and end "
            "only after the sprint is merged and closed.")


def hold_reason(payload: dict) -> str | None:
    if os.environ.get("HARNESS_ANTIGRAVITY_STOP", "").lower() in {"off", "0", "false"}:
        return None
    try:
        return _check(payload)
    except Exception:  # noqa: BLE001  a broken check must not trap the agent
        log({"verdict": "error", "traceback": traceback.format_exc()[-1500:]})
        return None
