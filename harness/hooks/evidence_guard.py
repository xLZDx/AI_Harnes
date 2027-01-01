#!/usr/bin/env python3
"""Evidence guard (HK-EVIDENCE, docs/DESIGN_EVIDENCE_PROTECTION.md): PreToolUse on the file tools and the shell tool
of Claude Code and Codex. It denies writes to the files that later count as evidence or that switch the checks on: the
ledger, the agent run history, the PM Bridge log and registry, the review receipts, client hook settings and installed
hooks, a repository's git hooks, git config and .harness-tools. Reading them is allowed, and so is running ledger.py,
the installers and the report builder.

It stops mistakes and casual edits, not a boundary: a script the agent writes and runs, a shell form this parser does
not know, or a tool outside the matchers can still write these files.

HARNESS_EVIDENCE_GUARD=off switches it off (the operator's switch). Fails open on any internal error, logged to
<state>/evidence_guard/guard.log.
"""
from __future__ import annotations

import fnmatch
import functools
import json
import os
import re
import sys
import tempfile
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

SWITCH = "HARNESS_EVIDENCE_GUARD"
MAX_DEPTH = 3
# Limits of the scan below a removed or moved folder (docs/DESIGN_EVIDENCE_PROTECTION.md): a repository up to SCAN_DEPTH
# levels down is found; SCAN_ENTRIES directory entries are read per call. Past either limit the call is allowed and
# logged. Both are read at call time.
SCAN_DEPTH = 5
SCAN_ENTRIES = 20000

# who may change a protected file, by category
ALLOWED = {
    "ledger": "Only ledger.py may change it (python .harness-tools/ledger.py).",
    "installed": "Only the installer may change installed hooks and harness tools (tools/build.py --install-project, "
                 "tools/install_claude.py, tools/install_codex.py).",
    "settings": "Only the operator can change it; there is no allowed command for the agent.",
    "history": "Only the agent lifecycle hooks write the agent run history.",
    "pm-log": "Only the PM Bridge daemon writes this file.",
    "receipts": "Only the PM Bridge review CLI writes the review receipts.",
    "hookspath": "Only the operator can change or unset core.hooksPath; the one allowed value is the main checkout's "
                 ".harness-tools/githooks.",
    "nested": "Shell commands nested this deep are not analysed; write the inner command directly.",
}

# protected in any repository: (components, is_dir, category)
REPO_PATTERNS = (
    ((".harness", "ledger.json"), False, "ledger"),
    ((".claude", "settings.json"), False, "settings"),
    ((".claude", "settings.local.json"), False, "settings"),
    ((".codex", "hooks.json"), False, "settings"),
    ((".git", "config"), False, "settings"),
    ((".git", "hooks"), True, "installed"),
    ((".harness-tools",), True, "installed"),
)
# The PM Bridge log and registry by name, so that a write to them is refused when no setting names the checkout. Only
# the files themselves: as REPO_PATTERNS they would also refuse folders that merely look like a checkout.
PM_FILES = (
    (("pm-bridge", "state", "messages.jsonl"), "pm-log"),
    (("pm-bridge", "config", "projects.json"), "settings"),
)
# names distinctive enough to deny when only the file name is left after an unresolved variable
LONE_TAILS = {"ledger.json": "ledger", "settings.json": "settings", "settings.local.json": "settings",
              "hooks.json": "settings", "receipts.jsonl": "receipts", "messages.jsonl": "pm-log",
              ".harness-tools": "installed"}

SHELL_NAMES = {"bash", "sh", "zsh", "dash", "pwsh", "powershell", "cmd"}
CD_NAMES = {"cd", "pushd", "set-location", "sl", "chdir"}
DELETE = {"rm", "del", "erase", "rmdir", "rd", "remove-item", "ri", "unlink", "shred"}
MOVE = {"mv", "move", "move-item", "mi"}
RENAME = {"ren", "rename-item", "rni"}
COPY = {"cp", "copy", "copy-item", "cpi", "xcopy", "robocopy", "install", "rsync", "scp"}
WRITE_ALL = {"tee", "touch", "truncate", "chmod", "chown", "attrib", "icacls", "takeown", "set-acl"}
WRITE_FIRST = {"set-content", "sc", "add-content", "ac", "clear-content", "clc", "out-file", "tee-object", "new-item",
               "ni", "set-item", "set-itemproperty", "export-csv", "export-clixml"}
# PowerShell parameters whose value is not a path that gets written
PS_DATA_PARAMS = {"-value", "-encoding", "-inputobject", "-include", "-exclude", "-filter", "-itemtype",
                  "-erroraction", "-delimiter", "-width"}
OUTPUT_FLAGS = {"sort": {"-o", "--output"}, "curl": {"-o", "--output"}, "wget": {"-o", "--output-document"},
                "invoke-webrequest": {"-outfile"}, "iwr": {"-outfile"}, "invoke-restmethod": {"-outfile"},
                "irm": {"-outfile"}, "unzip": {"-d"},
                "expand-archive": {"-destinationpath"}}
