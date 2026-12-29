#!/usr/bin/env python3
"""Run project commands on the shared test stand (the second laptop, GPU + CPU).

Usage (from any project, with any Python 3.9+; standard library only):

    python ~/.claude/tools/teststand.py status
    python ~/.claude/tools/teststand.py sync  <project_dir>
    python ~/.claude/tools/teststand.py venv  <project_dir> [-r requirements.txt] [--pip "pkg ..."]
    python ~/.claude/tools/teststand.py run   <project_dir> [--gpu] [--timeout 1800] -- <command>

What it does:
  * picks the first reachable local-network address of the stand from ~/.claude/teststand.json;
  * sync copies only changed files (git-tracked plus untracked-not-ignored) into <root>\\<slot> on the stand, one slot per local checkout path, and removes files that
    disappeared locally. Never copied: files git ignores (also when git still tracks them), files
    whose name looks like a secret (.env, private keys, credential files), and anything reached
    through a link or junction. A git checkout that git cannot list is refused, and a folder
    outside git is copied only with --plain. The name filter is a safeguard, not proof that the
    copied files hold no secret: keep secrets out of tracked files;
  * run syncs, then runs the command in the slot with the slot's virtual environment first on
    PATH, streams the output, saves a local log and exits with the remote exit code;
  * --gpu takes an exclusive GPU lock on the stand so two GPU runs never overlap; a lock whose
    owner process is gone is taken over;
  * run --local --heavy takes one of the places for heavy CPU runs on this machine (long test files, builds) and
    waits when all are taken; a run without --heavy never waits. The number of places is "heavy_slots" in
    teststand.json. A place is a file lock that Windows drops when its owner ends in any way, so a crashed owner
    frees it. The order of arrival is not kept: a free place goes to whoever asks first;
  * --timeout kills only this run's own process tree on the stand (exit code 124).

It never touches other processes on the stand and never copies ignored files or secret-named files.
It writes and deletes on the stand only inside the slot of the project being synced, and refuses a
slot, a stand root or a folder inside the slot that is a link or junction.
"""
from __future__ import annotations

import argparse
import base64
import errno
import hashlib
import io
import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from pathlib import Path

CONFIG_PATH = Path(os.environ.get("TESTSTAND_CONFIG", Path.home() / ".claude" / "teststand.json"))
MANIFEST = ".teststand_manifest.json"
DELETE_LIST = ".teststand_delete.txt"
NO_MANIFEST = "TESTSTAND_NO_MANIFEST"
MANIFEST_NEW = MANIFEST + ".new"
PENDING = "pending"  # manifest signature of a file whose copy is not confirmed yet; never equals a real one
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".pytest_cache", ".mypy_cache"}
STALE_LOCK_SEC = 120
COPY_LIMIT_SEC = 900
# Names that are never copied to the stand, whether git tracks them or not (the stand is shared).
SECRET_NAME_RE = re.compile(
    r"""^(?:\.env(?:\..*)?|.*\.env|\.envrc|kubeconfig|\.netrc|_netrc|\.npmrc|\.pypirc|\.git-credentials|\.htpasswd
        |id_(?:rsa|dsa|ecdsa|ed25519)(?:\..*)?|.*\.(?:pem|key|pfx|p12|jks|keystore|kdbx|ppk|secrets?|credentials?)
        |service[._-]?account.*\.json)$""", re.IGNORECASE | re.VERBOSE)
SECRET_WORDS = {"secret", "secrets", "credential", "credentials"}
SECRET_DATA_EXT = {"", ".json", ".yaml", ".yml", ".toml", ".ini", ".txt", ".cfg", ".conf", ".xml", ".csv",
                   ".properties"}
SECRET_TEMPLATE_RE = re.compile(r"\.(?:example|sample|template|dist)$", re.IGNORECASE)
REPARSE_POINT = 0x400  # Windows file attribute of a junction, symlink or other reparse point
# PowerShell used on the stand before anything is written or deleted there. Assert-Plain refuses a path with a
# link or junction anywhere from the drive down; Assert-NoLinks refuses any link or junction, file or folder,
# inside a folder.
PS_LINK_GUARD = """$ErrorActionPreference='Stop'
function Assert-Plain($p) { $q=[IO.Path]::GetFullPath($p)
  while ($q) { try { $a=[IO.File]::GetAttributes($q) } catch [IO.FileNotFoundException],[IO.DirectoryNotFoundException] { $a=$null }
    if ($a -ne $null -and ($a -band [IO.FileAttributes]::ReparsePoint)) { throw "$q is a link or junction" }
    $q = Split-Path -Parent $q } }
function Assert-NoLinks($d) { if (-not [IO.Directory]::Exists($d)) { return }
  $s = New-Object System.Collections.Stack; $s.Push($d)
  while ($s.Count) { foreach ($x in (New-Object IO.DirectoryInfo($s.Pop())).GetFileSystemInfos()) {
    if ($x.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "$($x.FullName) is a link or junction" }
    if ($x.Attributes -band [IO.FileAttributes]::Directory) { $s.Push($x.FullName) } } } }
"""


def fail(message: str, code: int = 2) -> "None":
    print(f"teststand: {message}", file=sys.stderr)
    sys.exit(code)


def load_config() -> dict:
    if not CONFIG_PATH.is_file():
        fail(f"config not found: {CONFIG_PATH}")
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    for key in ("user", "addresses", "identity", "root"):
        if not cfg.get(key):
            fail(f"config key missing: {key}")
    cfg["identity"] = str(Path(cfg["identity"]).expanduser())
    cfg["root"] = cfg["root"].rstrip("\\/")
    return cfg


