# Runbook — prod capacity: regional SSD quota ceiling and zone-f restarts

Tracks [noetl/ops#424](https://github.com/noetl/ops/issues/424) items 2 and 3.
Documentation only: nothing in this runbook changes a manifest, an alert
policy or the cluster by itself.

> **Snapshot dates.** Every live number below (quota usage, node counts, pod
> slots, request percentages, PVC sizes) is a **point-in-time reading from the
> read-only investigation of 2026-12-09 (~10:48–11:05 AM PT)**, unless another
> date is given. These values change with autoscaling, PVC growth and quota
> changes. Re-run the read-only checks in this runbook before acting on them;
> do not treat them as constants.

Prod context used below. On the Mac Studio the prod context is named
`noetl-prod`; check yours with `kubectl config get-contexts` and substitute
if it differs:

```bash
PROD=noetl-prod
PROJECT=shastaratech-noetl-prod
```

## 1. The `us-central1` SSD quota and the node ceiling

### What the alert is

`NoETL capacity: regional SSD quota has no room for another node`
(`ci/monitoring/alertpolicies.json`, WARNING/p3) fires when the **daily max**
of `SSD_TOTAL_GB` usage in `us-central1` leaves less than 100 GB of headroom,
for 300 s. It uses `max_over_time[1d]` because the quota metrics are only
sampled when the allocation changes; the policy documentation explains why an
instant read is unreliable. A consequence is that the alert can stay open for
up to 24 h after the current usage has recovered, until the peak leaves the
1-day window.

The companion policy `NoETL capacity: a GCE quota-exceeded refusal on regional
SSD` (ERROR/p2) fires with `duration: 0s` when GCE records a
`quota_exceeded` event for `ssd_total_storage` within 15 min. It means an
allocation, almost always an autoscaler node add, was actually refused.

100 GB is one Autopilot node boot disk (the policy documentation records
~100 GB `pd-balanced` per `ek-standard-8` node), and boot disks count against
`SSD_TOTAL_GB` together with every `pd-ssd`/`pd-balanced` PVC.

### The breakdown (2026-12-09)

| item | GB |
| :-- | --: |
| 3 Autopilot nodes × ~100 GB boot disk | ~300 |
| PVCs 10 + 10 + 10 + 50 | 80 |
| **Usage / limit** | **381 / 500** |

The investigation gives the breakdown as "3 autopilot nodes x ~100 GB boot +
PVCs 10+10+10+50" and the usage as 381 / 500. ~300 + 80 accounts for 380 of
the 381 GB; the remaining 1 GB is not itemised in the evidence. The storage
alert documentation lists a 5th prod PVC, `signal-mesh-store` (see section
2), and the PVCs totalled 81 GB on 2026-10-21, so check the disk list below
rather than assuming where the extra GB sits.

So at 3 nodes there were 119 GB free:

- **One** extra node fits: 381 + ~100 = 481 / 500.
- **Two** extra nodes would not: 481 + ~100 = 581 > 500.

So the quota holds at most **4** nodes with the current PVCs: the 3-node
steady state plus exactly one spare node. A 5th node does not fit.

**Why the alert opens.** The explanation recorded in noetl/ops#424 is that
the daily-max usage crosses the threshold when the autoscaler adds a 4th node:
381 + ~100 = 481 GB, leaving 19 GB of headroom, below the 100 GB threshold.
(The 4th node is inferred from the alert and the arithmetic; the investigation
itself observed 3 nodes.) At 481 GB the headroom is less than one boot disk,
so the autoscaler cannot add another node while usage stays there.

noetl/ops#424 records that the alert opened and resolved repeatedly, for
example at 9:17, 10:17 and 10:22 AM PT on 2026-12-09. The pattern of
resolves between those openings was not analysed in the evidence, and this
runbook does not explain it. Because the alert is built on the daily max, a
resolve does **not** by itself mean headroom came back; check the `gcloud`
reading in "Read-only checks" below. Each opening means the daily-max usage
came within one boot disk of the limit.

### Precedent: 2026-10-21

On 2026-10-21 the autoscaler drained the node that held the writer and server
(their RWO volumes are in zone f). Writer and server were down for about
32 min until the old node was finally deleted. The policy documentation
describes this as happening while every scale-up failed with
`scale.up.error.quota.exceeded`. The later root-cause correction in
[noetl/ai-meta#497](https://github.com/noetl/ai-meta/issues/497) found that
the first zone-f scale-up had succeeded and the replacement pods were already
scheduled on the new zone-f node, but their RWO disks stayed attached to the
draining node until it was deleted; the quota refusals were for additional
nodes, and a quota increase would not by itself have prevented that outage.
The PDBs below address the drain. The quota still matters for the different
case in section 2, where a restarted pod cannot fit on the existing zone-f
node and needs a new one. Usage that day
was 4 nodes × 100 + 81 GB of PVCs = 481 / 500. The companion alert
`NoETL capacity: a GCE quota-exceeded refusal on regional SSD` fired about 40
times between 2026-10-06 and 2026-10-21; at 2026-10-21 09:31Z the refused
scale-up was for the writer and server pods (that policy text predates the
#497 correction above).

The PDBs in `ci/manifests/noetl/writer-server-pdb-prod.yaml`
(`maxUnavailable: 0` for `noetl-cmdbus-writer` and
`noetl-server-rust-embedded`) were added for noetl/ai-meta#497 to stop the
autoscaler from voluntarily draining that node. They do not block a pod
deleted directly (for example by a StatefulSet roll or `kubectl delete pod`).

### Read-only checks

```bash
PROJECT=shastaratech-noetl-prod
# Instant quota reading (limit and usage) for the region:
gcloud compute regions describe us-central1 --project "$PROJECT" --format=json \
  | jq '.quotas[] | select(.metric=="SSD_TOTAL_GB")'

# Which disks make up the usage (check before growing any PVC).
# Zonal disks in us-central1-* zones and regional disks in region us-central1,
# of types pd-balanced / pd-ssd (what counts against SSD_TOTAL_GB):
gcloud compute disks list --project "$PROJECT" \
  --filter='(zone~us-central1 OR region~us-central1) AND (type~pd-balanced OR type~pd-ssd)' \
  --format='table(name,sizeGb,type.basename(),zone.basename(),region.basename(),status)'
```

The alert evaluates the daily max of the Cloud Monitoring quota metrics. The
policy documentation notes that those metric samples can lag the true value
(on 2026-10-21 the metric read 381 while `gcloud` read 481), so treat the
`gcloud` reading as the current truth and the alert state as a 24 h view.

### Requesting a quota increase (owner action)

Raising the quota is an owner decision and action; this runbook only records
the steps. noetl/ops#424 suggests raising `SSD_TOTAL_GB` in `us-central1` to,
for example, 1000 GB.

1. Open the Google Cloud console for project `shastaratech-noetl-prod` and go
   to **IAM & Admin → Quotas & System Limits**.
2. Filter for the quota `SSD_TOTAL_GB` (limit name
   `SSD-TOTAL-GB-per-project-region`, metric
   `compute.googleapis.com/ssd_total_storage`) with dimension
   **region: us-central1**. The console's display name for the quota may
   differ from this id; match on the id or the Compute Engine SSD disk quota.
3. Select that quota row and choose **Edit quotas** (request increase).
4. Enter the new limit (for example `1000`) and a short justification, e.g.
   "Autopilot node boot disks + RWO PVCs; need headroom for a spare zone-f node
   so a restarted server/writer pod can reschedule (noetl/ops#424)".
5. Submit and wait for the request to be approved; some requests are reviewed
   rather than granted immediately.
6. Afterwards, re-run the read-only check above and confirm the new limit. The
   "no room for another node" alert resolves once the daily-max headroom is at
   least 100 GB, which can be up to 24 h after the current headroom recovered.

The policy documentation says explicitly: the fix is a quota increase, **not**
deleting disks.

## 2. Zone-f reschedule risk for the server and writer

### The workloads

Both are single-replica StatefulSets in namespace `noetl`:

| pod | StatefulSet | PVCs (from the manifests) | requests (from the manifests) |
| :-- | :-- | :-- | :-- |
| `noetl-server-rust-embedded-0` | `sts/noetl-server-rust-embedded` (replicas 1) | `ehdb-embedded-noetl-server-rust-embedded-0` from `volumeClaimTemplates` (`standard-rwo`, 10Gi, RWO) | cpu 250m, memory 256Mi |
| `noetl-cmdbus-writer-0` | `sts/noetl-cmdbus-writer` (replicas 1) | `noetl-cmdbus-writer-0-data`, `noetl-eventbus-writer-0-data`, `noetl-eventbus-kv-0-data` (static `claimName`, `premium-rwo`, RWO) | cpu 1, memory 1Gi |

`sts/noetl-server-rust-embedded` is the sole serving control plane, and
`replicas` must stay 1 (see the header of
`ci/manifests/noetl/server-rust-embedded-sts-prod.yaml`). Restarting it means a
gap in the server API.

The 2026-12-09 investigation found the server PVC Bound, 10Gi, `standard-rwo`,
with the PV's node affinity `topology.gke.io/zone=us-central1-f`, and the
writer's PVCs Bound. A restart needs **no new disk**. But an RWO zonal volume
can only be mounted in its zone, so a restarted server or writer pod **must**
land on a node in `us-central1-f`.

### The capacity picture (2026-12-09)

- All 3 nodes were at ~99% memory requests (CPU 86–96%).
- **Exactly one** of the 3 nodes was in zone f:
  `gk3-...-85d4d190-ey2r`, which hosted the server, the writer and 28 other
  pods — 30/32 pod slots, memory requests 99%, CPU 86%.
- `noetl-worker-rust` and saqbit publisher pods had recently failed scheduling
  with `Insufficient memory` / `Insufficient cpu`.

**PVC sizes.** The quota breakdown in section 1 uses the live sizes recorded
on 2026-12-09 (writer `premium-rwo` 10Gi, eventbus PVCs 50Gi + 10Gi, server
10Gi). `ci/manifests/noetl/pvc-ehdb-storage-prod.yaml` declares
`noetl-cmdbus-writer-0-data` 20Gi and `noetl-eventbus-kv-0-data` 20Gi, and
also declares `noetl-ehdb-tier-0-data` (30Gi), which the writer manifest says
has never existed in prod, so a reader adding up the manifest gets different
numbers; use live sizes from
`gcloud compute disks list` for quota arithmetic. The storage alert
documentation in `alertpolicies.json` (checked 2026-10-20 and 2026-11-03)
also lists a 5th prod PVC, `signal-mesh-store`, which the 2026-12-09
breakdown does not mention separately.

**The failure shape.** When the server pod terminates, its request
(256Mi / 250m) is freed on the zone-f node. If a Pending pod takes that freed
capacity first, the server pod stays Pending until Autopilot adds another
zone-f node — and the SSD quota allows only one extra node (section 1). If that
scale-up is refused, the restarted pod stays Pending; the similar 2026-10-21
precedent, where the shared node itself was drained, left writer and server
down for about 32 min. The writer pod frees 1Gi / 1 cpu when it terminates, which is
a larger slot and so attractive to more Pending pods.

## 3. Safe restart procedure (server and writer)

Restarting either pod is a prod change: it needs the owner's OK for that
restart, including the baseline smoke below, which starts real prod
executions. The other pre-flight checks are read-only.

Impact: restarting `noetl-server-rust-embedded-0` means a gap in the server
API (replicas 1). `noetl-cmdbus-writer-0` hosts **both** the command bus and
the event bus, so restarting it stops dispatch for the restart window
(`ci/manifests/noetl/470-writer-readiness-apply.md`), and its event-claim
face has been measured binding about 5 min after container start. The owner's
OK should cover that dispatch gap, not only the scheduling risk.

### 3.1 Pre-flight

```bash
PROJECT=shastaratech-noetl-prod
PROD=noetl-prod   # set in every terminal; an empty $PROD falls back to the current context
# 1. Where the two pods run, and which nodes are in zone f:
kubectl --context "$PROD" -n noetl get pods -o wide \
  noetl-server-rust-embedded-0 noetl-cmdbus-writer-0
kubectl --context "$PROD" get nodes -L topology.kubernetes.io/zone

# 2. Requested resources per node (look for the zone-f node; 2026-12-09: ~99% memory):
for n in $(kubectl --context "$PROD" get nodes \
    -l topology.kubernetes.io/zone=us-central1-f -o name); do
  echo "== $n"
  kubectl --context "$PROD" get "$n" \
    -o custom-columns='NODE:.metadata.name,PODS_ALLOCATABLE:.status.allocatable.pods,MEM_ALLOCATABLE:.status.allocatable.memory,CPU_ALLOCATABLE:.status.allocatable.cpu,EPHEMERAL_ALLOCATABLE:.status.allocatable.ephemeral-storage'
  kubectl --context "$PROD" describe "$n" | sed -n '/Non-terminated Pods/,/Events/p'
done
#    The first line gives the node's allocatable pod count, memory, CPU and
#    ephemeral storage;
#    the describe output gives the "Non-terminated Pods" count and the
#    "Allocated resources" requests and percentages. Compare them for the
#    free pod slot and free requested memory/CPU in the go/no-go below.

# 2b. Is each zone-f node schedulable (Ready, not cordoned, no blocking taints)?
kubectl --context "$PROD" get nodes -l topology.kubernetes.io/zone=us-central1-f
for n in $(kubectl --context "$PROD" get nodes \
    -l topology.kubernetes.io/zone=us-central1-f -o name); do
  kubectl --context "$PROD" get "$n" -o jsonpath='{.spec.unschedulable}{" "}{.spec.taints}{"\n"}'
done

# 2c. CronJobs that could start a pod during the restart window:
kubectl --context "$PROD" get cronjobs -A

# 3. Pods already Pending anywhere (they are the ones that can take a freed slot):
kubectl --context "$PROD" get pods -A --field-selector=status.phase=Pending -o wide

# 4. Recent scheduling failures:
kubectl --context "$PROD" get events -A --field-selector=reason=FailedScheduling \
  --sort-by=.lastTimestamp | tail -20

# 5. PVC -> PV -> zone for the server and writer volumes:
kubectl --context "$PROD" -n noetl get pvc -o wide
kubectl --context "$PROD" get pv \
  -o custom-columns='PV:.metadata.name,CLAIM:.spec.claimRef.name,SC:.spec.storageClassName,ZONE:.spec.nodeAffinity.required.nodeSelectorTerms[*].matchExpressions[*].values[*]'

# 6. SSD quota (section 1): is there room for one spare node?
gcloud compute regions describe us-central1 --project "$PROJECT" --format=json \
  | jq '.quotas[] | select(.metric=="SSD_TOTAL_GB")'

# 7. No unfinished StatefulSet rollout: deleting the pod recreates it from the
#    current template, so a pending template change would turn a plain restart
#    into an image/env rollout. generation must equal observedGeneration
#    (status is updated asynchronously), and the two revisions must be equal
#    and equal to the running pod's controller-revision-hash:
for s in noetl-server-rust-embedded noetl-cmdbus-writer; do
  kubectl --context "$PROD" -n noetl get sts "$s" \
    -o jsonpath='{.metadata.name} generation={.metadata.generation} observed={.status.observedGeneration} current={.status.currentRevision} update={.status.updateRevision}{"\n"}'
  kubectl --context "$PROD" -n noetl get sts "$s" \
    -o jsonpath='{.metadata.name} image={.spec.template.spec.containers[0].image}{"\n"}'
done
for pod in noetl-server-rust-embedded-0 noetl-cmdbus-writer-0; do
  kubectl --context "$PROD" -n noetl get pod "$pod" \
    -o jsonpath='{.metadata.name} revision={.metadata.labels.controller-revision-hash}{"\n"}'
done
```

Record the image digests from step 7 as the rollback reference before
restarting.

**Go / no-go.** Proceed only if all of these hold; otherwise stop and raise it
with the owner:

- The zone-f node has enough free **requested** memory, CPU and ephemeral
  storage (both pods request `ephemeral-storage: 1Gi`), plus a free pod
  slot, to hold the pod being restarted **without** relying on the capacity the
  pod frees when it terminates. An empty Pending list is **not** a substitute:
  it reserves nothing, and a new pod (for example from the qaoa-maxcut fan-out
  or a KEDA scale-out) can appear after the check and take the freed slot. If
  the zone-f node has no such spare room, proceed only if the owner has
  arranged an enforced pause of scale-out for the restart window. An owner OK
  for the restart alone does not create headroom; restarting without spare
  zone-f room and without that pause is outside this safe procedure and is a
  separate break-glass decision for the owner. At the 2026-12-09 snapshot the zone-f node was
  at 99% memory requests and 30/32 slots, so this condition did **not** hold.
- Every zone-f node that could take the restarted pod is Ready, not cordoned
  (`SchedulingDisabled`), and has no taint that would keep the pod off it
  (for example an autoscaler to-be-deleted taint, or an upgrade/maintenance
  taint). The PDBs stop voluntary autoscaler drains, but
  during GKE upgrades they only delay eviction (for up to about an hour)
  before it can proceed, so do not rely on them there. The 2026-10-21 precedent was a draining node.
- No pod is Pending, for any reason (pre-flight step 3).
- No CronJob in namespace `noetl` (or another namespace that schedules into
  zone f) is due to start during the restart window; a CronJob pod can take
  the freed slot just like a scaled-out pod.
- The SSD quota leaves room for at least one extra node (~100 GB), so a
  zone-f scale-up could succeed if the pod does get stuck.
- For both StatefulSets, `metadata.generation` equals `status.observedGeneration`,
  `currentRevision` equals `updateRevision`, and both equal the running pod's
  `controller-revision-hash` label (pre-flight step 7);
  otherwise deleting the pod applies a pending template change.
- Both `noetl-server-rust-embedded-0` and `noetl-cmdbus-writer-0` are Running
  and Ready, so you are not restarting one while the other is already down.
- The baseline functional check (prod smoke, section 3.4) passed before any pod
  was deleted. Running and Ready do not prove the writer serves (see the
  noetl/ai-meta#469 note in 3.3), so a baseline is needed to tell a pre-existing
  failure from one caused by the restart. If the baseline fails, stop and treat
  it as an incident; restarting anyway is a separate owner decision.

Timing: the 2026-12-09 investigation noted that the
`saqbit/playbooks/qaoa-maxcut` fan-out runs about every 30–35 min, and proposed
doing restarts in the quietest window after such an execution finishes, and
asking workload owners to pause non-critical saqbit/KEDA scale-out for about
10 min. Both are coordination steps, not commands in this repo.

### 3.2 Avoid a Pending pod taking the freed slot

- Make sure the Pending list from pre-flight step 3 is empty (any reason)
  before deleting anything. A pod that is Pending because of resources is the one that can be
  scheduled into the freed request. This is necessary but not sufficient; see
  the go/no-go condition in 3.1.
- Restart in a quiet window (above) so autoscaled workloads are not creating
  new pods at the same moment.
- Keep the restart short: watch the pod continuously (step 3.3) so a stuck
  Pending pod is noticed within minutes, not after the 32-min precedent.

### 3.3 Restart one StatefulSet at a time

Delete only the single pod; the StatefulSet recreates it with the same name
and re-attaches the same PVCs. Do **not** apply the StatefulSet manifests to
restart (applying them is owner-gated and can carry unrelated drift; see their
headers).

Start a label-based watch in a second terminal **before** deleting, so it does
not miss the replacement pod (`kubectl delete` waits for the old pod to go,
and a watch on the exact name started afterwards can exit with `NotFound`
before the replacement exists):

```bash
PROD=noetl-prod   # set in every terminal; an empty $PROD falls back to the current context
# Terminal 2, started first:
kubectl --context "$PROD" -n noetl get pods -l app=noetl-server-rust-embedded -o wide -w

# Terminal 1 — restart only the StatefulSet that needs it; if both do,
# finish and verify one before starting the other:
kubectl --context "$PROD" -n noetl delete pod noetl-server-rust-embedded-0
```

Wait until the pod is `Running` and `Ready`, and on a `us-central1-f` node,
then check it serves:

```bash
PROD=noetl-prod   # set in every terminal; an empty $PROD falls back to the current context
kubectl --context "$PROD" -n noetl get pod noetl-server-rust-embedded-0 \
  -o custom-columns='NAME:.metadata.name,PHASE:.status.phase,READY:.status.containerStatuses[*].ready,NODE:.spec.nodeName'
# The server's readinessProbe is HTTP GET /api/health/ready on 8082, so
# Ready=true means that endpoint answered successfully:
kubectl --context "$PROD" -n noetl get pod noetl-server-rust-embedded-0 \
  -o jsonpath='{range .status.conditions[*]}{.type}={.status}{"\n"}{end}'
kubectl --context "$PROD" -n noetl logs noetl-server-rust-embedded-0 -c noetl-server --tail=200 | grep -iE 'error|panic'
```

If the writer also needs a restart, do it only after the restarted pod above
is healthy and verified, **and** after re-running the section 3.1 checks and
go/no-go (including a fresh baseline smoke, run before those checks) sized for
the writer's requests (1 cpu / 1Gi / 1Gi ephemeral storage). The server restart
may have changed what is free on the zone-f node, and the writer needs more
room than the server:

```bash
PROD=noetl-prod   # set in every terminal; an empty $PROD falls back to the current context
# Terminal 2, started first:
kubectl --context "$PROD" -n noetl get pods -l app=noetl-cmdbus-writer -o wide -w

# Terminal 1:
kubectl --context "$PROD" -n noetl delete pod noetl-cmdbus-writer-0

# After it is Running, on a us-central1-f node:
kubectl --context "$PROD" -n noetl get pod noetl-cmdbus-writer-0 \
  -o custom-columns='NAME:.metadata.name,PHASE:.status.phase,READY:.status.containerStatuses[*].ready,NODE:.spec.nodeName,RESTARTS:.status.containerStatuses[*].restartCount'
# Whole current-container log, not a tail: event claim binds ~5 min after start.
kubectl --context "$PROD" -n noetl logs noetl-cmdbus-writer-0 -c noetl-worker --timestamps \
  | grep -E '9103|9104|9110| up|listen|bind'
```

The writer's readinessProbe in
`ci/manifests/noetl/cmdbus-writer-statefulset-prod.yaml` is a `tcpSocket`
check on `cmdbus-claim`; the `/readyz` probe swap is staged, not applied
(`ci/manifests/noetl/470-writer-readiness-apply.md`). So writer Ready=true
only shows that command claim is listening. The faces bind at different times:
on the 2026-10-16 restart, command claim bound at 2.6 s, event ingest at
56.0 s, the tier service at 60.5 s and event claim at 308.4 s after container
start. Before treating the writer restart as complete, wait until at least
~5 min after container start and confirm from the writer's own log lines
(with timestamps) that the later faces, especially event claim on `:9104`,
have come up, and that the pod has not restarted.

Ready, `restarts=0` and "listener up" log lines are still not proof that the
writer serves: in noetl/ai-meta#469 the writer accepted TCP and never sent
HTTP headers for over a day while the pod read Ready, `restarts=0`, every
listener logged "up", and there were zero ERROR lines (see the staged-probe
comment in `cmdbus-writer-statefulset-prod.yaml`).

(`curl`/`wget` are recorded as absent from the NoETL images in the #470
document, while other runbooks use `wget` inside these containers; this
runbook therefore verifies with pod status and logs rather than an in-container
HTTP client.)

If only one of the two needs a restart, restart only that one. The writer has
previously looped fatally on restart (noted in
`ci/manifests/noetl/470-writer-readiness-apply.md`, which records a clean
restart on 2026-10-16); if the restarted writer pod keeps restarting
(`RESTARTS` climbing, `CrashLoopBackOff`), stop and escalate to the owner
with the pod's logs rather than deleting it again.

### 3.4 Functional check after either restart

Run this once **before** the section 3.1 capacity checks, as the pre-flight
baseline: the smoke starts real executions, which can trigger scale-out, use
headroom or create Pending pods, so the capacity checks must come after it and
immediately before the deletion. Run it again after whichever pod was
restarted, including a server-only
restart (the interop-config README likewise runs the smokes after each
server restart).

Run a functional check with the prod smoke, which starts playbooks through the server and
waits for them to complete, exercising dispatch through the command and event
buses:

```bash
PROD=noetl-prod   # set in every terminal; an empty $PROD falls back to the current context
# A separate terminal (Terminal 2 is busy with the watch), from the ops repo root.
# Runs in a subshell so an abort does not close your terminal.
# The smoke expects the server at 127.0.0.1:18082.
(
  if lsof -nP -iTCP:18082 -sTCP:LISTEN; then
    echo "18082 already in use - aborting (could be another cluster)"; exit 1
  fi
  kubectl --context "$PROD" -n noetl port-forward svc/noetl-server-rust 18082:8082 &
  PF_PID=$!
  # Clean up the tunnel on any exit, including Ctrl-C or an error.
  trap 'kill "$PF_PID" 2>/dev/null' EXIT
  trap 'exit 130' INT TERM
  up=0
  for i in $(seq 1 30); do
    kill -0 "$PF_PID" 2>/dev/null || break
    if lsof -nP -iTCP:18082 -sTCP:LISTEN >/dev/null; then up=1; break; fi
    sleep 1
  done
  if [ "$up" != 1 ] || ! kill -0 "$PF_PID" 2>/dev/null; then
    echo "prod port-forward did not come up - aborting"; kill "$PF_PID" 2>/dev/null; exit 1
  fi
  LABEL=after-restart   # use LABEL=before-restart for the baseline run
  S=http://127.0.0.1:18082 ci/prod-smoke/server_smoke.sh "$LABEL"; rc=$?
  kill "$PF_PID" 2>/dev/null; wait "$PF_PID" 2>/dev/null
  echo "smoke exit status: $rc"
  exit "$rc"
)
```

Expect each check line to contain `ok` and `smoke exit status: 0`. The smoke starts
real prod executions, including an `openai`-backed travel planner run, so
include it in the
owner's OK for the restart. It runs `shastaranch/concierge/turn` and
`muno/playbooks/itinerary-planner`. Another runbook
(`runbooks/noetl-ehdb-durability-window.md`) says to use `exec`, **not**
`kubectl port-forward`, because port-forward fails open and a bound local
port can route a check to the wrong cluster. The smoke script talks to
`127.0.0.1:18082`, so this step does use a port-forward, against that
advice; the occupied-port abort, the check that the new forward is alive, and
the cleanup trap above are there to keep it from reaching another cluster.


### 3.5 If the pod stays Pending

```bash
PROD=noetl-prod   # set in every terminal; an empty $PROD falls back to the current context
POD=noetl-server-rust-embedded-0   # or noetl-cmdbus-writer-0
kubectl --context "$PROD" -n noetl describe pod "$POD" | sed -n '/Events/,$p'
kubectl --context "$PROD" get pods -A --field-selector=status.phase=Pending -o wide
kubectl --context "$PROD" get nodes -L topology.kubernetes.io/zone
```

Read the `FailedScheduling` message:

- **`didn't match PersistentVolume's node affinity` / volume node affinity**:
  the pod can only go to zone f. Check whether a zone-f node exists and has
  room.
- **`Insufficient memory` / `Insufficient cpu` / `Too many pods`**: the zone-f
  node is full, possibly because another pod took the freed slot. Check which
  pods are on the zone-f node now:


  ```bash
  PROD=noetl-prod
  ZONE_F_NODE=REPLACE_WITH_ZONE_F_NODE_NAME   # from: kubectl --context "$PROD" get nodes -L topology.kubernetes.io/zone
  kubectl --context "$PROD" get pods -A -o wide --field-selector=spec.nodeName="$ZONE_F_NODE"
  ```

  Replace `REPLACE_WITH_ZONE_F_NODE_NAME` with the actual zone-f node name before running.
- **Scale-up failing / quota**: check the cluster-autoscaler visibility log
  (`logName container.googleapis.com/cluster-autoscaler-visibility`, as the
  quota-exceeded policy documentation says) and the SSD quota (section 1).

Then:

- Do **not** delete the pod again in a loop, do not delete PVCs or disks, and
  do not restart the other StatefulSet.
- Do not edit or remove the PDBs as a workaround; they are unrelated to a
  directly deleted pod.
- If a non-critical Pending or newly scheduled pod is holding the capacity,
  report it to the owner; changing another workload's scale is an owner
  decision.
- If a zone-f node cannot be added because of the SSD quota, the fix is the
  quota increase in section 1, which is an owner action. Escalate with the
  describe output and the quota reading.
- Record start and end times of the Pending period; the 2026-10-21 precedent
  was about 32 min.

## 4. What remains open

noetl/ops#424 items 2 and 3 also ask for capacity itself: requesting the
`us-central1` `SSD_TOTAL_GB` increase (for example to 1000 GB) and/or adding
spare capacity in zone f, or spreading/limiting the workloads. Those are owner
decisions; this runbook only documents the ceiling, the risk and the restart
procedure.
