"""HK-TESTSTAND.1 safety: secrets never go to the stand (F01), deletion on the stand stays inside the slot (F02).
Run: C:\\Python314\\python.exe -I tests/test_hk_teststand_safety.py
Commit under test: e1aa7e6.

No test contacts a machine: every ssh call is answered by an in-process fake, sockets are blocked, the config is a
hand-made dict or a temp file. git and the local PowerShell (on temp folders only) are real."""
import base64
import contextlib
import importlib.util
import io
import json
import os
import socket
import subprocess
import sys
import tarfile
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import hv2  # noqa: E402

# The override exists only to run these tests against mutated temporary copies of the runner.
RUNNER = Path(os.environ.get("TESTSTAND_RUNNER_UNDER_TEST") or hv2.TOOLS / "teststand.py")
CFG = {"user": "nobody", "addresses": ["192.0.2.1"], "identity": "no-such-key", "root": "D:\\teststand"}
ADDR = "192.0.2.1"
REAL_RUN, REAL_POPEN = subprocess.run, subprocess.Popen


def _no_network(*a, **k):
    raise AssertionError(f"a test tried to open a connection: {a[:1]!r}")


socket.create_connection = socket.getaddrinfo = _no_network
socket.socket.connect = _no_network


def load():
    os.environ["TESTSTAND_CONFIG"] = str(hv2.TMP / "no-such-teststand.json")
    spec = importlib.util.spec_from_file_location(f"ts_{uuid.uuid4().hex}", RUNNER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def is_read(script):
    return "ReadAllText($p)" in script


def is_publish(script):
    return "'PUBLISHED'" in script


class Stand:
    """Fake stand: answers the manifest read and publish scripts, records every read, transfer, delete and publish."""

    def __init__(self, manifest=None):
        self.manifest = manifest  # None: the stand has no manifest yet; bytes are returned verbatim
        self.ssh, self.transfers, self.scripts, self.checks, self.publishes = [], [], [], [], []
        self.log = []  # "transfer" and "publish" in the order they happened

    def run(self, cmd, *a, **k):
        assert cmd[0] != "ssh", f"unexpected ssh command: {cmd[-1]}"  # every short remote command goes through ps()
        return REAL_RUN(cmd, *a, **k)

    def read(self, script):
        self.ssh.append(script)
        if self.manifest is None:  # the confirmed absence: the marker with exit 0
            return subprocess.CompletedProcess([], 0, "TESTSTAND_NO_MANIFEST\r\n", "")
        body = self.manifest.decode("utf-8", "replace") if isinstance(self.manifest, bytes) else json.dumps(self.manifest)
        return subprocess.CompletedProcess([], 0, body, "")

    def popen(self, cmd, *a, **k):
        assert cmd[0] != "ssh", f"unexpected ssh process: {cmd[-1]}"
        return REAL_POPEN(cmd, *a, **k)

    def push(self, cfg, addr, dest, members):
        self.transfers.append((dest, {n: (s if isinstance(s, bytes) else s.read_bytes()) for n, s in members}))
        self.log.append("transfer")

    def ps(self, cfg, addr, script, timeout=90):
        if "'PLAIN'" in script:  # the destination check of push_tar
            self.checks.append(script)
            return subprocess.CompletedProcess([], 0, "PLAIN\n", "")
        if is_read(script):
            return self.read(script)
        if is_publish(script):
            self.publishes.append(script)
            self.log.append("publish")
            return subprocess.CompletedProcess([], 0, "PUBLISHED\n", "")
        assert "Remove-Item" in script, f"unexpected script: {script}"
        self.scripts.append(script)
        return subprocess.CompletedProcess([], 0, "", "")

    def sent(self):
        """Everything of one sync. With files to copy: interim manifest alone, publish, files (and delete list),
        final manifest alone, publish. Without: the delete list if any, final manifest alone, publish.
        Returns the files, the delete list and the final manifest under its final name."""
        new, final_name = ".teststand_manifest.json.new", ".teststand_manifest.json"
        members = [m for _, m in self.transfers]
        assert members and list(members[-1]) == [new], f"transfers: {[sorted(m) for m in members]}"
        body = [m for m in members if list(m) != [new]]
        assert len(body) <= 1, f"transfers: {[sorted(m) for m in members]}"
        files = set(body[0]) - {".teststand_delete.txt"} if body else set()
        assert not any(n.startswith(".teststand_manifest") for n in files), files
        step = ["transfer", "publish"]
        expected = step + ["transfer"] + step if files else (["transfer"] if body else []) + step
        assert self.log == expected, f"order: {self.log}, expected {expected}; {[sorted(m) for m in members]}"
        final = members[-1][new]
        if files:
            assert list(members[0]) == [new], [sorted(m) for m in members]
            interim, done = json.loads(members[0][new]), json.loads(final)
            assert all(interim.get(n) == "pending" and done.get(n) not in (None, "pending") for n in files), (interim, done)
        out = dict(body[0]) if body else {}
        out[final_name] = final
        return out


@contextlib.contextmanager
def faked(mod, stand, run=None, fake_push=True):
    saved = (subprocess.run, subprocess.Popen, mod.push_tar, mod.ps)
    subprocess.run, subprocess.Popen, mod.ps = run or stand.run, stand.popen, stand.ps
    if fake_push:
        mod.push_tar = stand.push
    out, err = io.StringIO(), io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            stand.out, stand.err = out, err
            yield
    finally:
        subprocess.run, subprocess.Popen, mod.push_tar, mod.ps = saved


def exit_code(fn):
    try:
        fn()
    except SystemExit as exc:
        return exc.code
    return None


def write(root, rel, text="x\n"):
    f = root / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text, encoding="utf-8", newline="\n")


def plain_folder(name):
    p = hv2.fresh(name)
    assert not any((f / ".git").exists() for f in (p, *p.parents)), f"{p} is inside a git checkout"
    return p


ORDINARY = ["app.py", ".env.example", "secrets.py", "tools/secret_store.py", "key.py", "credentials.json.sample",
            "special_tokens_map.json"]
NEW_SECRETS = ["credentials.production.json", "database.credentials.json", "client_secret.json",
               "conf/app-secrets.yaml", ".envrc", "kubeconfig", ".env.production.example/database.json"]
SECRETS = [".env", "tracked/.env", "untracked/.env", "ignored/.env", "id_rsa", "x.pem", "credentials.json",
           "deploy/.ENV.local", "prod.env"] + NEW_SECRETS


def secret_repo():
    repo = hv2.mk_repo("hk_ts_secret")
    write(repo, ".gitignore", "ignored/\n")
    for rel in ORDINARY + [r for r in SECRETS if not r.startswith(("untracked/", "ignored/"))]:
        write(repo, rel, f"content of {rel}\n")
        assert hv2.git(repo, "add", "-f", rel).rc == 0
    assert hv2.git(repo, "add", ".gitignore").rc == 0
    assert hv2.git(repo, "commit", "-q", "-m", "files").rc == 0
    write(repo, "untracked/.env", "TOKEN=1\n")
    write(repo, "ignored/.env", "TOKEN=2\n")
    tracked = hv2.git(repo, "ls-files").out.split()
    assert "tracked/.env" in tracked and "untracked/.env" not in tracked and "ignored/.env" not in tracked
    assert hv2.git(repo, "check-ignore", "-q", "ignored/.env").rc == 0
    assert hv2.git(repo, "check-ignore", "-q", "untracked/.env").rc == 1
    return repo


# ---- F01: secrets are never copied

def test_f01_sync_sends_ordinary_files_and_no_secret_file():
    mod, repo, stand = load(), secret_repo(), Stand()
    with faked(mod, stand):
        mod.sync(CFG, ADDR, repo, 50)
    sent = stand.sent()
    names = set(sent) - {mod.MANIFEST}
    assert names == set(ORDINARY) | {"README.md", ".gitignore"}, names
    listed = set(json.loads(sent[mod.MANIFEST]))
    assert listed == names, listed
    summary = stand.out.getvalue()
    assert "secret-named not copied" in summary, summary
    assert f"{len(SECRETS) - 1} secret-named" in summary, summary  # the ignored one is never listed by git


def test_f01_each_secret_name_is_filtered():
    mod = load()
    for rel in SECRETS + ["a/secrets/token.txt", ".netrc", "k/id_ed25519.pub", "service-account-1.json"]:
        assert mod.is_secret_name(rel), rel
    for rel in ORDINARY + ["README.md", "src/environment.py", "cfg/.env.sample", "monkey.ts"]:
        assert not mod.is_secret_name(rel), rel


def test_f01_real_tar_stream_holds_no_secret():
    """The real push_tar: what goes into ssh's stdin is read back as a tar."""
    mod, repo, stand = load(), secret_repo(), Stand()
    streams = []

    class Pipe(io.BytesIO):
        def close(self):
            pass

    class Proc:
        returncode = 0

        def __init__(self):
            self.stdin, self.stdout = Pipe(), io.BytesIO(b"")

        def wait(self):
            return 0

        def kill(self):
            pass

    def popen(cmd, *a, **k):
        if cmd[0] != "ssh":
            return REAL_POPEN(cmd, *a, **k)
        streams.append(Proc())
        return streams[-1]

    stand.popen = popen
    with faked(mod, stand, fake_push=False):
        mod.sync(CFG, ADDR, repo, 50)
    assert len(streams) == 3  # the interim manifest, the files, then the final manifest
    sent = []
    for proc in streams:
        with tarfile.open(fileobj=io.BytesIO(proc.stdin.getvalue()), mode="r|") as tar:
            sent.append([m.name for m in tar])
    assert sent[0] == [mod.MANIFEST_NEW], sent[0]
    assert set(sent[1]) == set(ORDINARY) | {"README.md", ".gitignore"}, sent[1]
    assert sent[2] == [mod.MANIFEST_NEW], sent[2]
    assert len(stand.publishes) == 2, stand.publishes


