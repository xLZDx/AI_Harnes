#!/usr/bin/env python3
"""PreToolUse gate for the Agent tool (Control Plane v3).

Policy (control-plane/model_policy.json): automatic agents run on the `sonnet` alias or an explicit
Sonnet id >= 5.5. Opus is never automatic: it needs per-run operator consent and no consent receipt
mechanism exists, so it fails closed. Haiku/Fable and anything else are denied. Agents marked
`deprecated: true` are not automatically runnable. Non-Agent tools are never touched.

Codex (operator rule 2026-11-11): subagents run only on the latest Luna model at medium effort. The `spawn_agent`
branch denies an explicit model or effort that differs, and an agent TOML that declares something else. The
required values of both clients come from model_tiers.json next to this file (build.py reads and ships it). The
version floor also applies to the 'sonnet' alias when ANTHROPIC_DEFAULT_SONNET_MODEL pins it to a versioned id. A
bad tiers file is reported and never lowers the last valid tiers. Any other tool_name passes.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import _agentio as agentio
except Exception:  # pragma: no cover - helper missing: behave as Claude
    agentio = None

HOME = Path(os.environ.get("CLAUDE_CONTROL_PLANE_HOME") or (Path.home() / ".claude"))
SONNET_ID = re.compile(r"^claude-sonnet-(\d+)-(\d+)(?:-\d{8})?$")
EFFORTS = {"low", "medium", "high", "xhigh"}
TIERS_VERSION = 1
SONNET_VERSIONS = (re.compile(r"sonnet-(\d{1,2})(?:[-.](\d{1,2})(?!\d))?(?!\d)"),
                   re.compile(r"claude-(\d)(?:[-.](\d))?-sonnet"))
TIERS_WARNING = ""  # set when model_tiers.json could not be used; shown with the decision


DEFAULT_TIERS = {"claude": {"model": "sonnet", "min_version": [5, 5], "effort": "medium"},
                 "codex": {"model": "gpt-6-luna", "effort": "medium"}}


def valid_tiers(data) -> dict:
    """The "agent" tier of a parsed model_tiers.json; the one validation for this gate and build.py. Raises
    ValueError unless the file version is known, Claude is Sonnet 5.5+, Codex is Luna 6+ and both efforts are exactly
    the default ones."""
    try:
        if type(data["version"]) is not int or data["version"] != TIERS_VERSION:
            raise ValueError(f"model_tiers.json: version {data['version']!r} is not supported")
        tier = data["tiers"]["agent"]
        claude, codex = tier["claude"], tier["codex"]
        floor = claude["min_version"]
        luna = re.fullmatch(r"gpt-(\d+)(?:\.\d+)?-luna", codex["model"])
        if (claude["model"] == DEFAULT_TIERS["claude"]["model"] and len(floor) == 2
                and all(type(n) is int for n in floor) and floor >= DEFAULT_TIERS["claude"]["min_version"]
                and luna and int(luna.group(1)) >= 6
                and all(tier[k]["effort"] == DEFAULT_TIERS[k]["effort"] for k in DEFAULT_TIERS)):
            return tier
    except (KeyError, TypeError) as exc:
        raise ValueError(f"model_tiers.json: wrong shape ({exc!r})") from exc
    raise ValueError("model_tiers.json: a model or effort is weaker than or differs from what the policy requires")


def _state_file(name: str) -> Path | None:
    """A state file of this installation (Claude and Codex each have their own hooks folder and tiers file)."""
    if agentio is None:
        return None
    install = hashlib.sha256(str(Path(__file__).resolve().parent).encode("utf-8", "replace")).hexdigest()[:16]
    return agentio.state_dir("agent_model_gate") / f"{install}-{name}"


def _last_valid_tiers() -> dict:
    try:
        saved = json.loads(_state_file("last_tiers.json").read_text(encoding="utf-8"))
        return valid_tiers({"version": TIERS_VERSION, "tiers": {"agent": saved}})  # never below the defaults
    except Exception:
        return DEFAULT_TIERS


def tiers() -> dict:
    """model_tiers.json next to this file. When it is missing, unreadable or invalid the last valid tiers seen here
    apply (else the strict defaults), raised to a higher Claude floor the bad file still states, and it is reported."""
    data = None
    try:
        path = Path(__file__).resolve().parent / "model_tiers.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        tier = valid_tiers(data)
    except Exception as exc:
        tier = json.loads(json.dumps(_last_valid_tiers()))
        try:
            floor = data["tiers"]["agent"]["claude"]["min_version"]
            if len(floor) == 2 and all(type(n) is int for n in floor) and floor > tier["claude"]["min_version"]:
                tier["claude"]["min_version"] = floor
        except (KeyError, TypeError):
            pass
        _report_bad_tiers(exc, tier)
        return tier
    try:
        if tier != _last_valid_tiers() or not _state_file("last_tiers.json").is_file():
            agentio.atomic_write_text(_state_file("last_tiers.json"), json.dumps(tier))
    except Exception:
        pass  # remembering is for a later bad file; it never changes this decision
    return tier


def _report_bad_tiers(exc: Exception, tier: dict) -> None:
    global TIERS_WARNING
    if TIERS_WARNING:
        return
    floor = ".".join(str(n) for n in tier["claude"]["min_version"])
    TIERS_WARNING = (f"agent_model_gate: model_tiers.json is unusable ({type(exc).__name__}); applying Sonnet {floor}+ "
                     f"and {tier['codex']['model']} from the last valid file or the defaults. Rebuild or repair it.")
    sys.stderr.write(TIERS_WARNING + "\n")
    try:
        with _state_file("tiers.log").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "warning": TIERS_WARNING}) + "\n")
    except Exception:
        pass


def pinned_sonnet() -> str:
    """The model id the 'sonnet' alias is pinned to, '' when nothing pins it."""
    env = os.environ.get("ANTHROPIC_DEFAULT_SONNET_MODEL")
    if env:
        return env
    try:
        s = json.loads((HOME / "settings.json").read_text(encoding="utf-8-sig"))
        return str((s.get("env") or {}).get("ANTHROPIC_DEFAULT_SONNET_MODEL") or "")
    except (OSError, ValueError, AttributeError):
        return ""


def model_ok(model: str) -> bool:
    m = (model or "").strip().lower()
    floor = tuple(tiers()["claude"]["min_version"])
    if m == "sonnet":
        # the alias has no version of its own; it can be judged only when something pins it to an id
        pinned = pinned_sonnet().strip().lower()
        hit = next((h for rx in SONNET_VERSIONS if (h := rx.search(pinned))), None)
        if hit:
            return (int(hit.group(1)), int(hit.group(2) or 0)) >= floor
        # an unjudged alias passes only at the built-in floor: a raised floor needs a version that can be read
        return (floor <= tuple(DEFAULT_TIERS["claude"]["min_version"])
                and not any(other in pinned for other in ("opus", "haiku", "fable")))
    hit = SONNET_ID.match(m)
    return bool(hit) and (int(hit.group(1)), int(hit.group(2))) >= floor


def floor_hint() -> str:
    """Empty at the built-in floor; above it the bare alias is refused, so say what makes it pass."""
    floor = tiers()["claude"]["min_version"]
    if tuple(floor) <= tuple(DEFAULT_TIERS["claude"]["min_version"]):
        return ""
    return (f" The required version is {floor[0]}.{floor[1]}: pin ANTHROPIC_DEFAULT_SONNET_MODEL to a versioned "
            "model id at or above it.")


def deny(reason: str) -> None:
    out = {"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}}
    if TIERS_WARNING:
        out["systemMessage"] = TIERS_WARNING
    sys.stdout.write(json.dumps(out, separators=(",", ":")))
    raise SystemExit(0)


def candidate_paths(name: str, cwd: Path):
    seen = set()
    roots = []
    env_root = os.environ.get("CLAUDE_PROJECT_DIR")
    if env_root:
        roots.append(Path(env_root))
    roots += [cwd, *cwd.parents]
    for root in roots:
        p = root / ".claude" / "agents" / f"{name}.md"
        key = str(p).lower()
        if key not in seen:
            seen.add(key)
            yield p
    yield HOME / "agents" / f"{name}.md"


def frontmatter(path: Path) -> dict:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        return {}
    m = re.match(r"---\r?\n(.*?)\r?\n---", text, re.S)
    out = {}
    for line in (m.group(1).splitlines() if m else []):
        kv = re.match(r"^([A-Za-z_][\w-]*):\s*([^\r\n]*)$", line)
        if kv:
            out[kv.group(1)] = re.sub(r"\s+#.*$", "", kv.group(2)).strip().strip("'\"")
    return out


def load_deprecation_rules() -> list:
    try:
        data = json.loads((HOME / "control-plane" / "deprecated_agents.json").read_text(encoding="utf-8-sig"))
        return [r for r in data.get("rules", []) if isinstance(r, dict)]
    except OSError:
        return []  # no rules file configured
    except ValueError:
        raise RuntimeError("deprecated_agents.json is malformed")  # surfaces as fail-closed for Agent calls


def effective_subagent_model() -> str:
    """Model that platform-level inheritance gives an agent that declares no model."""
    env = os.environ.get("CLAUDE_CODE_SUBAGENT_MODEL")
    if env:
        return env
    try:
        s = json.loads((HOME / "settings.json").read_text(encoding="utf-8-sig"))
        return str((s.get("env") or {}).get("CLAUDE_CODE_SUBAGENT_MODEL") or "")
    except (OSError, ValueError):
        return ""


def codex_policy() -> tuple[str, str]:
    """(model, effort) every Codex subagent must use."""
    codex = tiers()["codex"]
    return codex["model"], codex["effort"]


def codex_agent_toml(name: str, cwd: Path) -> Path | None:
    roots = [cwd, *cwd.parents]
    home = os.environ.get("CODEX_HOME") or str(Path.home() / ".codex")
    for p in [*(r / ".codex" / "agents" / f"{name}.toml" for r in roots), Path(home) / "agents" / f"{name}.toml"]:
        if name and p.is_file():
            return p
    return None


def decide_codex(data: dict) -> None:
    """Codex rule: subagents run on the latest Luna model at medium effort, nothing else."""
    model, effort = codex_policy()
    ti = data.get("tool_input")
    if ti is None:
        ti = {}
    if not isinstance(ti, dict):
        deny("Harness: spawn_agent tool_input is not an object; cannot establish the model; failing closed.")
    name = str(ti.get("agent_type") or "").strip()
    given_model = str(ti.get("model") or "").strip().lower()
    given_effort = str(ti.get("reasoning_effort") or ti.get("model_reasoning_effort") or ti.get("effort") or "").strip().lower()
    if given_model and given_model != model:
        deny(f"Harness: Codex subagents run on {model}; explicit model '{given_model}' is blocked for {name or '<unknown>'}.")
    if given_effort and given_effort != effort:
        deny(f"Harness: Codex subagents run at reasoning effort {effort}; '{given_effort}' is blocked for {name or '<unknown>'}.")
    toml_path = codex_agent_toml(name, Path(str(data.get("cwd") or os.getcwd())))
    if toml_path:
        try:
            import tomllib
            spec = tomllib.loads(toml_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, ImportError) as e:
            deny(f"Harness: cannot read the agent definition {toml_path} ({e}); failing closed.")
        m = str(spec.get("model") or "").lower()
        e = str(spec.get("model_reasoning_effort") or "").lower()
        if (m and m != model) or (e and e != effort):
            deny(f"Harness: Codex agent '{name}' ({toml_path}) declares model={m or '-'} effort={e or '-'}; "
                 f"required: {model} / {effort}. Regenerate it with tools/build.py --codex-project.")
    else:
        m = e = ""
    # the effective model and effort must be established: from the call, or from the agent definition.
    # Anything left open would be inherited from the parent session, which may run another model.
    if not (given_model or m) or not (given_effort or e):
        deny(f"Harness: cannot establish the model/effort of Codex subagent '{name or '<unknown>'}' (no explicit values, "
             f"no agent definition that declares them); it would inherit the parent model. Required: {model} / {effort}. "
             "Use an agent generated by tools/build.py or pass both explicitly; failing closed.")


def decide(data: dict) -> None:
    if data.get("tool_name") == "spawn_agent":
        decide_codex(data)
        return
    if data.get("tool_name") != "Agent":
        return
    ti = data.get("tool_input") or {}
    name = str(ti.get("subagent_type") or "").strip()
    explicit = str(ti.get("model") or "").strip().lower()
    label = name or "<unknown>"

    if explicit and not model_ok(explicit):
        deny(f"Control Plane v3: explicit model '{explicit}' is blocked for agent {label}. Automatic agents "
             "use the 'sonnet' alias (Sonnet 5.5+). Opus runs only after explicit operator consent for that "
             "run, only at effort=high, and never automatically; Haiku/Fable are not permitted." + floor_hint())

    cwd = Path(str(data.get("cwd") or os.getcwd()))
    resolved = next((p for p in candidate_paths(name, cwd) if name and p.is_file()), None)
    fm = frontmatter(resolved) if resolved else {}

    if fm.get("deprecated", "").lower() == "true":
        succ = fm.get("superseded_by") or "the canonical replacement"
        deny(f"Control Plane v3: agent '{name}' ({resolved}) is deprecated and not automatically runnable. "
             f"Use {succ}, or ask the operator for an explicit historical comparison.")

    where = (str(resolved or "") + "|" + str(cwd)).lower().replace("/", "\\")
    for rule in load_deprecation_rules():
        succ = (rule.get("agents") or {}).get(name)
        if succ and any(str(m).lower() in where for m in rule.get("path_markers", [])):
            deny(f"Control Plane v3: legacy agent '{name}' ({rule.get('project', 'project')}) is deprecated "
                 f"history and not automatically runnable. Use canonical '{succ}', or ask the operator for an "
                 "explicit historical comparison.")

    declared = fm.get("model", "")
    if declared and not model_ok(declared):
        deny(f"Control Plane v3: {name} resolves to model '{declared}' in {resolved}. Automatic agents must "
             "use 'sonnet' (Sonnet 5.5+). Opus needs explicit per-run operator consent and effort=high." + floor_hint())
    effort = fm.get("effort", "")
    if effort and effort not in EFFORTS:
        deny(f"Control Plane v3: {name} declares invalid effort '{effort}' in {resolved}.")

    if not declared and not explicit and not model_ok(effective_subagent_model()):
        deny(f"Control Plane v3: {label} declares no model and CLAUDE_CODE_SUBAGENT_MODEL is not a permitted "
             "Sonnet, so it would inherit the parent model (possibly Opus). Failing closed.")

    if name and resolved is None:
        sys.stderr.write(f"agent_model_gate: '{name}' has no definition under the project or ~/.claude/agents; "
                         "allowed as a built-in/plugin agent (it inherits the enforced Sonnet subagent model).\n")


def main() -> int:
    raw = sys.stdin.buffer.read()
    try:
        if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
            text = raw.decode("utf-16")
        elif b"\x00" in raw:
            text = raw.decode("utf-16-le")
        else:
            text = raw.decode("utf-8-sig")
        data = json.loads(text or "{}")
    except (UnicodeError, json.JSONDecodeError):
        sys.stderr.write("agent_model_gate: malformed hook JSON; failing closed\n")
        return 2
    if not isinstance(data, dict):
        sys.stderr.write("agent_model_gate: hook payload is not an object; failing closed\n")
        return 2
    try:
        decide(data)
    except SystemExit:
        raise
    except Exception as exc:  # unknown internal error on an Agent call must not silently allow
        if data.get("tool_name") in ("Agent", "spawn_agent"):
            sys.stderr.write(f"agent_model_gate: internal error {exc!r}; failing closed\n")
            return 2
    # S7-T6: the spawn was allowed; show which agent starts. Printing only, never changes the decision.
    shown = io.StringIO()
    with contextlib.redirect_stdout(shown):
        _announce(data)
    _emit_allowed(shown.getvalue())
    return 0


def _emit_allowed(shown: str) -> None:
    """The client reads one JSON object: the tiers warning joins the start line's systemMessage."""
    if TIERS_WARNING:
        try:
            out = json.loads(shown) if shown.strip() else {}
            out["systemMessage"] = "\n".join(t for t in (TIERS_WARNING, out.get("systemMessage")) if t)
            shown = json.dumps(out, ensure_ascii=False)
        except (ValueError, TypeError, AttributeError):
            pass
    sys.stdout.write(shown)


def _announce(data: dict) -> None:
    try:
        if data.get("tool_name") in ("Agent", "spawn_agent"):
            import agent_visibility
            codex = data.get("tool_name") == "spawn_agent"
            m, e = codex_policy() if codex else ("", "")
            agent_visibility.announce_start(data, "codex" if codex else "claude", m, e)
            try:
                import hook_metrics
                ti = data.get("tool_input") if isinstance(data.get("tool_input"), dict) else {}
                hook_metrics.record("agent_model_gate.py", "PreToolUse", "allow", "agent-start",
                                    session=str(data.get("session_id") or ""), client="codex" if codex else "claude",
                                    project=str(data.get("cwd") or ""),
                                    agent=str(ti.get("subagent_type") or ti.get("agent_type") or ""))
            except Exception:
                pass
    except Exception:
        pass


if __name__ == "__main__":
    raise SystemExit(main())
