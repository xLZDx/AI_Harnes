#!/usr/bin/env python3
"""Operator rules gate (recovery plan R1 and R2): PreToolUse on the shell tool of Claude Code (Bash, PowerShell) and
Codex (Bash). One mechanism for every project and both clients.

R1, operator rule 4 (tests only at sprint end, by test agents; no lint, typecheck, verify, CI):
  deny   full test suites (`npm test`, `npm run test`, `pnpm|yarn test`, bare `vitest`/`jest`, bare `pytest`,
         `python -m pytest`, bare `python -m unittest`) without a named test file;
         lint (npm run lint, eslint, ruff, flake8, pylint, biome), typecheck (tsc --noEmit, npm run typecheck, mypy,
         pyright), any `verify` script; `gh workflow run|enable`, `gh run rerun|watch`, `gh run view --log*`,
         `gh pr checks`.
  A test command that names explicit test files is allowed only for a test agent (functional-test-reviewer,
  tdd-guide, e2e-runner) or, in the main session, as a plain `python <test script>` run by path.
R2: `git push` and `gh pr create` are allowed only when the ledger approval covers the actual outgoing source and every
  task of its active sprint is verified or done (or explicitly blocked). A repo without a harness ledger is allowed (logged).

Fails open on any hook error (logged to <state>/rules_gate/gate.log); never prints the command text into the log.
"""
from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

TEST_AGENTS = {"functional-test-reviewer", "tdd-guide", "e2e-runner"}
RULE4 = "Operator rule 4 (tests run only at sprint end, written and run by test agents; no full suites, lint, typecheck, verify scripts or CI)"
ALTERNATIVE = ("Allowed instead: ask functional-test-reviewer, tdd-guide or e2e-runner to run the task's own named test "
               "files (for example `pytest tests/test_x.py`, `npx vitest run path/to/file.test.ts`); the main session "
               "may run a plain `python -I tests/test_x.py`.")
FILE_RE = re.compile(r"\.(py|[cm]?[jt]sx?|dart|go|rs|java|kt|cs|rb|php)(::|:\d+|$)", re.I)
VERIFY_FILE_RE = re.compile(r"^verify([_.-][\w.-]*)?\.(py|sh|ps1|js|mjs|cjs|ts|tsx|mts|cts|bat|cmd)$", re.I)
PY_BASES = {"python", "python3", "py", "pypy", "pypy3"}
PY_VERSIONED_RE = re.compile(r"(python|pypy)\d+(\.\d+)+")  # python3.14
SHELLS = {"bash", "sh", "zsh", "dash", "pwsh", "powershell", "cmd"}
WRAPPERS = {"env", "time", "call", "nohup", "sudo", "doas", "command", "exec", "start-process", "poetry", "pipenv", "uv",
            "uvx", "pipx", "hatch", "rye", "conda", "npx", "pnpx", "bunx", "timeout", "nice", "ionice", "stdbuf", "xargs",
            "cross-env", "dotenv", "dotenvx", "setsid", "unbuffer", "winpty", "chronic"}
PKG = {"npm", "pnpm", "yarn", "bun"}
# flags that take the NEXT token as their value, per wrapper
WRAP_VFLAGS = {
    "env": {"-u", "--unset", "-C", "--chdir"},
    "sudo": {"-u", "-g", "-h", "-p", "-C", "-D", "-R", "-T", "-U", "--user", "--group", "--host", "--prompt", "--chdir"},
    "doas": {"-u", "-C"},
    "timeout": {"-s", "--signal", "-k", "--kill-after"},
    "nice": {"-n", "--adjustment"},
    "ionice": {"-c", "-n", "-p", "-P", "-u", "--class", "--classdata"},
    "stdbuf": {"-i", "-o", "-e", "--input", "--output", "--error"},
    "xargs": {"-n", "-I", "-L", "-P", "-d", "-E", "-s", "-a", "--max-args", "--max-procs", "--delimiter", "--arg-file"},
    "uv": {"--with", "--with-requirements", "--with-editable", "--python", "-p", "--project", "--directory", "--extra",
           "--group", "--env-file", "--index", "--default-index", "--from", "-w", "--package", "--only-group"},
    "uvx": {"--with", "--python", "-p", "--from", "--with-requirements", "--env-file", "--index"},
    "poetry": {"-C", "--directory", "-P", "--project"},
    "pipx": {"--python", "--spec", "--pip-args"},
    "dotenv": {"-e", "-f", "-p", "-c", "-o"},
    "dotenvx": {"-f", "--env-file", "-fk", "--env-keys-file"},
    "start-process": {"-filepath", "-workingdirectory", "-argumentlist"},
}
PKG_VFLAGS = {"-C", "--prefix", "--cwd", "--filter", "-F", "-w", "--workspace", "--include", "--exclude", "-p", "--package",
              "--loglevel", "--registry", "--userconfig", "--cache", "--reporter", "--cwd"}
# flags of test runners that take the next token as a value (a config / plugin / setup file is not a named test file)
TEST_VFLAGS = {"-c", "--config", "--configLoader", "-p", "--plugin", "--rootdir", "--root", "--confcutdir", "--setupFiles",
               "--setupFilesAfterEnv", "--setup-files", "--setupFile", "--globalSetup", "--project", "--projects", "-o",
               "--override-ini", "--ignore", "--ignore-glob", "--deselect", "-k", "-m", "--cov", "--cov-report",
               "--cov-config", "--basetemp", "--junitxml", "--log-file", "--log-level", "-n", "--numprocesses", "--workers",
               "-w", "--maxWorkers", "--testTimeout", "--environment", "--outputFile", "--output-file", "--testPathIgnorePatterns",
               "--testNamePattern", "-t", "--testPathPattern", "--shard", "--dir", "--browser", "--pool", "--mode",
               "--cache-dir", "--cacheDirectory", "--import", "--require", "-r", "--reporter", "--reporters", "--tsconfig",
               "--tb", "--durations", "--maxfail", "-W", "--rootDir", "--roots", "--env", "--transform", "--moduleNameMapper",
               "--coverage-dir", "--coverageDirectory", "--changed", "--dom", "--watch-ignore", "--logHeapUsage"}
LEAD_KW = {"then", "do", "else", "elif", "if", "while", "until", "!", "{", "(", "}", ")", "fi", "done", "esac", ";;"}
TEST_DIRS = {"tests", "__tests__"}
VAR_REF_RE = re.compile(r"\$[A-Za-z_{(@*0-9]|%[A-Za-z_]\w*%|^![A-Za-z_]\w*!$")  # sh, PowerShell, cmd
# What extract_subst leaves in place of $(...) and backticks: a word nobody can read, like a variable. It holds a control
# character that own_marks takes out of the command text first, so nothing written in a command can pass for it.
SUBST = "$_\x01SUBST_"
# What shell_text leaves in place of a character that is text and not syntax. literal() turns them back.
LITERAL = {'"': "\x03", "'": "\x04", "\\": "\x05", "<": "\x06", "(": "\x0e", ")": "\x0f"}
TEXT = "\x02"  # any other character that has lost its meaning for the shell
_FORGED = str.maketrans(dict.fromkeys("\x01\x03\x04\x05\x06\x0e\x0f", TEXT))
_UNMARK = str.maketrans({mark: ch for ch, mark in LITERAL.items()})
VAR_ASSIGN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*")
HEREDOC_RE = re.compile(r"(?<!<)<<(?!<)(-?)\s*(?:\"([^\"]+)\"|'([^']+)'|\\?([A-Za-z_][\w.-]*))")


class Cwd(str):
    """A working directory; `.given` is True when it came from a cd / git -C target in the command (not the session cwd),
    `.unknown` when that target could not be read (`cd $DIR`, `cd -`). The mark is set where the target is read and is
    never guessed from the text: a folder really named `$DIR` may exist beside the one the shell goes to. `.plain` asks
    for the plain reading of the command, see findings_of."""
    given = False
    unknown = False
    plain = False


class PushDetail(str):
    """Backward-compatible finding detail that retains the original git push arguments."""
    def __new__(cls, value: str, args: list[str], env_modified: bool = False):
        obj = super().__new__(cls, value)
        obj.args = tuple(args)
        obj.env_modified = env_modified
        return obj


def mk_cwd(path: str, given: bool, unknown: bool = False) -> Cwd:
    c = Cwd(path)
    c.given = given
    c.unknown = unknown
    return c


# ---- parsing -----------------------------------------------------------------------------------------------------

def _in_quote(line: str, pos: int) -> bool:
    q = ""
    for ch in line[:pos]:
        if q:
            if ch == q:
                q = ""
        elif ch in "\"'":
            q = ch
    return bool(q)


PY_SHELLS_OUT_RE = re.compile(
    r"os\s*\.\s*(?:system|popen|exec\w*|spawn\w*|posix_spawn\w*)"
    r"|from\s+os\s+import\b[^\n]*(?:\b(?:system|popen|exec\w*|spawn\w*|posix_spawn\w*)|\*)"
    r"|\bimport\s+os\s+as\b|\bimport\s+posix\b|\bfrom\s+posix\b"
    r"|\b(?:exec|spawn|posix_spawn)\w*\s*\("
    r"|subprocess|shell\s*=\s*True"
    r"|__import__\s*\("
    r"|\bpty\s*\.\s*\w+|\bimport\s+pty\b|\bfrom\s+pty\b"
    r"|\bpexpect\b|\bimport\s+sh\b|\bfrom\s+sh\b|\bplumbum\b|\brunpy\b"
    r"|ctypes"
    r"|importlib"
    r"|\bexec\s*\(|\beval\s*\("
    r"|\bcommands\s*\.\s*\w+\s*\(|\bimport\s+commands\b|\bfrom\s+commands\b"
    r"|from\s+os\s+import\s*\("
    r"|\b(?:system|popen)\s*\(|\bgetattr\s*\("
)


def strip_heredocs(cmd: str) -> str:
    """Heredoc bodies are data: drop them through the terminator line. Keep the body (as ordinary lines, to be analysed)
    only when the heredoc feeds a shell or python interpreter."""
    if "<<" not in cmd:
        return cmd
    lines = cmd.split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        out.append(line)
        ms = [m for m in HEREDOC_RE.finditer(line) if not _in_quote(line, m.start())]
        if not ms:
            continue
        pre = split_segments(line[:ms[0].start()])
        last = tokenize(pre[-1]) if pre else []
        interp = any(base(t) in SHELLS or base(t) in PY_BASES
                     or PY_VERSIONED_RE.fullmatch(base(t)) for t in last[:4])
        py_body = not any(base(t) in SHELLS for t in last[:4])  # a python body has no shell substitution
        for m in ms:
            tag = m.group(2) or m.group(3) or m.group(4)
            body: list[str] = []
            while i < len(lines):
                l = lines[i]
                i += 1
                if l.strip() == tag:
                    break
                body.append(l)
            if interp:
                # python source keeps its plain lines (a shell-like `npm test` line is still read), but `$(` and
                # backticks there are Python text, not shell substitution, so they are neutralised
                # ...unless the python code starts a shell (os.system, os.popen, subprocess, shell=True): then a `$(`
                # in its strings really runs, so the body stays as it is
                # B14: fail-closed on every spelling that starts a shell or process (a few harmless extra matches are fine)
                shells_out = PY_SHELLS_OUT_RE.search("\n".join(body))
                out.extend([b.replace("$(", "$ (").replace("`", "'") for b in body] if py_body and not shells_out else body)
    return "\n".join(out)