UNRESOLVED_RE = re.compile(r"[$`]|%[^%/]+%")
WILD_RE = re.compile(r"[*?\[]")
ICACLS_WRITE_RE = re.compile(r"/(grant|deny|remove|setowner|reset|inheritance|setintegritylevel|restore|substitute)", re.I)
PS_ASSIGN_RE = re.compile(r"^(?:[\s({]*(?:\[[\w.\[\]]+\]\s*)?\$\{?[\w:.]+\}?\s*[-+*/]?=)+\s*")


def log_error(where: str) -> None:
    log({"verdict": "hook-error", "where": where, "traceback": traceback.format_exc()[-1500:]})


def log(rec: dict) -> None:
    try:
        import _agentio
        d = _agentio.state_dir("evidence_guard")
        with (d / "guard.log").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), **rec}, ensure_ascii=False) + "\n")
    except Exception:
        pass


# ---- paths -------------------------------------------------------------------------------------------------------

def _norm(path: str) -> str:
    s = path.replace("\\", "/")
    if os.name == "nt":
        s = s.lower()
    return s.rstrip("/")


def _expand(token: str, cwd: str) -> str:
    """The absolute, lexically normalised path a token names; variables that cannot be expanded stay as they are."""
    from rules_gate import msys_path
    home = os.path.expanduser("~").replace("\\", "/")

    def var(m):
        name = next(g for g in m.groups() if g)
        if name.upper() == "PWD":
            return str(cwd).replace("\\", "/")
        if name in os.environ:
            return os.environ[name].replace("\\", "/")
        return home if name.upper() in ("HOME", "USERPROFILE") else m.group(0)

    t = token.strip().strip("\"'")
    t = re.sub(r"\$\{env:(\w+)\}|\$env:(\w+)|\$\{(\w+)\}|\$(\w+)|%(\w+)%", var, t, flags=re.I)
    t = t.replace("\\", "/")
    if t.startswith("//?/"):
        t = t[4:]
    if t == "~" or t.startswith("~/"):
        t = home + t[1:]
    if os.name == "nt":
        t = msys_path(t)
    if not os.path.isabs(t):
        t = os.path.join(str(cwd), t)
    return os.path.normpath(t)


def _cd(target: str, cur: str) -> str:
    from rules_gate import resolve_dir
    t = target.strip().strip("\"'")
    if os.name != "nt" and t.startswith("/"):  # resolve_dir reads /d/x as a Git Bash drive
        return os.path.normpath(t)
    return resolve_dir(target, cur)


def _unresolved_at(parts: list[str]) -> int:
    """Index of the last part that still holds a variable; an existing folder whose name has a `$` is not one. -1: none."""
    for i in range(len(parts) - 1, -1, -1):
        if UNRESOLVED_RE.search(parts[i]) and (parts[i].startswith("//") or not os.path.exists("/".join(parts[:i + 1]))):
            return i
    return -1


def _forms(path: str) -> list[str]:
    """The lexical path and the path with links resolved (a wildcard or variable tail is kept as written)."""
    parts = path.replace("\\", "/").split("/")
    cut = next((i for i, p in enumerate(parts) if WILD_RE.search(p) or
                UNRESOLVED_RE.search(p) and not os.path.exists("/".join(parts[:i + 1]))), len(parts))
    out = [_norm(path)]
    if cut and not out[0].startswith("//"):  # resolving a UNC path goes to the network
        head = "/".join(parts[:cut])
        if head.endswith(":"):
            head += "/"
        try:
            real = "/".join([os.path.realpath(head or "/").replace("\\", "/").rstrip("/"), *parts[cut:]])
            if _norm(real) not in out:
                out.append(_norm(real))
        except (OSError, ValueError):
            pass
    return out


@functools.lru_cache(maxsize=None)
def _temp_roots() -> tuple[str, ...]:
    roots = []
    for x in (tempfile.gettempdir(), os.environ.get("TEMP"), os.environ.get("TMP")):
        if x and os.path.isabs(x) and len(Path(x).parts) > 1:
            roots.extend(_forms(os.path.normpath(x)))
    return tuple(roots)


def _own_roots(cwd: str) -> tuple[str, ...]:
    """The repository that holds the session's folder, looked up only below the temporary folders."""
    here = os.path.abspath(cwd)
    while _temp_exempt(_norm(here) + "/x"):
        if any(os.path.exists(os.path.join(here, m)) for m in (".git", ".harness")):
            return tuple(_forms(here))
        here = os.path.dirname(here)
    return ()


def _temp_exempt(form: str, own: tuple[str, ...] = ()) -> bool:
    """Repositories under the system temporary folder are test fixtures. Scratch worktrees and the session's own
    repository are never exempt."""
    if "scratch_worktrees" in form.split("/") or any(form.startswith(root + "/") for root in own):
        return False
    return any(form.startswith(root + "/") for root in _temp_roots())


