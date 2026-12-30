"""HK-TOKENS.1 (tools/usage.py): the reader of Claude Code session logs. HK-TOKENS.4: the two command forms of ds-help."""
import importlib.util
import json
import os
import re
import sys
from pathlib import Path

_s = importlib.util.spec_from_file_location("hk_tokens_fixtures", Path(__file__).resolve().parent / "hk_tokens_fixtures.py")
f = importlib.util.module_from_spec(_s)
_s.loader.exec_module(f)
h = f.h

_u = importlib.util.spec_from_file_location("hk_usage", h.TOOLS / "usage.py")
usage = importlib.util.module_from_spec(_u)
_u.loader.exec_module(usage)


def _read(cfg, sid):
    old = os.environ.get("CLAUDE_CONFIG_DIR")
    os.environ["CLAUDE_CONFIG_DIR"] = str(cfg.dir)
    try:
        return usage.read_session(sid)
    finally:
        if old is None:
            os.environ.pop("CLAUDE_CONFIG_DIR", None)
        else:
            os.environ["CLAUDE_CONFIG_DIR"] = old


def _sums(read):
    out = {}
    for r in read["records"].values():
        acc = out.setdefault((r["role"], r["model"]), dict.fromkeys(("input", "output", "cache_write", "cache_read"), 0))
        for k, v in r["usage"].items():
            acc[k] += v
    return out


def test_request_written_on_several_lines_is_counted_once():
    cfg = f.Cfg()
    line = f.row("msg1", "10:00:01", 10, 20, 30, 40)
    cfg.main("s1", [f.user("10:00:00"), line, line, f.row("msg1", "10:00:02", 10, 20, 30, 40)])
    got = _read(cfg, "s1")
    assert len(got["records"]) == 1
    assert _sums(got) == {("main", "m-main"): f.tok(10, 20, 30, 40)}
    assert got["found"] and got["complete"]


def test_last_line_of_a_streamed_request_wins():
    cfg = f.Cfg()
    cfg.main("s1", [f.row("msg1", "10:00:01", 10, 1), f.row("msg1", "10:00:02", 10, 250)])
    assert _sums(_read(cfg, "s1")) == {("main", "m-main"): f.tok(10, 250, 0, 0)}


def test_same_message_id_with_another_request_id_is_another_request():
    cfg = f.Cfg()
    cfg.main("s1", [f.row("msg1", "10:00:01", 1, rid="a"), f.row("msg1", "10:00:02", 2, rid="b")])
    assert _sums(_read(cfg, "s1")) == {("main", "m-main"): f.tok(3, 0, 0, 0)}


def test_main_and_subagent_sums_by_role_and_model():
    cfg = f.Cfg()
    cfg.main("s1", [f.row("a", "10:00:01", 1, 2, 3, 4), f.row("b", "10:00:02", 100, 200, 300, 400),
                    f.row("c", "10:00:03", 5, 5, 5, 5, model="m-other")])
    cfg.sub("s1", "x", [f.row("x1", "11:00:00", 7, 8, 9, 10, model="m-sub"),
                        f.row("x2", "11:00:01", 1000, 1, 1, 1, model="m-sub")], role="code-reviewer")
    cfg.sub("s1", "y", [f.row("y1", "11:30:00", 2, 0, 0, 0, model="m-sub")], role="code-reviewer")
    cfg.sub("s1", "z", [f.row("z1", "12:00:00", 0, 3, 0, 0, model="m-sub")], role="e2e-runner")
    got = _read(cfg, "s1")
    assert _sums(got) == {
        ("main", "m-main"): f.tok(101, 202, 303, 404),        # 1+100, 2+200, 3+300, 4+400
        ("main", "m-other"): f.tok(5, 5, 5, 5),
        ("code-reviewer", "m-sub"): f.tok(1009, 9, 10, 11),   # 7+1000+2, 8+1+0, 9+1+0, 10+1+0
        ("e2e-runner", "m-sub"): f.tok(0, 3, 0, 0),
    }
    assert got["complete"]


def test_subagent_records_are_placed_at_the_subagent_start():
    cfg = f.Cfg()
    cfg.main("s1", [f.row("a", "10:00:01", 1)])
    cfg.sub("s1", "x", [f.user("10:30:00"), f.row("x1", "11:45:00", 1)], role="r")
    got = _read(cfg, "s1")
    sub = [r for r in got["records"].values() if r["role"] == "r"]
    assert sub[0]["at"] == 1767263400.0  # 2026-01-01T10:30:00Z


