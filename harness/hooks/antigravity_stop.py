#!/usr/bin/env python3
"""The end of an Antigravity turn: after a plain order to go on, the agent works until its sprint is merged and closed.

Antigravity calls its `Stop` hook when the agent wants to end the turn; the answer {"decision": "continue", "reason": ...}
sends it back to work with the reason as a message. hold_reason() gives that reason, or None to let the turn end.

The operator's words are not interpreted. The last message is an order only when EVERY word of it is in a short list
("продолжай", "доведи B255 и B270 до слияния и установки"); one unknown word, a question mark or a bare number lets the
turn end. So a ban, a stop or a limit can never be missed; the price is that an order in other words is not enforced.

After such an order a turn is held when (1) the sprint of this conversation has an open task that is not validly blocked,
or all its tasks are done and it is not closed, or (2) the message says that nothing is left beside an open item of its own.
The sprint: in each project of the workspace or of an edited file, every open one that the order names, else the one whose
branch is checked out there, else the one named last in a ledger or commit command of the conversation, else the only one.
Never held: a subagent, a failed or cancelled turn, background work (`fullyIdle` false), a subagent that still runs.
At most MAX_HOLDS holds without progress since the operator's message (one, when the message names a blocker that the
ledger cannot hold) and MAX_PER_HOUR in any hour. An error lets the turn end and is logged; a check that could not be
completed is logged as "incomplete", never as "pass".
Kill switch HARNESS_ANTIGRAVITY_STOP=off. Decisions: state folder antigravity_stop, one count file per conversation.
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

MAX_HOLDS = 3  # in a row without progress
MAX_PER_HOUR = 10  # whatever changed
BUDGET_S = 20.0  # for the git calls; the client stops the hook after 45 s
KEEP_S = 7 * 24 * 3600  # count files of older conversations are removed
LOG_MAX = 1024 * 1024
CHILD_MAX_AGE_S = 30 * 60  # a subagent without a recorded end is taken for running this long
MAX_FOLDERS = 12  # each costs git calls
EDIT_TOOLS = ("write_file", "edit_file", "write_to_file", "replace_file_content", "multi_replace_file_content")
PATH_ARGS = ("Path", "TargetFile", "AbsolutePath")

GO_ON = frozenset("продолжай продолжайте продолжи продолжить продолжать доведи доводи го continue proceed resume go".split())
# No word here can forbid, stop, limit or narrow the work, alone or together with the others; so no verb of a single step
# ("fix it", "слей") and no "всё", "это", "задачу". Add a word only if that stays true.
NEUTRAL = frozenset(
    "и по порядку плану дальше пожалуйста автономно работу работать над спринт спринта спринту спринты спринтам "
    "следующие следущие текущий and on the sprint please working autonomously".split())
# "до" and "to" name the end of the work. Only the end of the sprint is no limit, and nothing may follow it that narrows it
# ("до завтра", "до B255", "до конца задачи").
END_RE = re.compile(r"\b(?:до (?:самого )?(?:слияния|установки|конца|закрытия)(?: и (?:слияния|установки|закрытия))?"
                    r"|to (?:the )?(?:merge|end|installation)(?: and (?:merge|installation))?)(?= ?(?:$|[.,!;]|спринта\b))",
                    re.IGNORECASE)
# An id counts only beside the merge or installation, which only the whole sprint has, or after the word sprint: "доведи B255"
# and "доведи B255 до конца" may mean one task of several.
# The id of a task (S12-T1, HK-STOP-1) never counts: it narrows the order.
ID_RE = re.compile(r"R?B\d+|S\d+|HK(?:-[A-Z][A-Z0-9]*)+")  # B255, S12, HK-STOP
SPRINT_ID_RE = re.compile(rf"\b(?:[Сс]принт|[Ss]print) (?:{ID_RE.pattern})(?=[ .,!;]|$)")
FLOW_RE = re.compile(r"^/?harness-flow(?= )")  # the one skill that means "go on with the sprint"
MAX_ORDER = 200  # characters; a longer message says more than "go on"

CHILD_MESSAGE_RE = re.compile(r"\[Message\] timestamp=\S+ sender=([0-9a-fA-F-]{8,64}) ")
BLOCKER_RE = re.compile(r"(?:Блокеры|Blockers)\s*:\W*(OPERATOR|EXTERNAL|PROHIBITED)\b\W*\w", re.IGNORECASE)
OWN_OPENING = "Ход не закончен, работа осталась: "


def is_order(text: str) -> bool:
    """Is the whole message a plain order to go on with the work?"""
    if len(text) > MAX_ORDER or "?" in text:
        return False
    text = FLOW_RE.sub("", re.sub(r"\s+", " ", text.strip()))
    rest = END_RE.sub(" ", text)
    ids = any(re.search(r"слияни|установк|merge|installation", end, re.IGNORECASE) for end in END_RE.findall(text))
    words = [w for w in re.split(r"[\s,.!;:()\\]+", SPRINT_ID_RE.sub(" ", rest)) if w]
    return any(w.lower() in GO_ON for w in words) and all(
        w.lower() in GO_ON or w.lower() in NEUTRAL or (ids and ID_RE.fullmatch(w)) for w in words)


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
        with (_state() / "decisions.jsonl").open("a", encoding="utf-8", errors="backslashreplace") as fh:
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


def _request(content) -> str:
    """The operator's words in a user message of the log or the payload."""
    text = str(content or "")
    inner = re.search(r"<USER_REQUEST>(.*?)</USER_REQUEST>", text, re.S)
    return (inner.group(1) if inner else text).strip()


