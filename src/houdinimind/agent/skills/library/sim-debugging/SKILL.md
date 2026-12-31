---
name: sim-debugging
description: Find why a simulation is empty, explodes, leaks, jitters or ignores collisions, using measurements instead of guesses.
keywords: debug broken empty explode leak jitter nan unstable wrong fix nothing emits collision fails
nodes: 
parms: 
---
# Simulation debugging

Work upstream to downstream and stop at the first thing that is wrong. Everything after it is a symptom.

1. **Reproduce.** Note the first bad frame. Reset the simulation before each test: a stale cache hides fixes.
2. **Errors.** `get_all_errors`, then `deep_error_trace` on the first red node.
3. **Input.** On the solver's inputs, not its output, check that geometry exists on the start frame, that the
   expected attributes are there, and that the scale is sane.
4. **Names.** Source, field and group names must match exactly between the source and the solver.
5. **Only then** solver settings.

| Symptom | Check first |
|---|---|
| Nothing appears | Start frame, empty source, source name differs from the solver's, display flag |
| Explodes on frame 1 | Objects overlap at the start, thickness or separation too large for the mesh |
| Explodes later | Fast collider, too few substeps, a NaN in the input animation |
| Passes through collider | Collider is open, thinner than the voxel size, or has no velocity |
| Jitter at rest | Thickness against edge length, substeps, bounce |
| Volume shrinks | Resolution, leaks, dissipation applied to a field that should not have it |
| Different after a resolution change | Expected: re-tune at the new resolution |

Change one thing per test and compare the same measured value before and after. If two attempts on one cause
fail, that cause is wrong: go back to step 3. If the numbers are fine and it still looks wrong, it is an
artistic question. Use `request_review` with what to look at.