def lookup_name(hostname: str, limit: float = 5.0) -> list:
    """Resolve a host name with a time limit (the system resolver has none and can stall)."""
    found: list = []

    def work() -> None:
        try:
            found.extend(info[4][0] for info in socket.getaddrinfo(hostname, 22, socket.AF_INET))
        except OSError:
            pass

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    thread.join(limit)
    return [] if thread.is_alive() else list(found)


def only_lan(addresses: list) -> list:
    result = []
    for addr in addresses:
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            continue
        if ip.version == 4 and ip.is_private and not ip.is_loopback and not ip.is_link_local and addr not in result:
            result.append(addr)
    return result


def discover(cfg: dict) -> list:
    """Fallback when the configured addresses do not answer: find the laptop by name, then by MAC address.

    The router may hand the laptop a new address. Only private local-network IPv4 addresses are accepted, and
    whichever address answers must still present the pinned host key.
    """
    found = lookup_name(cfg["hostname"]) if cfg.get("hostname") else []
    macs = {m.lower().replace(":", "-") for m in cfg.get("macs", [])}
    if macs:
        try:
            table = subprocess.run(["arp", "-a"], capture_output=True, text=True, timeout=10).stdout
        except (OSError, subprocess.SubprocessError):
            table = ""
        for line in table.splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[1].lower() in macs:
                found.append(parts[0])
    return only_lan(found)


def first_open(addresses: list) -> str:
    for addr in addresses:
        try:
            with socket.create_connection((addr, 22), timeout=3):
                return addr
        except OSError:
            continue
    return ""


def resolve(cfg: dict) -> str:
    forced = os.environ.get("TESTSTAND_ADDR")
    candidates = [forced] if forced else only_lan(cfg["addresses"])
    addr = first_open(candidates)
    if not addr and not forced:
        extra = [a for a in discover(cfg) if a not in candidates]
        candidates += extra
        addr = first_open(extra)
    if addr:
        return addr
    fail("stand unreachable on the local network (tried " + ", ".join(candidates) +
         ", port 22); is the laptop on and in the same network?", 3)


def ssh_base(cfg: dict, addr: str) -> list:
    base = ["ssh", "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=yes",
            "-o", "ConnectTimeout=8", "-o", "ServerAliveInterval=30", "-i", cfg["identity"]]
    if cfg.get("host_key_alias"):
        # The stand's key is pinned under one name, so a new address cannot be answered by another machine.
        base += ["-o", f"HostKeyAlias={cfg['host_key_alias']}"]
    return base + [f"{cfg['user']}@{addr}"]


def ps(cfg: dict, addr: str, script: str, timeout: int = 90) -> subprocess.CompletedProcess:
    """Run a short PowerShell script on the stand."""
    script = "$ProgressPreference='SilentlyContinue'\n" + script
    enc = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    if len(enc) > 7800:
        raise ValueError("remote script too long for one command line")
    return subprocess.run(ssh_base(cfg, addr) + [f"powershell -NoProfile -NonInteractive -EncodedCommand {enc}"],
                          capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)


def slot_name(project: Path) -> str:
    digest = hashlib.sha1(str(project).lower().encode("utf-8")).hexdigest()[:8]
    return re.sub(r"[^A-Za-z0-9._-]", "_", project.name) + "-" + digest


def project_dir(raw: str) -> Path:
    path = Path(raw).resolve()
    if not path.is_dir():
        fail(f"not a directory: {raw}")
    return path


def is_secret_name(rel: str) -> bool:
    """True when the path names a secret: a secret-named folder anywhere in it, or a secret-named file.

    Only a file may be a template (.env.example, credentials.json.sample); a folder never is, and a folder counts
    as soon as its name, with any template ending removed, is a secret name or holds the word secret(s) or
    credential(s) (production_secrets, credentials.example, client_secret.json). A file whose name holds one of
    these words counts when it is a data file (json, yaml, ini, no extension ...), so code such as
    secret_store.py is still copied.
    """
    parts = rel.split("/")
    for folder in parts[:-1]:
        name = folder.lower()
        while SECRET_TEMPLATE_RE.search(name):
            name = SECRET_TEMPLATE_RE.sub("", name)
        if SECRET_NAME_RE.match(name) or any(word in SECRET_WORDS for word in re.split(r"[._-]+", name)):
            return True
    leaf = parts[-1].lower()
    if SECRET_TEMPLATE_RE.search(leaf):
        return False
    if SECRET_NAME_RE.match(leaf):
        return True
    stem, ext = os.path.splitext(leaf)
    return ext in SECRET_DATA_EXT and any(word in SECRET_WORDS for word in re.split(r"[._-]+", stem))


def is_link(path: Path) -> bool:
    """True for a symlink, a junction or any other reparse point; an unreadable entry counts as a link."""
    try:
        info = os.lstat(path)
    except OSError:
        return True
    return path.is_symlink() or bool(getattr(info, "st_file_attributes", 0) & REPARSE_POINT)


def behind_link(project: Path, rel: str, seen: dict) -> bool:
    """True when the file or any folder between the project and the file is a link or junction."""
    path = project
    parts = rel.split("/")
    for index, part in enumerate(parts):
        path = path / part
        if index < len(parts) - 1:
            if path not in seen:
                seen[path] = is_link(path)
            if seen[path]:
                return True
    return is_link(path)


def safe_rel(rel: object) -> bool:
    """True for a plain relative POSIX path that cannot leave its folder (no drive, root, '..' or control character)."""
    if not isinstance(rel, str) or not rel or rel.startswith("/") or "\\" in rel or ":" in rel:
        return False
    if any(ord(ch) < 32 for ch in rel):
        return False
    return all(part not in ("", ".", "..") and part == part.rstrip(" .") for part in rel.split("/"))


def in_git_checkout(project: Path) -> bool:
    return any((folder / ".git").exists() for folder in (project, *project.parents))


