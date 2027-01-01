"""Harness-owned GPT-PM approval verifier (2026-12-11, GPT-PM review of 72cb86f, BLOCKER-01 and MAJOR-03).

The global push gate must never execute code from the repository it is judging. This module reads PM Bridge's own
files as data and decides whether a correlated GPT-PM reply approves an exact commit for an exact review scope.

Provenance: PM Bridge lives at HARNESS_PM_BRIDGE_ROOT (operator environment) or, without it, in the parent of the
PM_BRIDGE_STATE_DIR folder when that folder is named `state` (operator environment or machine config); nothing is
discovered relative to the repository. The project is identified by PM Bridge's registry (config/projects.json, the
entry whose repoRoots contains this repository's main root). There is no fallback to a name the repository asserts:
a missing, unreadable or malformed registry, or no single matching entry, refuses delivery.
Strict records: `correlated` must be the boolean true; exactly one outbound request; it names exactly one
`HEAD: <full sha>` equal to the outgoing commit; reply HEAD lines must be that sha or a prefix (7+) of it.
Stdlib and the Harness-owned _agentio only; no import of project files.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _agentio  # noqa: E402,F401 - loads the machine config into the environment

REQ_ID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
APPROVE_LINE = re.compile(r"^[\s*#>_]*(?:(?:FINAL_)?VERDICT\s*:\s*)?APPROVE[D]?[\s*_.]*$", re.I)
NEGATIVE_LINE = re.compile(r"^[\s*#>_]*(?:(?:FINAL_)?VERDICT\s*:\s*)?(?:REVISE|REQUEST[_ ]CHANGES|CHANGES[_ ]REQUESTED|"
                           r"MODIFY|REJECT|RESEND\b|NOT APPROVED)", re.I)
# A verdict line that starts with BLOCKED refuses whatever follows it; without the VERDICT label only a line that is
# nothing but BLOCKED does, so prose such as "Blocked items: none" is not a verdict.
BLOCKED_LINE = re.compile(r"^[\s*#>_`]*(?:(?:FINAL_)?VERDICT[\s*_`]*:[\s*_`]*BLOCKED\b|BLOCKED[\s*_.`]*$)", re.I)
DECORATION_RE = re.compile(r"[`*\\]|__|~~")
# Whatever stands before the first letter of a line (quote, list, number, heading, in any combination) is Markdown
# structure: a verdict label or a bare negative verdict behind it still counts. A findings line such as
# "- Modify the helper" keeps its words and stays prose.
STRUCTURE_RE = re.compile(r"^[^A-Za-z]+")
VERDICT_LABEL = re.compile(r"^(?:FINAL_)?VERDICT\s*:", re.I)
BARE_NEGATIVE = re.compile(r"^(?:REVISE|REJECT|MODIFY|RESEND|BLOCKED|REQUEST[_ ]CHANGES|CHANGES[_ ]REQUESTED|"
                           r"NOT APPROVED)\s*[.!]?\s*$", re.I)
# One canonical verdict only: a verdict label anywhere in the reply, also behind a link text, must say APPROVE.
# The second form catches a label separated from an upper-case refusal by a link target or a dash instead of a colon.
OTHER_VERDICT = re.compile(r"(?i:VERDICT)\W*:\W*(?!(?i:APPROVED?)(?![\w-]))\w"
                           r"|(?i:VERDICT)\b.{0,40}?\b(?:REJECT|REVISE|RESEND|BLOCKED|MODIFY|NOT APPROVED|"
                           r"REQUEST[_ ]CHANGES|CHANGES[_ ]REQUESTED)")
# A scope declaration anywhere in the request: the marker followed by a colon or a scope word.
SCOPE_DECLARATION = re.compile(r"HARNESS_REVIEW_SCOPE(?=[\s_\]\)]*(?:[:=]|(?:COMMIT|SPRINT|SUPERSEDE)\b))", re.I)
HEAD_LINE = re.compile(r"^[\s*#>_]*HEAD\s*:\s*`?([0-9a-f]{7,64})`?\s*$", re.I | re.M)
SCOPE_LINE = re.compile(r"^[\s*#>_]*HARNESS_REVIEW_SCOPE\s*:\s*(COMMIT|SPRINT)\s+(\S+)\s*$", re.I | re.M)
BASE_LINE = re.compile(r"^[\s*#>_]*BASE\s*:\s*`?([0-9a-f]{40}|[0-9a-f]{64})`?\s*$", re.I | re.M)
TARGET_LINE = re.compile(r"^[\s*#>_]*TARGET\s*:\s*`?([0-9a-f]{40}|[0-9a-f]{64})`?\s*$", re.I | re.M)

SPRINT_SCOPE_START = re.compile(r"^[^A-Za-z\n]*HARNESS_REVIEW_SCOPE[^\w\n]*SPRINT\b", re.I | re.M)  # undecorated text
OTHER_SCOPE_LINE = re.compile(r"^[ \t]*HARNESS_REVIEW_SCOPE: (?:COMMIT|SUPERSEDE)\b", re.M)
DELIVERY_BASE_LINE = re.compile(r"HARNESS_DELIVERY_BASE: (?:main|master) (?:[0-9a-f]{40}|[0-9a-f]{64}) [0-9a-f]{64}")


def pm_root() -> Path:
    """An empty (relative) path when nothing names the checkout; every reader refuses a relative root."""
    root = os.environ.get("HARNESS_PM_BRIDGE_ROOT")
    if root:
        return Path(root)
    state = Path(os.environ.get("PM_BRIDGE_STATE_DIR") or "")
    return state.parent if state.is_absolute() and state.name.lower() == "state" else Path()


def _same(a: str, b: str) -> bool:
    return os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b))


def registered_project(repo_main_root: Path) -> tuple[str | None, str]:
    """(projectId, '') for the single registry entry whose repoRoots contains the repository; otherwise (None, reason).
    Every entry must be well formed (projectId a non-empty string, repoRoots absent or a list of strings)."""
    if not pm_root().is_absolute():  # a relative or empty root could name a repository folder
        return None, ("PM Bridge root is not an absolute path; set HARNESS_PM_BRIDGE_ROOT, or PM_BRIDGE_STATE_DIR to "
                      "the checkout's `state` folder (environment or ~/.harness-hooks/config.json)")
    path = pm_root() / "config" / "projects.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, "PM Bridge project registry is missing or unreadable"
    entries = data.get("projects") if isinstance(data, dict) else None
    entries = list(entries.values()) if isinstance(entries, dict) else entries
    if not isinstance(entries, list):
        return None, "PM Bridge project registry is malformed"
    hits = []
    for e in entries:
        if (not isinstance(e, dict) or not isinstance(e.get("projectId"), str) or not e["projectId"].strip()
                or ("repoRoots" in e and (not isinstance(e["repoRoots"], list)
                                          or any(not isinstance(r, str) for r in e["repoRoots"])))):
            return None, "PM Bridge project registry has a malformed entry"
        if any(_same(r, str(repo_main_root)) for r in e.get("repoRoots", [])):
            hits.append(e["projectId"])
    if len(hits) != 1:
        return None, ("repository is not registered in PM Bridge" if not hits
                      else "repository is registered under more than one PM Bridge project")
    return hits[0], ""


def request_form_problems(text: str) -> list[str]:
    """What would make the ledger or the push gate refuse an approval of this full-sprint request, whatever the reply
    says; [] for a well-formed one, for a text without a line that starts with a full-sprint scope (in a list, a table or
    bold type too) and for a request of another scope, unless an exact full-sprint scope line stands in it as well."""
    bare = DECORATION_RE.sub("", text.replace("__", ""))
    lines = [line.strip() for line in text.splitlines()]
    exact = any(re.fullmatch(r"HARNESS_REVIEW_SCOPE: SPRINT \S+", line) for line in lines)
    if not SPRINT_SCOPE_START.search(bare) or (OTHER_SCOPE_LINE.search(text) and not exact):
        return []
    declared = len(SCOPE_DECLARATION.findall(bare))
    problems = []
    if declared != 1:
        problems.append(f"HARNESS_REVIEW_SCOPE is declared {declared} times")
    elif not exact:
        problems.append("the scope line is not exactly `HARNESS_REVIEW_SCOPE: SPRINT <sprint id>`")
    for name, pattern in (("HEAD", HEAD_LINE), ("BASE", BASE_LINE), ("TARGET", TARGET_LINE)):
        found = pattern.findall(text)
        # every line of this header counts, whatever its value is; a placeholder such as `HEAD: <full id>` is no value
        count = len(re.findall(rf"^[\s*#>_`]*{name}[*_`]*[ \t]*:(?![ \t*_`]*<)", text, re.I | re.M))
        if count != 1:
            problems.append(f"{count} lines `{name}: <full commit id>`")
        elif len(found) != 1 or len(found[0]) not in (40, 64):
            problems.append(f"the commit id of `{name}:` is not a full one")
    delivery = [line for line in lines if line.startswith("HARNESS_DELIVERY_BASE:")]
    if len(delivery) != 1:
        problems.append(f"{len(delivery)} lines `HARNESS_DELIVERY_BASE:` (copy the line printed by `ledger.py delivery-scope`)")
    elif not DELIVERY_BASE_LINE.fullmatch(delivery[0]):
        problems.append("the `HARNESS_DELIVERY_BASE:` line is not the one printed by `ledger.py delivery-scope`")
    return problems


def find_pm_approve(request_id: str, sha: str, ledger_project: str, repo_main_root: Path,
                    sprint_id: str | None = None) -> tuple[str | None, str, dict]:
    """(reply id, '', lines) when the request approves `sha`. Without `sprint_id` (primary-branch
    synchronization) the request is unscoped or a full-sprint review; with `sprint_id` the request must be exactly one
    `HARNESS_REVIEW_SCOPE: SPRINT <sprint_id>` with one `BASE:` and one `TARGET:` full sha, returned in `lines`
    for the caller to compare with the live integration state. Otherwise (None, reason, {})."""
    if not REQ_ID_RE.fullmatch(request_id or "") or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha or ""):
        return None, "malformed request id or commit", {}
    project, why = registered_project(repo_main_root)
    if not project:
        return None, why, {}
    want = project.casefold()
    path = pm_root() / "state" / "messages.jsonl"
    outbound, replies = [], []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                if request_id not in line:
                    continue
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(r, dict) or r.get("reviewRequestId") != request_id:
                    continue
                if not isinstance(r.get("project"), str) or r["project"].casefold() != want:
                    continue
                if r.get("direction") == "outbound":
                    outbound.append(str(r.get("text") or ""))
                elif r.get("direction") == "inbound" and r.get("correlated") is True:
                    replies.append(r)
    except OSError as e:
        return None, f"cannot read the PM Bridge message log ({type(e).__name__})", {}
    if len(outbound) != 1:
        return None, f"request {request_id} must have exactly one outbound review request for project {want}", {}
    req = outbound[0]
    req_heads = HEAD_LINE.findall(req)
    if len(req_heads) != 1 or req_heads[0].lower() != sha.lower():
        return None, f"request {request_id} must name exactly one full `HEAD: {sha}`", {}
    if not replies:
        return None, f"no correlated GPT-PM reply to request {request_id}", {}
    text = str(replies[-1].get("text") or "")  # only the newest reply decides
    lines = text.splitlines()
    plain = [DECORATION_RE.sub("", ln) for ln in lines]  # refusals are judged without decoration
    bare = [STRUCTURE_RE.sub("", ln) for ln in plain]
    refused = (any(NEGATIVE_LINE.match(ln) or BLOCKED_LINE.match(ln) for ln in plain)
               or any(BARE_NEGATIVE.match(ln) or (VERDICT_LABEL.match(ln) and not APPROVE_LINE.match(ln))
                      for ln in bare)
               or any(OTHER_VERDICT.search(ln) for ln in plain))
    if refused or not any(APPROVE_LINE.match(ln) for ln in lines):
        return None, f"the latest GPT-PM reply to {request_id} is not a bare APPROVE", {}
    heads = HEAD_LINE.findall(text)
    if not heads or not all(len(x) >= 7 and sha.lower().startswith(x.lower()) for x in heads):
        return None, f"the APPROVE reply to {request_id} does not name HEAD {sha[:12]}", {}
    found: dict = {}
    declared = len(SCOPE_DECLARATION.findall(DECORATION_RE.sub("", req.replace("__", ""))))
    if sprint_id is None and declared:
        scopes = SCOPE_LINE.findall(req)
        if (declared != 1 or len(scopes) != 1 or scopes[0][0].upper() != "SPRINT"
                or len(BASE_LINE.findall(req)) != 1 or len(TARGET_LINE.findall(req)) != 1):
            return None, (f"request {request_id} is scoped: a primary-branch synchronization needs an unscoped "
                          "review or a full-sprint review with `BASE:` and `TARGET:`, never a single-commit one"), {}
    if sprint_id is not None:
        scopes = SCOPE_LINE.findall(req)
        if (declared != 1 or len(scopes) != 1 or scopes[0][0].upper() != "SPRINT"
                or scopes[0][1] != sprint_id):
            return None, (f"request {request_id} is not a full-sprint review of {sprint_id} "
                          f"(needs one line `HARNESS_REVIEW_SCOPE: SPRINT {sprint_id}`)"), {}
        bases, targets = BASE_LINE.findall(req), TARGET_LINE.findall(req)
        if len(bases) != 1 or len(targets) != 1:
            return None, f"request {request_id} must name exactly one `BASE:` and one `TARGET:` full sha", {}
        found = {"base": bases[0].lower(), "target": targets[0].lower()}
    rid = replies[-1].get("replyId") or replies[-1].get("messageId")
    if not isinstance(rid, str) or not rid.strip() or rid.strip().lower() == "none":
        return None, f"the APPROVE reply to {request_id} has no reply id", {}
    return rid, "", found
