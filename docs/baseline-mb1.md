# MB.1 baseline: the master alone

Measured 2026-12-12/13, before any MB change. Every later MB step is compared with these numbers.

- Code: `master` at `afbc2a1` plus the MB.1 stats commit (`6dc61c2`, counting only).
- Model: `nvidia/nvidia/nemotron-3-ultra-550b-a55b`, five NVIDIA NIM free keys.
- Sets, three runs each: `desman bench code` (6 cases) and `desman self check` (4 cases).
- "Alone": no module takes part. Both commands force the one model on every role and do not run
  in `--master` mode.
- Strong-model tokens are the executor's (ADR 0028: reviews and summaries count as the
  modules'). All tokens, planner and reviewer included, are shown beside them. A few fallback
  calls to other providers are included (under 1% of tokens).

| Set | Run | Solved | Model calls | Failed calls | All tokens (prompt + completion) | Minutes |
|---|---|---|---|---|---|---|
| bench code | 1 | 6/6 | 57 | 0 | 274,506 | 12 |
| bench code | 2 | 6/6 | 87 | 10 | 425,666 | 17 |
| bench code | 3 | 6/6 | 71 | 9 | 306,593 | 19 |
| self check | 1 | 3/4 | 340 | 39 | 3,266,556 | 53 |
| self check | 2 | 3/4 | 741 | 182 | 5,696,192 | 109 |
| self check | 3 | 3/4 | 3145 | 926 | 22,293,990 | 382 |

| Set | Success | Strong tokens per task | Strong tokens per solved task | All tokens per solved task |
|---|---|---|---|---|
| bench code | 18/18 (100%) | 39,131 | 39,131 | 55,931 |
| self check | 9/12 (75%) | 2,590,519 | 3,454,025 | 3,472,971 |

## Reading it

- `window` failed (`needs_human`) in all three runs; the other nine cases always passed.
- The self check spread is large (3.3M to 22.3M tokens for the same result). The run records
  calls per set, not per case, so which case spent them is not measured; compare medians
  (5.7M per run), not one run.
- The numbers come from the `model_calls` table of each run's `--db`, not from the
  "strong tokens per task" column of `desman stats`: both commands run their cases in temporary
  databases, so `--db` holds calls without tasks.
- Time includes waiting for provider limits.
