"""HK-CONTEXT.2: smaller built rules files for the four clients, nothing lost, pointers to the moved sections."""
import importlib.util
import re
import sys
import tarfile
from pathlib import Path

_s = importlib.util.spec_from_file_location("hv2", Path(__file__).resolve().parent / "hv2.py")
h = importlib.util.module_from_spec(_s)
sys.modules["hv2"] = h
_s.loader.exec_module(h)

BASE = "eaba579"
# client -> (rules file, skills folder) inside the build output
LAYOUT = {"claude": ("claude/CLAUDE.md", "claude/skills"), "codex": ("codex/AGENTS.md", "codex/skills"),
          "antigravity": ("antigravity/.agents/rules/harness.md", "antigravity/.agents/skills"),
          "cline": ("cline/rules/harness-v2.md", "cline/skills")}
MOVED = {("harness-flow", "coder-report.md"): "Coder final reports use this format",
         ("harness-flow", "hung-agents.md"): "schedule a check within min(time left, 1800 s)",
         ("harness-flow", "test-stand.md"): "One entry point",
         ("html-report", "report-delivery.md"): "Every program report and each generated document copy"}
_CACHE = {}

# Base sentences the operator ordered replaced: only these may be missing, and only while every client's permanent rules
# file carries the replacement sentences paired with each.
_ONE_MODEL = ("Antigravity uses one model for everything, its main session, subagents and technical reviews: Helium at "
              "medium effort (for a subagent: `inherit` when the main session runs on it).")
_STEPS = ("It may step down to Hydrogen at medium effort for simple, mechanical work and step up to Neon at low effort "
          "for complex logic or when Helium failed at the task; say in one line why it left Helium.")
SUPERSEDED = {
    "Antigravity chooses models for its own agents as follows: Hydrogen at medium effort for typical code and UI, and "
    "Neon at low effort for complex logic.": (_ONE_MODEL, _STEPS),
    "Every Antigravity technical review uses Hydrogen at medium effort or Neon at low effort.": (_ONE_MODEL, _STEPS),
    "Claude Code and Codex record confirmed lifecycle events with native hooks; Antigravity records `invoke_subagent` "
    "requests as `unconfirmed` (per-child completion is not independently attested), and Cline's VS Code/JetBrains "
    "extensions have no Harness agent-lifecycle adapter.": (
        "Claude Code, Codex and Antigravity record confirmed starts and ends with their hooks (Antigravity only for a "
        "subagent spawned one per call with a defined agent type in `TypeName`), so tests and reviews run in any of the "
        "three count in the ledger.",
        "Cline's VS Code/JetBrains extensions have no Harness agent-lifecycle adapter."),
    "Do not use Antigravity or Cline sessions as verifiable tester/reviewer-run evidence in the ledger; run verifiable "
    "tests/reviews in Claude Code or Codex.": (
        "Do not use Cline sessions as verifiable tester/reviewer-run evidence in the ledger; run verifiable "
        "tests/reviews in one of the three.",),
    "Agent start/stop visibility depends on the client adapter: Claude Code uses its lifecycle hooks; Codex writes hook "
    "output to stderr, which is logged but NOT confirmed visible to the operator; Antigravity records subagent tool "
    "calls.": (
        "Agent start/stop visibility depends on the client adapter: Claude Code uses its lifecycle hooks; Codex writes "
        "hook output to stderr, which is logged but NOT confirmed visible to the operator; Antigravity records the start "
        "and the end of each subagent.",),
}


def built(which):
    """out/ of a build of the working tree ("new") or of the base commit ("base"), each in a temporary copy."""
    if which not in _CACHE:
        if which == "new":
            src = h.copy_source("ctx_new")
        else:
            root = h.fresh("ctx_base")
            tar, src = root / "base.tar", root / "src"
            r = h.git(h.SRC, "archive", "--format=tar", "-o", str(tar), BASE, "harness", "tools")
            assert r.rc == 0, r.all
            with tarfile.open(tar) as t:
                t.extractall(src, filter="data")
        r = h.run([h.PY, "-I", str(src / "tools" / "build.py")], src)
        assert r.rc == 0, r.all
        _CACHE[which] = src / "out"
    return _CACHE[which]


