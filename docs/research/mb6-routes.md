# MB.6 measurement: code tasks, master alone vs master with modules

Measured 2026-12-15 with `~/desman-compare/mb6/mb6.py` (not in git; `bench_code.run(master=True)`):
the six `bench code` cases, each one master task, the person's own models, hidden tests run in
the sandbox. Three runs per mode (runs 1–3, alternating modes).

| Mode | Run | Solved | Strong calls | Strong tokens | All tokens | Minutes |
|---|---|---|---|---|---|---|
| with modules | 1 | 6/6 | 81 | 380,509 | 452,846 | 19.8 |
| with modules | 2 | 6/6 | 53 | 225,451 | 284,531 | 13.1 |
| with modules | 3 | 5/6 (`roman`) | 50 | 210,783 | 258,063 | 11.8 |
| alone | 1 | 5/6 (`roman`) | 65 | 415,748 | 470,573 | 14.5 |
| alone | 2 | 6/6 | 101 | 566,972 | 654,191 | 26.1 |
| alone | 3 | 6/6 | 83 | 402,491 | 441,605 | 13.9 |

Mean strong tokens: **272,248 with modules, 461,737 alone (−41%)**. Solved 17/18 in both modes.
Minutes: 44.7 with modules, 54.5 alone.

- The saving is not explained by delegation: modules took only 9, 8 and 9 calls of the totals.
  Each task writes one file, so little is handed over. What differs besides is the master's first
  rule (use the modules first) and the free-module list in the prompt; why it cuts the master's
  own calls (50–81 against 65–101) is not known. With a spread of 1.5–2.5× inside one mode and
  three runs, −41% is a direction, not a number.
- Planned path (MB.1 baseline): ~235k strong tokens for the same six, about the same as the
  best master-with-modules runs; the master alone costs about twice that.
- Not measured: route per task class beyond reading and writing, SC.4f items 3, 4, 6, 7.

## Route table so far

| Class | Delegate to modules? | Evidence |
|---|---|---|
| Long reading, logs | yes | MB.5: −28% |
| Many small files | no | MB.5: +46% |
| Writing one file | keep modules available (few calls go to them) | MB.6: −41% strong tokens, cause unknown |
