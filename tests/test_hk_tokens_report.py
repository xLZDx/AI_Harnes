"""HK-TOKENS.3 (tools/report.py): tokens per task, sprint total, unassigned; "not recorded" instead of zero; no money."""
import importlib.util
import re
import sys
from pathlib import Path

_s = importlib.util.spec_from_file_location("hk_tokens_fixtures", Path(__file__).resolve().parent / "hk_tokens_fixtures.py")
f = importlib.util.module_from_spec(_s)
_s.loader.exec_module(f)
h = f.h

NR = "не записано"


def _section(r):
    res = h.tool(r, "report.py")
    assert res.rc == 0, res.all
    page = next((r / "reports").glob("*_PROGRAM_STATUS_LIVE.ru.html")).read_text(encoding="utf-8")
    found = re.findall(r'<section class="panel" id="tokens">.*?</section>', page, re.S)
    assert len(found) == 1
    return found[0]


def _row(section, key):
    """Cells of the main row whose first cell contains `key` (the per-role breakdown is removed first)."""
    flat = re.sub(r"<details><summary>По ролям и моделям</summary>.*?</details>", "", section, flags=re.S)
    rows = [x for x in re.findall(r"<tr>(.*?)</tr>", flat, re.S) if key in x]
    assert len(rows) == 1, (key, rows)
    return [re.sub(r"<[^>]+>", "", c).replace("\u00a0", " ").strip() for c in re.findall(r"<td[^>]*>(.*?)</td>", rows[0], re.S)]


def _stored(by_role, complete=True):
    return {"source": "auto", "by_role": by_role, "complete": complete}


def _ledger(tokens_by_task, unassigned=None, tasks=3):
    r = f.mk_ledger("hk_rep", [], tasks=tasks)
    d = h.load_ledger(r)
    for t in d["sprints"][0]["tasks"]:
        if t["id"] in tokens_by_task:
            t["tokens"] = tokens_by_task[t["id"]]
    if unassigned:
        d["tokens_unassigned"] = unassigned
    f.save(r, d)
    return r


def test_task_sprint_total_and_unassigned_are_shown():
    r = _ledger({"S1-T1": _stored({"main": {"m1": f.tok(1000000, 2, 3, 4)}, "code-reviewer": {"m2": f.tok(234567, 10, 20, 30)}}),
                 "S1-T2": _stored({"main": {"m1": f.tok(5, 6, 7, 8)}})},
                unassigned=_stored({"main": {"m1": f.tok(91, 92, 93, 94)}}), tasks=2)
    s = _section(r)
    assert _row(s, "S1-T1")[1:5] == ["1 234 567", "12", "23", "34"]   # 1000000+234567, 2+10, 3+20, 4+30
    assert _row(s, "S1-T2")[1:5] == ["5", "6", "7", "8"]
    total = _row(s, "Итого по спринту")
    assert total[1:5] == ["1 234 572", "18", "30", "42"]              # plus 5, 6, 7, 8
    assert total[5] == ""
    assert _row(s, "Не отнесено")[1:5] == ["91", "92", "93", "94"]
    assert "code-reviewer / m2" in s and "234\u00a0567" in s


def test_task_without_data_says_not_recorded_never_zero_and_total_is_marked_partial():
    r = _ledger({"S1-T1": _stored({"main": {"m1": f.tok(5, 6, 7, 8)}})})
    s = _section(r)
    for tid in ("S1-T2", "S1-T3"):
        cells = _row(s, tid)
        assert cells[1] == NR and "0" not in cells[1:], cells
    assert "неполные" in _row(s, "Итого по спринту")[-1]
    assert _row(s, "Не отнесено")[1] == NR


def test_empty_ledger_shows_not_recorded_everywhere():
    s = _section(_ledger({}))
    for key in ("S1-T1", "S1-T2", "S1-T3", "Итого по спринту", "Не отнесено"):
        assert _row(s, key)[1] == NR, key
    assert not re.search(r"<td>0</td>", s)


def test_incomplete_and_manual_values_are_marked():
    r = _ledger({"S1-T1": _stored({"main": {"m1": f.tok(5, 6, 7, 8)}}, complete=False),
                 "S1-T2": {"code": 11, "tests": 12, "docs": 13}}, tasks=2)
    s = _section(r)
    assert "неполные" in _row(s, "S1-T1")[-1]
    manual = _row(s, "S1-T2")
    assert manual[1] == NR and "code: 11" in manual[-1] and "docs: 13" in manual[-1], manual


def test_no_money_amount_in_the_token_section():
    r = _ledger({"S1-T1": _stored({"main": {"claude-opus-4": f.tok(5, 6, 7, 8)}})})
    s = _section(r)
    assert not re.search(r"[$€£₽]|\bUSD\b|\bEUR\b|руб|стоимост|долл|\bcost\b|\bprice\b", s, re.I), s


def test_role_model_and_title_are_escaped():
    r = _ledger({"S1-T1": _stored({"<b>role</b>": {"<script>m</script>": f.tok(1, 1, 1, 1)}})})
    s = _section(r)
    assert "<script>m" not in s and "<b>role" not in s and "&lt;b&gt;role" in s


def test_collected_usage_reaches_the_report():
    cfg = f.Cfg()
    r = f.mk_ledger("hk_flow", [f.start("S1-T1", "10:00:00", "s1")])
    cfg.main("s1", [f.row("a", "09:00:00", 9), f.row("b", "10:30:00", 1500, 2), f.row("b", "10:30:01", 1500, 2)])
    res = h.ledger(r, "usage", env=cfg.env())
    assert res.rc == 0, res.all
    s = _section(r)
    assert _row(s, "S1-T1")[1:3] == ["1 500", "2"]
    assert _row(s, "Не отнесено")[1] == "9"
    assert _row(s, "S1-T2")[1] == NR


def test_failed_collection_is_shown_and_stored_figures_are_marked_incomplete():
    r = _ledger({"S1-T1": {**_stored({"main": {"m1": f.tok(5, 6, 7, 8)}}), "collected_at": "2026-01-01T10:00:00+00:00"}},
                unassigned=_stored({"main": {"m1": f.tok(1, 1, 1, 1)}}), tasks=1)
    s = _section(r)
    assert "Последний сбор не удался" not in s and "неполные" not in _row(s, "S1-T1")[-1]
    assert "2026-01-01 10:00:00" in s
    d = h.load_ledger(r)
    d["usage_error"] = {"at": "2026-01-02T11:00:00+00:00", "error": "KeyError"}
    f.save(r, d)
    s = _section(r)
    assert "Последний сбор не удался" in s and "2026-01-02 11:00:00" in s and "KeyError" in s
    for key in ("S1-T1", "Не отнесено"):
        assert "неполные" in _row(s, key)[-1], key
    assert _row(s, "S1-T1")[1:5] == ["5", "6", "7", "8"]  # the stored figures stay visible


def test_report_says_a_task_without_a_passing_verify_counts_the_review_round():
    text = re.sub(r"<[^>]+>", "", _section(_ledger({})))
    assert "окно которой ещё открыто и у которой в этот момент нет успешной проверки (verify), засчитывает этот круг себе" in text


if __name__ == "__main__":
    sys.exit(h.run_all(globals()))
