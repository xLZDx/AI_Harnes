"""HK-TESTSTAND.1 safety: secrets never go to the stand (F01), deletion on the stand stays inside the slot (F02).
Run: C:\\Python314\\python.exe -I tests/test_hk_teststand_safety.py
Commit under test: b445cac.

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


class Stand:
    """Fake stand: answers the manifest read, records every ssh call, transfer and delete script."""

    def __init__(self, manifest=None):
        self.manifest = manifest  # None: the stand has no manifest yet; bytes are returned verbatim
        self.ssh, self.transfers, self.scripts, self.checks = [], [], [], []

    def run(self, cmd, *a, **k):
        if cmd[0] != "ssh":
            return REAL_RUN(cmd, *a, **k)
        self.ssh.append(cmd[-1])
        assert cmd[-1].startswith('type "'), f"unexpected ssh command: {cmd[-1]}"
        if self.manifest is None:
            return subprocess.CompletedProcess(cmd, 1, b"", b"not found")
        body = self.manifest if isinstance(self.manifest, bytes) else json.dumps(self.manifest).encode()
        return subprocess.CompletedProcess(cmd, 0, body, b"")

    def popen(self, cmd, *a, **k):
        assert cmd[0] != "ssh", f"unexpected ssh process: {cmd[-1]}"
        return REAL_POPEN(cmd, *a, **k)

    def push(self, cfg, addr, dest, members):
        self.transfers.append((dest, {n: (s if isinstance(s, bytes) else s.read_bytes()) for n, s in members}))

    def ps(self, cfg, addr, script, timeout=90):
        if "'PLAIN'" in script:  # the destination check of push_tar
            self.checks.append(script)
            return subprocess.CompletedProcess([], 0, "PLAIN\n", "")
        self.scripts.append(script)
        return subprocess.CompletedProcess([], 0, "", "")

    def sent(self):
        assert len(self.transfers) == 1, f"expected one transfer, got {len(self.transfers)}"
        return self.transfers[0][1]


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
    assert len(streams) == 1
    with tarfile.open(fileobj=io.BytesIO(streams[0].stdin.getvalue()), mode="r|") as tar:
        names = [m.name for m in tar]
    assert set(names) == set(ORDINARY) | {"README.md", ".gitignore", mod.MANIFEST}, names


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
    assert stand.ssh == [] and stand.transfers == [] and stand.scripts == [], stand.ssh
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
        stand = Stand({"gone.py": "1:1"})
        stand.ps = lambda *a, **k: subprocess.CompletedProcess([], rc, out, "")
        with faked(mod, stand):
            code = exit_code(lambda: mod.sync(CFG, ADDR, project, 50, plain=True))
        assert code == 4, (rc, out, code)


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
        self.scripts.append(script)
        return local_ps(cfg, addr, script)


def local_sync_setup(mod):
    project, root = plain_folder("hk_ts_e2e"), plain_folder("hk_ts_e2e_root")
    write(project, "keep.py")
    write(project, "pkg/changed.py", "new\n")
    dest = root / mod.slot_name(project)
    for rel in ["keep.py", "pkg/changed.py", "pkg/gone.py", "pkg/unlisted.log"]:
        write(dest, rel, "old\n")
    st = (project / "keep.py").stat()
    manifest = {"keep.py": f"{st.st_size}:{st.st_mtime_ns}", "pkg/changed.py": "0:0", "pkg/gone.py": "1:1"}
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


if __name__ == "__main__":
    failed = 0
    tests = [(n, f) for n, f in list(globals().items()) if n.startswith("test_") and callable(f)]
    for name, fn in tests:
        try:
            fn()
            print(f"PASS {name}")
        except (Exception, SystemExit) as exc:
            failed += 1
            print(f"FAIL {name}: {type(exc).__name__}: {exc}")
    print(f"{len(tests) - failed} passed, {failed} failed, {len(tests)} total")
    sys.exit(1 if failed else 0)
