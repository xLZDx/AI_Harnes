#!/usr/bin/env python3
"""The end of an Antigravity turn: a main conversation that works on a sprint goes on until the sprint is merged.

Antigravity calls its `Stop` hook when the agent wants to end the turn; the answer {"decision": "continue", "reason": ...}
sends it back to work with the reason as a message. hold_reason() gives that reason, or None to let the turn end.

Held: (1) the sprint this conversation worked on has an open task that is not validly blocked, or all its tasks are done and
the sprint is not closed; (2) the message says that nothing is left beside an open item of its own or an uncommitted change
of a tracked file that the conversation edited. The reason shows the whole sprint, because the agent often saw only its last step.
Never held: a subagent, a turn that failed or was cancelled, a turn with background commands or tasks still running (the
client says so with `fullyIdle` false), a pause or no-edit order, a conversation without work on an open sprint.
What the operator asked for decides, not what the conversation did earlier: an order to go on with the sprint or its tasks
holds for the sprint of the whole conversation; after any other message only work of this turn counts, and a turn without
such work (an explanation, a summary) ends. At most MAX_HOLDS holds without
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
# The operator's words are read clause by clause, by how a clause begins: "explain how to continue" is no order.
CLAUSE_RE = re.compile(r"[.!?;,:\n…—]+|\s+-\s+|\s+(?:и|а|но|затем|потом|and|then|but)\s+", re.IGNORECASE)
PLEASE_RE = re.compile(r",?[ \t]*\b(?:пожалуйста|please)\b[ \t]*,?", re.IGNORECASE)
_FILLER = (r"(?:(?:/[\w:-]+|надо|нужно|можно|ну|ок|ok|okay|так|теперь|тогда|сейчас|просто|сначала|немедленно|срочно|можешь|now|so|just|first|then|затем|потом|давай(?:те)?|let['’]?s|"
           r"you\s+can|(?:i\s+want|i['’]d\s+like)\s+you\s+to|for\s+now|на\s+сегодня|все|всё)\s+)*")
GO_ON_RE = re.compile(_FILLER + r"(?:продолжай(?:те)?|продолжи(?:те|ть)?|продолжать|(?<=давай )продолжим|(?<=давайте )продолжим|довед[иё]\w*|доделывай(?:те)?|работай(?:те)?|"
                      r"делай(?:те)?\s+(?:дальше|вс[её])|дальше|го|go|continue|resume|proceed|carry\s+on|go\s+on|keep\s+(?:going|working)|"
                      r"не\s+(?:останавливайся|прекращай)|(?:do\s+not|don['’]t|never)\s+stop)\b", re.IGNORECASE)
ORDER_RE = re.compile(_FILLER + r"(?:закончи(?:те|ть|м)?|заканчивай(?:те)?|доделай(?:те)?|доделать|заверш(?:и(?:те|ть)?|ай(?:те)?)|закро(?:й|йте|ем)|закрыть|"
                      r"сделай(?:те)?|делай(?:те)?|исправь(?:те)?|возьми(?:те)?|начни(?:те)?|начинай(?:те)?|запусти(?:те)?|добавь(?:те)?|реализуй(?:те)?|слей|"
                      r"установи|finish|complete|close|do(?!\s+not\b)|start|take|implement|fix|add|merge|ship)\b", re.IGNORECASE)
# A wish for a report is no order to go on ("сделай сводку по спринту"), and only these verbs stand above "change nothing".
SPRINT_VERB_RE = re.compile(_FILLER + r"(?:закон|заканч|додел|заверш|закр|возьм|начн|начин|реализ|слей|finish|complete|close|start|take|implement|merge|ship)\w*", re.IGNORECASE)
REPORT_RE = re.compile(r"сводк|отч[её]т|репорт|итог|обзор|список|статус|summar|report|overview|\blist\b|status", re.IGNORECASE)
REPORT_OBJECT_RE = re.compile(r"\s+(?:(?:the|a|an|this|sprint|task|short|final|status|open|открыт\w+|кратк\w+|этот|эту|итогов\w+)\s+){0,3}"
                              r"(?:сводк|отч[её]т|репорт|обзор|статус|список|итог|summar|report|overview|status\b|list\b)", re.IGNORECASE)
SPRINT_WORD_RE = re.compile(r"спринт|задач|вс[её]\b|sprint|\btasks?\b|\ball\b", re.IGNORECASE)
TASK_WORD_RE = re.compile(r"задач|\btasks?\b", re.IGNORECASE)
SPRINT_NAME_RE = re.compile(r"спринт|sprint", re.IGNORECASE)
LATER_RE = re.compile(r"(?:\s+[\w-]+){0,3}?\s+(?:завтра|позже|потом|tomorrow|later)\b", re.IGNORECASE)  # right after the verb
PAUSE_RE = re.compile(_FILLER + r"(?:(?:стоп|стой|пауза|остановись|остановитесь|останавливайся|остановиться|прекрати|подожди|хватит|достаточно|stop|pause|wait)"
                      r"(?:\s+(?:now|here|today|it|immediately|right\s+now|hook|хук|уже|пока|сейчас|немедленно|тут|здесь|на\s+(?:сегодня|этом)))*"
                      r"(?:\s+(?:after|once|when|until|till|before|for|at\s+(?:this|the\s+end)|после|когда|до|перед|working|work|all|everything|the\s+sprint|работ\w*|"
                      r"спринт)\b.*)?"
                      r"|останови(?:те)?\s+(?:работу|спринт|вс[её])\b.*|не\s+(?:надо\s+)?(?:продолжай|продолжать)\b.*|(?:do\s+not|don['’]t)\s+(?:continue|go\s+on)\b.*"
                      r"|не\s+работай(?:\s+(?:сейчас|сегодня|больше))?|(?:do\s+not|don['’]t)\s+work(?:\s+(?:now|today|any\s?more))?"
                      r"|не\s+(?:надо\s+)?(?:начинай|начинать|бери|брать|переходи|переходить)\b.*\b(?:следующ|друг)\w*\b.*|(?:do\s+not|don['’]t)\s+(?:start|take|move\s+on)\b.*\b(?:next|another|other)\b.*"
                      r"|(?:больше\s+)?ничего\s+(?:больше\s+)?не\s+делай\b.*|(?:do\s+not|don['’]t)\s+do\s+anything\b.*)\s*",
                      re.IGNORECASE | re.DOTALL)
NOT_NEXT_RE = re.compile(_FILLER + r"(?:не\s+(?:надо\s+)?(?:продолжай|продолжать|начинай|начинать|бери|брать|переходи|переходить)|(?:do\s+not|don['’]t)\s+(?:continue|go\s+on|start|take|move\s+on))\b.*\b(?:следующ\w*|друг\w*|next|another|other)\b", re.IGNORECASE | re.DOTALL)
TASK_COMMANDS = ("start", "verify", "review", "run-tests", "link-commit", "tokens", "block", "sprint-regression")
TRAILER_RE = re.compile(r"\bTasks?:[ \t]*([\w.-]+(?:,[ \t]*[\w.-]+)*)")
CHILD_MESSAGE_RE = re.compile(r"\[Message\] timestamp=\S+ sender=([0-9a-fA-F-]{8,64}) ")
BLOCKER_RE = re.compile(r"(?:Блокеры|Blockers)\s*:\W*(OPERATOR|EXTERNAL|PROHIBITED)\b\W*\w", re.IGNORECASE)
NO_WORK = "answered without sprint work"
OWN_OPENING = "Ход не закончен, работа осталась: "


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


def _joined(folder: str, target: str) -> str:
    """The folder a cd or `-C` leads to; "" when it is not known."""
    target = close._msys_path(target)
    if Path(target).is_absolute():
        return target
    return os.path.normpath(os.path.join(folder, target)) if folder else ""


def _ledger_ids(words: list[str]) -> list[str]:
    """The task or sprint ids a ledger command works on; words: what follows ledger.py."""
    if words[:1] == ["approve"]:
        return [w.split("=", 1)[1] if "=" in w else v for w, v in zip(words, [*words[1:], ""]) if w.split("=")[0] == "--sprint"]
    return [w for w in words[1:2] if not w.startswith("-")] if words and words[0] in TASK_COMMANDS else []


def _trailer_ids(message: str) -> list[str]:
    return [i for part in TRAILER_RE.findall(message) for i in re.split(r",[ \t]*", part)]


def _runs(words: list[str], here: str, depth: int) -> tuple[list[tuple[str, str, bool]], str]:
    """(work, folder afterwards) of one simple command."""
    while words and (rules_gate.VAR_ASSIGN_RE.fullmatch(words[0]) or rules_gate.base(words[0]) in rules_gate.WRAPPERS):
        words = words[1:] if "=" in words[0] else rules_gate.strip_wrapper(rules_gate.base(words[0]), words[1:])
    if len(words) > 2 and words[0].startswith("$") and words[1] == "=":  # PowerShell: $out = python ...
        words = words[2:]
    elif words and (told := re.match(r"\$[\w:]+=(.+)", words[0])):
        words = [told.group(1), *words[1:]]
    if not words:
        return [], here
    name = rules_gate.base(words[0])
    if name in rules_gate.CD_WORDS:
        targets = [w for w in words[1:] if not w.startswith("-") and w.lower() != "/d"]
        return [], _joined(here, targets[-1]) if targets else ""
    if name in rules_gate.SHELLS:
        k = next((k for k, w in enumerate(words) if k and re.fullmatch(r"-\w*c|-c\w*|//?[ck]", w, re.IGNORECASE)), 0)
        return (_work(" ".join(words[k + 1:]), here, depth + 1, "ps" if name in ("powershell", "pwsh", "cmd") else "bash") if k else []), here
    if name == "git":
        place, k = here, 1
        while k < len(words) and words[k].startswith("-"):
            if words[k] == "-C" and k + 1 < len(words):
                place = _joined(place, words[k + 1])
            k += 2 if words[k] in ("-C", "-c") else 1
        if words[k:k + 1] != ["commit"]:
            return [], here
        return [(i, place, True) for i in _trailer_ids(" ".join(words[k:])) or [""]], here
    k = 0
    if name in rules_gate.PY_BASES or rules_gate.PY_VERSIONED_RE.fullmatch(name):
        k = 1
        while k < len(words) and words[k].startswith("-"):
            k += 2 if words[k] in ("-X", "-W") else 1
    script = words[k].replace("\\", "/") if k < len(words) else ""
    if script.rsplit("/", 1)[-1] != "ledger.py":
        return [], here
    script = close._msys_path(script)
    place = str(Path(script).parent.parent) if Path(script).is_absolute() else here
    return [(i, place, False) for i in _ledger_ids(words[k + 1:])], here


def _work(command: str, here: str, depth: int, shell: str) -> list[tuple[str, str, bool]]:
    if "ledger.py" not in command and "commit" not in command:
        return []
    if depth > 3:
        raise ValueError("commands nested deeper than 3 levels")  # read_log records it
    text, inner = rules_gate.extract_subst(rules_gate.shell_text(command, shell))
    out: list[tuple[str, str, bool]] = []
    for segment in rules_gate.split_segments(text):
        part: list[str] = []
        for raw, word in [*zip(rules_gate.RAW_TOKEN_RE.findall(segment), rules_gate.tokenize(segment)), ("{", "{")]:
            brace = re.match(r"(?:[^\"'{]*\))?\{(?=[\w&$]|$)", raw)
            if raw == "}" or brace:  # a block: `if ($?) { git commit ... }`, also `{git` and `if($?){git`
                found, here = _runs(rules_gate.clean_tokens(rules_gate.strip_case(part)), here, depth)
                out += [w for w in found if w not in out]
                part, word = [], word[brace.end() if brace else 1:]
            if raw.endswith("}") and "{" not in raw:
                word = word.rstrip("}").rstrip("\"'")
            if word:
                part.append(rules_gate.literal(word))
    for text in inner:
        out += [w for w in _work(rules_gate.literal(text), here, depth + 1, shell) if w not in out]
    return out


def work_of(command: str) -> list[tuple[str, str, bool]]:
    """[(task or sprint id or "", folder or "", is a commit)] of what this command runs: ledger commands on a task and git
    commits. It is read as the gate reads it, so a command that is only quoted, printed or commented is no work."""
    if "ledger.py" not in command and "commit" not in command:
        return []
    command = rules_gate.own_marks(command)
    bash = os.name != "nt" or "'\\''" in command or not rules_gate.shell_text(command, "ps")  # written for bash
    out = _work(command, "", 0, "bash" if bash else "ps")
    commits = [w for w in out if w[2]]
    if len(commits) == 1 and not commits[0][0]:  # the message can stand in a here-document
        out.remove(commits[0])
        out += [(i, commits[0][1], True) for i in _trailer_ids(command) or [""]]
    return out


def read_log(path: str) -> dict:
    """What the gate needs of the conversation's log: edited files, commit folders, (task or sprint id, folder its command
    names or "") oldest first, the text of the last answer, the operator's messages, whether the agent worked since the
    last of them ("turn": where its work starts in edits, commits and ids), and whether subagents it started since have not
    reported yet."""
    out: dict = {"edits": [], "commits": [], "ids": [], "message": "", "inputs": [], "worked": False, "waits": False,
                 "rows": 0, "turn": (0, 0, 0), "unread": []}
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
                    out["turn"] = (len(out["edits"]), len(out["commits"]), len(out["ids"]))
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
                    try:
                        work = work_of(_arg(args.get("CommandLine")))
                    except Exception as exc:  # noqa: BLE001  one command that cannot be read must not switch the check off
                        out["unread"].append(f"a command of the conversation was not read ({type(exc).__name__}: {exc})"[:160])
                        continue
                    for i, place, commit in work:
                        out["worked"] = True
                        out["ids"].append((i, place))
                        out["commits"] += [place] if commit and place else []
    out["waits"] = spawned > len(reported) and time.time() - spawned_at < CHILD_MAX_AGE_S
    return out


def _request(content) -> str:
    """The operator's words in a user message of the log or the payload, each run of blanks as one: the patterns for these
    words would need quadratic time on long runs."""
    text = str(content or "")
    inner = re.search(r"<USER_REQUEST>(.*?)</USER_REQUEST>", text, re.S)
    return re.sub(r"\s+", lambda m: "\n" if "\n" in m.group() else " ", inner.group(1) if inner else text).strip()


def _clauses(text: str) -> list[str]:
    text = re.sub(r" {2,}", " ", PLEASE_RE.sub(" ", text))  # the patterns need quadratic time on a run of blanks
    return [c for c in (part.strip(" \t\"'()*_«»") for part in CLAUSE_RE.split(text)) if c]


def _sprint_work(clause: str) -> bool:
    if not SPRINT_WORD_RE.search(clause):
        return False
    verb = SPRINT_VERB_RE.match(clause)
    return not (REPORT_OBJECT_RE.match(clause, verb.end()) if verb else REPORT_RE.search(clause))


def orders(text: str) -> tuple[str, bool]:
    """(the last word of the operator's message: "order" to work, "pause" or "", is it an order to go on with the sprint or
    its tasks): "finish this and then stop" is a pause, "stop the server and continue" an order."""
    last, onward, sprint = "", False, False  # sprint: an order so far names the sprint itself
    for clause in _clauses(text):
        names_sprint = bool(SPRINT_NAME_RE.search(clause))
        # a ban on the next sprint says nothing about this one; a bare "the next one" means a sprint only after an order for one
        if NOT_NEXT_RE.match(clause) and (names_sprint or (last == "order" and sprint and not TASK_WORD_RE.search(clause))):
            continue  # "finish this sprint, do not go on to the next one": the order stands
        if PAUSE_RE.fullmatch(clause):
            last, onward = "pause", False
        elif not text.endswith("?") and (found := GO_ON_RE.match(clause) or ORDER_RE.match(clause)):
            if not LATER_RE.match(clause, found.end()):
                last, sprint = "order", sprint or names_sprint
                onward = onward or bool(GO_ON_RE.match(clause) or _sprint_work(clause))
    return last, onward


def _let_go(inputs: list[str], worked: bool) -> str:
    """Why the operator's own messages let the turn end, or ''. A pause lasts over later remarks, until an order."""
    if not inputs:
        return ""
    onward = orders(inputs[-1])[1]
    if _agentio._has_edit_cancellation(inputs[-1]) and not (onward and any(
            GO_ON_RE.match(c) or (SPRINT_VERB_RE.match(c) and _sprint_work(c)) for c in _clauses(inputs[-1]))):
        return "no-edit order"  # but: "do not touch X, finish the sprint"
    for text in reversed(inputs):
        word = orders(text)[0]
        if word:
            if word == "pause":
                return "paused"
            break
    return "" if worked or onward else NO_WORK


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


