# MB.5 measurement: reading tasks, master alone vs master with modules

Measured 2026-12-14/15 with `~/desman-compare/mb5/mb5.py` (not in git): three tasks, each a
goal over generated files, answers checked by code. Model: `nvidia/nvidia/nemotron-3-ultra-550b-a55b`,
free NVIDIA keys. "Alone": no free module offered. Strong tokens are the master executor's
(ADR 0028). Three runs per cell; run 1 on #248, runs 2–3 on #249 (`66ef614`).

| Task | Files | Size | Alone, mean | With modules, mean | Change |
|---|---|---|---|---|---|
| logs | 8 | 184 KB | 240,371 | 172,037 | −28% |
| notes | 10 | 117 KB | 195,426 | 172,535 | −12% |
| configs | 30 | 71 KB | 60,522 | 88,277 | **+46%** |
| Sum | | | 496,319 | 432,849 | −13% |

All 18 runs solved (every expected answer found). The spread between runs of one cell is as wide
as the differences for `notes` (86–274k alone), so only `logs` and `configs` are clear.

## Why `configs` costs more with modules

No delegation happens there (`parts: 0`). Both modes make the same 30 `read_file` calls. With
modules the master asks for 5 calls in a reply, alone for 10: 7 rounds instead of 4, and every
round resends the whole history (prompt tokens summed over the task: ~89k against ~50k). The
prompt with the modules rule is also ~500 tokens longer. Why the model batches by 5 is not known;
its replies carry no talk of delegating.

## Two fixes tried, neither kept

- Threshold by bytes only (drop "more than 5 files"): `configs` is 71 KB, below 80 KB, yet the
  master still delegated in one of three runs (web tools allow delegation anyway,
  `agents.py`), and the cost did not fall (91k, 225k, 99k).
- A sentence asking for up to 10 tool calls per reply: 168k and 196k (one run failed at start).
  Worse; the master still began with batches of 6.

## For MB.6

Reading tasks are a class of their own in the route table. Short, many-file reading (`configs`)
is the known case where modules mode costs more; `logs` is where it pays. The threshold of
`delegation.worth_delegating` (80 KB or 5 files) is still a first guess.
