# Hung subagents and long jobs

- Hung subagents (operator 2026-12-11): every background agent or long job gets a time limit; check deadlines during
  the turn; before ending a turn while one runs, schedule a check within min(time left, 1800 s)
  (`ScheduleWakeup` or `Monitor`). On wake: inside the limit, schedule the next check; past it, `TaskStop`, record the cause, check its changes,
  continue or rerun.