def test_f01_secret_already_on_the_stand_is_put_on_the_delete_list():
    mod, repo, stand = load(), secret_repo(), Stand({".env": "1:1"})
    with faked(mod, stand):
        mod.sync(CFG, ADDR, repo, 50)
    assert stand.sent()[mod.DELETE_LIST] == b".env"
    assert len(stand.scripts) == 1


def _assert_refused_without_transfer(mod, project, run=None):
    stand = Stand()
    with faked(mod, stand, run=run(stand) if run else None):
        code = exit_code(lambda: mod.sync(CFG, ADDR, project, 50))
    assert code == 4, f"exit {code}; transfers {[list(m) for _, m in stand.transfers]}"
    assert stand.ssh == [] and stand.transfers == [] and stand.scripts == [] and stand.publishes == [], stand.ssh
    assert "nothing was copied" in stand.err.getvalue()


def test_f01_broken_checkout_real_git_exits_4_before_any_transfer():
    mod, project = load(), plain_folder("hk_ts_broken")
    write(project, ".git", "gitdir: D:/tmp/harness_v2_tests/no-such-gitdir\n")
    write(project, "app.py")
    write(project, "sub/.gitignored_data.txt")
    assert hv2.git(project, "ls-files").rc != 0
    _assert_refused_without_transfer(mod, project)
    _assert_refused_without_transfer(mod, project / "sub")  # a folder below the checkout root


def test_f01_git_cannot_start_in_a_checkout_exits_4():
    mod, repo = load(), secret_repo()

    def no_git(stand):
        def run(cmd, *a, **k):
            if cmd[0] == "git":
                raise FileNotFoundError("git")
            return stand.run(cmd, *a, **k)
        return run

    _assert_refused_without_transfer(mod, repo, no_git)


def test_f01_run_command_exits_4_and_starts_nothing():
    mod, project = load(), plain_folder("hk_ts_broken_run")
    write(project, ".git", "gitdir: D:/tmp/harness_v2_tests/no-such-gitdir\n")
    write(project, "app.py")
    cfg_file = plain_folder("hk_ts_cfg") / "teststand.json"
    cfg_file.write_text(json.dumps(CFG), encoding="utf-8")
    mod.CONFIG_PATH, mod.resolve = cfg_file, lambda cfg: ADDR
    stand, argv = Stand(), sys.argv
    sys.argv = ["teststand.py", "run", str(project), "--", "echo", "hi"]
    try:
        with faked(mod, stand):
            code = exit_code(mod.main)
    finally:
        sys.argv = argv
    assert code == 4, code
    assert stand.ssh == [] and stand.transfers == [] and stand.scripts == []


def test_f01_folder_outside_git_is_walked_and_env_left_out():
    mod, project, stand = load(), plain_folder("hk_ts_plain"), Stand()
    for rel in ["app.py", "pkg/mod.py", ".env.example", ".env", "pkg/.env", "id_rsa", "node_modules/a.js"]:
        write(project, rel)
    with faked(mod, stand):
        mod.sync(CFG, ADDR, project, 50, plain=True)
    assert set(stand.sent()) - {mod.MANIFEST} == {"app.py", "pkg/mod.py", ".env.example"}


# ---- F02: the manifest from the stand is checked, deletion stays in the slot

BAD_MANIFESTS = [
    {"../outside.txt": "1:1"}, {"a/../../outside.txt": "1:1"}, {"C:/x": "1:1"}, {"C:x": "1:1"}, {"/etc/x": "1:1"},
    {"a\\b": "1:1"}, {"..\\outside.txt": "1:1"}, {"a\nb": "1:1"}, {"a\x00b": "1:1"}, {"": "1:1"},
    {"ok.txt": "1:1", "../outside.txt": "1:1"}, ["a.txt"], [], "a.txt", 5, None,
]


def test_f02_unsafe_manifest_is_refused_with_exit_4_and_nothing_happens():
    mod, project = load(), plain_folder("hk_ts_manifest")
    write(project, "app.py")
    failures = []
    for bad in BAD_MANIFESTS:
        stand = Stand(json.dumps(bad).encode())
        with faked(mod, stand):
            code = exit_code(lambda: mod.sync(CFG, ADDR, project, 50, plain=True))
        if code != 4 or stand.transfers or stand.scripts:
            failures.append((bad, code, len(stand.transfers), len(stand.scripts)))
    assert not failures, f"(manifest, exit, transfers, delete calls): {failures}"


def test_f02_vanished_file_and_only_it_is_on_the_delete_list():
    mod, project = load(), plain_folder("hk_ts_vanish")
    write(project, "keep.py")
    write(project, "pkg/changed.py")
    st = (project / "keep.py").stat()
    stand = Stand({"keep.py": f"{st.st_size}:{st.st_mtime_ns}", "pkg/changed.py": "0:0", "pkg/gone.py": "1:1"})
    with faked(mod, stand):
        mod.sync(CFG, ADDR, project, 50, plain=True)
    sent = stand.sent()
    assert set(sent) == {"pkg/changed.py", mod.DELETE_LIST, mod.MANIFEST}, set(sent)
    assert sent[mod.DELETE_LIST].decode("utf-8").split("\n") == ["pkg/gone.py"]
    assert len(stand.scripts) == 1
    assert stand.scripts[0] == mod.remove_script(f"{CFG['root']}\\{mod.slot_name(project)}")


def test_f02_refused_removal_on_the_stand_makes_sync_exit_4():
    mod, project = load(), plain_folder("hk_ts_refused")
    write(project, "keep.py")
    for rc, out in [(1, "REFUSED x\n"), (0, "REFUSED x\n"), (1, "")]:
        stand, removals = Stand({"gone.py": "1:1"}), []

        def ps(cfg, addr, script, timeout=90):
            if "'PLAIN'" in script:  # the slot check passes, so the sync really reaches the removal
                return subprocess.CompletedProcess([], 0, "PLAIN\n", "")
            if is_read(script) or is_publish(script):
                return Stand.ps(stand, cfg, addr, script)
            removals.append(script)
            return subprocess.CompletedProcess([], rc, out, "")

        stand.ps = ps
        with faked(mod, stand):
            code = exit_code(lambda: mod.sync(CFG, ADDR, project, 50, plain=True))
        assert code == 4 and len(removals) == 1, (rc, out, code, len(removals))
        assert "removing stale files" in stand.err.getvalue(), stand.err.getvalue()
        shape = [sorted(members) for _, members in stand.transfers]
        assert shape == [[mod.MANIFEST_NEW], [mod.DELETE_LIST, "keep.py"]], shape  # B2: no final manifest
        assert stand.log == ["transfer", "publish", "transfer"], stand.log


# ---- F02: the delete script really run by the local PowerShell, on temp folders only

def run_script(mod, slot, entries):
    (slot / mod.DELETE_LIST).write_bytes("\n".join(entries).encode("utf-8"))
    script = "$ProgressPreference='SilentlyContinue'\n" + mod.remove_script(str(slot))
    enc = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    return REAL_RUN(["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", enc],
                    capture_output=True, text=True, errors="replace", timeout=90, cwd=str(slot.parent))


def box():
    base = plain_folder("hk_ts_box")
    slot = base / "slot"
    slot.mkdir()
    return base, slot


def test_f02_script_deletes_listed_files_inside_the_slot_only():
    mod = load()
    _, slot = box()
    listed = ["a.txt", "sub/b.txt", "with space/c [1].txt", "uni/файл.txt"]
    for rel in listed + ["keep.txt", "sub/keep.txt", "with space/c 1.txt"]:
        write(slot, rel)
    res = run_script(mod, slot, listed + ["not-there.txt"])
    assert res.returncode == 0 and "REFUSED" not in res.stdout, (res.returncode, res.stdout, res.stderr)
    left = sorted(p.relative_to(slot).as_posix() for p in slot.rglob("*") if p.is_file())
    assert left == ["keep.txt", "sub/keep.txt", "with space/c 1.txt"], left


def test_f02_script_refuses_dotdot_and_sibling_prefix():
    mod = load()
    base, slot = box()
    write(base, "victim.txt")
    write(base, "slot-other/victim.txt")  # shares the slot's name as a string prefix
    write(slot, "a.txt")
    res = run_script(mod, slot, ["..\\victim.txt", "../slot-other/victim.txt", "a.txt"])
    assert res.returncode == 1, (res.returncode, res.stdout, res.stderr)
    assert "REFUSED ..\\victim.txt" in res.stdout and "REFUSED ../slot-other/victim.txt" in res.stdout, res.stdout
    assert (base / "victim.txt").is_file() and (base / "slot-other" / "victim.txt").is_file()
    assert not (slot / "a.txt").exists(), "the valid entry after a refused one is still deleted"


def test_f02_script_does_not_delete_an_absolute_entry():
    mod = load()
    base, slot = box()
    write(base, "victim.txt")
    write(slot, "a.txt")
    run_script(mod, slot, ["a.txt", str(base / "victim.txt")])
    assert (base / "victim.txt").is_file()


