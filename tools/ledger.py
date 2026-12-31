"""Task ledger: the single source of sprint and task state (.harness/ledger.json).

Two planning levels only: sprint -> tasks. Stdlib only. Run `python .harness-tools/ledger.py -h`.
The ledger lives next to the main checkout (git common dir), so every worktree sees the same one.
Kill switch for the push check: HARNESS_SKIP_APPROVAL=1 (recorded as an event, shown in the report).

Git answers that cannot change (a commit's parents and time, the diff between two trees, a commit's file list) are
read in bulk and kept only while one command runs; nothing of them is written to disk. Refs, HEAD, the work tree,
config and remotes are always asked afresh. Full object ids are asked from one `git cat-file --batch-command` that is
open only while a command runs. HARNESS_LEDGER_BULK=off asks git one question per process instead.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import stat
from contextlib import contextmanager
from pathlib import Path

STATES = ["todo", "in_progress", "implemented", "not_run", "verified", "done", "failed"]
RISKS = ["trivial", "local", "multi-module", "risky"]
TASK_LINE = re.compile(r"^Tasks?:\s*([A-Za-z0-9_.-]+(?:\s*,\s*[A-Za-z0-9_.-]+)*)\s*$", re.M)

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except (AttributeError, ValueError):
    pass


class GitError(RuntimeError):
    pass


def git(*args, cwd=None, check=True) -> str:
    env = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")} if cwd else None
    try:
        r = subprocess.run(["git", *args], capture_output=True, text=True, encoding="utf-8", errors="replace", cwd=cwd, env=env)
    except FileNotFoundError as e:
        raise GitError("git not found on PATH") from e
    if check and r.returncode != 0:
        raise GitError(f"git {' '.join(args)} failed: {r.stderr.strip()}")
    return r.stdout.strip()


# ---- immutable git answers (B109) -----------------------------------------
# Only questions whose arguments are full object ids are answered from here, for the life of one command. Every doubt
# (missing object, shallow/grafted/replaced history, git error, output that is not exactly as expected) goes to the
# original single git call.

FULL_ID_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
RAW_META_RE = re.compile(rb":[0-7]{6} [0-7]{6} ([0-9a-f]{40}|[0-9a-f]{64}) ([0-9a-f]{40}|[0-9a-f]{64}) [ADMT]")


# The end mark of a `diff-tree --stdin` request: git copies a stdin line that does not start with an object id to stdout,
# so it comes back only after every item before it was answered. Output cut anywhere, even between two complete sections
# with exit code 0, lacks it, and the whole batch is dropped.
BATCH_END = "\x02harness-end-of-batch\n"


def _full(*ids) -> bool:
    return all(isinstance(i, str) and FULL_ID_RE.fullmatch(i) for i in ids)


def _git_bytes(args: list[str], stdin: str | None = None) -> bytes | None:
    """stdout of a successful git call, else None."""
    try:
        r = subprocess.run(["git", *args], capture_output=True, input=None if stdin is None else stdin.encode("ascii"))
    except OSError:
        return None
    return r.stdout if r.returncode == 0 else None


def _text(raw: bytes) -> str:
    """The decoding git() applies (utf-8 with replacement, universal newlines)."""
    return raw.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")


def _raise(error: OSError):
    raise error


class _Session:
    """One `git cat-file --batch-command` that stays open while a ledger command runs and answers its questions about
    full object ids, instead of one git process per question. What a name such as HEAD points to is never asked here.
    Any answer that is not exactly as expected, silence, and the end of the process close it for good: the caller gets
    None and asks git in the old way."""

    AT_ONCE = 50  # requests written before the answers are read: at most 50 * 74 bytes, less than the 4096 bytes an
    #               empty pipe takes, so writing never waits for git
    SILENCE_S = 10.0  # for one group of answers; then the process is ended, which ends the waiting read. Well below
    #                    the 30 s another writer waits for the ledger lock
    LARGEST = 10_000_000  # bytes of one commit
    COMMITTER_RE = re.compile(rb"committer [^\n]*> ([0-9]{1,15}) [+-][0-9]{4}")

    def __init__(self):
        self.proc, self.closed = None, False

    def ask(self, verb: str, names: list[str]) -> list[tuple[list[str], bytes]] | None:
        """[(words of the answer line, content)] for `verb` (info or contents) of every name, in order."""
        found, watch = [], None
        try:
            for at in range(0, len(names), self.AT_ONCE):
                part = names[at:at + self.AT_ONCE]
                if self.closed:
                    return None
                if self.proc is None:
                    self.proc = subprocess.Popen(["git", "cat-file", "--batch-command"], stdin=subprocess.PIPE,
                                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                                 env={**os.environ, "GIT_NO_REPLACE_OBJECTS": "1"})
                watch = threading.Timer(self.SILENCE_S, self._end, [self.proc])
                watch.daemon = True
                watch.start()
                self.proc.stdin.write("".join(f"{verb} {n}\n" for n in part).encode("ascii"))
                self.proc.stdin.flush()
                for name in part:
                    line = self.proc.stdout.readline()
                    if not line.endswith(b"\n"):
                        raise ValueError("the answer ended")
                    words, content = line.decode("ascii").split(), b""
                    if words != [name, "missing"] and not (len(words) == 3 and words[0] == name
                                                           and re.fullmatch("[0-9]{1,18}", words[2])):
                        raise ValueError("not an answer to this question")
                    if verb == "contents" and len(words) == 3:
                        if int(words[2]) > self.LARGEST:
                            raise ValueError("too large")
                        content = self.proc.stdout.read(int(words[2]) + 1)
                        if len(content) != int(words[2]) + 1 or not content.endswith(b"\n"):
                            raise ValueError("the content was cut")
                        content = content[:-1]
                    found.append((words, content))
                watch.cancel()
        except (OSError, ValueError):
            self.close()
            return None
        finally:
            if watch:
                watch.cancel()
        return found

    def commits(self, ids: list[str]) -> dict[str, tuple[int, str, tuple[str, ...]]] | None:
        """id -> (commit time, tree, parents). The content must hash to the id, so a changed or cut one is never used."""
        rows = self._parse(ids, self.ask("contents", ids) or [])
        if rows is None:
            self.close()
        return rows

    def _parse(self, ids, answers) -> dict[str, tuple[int, str, tuple[str, ...]]] | None:
        if len(answers) != len(ids):
            return None
        rows = {}
        for i, (words, content) in zip(ids, answers):
            digest = hashlib.new("sha1" if len(i) == 40 else "sha256", b"commit %d\0" % len(content) + content)
            if words[:2] != [i, "commit"] or digest.hexdigest() != i:
                return None
            header = content.split(b"\n\n", 1)[0].split(b"\n")
            parents = []
            for line in header[1:]:
                if not line.startswith(b"parent "):
                    break
                parents.append(line[7:].decode("ascii", "replace"))
            when = [m for m in map(self.COMMITTER_RE.fullmatch, header) if m]
            tree = header[0][5:].decode("ascii", "replace")
            if (not header[0].startswith(b"tree ") or not _full(tree, *parents) or len(when) != 1
                    or any(len(x) != len(i) for x in (tree, *parents))):
                return None  # an unusual commit: git reads it
            rows[i] = (int(when[0][1]), tree, tuple(parents))
        return rows

    @staticmethod
    def _end(proc) -> None:
        """End the process and what it started: `git` on PATH can be a launcher whose child holds the pipe."""
        if os.name == "nt":
            try:
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
            except (OSError, subprocess.SubprocessError):
                pass
        proc.kill()

    def close(self) -> None:
        proc, self.proc, self.closed = self.proc, None, True
        if proc is None:
            return
        try:
            proc.stdin.close()  # git ends when its input ends
        except OSError:
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self._end(proc)
            proc.wait()
        proc.stdout.close()


class _Repo:
    """What one command has learned about one repository. `usable` is False when answers must not be remembered."""

    def __init__(self, common: Path):
        self.common = common
        # none for a program that imports this file, and none for what decides about a delivery (WITHOUT_SESSION)
        self.session = _Session() if _COMMAND and _COMMAND[0] not in WITHOUT_SESSION and git is _GIT else None
        self.usable = self._plain_history()
        self.commits: dict[str, tuple[int, str, tuple[str, ...]]] = {}  # id -> (commit time, tree, parents)
        self.present: dict[str, bool] = {}  # id -> it is a commit in this repository now
        self.answers: dict[str, bytes] = {}
        self.generation: dict[str, int] = {}

    def _plain_history(self) -> bool:
        if any(os.environ.get(k) for k in ("GIT_REPLACE_REF_BASE", "GIT_GRAFT_FILE", "GIT_SHALLOW_FILE")):
            return False
        if (self.common / "shallow").exists() or (self.common / "info" / "grafts").exists():
            return False
        if self.session and not any(k.startswith("GIT_REF") for k in os.environ):
            try:  # the two places where git keeps refs as files; any file there, also a broken one, counts
                if b"refstorage" not in (self.common / "config").read_bytes().lower() and not (self.common / "reftable").exists():
                    packed, folder = self.common / "packed-refs", self.common / "refs" / "replace"
                    if packed.exists() and b" refs/replace/" in packed.read_bytes():
                        return False
                    if not os.path.lexists(folder):
                        return True
                    return not any(names for _, _, names in os.walk(folder, onerror=_raise, followlinks=True))
            except OSError:
                pass  # ask git
        replaced = _git_bytes(["for-each-ref", "--count=1", "--format=%(objectname)", "refs/replace"])
        return replaced is not None and not replaced.strip()

    # -- commit graph ----------------------------------------------------------

    def know(self, ids) -> None:
        """Find out which ids are commits here now, and read the history of those not yet in the graph."""
        ask = [i for i in dict.fromkeys(ids) if _full(i) and i not in self.present]
        if not ask:
            return
        answers = self.session.ask("info", ask) if self.session else None
        if answers is not None:
            rows = [words for words, _ in answers]
        else:
            out = _git_bytes(["cat-file", "--batch-check"], "".join(i + "\n" for i in ask))
            rows = [] if out is None or not out.endswith(b"\n") else [line.split() for line in _text(out).splitlines()]
        if len(rows) != len(ask) or any(row[:1] != [i] for row, i in zip(rows, ask)):  # one answer per id, in order
            return
        self.present.update(dict.fromkeys(ask, False))  # forgotten when the lock is taken (_under_lock)
        for parts in rows:
            if len(parts) == 3 and parts[1] == "commit":
                self.present[parts[0]] = True
        missing = [i for i in ask if self.present.get(i) and i not in self.commits]
        if missing and not self._walk_history(missing):
            # what is already in the graph (and still exists) has its whole history there, so it need not be read again
            known = [i for i, ok in self.present.items() if ok and i in self.commits]
            if not self._read_history(missing, known):
                self._read_history(missing, [])

    WALK_LIMIT = 64  # commits read one by one through the session; a longer history is one rev-list

    def _walk_history(self, wanted: list[str]) -> bool:
        """Read `wanted` and every ancestor not in the graph yet through the open session. False: nothing was added."""
        rows, level = {}, list(wanted)
        while level and self.session:
            if len(rows) + len(level) > self.WALK_LIMIT:
                return False
            found = self.session.commits(level)
            if found is None:
                return False
            rows.update(found)
            level = [p for p in dict.fromkeys(p for row in found.values() for p in row[2])
                     if p not in rows and p not in self.commits]
        if level:
            return False
        self.commits = {**self.commits, **rows}
        return True

    def _read_history(self, wanted: list[str], known: list[str]) -> bool:
        out = _git_bytes(["rev-list", "--no-commit-header", "--format=%H %ct %T %P", "--ignore-missing", "--stdin"],
                         "".join(i + "\n" for i in wanted) + "".join("^" + i + "\n" for i in known))
        # A cut answer cannot pass the closure check below: every listed commit is wanted or an ancestor of a wanted one,
        # so a missing line leaves a wanted id or a listed parent unknown. The final line end rules out a cut inside a
        # line, which could drop a second parent.
        if out is None or not out.endswith(b"\n"):
            return False
        rows = {}
        try:
            for line in _text(out).splitlines():
                i, ts, tree, *parents = line.split()
                rows[i] = (int(ts), tree, tuple(parents))
        except ValueError:
            return False
        merged = {**self.commits, **rows}
        if any(i not in merged for i in wanted) or any(p not in merged for row in rows.values() for p in row[2]):
            return False
        self.commits = merged
        return True

    def commit(self, i: str) -> tuple[int, str, tuple[str, ...]] | None:
        """(time, tree, parents) of a commit that exists in this repository, else None."""
        if not self.usable or not _full(i):
            return None
        self.know([i])
        row = self.commits.get(i) if self.present.get(i) else None
        if row:  # the parents of an existing commit exist too (shallow history is never remembered)
            for p in row[2]:
                self.present.setdefault(p, True)
        return row

    def _generation_of(self, i: str) -> int:
        gen, stack = self.generation, [i]
        while stack:
            node = stack[-1]
            todo = [p for p in self.commits[node][2] if p not in gen]
            if todo:
                stack += todo
                continue
            stack.pop()
            gen[node] = 1 + max((gen[p] for p in self.commits[node][2]), default=0)
        return gen[i]

    def reaches(self, a: str, b: str) -> bool:
        """a is b or an ancestor of b. Both are in the graph. An ancestor always has a lower generation number."""
        low = self._generation_of(a)
        self._generation_of(b)
        seen, stack = {b}, [b]
        while stack:
            node = stack.pop()
            if node == a:
                return True
            for p in self.commits[node][2]:
                if p not in seen and self.generation[p] >= low:
                    seen.add(p)
                    stack.append(p)
        return False

    # -- diffs ------------------------------------------------------------------

    def tree_diffs(self, pairs) -> None:
        """Read the raw diff of every (base commit, target commit) pair not yet known, in one git call."""
        want = {}
        pairs = list(pairs)
        self.know([i for pair in pairs for i in pair])
        for base, target in pairs:
            b, t = self.commit(base), self.commit(target)
            if b and t and b[1] != t[1] and f"raw {b[1]} {t[1]}" not in self.answers:
                want[f"{b[1]} {t[1]}"] = None
        if not want:
            return
        out = _git_bytes(["diff-tree", "--stdin", "-r", "--raw", "--no-abbrev", "--no-renames", "-z"],
                         "".join(line + "\n" for line in want) + BATCH_END)
        found = None if out is None else _raw_sections(out, list(want))
        for line, value in (found or {}).items():
            self.answers["raw " + line] = value

    def raw_diff(self, base: str, target: str) -> bytes | None:
        """`git diff-tree -r --raw -z base target` for two existing commits, else None."""
        if not self.usable:
            return None
        b, t = self.commit(base), self.commit(target)
        if not b or not t:
            return None
        if b[1] == t[1]:
            return b""
        key = f"raw {b[1]} {t[1]}"
        if key not in self.answers:
            self.tree_diffs([(base, target)])
        return self.answers.get(key)

    def file_lists(self, shas) -> None:
        """Read `diff-tree --name-only -r -m --root` of every commit not yet known, in one git call."""
        self.know(shas)
        want = [i for i in dict.fromkeys(shas) if self.present.get(i) and "names " + i not in self.answers]
        if not want:
            return
        out = _git_bytes(["-c", "core.quotepath=off", "diff-tree", "--stdin", "--format=%x01%H", "--name-only", "-r",
                          "-m", "--root"], "".join(i + "\n" for i in want) + BATCH_END)
        found = None if out is None else _list_sections(_text(out), want)
        for i, lines in (found or {}).items():
            if lines:  # a commit git printed nothing for is asked on its own
                self.answers["names " + i] = "\n".join(lines).encode("utf-8")

    def file_list(self, sha: str) -> str | None:
        """The text git() would return for that file list, else None (ask git)."""
        if not self.usable or not self.commit(sha):
            return None
        key = "names " + sha
        if key not in self.answers:
            try:
                self.answers[key] = git("-c", "core.quotepath=off", "diff-tree", "--no-commit-id", "--name-only", "-r",
                                        "-m", "--root", sha).encode("utf-8")
            except GitError:
                return None
        return self.answers[key].decode("utf-8", errors="replace").strip()


def _raw_sections(out: bytes, lines: list[str]) -> dict[str, bytes] | None:
    """`diff-tree --stdin -z` output of the tree pairs `lines`, cut per pair. None unless every requested pair is there,
    in order, every entry is complete (modes, both ids, status, path, terminators) and the end mark closes it."""
    end = BATCH_END.encode("ascii")
    if not out.endswith(end):
        return None
    out = out[:-len(end)]
    found, pos = {}, 0
    for line in lines:
        header = line.encode("ascii") + b"\n"
        if not out.startswith(header, pos):
            return None
        pos = start = pos + len(header)
        while out.startswith(b":", pos):
            meta_end = out.find(b"\0", pos)
            path_end = out.find(b"\0", meta_end + 1)
            if meta_end < 0 or path_end <= meta_end + 1 or not RAW_META_RE.fullmatch(out, pos, meta_end):
                return None
            pos = path_end + 1
        found[line] = out[start:pos]
    return found if pos == len(out) else None


def _list_sections(out: str, shas: list[str]) -> dict[str, list[str]] | None:
    """`diff-tree --stdin --format=%x01%H --name-only` output, cut per commit. None unless the end mark closes it, it
    starts with a header and every header is a requested commit, in the order asked (a merge repeats its own)."""
    if not out.endswith(BATCH_END):
        return None
    out = out[:-len(BATCH_END)]
    if out and not out.endswith("\n"):
        return None
    found: dict[str, list[str]] = {}
    current, at = None, -1
    order = {sha: n for n, sha in enumerate(shas)}
    for line in out.split("\n"):
        if line.startswith("\x01"):
            current = line[1:]
            if current not in order or order[current] < at:
                return None
            at = order[current]
            found.setdefault(current, [])
        elif line:
            if current is None:
                return None
            found[current].append(line)
    return found


_REPOS: dict[tuple, _Repo] = {}
_COMMON: dict[tuple, Path] = {}
_DIGESTS: dict[tuple[str, str], str] = {}
# Commands that record or check an approval: whether an object is there now and whether history is replaced is asked from
# new git processes, as before.
WITHOUT_SESSION = ("approve", "check-approval", "delivery-scope", "record-supersession", "review-commit", "sprint-close")
_GIT = git  # to notice a replaced git(): its answers must not be passed by
_COMMAND: list = []  # not empty while main() runs: only then a git process may stay open
_SEED: list = []  # the ledger last loaded: its commit ids are read in bulk


def _context() -> tuple:
    """What decides which repository a git call without cwd answers for."""
    return (os.getcwd(), os.environ.get("GIT_DIR"), os.environ.get("GIT_COMMON_DIR"))


def _bulk() -> bool:
    """HARNESS_LEDGER_BULK=off: the original single git calls, for comparison and as a way back."""
    return os.environ.get("HARNESS_LEDGER_BULK", "").lower() != "off"


def _common_dir() -> Path:
    key = (_context(), git)  # an answer of a replaced git() is not reused for the real one
    if key not in _COMMON:  # a failure raises and is not remembered
        _COMMON[key] = Path(git("rev-parse", "--path-format=absolute", "--git-common-dir"))
    return _COMMON[key]


def _repo() -> _Repo | None:
    if not _bulk():
        return None
    key = (_context(), git)
    if key not in _REPOS:
        try:
            repo = _Repo(_common_dir())
        except GitError:
            return None
        _REPOS[key] = repo
    repo = _REPOS[key]
    return repo if repo.usable else None


def _reset_memo() -> None:
    for repo in _REPOS.values():
        if repo.session:
            repo.session.close()
    for store in (_REPOS, _COMMON, _DIGESTS, _CLASSIFIED):
        store.clear()


def _under_lock() -> None:
    """What was read before the lock must not decide where it was negative: forget every "not a commit here" so git is
    asked again, and drop everything when the history is no longer plain (shallow, grafts, replace refs)."""
    if any(repo.usable and not repo._plain_history() for repo in _REPOS.values()):
        _reset_memo()
        return
    for repo in _REPOS.values():
        repo.present = {i: True for i, here in repo.present.items() if here}


def _ledger_commits(data) -> tuple[list[str], list[str]]:
    """(all commit ids the ledger names, the task commits)."""
    other, task_commits = [], []
    try:
        for s in data.get("sprints", []):
            other += [s.get("base"), s.get("closed_approval_head"), s.get("widened_from"),
                      (s.get("regression") or {}).get("head")]
            for t in s.get("tasks", []):
                task_commits += t.get("commits") or []
                other += t.get("after_close_commits") or []
        other += [(data.get("approval") or {}).get(k) for k in ("head", "delivery_base")]
    except (AttributeError, TypeError):
        pass
    task_commits = [c for c in task_commits if _full(c)]
    return task_commits + [c for c in other if _full(c)], task_commits


def _commit_parents(sha: str) -> list[str]:
    repo = _repo() if _full(sha) else None
    row = repo.commit(sha) if repo else None
    return list(row[2]) if row else git("rev-list", "--parents", "-n", "1", sha).split()[1:]


def _commit_time(sha: str) -> int:
    repo = _repo() if _full(sha) else None
    row = repo.commit(sha) if repo else None
    return row[0] if row else int(git("show", "-s", "--format=%ct", sha))


def main_root() -> Path:
    """Top of the main checkout, also when called from a linked worktree."""
    try:
        common = _common_dir() if _bulk() else Path(git("rev-parse", "--path-format=absolute", "--git-common-dir"))
    except GitError:
        return Path.cwd()
    return common.parent if common.name == ".git" else common


def ledger_path() -> Path:
    return Path(os.environ.get("HARNESS_LEDGER") or main_root() / ".harness" / "ledger.json")


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).astimezone().isoformat(timespec="seconds")


def head() -> str:
    h = git("rev-parse", "--verify", "HEAD^{commit}")
    if not re.fullmatch(r"[0-9a-f]{40,64}", h):
        raise GitError(f"unexpected HEAD value {h!r}")
    return h


def resolve(rev: str) -> str:
    return git("rev-parse", "--verify", f"{rev}^{{commit}}")


def load() -> dict:
    p = ledger_path()
    if not p.exists():
        return {"version": 1, "project": main_root().name, "sprints": [], "approval": None, "events": []}
    data = json.loads(p.read_text(encoding="utf-8"))
    _SEED[:] = [data]
    return data


def save(data: dict) -> None:
    p = ledger_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=".ledger-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, indent=1, ensure_ascii=False)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        for attempt in range(10):  # Windows: a reader may hold the file for a moment
            try:
                os.replace(tmp, p)
                return
            except PermissionError:
                if attempt == 9:
                    raise
                time.sleep(0.1 * (attempt + 1))
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


@contextmanager
def locked(wait: float = 30):
    """Serialize load-modify-save across processes (hooks, agents, route.py)."""
    lock = ledger_path().with_suffix(".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + wait
    fd = None
    while True:
        try:
            fd = os.open(lock.with_name(lock.name + ".os"), os.O_CREAT | os.O_RDWR, 0o600)
            if os.name == "nt":
                import msvcrt
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                lock.mkdir(mode=0o700)
            except FileExistsError:
                # A crashed upgraded writer can leave an empty directory. A legacy
                # file may still have an owner. Never enter while that file exists.
                if (lock.is_symlink() or getattr(lock, "is_junction", lambda: False)()
                        or not lock.is_dir() or any(lock.iterdir())):
                    raise
            break
        except OSError:
            if fd is not None:
                os.close(fd)
                fd = None
            if time.monotonic() > deadline:
                raise SystemExit(f"ledger: lock {lock} held for more than {wait:g} s")
            time.sleep(0.05)
    try:
        d = load()
        yield d
        save(d)
    finally:
        try:
            # Legacy writers reserve this path with exclusive file creation and
            # cannot delete a directory, even after their stale-file timeout.
            lock.rmdir()
        finally:
            os.close(fd)


def _client() -> dict:
    """The agent session that records an event, when the client names it (tokens are collected per session)."""
    sid = os.environ.get("CLAUDE_CODE_SESSION_ID")
    if sid:
        return {"session": sid, "client": "claude-code"}
    if os.environ.get("CLAUDECODE"):
        return {"client": "claude-code"}
    return {"client": "codex"} if os.environ.get("CODEX_THREAD_ID") else {}


def event(data: dict, kind: str, **kw) -> None:
    data.setdefault("events", []).append({"at": now(), "kind": kind, **_client(), **kw})


def hook_error(data: dict, msg: str) -> None:
    """A durable, visible record of a hook failure (shown in status and the report)."""
    event(data, "hook-error", message=msg)
    p = ledger_path().parent / "hook-error.log"
    with open(p, "a", encoding="utf-8") as f:
        f.write(f"{now()} {msg}\n")
    print(f"HARNESS HOOK ERROR: {msg}", file=sys.stderr)


def find_task(data: dict, tid: str) -> tuple[dict, dict]:
    for s in data["sprints"]:
        for t in s["tasks"]:
            if t["id"] == tid:
                return s, t
    sys.exit(f"ledger: task {tid} not found")


def current_branch(cwd=None) -> str | None:
    """Branch checked out in cwd (the work copy the command runs in); None when detached or not a repository."""
    try:
        return git("symbolic-ref", "--short", "-q", "HEAD", cwd=cwd, check=False) or None
    except GitError:
        return None


def active_sprint(data: dict, branch: str | None = None) -> dict | None:
    """The unclosed sprint whose `branch` equals the given branch (B71: the sprint of the work being done), else the
    first unclosed one. Without a branch this is the first unclosed sprint."""
    unclosed = [s for s in data["sprints"] if s["state"] != "closed"]
    if branch:
        mine = next((s for s in unclosed if s.get("branch") == branch), None)
        if mine:
            return mine
    return unclosed[0] if unclosed else None


def counter(sprint: dict) -> tuple[int, int]:
    return sum(1 for t in sprint["tasks"] if t["state"] == "done"), len(sprint["tasks"])


DOC_EXTS = {".md", ".rst", ".txt"}
DEPENDENCY_NAMES = re.compile(r"^(requirements|constraints|dev-requirements|pipfile|cmakelists)[\w.-]*$", re.I)
REPORT_RE = re.compile(r"^(reports/[^/]+\.html|\.harness/report\.html)$", re.I)
LEDGER_FILE = ".harness/ledger.json"
# the report and its browsable document copies (report.py): generated, never product code for delivery
GENERATED_REPORT_RE = re.compile(r"^reports/[^/]+\.html(\.docs/.+\.html)?$", re.I)
FINGERPRINT_VERSION = 5  # must equal agent_visibility.FINGERPRINT_VERSION
AGENT_CONFIG_RE = re.compile(r"(^|/)\.(claude|codex|agents)/|(^|/)harness/(agents|skills|commands|rules)/"
                             r"|(^|/)(agents|skills|commands|rules|prompts)/"  # B31 + S18 review: plugin layouts at any depth
                             r"|(^|/)(AGENTS|CLAUDE|SKILL)\.md$", re.I)  # agent instruction files change agent behaviour
TEST_CODE_EXTS = {".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".dart", ".go", ".rs", ".java", ".kt", ".cs",
                  ".rb", ".ps1", ".sh"}
_ROUTE_RULES: list = []


def _route_rules():
    """route.py and its doc rules, loaded once per process."""
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    import route
    if not _ROUTE_RULES:
        _ROUTE_RULES.append(route.load_rules(main_root()))
    return route, _ROUTE_RULES[0]


def safe_non_code_path(f: str) -> bool:
    """Delegate to the single shared route.safe_non_code_path classifier."""
    route, rules = _route_rules()
    return route.safe_non_code_path(f, rules)


_CLASSIFIED: dict[str, bool] = {}


def _docs_or_tests_only(sha: str) -> bool:
    """True when commit sha touches only safe non-code files (safe_non_code_path). Any doubt (git or rules unreadable,
    empty file list) counts as a code commit, so evidence is never kept fresh by mistake. A commit's file list never
    changes, so a successful answer is cached per sha; a failure is not cached (B30: a transient git error must not
    make the commit count as code for the rest of the process)."""
    if sha in _CLASSIFIED:
        return _CLASSIFIED[sha]
    try:
        listing = None
        repo = _repo() if _full(sha) else None
        if repo:
            if "names " + sha not in repo.answers and _SEED:
                repo.file_lists(_ledger_commits(_SEED[0])[1] + [sha])
            listing = repo.file_list(sha)
        if listing is None:
            listing = git("-c", "core.quotepath=off", "diff-tree", "--no-commit-id", "--name-only", "-r", "-m",
                          "--root", sha)
        files = [f for f in listing.splitlines() if f]
        answer = bool(files) and all(safe_non_code_path(f) for f in files)
    except Exception:
        return False
    if len(_CLASSIFIED) >= 512:
        _CLASSIFIED.clear()
    _CLASSIFIED[sha] = answer
    return answer


def _evidence_fresh(t: dict, evidence_commit) -> bool:
    """Evidence recorded at evidence_commit stays fresh when every later task commit is docs-only or tests-only (logs,
    backlog, the test agent's own tests); one later product-code commit makes it stale (B16)."""
    commits = t.get("commits") or []
    if not commits or evidence_commit not in commits:
        return False
    return all(_docs_or_tests_only(c) for c in commits[commits.index(evidence_commit) + 1:])


def recompute(t: dict) -> None:
    """The task state follows from its evidence; it can go down as well as up."""
    if t["state"] in ("todo", "in_progress") and not t["commits"]:
        return
    v, r = t.get("verify") or {}, t.get("review") or {}
    fresh = bool(t["commits"]) and _evidence_fresh(t, v.get("task_commit"))
    if not t["commits"]:
        t["state"] = "in_progress" if t["state"] != "todo" else "todo"
    elif not v or not fresh:
        t["state"] = "implemented"
    elif v["result"] == "fail":
        t["state"] = "failed"
    elif v["result"] == "NOT_RUN":
        t["state"] = "not_run"
    elif (r.get("result") == "accepted" and _evidence_fresh(t, r.get("task_commit"))) or t.get("risk") == "trivial":
        t["state"] = "done"
    else:
        t["state"] = "verified"


# ---- commands -------------------------------------------------------------

def c_sprint_add(a, d):
    if any(s["id"] == a.id for s in d["sprints"]):
        sys.exit(f"ledger: sprint {a.id} exists")
    try:
        base_sha = head()
    except GitError as exc:
        sym = subprocess.run(["git", "-C", str(main_root()), "symbolic-ref", "--quiet", "HEAD"],
                             capture_output=True, text=True, timeout=5)
        rev = subprocess.run(["git", "-C", str(main_root()), "rev-parse", "--verify", "HEAD"],
                             capture_output=True, text=True, timeout=5)
        if sym.returncode == 0 and rev.returncode != 0 and "needed a single revision" in (rev.stderr or "").lower():
            base_sha = ""
        else:
            raise exc
    d["sprints"].append({"id": a.id, "title": a.title, "branch": a.branch or f"sprint/{a.id.lower()}",
                         "base": base_sha, "state": "open", "opened": now(), "tasks": []})
    event(d, "sprint-add", sprint=a.id)
    print(f"sprint {a.id} added")


def c_sprint_set(a, d):
    """Correct the branch or widen the baseline of an open sprint. The baseline only moves back, to a commit that is
    already published on origin's main or master, so older unpublished commits can be linked and must be reviewed."""
    s = next((s for s in d["sprints"] if s["id"] == a.id), None)
    if not s:
        sys.exit(f"ledger: sprint {a.id} not found")
    if s.get("state") == "closed":
        sys.exit(f"ledger: sprint {a.id} is closed")
    if not a.branch and not a.base:
        sys.exit("ledger: sprint-set needs --branch or --base")
    if len((a.reason or "").strip()) < 10:
        sys.exit("ledger: --reason must state why (at least 10 characters)")
    before = {"branch": s.get("branch"), "base": s.get("base")}
    if a.branch:
        if a.branch.lower() in {"main", "master"}:
            sys.exit("ledger: a sprint branch cannot be main or master")
        # An exact name from git's own list: no main~0, and no other letter case, which Windows would resolve too.
        if a.branch not in git("for-each-ref", "--format=%(refname:lstrip=2)", "refs/heads").splitlines():
            sys.exit(f"ledger: local branch {a.branch} does not exist")
        taken = [o["id"] for o in d["sprints"] if o is not s and o.get("state") != "closed" and o.get("branch") == a.branch]
        if taken:
            sys.exit(f"ledger: branch {a.branch} already belongs to open sprint {taken[0]}")
        s["branch"] = a.branch
    if a.base:
        base = resolve(a.base)
        if not s.get("base") or base == s["base"] or not is_ancestor(base, s["base"]):
            sys.exit(f"ledger: the new baseline {base[:12]} must be an ancestor of the recorded one")
        if not is_published(base):
            sys.exit(f"ledger: the new baseline {base[:12]} is not published on origin's main or master")
        s.setdefault("widened_from", s["base"])  # link-commit accepts older unpublished commits up to here
        s["base"] = base
    if s.get("base") and not is_ancestor(s["base"], resolve(f"refs/heads/{s['branch']}")):
        sys.exit(f"ledger: branch {s['branch']} does not contain the sprint baseline {s['base'][:12]}")
    s.pop("regression", None)  # the sprint's scope changed: an earlier regression or approval does not describe it
    if (d.get("approval") or {}).get("sprint") == s["id"]:
        d["approval"] = None
    event(d, "sprint-set", sprint=s["id"], before=before, after={"branch": s["branch"], "base": s.get("base")},
          reason=a.reason.strip())
    print(f"sprint {s['id']} branch={s['branch']} base={(s.get('base') or '')[:12]}")


def is_published(sha: str) -> bool:
    """True when sha is reachable from origin's main or master as last fetched. Raises when neither ref can be read, so
    an unknown state is never taken for "not published"."""
    tips = git("for-each-ref", "--format=%(objectname)", "refs/remotes/origin/main", "refs/remotes/origin/master").split()
    if not tips:
        raise GitError("origin's main or master is not available locally; fetch first")
    return any(is_ancestor(sha, tip) for tip in tips)


def c_task_add(a, d):
    if a.sprint:
        s = next((s for s in d["sprints"] if s["id"] == a.sprint), None)
        if not s:
            sys.exit(f"ledger: sprint {a.sprint} not found")
    else:
        s = active_sprint(d, current_branch())
    if not s:
        sys.exit("ledger: no open sprint; run sprint-add first")
    tid = a.id or f"{s['id']}-T{len(s['tasks']) + 1}"
    if any(t["id"] == tid for x in d["sprints"] for t in x["tasks"]):
        sys.exit(f"ledger: task {tid} exists")
    s["tasks"].append({"id": tid, "title": a.title, "criteria": a.criterion or [], "run": a.run or "", "risk": a.risk,
                       "journey": a.journey, "state": "todo", "commits": [], "verify": None,
                       "review": None, "routing": None, "tokens": None})
    event(d, "task-add", task=tid)
    print(f"task {tid} added to {s['id']}")


def c_next(a, d):
    s = active_sprint(d, current_branch())
    if not s:
        print("no open sprint")
        return
    is_blocked = lambda t: isinstance(t.get("blocked"), dict) and t["blocked"].get("class") in ("OPERATOR", "EXTERNAL", "PROHIBITED") and isinstance(t["blocked"].get("cause"), str) and bool(t["blocked"]["cause"].strip())
    pending = [t for t in s["tasks"] if t["state"] != "done" and not is_blocked(t)]
    if pending:
        print(json.dumps(pending[0], indent=1, ensure_ascii=False))
        return
    blocked = [t for t in s["tasks"] if t["state"] != "done" and is_blocked(t)]
    if blocked:
        print(f"ALL_TASKS_BLOCKED: no unblocked tasks in {s['id']} ({len(blocked)} blocked)")
    else:
        print(f"all tasks of {s['id']} are done")

def c_start(a, d):
    _, t = find_task(d, a.id)
    if t["state"] not in ("todo", "failed", "in_progress", "not_run", "implemented"):
        sys.exit(f"ledger: {a.id} is {t['state']}; start works on todo, failed, not_run or implemented tasks")
    busy = [x["id"] for s in d["sprints"] for x in s["tasks"] if x["state"] == "in_progress" and x["id"] != a.id]
    # Operator 2026-11-11: "one task at a time" is off by default; opt in with HARNESS_ONE_TASK=1.
    if busy and os.environ.get("HARNESS_ONE_TASK") == "1":
        sys.exit(f"ledger: one task at a time; {', '.join(busy)} is in progress")
    if not t["commits"]:
        t["state"] = "in_progress"
    t.pop("blocked", None)  # starting a task lifts an earlier block
    event(d, "start", task=a.id)
    print(f"{a.id} {t['state']}")


OPERATOR_CASES = ("prohibition", "money", "personal-secret", "captcha", "account", "irreversible-delete", "force-push", "production-data")


# a closed pair of quotes with 6+ characters of text between them
QUOTE_PATTERNS = ("\"[^\"]{6,}\"", "'[^']{6,}'", "`[^`]{6,}`", "“[^”]{6,}”", "«[^»]{6,}»")


def c_block(a, d):
    """Mark a task as blocked for a verified reason. The tasks-left Stop gate ignores blocked tasks (S7-T2)."""
    _, t = find_task(d, a.id)
    if t["state"] == "done":
        sys.exit(f"ledger: {a.id} is already done")
    cause = (a.cause or "").strip()
    if len(cause) < 10:
        sys.exit("ledger: --cause must state the verified cause (at least 10 characters)")
    case = (getattr(a, "case", None) or "").strip()
    if a.klass == "OPERATOR":
        # S9-T6: the operator is the last resort. An OPERATOR block must name one operator-only case; a prohibition also needs the quoted error.
        if case not in OPERATOR_CASES:
            sys.exit("ledger: --class OPERATOR needs --case one of: " + ", ".join(OPERATOR_CASES)
                     + " (anything else the agent decides or does itself, see the self-service ladder)")
        if case == "prohibition" and not any(re.search(pat, cause) for pat in QUOTE_PATTERNS):
            sys.exit("ledger: --case prohibition needs the tool's error quoted in --cause (a closed pair of quotes with the text between)")
    elif case:
        sys.exit("ledger: --case is only for --class OPERATOR")
    t["blocked"] = {"class": a.klass, "cause": cause, "at": now(), **({"case": case} if case else {})}
    event(d, "block", task=a.id, klass=a.klass)
    print(f"{a.id} blocked ({a.klass})")


def _extract_task_ids(msg: str) -> list[str]:
    ids: list[str] = []
    for m in TASK_LINE.finditer(msg):
        for raw in m.group(1).split(","):
            tid = raw.strip()
            if tid and tid not in ids:
                ids.append(tid)
    return ids


def c_commit_hook(a, d):
    sha = head()
    msg = git("log", "-1", "--format=%B")
    tids = _extract_task_ids(msg)
    if not tids:
        return
    for tid in tids:
        if tid in HOUSEKEEPING_TASKS:  # harness maintenance commits (the retired ci_triggers_off tool used CI-OFF) are not project tasks
            event(d, "housekeeping-commit", task=tid, sha=sha)
            continue
        if not any(t["id"] == tid for s in d["sprints"] for t in s["tasks"]):
            hook_error(d, f"commit {sha[:12]} names unknown task {tid}")
            continue
        s, t = find_task(d, tid)
        if s.get("state") == "closed":
            # B16: a closed sprint is history. A late commit naming one of its tasks (a log or record) is noted, but the
            # task state, its commit list and the sprint stay as they were closed.
            if sha not in t.setdefault("after_close_commits", []):
                t["after_close_commits"].append(sha)
            code = not _docs_or_tests_only(sha)
            event(d, "commit-after-close", task=tid, sha=sha, sprint=s.get("id"), code=code)
            print(f"ledger: WARNING {tid} belongs to closed sprint {s.get('id')}; {sha[:7]} noted, task state unchanged "
                  f"({t['state']}). Name a task of the open sprint for new work."
                  + (" This commit CHANGES PRODUCT CODE that no test or review of that sprint covered." if code else ""))
            continue
        owner = next((o["id"] for o in d["sprints"] if o is not s and any(sha in x.get("commits", []) for x in o["tasks"])), None)
        if owner:  # same ownership rule as link-commit (B115 F08)
            hook_error(d, f"commit {sha[:12]} already belongs to sprint {owner}; not recorded for {tid}")
            continue
        if sha not in t["commits"]:
            t["commits"].append(sha)
        recompute(t)  # a new product-code commit makes earlier verify/review stale; docs/tests-only ones do not
        event(d, "commit", task=tid, sha=sha)
        print(f"ledger: {tid} <- {sha[:7]} ({t['state']})")


def _commit_product_diff_hash(base_sha: str, target_sha: str) -> str:
    """sha256 of the path, mode and git blob id of every non-doc/non-test entry changed between base_sha and target_sha.
    agent_visibility._product_diff_snapshot builds the same digest from the working tree (FINGERPRINT_VERSION)."""
    if not base_sha or not target_sha:
        return ""
    if (base_sha, target_sha) in _DIGESTS:
        return _DIGESTS[(base_sha, target_sha)]
    repo = _repo() if _full(base_sha, target_sha) else None
    raw = repo.raw_diff(base_sha, target_sha) if repo else None
    remember = raw is not None
    if raw is None:
        try:  # bytes, not git(): a path that is not UTF-8 must keep its exact bytes in the digest
            r = subprocess.run(["git", "diff-tree", "--no-commit-id", "-r", "--raw", "--no-abbrev", "--no-renames", "-z",
                                base_sha, target_sha], capture_output=True)
        except OSError:
            return ""
        if r.returncode != 0:
            return ""
        raw = r.stdout
    tokens = raw.decode("utf-8", errors="surrogateescape").split("\0")
    entries: dict[str, tuple[str, str]] = {}
    for meta, rel in zip(tokens[0::2], tokens[1::2]):
        parts = meta.split()
        if len(parts) < 4 or not rel or safe_non_code_path(rel):
            continue
        entries[rel] = (parts[1], parts[3])
    h = hashlib.sha256()
    for rel in sorted(entries):
        mode, oid = entries[rel]
        h.update(rel.encode("utf-8", errors="surrogateescape") + b"\0")
        h.update(b"<deleted-or-nonfile>" if mode == "000000" else f"{mode}:{oid}".encode("ascii"))
        h.update(b"\0")
    if remember:
        _DIGESTS[(base_sha, target_sha)] = h.hexdigest()
    return h.hexdigest()


def _is_doc_or_test_path(path: str) -> bool:
    n = path.replace("\\", "/").lstrip("./")
    nl = n.lower()
    name = nl.rsplit("/", 1)[-1]
    if re.search(r"(^|/)(harness|\.claude|\.agents|\.codex)/(agents|skills|commands|rules)/", nl) or name in ("claude.md", "agents.md", "gemini.md"):
        return False
    is_doc = (nl.startswith(("docs/", "reports/", ".harness/")) or nl.endswith((".md", ".rst"))
              or (nl.endswith(".txt") and name.startswith(("readme", "changelog", "license", "notes"))))
    is_test = ("/tests/" in f"/{nl}" or "/test/" in f"/{nl}"
               or name.startswith("test_") or "_test." in name or ".test." in name or ".spec." in name)
    return is_doc or is_test


def _sort_commits_chronological(commits: list[str]) -> list[str]:
    """Order commits from oldest to newest using git rev-list on HEAD; fail if ordering cannot be established."""
    if len(commits) <= 1:
        return commits
    order = git("rev-list", "--reverse", "HEAD").splitlines()
    rank = {sha: i for i, sha in enumerate(order)}
    missing = [c for c in commits if c not in rank]
    if missing:
        raise GitError(f"commit(s) not reachable on HEAD for chronological ordering: {', '.join(c[:12] for c in missing)}")
    return sorted(commits, key=lambda c: rank[c])


def _git_exact(args: list[str], want: bytes, stdin: str | None = None) -> bool:
    """git ran, succeeded, printed exactly `want` and nothing on stderr."""
    try:
        r = subprocess.run(["git", *args], capture_output=True, input=None if stdin is None else stdin.encode("ascii"))
    except OSError:
        return False
    return r.returncode == 0 and r.stdout == want and not r.stderr


def _commit_is_lost(sha: str) -> bool:
    """True only when git says that the repository holds no object of this full id, and that it is not shallow.
    Every other answer and every failure is False."""
    if not _full(sha):
        return False
    repo = _repo()
    if repo and repo.commit(sha):
        return False
    return (_git_exact(["cat-file", "--batch-check"], f"{sha} missing\n".encode("ascii"), f"{sha}\n")
            and _git_exact(["rev-parse", "--is-shallow-repository"], b"false\n"))


def _within_recorded(sha: str, recorded: str, sprint: str, unchecked: list[str]) -> bool:
    """sha is an ancestor of an id a closed sprint recorded. Whether the repository lost that id is settled first; a
    lost one cannot be asked about and is noted in `unchecked`. For any other id a git failure is raised."""
    if not _commit_is_lost(recorded):
        return is_ancestor(sha, recorded)
    if f"{sprint}:{recorded}" not in unchecked:
        unchecked.append(f"{sprint}:{recorded}")
        print(f"ledger: note: closed sprint {sprint} records commit {recorded[:12]}, which this repository does not "
              "hold; no ancestry check against it", file=sys.stderr)
    return False


def c_link_commit(a, d):
    """Attach an existing git commit to an open-sprint task (e.g. a multi-task sprint commit)."""
    s, t = find_task(d, a.id)
    if s.get("state") == "closed":
        sys.exit(f"ledger: cannot link a commit to closed sprint {s['id']}")
    try:
        sha = resolve(a.head) if a.head else head()
        cur_head = head()
    except GitError as e:
        sys.exit(f"ledger: invalid commit: {e}")
    if not is_ancestor(sha, cur_head):
        sys.exit(f"ledger: commit {sha[:12]} is not an ancestor of HEAD {cur_head[:12]}")
    if s.get("base") and (sha == s["base"] or not is_ancestor(s["base"], sha)):
        sys.exit(f"ledger: commit {sha[:12]} is not after sprint {s['id']} baseline {s['base'][:12]}")
    ap_rec = d.get("approval") or {}
    last_closed_ap = ap_rec.get("head") if ap_rec.get("sprint") != s.get("id") else None
    unchecked: list[str] = []
    # sprint-close copies the approval head into its sprint: that one may be lost like any other recorded id
    closed_by = next((x["id"] for x in d.get("sprints", []) if x.get("state") == "closed"
                      and x.get("id") == ap_rec.get("sprint")
                      and x.get("closed_approval_head") == last_closed_ap), None) if last_closed_ap else None
    if last_closed_ap and (_within_recorded(sha, last_closed_ap, closed_by, unchecked) if closed_by
                           else is_ancestor(sha, last_closed_ap)):
        # A widened baseline (sprint-set) records commits up to the old one that an approval of no sprint once covered
        # but that were never published. Nothing else is exempt.
        backfill = (s.get("widened_from") and not ap_rec.get("sprint") and is_ancestor(sha, s["widened_from"])
                    and not is_published(sha))
    else:
        backfill = True
    if not backfill:
        sys.exit(f"ledger: commit {sha[:12]} predates or equals prior approved head {last_closed_ap[:12]}")
    for other_s in d.get("sprints", []):
        if other_s.get("id") != s.get("id") and any(sha in ot.get("commits", []) for ot in other_s.get("tasks", [])):
            sys.exit(f"ledger: commit {sha[:12]} already belongs to sprint {other_s['id']}")
        if other_s.get("state") == "closed":
            closed_ap = other_s.get("closed_approval_head")
            if closed_ap and _within_recorded(sha, closed_ap, other_s["id"], unchecked):
                sys.exit(f"ledger: commit {sha[:12]} predates closed sprint {other_s['id']} approval {closed_ap[:12]}")
            for ot in other_s.get("tasks", []):
                for osha in ot.get("commits", []):
                    if sha != osha and _within_recorded(sha, osha, other_s["id"], unchecked):
                        sys.exit(f"ledger: commit {sha[:12]} predates closed sprint {other_s['id']} ({osha[:12]})")
    if sha not in t["commits"]:
        t["commits"].append(sha)
        t["commits"] = _sort_commits_chronological(t["commits"])
    recompute(t)
    event(d, "commit-link", task=a.id, sha=sha, **({"unchecked": unchecked} if unchecked else {}))
    print(f"ledger: {a.id} <- {sha[:7]} ({t['state']})")


TEST_ROLES = {"functional-test-reviewer", "tdd-guide", "e2e-runner"}
REVIEW_ROLES_EXTRA = {"silent-failure-hunter", "architect", "code-architect", "type-design-analyzer", "comment-analyzer",
                      "pr-test-analyzer", "a11y-architect"}


def is_reviewer(role: str) -> bool:
    """Allow list: '*-reviewer' agents (not the test author functional-test-reviewer) and the named analysis roles."""
    r = role.lower()
    return r not in TEST_ROLES and (r.endswith("-reviewer") or r in REVIEW_ROLES_EXTRA)


def _hook_state_base() -> Path:
    """Same place the hooks write: HARNESS_HOOK_STATE, else that key of the machine config the hooks load
    (~/.harness-hooks/config.json or HARNESS_HOOK_CONFIG), else ~/.harness-hooks."""
    v = os.environ.get("HARNESS_HOOK_STATE")
    if not v:
        cfg = Path(os.environ.get("HARNESS_HOOK_CONFIG") or Path.home() / ".harness-hooks" / "config.json")
        try:
            c = json.loads(cfg.read_text(encoding="utf-8-sig"))
            x = c.get("HARNESS_HOOK_STATE") if isinstance(c, dict) else None
            if isinstance(x, str) and x and "<" not in x:
                v = os.path.expandvars(os.path.expanduser(x))
        except (OSError, ValueError):
            pass
    return Path(v) if v else Path.home() / ".harness-hooks"


def _agents_state() -> list:
    """Read the active registry and its append-only eviction archive without hiding errors."""
    trusted_root = _hook_state_base()
    folder = trusted_root / "agents"
    if folder.is_symlink() or getattr(folder, "is_junction", lambda: False)():
        raise ValueError(f"{folder} is linked")
    try:
        root_resolved = trusted_root.resolve(strict=True)
        folder_resolved = folder.resolve(strict=True)
        if not folder_resolved.is_relative_to(root_resolved):
            raise ValueError(f"{folder} resolves outside the configured hook state root")
    except FileNotFoundError:
        pass
    entries = []
    seen = {}

    def add(entry, source):
        if not isinstance(entry, dict):
            raise ValueError(f"{source} contains a non-object agent entry")
        identity = entry.get("tool_use_id") or entry.get("agent_id")
        for field in ("project", "session", "tool_use_id", "agent_id"):
            value = entry.get(field)
            if value is not None and not isinstance(value, str):
                raise ValueError(f"{source} contains an invalid agent {field}")
        for field in ("start", "stop"):
            value = entry.get(field)
            if value is None:
                continue
            try:
                valid = type(value) in (int, float) and math.isfinite(value)
            except OverflowError:
                valid = False
            if not valid:
                raise ValueError(f"{source} contains an invalid agent {field}")
        key = json.dumps(
            ["identified", identity] if identity else
            ["legacy", entry.get("type"), entry.get("project"), entry.get("session"), entry.get("start")],
            ensure_ascii=False, sort_keys=True,
        )
        if key not in seen:
            seen[key] = len(entries)
            entries.append(entry)
        else:
            index = seen[key]
            previous = entries[index]
            for field in ("project", "session"):
                old_value, new_value = previous.get(field), entry.get(field)
                old_value, new_value = old_value or "", new_value or ""
                same = (os.path.normcase(old_value) == os.path.normcase(new_value)
                        if field == "project" else old_value == new_value)
                if old_value and new_value and not same:
                    raise ValueError(f"conflicting duplicate agent {field} in {source}")
                # A completed record without its owner cannot lend its completion to
                # a record bound to a project/session: its origin is unknowable.
                if (old_value or new_value) and ((previous.get("stop") is not None and not old_value)
                                                  or (entry.get("stop") is not None and not new_value)):
                    raise ValueError(f"duplicate agent completion has no {field} in {source}")
            if previous.get("stop") is not None and entry.get("stop") is not None and previous["stop"] != entry["stop"]:
                raise ValueError(f"conflicting duplicate agent completion in {source}")
            if previous.get("start") != entry.get("start") or previous.get("type") != entry.get("type"):
                raise ValueError(f"conflicting duplicate agent identity in {source}")
            merged = {**previous, **entry}
            for field in ("project", "session"):
                merged[field] = entry.get(field) or previous.get(field) or ""
            if previous.get("stop") is not None or entry.get("stop") is not None:
                merged["stop"] = previous.get("stop") if previous.get("stop") is not None else entry.get("stop")
            entries[index] = merged

    active_path = folder / "active.json"
    missing = object()
    try:
        active = json.loads(active_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        active = missing
    if active is not missing:
        if not isinstance(active, dict) or not isinstance(active.get("agents"), list):
            raise ValueError(f"{active_path} has an invalid shape")
        for entry in active["agents"]:
            add(entry, str(active_path))

    history_path = folder / "history.jsonl"
    try:
        if history_path.is_symlink() or getattr(history_path, "is_junction", lambda: False)():
            raise ValueError(f"{history_path} is linked")
        info = history_path.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"{history_path} is not a regular file")
        fd = os.open(history_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            raise ValueError(f"{history_path} is not a regular file")
        archive = os.fdopen(fd, "rb")
    except FileNotFoundError:
        archive = None
    if archive is not None:
        with archive:
            for line_number, line in enumerate(archive, start=1):
                if not line.endswith(b"\n"):
                    break  # an append in progress is still present in active.json until the archive is complete
                try:
                    entry = json.loads(line)
                except ValueError as exc:
                    raise ValueError(f"{history_path} line {line_number} is malformed") from exc
                add(entry, f"{history_path}:{line_number}")
    return entries

def is_test_path(f: str) -> bool:
    f = f.replace("\\", "/").lower()
    name = f.rsplit("/", 1)[-1]
    return (f.startswith(("tests/", "test/")) or "/tests/" in f or name.startswith("test_") or name.endswith("_test.py")
            or ".test." in name or ".spec." in name)


def _product_commit(task_commit: str) -> tuple[str, list[str]]:
    """(cur, [task_commit back to cur]): every commit after cur is docs-only or tests-only."""
    cur = task_commit
    same_product = []
    while True:
        same_product.append(cur)
        if not _docs_or_tests_only(cur):
            break
        prev = _commit_parents(cur)[:1]
        if not prev:
            break
        cur = prev[0]
    return cur, same_product


def _prefetch_run_diffs(cur: str, roles: list[str], entries: list) -> None:
    """Read in one call the diffs require_agent_run will compare. Only speeds up: it never fails and decides nothing."""
    try:
        repo = _repo()
        if not repo or not repo.commit(cur):
            return
        here = os.path.normcase(str(main_root().resolve()))
        wanted = {r.lower() for r in roles}
        heads = {str(e.get("head_at_stop") or "") for e in entries
                 if isinstance(e, dict) and str(e.get("type", "")).lower() in wanted
                 and os.path.normcase(str(e.get("project") or "")) == here}
        heads = [h for h in heads if _full(h)]
        repo.know(heads)
        repo.tree_diffs([(h, cur) for h in heads if repo.commit(h) and repo.reaches(h, cur)])
    except (Exception, SystemExit):
        _reset_memo()


def _unfinished_runs(entries: list, role: str, project: str, since: float) -> str:
    """Name the runs without a recorded end, so a missed stop is reported and not only refused (B163)."""
    found = []
    for e in entries:
        start = e.get("start") if isinstance(e, dict) else None
        if (isinstance(start, (int, float)) and start >= since - 5 and not e.get("stop")
                and str(e.get("type", "")).lower() == role.lower()
                and os.path.normcase(str(e.get("project") or "")) == project):
            waits = ", waits for its own background work, which the agent must end" if e.get("waiting_since") else ""
            found.append(f"{str(e.get('agent_id') or 'unknown id')[:20]} started "
                         f"{time.strftime('%H:%M:%S', time.localtime(start))}{waits}")
    return f"(without a recorded end: {'; '.join(found[-3:])}) " if found else ""


def _saw_later_head(head_at_stop: str, prod_hash: str, start: float, task_commit: str, sprint_commits: set[str]) -> bool:
    """A run that began after `task_commit` and ended on a later head containing it, with no uncommitted product change
    (the recorded product diff is the empty one), where every commit after `task_commit` is a recorded commit of the
    sprint or docs-only/tests-only. Any git doubt is False."""
    try:
        if (start < _commit_time(task_commit) - 5 or prod_hash != _commit_product_diff_hash(task_commit, task_commit)
                or not is_ancestor(task_commit, head_at_stop)):
            return False
        later = git("rev-list", f"{task_commit}..{head_at_stop}").splitlines()
    except (GitError, ValueError):
        return False
    return all(c in sprint_commits or _docs_or_tests_only(c) for c in later)


def _accepted_runs(entries: list, role: str, project: str):
    """The finished, confirmed agent runs of `role` in this project: the entries whose start/stop window may count."""
    for e in entries:
        try:
            if not isinstance(e, dict):
                continue
            tuid = str(e.get("tool_use_id") or "")
            if (e.get("confirmed") is False
                    or e.get("status") not in (None, "completed")
                    or e.get("product_changed_during_run") is True
                    or (tuid.startswith("ag-") and e.get("confirmed") is not True)):
                continue
            start, stop = e.get("start"), e.get("stop")
            if not (isinstance(start, (int, float)) and not isinstance(start, bool)
                    and isinstance(stop, (int, float)) and not isinstance(stop, bool)
                    and math.isfinite(start) and math.isfinite(stop)
                    and stop >= start and str(e.get("type", "")).lower() == role.lower()
                    and os.path.normcase(str(e.get("project") or "")) == project):
                continue
        except (OverflowError, TypeError, ValueError):
            continue
        yield e


def _bound_runs(entries: list, role: str, project: str, task_commit: str, cur: str, same_product: list[str],
                since: int, min_start: float | None, sprint_commits: set[str] | None):
    """The accepted runs of `role` whose snapshot binds them to the product code of `task_commit` (`cur`,
    `same_product` and `since`, its commit time, come from _product_commit)."""
    for e in _accepted_runs(entries, role, project):
        try:
            start = e["start"]
            if min_start is not None and start <= min_start:
                continue
            head_at_stop = str(e.get("head_at_stop") or "")
            prod_hash = str(e.get("product_diff_hash") or "")
            if e.get("snapshot_ok") is not True or e.get("snapshot_version") != FINGERPRINT_VERSION or not head_at_stop or not prod_hash:
                continue
            if start >= since - 5:
                # a run on a later docs-only or tests-only commit of the walk tested the product code of cur (B117)
                if head_at_stop in same_product and prod_hash == _commit_product_diff_hash(cur, cur):
                    yield e
                    continue
            if sprint_commits is not None and _saw_later_head(head_at_stop, prod_hash, start, task_commit, sprint_commits):
                yield e
                continue
            # Pre-commit test run bound to the exact product-code diff committed in `cur`. An empty diff from an older
            # commit binds nothing: any earlier clean run would match after a change and its revert (B114).
            if is_ancestor(head_at_stop, cur):
                expected = _commit_product_diff_hash(head_at_stop, cur)
                if prod_hash == expected and (head_at_stop == cur or expected != _commit_product_diff_hash(cur, cur)):
                    yield e
        except (GitError, OverflowError, TypeError, ValueError):  # GitError: its head was pruned, it binds nothing
            continue


def require_agent_run(role: str, task_commit: str, what: str, min_start: float | None = None,
                      field: str = "start", sprint_commits: set[str] | None = None,
                      accepted: list | None = None) -> float:
    """A pass/accepted result needs a finished run of that agent role that started after the task's last commit, as
    recorded by the agent_visibility hook. 2026-11-12 incident: a runaway helper session wrote 'verify pass' and
    'review accepted' for every S14 task with no test or review agent ever run, then closed the sprint.
    `sprint_commits` (reviews only: the review runs once per sprint, at the final task) also counts a run on a later head
    that contains `task_commit`, see _saw_later_head."""
    try:
        # docs-only and tests-only commits do not make a run stale (logs, backlog, the test agent's own tests are
        # committed after its run); a commit that touches product code does. Same strict rule as recompute (B16).
        cur, same_product = _product_commit(task_commit)
        since = _commit_time(cur)
    except (GitError, ValueError, ImportError):
        sys.exit(f"ledger: cannot read the time of commit {task_commit[:12]}")
    here = os.path.normcase(str(main_root().resolve()))
    try:
        agent_entries = _agents_state()
    except (OSError, ValueError) as exc:
        sys.exit(f"ledger: cannot read agent evidence: {exc}")
    _prefetch_run_diffs(cur, [role], agent_entries)
    runs = list(_bound_runs(agent_entries, role, here, task_commit, cur, same_product, since, min_start, sprint_commits))
    if not runs:
        sys.exit(f"ledger: no confirmed finished {role} agent run bound to {task_commit[:12]} is recorded; {what} needs one "
                 + _unfinished_runs(agent_entries, role, here, since) +
                 "(the hooks of Claude Code, Codex and Antigravity record confirmed START/STOP; in Antigravity the role must be the TypeName; Cline has none). "
                 "Run that agent in a supported client, then record the result.")
    if accepted is not None:
        accepted.extend(runs)
    return max(float(r[field]) for r in runs)


def _verify_end(t: dict) -> float:
    """When the task's recorded test run finished; a sprint regression must start after it, so an overlapping run does
    not count. A record without that time proves no order: no regression is later than it, verify the task again."""
    stop = (t.get("verify") or {}).get("run_stop")
    return float(stop) if stop else math.inf


# ---- test runner (docs/DESIGN_TEST_RUNNER.md) --------------------------------

RUNNER_FILE = "harness-runner.json"
PY_FLAGS = ("-E", "-s", "-B", "-X", "utf8")  # no PYTHON* or user site, no __pycache__ in the tree, any character printable
MAX_TIMEOUT = 3600.0  # seconds per file
DART_COMMAND = ("flutter", "test")
FAIL_LINE = re.compile(r"^FAIL(?::\s*|\s+)(\S.*)")
SKIP_LINE = re.compile(r"^SKIP(?:PED)?(?::\s*|\s+)(\S.*)")


def _case_name(rest: str) -> str:
    """The whole name: it ends at two spaces or at `: ` (the error text), not at the first word."""
    return re.split(r"  |: ", rest.strip())[0].rstrip(":").rstrip()


def _has_runner_file(rev: str) -> bool:
    return bool(git("ls-tree", "--full-tree", "--name-only", rev, "--", RUNNER_FILE))


def _runner_config(rev: str) -> dict:
    """harness-runner.json as committed at rev (never the working tree): {"expected_failures"}."""
    if not _has_runner_file(rev):
        return {"expected_failures": {}}
    try:
        raw = json.loads(git("cat-file", "blob", f"{rev}:{RUNNER_FILE}").lstrip("\ufeff"))
        if "runners" in raw:
            raise ValueError('"runners" is not supported: the test commands are built in')
        table = raw.get("expected_failures", {})
        if not all(isinstance(v, list) and all(isinstance(x, str) and x for x in v) for v in table.values()):
            raise ValueError("every entry must be a list of strings")
    except (ValueError, TypeError, AttributeError) as e:
        sys.exit(f"ledger: {RUNNER_FILE} at {rev[:12]} is malformed: {e}")
    return {"expected_failures": table}


def _tree_dirt(top: str) -> str:
    """Tracked changes and non-ignored untracked files; the ledger's own files do not count."""
    return git("status", "--porcelain", "--untracked-files=all", "--", ".", ":(exclude).harness/ledger*",
               ":(exclude).harness/hook-error.log", cwd=top)


def _job_for(proc):
    """Windows: a job object holding the process and all it starts, so they can be ended after it has exited."""
    import ctypes
    from ctypes import wintypes

    class Limits(ctypes.Structure):  # JOBOBJECT_EXTENDED_LIMIT_INFORMATION
        _fields_ = [("times", ctypes.c_int64 * 2), ("flags", wintypes.DWORD), ("sizes", ctypes.c_size_t * 2),
                    ("active", wintypes.DWORD), ("affinity", ctypes.c_size_t), ("classes", wintypes.DWORD * 2),
                    ("io", ctypes.c_uint64 * 6), ("memory", ctypes.c_size_t * 4)]

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateJobObjectW.restype = wintypes.HANDLE
    k.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
    k.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    k.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    k.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    job = k.CreateJobObjectW(None, None)
    if not job:
        return None
    limits = Limits(flags=0x2000)  # kill on close: also when the ledger itself is ended
    if (k.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits))
            and k.AssignProcessToJobObject(job, int(proc._handle))):
        return k, job
    k.CloseHandle(job)
    return None


