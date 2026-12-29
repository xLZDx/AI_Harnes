"""Text contracts for the one GPT-PM review per sprint (operator 2026-12-29)."""
import importlib.util
import re
import sys
from pathlib import Path

_s = importlib.util.spec_from_file_location("hv2", Path(__file__).resolve().parent / "hv2.py")
h = importlib.util.module_from_spec(_s)
sys.modules["hv2"] = h
_s.loader.exec_module(h)

FILES = ["harness/commands/ship.md", "harness/skills/harness-flow/SKILL.md", "harness/skills/gpt-pm-gate/SKILL.md"]


def _text(rel):
    return (h.SRC / rel).read_text(encoding="utf-8")


def test_next_does_not_send_task_commits_to_gpt_pm():
    text = _text("harness/commands/next.md")
    assert re.search(r"do not send the commit to GPT-PM", text, re.I)
    assert re.search(r"once per sprint", text, re.I)
    assert not re.search(r"per-commit path|every resulting commit", text, re.I)
    assert "gpt-pm-gate" in text


def test_procedures_define_the_one_sprint_review_scope():
    gate = _text("harness/skills/gpt-pm-gate/SKILL.md")
    assert "HARNESS_REVIEW_SCOPE: SPRINT <sprint-id>" in gate
    assert "HARNESS_REVIEW_SCOPE: COMMIT" not in gate
    assert "approve --target <main-or-master> --sprint" in gate
    assert re.search(r"distinct correlated", gate, re.I)

    for rel in FILES:
        text = _text(rel)
        assert re.search(r"no GPT-PM review of (?:its|their) own", text, re.I), rel
        assert re.search(r"full[- ]sprint", text, re.I), rel
    for rel in ("harness/commands/ship.md", "harness/skills/harness-flow/SKILL.md"):
        text = _text(rel)
        assert re.search(r"only after (that )?APPROVE|never push without (the real )?APPROVE", text, re.I), rel
        assert re.search(r"push", text, re.I), rel


def test_intermediate_tasks_continue_without_push():
    ship = _text("harness/commands/ship.md")
    flow = _text("harness/skills/harness-flow/SKILL.md")
    assert re.search(r"intermediate task goes to `/next` without a review and without a push", ship, re.I)
    assert not re.search(r"internal review is recorded", ship, re.I)  # one review round, at the final task
    assert re.search(r"intermediate tasks?.{0,100}/next.{0,30}without a push", flow, re.I | re.S)


def test_both_rule_files_hold_the_same_rule_about_editing_existing_tests():
    rules = []
    for rel in ("harness/rules/CORE.md", ".agents/rules/harness.md"):
        found = re.search(r"^\d+\. Existing tests under `tests/`.*?(?=^\d+\. |^## )", _text(rel), re.M | re.S)
        assert found, rel
        rules.append(" ".join(found.group(0).split()))
    assert rules[0] == rules[1], rules
    ban = re.search(r"Never ([^.:]*?) a test only to (?:make a build pass|get green)", rules[0])
    assert ban, rules[0]
    for verb in ("weaken", "delete", "skip", "disable"):
        assert verb in ban.group(1), (verb, rules[0])


if __name__ == "__main__":
    sys.exit(h.run_all(globals()))