def clean_tokens(toks: list[str]) -> list[str]:
    """Drop grouping characters and shell keywords around a command: (cmd), { cmd; }, then cmd, do cmd, ! cmd."""
    t = list(toks)
    while t:
        s = t[0].lstrip("({")
        if s != t[0]:
            if s:
                t[0] = s
            else:
                t.pop(0)
            continue
        if t[0].lower() in LEAD_KW:
            t.pop(0)
            continue
        break
    while t:
        e = t[-1].rstrip(")}")
        if e == t[-1]:
            break
        if e:
            t[-1] = e
            break
        t.pop()
    return t


def split_segments(cmd: str) -> list[str]:
    """Split on unquoted ; & | and newlines (a '&' inside a redirection such as 2>&1 does not split)."""
    out, cur, q = [], [], ""
    for i, ch in enumerate(cmd):
        if q:
            cur.append(ch)
            if ch == q:
                q = ""
            continue
        if ch in "\"'":
            q = ch
            cur.append(ch)
        elif ch in ";|\n" or (ch == "&" and not (i > 0 and cmd[i - 1] == ">") and not (i + 1 < len(cmd) and cmd[i + 1] == ">")):
            out.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    out.append("".join(cur))
    return [s.strip() for s in out if s.strip()]


# An unquoted shell redirection: `2>&1`, `>out.log`, `2>$null`, `<in.txt`, or a bare `>` / `2>>` before its target.
# Only a plain target counts: a file name of letters, digits and `_ . - / \ :` that does not end in a backslash (a
# line continuation), a descriptor (`&1`, `&-`) or PowerShell's `$null`. Anything else (a quote, a bracket, a brace,
# a glob, a comma or `=` that cmd.exe reads as a separator, a variable, the force-overwrite form `>|`; for a
# substitution see plain_target) is not removed, so the redirection stays in the command and is judged as an argument.
REDIRECT_RE = re.compile(r"^(?:\d*>>?|<)(.*)$")
PLAIN_TARGET_RE = re.compile(r"^(?:&\d+|&-|\$null|[A-Za-z0-9_.\-/\\:]*[A-Za-z0-9_.\-/:])$", re.I)
RAW_TOKEN_RE = re.compile(r"""(?:"[^"]*"|'[^']*'|[^\s"'])+""")


def plain_target(word: str) -> bool:
    """A substitution inside a target is only part of a file name: its command is judged on its own."""
    return bool(PLAIN_TARGET_RE.match(literal(word.replace(SUBST, "x"))))


def drop_redirects(seg: str) -> str:
    """Remove unquoted redirections from one command segment: they are not arguments of the command. A quoted `>`
    or a word that only contains `>` stays, so it cannot hide a real argument. A segment that names git is left as
    it is: a push with a redirection is not the accepted push form, and a redirection could empty a git file."""
    if re.search(r"(?i)\bgit(\.exe)?\b", seg.replace(SUBST, "x")):
        return seg
    raws = RAW_TOKEN_RE.findall(seg)
    out, i = [], 0
    while i < len(raws):
        raw = raws[i]
        if not ('"' in raw or "'" in raw) and re.match(r"[^<>]+[<>]", raw):
            # a redirection written without a space after a word (`pytest>out.log`): the shell reads the word and
            # the redirection apart, so they are judged apart
            cut = re.search(r"\d*[<>]", raw).start() if re.fullmatch(r"\d+[<>].*", raw) else re.search(r"[<>]", raw).start()
            if cut and raw[cut - 1] not in "\\^":  # an escaped `>` is an argument, not a redirection
                out.append(raw[:cut])
                raws[i] = raw = raw[cut:]
        m = None if ('"' in raw or "'" in raw) else REDIRECT_RE.match(raw)
        if m and m.group(1):
            if plain_target(m.group(1)):
                i += 1  # operator and plain target in one token
                continue
            m = None  # a target that is not plain: the token stays
        if m and i + 1 < len(raws) and plain_target(raws[i + 1]):
            i += 2  # a bare operator and its plain target
            continue
        out.append(raw)  # also a bare operator whose target is missing or not plain: both stay
        i += 1
    return " ".join(out)


def tokenize(seg: str) -> list[str]:
    toks = re.findall(r"""(?:"[^"]*"|'[^']*'|[^\s"'])+""", seg)
    return [re.sub(r"""["']""", "", t) if not re.search(r"\s", t) else t.strip("\"'") for t in toks]


def base(tok: str) -> str:
    b = tok.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return re.sub(r"\.(exe|cmd|bat|ps1)$", "", b)


def is_flag(t: str) -> bool:
    return t.startswith("-") and len(t) > 1


def looks_like_test(a: str) -> bool:
    """A path that names a test file: test_*.py, *_test.*, *.test.*, *.spec.*, or a file under tests/ or __tests__/."""
    if not FILE_RE.search(a):
        return False
    p = re.sub(r"(::.*|:\d+)$", "", a.replace("\\", "/"))
    parts = p.split("/")
    name = parts[-1].lower()
    if re.match(r"test_[^/]*\.\w+$", name) or re.search(r"_test\.\w+$", name) or re.search(r"\.(test|spec)\.\w+$", name):
        return True
    return any(d.lower() in TEST_DIRS for d in parts[:-1])


def only_files(args: list[str], is_file=looks_like_test, vflags: frozenset = frozenset()) -> bool:
    """True when the run is bounded to named test files: at least one target, and every argument that is not a flag or a
    flag's value is such a file. A directory, a glob or a bare filter beside a file widens the run."""
    skip, found = False, False
    for a in args:
        if skip:
            skip = False
            continue
        if a == "--":
            continue
        if is_flag(a):
            if "=" not in a and (a in TEST_VFLAGS or a in vflags or a in ("--tb", "--maxfail", "--timeout")):
                skip = True
            continue
        if any(c in a for c in "*?[{") and "::" not in a:
            return False
        if not is_file(a):
            return False
        found = True
    return found


def path_like_test(a: str, cwd) -> bool:
    """vitest and jest read a positional as a filter, so a bare name can match many files: it must be a path."""
    return looks_like_test(a) and ("/" in a or "\\" in a or (
        not getattr(cwd, "unknown", False) and os.path.isfile(os.path.join(str(cwd), a))))


# Node options that take their value as the next word (`node --help` of Node 24 plus older names): before the first file
# that value is not a file to run.
NODE_VALUE_FLAGS = frozenset("""
    --allow-fs-read --allow-fs-write --build-snapshot-config --conditions --cpu-prof-dir --cpu-prof-interval
    --cpu-prof-name --diagnostic-dir --disable-proto --disable-warning --dns-result-order --env-file
    --env-file-if-exists --eval --experimental-config-file --experimental-loader --experimental-sea-config
    --heap-prof-dir --heap-prof-interval --heap-prof-name
    --heapsnapshot-near-heap-limit --heapsnapshot-signal --icu-data-dir --import --input-type
    --inspect-publish-uid --loader --localstorage-file --max-http-header-size --max-old-space-size-percentage
    --network-family-autoselection-attempt-timeout --openssl-config --redirect-warnings --report-filename
    --report-signal --require --run --secure-heap --secure-heap-min --snapshot-blob --test-concurrency
    --test-coverage-branches --test-coverage-exclude --test-coverage-functions --test-coverage-include
    --test-coverage-lines --test-global-setup --test-name-pattern --test-reporter
    --test-reporter-destination --test-rerun-failures --test-shard --test-skip-pattern --test-timeout --title
    --tls-cipher-list --tls-keylog --trace-event-categories --trace-event-file-pattern --trace-require-module
    --unhandled-rejections --use-largepages --v8-pool-size --watch-kill-signal --watch-path -C -e -r
""".split())
# Their value is never a pattern, so a glob there is one the shell expands: the words after the first match become files.
NODE_PLAIN_VALUE_FLAGS = frozenset("""
    --debug-port --inspect-port --report-dir --report-directory --test-isolation --experimental-test-isolation
""".split())
NODE_VALUE_FLAGS |= NODE_PLAIN_VALUE_FLAGS
NODE_GLOB_RE = re.compile(r"[*?\[{]|[@!+]\(")
# A word the shell changes before Node sees it, so the gate cannot tell what it names: a variable, a home folder, a quote
# left inside the word, or a comma, which PowerShell splits into several arguments.
NODE_UNREAD_RE = re.compile(r"""[$%`"',]|^~""")


def node_test_file(a: str, cwd: str) -> bool:
    """One explicitly named file for `node --test`: a test file, or an acceptance script (*-acceptance.mjs, .cjs, .js,
    .ts) that is not a verify script. A glob is never one file, and neither is a folder with such a name."""
    if NODE_GLOB_RE.search(a) or NODE_UNREAD_RE.search(a):
        return False
    path = re.sub(r"^/([A-Za-z])/", r"\1:/", a) if os.name == "nt" else a  # Git Bash writes D:/x as /d/x
    if os.name == "nt" and path.startswith("/"):  # /tmp and other Git Bash mounts: the real folder is not known here
        return False
    if not re.match(r"[A-Za-z]:|/", path) and getattr(cwd, "unknown", False):
        return False  # a relative name after `cd $DIR`
    if os.path.isdir(os.path.join(str(cwd), path)):
        return False
    name = a.replace("\\", "/").rsplit("/", 1)[-1]
    return looks_like_test(a) or (bool(re.search(r"-acceptance\.(?:mjs|cjs|js|ts)$", name, re.I))
                                  and not VERIFY_FILE_RE.match(name))


def node_options(args: list[str]) -> tuple[list[tuple[str, str | None, bool]], list[str]]:
    """([(option, its value or None, the value is a word of its own)], every later word). Node reads options up to the
    first other word or `--`."""
    opts, i = [], 0
    while i < len(args) and is_flag(args[i]):
        word = args[i]
        name, eq, value = word.partition("=")
        i += 1
        if word == "--":
            break
        if not eq and name in NODE_VALUE_FLAGS:
            opts.append((name, args[i] if i < len(args) else "", True))
            i += 1
        else:
            opts.append((name, value if eq else None, False))
    return opts, args[i:]