def _end_tree(proc, job) -> None:
    """End what the file started, also after it exited normally (no server is left behind)."""
    try:
        if os.name != "nt":
            os.killpg(proc.pid, signal.SIGKILL)
        elif job:
            job[0].TerminateJobObject(job[1], 1)
            job[0].CloseHandle(job[1])
        elif proc.poll() is None:
            _Session._end(proc)
    except OSError:
        pass
    proc.wait()


def _run_file(argv: list[str], top: str, env: dict, limit: float) -> tuple[int | None, bool, bytes]:
    """(exit code, timed out, stdout then stderr). Files, not pipes: a surviving grandchild cannot stall the read."""
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        timed_out = False
        try:
            proc = subprocess.Popen([shutil.which(argv[0]) or argv[0], *argv[1:]], cwd=top, env=env,
                                    stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                    start_new_session=os.name != "nt")
        except (OSError, ValueError) as e:
            return None, False, f"cannot start {argv[0]}: {e}\n".encode("utf-8", errors="replace")
        job = None
        if os.name == "nt":
            try:
                job = _job_for(proc)
            except OSError:
                job = None
            if not job:  # what the file starts could not be ended: the file does not count
                _end_tree(proc, None)
                return None, False, b"no job object for the process tree\n"
        try:
            proc.wait(timeout=limit)
        except subprocess.TimeoutExpired:
            timed_out = True
        finally:
            _end_tree(proc, job)
        out.seek(0)
        err.seek(0)
        text = out.read()
        if text and not text.endswith(b"\n"):
            text += b"\n"
        return proc.returncode, timed_out, text + err.read()


