"""Functional tests for HK-STOP-2, criterion 1: the operator's rule "never stop until the current sprint is merged" is in
the shared rules and, word for word, in the rules of every built client.
HK-AGSTOP (B273, operator decision): Antigravity now ships a Stop check and every client's rule says so.
Run: python -I -X utf8 tests/test_hk_stop_rule.py   (HK_RULE_CORE=<file> reads another CORE.md, e.g. main's)"""
import importlib.util
import os
import shutil
import sys
from functools import lru_cache
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import hv2  # noqa: E402

CORE = Path(os.environ.get("HK_RULE_CORE") or hv2.SRC / "harness" / "rules" / "CORE.md")
RULE = "never stop working until the current sprint is merged"
CONDITIONS = (
    "operator 2027-01-01, every project and client",
    RULE + " into `main`/`master` by all the rules",
    "tests green, reviewer consensus, GPT-PM APPROVE at the exact outgoing HEAD, PR merged with `--match-head-commit`",
    "No status summary and no \"Выполнимых задач не осталось\" while a task, test, review, approval or merge of the sprint "
    "is open and not blocked",
    "Stop only for an operator-only item (with the verified error), on the operator's pause, or after the merge is confirmed",
)
# The operator's rule as it was delivered by HK-STOP (ca338a7), word for word; HK-AGSTOP only adds a sentence after it.
OPERATOR_WORDING = (
    '- Hard rule (operator 2027-01-01, every project and client): never stop working until the current sp'
    'rint is merged into `main`/`master` by all the rules (tests green, reviewer consensus, GPT-PM APPROV'
    'E at the exact outgoing HEAD, PR merged with `--match-head-commit`). Before the closing line read `l'
    'edger.py status` and your own message: an open item you name there is work to do now, or a backlog r'
    'ow, not a footnote. No status summary and no "Выполнимых задач не осталось" while a task, test, revi'
    'ew, approval or merge of the sprint is open and not blocked. Stop only for an operator-only item (wi'
    "th the verified error), on the operator's pause, or after the merge is confirmed. Waiting for your o"
    'wn running agent or job when no other step is left, or for an external service whose failure you che'
    'cked, is no such stop: name it in the closing line and go on when it answers.'
)
HOOK_SENTENCE = 'In Antigravity the Stop hook sends such a turn back to work after a plain "продолжай".'
CLIENT_RULES = ("claude/CLAUDE.md", "codex/AGENTS.md", "antigravity/.agents/rules/harness.md", "cline/rules/harness-v2.md")


def rule_of(text):
    """The one line that holds the rule."""
    lines = [line for line in text.splitlines() if RULE in line]
    assert len(lines) == 1, f"{len(lines)} lines with the rule"
    return lines[0]


@lru_cache(maxsize=None)
def built():
    src = hv2.copy_source("stop_rule")
    shutil.copyfile(CORE, src / "harness" / "rules" / "CORE.md")
    r = hv2.run([hv2.PY, "-I", str(src / "tools" / "build.py")], src)
    assert r.rc == 0, r.all
    return src


def test_core_holds_the_rule_with_its_conditions():
    rule = rule_of(CORE.read_text(encoding="utf-8"))
    missing = [c for c in CONDITIONS if c not in rule]
    assert not missing, missing


def test_every_client_holds_the_rule_word_for_word():
    rule = rule_of(CORE.read_text(encoding="utf-8"))
    out = built() / "out"
    missing = [rel for rel in CLIENT_RULES if rule not in (out / rel).read_text(encoding="utf-8").splitlines()]
    assert not missing, missing


def test_antigravity_rule_file_and_hook_folder():
    agents = built() / "out" / "antigravity" / ".agents"
    raw = (agents / "rules" / "harness.md").read_bytes()
    assert RULE in raw.decode("utf-8") and len(raw) < 24000, (len(raw), RULE in raw.decode("utf-8"))
    spec = importlib.util.spec_from_file_location("build_rule", built() / "tools" / "build.py")
    build = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(build)
    shipped = sorted(p.name for p in (agents / "harness-hooks").iterdir() if p.name != "__pycache__")
    assert shipped == sorted(build.ANTIGRAVITY_MODULES), shipped
    assert {"antigravity_stop.py", "closing_claim_gate.py"} <= set(shipped), shipped


def test_every_client_rule_says_the_stop_hook_of_antigravity():
    out = built() / "out"
    missing = [rel for rel in CLIENT_RULES
               if HOOK_SENTENCE not in rule_of((out / rel).read_text(encoding="utf-8"))]
    assert HOOK_SENTENCE in rule_of(CORE.read_text(encoding="utf-8")) and not missing, missing


def test_the_operators_wording_is_unchanged():
    assert rule_of(CORE.read_text(encoding="utf-8")) == OPERATOR_WORDING + " " + HOOK_SENTENCE


if __name__ == "__main__":
    sys.exit(hv2.run_all(globals()))
