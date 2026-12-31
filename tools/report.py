"""Harness v2 program status report tool: the Russian HTML PROGRAM STATUS page built from the ledger and git. No model calls.

The page is rendered from scratch on every run (nothing is merged with an older file).
Default output: <git top-level>/reports/<PROJECT>_PROGRAM_STATUS_LIVE.ru.html.
A file whose first 400 bytes lack the marker comment is treated as hand-made and never overwritten.
Usage: python tools/report.py [--out PATH] [--stage]   (--stage: pre-commit mode, adds the report and document copies to the commit)
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from enum import Enum, auto
from pathlib import Path, PurePosixPath
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ledger  # noqa: E402
from report_documents import git_environment  # noqa: E402

MARKER = "<!-- harness-report v1 -->"
E = lambda x: html.escape(str(x), quote=True)  # noqa: E731
NR = "NR"  # not recorded / not measurable

# ledger state -> (css key for bars and swatches, pill class, Russian label, group)
STATE_VIEW = {
    "done": ("accepted", "state-accepted", "принято", "done"),
    "verified": ("registry-review", "state-registry-review", "на ревью", "review"),
    "in_progress": ("registry-progress", "state-registry-progress", "в работе", "wip"),
    "implemented": ("registry-progress", "state-registry-progress", "код готов, ждёт тестов", "wip"),
    "not_run": ("registry-progress", "state-registry-progress", "тесты не запускались", "wip"),
    "failed": ("registry-blocked", "state-registry-blocked", "тесты красные", "red"),
    "todo": ("registry-open", "state-registry-open", "не начато", "todo"),
    "superseded": ("registry-superseded", "state-registry-superseded", "заменено планом", "superseded"),
}
GROUPS = [("done", "принято"), ("review", "на ревью"), ("wip", "в работе + код готов"), ("red", "тесты красные"), ("todo", "не начато"),
          ("superseded", "заменено планом")]
GROUP_CSS = {"done": ("accepted", "state-accepted"), "review": ("registry-review", "state-registry-review"),
             "wip": ("registry-progress", "state-registry-progress"), "red": ("registry-blocked", "state-blocked"),
             "todo": ("registry-open", "state-registry-open"), "superseded": ("registry-superseded", "state-registry-superseded")}
REMAINING = {"todo": "Код не написан.", "in_progress": "Закончить код и записать коммит с Task:.",
             "implemented": "Тесты не запускались на последнем коммите задачи.", "not_run": "Тесты не запущены (см. основание).",
             "verified": "Ревью не принято для последнего коммита.", "failed": "Исправить код и повторить тесты.", "done": "—",
             "superseded": "— (заменено планом)"}
NEXT_CMD = {"todo": "/next", "in_progress": "/next", "implemented": "/verify", "not_run": "/verify", "verified": "/ship",
            "failed": "исправить, затем /verify", "done": "—", "superseded": "—"}
RISK_RU = {"trivial": "тривиально", "local": "локально", "multi-module": "несколько модулей", "risky": "опасно"}
BUCKETS = ("code", "docs", "tests", "other")
_AUTO_DOCUMENT_CATALOG = object()


def view(state: str) -> tuple:
    return STATE_VIEW.get(state, ("registry-open", "state-registry-open", str(state), "todo"))


# ---------------------------------------------------------------- git access

def safe_url(url: str) -> str:
    """A remote URL without credentials: userinfo (user:token@), query and fragment are dropped, so a token embedded
    in the remote never reaches a report that the pre-commit hook puts into git history."""
    u = re.split(r"[?#]", (url or "").strip(), 1)[0]  # query and fragment first, for every URL form
    if "://" not in u:
        return re.sub(r"^[^@/\s]+:[^@/\s]*@", "", u) if re.match(r"^[^@/\s]+:[^@/\s]*@", u) else u
    scheme, rest = u.split("://", 1)
    rest = re.split(r"[?#]", rest, 1)[0]
    host_path = rest.split("/", 1)
    host = host_path[0].rsplit("@", 1)[-1]
    return scheme + "://" + host + ("/" + host_path[1] if len(host_path) > 1 else "")


BUDGET_S = 60.0
DEADLINE = float("inf")  # set to now + BUDGET_S when main() starts


class Git:
    """Read-only git access in one folder; every failure becomes an empty answer, never an exception."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self._commits: dict[str, tuple | None] = {}
        self._pushed: dict[str, bool] = {}

    def run(self, *args) -> tuple[int, str]:
        if time.monotonic() > DEADLINE:  # one time budget for the whole report: later git calls answer 'unknown'
            return 124, ""
        env = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")}
        try:
            r = subprocess.run(["git", *args], capture_output=True, text=True, encoding="utf-8", errors="replace",
                               cwd=self.root, env=env, timeout=60)
        except (OSError, subprocess.SubprocessError):
            return 127, ""
        return r.returncode, r.stdout.strip()

    def out(self, *args) -> str:
        rc, o = self.run(*args)
        return o if rc == 0 else ""

    def snapshot(self) -> dict:
        s = {"head": self.out("rev-parse", "HEAD"), "branch": self.out("rev-parse", "--abbrev-ref", "HEAD"),
             "upstream": self.out("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"),
             "ahead": None, "behind": None, "remote_url": ""}
        s["short"] = s["head"][:7]
        s["remote"] = s["upstream"].split("/", 1)[0] if s["upstream"] else "origin"
        s["remote_url"] = safe_url(self.out("remote", "get-url", s["remote"]) or self.out("config", "--get", f"remote.{s['remote']}.url"))
        if s["upstream"]:
            lr = self.out("rev-list", "--left-right", "--count", "HEAD...@{upstream}").split()
            if len(lr) == 2 and all(x.isdigit() for x in lr):
                s["ahead"], s["behind"] = int(lr[0]), int(lr[1])
        return s

    def is_pushed(self, sha: str, upstream: str) -> bool:
        """True only when git confirms the commit is an ancestor of the upstream tip."""
        if sha not in self._pushed:
            self._pushed[sha] = bool(upstream) and self.run("merge-base", "--is-ancestor", sha, "@{upstream}")[0] == 0
        return self._pushed[sha]

    def commit(self, sha: str) -> tuple | None:
        """(committer timestamp, {bucket: added+deleted lines}) or None when the commit is unknown here."""
        if sha not in self._commits:
            rc, o = self.run("show", "--numstat", "--format=%ct", sha)
            info = None
            lines = o.splitlines()
            if rc == 0 and lines and lines[0].isdigit():
                counts = dict.fromkeys(BUCKETS, 0)
                for ln in lines[1:]:
                    parts = ln.split("\t", 2)
                    if len(parts) == 3:
                        n = sum(int(x) for x in parts[:2] if x.isdigit())
                        counts[bucket_of(parts[2])] += n
                info = (int(lines[0]), counts)
            self._commits[sha] = info
        return self._commits[sha]

    def log(self, n: int = 30) -> list[dict]:
        o = self.out("log", f"-{n}", "--numstat",
                     "--format=%x1e%h%x1f%ct%x1f%s%x1f%(trailers:key=Task,valueonly,separator=%x2c)%x1f")
        res = []
        for rec in o.split("\x1e"):
            f = rec.split("\x1f", 4)
            if len(f) == 5 and f[1].isdigit():
                res.append({"sha": f[0], "ts": int(f[1]), "subject": f[2], "task": f[3].strip().replace("\n", ", "),
                            "files": sum(1 for ln in f[4].splitlines() if ln.count("\t") >= 2)})
        return res


def bucket_of(path: str) -> str:
    p = "/" + path.replace("\\", "/").lower().lstrip("/")
    name = p.rsplit("/", 1)[-1]
    if "/tests/" in p or "test_" in name or "_test" in name or ".spec." in name:
        return "tests"
    if name.endswith((".md", ".rst", ".txt")) or p.startswith(("/docs/", "/core/", "/reports/")):
        return "docs"
    if name.endswith((".json", ".yaml", ".yml", ".lock", ".toml", ".ini", ".cfg")) or p.startswith(("/.github/", "/.harness/")):
        return "other"
    return "code"


# ---------------------------------------------------------------- small helpers

def pct(n: int, m: int) -> float:
    return n / m * 100 if m else 0.0


def fmt_pct(v: float) -> str:
    return f"{v:.1f}".replace(".", ",") + "%"


def ru_task_word(n: int) -> str:
    n100, n10 = n % 100, n % 10
    if n100 not in range(11, 15) and n10 == 1:
        return "задача"
    if n100 not in range(11, 15) and n10 in (2, 3, 4):
        return "задачи"
    return "задач"


def fmt_ts(ts: int | None) -> str:
    return dt.datetime.fromtimestamp(ts).astimezone().strftime("%Y-%m-%d %H:%M") if ts else NR


def fmt_dur(sec: float) -> str:
    sec = max(0, int(sec))
    if sec < 3600:
        return f"{max(1, sec // 60)} мин"
    if sec < 86400:
        return f"{sec // 3600} ч {sec % 3600 // 60} мин"
    return f"{sec // 86400} д {sec % 86400 // 3600} ч"


def tzinfo_text() -> str:
    n = dt.datetime.now().astimezone()
    return f"{n.strftime('%Y-%m-%d %H:%M')} (UTC{n.strftime('%z')[:3]}:{n.strftime('%z')[3:]})"