def _judge(code, timed_out: bool, text: str, expected: list[str]) -> tuple[list[str], list[str], str]:
    """(failed names, skipped names, why the file does not pass; "" when it does)."""
    lines = text.splitlines()
    fails = [_case_name(m.group(1)) for m in map(FAIL_LINE.match, lines) if m]
    failed = sorted(set(fails))
    skipped = sorted({_case_name(m.group(1)) for m in map(SKIP_LINE.match, lines) if m})
    summary = next((x for x in reversed(lines) if x.startswith("FAILED:")), None)
    count = re.match(r"FAILED:\s*(\d+)\b", summary or "")
    unexpected = [n for n in failed if n not in expected]
    if timed_out:
        why = "timed out"
    elif any(x.startswith("NOT_RUN") for x in lines):
        why = "a NOT_RUN line"
    elif any(x.startswith("SINGLE CASE") for x in lines):
        why = "a SINGLE CASE line"
    elif code == 0:
        if failed or summary:
            why = "exit 0 with a failure line"
        elif not any(re.match(r"PASS\b|OK:", x) for x in lines):
            why = "no PASS line or OK: summary"
        else:
            why = ""
    elif code != 1:
        why = f"exit code {code}"
    elif not failed:
        why = "exit 1 without a FAIL line"
    elif not count or int(count.group(1)) != len(fails):
        why = "the FAILED: summary does not match the FAIL lines"
    else:
        why = f"unexpected failures: {', '.join(unexpected)}" if unexpected else ""
    return failed, skipped, why


