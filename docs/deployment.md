# Deployment — Railway

## 1. Database

The app is Postgres-only in production. The previous SQLite file lived on
Railway's container filesystem, which is replaced on every deploy, so every
settled bet and graded prediction was destroyed each time the app shipped.

1. Railway → **New → Database → PostgreSQL**
2. On the **web service**, add a variable reference (not a copied value, so
   the credential lives in one place):

   ```
   DATABASE_URL = ${{Postgres.DATABASE_URL}}
   ```

## 2. Environment variables

| Variable | Required | Notes |
|---|---|---|
| `DATABASE_URL` | **yes** | Reference the Postgres service as above |
| `ODDS_API_KEY` | **yes** | the-odds-api.com |
| `ANTHROPIC_API_KEY` | for explanations | Prose generation raises without it rather than silently degrading |
| `ODDS_MONTHLY_CREDIT_CEILING` | no | Default 100000. Calls are blocked above it |
| `ODDS_CREDIT_ALERT_FRACTION` | no | Default 0.70 |
| `KELLY_FRACTION` | no | Default 0.25 (quarter Kelly) |
| `KELLY_MAX_UNITS` | no | Default 2.0. 1 unit = 1% of bankroll |
| `NBA_SEASON_OVERRIDE` | no | Only to pin a historical season for a backfill |

## 3. Migrations

**Railway ignores `release:` in a Procfile** — that is a Heroku convention.
Set it as the service's pre-deploy command instead:

**Settings → Deploy → Pre-Deploy Command:**

```
alembic upgrade head
```

Without this the tables are never created and every NFL route returns an
error. The `release:` line in the Procfile is kept for other platforms and is
harmless here.

Migrations are reversible: `alembic downgrade -1` undoes the most recent one
cleanly, trigger functions included.

## 4. Scheduled jobs

Railway cron jobs, not an in-process scheduler — a hung or crashed job must
not be able to take the web service down with it.

| Schedule (UTC) | Command | Purpose |
|---|---|---|
| `0 */4 * * 2-6` | `python -m jobs.capture_lines --mode periodic` | Routine line movement, Tue–Sat |
| `0 * * * 0,1` | `python -m jobs.capture_lines --mode periodic` | Hourly through the Sunday/Monday window |
| `*/15 17-23 * * 0` | `python -m jobs.capture_lines --mode closing` | Closing capture around Sunday kickoffs |
| `*/15 0-4 * * 1,2` | `python -m jobs.capture_lines --mode closing` | Closing capture for SNF/MNF |
| `30 23 * * 3,4,5` | `python -m jobs.refresh_injuries --season YYYY --week N` | Wed/Thu/Fri practice reports |
| `0 9 * * 2` | `python -m jobs.weekly_grade --sport nfl` | Grade, compute CLV, refit, changelog |
| `0 11 * * 2` | `python -m jobs.project_week --season YYYY --week N` | Project the week, write predictions, then join the market |

### The projection job

`jobs/project_week.py` is what turns the model into output: without it the
NFL page queries a table nothing writes to. It runs the pipeline in the order
the whole system depends on — ratings from games already played, projections
written to the database, explanations generated from the attribution, and
only then the market fetched and joined. The separation is structural, not a
convention: the function that projects never receives an odds client.

Run it after the grading job so the week starts from freshly graded
calibration. `--skip-odds` projects without spending credits, which is the
right flag for a dry run.

### Why the odds schedule looks like this

The Odds API bills per market per region, not per request. The slate endpoint
is 3 credits a call; the per-event prop endpoint is 5 credits **per event**, so
one prop sweep of a 14-game slate costs 70. Polling props hourly would burn
the monthly tier in days, which is why they are fetched deliberately rather
than on a timer.

Current budget at the schedule above is roughly 3,000–4,000 credits a month
against a 100,000 ceiling, leaving ample headroom for prop sweeps. The ledger
in `odds_api_calls` records the real cost of every call, including failures,
and the Performance tab shows the running total.

### Closing capture

`--mode closing` promotes the latest pre-kickoff snapshot of each market to
`closing`. It is idempotent, so a retried run changes nothing. If the
scheduler misses a window entirely, the most recent periodic snapshot is
promoted instead — a slightly stale close is far more useful than none, and
`minutes_to_kickoff` records exactly how stale so the CLV can be discounted.

### Injury refresh

The three runs are what build the Wed/Thu/Fri practice trajectory. nflverse
publishes only one collapsed value per player-week, so the daily progression
cannot be backfilled; it exists only from the point these jobs start running.
`trajectory_is_complete` on each reading tells the model whether it has a real
series or a single observation.

## 5. Current operating mode

**The game model is in shadow mode.** It publishes projections and captures
closing line value but recommends no stakes. The walk-forward backtest over
4,630 out-of-sample games (2009–2025) found:

- model RMSE 13.665 vs market 13.117
- ATS 50.3%, 95% CI [48.9%, 51.8%], against a 52.4% break-even
- a flat edge-threshold curve, meaning its disagreements with the line carry
  no reliable information

See `docs/backtest_protocol.md`. It earns pick rights by beating the close
over several live weeks, measured on the Performance tab — not by being
retuned until the backtest agrees.

Kelly stakes are scaled to zero until calibration is established over 40
graded predictions. That is the intended state for an unproven model, not a
misconfiguration.

## 6. Verifying a deploy

```bash
curl -s https://<your-app>/api/health | jq          # quota + reset date
curl -s https://<your-app>/api/performance | jq .success
```

Then open `/performance`. If the mode banner reads "Shadow mode — capturing
CLV, recommending no stakes", everything is wired correctly.