def test_f02_script_refuses_a_path_through_a_junction():
    mod = load()
    base, slot = box()
    write(base, "outside/target.txt")
    write(base, "outside/deep/er/target.txt")
    write(slot, "real/.keep")
    links = [slot / "link", slot / "real" / "nested"]
    for link in links:
        made = REAL_RUN(["cmd", "/c", "mklink", "/J", str(link), str(base / "outside")], capture_output=True)
        assert made.returncode == 0, made
    try:
        assert (slot / "link" / "target.txt").is_file()  # the junction really leads outside
        for entry in ["link/target.txt", "link/deep/er/target.txt", "real/nested/target.txt"]:
            res = run_script(mod, slot, [entry])
            assert res.returncode == 1 and f"REFUSED {entry}" in res.stdout, (entry, res.returncode, res.stdout)
            assert (base / "outside" / "target.txt").is_file(), entry
            assert (base / "outside" / "deep" / "er" / "target.txt").is_file(), entry
    finally:
        for link in links:
            os.rmdir(link)  # removes the junction itself, never its target
    assert (base / "outside" / "target.txt").is_file()


def test_f02_script_fits_the_remote_command_line():
    mod, seen = load(), []
    saved = subprocess.run
    subprocess.run = lambda cmd, *a, **k: (seen.append(cmd), subprocess.CompletedProcess(cmd, 0, "", ""))[1]
    try:
        mod.ps(CFG, ADDR, mod.remove_script("D:\\teststand\\" + "p" * 100 + "-0123abcd"))
    finally:
        subprocess.run = saved
    assert len(seen) == 1


# ---- b445cac: names, ignored-but-tracked files, folders outside git, links, destination checks

def synced(mod, project, stand=None, **kw):
    stand = stand or Stand()
    with faked(mod, stand):
        mod.sync(CFG, ADDR, project, 50, **kw)
    return stand, set(stand.sent()) - {mod.MANIFEST, mod.DELETE_LIST}


def repo_with(name, rels):
    repo = hv2.mk_repo(name)
    for rel in rels:
        write(repo, rel, f"content of {rel}\n")
        assert hv2.git(repo, "add", "-f", rel).rc == 0, rel
    assert hv2.git(repo, "commit", "-q", "-m", "files").rc == 0
    return repo


def test_b_tracked_env_is_not_transferred():
    mod = load()
    stand, names = synced(mod, repo_with("hk_ts_env", [".env", "app.py"]))
    assert names == {"README.md", "app.py"}, names
    assert "teststand:   secret-named, not copied: .env\n" in stand.out.getvalue(), stand.out.getvalue()


def test_b_tracked_file_later_ignored_is_not_transferred_and_is_removed_from_the_stand():
    mod = load()
    repo = repo_with("hk_ts_later", ["local_settings.py", "data/dump.sql", "app.py"])
    write(repo, ".gitignore", "local_settings.py\ndata/\n")
    assert "local_settings.py" in hv2.git(repo, "ls-files").out.split(), "precondition: still tracked"
    stand, names = synced(mod, repo, Stand({"local_settings.py": "1:1"}))
    assert names == {"README.md", "app.py", ".gitignore"}, names
    assert stand.sent()[mod.DELETE_LIST] == b"local_settings.py"


def test_b_credential_word_data_files_are_not_transferred():
    mod = load()
    rels = ["credentials.production.json", "database.credentials.json", "client_secret.json",
            "conf/app-secrets.yaml", "app.py", "secrets.py"]
    stand, names = synced(mod, repo_with("hk_ts_words", rels))
    assert names == {"README.md", "app.py", "secrets.py"}, names
    out = stand.out.getvalue()
    assert "4 secret-named not copied" in out, out
    for rel in rels[:4]:
        assert f"teststand:   secret-named, not copied: {rel}\n" in out, out


def test_b_template_suffix_on_a_secret_named_folder_does_not_free_its_content():
    mod = load()
    rels = [".env.production.example/database.json", ".env.sample/a.txt", "id_rsa.example/a.txt", "app.py"]
    _, names = synced(mod, repo_with("hk_ts_folder", rels))
    assert names == {"README.md", "app.py"}, names


def test_b_template_suffix_on_a_secret_word_folder_does_not_free_its_content():
    mod = load()
    rels = ["secrets.example/database.json", "credentials.template/database.json", "app.py"]
    _, names = synced(mod, repo_with("hk_ts_wordfolder", rels))
    assert names == {"README.md", "app.py"}, names


def test_b_folders_left_out_at_dc6ebcf_are_still_left_out():
    mod = load()
    rels = [".secrets/database.json", "app-secrets/database.json", "my_secrets/token", "app.py"]
    _, names = synced(mod, repo_with("hk_ts_regress", rels))
    assert names == {"README.md", "app.py"}, names


def test_b_second_git_query_failing_exits_4_before_any_transfer():
    mod, repo = load(), secret_repo()

    def no_ignored_list(stand):
        def run(cmd, *a, **k):
            if cmd[0] == "git" and "-ci" in cmd:
                return subprocess.CompletedProcess(cmd, 128, b"", b"boom")
            return stand.run(cmd, *a, **k)
        return run

    _assert_refused_without_transfer(mod, repo, no_ignored_list)


def cli(mod, stand, argv):
    cfg_file = plain_folder("hk_ts_cfg") / "teststand.json"
    cfg_file.write_text(json.dumps(CFG), encoding="utf-8")
    mod.CONFIG_PATH, mod.resolve = cfg_file, lambda cfg: ADDR
    saved = sys.argv
    sys.argv = ["teststand.py", *argv]
    try:
        with faked(mod, stand):
            try:
                return mod.main()
            except SystemExit as exc:
                return exc.code
    finally:
        sys.argv = saved


def test_b_folder_outside_git_is_refused_without_plain_and_copied_with_it():
    mod, project = load(), plain_folder("hk_ts_nogit")
    write(project, "app.py")
    write(project, ".env")
    _assert_refused_without_transfer(mod, project)
    ran = []
    mod.run_remote = lambda *a, **k: ran.append(a) or 0
    for argv in (["sync", str(project)], ["venv", str(project)], ["run", str(project), "--", "echo"]):
        stand = Stand()
        assert cli(mod, stand, argv) == 4, argv
        assert not stand.ssh and not stand.transfers and not ran, argv
    for argv in (["sync", str(project), "--plain"], ["venv", str(project), "--plain"],
                 ["run", str(project), "--plain", "--", "echo"]):
        stand = Stand()
        assert cli(mod, stand, argv) == 0, (argv, stand.err.getvalue())
        assert set(stand.sent()) - {mod.MANIFEST} == {"app.py"}, argv


@contextlib.contextmanager
def junction(link, target):
    made = REAL_RUN(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True)
    assert made.returncode == 0, made
    try:
        yield link
    finally:
        os.rmdir(link)  # removes the junction itself, never its target


def test_b_tracked_file_behind_a_junction_to_outside_is_not_transferred():
    mod = load()
    repo = repo_with("hk_ts_junction", ["sub/deep/data.txt", "app.py"])
    outside = plain_folder("hk_ts_outside")
    write(outside, "deep/data.txt", "OUTSIDE\n")
    (repo / "sub" / "deep" / "data.txt").unlink()
    (repo / "sub" / "deep").rmdir()
    (repo / "sub").rmdir()
    with junction(repo / "sub", outside):
        assert "sub/deep/data.txt" in mod.git_list(repo, "-co"), "precondition: git still lists it"
        stand, names = synced(mod, repo)
        assert names == {"README.md", "app.py"}, names
        out = stand.out.getvalue()
        assert "teststand:   behind a link or junction, not copied: sub/deep/data.txt\n" in out, out
        assert "behind a link not copied" in out, out
    assert (outside / "deep" / "data.txt").is_file()


def test_b_plain_walk_does_not_enter_a_junction():
    mod, project, outside = load(), plain_folder("hk_ts_walk"), plain_folder("hk_ts_walk_out")
    write(project, "app.py")
    write(outside, "data.txt")
    with junction(project / "link", outside):
        assert mod.list_files(project, plain=True) == ["app.py"]
        _, names = synced(mod, project, plain=True)
        assert names == {"app.py"}, names


class NoCopy(Stand):
    """Records every attempt to start a process that writes to the stand."""

    def __init__(self, *a):
        super().__init__(*a)
        self.copies = []

    def popen(self, cmd, *a, **k):
        if cmd[0] != "ssh":
            return REAL_POPEN(cmd, *a, **k)
        self.copies.append(cmd[-1])
        raise AssertionError(f"a copy to the stand was started: {cmd[-1]}")


def test_b_push_tar_starts_no_copy_when_the_remote_check_fails():
    mod = load()
    for rc, out, err in [(1, "REFUSED x is a link or junction\n", ""), (0, "REFUSED x\n", ""), (1, "", "boom"),
                         (0, "", ""), (255, "", "ssh: no route"), (1, "PLAIN\n", ""), (0, "PLAIN\nREFUSED x\n", "")]:
        stand = NoCopy()
        stand.ps = lambda *a, **k: subprocess.CompletedProcess([], rc, out, err)
        with faked(mod, stand, fake_push=False):
            code = exit_code(lambda: mod.push_tar(CFG, ADDR, "D:\\teststand\\slot", [("a", b"a")]))
        assert code == 4 and stand.copies == [], (rc, out, err, code, stand.copies)