def _as_committed(top: str, sha: str, rel: str) -> bool:
    """The file's content is its blob at sha: `git status` does not see assume-unchanged or skip-worktree edits."""
    return (Path(top, rel).is_file()
            and git("hash-object", "--", rel, cwd=top) == git("rev-parse", f"{sha}:{rel}", cwd=top))


def _hidden_files(top: str) -> list[str]:
    """Tracked files whose edits `git status` does not show: assume-unchanged (lower case) or skip-worktree (S)."""
    return [x[2:] for x in git("ls-files", "-v", "-z", cwd=top).split("\0") if x and (x[0].islower() or x[0] == "S")]


def _baseline_has_file(s: dict) -> bool:
    """False for a sprint without a recorded baseline. A baseline that cannot be inspected refuses the command."""
    if not s.get("base"):
        return False
    try:
        return _has_runner_file(s["base"])
    except GitError as e:
        sys.exit(f"ledger: cannot read the baseline of sprint {s['id']} ({e}); fetch it before run-tests or verify")


def _config_rev(s: dict, tested: str) -> str:
    """The commit harness-runner.json is read from: the sprint baseline (reviewed, merged) when it has the file."""
    return s["base"] if _baseline_has_file(s) else tested


def _is_test_file(rel: str) -> bool:
    name = rel.rsplit("/", 1)[-1].lower()
    return name.endswith(("_test.py", "_test.dart")) or (name.startswith("test_") and name.endswith(".py"))


def _run_reaches(s: dict, t: dict, ran_at: str) -> bool:
    """A runner record made on `ran_at` belongs to the product code of the task's verify. Git doubt counts as yes."""
    try:
        last = t["commits"][-1]
        return ran_at in _product_commit(last)[1] or _covers(s, last, ran_at)
    except GitError:
        return True


def _revoke_passes(d: dict, s: dict, record: dict) -> list[str]:
    """A failing run turns the verify pass of every task of the sprint whose code it ran on (its own task included) into
    a fail; the sprint regression and an approval based on it no longer count."""
    revoked = []
    for t in s["tasks"]:
        v = t.get("verify") or {}
        # the task's own tests failing on any head that contains its commit revoke it, recorded commits or not
        own = any(r["id"] == record["id"] for r in t.get("test_runs") or [])
        if v.get("result") == "pass" and t["commits"] and (
                _run_reaches(s, t, record["head"]) or (own and is_ancestor(t["commits"][-1], record["head"]))):
            t["verify"] = {**v, "result": "fail", "revoked_by": record["id"], "revoked_at": now()}
            recompute(t)
            revoked.append(t["id"])
    if revoked:
        s.pop("regression", None)
        if (d.get("approval") or {}).get("sprint") == s["id"]:
            d["approval"] = None
        event(d, "verify-revoked", tasks=revoked, run=record["id"])
    return revoked


