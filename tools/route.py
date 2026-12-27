"""Deterministic reviewer router: changed files + diff text -> 0..4 reviewers with reasons.

No model calls. Global rules in harness/routing.json; a project adds or overrides them in
.harness/profile.json (same keys; "domain_specialists" holds the project's own agents and
"security_triggers" turns on automatic security-reviewer for named paths).
Usage:
  python .harness-tools/route.py --task S1-T2              # diff built from the task's commits and
                                                          # written to .harness/diff/S1-T2.diff (diff_path)
  python .harness-tools/route.py --diff file.diff [--risk risky] [--request security-reviewer]
  python .harness-tools/route.py --history 50              # dry run over the last 50 commits
The declared task risk can only raise the automatic risk, never lower it.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import ledger  # noqa: E402

CORE = ("code-reviewer", "silent-failure-hunter")
ORDER = {r: i for i, r in enumerate(ledger.RISKS)}


class DiffError(ValueError):
    pass


def load_rules(project_root: Path) -> dict:
    src = HERE / "harness" / "routing.json"  # installed copy (.harness-tools/harness/)
    if not src.exists():
        src = HERE.parent / "harness" / "routing.json"  # harness source repository
    rules = json.loads(src.read_text(encoding="utf-8"))
    prof = project_root / ".harness" / "profile.json"
    if prof.exists():
        for k, v in json.loads(prof.read_text(encoding="utf-8")).items():
            rules[k] = {**rules[k], **v} if isinstance(v, dict) and isinstance(rules.get(k), dict) else v
    return rules


def known_agents() -> set[str] | None:
    for m in (HERE / "harness" / "manifest.json", HERE.parent / "harness" / "manifest.json"):
        if m.exists():
            return {a["name"] for a in json.loads(m.read_text(encoding="utf-8"))["agents"]}
    return None


def project_agents(project_root: Path) -> set[str]:
    """Agents the project defines itself in .claude/agents/*.md (frontmatter `name:`, else file stem)."""
    names: set[str] = set()
    d = project_root / ".claude" / "agents"
    if not d.is_dir():
        return names
    for f in d.glob("*.md"):
        try:
            text = f.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
        m = None
        fm = re.match(r"---\r?\n(.*?)\r?\n---(\r?\n|$)", text, re.S)  # frontmatter block only
        if fm:
            m = re.search(r"""^name:\s*["']?([\w.-]+)["']?\s*$""", fm.group(1), re.M)
        names.add(m.group(1) if m else f.name[: -len(".md")])
    return names


DOC_EXTS = {".md", ".rst", ".txt"}
DEPENDENCY_NAMES = re.compile(r"^(requirements|constraints|dev-requirements|pipfile|cmakelists)[\w.-]*$", re.I)
# the generated report, its browsable document copies (report.py stages them into every commit) and the ledger report
REPORT_RE = re.compile(r"^(reports/[^/]+\.html(\.docs/.+\.html)?|\.harness/report\.html)$", re.I)
LEDGER_FILE = ".harness/ledger.json"
AGENT_CONFIG_RE = re.compile(
    r"(^|/)\.(claude|codex|agents)/|(^|/)harness/(agents|skills|commands|rules)/"
    r"|(^|/)(agents|skills|commands|rules|prompts)/"
    r"|(^|/)(AGENTS|CLAUDE|GEMINI|SKILL)\.md$",
    re.I,
)
TEST_CODE_EXTS = {".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".dart", ".go", ".rs", ".java", ".kt", ".cs",
                  ".rb", ".ps1", ".sh"}


def is_doc(rules: dict, f: str) -> bool:
    if any(re.search(p, f, re.I) for p in rules.get("doc_exclude_patterns", [])):
        return False
    return any(re.search(p, f, re.I) for p in rules.get("doc_only_patterns", []))


def safe_non_code_path(f: str, rules: dict) -> bool:
    """Single shared classifier: True only for inert docs, reports/ledger state, or test files in test dirs."""
    f = f.replace("\\", "/")
    while f.startswith("./"):
        f = f[2:]
    name = f.rsplit("/", 1)[-1]
    ext = ("." + name.rsplit(".", 1)[-1].lower()) if "." in name else ""
    if REPORT_RE.match(f) or f == LEDGER_FILE:
        return True
    if AGENT_CONFIG_RE.search(f):
        return False
    if ext in DOC_EXTS and is_doc(rules, f) and not DEPENDENCY_NAMES.match(name):
        return True
    in_test_dir = f.lower().startswith(("tests/", "test/")) or "/tests/" in f.lower() or "/test/" in f.lower()
    return ext in TEST_CODE_EXTS and in_test_dir


def read_diff(path: Path) -> str:
    raw = path.read_bytes()
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16")
    if b"\x00" in raw[:4096]:
        raise DiffError(f"{path} looks binary or UTF-16 without BOM; write it with `git diff --output=<file>`")
    return raw.decode("utf-8", errors="replace")


def _unquote(p: str) -> str:
    if p.startswith('"') and p.endswith('"'):
        p = p[1:-1].encode("latin-1", "backslashescape").decode("unicode_escape").encode("latin-1").decode("utf-8", "replace")
    return p


_QPATH = r'"(?:[^"\\]|\\.)*"'


def _strip_prefix(p: str) -> str:
    return p[2:] if p[:2] in ("a/", "b/") else p


def _git_header_paths(rest: str) -> list[str]:
    """Paths from `diff --git <a> <b>`. Needed for entries without ---/+++ lines (pure rename,
    copy, mode-only, binary). Quoted names are exact; an unquoted pair with equal names is split in
    the middle (names may contain spaces); otherwise split on the last " b/"."""
    rest = rest.rstrip("\r")
    m = re.fullmatch(rf"({_QPATH}|\S+) ({_QPATH}|\S+)", rest)
    if m and (m.group(1).startswith('"') or m.group(2).startswith('"') or rest.count(" ") == 1):
        return [_strip_prefix(_unquote(m.group(1))), _strip_prefix(_unquote(m.group(2)))]
    if len(rest) % 2 == 1:
        n = len(rest) // 2
        a, b = rest[:n], rest[n + 1:]
        if rest[n] == " " and _strip_prefix(a) == _strip_prefix(b):
            return [_strip_prefix(a)]
    i = rest.rfind(" b/")
    return [_strip_prefix(rest[:i]), _strip_prefix(rest[i + 1:])] if i > 0 else []


def parse_diff(text: str, rules: dict | None = None) -> tuple[list[str], str]:
    """Files from the ---/+++ headers (handles spaces and quoted names); body = changed lines of hunks.

    With `rules`, hunks of documentation files (is_doc) are left out of the body, so keyword
    triggers only see code. Without `rules` the body holds every hunk (backward compatible)."""
    files, body, in_hunk, cur = [], [], False, []
    doc_hunk = False

    def add(p: str) -> None:
        if p and p != "/dev/null":
            if p not in files:
                files.append(p)
            if p not in cur:
                cur.append(p)

    for line in text.split("\n"):
        if line.startswith("diff --git "):
            in_hunk, cur = False, []
            for p in _git_header_paths(line[len("diff --git "):]):
                add(p)
            continue
        if not in_hunk and line.startswith(("rename from ", "rename to ", "copy from ", "copy to ")):
            add(_unquote(line.split(" ", 2)[2].rstrip("\r")))  # exact names, no a/ b/ prefix
            continue
        if not in_hunk and line.startswith(("--- ", "+++ ")):
            # git appends a TAB after an unquoted name that contains a space; a real TAB in a name is quoted
            add(_strip_prefix(_unquote(line[4:].rstrip("\r").split("\t")[0])))
            # a hunk is documentation only if every path of this file entry (old and new) is a doc,
            # so a code file renamed into docs/ still has its removed lines scanned
            doc_hunk = rules is not None and bool(cur) and all(is_doc(rules, x) for x in cur)
            continue
        if line.startswith("@@"):
            in_hunk = True
            continue
        if in_hunk and line[:1] in ("+", "-"):
            if doc_hunk:
                continue
            body.append(line[1:])
    if text.strip() and not files:
        raise DiffError("diff text present but no file headers parsed")
    return files, "\n".join(body)


def first_match(patterns, items) -> str | None:
    for pat in patterns:
        for it in items:
            if re.search(pat, it, re.I):
                return f"{pat!r} in {it[:60]!r}"
    return None


def classify(rules, files, body) -> tuple[str, str]:
    if not files:
        return "trivial", "no files changed"
    code = [f for f in files if not is_doc(rules, f)]
    if not code:
        return "trivial", "documentation only"
    hit = first_match(rules["risky"]["paths"], code) or first_match(rules["risky"]["diff_keywords"], [body])
    if hit:
        return "risky", f"risky trigger {hit}"
    areas = {f.split("/")[0] if "/" in f else "" for f in code}
    if len(code) > 3 or len(areas) > 1:
        return "multi-module", f"{len(code)} code files in {len(areas)} areas"
    return "local", f"{len(code)} code file(s) in one area"


def route(rules, files, body, declared=None, requested=(), project_known=()) -> dict:
    auto, why = classify(rules, files, body)
    risk = max(auto, declared or auto, key=ORDER.get)
    reason = why if risk == auto else f"declared {declared} (auto: {auto}, {why})"
    picks: list[tuple[str, str]] = []
    if risk == "local":
        picks.append(("code-reviewer", "local change"))
    elif risk in ("multi-module", "risky"):
        picks += [(a, f"{risk} change") for a in CORE]
        for pat, agent in rules["language_reviewers"].items():
            if any(re.search(pat, f, re.I) for f in files):
                picks.append((agent, f"language: files match {pat}"))
                break
    # Project trust-boundary triggers are checked at every risk level, not only on "risky".
    st = rules.get("security_triggers") or {}
    sec_hit = first_match(st.get("paths", []), files) or first_match(st.get("diff_keywords", []), [body]) if st else None
    if risk == "risky":
        cands = list(rules.get("domain_specialists", [])) + rules["specialists"]
        for sp in cands:
            if len(picks) >= rules["max_reviewers"]:
                break
            hit = first_match(sp.get("paths", []), files) or first_match(sp.get("diff_keywords", []), [body])
            if hit and sp["agent"] not in [p[0] for p in picks]:
                picks.append((sp["agent"], f"trigger {hit}"))
                break  # one specialist per task
    picks = picks[: rules["max_reviewers"]]
    if sec_hit and "security-reviewer" not in [p[0] for p in picks]:
        if not picks:  # a trivial-looking change on a trust boundary still gets the core reviewer
            picks.append(("code-reviewer", "security trigger on a trust boundary"))
        if len(picks) >= rules["max_reviewers"]:
            picks.pop()  # security outranks the other specialist (one specialist per task)
        picks.append(("security-reviewer", f"project security trigger {sec_hit}"))
    known = known_agents()
    allowed = {d["agent"] for d in rules.get("domain_specialists", [])} | set(project_known)
    for agent in requested:  # operator requests are never cut by the cap
        if known is not None and agent not in known and agent not in allowed:
            raise SystemExit(f"route: unknown agent {agent!r}")
        if agent not in [p[0] for p in picks]:
            picks.append((agent, "operator request"))
    return {"risk": risk, "risk_reason": reason, "files": files, "reviewers": [{"agent": a, "reason": r} for a, r in picks]}


def task_diff(t: dict) -> str:
    if not t["commits"]:
        raise DiffError(f"{t['id']} has no commits; nothing to review")
    return "\n".join(ledger.git("show", "--format=", "--no-color", sha) for sha in t["commits"])


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--diff")
    ap.add_argument("--task")
    ap.add_argument("--risk", choices=ledger.RISKS)
    ap.add_argument("--request", action="append", default=[], help="agent the operator asked for")
    ap.add_argument("--history", type=int, help="dry run over the last N commits")
    a = ap.parse_args(argv)
    root = ledger.main_root()
    rules = load_rules(root)
    try:
        if a.history:
            tally: dict[str, int] = {}
            for sha in ledger.git("log", f"-{a.history}", "--format=%h").split():
                files, body = parse_diff(ledger.git("show", "--format=", "--no-color", sha), rules)
                r = route(rules, files, body)
                names = [x["agent"] for x in r["reviewers"]]
                for n in names:
                    tally[n] = tally.get(n, 0) + 1
                print(f"{sha} {r['risk']:12} {', '.join(names) or '-'}")
            print("totals:", json.dumps(dict(sorted(tally.items(), key=lambda x: -x[1]))))
            return 0
        if not (a.diff or a.task):
            ap.error("--task, --diff or --history is required")
        declared, t = a.risk, None
        if a.task:
            _, t = ledger.find_task(ledger.load(), a.task)
            declared = declared or t.get("risk")
        text = read_diff(Path(a.diff)) if a.diff else task_diff(t)
        if not text.strip():
            raise DiffError("empty diff; nothing to review")
        files, body = parse_diff(text, rules)
    except (DiffError, ledger.GitError) as e:
        print(f"route: {e}", file=sys.stderr)
        return 2
    r = route(rules, files, body, declared, a.request, project_agents(root))
    if a.diff:
        r["diff_path"] = str(Path(a.diff).resolve())
    else:  # reviewers need a real file: write the task diff next to the ledger
        out = ledger.ledger_path().parent / "diff" / f"{a.task}.diff"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8", newline="\n")
        r["diff_path"] = str(out.resolve())
    if a.task:
        with ledger.locked() as d:
            _, tt = ledger.find_task(d, a.task)
            tt["routing"] = r
            ledger.event(d, "route", task=a.task, reviewers=[x["agent"] for x in r["reviewers"]])
    print(json.dumps(r, indent=1, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
