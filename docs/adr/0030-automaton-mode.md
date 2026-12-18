# 0030. Automaton mode: DESMAN keeps working while the person is away

Status: proposed (Claude, 2026-12-18; the owner asked for it overnight). Becomes accepted when
the owner has read it.

## Context

`desman worker` stops when a subtask needs a human (`needs_human`, `failed`) and when the ready
queue is empty. Overnight that means one stuck subtask idles the whole worker.

## Decision

1. **Opt-in, by flag only.** `desman worker --automaton [--queue FILE] [--scout-hours N]
   [--max-starts N]`. Nothing else starts it; a plain worker is unchanged.
2. **Settle, do not decide for the person.** A `needs_human` subtask is sent back to `ready`
   with a note, at most `RETRIES` (4) times, then failed (`automaton.settle`). `failed` stays
   failed, so in this mode nothing waits for a person. The note says why the earlier tries got
   stuck (the last three `needs_human` reasons) and asks for a different approach.
3. **Start, within a budget.** When no subtask is active, the next goal of the queue file
   starts (each once), and every `--scout-hours` a scouting task on DESMAN's own code. At most
   `--max-starts` tasks per run (default 10; 0 = none); the inbox is still settled after that.
4. **Never.** Change `permissions` or `network`, touch `protected.toml` or its approvals, or
   apply a diff: a self-change still ends as a diff for the person (ADR 0027).
5. **Journaled.** Each decision is an `automaton_retry` / `automaton_fail` audit row.

## Known gap (audit 2026-12-18)

The state machine lets only `Actor.HUMAN` move `needs_human` to `ready` / `failed`, so the
automaton writes `actor = 'human'`. That is wrong in two places: `Store` reads every
`human -> ready` row as "what the person typed" (the retry note reaches the executor as a
person's words, `store.py` ~1666) and a human move resets the delegation count (`store.py`
~1870). Fix, a separate PR with a fault-seed run: an `Actor.AUTOMATON` allowed for those two
moves only, and the three readers told to ignore it.

Not done: web-reading scouting, a lift of `MAX_SUBTASKS`, phone access, offline speech.