def c_run_tests(a, d):
    """Run each named test file once and record what happened. The files run without the ledger lock."""
    s = find_task(d, a.id)[0]
    role = (a.by or "").strip().lower()
    if role not in TEST_ROLES:
        sys.exit(f"ledger: run-tests needs --by <one test agent role>: {', '.join(sorted(TEST_ROLES))}")
    if not a.files:
        sys.exit("ledger: run-tests needs named test files after `--`; it never runs a whole suite")
    if not (math.isfinite(a.timeout) and a.timeout > 0):
        sys.exit("ledger: --timeout must be a positive number of seconds")
    top = git("rev-parse", "--show-toplevel")
    root = Path(top).resolve()
    sha = git("rev-parse", "HEAD")
    tree = git("rev-parse", f"{sha}^{{tree}}")
    cfg = _runner_config(_config_rev(s, sha))
    plan: dict[str, list[str]] = {}
    for name in a.files:
        full = Path(name).resolve()
        if name.startswith("-") or not full.is_relative_to(root):
            sys.exit(f"ledger: {name} is not a test file inside the repository")
        rel = full.relative_to(root).as_posix()
        if rel.startswith("-") or git("--literal-pathspecs", "ls-files", "-z", "--", rel, cwd=top) != rel + "\0":
            sys.exit(f"ledger: {name} is not a tracked file")
        ext = full.suffix.lower()
        if ext not in (".py", ".dart"):
            sys.exit(f"ledger: no runner for {name}; only .py and .dart test files can be run")
        if not _is_test_file(rel):
            sys.exit(f"ledger: {name} is not a test file (test_*.py, *_test.py or *_test.dart)")
        plan[rel] = [sys.executable, *PY_FLAGS, rel] if ext == ".py" else [*DART_COMMAND, rel]
    if _tree_dirt(top):
        sys.exit("ledger: run-tests needs a clean tree (no tracked change, no non-ignored untracked file)")
    for rel in plan:
        if not _as_committed(top, sha, rel):
            sys.exit(f"ledger: {rel} differs from the committed file (needs a clean tree; see assume-unchanged/skip-worktree)")
    if hidden := _hidden_files(top):
        sys.exit(f"ledger: {', '.join(hidden[:5])} marked assume-unchanged or skip-worktree; an edit there would not be "
                 "seen, clear the mark first (`git update-index --no-assume-unchanged` / `--no-skip-worktree`)")
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith("PYTHON") and k.upper() not in ("HV2_CASE", "HV2_LIMIT", "HV2_CASE_LIMIT")}
    env["PYTHONDONTWRITEBYTECODE"] = "1"  # for the processes a test starts
    rows = []
    record = {"id": os.urandom(8).hex(), "head": sha, "tree": tree, "role": role,
              "files": [{"path": rel, "command": argv, "ok": False, "why": "started, no result"}
                        for rel, argv in plan.items()]}
    with locked() as data:  # written first: an interrupted run stays on record as failed
        _under_lock()
        sprint, task = find_task(data, a.id)
        if sprint.get("state") == "closed":
            sys.exit(f"ledger: {a.id} belongs to closed sprint {sprint['id']}; run-tests records only for an open sprint")
        started = time.time()  # under the lock: a verify recorded while we waited for it is older than this run
        record.update(at=now(), start=started, stop=started)
        task.setdefault("test_runs", []).append(record)
    for rel, argv in plan.items():
        print(f"RUN {rel}", flush=True)
        begin = time.monotonic()
        code, timed_out, raw = _run_file(argv, top, env, min(a.timeout, MAX_TIMEOUT))
        text = raw.decode("utf-8", errors="replace")
        failed, skipped, why = _judge(code, timed_out, text, cfg["expected_failures"].get(rel, []))
        rows.append({"path": rel, "command": argv, "exit": code, "seconds": round(time.monotonic() - begin, 1),
                     "sha256": hashlib.sha256((root / rel).read_bytes()).hexdigest() if (root / rel).is_file() else None,
                     "output_sha256": hashlib.sha256(raw).hexdigest(), "failed": failed, "skipped": skipped,
                     "ok": not why, "why": why})
        if why:
            print("\n".join(text.splitlines()[-40:]))
    stopped = time.time()
    if (git("rev-parse", "HEAD") != sha or _tree_dirt(top) or _hidden_files(top)
            or not all(_as_committed(top, sha, rel) for rel in plan)):  # recorded as a failure, not left out
        for r in rows:
            r["ok"], r["why"] = False, "HEAD or the tree changed during the run"
    ok = all(r["ok"] for r in rows)
    try:
        with locked(wait=600) as data:
            _under_lock()
            sprint, task = find_task(data, a.id)
            runs = task.setdefault("test_runs", [])
            runs[:] = [r for r in runs if r.get("id") != record["id"]]
            runs.append({**record, "at": now(), "stop": stopped, "files": rows})
            revoked = [] if ok else _revoke_passes(data, sprint, record)
            event(data, "run-tests", task=a.id, result="pass" if ok else "fail")
    except SystemExit as e:
        sys.exit(f"{e}; the results were NOT recorded (the run stays on record as started, which counts as failed); run again")
    for r in rows:
        print(f"{'PASS' if r['ok'] else 'FAIL'} {r['path']}" + (f": {r['why']}" if r["why"] else "")
              + (f" (expected: {', '.join(r['failed'])})" if r["ok"] and r["failed"] else ""))
    if revoked:
        print(f"verify pass revoked for {', '.join(revoked)}: fix, run the tests again and record verify again")
    return 0 if ok else 1


def _command_allowed(row: dict) -> bool:
    """The row names a test file and holds the built-in command for it: the rules run-tests itself applies."""
    path, cmd = row["path"], row["command"]
    if not _is_test_file(path):
        return False
    ext = Path(path).suffix.lower()
    if ext == ".py":
        return (cmd[1:] == [*PY_FLAGS, path]
                and bool(re.fullmatch(r"(python|pypy|py)[\d.]*(\.exe)?", cmd[0].replace("\\", "/").rsplit("/", 1)[-1], re.I)))
    return ext == ".dart" and cmd == [*DART_COMMAND, path]


def _in_a_run(record: dict, runs) -> bool:
    """The record was made while one of these agent runs was open."""
    return any(e["start"] <= record["start"] and record["stop"] <= e["stop"] for e in runs)


def _runner_opted_in(s: dict, tip: str) -> bool:
    if not (_baseline_has_file(s) or any(_has_runner_file(rev) for rev in (tip, head()))):
        return False
    _runner_config(_config_rev(s, tip))  # refused here also when there is no record yet
    return True


QUALIFYING_ROLES = ("functional-test-reviewer", "tdd-guide")  # whose runner record counts as evidence


def _covers(s: dict, last: str, h: str) -> bool:
    """`h` is `last` or a later head that only adds docs, tests or recorded commits of the sprint."""
    if h == last:
        return True
    sprint_commits = {c for x in s["tasks"] for c in x.get("commits", [])}
    return is_ancestor(last, h) and all(
        c in sprint_commits or _docs_or_tests_only(c) for c in git("rev-list", f"{last}..{h}").splitlines())


def _latest_results(s: dict, last: str, entries: list) -> tuple[dict, list]:
    """(path -> (passed, record head)) of the latest result of every file over all records for the product code of
    `last`, and the records made on `last` or on a later head that only adds docs, tests or recorded sprint commits.
    A failure counts from any record. A pass clears it only from a record that could qualify as evidence: every file
    passed with its built-in command and a test file name, by a qualifying role, inside an agent run that is bound to
    this product code (the snapshot check of require_agent_run)."""
    cur, same_product = _product_commit(last)
    since = _commit_time(cur)
    sprint_commits = {c for x in s["tasks"] for c in x.get("commits", [])}
    latest, strict = {}, []
    here = os.path.normcase(str(main_root().resolve()))
    bound = {role: list(_bound_runs(entries, role, here, last, cur, same_product, since, None, sprint_commits))
             for role in QUALIFYING_ROLES}
    for r in sorted((r for x in s["tasks"] for r in x.get("test_runs") or []), key=lambda r: r["stop"]):
        later = _covers(s, last, r["head"])
        if not later and r["head"] not in same_product:
            continue
        _runner_config(_config_rev(s, r["head"]))  # a malformed or command-bearing file refuses verify too
        results = {f["path"]: bool(f["ok"]) and _command_allowed(f) for f in r["files"]}
        clears = all(results.values()) and _in_a_run(r, bound.get(r["role"], []))
        for path, ok in results.items():
            if not ok or clears or path not in latest:
                latest[path] = (ok, r["head"])
        if later:
            strict.append((r, all(results.values())))
    return latest, strict


def _removed_by_tests_only(path: str, ran_at: str, tip: str) -> bool:
    """The file is gone at `tip`, and every commit that removed or renamed it since `ran_at` is docs/tests-only."""
    if git("--literal-pathspecs", "ls-tree", "--full-tree", "--name-only", "-z", tip, "--", path):
        return False
    gone = git("--literal-pathspecs", "log", "--format=%H", "--no-renames", "--diff-filter=D", f"{ran_at}..{tip}", "--",
               path, cwd=git("rev-parse", "--show-toplevel")).splitlines()
    return bool(gone) and all(_docs_or_tests_only(c) for c in gone)


def _refuse_failing(latest: dict, tip: str, task_id: str) -> None:
    """Refuse while a file's latest result is a failure, unless docs/tests-only commits removed it before `tip`."""
    failing = sorted(p for p, (ok, ran_at) in latest.items() if not ok and not _removed_by_tests_only(p, ran_at, tip))
    if failing:
        sys.exit(f"ledger: the latest recorded test run fails for {', '.join(failing)}; fix it and run "
                 f"`ledger.py run-tests {task_id}` on those files again")


def require_test_run(s: dict, t: dict, roles: list[str], accepted: dict) -> None:
    """In a repository with harness-runner.json a pass also needs the runner's own records: the latest result of every
    file run for this product code passes, and one passing record was made while a named test agent's run was open."""
    last = t["commits"][-1]
    if not _runner_opted_in(s, last):
        return
    entries = _agents_state()
    latest, strict = _latest_results(s, last, entries)
    wanted = {r.lower() for r in roles} & set(QUALIFYING_ROLES)
    own = t.get("test_runs") or []
    qualified = any(good and r in own and r["role"] in wanted and _in_a_run(r, accepted.get(r["role"], []))
                    for r, good in strict)
    _refuse_failing(latest, head(), t["id"])
    if not qualified:
        sys.exit(f"ledger: verify pass needs a passing `ledger.py run-tests {t['id']}` record for {last[:12]} on the task's "
                 "test files that exist now, made by functional-test-reviewer or tdd-guide named in --by while that "
                 "agent's run was open")


def c_verify(a, d):
    s, t = find_task(d, a.id)
    if not t["commits"]:
        sys.exit(f"ledger: {a.id} has no commit yet; verify needs code (commit with 'Task: {a.id}')")
    roles = [r.strip() for r in (a.by or "").split(",") if r.strip()]
    if a.result == "pass":
        if not roles or any(r.lower() not in TEST_ROLES for r in roles):
            sys.exit(f"ledger: verify pass needs --by <test agent role(s)>: {', '.join(sorted(TEST_ROLES))}")
        if not any(r.lower() in ("functional-test-reviewer", "tdd-guide") for r in roles):
            sys.exit("ledger: verify pass requires functional-test-reviewer or tdd-guide in --by")
        if t.get("journey") and getattr(a, "e2e_na", False):
            sys.exit("ledger: --e2e-na cannot override a task marked journey=True")
        if t.get("journey") and not any(r.lower() == "e2e-runner" for r in roles):
            sys.exit("ledger: journey task requires e2e-runner in --by")
        run_starts = [require_agent_run(r, t["commits"][-1], f"a verify pass ({r})") for r in roles]
        run_stops = [require_agent_run(r, t["commits"][-1], f"a verify pass ({r})", field="stop") for r in roles]
        # the runs a runner record may lie in: bound to the task commit, or to a later head adding only what a record
        # head may add (docs, tests, recorded sprint commits)
        accepted = {r.lower(): [] for r in roles}
        sprint_commits = {c for x in s["tasks"] for c in x.get("commits", [])}
        for r in roles:
            require_agent_run(r, t["commits"][-1], f"a verify pass ({r})", sprint_commits=sprint_commits,
                              accepted=accepted[r.lower()])
        require_test_run(s, t, roles, accepted)
    else:
        run_starts, run_stops = [], []
    categories = {
        "functional": any(r.lower() in ("functional-test-reviewer", "tdd-guide") for r in roles),
        "e2e": "applicable" if any(r.lower() == "e2e-runner" for r in roles) else ("not-applicable" if getattr(a, "e2e_na", False) or not t.get("journey") else "missing"),
    }
    t["verify"] = {"result": a.result, "evidence": a.evidence, "at": now(), "task_commit": t["commits"][-1],
                   "by": ", ".join(roles) if roles else None, "categories": categories,
                   "recorded": time.time(), "run_start": max(run_starts) if run_starts else None,
                   "run_stop": max(run_stops) if run_stops else None}
    recompute(t)
    s.pop("regression", None)  # it was run before this verify, so it and an approval based on it no longer count
    if (d.get("approval") or {}).get("sprint") == s["id"]:
        d["approval"] = None
    event(d, "verify", task=a.id, result=a.result)
    print(f"{a.id} verify={a.result} state={t['state']}")


def c_sprint_regression(a, d):
    """Record the separate full-sprint regression test pass on outgoing HEAD before sprint approval."""
    s = next((item for item in d["sprints"] if item["id"] == a.id), None)
    if not s:
        sys.exit(f"ledger: sprint {a.id} not found")
    h = resolve(a.head) if a.head else head()
    roles = [r.strip() for r in (a.by or "").split(",") if r.strip()]
    if not roles or any(r.lower() not in TEST_ROLES for r in roles):
        sys.exit(f"ledger: sprint-regression needs --by <test agent role(s)>: {', '.join(sorted(TEST_ROLES))}")
    if not any(r.lower() == "functional-test-reviewer" for r in roles):
        sys.exit("ledger: sprint-regression requires functional-test-reviewer in --by")
    if any(task.get("journey") for task in s.get("tasks", []) if not task.get("blocked")) and not any(r.lower() == "e2e-runner" for r in roles):
        sys.exit("ledger: sprint with non-blocked journey tasks requires e2e-runner in --by for sprint-regression")
    last_task_run = max(
        (_verify_end(t) for t in s.get("tasks", []) if not t.get("blocked")),
        default=0.0,
    )
    not_verified = unverified_tasks(s)
    if not_verified:
        sys.exit(f"ledger: sprint-regression requires all non-blocked tasks verified pass first (pending: {', '.join(not_verified)}){STALE_HINT}{_unfinished_hint(s, not_verified)}")
    if last_task_run == math.inf:
        sys.exit("ledger: a task verify has no recorded end time (older record); record the verify again before the sprint regression")
    accepted = {r.lower(): [] for r in roles}
    run_starts_by_role = {
        r: require_agent_run(r, h, f"sprint {a.id} full regression ({r})", min_start=last_task_run or None,
                             accepted=accepted[r.lower()])
        for r in roles
    }
    if _runner_opted_in(s, h):  # the latest-result check of verify, and a passing record of this regression itself
        latest, records = _latest_results(s, h, _agents_state())
        _refuse_failing(latest, h, "<task>")
        if not any(good and r["head"] == h and _in_a_run(r, accepted.get(r["role"], [])) for r, good in records):
            sys.exit(f"ledger: sprint-regression needs a passing `ledger.py run-tests <task>` record for {h[:12]}, made "
                     "while the regression run of a role in --by was open")
    declared = [x.strip() for x in (getattr(a, "covered_tasks", "") or "").split(",") if x.strip()]
    expected = {t["id"] for t in s.get("tasks", []) if not t.get("blocked")}
    if expected and not declared:
        sys.exit("ledger: sprint-regression requires explicit --covered-tasks <comma-separated task IDs>")
    if not expected.issubset(set(declared)):
        missing = sorted(expected - set(declared))
        sys.exit(f"ledger: sprint-regression --covered-tasks is missing non-blocked tasks: {', '.join(missing)}")
    s["regression"] = {"head": h, "by": ", ".join(roles), "evidence": a.evidence, "at": now(),
                       "run_starts": run_starts_by_role,
                       "oldest_run_start": min(run_starts_by_role.values()),
                       "declared_covered_tasks": declared}
    event(d, "sprint-regression", sprint=a.id, head=h)
    print(f"sprint {a.id} regression recorded for {h[:12]} by {', '.join(roles)}")


def c_review(a, d):
    s, t = find_task(d, a.id)
    if not t["commits"]:
        sys.exit(f"ledger: {a.id} has no commit yet")
    if a.result == "accepted":
        by = [r.strip() for r in (a.by or "").split(",") if r.strip()]
        if not by or not all(is_reviewer(r) for r in by):
            sys.exit("ledger: review accepted needs --by <reviewer role[,role]> (the reviewers route.py chose; "
                     "an implementation, test or general agent is not a reviewer)")
        sprint_commits = {c for x in s["tasks"] for c in x.get("commits") or []}
        for r in by:
            require_agent_run(r, t["commits"][-1], "an accepted review", sprint_commits=sprint_commits)
    t["review"] = {"result": a.result, "findings": a.findings, "at": now(), "task_commit": t["commits"][-1],
                   "by": a.by or None}
    recompute(t)
    event(d, "review", task=a.id, result=a.result)
    print(f"{a.id} review={a.result} state={t['state']}")


def c_tokens(a, d):
    _, t = find_task(d, a.id)
    t["tokens"] = {**(t.get("tokens") or {}), "code": a.code, "tests": a.tests, "docs": a.docs}
    print(f"{a.id} tokens recorded")


COLLECTS_USAGE = ("verify", "review", "sprint-close")


def collect_usage(report: bool = False) -> bool:
    """Recompute token usage from the client logs. The logs are read without the ledger lock (they can be large); only
    the recompute runs under it. A failure never fails the command that triggered it: it is noted, recorded in the
    ledger as `usage_error` until a later good collection, and answered with False."""
    started = dt.datetime.now(dt.timezone.utc).astimezone().isoformat(timespec="microseconds")
    # later than this collection's start; a time later than the current one is invalid and blocks nothing
    later = lambda value: bool(value) and (dt.datetime.fromisoformat(started) < dt.datetime.fromisoformat(value)
                                           <= dt.datetime.now(dt.timezone.utc))
    try:
        here = str(Path(__file__).resolve().parent)
        if here not in sys.path:  # `python -I` leaves the script folder out
            sys.path.insert(0, here)
        import usage
        sids = usage.session_ids(load())
        if not sids:
            if report:
                print("ledger: no ledger event names a session; no token usage to collect")
            return True
        reads = usage.read_sessions(sids)
        with locked() as d:
            result = usage.apply(d, reads, started)
            if result and not later((d.get("usage_error") or {}).get("at")):
                d.pop("usage_error", None)
        if result is None:
            if report:
                print("ledger: a later token usage collection is already stored; nothing changed")
            return True
        count, complete = result
        if report:
            print(f"ledger: token usage of {count} task(s) from {len(sids)} session(s), complete={str(complete).lower()}")
        elif not complete:
            print("ledger: note: token usage is incomplete for some figures", file=sys.stderr)
        return True
    except (Exception, SystemExit) as e:
        print(f"ledger: note: token usage not collected ({type(e).__name__}: {e})", file=sys.stderr)
        try:
            with locked() as d:
                values = [t.get("tokens") for s in d.get("sprints", []) for t in s.get("tasks", [])]
                values.append(d.get("tokens_unassigned"))
                if not any(later((v or {}).get("collected_at")) for v in values):
                    d["usage_error"] = {"at": started, "error": type(e).__name__}  # no message: it may hold local paths
        except (Exception, SystemExit) as again:
            print(f"ledger: note: the failed collection was not recorded ({type(again).__name__})", file=sys.stderr)
        return False


def c_usage(a, d):
    return 0 if collect_usage(report=True) else 1