def test_b_sync_stops_at_a_refused_check_with_no_copy_and_no_delete():
    mod, project = load(), plain_folder("hk_ts_refcheck")
    write(project, "app.py")
    stand, scripts = NoCopy({"gone.py": "1:1"}), []

    def refused(cfg, addr, script, timeout=90):
        scripts.append(script)
        return subprocess.CompletedProcess([], 1, "REFUSED nope\n", "")

    stand.ps = refused
    with faked(mod, stand, fake_push=False):
        code = exit_code(lambda: mod.sync(CFG, ADDR, project, 50, plain=True))
    assert code == 4 and stand.copies == [], (code, stand.copies)
    assert len(scripts) == 1 and "Remove-Item" not in scripts[0], "only the check ran"


# ---- the real PowerShell of the runner, run locally on temp folders instead of on the stand

def local_ps(cfg, addr, script, timeout=90):
    enc = base64.b64encode(("$ProgressPreference='SilentlyContinue'\n" + script).encode("utf-16-le")).decode("ascii")
    assert len(enc) <= 7800, len(enc)
    return REAL_RUN(["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", enc],
                    capture_output=True, text=True, errors="replace", timeout=90)


def checked(mod, dest):
    """Exit code of the real check_dest script on a local folder; None means accepted."""
    saved, mod.ps, err = mod.ps, local_ps, io.StringIO()
    try:
        with contextlib.redirect_stderr(err):
            return exit_code(lambda: mod.check_dest(CFG, ADDR, str(dest))), err.getvalue()
    finally:
        mod.ps = saved


def test_b_check_script_accepts_plain_and_not_yet_existing_folders():
    mod, base = load(), plain_folder("hk_ts_chk_ok")
    write(base, "root/slot/sub/deeper/a.txt")
    for dest in [base / "root" / "slot", base / "root" / "new-slot", base / "no-root" / "new-slot"]:
        code, err = checked(mod, dest)
        assert code is None, (dest, code, err)


def test_b_check_script_refuses_links_at_slot_root_above_and_inside():
    mod, base = load(), plain_folder("hk_ts_chk_link")
    write(base, "outside/victim.txt")
    write(base, "real-root/slot/sub/a.txt")
    write(base, "root/.keep")
    cases = [(base / "root" / "slot", base / "root" / "slot"),            # the slot itself
             (base / "linked-root", base / "linked-root" / "new-slot"),   # the workspace root
             (base / "real-root" / "slot" / "sub" / "nested", base / "real-root" / "slot")]  # inside the slot
    for link, dest in cases:
        with junction(link, base / "outside"):
            code, err = checked(mod, dest)
            assert code == 4 and "is a link or junction" in err and "nothing was written" in err, (dest, code, err)


def test_b_check_script_error_is_refused():
    mod = load()
    code, err = checked(mod, "D:\\tmp\\harness_v2_tests\\bad|name")
    assert code == 4 and "REFUSED" in err, (code, err)


def linked_slot(level):
    """A slot reached through a junction (level: the slot itself or its parent), with an outside victim file."""
    base = plain_folder("hk_ts_slotlink")
    write(base, "outside/victim.txt")
    write(base, "outside/slot/victim.txt")
    if level == "slot":
        (base / "root").mkdir()
        return base, base / "root" / "slot", base / "root" / "slot", base / "outside"
    return base, base / "root", base / "root" / "slot", base / "outside" / "slot"


def test_b_delete_script_refuses_a_linked_slot_root_and_a_linked_workspace_root():
    mod = load()
    for level in ("slot", "workspace"):
        base, link, slot, real = linked_slot(level)
        with junction(link, base / "outside"):
            res = run_script(mod, slot, ["victim.txt"])
            assert res.returncode == 1 and "REFUSED" in res.stdout, (level, res.returncode, res.stdout, res.stderr)
            assert (real / "victim.txt").is_file(), level
            assert (real / mod.DELETE_LIST).is_file(), (level, "the delete list stays")


def test_b_delete_script_refuses_a_linked_slot_even_with_an_empty_list():
    """Only the check of the slot itself can refuse here: there is no entry to check."""
    mod = load()
    base, link, slot, real = linked_slot("slot")
    with junction(link, base / "outside"):
        res = run_script(mod, slot, [""])
        assert res.returncode == 1 and "REFUSED" in res.stdout, (res.returncode, res.stdout, res.stderr)
        assert (real / mod.DELETE_LIST).is_file(), "nothing is removed through the junction"


def test_b_failed_deletion_is_reported_and_keeps_the_list():
    mod = load()
    _, slot = box()
    write(slot, "locked.txt")
    write(slot, "free.txt")
    with open(slot / "locked.txt", "rb"):  # Windows refuses to delete an open file
        res = run_script(mod, slot, ["locked.txt", "free.txt"])
    assert res.returncode == 1 and "REFUSED locked.txt" in res.stdout, (res.returncode, res.stdout, res.stderr)
    assert (slot / "locked.txt").is_file() and not (slot / "free.txt").exists()
    assert (slot / mod.DELETE_LIST).is_file()


def test_b_successful_deletion_removes_the_list():
    mod = load()
    _, slot = box()
    write(slot, "a.txt")
    res = run_script(mod, slot, ["a.txt"])
    assert res.returncode == 0, (res.returncode, res.stdout, res.stderr)
    assert list(slot.iterdir()) == []


class LocalStand(Stand):
    """The stand is a local temp folder: the copy writes files there, the scripts run for real."""

    def __init__(self, dest, manifest):
        super().__init__(manifest)
        self.dest = dest

    def push(self, cfg, addr, dest, members):
        super().push(cfg, addr, dest, members)
        for name, data in self.transfers[-1][1].items():
            f = self.dest / name
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(data)

    def ps(self, cfg, addr, script, timeout=90):
        done = local_ps(cfg, addr, script)
        if is_publish(script):
            self.publishes.append(script)
            self.log.append("publish")
        elif "Remove-Item" in script:
            self.scripts.append(script)
        return done


def local_sync_setup(mod):
    project, root = plain_folder("hk_ts_e2e"), plain_folder("hk_ts_e2e_root")
    write(project, "keep.py")
    write(project, "pkg/changed.py", "new\n")
    dest = root / mod.slot_name(project)
    for rel in ["keep.py", "pkg/changed.py", "pkg/gone.py", "pkg/unlisted.log"]:
        write(dest, rel, "old\n")
    st = (project / "keep.py").stat()
    manifest = {"keep.py": f"{st.st_size}:{st.st_mtime_ns}", "pkg/changed.py": "0:0", "pkg/gone.py": "1:1"}
    write(dest, mod.MANIFEST, json.dumps(manifest))  # read and replaced by the real scripts
    return project, dict(CFG, root=str(root)), dest, LocalStand(dest, manifest)


def test_b_valid_sync_sends_changed_files_and_deletes_exactly_the_vanished_one():
    mod = load()
    project, cfg, dest, stand = local_sync_setup(mod)
    with faked(mod, stand):
        mod.sync(cfg, ADDR, project, 50, plain=True)
    assert set(stand.sent()) == {"pkg/changed.py", mod.DELETE_LIST, mod.MANIFEST}, set(stand.sent())
    left = sorted(p.relative_to(dest).as_posix() for p in dest.rglob("*") if p.is_file())
    assert left == [mod.MANIFEST, "keep.py", "pkg/changed.py", "pkg/unlisted.log"], left
    assert (dest / "pkg" / "changed.py").read_bytes() == b"new\n"
    published = json.loads((dest / mod.MANIFEST).read_text(encoding="utf-8"))
    assert set(published) == {"keep.py", "pkg/changed.py"}, published


def test_b_sync_exits_4_when_a_deletion_fails():
    mod = load()
    project, cfg, dest, stand = local_sync_setup(mod)
    with open(dest / "pkg" / "gone.py", "rb"), faked(mod, stand):
        code = exit_code(lambda: mod.sync(cfg, ADDR, project, 50, plain=True))
    assert code == 4 and "removing stale files" in stand.err.getvalue(), (code, stand.err.getvalue())


def test_b_real_push_tar_completes_an_ordinary_copy():
    mod, data = load(), []

    class Pipe(io.BytesIO):
        def close(self):
            data.append(self.getvalue())

    class Proc:
        def __init__(self):
            self.stdin, self.stdout = Pipe(), io.BytesIO(b"")

        def wait(self):
            return 0

        def kill(self):
            pass

    stand = Stand()
    stand.popen = lambda cmd, *a, **k: Proc()
    with faked(mod, stand, fake_push=False):
        mod.push_tar(CFG, ADDR, "D:\\teststand\\slot", [("a.txt", b"a")])
    assert len(stand.checks) == 1
    with tarfile.open(fileobj=io.BytesIO(data[-1]), mode="r|") as tar:
        assert [m.name for m in tar] == ["a.txt"]


# ---- e1aa7e6: secret-word folders and extensions, file-level links, the slot check without a transfer, tar -U

class Skip(Exception):
    pass


def test_c_secret_word_folders_and_secret_extensions_are_not_transferred():
    mod = load()
    secret = [f"{d}/data.json" for d in ("production_secrets", ".secrets", "app-secrets", "my_secrets",
                                         "credentials.example", "secrets.example", "credentials.template",
                                         "client_secret.json")]
    secret += ["db.secret", "master.secrets", "svc.credential", "svc.credentials"]
    kept = ["secret_store.py", "tools/secret_store.py", ".env.example"]
    stand, names = synced(mod, repo_with("hk_ts_c_names", secret + kept))
    assert names == set(kept) | {"README.md"}, names
    out = stand.out.getvalue()
    for rel in secret:
        assert f"teststand:   secret-named, not copied: {rel}\n" in out, (rel, out)


