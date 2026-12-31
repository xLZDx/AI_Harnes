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

**What it shows.** In this one run all four roles found the ten seeded defects. It does not show equal detection of
other defects, equal severity judgement or repeatable results, and their further findings differed.

**What it does not show.** The set is saturated, so it cannot rank the roles. It has no multi-file change, no shell
or gate code and no test review. In sprints HK-EVIDENCE and HK-RUNNER the roles did differ: for example the
truncated failed-case names were found by two of four, and the external reviewer found four to seven further majors
after all internal roles had accepted.

## External verdicts

160 negative verdicts of GPT-PM for this project, from the PM Bridge message log, classified from their first 1100
characters by one agent run (`code-explorer`); not checked by a second reader.

| Category | Count | Share |
|---|---|---|
| Product code behaviour (preliminary) | 133 | 83 % |
| Documentation, plan or policy text | 7 | 4 % |
| Missing or wrong tests | 1 | 1 % |
| Missing evidence or provenance | 2 | 1 % |
| Request or reply format | 1 | 1 % |
| Unclear from the excerpt | 16 | 10 % |

The frequent code defects are gates that can be passed by or fail open. Many verdicts are later rounds on the same
area, so the number of distinct problems is well below 160. The hypothesis of the review that the external verdicts
are mostly about wording or evidence is not supported.

## Stored record (B207)

`python bench/measurement_record.py --messages <PM Bridge messages.jsonl>` writes
`bench/measurement_record_2026-12-30.json`: one row per negative verdict (request and reply ids, verdict, category,
tags, hash of the text, no verdict text), totals, the classifier rules and their hash, the seeded run totals and the
hashes of the case files. Values never recorded are `unknown` (model versions, effort, prompts, original labels).

- **160 is reproduced**: 160 review requests with a REVISE reply before 2026-12-30T10:02:36Z (178 replies), under
  the project names `harness_v2` (151) and `harness_v2-149a77` (9).
- **133 about code is not reproducible**: the per-verdict labels and the classifier prompt were never stored. New
  deterministic rules over the full text put 126 in `code`, 22 in `tests`, 3 in `docs` and 9 in `unclear`. This is a
  different method: `code` means the verdict names a non-test source file and wins over the other categories. It
  neither confirms nor replaces 133.
- The seeded scores in the table above are recomputed from the raw findings; the five case files that were read
  match `bench/gen_bench2.py`.

## Harder seeded set (not yet run)

`bench/hard_cases/` holds six small multi-file programs with 13 seeded defects (cross-file, concurrency, fail-open,
boundary) and four traps. The key is `bench/hard_key.json`, outside the case folder. No reviewer has run on it, so
whether it separates the roles is unknown.

To run one reviewer:

1. `python bench/hard_score.py export <empty folder outside the repository>` copies the case files and `PROMPT.md`.
2. Start the reviewer with that folder as its only input and `PROMPT.md` as its task. It must not get the repository
   path: the key lives there.
3. Save its JSON reply to a file outside that folder, then
   `python bench/hard_score.py score <answer.json> --role <role> --model <version> --effort <e> --tokens <n> --seconds <s>`.
4. Read the unmatched BLOCKER and MAJOR findings: the cases may hold defects that were not seeded, and keyword
   matching can miss a correct finding worded differently.

## Recommendation (a change of routing needs the operator's decision)

1. Keep the external review: its negative verdicts are mostly about code.
2. Keep the current routing. "One internal reviewer for ordinary code" is a hypothesis for a controlled trial, not
   a result of this measurement.
3. Build a harder set before cutting further: multi-file changes and gate-bypass cases taken from the defects of
   2026-12-30.

## Not done

Calling the external reviewer through a paid API with a JSON answer needs the operator's separate consent.
`tools/external_review.py` is ready for it (dry run unless `--send` is given; it never writes the ledger) and has
not been run against any provider.

## Limits named by the external review of 2026-12-30

The classification read only the first 1100 characters of each verdict, gave one category per verdict, counted
repeated rounds separately and its per-verdict lists are not stored, so 83 % is a preliminary figure. The raw results
file keeps tokens divided by case, not the run totals; model version, effort and prompts are not recorded.

## First run of the harder set (2026-12-30)

One run per role, the model of the Sonnet alias at medium effort, answers in `bench/hard_results_2026-12-30/`.
All four roles (code, silent-failure, Python, reliability) found 13 of 13 seeded defects with no trap false
positive; reliability rated one defect lower than the key. The set is therefore saturated too and does not separate
the roles: no routing change follows from it. A set that does would need defects that depend on a larger code base,
on runtime behaviour or on a stated requirement the code silently misses.
