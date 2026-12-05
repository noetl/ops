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
# Managed fields: displayName, combiner, enabled, conditions (PromQL query,
# duration, evaluationInterval), notificationChannels, documentation,
# severity, userLabels.priority, alertStrategy.notificationPrompts.
# Per-policy JSON keys: severity (CRITICAL|ERROR|WARNING), priority (p1..p4),
# notificationPrompts (default ["OPENED","CLOSED"]; ["OPENED"] = no resolve mail).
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
    -h|--help) sed -n '2,30p' "$0"; exit 0 ;;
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
    if pol.get('priority'):
        body['userLabels'] = {"priority": pol['priority']}
    # Always send alertStrategy. The updateMask includes alertStrategy, and a
    # PATCH that names a field in the mask but omits it from the body CLEARS it.
    # Cloud Monitoring then defaults to opened-only notifications, dropping
    # resolve mails. Absent notificationPrompts in the JSON means the documented
    # default ["OPENED","CLOSED"], not "leave unset".
    prompts = pol.get('notificationPrompts') or ["OPENED", "CLOSED"]
    body['alertStrategy'] = {"notificationPrompts": prompts}
    return body

def view(p):
    """The managed fields of a policy, normalised so live and desired compare."""
    c = (p.get('conditions') or [{}])
    pq = c[0].get('conditionPrometheusQueryLanguage', {}) if len(c) == 1 else {}
    strat = (p.get('alertStrategy') or {}).get('notificationPrompts') or ["OPENED", "CLOSED"]
    return {
        "conditions": len(c),
        "combiner": p.get('combiner'),
        "enabled": p.get('enabled', True),
        "query": pq.get('query'),
        "duration": pq.get('duration', '0s'),
        "evaluationInterval": pq.get('evaluationInterval'),
        "documentation": (p.get('documentation') or {}).get('content'),
        "notificationChannels": sorted(p.get('notificationChannels', [])),
        "severity": p.get('severity', 'SEVERITY_UNSPECIFIED'),
        "priority": (p.get('userLabels') or {}).get('priority'),
        "notificationPrompts": sorted(strat),
    }

def short(v):
    s = json.dumps(v, ensure_ascii=False)
    return s if len(s) <= 160 else s[:157] + '..."'

selected = [p for p in spec['policies'] if not only or re.search(only, p['displayName'])]
if only and not selected:
    sys.exit(f"--only {only!r} matched no displayName")

for pol in selected:
    body = desired(pol)
    existing = by_name.get(pol['displayName'])
    if existing:
        lv, dv = view(existing), view(body)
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
