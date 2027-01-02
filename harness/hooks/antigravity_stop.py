#!/usr/bin/env python3
"""The end of an Antigravity turn: a main conversation that works on a sprint goes on until the sprint is merged.

Antigravity calls its `Stop` hook when the agent wants to end the turn; the answer {"decision": "continue", "reason": ...}
sends it back to work with the reason as a message. hold_reason() gives that reason, or None to let the turn end.

Held: (1) the sprint this conversation worked on has an open task that is not validly blocked, or all its tasks are done and
the sprint is not closed; (2) the message says that nothing is left beside an open item of its own or an uncommitted change
of a tracked file that the conversation edited. The reason shows the whole sprint, because the agent often saw only its last step.
Never held: a subagent, a turn that failed or was cancelled, background work, a pause or no-edit order, a question of the
operator answered without sprint work, a conversation without work on an open sprint. At most MAX_HOLDS holds without
progress since the operator's last message and MAX_PER_HOUR in any hour; a message that names a blocker the ledger cannot
hold (see _limit) is held once. An error lets the turn end and is logged; a check that could not be completed is logged as
"incomplete", never as "pass". The count does not use `continuationActive`, whose real values are not known.
Kill switch HARNESS_ANTIGRAVITY_STOP=off. Decisions: state folder antigravity_stop, one file per conversation for the count.
"""
from __future__ import annotations

import calendar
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
MAX_PER_HOUR = 10  # whatever changed
BUDGET_S = 20.0  # for the git calls; the client stops the hook after 45 s
KEEP_S = 7 * 24 * 3600  # count files of older conversations are removed
LOG_MAX = 1024 * 1024
CHILD_MAX_AGE_S = 30 * 60  # a subagent without a recorded end is taken for running this long
EDIT_TOOLS = ("write_file", "edit_file", "write_to_file", "replace_file_content", "multi_replace_file_content")
PATH_ARGS = ("Path", "TargetFile", "AbsolutePath")
SPRINT_RE = re.compile(r"ledger\.py[\"']?\s+(?:sprint-regression\s+|approve\b[^;&|\n]*?--sprint[ =])[\"']?([\w.-]+)")
LEDGER_PATH_RE = re.compile(r"([A-Za-z]:[\\/][^\"'\n;|&]{0,240}?)[\\/](?:\.harness-tools|tools)[\\/]ledger\.py")
_FOLDER = r"\s+(\"[^\"\n]+\"|'[^'\n]+'|[^\s;&|]+)"
CD_RE = re.compile(r"(?:^|[;&|\n])[ \t]*(?:cd(?:\s+/d)?|pushd|Set-Location|sl)" + _FOLDER)
GIT_C_RE = re.compile(r"\bgit(?:\.exe)?\s+-C" + _FOLDER)
PAUSE_RE = re.compile(r"(?:(?:пожалуйста|please|ну)\W+)?(?:стоп|пауза|остановись|останови\s+работу|прекрати|подожди|не\s+продолжай|stop|pause|wait)"
                      r"(?:\s+(?:working|work|now|here|for\s+now|for\s+today|пока|сейчас|на\s+сегодня|работу|хук|hook|please|пожалуйста))*\s*(?:[.,!:;…—-]|$)", re.IGNORECASE)
GO_ON_RE = re.compile(r"продолж|довед|\bcontinue|\bgo\s+on|\b(?:закончи(?:те|ть|м)?|доделай(?:те)?|доделать|заверш(?:и(?:те|ть)?|ай(?:те)?)|закрой(?:те)?|"
                      r"закрыть|finish|complete|close(?=\s+(?:the|this|all|our|every)\b))[ \t,:]+(?:\w+[ \t,:-]+){0,3}?(?:спринт|задач|вс[её]\b|sprint|tasks?\b)",
                      re.IGNORECASE)  # stands above "change nothing in X"
ORDER_RE = re.compile(GO_ON_RE.pattern + r"|\b(?:сделай|делай|доделывай|работай|давай\s+дальше|исправь|возьми|начни|начинай|запусти|добавь|реализуй|го|go|do|start|take|"
                      r"implement|fix|add|resume)\b", re.IGNORECASE)  # ends a pause
