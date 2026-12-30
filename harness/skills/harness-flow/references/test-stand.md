# Test stand: hosts, commands and limits

- The second laptop `Ivan` (i7-9750H 12 threads, 40 GB RAM, RTX 2060 6 GB) is the shared test stand for GPU and
  CPU work of every project. Use it to run permitted named tests, benchmarks and training smoke runs in parallel
  with work on the main machine; it is slower than the main machine (RTX 3080 Ti 16 GB), so the gain is
  offloading, not single-run speed. Jobs that need more than 6 GB of GPU memory stay on the main machine.
- One entry point: `python ~/.claude/tools/teststand.py status | sync <dir> | venv <dir> -r <requirements> |
  run <dir> [--gpu] [--timeout S] -- <command>`. Settings are in `~/.claude/teststand.json`; SSH alias
  `teststand`. The stand is reached over the local network only (cable 192.168.0.236, Wi-Fi 192.168.0.167; if
  the router changes the address the tool finds the laptop by its name `Ivan` or its network-card address, and
  the pinned host key must still match). Tailscale is not used for the stand. Every GPU run passes `--gpu`
  (exclusive lock) and every run has a `--timeout`. The `TESTSTAND run=... exit=N` line with the log path is
  the evidence.
- The main machine's GPU (RTX 3080 Ti 16 GB) is open to permitted tests of every project too (operator
  2026-12-26): `teststand.py run <dir> --local --gpu [--timeout S] -- <command>` runs the command here, in the
  project folder, with one machine-wide GPU lock shared by all sessions, the same time limit and the same
  evidence line. Pick `--local` for heavy or over-6-GB GPU work and the stand for everything that can run in
  parallel. A project needs its own CUDA-enabled environment to use the GPU (of the current projects only
  `AI_trading_assistance\venv` has CUDA PyTorch; its `venv312` has no PyTorch).
- A heavy CPU run on the main machine (a long named test file, a build) passes `--local --heavy`: at most
  `heavy_slots` of them (6 by default, `~/.claude/teststand.json`) run at the same time across all sessions, the
  next one waits with a message. One such run starts one stream of work, not its own pool. Short named runs need
  no `--heavy`. Do not run test files one after another to spare the machine: measured, that is slower in total.
- The ERP_MCP stack on that laptop (`D:\1c\mcp`, tasks `ERP_MCP_*`) is paused by default (operator
  2026-12-26) and started only when a task needs it: `teststand.py erp-mcp resume`, then `teststand.py erp-mcp
  pause` when the task is done; `erp-mcp status` shows the state.