class Guard:
    def __init__(self, cwd: str, ps: bool = False):
        self.ps = ps
        self.own = _own_roots(cwd)
        self.budget = SCAN_ENTRIES  # shared by all folder scans of one call
        self.fixed: list[tuple[str, bool, str]] = []  # (normalised path, is_dir, category)
        import _pm_approval
        home = Path.home()
        state = Path(os.environ.get("HARNESS_HOOK_STATE") or home / ".harness-hooks")

        def add(path, category, is_dir=False):
            try:
                for form in _forms(_expand(str(path), cwd)):
                    self.fixed.append((form, is_dir, category))
            except Exception:
                log_error("protected path")

        if os.environ.get("HARNESS_LEDGER"):
            add(os.environ["HARNESS_LEDGER"], "ledger")
        for name in ("settings.json", "settings.local.json"):
            add(home / ".claude" / name, "settings")
        add(home / ".codex" / "hooks.json", "settings")
        add(home / ".codex" / "config.toml", "settings")
        add(home / ".harness-hooks" / "config.json", "settings")
        if os.environ.get("HARNESS_HOOK_CONFIG"):
            add(os.environ["HARNESS_HOOK_CONFIG"], "settings")
        add(home / ".claude" / "hooks", "installed", True)
        add(home / ".codex" / "hooks", "installed", True)
        add(state / "agents", "history", True)
        add(state / "agent_model_gate", "history", True)
        add(state / "event_log", "history", True)
        add(state / "gpt_review_gate" / "receipts.jsonl", "receipts")
        if os.environ.get("CLAUDE_GPT_REVIEW_STATE"):
            add(Path(os.environ["CLAUDE_GPT_REVIEW_STATE"]) / "receipts.jsonl", "receipts")
        pm = _pm_approval.pm_root()
        if pm.is_absolute():
            add(pm / "state" / "messages.jsonl", "pm-log")
            add(pm / "config" / "projects.json", "settings")
        else:
            log({"verdict": "warning", "where": "PM Bridge root is not configured; its files are protected by name only"})
        if os.environ.get("PM_BRIDGE_STATE_DIR"):  # the log itself, whatever the state folder is called
            add(Path(os.environ["PM_BRIDGE_STATE_DIR"]) / "messages.jsonl", "pm-log")

    # -- matching --------------------------------------------------------------------------------------------

    def _comp(self, got: str, want: str, anchor: bool = False) -> bool:
        if got == want:
            return True
        if not WILD_RE.search(got):
            return False
        # `*` alone must not stand for the folder that makes a repository file protected; bash also skips dot names
        if (anchor or (want.startswith(".") and not self.ps)) and not got.startswith("."):
            return False
        return fnmatch.fnmatchcase(want, got)

    def _direct(self, form: str) -> str | None:
        parts = form.split("/")
        for path, is_dir, category in self.fixed:
            want = path.split("/")
            if (len(parts) == len(want) or (is_dir and len(parts) > len(want))) and \
                    all(self._comp(g, w) for g, w in zip(parts, want)):
                return category
        if _temp_exempt(form, self.own):
            return None
        for want, category in PM_FILES:
            if len(parts) >= len(want) and all(self._comp(g, w, j == 0 and not g.strip("*?")) for j, (g, w) in enumerate(zip(parts[-len(want):], want))):
                return category
        for want, is_dir, category in REPO_PATTERNS:
            k = len(want)
            starts = range(len(parts) - k + 1) if is_dir else [len(parts) - k]
            for i in starts:
                if i >= 0 and all(self._comp(parts[i + j], want[j], j == 0) for j in range(k)):
                    return category
        return None

    def _unresolved(self, form: str) -> str | None:
        parts = form.split("/")
        last = _unresolved_at(parts)
        tail = parts[last + 1:]
        if not tail:
            return None
        if tail[-1] in LONE_TAILS:
            return LONE_TAILS[tail[-1]]
        for want, category in PM_FILES:
            if tuple(tail[-len(want):]) == want:
                return category
        for want, is_dir, category in REPO_PATTERNS:
            k = len(want)
            if any(tuple(tail[i:i + k]) == want for i in range(len(tail) - k + 1) if is_dir or i + k == len(tail)):
                return category
        if len(tail) >= 2:
            for path, _is_dir, category in self.fixed:
                if path.split("/")[-2:] == tail[-2:]:
                    return category
        return None

    def _parent(self, form: str, worktree: bool = False) -> str | None:
        """Removing or moving this folder takes a protected file with it."""
        for path, _is_dir, category in self.fixed:
            if path.startswith(form + "/") and os.path.exists(path):
                return category
        holds_own = any(root == form or root.startswith(form + "/") for root in self.own)
        if form.startswith("//") or _temp_exempt(form + "/x", self.own) and not holds_own or not os.path.isdir(form):
            return None
        base_name = form.rsplit("/", 1)[-1]
        for want, _is_dir, category in REPO_PATTERNS:
            if worktree and want[0] == ".git":  # git does not rewrite its own folder from a tree
                continue
            if os.path.exists("/".join([form, *want])):
                return category
            if len(want) == 2 and base_name == want[0] and os.path.exists(f"{form}/{want[1]}"):
                return category
        return self._nested(form, worktree)

    def _nested(self, top: str, worktree: bool) -> str | None:
        """A protected file of a repository below this folder: breadth first, bounded, links not followed."""
        queue, cut = [(top, 0)], False
        for folder, depth in queue:  # grows while it is read
            try:
                with os.scandir(folder) as entries:
                    for e in entries:
                        self.budget -= 1
                        if self.budget < 0:
                            log({"verdict": "scan-limit", "limit": "entries", "where": top[:200]})
                            return None
                        if not e.is_dir(follow_symlinks=False) or \
                                getattr(e.stat(follow_symlinks=False), "st_file_attributes", 0) & 0x400:  # junction
                            continue
                        name = _norm(e.name)
                        markers = [(want, c) for want, _d, c in REPO_PATTERNS
                                   if want[0] == name and not (worktree and name == ".git")]
                        for want, category in markers:
                            if len(want) == 1 or os.path.exists(f"{e.path}/{want[1]}"):
                                return category
                        if not markers and name not in ("node_modules", ".git"):
                            if depth < SCAN_DEPTH:
                                queue.append((e.path, depth + 1))
                            elif not cut:
                                cut = True
                                log({"verdict": "scan-limit", "limit": "depth", "where": top[:200]})
            except OSError:
                log_error("folder scan")
        return None

    def _wild_parent(self, head: str, last: str) -> str | None:
        try:
            with os.scandir(head + "/") as entries:
                for e in entries:
                    name = e.name
                    if name.startswith(".") and not self.ps and not last.startswith("."):
                        continue
                    if fnmatch.fnmatchcase(_norm(name), last) and e.is_dir():
                        category = self._parent(f"{head}/{_norm(name)}")
                        if category:
                            return category
        except OSError:
            log_error("wildcard folder")
        return None

    def check_tree(self, token: str, cwd: str) -> tuple[str, str] | None:
        """A git pathspec: the path itself, or a folder that holds a protected file of the work tree."""
        hit = self.check(token, cwd)
        if hit:
            return hit
        path = _expand(token, cwd)
        for form in _forms(path):
            name = form.rsplit("/", 1)[-1]
            for want, _is_dir, _category in REPO_PATTERNS:
                if want[0] != ".git" and len(want) == 2 and name == want[0]:
                    hit = self.check(f"{path}/{want[1]}", cwd)
                    if hit:
                        return hit[0], path
            category = self._parent(form, worktree=True)
            if category:
                return category, path
        return None

    def check(self, token: str, cwd: str, parent: bool = False) -> tuple[str, str] | None:
        """(category, path) when writing (parent: also removing or moving) this target touches a protected file.
        An error on one target is logged and does not stop the others."""
        try:
            return self._check(token, cwd, parent)
        except Exception:
            log_error("target")
            return None

    def _check(self, token: str, cwd: str, parent: bool) -> tuple[str, str] | None:
        if not token or token.startswith("&"):
            return None
        path = _expand(token, cwd)
        for form in _forms(path):
            if _unresolved_at(form.split("/")) >= 0:
                category = self._unresolved(form)
            else:
                category = self._direct(form)
                if not category and parent:
                    category = self._parent(form)
                    head, _, last = form.rpartition("/")
                    if not category and WILD_RE.search(last) and not form.startswith("//") and os.path.isdir(head + "/"):
                        category = self._wild_parent(head, last)
            if category:
                return category, path
        return None