def node_test_is_named(args: list[str], cwd: str) -> bool:
    """True when `node --test` runs named files only. Every word after the first file is one more file or glob, also a
    word that looks like an option, so each of them must be a named file. An option value the shell changes (an empty
    variable vanishes, PowerShell splits a comma list) moves the words after it, so it names nothing for sure."""
    opts, files = node_options(args)
    if any(value is not None and (VAR_REF_RE.search(value) or (separate and re.search(r"^\S*,\S*$", value))
                                 or (name in NODE_PLAIN_VALUE_FLAGS and (is_flag(value) or NODE_GLOB_RE.search(value))))
           for name, value, separate in opts):
        return False
    return bool(files) and all(node_test_file(a, cwd) for a in files)


def node_run_scripts(args: list[str]) -> list[str]:
    """The package.json scripts named by `node --run <script>`; Node runs the last one of a repeated --run."""
    return [value or "" for name, value, _separate in node_options(args)[0] if name == "--run"]


def script_runtime(b: str, rest: list[str], cwd: str) -> list[tuple]:
    """node / tsx / ts-node / deno: their own test runners, verify scripts and test scripts run by path."""
    plain = skip_flags(rest, {"-r", "--require", "--loader", "--import", "--env-file"})
    for run in node_run_scripts(rest) if b == "node" else ():
        kind = "test" if VAR_REF_RE.search(run) else script_kind(run)
        if kind:
            return [("full-test" if kind == "test" else kind, f"node --run {run}", cwd)]
    if b == "node" and any(a == "--test" or a.startswith("--test=") for a in rest):
        return [("named-test" if node_test_is_named(rest, cwd) else "full-test", "node --test", cwd)]
    if b == "deno" and plain and plain[0].lower() == "test":
        return [("named-test" if only_files(plain[1:]) else "full-test", "deno test", cwd)]
    if b == "deno" and plain and plain[0].lower() == "run":
        plain = skip_flags(plain[1:], set())
    script = plain[0] if plain else ""
    if not script:
        return []
    sname = script.replace("\\", "/").rsplit("/", 1)[-1]
    if VERIFY_FILE_RE.match(sname):
        return [("verify", f"verify script {sname}", cwd)]
    sp = script.replace("\\", "/").lower()
    if (re.search(r"(^|/)(tests?|e2e)/", sp)
            or re.search(r"(^|/)(test_|functional_|e2e_)[^/]*\.([cm]?[jt]s)$|(\.|_)(test|spec)\.([cm]?[jt]s)$", sp)):
        return [("named-test", f"{b} {sname}", cwd)]
    return []


def skip_flags(args: list[str], vflags: set) -> list[str]:
    r = list(args)
    while r:
        a = r[0]
        if a == "--":
            r = r[1:]
        elif is_flag(a):
            r = r[2:] if ("=" not in a and a in vflags) else r[1:]
        else:
            break
    return r


def strip_wrapper(b: str, rest: list[str]) -> list[str]:
    """The wrapped command of env / timeout / nice / sudo -u x / uv run --with p / cross-env VAR=1 / dotenv -- ..."""
    r = list(rest)
    if b in ("poetry", "pipenv", "uv", "hatch", "rye", "conda", "pipx"):
        if b == "uv" and r[:2] == ["tool", "run"]:
            r = r[2:]
        elif r and r[0] in ("run", "exec"):
            r = r[1:]
    vf = WRAP_VFLAGS.get(b, set())
    duration = b != "timeout"
    while r:
        a = r[0]
        if a == "--":
            r = r[1:]
        elif is_flag(a):
            if b == "command" and a.lower() in ("-v", "-V"):
                return []
            r = r[2:] if ("=" not in a and a in vf) else r[1:]
        elif VAR_ASSIGN_RE.fullmatch(a):
            r = r[1:]
        elif not duration and re.fullmatch(r"\d+(\.\d+)?[smhd]?", a):
            duration = True
            r = r[1:]
        else:
            break
    return r


# ---- directories (Git Bash, ~, $HOME) -----------------------------------------------------------------------------

def msys_path(s: str) -> str:
    s = s.strip().strip("\"'")
    m = re.match(r"^/(?:mnt/|cygdrive/)?([A-Za-z])(?:/(.*))?$", s)  # Git Bash /d/Repo -> D:/Repo
    return f"{m.group(1).upper()}:/{m.group(2) or ''}" if m else s


def resolve_dir(target: str, cur: str) -> Cwd:
    """The directory a cd / git -C target points to. A target that cannot be expanded keeps its raw text (it will not be a
    directory). Used by evidence_guard, which judges paths by this text; the gate itself reads folders with read_dir."""
    t = target.strip().strip("\"'")
    home = os.path.expanduser("~")
    t = re.sub(r"\$\{?(?:env:)?(?:HOME|USERPROFILE)\}?|%USERPROFILE%", lambda m: home.replace("\\", "/"), t, flags=re.I)
    t = re.sub(r"\$\{?(?:PWD)\}?", str(cur).replace("\\", "/"), t)
    if t == "~" or t.startswith(("~/", "~\\")):
        t = home + t[1:]
    if re.search(r"[$`%]", t) or t == "-":
        return mk_cwd(t, True)  # cannot be resolved
    t = msys_path(t)
    return mk_cwd(os.path.normpath(os.path.join(str(cur), t)), True)


def read_dir(target: str, cur: str) -> Cwd:
    """The directory a cd / git -C target points to, marked `.unknown` when the target cannot be read as written; a
    relative step from an unknown folder is unknown too, only a full absolute target ends that."""
    t = target.strip().strip("\"'")
    home = os.path.expanduser("~")
    # only the plain forms: `${PWD##*}` or `${HOME:-x}` is not the folder. The closing brace may be cut off by then.
    home_re = r"\$(?:env:)?(?:HOME|USERPROFILE)(?![\w:])|\$\{(?:env:)?(?:HOME|USERPROFILE)(?:\}|$)|%USERPROFILE%"
    pwd_re = r"\$PWD(?![\w:])|\$\{PWD(?:\}|$)"
    left = re.sub(pwd_re, "\0", re.sub(home_re, "\0", t, flags=re.I))  # what is left must be readable as written
    lost = getattr(cur, "unknown", False)
    unread = bool(re.search(r"[$`%*?\[{]|![^!]+!", left)) or t == "-" or bool(re.match(r"~[^/\\]", t)) or (lost and bool(re.search(pwd_re, t)))
    t = re.sub(home_re, lambda m: home.replace("\\", "/"), t, flags=re.I)
    t = re.sub(pwd_re, lambda m: str(cur).replace("\\", "/"), t)
    if t == "~" or t.startswith(("~/", "~\\")):
        t = home + t[1:]
    t = msys_path(t)
    # The path is always built from the current folder; whether the folder is known is said by the mark alone.
    return mk_cwd(os.path.normpath(os.path.join(str(cur), t)), True, unread or (lost and not os.path.isabs(t)))


def folder(target: str, cur: str) -> Cwd:
    if not getattr(cur, "plain", False):
        return read_dir(target, cur)
    c = resolve_dir(target, cur)
    c.plain = True
    return c


def script_kind(name: str) -> str:
    """The prohibited kind of a package.json script, or ''. The name as written decides first; PowerShell splits `test,x`
    into words, so a name without a kind is also judged by its first part."""
    n = name.lower()
    return _name_kind(n) or _name_kind(n.lstrip(",").split(",")[0])


def _name_kind(n: str) -> str:
    if re.fullmatch(r"verify([:_.-].*)?", n):
        return "verify"
    if re.fullmatch(r"(lint|eslint|lint[:_.-].*|.*[:_.-]lint)", n):
        return "lint"
    if re.fullmatch(r"(typecheck|type-check|types?|tsc|check-types|tsc[:_.-].*|typecheck[:_.-].*|type-check[:_.-].*)", n):
        return "typecheck"
    if re.fullmatch(r"(test|tests|test[:_.-].*|(unit|e2e|integration)[:_-]?test.*)", n):
        return "test"
    return ""


# ---- classification: each finding is (kind, detail, cwd) ----------------------------------------------------------

def is_teststand(tok: str) -> bool:
    """The runner as a script path (`tools/teststand.py`) or as a module name (`teststand`, `tools.teststand`)."""
    name = tok.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return name in ("teststand.py", "teststand") or name.endswith(".teststand")


def runner_payload(args: list[str], cwd: str, depth: int) -> list[tuple]:
    """The test-stand runner starts the command after `--` on the stand or on this machine: that command is judged
    like one typed here, so a check that is prohibited stays prohibited through the runner."""
    payload = args[args.index("--") + 1:]
    if not payload:
        return []
    # The runner joins the words into one command line for a shell without quoting operators, and a quoted word may
    # itself be a whole command line with escaped quotes. So the payload is judged both ways, as the words given and
    # as the joined line, and every finding counts.
    # (the tokenizer leaves the backslash of an escaped quote at the end of a word: it is dropped with the quote)
    words = [a.replace('\\"', '"').replace("\\'", "'").strip("\"'").rstrip("\\") for a in payload]
    if len(words) == 1:
        return analyze(words[0], cwd, depth + 1, True)  # one word is a whole command line
    # In the joined line a word that is empty or holds a space keeps its quotes, as the runner writes it, so the
    # value of an option stays one word; an operator given as its own word stays bare and splits the line.
    # A word that ends in a backslash or holds an escaped quote is what the tokenizer leaves of ONE quoted command
    # line with inner quotes: then the words are pieces of that line and are joined bare.
    pieces = any(a.endswith("\\") or '\\"' in a or "\\'" in a for a in payload)
    line = " ".join(w if pieces or (w and not re.search(r"\s", w)) else f'"{w}"' for w in words)
    found = classify(words, cwd, depth + 1, True)
    return found + [f for f in analyze(line, cwd, depth + 1, True) if f not in found]


def classify(tokens: list[str], cwd: str, depth: int = 0, command_env: bool = False) -> list[tuple]:
    """Findings for one command, plus the findings for a command handed to the test-stand runner. Whatever starts
    the runner (python with any options, the script itself, a shell, `start`), the words after the first `--` that
    follows `teststand.py` are judged as a command too. The two sets are added, so this can only refuse more."""
    found = classify_plain(tokens, cwd, depth, command_env)
    at = next((i for i, a in enumerate(tokens) if is_teststand(a)), -1)
    if at >= 0 and depth <= 3 and "--" in tokens[at + 1:]:
        found = found + [f for f in runner_payload(tokens[at + 1:], cwd, depth) if f not in found]
    return found


