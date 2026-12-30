---
description: Review the task by risk, then at sprint end obtain the one full-sprint GPT-PM approval and deliver the sprint PR.
argument-hint: [task id]
---
Follow skills `harness-flow`, `agent-consensus`, `gpt-pm-gate`.

1. `python .harness-tools/route.py --task <id>` builds the diff from the task's commits, writes it to
   `.harness/diff/<id>.diff`, prints `diff_path`, the reviewers and why, and stores the choice in the
   ledger. Launch exactly those reviewers in parallel with that `diff_path`, the `files` list and the
   task's criteria.
2. Apply the consensus rule, fix accepted BLOCKER/MAJOR findings, re-run only affected tests,
   record: `python .harness-tools/ledger.py review <id> --result accepted --findings <n> --by <reviewer roles, comma separated>` (refused unless those reviewer agents finished after the task commit).
3. Reviewers run once per sprint, at the final task: an intermediate task goes to `/next` without a review and without a push. At the final task run step 1 for every task of the sprint, give the reviewers the diffs of all of them, and record step 2 for each task (a reviewer run on the final head counts for every task whose code that head contains). Task commits get no GPT-PM review of their own.
4. Final task: request a separate GPT-PM review of the full sprint diff against its target `main` or `master`, following `gpt-pm-gate`.
   Include the disposition of findings and final regression evidence. If PM Bridge does not answer: turn it on yourself
   (`pm_bridge_mode_on`), retry once, then keep the work as local commits, start the next sprint task and return
   to this review when `pm_bridge_health` says OK. Never push without the real APPROVE.
   Fetch the protected destination and include the marker printed by
   `python .harness-tools/ledger.py delivery-scope --target <main-or-master>` in the review packet, plus `BASE: <base-sha>` and `TARGET: <base-sha>` with the sha from the marker (the push gate reads both). It identifies the baseline and the remote without exposing its URL. Run
   `python .harness-tools/ledger.py approve --target <main-or-master> --sprint <sprint-id> --request-id <full-sprint-request-id>`.
   `--target` is required whenever `origin/main` or `origin/master` exists. The ledger checks that unpublished task commits are in the outgoing history, a passing verify of every non-blocked task, and a distinct bare APPROVE for this HEAD. It refuses outgoing code commits that no task of the sprint records, and compares the local base with `git ls-remote origin` (a mismatch or failed lookup blocks). If the protected destination moves, review the new range before delivery.
   An older recorded candidate outside the release history can be superseded only by a replacement already on the protected base. Keep the original record. Request a separate PM review with `HARNESS_REVIEW_SCOPE: SUPERSEDE <task-id> <full-old-sha> <full-replacement-sha>`, the delivery marker above, and the exact outgoing HEAD. The reply must contain the line `SUPERSEDE: <full-old-sha> → <full-replacement-sha>`. After that APPROVE, run `ledger.py record-supersession <task-id> --old <sha> --replacement <sha> --target <target> --request-id <UUID>`. The record does not approve the sprint.
5. Push with `git push --no-follow-tags --recurse-submodules=no <remote url> <full sha>:refs/heads/<sprint branch>`, as its own command (the push gate accepts only this form; the pre-push hook checks the approval), then create or update the sprint's one PR.
6. Merge it yourself, without asking the operator (operator 2026-11-14), only when the ledger's full-sprint approval is bound to the PR head (`gh pr view --json headRefOid`
   equals the approved HEAD). If the head or reviewed base changed, refresh the full-sprint review for the actual diff. A conflict fix is a new commit, so it needs a new full-sprint approval. Never enable auto-merge; never force-push or
   delete remote branches. Procedure, every command's exit status is checked:
   a. Revalidate the sprint receipt with `ledger.py check-approval` from the approved checkout.
      Then run `gh pr merge <N> --merge --match-head-commit <APPROVED_SHA>`. If GitHub refuses because the head moved, stop and get a new review.
   b. `gh pr view <N> --json state,autoMergeRequest`, up to 3 reads. `state` MERGED is the goal: only then update the main checkout, install and close the sprint.
   c. If an auto-merge request is pending (merge-queue branch): run `gh pr merge <N> --disable-auto`, check its exit status, read the PR again; the cancel is
      confirmed only when `autoMergeRequest` is empty (or `state` is MERGED at the approved head). Until it is confirmed do not install or close the sprint.
   d. If the PR is neither MERGED nor free of a pending request after 3 reads, or the cancel cannot be confirmed: this is an unresolved safety condition.
      Run `ledger.py block <ID> --class OPERATOR --cause "merge of PR <N> pending or auto-merge not cancelled"` and tell the operator at once; install and close nothing.
