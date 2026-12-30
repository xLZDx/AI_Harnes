"""Shared fixtures of the HK-TOKENS tests: a fake Claude Code config folder with session logs, and ledger helpers."""
import importlib.util
import json
import sys
from pathlib import Path

if "hv2" in sys.modules:
    h = sys.modules["hv2"]
else:
    _s = importlib.util.spec_from_file_location("hv2", Path(__file__).resolve().parent / "hv2.py")
    h = importlib.util.module_from_spec(_s)
    sys.modules["hv2"] = h
    _s.loader.exec_module(h)

SECRET = "ZZ-SECRET-MESSAGE-TEXT-ZZ"  # put into every place of a log that holds text; it must never come out


def at(hh_mm_ss):
    return f"2026-01-01T{hh_mm_ss}+00:00"


def row(mid, when, i=0, o=0, cw=0, cr=0, model="m-main", rid=None, **extra):
    """One assistant log line in the shape Claude Code writes."""
    return {"type": "assistant", "timestamp": at(when), "requestId": rid or "req-" + mid,
            "message": {"id": mid, "model": model, "role": "assistant",
                        "content": [{"type": "text", "text": SECRET}],
                        "usage": {"input_tokens": i, "output_tokens": o, "cache_creation_input_tokens": cw,
                                  "cache_read_input_tokens": cr}}, **extra}


def user(when):
    return {"type": "user", "timestamp": at(when), "message": {"role": "user", "content": SECRET}}


def jsonl(path, lines):
    """`lines`: dicts, or str for a raw (corrupt) line."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join((x if isinstance(x, str) else json.dumps(x)) + "\n" for x in lines),
                    encoding="utf-8", newline="\n")
    return path


class Cfg:
    def __init__(self):
        self.dir = h.fresh("hkcfg")
        self.project = self.dir / "projects" / "D--some-project"
        self.project.mkdir(parents=True)

    def env(self, **more):
        return {"CLAUDE_CONFIG_DIR": str(self.dir), **more}

    def main(self, sid, lines):
        return jsonl(self.project / f"{sid}.jsonl", lines)

    def sub(self, sid, name, lines, role=None):
        path = jsonl(self.project / sid / "subagents" / f"agent-{name}.jsonl", lines)
        if role:
            path.with_suffix(".meta.json").write_text(json.dumps({"agentType": role, "description": SECRET}),
                                                      encoding="utf-8")
        return path


def mk_ledger(name, events, tasks=2):
    """A repository with a ledger of `tasks` tasks in sprint S1 whose events are replaced by the given ones."""
    r = h.mk_repo(name)
    h.setup_tasks(r, tasks, run=h.ledger_in)
    d = h.load_ledger(r)
    d["events"] = events
    save(r, d)
    return r


def save(r, d):
    (r / ".harness" / "ledger.json").write_text(json.dumps(d), encoding="utf-8")


def start(task, when, sid):
    return {"at": at(when), "kind": "start", "task": task, "session": sid, "client": "claude-code"}


def tok(i, o, cw, cr):
    return {"input": i, "output": o, "cache_write": cw, "cache_read": cr}
