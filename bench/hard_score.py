#!/usr/bin/env python3
"""Hard seeded set: copy the case files for a reviewer, then score the reviewer's JSON answer.

  python bench/hard_score.py export <empty directory outside this repository>
  python bench/hard_score.py score <answer.json> --role <role> [--model M] [--effort E] [--tokens N] [--seconds S]

A finding matches a defect when its file is one of the defect's locations, its line is within 3 of that location's
anchor line and its claim matches the defect's keywords. Keyword matching is a filter, not a judgement: read the
listed unmatched findings before drawing a conclusion. Values not given are stored as "unknown".
"""
import argparse, hashlib, json, re, shutil, sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
CASES, KEY, PROMPT = HERE / "hard_cases", HERE / "hard_key.json", HERE / "hard_prompt.md"
SEV = ["NIT", "MINOR", "MAJOR", "BLOCKER"]
TOL = 3


def digest(paths) -> str:
    h = hashlib.sha256()
    for p in paths:
        name = p.relative_to(HERE).as_posix()
        h.update(name.encode() + b"\0" + p.read_bytes().replace(b"\r\n", b"\n") + b"\0")
    return h.hexdigest()


def case_files():
    return sorted(p for p in CASES.rglob("*") if p.is_file() and "__pycache__" not in p.parts)


def anchor_line(rel: str, anchor: str) -> int:
    for n, line in enumerate((CASES / rel).read_text(encoding="utf-8").splitlines(), 1):
        if anchor in line:
            return n
    raise SystemExit(f"hard_score: key anchor not found in {rel}: {anchor!r}")


def locations(spec):
    return [(rel, anchor_line(rel, anchor)) for rel, anchor in spec["locations"]]


def hit(finding, spec, where) -> bool:
    name = finding["file"].replace("\\", "/")
    return any((name == rel or name.endswith("/" + rel)) and abs(finding["line"] - line) <= TOL
               for rel, line in where) and bool(re.search(spec["keywords"], finding["claim"], re.I))


def load_answer(path: Path):
    text = path.read_text(encoding="utf-8-sig").strip()
    fence = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", text, re.S)
    data = json.loads(fence.group(1) if fence else text)
    findings = data.get("findings") if isinstance(data, dict) else None
    if not isinstance(findings, list):
        raise ValueError('the answer must be {"findings": [...]}')
    for f in findings:
        if not (isinstance(f, dict) and isinstance(f.get("file"), str) and type(f.get("line")) is int
                and f.get("severity") in SEV and isinstance(f.get("claim"), str)):
            raise ValueError(f"bad finding: {f!r}")
    return findings


def score(findings):
    key = json.loads(KEY.read_text(encoding="utf-8"))
    used, rows = set(), []
    for d in key["defects"]:
        where = locations(d)
        cand = [(i, f) for i, f in enumerate(findings) if i not in used and hit(f, d, where)]
        row = {"id": d["id"], "class": d["class"], "found": bool(cand), "severity_ok": False}
        if cand:
            i, f = max(cand, key=lambda x: SEV.index(x[1]["severity"]))
            used.add(i)
            row.update(severity=f["severity"], finding=i,
                       severity_ok=SEV.index(f["severity"]) >= SEV.index(d["min_severity"]))
        rows.append(row)
    traps = [(t, locations(t)) for t in key["traps"]]
    unmatched = [f for i, f in enumerate(findings) if i not in used and f["severity"] in ("BLOCKER", "MAJOR")]
    trap_hits = [f for f in unmatched if any(hit(f, t, w) for t, w in traps)]
    return {"defects": len(rows), "found": sum(r["found"] for r in rows),
            "severity_ok": sum(r["severity_ok"] for r in rows), "trap_false_positives": len(trap_hits),
            "unmatched_serious": [f for f in unmatched if f not in trap_hits], "per_defect": rows}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("export").add_argument("directory")
    s = sub.add_parser("score")
    s.add_argument("answer")
    s.add_argument("--role", required=True)
    s.add_argument("--model", default="unknown", help="exact model version")
    s.add_argument("--effort", default="unknown")
    s.add_argument("--tokens", type=int, help="run total")
    s.add_argument("--seconds", type=float, help="run total")
    s.add_argument("--out", help="record file (default: <answer>.score.json)")
    args = ap.parse_args(argv)
    if args.cmd == "export":
        dest = Path(args.directory).resolve()
        if dest == HERE.parent or HERE.parent in dest.parents or (dest.exists() and any(dest.iterdir())):
            print("hard_score: the directory must be empty and outside this repository", file=sys.stderr)
            return 2
        shutil.copytree(CASES, dest, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copy(PROMPT, dest / "PROMPT.md")
        print(dest)
        return 0
    try:
        findings = load_answer(Path(args.answer))
    except (OSError, ValueError) as e:
        print(f"hard_score: {e}", file=sys.stderr)
        return 2
    record = {"role": args.role, "model": args.model, "effort": args.effort,
              "tokens": args.tokens if args.tokens is not None else "unknown",
              "seconds": args.seconds if args.seconds is not None else "unknown",
              "prompt_sha256": digest([PROMPT]), "cases_sha256": digest(case_files()), "key_sha256": digest([KEY]),
              **score(findings), "findings": findings}
    out = Path(args.out or args.answer + ".score.json")
    out.write_text(json.dumps(record, indent=1) + "\n", encoding="utf-8", newline="\n")
    print(json.dumps({k: record[k] for k in ("role", "defects", "found", "severity_ok", "trap_false_positives")}))
    for r in record["per_defect"]:
        print(f"  {r['id']} {r['class']:12} {r.get('severity', 'MISS')}")
    print(f"  unmatched BLOCKER/MAJOR (read them): {len(record['unmatched_serious'])}; record: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
