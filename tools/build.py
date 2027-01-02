"""Build the harness for Claude Code, Codex, Antigravity and Cline from one source (harness/).

  python tools/build.py                      -> out/claude/, out/codex/, out/antigravity/ and out/cline/ (nothing installed)
  python tools/build.py --antigravity-project D -> create D/.agents for Antigravity
  python tools/build.py --antigravity-root D --backup B -> install scoped Antigravity settings
  python tools/build.py --cline-home D        -> install shared rules and skills in Cline's home
  python tools/build.py --codex-project D --backup B
                                             -> D/.codex/agents/*.toml from D/.claude/agents/*.md;
                                                replaced and stale TOML files go to B/<project>/
  python tools/build.py --install-project D  -> copy tools + routing into project D/.harness-tools,
                                                set git core.hooksPath, create .harness/ledger.json
Installing into ~/.claude or ~/.codex is a separate operator decision and is not done here.
"""
from __future__ import annotations

import argparse
import importlib.util
import itertools
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "harness"
OUT = ROOT / "out"


def frontmatter(text: str) -> dict:
    m = re.match(r"---\s*\r?\n(.*?)\r?\n---", text.lstrip("﻿"), re.S)
    if not m:
        return {}
    d, key = {}, None
    for line in m.group(1).splitlines():
        if line.lstrip().startswith("- "):
            if key:
                d[key] = (d[key] + "," if d[key] else "") + line.strip()[2:]
        elif re.match(r"^[A-Za-z_][\w-]*:", line):
            key, val = line.split(":", 1)
            key = key.strip()
            d[key] = val.strip()
    return d


# one data file for both this build and the installed agent_model_gate; a bad file stops the build
_spec = importlib.util.spec_from_file_location("agent_model_gate", SRC / "hooks" / "agent_model_gate.py")
_gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_gate)
MODEL_TIERS = _gate.valid_tiers(json.loads((SRC / "hooks" / "model_tiers.json").read_text(encoding="utf-8")))
CODEX_MODEL = MODEL_TIERS["codex"]["model"]
CODEX_EFFORT = MODEL_TIERS["codex"]["effort"]
NAME_RE = re.compile(r"[A-Za-z0-9_.-]+")
WIN_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}


def split_agent(text: str) -> tuple[dict, str] | None:
    """(frontmatter, body) of an agent file, or None when it has no frontmatter block.
    Raises ValueError on frontmatter this tool cannot read exactly (multi-line values)."""
    text = text.lstrip("﻿").replace("\r\n", "\n")
    m = re.match(r"---[ \t]*\n(.*?)\n---[ \t]*(\n|$)", text, re.S)
    if not m:
        return None
    key = None
    for ln in m.group(1).split("\n"):
        top = re.match(r"([A-Za-z_][\w-]*):", ln)
        if top:
            key = top.group(1)
        elif ln.strip() and not ln.lstrip().startswith("#"):
            # nested lines (e.g. a hooks: map) are fine under keys this tool does not read
            if key in ("name", "description") or (key == "skills" and not re.match(r"\s*- ", ln)):
                raise ValueError(f"{key} must be a one-line value (continuation line {ln!r})")
            if key is None:
                raise ValueError(f"unsupported frontmatter line {ln!r}")
    return frontmatter(text), text[m.end():].strip("\n")


def unquote(v: str) -> str:
    if v[:1] == '"':
        if len(v) < 2 or v[-1] != '"':
            raise ValueError(f"unterminated quoted value {v!r}")
        try:
            return json.loads(v)
        except ValueError:
            raise ValueError(f"cannot decode quoted value {v!r}") from None
    if v[:1] == "'":
        if len(v) < 2 or v[-1] != "'":
            raise ValueError(f"unterminated quoted value {v!r}")
        return v[1:-1].replace("''", "'")
    return v


def toml_str(s: str) -> str:
    out = []
    for ch in s:
        o = ord(ch)
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\t":
            out.append("\\t")
        elif o < 0x20 or o == 0x7F:
            out.append(f"\\u{o:04X}")
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


def codex_agent(path: Path, label: str) -> tuple[str, str]:
    """(name, TOML text) for one Claude agent file; raises ValueError on anything it cannot convert exactly."""
    with open(path, encoding="utf-8", newline="") as fh:  # keep a lone CR as data; only CRLF becomes LF
        raw = fh.read()
    try:
        parts = split_agent(raw)
        if parts is None:
            raise ValueError("no frontmatter")
        fm, body = parts
        name = unquote(fm.get("name", "")) or path.name[: -len(".md")]
        desc = unquote(fm.get("description", ""))
    except ValueError as e:
        raise ValueError(f"{path}: {e}") from None
    if not NAME_RE.fullmatch(name) or name.strip(".") == "" or name.split(".")[0].lower() in WIN_RESERVED:
        raise ValueError(f"{path}: bad agent name {name!r} (allowed: A-Z a-z 0-9 _ . -, not a Windows device name)")
    if not desc or re.fullmatch(r"[>|][+-]?", desc):
        raise ValueError(f"{path}: description must be a one-line value (got {desc!r})")
    skills = [s.strip() for s in fm.get("skills", "").strip("[]").split(",") if s.strip()]
    pre = f"Generated from `{label}` by Harness v2 tools/build.py; edit the source, not this file.\n"
    if skills:
        pre += f"Skills: {', '.join(skills)}. Follow them when the task matches.\n"
    fields = [("name", name), ("model", CODEX_MODEL), ("model_reasoning_effort", CODEX_EFFORT),
              ("description", desc), ("developer_instructions", pre + "\n" + body + "\n")]
    text = "".join(f"{k} = {toml_str(v)}\n" for k, v in fields)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError as e:
        raise ValueError(f"{path}: text cannot be written as UTF-8 ({e.reason})") from None
    return name, text