def classify_plain(tokens: list[str], cwd: str, depth: int = 0, command_env: bool = False) -> list[tuple]:
    """Findings for one command (already split). kinds: full-test, named-test, py-script-test, lint, typecheck, verify,
    ci, push, pr-create."""
    if depth > 3:
        return [("full-test", "command nested deeper than 3 levels (substitution or shell -c) cannot be analysed; split it into plain commands", cwd)]  # fail closed: too deep to read is not allowed
    toks = list(tokens)
    while toks and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", toks[0]):
        command_env = True
        toks.pop(0)  # leading VAR=value
    while toks and toks[0] in ("&", "&&", "call", "."):
        toks.pop(0)
    if not toks:
        return []
    b = base(toks[0])
    if PY_VERSIONED_RE.fullmatch(b):
        b = "python"
    rest = toks[1:]

    if b in SHELLS:  # bash -c "npm test", powershell -Command "..."
        for i, a in enumerate(rest):
            if a.lower() in ("-c", "-lc", "-command", "-c", "/c", "/k", "-cmd") and i + 1 < len(rest):
                return analyze(" ".join(rest[i + 1:]), cwd, depth + 1, True)
        return []
    if b in WRAPPERS and b not in ("npx", "pnpx", "bunx"):
        findings = classify(strip_wrapper(b, rest), cwd, depth + 1, True)
        # Unsupported wrapper grammars (for example dotenvx run) must not hide a
        # literal Git push. Discover it only to deny it, never to authorize it.
        if not any(kind == "push" for kind, _, _ in findings):
            for offset, token in enumerate(rest):
                if base(token) == "git":
                    findings.extend(item for item in classify(rest[offset:], cwd, depth + 1, True)
                                    if item[0] == "push")
        return findings
    if b in ("npx", "pnpx", "bunx"):
        return classify(skip_flags(rest, {"-p", "--package", "-c", "--call"}), cwd, depth + 1, True)

    if b == "gh":
        subs, skip = [], False
        for a in rest:
            if skip:
                skip = False
            elif a in ("-R", "--repo"):
                skip = True
            elif not is_flag(a):
                subs.append(a.lower())
        pair = tuple(subs[:2])
        if pair in (("workflow", "run"), ("workflow", "enable"), ("run", "rerun"), ("run", "watch"), ("pr", "checks")):
            return [("ci", "gh " + " ".join(pair), cwd)]
        if pair == ("run", "view") and any(a.lower().startswith("--log") for a in rest):
            return [("ci", "gh run view --log", cwd)]
        if pair == ("pr", "create"):
            return [("pr-create", "gh pr create", cwd)]
        return []

    if b == "git":
        sub, i, gcwd, config_override = "", 0, cwd, False
        while i < len(rest):
            a = rest[i]
            if a == "-C" and i + 1 < len(rest):
                gcwd = folder(rest[i + 1], gcwd)
                i += 2
            elif a.startswith("-C") and len(a) > 2:
                gcwd = folder(a[2:], gcwd)
                i += 1
            elif a in ("-c", "--config-env") and i + 1 < len(rest):
                config_override = True
                i += 2
            elif a.startswith("-c") and a != "-c":
                config_override = True
                i += 1
            elif a in ("--git-dir", "--work-tree", "--namespace") and i + 1 < len(rest):
                config_override = True
                i += 2
            elif a in ("-C", "-c", "--config-env", "--git-dir", "--work-tree", "--namespace"):
                config_override = True
                i += 1
            elif a.startswith(("--config-env=", "--git-dir=", "--work-tree=", "--namespace=")):
                config_override = True
                i += 1
            elif is_flag(a):
                i += 1
            else:
                sub = a.lower()
                i += 1
                break
        if sub == "push":
            args = rest[i:]
            value_options = {"-o", "--push-option", "--receive-pack", "--exec", "--repo"}
            if not any(a in value_options for a in args) and any(a in ("--dry-run", "-n") for a in args):
                return []
            if config_override:
                args = ["--global-config-override", *args]
            if command_env:
                args = ["--command-scoped-env", *args]
            return [("push", PushDetail("git push", args, command_env), gcwd)]
        return []

    if b in PKG:
        args = skip_flags(rest, PKG_VFLAGS)
        if not args:
            return []
        sub, after = args[0].lower(), args[1:]
        if sub in ("test", "t", "tst"):
            named = b == "bun" and only_files(after)
            return [("named-test" if named else "full-test", f"{b} test", cwd)]
        if sub in ("run", "run-script", "run-s", "run-p"):
            after = skip_flags(after, PKG_VFLAGS)
            if not after:
                return []
            script = after[0]
            k = script_kind(script)
            if k == "test":
                return [("full-test", f"{b} run {script}", cwd)]
            if k:
                return [(k, f"{b} run {script}", cwd)]
            return []
        if sub in ("exec", "dlx", "x"):
            return classify(skip_flags(after, PKG_VFLAGS), cwd, depth + 1, True)
        if sub == "workspace" and after:  # yarn workspace <name> <command...>
            return classify([b, *after[1:]], cwd, depth + 1, True)
        if sub == "workspaces":  # yarn workspaces foreach [flags] run test
            a2 = skip_flags(after, PKG_VFLAGS)
            if a2 and a2[0].lower() == "foreach":
                a2 = skip_flags(a2[1:], PKG_VFLAGS)
            return classify([b, *a2], cwd, depth + 1, True) if a2 else []
        k = script_kind(sub)
        if k == "test":
            return [("full-test", f"{b} {sub}", cwd)]
        if k:
            return [(k, f"{b} {sub}", cwd)]
        return classify(args, cwd, depth + 1, True) if b in ("pnpm", "yarn", "bun") else []

    # `ledger.py run-tests` runs the named test files, so it is judged like running them. A path or an interpreter held
    # in a variable or given by a substitution cannot be read, so `run-tests` right after it is judged the same way.
    held = toks[0] in (SUBST, "x") or bool(VAR_REF_RE.search(toks[0]))
    words = [toks[0] if held else b, *rest] if held or b == "ledger.py" else rest if b in PY_BASES else []
    if any(base(w).rsplit(".", 1)[-1] == "ledger" or base(w) == "ledger.py" or VAR_REF_RE.search(w) or w in (SUBST, "x")
           for w, n in zip(words, words[1:]) if n == "run-tests"):
        return [("named-test", "ledger.py run-tests", cwd)]

    # python family: python -m mod ..., python script.py
    if b in PY_BASES:
        args = list(rest)
        mod, margs = "", []
        for j, a in enumerate(args):
            if a == "-m" and j + 1 < len(args):
                mod, margs = args[j + 1], args[j + 2:]
                break
        if mod:
            return classify([mod, *margs], cwd, depth + 1, True) if base(mod) in {
                "pytest", "unittest", "ruff", "flake8", "pylint", "mypy", "pyright", "black", "tsc"} else []
        script = next((a for a in args if not is_flag(a)), "")
        if script:
            if VERIFY_FILE_RE.match(script.replace("\\", "/").rsplit("/", 1)[-1]):
                return [("verify", "verify script " + script.replace("\\", "/").rsplit("/", 1)[-1], cwd)]
            p = script.replace("\\", "/").lower()
            if p.endswith(".py") and (re.search(r"(^|/)test_[^/]*\.py$|_test\.py$", p) or re.search(r"(^|/)tests?/", p)):
                return [("py-script-test", "python test script", cwd)]
        return []

    if b in ("pytest", "py.test"):
        return [("named-test" if only_files(rest) else "full-test", "pytest", cwd)]
    if b == "unittest":
        names = [a for a in rest if not is_flag(a) and a.lower() != "discover"]
        return [("named-test" if names and "discover" not in [a.lower() for a in rest] else "full-test", "unittest", cwd)]
    if b in ("vitest", "jest"):
        targets = rest[1:] if rest[:1] == ["run"] else rest
        bounded = only_files(targets, lambda a: path_like_test(a, cwd))
        return [("named-test" if bounded else "full-test", b, cwd)]
    if b in ("flutter", "dart", "go", "cargo", "playwright", "dotnet", "mvn", "mvnw", "gradle", "gradlew"):
        r = classify_runner(b, rest, cwd)
        if r:
            return r
    if b in ("node", "tsx", "ts-node", "deno"):
        r = script_runtime(b, rest, cwd)
        if r:
            return r
    if b in ("eslint", "eslint_d", "ruff", "flake8", "pylint", "biome"):
        return [("lint", b, cwd)]
    if b in ("mypy", "pyright", "basedpyright"):
        return [("typecheck", b, cwd)]
    if b == "tsc" and any(a.lower() in ("--noemit", "-noemit") for a in rest):
        return [("typecheck", "tsc --noEmit", cwd)]
    if VERIFY_FILE_RE.match(toks[0].replace("\\", "/").rsplit("/", 1)[-1]):
        return [("verify", "verify script " + toks[0].replace("\\", "/").rsplit("/", 1)[-1], cwd)]
    return []


def classify_runner(b: str, rest: list[str], cwd: str) -> list[tuple]:
    """Other test runners (flutter, dart, go, cargo, playwright, dotnet, mvn, gradle): full-test unless a test file is named."""
    args = [a for a in rest if not a.startswith("+")]  # cargo +nightly test
    plain = [a for a in args if not is_flag(a)]
    sub = plain[0].lower() if plain else ""
    after = args[args.index(plain[0]) + 1:] if plain else []
    if b in ("flutter", "dart") and sub == "test":
        named = only_files(after, lambda a: a.lower().endswith(".dart") and looks_like_test(a),
                           frozenset({"--name", "--plain-name", "--tags", "--concurrency"}))
        return [("named-test" if named else "full-test", f"{b} test", cwd)]
    if b == "go" and sub == "test":
        named = only_files(after, lambda a: a.lower().endswith("_test.go"), frozenset({"-run", "-count", "-timeout"}))
        return [("named-test" if named else "full-test", "go test", cwd)]
    if b == "cargo" and sub == "test":
        named = any(a == "--test" or a.startswith("--test=") for a in args)
        return [("named-test" if named else "full-test", "cargo test", cwd)]
    if b == "playwright" and sub == "test":
        return [("named-test" if only_files(after, vflags=frozenset({"--grep", "-g"})) else "full-test", "playwright test", cwd)]
    if b == "dotnet" and sub == "test":
        return [("full-test", "dotnet test", cwd)]
    if b in ("mvn", "mvnw") and "test" in [a.lower() for a in plain]:
        return [("full-test", f"{b} test", cwd)]
    if b in ("gradle", "gradlew") and any(a.lower() == "test" or a.lower().endswith(":test") for a in plain):
        return [("full-test", f"{b} test", cwd)]
    return []


def own_marks(command: str) -> str:
    """The command as given by the caller, unable to hold the mark SUBST or one of LITERAL."""
    return command.translate(_FORGED)


def literal(text: str) -> str:
    """The marks of shell_text as the characters they stand for."""
    return text.translate(_UNMARK)


_PLAIN_RE = re.compile(r"[\w ]{2,}")  # text without a meaning for a shell in any place: copied in one piece


def _mark(text: str, chars: str) -> str:
    return text.translate(str.maketrans({ch: LITERAL[ch] for ch in chars}))


# A here-document operator with its whole delimiter word, which may be quoted in part (`<<E"O"F`).
DOC_RE = re.compile(r"(?<!<)<<(?!<)(-?)[ \t]*((?:\\.|'[^'\n]*'|\"[^\"\n]*\"|[^\s;&|<>()'\"\\])+)")