def unchanged_project(mod):
    project = plain_folder("hk_ts_c_same")
    write(project, "keep.py")
    st = (project / "keep.py").stat()
    return project, {"keep.py": f"{st.st_size}:{st.st_mtime_ns}"}, f"{CFG['root']}\\{mod.slot_name(project)}"


def recording_ps(calls, refuse):
    """A fake ps: a script for which refuse(script) is true answers REFUSED, every other one PLAIN."""
    def fake(cfg, addr, script, timeout=90):
        calls.append(script)
        if refuse(script):
            return subprocess.CompletedProcess([], 1, "REFUSED x is a link or junction\n", "")
        return subprocess.CompletedProcess([], 0, "PLAIN\n", "")
    return fake


def test_c_unchanged_sync_with_a_refused_slot_exits_4_without_a_transfer():
    mod = load()
    project, manifest, dest = unchanged_project(mod)
    stand, calls = Stand(manifest), []
    stand.ps = recording_ps(calls, lambda s: True)
    with faked(mod, stand):
        code = exit_code(lambda: mod.sync(CFG, ADDR, project, 50, plain=True))
    assert code == 4, code
    assert stand.transfers == [] and stand.ssh == [], (stand.transfers, stand.ssh)
    assert len(calls) == 1 and f"'{dest}'" in calls[0], calls


def test_c_unchanged_sync_with_a_plain_slot_runs_only_the_check():
    mod = load()
    project, manifest, dest = unchanged_project(mod)
    stand, calls, pushed = Stand(manifest), [], []
    plain = recording_ps(calls, lambda s: False)

    def ps(cfg, addr, script, timeout=90):
        done = plain(cfg, addr, script, timeout)
        return stand.read(script) if is_read(script) else done

    stand.ps, stand.push = ps, lambda *a: pushed.append(a)
    with faked(mod, stand):
        mod.sync(CFG, ADDR, project, 50, plain=True)
    assert pushed == [], pushed
    assert len(calls) == 2 and "'PLAIN'" in calls[0] and f"'{dest}'" in calls[0] and "Remove-Item" not in calls[0]
    assert calls[1] == mod.read_manifest_script(dest), calls[1]
    assert "(1 files, 0 sent, 0 removed)" in stand.out.getvalue(), stand.out.getvalue()


def test_c_run_no_sync_with_a_refused_slot_starts_nothing():
    """Only the slot is refused; _runs is plain, so the command file would be pushed without the slot check."""
    mod = load()
    project = plain_folder("hk_ts_c_nosync")
    write(project, "app.py")
    slot = f"'{CFG['root']}\\{mod.slot_name(project)}'"
    for extra in ([], ["--gpu"]):
        stand, calls = NoCopy(), []
        stand.ps = recording_ps(calls, lambda s: slot in s)
        cfg_file = plain_folder("hk_ts_cfg") / "teststand.json"
        cfg_file.write_text(json.dumps(CFG), encoding="utf-8")
        mod.CONFIG_PATH, mod.resolve = cfg_file, lambda cfg: ADDR
        saved, sys.argv = sys.argv, ["teststand.py", "run", str(project), "--no-sync", *extra, "--", "echo", "hi"]
        try:
            with faked(mod, stand, fake_push=False):
                code = exit_code(mod.main)
        finally:
            sys.argv = saved
        assert code == 4, (extra, code)
        assert stand.copies == [] and stand.ssh == [], (extra, stand.copies, stand.ssh)
        assert len(calls) == 1 and slot in calls[0], (extra, len(calls))  # no GPU lock was asked for either


def set_custom_reparse_point(path):
    """Put a real non-Microsoft reparse tag on a file. Needs no privilege (unlike a symbolic link)."""
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    k32.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                                    ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = k32.CreateFileW(str(path), 0x40000000, 0, None, 3, 0x02200000, None)
    assert handle != wintypes.HANDLE(-1).value, ctypes.WinError(ctypes.get_last_error())
    try:
        buf = (0x100).to_bytes(4, "little") + (4).to_bytes(2, "little") + bytes(2) + uuid.uuid4().bytes + b"test"
        got = wintypes.DWORD()
        ok = k32.DeviceIoControl(handle, 0x000900A4, buf, len(buf), None, 0, ctypes.byref(got), None)
        assert ok, ctypes.WinError(ctypes.get_last_error())
    finally:
        k32.CloseHandle(handle)
    assert os.lstat(path).st_file_attributes & 0x400, "precondition: the file is a reparse point"


def file_symlink(link, target):
    try:
        os.symlink(target, link)
    except OSError as exc:
        if getattr(exc, "winerror", None) != 1314:
            raise
        raise Skip("creating a file symbolic link needs a privilege this account lacks (WinError 1314)")


def test_c_check_script_refuses_a_file_symlink_inside_the_slot():
    mod, base = load(), plain_folder("hk_ts_c_sym")
    write(base, "outside.txt")
    write(base, "slot/sub/keep.txt")
    file_symlink(base / "slot" / "sub" / "a.txt", base / "outside.txt")
    code, err = checked(mod, base / "slot")
    assert code == 4 and "is a link or junction" in err, (code, err)


def test_c_check_script_refuses_a_file_reparse_point_inside_the_slot():
    mod = load()
    for rel in ("a.txt", "sub/deeper/a.txt"):
        base = plain_folder("hk_ts_c_rp")
        write(base, f"slot/{rel}")
        code, err = checked(mod, base / "slot")
        assert code is None, ("control: accepted while it is an ordinary file", code, err)
        link = base / "slot" / rel
        set_custom_reparse_point(link)
        try:
            code, err = checked(mod, base / "slot")
            assert code == 4 and "is a link or junction" in err and link.name in err, (rel, code, err)
        finally:
            os.remove(link)


def test_c_delete_script_refuses_a_file_that_is_a_reparse_point():
    mod = load()
    _, slot = box()
    write(slot, "link.txt")
    write(slot, "plain.txt")
    set_custom_reparse_point(slot / "link.txt")
    try:
        res = run_script(mod, slot, ["link.txt", "plain.txt"])
        assert res.returncode == 1 and "REFUSED link.txt" in res.stdout, (res.returncode, res.stdout, res.stderr)
        assert os.path.lexists(slot / "link.txt") and not (slot / "plain.txt").exists()
    finally:
        if os.path.lexists(slot / "link.txt"):
            os.remove(slot / "link.txt")


def test_c_delete_script_refuses_an_entry_that_is_itself_a_junction():
    mod = load()
    base, slot = box()
    write(base, "outside/target.txt")
    with junction(slot / "link", base / "outside"):
        res = run_script(mod, slot, ["link"])
        assert res.returncode == 1 and "REFUSED link" in res.stdout, (res.returncode, res.stdout, res.stderr)
        assert (base / "outside" / "target.txt").is_file()


def runner_copy_command(mod):
    """The remote command the real push_tar builds."""
    cmds = []

    class Pipe(io.BytesIO):
        def close(self):
            pass

    class Proc:
        def __init__(self, cmd, *a, **k):
            cmds.append(cmd[-1])
            self.stdin, self.stdout = Pipe(), io.BytesIO(b"")

        def wait(self):
            return 0

        def kill(self):
            pass

    stand = Stand()
    stand.popen = Proc
    with faked(mod, stand, fake_push=False):
        mod.push_tar(CFG, ADDR, "D:\\teststand\\slot", [("a.txt", b"a")])
    assert len(cmds) == 1
    return cmds[0]


def test_c_runner_extracts_with_unlink_first():
    cmd = runner_copy_command(load())
    assert cmd.endswith('&& tar -x -U -f - -C "D:\\teststand\\slot"'), cmd


def test_c_extraction_does_not_write_through_a_hard_link():
    mod, base = load(), plain_folder("hk_ts_c_hard")
    write(base, "outside.txt", "OUTSIDE\n")
    slot = base / "slot"
    slot.mkdir()
    os.link(base / "outside.txt", slot / "a.txt")
    assert os.path.samefile(base / "outside.txt", slot / "a.txt"), "precondition: hard link"
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w|", format=tarfile.PAX_FORMAT) as tar:
        info = tarfile.TarInfo("a.txt")
        info.size = 4
        tar.addfile(info, io.BytesIO(b"new\n"))
    flags = runner_copy_command(mod).split("&& tar ")[1].split(" -C ")[0].split()  # the runner's own tar flags
    res = REAL_RUN([r"C:\Windows\System32\tar.exe", *flags, "-C", str(slot)], input=stream.getvalue(),
                   capture_output=True, timeout=60)
    assert res.returncode == 0, res
    assert (base / "outside.txt").read_bytes() == b"OUTSIDE\n", "the outside file was overwritten"
    assert (slot / "a.txt").read_bytes() == b"new\n"


# ---- B1, D2: only a confirmed absence of the manifest means an empty slot

class Read(Stand):
    """The manifest read ends with a chosen exit code and output."""

    def __init__(self, rc, out):
        super().__init__()
        self.answer = (rc, out)

    def read(self, script):
        self.ssh.append(script)
        return subprocess.CompletedProcess([], self.answer[0], self.answer[1], "")


def _sync_refused(mod, project, stand):
    with faked(mod, stand):
        code = exit_code(lambda: mod.sync(CFG, ADDR, project, 50, plain=True))
    return code, len(stand.ssh), len(stand.transfers), len(stand.scripts) + len(stand.publishes)