NEGATED_RE = re.compile(r"\b(?:не|don['’]t|do\s+not|never|not)\s+(?:(?:надо|нужно|стоит|want\s+to|need\s+to)\s+)?\w+", re.IGNORECASE)
OWN_OPENING = "Ход не закончен, работа осталась: "
CHILD_MESSAGE_RE = re.compile(r"\[Message\] timestamp=\S+ sender=([0-9a-fA-F-]{8,64}) ")
BLOCKER_RE = re.compile(r"(?:Блокеры|Blockers)\s*:\W*(OPERATOR|EXTERNAL|PROHIBITED)\b\W*\w", re.IGNORECASE)
TASK_RE = re.compile(r"ledger\.py[\"']?\s+(?:start|verify|review|run-tests|link-commit|tokens|block)\s+[\"']?([\w.-]+)")
COMMIT_RE = re.compile(r"\bgit(?:\.exe)?(?:\s+-[cC]\s+(?:\"[^\"\n]*\"|'[^'\n]*'|\S+)|\s+--?[\w-]+(?:=\S+)?)*\s+commit(?=\s|$)")
TRAILER_RE = re.compile(r"\bTasks?:[ \t]*([\w.-]+(?:,[ \t]*[\w.-]+)*)")


def _state() -> Path:
    return _agentio.state_dir("antigravity_stop")


def log(rec: dict) -> None:
    line = json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), **rec}, ensure_ascii=False)
    try:
        path = _state() / "decisions.jsonl"
        if path.is_file() and path.stat().st_size > LOG_MAX:
            os.replace(path, path.with_suffix(".old.jsonl"))
    except OSError:
        pass  # another process has it open; the next call tries again
    try:
        with path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError as exc:
        print(f"antigravity_stop: decision not logged ({type(exc).__name__}): {line[:600]}", file=sys.stderr)


def _arg(value) -> str:
    """A tool argument of the log: most are written as a JSON string inside the string."""
    text = value if isinstance(value, str) else ""
    if text.startswith('"'):
        try:
            text = json.loads(text)
        except ValueError:
            text = text.strip('"')
    return text if isinstance(text, str) else ""


def _when(stamp) -> float:
    """Unix time of a log row; now when the row has none."""
    try:
        return calendar.timegm(time.strptime(str(stamp)[:19], "%Y-%m-%dT%H:%M:%S"))
    except ValueError:
        return time.time()


def read_log(path: str) -> dict:
    """What the gate needs of the conversation's log: edited files, commit folders, (task or sprint id, folder its command
    names or "") oldest first, the text of the last answer, the operator's messages, whether the agent worked since the
    last of them, and whether subagents it started since have not reported yet."""
    out: dict = {"edits": [], "commits": [], "ids": [], "message": "", "inputs": [], "worked": False, "waits": False,
                 "rows": 0}
    spawned, reported, spawned_at = 0, set(), 0.0  # subagents since the operator's last message
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                row = json.loads(line)
            except ValueError:
                continue  # the row being written
            if not isinstance(row, dict):
                continue
            out["rows"] += 1
            if row.get("type") == "USER_INPUT":
                text = _request(row.get("content"))
                if not text.startswith(OWN_OPENING):  # should the client write a hold down as a message of the user
                    out["inputs"].append(text)
                    out["worked"], spawned, reported = False, 0, set()
            elif row.get("type") == "SYSTEM_MESSAGE":
                reported.update(CHILD_MESSAGE_RE.findall(str(row.get("content") or "")[:600]))
            if row.get("type") != "PLANNER_RESPONSE":
                continue
            calls = row.get("tool_calls") or []
            if not calls:
                out["message"] = str(row.get("content") or "")
            for call in calls if isinstance(calls, list) else []:
                args = call.get("args") if isinstance(call, dict) and isinstance(call.get("args"), dict) else {}
                name = call.get("name") if isinstance(call, dict) else ""
                if name in EDIT_TOOLS:
                    out["edits"] += [p for p in (_arg(args.get(k)) for k in PATH_ARGS) if p and Path(p).is_absolute()]
                    out["worked"] = True
                elif name == "invoke_subagent":
                    specs = args.get("Subagents")
                    try:
                        specs = json.loads(specs) if isinstance(specs, str) else specs
                    except ValueError:
                        specs = None
                    spawned += len(specs) if isinstance(specs, list) else 1
                    spawned_at = _when(row.get("created_at"))
                elif name == "run_command":
                    command = _arg(args.get("CommandLine"))
                    commits = bool(COMMIT_RE.search(command))  # a command that only reads the history is no work
                    ids = TASK_RE.findall(command) + SPRINT_RE.findall(command)
                    if commits:
                        ids += [i for found in TRAILER_RE.findall(command) for i in re.split(r",[ \t]*", found)]
                    if ids or commits:
                        out["worked"] = True
                        places = CD_RE.findall(command)
                        if commits:  # the folder of the commit itself, not of another git call beside it
                            places += [d for m in COMMIT_RE.finditer(command) for d in GIT_C_RE.findall(m.group())]
                        else:
                            places = LEDGER_PATH_RE.findall(command) or places
                        places = [close._msys_path(d) for d in places]
                        place = next((d for d in reversed(places) if Path(d).is_absolute()), "")
                        out["ids"] += [(i, place) for i in ids or [""]]
                        out["commits"] += [place] if commits and place else []
    out["waits"] = spawned > len(reported) and time.time() - spawned_at < CHILD_MAX_AGE_S
    return out