def base_core():
    r = h.git(h.SRC, "show", f"{BASE}:harness/rules/CORE.md")
    assert r.rc == 0, r.all
    return r.out


def flat(text):
    return " ".join(text.split())


def sentences(markdown):
    blocks, cur = [], []
    for line in markdown.splitlines():
        if not line.strip() or re.match(r"\s*(#|- |\d+\. )", line):
            blocks.append(" ".join(cur))
            cur = []
        cur.append(re.sub(r"^\s*(#+|-|\d+\.)\s+", "", line))
    blocks.append(" ".join(cur))
    return [s for b in blocks for s in re.split(r"(?<=[.!?])\s+", flat(b)) if s]


def read(client, rel):
    return (built("new") / rel).read_text(encoding="utf-8")


def not_superseded(wanted):
    """`wanted` without the SUPERSEDED sentences, after checking that each of them is a real base sentence, is gone from
    every client's rules file and has all its replacement sentences there."""
    base = sentences(base_core())
    for old, new in SUPERSEDED.items():
        assert old in base, ("not a base sentence", old)
        for client, (rules, _) in LAYOUT.items():
            have = sentences(read(client, rules))
            assert old not in have, (client, "superseded sentence is still there", old)
            missing = [s for s in new if s not in have]
            assert not missing, (client, "replacement missing", missing)
    return [s for s in wanted if s not in SUPERSEDED]


def test_each_built_rules_file_is_smaller_than_at_base():
    for client, (rules, _) in LAYOUT.items():
        new, old = (built("new") / rules).stat().st_size, (built("base") / rules).stat().st_size
        print(f"  {client}: {old} -> {new} bytes")
        assert new < old, (client, old, new)


def test_no_sentence_of_the_base_rules_is_lost_in_any_client():
    wanted = sentences(base_core())
    assert len(wanted) > 100, len(wanted)
    wanted = not_superseded(wanted)
    for client, (rules, skills) in LAYOUT.items():
        corpus = read(client, rules) + "\n\n" + "\n\n".join(read(client, f"{skills}/{s}/references/{f}")
                                                            for s, f in MOVED)
        have = flat(" ".join(sentences(corpus)))
        lost = [s for s in wanted if s not in have]
        assert not lost, (client, lost)


def test_every_moved_section_is_built_and_the_rules_file_says_when_to_read_it():
    for client, (rules, skills) in LAYOUT.items():
        text = read(client, rules)
        for (skill, name), content in MOVED.items():
            ref = built("new") / skills / skill / "references" / name
            assert ref.is_file() and content in flat(ref.read_text(encoding="utf-8")), (client, ref)
            assert content not in flat(text), (client, "still in the permanent file", content)
            bullets = [flat(b) for b in re.split(r"\n(?=- |## |\n)", text) if f"references/{name}" in b]
            assert len(bullets) == 1, (client, name, bullets)
            assert f"`{skill}`" in bullets[0] and re.search(r"\b[Bb]efore\b", bullets[0]), (client, bullets[0])


def _section(markdown, title):
    m = re.search(rf"^## {title}[^\n]*\n(.*?)(?=^## |\Z)", markdown, re.M | re.S)
    assert m, title
    return m.group(1)


def test_safety_delivery_and_ban_sentences_stay_in_the_permanent_file():
    old = base_core()
    delivery = "\n".join(b for b in re.split(r"\n(?=- )", _section(old, "Review and delivery"))
                         if not b.lstrip().startswith(("- Every program report and each", "- The pre-commit hook regenerates")))
    ban = re.compile(r"\b(never|do not|don't|must not|prohibited|forbidden)\b", re.I)
    moved_descriptions = ("it never blocks a commit and the report is not reviewed",)  # report behaviour, not a ban
    wanted = sentences(_section(old, "Safety")) + sentences(delivery)
    wanted += [s for s in sentences(old) if ban.search(s) and not any(d in s for d in moved_descriptions)]
    wanted = not_superseded(wanted)
    for client, (rules, _) in LAYOUT.items():
        have = flat(" ".join(sentences(read(client, rules))))
        lost = [s for s in dict.fromkeys(wanted) if s not in have]
        assert not lost, (client, lost)


if __name__ == "__main__":
    sys.exit(h.run_all(globals()))