REQ_ID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
HEAD_LINE = re.compile(r"^[\s*#>_]*HEAD\s*:\s*`?([0-9a-f]{7,64})", re.I | re.M)
REQUEST_HEAD_LINE = re.compile(r"^[\s*#>_]*HEAD\s*:\s*`?([0-9a-f]{7,64})`?\s*$", re.I | re.M)  # as in _pm_approval.py
# Reading a GPT-PM reply. Two questions with two different duties:
#  * Does it approve? Only when it has an APPROVE line and nothing in it can be read as a refusal. This side is at least
#    as strict as before the other verdicts existed and as the push hook's reader (harness/hooks/_pm_approval.py).
#  * If it does not approve, which verdict does it state? REVISE, BLOCKED or PARTIAL_APPROVE on a line of its own; the
#    findings around it ("BLOCKER: null dereference", "## Changes requested") are prose that agrees with it.
INVISIBLE_RE = re.compile("[\u200b-\u200f\u2060\ufeff\\\\]")  # zero-width characters and the Markdown escape
# `~~` stays: a struck-through APPROVE is withdrawn, not stated. A `*` bullet loses its star, so "* NOT APPROVED yet"
# refuses like a line that begins with the word, as before and as in the push hook's reader.
DECORATION_RE = re.compile(r"[`*]|(?<![A-Za-z0-9])_+|_+(?![A-Za-z0-9])")
STRUCTURE_RE = re.compile(r"^[\W\d_]+")  # quote, heading, list marker, numbering, symbols before the first letter
VERDICT_LABEL = re.compile(r"^(?:FINAL[_ ])?VERDICT\s*:", re.I)
APPROVE_LINE = re.compile(r"^[\s#>]*(?:(?:FINAL[_ ])?VERDICT\s*:\s*)?APPROVED?[\s.]*$", re.I)
OTHER_VERDICTS = {
    "PARTIAL_APPROVE": re.compile(r"PARTIAL(?:LY)?[_ ]APPROV(?:E|ED|AL)", re.I),
    "REVISE": re.compile(r"REVISE|CHANGES[_ ]REQUESTED|REQUEST[_ ]CHANGES", re.I),
    "BLOCKED": re.compile(r"BLOCKED", re.I),
}
LABELLED_ONLY = {"BLOCKED": re.compile(r"BLOCKER|BLOCK", re.I)}  # a bare "Blocker" is a section title, not a verdict
RECORDABLE = ("APPROVE", "PARTIAL_APPROVE", "REVISE", "BLOCKED")
# next to an APPROVE each of these refuses the reply
NEGATIVE_LINE = re.compile(r"^[\s#>]*(?:VERDICT\s*:\s*)?(?:REVISE|REQUEST[_ ]CHANGES|MODIFY|REJECT|RESEND\b|NOT\s+APPROVED"
                           r"|CHANGES[_ ]REQUESTED(?!\s*:\s*(?:none|no|nil|n/a|nothing|0)\s*[.!]?\s*$))", re.I)
# The reader as it was before the other verdicts existed (commit 94feff8), read on the reply as it arrived (its
# refusals on the cleaned lines as well). A reply approves only if this reader approves it too, so nothing it refused can open delivery now, whatever the newer rules say.
OLD_APPROVE = re.compile(r"^[\s*#>_]*(?:VERDICT\s*:\s*)?APPROVE[D]?[\s*_.]*$", re.I)
OLD_NEGATIVE = re.compile(r"^[\s*#>_]*(?:VERDICT\s*:\s*)?(?:REVISE|REQUEST[_ ]CHANGES|MODIFY|REJECT|RESEND\b|NOT APPROVED)", re.I)
OLD_BLOCKED = re.compile(r"^[\s*#>_]*VERDICT\s*:\s*(?:RESEND|BLOCKED)[\s*_.]*$", re.I)
BARE_NEGATIVE = re.compile(r"(?:REVISE|REJECT(?:ED)?|MODIFY|RESEND|BLOCKED|REQUEST[_ ]CHANGES|CHANGES[_ ]REQUESTED|NOT APPROVED)"
                           r"[\s.!:]*", re.I)
BLOCKER_WITH_CONTENT = re.compile(r"^[\s#>]*(?:BLOCKER|BLOCKED)\s*[:\-\u2013\u2014]\s*"
                                  r"(?![(\[]?\s*(?:none|no|nil|n/a|nothing|\u043d\u0435\u0442|0)\s*[)\]]?\s*[.!]?\s*$|[-\u2013\u2014]?\s*$)\S", re.I)
# upper case only, and only with what makes it a statement: "Blocked items: none" and "BLOCKED is recorded as ..." are prose
SHOUTED_REFUSAL = re.compile(r"^[\s#>]*(?:BLOCKED(?:\s+because\b|\s*[(.])|(?i:PARTIAL(?:LY)?[_ ]APPROV[A-Z]*)\s*[:\-\u2013\u2014(])")
QUALIFIED_APPROVE = re.compile(r"^[\s#>]*(?:(?:FINAL[_ ])?VERDICT\s*:\s*)?APPROVED?[_ ]WITH\b", re.I)


def reply_verdicts(text: str) -> tuple[set[str], bool]:
    """(verdicts stated, refused). Delivery opens on exactly {"APPROVE"} with refused False; `refused` is
    True when an approving reply also has a line that reads as a refusal, or a VERDICT line names no known word."""
    approve, others, unknown_label, negative = False, set(), False, False
    raw_lines = text.splitlines()  # the old reader read the reply as it came: nothing removed before its patterns
    both = raw_lines + [INVISIBLE_RE.sub("", l).replace("\xa0", " ") for l in raw_lines]
    if (not any(OLD_APPROVE.match(l) for l in raw_lines)
            or any(OLD_NEGATIVE.match(l) or OLD_BLOCKED.match(l) for l in both)):
        negative = True  # only matters when the newer reading finds an approval
    for raw in text.splitlines():
        plain = DECORATION_RE.sub("", INVISIBLE_RE.sub("", raw).replace("\xa0", " "))
        bare = STRUCTURE_RE.sub("", plain).strip()
        label = VERDICT_LABEL.match(bare)
        word = (bare[label.end():] if label else bare).strip().rstrip(".!").rstrip()
        heading = plain.lstrip(" \t>").startswith("#")
        name = next((n for n, rx in OTHER_VERDICTS.items() if rx.fullmatch(word)), None)
        if not name and label:
            name = next((n for n, rx in LABELLED_ONLY.items() if rx.fullmatch(word)), None)
        if APPROVE_LINE.match(plain):
            approve = True
        elif name and (label or not heading or name != "REVISE"):  # "## Changes requested" is a section title
            others.add(name)
        elif label and not re.fullmatch(r"APPROVED?", word, re.I):
            unknown_label = True
        if (NEGATIVE_LINE.match(plain) or BARE_NEGATIVE.fullmatch(bare) or BLOCKER_WITH_CONTENT.match(plain)
                or SHOUTED_REFUSAL.match(plain) or QUALIFIED_APPROVE.match(plain)):
            negative = True
    if approve:
        return {"APPROVE"} | others, unknown_label or negative
    return others, unknown_label


def pm_bridge_messages() -> Path | None:
    """PM Bridge's message log: HARNESS_PM_BRIDGE_MESSAGES, else a `pm-bridge/state/messages.jsonl` beside the project
    or beside one of its parent folders (the workspace layout: <workspace>/<project>, <workspace>/pm-bridge)."""
    env = os.environ.get("HARNESS_PM_BRIDGE_MESSAGES")
    if env:
        return Path(env)
    for p in [main_root(), *main_root().parents]:
        c = p.parent / "pm-bridge" / "state" / "messages.jsonl"
        if c.is_file():
            return c
    return None


def find_pm_review(request_id: str, h: str, project: str, scope: str | None = None,
                   verdicts: tuple[str, ...] = ("APPROVE",), reject_scoped: bool = False,
                   delivery_scope: tuple[str, str, str] | None = None, full_request_head: bool = False
                   ) -> tuple[str | None, str, str | None]:
    """Return (reply ID, error, verdict) for the latest correlated GPT-PM reply matching the requested scope and HEAD."""
    path = pm_bridge_messages()
    if not path:
        return None, "PM Bridge message log not found (set HARNESS_PM_BRIDGE_MESSAGES)", None
    norm = lambda s: re.sub(r"[^a-z0-9]", "", str(s or "").lower())
    out_text, requests, replies = "", 0, []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                if request_id not in line:
                    continue
                try:
                    r = json.loads(line)
                except ValueError:
                    continue  # also a partial last line while PM Bridge is writing
                if not isinstance(r, dict) or r.get("reviewRequestId") != request_id:
                    continue
                if norm(r.get("project")) != norm(project):
                    continue  # a record must name this project
                if r.get("direction") == "outbound":
                    out_text += str(r.get("text") or "")
                    requests += 1
                elif r.get("direction") == "inbound" and r.get("correlated"):
                    replies.append(r)
    except OSError as e:
        return None, f"cannot read {path}: {e}", None
    if not replies:
        return None, f"no correlated GPT-PM reply to request {request_id} for project {project} in {path}", None
    # only the NEWEST reply decides: an APPROVE followed by a REVISE/RESEND to the same request is not an approval
    r = replies[-1]
    text = str(r.get("text") or "")
    lines = text.splitlines()
    verdicts_found, unrecordable = reply_verdicts(text)
    verdict = next(iter(verdicts_found)) if len(verdicts_found) == 1 and not unrecordable else None
    if verdict not in verdicts:
        said = (f"its verdict is {verdict}" if verdict else
                "it states several verdicts" if len(verdicts_found) > 1 else
                "it has a line the ledger reads as a refusal or cannot record" if unrecordable else
                "it has no verdict line")
        return None, f"the latest GPT-PM reply to {request_id} is not a bare {' or '.join(verdicts)}: {said}", None
    if scope is not None:
        scopes = [line.strip() for line in out_text.splitlines() if line.strip().startswith("HARNESS_REVIEW_SCOPE:")]
        if scopes != [f"HARNESS_REVIEW_SCOPE: {scope}"]:
            return None, f"request {request_id} must contain exactly HARNESS_REVIEW_SCOPE: {scope}", None
        if scope.startswith("SUPERSEDE "):
            _, old, replacement = scope.rsplit(" ", 2)
            pairs = [line.strip() for line in lines if line.strip().startswith("SUPERSEDE:")]
            if pairs != [f"SUPERSEDE: {old} → {replacement}"]:
                return None, "supersession reply must confirm the exact old and replacement commits", None
    elif reject_scoped and any(line.strip().startswith("HARNESS_REVIEW_SCOPE:") for line in out_text.splitlines()):
        return None, f"request {request_id} is scoped and cannot be used for an unscoped approval", None
    if delivery_scope:
        target, base, remote = delivery_scope
        marker = "HARNESS_DELIVERY_BASE:"
        found = [line.strip() for line in out_text.splitlines() if line.strip().startswith(marker)]
        expected = f"{marker} {target} {base} {remote}"
        if found != [expected]:
            return None, f"request {request_id} must contain exactly {expected}", None
    heads = HEAD_LINE.findall(text)  # the reply itself must name the HEAD; our own request text proves nothing
    if not heads or not all(h.startswith(x.lower()) for x in heads):
        return None, f"the {verdict} reply to {request_id} names HEAD {', '.join(heads) or '(none)'}, not {h[:12]}", None
    if scope is not None and (len(heads) != 1 or heads[0].lower() != h.lower()):
        return None, f"scoped reply to {request_id} must name the full HEAD {h}", None
    if full_request_head:  # what the push gate demands of request and reply (harness/hooks/_pm_approval.py)
        answered = REQUEST_HEAD_LINE.findall(text)
        if r.get("correlated") is not True:
            return None, f"the latest reply to {request_id} is not marked `correlated: true`", None
        if not answered or not all(h.startswith(x.lower()) for x in answered):
            return None, f"the {verdict} reply to {request_id} has no line that is only `HEAD: {h}`", None
        named = REQUEST_HEAD_LINE.findall(out_text)
        if requests != 1 or len(named) != 1 or named[0].lower() != h.lower():
            return None, f"request {request_id} must be one review request naming exactly one full `HEAD: {h}`", None
    reply_id = r.get("replyId") or r.get("messageId")
    if not isinstance(reply_id, str) or not reply_id.strip() or reply_id.strip().lower() == "none":
        return None, f"correlated reply to {request_id} has no valid reply ID", None
    return reply_id, "", verdict


def find_pm_approve(request_id: str, h: str, project: str) -> tuple[str | None, str]:
    """Backward-compatible APPROVE-only verifier used by existing callers."""
    reply, why, _ = find_pm_review(request_id, h, project)
    return reply, why


def protected_delivery_base(target: str, tip: str, advertised: str | None = None) -> str:
    """Resolve the protected baseline and reject a stale or non-fast-forward delivery."""
    base = resolve(f"refs/remotes/origin/{target}")
    if advertised is not None and advertised != base:
        raise GitError(f"protected {target} changed; fetch before reviewing the outgoing range")
    if not is_ancestor(base, tip):
        raise GitError(f"outgoing HEAD is not a fast-forward of protected {target}")
    return base


def outgoing_commits(tip: str, base: str | None) -> set[str] | None:
    return set(git("rev-list", f"{base}..{tip}").splitlines()) if base else None


def origin_push_url() -> str:
    """The one push URL of origin; several would let a delivery reach a remote that was never checked."""
    urls = git("remote", "get-url", "--push", "--all", "origin").splitlines()
    if len(urls) != 1:
        raise GitError("origin must have exactly one push URL for protected delivery")
    return urls[0]


def delivery_remote_fingerprint(url: str | None = None) -> str:
    configured = origin_push_url()
    if not configured or (url is not None and url != configured):
        raise GitError("delivery remote does not match the configured origin")
    return hashlib.sha256(configured.encode("utf-8")).hexdigest()