def safe_name(project: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", str(project)) or "project"


def all_tasks(d: dict) -> list[tuple[dict, dict]]:
    return [(s, t) for s in d.get("sprints", []) for t in s.get("tasks", [])]


def group_counts(tasks: list[dict]) -> dict:
    c = dict.fromkeys((g for g, _ in GROUPS), 0)
    for t in tasks:
        c[view(t.get("state", "todo"))[3]] += 1
    return c


def seg_bar(parts: list[tuple[str, int, str]], total: int, cls: str = "bar") -> str:
    """parts: (css key, count, tooltip). Segments with a zero count are skipped."""
    segs = "".join(f'<span class="{k}" style="width:{pct(n, total):.4f}%" title="{E(tip)}"></span>' for k, n, tip in parts if n)
    return f'<div class="{cls}">{segs}</div>'


def commits_info(g: Git, t: dict) -> tuple[list[str], list[int], dict]:
    """Recorded commits of a task, their timestamps and summed bucket line counts (known commits only)."""
    shas = [c for c in t.get("commits") or [] if isinstance(c, str)]
    stamps, counts = [], dict.fromkeys(BUCKETS, 0)
    for c in shas:
        info = g.commit(c)
        if info:
            stamps.append(info[0])
            for k in BUCKETS:
                counts[k] += info[1][k]
    return shas, stamps, counts


def shares_text(counts: dict | None) -> tuple[str, str]:
    """('a / b / c / d %' or 'NR / NR / NR / NR', raw-count tooltip)."""
    total = sum(counts.values()) if counts else 0
    if not total:
        return " / ".join([NR] * 4), "нет точно связанных коммитов или изменённых строк"
    shown = " / ".join(f"{round(counts[k] / total * 100)}" for k in BUCKETS) + " %"
    tip = "; ".join(f"{k}: {counts[k]} строк" for k in BUCKETS) + f"; всего {total} (добавлено + удалено)"
    return shown, tip


# ---------------------------------------------------------------- facts

def gather(d: dict, g: Git) -> dict:
    snap = g.snapshot()
    pairs = all_tasks(d)
    total = len(pairs)
    done = [t for _, t in pairs if t.get("state") == "done"]
    checked = bool(snap["upstream"])
    shipped = [t for t in done if t.get("commits") and all(g.is_pushed(c, snap["upstream"]) for c in t["commits"])] if checked else []
    ap = d.get("approval") or {}
    if snap["head"] and ap.get("head") == snap["head"]:
        gpt = "APPROVE для текущего коммита"
    elif ap.get("head"):
        gpt = "APPROVE устарел (был новый коммит)"
    else:
        gpt = "ещё не было"
    if not checked:
        remote = "отправка на remote не проверена"
    elif snap["ahead"] is None:
        remote = "расхождение с upstream не определено"
    elif snap["ahead"] == 0 and snap["behind"] == 0:
        remote = "синхронно с upstream"
    else:
        remote = f"впереди на {snap['ahead']}, позади на {snap['behind']}"
    return {"source": d.get("source") or "", "snap": snap, "total": total, "done": len(done), "shipped": len(shipped) if checked else None,
            "checked": checked, "gpt": gpt, "remote": remote, "groups": group_counts([t for _, t in pairs])}


DOC_LABELS = {
    "master_plan": "Мастер-план", "tdd": "Технический дизайн (TDD)", "architecture": "Архитектура",
    "retrospective": "Ретроспективы", "decision_log": "Журнал решений", "lessons_log": "Журнал уроков",
    "project_overview": "Обзор проекта", "backlog": "Бэклог", "supporting": "Сопроводительные документы",
    "historical_handoff": "Историческая передача проекта",
}
DOC_MAX_BYTES = 2_000_000
DOC_MARKER = "<!-- harness-report document v1 -->"


def _document_source(root: Path, raw: object) -> tuple[Path | None, str | None, str | None]:
    """Resolve one canonical repo-relative Markdown/text source without following it outside the repository."""
    if not isinstance(raw, str) or not raw:
        return None, None, "источник не указан"
    if "\\" in raw:
        return None, None, "путь должен использовать прямые косые черты"
    rel = PurePosixPath(raw)
    if (rel.is_absolute() or rel.as_posix() != raw or not rel.parts
            or any(part in ("", ".", "..") or re.match(r"^[A-Za-z]:", part) for part in rel.parts)):
        return None, None, "нужен канонический относительный путь от корня репозитория"
    try:
        base = root.resolve()
        source = base.joinpath(*rel.parts).resolve()
        if base not in source.parents:
            return None, None, "источник выходит за пределы репозитория"
        if not source.is_file():
            return None, rel.as_posix(), "файл не найден"
        if source.suffix.lower() not in (".md", ".txt"):
            return None, rel.as_posix(), "поддерживаются только Markdown и текстовые файлы"
        if source.stat().st_size > DOC_MAX_BYTES:
            return None, rel.as_posix(), "файл больше допустимого размера"
    except (OSError, RuntimeError) as e:
        return None, rel.as_posix(), f"источник недоступен ({type(e).__name__})"
    return source, rel.as_posix(), None


def document_catalog(root: Path) -> dict | None:
    """Read the optional repository document catalog and resolve each listed source safely."""
    cfg = root / ".harness" / "report-documents.json"
    if not cfg.is_file():
        return None
    try:
        if cfg.stat().st_size > 128_000:
            raise ValueError("файл каталога больше 128 КБ")
        data = json.loads(cfg.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            raise ValueError("корень каталога должен быть объектом")
        rows = {}
        for key, required in (("required_documents", True), ("available_documents", False)):
            if key not in data:
                raise ValueError(f"{key} отсутствует")
            source_rows = data.get(key, [])
            if not isinstance(source_rows, list):
                raise ValueError(f"{key} должен быть списком")
            rows[key] = []
            for item in source_rows:
                if not isinstance(item, dict):
                    rows[key].append({"kind": "unknown", "error": "запись каталога должна быть объектом"})
                    continue
                kind = item.get("kind") if isinstance(item.get("kind"), str) else "unknown"
                path, canonical, error = _document_source(root, item.get("source"))
                if required and item.get("status") == "missing":
                    error = "обязательный документ отмечен как отсутствующий"
                    path = None
                rows[key].append({"kind": kind, "label": DOC_LABELS.get(kind, kind), "source": canonical,
                                  "path": path, "error": error})
        return {"required": rows["required_documents"], "available": rows["available_documents"], "error": None}
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError) as e:
        return {"required": [], "available": [], "error": f"каталог не прочитан ({type(e).__name__}: {e})"}


def _url_path(raw: str) -> str:
    return "/".join(quote(part, safe="-._~") for part in PurePosixPath(raw.replace("\\", "/")).parts)


def _relative_url(target: Path, base: Path) -> str:
    try:
        rel = Path(os.path.relpath(target, base)).as_posix()
    except ValueError:
        return target.as_uri()
    return _url_path(rel)


def _document_row(item: dict, out: Path) -> str:
    label = E(item.get("label") or item.get("kind") or "unknown")
    if item.get("error"):
        return f'<li><strong>{label}</strong> — {E(item["error"])}'
    source = item["path"]
    copy = out.with_name(out.name + ".docs") / Path(*PurePosixPath(item["source"]).parts[:-1],
                                                     PurePosixPath(item["source"]).name + ".html")
    copy_href = _relative_url(copy, out.parent)
    source_href = _relative_url(source, out.parent)
    return (f'<li><strong>{label}</strong> — <a href="{E(copy_href)}">копия в отчёте</a> · '
            f'<a href="{E(source_href)}">исходник</a> <code>{E(item["source"])}</code>')


def sec_documents(catalog: dict | None, out: Path) -> str:
    if catalog is None:
        return ""
    if catalog["error"]:
        return ('<section class="panel" id="project-documents"><h2>Документация проекта</h2>'
                f'<p role="status">{E(catalog["error"])}</p></section>')
    required = "".join(_document_row(x, out) + "</li>" for x in catalog["required"])
    available = "".join(_document_row(x, out) + "</li>" for x in catalog["available"])
    return ('<section class="panel" id="project-documents"><h2>Документация проекта</h2>'
            '<h3>Обязательные документы</h3><ul>' + (required or "<li>Не перечислены.</li>") + "</ul>"
            '<h3>Доступные документы</h3><ul>' + (available or "<li>Не перечислены.</li>") + "</ul></section>")


def document_copy_plan(catalog: dict | None, out: Path) -> list[tuple[Path, str]]:
    """Build every generated document copy without writing any output."""
    if catalog is None or catalog["error"]:
        return []
    docs_dir = out.with_name(out.name + ".docs")
    seen = set()
    planned = []
    for item in catalog["required"] + catalog["available"]:
        source = item.get("path")
        source_rel = item.get("source")
        if source is None or source_rel in seen:
            continue
        seen.add(source_rel)
        rel = PurePosixPath(source_rel)
        dest = docs_dir.joinpath(*rel.parts[:-1], rel.name + ".html")
        if "content" in item:
            text = item["content"]
        else:
            text = source.read_text(encoding="utf-8-sig", errors="replace")
        report_href = _relative_url(out, dest.parent)
        source_href = _relative_url(source, dest.parent)
        page = (f"<!doctype html>\n{DOC_MARKER}\n<html lang=\"ru\"><head>"
                '<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
                '<style>body{font:1rem/1.55 system-ui;margin:2rem auto;padding:0 1rem;max-width:76rem}pre{overflow:auto;white-space:pre-wrap}</style>'
                f"<title>{E(source_rel)}</title></head><body><nav aria-label=\"Документация проекта\">"
                f'<p><a href="{E(report_href)}">Программный отчёт</a> · '
                f'<a href="{E(source_href)}">Открыть исходник: {E(source_rel)}</a></p></nav>'
                f"<main><pre>{E(text)}</pre></main></body></html>\n")
        planned.append((dest, page))
    return planned


# ---------------------------------------------------------------- sections

def sec_hero(d: dict, f: dict, root: Path) -> str:
    s = f["snap"]
    if f["checked"]:
        lead = f'<b>{fmt_pct(pct(f["shipped"], f["total"]))}</b> проекта закрыто и отправлено ({f["shipped"]} из {f["total"]} задач: принято и все коммиты есть на remote)'
    else:
        lead = f'<b>{NR}</b> проекта закрыто и отправлено: отправка на remote не проверена'
    sprints = d.get("sprints", [])
    closed = sum(1 for x in sprints if x.get("state") == "closed")
    gr = f["groups"]
    tiles = [(f'{f["done"]}/{f["total"]}', "принято"), (gr["review"], "на ревью"), (gr["wip"] + gr["red"], "в работе"),
             (gr["todo"], "не начато"), *([(gr["superseded"], "заменено планом")] if gr["superseded"] else []),
             (f"{closed}/{len(sprints)}", "спринтов закрыто"), (f["gpt"], "GPT-PM"), (f["remote"], "remote")]
    up = f'upstream {s["upstream"]}' if s["upstream"] else "upstream не настроен"
    return (f'<header class="hero" id="program-progress"><h1>Визуальный прогресс всей программы</h1>'
            f'<p class="headline">{lead} · <b>принято {f["done"]}/{f["total"]} задач</b></p>'
            f'<p class="muted">Снимок: {E(tzinfo_text())} · проект {E(d.get("project", NR))} · папка {E(root)} · '
            f'ветка {E(s["branch"] or NR)} · HEAD {E(s["short"] or NR)} · {E(up)}</p>'
            '<div class="metrics">' + "".join(f'<div class="metric"><b>{E(a)}</b><span>{E(b)}</span></div>' for a, b in tiles)
            + "</div></header>")


def sec_provenance(d: dict, f: dict, root: Path) -> str:
    s = f["snap"]
    ab = "" if s["ahead"] is None else f" · впереди {s['ahead']}, позади {s['behind']} относительно {s['upstream']}"
    git_txt = f'{s["remote_url"] or "remote не настроен"} · {s["branch"] or NR} @ {s["head"] or NR}{ab}'
    return ('<!-- report-conform:begin --><div class="rc-bar"><dl>'
            f'<dt>Проект</dt><dd>{E(d.get("project", NR))}</dd><dt>Папка</dt><dd>{E(root)}</dd><dt>Git</dt><dd>{E(git_txt)}</dd></dl>'
            '<button id="rc-copy" class="rc-copy" type="button" data-idle="Копировать страницу" data-done="Скопировано" '
            'data-fail="Выделите вручную">Копировать страницу</button></div><!-- report-conform:end -->')


def sec_program(f: dict) -> str:
    n, m = f["done"], f["total"]
    p = pct(n, m)
    gr = f["groups"]
    sup = gr["superseded"]
    rows = []
    for key, label in GROUPS:
        css, pill = GROUP_CSS[key]
        rows.append(f'<div class="gate-chart-row"><span class="gate-chart-name">{E(label)}</span><strong>{gr[key]}</strong>'
                    f'{seg_bar([(css, gr[key], f"{label}: {gr[key]} из {m}")], m)}'
                    f'<span class="pill {pill}">{fmt_pct(pct(gr[key], m))}</span></div>')
    return ('<section class="panel program-visual" id="program-visual"><h2>Прогресс программы</h2>'
            '<nav class="chart-jump" aria-label="Навигация по графикам"><a href="#program-visual">Вся программа</a>'
            '<a href="#gate-charts">По состояниям</a><a href="#sprint-distribution">По спринтам</a><a href="#active-sprint">Активный спринт</a></nav>'
            '<p class="chart-note">Принято = задача в состоянии done: тесты зелёные на последнем коммите и ревью принято.</p>'
            f'<div class="program-total"><b>{fmt_pct(p)}</b><span>принято {n} из {m} задач</span></div>'
            + seg_bar([("accepted", n, f"принято: {n}"), ("registry-superseded", sup, f"заменено планом: {sup}"),
                       ("remaining", m - n - sup, f"осталось: {m - n - sup}")], m, "bar overall-progress")
            + f'<p class="progress-caption"><code>{n} ÷ {m} × 100 = {fmt_pct(p)}</code> · знаменатель {m} — все места задач в плане '
            + f'({E(f.get("source") or ".harness/ledger.json")}, все спринты; из них {sup} заменено планом: они входят в знаменатель и показаны отдельно).</p><h3 id="gate-charts">Задачи по состояниям</h3>'
            '<p class="gate-chart-note">Один цвет означает одно состояние во всех графиках страницы.</p>'
            '<div class="gate-chart-list">' + "".join(rows) + "</div></section>")


SCOPE_CLASSES = [("PERSONAL", "Личный объём", "нужно одному человеку: свои подключения, решения, поиск, уведомления, права на свои данные"),
                 ("FOUNDATION", "Общая основа", "нужно обоим объёмам: изоляция данных, выпуск, безопасность, тесты, управление"),
                 ("ORGANIZATION", "Организационный объём", "имеет смысл только при нескольких участниках; заморожен решением оператора"),
                 ("UNCLEAR", "Не размечено", "правило разметки не сработало или задачи нет в файле разметки")]


def sec_scope_split(d: dict, root: Path) -> str:
    """Optional section: program progress split by product scope.

    A project opts in with `.harness/scope-split.json`: {"classification": "<repo-relative JSON>", "basis": "<text>"}.
    The classification file lists {"id": <task id>, "cls": PERSONAL|ORGANIZATION|FOUNDATION|UNCLEAR}. Task states are
    always read from the ledger at render time, so the bars follow every commit; the file only assigns classes.
    Without the config file, when it cannot be read, or when the classification path leaves the repository, the
    section is not rendered. Counts use the stored ledger states, not the display groups, so the rows mean the same
    in every project.
    """
    cfg_path = root / ".harness" / "scope-split.json"
    if not cfg_path.is_file():
        return ""

    def skip(reason: str) -> str:
        # The project opted in, so a failure is reported on stderr; the report itself still renders without the section.
        print(f"report: scope-split section skipped: {reason}", file=sys.stderr)
        return ""

    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        rel = str(cfg["classification"])
        src = (root / rel).resolve()
        if root.resolve() not in src.parents:
            return skip("classification path leaves the repository")
        if not src.is_file() or src.stat().st_size > 5_000_000:
            return skip("classification is not a regular file of at most 5 MB")
        data = json.loads(src.read_text(encoding="utf-8-sig"))
        cls_of = {str(t["id"]): str(t.get("cls", "UNCLEAR")).strip().upper()
                  for t in data.get("tasks", []) if isinstance(t, dict) and "id" in t}
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError):
        return skip("config or classification cannot be read")
    known = {k for k, _, _ in SCOPE_CLASSES}
    buckets: dict[str, list[dict]] = {k: [] for k, _, _ in SCOPE_CLASSES}
    for _, t in all_tasks(d):
        c = cls_of.get(str(t.get("id")), "UNCLEAR")
        buckets[c if c in known else "UNCLEAR"].append(t)
    total = sum(len(v) for v in buckets.values())
    if not total:
        return ""
    rows = []
    for key, label, hint in SCOPE_CLASSES:
        tasks = buckets[key]
        m = len(tasks)
        st = {k: sum(1 for t in tasks if t.get("state", "todo") == k)
              for k in ("done", "verified", "in_progress", "implemented", "not_run", "failed", "superseded")}
        done = st["done"]
        rest = m - sum(st.values())
        bar = seg_bar([("accepted", done, f"принято по ledger: {done}"),
                       ("registry-review", st["verified"], f"на ревью: {st['verified']}"),
                       ("registry-progress", st["in_progress"], f"в работе: {st['in_progress']}"),
                       (view("implemented")[0], st["implemented"], f"{view('implemented')[2]}: {st['implemented']}"),
                       (view("not_run")[0], st["not_run"], f"{view('not_run')[2]}: {st['not_run']}"),
                       ("registry-blocked", st["failed"], f"заблокировано: {st['failed']}"),
                       ("registry-superseded", st["superseded"], f"заменено планом: {st['superseded']}"),
                       ("remaining", rest, f"не начато: {rest}")], m or 1)
        rows.append(f'<div class="gate-chart-row"><span class="gate-chart-name" title="{E(hint)}">{E(label)}</span>'
                    f'<strong>{done} из {m}</strong>{bar}<span class="pill state-accepted">{fmt_pct(pct(done, m))}</span></div>'
                    f'<p class="muted">{E(hint)}. Доля программы: {fmt_pct(pct(m, total))} ({m} {ru_task_word(m)}); '
                    f'написано, но не принято: {st["implemented"] + st["verified"] + st["not_run"]}; не начато: {rest}.</p>')
    basis = str(cfg.get("basis") or "")
    return ('<section class="panel program-visual" id="scope-split"><h2>Прогресс по объёму продукта: личный и организационный</h2>'
            f'<p class="chart-note">{E(basis)} Классы задач берутся из файла разметки <code>{E(rel)}</code> '
            f'({E(str(data.get("generated_at") or NR))}); состояния задач — из ledger на момент сборки отчёта. '
            'Разметка сделана по правилам над кодом блока и текстом задачи и не является продуктовым решением по каждой задаче. '
            'Процент — доля задач класса в состоянии «принято по ledger».</p>'
            '<div class="gate-chart-list">' + "".join(rows) + "</div></section>")


