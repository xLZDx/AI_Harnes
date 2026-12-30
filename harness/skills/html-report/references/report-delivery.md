# Program report: document links, regeneration and requests

- Every program report and each generated document copy must link to the same project document catalog: master plan, TDD, architecture, decision log, retrospectives, and supporting documents. Configure project paths in .harness/report-documents.json. Keep missing mandatory sources visible. Generate browsable Markdown copies from their sources and preserve direct source links.
- The pre-commit hook regenerates `reports/<PROJECT>_PROGRAM_STATUS_LIVE.ru.html` and stages it into the commit; it
  never blocks a commit and the report is not reviewed. On request ("дай репорт") run `tools/report.py` the same way.