def _git(folder: str, args: list[str], deadline: float, problems: list[str], answer: str = "") -> str | None:
    """Output of a git call inside the time left; None when it failed. A failure is a problem, except the error text
    `answer`, which is an answer to this question ("not a git repository" when the question is which repository it is)."""
    left = deadline - time.monotonic()
    if left <= 0.1:
        problems.append(f"out of time before git {args[0]} in {folder}")
        return None
    r = _agentio.run_git(["-C", folder, "-c", "core.quotepath=false", *args], timeout=min(left, 10))
    if r.returncode and not (answer and answer in r.stderr):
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
            root = (_git(folder, ["rev-parse", "--show-toplevel"], deadline, problems, "not a git repository") or "").strip()
            if not root:
                if not rules_gate._no_repository_here(folder):  # a damaged repository answers with the same words
                    problems.append(f"{folder}: git does not open the repository that is there")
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
    if (payload.get("rootConversationId") or conversation) != conversation or agent_visibility.child_entry(conversation):
        return None  # a subagent
    if (not conversation or payload.get("hookEventName") != "Stop" or payload.get("terminationReason") != "NO_TOOL_CALL"
            or payload.get("error") or payload.get("fullyIdle") is not True):
        log({"verdict": "let go", "why": "no finished turn of a main conversation", "conversation": conversation,
             **{k: str(payload.get(k))[:80] for k in ("terminationReason", "fullyIdle", "error")}})
        return None
    if _child_runs(conversation):
        log({"verdict": "let go", "why": "a subagent runs", "conversation": conversation})
        return None
    deadline = time.monotonic() + BUDGET_S
    facts = read_log(str(payload.get("transcriptPath") or ""))
    last = _request(payload.get("lastUserInput"))
    if last and not last.startswith(OWN_OPENING) and facts["inputs"][-1:] != [last]:
        logged = "".join(facts["inputs"][-1:])
        facts["inputs"].append(last)
        short, long = sorted((logged, last), key=len)
        if len(short) < 40 or not long.startswith(short):  # not a copy cut short: a new message that is not in the log yet
            facts["worked"], facts["turn"] = False, (len(facts["edits"]), len(facts["commits"]), len(facts["ids"]))
    problems: list[str] = [] if facts["rows"] else ["the log of the conversation has no readable row"]
    problems += facts["unread"][:3]
    why = "waits for a subagent" if facts["waits"] else _let_go(facts["inputs"], facts["worked"])
    if why:
        blind = why == NO_WORK and problems  # whether there was work could not be seen
        log({"verdict": "incomplete" if blind else "let go", "why": why, "conversation": conversation,
             **({"problems": problems} if problems else {})})
        return None
    if facts["inputs"] and not orders(facts["inputs"][-1])[1]:  # not asked to go on with the sprint: this turn's work counts
        for key, start in zip(("edits", "commits", "ids"), facts["turn"]):
            facts[key] = facts[key][start:]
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