def _started(args: dict) -> int:
    """How many subagents one invoke_subagent call starts."""
    specs = args.get("Subagents")
    try:
        specs = json.loads(specs) if isinstance(specs, str) else specs
    except ValueError:
        specs = None
    return len(specs) if isinstance(specs, list) else 1


def _when(stamp) -> float:
    """Unix time of a log row; now when the row has none."""
    try:
        return calendar.timegm(time.strptime(str(stamp)[:19], "%Y-%m-%dT%H:%M:%S"))
    except ValueError:
        return time.time()


def read_log(path: str) -> dict:
    """Of the conversation's log: edited files and ledger or commit commands (oldest first), the last answer, the
    operator's messages, whether it waits for subagents (the last thing it did was to start one, or not all subagents that
    one call started together have reported; the agent registry cannot follow those), and the number of lines that could
    not be read, without the last one, which may be the row being written (-1: no line was readable)."""
    out: dict = {"edits": [], "commands": [], "message": "", "inputs": [], "waits": False, "unread": 0}
    bad, rows = False, 0
    batch, batch_at, reported = 0, 0.0, set()  # the last call that started several subagents
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            out["unread"] += bad
            try:
                row = json.loads(line) if line.strip() else {}
            except ValueError:
                row = None
            bad = not isinstance(row, dict)
            if bad:
                continue
            rows += bool(row)
            kind = row.get("type")
            if kind == "USER_INPUT":
                out["message"] = ""  # the answer before it is not the one of this turn
                text = _request(row.get("content"))
                if not text.startswith(OWN_OPENING):  # should the client write a hold down as a message of the user
                    out["inputs"].append(text)
            if kind == "SYSTEM_MESSAGE":
                reported.update(CHILD_MESSAGE_RE.findall(str(row.get("content") or "")[:600]))
            if row.get("status") == "ERROR" and out["waits"]:
                batch = 0
            if kind in ("USER_INPUT", "SYSTEM_MESSAGE") or row.get("status") == "ERROR":  # a report, or the start failed
                out["waits"] = False
            if kind != "PLANNER_RESPONSE":
                continue
            calls = row.get("tool_calls") or []
            if not calls:
                out["message"] = str(row.get("content") or "")
            for call in calls if isinstance(calls, list) else []:
                if not isinstance(call, dict):
                    continue
                args = call.get("args") if isinstance(call.get("args"), dict) else {}
                out["waits"] = call.get("name") == "invoke_subagent"
                if out["waits"] and _started(args) > 1:
                    batch, batch_at, reported = _started(args), _when(row.get("created_at")), set()
                if call.get("name") in EDIT_TOOLS:
                    out["edits"] += [p for p in (_arg(args.get(k)) for k in PATH_ARGS) if p and Path(p).is_absolute()]
                elif call.get("name") == "run_command":
                    command = _arg(args.get("CommandLine"))
                    if "ledger.py" in command or "commit" in command:
                        out["commands"].append(command)
    out["waits"] = out["waits"] or (batch > len(reported) and time.time() - batch_at < CHILD_MAX_AGE_S)
    if not rows:
        out["unread"] = -1
    return out


