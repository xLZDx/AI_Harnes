#!/usr/bin/env python3
"""Build the stored record of the 2026-12-30 reviewer measurement from its raw inputs (backlog B207).

Raw inputs: the PM Bridge message log (external verdicts), bench/bench2_results_2026-12-30.json (seeded runs),
bench/bench2_key.json, bench/gen_bench2.py and the case files the seeded runs read.

The category labels of the original classification were never stored, so this script cannot replay it. It applies
its own deterministic rules (below) to the FULL text of each verdict. Values never recorded are written "unknown".

  python bench/measurement_record.py --messages <messages.jsonl> [--cases <dir>] [--out <record.json>]
"""
import argparse, ast, collections, hashlib, json, os, re, sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "tools"))
import ledger  # noqa: E402  (reply_verdicts: the same verdict reading the harness uses)

UNKNOWN = "unknown"
CUTOFF = "2026-12-30T10:02:36Z"   # commit 23fc69d, which published the figures
SEV = ["NIT", "MINOR", "MAJOR", "BLOCKER"]

# First matching category wins; "tags" keeps every category that matched.
RULES = [
    ("code", r"(?<![\w/])(?!tests?[/\\])(?:[\w.-]+[/\\])*(?!test_)[\w-]+\.(?:py|ps1|sh|js|ts|mjs)\b"),
    ("tests", r"\btests?[/\\]|\btest_\w+|\b(?:missing|no|add|lacks?)\b[^.\n]{0,40}\btests?\b"),
    ("docs", r"\b[\w-]+\.md\b|\bdocumentation\b|\bdesign document\b"),
    ("evidence", r"\bevidence\b|\bprovenance\b|\bunverified\b|\bNOT_RUN\b"),
    ("format", r"\b(?:reply|request) format\b|\bHEAD:\s*line\b|\bverdict line\b|\bre-?send\b"),
]


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def classify(text: str):
    tags = [name for name, rx in RULES if re.search(rx, text, re.I)]
    return (tags[0] if tags else "unclear"), tags


def external(messages: Path, projects: list, cutoff: str):
    """One row per review request whose reply before the cutoff states a negative verdict and no APPROVE."""
    rows, replies = {}, 0
    cut = cutoff.rstrip("Z")
    with open(messages, encoding="utf-8", errors="replace") as f:
        for line in f:
            if '"inbound"' not in line or not any(p in line for p in projects):
                continue
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("direction") != "inbound" or r.get("project") not in projects or str(r.get("timestamp", "~")) >= cut:
                continue
            text = str(r.get("text") or "")
            verdicts, _ = ledger.reply_verdicts(text)
            if not verdicts or "APPROVE" in verdicts:
                continue
            replies += 1
            category, tags = classify(text)
            rows[r.get("reviewRequestId")] = {   # the newest negative reply of a request stands for it
                "project": r.get("project"), "request_id": r.get("reviewRequestId"), "reply_id": r.get("replyId"), "timestamp": r.get("timestamp"),
                "verdict": sorted(verdicts), "category": category, "tags": tags, "chars": len(text),
                "text_sha256": sha(text.encode("utf-8")), "review_input_hash": r.get("reviewInputHash") or UNKNOWN,
                "reviewer_model": UNKNOWN, "request_prompt_version": UNKNOWN,
            }
    return sorted(rows.values(), key=lambda x: x["timestamp"]), replies


def generator_sources():
    """File text of each seeded case as written in gen_bench2.py (read with ast: importing it would write files)."""
    out = {}
    for node in ast.parse((HERE / "gen_bench2.py").read_text(encoding="utf-8")).body:
        t = node.targets[0] if isinstance(node, ast.Assign) else None
        if isinstance(t, ast.Subscript) and getattr(t.value, "id", "") == "R":
            out[t.slice.value] = (node.value.elts[0].value, node.value.elts[1].value)
    return out


def documented_totals():
    """Run totals as published in the measurement document (the only place the exact token totals were kept)."""
    doc = (HERE.parent / "docs" / "REVIEWER_MEASUREMENT_2026-12-30.md").read_text(encoding="utf-8")
    rows = re.findall(r"^\| ([a-z-]+-(?:hunter|reviewer)) \|(?: \d+ \|){5} ([\d \xa0\u202f]+?) \| (\d+) \|", doc, re.M)
    return {role: {"tokens": int(re.sub(r"\D", "", tokens)), "seconds": int(sec)} for role, tokens, sec in rows}