# ---- shell -------------------------------------------------------------------------------------------------------

def _drop_here_strings(cmd: str) -> str:
    """A here-string body is data; of an expandable one only the $(...) parts run. An opener counts only outside
    quotes and comments and only with its terminator; otherwise the lines stay for analysis."""
    if "@'" not in cmd and '@"' not in cmd:
        return cmd
    from rules_gate import extract_subst
    lines = cmd.split("\n")
    out, quote, block, n = [], "", False, 0
    while n < len(lines):
        line, kept, i, opener = lines[n], [], 0, ""
        n += 1
        while i < len(line):
            ch, two = line[i], line[i:i + 2]
            if block:
                block = two != "#>"
                i += 1 if block else 2
                continue
            if ch == "`" and quote != "'":
                kept.append(two)
                i += 2
                continue
            if quote:
                quote = "" if ch == quote else quote
            elif two == "<#":
                block = True
                i += 2
                continue
            elif ch == "#" and (not i or line[i - 1] in " \t;(){}|"):
                break
            elif two in ("@'", '@"') and not line[i + 2:].strip():
                opener = two[1]
                break
            elif ch in "\"'":
                quote = ch
            kept.append(ch)
            i += 1
        text = "".join(kept)
        if opener:
            end = next((j for j in range(n, len(lines)) if lines[j].startswith(opener + "@")), None)
            text += "x"
            if end is not None:
                if opener == '"':
                    body = "\n".join(lines[n:end]).replace("'", " ")
                    text += "".join(f" $({inner})" for inner in extract_subst(body)[1])
                lines[end] = text + lines[end][2:]
                n = end
                continue
        out.append(text)
    return "\n".join(out)