def sprint_row(g: Git, s: dict, active_id: str | None) -> str:
    tasks = s.get("tasks", [])
    m = len(tasks)
    gr = group_counts(tasks)
    stamps, counts = [], dict.fromkeys(BUCKETS, 0)
    for t in tasks:
        _, st, cn = commits_info(g, t)
        stamps += st
        for k in BUCKETS:
            counts[k] += cn[k]
    parts = [(GROUP_CSS[k][0], gr[k], f"{lab}: {gr[k]}/{m}") for k, lab in GROUPS]
    aria = f'{s["id"]}: ' + "; ".join(f"{lab} {gr[k]}/{m}" for k, lab in GROUPS if gr[k])
    if not stamps:
        dur, dur_tip = NR, "нет коммитов, записанных на задачах спринта"
    elif s["id"] == active_id:
        dur, dur_tip = fmt_dur(time.time() - min(stamps)), f"от первого коммита {fmt_ts(min(stamps))} до сейчас"
    else:
        dur, dur_tip = fmt_dur(max(stamps) - min(stamps)), f"от {fmt_ts(min(stamps))} до {fmt_ts(max(stamps))}"
    shown, tip = shares_text(counts)
    state = s.get("state") if s.get("state") in ("open", "closed") else "open"
    state_label = "закрыт" if state == "closed" else "открыт"
    summary = f'{state_label} · {gr["done"]}/{m} принято · {gr["review"]} на ревью · {gr["wip"] + gr["red"]} в работе' + (f' · {gr["superseded"]} заменено' if gr["superseded"] else "")
    return (f'<div class="sprint-chart-row" data-state="{state}" id="sp-{E(s["id"])}"><span class="sprint-chart-name"><b>Спринт {E(s["id"])} — {m} задач</b> '
            f'{E(s.get("title", ""))}</span>'
            f'<div class="sprint-chart-bar" role="img" aria-label="{E(aria)}">'
            + "".join(f'<span class="{k}" style="width:{pct(n, m):.4f}%" title="{E(tp)}"></span>' for k, n, tp in parts if n)
            + f'</div><strong>{E(summary)}</strong><span class="sprint-duration" title="{E(dur_tip)}">{E(dur)}</span>'
            f'<span class="sprint-ratio" title="{E(tip)}">{E(shown)}</span></div>')