def _write_atomic(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    os.replace(tmp, path)


def codex_project(target: Path, backup: Path) -> int:
    src, dst = target / ".claude" / "agents", target / ".codex" / "agents"
    if not src.is_dir():
        print(f"codex-project stopped: {src} does not exist")
        return 1
    made, errs = {}, []
    for p in sorted(src.glob("*.md")):
        try:
            name, text = codex_agent(p, f".claude/agents/{p.name}")
        except ValueError as e:
            errs.append(str(e))
            continue
        if name.casefold() in made:  # Windows file names ignore case
            errs.append(f"{p}: duplicate agent name {name!r}")
        made[name.casefold()] = (name, text)
    if not made and not errs:
        errs.append(f"{src}: no agent files")
    if errs:
        print("codex-project stopped, nothing written:\n  " + "\n  ".join(errs))
        return 1
    keep = backup / target.name
    old = sorted(dst.glob("*.toml")) if dst.is_dir() else []
    if old:
        if keep.exists() and not keep.is_dir():
            print(f"codex-project stopped: backup path {keep} is a file")
            return 1
        clash = [f.name for f in old if (keep / f.name).exists()]
        if clash:
            print(f"codex-project stopped: backup {keep} already holds {', '.join(clash)}; use a new --backup folder")
            return 1
    done = []
    try:
        if old:
            keep.mkdir(parents=True, exist_ok=True)
        for f in old:  # 1. copy every old file to the backup; nothing in the project changes yet
            shutil.copy2(f, keep / f.name)
            done.append(f"backed up {f.name}")
        dst.mkdir(parents=True, exist_ok=True)
        for cf, (name, text) in made.items():  # 2. write new files, each replaced atomically
            stale_case = [f for f in old if f.stem.casefold() == cf and f.stem != name]
            for f in stale_case:  # same agent, other letter case: drop the old spelling
                f.unlink()
            _write_atomic(dst / f"{name}.toml", text)
            done.append(f"wrote {name}.toml")
        stale = [f for f in old if f.stem.casefold() not in made]
        for f in stale:  # 3. stale files already have a backup copy; remove them from the project
            f.unlink()
            done.append(f"removed stale {f.name} (copy in backup)")
    except OSError as e:
        print(f"codex-project FAILED half-way: {e}\n  every original file is in {keep}; done before the failure:\n  "
              + "\n  ".join(done or ["nothing"]) + "\n  re-run with a new --backup folder after fixing the cause")
        return 1
    print(f"codex-project {target.name}: wrote {len(made)} agents, removed {len(stale)} stale, "
          f"backed up {len(old)} old files to {keep}")
    return codex_project_extras(target, keep)


def _unique(path: Path) -> Path:
    """path, or path.2, path.3 ... when it exists: a backup is never overwritten and nothing nests."""
    if not path.exists():
        return path
    i = 2
    while Path(f"{path}.{i}").exists():
        i += 1
    return Path(f"{path}.{i}")


def _same_tree(a: Path, b: Path) -> bool:
    fa = {f.relative_to(a).as_posix().lower(): f for f in a.rglob("*") if f.is_file()}
    fb = {f.relative_to(b).as_posix().lower(): f for f in b.rglob("*") if f.is_file()}
    return fa.keys() == fb.keys() and all(fa[k].read_bytes() == fb[k].read_bytes() for k in fa)


def sync_skills(target: Path, keep: Path) -> str:
    """D/.claude/skills/<n> -> D/.agents/skills/<n> (Codex reads project skills from .agents/skills).
    A different existing copy and a Codex-only skill go to keep/skills/<n> (a fresh name when it exists)."""
    src, dst = target / ".claude" / "skills", target / ".agents" / "skills"
    if not src.is_dir():
        return "no skills"
    names = sorted(p.name for p in src.iterdir() if p.is_dir() and (p / "SKILL.md").is_file())
    low = {n.lower() for n in names}
    stash = keep / "skills"
    changed = moved = 0
    for n in names:
        a, b = src / n, dst / n
        if b.is_dir():
            if _same_tree(a, b):
                continue
            stash.mkdir(parents=True, exist_ok=True)
            shutil.copytree(b, _unique(stash / n))
            shutil.rmtree(b, onexc=_rm_readonly)
        dst.mkdir(parents=True, exist_ok=True)
        shutil.copytree(a, b)
        changed += 1
    if dst.is_dir():
        for p in sorted(dst.iterdir()):
            if p.is_dir() and not p.name.startswith(".") and p.name.lower() not in low:
                stash.mkdir(parents=True, exist_ok=True)
                shutil.move(str(p), str(_unique(stash / p.name)))
                moved += 1
    return f"{len(names)} skills, {changed} written, {moved} stale moved to {stash}"


# Claude tool name -> Codex tool name, for tool events only (PreToolUse / PostToolUse / PermissionRequest)
MATCHER_MAP = {"Agent": "spawn_agent", "Task": "spawn_agent", "Bash": "Bash", "PowerShell": "Bash",
               "Edit": "apply_patch", "Write": "apply_patch", "MultiEdit": "apply_patch", "NotebookEdit": "apply_patch"}
TOOL_EVENTS = {"PreToolUse", "PostToolUse", "PostToolUseFailure", "PermissionRequest"}
PROJECT_VAR = re.compile(r"\$\{CLAUDE_PROJECT_DIR\}|\$CLAUDE_PROJECT_DIR\b|%CLAUDE_PROJECT_DIR%")
GENERATED_MARK = "generated by Harness v2"


def map_matcher(event: str, matcher: str, warn: list[str]) -> tuple[bool, str]:
    """(keep, codex matcher). Tool events: known tools are mapped, '*' means all tools; a group with a tool Codex
    lacks keeps the mapped tools (and a warning); a group with none mapped is dropped (and a warning).
    Other events keep their matcher as it is."""
    if event not in TOOL_EVENTS:
        return True, matcher
    m = matcher.strip()
    if m in ("", "*", ".*"):
        return True, ""
    toks = [t for t in re.split(r"[|()^$\s]+", m) if t]
    mapped = [MATCHER_MAP[t] for t in toks if t in MATCHER_MAP]
    lost = [t for t in toks if t not in MATCHER_MAP]
    if not mapped:
        warn.append(f"dropped {event} group with matcher {matcher!r}: Codex has none of these tools")
        return False, ""
    if lost:
        warn.append(f"{event} matcher {matcher!r} narrowed to {'|'.join(dict.fromkeys(mapped))}: Codex lacks {lost}")
    return True, "|".join(dict.fromkeys(mapped))


def project_codex_hooks(target: Path, codex_home: Path, warn: list[str] | None = None) -> dict | None:
    """Codex hooks for the project's own Claude hooks (.claude/settings.json), each run through
    codex_spawn_shim.py so the unchanged project script sees a Claude-shaped payload. None = nothing to write.
    Raises ValueError on a settings file this tool cannot convert exactly (nothing is written then)."""
    warn = warn if warn is not None else []
    sp = target / ".claude" / "settings.json"
    if not sp.is_file():
        return None
    try:
        hooks = json.loads(sp.read_text(encoding="utf-8-sig")).get("hooks") or {}
    except (ValueError, AttributeError) as e:
        raise ValueError(f"{sp}: cannot read hooks ({e})") from None
    if not isinstance(hooks, dict):
        raise ValueError(f"{sp}: 'hooks' is not an object")
    root = posix(target)
    shim = posix(codex_home / "hooks" / "codex_spawn_shim.py")
    out: dict[str, list] = {}
    for event, groups in hooks.items():
        if event not in HOOK_EVENTS["codex"]:
            warn.append(f"dropped {event} hooks: Codex has no such event")
            continue
        if not isinstance(groups, list):
            raise ValueError(f"{sp}: hooks.{event} is not a list")
        for g in groups:
            if not isinstance(g, dict):
                raise ValueError(f"{sp}: a hooks.{event} group is not an object")
            keep, m = map_matcher(event, str(g.get("matcher") or ""), warn)
            if not keep:
                continue
            entries = []
            for h in g.get("hooks") or []:
                if not isinstance(h, dict) or h.get("type") != "command" or not h.get("command"):
                    continue
                cmd0 = PROJECT_VAR.sub(root, str(h["command"]))
                args = [PROJECT_VAR.sub(root, str(a)) for a in h.get("args") or []]
                if not args:  # shell form `python "script" arg`: split it so the shim gets interpreter and script
                    import shlex
                    toks = [t.strip('"') for t in shlex.split(cmd0, posix=False)]
                    cmd0, args = toks[0], toks[1:]
                    if not args:
                        raise ValueError(f"{sp}: hook {h['command']!r} has no script argument")
                try:
                    t = int(float(h.get("timeout") or 30))
                except (TypeError, ValueError):
                    raise ValueError(f"{sp}: hook timeout {h.get('timeout')!r} is not a number") from None
                line = cmdline([posix(sys.executable), "-s", "-X", "utf8", shim, f"--timeout={t}", root, cmd0, *args])
                entries.append({"type": "command", "command": line, "commandWindows": line, "timeout": t + 10,
                                "statusMessage": h.get("statusMessage") or "project hook"})
            if entries:
                out.setdefault(event, []).append({**({"matcher": m} if m else {}), "hooks": entries})
    return out or None


def codex_project_extras(target: Path, keep: Path, codex_home: Path | None = None) -> int:
    codex_home = codex_home or Path.home() / ".codex"
    warn: list[str] = []
    hp = target / ".codex" / "hooks.json"
    try:
        cfg = project_codex_hooks(target, codex_home, warn)  # first: a bad settings file changes nothing
        msg = sync_skills(target, keep)
        if cfg:
            hp.parent.mkdir(parents=True, exist_ok=True)
            if hp.is_file():
                keep.mkdir(parents=True, exist_ok=True)
                before = keep / "hooks.json.before"
                if not before.exists():  # the first backup is the original; a re-run never overwrites it
                    shutil.copy2(hp, before)
            _write_atomic(hp, json.dumps({"description": f"Project hooks, {GENERATED_MARK} tools/build.py from "
                                          ".claude/settings.json", "hooks": cfg}, indent=1, ensure_ascii=False) + "\n")
            hmsg = f"hooks.json with {sum(len(g['hooks']) for v in cfg.values() for g in v)} hook(s)"
            if not (codex_home / "hooks" / "codex_spawn_shim.py").is_file():
                warn.append(f"{codex_home / 'hooks' / 'codex_spawn_shim.py'} is missing: run tools/install_codex.py "
                            "or every guarded call of this project fails")
        else:
            hmsg = "no project hooks"
            if hp.is_file() and GENERATED_MARK in hp.read_text(encoding="utf-8", errors="replace")[:300]:
                keep.mkdir(parents=True, exist_ok=True)  # a generated file for hooks the project no longer has
                shutil.move(str(hp), str(_unique(keep / "hooks.json.removed")))
                hmsg += " (stale generated hooks.json moved to the backup)"
    except (OSError, ValueError, AttributeError, TypeError) as e:
        print(f"codex-project {target.name}: agents done, skills/hooks step FAILED: {e}")
        return 1
    for w in warn:
        print(f"codex-project {target.name}: WARNING {w}")
    print(f"codex-project {target.name}: {msg}; {hmsg}")
    return 0


def _rm_readonly(func, path, _exc):
    os.chmod(path, stat.S_IWRITE)
    func(path)


def check(manifest: dict) -> list[str]:
    errs = []
    skills = {s["name"] for s in manifest["skills"]}
    for a in manifest["agents"]:
        p = SRC / "agents" / f"{a['name']}.md"
        if not p.exists():
            errs.append(f"missing agent {p.name}")
            continue
        fm = frontmatter(p.read_text(encoding="utf-8"))
        model, effort = MODEL_TIERS["claude"]["model"], MODEL_TIERS["claude"]["effort"]
        if fm.get("model") != model or fm.get("effort") != effort:
            errs.append(f"{p.name}: model/effort must be {model}/{effort} (got {fm.get('model')}/{fm.get('effort')})")
        for s in filter(None, (x.strip() for x in fm.get("skills", "").split(","))):
            if s not in skills:
                errs.append(f"{p.name}: unknown skill {s}")
        try:
            cname, _ = codex_agent(p, f"harness/agents/{p.name}")
            if cname != a["name"]:
                errs.append(f"{p.name}: frontmatter name {cname!r} differs from manifest name {a['name']!r}")
        except ValueError as e:
            errs.append(f"codex: {e}")
    for s in manifest["skills"]:
        if not (SRC / "skills" / s["name"] / "SKILL.md").exists():
            errs.append(f"missing skill {s['name']}")
    extra = {p.stem for p in (SRC / "agents").glob("*.md")} - {a["name"] for a in manifest["agents"]}
    errs += [f"agent not in manifest: {x}" for x in sorted(extra)]
    extra = {p.name for p in (SRC / "skills").iterdir() if p.is_dir()} - skills
    errs += [f"skill not in manifest: {x}" for x in sorted(extra)]
    return errs


HOOK_EVENTS = {
    "claude": {"PreToolUse", "PostToolUse", "PostToolUseFailure", "PreCompact", "Stop", "SubagentStop", "UserPromptSubmit",
               "PermissionRequest", "Notification", "SessionStart", "SessionEnd", "SubagentStart"},
    "codex": {"PreToolUse", "PostToolUse", "PreCompact", "Stop", "SubagentStop", "UserPromptSubmit",
              "PermissionRequest", "SessionStart", "SessionEnd", "SubagentStart"},
}


def check_hooks() -> list[str]:
    errs = []
    reg = json.loads((SRC / "hooks" / "registry.json").read_text(encoding="utf-8"))
    for i, h in enumerate(reg["hooks"]):
        if not (SRC / "hooks" / h["script"]).exists():
            errs.append(f"hook {i}: missing script {h['script']}")
        for cl in ("claude", "codex"):
            if cl in h and h["event"] not in HOOK_EVENTS[cl]:
                errs.append(f"hook {i}: {cl} has no {h['event']} event")
        if "claude" not in h and "codex" not in h:
            errs.append(f"hook {i}: {h['script']} is installed for no client")
    names = {a["name"] for a in json.loads((SRC / "manifest.json").read_text(encoding="utf-8"))["agents"]}
    errs += [f"subagent_evidence_skip: unknown agent {n}" for n in reg.get("subagent_evidence_skip", []) if n not in names]
    return errs


def cmdline(parts: list[str]) -> str:
    """One command line for Codex (it may run it through PowerShell or cmd). Mirrors the operator's working hook:
    forward slashes, the program first and unquoted when its path has no space, every other part double-quoted when
    it has a space or a shell metacharacter, embedded double quotes escaped with a backslash."""
    out = []
    for i, p in enumerate(parts):
        p = str(p)
        if i == 0 and not re.search(r'[\s"&|;<>^()$`]', p):
            out.append(p)
        elif p == "" or re.search(r'[\s"&|;<>^()$`%!]', p):
            out.append('"' + p.replace('"', '\\"') + '"')
        else:
            out.append(p)
    return " ".join(out)


def posix(p) -> str:
    return str(p).replace("\\", "/")


GROUPED_EVENTS = ("PreToolUse", "PostToolUse", "PostToolUseFailure")
SEPARATE_HOOKS = {"agent_visibility.py"}  # slow (about 6 s): it must not delay the other checks
# wide limits, because the times of the checks in a group add up (measured sums: see run_hook_group.py)
GROUP_TIMEOUT_S = 300
GROUP_BUDGET_S = 240  # run_hook_group.py ends itself before the client limit, which would be a silent allow
# Claude Code 2.1.296 tool name aliases that matter for matchers: old name -> current name
CLAUDE_TOOL_ALIASES = {"Task": "Agent", "KillShell": "TaskStop", "KillBash": "TaskStop"}
# Claude Code compares a matcher of only these characters exactly, alternative by alternative; anything else is an
# unanchored regular expression, tested against the tool name and its old names
CLAUDE_EXACT_MATCHER = re.compile(r"[A-Za-z0-9_|, -]+")


def _claude_exact_names(matcher: str) -> set[str]:
    return {CLAUDE_TOOL_ALIASES.get(a.strip(), a.strip()) for a in re.split(r"[|,]", matcher) if a.strip()}


def _claude_matches(matcher: str, tool: str) -> bool:
    if CLAUDE_EXACT_MATCHER.fullmatch(matcher):
        return tool in _claude_exact_names(matcher)
    names = [tool, *(old for old, new in CLAUDE_TOOL_ALIASES.items() if new == tool)]
    return any(re.search(matcher, n) for n in names)


def _alternatives(pattern: str) -> set[str]:
    """The top-level alternatives of a registry matcher; one that uses groups or classes is taken as a whole."""
    return {pattern} if re.search(r"[()\[\]\\]", pattern) else set(pattern.split("|"))


def claude_tool_groups(hooks: list[dict]) -> list[tuple[str, list[dict]]]:
    """(matcher, checks) entries of one tool event such that every tool runs exactly the checks its registry matchers
    select today, once each, in registry order. Named tools with the same checks share one entry. A regular-expression
    matcher also catches unnamed tools (it is unanchored), so it gets one more entry that excludes the named ones."""
    if any(h["claude"] in ("", "*") for h in hooks):
        raise ValueError("a match-all matcher on a grouped tool event is not supported")
    tools: list[str] = []
    for h in hooks:
        for alt in h["claude"].split("|"):
            name = CLAUDE_TOOL_ALIASES.get(alt, alt)
            if re.fullmatch(r"[A-Za-z0-9_]+", alt) and name not in tools:
                tools.append(name)
    named = [n for t in tools for n in [t, *(o for o, new in CLAUDE_TOOL_ALIASES.items() if new == t)]]
    sets: dict[tuple, list[str]] = {}
    for tool in tools:
        picked = tuple(i for i, h in enumerate(hooks) if _claude_matches(h["claude"], tool))
        sets.setdefault(picked, []).extend(n for n in named if CLAUDE_TOOL_ALIASES.get(n, n) == tool)
    entries = [("|".join(names), [hooks[i] for i in picked]) for picked, names in sets.items()]
    patterns: dict[str, list[dict]] = {}
    for h in hooks:
        if not CLAUDE_EXACT_MATCHER.fullmatch(h["claude"]):
            patterns.setdefault(h["claude"], []).append(h)
    unnamed = f"^(?!(?:{'|'.join(named)})$)"
    if len(patterns) == 1:
        entries += [(f"{unnamed}.*(?:{pattern})", checks) for pattern, checks in patterns.items()]
        return entries
    # Several patterns can match one tool: one entry per combination, so that the tool still gets a single process.
    for size in range(len(patterns), 0, -1):
        for chosen in itertools.combinations(patterns, size):
            others = [p for p in patterns if p not in chosen]
            if any(_alternatives(p) <= _alternatives(o) for p in chosen for o in others):
                continue  # whatever matches p matches o as well: this combination cannot happen
            matcher = unnamed + "".join(f"(?!.*(?:{p}))" for p in others) + "".join(f"(?=.*(?:{p}))" for p in chosen)
            entries.append((matcher, [h for h in hooks if h["claude"] in chosen]))
    return entries


def claude_grouped_event(event: str, hooks: list[dict], hooks_dir: Path, python: str) -> list[dict]:
    """The hook groups of one Claude tool event: several checks in one run_hook_group.py process."""
    order = {id(h): i for i, h in enumerate(hooks)}
    entries = claude_tool_groups([h for h in hooks if h["script"] not in SEPARATE_HOOKS])
    entries += [(h["claude"], [h]) for h in hooks if h["script"] in SEPARATE_HOOKS]
    entries.sort(key=lambda e: order[id(e[1][0])])
    out = []
    for matcher, checks in entries:
        if len(checks) == 1:
            args = [str(hooks_dir / "run_hook.py"), checks[0]["script"], "--harness-client=claude"]
            timeout, status = checks[0]["timeout"], checks[0]["status"]
        else:
            args = [str(hooks_dir / "run_hook_group.py"), *(h["script"] for h in checks), "--harness-client=claude",
                    f"--budget={GROUP_BUDGET_S}"]
            kind = "tool call" if event == "PreToolUse" else "tool result"
            timeout, status = GROUP_TIMEOUT_S, f"harness {kind} checks ({len(checks)})"
        entry = {"type": "command", "command": python, "args": ["-s", "-X", "utf8", *args], "timeout": timeout,
                 "statusMessage": status}
        out.append({"matcher": matcher, "hooks": [entry]})
    return out


def hook_config(client: str, hooks_dir: Path, python: str) -> dict:
    """Hooks section for one client, grouped by event and matcher in registry order."""
    reg = json.loads((SRC / "hooks" / "registry.json").read_text(encoding="utf-8"))
    out: dict[str, list] = {}
    for h in reg["hooks"]:
        if client not in h:
            continue
        script = str(hooks_dir / h["script"])
        # -X utf8: hook stdin/stdout are UTF-8 JSON whatever the Windows code page; --harness-client tells
        # _agentio which client runs the hook, so it never has to guess
        runner = str(hooks_dir / "run_hook.py")  # S7-T7: runs the hook in-process and records one metrics row
        args = ["-s", "-X", "utf8", runner, h["script"], f"--harness-client={client}"]
        if client == "claude":
            entry = {"type": "command", "command": python, "args": args,
                     "timeout": h["timeout"], "statusMessage": h["status"]}
        else:
            cmd = cmdline([posix(python), "-s", "-X", "utf8", posix(runner), h["script"], f"--harness-client={client}"])
            entry = {"type": "command", "command": cmd, "commandWindows": cmd,
                     "timeout": h["timeout"], "statusMessage": h["status"]}
        groups = out.setdefault(h["event"], [])
        matcher = h[client]
        if groups and groups[-1].get("matcher", "") == matcher:
            groups[-1]["hooks"].append(entry)
        else:
            groups.append({**({"matcher": matcher} if matcher else {}), "hooks": [entry]})
    # Group entries only for a Windows build: only there can the runner's native time limit still refuse a call. The
    # target system is not named at build time, so it is taken to be the system that builds.
    if client == "claude" and os.name == "nt":
        for event in GROUPED_EVENTS:
            hooks = [h for h in reg["hooks"] if h["event"] == event and client in h]
            if hooks:
                out[event] = claude_grouped_event(event, hooks, hooks_dir, python)
    return out


def evidence_skip() -> list[str]:
    """Agents whose reports the SubagentStop evidence hooks skip (registry "subagent_evidence_skip")."""
    reg = json.loads((SRC / "hooks" / "registry.json").read_text(encoding="utf-8"))
    return sorted(reg.get("subagent_evidence_skip", []))


def emit_hooks(manifest: dict, client_dir: Path, client: str, home_dir: Path, python: str) -> None:
    hooks_out = client_dir / "hooks"
    hooks_out.mkdir(parents=True, exist_ok=True)
    for f in sorted((SRC / "hooks").glob("*.py")):
        if f.name == "antigravity_adapter.py" or (f.name == "run_hook_group.py" and client != "claude"):
            continue
        shutil.copy2(f, hooks_out / f.name)
    shutil.copy2(SRC / "hooks" / "model_tiers.json", hooks_out / "model_tiers.json")
    (hooks_out / "evidence_skip.json").write_text(json.dumps(evidence_skip(), indent=1) + "\n", encoding="utf-8",
                                                  newline="\n")
    cfg = hook_config(client, home_dir / "hooks", python)
    name = "settings.hooks.json" if client == "claude" else "hooks.json"
    body = {"hooks": cfg} if client == "claude" else {"description": "Harness v2 hooks, built by tools/build.py", "hooks": cfg}
    (client_dir / name).write_text(json.dumps(body, indent=1, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")


def copytree(src: Path, dst: Path) -> None:
    if dst.exists():
        shutil.rmtree(dst, onexc=_rm_readonly)
    shutil.copytree(src, dst)


ANTIGRAVITY_MODULES = ("antigravity_adapter.py", "_agentio.py", "_pm_approval.py", "agent_visibility.py", "rules_gate.py",
                       "antigravity_stop.py", "closing_claim_gate.py", "session_close_gate.py", "_turn.py")


def antigravity_hook_group(runtime: Path, python: str, workspace_root: Path | None = None) -> dict:
    script = posix(runtime / "antigravity_adapter.py")
    interpreter = python if Path(python).is_absolute() else shutil.which(python)
    if not interpreter:
        raise ValueError(f"Antigravity hook interpreter is not on PATH: {python}")
    interpreter = posix(interpreter)
    scope = (["--workspace-root", posix(workspace_root), "--rules-file", posix(runtime / "CORE.md")]
             if workspace_root is not None else [])
    if os.name == "nt" and any(re.search(r'[\x00-\x1f"%!?*^&|<>;$`]', p)
                               for p in (interpreter, script, *scope)):
        raise ValueError("Antigravity hook paths contain Windows shell metacharacters")

    def handler(event: str) -> dict:
        args = [interpreter, "-I", "-X", "utf8", script, event, *scope]
        return {"type": "command", "command": cmdline(args) if os.name == "nt" else shlex.join(args),
                "timeout": 45}

    group = {
        "PreToolUse": [
            {"matcher": "^run_command$", "hooks": [handler("PreToolUse")]},
            {"matcher": "^invoke_subagent$", "hooks": [handler("PreToolUse")]},
            {"matcher": "^send_message$", "hooks": [handler("PreToolUse")]},
        ],
        "PostToolUse": [
            {"matcher": "^invoke_subagent$", "hooks": [handler("PostToolUse")]},
        ],
        "Stop": [handler("Stop")],
    }
    if workspace_root is not None:
        group["SessionStart"] = [handler("SessionStart")]
    return group


def publish_antigravity_tree(staged: Path, target: Path) -> None:
    if os.name == "nt":
        staged.rename(target)  # Windows refuses an existing destination.
    else:
        target.mkdir()  # Reserve the empty destination before POSIX replacement.
        try:
            staged.replace(target)
        except OSError:
            target.rmdir()
            raise


def emit_antigravity(target: Path, core: str, python: str) -> None:
    """Create a new project-local .agents tree. Never replace workspace settings."""
    agents = target / ".agents"
    if agents.exists() or agents.is_symlink():
        raise FileExistsError(f"Antigravity workspace already exists: {agents}")
    runtime = agents / "harness-hooks"
    rule = '---\ntrigger: always_on\ndescription: "Harness project workflow and model policy"\n---\n\n' + core
    if len(rule.encode("utf-8")) > 24000:
        raise ValueError("Antigravity truncates rule files over 24,000 bytes")

    config = {"harness-v2": antigravity_hook_group(runtime, python)}
    with tempfile.TemporaryDirectory(prefix=".harness-antigravity-", dir=target) as temp:
        staged = Path(temp) / ".agents"
        (staged / "rules").mkdir(parents=True)
        (staged / "rules" / "harness.md").write_text(rule, encoding="utf-8", newline="\n")
        shutil.copytree(SRC / "skills", staged / "skills")
        (staged / runtime.name).mkdir()
        for name in ANTIGRAVITY_MODULES:
            shutil.copy2(SRC / "hooks" / name, staged / runtime.name / name)
        _write_atomic(staged / "hooks.json", json.dumps(config, indent=2) + "\n")
        publish_antigravity_tree(staged, agents)


def _is_link_or_junction(path: Path) -> bool:
    """Only a confirmed absence means "no link"; any other inspection failure raises, so an install stops (B115)."""
    try:
        st = path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400)  # reparse point on Windows


def _validate_no_redirect(path: Path, label: str) -> None:
    if ".." in path.parts:
        raise ValueError(f"{label} contains parent traversal: {path}")
    for ancestor in [*reversed(path.parents), path]:
        if _is_link_or_junction(ancestor):  # a dangling link counts too
            raise ValueError(f"Refusing redirected {label} (link/junction at {ancestor}): {path}")


def _extract_python_script(cmd: str) -> str:
    """Parse a generated `[interpreter, -I, -X, utf8, script, ...]` command and return the script path."""
    import shlex
    try:
        parts = [p.strip('"') for p in shlex.split(cmd, posix=(os.name != "nt"))]
    except ValueError:
        return ""
    if len(parts) < 2:
        return ""
    i = 1
    while i < len(parts):
        tok = parts[i]
        if tok in ("-X", "-W"):
            i += 2
            continue
        if tok in ("-I", "-s", "-S", "-E", "-B", "-u"):
            i += 1
            continue
        return "" if tok.startswith("-") else tok  # -c, -m or an unknown option runs something else than a script
    return ""


def _antigravity_group_owned(group_obj: object, managed_roots: list[Path]) -> bool:
    """Verify every hook handler (both nested hooks[] and direct SessionStart entries) invokes a script inside managed_roots."""
    if not isinstance(group_obj, dict) or not group_obj:
        return False
    roots_resolved = [r.resolve() for r in managed_roots]
    found = 0
    for entries in group_obj.values():
        if not isinstance(entries, list):
            return False
        for entry in entries:
            if not isinstance(entry, dict):
                return False
            handlers = entry.get("hooks") if isinstance(entry.get("hooks"), list) else ([entry] if "command" in entry else None)
            if handlers is None:
                return False
            for hook in handlers:
                if not isinstance(hook, dict):
                    return False
                cmd = str(hook.get("command") or "")
                script_tok = _extract_python_script(cmd) if cmd else ""
                if not script_tok.endswith(".py"):
                    return False
                try:
                    script_path = Path(script_tok).resolve()
                except OSError:
                    return False
                if not any(_is_within(script_path, r) for r in roots_resolved):
                    return False
                found += 1
    return found > 0


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def install_antigravity_root(root: Path, backup: Path, python: str) -> None:
    """Install or safely refresh the managed bundle for a tree of repositories using versioned runtime directories."""
    import time
    if not root.is_dir():
        raise ValueError(f"Not a workspace root: {root}")
    config = Path.home() / ".gemini" / "config"
    legacy_bundle = config / "harness-v2-antigravity"
    versions_dir = config / "harness-v2-antigravity-versions"
    _validate_no_redirect(config, "Antigravity config")
    if config.exists() and config.resolve() != config:
        raise ValueError("Antigravity config is redirected")
    if backup.exists() or _is_link_or_junction(backup):
        raise ValueError("Antigravity backup already exists or is a link")
    for p in (legacy_bundle, versions_dir):
        if _is_link_or_junction(p) or (p.exists() and not p.is_dir()):
            raise ValueError(f"Refusing redirected or invalid Antigravity bundle path: {p}")
    hooks, skills = config / "hooks.json", config / "skills.json"
    previous = {}
    for path in (hooks, skills):
        if _is_link_or_junction(path) or (path.exists() and path.resolve() != path):
            raise ValueError(f"Refusing redirected Antigravity setting: {path}")
        previous[path] = path.read_bytes() if path.exists() else None
    hook_groups, skill_manifest = (json.loads(previous[p]) if previous[p] is not None else {}
                                   for p in (hooks, skills))
    group_name = "harness-v2-repo-root"
    if not isinstance(hook_groups, dict) or not isinstance(skill_manifest, dict):
        raise ValueError("Antigravity settings are invalid")
    entries = skill_manifest.setdefault("entries", [])
    if not isinstance(entries, list):
        raise ValueError("Antigravity skills.json entries must be an array")

    managed_roots = [legacy_bundle, versions_dir]
    old_skill_paths = {posix(legacy_bundle / "skills")}
    if versions_dir.is_dir():
        for v in versions_dir.iterdir():
            if v.is_dir() and not _is_link_or_junction(v):
                old_skill_paths.add(posix(v / "skills"))
    managed_entries = [entry for entry in entries if isinstance(entry, dict) and entry.get("path") in old_skill_paths]
    updating = group_name in hook_groups or legacy_bundle.exists() or bool(managed_entries)
    if updating:
        if group_name not in hook_groups or len(managed_entries) != 1:
            raise ValueError("Antigravity Harness registration is partial or not safely identifiable")
        if not _antigravity_group_owned(hook_groups[group_name], managed_roots):
            raise ValueError("Existing Antigravity hook group does not point to the managed Harness bundle")

    version_dir = versions_dir / f"v-{int(time.time())}-{os.getpid()}"
    new_skill_path = posix(version_dir / "skills")
    entries[:] = [entry for entry in entries if not (isinstance(entry, dict) and entry.get("path") in old_skill_paths)]
    entries.append({"path": new_skill_path})
    hook_groups[group_name] = antigravity_hook_group(version_dir, python, root)

    backup.mkdir(parents=True)
    for path, before in previous.items():
        if before is not None:
            (backup / path.name).write_bytes(before)
    (backup / "manifest.json").write_text(json.dumps({
        "config": posix(config), "bundle": posix(version_dir),
        "previously_absent": [path.name for path, before in previous.items() if before is None],
        "updated_existing_install": updating,
    }, indent=2) + "\n", encoding="utf-8")

    config.mkdir(parents=True, exist_ok=True)
    versions_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".harness-antigravity-", dir=config) as temp:
        staging = Path(temp)
        staged = staging / "bundle"
        shutil.copytree(SRC / "skills", staged / "skills")
        shutil.copy2(SRC / "rules" / "CORE.md", staged / "CORE.md")
        for name in ANTIGRAVITY_MODULES:
            shutil.copy2(SRC / "hooks" / name, staged / name)
        # Publish the complete new versioned runtime while the previous runtime remains active on disk.
        publish_antigravity_tree(staged, version_dir)
        updates = {skills: skill_manifest, hooks: hook_groups}  # Activate hooks last.
        for path, data in updates.items():
            (staging / path.name).write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                                            encoding="utf-8", newline="\n")
        for path, before in previous.items():
            if _is_link_or_junction(path) or (path.read_bytes() if path.exists() else None) != before:
                shutil.rmtree(version_dir, ignore_errors=True)
                raise ValueError(f"Antigravity setting changed during installation: {path}")
        written = {}
        try:
            for path in updates:
                candidate = staging / path.name
                expected = candidate.read_bytes()
                candidate.replace(path)
                written[path] = expected
        except (OSError, ValueError) as install_error:
            try:
                for path, expected in written.items():
                    if _is_link_or_junction(path) or path.read_bytes() != expected:
                        raise OSError(f"Antigravity setting changed during rollback: {path}")
                    before = previous[path]
                    if before is None:
                        path.unlink()
                    else:
                        rollback = staging / (path.name + ".restore")
                        rollback.write_bytes(before)
                        rollback.replace(path)
                shutil.rmtree(version_dir, ignore_errors=True)
            except OSError as rollback_error:
                raise OSError(f"{install_error}; rollback incomplete: {rollback_error}; snapshot: {backup}") from install_error
            raise
    # Previous runtimes (legacy_bundle and prior versioned directories) are retained on disk so active
    # client sessions and backup rollbacks never lose referenced handlers.
    print(f"Antigravity Harness configured for {root}; runtime: {version_dir}; settings snapshot: {backup}")