def _clean_shell_text(cmd: str, ps: bool) -> str:
    """Join continued lines, read backslashes as path separators, drop comments, make `>|` a plain redirect and split
    at spaced braces, so the split into segments sees every write."""
    cmd = cmd.replace("\r\n", "\n")
    if ps:
        cmd = _drop_here_strings(cmd)
    cmd = cmd.replace("`\n" if ps else "\\\n", " ")
    cmd = re.sub(r"\\(?![\"'$`\\\s;&|<>()])", "/", cmd)
    out, quote, i = [], "", 0
    while i < len(cmd):
        ch = cmd[i]
        if quote:
            if ch == "\\" and quote == '"' and not ps and i + 1 < len(cmd):
                out.append(cmd[i:i + 2])
                i += 2
                continue
            if ch == quote:
                quote = ""
        elif ch == "\\" and not ps and i + 1 < len(cmd):
            out.append(cmd[i:i + 2])
            i += 2
            continue
        elif ch in "\"'":
            quote = ch
        elif ch == "#" and (i == 0 or cmd[i - 1] in " \t\n;"):
            end = cmd.find("\n", i)
            i = len(cmd) if end < 0 else end
            continue
        elif ch == ">" and cmd.startswith(">|", i):
            out.append(">")
            i += 2
            continue
        elif (ch == "{" and (i == 0 or cmd[i - 1] in " \t\n;)") and cmd[i + 1:i + 2].isspace()) or \
                (ch == "}" and i and cmd[i - 1] in " \t\n;"):
            out.append("\n")
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _redirects(seg: str) -> tuple[str, list[str]]:
    """(segment without its redirections, write targets), taken from the raw segment."""
    from go_gate import _mask_quotes, _REDIRECT_TARGET_RE
    masked = _mask_quotes(seg)
    targets, spans = [], []
    for m in _REDIRECT_TARGET_RE.finditer(masked):
        start, end = m.span(1)
        targets.append(seg[start:end].strip("\"'").rstrip(")}\"'"))
        spans.append(m.span())
    spans += [m.span() for m in re.finditer(r"(?<!\d)\d*>&[\d-]|(?<!<)<(?!<)\s*[^\s<>]+", masked)]
    chars = list(seg)
    for start, end in spans:
        chars[start:end] = " " * (end - start)
    return "".join(chars), targets


def _split_args(args: list[str]) -> tuple[list[str], dict[str, list[str]], list[str]]:
    """(positionals, values of -name:value / --name=value / -name value, all flags lower-case). A value written after a
    space is recorded and stays a positional only if the caller does not take it out."""
    pos, values, flags = [], {}, []
    pending = ""
    for a in args:
        if a.startswith("-") and len(a) > 1:
            m = re.match(r"(--?[A-Za-z][\w-]*)[:=](.*)$", a)
            if m:
                values.setdefault(m.group(1).lower(), []).append(m.group(2))
                flags.append(m.group(1).lower())
                pending = ""
            else:
                pending = a.lower()
                flags.append(pending)
            continue
        if pending:
            values.setdefault(pending, []).append(a)
            if pending in PS_DATA_PARAMS:
                pending = ""
                continue
            pending = ""
        pos.append(a)
    return pos, values, flags


def _tar_targets(args: list[str]) -> list[tuple[str, bool]]:
    """Create, append and update write the -f file; extract writes into -C and over the members it names."""
    letters, files, dirs, members, want = set(), [], [], [], []
    for n, a in enumerate(args):
        if want:
            want.pop(0).append(a)
        elif a.startswith("--"):
            key, eq, value = a.partition("=")
            letters.add({"--create": "c", "--append": "r", "--update": "u", "--extract": "x", "--get": "x"}.get(key, ""))
            dest = {"--file": files, "--directory": dirs}.get(key)
            if dest is not None:
                dest.append(value) if eq else want.append(dest)
        elif a.startswith("-") and len(a) > 1 or not n:  # `tar cf x` has no dash; its values follow in order
            bundle = a.lstrip("-")
            for i, ch in enumerate(bundle):
                letters.add(ch)
                dest = {"f": files, "C": dirs}.get(ch)
                if dest is None:
                    continue
                if a.startswith("-") and bundle[i + 1:]:
                    dest.append(bundle[i + 1:])
                    break
                want.append(dest)
        else:
            members.append(a)
    out = [(f, False) for f in files if f != "-"] if letters & {"c", "r", "u"} else []
    if "x" in letters:
        out += [(d, False) for d in dirs]
        out += [(f"{d.rstrip('/')}/{m}" if d and not os.path.isabs(m) else m, True)
                for m in members for d in (dirs or [""])]
    return out