class _NotPowerShell(Exception):
    """A here-document: PowerShell has none and refuses the whole command, so it is meant for bash."""


class _Doc:
    """One here-document: its end line is the delimiter and nothing else (`<<-` allows tabs before it)."""
    def __init__(self, found):
        self.tabs, word = bool(found.group(1)), found.group(2)
        self.tag = re.sub(r"\\(.)|['\"]", lambda m: m.group(1) or "", word)
        self.expands = not re.search(r"[\\'\"]", word)  # the shell runs a substitution in the body

    def body(self, cmd: str, i: int) -> tuple[str, int]:
        """The body that starts at cmd[i], and where the line after its end starts."""
        start, n = i, len(cmd)
        while i < n:
            end = cmd.find("\n", i)
            end = n if end < 0 else end
            line = cmd[i:end].rstrip("\r")
            if (line.lstrip("\t") if self.tabs else line) == self.tag:
                return cmd[start:i], min(end + 1, n)
            i = end + 1
        return cmd[start:], n


def _subst(cmd: str, i: int, ps: bool) -> tuple[int, str]:
    """The substitution that starts at cmd[i] (`$(`, in bash also a backtick): where it ends by the quoting rules of the
    shell, and its text with a mark for every `<` and every bracket that is only text. So extract_subst, which counts
    brackets, finds the same end, and strip_heredocs leaves it alone; literal() of the text is the command again."""
    n = len(cmd)
    if cmd[i] == "`":
        j = i + 1
        while j < n and cmd[j] != "`":
            j += 2 if cmd[j] == "\\" else 1
        return min(j + 1, n), _mark(cmd[i:j + 1], "<")
    out, stack, docs, j, word = ["$("], [")"], [], i + 2, True
    while j < n:
        if plain := _PLAIN_RE.match(cmd, j):
            out.append(plain.group())
            j, word = plain.end(), cmd[plain.end() - 1] == " "
            continue
        ch, nxt, top = cmd[j], cmd[j + 1:j + 2], stack[-1]
        start, word = word, False
        if top == "'":
            if ch == "'":
                stack.pop()
            out.append(_mark(ch, "<()"))
        elif ch == ("`" if ps else "\\") and nxt:
            out.append(ch + _mark(nxt, "<()"))
            j += 2
            continue
        elif top == "$'":
            if ch == "'":
                stack.pop()
            out.append(_mark(ch, "<()"))
        elif ch == '"':
            stack.pop() if top == ch else stack.append(ch)
            out.append(ch)
        elif ch == "$" and nxt == "(":
            stack.append(")")
            out.append("$(")
            j, word = j + 2, True
            continue
        elif top == '"':
            out.append(_mark(ch, "<()"))
        elif ch == ")":
            stack.pop()
            out.append(ch)
            if not stack:
                return j + 1, "".join(out)
        elif ch == "(":
            stack.append(")")
            out.append(ch)
            word = True
        elif ch == "'":
            stack.append("$'" if not ps and out[-1] == "$" else ch)
            out.append(ch)
        elif ch == "#" and start:
            end = cmd.find("\n", j)
            j = n if end < 0 else end
            continue
        elif ch == "<" and (found := DOC_RE.match(cmd, j)):
            if ps:
                raise _NotPowerShell
            docs.append(_Doc(found))
            out.append(_mark(found.group(), "<()"))
            j = found.end()
            continue
        elif ch == "\n" and docs:
            after = j + 1
            for doc in docs:
                after = doc.body(cmd, after)[1]
            out.append(_mark(cmd[j:after], "<()"))
            docs, j, word = [], after, True
            continue
        else:
            out.append(_mark(ch, "<"))
            word = ch.isspace() or ch in ";&|"
        j += 1
    return n, "".join(out)


def _doc_text(doc: _Doc, body: str, depth: int) -> str:
    """A here-document as strip_heredocs reads it: the body on its own, so a quote in it cannot reach the commands after
    it, the end line, and then the substitutions that the shell runs while it reads the body."""
    text = _bash_text(body, depth + 1) if depth < 2 else body
    text = re.sub(r"(?m)^(?=[ \t]*HERE[ \t]*$)", TEXT, text)
    runs = extract_subst(_mark(body, "\"'"))[1] if doc.expands and ("$(" in body or "`" in body) else []
    return (text.rstrip("\n") + "\n" if body else "") + "HERE\n" + "".join(
        ": $(" + _mark(literal(run), "<()") + ")\n" for run in runs)


def _bash_text(cmd: str, depth: int = 0) -> str:
    """See shell_text. A substitution is a command of its own, read later."""
    out: list[str] = []
    docs: list[_Doc] = []  # the here-documents that start after this line
    i, n, q, word = 0, len(cmd), "", True  # word: the next character starts a word
    sums = -1  # end of the arithmetic `(( ))` read now: `<<` is a shift there
    while i < n:
        if plain := _PLAIN_RE.match(cmd, i):
            out.append(plain.group())
            i, word = plain.end(), cmd[plain.end() - 1] == " "
            continue
        ch, nxt = cmd[i], cmd[i + 1:i + 2]
        start, word = word, False
        if q == "'":
            q = "" if ch == "'" else q
            out.append(_mark(ch, "<"))
        elif q == "$'":
            if ch == "\\" and nxt:
                out.append(LITERAL[nxt] if nxt in "'\\" else ch + _mark(nxt, "<"))
                i += 2
                continue
            q = "" if ch == "'" else q
            out.append(_mark(ch, "<"))
        elif ch == "\\" and nxt:
            if nxt == '"' or nxt == "\\" or (nxt == "'" and not q):
                out.append(LITERAL[nxt])
            elif nxt == "\n":  # a backslash before a line end joins the two lines
                word = start
            else:
                out.append(ch + nxt)
            i += 2
            continue
        elif (ch == "$" and nxt == "(") or ch == "`":
            i, text = _subst(cmd, i, False)
            out.append(text)
            continue
        elif ch == "$" and nxt == "$":
            out.append("$$")  # the process id: a quote after it is an ordinary one
            i += 2
            continue
        elif ch == '"':
            q = "" if q else ch
            out.append(ch)
        elif q:
            out.append(_mark(ch, "<"))
        elif ch == "'":
            q = "$'" if out and out[-1] == "$" else ch
            out.append(ch)
        elif ch == "#" and start:
            end = cmd.find("\n", i)
            i = n if end < 0 else end
            continue
        elif ch == "<" and i < sums:
            out.append(LITERAL[ch])
        elif ch == "<" and (found := DOC_RE.match(cmd, i)):
            docs.append(_Doc(found))
            out.append("<<'HERE'")
            i = found.end()
            continue
        elif ch == "\n" and docs:
            out.append(ch)
            i, word = i + 1, True
            for doc in docs:
                body, i = doc.body(cmd, i)
                out.append(_doc_text(doc, body, depth))
            docs = []
            continue
        else:
            if ch == "(" and nxt == "(" and start and i > sums:
                end = cmd.find("))", i)
                sums = n if end < 0 else end
            out.append(ch)
            word = ch in " \t\n;&|()<>"
        i += 1
    for doc in docs:  # the operator is on the last line: no body
        out.append("\n" + _doc_text(doc, "", depth))
    return "".join(out) + q[-1:]  # a quote left open: the shell runs nothing of it


_PS_QUOTES = str.maketrans({**dict.fromkeys("\u201c\u201d\u201e", '"'), **dict.fromkeys("\u2018\u2019\u201a\u201b", "'")})
_PS_HERE_RE = re.compile(r"@([\"'])[ \t]*\n")
_PS_NAME_RE = re.compile(r"\$\{[^}\n]{0,200}\}")
_PS_RAW_RE = re.compile(r"--%(?=\s)[^\n|]*")


def _ps_escape(ch: str) -> str:
    """What a PowerShell backtick and the character after it mean."""
    if ch in LITERAL:
        return LITERAL[ch]
    if ch == "\n":
        return " "
    return ch if (ch.isalnum() and ch not in "nrt0abefv") or ch in "-_./:=" else TEXT


def _ps_text(cmd: str) -> str:
    """See shell_text. A backslash is an ordinary character in PowerShell, a backtick is the escape."""
    cmd = cmd.translate(_PS_QUOTES).replace("\r\n", "\n").replace("\r", "\n")
    out: list[str] = []
    i, n, q, word = 0, len(cmd), "", True  # word: a `#` here starts a comment
    while i < n:
        if plain := _PLAIN_RE.match(cmd, i):
            out.append(plain.group())
            i, word = plain.end(), cmd[plain.end() - 1] == " "
            continue
        ch, nxt = cmd[i], cmd[i + 1:i + 2]
        start, word = word, False
        if q == "'":
            q = "" if ch == "'" else q
            out.append(ch)
            word = not q
        elif ch == "`":
            out.append(_ps_escape(nxt) if nxt else "")
            word = nxt == "\n"
            i += 2
            continue
        elif ch == "\\":
            out.append("/" if nxt and nxt in "\"'$`" else ch)  # extract_subst would take it for an escape
        elif ch == "$" and nxt == "(":
            i, text = _subst(cmd, i, True)
            out.append(text)
            word = not q
            continue
        elif ch == '"':
            q = "" if q else ch
            out.append(ch)
            word = not q
        elif q:
            out.append(ch)
        elif ch == "'":
            q = ch
            out.append(ch)
        elif ch == "#" and start:
            end = cmd.find("\n", i)
            i = n if end < 0 else end
            continue
        elif ch == "<" and DOC_RE.match(cmd, i):
            raise _NotPowerShell
        elif ch == "<" and nxt == "#":
            end = cmd.find("#>", i + 2)
            out.append(" ")
            i, word = n if end < 0 else end + 2, True
            continue
        elif ch == "@" and (here := _PS_HERE_RE.match(cmd, i)):
            quote = here.group(1)
            end = cmd.find(f"\n{quote}@", here.end() - 1)
            body = cmd[here.end():max(end, here.end())] if end >= 0 else cmd[here.end():]
            if quote == '"':
                body = re.sub(r"`([\s\S])", lambda m: _ps_escape(m.group(1)), body)
                body = re.sub(r"\\(?=[\"'$`])", "/", body)
            out.append(quote + _mark(body, "\"'") + quote)
            i, word = n if end < 0 else end + 3, True
            continue
        elif ch == "$" and nxt == "{" and (name := _PS_NAME_RE.match(cmd, i)):
            out.append(_mark(name.group(), "\"'"))
            i = name.end()
            continue
        elif ch == "-" and start and (raw := _PS_RAW_RE.match(cmd, i)):
            out.append(_mark(raw.group(), "\"'"))  # everything up to the line end or a pipe is given on as it is
            i = raw.end()
            continue
        else:
            out.append(ch)
            word = ch.isspace() or ch in ";&|(){},=+"
        i += 1
    return "".join(out) + q