def _request(content) -> str:
    """The operator's words in a user message of the log or the payload."""
    text = str(content or "")
    inner = re.search(r"<USER_REQUEST>(.*?)</USER_REQUEST>", text, re.S)
    return (inner.group(1) if inner else text).strip()


def _let_go(inputs: list[str], worked: bool) -> str:
    """Why the operator's own messages let the turn end, or ''. A pause lasts over later remarks, until an order."""
    last = inputs[-1] if inputs else ""
    if _agentio._has_edit_cancellation(last) and not GO_ON_RE.search(NEGATED_RE.sub(" ", last)):  # "do not touch X, finish the sprint"
        return "no-edit order"
    for text in reversed(inputs):
        if PAUSE_RE.match(text):
            return "paused"
        if ORDER_RE.search(NEGATED_RE.sub(" ", text)) and not text.endswith("?"):
            break
    return "question" if last.endswith("?") and not worked else ""


def _child_runs(conversation: str) -> bool:
    for attempt in range(3):
        try:
            entries = agent_visibility.load()["agents"]
            break
        except OSError:  # Windows refuses a read while the file is being replaced
            if attempt == 2:
                raise
            time.sleep(0.05)
    now = time.time()
    return any(e.get("session") == conversation and not e.get("stop")
               and now - max(float(e.get("start") or 0), float(e.get("activity") or 0)) < CHILD_MAX_AGE_S
               for e in entries)


def _git(folder: str, args: list[str], deadline: float, problems: list[str]) -> str | None:
    """Output of a git call inside the time left; None when it failed. A call that could not run is a problem."""
    left = deadline - time.monotonic()
    if left <= 0.1:
        problems.append(f"out of time before git {args[0]} in {folder}")
        return None
    r = _agentio.run_git(["-C", folder, "-c", "core.quotepath=false", *args], timeout=min(left, 10))
    if r.returncode and not re.search("not a git repository|unknown revision|ambiguous argument", r.stderr):
        problems.append(f"git {args[0]} in {folder} failed ({r.returncode}): {r.stderr.strip()[:120]}")
    return r.stdout if r.returncode == 0 else None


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