def _targets(name: str, args: list[str], cwd: str, ps: bool) -> list[tuple[str, bool]]:
    """(target, parent-check) pairs that a command writes, moves or removes."""
    if ps:  # -Path:x is -Path x; a switch such as -Confirm:$false has no path
        split = []
        for a in args:
            m = re.match(r"(-[A-Za-z]+):(.*)$", a)
            if not m:
                split.append(a)
            elif m.group(2).lower() not in ("$true", "$false"):
                split += [m.group(1), m.group(2)]
        args = split
        args = [part for a in args for part in (a.split(",") if not re.search(r"\s", a) else [a]) if part]
    if name in ("new-item", "ni"):  # PowerShell accepts any unambiguous start of a parameter name
        args = [next((full for full in ("-target", "-itemtype", "-value", "-type")
                      if len(a) > 2 and full.startswith(a.lower())), a) for a in args]
    if name == "mklink":  # mklink [/D|/H|/J] link target; only /H and /J give a way to write the target
        paths = [a for a in args if not re.fullmatch(r"/[A-Za-z]", a)]
        hard = any(a.lower() in ("/h", "/j") for a in args)
        return [(a, False) for a in paths[:1]] + ([(a, "link") for a in paths[1:]] if hard else [])
    if name == "fsutil":  # fsutil hardlink create new existing
        if [a.lower() for a in args[:2]] != ["hardlink", "create"]:
            return []
        return [(a, False) for a in args[2:3]] + [(a, "link") for a in args[3:4]]
    pos, values, flags = _split_args(args)
    if name in DELETE:
        return [(a, True) for a in pos]
    if name in RENAME or name == "rename":
        return [(a, True) for a in pos]
    if name in ("robocopy", "xcopy", "copy", "move"):
        pos = [a for a in pos if not re.fullmatch(r"/[A-Za-z]+(:.*)?", a)]
    if name in MOVE or name in COPY:
        moving = name in MOVE
        dest = [v for k in ("-destination", "--target-directory") for v in values.get(k, [])]
        if name in ("mv", "cp", "install"):
            dest += [args[i + 1] for i, a in enumerate(args[:-1]) if a == "-t"]  # exact case: -T is another flag
        sources = [a for a in pos if a not in dest]
        if name == "robocopy" and len(sources) > 1:
            src_dir, dest = sources[0], [sources[1]]
            sources = [f"{src_dir}/{f}" for f in sources[2:]]
        elif not dest and len(sources) > 1:
            dest = [sources.pop()]
        out = [(a, True) for a in sources] if moving else []
        if name == "cp" and any(a == "--link" or re.fullmatch(r"-[A-Za-z]*l[A-Za-z]*", a) for a in args):
            out = [(a, "link") for a in sources]  # hard links instead of copies
        for d in dest:
            out.append((d, name == "robocopy" and any(a.lower() in ("/mir", "/purge") for a in args)))
            if d.endswith(("/", "\\")) or os.path.isdir(_expand(d, cwd)):
                out += [(f"{d.rstrip('/')}/{s.rstrip('/').rsplit('/', 1)[-1]}", False) for s in sources]
        return out
    if name == "ln":
        symbolic = any(a == "--symbolic" or re.fullmatch(r"-[A-Za-z]*s[A-Za-z]*", a) for a in args)
        dest = [args[i + 1] for i, a in enumerate(args[:-1]) if re.fullmatch(r"-[A-Za-z]*t", a)]
        dest += values.get("--target-directory", [])
        sources = [a for a in pos if a not in dest]
        if not dest:
            dest = [sources.pop()] if len(sources) > 1 else ["."]
        # a hard link is a second name to write its source through; a symbolic link leaves the source alone
        out = [] if symbolic else [(a, "link") for a in sources]
        for d in dest:
            out.append((d, False))
            if d == "." or d.endswith("/") or os.path.isdir(_expand(d, cwd)):
                out += [(f"{d.rstrip('/')}/{a.rstrip('/').rsplit('/', 1)[-1]}", False) for a in sources]
        return out
    if name == "attrib" and not any(re.fullmatch(r"[+-][A-Za-z]", a) for a in args):
        return []
    if name == "icacls":
        saved = [(args[i + 1], False) for i, a in enumerate(args[:-1]) if a.lower() == "/save"]
        return saved + ([(a, False) for a in pos] if any(ICACLS_WRITE_RE.match(a) for a in args) else [])
    if name in WRITE_ALL:
        return [(a, False) for a in pos]
    if name in WRITE_FIRST:
        linked = []
        if name in ("new-item", "ni"):  # -Value is another name of -Target for a link
            kind = [v.lower() for k in ("-itemtype", "-type") for v in values.get(k, [])]
            targets = values.get("-target", [])
            if any(k in ("symboliclink", "hardlink", "junction") for k in kind):
                targets = targets + values.get("-value", [])
            pos = [a for a in pos if a not in targets]
            if "symboliclink" not in kind:
                linked = [(v, "link") for v in targets]
        named = [v for k in ("-path", "-literalpath", "-filepath") for v in values.get(k, [])]
        if name in ("new-item", "ni") and values.get("-name"):
            named = [f"{d}/{n}" for d in (named or pos[:1] or ["."]) for n in values["-name"] if d != n] or named
        return [(a, False) for a in (named or pos[:1])] + linked
    if name in ("sed", "perl"):
        if not any(f == "--in-place" or re.match(r"-[a-z]*i", f) for f in flags):
            return []
        return [(a, False) for a in pos]
    if name == "dd":
        return [(a[3:], False) for a in args if a.startswith("of=")]
    if name == "tar":
        return _tar_targets(args)
    if name in OUTPUT_FLAGS:
        return [(v, False) for f in OUTPUT_FLAGS[name] for v in values.get(f, [])]
    return []