def _last_request(payload: dict, inputs: list[str]) -> str:
    """The operator's last message. The payload can be ahead of the log, or hold a copy that was cut short: of two messages
    that begin alike the one that is no order counts."""
    logged, sent = "".join(inputs[-1:]), _request(payload.get("lastUserInput"))
    if not sent or sent.startswith(OWN_OPENING) or (logged.startswith(sent) and not is_order(logged)):
        return logged
    return sent


def _retried(read):
    """read(), tried again for a moment: Windows refuses a read while the file is being replaced."""
    for attempt in range(3):
        try:
            return read()
        except FileNotFoundError:
            raise
        except OSError:
            if attempt == 2:
                raise
            time.sleep(0.05)


def _child_runs(conversation: str) -> bool:
    entries = _retried(agent_visibility.load)["agents"]
    now = time.time()
    return any(e.get("session") == conversation and not e.get("stop")
               and now - max(float(e.get("start") or 0), float(e.get("activity") or 0)) < CHILD_MAX_AGE_S
               for e in entries)


def _folders(edits: list[str], homes: list[str], deadline: float, problems: list[str]) -> list[str]:
    """Existing folders of the edited files, the latest first, then those of the workspace; each once. The order decides
    between two checked-out branches: the agent works where it edits. Each kind has its own limit, so neither hides the other."""
    out: dict[str, None] = {}
    for group in ([str(Path(e).parent) for e in reversed(edits)], homes):
        limit = len(out) + MAX_FOLDERS
        for p in dict.fromkeys(group):
            if len(out) >= limit or time.monotonic() > deadline:
                problems.append(f"only {len(out)} folders of the edited files and of the workspace were checked")
                break
            try:
                d = Path(p)
                while not d.is_dir() and d.parent != d:
                    d = d.parent
                if d.is_absolute() and d.parent != d:
                    out.setdefault(str(d))
                if group is homes and str(d) != str(Path(p)):
                    problems.append(f"{p}: the folder of the workspace does not exist")
            except OSError as exc:  # no access, or an unreachable share
                problems.append(f"{p}: {type(exc).__name__}")
    if not out:
        problems.append("no folder of the workspace or of an edited file is known")
    return list(out)


def _git(folder: str, args: list[str], problems: list[str]) -> str:
    r = rules_gate._git(args, cwd=folder)
    if r.returncode:
        problems.append(f"git {args[0]} in {folder} failed ({r.returncode}): {r.stderr.strip()[:120]}")
        return ""
    return r.stdout.strip()


def _named(sprints: list[dict], text: str) -> list[dict]:
    """The sprints whose own id or task id stands in the text, in the order of the text, each once."""
    owner = {str(i): s for s in sprints
             for i in [s.get("id"), *(t.get("id") for t in s.get("tasks") or [] if isinstance(t, dict))] if i}
    found = [owner[w] for w in (word.rstrip(".") for word in re.findall(r"[\w.-]+", text)) if w in owner]
    return [s for k, s in enumerate(found) if s not in found[:k]]


def _sprint_here(name: str, unclosed: list[dict], branches: list[str], commands: list[str], problems: list[str]) -> list[dict]:
    """The one open sprint of a ledger that the conversation works on when the order names none; see the module text."""
    hit = next(([s] for b in branches for s in unclosed if s.get("branch") == b), None)
    for command in reversed(commands):
        for word in reversed(re.findall(r"[\w.-]+", command)):
            hit = hit or _named(unclosed, word)
    hit = hit or (unclosed if len(unclosed) == 1 else [])
    if unclosed and not hit:
        problems.append(f"{name}: {len(unclosed)} open sprints, none is known to be of this conversation")
    return hit