def worked_sprints(facts: dict, homes: list[str], deadline: float,
                   problems: list[str]) -> tuple[list[tuple[Path, dict]], list[str], list[str]]:
    """([(project, sprint)], [edited repositories], [all worked repositories]): in each project the open sprint this
    conversation worked on, by the branch of a folder it edited or committed in, else by the last task or sprint id it gave
    to that project's ledger (the same id can exist in two projects, so an id counts only for the folder its command
    names, else for the folders the conversation runs in)."""
    ledgers: dict[str, tuple[Path, list[str], list[str]]] = {}  # file -> (file, branches, ids)
    repos: dict[str, bool] = {}
    worked = _folders(facts["edits"] + facts["commits"])
    named: dict[str, list[str]] = {}
    for i, place in facts["ids"]:
        for home in [place] if place and Path(place).is_dir() else homes:  # a removed work copy names nothing
            named.setdefault(home, []).append(i)
    rules_gate._push_deadline[:] = [deadline]  # the time left also bounds the git calls of find_ledger
    try:
        for folder in dict.fromkeys([*worked, *list(named)[-6:]]):
            if not folder or not Path(folder).is_dir():
                continue
            edited = folder in worked
            root = (_git(folder, ["rev-parse", "--show-toplevel"], deadline, problems) or "").strip()
            if not root:
                continue
            repos[root] = repos.get(root, False) or edited
            path, why = rules_gate.find_ledger(folder)
            if path is None:
                if why in (rules_gate.GIT_FAILED, rules_gate.MISSING_LEDGER):
                    problems.append(f"{folder}: {why}")
                continue
            entry = ledgers.setdefault(os.path.normcase(str(path)), (Path(path), [], []))
            branch = (_git(folder, ["rev-parse", "--abbrev-ref", "HEAD"], deadline, problems) or "").strip() if edited else ""
            if branch and branch != "HEAD":
                entry[1].append(branch)
            entry[2].extend(named.get(folder, []))
    finally:
        rules_gate._push_deadline.clear()
    found = []
    for path, branches, ids in ledgers.values():
        unclosed = [s for s in json.loads(path.read_text(encoding="utf-8"))["sprints"] if s.get("state") != "closed"]
        hit = next((s for b in branches for s in unclosed if s.get("branch") == b), None)
        if hit is None:
            owner = {i: s for s in unclosed for i in [s["id"], *(t["id"] for t in s.get("tasks", []))]}
            hit = next((owner[i] for i in reversed(ids) if i in owner), None)
        if hit:
            found.append((path.parent.parent, hit))
    return found, [r for r, edited in repos.items() if edited], list(repos)


def sprint_items(root: Path, sprint: dict) -> list[str]:
    tasks = sprint.get("tasks") or []
    left = close.open_tasks_of(sprint, set(), quiet=True)
    if left:
        titles = {str(t["id"]): str(t.get("title") or "")[:90] for t in tasks}
        listing = "; ".join(f"{i} [{s}] {titles.get(i, '')}".strip() for i, s in left)
        return [f"{root.name}, sprint {sprint['id']}: {len(tasks) - len(left)} of {len(tasks)} tasks closed, open: {listing}"]
    if tasks and not any(t.get("blocked") and t.get("state") not in close.OPEN_STATES_SKIP for t in tasks):
        return [f"{root.name}, sprint {sprint['id']}: all {len(tasks)} tasks are done, but the sprint is not merged and closed "
                "(regression, reviewers, GPT-PM APPROVE for the exact HEAD, push, PR, merge, installation, sprint-close)"]
    return []


def _limit(message: str, tasks_open: bool) -> int:
    """How often this turn may be held without progress. A blocker of an open task belongs into the ledger, but what only
    the operator can do, and a wait after the last task (GPT-PM or GitHub does not answer), can only be said in the message:
    such a turn is held once, so that the agent sees the whole list, and then believed."""
    said = BLOCKER_RE.findall(message)
    return 1 if said and (not tasks_open or said[-1].upper() == "OPERATOR") else MAX_HOLDS


def _hold(conversation: str, signature: str, inputs: list[str], limit: int) -> bool:
    """Count this hold; False when the turn has to be let go. Two Stop events of ONE conversation at the same moment can
    lose a count; the limits hold all the same."""
    now = time.time()
    order = f"{len(inputs)}:" + hashlib.sha256("".join(inputs[-1:]).encode("utf-8")).hexdigest()[:16]  # a new message counts anew
    path = _state() / ("count-" + hashlib.sha256(conversation.encode("utf-8")).hexdigest()[:24] + ".json")
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
        same, held = int(rec["same"]), [float(t) for t in rec["held"] if 0 <= now - float(t) < 3600]
    except (OSError, ValueError, KeyError, TypeError):
        rec, same, held = {}, 0, []
    same = same + 1 if rec.get("sig") == signature and rec.get("order") == order else 1
    go_on = same <= limit and len(held) < MAX_PER_HOUR
    held += [now] if go_on else []
    _agentio.atomic_write_text(path, json.dumps({"sig": signature, "same": same, "order": order, "held": held}))
    for old in _state().glob("count-*.json"):
        try:
            if now - old.stat().st_mtime > KEEP_S:
                old.unlink()
        except OSError:
            pass  # another process removes it
    return go_on