def sec_sprints(d: dict, g: Git) -> str:
    act = ledger.active_sprint(d, g.out("symbolic-ref", "--short", "-q", "HEAD") or None) if d.get("sprints") else None
    legend = "".join(f'<span><i class="swatch {GROUP_CSS[k][0]}"></i> {E(lab)}</span>' for k, lab in GROUPS)
    rows = "".join(sprint_row(g, s, act["id"] if act else None) for s in d.get("sprints", [])) or '<p class="muted">Спринтов в реестре нет.</p>'
    return ('<section class="panel" id="sprint-distribution"><h2 id="sprint-charts">Распределение по спринтам</h2>'
            f'<div class="sprintlegend registry-legend">{legend}</div>'
            '<p class="muted">Длительность: от времени первого до времени последнего коммита, записанного на задачах спринта '
            f'(активный спринт: до текущего момента; часовой пояс UTC{E(dt.datetime.now().astimezone().strftime('%z')[:3] + ':' + dt.datetime.now().astimezone().strftime('%z')[3:])}). '
            'Доли code / docs / tests / other считаются по строкам (добавлено + удалено, git numstat) этих коммитов.</p>'
            '<div class="sprint-chart-list"><div class="sprint-chart-columns"><span>Спринт</span><span>Статус задач</span>'
            '<span>Итог</span><span>Длительность</span><span>code / docs / tests / other</span></div>' + rows + "</div></section>")


def evidence_html(t: dict) -> str:
    v, r, rt = t.get("verify") or {}, t.get("review") or {}, t.get("routing") or {}
    out = []
    out.append(f'<p>Тесты: <b>{E(v.get("result", "NOT_RUN"))}</b>' + (f' — {E(v.get("evidence"))}' if v.get("evidence") else "") + "</p>")
    out.append(f'<p>Ревью: <b>{E(r.get("result", NR))}</b>' + (f', замечаний: {E(r.get("findings", NR))}' if r else "") + "</p>")
    revs = rt.get("reviewers") or []
    if revs:
        out.append("<p>Ревьюеры: " + "; ".join(f'{E(x.get("agent", NR))} ({E(x.get("reason", NR))})' for x in revs if isinstance(x, dict)) + "</p>")
    if rt:
        out.append(f'<p>Риск: {E(RISK_RU.get(rt.get("risk"), rt.get("risk", NR)))} — {E(rt.get("risk_reason", NR))}</p>')
    if t.get("run"):
        out.append(f'<p>Запуск: <code>{E(t["run"])}</code></p>')
    return "".join(out)


def risk_text(t: dict) -> str:
    rt = t.get("routing") or {}
    risk = rt.get("risk") or t.get("risk")
    return f'{RISK_RU.get(risk, risk)}' if risk and risk not in ("trivial", "local") else "—"


def sec_active(d: dict, g: Git) -> str:
    s = ledger.active_sprint(d, g.out("symbolic-ref", "--short", "-q", "HEAD") or None) if d.get("sprints") else None
    s = s or (d["sprints"][-1] if d.get("sprints") else None)
    head = '<section class="panel" id="active-sprint"><h2>Активный спринт</h2>'
    if not s:
        return head + '<p class="muted">В реестре нет спринтов.</p></section>'
    tasks = s.get("tasks", [])
    n = sum(1 for t in tasks if t.get("state") == "done")
    sup = sum(1 for t in tasks if t.get("state") == "superseded")
    rows = []
    for t in tasks:
        st = t.get("state", "todo")
        css, pill, label, _ = view(st)
        shas, stamps, counts = commits_info(g, t)
        window = f'{fmt_ts(min(stamps))} → {fmt_ts(max(stamps))}' if stamps else NR
        cm = " ".join(f"<code>{E(c[:7])}</code>" for c in shas) or "—"
        shown, tip = shares_text(counts if stamps else None)
        rows.append(
            f'<tr data-state="{E(st)}"><td><code>{E(t.get("id", NR))}</code><br><span class="muted">позиция реестра</span><br>{E(t.get("title", ""))}</td>'
            "<td><ol>" + "".join(f"<li>{E(c)}</li>" for c in t.get("criteria") or []) + "</ol></td>"
            f'<td><span class="pill {pill}">{E(label)}</span></td>'
            f"<td><details><summary>Основание</summary>{evidence_html(t)}</details></td>"
            f"<td>{E(REMAINING.get(st, NR))}</td><td>{E(risk_text(t))}</td><td>{E(NEXT_CMD.get(st, NR))}</td>"
            f"<td>{cm}<br><span class=\"muted\">{E(window)}</span></td><td title=\"{E(tip)}\">{E(shown)}</td></tr>")
    cols = ["Позиция / задача", "Критерий приёмки", "Фактический статус", "Код / test / Git evidence", "Остаток", "Зависимость",
            "Владелец / следующий шаг", "Exact task-ID commits / окно", "Доли code/docs/tests/other"]
    return (head + f'<p class="active-summary"><b>Спринт {E(s["id"])}</b> — {E(s.get("title", ""))}: принято {n} из {len(tasks)}' + (f', заменено планом {sup}' if sup else "") + ', '
            f'состояние спринта: {E(s.get("state", NR))}.</p><div class="wrap"><table class="active-sprint-table"><thead><tr>'
            + "".join(f"<th>{c}</th>" for c in cols) + "</tr></thead><tbody>" + "".join(rows) + "</tbody></table></div></section>")


TOKEN_KEYS = ("input", "output", "cache_write", "cache_read")
TOKEN_NR = "не записано"


def token_rows(tokens) -> dict:
    """{(role, model): [input, output, cache_write, cache_read]} of a collected value; {} when nothing was collected."""
    rows = {}
    for role, models in ((tokens or {}).get("by_role") or {}).items():
        for model, c in models.items():
            rows[(role, model)] = [int(c.get(k) or 0) for k in TOKEN_KEYS]
    return rows


def token_cells(rows: dict) -> str:
    if not rows:
        return f'<td colspan="4" class="muted">{TOKEN_NR}</td>'
    return "".join(f'<td>{sum(col):,}</td>'.replace(",", "\u00a0") for col in zip(*rows.values()))


def token_line(label: str, tokens, rows: dict) -> str:
    """One table row; `label` is ready HTML."""
    notes = []
    if rows and not tokens.get("complete"):
        notes.append("данные неполные")
    manual = [f"{k}: {tokens[k]}" for k in ("code", "tests", "docs") if tokens and k in tokens]
    if manual:
        notes.append("внесено вручную — " + ", ".join(manual))
    detail = "".join(f"<tr><td>{E(role)} / {E(model)}</td>{token_cells({(role, model): v})}</tr>"
                     for (role, model), v in sorted(rows.items()))
    if detail:
        label += f'<details><summary>По ролям и моделям</summary><table><tbody>{detail}</tbody></table></details>'
    return f'<tr><td>{label}</td>{token_cells(rows)}<td>{E("; ".join(notes))}</td></tr>'


def sec_tokens(d: dict) -> str:
    head = ("<thead><tr><th>Задача</th><th>Ввод</th><th>Вывод</th><th>Запись в кэш</th><th>Чтение из кэша</th>"
            "<th>Примечание</th></tr></thead>")
    out = []
    failed = d.get("usage_error")  # the last collection failed: no stored figure is final
    shown = lambda v: {**v, "complete": False} if failed and v else v or {}
    stamp = lambda v: str(v)[:19].replace("T", " ") + " " + str(v)[-6:]
    values = [t.get("tokens") for s in d.get("sprints", []) for t in s.get("tasks", [])] + [d.get("tokens_unassigned")]
    times = [v["collected_at"] for v in values if v and v.get("collected_at")]
    if times:
        out.append(f'<p class="muted">Данные собраны: {E(stamp(max(times)))}</p>')
    if failed:
        out.append(f'<p><b>Последний сбор не удался</b> ({E(stamp(failed.get("at")))}, {E(failed.get("error", NR))}): '
                   'цифры ниже могут быть устаревшими.</p>')
    for s in d.get("sprints", []):
        lines, total, partial = [], {}, False
        for t in s.get("tasks", []):
            tokens = shown(t.get("tokens"))
            rows = token_rows(tokens)
            partial |= not rows or not tokens.get("complete")
            for key, v in rows.items():
                total[key] = [a + b for a, b in zip(total.get(key, [0] * len(TOKEN_KEYS)), v)]
            lines.append(token_line(f'<code>{E(t.get("id", NR))}</code> {E(t.get("title", ""))}', tokens, rows))
        lines.append(token_line("<b>Итого по спринту</b>", {"complete": not partial}, total))
        out.append(f'<details{" open" if s.get("state") != "closed" and total else ""}><summary>Спринт {E(s.get("id", NR))}: '
                   f'{"есть данные" if total else TOKEN_NR}</summary><div class="wrap"><table>{head}<tbody>{"".join(lines)}'
                   "</tbody></table></div></details>")
    rest = shown(d.get("tokens_unassigned"))
    out.append(f'<div class="wrap"><table>{head}<tbody>'
               + token_line("<b>Не отнесено ни к одной задаче</b> (все спринты)", rest, token_rows(rest)) + "</tbody></table></div>")
    return ('<section class="panel" id="tokens"><h2>Расход токенов</h2><p class="muted">Считается по журналам сессий '
            'Claude Code; расход других клиентов сюда не входит. Общий круг '
            'ревью спринта не относится ни к одной задаче и стоит в строке «Не отнесено». Но задача, окно которой ещё открыто и '
            'у которой в этот момент нет успешной проверки (verify), засчитывает этот круг себе.</p>' + "".join(out) + "</section>")


