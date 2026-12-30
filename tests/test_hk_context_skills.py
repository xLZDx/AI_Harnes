"""HK-CONTEXT.3: ds-* skills are hidden from the model list; the installers move pm-gpt-review aside."""
import importlib.util
import json
import re
import sys
from pathlib import Path

_s = importlib.util.spec_from_file_location("hv2", Path(__file__).resolve().parent / "hv2.py")
h = importlib.util.module_from_spec(_s)
sys.modules["hv2"] = h
_s.loader.exec_module(h)

SKILL_DIRS = ("claude/skills", "codex/skills", "antigravity/.agents/skills", "cline/skills")
_CACHE = {}


def built():
    if not _CACHE:
        src = h.copy_source("ctx_sk")
        r = h.run([h.PY, "-I", str(src / "tools" / "build.py")], src)
        assert r.rc == 0, r.all
        _CACHE["src"] = src
    return _CACHE["src"]


def check_hidden(folder):
    skills = sorted(folder.glob("ds-*/SKILL.md"))
    assert len(skills) == 29, (folder, len(skills))
    for path in skills:
        m = re.match(r"\ufeff?---\r?\n(.*?)\r?\n---\r?\n", path.read_text(encoding="utf-8"), re.S)
        assert m, path
        lines = [l.strip() for l in m.group(1).splitlines() if l.startswith("disable-model-invocation")]
        assert lines == ["disable-model-invocation: true"], (path, lines)


def test_all_29_ds_skills_carry_the_flag_in_the_source():
    check_hidden(h.SRC / "harness" / "skills")


def test_the_flag_survives_the_build_for_all_four_clients():
    for rel in SKILL_DIRS:
        check_hidden(built() / "out" / rel)


def check_codex_policy(folder):
    skills = sorted(folder.glob("ds-*"))
    assert len(skills) == 29, (folder, len(skills))
    for skill in skills:
        path = skill / "agents" / "openai.yaml"
        assert path.is_file(), path
        lines = [l.rstrip() for l in path.read_text(encoding="utf-8-sig").splitlines() if l.strip()]
        assert lines == ["policy:", "  allow_implicit_invocation: false"], (path, lines)


def test_all_29_ds_skills_forbid_implicit_codex_invocation_in_source_and_build():
    check_codex_policy(h.SRC / "harness" / "skills")
    check_codex_policy(built() / "out" / "codex" / "skills")


def test_the_codex_policy_reaches_the_installed_home():
    root = h.fresh("ctx_inst_policy")
    home = root / "home" / ".codex"
    home.mkdir(parents=True)
    (home / "config.toml").write_text("[features]\nhooks = true\n", encoding="utf-8")
    build = built()
    r = h.run([h.PY, "-I", str(build / "tools" / "install_codex.py"), "--home", str(home),
               "--snapshot", str(root / "snap"), "--source", str(build / "out" / "codex")], build)
    assert r.rc == 0, r.all
    check_codex_policy(home / "skills")


def test_pm_gpt_review_is_dropped_and_not_shipped():
    manifest = json.loads((h.SRC / "harness" / "manifest.json").read_text(encoding="utf-8"))
    assert "pm-gpt-review" in manifest["dropped_skills"]
    assert "pm-gpt-review" not in [s["name"] for s in manifest["skills"]]
    for rel in SKILL_DIRS:
        assert not (built() / "out" / rel / "pm-gpt-review").exists(), rel


def test_claude_and_codex_installers_move_pm_gpt_review_aside():
    files = {"SKILL.md": b"---\nname: pm-gpt-review\ndescription: old\n---\nold body\n",
             "references/notes.md": b"operator notes\n"}
    for client in ("claude", "codex"):
        root = h.fresh("ctx_inst_" + client)
        home = root / "home" / f".{client}"
        for rel, data in files.items():
            path = home / "skills" / "pm-gpt-review" / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        (home / "skills" / "mine").mkdir()
        (home / "skills" / "mine" / "SKILL.md").write_bytes(b"own skill\n")
        if client == "claude":
            (home / "settings.json").write_text("{}", encoding="utf-8")
        else:
            (home / "config.toml").write_text("[features]\nhooks = true\n", encoding="utf-8")
        build = built()
        for n in (1, 2):  # a repeated install is harmless
            snap = root / f"snap{n}"
            r = h.run([h.PY, "-I", str(build / "tools" / f"install_{client}.py"), "--home", str(home),
                       "--snapshot", str(snap), "--source", str(build / "out" / client)], build)
            assert r.rc == 0, (client, n, r.all)
            assert not list((home / "skills" / "pm-gpt-review").rglob("*.md")), (client, n)
            assert (home / "skills" / "mine" / "SKILL.md").read_bytes() == b"own skill\n", (client, n)
        kept = [p.read_bytes() for p in (root / "snap1").rglob("*") if p.is_file()]
        for rel, data in files.items():
            assert data in kept, (client, "no copy of the moved file", rel)


if __name__ == "__main__":
    sys.exit(h.run_all(globals()))
