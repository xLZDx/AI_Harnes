"""S49: rule 4 (R1) of the SOURCE gate harness/hooks/rules_gate.py.

Test agents may run NAMED test files; full suites are refused for everyone; lint, typecheck, verify and CI stay refused;
a build is not refused; the main session may run a plain `python <test script>`, another subagent may not.
The gate runs as a real PreToolUse subprocess.
"""
import importlib.util
import json
import sys
from pathlib import Path

_spec = importlib.util.spec_from_file_location("hv2", Path(__file__).resolve().parent / "hv2.py")
h = importlib.util.module_from_spec(_spec)
sys.modules["hv2"] = h
_spec.loader.exec_module(h)

GATE = h.SRC / "harness" / "hooks" / "rules_gate.py"
TEST_AGENTS = ("functional-test-reviewer", "tdd-guide", "e2e-runner")
OTHER = "code-reviewer"
MAIN = ""
EVERYONE = (*TEST_AGENTS, OTHER, MAIN)
CWD = h.fresh("s49_cwd")


def decide(command, agent):
    """Deny reason, or None when allowed. A hook crash is not an allow."""
    state = h.fresh("s49_state")
    payload = {"tool_name": "Bash", "cwd": str(CWD), "tool_input": {"command": command}, "agent_type": agent}
    r = h.run([h.PY, "-I", str(GATE)], CWD, {"HARNESS_HOOK_STATE": str(state), "PYTHONDONTWRITEBYTECODE": "1"},
              inp=json.dumps(payload))
    assert r.rc == 0, r.all
    log = state / "rules_gate" / "gate.log"
    assert not log.is_file() or "hook-error" not in log.read_text(encoding="utf-8"), log.read_text(encoding="utf-8")
    if not r.out.strip():
        return None
    return json.loads(r.out)["hookSpecificOutput"]["permissionDecisionReason"]


def check(commands, agents, needle):
    """needle None = must be allowed; otherwise denied with that text in the reason."""
    bad = []
    for command in commands:
        for agent in agents:
            reason = decide(command, agent)
            if (reason is not None) if needle is None else (not reason or needle not in reason):
                bad.append((agent or "main", command, needle, reason and reason[-220:]))
    assert not bad, bad


NAMED = ("pytest tests/test_a.py", "python -m pytest tests/test_a.py::test_one", "npx vitest run src/a.test.ts",
         "python -m unittest tests.test_a",
         "pytest tests/test_a.py::T::t", "deno test tests/a.test.ts", "node tests/test_a.mjs", "bun test tests/a.test.ts",
         "pytest -k x tests/test_a.py")
FULL = ("pytest", "pytest -q", "python -m pytest", "npm test", "npm run test", "pnpm test", "yarn test", "npx vitest",
        "vitest run", "jest", "python -m unittest", "python -m unittest discover")
SCRIPT = ("python -I tests/test_x.py", "python tests/functional_x.py")


def test_named_test_files_are_allowed_for_each_test_agent():
    check(NAMED, TEST_AGENTS, None)


def test_named_test_files_are_refused_for_main_session_and_other_subagent():
    check(NAMED, (MAIN, OTHER), "may be run only by")


def test_full_suites_are_refused_for_everyone():
    check(FULL, EVERYONE, "would run a whole test suite")


# review findings: a run that is not bounded to named test files is a whole suite, whoever asks
WIDENED = ("pytest tests/ tests/test_a.py", "pytest tests/test_a.py tests/", "python -m pytest tests/ tests/test_a.py",
           "pytest tests/test_*.py", "pytest tests/*.py tests/test_a.py", "pytest -k x", "pytest -k x tests/")
PACKAGE_SCRIPTS = ("npm test -- tests/a.test.ts", "npm run test -- tests/a.test.ts", "npm t -- tests/a.test.ts",
                   "yarn test:unit x.test.ts", "yarn test tests/a.test.ts", "pnpm test tests/a.test.ts",
                   "pnpm run test tests/a.test.ts", "npm run test:unit -- tests/a.test.ts", "bun run test tests/a.test.ts")
BARE_FILTER = ("npx vitest run a.test.ts", "vitest a.test.ts", "jest a.test.ts", "npx vitest run auth", "jest auth",
               "npx vitest run auth src/a.test.ts", "jest src/a.test.ts auth", "npx vitest run src/ src/a.test.ts")
MIXED = ("flutter test test/x_test.dart test/", "flutter test test/ test/x_test.dart",
         "go test ./... x_test.go", "go test x_test.go ./pkg", "playwright test tests/x.spec.ts tests/",
         "playwright test auth tests/x.spec.ts")
RUNTIME_DIR = ("node --test", "node --test tests/", "node --test tests/a.test.mjs tests/", "deno test", "deno test tests/",
               "deno test tests/a.test.ts tests/", "bun test", "bun test tests/", "bun test tests/a.test.ts tests/")
VERIFY_SCRIPTS = ("node scripts/verify_all.js", "tsx scripts/verify.ts", "deno run scripts/verify.ts")


def test_directory_or_glob_beside_a_file_is_a_whole_suite():
    check(WIDENED, EVERYONE, "would run a whole test suite")


def test_package_scripts_with_a_file_name_are_a_whole_suite():
    check(PACKAGE_SCRIPTS, EVERYONE, "would run a whole test suite")


def test_vitest_jest_filter_that_is_not_a_path_is_a_whole_suite():
    check(BARE_FILTER, EVERYONE, "would run a whole test suite")


def test_mixed_target_lists_for_flutter_go_playwright_are_a_whole_suite():
    check(MIXED, EVERYONE, "would run a whole test suite")


def test_runtime_test_runner_without_a_file_or_with_a_directory_is_a_whole_suite():
    check(RUNTIME_DIR, EVERYONE, "would run a whole test suite")


def test_javascript_and_typescript_verify_scripts_are_refused_for_everyone():
    check(VERIFY_SCRIPTS, EVERYONE, "is a verify script, which is prohibited")


def test_plain_python_test_script_is_allowed_for_main_session_and_test_agents():
    check(SCRIPT, (*TEST_AGENTS, MAIN), None)


def test_plain_python_test_script_is_refused_for_another_subagent():
    check(SCRIPT, (OTHER,), "only for the main session or a test agent")


def test_lint_typecheck_verify_and_ci_are_refused_for_everyone():
    check(("npm run lint", "eslint .", "ruff check ."), EVERYONE, "is lint, which is prohibited")
    check(("tsc --noEmit", "npm run typecheck", "mypy src"), EVERYONE, "is typecheck, which is prohibited")
    check(("npm run verify", "python scripts/verify_all.py"), EVERYONE, "is a verify script, which is prohibited")
    check(("gh workflow run ci.yml", "gh run rerun 5", "gh pr checks 12"), EVERYONE, "starts or reads CI")


def test_builds_are_not_refused():
    check(("npm run build", "vite build", "tsc -p tsconfig.json", "flutter build apk"), EVERYONE, None)


if __name__ == "__main__":
    raise SystemExit(h.run_all(globals()))
