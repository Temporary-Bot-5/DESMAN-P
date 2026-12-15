# MB.6 measurement: code tasks, master alone vs master with modules

Measured 2026-12-15 with `~/desman-compare/mb6/mb6.py` (not in git; `bench_code.run(master=True)`):
the six `bench code` cases, each one master task, the person's own models, hidden tests run in
the sandbox. **One run per mode** (so far): read it as a first look, not a table.

| Mode | Solved | Strong calls | Strong tokens | All calls | All tokens | Minutes |
|---|---|---|---|---|---|---|
| with modules | 6/6 | 81 | 380,509 | 90 | 452,846 | 19.8 |
| alone | 5/6 (`roman`) | 65 | 415,748 | 72 | 470,573 | 14.5 |

- Modules took only 9 of 90 calls: these tasks write one file each, so little is delegated.
  The −8% strong tokens is inside the spread seen in MB.5 (runs of one cell differ 2–3×).
- Both modes cost ~400k strong tokens for six tasks; the planned path (MB.1 baseline) cost
  ~235k for the same six (39k per task). A master task spends more than a planned one here.
- Not measured: route per task class, SC.4f items 3, 4, 6, 7.

## Route table so far

| Class | Delegate to modules? | Evidence |
|---|---|---|
| Long reading, logs | yes | MB.5: −28% |
| Many small files | no | MB.5: +46% |
| Writing one file | no gain seen | MB.6 run 1: 9 module calls of 90 |
