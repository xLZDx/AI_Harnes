"""Behavioral tests for the project-document section of tools/report.py.

All catalog sources and report outputs are isolated in a temporary repository.
"""
import importlib.util
import json
import stat
import tempfile
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_SPEC = importlib.util.spec_from_file_location("harness_report", _ROOT / "tools" / "report.py")
report = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(report)


def test_canonical_catalog_missing_sources_and_report_links():
    with tempfile.TemporaryDirectory(prefix="report-docs-") as tmp:
        root = Path(tmp)
        (root / ".harness").mkdir()
        (root / "docs").mkdir()
        (root / "docs" / "BACKLOG.md").write_text("# Backlog\n", encoding="utf-8")
        catalog = {
            "required_documents": [
                {"kind": "master_plan", "status": "missing", "source": None},
                {"kind": "tdd", "source": "docs/DOES_NOT_EXIST.md"},
            ],
            "available_documents": [
                {"kind": "backlog", "source": "docs/BACKLOG.md"},
            ],
        }
        (root / ".harness" / "report-documents.json").write_text(json.dumps(catalog), encoding="utf-8")
        resolved = report.document_catalog(root)
        assert resolved is not None and resolved["error"] is None
        assert resolved["required"][0]["path"] is None
        assert resolved["required"][0]["error"]
        assert resolved["required"][1]["path"] is None
        assert "файл не найден" in resolved["required"][1]["error"]

        out = root / "reports" / "status.html"
        copies = report.document_copy_plan(resolved, out)
        assert len(copies) == 1
        rendered = report.render(
            {"project": "temporary", "sprints": [{"id": "S40", "title": "closed sprint", "tasks": [], "state": "closed"}]},
            root,
            out,
            resolved,
        )
        assert "Мастер-план" in rendered and "обязательный документ отмечен как отсутствующий" in rendered
        assert "Технический дизайн (TDD)" in rendered and "файл не найден" in rendered
        assert 'href="status.html.docs/docs/BACKLOG.md.html"' in rendered
        assert 'href="../docs/BACKLOG.md"' in rendered
        assert 'data-state="closed" id="sp-S40"' in rendered
        assert copies[0][0].as_posix().endswith("status.html.docs/docs/BACKLOG.md.html")
        copied = copies[0][1]
        assert "# Backlog" in copied
        assert "../../../docs/BACKLOG.md" in copied


def test_catalog_rejects_noncanonical_and_outside_paths():
    with tempfile.TemporaryDirectory(prefix="report-docs-paths-") as tmp:
        root = Path(tmp)
        (root / ".harness").mkdir()
        cfg = {
            "required_documents": [],
            "available_documents": [
                {"kind": "supporting", "source": "../outside.md"},
                {"kind": "supporting", "source": "docs\\BACKLOG.md"},
            ],
        }
        (root / ".harness" / "report-documents.json").write_text(json.dumps(cfg), encoding="utf-8")
        resolved = report.document_catalog(root)
        assert resolved is not None and resolved["error"] is None
        assert resolved["available"][0]["path"] is None
        assert "канонический относительный путь" in resolved["available"][0]["error"]
        assert resolved["available"][1]["path"] is None
        assert "прямые косые черты" in resolved["available"][1]["error"]


def test_atomic_report_file_keeps_normal_umask_permissions():
    with tempfile.TemporaryDirectory(prefix="report-atomic-mode-") as tmp:
        root = Path(tmp)
        ordinary = root / "ordinary.html"
        atomic = root / "atomic.html"
        with ordinary.open("w", encoding="utf-8") as stream:
            stream.write("ordinary output\n")
        report.atomic_write_text(atomic, "atomic output\n")
        ordinary_mode = stat.S_IMODE(ordinary.stat().st_mode)
        atomic_mode = stat.S_IMODE(atomic.stat().st_mode)
        assert atomic_mode == ordinary_mode, f"atomic mode {oct(atomic_mode)} differs from ordinary {oct(ordinary_mode)}"


if __name__ == "__main__":
    for test in (test_canonical_catalog_missing_sources_and_report_links,
                 test_catalog_rejects_noncanonical_and_outside_paths,
                 test_atomic_report_file_keeps_normal_umask_permissions):
        test()
        print(f"PASS {test.__name__}")
    print("OK: 0 failing")
