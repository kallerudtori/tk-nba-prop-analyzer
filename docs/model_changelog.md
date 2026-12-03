# Model changelog

Every change that alters what a model outputs, with the reason and the
measured effect. A version bump without an entry here is a defect.

The `model_changelog` table carries the machine-readable record used by the
promotion logic; this file is the human account of *why* each change was
made, which the table has no column for.

## prop model 0.2.0 — volume shrinkage

**Change.** Target share and carry share are regressed toward a positional
prior by games observed (`USAGE_REGRESSION_GAMES = 3.0`), the same treatment
efficiency already received.

**Why.** Version 0.1.0 regressed efficiency but took volume share at face
value. Both are rates estimated from the same few games, so the asymmetry had
no justification; it was an oversight rather than a decision.

It was visible in the live output. The largest receiving projection on the
board was 122 yards, built on a 40.6% target share measured over three games.
No NFL receiver sustains that share — the league leader runs roughly 30-32% —
so the projection was reporting sampling noise as a role.

**Effect on the 2026 week-14 board** (436 players with a target share):

| cohort | before | after |
|---|---|---|
| ≤3 games, mean | 16.3 | 27.1 |
| ≤3 games, max | 122 | 84 |
| ≥6 games, mean | 34.7 | 34.5 |
| ≥6 games, max | 119 | 99 |

The small-sample cohort is the one that moves; the established cohort barely
shifts. That is the intended shape — this is a correction to small-sample
estimates, not a blanket haircut, and a uniform scaling factor would have been
the wrong fix.

**Version bump rather than an in-place edit** because `predictions` stores
`model_version` alongside each feature snapshot. Grading 0.1.0 and 0.2.0
projections as one series would pool two different models.

**Not addressed.** Shares are shrunk toward a positional prior, not toward a
depth-chart role. A genuine WR1 and a WR3 filling in for an injured starter
share the same prior, so the WR1 is shrunk slightly too hard and the WR3 not
hard enough. Snap share is already collected and is the natural input for
that; it is unused here.
