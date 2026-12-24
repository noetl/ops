# Cloud Monitoring alerting, as code

**[noetl/ai-meta#238](https://github.com/noetl/ai-meta/issues/238).**

## Which path actually pages

Prod has **two** alerting paths and only one of them delivers. This matters more
than any individual rule, because the inert one looks exactly like the working
one from inside a repository.

| path | object | state |
| :-- | :-- | :-- |
| **Cloud Monitoring alert policies** → notification channels | `ci/monitoring/alertpolicies.json` | **WORKING.** Every policy is attached to a channel and pages. |
| GMP `Rules` → managed Alertmanager | `ci/manifests/noetl/gmp/rules-*.yaml` | **INERT.** See below. |

The GMP `OperatorConfig` in `gmp-public` references
`configSecret: {name: alertmanager, key: alertmanager.yaml}` — and **namespace
`gmp-public` contains no secrets at all**. Five `Rules` objects are applied in
namespace `noetl` and evaluate happily; their alerts have nowhere to go.

So the `rules-*.yaml` files are **documentation and kind-parity, not a
production paging surface**. Anything that must reach a human belongs in
`alertpolicies.json` until an Alertmanager receiver exists — and configuring one
needs an SMTP, Slack or PagerDuty credential that has not been provisioned.

## Why this file exists at all

Before it, prod's alerting was **entirely undeclared**: eight alert policies and
two notification channels lived only in the running project, in no repository.
A project rebuild would have lost every one of them, silently. That is the same
shape as [#267](https://github.com/noetl/ai-meta/issues/267), where the
deployment manifests omit 84 live env vars — infrastructure that exists but is
described nowhere.

The eight were exported from the live project on 2026-08-19 and are now
declared alongside six new ones for the async event-log mirror
([#155](https://github.com/noetl/ai-meta/issues/155)).

⚠ **The issue's own premise was wrong and is worth not re-inheriting.** #238
says "0 GMP rules, 0 alertPolicies, 0 notificationChannels". At the time of
writing this, prod had 5 Rules objects, 8 alert policies and 2 channels, and the
server *was* being scraped. The real defect was narrower and one layer down: the
policies were undeclared, and the GMP path had no receiver.

## Applying

```bash
./ci/monitoring/apply-alertpolicies.sh --dry-run                 # field-level live-vs-repo diff; ONE GET, no writes
./ci/monitoring/apply-alertpolicies.sh --dry-run --only 'mirror lag'
./ci/monitoring/apply-alertpolicies.sh --only 'mirror lag'       # apply one policy (regex on displayName)
./ci/monitoring/apply-alertpolicies.sh                           # apply everything
./ci/monitoring/check-alertpolicies.sh --live                    # read-only drift report
```

**The repo is the source of truth** (noetl/ops#401). Every managed field —
PromQL query, `duration`, `evaluationInterval`, documentation, channels,
`severity`, `userLabels.priority`, `alertStrategy.notificationPrompts` — is
overwritten from the JSON, so a console edit is reverted by the next apply.
Run `--dry-run` first: it prints exactly which fields differ.

Idempotent — matches on `displayName`, skips policies that are already identical,
PATCHes what differs, POSTs what does not exist.

### Per-policy keys beyond the PromQL condition (noetl/ops#401)

| key | values | meaning |
| :-- | :-- | :-- |
| `severity` | `CRITICAL` / `ERROR` / `WARNING` | Cloud Monitoring severity, shown in the mail subject and incident list |
| `priority` | `p1` … `p4` | applied as `userLabels.priority`; the routing key if channels are ever split |
| `notificationPrompts` | `["OPENED"]` or `["OPENED","CLOSED"]` (default) | `["OPENED"]` = no resolve mail |

P1 is reserved for conditions that are both sustained and stop the platform
(tier DEMOTED, writer refusing appends, commands not reaching the bus, gateway
auth disabled, worker pool completing nothing, tier appends failing,
replication stalled). Oversize or rejected event-log appends are P2: the
event does not land, but it is a payload refusal, not a demoted tier (the
labels are `rejected` / server `oversize`, from worker `refused_oversize` and
serve state `append_refused`). Mirror lag is P4 and opened-only. `check-alertpolicies.sh`
fails CI when a policy has no severity or priority.

Queries aggregate `by (cluster, namespace, pod)` when the source is a single
server or writer pod, and `by (cluster, namespace)` when they deliberately sum a
worker fleet. That way incidents carry real labels instead of `__missing__`,
without opening one incident per worker replica.
It **never deletes**: a policy dropped from the JSON stays live and is reported
at the end, because silently removing a paging rule is a worse failure than
leaving a stale one.

⚠ Use `shastaratech@gmail.com`. `kadyapam@gmail.com` owns the **old** project and
produces a confusing permission error here
([#204](https://github.com/noetl/ai-meta/issues/204)).

## Notification channels

| id | type | destination | used by |
| :-- | :-- | :-- | :-- |
| `8780236184765331124` | email | `shastaratech@gmail.com` | every policy in this file |
| `6930211842535753236` | email | `akuksin@gmail.com` | nothing |

**Routing is decided: `shastaratech@gmail.com` only.** The owner settled this on
2026-08-19 — `akuksin@gmail.com` stays registered but wired to nothing.

That is a decision, not an oversight, and it is written here so it is not
re-raised as an open question every time someone notices an unused channel. If
it ever changes, add the channel id to `notificationChannels` in
`alertpolicies.json`, re-apply, **and re-run the delivery test below** — a
newly-added channel has never been proven to deliver, and the API will not tell
you.

### Delivery is VERIFIED, and how it was verified

**Channel `8780236184765331124` genuinely delivers** — confirmed 2026-08-19 by
firing a temporary policy at it and receiving the mail. The test policy was
deleted immediately afterwards (`404 NOT_FOUND` on a direct get); the only
artefact left behind is this paragraph.

That test was necessary, not ceremonial. **`verificationStatus` is absent from
the `notificationChannels.get` response and the field is not selectable**, so
the API cannot tell you whether an email channel is verified — and an unverified
channel accepts configuration, reports `enabled: true`, attaches to policies
happily, and silently fails to deliver. Every readable signal looks identical in
both cases.

So: **attachment is not delivery, and `0 policies without a channel` is not
evidence that anyone will be told.** After any channel change, or when adding a
channel, repeat the test rather than inferring:

```bash
# 1. create a policy whose condition is true now (the parity controls always are)
#    query: sum(increase(noetl_ehdb_crossstore_control_total{result="expected"}[10m])) > 0
#    duration: 0s, attached to the channel under test
# 2. confirm the mail arrives
# 3. DELETE the policy   (curl -X DELETE .../alertPolicies/<id>)
```

Cloud Monitoring does not log incidents to Cloud Logging by default, so the
mailbox is the only signal — there is nothing to grep for.

## Staged policies: `alertpolicies.staged-ops427.json` (not applied)

[`alertpolicies.staged-ops427.json`](alertpolicies.staged-ops427.json) holds
three policies for [noetl/ops#427](https://github.com/noetl/ops/issues/427):
the mirror repair sweep's gap counters
(`noetl_ehdb_mirror_repair_gaps_detected_total`,
`noetl_ehdb_mirror_repair_missing_events_detected_total`) and
`noetl_ehdb_eventlog_mirror_total{outcome="unverified"}`.

**Why a separate file.** Those series only exist once
[noetl/server#664](https://github.com/noetl/server/pull/664) is merged and
running in prod, and the thresholds are provisional until a baseline is
measured there. `apply-alertpolicies.sh` reads **only** `alertpolicies.json`,
so keeping the policies in a separate file is the gate: neither a full apply
nor an `--only` apply can create them.

**Gated on:** #664 merged **and** running in prod, plus thresholds re-set from
a prod baseline. **Promotion:** move the policies, unchanged in shape, into
`alertpolicies.json` in a follow-up PR, run `check-alertpolicies.sh`, and apply
only with the owner's OK.

**Not covered by a policy:** `noetl_ehdb_eventlog_mirror_total{outcome="dropped"}`
has no alert policy of its own, live or staged. A `dropped` delivery hints the
sweep, so it surfaces only indirectly, through the sweep-gap policies. Adding a
`dropped` policy is an owner decision and is not part of #427.

### Merged-copy check

This is the one copy of the script and its explanation; the runbook and the
staged file's `_comment` point here. CI checks only
`alertpolicies.json`, so nothing validates the staged file automatically.
**This stays a manual check on purpose in #427.** That PR does not touch
`.github/workflows`. Whether to add this check as a CI step (lint-class, it
applies nothing) is left to a separate decision. Run it from the repo root
whenever either file changes:

```bash
(
python3 -m json.tool ci/monitoring/alertpolicies.staged-ops427.json >/dev/null || exit 1
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
python3 - "$tmp/merged.json" <<'PY'
import json, sys
a = json.load(open("ci/monitoring/alertpolicies.json"))
b = json.load(open("ci/monitoring/alertpolicies.staged-ops427.json"))
a["policies"] += b["policies"]
json.dump(a, open(sys.argv[1], "w"), indent=2, ensure_ascii=False)
PY
FILE="$tmp/merged.json" bash ci/monitoring/check-alertpolicies.sh
)
```

It checks that the staged file parses, merges its policies into a temporary
copy of `alertpolicies.json` (no committed file is written) and runs every
checker rule on the result, including the duplicate-displayName check, so a
name collision with a live policy shows up before promotion. The block runs
in a subshell `( … )`, so its `trap` removes the temporary directory as soon
as it finishes and does not replace an EXIT trap in your shell. It does
**not** check PromQL syntax (the checker only requires a metric-shaped name in
each `query`), so during the baseline, run each staged query read-only in
Cloud Monitoring → Metrics Explorer → PromQL to confirm it parses. Running the
checker on the staged file directly is not a useful check: its parser sanity
guard fails any file with fewer than 10 policies before the other rules run.

Runbook:
[runbooks/noetl-ehdb-mirror-sweep-gaps.md](../../runbooks/noetl-ehdb-mirror-sweep-gaps.md),
which also covers the `NOETL_EHDB_TIER_MAX_INFLIGHT` review on the writer.

## Capacity and restart runbook

The two capacity policies (`NoETL capacity: regional SSD quota has no room for
another node` and `NoETL capacity: a GCE quota-exceeded refusal on regional
SSD`) are explained, with the `us-central1` SSD quota ceiling, the zone-f
reschedule risk and the safe restart procedure for
`noetl-server-rust-embedded-0` and `noetl-cmdbus-writer-0`, in
[runbooks/noetl-prod-capacity-zone-f-restart.md](../../runbooks/noetl-prod-capacity-zone-f-restart.md)
(noetl/ops#424 items 2 and 3).