def _find(guard: Guard, args: list[str], cwd: str):
    """A find that deletes or moves what it matches. With -name only the protected files of those names under the
    start folders count; without it everything under a start folder does."""
    lower = [a.lower() for a in args]
    acts = "-delete" in lower or any(f in lower for f in ("-exec", "-execdir", "-ok", "-okdir")) and \
        any(a in DELETE | MOVE | {"truncate", "tee"} for a in args)
    if not acts:
        return None
    roots = []
    for a in args:
        if a in ("-H", "-L", "-P"):
            continue
        if a.startswith(("-", "(", "!")):
            break
        roots.append(a)
    names = [args[i + 1] for i, a in enumerate(lower[:-1])
             if a in ("-name", "-iname") and (not i or lower[i - 1] not in ("!", "-not"))]

    def matches(base_name):
        return any(fnmatch.fnmatchcase(_norm(base_name), _norm(n)) for n in names)

    for root in roots or ["."]:
        if not names:
            hit = guard.check(root, cwd, True) or guard.check_tree(root, cwd)
            if hit:
                return hit
            continue
        hit = guard.check(root, cwd)  # the start folder is itself protected
        if hit:
            return hit
        top = _expand(root, cwd)
        found = [p for p, _is_dir, _c in guard.fixed
                 if p.startswith(_norm(top) + "/") and matches(p.rsplit("/", 1)[-1]) and os.path.exists(p)]
        for want, _is_dir, _category in REPO_PATTERNS:
            if not matches(want[-1]):
                continue
            paths = [f"{top}/{'/'.join(want)}"]
            if len(want) == 2 and _norm(top).rsplit("/", 1)[-1] == want[0]:
                paths.append(f"{top}/{want[1]}")
            found += [p for p in paths if os.path.exists(p)]
        for want, _category in PM_FILES:  # the start folder may be above, at or inside the checkout
            if matches(want[-1]):
                base = _norm(top).split("/")
                paths = [f"{top}/{'/'.join(want[k:])}" for k in range(len(want)) if tuple(base[len(base) - k:]) == want[:k]]
                found += [p for p in paths if os.path.exists(p)]
        for p in found:
            hit = guard.check(p, cwd)
            if hit:
                return hit
    return None


