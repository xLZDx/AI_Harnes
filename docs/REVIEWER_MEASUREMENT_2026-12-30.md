# Reviewer measurement (proposal 5 of the harness review), 2026-12-30

## Seeded defects

Set: `bench/gen_bench2.py`, five single-file Python cases with two seeded defects each and traps. Scorer:
`bench/bench2_score.py`. One run per role (Sonnet), each run covering all five files; tokens are the run total divided
by five. Raw findings: `bench/bench2_results_2026-12-30.json`.

| Role | Defects | Found | Severity high enough | Trap false positives | Other BLOCKER/MAJOR | Tokens per run | Seconds per run |
|---|---|---|---|---|---|---|---|
| silent-failure-hunter | 10 | 10 | 9 | 0 | 3 | 25 408 | 25 |
| code-reviewer | 10 | 10 | 9 | 0 | 3 | 25 777 | 26 |
| python-reviewer | 10 | 10 | 9 | 0 | 2 | 26 446 | 29 |
| reliability-reviewer | 10 | 10 | 9 | 0 | 4 | 29 024 | 32 |

All four found the same ten defects and all four rated the same one (v05 D2) too low.

**What it shows.** On small single-file cases the four roles are interchangeable: one of them finds what four find.

**What it does not show.** The set is saturated, so it cannot rank the roles. It has no multi-file change, no shell
or gate code and no test review. In sprints HK-EVIDENCE and HK-RUNNER the roles did differ: for example the
truncated failed-case names were found by two of four, and the external reviewer found four to seven further majors
after all internal roles had accepted.

## External verdicts

160 negative verdicts of GPT-PM for this project, from the PM Bridge message log, classified from their first 1100
characters by one agent run (`code-explorer`); not checked by a second reader.

| Category | Count | Share |
|---|---|---|
| Product code behaviour | 133 | 83 % |
| Documentation, plan or policy text | 7 | 4 % |
| Missing or wrong tests | 1 | 1 % |
| Missing evidence or provenance | 2 | 1 % |
| Request or reply format | 1 | 1 % |
| Unclear from the excerpt | 16 | 10 % |

The frequent code defects are gates that can be passed by or fail open. Many verdicts are later rounds on the same
area, so the number of distinct problems is well below 160. The hypothesis of the review that the external verdicts
are mostly about wording or evidence is not supported.

## Recommendation (a change of routing needs the operator's decision)

1. Keep the external review: its negative verdicts are mostly about code.
2. For a change in one area of ordinary code, one internal reviewer is enough; keep two or more for gates, hooks,
   the ledger and other code that decides what is allowed.
3. Build a harder set before cutting further: multi-file changes and gate-bypass cases taken from the defects of
   2026-12-30.

## Not done

Calling the external reviewer through a paid API with a JSON answer needs the operator's separate consent.
