#!/usr/bin/env bash
# Apply ci/monitoring/alertpolicies.json to Cloud Monitoring. Idempotent.
#
# noetl/ai-meta#238, noetl/ops#401. THE REPO IS THE SOURCE OF TRUTH: every
# field this script manages is overwritten from the JSON, so a hand-edit in the
# console is reverted by the next apply (and shown by --dry-run first).
#
# Matches existing policies by displayName: PATCH when one is already there and
# differs, POST when it is not, skip when it is already identical. Never deletes
# -- a policy removed from the JSON stays live and is reported, because silently
# deleting a paging rule is a worse failure than leaving a stale one.
#
#   ./ci/monitoring/apply-alertpolicies.sh                      # apply all
#   ./ci/monitoring/apply-alertpolicies.sh --dry-run            # field-level diff, NO writes
#   ./ci/monitoring/apply-alertpolicies.sh --only 'mirror lag'  # restrict to displayNames matching a regex
#   ./ci/monitoring/apply-alertpolicies.sh --dry-run --only 'mirror lag'
#
# --dry-run issues ONE GET (list policies) and nothing else: it is safe to run
# with read-only credentials and is the way to see live drift.
#
# Managed fields: displayName, combiner, enabled, conditions (condition
# displayName, PromQL query, duration, evaluationInterval),
# notificationChannels, documentation (content and mimeType), severity,
# userLabels (top-level `priority` plus an optional per-policy `userLabels`
# map; top-level priority wins on a conflict),
# alertStrategy.notificationPrompts.
# Per-policy JSON keys: severity (CRITICAL|ERROR|WARNING), priority (p1..p4),
# userLabels (optional string map of extra labels),
# notificationPrompts (default ["OPENED","CLOSED"]; ["OPENED"] = no resolve mail).
#
# On UPDATE, userLabels and alertStrategy are merged client-side with the live
# policy (from the list GET): repo-managed keys overlay the live maps, and any
# other live keys (extra labels, autoClose, notificationChannelStrategy, …)
# are kept so a whole-object PATCH cannot drop them. autoClose is written only
# if the repo JSON sets it (it currently does not).
#
# Requires: gcloud logged in as an account with monitoring.alertPolicies.*
# on the project. ⚠ shastaratech@gmail.com is the account for
# shastaratech-noetl-prod -- kadyapam@gmail.com owns the OLD project and will
# produce a confusing permission error here (noetl/ai-meta#204).
set -euo pipefail
cd "$(dirname "$0")/../.."
SPEC="ci/monitoring/alertpolicies.json"
DRY=""
ONLY=""
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run|--diff) DRY=1 ;;
    --only) ONLY="${2:?--only needs a regex}"; shift ;;
    -h|--help) sed -n '2,40p' "$0"; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
  shift
done

PROJECT=$(python3 -c "import json;print(json.load(open('$SPEC'))['project'])")
ACCOUNT="${GCLOUD_ACCOUNT:-shastaratech@gmail.com}"
TOKEN=$(gcloud auth print-access-token --account="$ACCOUNT")
BASE="https://monitoring.googleapis.com/v3/projects/$PROJECT/alertPolicies"

live=$(curl -sf -H "Authorization: Bearer $TOKEN" "$BASE?pageSize=1000")
# Positive control: a project with zero policies and a failed read look the
# same through `| jq length`. Refuse to proceed if the field is absent entirely.
echo "$live" | python3 -c "
import json,sys
d=json.load(sys.stdin)
if 'alertPolicies' not in d and d != {}:
    sys.exit('refusing to apply: unexpected list response %s' % list(d)[:5])
if d.get('nextPageToken'):
    sys.exit('refusing to apply: policy list is paginated; extend this script')
" || exit 1

LIVE_JSON="$live" python3 - "$SPEC" "$DRY" "$PROJECT" "$TOKEN" "$ONLY" <<'PY'
import json, os, re, subprocess, sys
spec_path, dry, project, token, only = sys.argv[1:6]
spec = json.load(open(spec_path))
live = json.loads(os.environ["LIVE_JSON"]).get('alertPolicies', [])
by_name = {p['displayName']: p for p in live}
base = f"https://monitoring.googleapis.com/v3/projects/{project}/alertPolicies"
MASK = ("displayName,combiner,enabled,conditions,notificationChannels,"
        "documentation,severity,userLabels,alertStrategy")
SEVERITIES = {"CRITICAL", "ERROR", "WARNING"}
created = updated = unchanged = 0