def shell_text(cmd: str, shell: str) -> str:
    """The command with every quote, escape and comment read by the rules of that shell ("bash" or "ps"): an escaped
    quote and the like become marks (LITERAL), comments go, and a here-document is data. The quotes that are left are
    the real ones, so split_segments, tokenize and extract_subst cannot be misled by one that is only text (B255)."""
    if shell == "bash":
        return strip_heredocs(_bash_text(cmd))
    try:
        return _ps_text(cmd)
    except _NotPowerShell:
        return ""


def extract_subst(cmd: str, mark: str = "x") -> tuple[str, list[str]]:
    """Command substitutions $(...) and `...` (active outside single quotes, also inside double quotes): return the command
    with each replaced by a placeholder, and the inner command texts to analyse on their own."""
    out: list[str] = []
    inners: list[str] = []
    i, n, sq, dq = 0, len(cmd), False, False
    while i < n:
        ch = cmd[i]
        if ch == "\\" and not sq and i + 1 < n:
            out.append(cmd[i:i + 2])
            i += 2
            continue
        if ch == "'" and not dq:
            sq = not sq
        elif ch == '"' and not sq:
            dq = not dq
        elif not sq and ch == "$" and cmd.startswith("$(", i):
            depth, j = 1, i + 2
            while j < n and depth:
                depth += (cmd[j] == "(") - (cmd[j] == ")")
                j += 1
            inners.append(cmd[i + 2:j - 1 if depth == 0 else j])
            out.append(mark)
            i = j
            continue
        elif not sq and ch == "`":
            j = i + 1
            while j < n and cmd[j] != "`":
                j += 2 if cmd[j] == "\\" else 1
            inners.append(cmd[i + 1:j])
            out.append(mark)
            i = j + 1
            continue
        out.append(ch)
        i += 1
    return "".join(out), inners


def strip_case(toks: list[str]) -> list[str]:
    """`case $a in x) cmd` and later branches `y) cmd`: drop the case head / pattern so cmd is classified."""
    if toks and toks[0].lower() == "case":
        for k, t in enumerate(toks):
            if k >= 2 and t.endswith(")") and "in" in [x.lower() for x in toks[:k]]:
                return toks[k + 1:]
        return []
    if toks and len(toks) > 1 and re.fullmatch(r"[^()\s]*\)", toks[0]):
        return toks[1:]
    return toks


PS_COMMON_RE = re.compile(r"-(?:ea|wa|ev|wv|(?:error|warning|information|progress)(?:action|variable))", re.I)
CD_WORDS = ("cd", "pushd", "popd", "set-location", "pop-location", "sl", "chdir")


SYNTAX_RE = re.compile("[\"'`$\\\\#<@\\r\u2018-\u201e]")
_shells: list[str] = []  # not empty while findings_of reads a command by the rules of these shells


def analyze(command: str, cwd: str, depth: int = 0, command_env: bool = False) -> list[tuple]:
    if depth > 3:
        return [("full-test", "command nested deeper than 3 levels (substitution or shell -c) cannot be analysed; split it into plain commands", cwd)]
    if not depth:
        command = own_marks(command)
    if not _shells:
        return _analyze_text(strip_heredocs(command), cwd, depth, command_env)
    found: list[tuple] = []
    for shell in (_shells if not depth else ("bash", "ps")):  # a command inside a command may be for the other shell
        found += [f for f in _analyze_text(shell_text(command, shell), cwd, depth, command_env) if f not in found]
    return found


def _analyze_text(text: str, cwd: str, depth: int, command_env: bool) -> list[tuple]:
    found: list[tuple] = []
    cur = cwd
    plain = getattr(cwd, "plain", False)
    outer, inners = extract_subst(text, "x" if plain else SUBST)
    segments = split_segments(outer)
    scoped_env = command_env or len(segments) > 1
    # a substitution runs where the shell is by then; after a `cd` in the same command that is not followed here
    moved = any(base(w[0]) in CD_WORDS for w in (clean_tokens(tokenize(seg)) for seg in segments) if w)
    for inner in inners:
        found.extend(analyze(literal(inner), mk_cwd(str(cwd), True, True) if moved and not plain else cwd, depth + 1, True))
    for seg in segments:
        toks = clean_tokens([literal(t) for t in tokenize(drop_redirects(seg))])
        toks = clean_tokens(strip_case(toks)) if toks else toks
        if not toks:
            continue
        b = base(toks[0])
        if plain and b in ("cd", "pushd", "set-location", "sl", "chdir") and len(toks) > 1:
            vals = [t for t in toks[1:] if not is_flag(t)]
            if len(vals) > 1 and vals[0].lower() == "/d":
                vals = vals[1:]
            if vals:
                cur = folder(vals[0], cur)
            continue
        if b in CD_WORDS and not plain:
            stop = next((k for k, t in enumerate(toks) if t.startswith("#") or re.match(r"\d*[<>]", t)), len(toks))
            vals = [t for k, t in enumerate(toks[1:stop]) if (t == "-" or not is_flag(t))
                    and not PS_COMMON_RE.fullmatch(toks[k])]  # not the value of -ErrorAction
            if len(vals) > 1 and vals[0].lower() == "/d":  # cmd.exe `cd /d D:\x`
                vals = vals[1:]
            # no target is the home folder or none at all, two are an error in most shells, and popd goes to a folder
            # not written here: none of them is known
            known = len(vals) == 1 and b not in ("popd", "pop-location")
            cur = folder(vals[0], cur) if known else mk_cwd(str(cur), True, True)
            continue
        found.extend(classify(toks, cur, depth, scoped_env))
    return found


def findings_of(command: str, cwd: Cwd, shells: tuple[str, ...] = ("bash", "ps")) -> list[tuple]:
    """Three readings of one command, and a finding of any counts. The strict one knows a word or a folder nobody can
    read; the plain one takes a substitution for an ordinary word (`npm $(echo exec) eslint` runs eslint) and a folder as
    it is written; the third is the strict one on shell_text, for the shells that may run the command. So the strict and
    the third reading can only add refusals."""
    found = analyze(command, cwd)
    plain = mk_cwd(str(cwd), cwd.given)
    plain.plain = True
    found += [f for f in analyze(command, plain) if f not in found]
    if not SYNTAX_RE.search(command):
        return found  # nothing that the third reading could read in another way
    _shells[:] = shells
    try:
        return found + [f for f in analyze(command, cwd) if f not in found]
    except Exception:  # noqa: BLE001  main() would let the command pass and lose what the first two readings found
        log({"verdict": "reading-error", "traceback": traceback.format_exc()[-1500:]})
        return found or [("full-test", "a command whose quotes cannot be read; split it into plain commands", cwd)]
    finally:
        _shells.clear()


# ---- R2: ledger ----------------------------------------------------------------------------------------------------

MISSING_LEDGER = "harness installed but ledger missing"
UNREAD_FOLDER = ("for example after popd, a cd without a target or with two, `cd -`, `cd ~user`, a cd or git -C with a "
                 "variable, a substitution or a glob, or inside $(...) after a cd")
GIT_FAILED = "git could not be run or timed out"  # or failed without saying what the folder is
PUSH_BUDGET_S = 25.0  # all git calls of one push decision together; the client kills the hook after 30 s
_push_deadline: list[float] = []  # set while decide() judges a push
_push_late: list[str] = []  # the git calls of this decision that ran out of time


def _git(args, cwd=None):
    """_agentio.run_git inside the time budget of the push decision; a used-up budget is a failed call (124)."""
    import _agentio
    if not _push_deadline:
        return _agentio.run_git(args, cwd=cwd)
    left = _push_deadline[0] - time.monotonic()
    if left <= 0.1:
        done = subprocess.CompletedProcess(["git", *args], 124, "", "push decision ran out of time")
    else:
        done = _agentio.run_git(args, cwd=cwd, timeout=min(left, _agentio.GIT_TIMEOUT_S))
    if done.returncode == 124:
        _push_late.append(args[0])
    return done