def _shipped_by_harness(rel: str, content: bytes) -> bool:
    """True only when this repository's history holds the same content at harness/<rel>. The manifest and its hash are
    editable by anyone, so they do not prove who owns a file. Without that proof the file stays."""
    top = SRC.parent
    try:
        log = subprocess.run(["git", "-C", str(top), "log", "--all", "--format=", "--raw", "--no-abbrev", "--no-renames", "--",
                              f":(literal){SRC.name}/{rel}"], capture_output=True, text=True, encoding="utf-8", timeout=60)
        if log.returncode != 0:
            return False
        blobs = {b for line in log.stdout.splitlines() if line.startswith(":") for b in line.split()[2:4]} - {"0" * 40}
        for blob in blobs:
            shown = subprocess.run(["git", "-C", str(top), "cat-file", "blob", blob], capture_output=True, timeout=60)
            if shown.returncode == 0 and shown.stdout.replace(b"\r\n", b"\n") == content.replace(b"\r\n", b"\n"):
                return True
    except (OSError, subprocess.SubprocessError):
        pass
    return False


def emit_cline(home: Path, core: str, backup: Path | None = None) -> None:
    """Install or refresh Harness-owned Cline files; snapshot differing/stale files before replacement."""
    import hashlib
    _validate_no_redirect(home, "Cline home")
    if home.exists() and home.resolve() != home:
        raise ValueError(f"Cline home is redirected: {home}")
    home.mkdir(parents=True, exist_ok=True)
    if backup is not None and (backup.exists() or _is_link_or_junction(backup)):
        raise ValueError(f"Cline backup already exists: {backup}")
    payload = {"rules/harness-v2.md": core.encode("utf-8")}
    skills = SRC / "skills"
    for source in sorted(skills.rglob("*")):
        if source.is_file() and "__pycache__" not in source.parts and source.suffix != ".pyc":
            payload[(Path("skills") / source.relative_to(skills)).as_posix()] = source.read_bytes()
    managed_manifest = home / ".harness-managed.json"
    prev_hashes: dict[str, str] = {}
    if managed_manifest.exists():
        if _is_link_or_junction(managed_manifest) or not managed_manifest.is_file():
            raise ValueError(f"Cline managed manifest is invalid: {managed_manifest}")
        prev_data = json.loads(managed_manifest.read_text(encoding="utf-8"))
        if isinstance(prev_data, dict) and isinstance(prev_data.get("files"), dict):
            prev_hashes = {str(k): str(v) for k, v in prev_data["files"].items()}
    stale_rel = sorted(set(prev_hashes.keys()) - set(payload.keys()))
    for rel in stale_rel:  # the manifest may only name files in the folders this installer writes (B115)
        parts = rel.split("/")
        if parts[0] not in ("rules", "skills") or len(parts) < 2 or any(p in ("", ".", "..") for p in parts) \
                or "\\" in rel or ":" in rel:
            raise ValueError(f"Cline managed manifest names a file outside the managed folders: {rel}")
    file_hashes = {k: hashlib.sha256(v).hexdigest() for k, v in payload.items()}
    for rel in stale_rel:  # a stale file that is not proven to be ours stays, and stays listed so a later run checks it again
        target = home / rel
        _validate_no_redirect(target, "Cline stale target")
        if target.is_file():
            data = target.read_bytes()
            if hashlib.sha256(data).hexdigest() == prev_hashes[rel] and not _shipped_by_harness(rel, data):
                file_hashes[rel] = prev_hashes[rel]
                print(f"kept (not proven to be a Harness file): {target}")
    payload[".harness-managed.json"] = (json.dumps({"files": file_hashes}, indent=2) + "\n").encode("utf-8")

    pending: dict[Path, bytes] = {}
    previous: dict[Path, bytes | None] = {}
    removals: dict[Path, bytes] = {}
    for name, content in payload.items():
        target = home / name
        _validate_no_redirect(target, "Cline target")
        if target.resolve() != target:
            raise ValueError(f"Cline path must not be redirected: {target}")
        if target.is_file() and target.read_bytes() == content:
            continue
        if target.exists() and not target.is_file():
            raise ValueError(f"Cline target is not a regular file: {target}")
        if any(parent.exists() and not parent.is_dir() for parent in target.parents):
            raise ValueError(f"Cline target parent is not a directory: {target}")
        before = target.read_bytes() if target.exists() else None
        if before is not None and backup is None:
            raise ValueError(f"Cline installation would replace existing content; pass --backup <new-folder>: {target}")
        pending[target] = content
        previous[target] = before
    for rel in stale_rel:
        target = home / rel
        _validate_no_redirect(target, "Cline stale target")
        if target.is_file():
            current_bytes = target.read_bytes()
            # Only remove stale files whose content still matches the installer's recorded fingerprint.
            if hashlib.sha256(current_bytes).hexdigest() != prev_hashes.get(rel):
                continue
            if rel in file_hashes:
                continue
            if backup is None:
                raise ValueError(f"Cline refresh would remove stale managed file; pass --backup <new-folder>: {target}")
            removals[target] = current_bytes

    if backup is not None:
        backup.parent.mkdir(parents=True, exist_ok=True)
        backup.mkdir()
        for target, before in {**{k: v for k, v in previous.items() if v is not None}, **removals}.items():
            rel = target.relative_to(home)
            saved = backup / rel
            saved.parent.mkdir(parents=True, exist_ok=True)
            saved.write_bytes(before)
        (backup / "manifest.json").write_text(json.dumps({
            "home": str(home),
            "replaced": [p.relative_to(home).as_posix() for p, value in previous.items() if value is not None],
            "created": [p.relative_to(home).as_posix() for p, value in previous.items() if value is None],
            "removed": [p.relative_to(home).as_posix() for p in removals],
        }, indent=2) + "\n", encoding="utf-8")

    written: dict[Path, bytes] = {}
    removed: dict[Path, bytes] = {}

    def write_file(target: Path, content: bytes) -> None:
        _validate_no_redirect(target, "Cline target")
        target.parent.mkdir(parents=True, exist_ok=True)
        if _is_link_or_junction(target) or (target.read_bytes() if target.exists() else None) != previous[target]:
            raise OSError(f"Cline target changed during install: {target}")
        fd, temp_name = tempfile.mkstemp(prefix=f".{target.name}.harness-", suffix=".tmp",
                                         dir=target.parent)
        temp = Path(temp_name)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(content)
            os.replace(temp, target)
        except BaseException:
            temp.unlink(missing_ok=True)
            raise
        written[target] = content

    try:
        for target, content in pending.items():
            if target != managed_manifest:
                write_file(target, content)
        for target, before in removals.items():
            _validate_no_redirect(target, "Cline stale target")
            if _is_link_or_junction(target) or (target.read_bytes() if target.exists() else None) != before:
                raise OSError(f"Cline stale target changed during install: {target}")
            target.unlink()
            removed[target] = before
        # The manifest goes last: a crash before this leaves the old one, which still names every stale file.
        if managed_manifest in pending:
            write_file(managed_manifest, pending[managed_manifest])
    except (OSError, ValueError) as install_error:
        try:
            for target, content in written.items():
                _validate_no_redirect(target, "Cline rollback target")
                if _is_link_or_junction(target) or target.read_bytes() != content:
                    raise OSError(f"Cline target changed during rollback: {target}")
                before = previous[target]
                if before is None:
                    target.unlink()
                else:
                    fd, temp_name = tempfile.mkstemp(prefix=f".{target.name}.restore-", suffix=".tmp",
                                                     dir=target.parent)
                    temp = Path(temp_name)
                    try:
                        with os.fdopen(fd, "wb") as stream:
                            stream.write(before)
                        os.replace(temp, target)
                    except BaseException:
                        temp.unlink(missing_ok=True)
                        raise
            for target, before in removed.items():
                _validate_no_redirect(target, "Cline rollback removed target")
                if target.exists() or _is_link_or_junction(target):
                    raise OSError(f"Cline removed target was recreated independently: {target}")
                target.parent.mkdir(parents=True, exist_ok=True)
                fd, temp_name = tempfile.mkstemp(prefix=f".{target.name}.restore-", suffix=".tmp",
                                                 dir=target.parent)
                temp = Path(temp_name)
                try:
                    with os.fdopen(fd, "wb") as stream:
                        stream.write(before)
                    os.replace(temp, target)
                except BaseException:
                    temp.unlink(missing_ok=True)
                    raise
        except (OSError, ValueError) as rollback_error:
            raise OSError(f"{install_error}; rollback incomplete; snapshot: {backup}: {rollback_error}") from install_error
        raise