def test_b1_marker_with_exit_0_is_an_empty_slot():
    mod, project, stand = load(), plain_folder("hk_ts_b1_absent"), Read(0, "TESTSTAND_NO_MANIFEST\r\n")
    write(project, "app.py")
    with faked(mod, stand):
        mod.sync(CFG, ADDR, project, 50, plain=True)
    assert set(stand.sent()) == {"app.py", mod.MANIFEST} and stand.scripts == [], (stand.sent(), stand.scripts)
    assert stand.ssh == [mod.read_manifest_script(f"{CFG['root']}\\{mod.slot_name(project)}")], stand.ssh


def test_b1_failed_manifest_read_exits_4_and_touches_nothing():
    mod, project = load(), plain_folder("hk_ts_b1_fail")
    write(project, "app.py")
    bad = []
    for rc, out in [(255, ""), (1, ""), (255, "TESTSTAND_NO_MANIFEST\r\n"), (255, '{"gone.py": "1:1"}'), (1, "{}"),
                    (1, "UNREADABLE UnauthorizedAccessException\r\n")]:
        stand = Read(rc, out)
        got = _sync_refused(mod, project, stand)
        if got != (4, 1, 0, 0) or "nothing was copied" not in stand.err.getvalue():
            bad.append((rc, out, got))
    assert not bad, f"(rc, out, (exit, reads, transfers, delete/publish calls)): {bad}"


def test_b1_d4_unparsable_manifest_exits_4_touches_nothing_and_does_not_advise_removing_the_folder():
    mod, project = load(), plain_folder("hk_ts_b1_damaged")
    write(project, "app.py")
    bad = []
    for out in ["{not json", '{"gone.py": "1:', "", "\r\n", "not found", "\ufffd\ufffd\x00",
                "TESTSTAND_NO_MANIFEST extra", '{"a": "1"}TESTSTAND_NO_MANIFEST']:
        stand = Read(0, out)
        got = _sync_refused(mod, project, stand)
        err = stand.err.getvalue()
        if got != (4, 1, 0, 0) or "is damaged; nothing was copied" not in err or "remove the folder" in err.lower():
            bad.append((out, got, err))
    assert not bad, f"(output, (exit, reads, transfers, delete/publish calls), message): {bad}"


@contextlib.contextmanager
def exclusively_open(path):
    """Open a file with share mode 0, so nothing else can read it. Needs no privilege."""
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = k32.CreateFileW(str(path), 0x80000000, 0, None, 3, 0x80, None)
    assert handle != wintypes.HANDLE(-1).value, ctypes.WinError(ctypes.get_last_error())
    try:
        yield
    finally:
        k32.CloseHandle(handle)


def read_for_real(mod, slot):
    return local_ps(CFG, ADDR, mod.read_manifest_script(str(slot)))


def test_d2_read_script_under_real_powershell_tells_absent_present_and_unreadable_apart():
    mod, base = load(), plain_folder("hk_ts_d2")
    slot = base / "slot"
    for case in ("parent folder absent", "file absent"):
        res = read_for_real(mod, slot)
        assert (res.returncode, res.stdout.strip()) == (0, "TESTSTAND_NO_MANIFEST"), (case, res)
        slot.mkdir(exist_ok=True)
    text = '{"a b.py": "1:2", "c.py": "3:4"}'
    write(slot, mod.MANIFEST, text)
    res = read_for_real(mod, slot)
    assert (res.returncode, res.stdout.strip()) == (0, text), res
    with exclusively_open(slot / mod.MANIFEST):
        res = read_for_real(mod, slot)
    assert res.returncode == 1 and "TESTSTAND_NO_MANIFEST" not in res.stdout, ("locked", res)
    (slot / mod.MANIFEST).unlink()
    (slot / mod.MANIFEST).mkdir()
    res = read_for_real(mod, slot)
    assert res.returncode == 1 and "TESTSTAND_NO_MANIFEST" not in res.stdout, ("folder", res)


# ---- D3: the new manifest is published by a rename, only when it parses

def publish_case(mod, name, old, new):
    slot = plain_folder(name)
    if old is not None:
        write(slot, mod.MANIFEST, old)
    if new is not None:
        write(slot, mod.MANIFEST_NEW, new)
    return slot, local_ps(CFG, ADDR, mod.publish_manifest_script(str(slot)))


def test_d3_publish_script_replaces_the_old_manifest_with_a_valid_new_one():
    mod = load()
    assert mod.MANIFEST_NEW == mod.MANIFEST + ".new" == ".teststand_manifest.json.new"
    for name, old in [("hk_ts_d3_ok", '{"old.py": "1:1"}'), ("hk_ts_d3_first", None)]:
        slot, res = publish_case(mod, name, old, '{"new.py": "2:2"}')
        assert res.returncode == 0 and "PUBLISHED" in res.stdout, (name, res)
        assert (slot / mod.MANIFEST).read_text(encoding="utf-8") == '{"new.py": "2:2"}', name
        assert not (slot / mod.MANIFEST_NEW).exists(), name


def test_d3_publish_script_keeps_the_old_manifest_when_the_new_one_does_not_parse():
    mod, old, bad = load(), '{"old.py": "1:1"}', []
    for i, new in enumerate(['{"new.py": "2:', "{not json", "garbage", None, "", "   \n", "null",
                             "42", "[1,2]", '"x"', "[]", "true", '[{"a.py": "1:1"}]']):
        slot, res = publish_case(mod, f"hk_ts_d3_bad{i}", old, new)
        kept = (slot / mod.MANIFEST).read_text(encoding="utf-8")
        if res.returncode != 1 or "PUBLISHED" in res.stdout or kept != old:
            bad.append((new, res.returncode, res.stdout.strip()[:80], kept))
    assert not bad, f"(new manifest text, exit, output, manifest afterwards): {bad}"


def test_e7_publish_script_keeps_a_locked_old_manifest():
    mod, old = load(), '{"old.py": "1:1"}'
    slot = plain_folder("hk_ts_e7_locked")
    write(slot, mod.MANIFEST, old)
    write(slot, mod.MANIFEST_NEW, '{"new.py": "2:2"}')
    with exclusively_open(slot / mod.MANIFEST):
        res = local_ps(CFG, ADDR, mod.publish_manifest_script(str(slot)))
    assert res.returncode == 1 and "REFUSED" in res.stdout and "PUBLISHED" not in res.stdout, res
    assert (slot / mod.MANIFEST).read_text(encoding="utf-8") == old


def test_d3_e7_sync_exits_4_and_says_what_is_known_when_a_publish_does_not_confirm():
    mod, project = load(), plain_folder("hk_ts_d3_sync")
    write(project, "app.py")
    refused, unknown = "the earlier one is kept", "it may or may not be in place"
    cases = [(1, "REFUSED bad json\n", refused), (0, "REFUSED x\n", refused), (1, "", unknown), (255, "", unknown),
             (0, "", unknown), (1, "PUBLISHED\n", unknown)]
    bad = []
    for which in (1, 2):  # the interim publish, then the final one
        for rc, out, said in cases:
            stand, seen = Stand(), []

            def ps(cfg, addr, script, timeout=90, stand=stand, seen=seen, which=which, answer=(rc, out)):
                if is_publish(script):
                    seen.append(script)
                    if len(seen) == which:
                        return subprocess.CompletedProcess([], answer[0], answer[1], "")
                return Stand.ps(stand, cfg, addr, script)

            stand.ps = ps
            with faked(mod, stand):
                code = exit_code(lambda: mod.sync(CFG, ADDR, project, 50, plain=True))
            err = stand.err.getvalue()
            other = unknown if said == refused else refused
            transfers = 1 if which == 1 else 3  # a failed interim publish starts no file copy
            if code != 4 or len(seen) != which or len(stand.transfers) != transfers or said not in err or other in err:
                bad.append((which, rc, out, code, len(seen), len(stand.transfers), err))
    assert not bad, f"(publish, rc, out, exit, publishes, transfers, message): {bad}"


def test_d3_failed_manifest_transfer_exits_4_without_a_publish():
    mod, project = load(), plain_folder("hk_ts_d3_transfer")
    write(project, "app.py")
    for which, transfers, publishes in [(1, 1, 0), (2, 3, 1)]:  # the interim manifest, then the final one
        stand, manifests = Stand(), []

        def push(cfg, addr, dest, members, stand=stand, manifests=manifests, which=which):
            stand.push_ok(cfg, addr, dest, members)
            if [n for n, _ in members] == [mod.MANIFEST_NEW]:
                manifests.append(1)
                if len(manifests) == which:
                    mod.fail("copy to stand failed", 4)

        stand.push_ok, stand.push = stand.push, push
        with faked(mod, stand):
            code = exit_code(lambda: mod.sync(CFG, ADDR, project, 50, plain=True))
        assert code == 4 and len(stand.transfers) == transfers and len(stand.publishes) == publishes, (
            which, code, len(stand.transfers), len(stand.publishes))


# ---- B2: the manifest goes alone, after the copy and the removal both succeeded

