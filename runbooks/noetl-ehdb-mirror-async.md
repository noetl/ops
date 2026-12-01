# Runbook — async event-log mirror (noetl/ai-meta#155 Option 3)

The alerts that page are the Cloud Monitoring policies in
[`ci/monitoring/alertpolicies.json`](../ci/monitoring/alertpolicies.json)
(prod). Their twins in `ci/manifests/noetl/gmp/rules-ehdb-mirror-lag.yaml` are
inert on prod (no Alertmanager receiver, see `ci/monitoring/README.md`), and
`ci/manifests/noetl/vmrule-ehdb-mirror-lag.yaml` is kind. All of them point here.

> **Which object is the server (noetl/ehdb#444, ops#403).** In prod the server
> is the **StatefulSet `noetl-server-rust-embedded`** (pod
> `noetl-server-rust-embedded-0`, container `noetl-server`). This runbook used
> to say `deployment/noetl-server`, which is a dev manifest (`ci/manifests/dev`),
> not prod, and `deploy/noetl-server-rust` is pinned to `replicas: 0`, so
> `set env` on it is a silent no-op and `exec` into it fails. Every command
> below targets the StatefulSet. Note that `set env` on a StatefulSet rolls
> its pod. Check with
> `kubectl -n noetl get sts,deploy | grep noetl-server` before acting.

## The one-line revert

```bash
kubectl -n noetl set env statefulset/noetl-server-rust-embedded NOETL_EHDB_EVENTLOG_MIRROR_ASYNC=false
```

That restores the inline mirror. It costs ~8.4 s per Muno planner turn and it
is always safe: the inline mirror is what prod ran before this change, and the
queue drains on shutdown so the roll loses nothing.

**Optionally set the tolerance back to 0** once the async mirror is off — a
window with no async mirror behind it is a blind spot with no benefit. It is not
required for correctness (the window only matters while the queue is armed), and
the noetl/ehdb#444 stopgap on 2026-11-30 deliberately left it at 30 to change one
variable at a time:

```bash
kubectl -n noetl set env statefulset/noetl-server-rust-embedded NOETL_EHDB_CROSSSTORE_PARITY_LAG_TOLERANCE_SECS=0
```

## What this changed, in one paragraph

The server mirrors every authoritative event into the EHDB event-log tier, and
that tier serves `primary`. The mirror used to run inline on the event-write
path, so an event was in the tier before `emit_events` returned. It now goes
through a bounded in-process queue with a single drain task. The event write no
longer waits for the tier.

The consequence is that the cross-store parity comparator — the thing that
**demotes** the tier when it disagrees with `noetl.event` — can now sample an
execution whose newest events are still queued. Without a recency bound it would
call that `missing_event` and demote a healthy tier. So the comparator gained a
lag tolerance window, and these alerts are what verify the mirror stays inside
it. Nothing in the code can check that; it is a claim about wall-clock time in
production.

## The knobs

| variable | default | what it does |
| :-- | :-- | :-- |
| `NOETL_EHDB_EVENTLOG_MIRROR_ASYNC` | `false` | Arms the queue. Off ⇒ inline mirror, byte-identical to before. |
| `NOETL_EHDB_CROSSSTORE_PARITY_LAG_TOLERANCE_SECS` | `0` | The comparator's window. **Must be > 0 whenever the async flag is on**, and should be set just above the observed `noetl:ehdb_mirror_lag_p99`. |
| `NOETL_EHDB_EVENTLOG_MIRROR_QUEUE_CAPACITY` | `512` | Queue depth in batches. |
| `NOETL_EHDB_EVENTLOG_MIRROR_ENQUEUE_TIMEOUT_MS` | `5000` | How long the emit path waits for room before delivering inline. |
| `NOETL_EHDB_EVENTLOG_MIRROR_DRAIN_MAX_BATCHES` | `64` | Batches coalesced per drain pass. |
| `NOETL_EHDB_EVENTLOG_MIRROR_FLUSH_TIMEOUT_MS` | `10000` | Shutdown flush deadline. |
| `NOETL_EHDB_EVENTLOG_MIRROR_RETRY_LANES` | `4` | (noetl/server, ehdb#444) Executions whose batch may retry off the drain at once. `0` = old in-place retries. |

## The two settings that must agree

`..._MIRROR_ASYNC=true` with `..._LAG_TOLERANCE_SECS=0` is the dangerous
combination: the mirror is queued and the comparator has no window, so it will
demote the tier on its own liveness. Check both together:

```bash
kubectl -n noetl get statefulset noetl-server-rust-embedded -o json \
  | jq -r '.spec.template.spec.containers[] | select(.name=="noetl-server") | .env[]
           | select(.name|test("MIRROR_ASYNC|LAG_TOLERANCE"))
           | "\(.name)=\(.value)"'
```

The server publishes the window it actually loaded, which is the number to
trust over the manifest (`representation-drift.md` — read the original, not the
copy):

```bash
kubectl -n noetl exec statefulset/noetl-server-rust-embedded -c noetl-server -- \
  wget -qO- 127.0.0.1:8082/metrics \
  | grep -E 'mirror_async_enabled|parity_lag_tolerance_seconds'
```

## Alerts

### EhdbMirrorLagExceedsParityWindow

Cloud Monitoring policy: **"NoETL EHDB: mirror lag exceeds the parity tolerance
window"** — WARNING / P4, fires after **30 min** sustained, **no resolve mail**
(noetl/ops#401). It is a leading indicator, not the page: if lag really costs
data integrity, the DEMOTED (P1) and divergence (P2) policies fire on their own.

The measured p99 enqueue→durable lag has passed the window the comparator was
told to allow. Events are aging out of the window while still queued, so they
will be reported as `missing_event` and the serve policy will demote a tier that
is healthy.

> ⚠ **Histogram buckets (shipped in noetl-server v3.165.5, noetl/ehdb#444).**
> The lag histogram is defined in the server binary, not in this repo. Through
> v3.165.2 the highest finite bucket was `le="60"` (0.005 … 10, 30, 60, +Inf),
> so `histogram_quantile` capped at 60 and any lag above a minute read as
> exactly 60 — which is why, over 2026-11-17..30, prod p99 sat at that cap most
> of the time and the lag policy flapped around the 30 s tolerance. v3.165.5
> added `120`, `300`, and `600`; the top finite bucket is now `le="600"`, so a
> reading of 600 means saturated, and values between 60 s and 600 s are now
> distinguishable. The alert threshold is still the published tolerance gauge
> (30 s), not a hardcoded 60. The 30-minute settle and opened-only
> notifications stay, because the historical flap was around the 30 s window,
> not the old cap itself.

1. Check whether the queue is backed up or the tier is slow:
   ```bash
   kubectl -n noetl exec statefulset/noetl-server-rust-embedded -c noetl-server -- wget -qO- 127.0.0.1:8082/metrics \
     | grep -E 'mirror_pending_events|mirror_queue_depth|mirror_queue_total'
   ```
2. If `pending_events` is high → the tier service is slow. Look at the writer
   (`noetl-eventbus-writer-0`) and at
   `noetl_ehdb_eventlog_mirror_total{outcome="unavailable"}`.
3. If `pending_events` is ~0 but lag is high → individual appends are slow, not
   the queue. That is the tier, not this change.
4. **Do not widen the window as the first move.** A wider window is a longer
   period during which a genuinely lost event is invisible. Fix the mirror, or
   revert to inline.

#### One retrying batch can hold the whole queue (noetl/ehdb#444)

Prod, 2026-11-28 → 11-30: a single event whose mirrored record was 1,259,070
bytes — over the event-log writer's 1 MiB request-frame cap — could never be
accepted. Each attempt came back as a worker 502, which the server classifies
as retryable, so every pass spent 8 attempts (~63 s of backoff) on it, dropped
it, hinted the repair sweep, and the sweep re-sent it through this same queue
two minutes later. With `..._DRAIN_CONCURRENCY=1` every other execution waited
behind it: lag p99 > 60 s, healthy executions scored `missing_event`, and on
the worker every attempt counted as `unavailable` and flipped reachability,
which held the DEMOTED policy (`EhdbTierDemoted`) open for those two days.

Signature:

```bash
kubectl -n noetl logs statefulset/noetl-server-rust-embedded -c noetl-server --since=1h \
  | grep -E 'DROPPED|REFUSED' | grep -o 'execution_id=[0-9]*' | sort | uniq -c
kubectl -n noetl logs deploy/noetl-worker-system-pool --since=1h \
  | grep -c 'refusing to write'
```

One execution id repeating every ~2 min is this loop. Mitigations, least
invasive first: `NOETL_EHDB_MIRROR_REPAIR_SWEEP=false` (stops the re-sends),
or the one-line revert above (takes the retries off the queue). A server roll
also clears the sweep's in-memory hint set, which by itself breaks the loop for
an execution older than the sweep's lookback — which is why the 2026-11-30
stopgap stopped the drops immediately. The code fixes (worker 6.19.2: over-cap
is a terminal 413 `refused_oversize`, not an outage, and the serve state is
`append_refused`; server v3.165.5: `oversize` is terminal and never re-sent by
the repair, retries move to per-execution lanes, the comparator holds back
in-flight events) shipped on 2026-11-30 and are tracked on noetl/ehdb#444.

Cloud Monitoring policy: **"NoETL EHDB: event-log appends refused as oversize
or rejected"** — ERROR / P2. It watches the worker per-append result
`noetl_ehdb_eventlog_ops_total{operation="mirror",outcome="rejected"}` (the
metric for a `refused_oversize` / empty-payload refusal) and the server
counter `noetl_ehdb_eventlog_mirror_total{outcome="oversize"}`. The worker
serve state `append_refused` is a JSON/`serve_state` label, not an
`ops_total` outcome, so it is not queried directly; over-cap cases surface as
`rejected`, and shed/transport cases still surface as `unavailable` on
DEMOTED. These results stay out of the DEMOTED (P1) failure ratio on purpose.

### EhdbMirrorQueueStalled

Events are queued and nothing has drained for 10m.

A stalled queue publishes **no** lag observations, so the lag histogram looks
healthy — this is why the alert watches the pending gauge instead. Check the
relay:

```bash
kubectl -n noetl logs statefulset/noetl-server-rust-embedded -c noetl-server --tail=200 \
  | grep -E 'event-log tier mirror relay failed|mirror queue'
```

If the drain task itself is gone (the log line `async mirror queue closed; drain
task exiting` with no restart), restart the server — the queue is per-process
and re-arms at startup.

### EhdbMirrorInlineFallback

The queue stayed full past the enqueue timeout, so batches are being delivered
on the event-write path.

Nothing is lost. Two consequences: the latency this change removed is back, and
this is the one path that can deliver **out of order** relative to batches still
queued for the same execution — which reports as an `order` divergence and
demotes the tier. Raise `..._QUEUE_CAPACITY`, or find out why the tier is slow.

### EhdbMirrorShutdownAbandoned

A server exited with events still queued and the flush deadline passed.

Those events are permanently absent from the tier — nothing retries a mirror.
**They will produce a `missing_event` divergence later.** Record this against
the restart so that divergence is not investigated as tier corruption. If it
recurs on ordinary rolls, raise `..._FLUSH_TIMEOUT_MS`.

### EhdbParityComparesNothing

More than half of parity samples returned `pending_mirror` — every event in them
was inside the window, so no comparison happened.

This is the anti-vacuity check on the window itself. A clean
`divergence_total == 0` under this condition is evidence of nothing: a tolerance
that forgives everything is indistinguishable from a comparator that was
deleted. Narrow `..._LAG_TOLERANCE_SECS` toward the observed
`noetl:ehdb_mirror_lag_p99`, or lengthen
`NOETL_EHDB_CROSSSTORE_PARITY_SETTLE_SECS` so sampled executions have outlived
the window.

### EhdbParityControlFailed

An in-binary parity control returned `unexpected`.

The controls drive synthetic fixtures through the same comparator the live path
uses. A failure voids every verdict it has published, including every
`divergence_total == 0`.

```bash
kubectl -n noetl exec statefulset/noetl-server-rust-embedded -c noetl-server -- \
  wget -qO- 127.0.0.1:8082/api/ehdb/parity/self-test | jq '.controls[] | select(.expected == false)'
```

If the failing control is **`lag_beyond_window`**, the tolerance is swallowing a
real divergence. Set `..._LAG_TOLERANCE_SECS=0` immediately; the comparator is
the tier's only protection and it is currently not providing it.

## Who gets paged, and a routing recommendation

~~Prod has zero notificationChannels~~ — **stale, and wrong since 2026-08-19.**
Every policy in `ci/monitoring/alertpolicies.json` is attached to email channel
`8780236184765331124` (`shastaratech@gmail.com`), and delivery was verified
(see `ci/monitoring/README.md`; ai-meta#238 described the state before that).
Checked live 2026-11-30: 26 policies, every one with exactly that channel.

The problem now is the opposite: **one personal inbox gets everything**, with no
severity and no grouping. Nov 16–29 that was 291 mails, 186 of them from the
flapping mirror-lag policy (noetl/ops#401). Fixed in the policies: severities
(P1 CRITICAL … P4 WARNING, `severity` + `userLabels.priority`), a 30-min settle
and opened-only notifications on mirror lag, and `cluster`/`namespace`/`pod` labels
instead of `__missing__`.

**Recommended next (not done, needs the owner's call and a credential):**

1. **Route by severity.** CRITICAL/P1 → a paging channel (PagerDuty, or a
   Slack channel with mobile push); ERROR/WARNING → a Slack channel or a
   shared/group inbox (e.g. a Google Group), not a personal Gmail. Cloud
   Monitoring supports one channel list per policy, so this is a second channel
   id in `alertpolicies.json` keyed by severity in `apply-alertpolicies.sh`.
2. **Re-run the delivery test** in `ci/monitoring/README.md` for any new
   channel — attachment is not delivery.
3. If volume is still high, set `alertStrategy.notificationChannelStrategy`
   (renotify interval) or move P3/P4 to a digest, rather than raising
   thresholds.
4. The GMP `Rules` path stays inert until an Alertmanager receiver exists;
   grouping (`group_by`, `group_wait`) would be available there.