def _main_hooks_dir(cwd: str) -> str | None:
    import _agentio
    r = _agentio.run_git(["rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=cwd)
    if r.returncode or not r.stdout.strip():
        return None
    common = Path(r.stdout.strip())
    main = common.parent if common.name == ".git" else common
    return _forms(os.path.normpath(str(main / ".harness-tools" / "githooks")))[-1]


def _hookspath_allowed(value: str, cwd: str) -> bool:
    want = _main_hooks_dir(cwd)
    return bool(want) and _forms(_expand(value, cwd))[-1] == want


def _git(guard: Guard, args: list[str], cwd: str):
    """(category, what) for a git command that changes core.hooksPath or writes a protected path, else None."""
    i, sub, gcwd, overrides = 0, "", cwd, []
    while i < len(args):
        a = args[i]
        if a == "-C" and i + 1 < len(args):
            gcwd = _cd(args[i + 1], gcwd)
            i += 2
        elif a in ("-c", "--config-env") and i + 1 < len(args):
            overrides.append((a, args[i + 1]))
            i += 2
        elif a.startswith("--config-env="):
            overrides.append(("--config-env", a.split("=", 1)[1]))
            i += 1
        elif a in ("--git-dir", "--work-tree", "--namespace"):
            i += 2
        elif a.startswith("-"):
            i += 1
        else:
            sub = a.lower()
            i += 1
            break
    for flag, item in overrides:
        key, _, value = item.partition("=")
        if key.lower() == "core.hookspath" and (flag == "--config-env" or not _hookspath_allowed(value, gcwd)):
            return "hookspath", "core.hooksPath"
    rest = args[i:]
    if sub == "config":
        pos, flags, file, skip = [], set(), "", ""
        for a in rest:
            if skip:
                file = a if skip in ("-f", "--file") else file
                skip = ""
            elif a in ("-f", "--file", "--type", "--default", "--blob", "--comment", "--value"):
                skip = a
            elif a.startswith("--file="):
                file = a.split("=", 1)[1]
            elif a.startswith("-"):
                flags.add(a.lower())
            else:
                pos.append(a)
        verb = pos[0].lower() if pos and pos[0].lower() in (
            "get", "set", "unset", "list", "edit", "remove-section", "rename-section") else ""
        if verb:
            pos = pos[1:]
        if verb in ("get", "list") or any(f.startswith("--get") or f in ("-l", "--list") for f in flags):
            return None
        key = pos[0].lower() if pos else ""
        section = verb in ("remove-section", "rename-section") or flags & {"--remove-section", "--rename-section"}
        unset = verb == "unset" or flags & {"--unset", "--unset-all"}
        editing = verb == "edit" or flags & {"-e", "--edit"}
        if (section and key == "core") or (key == "core.hookspath" and unset):
            return "hookspath", "core.hooksPath"
        if key == "core.hookspath" and len(pos) > 1 and not _hookspath_allowed(pos[1], gcwd):
            return "hookspath", "core.hooksPath"
        if file and (section or unset or editing or len(pos) > 1):
            return guard.check(file, gcwd)
        if editing and not file:
            return "settings", ".git/config"
        return None
    if sub in ("checkout", "restore", "reset", "stash", "merge", "rm", "mv", "clean"):
        opts = rest[:rest.index("--")] if "--" in rest else rest
        short = "".join(a[1:].split("s")[0] if sub == "restore" else a[1:]  # after -s comes its value
                        for a in opts if re.match(r"-[A-Za-z]", a) and (sub == "restore" or a[1:].isalpha()))
        if sub in ("clean", "rm", "mv") and ("n" in short.split("e")[0] or "--dry-run" in opts):
            return None
        if sub == "rm" and "--cached" in opts:
            return None
        if sub == "restore" and ("--staged" in opts or "S" in short) and not ("--worktree" in opts or "W" in short):
            return None
        if sub == "reset" and not {"--hard", "--merge", "--keep"} & set(opts):
            return None  # writes the index only, also when it names a protected file
        skip = False
        for a in rest:
            if skip:
                skip = False
            elif a in ("-m", "--message", "-s", "--source", "-b", "-B", "-X", "--strategy"):
                skip = True
            elif not a.startswith("-"):
                if sub in ("rm", "mv", "clean"):
                    hit = guard.check(a, gcwd, True)
                else:
                    hit = guard.check_tree(a, gcwd)
                if hit:
                    return hit
    return None


def analyze(guard: Guard, command: str, cwd: str, ps: bool, depth: int = 0):
    """(category, path) of the first protected write in the command, else None. Follows cd like rules_gate.analyze."""
    from rules_gate import (WRAPPERS, base, clean_tokens, extract_subst, is_flag, split_segments,
                            strip_heredocs, strip_wrapper, tokenize)
    if depth > MAX_DEPTH:
        log({"verdict": "deny", "where": "nesting limit"})
        return "nested", command[:80]
    guard.ps = ps
    cur = cwd
    outer, inners = extract_subst(strip_heredocs(_clean_shell_text(command, ps)))
    for inner in inners:
        try:
            hit = analyze(guard, inner, cwd, ps, depth + 1)
        except Exception:
            log_error("substitution")
            continue
        if hit:
            return hit
    for seg in split_segments(outer):
        try:
            guard.ps = ps
            seg, redirected = _redirects(seg)
            for target in redirected:
                hit = guard.check(target, cur)
                if hit:
                    return hit
            if ps:  # `$x = Remove-Item ...` still runs the command
                seg = PS_ASSIGN_RE.sub("", seg)
            toks = clean_tokens(tokenize(re.sub(r"\{([^{}\s$'\",]*,[^{}\s'\"]*)\}", "*", seg)))
            while toks and (re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", toks[0]) or toks[0] in ("&", ".", "call")):
                toks = toks[1:]
            for _ in range(4):  # env / sudo / timeout ... in front of the command
                if not toks or base(toks[0]) not in WRAPPERS:
                    break
                toks = strip_wrapper(base(toks[0]), toks[1:])
            if not toks:
                continue
            name, args = base(toks[0]), toks[1:]
            hit = None
            if name in CD_NAMES:
                vals = [a for a in args if not is_flag(a)]
                if len(vals) > 1 and vals[0].lower() == "/d":
                    vals = vals[1:]
                if vals:
                    cur = _cd(vals[0], cur)
                continue
            if name in SHELL_NAMES:
                inner_ps = name in ("pwsh", "powershell")
                for i, a in enumerate(args):
                    if a.lower() in ("-c", "-lc", "-command", "/c", "/k", "-cmd") and i + 1 < len(args):
                        hit = analyze(guard, " ".join(args[i + 1:]), cur, inner_ps, depth + 1)
                        break
            elif name == "eval":
                hit = analyze(guard, " ".join(args), cur, ps, depth + 1)
            elif name in ("apply_patch", "applypatch"):
                import _agentio
                for a, b in _agentio.PATCH_PATH_RE.findall(command.replace("\r\n", "\n")):
                    hit = hit or guard.check(a or b, cur)
            elif name == "find":
                hit = _find(guard, args, cur)
            elif name == "git":
                hit = _git(guard, args, cur)
            else:
                for target, parent in dict.fromkeys(_targets(name, args, cur, ps)):
                    hit = guard.check(target, cur, bool(parent))
                    if not hit and parent == "link":  # also a protected folder that is linked to
                        hit = guard.check_tree(target, cur)
                    if hit:
                        break
            if hit:
                return hit
        except Exception:
            log_error("segment")
    return None


# ---- decision ----------------------------------------------------------------------------------------------------

def reason_for(category: str, path: str) -> str:
    return (f"Evidence guard: `{path}` is protected and this call would change it. {ALLOWED[category]} "
            f"Reading it is allowed. The operator can switch this guard off with {SWITCH}=off.")


def decide(data: dict) -> str | None:
    """Deny reason, or None to allow."""
    import _agentio
    cwd = str(data.get("cwd") or os.getcwd())
    paths = _agentio.edited_paths(data)
    command = _agentio.shell_command(data)
    if not paths and not command.strip():
        return None
    ps = bool(command) and _agentio.shell_kind(data) == "powershell"
    guard = Guard(cwd, ps)
    hit = None
    for p in paths:
        hit = hit or guard.check(p, cwd)
    if command and not hit:
        hit = analyze(guard, command, cwd, ps)
    return reason_for(*hit) if hit else None


def main() -> int:
    import _agentio  # outside the try: if it cannot be loaded, the runner refuses the call
    try:
        if os.environ.get(SWITCH, "").strip().lower() == "off":
            return 0
        data = _agentio.read_stdin()
        if not data:
            log({"verdict": "hook-error", "where": "empty or unparsed payload"})
        reason = decide(data)
        if reason:
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                     "permissionDecisionReason": reason}}, ensure_ascii=True))
    except Exception:
        log({"verdict": "hook-error", "traceback": traceback.format_exc()[-1500:]})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