def _ordered(mod, stand, events, push_fails=False, remove=(0, "")):
    def push(cfg, addr, dest, members):
        events.append(tuple(sorted(n for n, _ in members)))
        if push_fails and events[-1] != (mod.MANIFEST_NEW,):  # the file copy fails, not a manifest
            mod.fail("copy to stand failed", 4)

    def ps(cfg, addr, script, timeout=90):
        if "'PLAIN'" in script:
            return subprocess.CompletedProcess([], 0, "PLAIN\n", "")
        if is_read(script):
            return stand.read(script)
        if is_publish(script):
            assert script == mod.publish_manifest_script(f"{CFG['root']}\\{mod.slot_name(stand.project)}")
            events.append("publish")
            return subprocess.CompletedProcess([], 0, "PUBLISHED\n", "")
        assert script == mod.remove_script(f"{CFG['root']}\\{mod.slot_name(stand.project)}")
        events.append("remove")
        return subprocess.CompletedProcess([], remove[0], remove[1], "")

    stand.push, stand.ps = push, ps


def _b2(name, manifest={"gone.py": "1:1"}, **kw):
    mod, project, stand, events = load(), plain_folder(name), Stand(manifest), []
    write(project, "app.py")
    stand.project = project
    _ordered(mod, stand, events, **kw)
    with faked(mod, stand):
        code = exit_code(lambda: mod.sync(CFG, ADDR, project, 50, plain=True))
    return mod, code, events


def test_b2_d3_order_is_files_then_removal_then_new_manifest_alone_then_publish():
    mod, code, events = _b2("hk_ts_b2_order")
    assert code is None, code
    interim = [(mod.MANIFEST_NEW,), "publish"]
    assert events == interim + [(mod.DELETE_LIST, "app.py"), "remove", (mod.MANIFEST_NEW,), "publish"], events


def test_b2_failed_file_copy_sends_no_manifest_and_removes_nothing():
    mod, code, events = _b2("hk_ts_b2_copy", push_fails=True)
    assert code == 4 and events == [(mod.MANIFEST_NEW,), "publish", (mod.DELETE_LIST, "app.py")], (code, events)


def test_b2_failed_or_refused_removal_sends_no_manifest():
    for i, answer in enumerate([(1, ""), (255, ""), (0, "REFUSED gone.py (x)\n"), (1, "REFUSED gone.py (x)\n")]):
        mod, code, events = _b2(f"hk_ts_b2_rm{i}", remove=answer)
        assert code == 4 and events == [(mod.MANIFEST_NEW,), "publish", (mod.DELETE_LIST, "app.py"), "remove"], (
            answer, code, events)


def test_b2_real_push_tar_with_a_failing_remote_copy_starts_nothing_after_it():
    mod, project = load(), plain_folder("hk_ts_b2_real")
    write(project, "app.py")
    for failing, publishes in [(1, 0), (2, 1)]:  # the interim manifest copy, then the file copy
        stand, started = Stand(), []

        class Pipe(io.BytesIO):
            def close(self):
                pass

        class Proc:
            def __init__(self, started=started, failing=failing):
                started.append(self)
                self.stdin, self.stdout = Pipe(), io.BytesIO(b"")
                self.code = 1 if len(started) == failing else 0

            def wait(self):
                return self.code

            def kill(self):
                pass

        stand.popen = lambda cmd, *a, **k: Proc() if cmd[0] == "ssh" else REAL_POPEN(cmd, *a, **k)
        with faked(mod, stand, fake_push=False):
            code = exit_code(lambda: mod.sync(CFG, ADDR, project, 50, plain=True))
        assert code == 4 and len(started) == failing and len(stand.publishes) == publishes, (
            failing, code, len(started), len(stand.publishes))


# ---- E4: the interim manifest remembers what a failed sync may have copied

def test_e4_interim_manifest_holds_the_old_entries_and_pending_for_each_file_to_copy():
    mod, project = load(), plain_folder("hk_ts_e4_interim")
    for rel in ("keep.py", "changed.py", "added.py"):
        write(project, rel)
    st = (project / "keep.py").stat()
    keep = f"{st.st_size}:{st.st_mtime_ns}"
    stand = Stand({"keep.py": keep, "changed.py": "0:0", "gone.py": "1:1"})
    with faked(mod, stand):
        mod.sync(CFG, ADDR, project, 50, plain=True)
    assert mod.PENDING == "pending"
    interim = json.loads(stand.transfers[0][1][mod.MANIFEST_NEW])
    assert interim == {"keep.py": keep, "changed.py": "pending", "gone.py": "1:1", "added.py": "pending"}, interim
    assert set(stand.sent()) == {"changed.py", "added.py", mod.DELETE_LIST, mod.MANIFEST}
    assert set(json.loads(stand.sent()[mod.MANIFEST])) == {"keep.py", "changed.py", "added.py"}


def test_e4_removal_only_sync_publishes_no_interim_manifest():
    mod, project, stand = load(), plain_folder("hk_ts_e4_removal"), None
    write(project, "keep.py")
    st = (project / "keep.py").stat()
    stand = Stand({"keep.py": f"{st.st_size}:{st.st_mtime_ns}", "gone.py": "1:1"})
    with faked(mod, stand):
        mod.sync(CFG, ADDR, project, 50, plain=True)
    assert set(stand.sent()) == {mod.DELETE_LIST, mod.MANIFEST} and stand.log == ["transfer", "transfer", "publish"]


class BreakingStand(LocalStand):
    """The first file copy writes only a.py and then fails, like a dropped connection."""

    def __init__(self, mod, dest):
        super().__init__(dest, None)
        self.mod, self.broken = mod, True

    def push(self, cfg, addr, dest, members):
        if self.broken and any(name == "a.py" for name, _ in members):
            self.broken = False
            super().push(cfg, addr, dest, [m for m in members if m[0] == "a.py"])
            self.mod.fail("copy to stand failed", 4)
        super().push(cfg, addr, dest, members)


def test_e4_after_a_failed_copy_the_next_sync_resends_and_removes_the_copied_then_deleted_file():
    mod, project, top = load(), plain_folder("hk_ts_e4_proj"), plain_folder("hk_ts_e4_root")
    write(project, "a.py", "a\n")
    write(project, "b.py", "b\n")
    cfg, dest = dict(CFG, root=str(top)), top / mod.slot_name(project)
    stand = BreakingStand(mod, dest)
    with faked(mod, stand):
        code = exit_code(lambda: mod.sync(cfg, ADDR, project, 50, plain=True))
    assert code == 4 and (dest / "a.py").is_file() and not (dest / "b.py").exists(), code
    assert json.loads((dest / mod.MANIFEST).read_text(encoding="utf-8")) == {"a.py": "pending", "b.py": "pending"}
    (project / "a.py").unlink()
    before = len(stand.transfers)
    with faked(mod, stand):
        mod.sync(cfg, ADDR, project, 50, plain=True)
    second = [m for _, m in stand.transfers[before:]]
    assert [sorted(m) for m in second] == [[mod.MANIFEST_NEW], [mod.DELETE_LIST, "b.py"], [mod.MANIFEST_NEW]], second
    assert second[1][mod.DELETE_LIST] == b"a.py", second[1]
    left = sorted(p.name for p in dest.iterdir())
    assert left == [mod.MANIFEST, "b.py"], left
    assert set(json.loads((dest / mod.MANIFEST).read_text(encoding="utf-8"))) == {"b.py"}


# ---- E5: a rename in letter case only is the same file on the stand

def test_e5_case_only_rename_is_resent_and_never_removed():
    mod, project = load(), plain_folder("hk_ts_e5")
    write(project, "old_helper.py")
    write(project, "pkg/mod.py")
    sig = {rel: f"{(project / rel).stat().st_size}:{(project / rel).stat().st_mtime_ns}"
           for rel in ("old_helper.py", "pkg/mod.py")}
    stand = Stand({"Old_Helper.py": sig["old_helper.py"], "Pkg/Mod.py": sig["pkg/mod.py"], "Gone.py": "1:1"})
    with faked(mod, stand):
        mod.sync(CFG, ADDR, project, 50, plain=True)
    sent = stand.sent()
    assert set(sent) == {"old_helper.py", "pkg/mod.py", mod.DELETE_LIST, mod.MANIFEST}, set(sent)
    assert sent[mod.DELETE_LIST] == b"Gone.py", sent[mod.DELETE_LIST]
    interim = json.loads(stand.transfers[0][1][mod.MANIFEST_NEW])
    assert interim == {"old_helper.py": "pending", "pkg/mod.py": "pending", "Gone.py": "1:1"}, interim
    assert set(json.loads(sent[mod.MANIFEST])) == {"old_helper.py", "pkg/mod.py"}


# ---- E6: the stand's bookkeeping names are never copied from the project

BOOKKEEPING = [".teststand_manifest.json", ".teststand_manifest.json.new", ".teststand_delete.txt"]


def test_e6_project_files_with_the_bookkeeping_names_are_never_copied():
    mod = load()
    plain = plain_folder("hk_ts_e6_plain")
    for rel in BOOKKEEPING + ["app.py"]:
        write(plain, rel, "not a manifest\n")
    repo = repo_with("hk_ts_e6_git", BOOKKEEPING + ["app.py"])
    for project, kw, expected in [(plain, {"plain": True}, {"app.py"}), (repo, {}, {"app.py", "README.md"})]:
        stand, names = synced(mod, project, **kw)
        assert names == expected, names
        assert set(json.loads(stand.sent()[mod.MANIFEST])) == expected


def test_e6_bookkeeping_names_in_another_letter_case_are_never_copied():
    """The stand's file system ignores case, so these are the same files there."""
    mod, project = load(), plain_folder("hk_ts_e6_case")
    for rel in [n.upper() for n in BOOKKEEPING] + ["app.py"]:
        write(project, rel, "not a manifest\n")
    _, names = synced(mod, project, plain=True)
    assert names == {"app.py"}, names