def git_list(project: Path, *flags: str):
    """Paths from git ls-files with the given flags, or None when git cannot answer."""
    try:
        git = subprocess.run(["git", "-C", str(project), "ls-files", *flags, "--exclude-standard", "-z"],
                             capture_output=True)
    except OSError:
        return None
    if git.returncode != 0:
        return None
    return {r.decode("utf-8", "surrogateescape") for r in git.stdout.split(b"\0") if r}


def list_files(project: Path, plain: bool = False) -> list:
    """Relative POSIX paths to copy: git-tracked + untracked, minus everything git ignores.

    A folder outside git has no ignore rules, so it is copied only on request (plain), by a walk that does not
    enter links or junctions.
    """
    rels = git_list(project, "-co")
    ignored = git_list(project, "-ci") if rels is not None else None  # tracked files that an ignore rule names
    if rels is not None and ignored is not None:
        return sorted(rels - ignored)
    if in_git_checkout(project):
        # Without git the ignore rules are unknown, so ignored files (secrets among them) could be copied.
        fail(f"git could not list the files of {project}; nothing was copied", 4)
    if not plain:
        fail(f"{project} is not a git checkout, so its ignore rules are unknown; nothing was copied. "
             f"Pass --plain to copy a folder outside git (secret-named files and links are still left out).", 4)
    rels = set()
    for base, dirs, files in os.walk(project):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not is_link(Path(base, d))]
        for name in files:
            rels.add(Path(base, name).relative_to(project).as_posix())
    return sorted(rels)


def check_dest(cfg: dict, addr: str, dest: str) -> None:
    """Refuse to use dest on the stand when it, a folder above it or anything inside it is a link or junction."""
    done = ps(cfg, addr, PS_LINK_GUARD + f"""try {{ Assert-Plain '{dest}'; Assert-NoLinks '{dest}'; 'PLAIN' }}
catch {{ "REFUSED $($_.Exception.Message)"; exit 1 }}""")
    if done.returncode != 0 or "PLAIN" not in done.stdout or "REFUSED" in done.stdout:
        fail(f"{dest} on the stand is not a plain folder; nothing was written: "
             f"{(done.stdout + done.stderr).strip()}", 4)


def read_manifest_script(dest: str) -> str:
    """PowerShell for the stand: print the manifest, or the marker when it is proven absent. Any other error (access
    denied, a folder in its place, a broken disk) exits 1: only a confirmed absence may mean an empty slot."""
    return f"""$p = '{dest}\\{MANIFEST}'
try {{ [Console]::Out.Write([IO.File]::ReadAllText($p)) }}
catch {{
  $e = $_.Exception
  while ($e.InnerException) {{ $e = $e.InnerException }}
  if ($e -is [IO.FileNotFoundException] -or $e -is [IO.DirectoryNotFoundException]) {{ '{NO_MANIFEST}' }}
  else {{ "UNREADABLE $($e.GetType().Name)"; exit 1 }}
}}"""


def publish_manifest_script(dest: str) -> str:
    """PowerShell for the stand: check that the new manifest parses to an object, then put it in the place of the
    old one in one file-system replace (no moment without a manifest)."""
    return f"""$new = '{dest}\\{MANIFEST_NEW}'; $cur = '{dest}\\{MANIFEST}'
try {{
  $text = [IO.File]::ReadAllText($new)
  if (-not $text.Trim()) {{ throw 'the new manifest is empty' }}
  $parsed = $text | ConvertFrom-Json -ErrorAction Stop
  if ($parsed -isnot [System.Management.Automation.PSCustomObject]) {{ throw 'the new manifest is not an object' }}
  if (Test-Path -LiteralPath $cur) {{ [IO.File]::Replace($new, $cur, [NullString]::Value) }}
  else {{ [IO.File]::Move($new, $cur) }}
  'PUBLISHED'
}} catch {{ "REFUSED $($_.Exception.Message)"; exit 1 }}"""


def publish_manifest(cfg: dict, addr: str, dest: str, entries: dict) -> None:
    """Send a manifest alone under a temporary name and let the stand check it and put it in place."""
    push_tar(cfg, addr, dest, [(MANIFEST_NEW, json.dumps(entries).encode("utf-8"))])
    done = ps(cfg, addr, publish_manifest_script(dest))
    said = ((done.stdout or "") + (done.stderr or "")).strip()[:300]
    if "REFUSED" in (done.stdout or ""):
        fail(f"the stand refused the new manifest of {dest}; the earlier one is kept: {said}", 4)
    if done.returncode != 0 or "PUBLISHED" not in (done.stdout or ""):
        fail(f"the stand did not confirm the new manifest of {dest}; it may or may not be in place. Run the sync "
             f"again: {said}", 4)


