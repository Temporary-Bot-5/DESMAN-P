# 0031. A small model puts a bad reply into the schema's shape

Status: proposed (Claude, 2026-12-20, owner asked to try it). Becomes accepted when the owner has
read it and a live run shows it helps.

## Context

A control run with command-a on every role (2026-12-20) stopped 4 of 6 tasks because its replies
were not the JSON object asked for: the reviewer wrote `"""code"""` in a JSON field, the executor
answered with a bare code block. Parsing fixes (PR #264) cover the shapes we have seen; the next
shape needs another fix. The repair request already asks the same model to correct itself, and a
model that fails once in a format often fails again.

## Decision

1. In `llm/structured.complete_json`, when the repair reply is still unusable, one more call goes
   to a *translator*: a small model that is given the schema and the first bad reply as data and
   returns the JSON object, copying values as they are. Its output is validated against the
   schema like any reply; failing that, or any provider error, the usual `StructuredOutputError`
   is raised, as without a translator.
2. The translator is the DECOMPOSER lineup (`calls.Role.DECOMPOSER`, the cheap one; no new role,
   no migration). It is set for the executor and reviewer of the coordinator only
   (`runs._translated`), not for planner, interlocutor or desman-global jobs.
3. Not asked: when the reply fits, when the repair fits, when the reply was cut by the token
   limit (either one), or when the reply is over 20 000 characters. The result is not cached (a different
   model wrote it).
4. Copied, not written: a string of 20+ characters in the translation must occur in the bad reply
   (ignoring spaces, quotes and backslashes), else the translation is dropped. A short value, such
   as a verdict, cannot be checked this way: the translator may read prose as `accept`; the
   measurement below must look for that.
5. Safety: the bad reply is untrusted data and the prompt says so; the translator has no tools,
   and its output only counts if it fits the schema, which is all the original reply had to do.

## Consequences

- At most one extra call, and only after two failed ones, so a model that is fine pays nothing.
- The translator can be the same model that failed (the lineup is shared); no test of that yet.
- Risk: it changes a reply's content (code in `tests`). The prompt forbids it; a live run must
  check hidden tests, not only that the reply parsed.
- Measure: command-a alone, 6 cases (`~/desman-compare/control/control_cmda.py`), solved and tokens
  against 1 of 6 and 1.69M. Drop the code if it does not raise the share solved.