# ---- B3: an unreadable local file closes the remote stdin before the output is read

def test_b3_oserror_while_adding_a_file_closes_stdin_and_exits_4():
    """A real child that, like the stand's tar, answers only after its stdin is closed. Without the close the
    copy limit kills it, and its answer is missing."""
    mod, stand, procs = load(), Stand(), []
    mod.COPY_LIMIT_SEC = 20
    child = "import sys; sys.stdin.buffer.read(); print('saw end of input')"

    def popen(cmd, *a, **k):
        procs.append(REAL_POPEN([sys.executable, "-I", "-c", child], **k))
        return procs[-1]

    stand.popen = popen
    missing = plain_folder("hk_ts_b3") / "vanished.py"
    try:
        with faked(mod, stand, fake_push=False):
            code = exit_code(lambda: mod.push_tar(CFG, ADDR, "D:\\teststand\\slot", [("a", b"a"), ("v", missing)]))
    finally:
        for p in procs:
            p.kill()
            p.wait()
    err = stand.err.getvalue()
    assert code == 4 and len(procs) == 1, (code, len(procs))
    assert "saw end of input" in err and "vanished.py" in err, err


# ---- venv: it creates and changes only the project's own environment <root>\_venvs\<slot>

def venv_cli(extra=None, answer=None, cfg=CFG, known=False, setup=None):
    """`venv <project> --plain [--venv extra(own, slot)]`; returns (exit code, stand, link-check scripts, installs).
    `own` is <root>\\_venvs\\<slot> with backslashes; setup(own) runs before the command."""
    mod, project = load(), plain_folder("hk_ts_venv")
    write(project, "app.py")
    cfg = dict(cfg, known_venvs={project.name: "C:\\ai-worker\\venv"}) if known else cfg
    cfg_file = plain_folder("hk_ts_cfg") / "teststand.json"
    cfg_file.write_text(json.dumps(cfg), encoding="utf-8")
    mod.CONFIG_PATH, mod.resolve = cfg_file, lambda c: ADDR
    slot = mod.slot_name(project.resolve())
    own = cfg["root"].replace("/", "\\").rstrip("\\") + "\\_venvs\\" + slot
    if setup:
        setup(own)
    stand, checks, installs = Stand(), [], []
    plain = stand.ps

    def ps(c, addr, script, timeout=90):
        if "Assert-Plain" in script and "\\_venvs" in script:
            checks.append(script)
            return answer(c, addr, script) if answer else subprocess.CompletedProcess([], 0, "PLAIN\n", "")
        return plain(c, addr, script, timeout)

    stand.ps = ps
    mod.run_remote = lambda *a, **k: installs.append(a) or 0
    option = ["--venv", extra(own, slot)] if extra else []
    saved, sys.argv = sys.argv, ["teststand.py", "venv", str(project), "--plain", *option]
    try:
        with faked(mod, stand):
            code = exit_code(lambda: sys.exit(mod.main()))
    finally:
        sys.argv = saved
    stand.slot, stand.own = slot, own
    return code, stand, checks, installs


# every value that is not the project's own environment; another name under _venvs is another project's environment
BAD_VENVS = [lambda own, slot, v=v: v for v in (
    "C:\\ai-worker\\venv", "D:\\teststand", "D:\\teststand\\_venvs", "D:\\teststand\\_venvs\\",
    "D:\\teststand\\_venvs\\env", "D:\\teststand\\_venvs\\other-0123abcd", "D:\\teststand\\_venvs\\a\\b",
    "D:\\teststand\\_venvs\\..\\x", "D:\\teststand\\_venvs\\..", "D:\\teststand\\_venvs\\a b",
    "D:\\teststand\\_venvs\\a'b", "D:\\teststand\\_venvs2\\a")] + [
    lambda own, slot: own + "x", lambda own, slot: own[:-1], lambda own, slot: own + "\\Lib",
    lambda own, slot: own + "\\..\\other", lambda own, slot: "D:\\teststand\\" + slot,
    lambda own, slot: "E:" + own[2:]]


def test_g2_venv_outside_the_own_environment_exits_2_and_sends_nothing():
    for bad in BAD_VENVS:
        code, stand, checks, installs = venv_cli(bad)
        sent = (stand.ssh, stand.checks, stand.transfers, stand.publishes, checks, installs)
        assert code == 2 and not any(sent), (bad(stand.own, stand.slot), code, stand.log, len(checks), len(installs))


def test_g2_venv_naming_the_own_environment_is_checked_and_installed_there():
    for good in (lambda own, slot: own, lambda own, slot: own.upper(), lambda own, slot: own.replace("\\", "/"),
                 lambda own, slot: own + "\\", lambda own, slot: own.replace("\\", "/") + "/"):
        code, stand, checks, installs = venv_cli(good)
        given = good(stand.own, stand.slot)
        assert code == 0 and len(checks) == 1 and len(installs) == 1, (given, code, len(checks), len(installs))
        assert f"Assert-Plain '{stand.own}'" in checks[0], (given, checks[0][-300:])
        assert f"Assert-NoLinks '{stand.own}'" in checks[0], (given, checks[0][-300:])
        assert f'-m venv "{stand.own}"' in "\n".join(installs[0][3]), installs[0][3]


def test_g2_venv_without_the_option_uses_the_own_slot_folder_not_a_known_environment():
    code, stand, checks, installs = venv_cli(known=True)
    assert code == 0 and len(installs) == 1, (code, len(installs))
    body = "\n".join(installs[0][3])
    assert f'-m venv "D:\\teststand\\_venvs\\{stand.slot}"' in body and "ai-worker" not in body, body


def test_h1_root_written_with_forward_slashes_works_for_the_default_call():
    code, stand, checks, installs = venv_cli(cfg=dict(CFG, root="D:/teststand"))
    assert code == 0 and len(checks) == 1 and len(installs) == 1, (code, stand.err.getvalue())
    assert f'-m venv "D:\\teststand\\_venvs\\{stand.slot}"' in "\n".join(installs[0][3]), installs[0][3]


def test_g2_venv_refused_link_check_exits_4_and_sends_no_install():
    for rc, out in ((1, "REFUSED x is a link or junction\n"), (1, "PLAIN\n"), (0, "REFUSED x\n"), (255, "")):
        answer = lambda *a, rc=rc, out=out: subprocess.CompletedProcess([], rc, out, "")
        code, stand, checks, installs = venv_cli(answer=answer)
        assert code == 4 and len(checks) == 1 and installs == [], (rc, out, code, len(installs))


def test_h2_venv_link_check_under_real_powershell_refuses_links_at_and_inside_the_environment():
    """exists: plain tree; absent: not created yet; linked: the folder is a junction; inside: a junction deep in it."""
    for case, want_code, want_rc in (("exists", 0, 0), ("absent", 0, 0), ("linked", 4, 1), ("inside", 4, 1)):
        root, outside = plain_folder("hk_ts_venv_root"), plain_folder("hk_ts_venv_outside")
        write(outside, "victim.txt")
        (root / "_venvs").mkdir()
        made, results = [], []

        def setup(own, case=case):
            env = Path(own)
            if case == "exists":
                write(env, "Lib/site-packages/pkg/__init__.py")
            elif case in ("linked", "inside"):
                link = env if case == "linked" else env / "Lib" / "site-packages"
                link.parent.mkdir(parents=True, exist_ok=True)
                made.append(junction(link, outside))
                made[-1].__enter__()

        def answer(c, addr, script):
            results.append(local_ps(c, addr, script))
            return results[-1]

        try:
            code, stand, checks, installs = venv_cli(answer=answer, cfg=dict(CFG, root=str(root)), setup=setup)
        finally:
            for ctx in made:
                ctx.__exit__(None, None, None)
        done = results[0]
        assert done.returncode == want_rc, (case, done.returncode, done.stdout, done.stderr)
        assert ("PLAIN" in done.stdout) == (want_rc == 0) and ("REFUSED" in done.stdout) == (want_rc == 1), (case, done.stdout)
        assert code == want_code and len(installs) == (0 if want_code else 1), (case, code, stand.err.getvalue())
        assert (outside / "victim.txt").is_file()


def test_g2_run_command_venv_option_is_not_restricted():
    mod, project = load(), plain_folder("hk_ts_venv_run")
    write(project, "app.py")
    ran = []
    mod.run_remote = lambda *a, **k: ran.append(a) or 0
    stand = Stand()
    code = cli(mod, stand, ["run", str(project), "--plain", "--venv", "C:\\ai-worker\\venv", "--", "echo"])
    assert code == 0 and len(ran) == 1 and ran[0][4] == "C:\\ai-worker\\venv", (code, ran, stand.err.getvalue())


if __name__ == "__main__":
    failed = skipped = 0
    tests = [(n, f) for n, f in list(globals().items()) if n.startswith("test_") and callable(f)]
    for name, fn in tests:
        try:
            fn()
            print(f"PASS {name}")
        except Skip as exc:
            skipped += 1
            print(f"SKIPPED {name}: {exc}")
        except (Exception, SystemExit) as exc:
            failed += 1
            print(f"FAIL {name}: {type(exc).__name__}: {exc}")
    print(f"{len(tests) - failed - skipped} passed, {failed} failed, {skipped} skipped, {len(tests)} total")
    sys.exit(1 if failed else 0)