def _head(folder: str, sprint: dict) -> str:
    """The last commit of the sprint's own branch; "" when it is not known, which is no progress."""
    branch = str(sprint.get("branch") or "")
    r = rules_gate._git(["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], cwd=folder) if branch else None
    return r.stdout.strip() if r and r.returncode == 0 else ""


def find_sprints(facts: dict, request: str, homes: list[str], deadline: float, problems: list[str],
                 broken: list[str]) -> list[tuple[Path, dict, str]]:
    """[(project, a sprint of this conversation, HEAD of its branch)], sorted, so that the order of the edits does not look
    like progress. broken: the ledgers that are damaged; one of them does not keep the others from being checked."""
    ledgers: dict[str, tuple[Path, str, list[str]]] = {}  # file -> (file, a folder of the repository, checked-out branches)
    for folder in _folders(facts["edits"], homes, deadline, problems):
        try:
            path, why = rules_gate.find_ledger(folder)
        except OSError as exc:  # its harness folders cannot be inspected
            path, why = None, ""
            problems.append(f"{folder}: {type(exc).__name__}")
        if path is None:
            if why in (rules_gate.GIT_FAILED, rules_gate.MISSING_LEDGER):
                problems.append(f"{folder}: {why}")
            continue
        branches = ledgers.setdefault(os.path.normcase(str(path)), (Path(path), folder, []))[2]
        branches.append(_git(folder, ["rev-parse", "--abbrev-ref", "HEAD"], problems))
    read = []
    for path, folder, branches in ledgers.values():
        try:
            sprints = json.loads(_retried(lambda: path.read_text(encoding="utf-8")))["sprints"]
            unclosed = [s for s in sprints if s.get("state") != "closed"]
            for sprint in unclosed:
                _ = [sprint["id"], *(t["id"] for t in sprint.get("tasks") or [])]  # KeyError: an open sprint is damaged
                sprint_item(path.parent.parent, sprint)  # a sprint that cannot be shown is a damaged one too
            read.append((path.parent.parent, folder, branches, unclosed, _named(sprints, request)))
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            broken.append(f"{path}: {type(exc).__name__}: {exc}"[:200])
    # An order that names a sprint is none for another one, neither the next one nor that of another project.
    by_name = any(named for *_, named in read)
    found = []
    for root, folder, branches, unclosed, named in read:
        hits = ([s for s in named if s in unclosed] if by_name
                else _sprint_here(root.name, unclosed, [b for b in branches if b], facts["commands"], problems))
        found += [(root, hit, _head(folder, hit)) for hit in hits]
    return sorted(found, key=lambda f: (str(f[0]), str(f[1]["id"])))


def _is_open(task: dict) -> bool:
    """Neither done nor validly blocked or disposed of: the contract of the push gate and session_close_gate."""
    if _agentio.valid_disposition(task):
        return False
    if task.get("state") in _agentio.DISPOSITION_STATES:
        return True  # without a recorded reason
    return task.get("state") != "done" and not _agentio.valid_blocked_marker(task.get("blocked"))


def sprint_item(root: Path, sprint: dict) -> str:
    """What is left of the sprint, the whole of it, because the agent often saw only its last step; "" when it can only wait."""
    tasks = sprint.get("tasks") or []
    left = [t for t in tasks if _is_open(t)]
    if left:
        listing = "; ".join(f"{t['id']} [{t.get('state')}] {str(t.get('title') or '')[:90]}".strip() for t in left)
        return f"{root.name}, sprint {sprint['id']}: {len(tasks) - len(left)} of {len(tasks)} tasks closed, open: {listing}"
    if any(t.get("state") != "done" and not _agentio.valid_disposition(t) for t in tasks) or not tasks:
        return ""  # a blocked task is left, or the sprint is empty
    return (f"{root.name}, sprint {sprint['id']}: all {len(tasks)} tasks are done, but the sprint is not merged and closed "
            "(regression, reviewers, GPT-PM APPROVE for the exact HEAD, push, PR, merge, installation, sprint-close)")


def _limit(message: str, tasks_open: bool) -> int:
    """How often this turn may be held without progress. What only the operator can do, and a wait after the last task
    (GPT-PM or GitHub does not answer), can only be said in the message: such a turn is held once, so that the agent sees
    the whole list, and then believed. Any other blocker of an open task belongs into the ledger."""
    said = BLOCKER_RE.findall(message)
    return 1 if said and (not tasks_open or said[-1].upper() == "OPERATOR") else MAX_HOLDS


def _hold(conversation: str, signature: str, heads: str, order: str, limit: int) -> bool:
    """Count this hold; False when the turn has to be let go. heads: the commits, "" when git did not tell them, which is no
    progress. Two Stop events of ONE conversation at the same moment can
    lose a count; the limits hold all the same."""
    now = time.time()
    path = _state() / ("count-" + hashlib.sha256(conversation.encode("utf-8")).hexdigest()[:24] + ".json")
    try:  # a file that is there and cannot be read is an error, which ends the turn: without the count nothing would end it
        rec = json.loads(_retried(lambda: path.read_text(encoding="utf-8")))
        same, held = int(rec["same"]), [float(t) for t in rec["held"] if 0 <= now - float(t) < 3600]
    except (FileNotFoundError, ValueError, KeyError, TypeError) as exc:  # none yet, or damaged: written anew below
        if not isinstance(exc, FileNotFoundError):
            log({"verdict": "count damaged", "conversation": conversation, "why": type(exc).__name__})
        rec, same, held = {}, 0, []
    heads = heads or str(rec.get("heads") or "")
    same = same + 1 if (rec.get("sig"), rec.get("order")) == (signature, order) and rec.get("heads") in (heads, "") else 1
    go_on = same <= limit and len(held) < MAX_PER_HOUR
    held += [now] if go_on else []
    _agentio.atomic_write_text(path, json.dumps({"sig": signature, "heads": heads, "same": same, "order": order, "held": held}))
    for old in _state().glob("count-*.json"):
        try:
            if now - old.stat().st_mtime > KEEP_S:
                old.unlink()
        except OSError:
            pass  # another process removes it
    return go_on


def _check(payload: dict) -> str | None:
    conversation = str(payload.get("conversationId") or "")

    def let_go(why: str, verdict: str = "let go", **more) -> None:
        log({"verdict": verdict, "why": why, "conversation": conversation, **more})

    if (payload.get("rootConversationId") or conversation) != conversation or agent_visibility.child_entry(conversation):
        return None  # a subagent
    if (not conversation or payload.get("hookEventName") != "Stop" or payload.get("terminationReason") != "NO_TOOL_CALL"
            or payload.get("error") or payload.get("fullyIdle") is not True):
        return let_go("no finished turn of a main conversation",
                      **{k: str(payload.get(k))[:80] for k in ("terminationReason", "fullyIdle", "error")})
    facts = read_log(str(payload.get("transcriptPath") or ""))
    request = _last_request(payload, facts["inputs"])
    if not request:
        return let_go("the operator's last message was not found", "incomplete")
    if facts["unread"] and not payload.get("lastUserInput"):  # a later message can stand in the line that was not read
        return let_go("the operator's last message is not certain", "incomplete")
    if not is_order(request):
        return let_go("the last message is no plain order to go on")
    if facts["waits"] or _child_runs(conversation):
        return let_go("a subagent runs")
    homes = [str(p) for p in [payload.get("cwd"), *(payload.get("workspacePaths") or [])] if p]
    problems = ["the conversation log has no readable line" if facts["unread"] < 0
                else f"{facts['unread']} lines of the conversation log were not read"] if facts["unread"] else []
    broken: list[str] = []
    deadline = time.monotonic() + BUDGET_S
    rules_gate._push_deadline[:] = [deadline]  # bounds every git call below
    try:
        sprints = find_sprints(facts, request, homes, deadline, problems, broken)
    finally:
        rules_gate._push_deadline.clear()
    items = [(item, head) for root, sprint, head in sprints if (item := sprint_item(root, sprint))]
    texts = [item for item, _ in items]
    signature = list(texts)  # a task state is progress, and so is a new commit
    heads = "|".join(head for _, head in items) if all(head for _, head in items) else ""
    if claim.CLAIM_RE.search(facts["message"]):
        said = re.sub(r"не\s+осталось", "", claim.CLAIM_RE.sub("", facts["message"]), flags=re.IGNORECASE)
        phrases = claim.open_phrase_lines(said)
        texts += [f"in your own message: «{line}»" for line in phrases[:10]]
        signature = signature or ["phrases"]  # other words of the agent are no progress
    if not texts:
        return let_go("nothing open was found", "error" if broken else "incomplete" if problems else "pass",
                      problems=(broken + problems)[:6])
    order = f"{len(facts['inputs'])}:{hashlib.sha256(request.encode('utf-8')).hexdigest()[:16]}"  # a new message counts anew
    tasks_open = any(_is_open(t) for _, sprint, _ in sprints for t in sprint.get("tasks") or [])
    if not _hold(conversation, "|".join(signature), heads, order, _limit(facts["message"], tasks_open)):
        return let_go("held often enough", "released", items=texts, problems=(broken + problems)[:6])
    log({"verdict": "hold", "conversation": conversation, "items": texts, "problems": (broken + problems)[:6]})
    return (OWN_OPENING + " | ".join(texts) + ".\n"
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