def seeded(cases: Path | None):
    runs = json.loads((HERE / "bench2_results_2026-12-30.json").read_text(encoding="utf-8"))
    key = json.loads((HERE / "bench2_key.json").read_text(encoding="utf-8"))["reviewer"]
    key["v05"]["defects"][1]["keywords"] += r"|stays? due|overdue"   # same widening as bench2_score.py

    def hit(f, spec):
        lo, hi = spec["lines"]
        return lo - 2 <= f["line"] <= hi + 2 and re.search(spec["keywords"], f["claim"], re.I)

    totals = collections.defaultdict(collections.Counter)
    for r in runs:
        a, used = totals[r["agent"]], set()
        a["stored_tokens"] += r["tokens"]
        a["stored_ms"] += r["ms"]
        for d in key[r["unit"]]["defects"]:
            a["defects"] += 1
            cand = [(i, f) for i, f in enumerate(r["findings"]) if i not in used and hit(f, d)]
            if cand:
                i, f = max(cand, key=lambda x: SEV.index(x[1]["severity"]))
                used.add(i)
                a["found"] += 1
                a["severity_ok"] += SEV.index(f["severity"]) >= SEV.index(d["min_severity"])
        for i, f in enumerate(r["findings"]):
            if i not in used and f["severity"] in ("BLOCKER", "MAJOR"):
                a["trap_false_positives" if any(hit(f, t) for t in key[r["unit"]]["traps"]) else "other_serious"] += 1

    case_files = {}
    for unit, (rel, src) in sorted(generator_sources().items()):
        p = cases / unit / rel if cases else None
        data = p.read_bytes() if p and p.is_file() else None
        case_files[unit] = {
            "file": rel, "generator_sha256": sha(src.encode("utf-8")),
            "case_file_sha256": sha(data) if data else UNKNOWN,
            "same_text": data.replace(b"\r\n", b"\n") == src.encode("utf-8") if data else UNKNOWN,
        }
    keys = ("defects", "found", "severity_ok", "trap_false_positives", "other_serious", "stored_tokens", "stored_ms")
    return {
        "model_alias": "Sonnet (from the measurement document)", "model_version": UNKNOWN, "effort": UNKNOWN,
        "prompt_version": UNKNOWN, "runs_per_role": 1,
        "note": "The results file holds the run total divided by five per case, so the sum of the stored values can "
                "differ from the run total by rounding. The exact run totals are only in the measurement document.",
        "run_totals": {agent: {k: a[k] for k in keys} for agent, a in sorted(totals.items())},
        "documented_run_totals": documented_totals() or UNKNOWN,
        "case_files": case_files,
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--messages", default=os.environ.get("HARNESS_PM_BRIDGE_MESSAGES"), help="PM Bridge messages.jsonl")
    ap.add_argument("--project", action="append", help="project name in the log; repeatable (default: both names "
                    "this repository was reviewed under)")
    ap.add_argument("--cutoff", default=CUTOFF, help="ISO UTC time; replies at or after it are ignored")
    ap.add_argument("--cases", default=r"D:\tmp\hk_bench_cases", help="case files the seeded runs read")
    ap.add_argument("--out", default=str(HERE / "measurement_record_2026-12-30.json"))
    args = ap.parse_args(argv)
    if not args.messages or not Path(args.messages).is_file():
        print("measurement_record: message log not found; pass --messages", file=sys.stderr)
        return 2
    projects = args.project or ["harness_v2", "harness_v2-149a77"]
    rows, replies = external(Path(args.messages), projects, args.cutoff)
    primary = collections.Counter(r["category"] for r in rows)
    record = {
        "schema": 1,
        "external_verdicts": {
            "reviewer_model": UNKNOWN, "request_prompt_version": UNKNOWN,
            "projects": projects, "cutoff": args.cutoff,
            "classifier": {"kind": "deterministic rules over the full verdict text",
                           "rules": RULES, "rules_sha256": sha(json.dumps(RULES).encode("utf-8"))},
            "original_classifier": {"kind": "one code-explorer agent run over the first 1100 characters",
                                    "model_version": UNKNOWN, "prompt_version": UNKNOWN, "per_verdict_labels": UNKNOWN},
            "totals": {"negative_requests": len(rows), "negative_replies": replies,
                       "by_category": dict(primary.most_common()),
                       "by_tag": dict(collections.Counter(t for r in rows for t in r["tags"]).most_common())},
            "claim_133_of_160_about_code": {
                "denominator_160": "reproduced" if len(rows) == 160 else f"not reproduced (got {len(rows)})",
                "numerator_133": "not reproducible: the per-verdict labels and the classifier prompt were never stored",
                "new_rules_code_count": primary["code"],
            },
            "verdicts": rows,
        },
        "seeded_runs": seeded(Path(args.cases) if args.cases else None),
    }
    Path(args.out).write_text(json.dumps(record, indent=1) + "\n", encoding="utf-8", newline="\n")
    print(json.dumps({"out": args.out, **record["external_verdicts"]["totals"],
                      "claim": record["external_verdicts"]["claim_133_of_160_about_code"],
                      "seeded": record["seeded_runs"]["run_totals"],
                      "cases_same": [v["same_text"] for v in record["seeded_runs"]["case_files"].values()]}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