def desired(pol):
    body = {
        "displayName": pol['displayName'],
        "combiner": "OR",
        "enabled": True,
        "conditions": [{
            "displayName": pol['displayName'],
            "conditionPrometheusQueryLanguage": {
                "query": pol['query'],
                "duration": pol.get('duration', '0s'),
                "evaluationInterval": pol.get('evaluationInterval', '60s'),
            },
        }],
        "notificationChannels": spec['notificationChannels'],
    }
    if pol.get('documentation'):
        body['documentation'] = {"content": pol['documentation'], "mimeType": "text/markdown"}
    if pol.get('severity'):
        if pol['severity'] not in SEVERITIES:
            sys.exit(f"bad severity {pol['severity']!r} on {pol['displayName']!r}")
        body['severity'] = pol['severity']
    # userLabels: the policy's own `userLabels` map plus the top-level
    # `priority` shorthand. If both set priority, the TOP-LEVEL key wins (it is
    # the one validators and check-alertpolicies.sh require); the map is for
    # additional labels. The map itself is never copied into the body verbatim,
    # only the merged result, so the API gets plain string-to-string labels.
    labels = dict(pol.get('userLabels') or {})
    for k, v in labels.items():
        if not isinstance(k, str) or not isinstance(v, str):
            sys.exit(f"userLabels must be string:string on {pol['displayName']!r}: {k!r}={v!r}")
    if pol.get('priority'):
        labels['priority'] = pol['priority']
    if labels:
        body['userLabels'] = labels
    # Always send alertStrategy. The updateMask includes alertStrategy, and a
    # PATCH that names a field in the mask but omits it from the body CLEARS it.
    # Absent notificationPrompts in the JSON means the documented default
    # ["OPENED","CLOSED"], not "leave unset".
    prompts = pol.get('notificationPrompts') or ["OPENED", "CLOSED"]
    body['alertStrategy'] = {"notificationPrompts": prompts}
    return body

def merge_live(body, existing):
    """Overlay repo-managed keys onto the live maps for a PATCH.

    The updateMask names the whole userLabels and alertStrategy objects, so a
    body that only contains the managed keys would drop any siblings already
    set live (extra labels, autoClose, notificationChannelStrategy, …).
    Start from the live maps (already fetched by the list GET) and overlay.
    autoClose is written only when the repo JSON set it.
    """
    body = json.loads(json.dumps(body))
    labels = dict(existing.get('userLabels') or {})
    labels.update(body.get('userLabels') or {})
    if labels:
        body['userLabels'] = labels
    elif 'userLabels' in existing:
        body['userLabels'] = {}
    strat = dict(existing.get('alertStrategy') or {})
    repo_strat = body.get('alertStrategy') or {}
    if 'notificationPrompts' in repo_strat:
        strat['notificationPrompts'] = repo_strat['notificationPrompts']
    if 'autoClose' in repo_strat:
        strat['autoClose'] = repo_strat['autoClose']
    if strat:
        body['alertStrategy'] = strat
    return body

def managed_label_keys(body):
    """Label keys the repo manages for this policy: priority + its userLabels map."""
    return {"priority"} | set(body.get('userLabels') or {})

def view(p, label_keys=frozenset({"priority"})):
    """The managed fields of a policy, normalised so live and desired compare.

    label_keys: the userLabels keys the repo manages for this policy. Only those
    are compared; unknown live keys are preserved by merge_live, not diffed.
    """
    c = (p.get('conditions') or [{}])
    pq = c[0].get('conditionPrometheusQueryLanguage', {}) if len(c) == 1 else {}
    # Missing live notificationPrompts is treated as ["OPENED","CLOSED"], not
    # as opened-only. Observed in prod: through 2026-11-30 no live policy had
    # alertStrategy set, but the Nov 16-29 EHDB flood still sent resolve
    # (CLOSED) mails — 186 mails, open + resolve, from the flapping lag
    # policy (noetl/ops#401). Unset therefore behaves as OPENED+CLOSED.
    # Do not change this fallback to ["OPENED"]; that would invent drift.
    strat = (p.get('alertStrategy') or {}).get('notificationPrompts') or ["OPENED", "CLOSED"]
    doc = p.get('documentation') or {}
    return {
        "conditions": len(c),
        "combiner": p.get('combiner'),
        "enabled": p.get('enabled', True),
        # Condition displayName and documentation mimeType are repo-managed
        # (desired() writes both). Omit them here and a live-only rename or
        # mimeType change would look identical and be skipped on apply.
        "conditionDisplayName": c[0].get('displayName') if len(c) == 1 else None,
        "query": pq.get('query'),
        "duration": pq.get('duration', '0s'),
        "evaluationInterval": pq.get('evaluationInterval'),
        "documentation": doc.get('content'),
        "documentationMimeType": doc.get('mimeType'),
        "notificationChannels": sorted(p.get('notificationChannels', [])),
        "severity": p.get('severity', 'SEVERITY_UNSPECIFIED'),
        "priority": (p.get('userLabels') or {}).get('priority'),
        # every other repo-managed label (priority is shown on its own line)
        "userLabels": {k: (p.get('userLabels') or {}).get(k)
                       for k in sorted(set(label_keys) - {"priority"})},
        "notificationPrompts": sorted(strat),
    }