def _is_kind(path, kind) -> bool:
    """kind(st_mode) for an existing path, False only when the path is confirmed absent. An entry that cannot be inspected
    raises, unlike is_file / is_dir / os.path.isdir, which would answer False and look like "no harness here"."""
    try:
        return kind(os.stat(path).st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False


def _no_repository_here(cwd: str) -> bool:
    """True only when the file system confirms it: no GIT_DIR and no `.git` in the folder or above it. A failed
    rev-parse alone proves nothing (unsafe owner, damaged or unreadable repository) and its message may be translated."""
    if os.environ.get("GIT_DIR"):
        return False
    try:
        here = Path(cwd).resolve(strict=True)
        for folder in (here, *here.parents):
            try:
                (folder / ".git").lstat()
            except FileNotFoundError:
                continue  # the only answer that proves absence; os.path.lexists would hide an access error
            return False
    except (OSError, RuntimeError, ValueError):
        return False
    return True


def find_ledger(cwd: str):
    """(ledger_path, why) using the same discovery as the project pre-push hook; ledger_path None with why
    'no harness tools in the repository' = no harness (allowed); None with MISSING_LEDGER = installed, ledger absent (deny);
    None with GIT_FAILED = git gave no answer, so nothing is known about the repository (deny)."""
    top = _git(["rev-parse", "--show-toplevel"], cwd=cwd)
    com = _git(["rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=cwd)
    if {top.returncode, com.returncode} & {124, 127}:
        return None, GIT_FAILED
    if top.returncode != 0 and com.returncode != 0 and _no_repository_here(cwd):
        return None, "not a git repository"
    if top.returncode != 0 or com.returncode != 0 or not top.stdout.strip() or not com.stdout.strip():
        return None, GIT_FAILED
    top_p, common_dir = Path(top.stdout.strip()), Path(com.stdout.strip())
    common = common_dir.parent if common_dir.name == ".git" else common_dir
    installed = _is_kind(common / ".harness-tools" / "ledger.py", stat.S_ISREG) or _is_kind(common / ".harness", stat.S_ISDIR)
    if not installed:
        lp = top_p / "tools" / "ledger.py"
        installed = _is_kind(lp, stat.S_ISREG) and (
            "single source of sprint and task state" in lp.read_text(encoding="utf-8", errors="replace"))
    if not installed:
        hp = _git(["config", "--get", "core.hooksPath"], cwd=cwd)
        if hp.returncode not in (0, 1):  # 1 = the setting is absent; anything else is a failed read
            return None, GIT_FAILED
        hooks = hp.stdout.strip().replace("\\", "/").lower() if hp.returncode == 0 else ""
        installed = ".harness-tools" in hooks
    if not installed:
        return None, "no harness tools in the repository"
    led = Path(os.environ.get("HARNESS_LEDGER") or common / ".harness" / "ledger.json")
    return (led if led.is_file() else None), ("" if led.is_file() else MISSING_LEDGER)


def _safe_find_ledger(cwd: str):
    try:
        if getattr(cwd, "unknown", False) or not _is_kind(str(cwd), stat.S_ISDIR):
            return None, "not a git repository"
        return find_ledger(str(cwd))
    except Exception:  # noqa: BLE001 - nothing is known about the repository: the caller denies
        return None, GIT_FAILED


DELIVERY_FORM = ("git push --no-follow-tags --recurse-submodules=no <remote URL> "
                 "<full approved sha>:refs/heads/<branch>")


def _resolve_outgoing_push(cwd: str, args: tuple[str, ...]):
    """Accept only a push whose every effect is fixed by the command itself (GPT-PM 72cb86f MAJOR-01):
    `git push --no-follow-tags --recurse-submodules=no <URL> <full sha>:refs/heads/<branch>`.
    A URL (not a remote name) means no remote.<name>.* setting (push refspecs, mirror, pushurl) is consulted; the two
    flags override push.followTags and push.recurseSubmodules from any config; the object id cannot move. The URL must
    be the single push URL of a configured remote, and no url.*.insteadOf / pushInsteadOf rewrite may exist.
    Returns ((remote name, destination branch, sha, destination branch, url), None) or (None, reason)."""
    bad = "push form not accepted; use `" + DELIVERY_FORM + "`"
    if "--command-scoped-env" in args or "--global-config-override" in args:
        return None, "wrapped, -c/config-overridden, environment-modified or compound push is unsupported; use " + DELIVERY_FORM
    flags, words = set(), []
    for a in args:
        if a in ("--no-follow-tags", "--recurse-submodules=no", "--porcelain", "--progress", "--quiet", "-q",
                 "--verbose", "-v"):
            flags.add(a)
        elif a.startswith("-") or a.startswith("+"):
            return None, bad + f" (option {a} denied)"
        else:
            words.append(a)
    if not {"--no-follow-tags", "--recurse-submodules=no"} <= flags or len(words) != 2:
        return None, bad
    url, spec = words
    if re.search(r"[$`%*?\[\]\s]", url + spec):
        return None, bad
    # A literal URL only: a scheme URL or scp-like user@host:path, never something git could read as a remote name.
    if not re.fullmatch(r"(?:https|ssh|file)://[^\s]+|[A-Za-z0-9._-]+@[A-Za-z0-9.-]+:[^\s]+", url):
        return None, bad + " (the destination must be a literal https://, ssh://, file:// or user@host:path URL)"
    listing = _git(["remote"], cwd=cwd)
    if listing.returncode:
        return None, "configured remotes cannot be read"
    if url in listing.stdout.split():
        return None, "the destination is also a remote name; use the literal URL"
    owners = []
    for name in listing.stdout.split():
        pushed = _git(["remote", "get-url", "--push", "--all", name], cwd=cwd)
        if pushed.returncode:
            return None, f"the push URL of remote {name} cannot be read, so the destination is not proven unique"
        urls = [u.strip() for u in pushed.stdout.splitlines() if u.strip()]
        if url in urls:  # also a remote that has the URL among several
            owners.append(urls)
    if owners != [[url]]:
        return None, "the URL must be the single push URL of exactly one configured remote"
    rewrite = _git(["config", "--get-regexp", r"^url\..*\.(insteadof|pushinsteadof)$"], cwd=cwd)
    if rewrite.returncode not in (0, 1) or rewrite.stdout.strip():
        return None, "url.*.insteadOf / pushInsteadOf is configured or unreadable; it can redirect the push URL"
    if ":" not in spec:
        return None, bad + " (implicit destination is not accepted)"
    src, dst = spec.split(":", 1)
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", src):
        return None, bad + " (source must be the full commit id, not a branch or HEAD)"
    if not re.fullmatch(r"refs/heads/[A-Za-z0-9._/-]+", dst):
        return None, bad + " (deletions and non-branch destinations are denied)"
    resolved = _git(["rev-parse", "--verify", src + "^{commit}"], cwd=cwd)
    if resolved.returncode or resolved.stdout.strip() != src:
        return None, "outgoing source is not an existing commit"
    branch = dst[len("refs/heads/"):]
    return (url, branch, src, branch), None


def push_problems(cwd: str, fallback: str = "", args: tuple[str, ...] | None = None) -> list[str] | None:
    """What is missing for a push or PR; [] = allowed; None = no harness ledger (allowed, logged).
    A target given in the command (cd / git -C) that is not a git repository falls back to the session cwd; if that is no
    harness repo either, the push is denied (an unresolved target is never "no harness")."""
    led, why = _safe_find_ledger(cwd)
    if led is None and why == "not a git repository" and getattr(cwd, "unknown", False):
        last = str(cwd).replace(SUBST, "$(...)")[:120]
        return ["the folder this command runs in cannot be read from the command (" + UNREAD_FOLDER + f"; read as far as `{last}`"
                "), so the push target "
                "cannot be resolved to a git repository and session-repository fallback is denied; use a plain absolute path or run "
                "the command from the repository"]
    if led is None and why == "not a git repository" and getattr(cwd, "given", False):
        if args is not None:
            return [f"the explicit push target `{str(cwd)[:120]}` cannot be resolved to a git repository; session-repository fallback is denied"]
        led, why2 = _safe_find_ledger(fallback) if fallback else (None, "")
        if led is None:
            return [f"the push target `{str(cwd)[:120]}` cannot be resolved to a git repository (use a plain absolute path "
                    "or run the command from the repository)"]
        cwd = fallback
        why = why2
    if led is None and why == GIT_FAILED:
        return ["git could not be run or timed out, or it could not read the repository, so the repository and its ledger "
                "cannot be checked; try again"]
    if led is None and why == MISSING_LEDGER:
        return ["harness installed but .harness/ledger.json missing; restore it (ledger_sync) before push"]
    if led is None:
        return None
    try:
        if args is None:
            return _ledger_problems(str(cwd), led)
        return _outgoing_ledger_problems(str(cwd), led, args)
    except Exception:  # noqa: BLE001 - a broken ledger fails closed
        return ["ledger unreadable or malformed"]


def remote_refs(text: str) -> tuple[dict[str, str], dict[str, str]] | None:
    """The answer of `git ls-remote --symref` as ({ref: commit id}, {symbolic ref: its target}); None when a line is
    neither of the two or a name is given twice, because then the whole answer cannot be trusted."""
    tips: dict[str, str] = {}
    links: dict[str, str] = {}
    if text and not text.endswith("\n"):
        return None  # cut off: the last name may be only the beginning of one
    for line in text.splitlines():
        m = re.fullmatch(r"(?:([0-9a-f]{40}|[0-9a-f]{64})|ref:[ \t]+(\S+))[ \t]+(\S+)", line)
        known = links if m and m[2] else tips
        if not m or m[3] in known:
            return None
        known[m[3]] = m[1] or m[2]
    return tips, links


def _outgoing_ledger_problems(cwd: str, led: Path, args: tuple[str, ...]) -> list[str]:
    resolved, error = _resolve_outgoing_push(cwd, args)
    if error:
        return [error]
    remote, branch, sha, destination = resolved
    try:
        data = json.loads(led.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return ["ledger unreadable or malformed"]
    if not isinstance(data, dict) or not isinstance(data.get("sprints", []), list):
        return ["ledger unreadable or malformed"]
    approval = data.get("approval")
    request_id = approval.get("request_id") if isinstance(approval, dict) else None
    if not isinstance(request_id, str) or not re.fullmatch(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", request_id):
        return ["no correlated GPT-PM approval is recorded for the outgoing commit"]
    if approval.get("head") != sha:
        return ["recorded GPT-PM approval head does not equal the outgoing source commit"]
    # Trusted, Harness-owned verifier: the project's own files are read as data, never executed (BLOCKER-01).
    common = _git(["rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=cwd)
    if common.returncode or not common.stdout.strip():
        return ["repository root cannot be resolved for PM approval verification"]
    common_path = Path(common.stdout.strip())
    repo_root = common_path.parent if common_path.name == ".git" else common_path
    if any(not isinstance(s, dict) for s in data["sprints"]):
        return ["ledger unreadable or malformed"]
    active = next((s for s in data["sprints"] if s.get("state") != "closed" and s.get("branch") == branch), None)
    if active is not None and not isinstance(active.get("id"), str):
        return ["active sprint has no id"]
    import _pm_approval
    reply, why, lines = _pm_approval.find_pm_approve(request_id, sha, data.get("project") or repo_root.name, repo_root,
                                                    sprint_id=active["id"] if active is not None else None)
    if not reply or approval.get("reply_id") != reply:
        return [why or "outgoing SHA has no matching recorded GPT-PM reply id"]
    if active is not None:
        # The sprint review must match the integration state that is live now (MAJOR-03): TARGET is the remote's
        # current main/master tip and BASE is the merge-base of the outgoing commit with it.
        # One call for the tips and the default branch: a second round trip can use up the time budget.
        live = _git(["ls-remote", "--symref", remote, "HEAD", "refs/heads/main", "refs/heads/master"], cwd=cwd)
        if live.returncode == 124:
            return ["the push decision ran out of time while reading the remote's main/master tip; try again"]
        unread = ["the remote's main/master tip cannot be read as exactly one ref"]
        answer = None if live.returncode else remote_refs(live.stdout)
        if answer is None:
            return unread
        tips, links = answer
        primary = [ref for ref in ("refs/heads/main", "refs/heads/master") if ref in tips]
        default = links.get("HEAD", "")
        if default in ("refs/heads/main", "refs/heads/master") and tips.get("HEAD", "") != tips.get(default):
            return unread  # HEAD and the branch it names are read in one answer, so they must agree
        if len(primary) == 2:
            # Both main and master exist (a stale one left behind): the target is the remote's default branch,
            # read from its HEAD symref; anything else than exactly main or master fails closed.
            if default not in primary:
                return ["the remote has both main and master and its default branch cannot be read as one of them"]
            primary = [default]
        if len(primary) != 1:
            return unread
        live_ref, tip = primary[0], tips[primary[0]]
        if tip != lines["target"]:
            return [f"approved TARGET {lines['target'][:12]} is not the live {live_ref} tip {tip[:12]}: re-review the sprint"]
        mb = _git(["merge-base", sha, tip], cwd=cwd)
        if mb.returncode or not mb.stdout.strip():
            return [f"merge-base with the remote {live_ref} tip cannot be computed (fetch it first)"]
        if mb.stdout.strip().lower() != lines["base"]:
            return [f"approved BASE {lines['base'][:12]} is not the merge-base {mb.stdout.strip()[:12]} with the live tip"]
    if active is None:
        # A published primary tip may synchronize a main/master target once all rules are satisfied.
        if destination not in ("main", "master"):
            return [f"outgoing source branch {branch or '(detached HEAD)'} does not match an active sprint branch"]
        primary = _git(["ls-remote", remote, "refs/heads/main", "refs/heads/master"], cwd=cwd)
        target = _git(["ls-remote", remote, "refs/heads/" + destination], cwd=cwd)
        primary_rows = [line.split() for line in primary.stdout.splitlines()]
        target_rows = [line.split() for line in target.stdout.splitlines()]
        if (primary.returncode or target.returncode
                or any(len(row) != 2 or not re.fullmatch(r"[0-9a-fA-F]{40,64}", row[0])
                       or row[1] not in ("refs/heads/main", "refs/heads/master") for row in primary_rows)
                or not any(row[0].lower() == sha.lower() for row in primary_rows)):
            return ["unknown sprint branch is not an exact published main/master tip"]
        if (len(target_rows) != 1 or len(target_rows[0]) != 2
                or target_rows[0][1] != "refs/heads/" + destination
                or not re.fullmatch(r"[0-9a-fA-F]{40,64}", target_rows[0][0])):
            return ["published-primary sync requires exactly one existing, well-formed main/master destination ref"]
        ancestor = _git(["merge-base", "--is-ancestor", target_rows[0][0], sha], cwd=cwd)
        if ancestor.returncode:
            return ["remote destination is not a resolvable ancestor of the published main/master tip"]
        return []
    if destination in ("main", "master") and branch not in ("main", "master"):
        return ["an active sprint branch cannot target protected main/master"]
    return _sprint_task_problems(active)


def _sprint_task_problems(sprint: dict) -> list[str]:
    """Fail closed on malformed task or blocked-marker data for either push path."""
    sprint_id = sprint.get("id")
    tasks = sprint.get("tasks")
    if not isinstance(tasks, list):
        return [f"sprint {sprint_id} has invalid tasks: expected a list"]
    if any(not isinstance(task, dict) for task in tasks):
        return [f"sprint {sprint_id} has invalid tasks: expected each task to be an object"]

    import _agentio
    open_ = []
    for task in tasks:
        blocked = task.get("blocked")
        if blocked is not None and blocked is not False and not _agentio.valid_blocked_marker(blocked):
            return [f"sprint {sprint_id} has invalid blocked marker for task {task.get('id')}"]
        if task.get("state") in _agentio.DISPOSITION_STATES and not _agentio.valid_disposition(task):
            return [f"sprint {sprint_id} has a {task.get('state')} task without a recorded disposition: {task.get('id')}"]
        if (task.get("state") in ("verified", "done") or isinstance(blocked, dict)
                or _agentio.valid_disposition(task)):
            continue
        open_.append(f"{task.get('id')} ({task.get('state')})")

    if open_:
        return [f"sprint {sprint_id} has tasks that are neither verified/done nor explicitly blocked or dispositioned: "
                + ", ".join(open_[:12]) + (" ..." if len(open_) > 12 else "")]
    return []


def _ledger_problems(cwd: str, led: Path) -> list[str]:
    try:
        data = json.loads(led.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return ["ledger unreadable or malformed"]
    if not isinstance(data, dict):
        return ["ledger unreadable or malformed"]
    approval = data.get("approval")
    sprints = data.get("sprints", [])
    if (approval is not None and not isinstance(approval, dict)) or not isinstance(sprints, list):
        return ["ledger unreadable or malformed"]
    problems: list[str] = []
    h = _git(["rev-parse", "--verify", "HEAD^{commit}"], cwd=cwd)
    head = h.stdout.strip() if h.returncode == 0 else ""
    ap = ((approval or {}).get("head") or "")
    if not isinstance(ap, str):
        return ["ledger unreadable or malformed"]
    if not ap:
        problems.append("no GPT-PM approval is recorded in the ledger (run the gpt-pm-gate skill, then `ledger.py approve`)")
    elif not (approval or {}).get("request_id"):
        problems.append("the recorded approval has no PM Bridge request id, so it was never checked against a GPT-PM "
                        "reply; record it again with `ledger.py approve --request-id <id>`")
    elif not head:
        problems.append("HEAD cannot be resolved, so the approval cannot be checked against it")
    elif ap != head:
        problems.append(f"the GPT-PM approval is bound to {ap[:12]}, not to the current HEAD {head[:12]} "
                        "(a new commit removes the approval; run gpt-pm-gate again)")
    # S40 (operator 2026-11-19, first made as S30 on 2026-11-16): the sprint of the pushed work is the unclosed sprint
    # whose `branch` equals the branch checked out where the push runs (same rule as tools/ledger.py active_sprint, S27);
    # when no sprint names that branch, or the branch cannot be told (detached HEAD), the first unclosed sprint decides
    # as before.
    unclosed = [s for s in data.get("sprints", []) if isinstance(s, dict) and s.get("state") != "closed"]
    b = _git(["symbolic-ref", "-q", "HEAD"], cwd=cwd)
    if b.returncode == 0:
        ref_lines = b.stdout.splitlines()
        if (len(ref_lines) != 1 or not ref_lines[0]
                or ref_lines[0] != ref_lines[0].strip()):
            problems.append("cannot determine checked-out branch for sprint selection: "
                            "git symbolic-ref returned invalid output (expected one full branch ref line)")
            return problems
        full_ref = ref_lines[0]
        heads_prefix = "refs/heads/"
        if not full_ref.startswith(heads_prefix) or full_ref == heads_prefix:
            problems.append("cannot determine checked-out branch for sprint selection: "
                            "git symbolic-ref did not return a refs/heads/ branch")
            return problems
        valid_ref = _git(["check-ref-format", full_ref], cwd=cwd)
        if valid_ref.returncode != 0:
            detail = valid_ref.stderr.strip()[:160]
            suffix = f": {detail}" if detail else ""
            problems.append("cannot determine checked-out branch for sprint selection: "
                            f"invalid branch ref{suffix}")
            return problems
        branch = full_ref[len(heads_prefix):]
    elif b.returncode == 1 and b.stdout == "" and b.stderr == "":
        # `symbolic-ref -q HEAD` returns 1 with empty output for a normal detached HEAD.
        branch = ""
    else:
        detail = b.stderr.strip()[:160]
        suffix = f": {detail}" if detail else ""
        problems.append(f"cannot determine checked-out branch for sprint selection: "
                        f"git symbolic-ref exited {b.returncode}{suffix}")
        return problems
    sprint = next((s for s in unclosed if branch and s.get("branch") == branch), None) or (unclosed[0] if unclosed else None)
    if sprint:
        problems.extend(_sprint_task_problems(sprint))
    return problems


# ---- decision ------------------------------------------------------------------------------------------------------

def log(rec: dict) -> None:
    try:
        import _agentio
        d = _agentio.state_dir("rules_gate")
        with (d / "gate.log").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), **rec}, ensure_ascii=False) + "\n")
    except Exception:
        pass


def deny(reason: str) -> None:
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                             "permissionDecisionReason": reason}}, ensure_ascii=False))