def running_agents(root: Path) -> list[dict] | None:
    """Unfinished entries of agents/active.json (written by agent_visibility.py) that belong to this project. Read-only copy
    of the small reader: same state folder rule as _agentio (HARNESS_HOOK_STATE, else the machine config, else
    ~/.harness-hooks), never creates it. A missing file is []; any other failure returns None and sets AGENTS_ERROR."""
    global AGENTS_ERROR
    AGENTS_ERROR = ""
    try:
        state = os.environ.get("HARNESS_HOOK_STATE")
        if not state:  # the hooks read it from the machine config (_agentio.load_machine_config), so do the same
            cfg = Path(os.environ.get("HARNESS_HOOK_CONFIG") or Path.home() / ".harness-hooks" / "config.json")
            try:
                v = json.loads(cfg.read_text(encoding="utf-8-sig")).get("HARNESS_HOOK_STATE")
                if isinstance(v, str) and v.strip() and not v.lstrip().startswith("<"):
                    state = os.path.expandvars(os.path.expanduser(v))
            except (OSError, ValueError, AttributeError):
                state = None
        base = Path(state) if state else Path.home() / ".harness-hooks"
        try:
            agents = json.loads((base / "agents" / "active.json").read_text(encoding="utf-8")).get("agents", [])
        except FileNotFoundError:
            return []
        # entries store the MAIN checkout (agent_visibility), so a report built in a linked worktree compares with that
        top = Path(root)
        r = subprocess.run(["git", "-C", str(root), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10)
        if r.returncode == 0 and r.stdout.strip():
            common = Path(r.stdout.strip())
            top = common.parent if common.name == ".git" else common
        key = os.path.normcase(os.path.normpath(str(top.resolve())))
        return [e for e in agents if isinstance(e, dict) and not e.get("stop")
                and os.path.normcase(os.path.normpath(str(e.get("project") or "-"))) == key]
    except Exception as ex:  # noqa: BLE001
        AGENTS_ERROR = f"{type(ex).__name__}: {ex}"
        return None


AGENTS_ERROR = ""


def sec_agents(root: Path) -> str:
    head = '<section class="panel" id="running-agents"><h2>Запущенные агенты</h2>'
    entries = running_agents(root)
    if entries is None:
        return head + f'<p class="muted">состояние не прочитано: {E(AGENTS_ERROR)}</p></section>'
    rows = []
    now = time.time()
    for e in entries:
        try:  # one bad entry (a string start/activity, a missing field) is skipped, never crashes the report
            start = float(e.get("start") or 0)
            last = max(start, float(e.get("activity") or 0))
            stale = now - last >= 600  # same limit as agent_visibility.UNKNOWN_AFTER_S
            state = "статус неизвестен (нет событий 10+ минут)" if stale else ("подтверждён активным" if e.get("activity") else "старт замечен")
            when = f"{fmt_ts(int(start))} ({fmt_dur(now - start)})" if start else NR
            rows.append(f'<tr><td><code>{E(e.get("type", NR))}</code></td><td>{E(e.get("task", NR))}</td>'
                        f'<td>{E(e.get("model", NR))} / {E(e.get("effort", NR))}</td><td>{E(state)}</td><td>{E(when)}</td></tr>')
        except Exception:  # noqa: BLE001
            continue
    if not rows:
        return head + '<p class="muted">Сейчас агенты этого проекта не запущены.</p></section>'
    cols = ["Роль (тип агента)", "Задача", "Модель / усилие", "Состояние", "Старт (длительность)"]
    return (head + '<div class="wrap"><table><thead><tr>' + "".join(f"<th>{c}</th>" for c in cols) + "</tr></thead><tbody>"
            + "".join(rows) + '</tbody></table></div><p class="muted">Источник: agents/active.json в папке состояния хуков; '
            'только записи без STOP, привязанные к этому проекту.</p></section>')


def sec_stories(d: dict) -> str:
    pairs = all_tasks(d)
    present: dict[str, int] = {}
    rows = []
    for s, t in pairs:
        st = t.get("state", "todo")
        present[st] = present.get(st, 0) + 1
        _, pill, label, _g = view(st)
        crit = t.get("criteria") or []
        v = t.get("verify") or {}
        blob = " ".join([str(t.get("id", "")), str(t.get("title", "")), label, st, str(v.get("evidence", "")), *map(str, crit),
                         *[str(c)[:7] for c in t.get("commits") or []]]).lower()
        rows.append(
            f'<tr data-search="{E(blob)}" data-state="{E(st)}"><td><code>{E(t.get("id", NR))}</code><br>{E(t.get("title", ""))}<br>'
            f'<span class="muted">спринт {E(s["id"])}</span></td><td><span class="pill {pill}">{E(label)}</span></td>'
            f'<td>{E(str(v.get("evidence", "—"))[:200])}</td><td>{E(REMAINING.get(st, NR))}</td><td>{E(risk_text(t))}</td>'
            f"<td>{E(NEXT_CMD.get(st, NR))}</td>"
            f'<td><details><summary>Критерии DoD ({len(crit)})</summary><ol>' + "".join(f"<li>{E(c)}</li>" for c in crit)
            + "</ol></details></td></tr>")
    opts = '<option value="">Все состояния</option>' + "".join(
        f'<option value="{E(k)}">{E(view(k)[2])} ({n})</option>' for k, n in sorted(present.items(), key=lambda kv: ledger.STATES.index(kv[0]) if kv[0] in ledger.STATES else 99))
    legend = "".join(f'<span><i class="swatch {GROUP_CSS[k][0]}"></i> {E(lab)}</span>' for k, lab in GROUPS)
    cols = ["Задача", "Состояние", "Evidence", "Остаток", "Зависимость", "Следующий шаг", "Критерии"]
    return ('<section class="panel" id="stories"><h2>Все истории и критерии</h2>'
            f'<p class="muted">Все задачи всех спринтов: {len(pairs)}. Поиск работает по ID, названию, состоянию, критериям и evidence.</p>'
            f'<div class="sprintlegend evidence-legend">{legend}</div>'
            '<div class="toolbar"><input id="q" placeholder="Найти ID, название или evidence" type="search">'
            f'<select id="st">{opts}</select><button id="open" type="button">Раскрыть все</button>'
            '<button id="close" type="button">Свернуть все</button></div>'
            '<p class="muted hide" id="empty">Ничего не найдено.</p><div class="wrap"><table><thead><tr>'
            + "".join(f"<th>{c}</th>" for c in cols) + "</tr></thead><tbody>" + "".join(rows) + "</tbody></table></div></section>")


def sec_freshness(d: dict, f: dict, root: Path) -> str:
    tasks = [t for _, t in all_tasks(d)]
    impl = sum(1 for t in tasks if t.get("commits"))
    rev = sum(1 for t in tasks if (t.get("review") or {}).get("result") == "accepted")
    run = sum(1 for t in tasks if (t.get("verify") or {}).get("result") == "pass")
    not_run = len(tasks) - run
    lp = ledger.ledger_path()
    items = [
        f"Источники: реестр {E(lp)}; git в папке {E(root)} (log, rev-list, merge-base, show --numstat).",
        f"Дата отсчёта: {E(tzinfo_text())}; HEAD {E(f['snap']['head'] or NR)}.",
        f"Формула прогресса: принято ÷ все задачи реестра = {f['done']} ÷ {f['total']}. Знаменатель — все места задач во всех спринтах (включая заменённые планом, SUPERSEDED: они показаны отдельной категорией «заменено планом»).",
        "Формула «закрыто и отправлено»: задача принята и каждый её коммит — предок @{upstream} (git merge-base --is-ancestor). "
        "Без upstream или без git значение не оценивается.",
        "Доли code/docs/tests/other: добавленные + удалённые строки коммитов, записанных на задачах (git numstat); без таких коммитов — NR.",
        "Длительность: время коммитера первого и последнего коммитов спринта; у активного спринта конец — текущий момент.",
        "Не измерялось: работа в runtime, CI, выпуск (release), содержимое тестов; отчёт не запускает тесты и не вызывает модели.",
    ]
    ev = [("IMPLEMENTED", impl, "у задачи есть записанный коммит"), ("REVIEWED", rev, "ревью принято (review accepted)"),
          ("RUN", run, "тесты запускались и прошли (verify pass)"), ("NOT_RUN", not_run, "тесты не запускались или не прошли")]
    return ('<section class="panel" id="freshness"><h2>Свежесть, формулы и ограничения</h2><ul>'
            + "".join(f"<li>{x}</li>" for x in items) + '</ul><h3>Уровни доказательств (отдельно, не суммируются)</h3><ul>'
            + "".join(f"<li><b>{k}</b>: {n} из {len(tasks)} — {E(tx)}</li>" for k, n, tx in ev) + "</ul></section>")


def alerts_of(d: dict, g: Git, snap: dict) -> list[str]:
    evs = d.get("events", [])
    alerts = []
    errs = [e.get("message", "") for e in ledger.open_hook_errors(d)]  # resolved and acknowledged errors stay in history only
    try:
        log = ledger.ledger_path().parent / "hook-error.log"
        if log.exists():  # shell-level failures never reach the ledger
            # every message the ledger already has (open, resolved or acknowledged) is decided there, not re-raised here
            known = set(errs) | {e.get("message", "") for e in evs if e.get("kind") == "hook-error"}
            acks = [str(e.get("at", "")) for e in evs if e.get("kind") == "hook-error-ack"]
            last_ack = max(acks) if acks else ""
            for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
                stamp, _, rest = line.partition(" ")
                msg = rest.strip() if rest else line.strip()
                if last_ack and stamp and stamp <= last_ack:
                    continue  # log-only line acknowledged by ack-errors
                if msg and msg not in known:
                    errs.append(msg)
                    known.add(msg)
    except OSError:
        pass
    if errs:
        alerts.append(f"Ошибки хуков: {len(errs)}, последняя: {errs[-1]}")
    skips = [e for e in evs if e.get("kind") == "approval-skipped"]
    if skips:
        alerts.append(f"Проверка GPT-PM перед push была отключена {len(skips)} раз(а), последний {skips[-1].get('at', NR)}")
    if snap["head"] and not any(e.get("sha") == snap["head"] for e in evs) and "Task:" in g.out("log", "-1", "--format=%B"):
        alerts.append(f"Коммит {snap['short']} помечен задачей, но реестр его не записал")
    return alerts


def sec_updates(d: dict, g: Git, f: dict) -> str:
    alerts = "".join(f'<p class="note">{E(a)}</p>' for a in alerts_of(d, g, f["snap"]))
    rows = "".join(f'<tr><td><code>{E(c["sha"])}</code></td><td>{E(fmt_ts(c["ts"]))}</td><td>{E(c["subject"])}</td>'
                   f'<td>{E(c["task"] or "—")}</td><td>{c["files"]}</td></tr>' for c in g.log(30))
    if not rows:
        rows = '<tr><td colspan="5">git-журнал недоступен (NR)</td></tr>'
    return ('<section class="panel" id="updates"><h2>Журнал обновлений по коммитам</h2>' + alerts
            + '<p class="muted">Последние 30 коммитов, новые сверху.</p><div class="wrap"><table><thead><tr><th>Коммит</th><th>Время</th>'
            "<th>Тема</th><th>Task</th><th>Файлов</th></tr></thead><tbody>" + rows + "</tbody></table></div></section>")


# ---------------------------------------------------------------- assets and page

def asset_dir() -> Path:
    here = Path(__file__).resolve().parent / "report"
    return here if here.is_dir() else Path(__file__).resolve().parent.parent / "harness" / "report"


def read_asset(name: str) -> str:
    try:
        return (asset_dir() / name).read_text(encoding="utf-8")
    except OSError:
        return ""  # page still renders, just unstyled


def render(d: dict, root, out: Path | None = None, catalog=_AUTO_DOCUMENT_CATALOG) -> str:
    """Render the program report and the configured document index; writing is handled by run()."""
    root = Path(root)
    out = Path(out) if out is not None else default_out(d, root)
    if catalog is _AUTO_DOCUMENT_CATALOG:
        catalog = document_catalog(root)
    g = Git(root)
    f = gather(d, g)
    title = f'{d.get("project", NR)} — программа и все спринты'
    body = (sec_hero(d, f, root) + sec_provenance(d, f, root) + sec_documents(catalog, out) + sec_program(f)
            + sec_scope_split(d, root) + sec_sprints(d, g) + sec_active(d, g) + sec_tokens(d) + sec_agents(root)
            + sec_stories(d) + sec_freshness(d, f, root) + sec_updates(d, g, f))
    return ("<!doctype html>\n" + MARKER + '\n<html lang="ru"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f"<title>{E(title)}</title><style>{read_asset('report.css').replace('</style', '<\\/style')}</style></head>"
            f'<body><main>{body}</main>'
            f"<script>{read_asset('filter.js').replace('</script', '<\\/script')}</script>"
            f"<script>{read_asset('copy.js').replace('</script', '<\\/script')}</script></body></html>\n")


def atomic_write_text(path: Path, text: str, retries: int = 5) -> None:
    """Write through an exclusive temporary file and recheck ownership before replacing."""
    path = Path(path)
    absolute = path.absolute()
    if any(_is_link_or_reparse(part) for part in (absolute, *absolute.parents)):
        raise OSError(f"refusing linked report path: {path}")
    marker = DOC_MARKER if text.startswith(f"<!doctype html>\n{DOC_MARKER}\n") else MARKER
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = None
    tmp = None
    for _ in range(10):
        candidate = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            fh = candidate.open("x", encoding="utf-8", newline="\n")
            tmp = candidate
            break
        except FileExistsError:
            continue
    if fh is None or tmp is None:
        raise FileExistsError(f"could not allocate an exclusive temporary file for {path}")
    try:
        with fh:
            fh.write(text)
        for attempt in range(retries):
            try:
                if _is_link_or_reparse(path):
                    raise OSError(f"refusing linked report path: {path}")
                ownership = _output_ownership(path, marker)
                if ownership is _OutputOwnership.UNOWNED:
                    raise OSError(f"refusing to replace an unowned report file: {path}")
                if ownership is _OutputOwnership.OWNED:
                    os.replace(tmp, path)
                else:
                    # An output created after the ownership check wins. Linking the
                    # complete temporary file publishes atomically without replacing it.
                    try:
                        os.link(tmp, path)
                    except FileExistsError as exc:
                        raise OSError(f"refusing to replace a concurrently created report file: {path}") from exc
                    try:
                        tmp.unlink()
                    except OSError:
                        pass  # the full report is already published
                return
            except PermissionError:
                if attempt == retries - 1:
                    raise
                time.sleep(0.05)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


class _OutputOwnership(Enum):
    ABSENT = auto()
    OWNED = auto()
    UNOWNED = auto()


def _output_ownership(path: Path, marker: str) -> _OutputOwnership:
    """Observe absence and ownership together, so missing output never authorizes replacement."""
    try:
        with path.open("rb") as fh:
            return _OutputOwnership.OWNED if marker.encode() in fh.read(400) else _OutputOwnership.UNOWNED
    except FileNotFoundError:
        return _OutputOwnership.ABSENT
    except OSError:
        return _OutputOwnership.UNOWNED


def is_ours(path: Path, marker: str = MARKER) -> bool:
    """Whether the path may be used as a report output during preflight."""
    return _output_ownership(path, marker) is not _OutputOwnership.UNOWNED


def stage_generated(root: Path, outputs: dict[Path, str], expected_tree: str | None = None) -> None:
    """Stage exact in-memory bytes as one compare-and-swap of Git's index."""
    git = ["git", "-C", str(root)]
    git_env = git_environment(root)

    def git_run(args, **kwargs):
        return subprocess.run([*git, *args], env=git_env, capture_output=True,
                              timeout=30, **kwargs)

    records = bytearray()
    for path, text in outputs.items():
        relative = path.relative_to(root).as_posix()
        blob = git_run(["hash-object", "-w", "--stdin"], input=text.encode("utf-8"))
        if blob.returncode:
            raise OSError(f"git hash-object failed: {blob.stderr.decode('utf-8', 'replace').strip()}")
        oid = blob.stdout.strip()
        records.extend(b"100644 " + oid + b"\t" + relative.encode("utf-8", "surrogateescape") + b"\0")

    index_result = git_run(["rev-parse", "--path-format=absolute", "--git-path", "index"])
    if index_result.returncode:
        raise OSError(f"git index path lookup failed: {index_result.stderr.decode('utf-8', 'replace').strip()}")
    index_path = Path(index_result.stdout.decode("utf-8", "surrogateescape").strip())
    lock_path = index_path.with_name(index_path.name + ".lock")
    if index_path.is_symlink() or getattr(index_path, "is_junction", lambda: False)():
        raise OSError(f"Git index is not a regular file: {index_path}")
    try:
        snapshot = index_path.read_bytes()
    except FileNotFoundError:
        snapshot = None
    temp_fd, temp_name = tempfile.mkstemp(prefix=f".{index_path.name}.report-", suffix=".tmp",
                                          dir=index_path.parent)
    temp_index = Path(temp_name)
    with os.fdopen(temp_fd, "wb") as alternate:
        if snapshot is not None:
            alternate.write(snapshot)
            alternate.flush()
    owns_lock = False
    lock_fd = None
    try:
        alternate_env = git_env.copy()
        alternate_env["GIT_INDEX_FILE"] = str(temp_index)
        if snapshot is None:
            empty = subprocess.run([*git, "read-tree", "--empty"], env=alternate_env,
                                   capture_output=True, timeout=30)
            if empty.returncode:
                raise OSError(f"git read-tree failed: {empty.stderr.decode('utf-8', 'replace').strip()}")

        # Ask Git to interpret only the alternate snapshot. The real index is not
        # locked yet, so these commands cannot contend with our own index.lock.
        current = subprocess.run([*git, "write-tree"], env=alternate_env,
                                 capture_output=True, timeout=30)
        if current.returncode:
            raise OSError(f"git write-tree failed: {current.stderr.decode('utf-8', 'replace').strip()}")
        if expected_tree is not None and current.stdout.decode("ascii").strip() != expected_tree:
            raise OSError("Git index changed while the report was generated; refusing to stage stale output")

        # `update-index --index-info` accepts ignored untracked paths, while
        # `git add` refuses them. Preserve that refusal without blocking paths
        # already present in the selected index (including tracked ignored files).
        for path in outputs:
            relative = path.relative_to(root).as_posix()
            # check-ignore takes a concrete path and rejects literal pathspec magic.
            # The ./ prefix also stops a colon in a filename from starting magic.
            ignored = subprocess.run([*git, "check-ignore", "--quiet", "--", f"./{relative}"],
                                     env=alternate_env, capture_output=True, timeout=30)
            if ignored.returncode == 0:
                raise OSError(f"git add refused ignored untracked output: {relative}")
            if ignored.returncode != 1:
                raise OSError(f"git check-ignore failed for {relative}: "
                              f"{ignored.stderr.decode('utf-8', 'replace').strip()}")

        result = subprocess.run([*git, "update-index", "-z", "--index-info"], env=alternate_env,
                                input=bytes(records), capture_output=True, timeout=30)
        if result.returncode:
            raise OSError(f"git update-index failed: {result.stderr.decode('utf-8', 'replace').strip()}")
        staged_index = temp_index.read_bytes()

        # Only now reserve the real index lock. Compare the live bytes with the
        # snapshot so concurrent Git changes cannot be overwritten.
        try:
            lock_fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666)
        except FileExistsError as exc:
            raise OSError(f"Git index is locked at {lock_path}; refusing to stage generated report") from exc
        owns_lock = True
        if not stat.S_ISREG(os.fstat(lock_fd).st_mode):
            raise OSError(f"Git index lock is not a regular file: {lock_path}")
        try:
            live_index = index_path.read_bytes()
        except FileNotFoundError:
            live_index = None
        if live_index != snapshot:
            raise OSError("Git index changed while the report was generated; refusing to stage stale output")

        with os.fdopen(lock_fd, "wb", closefd=False) as target:
            target.write(staged_index)
            target.flush()
            os.fsync(lock_fd)
        fd_stat = os.fstat(lock_fd)
        lock_identity = (fd_stat.st_dev, fd_stat.st_ino)
        os.close(lock_fd)
        lock_fd = None
        try:
            lock_stat = lock_path.lstat()
        except FileNotFoundError as exc:
            raise OSError(f"Git index lock path changed while staging: {lock_path}") from exc
        if (not stat.S_ISREG(lock_stat.st_mode)
                or (lock_stat.st_dev, lock_stat.st_ino) != lock_identity):
            raise OSError(f"Git index lock path changed while staging: {lock_path}")
        os.replace(lock_path, index_path)
        owns_lock = False
    finally:
        if lock_fd is not None:
            try:
                os.close(lock_fd)
            except OSError:
                pass
        if owns_lock:
            try:
                lock_path.unlink()
            except OSError:
                pass
        try:
            temp_index.unlink()
        except OSError:
            pass