def build(python: str = "") -> int:
    python = python or sys.executable
    manifest = json.loads((SRC / "manifest.json").read_text(encoding="utf-8"))
    errs = check(manifest) + check_hooks()
    if errs:
        print("build stopped:\n  " + "\n  ".join(errs))
        return 1
    core = (SRC / "rules" / "CORE.md").read_text(encoding="utf-8")
    roster = "\n".join(f"- `{a['name']}` - {a['trigger']}" for a in manifest["agents"])
    # Claude Code layout (mirrors ~/.claude)
    c = OUT / "claude"
    if c.exists():
        shutil.rmtree(c, onexc=_rm_readonly)
    (c).mkdir(parents=True)
    (c / "CLAUDE.md").write_text(core, encoding="utf-8", newline="\n")
    copytree(SRC / "agents", c / "agents")
    copytree(SRC / "skills", c / "skills")
    copytree(SRC / "commands", c / "commands")
    # Codex layout (mirrors ~/.codex): agents are Codex TOML files built from the same sources
    x = OUT / "codex"
    if x.exists():
        shutil.rmtree(x, onexc=_rm_readonly)
    x.mkdir(parents=True)
    agents_md = core + "\n## Agent roster (Codex agents in `agents/*.toml`)\n" + roster + "\n"
    (x / "AGENTS.md").write_text(agents_md, encoding="utf-8", newline="\n")
    (x / "agents").mkdir()
    for a in manifest["agents"]:
        name, text = codex_agent(SRC / "agents" / f"{a['name']}.md", f"harness/agents/{a['name']}.md")
        (x / "agents" / f"{name}.toml").write_text(text, encoding="utf-8", newline="\n")
    copytree(SRC / "skills", x / "skills")
    copytree(SRC / "commands", x / "prompts")
    home = Path.home()
    emit_hooks(manifest, c, "claude", home / ".claude", python)
    emit_hooks(manifest, x, "codex", home / ".codex", python)
    a = OUT / "antigravity"
    if a.resolve() != a:
        raise ValueError(f"Antigravity build output must not be redirected: {a}")
    if a.exists():
        shutil.rmtree(a, onexc=_rm_readonly)
    a.mkdir(parents=True)
    emit_antigravity(a, core, python)
    cline = OUT / "cline"
    if cline.resolve() != cline:
        raise ValueError(f"Cline build output must not be redirected: {cline}")
    if cline.exists():
        shutil.rmtree(cline, onexc=_rm_readonly)
    emit_cline(cline, core)
    n_a, n_s = len(manifest["agents"]), len(manifest["skills"])
    print(f"built out/claude and out/codex: {n_a} agents, {n_s} skills, {len(list((SRC / 'commands').glob('*.md')))} commands")
    print(f"built out/antigravity/.agents: rules, {n_s} skills, shell hook")
    print(f"built out/cline: rules and {n_s} skills")
    return 0