def decide(data: dict) -> str | None:
    """Deny reason, or None to allow. A substitution is shown as `$(...)`, never as the internal mark."""
    reason = _judge(data)
    return re.sub(re.escape(SUBST), lambda _m: "$(...)", reason, flags=re.I) if reason else reason


def _judge(data: dict) -> str | None:
    import _agentio
    command = _agentio.shell_command(data) or str(_agentio.tool_input(data).get("script") or "")
    if not command.strip():
        return None
    agent = str(data.get("agent_type") or "")
    cwd = mk_cwd(str(data.get("cwd") or os.getcwd()), False)
    # Claude Code names the shell; under the other names (Codex on Windows runs PowerShell as "Bash") it can be either
    shells = (("ps",) if _agentio.tool_name(data) == "PowerShell" else
              ("bash",) if _agentio.client(data) == "claude" and _agentio.tool_name(data) == "Bash" else ("bash", "ps"))
    findings = findings_of(command, cwd, shells)
    for kind, detail, fcwd in findings:
        if kind == "full-test":
            if detail.startswith("node --run ") and VAR_REF_RE.search(detail[len("node --run "):]):
                return (f"{RULE4}: the script of `{detail}` cannot be read from the command, so it may be a prohibited one. "
                        "Write its name. " + ALTERNATIVE)
            hint = (" If you did name a file: the folder this command runs in cannot be read from the command ("
                    + UNREAD_FOLDER + "), use a plain path." if getattr(fcwd, "unknown", False) else "")
            return (f"{RULE4}: `{detail}` would run a whole test suite. Name the specific test file instead.{hint} "
                    + ALTERNATIVE)
        if kind in ("lint", "typecheck", "verify"):
            word = {"lint": "lint", "typecheck": "typecheck", "verify": "a verify script"}[kind]
            return f"{RULE4}: `{detail}` is {word}, which is prohibited. " + ALTERNATIVE
        if kind == "ci":
            return (f"{RULE4}: `{detail}` starts or reads CI, which is prohibited (CI is off; workflows are "
                    "workflow_dispatch only and nobody runs them). Do not trigger or read CI results; run the task's "
                    "named test files through a test agent instead.")
        if kind == "named-test" and agent not in TEST_AGENTS:
            who = f"the subagent `{agent}`" if agent else "the main session"
            return (f"{RULE4}: `{detail}` with named test files may be run only by functional-test-reviewer, tdd-guide or "
                    f"e2e-runner, not by {who}. " + ALTERNATIVE)
        if kind == "py-script-test" and agent and agent not in TEST_AGENTS:
            return (f"{RULE4}: running a test script is allowed only for the main session or a test agent, not for the "
                    f"subagent `{agent}`. " + ALTERNATIVE)
    deadline = time.monotonic() + PUSH_BUDGET_S
    for kind, detail, fcwd in findings:
        if kind in ("push", "pr-create"):
            _push_deadline[:] = [deadline]
            _push_late.clear()
            try:
                probs = push_problems(fcwd, cwd, getattr(detail, "args", None) if kind == "push" else None)
            finally:
                _push_deadline.clear()
            if not probs and time.monotonic() > deadline:  # the last answer came too late to be trusted
                probs = ["the push decision ran out of time; try again"]
            elif probs and _push_late and not any(p.startswith("the push decision ran out of time") for p in probs):
                probs = [f"the push decision ran out of time in `git {_push_late[0]}`; try again (what follows may only be "
                         "a result of that)", *probs]
            if probs is None:
                log({"verdict": "allow-no-ledger", "kind": kind, "cwd": fcwd})
                continue
            if probs:
                gate = ("actual outgoing commit" if kind == "push" else "current HEAD")
                return (f"Operator rule (one PR per sprint, push and PR only after GPT-PM approval of the {gate} and every "
                        f"matching sprint task verified): `{detail}` is denied. Missing: " + "; ".join(probs) + ".")
    return None


def main() -> int:
    import _agentio  # outside the try: if it cannot be loaded, the runner refuses the call
    try:
        data = _agentio.read_stdin()
        if not _agentio.is_shell(data):
            return 0
        reason = decide(data)
        if reason:
            log({"verdict": "deny", "agent": str(data.get("agent_type") or ""), "reason": reason[:160]})
            deny(reason)
    except Exception:
        log({"verdict": "hook-error", "traceback": traceback.format_exc()[-1500:]})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
