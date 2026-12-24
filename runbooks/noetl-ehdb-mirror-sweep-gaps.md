# Runbook — EHDB mirror sweep gaps and `unverified` deliveries (noetl/ops#427)

**STATUS: STAGED, NOT APPLIED.** The three alert policies this runbook explains
live in
[`ci/monitoring/alertpolicies.staged-ops427.json`](../ci/monitoring/alertpolicies.staged-ops427.json).
`apply-alertpolicies.sh` reads only `ci/monitoring/alertpolicies.json`, so none
of them exists in prod, and no apply (full or `--only`) can create them. See
[Gating and promotion](#gating-and-promotion).

**Tracks:** [noetl/ops#427](https://github.com/noetl/ops/issues/427) ·
the metrics come from
[noetl/server#664](https://github.com/noetl/server/pull/664) (refs
[noetl/server#651](https://github.com/noetl/server/issues/651)) · same alert
family as [noetl/ops#424](https://github.com/noetl/ops/issues/424) (divergence
tier filter) · async mirror runbook:
[noetl-ehdb-mirror-async.md](noetl-ehdb-mirror-async.md).

> **Which object is the server.** In prod the server is the **StatefulSet
> `noetl-server-rust-embedded`** (pod `noetl-server-rust-embedded-0`, container
> `noetl-server`). `deploy/noetl-server-rust` is pinned to `replicas: 0`. The
> writer is **`noetl-cmdbus-writer-0`** (container `noetl-worker`), whose tier
> service listens on `:9110`.

---

## What #651 was, in one paragraph

The worker relay's single-record append loop counted a tier-service refusal
("tier service busy") as appended and answered
`200 {"outcome":"ok","appended":1,"serve_state":"append_refused"}`. The server
treated any 2xx as delivered, so the refused event was counted `mirrored`, was
never retried and was never hinted. It stayed missing from the event-log tier
(1–11 events per execution, about 2.4 min) until the repair sweep's next scan
found and closed it. That gap moved no metric:
`noetl_ehdb_crossstore_divergence_total` stays quiet because the sweep inspects
without recording. #664 reads the 2xx receipt, adds the `unverified` terminal
outcome, and counts what the sweep finds.

## The three series

All three are server-side counters on `noetl-server-rust-embedded-0`
(`:8082/metrics`).

| series | moves when | unit |
| :-- | :-- | :-- |
| `noetl_ehdb_mirror_repair_gaps_detected_total` | a sweep candidate's pre-repair check finds ≥ 1 **repairable** missing event | +1 per candidate per pass |
| `noetl_ehdb_mirror_repair_missing_events_detected_total` | same check | + the repairable missing-event count |
| `noetl_ehdb_eventlog_mirror_total{outcome="unverified"}` | a delivery ends on a negative 2xx receipt after an ambiguous attempt, or on a repair re-send's first negative receipt | events |

### ⚠ Observations per sweep pass, not incidents

The two gap counters are recorded **only** by the background sweep
(`sweep_once`). The operator repair endpoint
(`POST /api/ehdb/repair/executions/{id}`) records nothing, and **currently
known** oversize ids (noetl/ehdb#444) are excluded. "Known" means present in
the server's process-local unmirrorable set, which is bounded (10,000 ids) and
not persisted. After a server restart, a pass that selects an execution with an
oversize event counts it as a gap (and re-sends it) until that re-send is
refused as oversize again, which puts the id back in the set, so normally for
one pass. If the set is full, a new oversize id is never added and is counted
on every pass that selects its execution.

They count **what each pass saw**. A gap the repair does not close is counted
again on the next pass **that selects that execution as a candidate**, which
is not guaranteed; see
[Sweep coverage](#-sweep-coverage-a-stuck-gap-is-not-necessarily-seen-every-pass).
The server default is sweep **off**; prod arms it explicitly
(`NOETL_EHDB_MIRROR_REPAIR_SWEEP=true` on the StatefulSet) and leaves interval,
max per pass and lookback at their defaults (120 s, 25 candidates per pass,
180 min), so a 30-minute
window normally holds about 15 passes. That is not a hard ceiling. The sweep
ticks with `tokio::time::interval` at its default missed-tick behaviour, so
after a pass that overran the interval the missed ticks fire back to back, and
a window just after a stall can briefly hold more than 15 passes. Over a longer
stretch it holds fewer when passes are slow, because each pass handles its
candidates one at a time and serial re-sends add up. `increase()` also
extrapolates at the window edges. Every pass count, crossing time and
threshold example below is therefore approximate.

| situation | `gaps` in 30 m | `missing_events` in 30 m |
| :-- | :-- | :-- |
| one execution missing 11 events, repaired on the first pass | 1 | 11 |
| the same gap, never closed, **selected on every pass** | ~15 (more after catch-up ticks) | ~165 (more after catch-up ticks) |
| the same gap, never closed, displaced from the candidate list | 0 once displaced | 0 once displaced |
| every pass full, ~15 passes | ~375 | — |

So a rising rate means one of two things: new gaps keep appearing, or the same
gaps are not being closed. `noetl_ehdb_mirror_repair_total{outcome}` tells
them apart (see [Triage](#first-triage-read-only)). A flat or zero rate does
**not** mean there are no gaps (next section).

### ⚠ Sweep coverage: a stuck gap is not necessarily seen every pass

All the per-pass arithmetic in this runbook and in the policy documentation
assumes the stuck execution is a sweep **candidate on every pass**. In #664
that holds only under conditions. `candidates()` (noetl/server
`src/handlers/ehdb_mirror_repair_sweep.rs`) builds each pass's list of at most
`max_per_pass` (`NOETL_EHDB_MIRROR_REPAIR_MAX_PER_PASS`, default 25) ids like
this:

1. **Hints first.** Hints are drained, so each one is used once.
2. **Then a scan** for the remaining slots:
   `SELECT DISTINCT execution_id FROM noetl.event WHERE created_at > now() - 180 min ORDER BY execution_id DESC LIMIT 25 − hints`.
   That is the **highest execution ids** (newest-*started*, because ids are
   snowflakes) that have **any** event in the lookback. The scan then drops
   ids that are already among the hints and does **not** backfill: it does
   not query again for replacements. So when a hinted execution is also among
   the top `25 − hints` scan rows, the pass has fewer than 25 candidates, and
   coverage shrinks further.

A repair that `sweep_once` itself ran and that ends `partial` (or whose
re-send ends `unverified`) is **deliberately not re-hinted**. That prevents a
stuck execution from starving the scan. Only a background retry exhaustion
(`dropped`) still hints. So after its first sweep repair, a stuck execution is
counted again only while:

- it stays among the ~25 newest execution ids with an event in the last
  180 min (fewer slots when hints take some), **or**
- something else keeps hinting it: live deliveries for it ending `unverified`
  or `dropped`, or an operator repair.

It **drops out** when more than ~25 executions with higher ids have events in
the window. A fan-out burst does that easily, and a long-running execution can
be displaced while it is still active, because ranking is by id, not by recent
activity. It also **ages out** 180 min after its last event. After that the gap
is still open, but no pass looks at it.

What this means for reading the alerts:

- **Every threshold-crossing time and "fires after N min" figure is an upper
  bound on detection**, valid only while the execution keeps being selected.
  A stuck gap that is displaced after a few passes may be counted only once or
  a few times, and then it **never** reaches the threshold.
- **A stuck gap can produce no alert at all.** No other policy is a guaranteed
  backstop (see [Alerts](#alerts)), so this is a real blind spot, not a
  slower page.
- **Zero detections means "not observed"**, not "the tier has the events".
  An execution that was never a candidate (or was displaced) contributes 0.
- **Measure the exposure** with the baseline check
  ([Gating and promotion](#gating-and-promotion), step 2): how many distinct
  executions prod has per 180 min. If that is routinely well above 25, the
  scan covers only the newest slice of the window and the blind spot is
  large. Triage step 8 checks whether one particular execution is still in
  range.

Possible **noetl/server follow-up** (not filed by this PR; an owner decision):
re-offer executions whose sweep repair ended `partial` at a lower priority
than fresh hints, or export a gauge of the open-gap set, so that a stuck gap
stays observable after it leaves the scan.

### ⚠ Absent is not zero

#664 pins both gap counters at 0 at startup, **unconditionally**: they render
even when the sweep is not armed. The `unverified` label is pinned with the
rest of `noetl_ehdb_eventlog_mirror_total`. So:

- **Series absent** ⇒ the running server predates #664. The staged policies
  would never fire on it. That is the reason they are gated.
- **Series present at 0** ⇒ a #664 build. It does **not** prove the sweep is
  running: check for `mirror repair sweep ARMED` in the server log (or
  `NOT armed`). That line is logged once, at startup, so on an older pod it
  may have rotated away; Triage step 2 falls back to the StatefulSet env.

### `unverified`, and why it is not `dropped`

A delivery ends `unverified` when the relay answers 2xx with a **negative
receipt** (`serve_state:"append_refused"` when `tier_query_source` is absent,
`null` or `"service"`; a short or contradictory `appended`; or `outcome` not
`"ok"`) and an earlier attempt in the same delivery was
**ambiguous**: transport error, timeout, 408/429/5xx, or a resumed async retry
lane. A repair re-send is ambiguous from its first attempt, so its first
negative receipt ends it `unverified`. (On the worker's pod-local path,
`tier_query_source` `local` / `downgraded_local`, `serve_state` is the
process's last serve decision rather than this request's, so #664 ignores
`append_refused` there and judges the receipt by `outcome` and `appended`
only.)

The negative receipt may be the worker's recent-event-id dedupe reply for a
record that **already landed**, so the server cannot know whether the event is
in the tier. It stops, counts `unverified` (not `dropped`), and hints the repair
sweep, which compares against Postgres on the next pass. The exception is a
re-send the sweep itself invoked: it does not re-hint, so a stuck execution
cannot starve the scan.

Fresh live deliveries whose first attempt gets a negative receipt are retried
in the normal retry loop (per attempt:
`noetl_ehdb_eventlog_mirror_attempt_total{outcome="append_refused"}` or
`degraded`). They end `unverified` only if a later receipt is negative after an
ambiguous attempt, or `dropped` after exhausting the budget.

**Prod is inline.** The prod server runs `NOETL_EHDB_EVENTLOG_MIRROR_ASYNC=false`
([`server-rust-embedded-sts-prod.yaml`](../ci/manifests/noetl/server-rust-embedded-sts-prod.yaml),
the #444 stopgap), so every live delivery takes the inline path above: a
negative receipt is retried on the event-write path with the full budget
(7 retries, ~63 s of backoff). The async queue and its retry lanes are not in
use, so the "mirror queue STALLED" / "queue full" policies are inert in prod.
⚠ If ASYNC is re-enabled (with the default 4 retry lanes), the first refusal
moves the batch to a retry lane, the resumed attempt counts as ambiguous, and
a second refusal ends it `unverified` after **one** lane retry. The expected
`unverified` rate (and the `dropped` rate) then changes, so re-baseline the
`unverified` threshold after any ASYNC change.

## Alerts

All three are WARNING / p3, `sum by (cluster, namespace, pod)` (single server
pod, like the other server mirror policies), `increase(...[30m])` over a
**PROVISIONAL** threshold, held for **3600 s**.

**Settle window — what it does and does not guarantee.** The condition is
evaluated every 60 s and has to be true **continuously** for 3600 s, and each
evaluation looks back 30 minutes. That continuous stretch includes the
**trailing tail** of the range vector: after the last count arrives,
`increase(...[30m])` stays above the threshold until enough of the burst has
aged out of the window, up to about 30 minutes later. A burst starts the
condition once it has put more than the threshold into one window, and the
condition ends at most ~30 minutes after the burst does. So it fires when,
roughly,

> burst duration + trailing tail (≤ 30 min) − time to first cross ≥ 60 min.

Consequences:

- A burst **shorter than about 30 minutes cannot fire** these policies, however
  large: its true stretch is at most its own length plus 30 minutes.
- A dense burst lasting **somewhat over 30 minutes can fire**, and the page can
  then arrive **after observations have stopped**: about 60 minutes after the
  condition first went true, up to ~30 minutes after the last count. Counts do
  **not** have to keep arriving for the whole hour.
- A page therefore does not prove the condition is still happening. Read the
  raw counter (Triage steps 1 and 3) to see whether counts are still arriving.

The duration is twice the window on purpose. With 1800 s, equal to the window,
the tail alone of one closed burst could hold the condition for about
30 minutes and page or not, depending on evaluation alignment.

Why WARNING / p3 and not ERROR / p2: the authoritative `noetl.event` log is
never lost here, and the condition repairs itself, because the sweep re-sends
from `noetl.event`. While a gap is open, reads served from the event-log tier
(prod workers run `NOETL_EHDB_EVENTLOG=primary`) can miss those events until
the repair lands. ⚠ **No other policy is a guaranteed backstop for sweep-found
gaps.** The divergence policy is blind to them (see
[the table below](#how-these-relate-to-the-existing-alerts)), and DEMOTED fires
only on sustained worker per-append failures. A gap the sweep cannot close
keeps *these* policies firing **only while the sweep keeps selecting that
execution** (see
[Sweep coverage](#-sweep-coverage-a-stuck-gap-is-not-necessarily-seen-every-pass)).
When the policies do persist, treat that as the signal to escalate. When they
go quiet, do not read it as proof that the gap closed. A rise in the aggregate
`noetl_ehdb_mirror_repair_total{outcome="repaired"}` is only correlation (it
has no `execution_id` label), not confirmation that a particular gap closed.
Confirm one execution with the read-only cross-store comparison (Triage step
9), alongside its own log and scan evidence (steps 5 and 8). This matches "NoETL EHDB: mirror queue full, falling back to inline delivery"
and "NoETL EHDB: the mirror is re-delivering events in bulk" (both p3). Severity does not change routing today: every
policy has the same channel.

### EhdbMirrorSweepGaps

**"NoETL EHDB: mirror repair sweep keeps finding event-log tier gaps"** —
`increase(noetl_ehdb_mirror_repair_gaps_detected_total[30m]) > 5` (provisional).

The sweep keeps finding executions with repairable missing events. When it
**fires** (more than 5 held for the full 60 minutes):

- **One unrepaired gap, selected on every pass.** It goes over 5 after about
  6 passes (~10–12 min) and stays over 5 until about 20 min after it stops
  being counted. So it fires only if the gap is still unrepaired, **and still
  a candidate**, about 50 min (~25 passes) after it was first seen. The page
  arrives about 70 min after first detection at the earliest. If the execution
  is displaced from the candidate list or ages out of the lookback first, it
  stops being counted, and this policy may never fire for it (see
  [Sweep coverage](#-sweep-coverage-a-stuck-gap-is-not-necessarily-seen-every-pass)).
- **Gaps closed on their first pass** (1 each). These fire it when more than
  5 new ones keep arriving per 30 minutes (about one new gapped execution every
  5 min) for long enough that the stretch plus the trailing tail covers the
  hour: roughly 30+ minutes of arrivals, not a full hour (see the settle
  window above).

A few one-pass gaps, or a burst of them shorter than about 30 minutes, never
fire it.

### EhdbMirrorSweepMissingEvents

**"NoETL EHDB: mirror repair sweep keeps finding missing event-log tier
events"** —
`increase(noetl_ehdb_mirror_repair_missing_events_detected_total[30m]) > 50`
(provisional).

The size companion. It catches a few executions missing many events (fan-out),
which the gaps count under-weights. When it **fires** (more than 50 held for
60 minutes):

- **One unrepaired 11-event gap, selected on every pass.** It goes over 50
  after 5 passes (~8–10 min) and stays over 50 until about 22 min after it
  stops being counted. So it fires only if the gap is still unrepaired, and
  still a candidate, about 45–50 min after it was first seen. The page arrives
  about 70 min after first detection at the earliest. A persistent gap of
  fewer than 4 events does not normally go over 50 here (~15 passes per
  window; catch-up ticks after a stall can briefly add a few); the gaps policy
  covers it, under the same candidate-selection condition.
- **#651-sized gaps (1–11 events) closed on their first pass.** These fire it
  when more than 50 missing events per 30 minutes (for example at least five
  11-event gaps per 30 min) keep being found for roughly 30+ minutes, so that
  the stretch plus the trailing tail covers the hour (settle window above).

### EhdbMirrorUnverified

**"NoETL EHDB: event-log mirror deliveries ending unverified"** —
`increase(noetl_ehdb_eventlog_mirror_total{outcome="unverified"}[30m]) > 10`
(provisional; there is no baseline, because the outcome does not exist before
#664).

It fires when more than 10 events per 30 minutes (roughly one event every
3 min) keep ending `unverified` long enough that the stretch plus the ~30 min
trailing tail covers the hour (settle window above). A single fan-out burst
shorter than about 30 min cannot fire it, however many events it ends
unverified; a dense one lasting somewhat longer can, and the page may arrive
after it has ended. A sweep repair re-send that gets a negative receipt adds
its event count each time it runs. The sweep does not re-hint it itself, so it
runs again on passes where the scan still selects the execution, or where
something else hints it (a live delivery for it ending `unverified` or
`dropped`, or an operator repair). **If** a
stuck 11-event execution is selected on every pass, it can fire this policy on
its own after about an hour (the condition goes true on the first refused
re-send, since 11 > 10, and must then hold 3600 s). If it is displaced from the scan and nothing
else hints it, it stops adding (see
[Sweep coverage](#-sweep-coverage-a-stuck-gap-is-not-necessarily-seen-every-pass)
and the repeating re-send diagnosis under [Triage](#first-triage-read-only)).

**What `unverified` replaced.** Before #664 the server never read the 2xx body,
so it accepted a negative 2xx receipt as delivered. The sequences that now end
`unverified` used to end `mirrored`, or `recovered` when an earlier attempt had
failed. They were **not** `dropped`. Expect `recovered` (and, for repair
re-sends, `mirrored`) to dip when #664 rolls.

**Separately**, #664 also changes fresh deliveries. A first-attempt negative
receipt is now retried, and if the retry budget runs out it ends `dropped`.
Before #664 that could not happen. So `dropped` can rise after #664 for reasons
that have nothing to do with `unverified`.

`dropped` has **no alert policy of its own** (live or staged). A `dropped`
delivery hints the sweep, so it surfaces only indirectly, through the
sweep-gap policies. A `dropped` policy is an owner decision and is not added
here.

**Always read `dropped` next to it**, as one terminal-failure family over the
same window:

| `unverified` | `dropped` | raw gap counters + `mirror_repair_total` | reading |
| :-- | :-- | :-- | :-- |
| rising | flat | gaps detected ≈ 0 | consistent with ambiguous refusals that were dedupe replies (the events were already in the tier), **for the executions the sweep actually examined**. Zero detections means "not observed", not proof: check that the `unverified` execution ids (Triage step 5) were in the sweep's range (step 8). |
| rising | flat | gaps detected, outcome `repaired` | **confirmed delivery gaps** (events really missing from the tier); the sweep appears to be closing them (aggregate `repaired` is correlation; confirm one execution with Triage step 9). The cause is **not** identified by these counters: `unverified` also covers degraded receipts. Read the WARN `detail` reason (Triage step 5c): a degraded-receipt reason goes to noetl/worker. Diagnose capacity only when the reason is `append_refused` **and** `shed_busy` / `shed_waiters_full` rise at the same times (Triage step 6); only then the `NOETL_EHDB_TIER_MAX_INFLIGHT` review (owner decision). |
| rising | flat | one `execution_id` repeating as a sweep re-send (`resend=true repair_hinted=false`, Triage step 5) at about the sweep cadence, while the aggregate `partial` count (step 3) rises at the same time, and its WARN `detail` reason is a degraded-receipt one (`short_count` / `over_count` / `invalid_count` / `outcome_not_ok`, Triage step 5c) | a **degraded receipt** from the relay, not a shed reply: the leak-vs-shedding test does not apply. Read the receipt text and report it to noetl/worker; no capacity change on this evidence ("One execution_id repeating"). |
| rising | flat | the same repeating sweep re-send, with `detail` reason `append_refused` (Triage step 5c) | the re-send keeps being refused. **Ambiguous** between a leaked dedupe claim and repeated capacity shedding until the writer's counters are correlated with the 5b re-send timestamps: the shed counters rising at those times ⇒ capacity. `noetl_ehdb_tier_dedup_hits_total{tier="eventlog"}` rising at the sweep cadence while the shed counters stay flat ⇒ **suspected** leak, still undecided: no current signal proves a post-claim append failure (`tier_service.append` `error`/`invalid` also counts failures before the claim). Triage step 6 and "One execution_id repeating". |
| rising | rising | rising | **confirmed delivery failures** in both terminal families; the cause is **not** identified by these counters. `unverified` also covers degraded receipts, and `dropped` is any exhausted retry budget: transport errors/timeouts, 408/429/5xx, or negative/degraded receipts. Check DEMOTED directly (this can be the start of a DEMOTED incident). Split the per-attempt causes with `noetl_ehdb_eventlog_mirror_attempt_total` by outcome (Triage step 4) and the `unverified` WARN `detail` reasons (step 5c). Diagnose capacity only when `append_refused` dominates **and** `shed_busy` / `shed_waiters_full` rise at the same times (Triage step 6). |

⚠ **Quiet gap *alerts* are not the same as no gaps.** A genuine gap the sweep
repairs on its first pass deliberately stays below the gap thresholds. Decide
the "already in the tier" question from the **raw counter increases**
(`increase(noetl_ehdb_mirror_repair_gaps_detected_total[30m])`,
`..._missing_events_detected_total`) and the
`noetl_ehdb_mirror_repair_total{outcome}` breakdown over the same window
(Triage steps 1 and 3), not from whether the gap policies are firing. Even the
raw counters only cover executions the sweep selected, so zero detections means
"not observed", not "present in the tier" (see
[Sweep coverage](#-sweep-coverage-a-stuck-gap-is-not-necessarily-seen-every-pass)).

## How these relate to the existing alerts

| alert | what it sees | relation |
| :-- | :-- | :-- |
| "NoETL EHDB: tier diverged from the authoritative event log" (`tier="eventlog"`) | the sampled parity comparator | **Blind to sweep-found gaps** (the sweep inspects without recording). A quiet divergence counter is not evidence of no gaps. That is why the gap counters exist. |
| "NoETL EHDB: event-log tier DEMOTED" | worker per-append failure ratio | the P1 consequence if refusals become sustained failures |
| "NoETL EHDB: event-log appends refused as oversize or rejected" | `rejected` / `oversize` | currently known oversize ids are **excluded** from the gap counters, and an oversize refusal is never counted `unverified`. They appear here, plus as a gap on one pass after a server restart (or every pass if the unmirrorable set is full; see "Observations per sweep pass") |
| "NoETL EHDB: mirror queue STALLED" / "queue full" | async queue | **inert in prod today** (`NOETL_EHDB_EVENTLOG_MIRROR_ASYNC=false`). If ASYNC is re-enabled, a stalled or full queue produces gaps the sweep then finds. |
| "NoETL EHDB: authoritative events abandoned on shutdown" | shutdown flush | events abandoned on a roll show up as sweep gaps afterwards. Attribute them to the restart. |

## First triage (read-only)

Every command below reads. None of them changes the server, the writer, the
tier or the database. ⚠ Do **not** call `POST /api/ehdb/repair/executions/{id}`
to diagnose: it re-sends events. Use `exec`, not `kubectl port-forward` (a bound
local port has routed checks into the wrong cluster before). Every command
names the cluster explicitly with `--context "$CTX"`, so none of them reads
whatever context happens to be current. Set `CTX` in every terminal:

```bash
CTX=${CTX:-noetl-prod}; NS=noetl   # your kubeconfig name for the prod GKE cluster
# (the full GKE name is gke_shastaratech-noetl-prod_us-central1_noetl-prod-autopilot,
#  as in noetl-projection-tier-shadow.md). Check it before the first command:
kubectl config get-contexts "$CTX"
```

**Reading `/metrics`.** The server and writer runtime images are
`alpine:3.22.2` (noetl/server and noetl/worker `Dockerfile`). `curl` is not
installed. `wget` is BusyBox's applet from the Alpine base, which is what
`noetl-ehdb-mirror-async.md` and `noetl-projection-tier-shadow.md` already use
against these containers. (`ci/manifests/noetl/470-writer-readiness-apply.md`
records `curl`/`wget` as absent. That is right for `curl` but not, judging by
the current Dockerfiles, for BusyBox `wget`. The prod images are pinned by
digest and have not been checked here.) If `exec … wget` answers
`wget: not found`, do not fall back to `/dev/tcp`: BusyBox `sh` does not
support it. Read the same series from Managed Prometheus instead: Cloud
Monitoring → Metrics Explorer → PromQL, for example
`increase(noetl_ehdb_mirror_repair_gaps_detected_total[30m])`. That is the
scrape the policies evaluate, and it is read-only.

```bash
# 1. Is the server on a #664 build? Absent series ⇒ it predates #664.
kubectl --context "$CTX" -n "$NS" exec statefulset/noetl-server-rust-embedded -c noetl-server -- \
  wget -qO- 127.0.0.1:8082/metrics \
  | grep -E '^noetl_ehdb_mirror_repair_(gaps|missing_events)_detected_total|^noetl_ehdb_eventlog_mirror_total'

# 2. Is the sweep armed, and with what settings? (interval_secs,
#    max_per_pass, lookback_mins are fields on the ARMED line.) The line is
#    logged ONCE, at startup, so read the whole retained log (no --since).
#    The sed strips ANSI colour codes (see step 5).
kubectl --context "$CTX" -n "$NS" logs statefulset/noetl-server-rust-embedded -c noetl-server \
  | sed 's/\x1b\[[0-9;]*m//g' \
  | grep -E 'mirror repair sweep (ARMED|NOT armed)' | tail -1
# 2b. No line (the startup log has rotated away)? Read the configured values
#     from the StatefulSet instead. Unset, 0 or unparsable interval /
#     max-per-pass / lookback ⇒ defaults (120 s, 25, 180 min); the sweep arms
#     only on NOETL_EHDB_MIRROR_REPAIR_SWEEP=true exactly (surrounding space
#     trimmed). This is the spec, not proof the running pod picked it up.
kubectl --context "$CTX" -n "$NS" get statefulset noetl-server-rust-embedded -o json \
  | jq -r '.spec.template.spec.containers[] | select(.name=="noetl-server") | .env[]?
           | select(.name | startswith("NOETL_EHDB_MIRROR_REPAIR")) | "\(.name)=\(.value)"'

# 3. Is the repair closing what it finds? repaired = closing (in aggregate:
#    correlation, not proof for one execution; use step 9 for that); partial /
#    authoritative_read_failed = not closing; already_complete = nothing
#    missing; unmirrorable = currently known oversize (excluded); not_comparable = the
#    comparator could not compare the execution at all (adds 0 to the gap
#    counters, so a rising not_comparable is another way detections read 0).
#    This counter is labeled only by outcome, with NO execution_id label: an
#    aggregate over every candidate. noetl_ehdb_mirror_repair_pending is the
#    number of hints waiting for the next pass.
kubectl --context "$CTX" -n "$NS" exec statefulset/noetl-server-rust-embedded -c noetl-server -- \
  wget -qO- 127.0.0.1:8082/metrics \
  | grep -E '^noetl_ehdb_mirror_repair_(total|pending)'

# 4. Unverified vs dropped vs recovered, and the per-attempt refusals behind
#    them. (recovered is expected to dip when #664 rolls; see EhdbMirrorUnverified.)
kubectl --context "$CTX" -n "$NS" exec statefulset/noetl-server-rust-embedded -c noetl-server -- \
  wget -qO- 127.0.0.1:8082/metrics \
  | grep -E 'noetl_ehdb_eventlog_mirror_(total|attempt_total)\{outcome="(unverified|dropped|recovered|append_refused|degraded|mirrored)"'

# 5. Which executions? Every unverified end logs one WARN ("negative 2xx
#    receipt", target noetl_server::ehdb_eventlog_mirror) with execution_id,
#    events, attempts, resend, repair_hinted, event_ids and detail (the
#    receipt's reason; step 5c).
#    resend=true  repair_hinted=false  ⇒ a re-send from a repair the SWEEP ran
#    resend=true  repair_hinted=true   ⇒ a re-send from an operator repair
#    resend=false                      ⇒ a live delivery
#    The server logs through tracing's default fmt layer, which may colour
#    field names with ANSI escapes (`\e[3mexecution_id\e[0m\e[2m=\e[0m…`), so
#    a plain `grep 'execution_id=…'` can match nothing. The sed strips them
#    first; it is harmless when the log is not coloured.
# 5a. All unverified ends, by execution:
kubectl --context "$CTX" -n "$NS" logs statefulset/noetl-server-rust-embedded -c noetl-server --since=1h \
  | sed 's/\x1b\[[0-9;]*m//g' \
  | grep 'negative 2xx receipt' | grep -o 'execution_id=[0-9]*' | sort | uniq -c | sort -rn | head
# 5b. Sweep re-sends only, with timestamps: the same id roughly every 120 s ⇒
#     the sweep selects it every pass and its re-send is refused every time.
kubectl --context "$CTX" -n "$NS" logs statefulset/noetl-server-rust-embedded -c noetl-server --since=1h --timestamps \
  | sed 's/\x1b\[[0-9;]*m//g' \
  | grep 'negative 2xx receipt' | grep 'resend=true' | grep 'repair_hinted=false' \
  | awk '{ if (match($0, /execution_id=[0-9]+/)) { id = substr($0, RSTART, RLENGTH); n[id]++;
           if (!(id in f)) f[id] = $1; l[id] = $1 } }
         END { for (i in n) print n[i], i, "first=" f[i], "last=" l[i] }' | sort -rn | head
#     (~30 hits spread over the hour for one id = selected and refused every pass.)
# 5c. Which kind of negative receipt, for one id? append_refused ⇒ the
#     leak-vs-shedding test under "One execution_id repeating"; short_count /
#     over_count / invalid_count / outcome_not_ok ⇒ a degraded receipt (same
#     section). Drop the last grep to read the full detail (receipt text).
EXEC_ID=${EXEC_ID:?set EXEC_ID to an execution id from step 5a or 5b}
kubectl --context "$CTX" -n "$NS" logs statefulset/noetl-server-rust-embedded -c noetl-server --since=1h \
  | sed 's/\x1b\[[0-9;]*m//g' \
  | grep 'negative 2xx receipt' | grep "execution_id=$EXEC_ID " \
  | grep -o 'negative receipt ([a-z_]*)' | sort | uniq -c

# 6. Is the writer shedding? (the #651 cause). "tier service busy" is the
#    REPLY the writer sends to a shed request, not a log line, so grep its
#    metric instead. shed_busy = no in-flight permit within the shed deadline;
#    shed_waiters_full = the waiter queue itself was full. These two series are
#    NOT pinned at 0: absent means "never shed since the writer started".
#    Same read: noetl_ehdb_tier_dedup_hits_total{tier="eventlog"} counts
#    appends the tier store refused because their event_id was already
#    claimed in its recent-event-id window. It is WRITER-WIDE (no
#    execution_id label) and every ordinary redelivery bumps it too, so on its
#    own it says nothing about one execution: compare its RATE (two reads a
#    few minutes apart) with the step 5b re-send timestamps. See "One
#    execution_id repeating" below for the rule.
#    tier_service.append outcome error|invalid (pinned at 0) is NOT proof of
#    a leak: a leaked claim needs an append that failed AFTER its id was
#    claimed, and invalid (empty id/payload) and some errors (ensure_dir)
#    happen BEFORE the claim. 0 since the writer started makes a leak less
#    likely; a non-zero value proves nothing about one execution. A rising
#    value also trips the P1 "tier-store appends are failing" policy.
kubectl --context "$CTX" -n "$NS" exec noetl-cmdbus-writer-0 -c noetl-worker -- \
  wget -qO- 127.0.0.1:9090/metrics \
  | grep -E '^noetl_ehdb_dataplane_ops_total\{operation="tier_service\.(conn",outcome="(shed_busy|shed_waiters_full|accepted)|append",outcome="(error|invalid))"|^noetl_ehdb_tier_dedup_hits_total\{tier="eventlog"\}'

# 7. What in-flight limit is the writer actually running with?
kubectl --context "$CTX" -n "$NS" logs noetl-cmdbus-writer-0 -c noetl-worker \
  | sed 's/\x1b\[[0-9;]*m//g' \
  | grep -E 'NOETL_EHDB_TIER_MAX_INFLIGHT exceeds what this runtime can absorb|work bounded AFTER accept' | tail -2

# 8. Is a given execution still in the sweep's SCAN range? (a read-only
#    SELECT; the same filter the sweep's own scan uses every pass, without
#    the LIMIT.) Each pass takes up to max_per_pass ids (step 2; default 25):
#    hints FIRST, then the scan fills the remaining max_per_pass − (hints
#    drained that pass) slots with the highest ids. So the execution is
#    outside the scan once `ahead` >= max_per_pass − hints, which can be well
#    under 25 when hints are queued (noetl_ehdb_mirror_repair_pending, step 3,
#    is the waiting-hint count). 0 rows of its own in the window
#    (`in_window` = f) ⇒ it has aged out of the scan.
#    ⚠ Out of the scan is NOT "no longer re-examined": a hinted execution is
#    drained ahead of the scan whatever its `ahead`. Before concluding that
#    gap counts, unverified re-sends and alerts for it have stopped, also show
#    that nothing is hinting it: no step-5 lines for it other than sweep
#    re-sends (resend=false or repair_hinted=true lines hint), no operator
#    repair of it, and no `dropped` delivery in the window (that hints too);
#    a step-5b id that keeps reappearing is still being examined.
EXEC_ID=${EXEC_ID:?set EXEC_ID to an execution id from step 5}
# Same pod selector as noetl-server-rust-cutover.md; check PGPOD is non-empty.
PGPOD=$(kubectl --context "$CTX" -n postgres get pod -l app=postgres -o jsonpath='{.items[0].metadata.name}')
kubectl --context "$CTX" -n postgres exec "$PGPOD" -- psql -U noetl -d noetl -c "
  SELECT count(DISTINCT execution_id) FILTER (WHERE execution_id > $EXEC_ID) AS ahead,
         bool_or(execution_id = $EXEC_ID)                                  AS in_window,
         count(DISTINCT execution_id)                                      AS distinct_in_window
  FROM noetl.event
  WHERE created_at > now() - interval '180 minutes';"

# 9. Did ONE execution's gap close? The per-execution check is the event-log
#    cross-store comparison GET /api/ehdb/parity/executions/{id} (present on
#    noetl/server main and in the prod v4.9.0 build). It is read-only and
#    records no metrics (ParityRecording::Inspect; the reply carries
#    "metrics_recorded": false), so it does not move the divergence counters
#    the alerts read. It answers 501 unless NOETL_EHDB_CROSSSTORE_PARITY_ENABLED
#    is true (it is, on the prod StatefulSet); a 500 means the comparator's own
#    controls failed and the answer is not evidence. Events younger than the
#    lag tolerance can still read as not yet mirrored.
EXEC_ID=${EXEC_ID:?set EXEC_ID to an execution id from step 5}
kubectl --context "$CTX" -n "$NS" exec statefulset/noetl-server-rust-embedded -c noetl-server -- \
  wget -qO- "127.0.0.1:8082/api/ehdb/parity/executions/$EXEC_ID"
```

**What the logs can and cannot show per execution.** Only `unverified` ends
are logged per execution (step 5). The repair **outcome** (`partial`,
`repaired`, …) is **not**: `sweep_once` records only the aggregate
`noetl_ehdb_mirror_repair_total{outcome}` counter (labeled only by `outcome`,
with no `execution_id` label) and drops the repair's
per-execution result, and its only log line (`mirror repair sweep closed tier
gaps`, with `examined` / `repaired` counts) appears only on passes that
repaired something. So "this execution ended `partial`" **cannot be read
directly** today. What you can establish:

- **Per execution:** step 5b. One id repeating as a sweep re-send
  (`resend=true repair_hinted=false`) at about the sweep interval means the
  sweep keeps selecting it, and its re-send keeps getting a negative receipt.
- **Only by timing, in aggregate:** whether `partial` (step 3) rises at the
  same cadence. Two reads of step 3 about 10 min apart, compared with the 5b
  timestamps over the same 10 min. That is a temporal correlation, not proof
  that the repeating id is the one ending `partial`.
- **Closure, per execution:** step 9 (read-only cross-store comparison). It
  shows whether that execution's tier copy now matches `noetl.event`, which
  the aggregate `repaired` count cannot.

A per-execution log line for sweep repairs that do not end `repaired` would
make this direct. That is a possible **noetl/server follow-up** (not filed by
this PR).

Many distinct ids in step 5a with `repaired` rising in step 3, lining up with
fan-out bursts, is the emit path losing events under load (see the next
section).

⚠ **One `execution_id` repeating as a sweep re-send that ends `unverified`
(step 5b), with aggregate `partial` rising at the same cadence.** The re-send
keeps getting a negative receipt. **First read which kind** (step 5c): every
`negative 2xx receipt` WARN carries `detail=status <code> with a negative
receipt (<reason>): <first 400 chars of the receipt>`, and `<reason>` is
`append_refused` or one of the degraded-receipt reasons `short_count`,
`over_count`, `invalid_count`, `outcome_not_ok` (#664 `classify_ack`).

**Degraded receipt** (`short_count`, `over_count`, `invalid_count` or
`outcome_not_ok`). The relay answered 2xx with an `appended` count that does
not match what was sent, or an `outcome` other than `"ok"`. That is not the
writer's shed reply, so the leak-vs-shedding test below does **not** apply and
proves nothing here. Read the receipt text in `detail` (its
`tier_query_source` says whether the append went through the tier service or
the worker's pod-local store), read
`noetl_ehdb_eventlog_mirror_attempt_total{outcome="degraded"}` (step 4), and
report the execution id with the 5c lines on a noetl/worker issue (the relay's
receipt). Do **not** change `NOETL_EHDB_TIER_MAX_INFLIGHT` or any other
capacity setting on this evidence.

**`append_refused`** ⇒ **ambiguous.** The server-side evidence (5b plus
`partial`) looks the same for two different causes:

- **A leaked dedupe claim (can only be suspected today).** The worker tier store's recent-event-id dedupe
  claims an id *before* the store append and does not release it when the
  append fails (a noetl/worker follow-up listed in #664). A store append that
  fails *after* the id is claimed (a tier-store/driver error, not a shed:
  shed requests are rejected before they reach the store, so they never claim
  an id) leaves the id claimed, and every repair re-send of it is then
  dropped as a dedupe hit and reads as refused.
- **Repeated capacity shedding.** The writer sheds the re-send itself, on
  every pass, because the tier service is saturated.

Whatever the reason, that one execution adds to `unverified` and both gap
counters on every pass that selects it (until it is displaced or ages out;
step 8). For `append_refused`, **tell the two causes apart only by correlating the writer's counters (step 6) with the
5b re-send timestamps** (two step-6 reads a few minutes apart, covering
several re-sends):

- `noetl_ehdb_tier_dedup_hits_total{tier="eventlog"}` rising at the sweep
  cadence (in step with the 5b timestamps) while `shed_busy` /
  `shed_waiters_full` stay flat (or absent) ⇒ **suspected leak, undecided.**
  No current signal proves a post-claim append failure: the writer's
  `tier_service.append` `error`/`invalid` count also includes failures that
  happen before the id is claimed (`invalid` always; some `error`s such as
  `ensure_dir`), and it has no `execution_id`. Never record this as a
  confirmed leaked dedupe claim. Do **not** raise
  `NOETL_EHDB_TIER_MAX_INFLIGHT` for it. Report the execution id on the
  noetl/worker follow-up as a suspected leak, along with the 5b lines (which
  list the `event_ids`); a per-id post-claim failure log upstream would be
  needed to decide it.
- `shed_busy` / `shed_waiters_full` rising at the same times ⇒ **capacity**.
  Feed it into the `NOETL_EHDB_TIER_MAX_INFLIGHT` review below; any capacity
  change still needs the owner's OK.
- Neither moves in step, or both do: undecided. Collect more 5b intervals
  before concluding; do not change anything on this evidence.

The dedup counter is writer-wide and ordinary redeliveries bump it too, so a
steady background rate is not evidence of a leak; only a rise that tracks the
5b re-sends is.

Any remediation (sweep settings, retry settings, writer settings, a server or
writer roll) is a prod change and needs the owner's OK.

## Review `NOETL_EHDB_TIER_MAX_INFLIGHT` on the writer

**This PR does not change it.** This section is the review #427 asks for, to be
done against real numbers once #664 is live.

- **Where it is set.** It is a worker tier-service setting, configured by ops,
  not a server setting. The prod writer manifest
  [`ci/manifests/noetl/cmdbus-writer-statefulset-prod.yaml`](../ci/manifests/noetl/cmdbus-writer-statefulset-prod.yaml)
  sets `NOETL_EHDB_TIER_MAX_INFLIGHT: '4'`.
- **⚠ The effective value is most likely 1, not 4.** The worker clamps the
  requested value to `available_parallelism() − 1`, minimum 1
  (`runtime_headroom_cap()` in noetl/worker `src/ehdb/tier_service.rs`; added
  after the 2026-09-23 writer stall, noetl/ai-meta#351). `available_parallelism()`
  honours the cgroup CPU quota, and the writer's CPU limit is `'2'` in the same
  manifest, so the cap is 2 − 1 = **1**. When the clamp applies, the writer logs
  a WARN at startup: `EHDB tier: NOETL_EHDB_TIER_MAX_INFLIGHT exceeds what this
  runtime can absorb; clamping …` with fields `requested` and `clamped_to`. The
  tier-service startup INFO line (`EHDB tier service: work bounded AFTER accept
  …`) carries the value in force as `max_inflight`. Triage step 7 greps both.
  This is not verified against the live pod here, and the lines are only there
  if the startup logs are still retained. **Raising the manifest value alone
  changes nothing while the CPU limit is 2.** A real increase also needs a
  higher writer CPU limit, which is a capacity decision (see
  [noetl-prod-capacity-zone-f-restart.md](noetl-prod-capacity-zone-f-restart.md)).
- **The fan-out burst tradeoff, starting from 1.** At an effective limit of 1,
  one slow tier operation (a large read, for example) blocks every append behind
  it until the shed deadline, and then they are shed. The clamp's own source
  notes this head-of-line cost: it buys runtime headroom, not tier availability.
  Going to 2 or more (CPU limit ≥ 3) means fewer "tier service busy" sheds during
  fan-out bursts, so fewer #651 gaps and fewer `unverified` ends. It also means
  more concurrent load on the tier store (one writer, one PVC), which raises
  append latency for every execution, not only the bursting one, and it gives
  back the CPU headroom the clamp exists to keep.
- **The retry-load risk after #664.** Before #664 a shed refusal was an instant
  `200`. After it, a refused live delivery is retried up to the inline retry
  budget (about 63 s of backoff) while the tier stays saturated, and the
  backoff has **no jitter**. So a saturated tier now sees synchronized retry
  waves on top of the burst. Prod is inline (`NOETL_EHDB_EVENTLOG_MIRROR_ASYNC=false`),
  so that retry runs **on the event-write path itself**, and event writes wait
  on it. Right after #664 rolls, watch
  `noetl_ehdb_eventlog_mirror_attempt_total{outcome="append_refused"}`,
  `noetl_ehdb_eventlog_mirror_total{outcome=~"dropped|unverified|recovered"}`,
  the writer's shed counters (Triage step 6) and event-write latency. The queue
  policies ("queue full, falling back to inline", "queue STALLED") and the
  async mirror-lag series stay silent while ASYNC is off, so they are not part
  of this watch list. If ASYNC is re-enabled, the first refusal goes to a retry
  lane instead, and the retry cost moves off the write path.
  Jitter or a lower cap on `append_refused` retries is an open owner decision
  on noetl/server, not an ops knob.
- **It is a capacity knob, not the #651 fix.** #664 fixes #651 by reading the
  receipt and counting the gaps. Raising the limit only makes refusals rarer.
  The honest-refusal fix on the worker relay is a separate noetl/worker
  follow-up.
- **Changing it is a prod deploy.** It rolls `noetl-cmdbus-writer-0` (see
  [noetl-prod-capacity-zone-f-restart.md](noetl-prod-capacity-zone-f-restart.md)
  for the safe restart procedure) and needs **the owner's OK**.

What to collect for the review: the effective limit (Triage step 7), the
sweep-gap and `unverified` rates (above) around fan-out bursts, the writer's
`shed_busy` / `shed_waiters_full` counts (Triage step 6), and the
`append_refused` attempt rate. Exclude executions classified as a degraded
receipt, and keep suspected-leak executions separate, by the rules under
Triage, "One execution_id repeating". Only if gaps line up with shedding at the effective limit is a
higher limit (and the CPU that has to come with it) worth proposing.

## Gating and promotion

The policies are **gated** on:

1. noetl/server#664 **merged**, and a server build carrying it **running in
   prod** (check 1 in [Triage](#first-triage-read-only) shows the series);
2. thresholds **re-set from a baseline**. Read the three `increase(...[30m])`
   expressions over at least a week of normal prod load, including a fan-out
   burst, and set each threshold above the normal level. Run each staged
   policy's full `query` read-only in Metrics Explorer (PromQL) at least once
   too: that is the only check that it parses, since the checker does not
   parse PromQL. Over the same week,
   also baseline **sweep coverage**: how many distinct executions have events
   in a 180-minute window, at quiet times and during a fan-out burst (a
   read-only SELECT, the same filter as the sweep's scan; pod selector as in
   Triage step 8):
   ```bash
   kubectl --context "$CTX" -n postgres exec "$PGPOD" -- psql -U noetl -d noetl -c "
     SELECT count(DISTINCT execution_id) AS distinct_executions_180m
     FROM noetl.event WHERE created_at > now() - interval '180 minutes';"
   ```
   If that is routinely well above `max_per_pass`
   (`NOETL_EHDB_MIRROR_REPAIR_MAX_PER_PASS`, default 25), the scan re-examines
   only the newest slice of the window. A stuck gap then usually leaves the
   candidate list within a few passes, the per-pass arithmetic above does not
   apply, and the gap policies cannot be relied on to persist for a stuck gap
   (see
   [Sweep coverage](#-sweep-coverage-a-stuck-gap-is-not-necessarily-seen-every-pass)).
   Record the number with the thresholds. Low coverage argues for the
   noetl/server follow-up, not for lower thresholds.

Promotion, in order:

1. Validate the staged file with the **merged-copy check**, from the repo
   root, any time the staged file or `alertpolicies.json` changes, not only at
   promotion. The script and what it does and does not prove (no PromQL
   parsing; do not run the checker on the staged file directly) live in one
   place:
   [ci/monitoring/README.md, "Merged-copy check"](../ci/monitoring/README.md#merged-copy-check).
   It stays a manual step in this PR; this PR does not change
   `.github/workflows`.
2. In a follow-up PR: move the three policies, unchanged in shape, into the
   `policies` list of `ci/monitoring/alertpolicies.json`. Set the baselined
   thresholds, remove the STAGED / PROVISIONAL wording from their
   documentation, and delete the staged file (or leave it empty with a pointer).
   ⚠ The promoted policies **cannot detect a server rollback** to a pre-#664
   build: the series disappear, and a policy on an absent series stays silent
   (see [Absent is not zero](#-absent-is-not-zero)). After any server rollback,
   re-run Triage check 1. A companion policy on
   `absent(noetl_ehdb_mirror_repair_gaps_detected_total)` would cover this;
   whether to add one is an **owner decision** and is not part of #427.
3. `bash ci/monitoring/check-alertpolicies.sh` on the merged file.
4. Apply **only with the owner's OK**, dry run first:
   ```bash
   ./ci/monitoring/apply-alertpolicies.sh --dry-run --only 'NoETL EHDB: (mirror repair sweep|event-log mirror deliveries)'
   ./ci/monitoring/apply-alertpolicies.sh --only 'NoETL EHDB: (mirror repair sweep|event-log mirror deliveries)'
   ```
   Even `--dry-run` reads the prod project. The apply creates the policies
   `enabled: true` and attached to the paging channel.