def origin_heads(*refs: str) -> dict[str, str]:
    """What origin's push URL advertises for refs. Fails closed; the URL (it may hold a token) is never printed."""
    url = origin_push_url()
    try:
        r = subprocess.run(["git", "ls-remote", "--", url, *refs], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=30, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    except (OSError, subprocess.SubprocessError) as exc:
        raise GitError(f"cannot look up protected branches on origin: {type(exc).__name__}") from None
    if r.returncode != 0:
        raise GitError(f"cannot look up protected branches on origin (git ls-remote exit {r.returncode})")
    rows = (line.split("\t") for line in r.stdout.splitlines())
    return {row[1]: row[0] for row in rows if len(row) == 2 and row[1] in refs}


def has_protected_origin() -> bool:
    if any(git("show-ref", "--verify", "--hash", f"refs/remotes/origin/{name}", check=False)
           for name in ("main", "master")):
        return True
    if "origin" not in git("remote").splitlines():
        return False
    return bool(origin_heads("refs/heads/main", "refs/heads/master"))  # never fetched is not the same as absent


def require_current_target(target: str, base: str) -> None:
    """Fail closed unless origin itself still advertises the local origin/<target> baseline."""
    ref = f"refs/heads/{target}"
    if origin_heads(ref).get(ref) != base:
        raise GitError(f"protected {target} changed on origin; fetch before reviewing the outgoing range")


def commit_code_paths(sha: str) -> list[str]:
    """Paths of commit sha that are not strictly non-code. A two-parent merge is compared with the automatic merge of
    its parents, so only conflicted paths and hand-made changes count; joining histories cleanly adds nothing."""
    parents = _commit_parents(sha)
    listing = ("diff-tree", "--no-commit-id", "--name-only", "-r", "-z", "--no-renames")
    files: list[str] = []
    if len(parents) == 2:
        r = subprocess.run(["git", "merge-tree", "--write-tree", "-z", "--name-only", "--no-messages", *parents],
                           capture_output=True, text=True, encoding="utf-8", errors="replace")
        if r.returncode not in (0, 1):
            raise GitError(f"cannot recompute merge {sha[:12]}: {r.stderr.strip()}")
        tree, *conflicted = r.stdout.split("\0")
        files = conflicted + git(*listing, tree, sha).split("\0")
    elif parents:  # an ordinary commit; an octopus merge is compared with its first parent
        repo = _repo() if _full(sha) else None
        raw = repo.raw_diff(parents[0], sha) if repo else None
        if raw is None:
            files = git(*listing, parents[0], sha).split("\0")
        else:  # the paths of the raw diff are the names; strip() as git() does
            files = "".join(p + "\0" for p in _text(raw).split("\0")[1::2]).strip().split("\0")
    else:
        files = git(*listing, "--root", sha).split("\0")
    return sorted({f for f in files if f and not GENERATED_REPORT_RE.match(f) and not safe_non_code_path(f)})


def _prefetch_parent_diffs(shas) -> None:
    """Read in one call the first-parent diffs commit_code_paths will ask for. Only speeds up; never fails."""
    try:
        repo = _repo()
        if not repo:
            return
        repo.know(shas)
        rows = [(sha, repo.commit(sha)) for sha in shas]
        repo.tree_diffs([(row[2][0], sha) for sha, row in rows if row and len(row[2]) == 1])
    except (Exception, SystemExit):
        _reset_memo()


def unrecorded_code_commits(delta: set[str], candidates: list[dict]) -> list[str]:
    """Outgoing commits that change code and that no task of a candidate sprint records. A delivery that belongs to no
    sprint (an operator-directed fix) is covered by the unscoped full-HEAD approval, so nothing is listed for it."""
    if not candidates:
        return []
    recorded = {sha for sprint in candidates for task in sprint["tasks"] for sha in task.get("commits", [])}
    _prefetch_parent_diffs(delta - recorded)
    return [sha for sha in sorted(delta - recorded) if commit_code_paths(sha)]


def unpublished_closed_sprints(data: dict, delta: set[str] | None) -> list[str]:
    """Closed sprints that recorded an outgoing code commit. Closing a sprint does not end its delivery duties, so such
    a commit is delivered only after `reopen`, with the sprint's own regression and approval."""
    return [s["id"] for s in data["sprints"] if s.get("state") == "closed" and delta
            and any(sha in delta and commit_code_paths(sha) for t in s["tasks"] for sha in t.get("commits", []))]


CLOSED_HINT = "outgoing code of closed sprint(s) was never delivered; run `ledger.py reopen <id> --reason ...` and review it: "
STALE_HINT = "; a pass recorded before the task's latest product code does not count, verify the task again"


def _verified_at(v: dict) -> float | None:
    """When the verify was recorded. Older records have no `recorded`: the test run's end, else the `at` text."""
    for key in ("recorded", "run_stop"):
        if v.get(key):
            return float(v[key])
    if not v.get("at"):
        return None
    try:
        return dt.datetime.fromisoformat(v["at"]).timestamp()
    except (TypeError, ValueError):
        return 0.0  # unreadable time: every unfinished run counts


def _unfinished_runs_after(sprint: dict, t: dict) -> list[tuple[str, dict]]:
    """(task id, record) of the runner records without a result (interrupted, or still running) made after the task's
    verify on its code."""
    recorded = _verified_at(t.get("verify") or {})
    if recorded is None:
        return []
    return [(x["id"], r) for x in sprint.get("tasks", []) for r in x.get("test_runs") or []
            if r["start"] > recorded and any(f.get("why") == "started, no result" for f in r["files"])
            and (x["id"] == t["id"] or _run_reaches(sprint, t, r["head"]))]


def _unfinished_hint(sprint: dict, ids: list[str]) -> str:
    """Name the unfinished test runs that keep the tasks `ids` from counting as verified."""
    found = {r["id"]: f"run {r['id']} of {tid} ({r['role']}, started {r['at']}: "
                      f"{', '.join(f['path'] for f in r['files'])})"
             for t in sprint.get("tasks", []) if t["id"] in ids for tid, r in _unfinished_runs_after(sprint, t)}
    return (f"; unfinished test run(s) without a result: {'; '.join(found.values())}: run those files again, "
            "then verify again") if found else ""


def unverified_tasks(sprint: dict) -> list[str]:
    """Non-blocked tasks without a passing verify that still covers their code: a pass recorded before a later
    product-code commit of the task is stale and does not count."""
    pending = []
    for t in sprint.get("tasks", []):
        v = t.get("verify") or {}
        if not t.get("blocked") and (v.get("result") != "pass" or not _evidence_fresh(t, v.get("task_commit"))
                                     or _unfinished_runs_after(sprint, t)):
            pending.append(t["id"])
    return pending


def unreviewed_tasks(sprint: dict, base: str | None = None) -> list[str]:
    """Tasks without an accepted internal review that still covers their code. With one GPT-PM review per sprint this is
    the only review a task commit gets before the sprint review. Exempt: a blocked task with no product-code commit
    outside the published `base` (no base: every commit is outgoing), and a trivial task (also by its routed risk) whose
    commits are all docs-only or tests-only."""
    pending, published = [], None
    for t in sprint.get("tasks", []):
        # git is asked only for the two exemptions: an ordinary task needs nothing but its review record
        trivial = t.get("risk") == "trivial" and (t.get("routing") or {}).get("risk") in (None, "trivial")
        if t.get("blocked") or trivial:
            code = [c for c in t.get("commits") or [] if not _docs_or_tests_only(c)]
            if code and t.get("blocked"):
                if published is None:
                    published = set(git("rev-list", base).splitlines()) if base else set()
                code = [c for c in code if c not in published]
            if not code:
                continue
        r = t.get("review")
        if not isinstance(r, dict) or r.get("result") != "accepted" or not _evidence_fresh(t, r.get("task_commit")):
            pending.append(t["id"])
    return pending


REVIEW_HINT = "; record it with `ledger.py review <id> --result accepted --by <reviewer roles>` after the task's latest product code"


def pushes_to_origin(remote: str | None, url: str | None) -> bool:
    """True when Git's pre-push arguments name origin: by name, or by origin's one push URL. A push to a literal URL
    hands the hook that URL as both arguments."""
    if not remote or not url:
        return False
    if remote == "origin":
        return True
    return remote == url and git("remote", "get-url", "--push", "--all", "origin", check=False).splitlines() == [url]


def c_delivery_scope(a, d):
    base = protected_delivery_base(a.target, head())
    print(f"HARNESS_DELIVERY_BASE: {a.target} {base} {delivery_remote_fingerprint()}")


def check_supersession(task: dict, old: str, tip: str, project: str, base: str | None,
                       record: dict) -> tuple[str | None, str]:
    replacement = record.get("replacement", "")
    target = record.get("target")
    rid = record.get("request_id", "")
    if (not base or target not in {"main", "master"} or record.get("base") != base
            or record.get("head") != tip or record.get("remote") != delivery_remote_fingerprint()
            or protected_delivery_base(target, tip) != base):
        return None, "supersession is not bound to this protected delivery"
    if (not task.get("commits") or old not in task["commits"][:-1]
            or not isinstance(replacement, str) or not re.fullmatch(r"[0-9a-f]{40}", replacement)
            or replacement not in task["commits"]
            or not is_ancestor(replacement, base) or is_ancestor(old, tip)):
        return None, "supersession requires an older recorded candidate and a protected replacement"
    if not isinstance(rid, str) or not REQ_ID_RE.fullmatch(rid):
        return None, "supersession has no valid request ID"
    reply, why, _ = find_pm_review(rid, tip, project, f"SUPERSEDE {task['id']} {old} {replacement}",
                                   delivery_scope=(target, base, record["remote"]))
    return reply, why


def c_record_supersession(a, d):
    sprint, task = find_task(d, a.id)
    if sprint.get("state") == "closed":
        sys.exit(f"ledger: cannot supersede a commit in closed sprint {sprint['id']}")
    tip = head()
    old, replacement = resolve(a.old), resolve(a.replacement)
    base = protected_delivery_base(a.target, tip)
    record = {"replacement": replacement, "target": a.target, "base": base, "head": tip,
              "remote": delivery_remote_fingerprint(), "request_id": a.request_id}
    reply, why = check_supersession(task, old, tip, d.get("project") or main_root().name, base, record)
    if not reply:
        sys.exit(f"ledger: supersession refused: {why}")
    records = task.setdefault("commit_supersessions", {}).setdefault(old, {})
    if tip in records:
        previous = records[tip]
        if all(previous.get(key) == value for key, value in record.items()) and previous.get("reply_id") == reply:
            print(f"{task['id']} supersession already recorded for {tip[:12]}")
            return
        sys.exit("ledger: a different supersession is already recorded for this HEAD")
    records[tip] = {**record, "reply_id": reply, "at": now()}
    event(d, "record-supersession", task=a.id, old=old, replacement=replacement, head=tip,
          target=a.target, base=base, request_id=a.request_id, reply_id=reply)
    print(f"{a.id} supersession recorded: {old[:12]} -> {replacement[:12]} at {tip[:12]}")


def sprint_receipt_error(sprint: dict, outgoing_head: str, project: str, sprint_request_id: str,
                         base: str | None = None, target: str | None = None) -> str | None:
    """Ensure every sprint commit outside the published base leads to outgoing_head or is validly superseded."""
    used = set()
    published = set(git("rev-list", base).splitlines()) if base else set()
    for task in sprint["tasks"]:
        for sha in [sha for sha in task.get("commits", []) if sha not in published]:
            if not is_ancestor(sha, outgoing_head):
                record = task.get("commit_supersessions", {}).get(sha, {}).get(outgoing_head)
                if not isinstance(record, dict):
                    return f"recorded commit {task['id']} {sha[:12]} is not an ancestor of outgoing HEAD {outgoing_head[:12]}"
                if record.get("target") != target:
                    return f"supersession for {task['id']} {sha[:12]} is bound to a different destination"
                reply, why = check_supersession(task, sha, outgoing_head, project, base, record)
                if not reply or reply != record.get("reply_id"):
                    return f"invalid supersession for {task['id']} {sha[:12]}: {why or 'reply changed'}"
                rid = record["request_id"]
                if rid in used or rid == sprint_request_id:
                    return "supersession and sprint approvals must use distinct request IDs"
                used.add(rid)
    return None


def sprint_candidates(data: dict, outgoing_head: str, refs: set[str], delta: set[str] | None = None,
                      sprint_branch: str | None = None) -> list[dict]:
    """Find active sprints named by refs or represented by commits reachable from outgoing_head."""
    candidates = []
    for sprint in data["sprints"]:
        if sprint.get("state") == "closed":
            continue
        if delta is not None:
            if (sprint_branch and sprint.get("branch") == sprint_branch) or any(
                delta.intersection(task.get("commits", [])) for task in sprint["tasks"]
            ):
                candidates.append(sprint)
            continue
        if sprint.get("branch") in refs:
            candidates.append(sprint)
            continue
        if any(is_ancestor(sha, outgoing_head) for task in sprint["tasks"] for sha in task.get("commits", [])):
            candidates.append(sprint)
    return candidates


def predates_sprint(tip: str | None, sprint: dict) -> bool:
    """True when the outgoing head is already in the sprint's baseline. No base or a failed lookup keeps blocking."""
    if not tip or not sprint.get("base"):
        return False
    try:
        return is_ancestor(tip, sprint["base"])
    except GitError:
        return False


def unaccounted_protected_sprints(data: dict, refs: set[str], candidates: list[dict],
                                   delta: set[str] | None = None, tip: str | None = None) -> list[str]:
    """List active work that may have been rewritten and cannot be attributed on a protected target."""
    if not refs & {"main", "master"}:
        return []
    accounted = {sprint["id"] for sprint in candidates}
    if delta is not None and candidates:
        attributed = {sha for sprint in candidates for task in sprint["tasks"] for sha in task.get("commits", [])}
        if all(doc_only_commit(sha) for sha in delta - attributed):
            return []
    return [sprint["id"] for sprint in data["sprints"] if sprint.get("state") != "closed"
            and sprint["id"] not in accounted and any(task.get("commits") for task in sprint["tasks"])
            and not predates_sprint(tip, sprint)]


def c_review_commit(a, d):
    sprint, task = find_task(d, a.id)
    if sprint.get("state") == "closed":
        sys.exit(f"ledger: cannot add a commit review to closed sprint {sprint['id']}")
    try:
        h = resolve(a.head)
    except GitError as e:
        sys.exit(f"ledger: invalid commit: {e}")
    if h not in task.get("commits", []):
        sys.exit(f"ledger: {h[:12]} is not recorded under task {a.id}")
    if not REQ_ID_RE.fullmatch(a.request_id):
        sys.exit("ledger: review-commit needs a valid --request-id UUID")
    reply, why, verdict = find_pm_review(a.request_id, h, d.get("project") or main_root().name,
                                         f"COMMIT {a.id}", RECORDABLE)
    if not reply:
        sys.exit(f"ledger: commit review refused: {why}")
    receipts = task.setdefault("commit_reviews", {})
    receipts[h] = {"request_id": a.request_id, "reply_id": reply, "verdict": verdict, "at": now()}
    event(d, "commit-review", task=a.id, head=h, request_id=a.request_id, reply_id=reply, verdict=verdict)
    print(f"{a.id} commit {h[:12]} review={verdict} (GPT-PM reply {reply})")


def c_approve(a, d):
    h = resolve(a.head) if a.head else head()
    if not a.request_id or not REQ_ID_RE.fullmatch(a.request_id):
        sys.exit("ledger: approve needs --request-id <PM Bridge review request id>; the approval is checked against "
                 "GPT-PM's real reply, a typed text is not an approval")
    sprint_id = getattr(a, "sprint", None)
    if sprint_id and h != head():
        sys.exit("ledger: sprint approval must target current HEAD")
    branch = current_branch()
    refs = {branch} if branch else set()
    target = getattr(a, "target", None)
    if target is None and branch in {"main", "master"} and git(
        "show-ref", "--verify", "--hash", f"refs/remotes/origin/{branch}", check=False
    ):
        sys.exit(f"ledger: protected delivery from {branch} requires approve --target {branch}")
    if target is None and sprint_id and has_protected_origin():
        sys.exit("ledger: sprint approval with a protected origin branch requires approve --target <main-or-master>")
    base = protected_delivery_base(target, h) if target else None
    if base:
        require_current_target(target, base)
    remote = delivery_remote_fingerprint() if base else None
    delta = outgoing_commits(h, base)
    candidates = sprint_candidates(d, h, refs, delta, branch if branch != target else None)
    if len(candidates) > 1:
        sys.exit("ledger: outgoing HEAD matches multiple active sprints; resolve the sprint ambiguity before approval")
    unaccounted = unaccounted_protected_sprints(d, refs | ({target} if target else set()), candidates, delta, h)
    if unaccounted:
        sys.exit(f"ledger: approval for main or master refused owing to unaccounted active sprint work: {', '.join(unaccounted)}")
    closed = unpublished_closed_sprints(d, delta) if base else []
    if closed:
        sys.exit(f"ledger: approval refused: {CLOSED_HINT}{', '.join(closed)}")
    stray = unrecorded_code_commits(delta, candidates) if base else []
    if stray:
        sys.exit("ledger: approval refused: outgoing code commit(s) recorded by no task of the delivered sprint: "
                 + ", ".join(sha[:12] for sha in stray))
    active = candidates[0] if candidates else None
    if sprint_id:
        s = next((item for item in candidates if item["id"] == sprint_id), None)
        if not s:
            sys.exit(f"ledger: sprint {sprint_id} is not the unique active sprint represented by outgoing HEAD {h[:12]}")
        why = sprint_receipt_error(s, h, d.get("project") or main_root().name, a.request_id, base, target)
        if why:
            sys.exit(f"ledger: {why}")
        pending = unverified_tasks(s)
        if pending:
            sys.exit(f"ledger: sprint {sprint_id} has task(s) without a passing verify: {', '.join(pending)}{STALE_HINT}{_unfinished_hint(s, pending)}")
        pending = unreviewed_tasks(s, base)
        if pending:
            sys.exit(f"ledger: sprint {sprint_id} has task(s) without an accepted internal review: {', '.join(pending)}{REVIEW_HINT}")
        reg = s.get("regression") or {}
        last_task_run = max(
            (_verify_end(t) for t in s.get("tasks", []) if not t.get("blocked")),
            default=0.0,
        )
        required_tasks = {t["id"] for t in s.get("tasks", []) if not t.get("blocked")}
        reg_starts = reg.get("run_starts") or {}
        oldest_reg_start = float(reg.get("oldest_run_start") or (min(reg_starts.values()) if reg_starts else 0.0))
        has_e2e_req = not any(task.get("journey") for task in s.get("tasks", []) if not task.get("blocked")) or ("e2e-runner" in {k.lower() for k in reg_starts})
        if (reg.get("head") != h
                or "functional-test-reviewer" not in {k.lower() for k in reg_starts}
                or not has_e2e_req
                or oldest_reg_start <= last_task_run
                or not required_tasks.issubset(set(reg.get("declared_covered_tasks") or []))):
            sys.exit(f"ledger: sprint {sprint_id} requires a fresh `sprint-regression {sprint_id} --by ... --evidence ...` "
                     f"covering all non-blocked tasks and required roles on outgoing HEAD {h[:12]} after all task verifications")
        reply, why, _ = find_pm_review(a.request_id, h, d.get("project") or main_root().name,
                                       f"SPRINT {sprint_id}", delivery_scope=(target, base, remote) if base else None,
                                       full_request_head=True)
    else:
        if active:
            sys.exit(f"ledger: active sprint {active['id']} requires `approve --sprint {active['id']} --request-id <UUID>`")
        reply, why, _ = find_pm_review(a.request_id, h, d.get("project") or main_root().name, reject_scoped=True,
                                       delivery_scope=(target, base, remote) if base else None,
                                       full_request_head=True)
    if not reply:
        sys.exit(f"ledger: approval refused: {why}")
    d["approval"] = {"head": h, "by": "GPT-PM", "at": now(), "evidence": a.evidence or "",
                     "request_id": a.request_id, "reply_id": reply}
    if sprint_id:
        d["approval"]["sprint"] = sprint_id
    if base:
        d["approval"].update(delivery_base=base, delivery_target=target,
                             delivery_remote=remote, delivery_branch=branch)
    event(d, "approve", head=h, request_id=a.request_id, reply_id=reply, delivery_base=base, delivery_target=target)
    print(f"approval bound to {h[:12]} (GPT-PM reply {reply})")
    if not base:
        print("legacy-only approval: protected delivery requires approve --target with a verified origin baseline")


def c_reopen(a, d):
    """Undo a wrong sprint close: the sprint is open again. By default every task's verify and review are cleared (to be
    recorded again with real agent runs) and the GPT-PM approval is dropped; with --keep-evidence both stay as they are
    (the approval is bound to an exact HEAD, so a new commit still needs a new review). History stays in the events."""
    s = next((s for s in d["sprints"] if s["id"] == a.id), None)
    if not s:
        sys.exit(f"ledger: sprint {a.id} not found")
    s["state"], s["closed"] = "open", None
    keep = bool(getattr(a, "keep_evidence", False))
    dropped = False
    if not keep:
        for t in s["tasks"]:
            t["verify"], t["review"] = None, None
            recompute(t)
        dropped = bool(d.get("approval"))
        d["approval"] = None
    event(d, "sprint-reopen", sprint=a.id, reason=a.reason, approval_dropped=dropped, evidence_kept=keep)
    if keep:
        print(f"sprint {a.id} reopened; evidence kept: verify/review of {len(s['tasks'])} task(s) and the GPT-PM approval are unchanged")
    else:
        print(f"sprint {a.id} reopened; CLEARED verify and review of {len(s['tasks'])} task(s) (they must be recorded again) "
              f"and the GPT-PM approval (approval dropped={dropped}); use --keep-evidence to keep them")


def is_ancestor(a: str, b: str) -> bool:
    repo = _repo() if _full(a, b) else None
    if repo:
        # read the whole ledger's history with the first question
        repo.know([a, b] + (_ledger_commits(_SEED[0])[0] if _SEED and a not in repo.present else []))
        if repo.commit(a) and repo.commit(b):
            return repo.reaches(a, b)
    r = subprocess.run(["git", "merge-base", "--is-ancestor", a, b], capture_output=True)
    if r.returncode == 0:
        return True
    if r.returncode == 1:
        return False
    raise GitError(f"git merge-base --is-ancestor {a} {b} failed: {r.stderr.decode(errors='replace').strip()}")


def doc_only_commit(sha: str) -> bool:
    return not commit_code_paths(sha)


def doc_only_since(base: str, tip: str) -> bool:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import route
    rules = route.load_rules(main_root())
    commits = [c for c in git("rev-list", f"{base}..{tip}").splitlines() if c]
    if not commits:
        return False
    # Check every intervening commit, not the net diff: a code change later reverted still needs review.
    for c in commits:
        files = [f for f in git("diff-tree", "--no-commit-id", "--name-only", "-r", "-m", "--root", c).splitlines() if f]
        if any(not route.is_doc(rules, f) for f in files):
            return False
    return True


def c_check_approval(a, d):
    """pre-push: every pushed commit must be the approved one, an ancestor of it, or a docs-only descendant."""
    lines = [l.split() for l in (sys.stdin.read() if not sys.stdin.isatty() else "").splitlines() if l.strip()]
    shas = [l[1] for l in lines if len(l) == 4 and set(l[1]) != {"0"}] if lines else [head()]
    sprint_refs = {}
    rec = d.get("approval") or {}
    if not rec and shas and os.environ.get("HARNESS_SKIP_APPROVAL") != "1":
        # Without an approval nothing below can pass. When a verify that did not pass dropped it, say so and name the task.
        names = {ref.removeprefix("refs/heads/") for l in lines if len(l) == 4 for ref in (l[0], l[2])} | {current_branch()}
        for s in d["sprints"]:
            if s.get("state") != "closed" and s.get("branch") in names:
                failed = [t["id"] for t in s["tasks"] if t["id"] in unverified_tasks(s) and (t.get("verify") or {}).get("result", "pass") != "pass"]
                if failed:
                    print(f"push blocked: sprint {s['id']} has task(s) without a passing verify: {', '.join(failed)}", file=sys.stderr)
                    return 1
    for line in lines:
        if len(line) != 4 or set(line[1]) == {"0"}:
            continue
        source = line[0].removeprefix("refs/heads/") if line[0].startswith("refs/heads/") else (
            current_branch() if line[0] == "HEAD" else None)
        dest = line[2].removeprefix("refs/heads/") if line[2].startswith("refs/heads/") else None
        refs = {ref for ref in (source, dest) if ref}
        protected = dest in {"main", "master"}
        target = dest if protected else rec.get("delivery_target")
        advertised = line[3] if protected else None
        base = None
        if protected and set(advertised) == {"0"}:
            print("push blocked: protected branch creation requires a separate bootstrap", file=sys.stderr)
            return 1
        if target in {"main", "master"}:
            if not pushes_to_origin(getattr(a, "remote", None), getattr(a, "url", None)):
                print("push blocked: protected delivery is restricted to origin with verified remote identity", file=sys.stderr)
                return 1
            if rec.get("delivery_remote") != delivery_remote_fingerprint(a.url):
                print("push blocked: approval is not bound to this remote", file=sys.stderr)
                return 1
            if not protected and dest != rec.get("delivery_branch"):
                print("push blocked: protected approval is not bound to this sprint branch", file=sys.stderr)
                return 1
            if protected and source and source != rec.get("delivery_branch"):
                print("push blocked: protected approval is not bound to this source branch", file=sys.stderr)
                return 1
            base = protected_delivery_base(target, line[1], advertised)
            if not protected:  # git advertises only the pushed ref; ask origin for the target itself
                require_current_target(target, base)
            if rec.get("delivery_base") != base or rec.get("delivery_target") != target:
                print("push blocked: approval must be bound to the current protected target", file=sys.stderr)
                return 1
        delta = outgoing_commits(line[1], base)
        owner_branch = (source if source != dest else None) if protected else dest
        candidates = sprint_candidates(d, line[1], refs, delta, owner_branch if base else None)
        if len(candidates) > 1:
            print(f"push blocked: outgoing tip {line[1][:12]} matches multiple active sprints ({', '.join(s['id'] for s in candidates)})",
                  file=sys.stderr)
            return 1
        destination_refs = {target} if base else ({dest} if dest else set())
        unaccounted = unaccounted_protected_sprints(d, destination_refs, candidates, delta, line[1])
        if unaccounted:
            boundary = "delivery" if candidates else "unscoped delivery"
            print(f"push blocked: {boundary} to main or master has unaccounted active sprint work: {', '.join(unaccounted)}",
                  file=sys.stderr)
            return 1
        closed = unpublished_closed_sprints(d, delta) if base else []
        if closed:
            print(f"push blocked: {CLOSED_HINT}{', '.join(closed)}", file=sys.stderr)
            return 1
        stray = unrecorded_code_commits(delta, candidates) if base else []
        if stray:
            print(f"push blocked: outgoing code commit(s) recorded by no task of the delivered sprint: "
                  f"{', '.join(s[:12] for s in stray)}", file=sys.stderr)
            return 1
        if candidates and not protected and not rec.get("delivery_target") and has_protected_origin():
            print("push blocked: a sprint branch needs an approval bound to a protected target "
                  "(approve --target <main-or-master> --sprint <id>)", file=sys.stderr)
            return 1
        if candidates:
            sprint_refs[(candidates[0]["id"], line[1])] = (candidates[0], base)
    if not lines:
        branch = current_branch()
        refs = {branch} if branch else set()
        target = rec.get("delivery_target")
        base = protected_delivery_base(target, shas[-1]) if target in {"main", "master"} else None
        if base:
            require_current_target(target, base)
        if base and (rec.get("delivery_base") != base or rec.get("delivery_remote") != delivery_remote_fingerprint()):
            print("approval check blocked: the protected target has changed", file=sys.stderr)
            return 1
        delta = outgoing_commits(shas[-1], base)
        candidates = sprint_candidates(d, shas[-1], refs, delta, branch if base and branch != target else None)
        if len(candidates) > 1:
            print(f"approval check blocked: HEAD {shas[-1][:12]} matches multiple active sprints ({', '.join(s['id'] for s in candidates)})",
                  file=sys.stderr)
            return 1
        unaccounted = unaccounted_protected_sprints(d, refs | ({target} if base else set()), candidates, delta, shas[-1])
        if unaccounted:
            print(f"approval check blocked: delivery to main or master has unaccounted active sprint work: {', '.join(unaccounted)}",
                  file=sys.stderr)
            return 1
        closed = unpublished_closed_sprints(d, delta) if base else []
        if closed:
            print(f"push blocked: {CLOSED_HINT}{', '.join(closed)}", file=sys.stderr)
            return 1
        stray = unrecorded_code_commits(delta, candidates) if base else []
        if stray:
            print(f"approval check blocked: outgoing code commit(s) recorded by no task of the delivered sprint: "
                  f"{', '.join(s[:12] for s in stray)}", file=sys.stderr)
            return 1
        if candidates and not target and has_protected_origin():
            print("approval check blocked: a sprint needs an approval bound to a protected target", file=sys.stderr)
            return 1
        if candidates:
            sprint_refs[(candidates[0]["id"], shas[-1])] = (candidates[0], base)
    if lines and not shas:
        print("approval check: delete-only push, nothing to check")
        return 0
    if os.environ.get("HARNESS_SKIP_APPROVAL") == "1":
        with locked() as dd:
            event(dd, "approval-skipped", shas=shas)
        print("approval check skipped by HARNESS_SKIP_APPROVAL=1 (recorded in the ledger)", file=sys.stderr)
        return 0
    # an approval without the PM Bridge request id was typed, not checked against a GPT-PM reply (2026-11-12 incident)
    ap = rec.get("head") if rec.get("request_id") else None
    if len({sprint_id for sprint_id, _ in sprint_refs}) > 1 or len(sprint_refs) > 1:
        print("push blocked: outgoing refs resolve to multiple active sprint tips; approve one sprint and push one exact tip at a time",
              file=sys.stderr)
        return 1
    for (sprint_id, tip), (sprint, base) in sprint_refs.items():
        if rec.get("sprint") != sprint["id"] or ap != tip:
            print(f"push blocked: active sprint {sprint['id']} needs an exact sprint-scoped APPROVE for outgoing HEAD {tip[:12]}", file=sys.stderr)
            return 1
        reply, why, _ = find_pm_review(rec.get("request_id", ""), tip, d.get("project") or main_root().name,
                                       f"SPRINT {sprint['id']}",
                                       delivery_scope=(rec["delivery_target"], base, rec["delivery_remote"]) if base else None)
        if not reply or reply != rec.get("reply_id"):
            print(f"push blocked: sprint approval for {sprint['id']} is not verifiable: {why or 'reply ID changed'}", file=sys.stderr)
            return 1
        why = sprint_receipt_error(sprint, tip, d.get("project") or main_root().name,
                                   rec.get("request_id", ""), base, rec.get("delivery_target"))
        if why:
            print(f"push blocked: {why}", file=sys.stderr)
            return 1
        pending = unverified_tasks(sprint)
        if pending:
            print(f"push blocked: sprint {sprint['id']} has task(s) without a passing verify: {', '.join(pending)}{STALE_HINT}{_unfinished_hint(sprint, pending)}",
                  file=sys.stderr)
            return 1
        pending = unreviewed_tasks(sprint, base)
        if pending:
            print(f"push blocked: sprint {sprint['id']} has task(s) without an accepted internal review: {', '.join(pending)}{REVIEW_HINT}",
                  file=sys.stderr)
            return 1
    bad = []
    for sha in shas:
        if ap and (sha == ap or is_ancestor(sha, ap) or (is_ancestor(ap, sha) and doc_only_since(ap, sha))):
            continue
        bad.append(sha)
    if not bad:
        print(f"approval ok ({len(shas)} ref(s), approved {ap[:12]})")
        return 0
    print(f"push blocked: no GPT-PM APPROVE covers {', '.join(s[:12] for s in bad)} (approved: {(ap or 'none')[:12]}). "
          "Review the outgoing range, then use approve --target <main-or-master> --sprint <id> --request-id <PM Bridge request id> for protected delivery.", file=sys.stderr)
    return 1


def c_sprint_close(a, d):
    s = next((s for s in d["sprints"] if s["id"] == a.id), None)
    if not s:
        sys.exit(f"ledger: sprint {a.id} not found")
    open_ = [t["id"] for t in s["tasks"] if t["state"] != "done" or _unfinished_runs_after(s, t)]
    if open_ and not a.force:
        sys.exit(f"ledger: not done: {', '.join(open_)} (use --force to close anyway){_unfinished_hint(s, open_)}")
    s["state"], s["closed"] = "closed", now()
    ap_rec = d.get("approval") or {}
    if ap_rec.get("head") and ap_rec.get("sprint") == a.id:
        s["closed_approval_head"] = ap_rec.get("head")
    event(d, "sprint-close", sprint=a.id, forced=bool(open_))
    print(f"sprint {a.id} closed")


UNKNOWN_TASK_RE = re.compile(r"names unknown task (\S+)")
HOUSEKEEPING_TASKS = {"CI-OFF"}  # Task: trailers of harness maintenance commits in project repos


def open_hook_errors(d) -> list:
    """Hook errors still worth a warning. History is never removed (operator rule 5): an error is only hidden when
    (a) it reported an unknown task that the ledger now has (the plan sync added it), or
    (b) an 'ack-errors' event recorded later acknowledges it with a reason."""
    ids = {t["id"] for s in d["sprints"] for t in s["tasks"]}
    events = d.get("events", [])
    last_ack = max((i for i, e in enumerate(events) if e.get("kind") == "hook-error-ack"), default=-1)
    out = []
    for i, e in enumerate(events):
        if e.get("kind") != "hook-error" or i < last_ack:
            continue
        m = UNKNOWN_TASK_RE.search(str(e.get("message", "")))
        if m and (m.group(1) in ids or m.group(1) in HOUSEKEEPING_TASKS):
            continue
        out.append(e)
    return out


def c_ack_errors(a, d):
    n = len(open_hook_errors(d))
    event(d, "hook-error-ack", reason=a.reason, count=n)
    print(f"ledger: {n} open hook error(s) acknowledged ({a.reason}); history kept")


def c_status(a, d):
    errs = open_hook_errors(d)
    if errs:
        print(f"WARNING: {len(errs)} hook error(s); last: {errs[-1]['message']}")
    if not d["sprints"]:
        print("ledger empty")
        return
    total_done = sum(counter(s)[0] for s in d["sprints"])
    total = sum(counter(s)[1] for s in d["sprints"])
    print(f"project {d['project']}: done {total_done} of {total}")
    for s in d["sprints"]:
        n, m = counter(s)
        print(f"  {s['id']} [{s['state']}] {s['title']}: done {n} of {m}")
        if s["state"] != "closed":
            for t in s["tasks"]:
                print(f"    {t['id']:10} {t['state']:12} {t['risk']:12} {t['title']}")


READ_ONLY = {"next", "status", "check-approval", "delivery-scope"}


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="ledger", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    x = sub.add_parser("sprint-add"); x.add_argument("--id", required=True); x.add_argument("--title", required=True); x.add_argument("--branch")
    x = sub.add_parser("sprint-set", help="correct the branch or widen the baseline of an open sprint"); x.add_argument("id")
    x.add_argument("--branch", help="existing local branch that delivers the sprint"); x.add_argument("--base", help="published ancestor of the recorded baseline")
    x.add_argument("--reason", required=True)
    x = sub.add_parser("task-add"); x.add_argument("--sprint"); x.add_argument("--id"); x.add_argument("--title", required=True)
    x.add_argument("--criterion", action="append", help="repeat for each acceptance criterion")
    x.add_argument("--run", help="how a tester runs the feature (command, screen, endpoint)")
    x.add_argument("--risk", choices=RISKS, default="local"); x.add_argument("--journey", action="store_true")
    sub.add_parser("next")
    x = sub.add_parser("start"); x.add_argument("id")
    x = sub.add_parser("block"); x.add_argument("id"); x.add_argument("--class", dest="klass", choices=["OPERATOR", "EXTERNAL", "PROHIBITED"], required=True)
    x.add_argument("--cause", required=True, help="the verified cause")
    x.add_argument("--case", help="OPERATOR only: " + "|".join(OPERATOR_CASES))
    sub.add_parser("commit-hook")
    x = sub.add_parser("link-commit"); x.add_argument("id"); x.add_argument("--head", help="commit rev to link (default: HEAD)")
    x = sub.add_parser("verify"); x.add_argument("id"); x.add_argument("--result", choices=["pass", "fail", "NOT_RUN"], required=True); x.add_argument("--evidence", required=True); x.add_argument("--by", help="test agent role(s) that ran the tests, comma separated (required for pass)"); x.add_argument("--e2e-na", action="store_true", help="mark E2E explicitly not applicable for this task")
    x = sub.add_parser("run-tests", help="run named test files (after `--`) and record the result"); x.add_argument("id"); x.add_argument("--by", required=True, help="the test agent role that runs"); x.add_argument("--timeout", type=float, default=600, help="seconds per file")
    x = sub.add_parser("sprint-regression"); x.add_argument("id", help="sprint ID"); x.add_argument("--head"); x.add_argument("--by", required=True, help="test agent role(s), comma separated"); x.add_argument("--covered-tasks", default="", help="comma-separated non-blocked task IDs covered"); x.add_argument("--evidence", required=True)
    x = sub.add_parser("review"); x.add_argument("id"); x.add_argument("--result", choices=["accepted", "changes"], required=True); x.add_argument("--findings", type=int, default=0); x.add_argument("--by", help="reviewer role(s) that ran, comma separated (required for accepted)")
    x = sub.add_parser("tokens"); x.add_argument("id"); x.add_argument("--code", type=int, default=0); x.add_argument("--tests", type=int, default=0); x.add_argument("--docs", type=int, default=0)
    x = sub.add_parser("review-commit", help="optional record of a GPT-PM review of one task commit; delivery does not require it"); x.add_argument("id", help="task ID"); x.add_argument("--head", required=True, help="commit hash to review"); x.add_argument("--request-id", required=True, help="scoped PM Bridge review request UUID")
    x = sub.add_parser("approve"); x.add_argument("--head"); x.add_argument("--target", choices=["main", "master"], help="protected destination of the outgoing range"); x.add_argument("--sprint", help="sprint ID; requires a distinct full-sprint APPROVE"); x.add_argument("--request-id", required=True, help="PM Bridge review request id whose GPT-PM reply is APPROVE for this HEAD"); x.add_argument("--evidence", default="", help="optional note")
    x = sub.add_parser("check-approval")
    x.add_argument("--remote", help="remote name provided by Git pre-push")
    x.add_argument("--url", help="remote URL provided by Git pre-push")
    x = sub.add_parser("delivery-scope", help="print the approved-range marker to include in the review request")
    x.add_argument("--target", choices=["main", "master"], required=True)
    x = sub.add_parser("record-supersession", help="record an independently reviewed replacement for an older candidate")
    x.add_argument("id")
    x.add_argument("--old", required=True)
    x.add_argument("--replacement", required=True)
    x.add_argument("--target", choices=["main", "master"], required=True)
    x.add_argument("--request-id", required=True)
    x = sub.add_parser("sprint-close"); x.add_argument("id"); x.add_argument("--force", action="store_true")
    x = sub.add_parser("reopen"); x.add_argument("id"); x.add_argument("--reason", required=True)
    x.add_argument("--keep-evidence", action="store_true", help="keep every task's verify and review and the GPT-PM approval (default: clear all of them)")
    sub.add_parser("status")
    sub.add_parser("usage", help="recompute token usage per task and role from the client session logs")
    x = sub.add_parser("ack-errors"); x.add_argument("--reason", required=True, help="why the open hook errors are acknowledged")
    argv = list(sys.argv[1:] if argv is None else argv)
    files = []
    if argv[:1] == ["run-tests"] and "--" in argv:  # only the words after `--` are test files
        cut = argv.index("--")
        argv, files = argv[:cut], argv[cut + 1:]
    a = p.parse_args(argv)
    a.files = files
    fn = globals()["c_" + a.cmd.replace("-", "_")]
    _reset_memo()
    _COMMAND.append(a.cmd)
    try:
        return _run(a, fn)
    finally:
        _COMMAND.clear()
        _reset_memo()


def _warm(a) -> None:
    """Before the lock: read the immutable history a writing command is likely to ask for, so other writers do not
    wait for it. Nothing is decided or changed here; the command loads the ledger again under the lock. Never fails."""
    try:
        if a.cmd not in ("verify", "review", "sprint-regression", "approve", "review-commit", "link-commit",
                         "record-supersession", "sprint-set", "reopen") or not _bulk():
            return
        if a.cmd in ("approve", "review-commit", "record-supersession") and not REQ_ID_RE.fullmatch(a.request_id or ""):
            return  # the command will refuse; read nothing for it
        data = load()
        repo = _repo()
        if not repo:
            return
        every, task_commits = _ledger_commits(data)
        repo.know(every)
        if a.cmd != "approve":  # approve may refuse early; its checks read in bulk when they need to
            repo.file_lists(task_commits)
        roles = [r.strip() for r in (getattr(a, "by", None) or "").split(",") if r.strip()]
        if a.cmd in ("verify", "review", "sprint-regression") and roles and getattr(a, "result", "pass") in ("pass", "accepted"):
            if a.cmd == "sprint-regression":
                tip = resolve(a.head) if a.head else head()
            else:
                tip = find_task(data, a.id)[1]["commits"][-1]
            _prefetch_run_diffs(_product_commit(tip)[0], roles, _agents_state())
    except (Exception, SystemExit):
        _reset_memo()  # nothing half-read is kept


def _run(a, fn) -> int:
    try:
        if a.cmd in READ_ONLY or a.cmd in ("usage", "run-tests"):  # these two take the lock after their slow part
            return fn(a, load()) or 0
        _warm(a)
        with locked() as d:
            _under_lock()
            rc = fn(a, d) or 0
        if a.cmd in COLLECTS_USAGE and not rc:
            collect_usage()
        return rc
    except GitError as e:
        if a.cmd == "commit-hook":
            with locked() as d:
                hook_error(d, str(e))
            return 1
        print(f"ledger: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