def push_tar(cfg: dict, addr: str, dest: str, members: list) -> None:
    """Stream files into dest on the stand. members: (arcname, Path | bytes)."""
    check_dest(cfg, addr, dest)
    cmd = f'(if not exist "{dest}" mkdir "{dest}") && tar -x -U -f - -C "{dest}"'
    proc = subprocess.Popen(ssh_base(cfg, addr) + [cmd], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    guard = threading.Timer(COPY_LIMIT_SEC, proc.kill)  # a stalled copy ends as a reported failure
    guard.daemon = True
    guard.start()
    try:
        with tarfile.open(fileobj=proc.stdin, mode="w|", format=tarfile.PAX_FORMAT) as tar:
            for arcname, source in members:
                if isinstance(source, bytes):
                    info = tarfile.TarInfo(arcname)
                    info.size = len(source)
                    info.mtime = int(time.time())
                    tar.addfile(info, io.BytesIO(source))
                else:
                    tar.add(str(source), arcname=arcname, recursive=False)
        proc.stdin.close()
    except (BrokenPipeError, OSError) as exc:
        try:
            proc.stdin.close()  # tarfile leaves a caller's stream open; the stand's tar would wait for more input
        except OSError:
            pass
        out = proc.stdout.read().decode("utf-8", "replace")
        proc.wait()
        fail(f"copy to stand failed: {exc}; remote said: {out.strip()}", 4)
    out = proc.stdout.read().decode("utf-8", "replace")
    code = proc.wait()
    guard.cancel()
    if code != 0:
        fail(f"copy to stand failed (exit {code}): {out.strip()}", 4)


def remove_script(dest: str) -> str:
    """PowerShell that deletes the files named in the delete list, each only if it stays inside dest.

    The slot itself, every folder above it, every folder between it and the file, the file and the delete
    list must not be links or junctions.
    A path that fails this, and any error while checking or deleting, is reported as REFUSED and the script
    exits 1; the delete list is then left in place.
    """
    return PS_LINK_GUARD + f"""$bad=0
try {{ $d=[IO.Path]::GetFullPath('{dest}').TrimEnd('\\'); Assert-Plain $d; $f="$d\\{DELETE_LIST}"; Assert-Plain $f
  if (Test-Path -LiteralPath $f) {{ foreach ($r in (Get-Content -Encoding UTF8 -LiteralPath $f)) {{ if (-not $r) {{ continue }}
      try {{ $p=[IO.Path]::GetFullPath((Join-Path $d $r))
        if (-not $p.StartsWith("$d\\", [StringComparison]::OrdinalIgnoreCase)) {{ throw 'outside the slot' }}
        Assert-Plain $p
        if (Test-Path -LiteralPath $p -PathType Leaf) {{ Remove-Item -LiteralPath $p -Force }} }}
      catch {{ $bad++; "REFUSED $r ($($_.Exception.Message))" }} }}
    if (-not $bad) {{ Remove-Item -LiteralPath $f -Force }} }} }}
catch {{ $bad++; "REFUSED $($_.Exception.Message)" }}
if ($bad) {{ exit 1 }}"""


def sync(cfg: dict, addr: str, project: Path, max_mb: int, plain: bool = False) -> str:
    slot = slot_name(project)
    dest = f"{cfg['root']}\\{slot}"
    check_dest(cfg, addr, dest)  # before the manifest is read: a sync with nothing to send must not skip it
    local, skipped, secret, linked, seen = {}, 0, [], [], {}
    for rel in list_files(project, plain):
        path = project / rel
        if not safe_rel(rel):
            continue
        if behind_link(project, rel, seen):
            linked.append(rel)
            continue
        if not path.is_file():
            continue
        if rel.casefold() in (MANIFEST, MANIFEST_NEW, DELETE_LIST):
            continue  # the stand's own bookkeeping names: a project file must never replace them
        if is_secret_name(rel):
            secret.append(rel)
            continue
        stat = path.stat()
        if stat.st_size > max_mb * 1024 * 1024:
            skipped += 1
            continue
        local[rel] = f"{stat.st_size}:{stat.st_mtime_ns}"
    # Only a confirmed absence means an empty slot. A failed or damaged read would otherwise drop the record of
    # files that must be removed, and they would stay on the stand for good.
    got = ps(cfg, addr, read_manifest_script(dest), timeout=60)
    text = (got.stdout or "").strip()
    if got.returncode != 0:
        fail(f"the manifest of {dest} on the stand could not be read (exit {got.returncode}: "
             f"{(text + ' ' + (got.stderr or '')).strip()[:300]}); nothing was copied or removed. Run the sync again.", 4)
    if text == NO_MANIFEST:
        remote = {}
    else:
        try:
            remote = json.loads(text)
        except ValueError:
            fail(f"the manifest of {dest} on the stand is damaged; nothing was copied or removed. The slot is left as "
                 f"it is: the operator decides how to recover {dest}.", 4)
    # The manifest is a file on the stand, so its paths are checked before any of them is deleted there.
    if not isinstance(remote, dict) or not all(safe_rel(rel) for rel in remote):
        fail(f"the manifest of {dest} on the stand holds a path outside the slot; nothing was copied or "
             f"removed. Check {dest}\\{MANIFEST} on the stand.", 4)
    changed = [rel for rel, sig in local.items() if remote.get(rel) != sig]
    # The stand's file system ignores letter case: a path renamed only in case is the same file there, so it is
    # resent under the new name and never removed.
    local_folded = {rel.casefold() for rel in local}
    removed = [rel for rel in remote if rel not in local and rel.casefold() not in local_folded]
    if changed or removed or not remote:
        if changed:
            # Record the files about to be copied first, with a signature that never matches: if a later step
            # fails, the next sync still knows them, resends them, and removes them when they are gone locally.
            # An old entry that differs from a changed path only in case is the same file: the new spelling replaces it.
            changed_folded = {rel.casefold() for rel in changed}
            kept = {rel: sig for rel, sig in remote.items() if rel.casefold() not in changed_folded}
            publish_manifest(cfg, addr, dest, {**kept, **{rel: PENDING for rel in changed}})
        members = [(rel, project / rel) for rel in changed]
        if removed:
            members.append((DELETE_LIST, "\n".join(removed).encode("utf-8")))
        if members:
            push_tar(cfg, addr, dest, members)
        if removed:
            done = ps(cfg, addr, remove_script(dest))
            if done.returncode != 0 or "REFUSED" in done.stdout:
                fail(f"removing stale files on stand failed: {(done.stdout + done.stderr).strip()}", 4)
        # The final manifest is sent alone and last, after the copy and the removal both succeeded. A step that
        # fails before it keeps the earlier manifest, so the next sync resends and removes again.
        publish_manifest(cfg, addr, dest, local)
    note = f", {skipped} over {max_mb} MB skipped" if skipped else ""
    if secret:
        note += f", {len(secret)} secret-named not copied"
    if linked:
        note += f", {len(linked)} behind a link not copied"
    print(f"teststand: sync {project} -> {addr}:{dest} ({len(local)} files, {len(changed)} sent, "
          f"{len(removed)} removed{note})", flush=True)
    for label, names in (("secret-named, not copied", secret), ("behind a link or junction, not copied", linked)):
        for rel in names:
            print(f"teststand:   {label}: {rel}", flush=True)
    return slot


def gpu_lock(cfg: dict, addr: str, run_id: str, wait: int) -> None:
    lock = f"{cfg['root']}\\_locks\\gpu"
    script = f"""$l='{lock}'; New-Item -ItemType Directory -Force '{cfg['root']}\\_locks' | Out-Null
if (Test-Path $l) {{ $o = Get-Content "$l\\owner" -ErrorAction SilentlyContinue
  $old = ((Get-Date) - (Get-Item $l).CreationTime).TotalSeconds -gt {STALE_LOCK_SEC}
  $alive = $o -and (Get-CimInstance Win32_Process -Filter "Name='cmd.exe'" | Where-Object {{ $_.CommandLine -like "*$o.cmd*" }})
  if ($old -and -not $alive) {{ Remove-Item -Recurse -Force $l }} }}
try {{ New-Item -ItemType Directory $l -ErrorAction Stop | Out-Null; Set-Content "$l\\owner" '{run_id}'; 'ACQUIRED' }}
catch {{ 'BUSY ' + (Get-Content "$l\\owner" -ErrorAction SilentlyContinue) }}"""
    deadline = time.time() + wait
    while True:
        out = ps(cfg, addr, script).stdout.strip()
        if out.endswith("ACQUIRED"):
            return
        if time.time() >= deadline:
            fail(f"GPU on the stand is busy ({out or 'no answer'}); retry later or raise --gpu-wait", 5)
        print(f"teststand: GPU busy ({out}), waiting...", flush=True)
        time.sleep(15)


def gpu_unlock(cfg: dict, addr: str, run_id: str) -> None:
    lock = f"{cfg['root']}\\_locks\\gpu"
    ps(cfg, addr, f"""if ((Get-Content '{lock}\\owner' -ErrorAction SilentlyContinue) -eq '{run_id}') {{ Remove-Item -Recurse -Force '{lock}' }}""")


def kill_run(cfg: dict, addr: str, run_id: str) -> None:
    """Kill only this run's own process tree on the stand."""
    ps(cfg, addr, f"""Get-CimInstance Win32_Process -Filter "Name='cmd.exe'" | Where-Object {{ $_.CommandLine -like '*{run_id}.cmd*' }} | ForEach-Object {{ taskkill /T /F /PID $_.ProcessId }}""")


def run_path(cfg: dict) -> list:
    """Folders of the stand that every run gets on PATH (config key run_path), such as its portable git."""
    folders = cfg.get("run_path", [])
    if not isinstance(folders, list) or not all(isinstance(f, str) and re.fullmatch(r"[A-Za-z]:\\[A-Za-z0-9_ .()\\+-]+", f)
                                                for f in folders):
        fail("run_path in the config must be a list of plain absolute folders of the stand")
    return folders


def run_remote(cfg: dict, addr: str, slot: str, body: list, venv: str, gpu: bool, gpu_wait: int,
               timeout: int) -> int:
    run_id = time.strftime("%Y%m%d-%H%M%S") + "-" + os.urandom(3).hex()
    runs = f"{cfg['root']}\\_runs"
    check_dest(cfg, addr, f"{cfg['root']}\\{slot}")  # the command runs in the slot, also with --no-sync
    lines = ["@echo off", "set PYTHONUNBUFFERED=1", "set TESTSTAND=1", f"set TESTSTAND_RUN={run_id}"]
    if run_path(cfg):  # set before the environment, which stays first
        lines.append(f'set "PATH={";".join(run_path(cfg))};%PATH%"')
    if venv:
        lines.append(f'if exist "{venv}\\Scripts\\python.exe" set "PATH={venv}\\Scripts;%PATH%"')
        lines.append(f'if exist "{venv}\\Scripts\\python.exe" set "VIRTUAL_ENV={venv}"')
    lines += [f'cd /d "{cfg["root"]}\\{slot}" || exit /b 3', *body, "exit /b %ERRORLEVEL%"]
    push_tar(cfg, addr, runs, [(f"{run_id}.cmd", ("\r\n".join(lines) + "\r\n").encode("utf-8"))])
    log_dir = Path(tempfile.gettempdir()) / "teststand"
    log_dir.mkdir(exist_ok=True)
    log_path = log_dir / f"{run_id}.log"
    if gpu:
        gpu_lock(cfg, addr, run_id, gpu_wait)
    started, timed_out = time.time(), threading.Event()
    code = 1
    try:
        script = f"{runs}\\{run_id}.cmd"  # quotes only when needed: the ssh of Git for Windows garbles them
        proc = subprocess.Popen(ssh_base(cfg, addr) + [f'"{script}"' if re.search(r"[^A-Za-z0-9_:.\\-]", script) else script], stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

        def on_timeout() -> None:
            timed_out.set()
            try:
                kill_run(cfg, addr, run_id)
            finally:  # also when the stand does not answer: the waiting read here must end
                proc.kill()

        timer = threading.Timer(timeout, on_timeout)
        timer.daemon = True
        timer.start()
        try:
            with open(log_path, "wb") as log:
                for chunk in iter(lambda: proc.stdout.readline(), b""):
                    log.write(chunk)
                    sys.stdout.buffer.write(chunk)
                    sys.stdout.buffer.flush()
            code = proc.wait()
        except KeyboardInterrupt:
            kill_run(cfg, addr, run_id)
            proc.kill()
            code = 130
        finally:
            timer.cancel()
        if timed_out.is_set():
            code = 124
    finally:
        if gpu:
            gpu_unlock(cfg, addr, run_id)
    note = " TIMEOUT" if timed_out.is_set() else ""
    print(f"\nTESTSTAND run={run_id} host={cfg.get('name', addr)}@{addr} exit={code}{note} "
          f"elapsed={time.time() - started:.1f}s log={log_path}", flush=True)
    return code


LOCAL_GPU_LOCK = Path.home() / ".claude" / "state" / "teststand_local_gpu.lock"


def pid_alive(pid: str) -> bool:
    if not pid.isdigit():
        return False
    out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH", "/FO", "CSV"], capture_output=True, text=True,
                         timeout=20).stdout
    return f'"{pid}"' in out


def local_gpu_lock(wait: int) -> None:
    """One GPU run at a time on this machine, across every session and project."""
    LOCAL_GPU_LOCK.parent.mkdir(parents=True, exist_ok=True)
    owner = LOCAL_GPU_LOCK / "owner"
    deadline = time.time() + wait
    while True:
        try:
            LOCAL_GPU_LOCK.mkdir()
            owner.write_text(str(os.getpid()), encoding="ascii")
            return
        except FileExistsError:
            holder = owner.read_text(encoding="ascii").strip() if owner.is_file() else ""
            aged = time.time() - LOCAL_GPU_LOCK.stat().st_mtime > 30
            if aged and not pid_alive(holder):  # the owner died without releasing: take the lock over
                owner.unlink(missing_ok=True)
                try:
                    LOCAL_GPU_LOCK.rmdir()
                except OSError:
                    pass
                continue
        if time.time() >= deadline:
            fail(f"local GPU is busy (held by process {holder or 'unknown'}); retry later or raise --gpu-wait", 5)
        print(f"teststand: local GPU busy (process {holder}), waiting...", flush=True)
        time.sleep(10)


def local_gpu_unlock() -> None:
    owner = LOCAL_GPU_LOCK / "owner"
    if owner.is_file() and owner.read_text(encoding="ascii").strip() == str(os.getpid()):
        owner.unlink()
        LOCAL_GPU_LOCK.rmdir()


LOCAL_HEAVY_DIR = Path.home() / ".claude" / "state" / "teststand_local_heavy"
HEAVY_ENV = "TESTSTAND_HEAVY_RUN"  # run id of the heavy run that started this process
HEAVY_SLOTS = 6  # default, measured on the main machine: more places add little and slow every run (B157, DECISION_LOG)
HEAVY_POLL_SEC = 2
HEAVY_MESSAGE_SEC = 60


def heavy_slots(cfg: dict) -> int:
    slots = cfg.get("heavy_slots", HEAVY_SLOTS)
    if type(slots) is not int or not 1 <= slots <= 64:
        fail(f"heavy_slots in {CONFIG_PATH} must be a whole number from 1 to 64, not {slots!r}")
    return slots


def heavy_owner(slot: int) -> dict:
    """Who took this place last, for messages and nested runs only; the file lock alone decides who may run."""
    try:
        data = json.loads((LOCAL_HEAVY_DIR / f"{slot}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def heavy_take(slot: int):
    """The open lock file of this place, whose closing frees it, or None when another process holds it."""
    import msvcrt

    handle = open(LOCAL_HEAVY_DIR / f"{slot}.lock", "a+b")  # not inheritable: a child process cannot keep the lock
    try:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        return handle
    except BaseException as exc:
        handle.close()
        if isinstance(exc, OSError) and exc.errno in (errno.EACCES, errno.EDEADLK, errno.EDEADLOCK):
            return None
        raise


def heavy_lock(run_id: str, project: Path, wait: int, slots: int):
    """Wait for a place among this machine's heavy runs. None for a run started inside a heavy run: it shares the
    place of that run, because waiting for a second one could never end."""
    LOCAL_HEAVY_DIR.mkdir(parents=True, exist_ok=True)
    places, parent = range(1, slots + 1), os.environ.get(HEAVY_ENV)
    for slot in places if parent else ():
        if heavy_owner(slot).get("run") == parent:
            handle = heavy_take(slot)
            if handle is None:
                return None
            handle.close()  # the note is old: that run has ended and left this process behind, so it waits like others
    started, next_message = time.monotonic(), 0.0
    while True:
        for slot in places:
            handle = heavy_take(slot)
            if handle:
                try:
                    (LOCAL_HEAVY_DIR / f"{slot}.json").write_text(json.dumps(
                        {"pid": os.getpid(), "run": run_id, "project": str(project),
                         "since": time.strftime("%Y-%m-%d %H:%M:%S")}), encoding="utf-8")
                except BaseException:
                    handle.close()
                    raise
                return handle
        waited = time.monotonic() - started
        who = "; ".join(f"process {o.get('pid', 'unknown')}, {o.get('project', 'unknown project')}, "
                        f"since {o.get('since', 'unknown')}" for o in map(heavy_owner, places))
        if waited >= wait:
            fail(f"all {slots} places for heavy runs are taken ({who}) after {waited:.0f} s; nothing was started. "
                 "Retry later, raise --heavy-wait, or run on the stand (without --local)", 5)
        if waited >= next_message:
            print(f"teststand: waiting for one of {slots} places for heavy runs, {waited:.0f} of {wait} s ({who})",
                  flush=True)
            next_message = waited + HEAVY_MESSAGE_SEC
        time.sleep(min(HEAVY_POLL_SEC, max(0.05, wait - waited)))


def run_local(project: Path, line: str, gpu: bool, gpu_wait: int, timeout: int, heavy: int = 0,
              heavy_wait: int = 1800) -> int:
    """Run the command on this machine (its GPU is the stronger one) with the same lock, limit and evidence line.
    heavy: number of places for heavy runs on this machine; 0 = this run does not take one."""
    run_id = time.strftime("%Y%m%d-%H%M%S") + "-" + os.urandom(3).hex()
    log_dir = Path(tempfile.gettempdir()) / "teststand"
    log_dir.mkdir(exist_ok=True)
    log_path = log_dir / f"{run_id}.log"
    asked = time.time()
    queue = heavy_lock(run_id, project, heavy_wait, heavy) if heavy else None  # before the GPU lock, so two such runs cannot block each other
    waited = f" queued={time.time() - asked:.1f}s" if heavy else ""
    try:
        if gpu:
            local_gpu_lock(gpu_wait)
    except BaseException:
        if queue:
            queue.close()
        raise
    started, timed_out, code = time.time(), threading.Event(), 1
    try:
        env = dict(os.environ, PYTHONUNBUFFERED="1", TESTSTAND="local", TESTSTAND_RUN=run_id)
        if queue:
            env[HEAVY_ENV] = run_id
        # below normal, inherited by every child: the programs of the person at this machine come first
        proc = subprocess.Popen(line, shell=True, cwd=str(project), env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                creationflags=getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0))

        def kill_tree() -> None:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, timeout=30)

        def on_timeout() -> None:
            timed_out.set()
            kill_tree()

        timer = threading.Timer(timeout, on_timeout)
        timer.daemon = True
        timer.start()
        try:
            with open(log_path, "wb") as log:
                for chunk in iter(lambda: proc.stdout.readline(), b""):
                    log.write(chunk)
                    sys.stdout.buffer.write(chunk)
                    sys.stdout.buffer.flush()
            code = proc.wait()
        except KeyboardInterrupt:
            kill_tree()
            code = 130
        finally:
            timer.cancel()
        if timed_out.is_set():
            code = 124
    finally:
        try:
            if gpu:
                local_gpu_unlock()
        finally:
            if queue:
                queue.close()
    note = " TIMEOUT" if timed_out.is_set() else ""
    print(f"\nTESTSTAND run={run_id} host={socket.gethostname()}@local exit={code}{note} "
          f"elapsed={time.time() - started:.1f}s{waited} log={log_path}", flush=True)
    return code


def owned_venv(cfg: dict, slot: str, override: str) -> str:
    """The `venv` command writes (creates an environment, installs packages), so its only target is the project's
    own environment <root>\\_venvs\\<slot>. An environment of another project or of a service on the stand (for
    example one listed in known_venvs) can be put on PATH by `run`; this command never creates or changes it."""
    own = cfg["root"].replace("/", "\\").rstrip("\\") + "\\_venvs\\" + slot
    if override and override.replace("/", "\\").rstrip("\\").lower() != own.lower():
        fail(f"venv creates and changes only this project's own environment {own}; {override} is another "
             f"folder. Leave --venv out.", 2)
    return own


def venv_path(cfg: dict, project: Path, slot: str, override: str) -> str:
    return override or cfg.get("known_venvs", {}).get(project.name) or f"{cfg['root']}\\_venvs\\{slot}"


def cmd_status(cfg: dict, args: argparse.Namespace) -> int:
    addr = resolve(cfg)
    root = cfg["root"]
    out = ps(cfg, addr, f"""$c = Get-CimInstance Win32_Processor; $o = Get-CimInstance Win32_OperatingSystem
"host        : $env:COMPUTERNAME via {addr}"
"cpu         : $($c.Name.Trim()), $($c.NumberOfLogicalProcessors) threads, load $($c.LoadPercentage)%"
"ram         : $([math]::Round($o.FreePhysicalMemory/1MB,1)) GB free of $([math]::Round($o.TotalVisibleMemorySize/1MB,1)) GB"
"gpu         : " + (nvidia-smi --query-gpu=name,memory.used,memory.total,utilization.gpu --format=csv,noheader)
"disk        : $([math]::Round((Get-PSDrive {root[0]}).Free/1GB)) GB free on {root[0]}:"
"gpu lock    : " + $(if (Test-Path '{root}\\_locks\\gpu') {{ 'held by ' + (Get-Content '{root}\\_locks\\gpu\\owner' -ErrorAction SilentlyContinue) }} else {{ 'free' }})
$r = @(Get-CimInstance Win32_Process -Filter "Name='cmd.exe'" | Where-Object {{ $_.CommandLine -like '*\\_runs\\*.cmd*' }})
"active runs : $($r.Count)"
"slots       : " + ((Get-ChildItem '{root}' -Directory -ErrorAction SilentlyContinue | Where-Object {{ $_.Name -notlike '_*' }} | ForEach-Object Name) -join ', ')""")
    sys.stdout.write(out.stdout)
    if out.returncode != 0:
        sys.stderr.write(out.stderr)
    return out.returncode


def cmd_erp_mcp(cfg: dict, args: argparse.Namespace) -> int:
    """Pause, resume or show the ERP_MCP stack that lives on the stand (paused by default, resumed on demand)."""
    addr = resolve(cfg)
    admin = f"{cfg['root']}\\_admin"
    script = Path(__file__).with_name("teststand_erp_mcp.ps1")
    push_tar(cfg, addr, admin, [(script.name, script.read_bytes())])
    done = subprocess.run(ssh_base(cfg, addr) + [
        f'powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "{admin}\\{script.name}" '
        f"-Action {args.erp_action.capitalize()}"], timeout=420)
    return done.returncode


def cmd_sync(cfg: dict, args: argparse.Namespace) -> int:
    sync(cfg, resolve(cfg), project_dir(args.project), args.max_file_mb, args.plain)
    return 0


def cmd_venv(cfg: dict, args: argparse.Namespace) -> int:
    addr, project = resolve(cfg), project_dir(args.project)
    # The target is checked before anything is sent to the stand.
    venv = owned_venv(cfg, slot_name(project), args.venv)
    slot = sync(cfg, addr, project, args.max_file_mb, args.plain)
    # Nothing is created or installed through a link: the path from the drive down must be plain folders, and an
    # environment that exists must hold no link or junction (an install would write through it).
    done = ps(cfg, addr, PS_LINK_GUARD + f"""try {{ Assert-Plain '{venv}'; Assert-NoLinks '{venv}'; 'PLAIN' }}
catch {{ "REFUSED $($_.Exception.Message)"; exit 1 }}""", timeout=300)
    if done.returncode != 0 or "PLAIN" not in done.stdout or "REFUSED" in done.stdout:
        fail(f"{venv} on the stand is not a plain folder; no environment was created or changed: "
             f"{(done.stdout + done.stderr).strip()}", 4)
    python = f'"{venv}\\Scripts\\python.exe"'
    body = [f'if not exist {python} py -{args.python or cfg.get("default_python", "3")} -m venv "{venv}" || exit /b 1',
            f"{python} -m pip install --disable-pip-version-check --upgrade pip || exit /b 1"]
    for req in args.requirements or []:
        body.append(f'{python} -m pip install --disable-pip-version-check -r "{req}" || exit /b 1')
    if args.pip:
        body.append(f"{python} -m pip install --disable-pip-version-check {args.pip} || exit /b 1")
    body.append(f"{python} --version")
    return run_remote(cfg, addr, slot, body, "", False, 0, args.timeout)


def cmd_run(cfg: dict, args: argparse.Namespace) -> int:
    command = args.command
    if not command:
        fail("no command given; put it after --")
    line = command[0] if len(command) == 1 else subprocess.list2cmdline(command)
    if args.heavy and not args.local:
        fail("--heavy takes a place for heavy runs on this machine and needs --local")
    if args.local:
        return run_local(project_dir(args.project), line, args.gpu, args.gpu_wait, args.timeout,
                         heavy_slots(cfg) if args.heavy else 0,
                         args.heavy_wait)
    run_path(cfg)  # a bad value is refused before anything is copied
    addr, project = resolve(cfg), project_dir(args.project)
    slot = slot_name(project) if args.no_sync else sync(cfg, addr, project, args.max_file_mb, args.plain)
    return run_remote(cfg, addr, slot, [line], venv_path(cfg, project, slot, args.venv), args.gpu,
                      args.gpu_wait, args.timeout)


def main() -> int:
    parser = argparse.ArgumentParser(description="Shared test stand (second laptop, GPU + CPU). For run, put the command after --.")
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("status", help="reachability, load, GPU lock and active runs").set_defaults(fn=cmd_status)

    p_erp = sub.add_parser("erp-mcp", help="pause, resume or show the ERP_MCP stack hosted on the stand")
    p_erp.add_argument("erp_action", choices=["pause", "resume", "status"])
    p_erp.set_defaults(fn=cmd_erp_mcp)

    def common(p: argparse.ArgumentParser) -> None:
        p.add_argument("project", help="local project or worktree directory")
        p.add_argument("--max-file-mb", type=int, default=50, help="skip files larger than this (default 50)")
        p.add_argument("--plain", action="store_true",
                       help="allow a folder outside git (no ignore rules there; secret-named files are still left out)")

    p_sync = sub.add_parser("sync", help="copy changed project files to the stand")
    common(p_sync)
    p_sync.set_defaults(fn=cmd_sync)

    p_venv = sub.add_parser("venv", help="create or update the project's virtual environment on the stand")
    common(p_venv)
    p_venv.add_argument("--python", help="Python version for the py launcher, for example 3.13")
    p_venv.add_argument("-r", "--requirements", action="append", help="requirements file, relative to the project")
    p_venv.add_argument("--pip", help="extra pip install arguments, for example an index URL and packages")
    p_venv.add_argument("--venv", help="only the project's own environment <root>\\_venvs\\<slot> is accepted "
                                       "(the default); any other folder is refused")
    p_venv.add_argument("--timeout", type=int, default=3600)
    p_venv.set_defaults(fn=cmd_venv)

    p_run = sub.add_parser("run", help="sync, then run a command on the stand")
    common(p_run)
    p_run.add_argument("--gpu", action="store_true", help="take the exclusive GPU lock for this run")
    p_run.add_argument("--gpu-wait", type=int, default=1800, help="seconds to wait for a busy GPU (default 1800)")
    p_run.add_argument("--heavy", action="store_true",
                       help="with --local: take one of this machine's places for heavy CPU runs, wait when all are taken")
    p_run.add_argument("--heavy-wait", type=int, default=1800,
                       help="seconds to wait for a place (default 1800); then exit 5 and nothing is started")
    p_run.add_argument("--timeout", type=int, default=1800, help="kill the run after this many seconds of the clock (default 1800); a local run has low "
                            "priority and takes longer on a busy machine")
    p_run.add_argument("--venv", help="environment path on the stand to put first on PATH")
    p_run.add_argument("--local", action="store_true",
                       help="run on this machine (RTX 3080 Ti) instead of the stand; nothing is copied")
    p_run.add_argument("--no-sync", action="store_true", help="run against what is already on the stand")
    p_run.set_defaults(fn=cmd_run)

    argv = sys.argv[1:]
    cut = argv.index("--") if "--" in argv else len(argv)
    args = parser.parse_args(argv[:cut])
    args.command = argv[cut + 1:]  # everything after "--" is the remote command, taken verbatim
    try:
        return args.fn(load_config(), args)
    except subprocess.TimeoutExpired as exc:
        fail(f"a step on the stand did not answer within {exc.timeout:.0f} s: {' '.join(map(str, exc.cmd))[-120:]}", 6)


if __name__ == "__main__":
    sys.exit(main())