def _is_link_or_reparse(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        is_junction = getattr(path, "is_junction", None)
        if is_junction is not None and is_junction():
            return True
        return bool(getattr(path.lstat(), "st_file_attributes", 0) & 0x400)  # FILE_ATTRIBUTE_REPARSE_POINT
    except FileNotFoundError:
        return False


def _git_admin_directories(root: Path) -> tuple[Path, ...]:
    """Return the worktree and shared Git administration directories."""
    directories = []
    for option in ("--git-dir", "--git-common-dir"):
        try:
            result = subprocess.run(["git", "-C", str(root), "rev-parse", option], capture_output=True,
                                    text=True, encoding="utf-8", errors="replace", timeout=10,
                                    env=_git_index_environment())
        except (OSError, subprocess.SubprocessError) as error:
            raise OSError(f"cannot identify Git administration directory ({option}): {error}") from error
        if result.returncode != 0 or not result.stdout.strip():
            raise OSError(f"cannot identify Git administration directory ({option}): {result.stderr.strip()}")
        path = Path(result.stdout.strip())
        if not path.is_absolute():
            path = root / path
        directories.append(Path(os.path.realpath(path)))
    return tuple(dict.fromkeys(directories))


def _is_inside(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def preflight_outputs(root: Path, outputs: list[tuple[Path, str, str]]) -> None:
    """Validate all output ancestors, types and ownership before the first write."""
    normalized = [(path.absolute(), text, marker) for path, text, marker in outputs]
    targets = {p for p, _, _ in normalized}
    if len(targets) != len(normalized):
        raise OSError("несколько выходов указывают на один и тот же файл")
    admin_directories = _git_admin_directories(root)
    for path, _, marker in normalized:
        resolved = Path(os.path.realpath(path))
        if any(_is_inside(resolved, admin) for admin in admin_directories):
            raise OSError(f"путь вывода находится внутри служебного каталога Git: {path}")
        if any(other != path and path in other.parents for other in targets):
            raise OSError(f"выходной файл является родителем другого выхода: {path}")
        for parent in reversed(path.parents):
            if _is_link_or_reparse(parent):
                raise OSError(f"путь вывода содержит ссылку или reparse point: {parent}")
            if parent.exists() and not parent.is_dir():
                raise OSError(f"родитель вывода не является каталогом: {parent}")
        if _is_link_or_reparse(path):
            raise OSError(f"файл вывода является ссылкой или reparse point: {path}")
        if path.exists() and not path.is_file():
            raise OSError(f"путь вывода не является обычным файлом: {path}")
        if not is_ours(path, marker):
            raise OSError(f"отказ перезаписывать файл без маркера Harness: {path}")


def _git_index_environment() -> dict[str, str]:
    """Use the caller's active index while anchoring Git to the requested worktree."""
    env = os.environ.copy()
    env.pop("GIT_DIR", None)
    env.pop("GIT_WORK_TREE", None)
    return env


def _git_index_lock_path(root: Path) -> Path | None:
    """Resolve the active Git index lock without removing or modifying it."""
    try:
        result = subprocess.run(["git", "-C", str(root), "rev-parse", "--git-path", "index"],
                                capture_output=True, text=True, encoding="utf-8", errors="replace",
                                timeout=10, env=_git_index_environment())
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0 or not result.stdout.strip():
        return None
    index_path = Path(result.stdout.strip())
    if not index_path.is_absolute():
        index_path = root / index_path
    return index_path.with_name(index_path.name + ".lock")


def index_blob(root: Path, rel: str) -> bytes | None:
    """Return a regular file's exact staged blob, or None if its content is not staged."""
    env = _git_index_environment()
    try:
        listing = subprocess.run(["git", "-C", str(root), "ls-files", "--stage", "-z", "--", f":(literal){rel}"],
                                 capture_output=True, timeout=30, env=env)
        if listing.returncode != 0:
            raise OSError(listing.stderr.decode("utf-8", errors="replace").strip())
        if not listing.stdout:
            return None
        records = listing.stdout.split(b"\0")
        entries = []
        for record in records:
            if not record:
                continue
            meta, sep, listed_path = record.partition(b"\t")
            fields = meta.split()
            if sep and listed_path == os.fsencode(rel) and len(fields) == 3:
                entries.append(fields)
        if len(entries) != 1:
            raise ValueError(f"путь отсутствует в индексе или имеет конфликт стадий: {rel}")
        mode, oid, stage = entries[0]
        if stage != b"0" or mode not in (b"100644", b"100755"):
            raise ValueError(f"источник не является обычным файлом в Git index: {rel}")
        debug = subprocess.run(["git", "-C", str(root), "ls-files", "--debug", "-z", "--", f":(literal){rel}"],
                               capture_output=True, timeout=30, env=env)
        if debug.returncode != 0:
            raise OSError(debug.stderr.decode("utf-8", errors="replace").strip())
        pathname, separator, details = debug.stdout.partition(b"\0")
        if not separator or pathname != os.fsencode(rel):
            raise ValueError(f"не удалось проверить флаги Git index для {rel}")
        flag_values = re.findall(rb"flags:\s*([0-9a-fA-F]+)", details)
        if len(flag_values) != 1:
            raise ValueError(f"не удалось проверить флаги Git index для {rel}")
        if int(flag_values[0], 16) & (1 << 29):  # CE_INTENT_TO_ADD
            return None
        blob = subprocess.run(["git", "-C", str(root), "cat-file", "blob", oid.decode("ascii")],
                              capture_output=True, timeout=30, env=env)
        if blob.returncode != 0:
            raise OSError(f"не удалось прочитать blob из индекса: {rel}")
        return blob.stdout
    except (OSError, subprocess.SubprocessError) as e:
        raise OSError(f"ошибка чтения Git index для {rel}: {e}") from e


def indexed_document_catalog(root: Path) -> tuple[dict | None, str]:
    """Read configured sources from one immutable tree made from the selected index."""
    git = ["git", "-C", str(root)]
    env = _git_index_environment()
    tree_result = subprocess.run([*git, "write-tree"], capture_output=True, timeout=30, env=env)
    if tree_result.returncode:
        raise OSError(tree_result.stderr.decode("utf-8", "replace").strip())
    tree = tree_result.stdout.decode("ascii").strip()
    listing = subprocess.run([*git, "ls-tree", "-rz", tree], capture_output=True, timeout=30, env=env)
    if listing.returncode:
        raise OSError(listing.stderr.decode("utf-8", "replace").strip())
    blobs = {}
    for record in listing.stdout.split(b"\0"):
        if not record:
            continue
        header, path = record.split(b"\t", 1)
        mode, kind, oid = header.split(b" ", 2)
        blobs[path.decode("utf-8", "surrogateescape")] = mode, kind, oid

    def read_blob(rel):
        entry = blobs.get(rel)
        if entry is None:
            return None
        mode, kind, oid = entry
        if kind != b"blob" or mode not in (b"100644", b"100755"):
            raise ValueError(f"источник не является обычным файлом в Git index: {rel}")
        result = subprocess.run([*git, "cat-file", "blob", oid.decode("ascii")],
                                capture_output=True, timeout=30, env=env)
        if result.returncode:
            raise OSError(result.stderr.decode("utf-8", "replace").strip())
        return result.stdout

    raw = read_blob(".harness/report-documents.json")
    if raw is None:
        return None, tree
    if len(raw) > 128_000:
        raise ValueError("файл каталога больше 128 КБ")
    data = json.loads(raw.decode("utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError("корень каталога должен быть объектом")
    rows = {}
    for key, required in (("required_documents", True), ("available_documents", False)):
        if key not in data or not isinstance(data[key], list):
            raise ValueError(f"{key} отсутствует или должен быть списком")
        rows[key] = []
        for item in data[key]:
            if not isinstance(item, dict):
                rows[key].append({"kind": "unknown", "error": "запись каталога должна быть объектом"})
                continue
            kind = item.get("kind") if isinstance(item.get("kind"), str) else "unknown"
            raw_source = item.get("source")
            if not isinstance(raw_source, str) or not raw_source or "\\" in raw_source:
                path, canonical, error = None, None, "источник не указан или путь должен использовать прямые косые черты"
            else:
                rel = PurePosixPath(raw_source)
                if (rel.is_absolute() or rel.as_posix() != raw_source or not rel.parts
                        or any(part in ("", ".", "..") or re.match(r"^[A-Za-z]:", part) for part in rel.parts)):
                    path, canonical, error = None, None, "нужен канонический относительный путь от корня репозитория"
                elif rel.suffix.lower() not in (".md", ".txt"):
                    path, canonical, error = None, rel.as_posix(), "поддерживаются только Markdown и текстовые файлы"
                else:
                    path, canonical, error = root.joinpath(*rel.parts), rel.as_posix(), None
            content = None
            if required and item.get("status") == "missing":
                error, path = "обязательный документ отмечен как отсутствующий", None
            elif path is not None:
                source_raw = read_blob(canonical)
                if source_raw is None:
                    raise ValueError(f"источник каталога отсутствует в Git index: {canonical}")
                if len(source_raw) > DOC_MAX_BYTES:
                    error, path = f"файл больше допустимого размера: {canonical}", None  # this row only, not the whole catalog
                else:
                    content = source_raw.decode("utf-8-sig", errors="replace")
            row = {"kind": kind, "label": DOC_LABELS.get(kind, kind), "source": canonical, "path": path, "error": error}
            if content is not None:
                row["content"] = content
            rows[key].append(row)
    return {"required": rows["required_documents"], "available": rows["available_documents"], "error": None}, tree


def literal_output_pathspecs(root: Path, outputs: list[tuple[Path, str, str]]) -> list[str]:
    """Return literal, repository-relative Git pathspecs for staged report outputs."""
    root_abs = Path(os.path.abspath(root))
    pathspecs = []
    for path, _text, _marker in outputs:
        target = Path(os.path.abspath(path))
        try:
            relative = target.relative_to(root_abs)
        except ValueError as e:
            raise OSError(f"выход staged отчёта вне корня репозитория: {target}") from e
        if not relative.parts or any(part in ("", ".", "..") for part in relative.parts):
            raise OSError(f"некорректный staged путь отчёта: {target}")
        pathspecs.append(f":(literal){relative.as_posix()}")
    return pathspecs


def default_out(d: dict, root: Path) -> Path:
    return root / "reports" / f"{safe_name(d.get('project', 'project'))}_PROGRAM_STATUS_LIVE.ru.html"


def busy_git_state(root: Path) -> str:
    """Name of a rebase / merge / cherry-pick / revert in progress ('' when none): the hook leaves such commits alone."""
    gd = Git(root).out("rev-parse", "--git-dir")
    if not gd:
        return ""
    g = Path(gd) if Path(gd).is_absolute() else root / gd
    for name in ("rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD"):
        if (g / name).exists():
            return name
    return ""


def main(argv=None) -> int:
    """Exit 0 = report written (or skipped by design); 1 = a real failure, reason on stderr. The pre-commit hook
    ignores the code for the commit itself (it always lets the commit through) but logs the reason."""
    global DEADLINE
    DEADLINE = time.monotonic() + BUDGET_S
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out")
    ap.add_argument("--stage", action="store_true",
                    help="pre-commit mode: after writing, `git add` the report and generated document copies; "
                         "skipped during rebase/merge/cherry-pick")
    a = ap.parse_args(argv)
    try:
        return run(a)
    except Exception as e:  # noqa: BLE001
        print(f"report: unexpected error {type(e).__name__}: {e}", file=sys.stderr)
        return 1


def merge_plan_and_ledger(plan: dict, led: dict) -> dict:
    """Whole program = every plan task plus every ledger sprint. A task id in both is counted once and the ledger state wins
    (it is the newer, evidence-bound record). Without ledger sprints the plan is returned as it is."""
    led_sprints = [sp for sp in led.get("sprints", []) if sp.get("tasks")]
    if not led_sprints:  # no ledger tasks to add, but the ledger's approval and events still belong to the report
        return {**plan, "approval": led.get("approval") or plan.get("approval"), "events": led.get("events") or plan.get("events", [])}
    led_ids = {t.get("id") for sp in led_sprints for t in sp["tasks"]}
    led_sprint_ids = {sp.get("id") for sp in led_sprints}
    merged = []
    announced: dict = {}  # sprint id -> placements announced by a not-expanded roadmap row
    for sp in plan.get("sprints", []):
        if sp.get("expanded") is False and sp.get("id") in led_sprint_ids:
            # a not-expanded roadmap row keeps its announced size: the ledger tasks stay real, the rest become UNVERIFIED placeholders
            announced[sp.get("id")] = len(sp.get("tasks", []))
            continue
        kept = [t for t in sp.get("tasks", []) if t.get("id") not in led_ids]
        if kept:
            merged.append({**sp, "tasks": kept})
    taken = {sp.get("id") for sp in merged}
    ledger_part = []
    for sp in led_sprints:
        n_plan = announced.get(sp.get("id"), 0)
        k = len(sp["tasks"])
        if n_plan > k:  # k > N keeps the k ledger tasks only
            used = {t.get("id") for t in sp["tasks"]}
            extra = []
            for j in range(k + 1, n_plan + 1):
                tid = f"{sp['id']}-PLACEHOLDER-{j}"
                while tid in used or tid in led_ids:
                    tid += "x"
                used.add(tid)
                extra.append({"id": tid, "title": f"UNVERIFIED: planned placement {j} of {n_plan} not recorded in the ledger",
                              "criteria": [], "run": "", "risk": "local", "journey": False, "state": "todo", "commits": [],
                              "verify": None, "review": None, "routing": None, "tokens": None})
            sp = {**sp, "tasks": list(sp["tasks"]) + extra}
        ledger_part.append({**sp, "id": sp["id"] if sp.get("id") not in taken else f"{sp['id']}-ledger"})
        taken.add(ledger_part[-1]["id"])
    merged = ledger_part + merged  # ledger sprints first: the first sprint that is not closed is the active one, and that is the one being worked
    return {**led, "sprints": merged, "source": f"{plan.get('source') or 'PROJECT_PLAN.md'} + .harness/ledger.json"}


def run(a) -> int:
    top = Git(Path.cwd()).out("rev-parse", "--show-toplevel")
    root = Path(top) if top else Path.cwd()
    if a.stage:
        busy = busy_git_state(root)
        if busy:
            print(f"report: skipped ({busy} in progress)")
            return 0
    try:
        plan_file = root / "PROJECT_PLAN.md"
        d = ledger.load()
        if plan_file.is_file():  # plan-based project: the plan is the whole program; a ledger (if any) adds its sprints on top
            import plan_ledger
            try:
                pd = plan_ledger.load(plan_file)
            except plan_ledger.NoSprintSections:
                if not any(sp.get("tasks") for sp in d.get("sprints", [])):
                    raise  # neither the plan nor the ledger has a task
                # said on the page too: the hook shows stderr only when the run fails
                note = "в PROJECT_PLAN.md нет разделов «## Sprint», план не использован"
                print("report: PROJECT_PLAN.md has no '## Sprint' sections; only the ledger was used", file=sys.stderr)
                d = {**d, "source": f"{d.get('source') or '.harness/ledger.json'}; {note}"}
            else:
                if not any(sp.get("tasks") for sp in pd.get("sprints", [])):
                    raise ValueError("PROJECT_PLAN.md parses to 0 tasks")  # a plan that yields nothing is a read error, never an empty report
                d = merge_plan_and_ledger(pd, d)
    except (OSError, ValueError, ImportError) as e:
        # Nothing is written or staged: without the data even the project name, and so the report path, is unknown.
        print(f"report: ledger not readable ({e}); no report file was written or changed, an existing one was left as it is", file=sys.stderr)
        return 1
    out = Path(a.out) if a.out else default_out(d, root)
    if not out.is_absolute():
        out = root / out
    out = Path(os.path.abspath(out))
    try:
        index_tree = None
        if a.stage:
            catalog, index_tree = indexed_document_catalog(root)
        else:
            catalog = document_catalog(root)
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        print(f"report: cannot build staged document catalog: {e}", file=sys.stderr)
        return 1
    if catalog and catalog["error"]:
        print(f"report: {catalog['error']}", file=sys.stderr)
    try:
        copy_plan = document_copy_plan(catalog, out)
        report_text = render(d, root, out, catalog)
        outputs = [(out, report_text, MARKER), *[(path, text, DOC_MARKER) for path, text in copy_plan]]
        if a.stage:
            literal_output_pathspecs(root, outputs)
        preflight_outputs(root, outputs)
        for path, text, _marker in outputs:
            atomic_write_text(path, text)
    except OSError as e:
        print(f"report: cannot write report or document copies for {out}: {e}", file=sys.stderr)
        return 1
    print(f"report: {out}")
    if a.stage:
        try:
            stage_generated(root, {path: text for path, text, _marker in outputs}, expected_tree=index_tree)
        except subprocess.TimeoutExpired as e:
            lock_path = _git_index_lock_path(root)
            if lock_path is not None and lock_path.exists():
                print(f"report: git add failed: timed out after {e.timeout} seconds; index lock remains at {lock_path}. "
                      "Confirm no Git process is still using it before manual cleanup.", file=sys.stderr)
            else:
                print(f"report: git add failed: timed out after {e.timeout} seconds", file=sys.stderr)
            return 1
        except (OSError, subprocess.SubprocessError) as e:
            print(f"report: git add failed: {e}", file=sys.stderr)
            return 1
        print(f"report: staged into the commit ({len(outputs)} report/document files)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