def _check(payload: dict) -> str | None:
    conversation = str(payload.get("conversationId") or "")
    if (not conversation or payload.get("hookEventName") != "Stop" or payload.get("terminationReason") != "NO_TOOL_CALL"
            or payload.get("error") or payload.get("fullyIdle") is not True
            or (payload.get("rootConversationId") or conversation) != conversation):
        return None
    if agent_visibility.child_entry(conversation):
        return None
    if _child_runs(conversation):
        log({"verdict": "let go", "why": "a subagent runs", "conversation": conversation})
        return None
    deadline = time.monotonic() + BUDGET_S
    facts = read_log(str(payload.get("transcriptPath") or ""))
    last = _request(payload.get("lastUserInput"))
    if last and not last.startswith(OWN_OPENING) and facts["inputs"][-1:] != [last]:
        facts["inputs"].append(last)  # not in the log yet
    why = "waits for a subagent" if facts["waits"] else _let_go(facts["inputs"], facts["worked"])
    if why:
        log({"verdict": "let go", "why": why, "conversation": conversation})
        return None
    problems: list[str] = [] if facts["rows"] else ["the log of the conversation has no readable row"]
    homes = [str(payload.get("cwd") or "")] if payload.get("cwd") else [str(p) for p in payload.get("workspacePaths") or []][:4]
    sprints, repos, all_repos = worked_sprints(facts, homes, deadline, problems)
    items = [item for root, sprint in sprints for item in sprint_items(root, sprint)]
    tasks_open = any(close.open_tasks_of(sprint, set(), quiet=True) for _, sprint in sprints)
    signature = list(items)
    if claim.CLAIM_RE.search(facts["message"]):
        phrases = claim.open_phrase_lines(facts["message"])
        items += [f"in your own message: «{line}»" for line in phrases]
        signature += ["phrases"] if phrases else []
        own = {os.path.normcase(os.path.normpath(p)) for p in facts["edits"]}  # not the changes of somebody else
        for repo in repos:
            status = _git(repo, ["status", "--porcelain", "-uno"], deadline, problems) or ""
            dirty = [d for d in (ln[3:].split(" -> ")[-1].strip().strip('"') for ln in status.splitlines())
                     if not claim.IGNORED_PATH_RE.search(d) and os.path.normcase(os.path.normpath(os.path.join(repo, d))) in own]
            if dirty:
                items.append(f"uncommitted changes in {Path(repo).name}: " + ", ".join(dirty[:5])
                             + (f" (+{len(dirty) - 5})" if len(dirty) > 5 else ""))
                signature.append(items[-1])
    if not items:
        log({"verdict": "incomplete" if problems else "pass", "conversation": conversation,
             **({"problems": problems[:6]} if problems else {})})
        return None
    for repo in all_repos[:4]:  # a new commit is progress
        signature.append((_git(repo, ["rev-parse", "HEAD"], deadline, problems) or "").strip())
    if not _hold(conversation, "|".join(signature), facts["inputs"], _limit(facts["message"], tasks_open)):
        log({"verdict": "released", "conversation": conversation, "items": items, "problems": problems[:6]})
        return None
    log({"verdict": "hold", "conversation": conversation, "items": items, "problems": problems[:6]})
    return (OWN_OPENING + " | ".join(items) + ".\n"
            "Правило оператора: не останавливайся, пока текущий спринт не слит в main/master по всем правилам. Прочитай "
            "`ledger.py status`, возьми следующую открытую задачу (проверь, что над ней не работает другая сессия) и "
            "продолжай сейчас. То, что правда нельзя сделать, отметь "
            "`ledger.py block <ID> --class OPERATOR|EXTERNAL|PROHIBITED --cause \"<проверенная причина>\"`; остальные пункты "
            "сделай или запиши в backlog проекта. Если все задачи готовы, а слияние ждёт внешний сервис или оператора, закончи "
            "строкой «Блокеры: EXTERNAL - <проверенная ошибка>» (или OPERATOR). Не пиши «Выполнимых задач не осталось», пока это не так.\n"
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