TOOL_FILES = ("ledger.py", "route.py", "report_documents.py", "report.py", "worktree_gc.py", "plan_ledger.py", "workflow_guard.py", "lessons.py", "usage.py",
              "ledger_sync.py", "plan_import_master_md.py", "plan_import_ledger_md.py")  # the last three: the pre-commit ledger sync (S24)
LESSON_MODULES = ("_lessons.py", "_agentio.py", "secret_policy.py")  # harness/hooks/* -> <project>/.harness-tools/
REPORT_ASSETS = ("report.css", "filter.js", "copy.js")  # harness/report/* -> <project>/.harness-tools/report/
HOOKS = ("pre-commit", "post-commit", "pre-push", "post-merge")


def _git(target: Path, *args) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(target), *args], capture_output=True, text=True, encoding="utf-8", errors="replace")


def install_project(target: Path, force: bool = False) -> int:
    r = _git(target, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if r.returncode != 0:
        print(f"{target} is not a git repository: {r.stderr.strip()}")
        return 1
    common = Path(r.stdout.strip())
    main = common.parent if common.name == ".git" else common  # tools live in the main checkout
    missing = [p for p in [*(ROOT / "tools" / f for f in TOOL_FILES), *(SRC / "hooks" / h for h in LESSON_MODULES), *(ROOT / "tools" / "githooks" / h for h in HOOKS),
                           SRC / "routing.json", SRC / "manifest.json",
                           *(SRC / "report" / a for a in REPORT_ASSETS)] if not p.exists()]
    if missing:
        print("install stopped, sources missing: " + ", ".join(map(str, missing)))
        return 1
    hooks_dir = (main / ".harness-tools" / "githooks").as_posix()
    cur = _git(main, "config", "--get", "core.hooksPath").stdout.strip()
    if cur and cur != hooks_dir and not force:
        print(f"install stopped: core.hooksPath is already {cur!r}; re-run with --force to replace it")
        return 1
    if not cur and any((common / "hooks" / h).exists() for h in HOOKS) and not force:
        print(f"install stopped: {common / 'hooks'} has its own hooks; re-run with --force to switch to the harness hooks")
        return 1
    tools = main / ".harness-tools"
    doc_tool = tools / "report_documents.py"
    src_doc_tool = ROOT / "tools" / "report_documents.py"
    if any(p.is_symlink() or getattr(p, "is_junction", lambda: False)()
           for p in (doc_tool, tools, main)) or (doc_tool.exists() and not doc_tool.is_file()):
        print(f"install stopped: unsafe report_documents.py destination {doc_tool}")
        return 1
    if doc_tool.exists() and doc_tool.read_bytes() != src_doc_tool.read_bytes():
        print(f"install stopped: refusing to replace unowned report_documents.py {doc_tool}")
        return 1
    (tools / "harness").mkdir(parents=True, exist_ok=True)
    for f in TOOL_FILES:
        shutil.copy2(ROOT / "tools" / f, tools / f)
    for m in LESSON_MODULES:  # lessons.py imports these from its own folder
        shutil.copy2(SRC / "hooks" / m, tools / m)
    (tools / "report").mkdir(parents=True, exist_ok=True)
    for a in REPORT_ASSETS:
        shutil.copy2(SRC / "report" / a, tools / "report" / a)
    shutil.copy2(SRC / "routing.json", tools / "harness" / "routing.json")
    shutil.copy2(SRC / "manifest.json", tools / "harness" / "manifest.json")
    copytree(ROOT / "tools" / "githooks", tools / "githooks")
    for h in HOOKS:
        os.chmod(tools / "githooks" / h, 0o755)
    ledger_file = main / ".harness" / "ledger.json"
    if not ledger_file.exists() and not (main / "PROJECT_PLAN.md").is_file():  # plan-based project: the plan is the source
        ledger_file.parent.mkdir(parents=True, exist_ok=True)
        ledger_file.write_text(json.dumps({"version": 1, "project": main.name, "sprints": [], "approval": None, "events": []},
                                          indent=1) + "\n", encoding="utf-8", newline="\n")
    # absolute path: works from every worktree even though .harness-tools is not committed
    r = _git(main, "config", "core.hooksPath", hooks_dir)
    if r.returncode != 0:
        print(f"install failed: git config core.hooksPath: {r.stderr.strip()}")
        return 1
    got = _git(main, "config", "--get", "core.hooksPath").stdout.strip()
    absent = [h for h in HOOKS if not (Path(got) / h).exists()]
    if got != hooks_dir or absent:
        print(f"install failed: hooksPath={got!r}, missing hooks: {absent}")
        return 1
    print(f"installed into {main}: .harness-tools/ ({len(TOOL_FILES)} tools), hooksPath={got}, ledger {ledger_file}")
    print("add `.harness-tools/` and `.harness/` to the project's .gitignore if they should stay untracked")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--install-project", type=Path)
    ap.add_argument("--force", action="store_true", help="with --install-project: replace an existing hooks setup")
    ap.add_argument("--check", action="store_true", help="only validate the source")
    ap.add_argument("--codex-project", type=Path, help="write D/.codex/agents/*.toml from D/.claude/agents/*.md")
    ap.add_argument("--antigravity-project", type=Path, help="create .agents in an existing project directory")
    ap.add_argument("--antigravity-root", type=Path, help="configure Antigravity for a tree of projects")
    ap.add_argument("--cline-home", type=Path, help="install global rules and skills in Cline's home")
    ap.add_argument("--backup", type=Path, help="new snapshot directory for --codex-project, --antigravity-root, or Cline updates")
    ap.add_argument("--python", default="", help="interpreter written into the hook configs (default: this one)")
    a = ap.parse_args(argv)
    modes = (a.codex_project, a.antigravity_project, a.antigravity_root, a.cline_home, a.install_project, a.check)
    if sum(map(bool, modes)) > 1:
        ap.error("select only one build, export or installation mode")
    if a.backup and not (a.codex_project or a.antigravity_root or a.cline_home):
        ap.error("--backup is only used with --codex-project, --antigravity-root, or --cline-home")
    if a.force and not a.install_project:
        ap.error("--force is only used with --install-project")
    if a.codex_project:
        if not a.backup:
            ap.error("--codex-project needs --backup")
        return codex_project(a.codex_project.resolve(), a.backup.resolve())
    if a.check:
        errs = check(json.loads((SRC / "manifest.json").read_text(encoding="utf-8"))) + check_hooks()
        print("\n".join(errs) or "source ok")
        return 1 if errs else 0
    if a.install_project:
        return install_project(a.install_project.resolve(), a.force)
    if a.cline_home:
        try:
            home = a.cline_home.absolute()
            core = (SRC / "rules" / "CORE.md").read_text(encoding="utf-8")
            emit_cline(home, core, a.backup.absolute() if a.backup else None)
        except (OSError, ValueError) as e:
            print(f"Cline installation stopped: {e}", file=sys.stderr)
            return 1
        print(f"Cline rules and skills installed in {home}")
        return 0
    if a.antigravity_root:
        if not a.backup:
            ap.error("--antigravity-root needs --backup")
        try:
            install_antigravity_root(a.antigravity_root.resolve(strict=True), a.backup.absolute(),
                                     a.python or sys.executable)
        except (OSError, ValueError) as e:
            print(f"Antigravity root installation stopped: {e}", file=sys.stderr)
            return 1
        return 0
    if a.antigravity_project:
        try:
            core = (SRC / "rules" / "CORE.md").read_text(encoding="utf-8")
            target = a.antigravity_project.resolve(strict=True)
            emit_antigravity(target, core, a.python or sys.executable)
        except (OSError, ValueError) as e:
            print(f"Antigravity export stopped: {e}", file=sys.stderr)
            return 1
        print(f"Antigravity workspace created in {target / '.agents'}")
        return 0
    return build(a.python)


if __name__ == "__main__":
    sys.exit(main())