def test_corrupt_lines_are_skipped_and_the_result_is_incomplete():
    for bad in ('{"type": "assistant", "mess', "[1, 2]", '"text"',
                json.dumps(f.row("n", "10:00:02", 1)).replace('"input_tokens": 1', '"input_tokens": "many"')):
        cfg = f.Cfg()
        cfg.main("s1", [f.row("a", "10:00:01", 1), bad, f.row("b", "10:00:03", 2)])
        got = _read(cfg, "s1")
        assert _sums(got) == {("main", "m-main"): f.tok(3, 0, 0, 0)}, bad
        assert got["found"] and not got["complete"], bad


def test_corrupt_subagent_line_marks_the_session_incomplete():
    cfg = f.Cfg()
    cfg.main("s1", [f.row("a", "10:00:01", 1)])
    cfg.sub("s1", "x", ["{broken", f.row("x1", "11:00:00", 4)], role="r")
    got = _read(cfg, "s1")
    assert not got["complete"]
    assert sum(r["usage"]["input"] for r in got["records"].values()) == 5


def test_subagent_without_meta_is_counted_as_unknown_and_incomplete():
    cfg = f.Cfg()
    cfg.main("s1", [f.row("a", "10:00:01", 1)])
    cfg.sub("s1", "x", [f.row("x1", "11:00:00", 4)])
    got = _read(cfg, "s1")
    assert _sums(got)[("unknown", "m-main")] == f.tok(4, 0, 0, 0)
    assert not got["complete"]


def test_missing_session_and_hostile_session_id_give_nothing():
    cfg = f.Cfg()
    cfg.main("s1", [f.row("a", "10:00:01", 1)])
    for sid in ("nope", "../s1", "*", "s1/../s1", ""):
        got = _read(cfg, sid)
        assert got == {"found": False, "complete": False, "records": {}}, sid


def test_message_text_is_neither_returned_nor_printed():
    cfg = f.Cfg()
    cfg.main("s1", [f.user("10:00:00"), f.row("a", "10:00:01", 1), "{broken " + f.SECRET])
    cfg.sub("s1", "x", [f.user("10:00:02"), f.row("x1", "11:00:00", 4)], role="r")
    r = f.mk_ledger("hk_secret", [f.start("S1-T1", "09:00:00", "s1")])
    res = h.ledger(r, "usage", env=cfg.env())
    rep = h.tool(r, "report.py", env=cfg.env())
    assert res.rc == 0 and rep.rc == 0, res.all + rep.all
    assert f.SECRET not in res.all + rep.all
    assert f.SECRET not in repr(_read(cfg, "s1"))
    stored = [p for p in r.rglob("*") if p.is_file() and ".git" not in p.parts]
    assert any(p.name == "ledger.json" for p in stored)
    for p in stored:
        assert f.SECRET.encode() not in p.read_bytes(), p


def test_ds_help_names_every_ds_command_in_both_client_forms():
    text = (h.SRC / "harness" / "skills" / "ds-help" / "SKILL.md").read_text(encoding="utf-8")
    named = set(re.findall(r"[/$](ds-[a-z0-9-]*[a-z0-9])", text))
    assert named >= {"ds-sharpen", "ds-plan-loop", "ds-unstick", "ds-blast-radius", "ds-catchup"}, named
    for name in named:
        assert f"`/{name}`" in text and f"`${name}`" in text, name
        assert (h.SRC / "harness" / "skills" / name / "SKILL.md").is_file(), name


def test_infinite_token_count_line_is_skipped_and_the_result_is_incomplete():
    cfg = f.Cfg()
    bad = json.dumps(f.row("n", "10:00:02", 1)).replace('"input_tokens": 1', '"input_tokens": 1e999')
    assert "1e999" in bad
    cfg.main("s1", [f.row("a", "10:00:01", 1), bad, f.row("b", "10:00:03", 2)])
    got = _read(cfg, "s1")
    assert _sums(got) == {("main", "m-main"): f.tok(3, 0, 0, 0)}
    assert got["found"] and not got["complete"]


if __name__ == "__main__":
    sys.exit(h.run_all(globals()))