def short(v):
    s = json.dumps(v, ensure_ascii=False)
    return s if len(s) <= 160 else s[:157] + '..."'

def print_merged_maps(existing, merged, label_keys):
    """Show the client-side merge of userLabels and alertStrategy.

    label_keys must be the repo-managed userLabels keys from desired()
    (before merge_live). Computing them from `merged` would classify
    preserved live siblings as managed and print "no live siblings to
    preserve" even when they were kept (Codex P3 on noetl/ops#402).
    """
    for key, managed in (
        ("userLabels", set(label_keys)),
        ("alertStrategy", {"notificationPrompts"}),
    ):
        lv = existing.get(key) or {}
        mv = merged.get(key) or {}
        preserved = sorted(k for k in lv if k not in managed)
        note = f"  preserved: {', '.join(preserved)}" if preserved else "  (no live siblings to preserve)"
        if lv == mv:
            print(f"      {key} (merged): unchanged {short(mv)}{note}")
        else:
            print(f"      {key} (merged): live {short(lv)}\n"
                  f"      {' ' * len(key)}          repo/merged {short(mv)}{note}")

selected = [p for p in spec['policies'] if not only or re.search(only, p['displayName'])]
if only and not selected:
    sys.exit(f"--only {only!r} matched no displayName")

for pol in selected:
    body = desired(pol)
    existing = by_name.get(pol['displayName'])
    if existing:
        keys = managed_label_keys(body)
        body = merge_live(body, existing)
        lv, dv = view(existing, keys), view(body, keys)
        diffs = [k for k in dv if lv[k] != dv[k]]
        if not diffs:
            unchanged += 1
            print(f"  unchanged: {pol['displayName']}")
            continue
    if dry:
        if existing:
            print(f"  WOULD UPDATE {pol['displayName']}  ({existing['name'].rsplit('/',1)[-1]})")
            for k in diffs:
                if k == "documentation":
                    print(f"      documentation: live {len(lv[k] or '')} chars -> repo {len(dv[k] or '')} chars")
                else:
                    print(f"      {k}: live {short(lv[k])}\n      {' ' * len(k)}  repo {short(dv[k])}")
            print_merged_maps(existing, body, keys)
        else:
            print(f"  WOULD CREATE {pol['displayName']}  (severity {body.get('severity','-')}, duration {body['conditions'][0]['conditionPrometheusQueryLanguage']['duration']})")
        continue
    if existing:
        url = f"https://monitoring.googleapis.com/v3/{existing['name']}?updateMask={MASK}"
        method = "PATCH"; updated += 1
    else:
        url = base; method = "POST"; created += 1
    r = subprocess.run(
        ["curl", "-sf", "-X", method, "-H", f"Authorization: Bearer {token}",
         "-H", "Content-Type: application/json", "-d", json.dumps(body), url],
        capture_output=True, text=True)
    if r.returncode != 0:
        sys.exit(f"FAILED {method} {pol['displayName']}: {r.stderr or r.stdout}")
    print(f"  {'updated' if existing else 'created'}: {pol['displayName']}")

verb = "would be" if dry else "were"
print(f"\n{len(selected)} selected of {len(spec['policies'])} declared, {unchanged} unchanged"
      + ("" if dry else f", {created} created, {updated} updated")
      + (" (DRY RUN: nothing was written)" if dry else ""))
stale = set(by_name) - {p['displayName'] for p in spec['policies']}
if stale and not only:
    print("\n⚠ live policies NOT in this file (left untouched, declare or delete deliberately):")
    for s in sorted(stale): print("   ", s)
PY
