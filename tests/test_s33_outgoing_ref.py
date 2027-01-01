"""S33 behavioral checks through the real shell-hook subprocess and Git refs."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GATE = ROOT / "harness" / "hooks" / "rules_gate.py"
LEDGER_SOURCE = ROOT / "tools" / "ledger.py"
RID = "11111111-2222-4333-8444-555555555555"


def git(*args, cwd, check=True):
    p = subprocess.run(["git", *map(str, args)], cwd=cwd, text=True, capture_output=True)
    if check and p.returncode:
        raise AssertionError(f"git {' '.join(map(str, args))}: {p.stderr}")
    return p


class Fixture:
    def __init__(self, tmp):
        self.tmp = Path(tmp)
        self.remote = self.tmp / "remote.git"
        self.repo = self.tmp / "repo"
        git("init", "--bare", "--initial-branch=main", self.remote, cwd=self.tmp)
        git("init", "--initial-branch=main", self.repo, cwd=self.tmp)
        git("config", "user.email", "test@example.invalid", cwd=self.repo)
        git("config", "user.name", "S33 test", cwd=self.repo)
        self.commit("base")
        git("remote", "add", "origin", self.remote.as_uri(), cwd=self.repo)
        git("push", "origin", "main", cwd=self.repo)
        git("branch", "master", cwd=self.repo)
        git("push", "origin", "main:master", cwd=self.repo)
        # The gate accepts only a literal URL that is the single push URL of one configured remote.
        self.url = self.remote.resolve().as_uri()
        git("remote", "set-url", "origin", self.url, cwd=self.repo)
        self.make_harness()

    def push(self, sha, branch="main"):
        return f"git push --no-follow-tags --recurse-submodules=no {self.url} {sha}:refs/heads/{branch}"

    def commit(self, message):
        (self.repo / "file.txt").write_text(message, encoding="utf-8")
        git("add", "file.txt", cwd=self.repo)
        git("commit", "-m", message, cwd=self.repo)
        return git("rev-parse", "HEAD", cwd=self.repo).stdout.strip()

    def make_harness(self):
        (self.repo / ".harness-tools").mkdir()
        shutil.copy2(LEDGER_SOURCE, self.repo / ".harness-tools" / "ledger.py")
        (self.repo / ".harness").mkdir()
        # Temporary PM Bridge root: project registry and message log, never the real one.
        self.pm = self.tmp / "pm"
        (self.pm / "config").mkdir(parents=True)
        (self.pm / "state").mkdir()
        common = git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=self.repo).stdout.strip()
        (self.pm / "config" / "projects.json").write_text(json.dumps(
            {"projects": [{"projectId": "s33-fixture", "repoRoots": [str(Path(common).parent)]}]}), encoding="utf-8")
        self.messages = self.pm / "state" / "messages.jsonl"
        self.messages.write_text("", encoding="utf-8")
        self.ledger_path = self.repo / ".harness" / "ledger.json"

    def journal(self, sha, verdict="APPROVE", reply_id="reply-1", project="s33-fixture", extra="", sprint=None):
        request = f"Review request\nHEAD: {sha}"
        if sprint:
            tip = git("ls-remote", self.url, "refs/heads/main", cwd=self.repo).stdout.split()[0]
            base = git("merge-base", sha, tip, cwd=self.repo).stdout.strip()
            request += f"\nHARNESS_REVIEW_SCOPE: SPRINT {sprint}\nBASE: {base}\nTARGET: {tip}"
        records = [
            {"direction": "outbound", "reviewRequestId": RID, "project": project, "text": request},
            {"direction": "inbound", "reviewRequestId": RID, "project": project,
             "correlated": True, "replyId": reply_id, "text": f"{verdict}\nHEAD: {sha}{extra}"},
        ]
        self.messages.write_text("".join(json.dumps(x) + "\n" for x in records), encoding="utf-8")

    def ledger(self, sha, sprints=None, **approval_changes):
        approval = {"head": sha, "request_id": RID, "reply_id": "reply-1"}
        approval.update(approval_changes)
        data = {"project": "s33-fixture", "approval": approval, "sprints": sprints or []}
        self.ledger_path.write_text(json.dumps(data), encoding="utf-8")
        return data

    def hook(self, command, cwd=None):
        payload = {"tool_name": "Bash", "cwd": str(cwd or self.repo),
                   "tool_input": {"command": command}, "agent_type": "functional-test-reviewer"}
        env = os.environ.copy()
        env["HARNESS_PM_BRIDGE_ROOT"] = str(self.pm)
        env.pop("HARNESS_LEDGER", None)
        env.pop("HARNESS_SKIP_APPROVAL", None)
        p = subprocess.run([os.environ.get("PYTHON", "python"), str(GATE)], input=json.dumps(payload),
                           text=True, capture_output=True, cwd=ROOT, env=env)
        self.assert_output = p
        if p.returncode != 0:
            raise AssertionError((p.returncode, p.stderr))
        if not p.stdout.strip():
            return None
        return json.loads(p.stdout)

    def expect(self, command, allowed, reason=None):
        """A refusal must name its own reason; a refusal for any other cause fails the test."""
        if not allowed and not reason:
            raise ValueError("a refusal assertion needs its reason")
        result = self.hook(command)
        out = (result or {}).get("hookSpecificOutput", {})
        denied = out.get("permissionDecision") == "deny"
        if (not denied) != allowed:
            raise AssertionError((command, result, f"expected allowed={allowed}"))
        if not allowed and reason not in out.get("permissionDecisionReason", ""):
            raise AssertionError((command, result, f"expected reason: {reason}"))
        return result


class OutgoingReferenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="s33-outgoing-")
        self.fx = Fixture(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def approve(self, sha, sprints=None, sprint=None, **approval_changes):
        self.fx.journal(sha, sprint=sprint)
        return self.fx.ledger(sha, sprints, **approval_changes)

    def test_checked_out_a_can_publish_exact_approved_main_tip_to_master(self):
        f = self.fx
        git("checkout", "main", cwd=f.repo)
        base = git("rev-parse", "main", cwd=f.repo).stdout.strip()
        outgoing = f.commit("published main B")
        git("push", "origin", "main", cwd=f.repo)
        git("branch", "-f", "master", outgoing, cwd=f.repo)
        git("checkout", "main", cwd=f.repo)
        git("reset", "--hard", base, cwd=f.repo)
        # Unrelated open task state must not be edited to authorize synchronization.
        unrelated = [{"id": "OTHER", "branch": "feature/other", "state": "active",
                      "tasks": [{"id": "T02", "state": "todo"}]}]
        f.journal(outgoing)
        outgoing_ledger = f.ledger(outgoing, unrelated)
        task_snapshot = json.dumps(outgoing_ledger["sprints"], sort_keys=True)
        # Remote master is ancestor of the already-published approved main commit.
        f.expect(f.push(outgoing, "master"), True)
        self.assertEqual(task_snapshot, json.dumps(json.loads(f.ledger_path.read_text())["sprints"], sort_keys=True))
        self.assertEqual(git("ls-remote", "origin", "refs/heads/master", cwd=f.repo).stdout.split()[0], base)

    def test_unfinished_matching_sprint_denies_but_unrelated_unfinished_sprint_does_not_select(self):
        f = self.fx
        sha = git("rev-parse", "main", cwd=f.repo).stdout.strip()
        f.journal(sha, sprint="S33")
        f.ledger(sha, [{"id": "S33", "branch": "main", "state": "active", "tasks": [{"id": "T1", "state": "implemented"}]},
                       {"id": "OTHER", "branch": "other", "state": "active", "tasks": [{"id": "T2", "state": "todo"}]}])
        f.expect(f.push(sha), False, "sprint S33 has tasks that are neither verified/done nor explicitly blocked "
                                     "or dispositioned: T1 (implemented)")
        f.ledger(sha, [{"id": "OTHER", "branch": "other", "state": "active", "tasks": [{"id": "T2", "state": "todo"}]}])
        f.expect(f.push(sha), True)
        f.ledger(sha, [{"id": "S33", "branch": "main", "state": "active", "tasks": [{"id": "T1", "state": "verified"}]}])
        f.expect(f.push(sha), True)

    def test_approval_and_durable_latest_reply_must_match_exact_outgoing_sha(self):
        f = self.fx
        sha = git("rev-parse", "main", cwd=f.repo).stdout.strip()
        self.approve(sha)
        f.expect(f.push(sha), True)
        for changes, reason in (
                ({"head": "0" * 40}, "approval head does not equal the outgoing source commit"),
                ({"request_id": "bad"}, "no correlated GPT-PM approval is recorded"),
                ({"reply_id": "forged"}, "no matching recorded GPT-PM reply id")):
            with self.subTest(changes=changes):
                self.approve(sha, **changes)
                f.expect(f.push(sha), False, reason)
        self.fx.ledger(sha)
        f.journal(sha, verdict="APPROVE\nREVISE")
        f.expect(f.push(sha), False, "is not a bare APPROVE")
        f.journal(sha, verdict="APPROVE", extra="\nHEAD: " + "f" * 40)
        f.expect(f.push(sha), False, "does not name HEAD " + sha[:12])
        f.journal(sha, verdict="APPROVE", project="wrong")
        f.expect(f.push(sha), False, "must have exactly one outbound review request")

    def test_unapproved_tip_or_non_fast_forward_master_sync_is_denied(self):
        f = self.fx
        first = git("rev-parse", "main", cwd=f.repo).stdout.strip()
        second = f.commit("advance")
        git("push", "origin", "main", cwd=f.repo)
        f.journal(first)
        f.ledger(first)
        f.expect(f.push(second, "master"), False, "approval head does not equal the outgoing source commit")
        self.approve(second)
        # Existing remote master equals first and is ancestor: allow.
        f.expect(f.push(second, "master"), True)
        # A source commit newly advanced beyond approval must fail even when HEAD remains unrelated.
        third = f.commit("after approval")
        f.expect(f.push(third, "master"), False, "approval head does not equal the outgoing source commit")

    def test_ambiguous_and_side_effecting_push_shapes_fail_closed(self):
        f = self.fx
        sha = git("rev-parse", "main", cwd=f.repo).stdout.strip()
        self.approve(sha)
        good = f.push(sha)
        f.expect(good, True)
        form = "push form not accepted"
        unresolved = "session-repository fallback is denied"
        denied = [("git push", form),
                  ("git push origin main:refs/heads/main other:refs/heads/other", form),
                  ("git push origin main:refs/heads/*", form), ("git push origin :refs/heads/main", form),
                  ("git push origin +main:refs/heads/main", "option +main:refs/heads/main denied"),
                  ("git push --force origin main:refs/heads/main", "option --force denied"),
                  ("git push --delete origin main", "option --delete denied"),
                  ("git push --mirror origin main:refs/heads/main", "option --mirror denied"),
                  ("git push --follow-tags origin main:refs/heads/main", "option --follow-tags denied"),
                  ("git push --all origin", "option --all denied"),
                  ("git push --no-verify origin main:refs/heads/main", "--no-verify"),
                  ("git push --unknown origin main:refs/heads/main", "option --unknown denied"),
                  ("git push origin -o --dry-run main:refs/heads/main", "option -o denied"),
                  ("git push origin --push-option -n main:refs/heads/main", "option --push-option denied"),
                  ("git -C $OTHER push origin main:refs/heads/main", unresolved),
                  (f'git -C "{f.repo / "missing"}" push origin main:refs/heads/main', unresolved)]
        # The accepted command with exactly one defect each, so no refusal can come from the old push form alone.
        for flag in ("--force", "--delete", "--mirror", "--follow-tags", "--all", "--unknown", "--prune", "--tags"):
            denied.append((f"{good} {flag}", f"option {flag} denied"))
        spec = f"{sha}:refs/heads/main"
        denied += [(f"{good} {sha}:refs/heads/other", form),
                   (good.replace(spec, f"{sha}:refs/heads/*"), form),
                   (good.replace(spec, ":refs/heads/main"), "source must be the full commit id"),
                   (good.replace(spec, "main:refs/heads/main"), "source must be the full commit id"),
                   (good.replace(spec, "+" + spec), f"option +{spec} denied"),
                   (good.replace(spec, f"{sha}:refs/tags/v1"), "deletions and non-branch destinations are denied"),
                   (good.replace(spec, sha), "implicit destination is not accepted"),
                   (good.replace(f.url, "origin"), "the destination must be a literal"),
                   (good.replace("--no-follow-tags ", ""), form),
                   (good.replace("--recurse-submodules=no ", ""), form)]
        for command, reason in denied:
            with self.subTest(command=command):
                f.expect(command, False, reason)

    def test_configured_extra_write_paths_and_git_dash_c_target(self):
        f = self.fx
        sha = f.commit("tagged tip")
        git("push", "origin", "main", cwd=f.repo)
        git("tag", "-a", "v1", "-m", "v1", cwd=f.repo)
        self.approve(sha)
        git("config", "push.followTags", "true", cwd=f.repo)
        # The command must itself override the config; without the flag it is refused.
        f.expect(f.push(sha).replace("--no-follow-tags ", ""), False, "push form not accepted")
        f.expect(f.push(sha), True)
        # Real push to the temporary bare remote: the configured tag does not travel.
        git(*f.push(sha).split()[1:], cwd=f.repo)
        self.assertEqual(git("ls-remote", "--tags", f.url, cwd=f.repo).stdout, "")
        git("config", "--unset", "push.followTags", cwd=f.repo)
        git("config", "remote.origin.pushurl", self.temp.name + "/elsewhere.git", cwd=f.repo)
        f.expect(f.push(sha), False, "single push URL of exactly one configured remote")
        git("config", "--unset-all", "remote.origin.pushurl", cwd=f.repo)
        git("config", "url.file:///elsewhere/.pushInsteadOf", "file:///nomatch/", cwd=f.repo)
        f.expect(f.push(sha), False, "url.*.insteadOf / pushInsteadOf is configured")
        git("config", "--unset", "url.file:///elsewhere/.pushInsteadOf", cwd=f.repo)
        f.expect(f.push(sha).replace("git ", f'git -C "{f.repo}" ', 1), True)

    def test_r1_ci_and_full_suite_protections_remain_active(self):
        f = self.fx
        for command, reason in (("python -m pytest", "`pytest` would run a whole test suite"),
                                ("npm test", "`npm test` would run a whole test suite"),
                                ("gh workflow run checks.yml", "starts or reads CI")):
            with self.subTest(command=command):
                f.expect(command, False, reason)

    def test_actual_dry_run_flag_is_not_confused_with_push_option_value(self):
        # A genuine dry-run is not a ref write and needs no publication approval.
        self.fx.expect("git push --dry-run origin main:refs/heads/main", True)

    def test_command_environment_config_overrides_and_environment_mutators_deny(self):
        f = self.fx
        sha = git("rev-parse", "main", cwd=f.repo).stdout.strip()
        self.approve(sha)
        plain = f.push(sha)
        f.expect(plain, True)
        value = str(self.temp.name).replace("\\", "/") + "/redirect.git"
        injection = (f"GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=remote.origin.pushurl "
                     f"GIT_CONFIG_VALUE_0={value} {plain}")
        wrapped = (f"env GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=remote.origin.pushurl "
                   f"GIT_CONFIG_VALUE_0={value} {plain}")
        dotenv_file = f.tmp / "harmless.env"
        dotenv_file.write_text("EXAMPLE=1\n", encoding="utf-8")
        for command in (injection, wrapped, f"env -u GIT_CONFIG_COUNT {plain}",
                        f"HOME={self.temp.name} {plain}", f"PATH={self.temp.name} {plain}",
                        f"env -u HOME {plain}", f"env -u PATH {plain}",
                        f"$env:GIT_CONFIG_COUNT=1; {plain}",
                        f"set GIT_CONFIG_COUNT=1 && {plain}",
                        f"env GIT_CONFIG_COUNT=1 bash -c '$({plain})'",
                        f"cross-env GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=remote.origin.pushurl GIT_CONFIG_VALUE_0={value} {plain}",
                        f"dotenv -e {dotenv_file} {plain}",
                        f"dotenvx run -f {dotenv_file} -- {plain}",
                        f"sudo -H {plain}", f"bash -c '{plain}'",
                        f"npx {plain}"):
            with self.subTest(command=command):
                f.expect(command, False, "environment-modified or compound push is unsupported")

    def test_missing_master_destination_denies_without_changing_ledger(self):
        f = self.fx
        sha = git("rev-parse", "main", cwd=f.repo).stdout.strip()
        self.approve(sha, [{"id": "OTHER", "branch": "feature/other", "state": "active",
                            "tasks": [{"id": "T02", "state": "todo"}]}])
        before = json.loads(f.ledger_path.read_text(encoding="utf-8"))
        # Removing a ref is confined to this temporary bare fixture; the hook itself is read-only.
        git("--git-dir", f.remote, "update-ref", "-d", "refs/heads/master", cwd=f.repo)
        self.assertEqual(git("ls-remote", "origin", "refs/heads/master", cwd=f.repo).returncode, 0)
        self.assertEqual(git("ls-remote", "origin", "refs/heads/master", cwd=f.repo).stdout, "")
        f.expect(f.push(sha, "master"), False,
                 "requires exactly one existing, well-formed main/master destination ref")
        after = json.loads(f.ledger_path.read_text(encoding="utf-8"))
        self.assertEqual(before["sprints"], after["sprints"])


class Indented:
    """unittest's log, written as it goes so that a hung case can be seen, and indented: its own `FAIL: ...` headers
    would otherwise be counted a second time."""
    at_line_start = True

    def write(self, text):
        for line in text.splitlines(True):
            sys.stdout.write("  " + line if self.at_line_start else line)
            self.at_line_start = line.endswith("\n")
        sys.stdout.flush()

    def flush(self):
        sys.stdout.flush()


def main() -> int:
    """unittest, then the lines `ledger.py` judges: `OK:`, or one `FAIL <name>` per failed case and `FAILED: <n>`."""
    result = unittest.main(exit=False, testRunner=unittest.TextTestRunner(stream=Indented(), verbosity=2)).result
    broken = [case for case, _ in result.failures + result.errors] + result.unexpectedSuccesses
    failed = sorted({getattr(case, "test_case", case).id() for case in broken})  # a failed subTest counts as its case
    # whole cases only: a skipped class or subTest is not one of the cases counted in testsRun
    skipped_cases = [c for c, _ in result.skipped if isinstance(c, unittest.TestCase) and not hasattr(c, "test_case")]
    if not failed and result.testsRun == len(skipped_cases):
        failed = ["no test was run"]
    for case, why in result.skipped:
        print(f"SKIPPED {case.id()}: {why}")
    for name in failed:
        print(f"FAIL {name}")
    skipped = f", {len(result.skipped)} skipped" if result.skipped else ""
    print(f"{'FAILED' if failed else 'OK'}: {len(failed)} failing of {result.testsRun}{skipped}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
