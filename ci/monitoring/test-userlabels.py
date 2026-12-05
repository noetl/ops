#!/usr/bin/env python3
"""Unit checks for apply-alertpolicies.sh / check-alertpolicies.sh label handling.

Covers a synthetic policy with a policy-level `userLabels` map (noetl/ops#401):
  * create body includes the map's labels plus the top-level priority
  * top-level priority wins when the map also sets it
  * an update whose live label differs is NOT "unchanged"; unknown live keys survive
  * --dry-run wording reports preserved extra live labels (not 'no siblings')
  * check-alertpolicies.sh --live logic reports the same drift
No network, no gcloud. The scripts are bash wrappers around embedded Python, so
the embedded blocks are extracted and exercised directly.
"""
import contextlib, io, json, os, re, subprocess, sys, tempfile
from pathlib import Path

HERE = Path(__file__).parent

def heredoc(path, nth=0, marker="PY"):
    t = Path(path).read_text()
    blocks = re.findall(r"<<'%s'\n(.*?)\n%s\n" % (marker, marker), t, re.S)
    return blocks[nth]

apply_src = heredoc(HERE / "apply-alertpolicies.sh")
fn_src = apply_src[apply_src.index("def desired("):apply_src.index("\nselected = ")]
ns = {"json": json, "sys": sys,
      "SEVERITIES": {"CRITICAL", "ERROR", "WARNING"},
      "spec": {"notificationChannels": ["projects/p/notificationChannels/1"]}}
exec(fn_src, ns)
desired, merge_live, view, managed_label_keys, print_merged_maps = (
    ns["desired"], ns["merge_live"], ns["view"], ns["managed_label_keys"],
    ns["print_merged_maps"])

fails = []
def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        fails.append(msg)

pol = {"displayName": "synthetic", "query": "up == 0", "duration": "60s",
       "evaluationInterval": "60s", "documentation": "d", "severity": "ERROR",
       "priority": "p2", "userLabels": {"team": "ehdb", "priority": "p4"}}

body = desired(pol)
check(body["userLabels"] == {"team": "ehdb", "priority": "p2"},
      "create body has map labels + top-level priority (top-level wins)")
check("userLabels" not in desired({**pol, "priority": None, "userLabels": None}),
      "no labels -> no userLabels key")
check(desired({**pol, "priority": None})["userLabels"] == {"team": "ehdb", "priority": "p4"},
      "map-only policy still creates its labels")
json.dumps(body)

keys = managed_label_keys(body)
check(keys == {"priority", "team"}, "managed keys = priority + map keys")

def live_of(labels):
    b = json.loads(json.dumps(body))
    if labels is None:
        b.pop("userLabels")
    else:
        b["userLabels"] = labels
    return b

# identical live -> unchanged
ex = live_of({"team": "ehdb", "priority": "p2"})
m = merge_live(desired(pol), ex)
check(view(ex, keys) == view(m, keys), "identical live labels -> unchanged")

# changed map label -> not unchanged; unknown live key preserved
ex = live_of({"team": "old", "priority": "p2", "owner": "someone"})
m = merge_live(desired(pol), ex)
diff = [k for k, v in view(m, keys).items() if view(ex, keys)[k] != v]
check(diff == ["userLabels"], f"changed map label is a diff (got {diff})")
check(m["userLabels"] == {"team": "ehdb", "priority": "p2", "owner": "someone"},
      "unknown live label kept, managed labels overlaid")

# missing map label -> diff
ex = live_of({"priority": "p2"})
m = merge_live(desired(pol), ex)
check(view(ex, keys) != view(m, keys), "missing managed label is a diff")

# checker agrees (extract the --live python block, run as subprocess)
chk = heredoc(HERE / "check-alertpolicies.sh", nth=0)
def run_checker(live_labels):
    lp = {"displayName": "synthetic", "name": "projects/p/alertPolicies/1",
          "notificationChannels": ["c"], "severity": "ERROR",
          "conditions": [{"conditionPrometheusQueryLanguage":
                          {"query": "up == 0", "duration": "60s"}}]}
    if live_labels is not None:
        lp["userLabels"] = live_labels
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
        json.dump({"policies": [pol]}, f)
    env = dict(os.environ, LIVE_JSON=json.dumps({"alertPolicies": [lp]}), FILE=f.name)
    out = subprocess.run([sys.executable, "-c", chk], env=env,
                         capture_output=True, text=True).stdout
    os.unlink(f.name)
    return out
out = run_checker({"team": "old", "priority": "p2", "owner": "x"})
check("USER-LABEL DRIFT" in out and "team" in out and "owner" not in out,
      "checker reports changed map label, ignores extra live key")
out = run_checker({"team": "ehdb", "priority": "p2", "owner": "x"})
check("USER-LABEL DRIFT" not in out, "checker clean when managed labels match")
out = run_checker({"team": "ehdb", "priority": "p4"})
check("USER-LABEL DRIFT" in out and "priority" in out,
      "checker: top-level priority (p2) wins over map priority (p4)")

# --dry-run wording: managed keys come from desired(), not the merged body
def captured(existing, merged, label_keys):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        print_merged_maps(existing, merged, label_keys)
    return buf.getvalue()

ex = live_of({"team": "old", "priority": "p2", "owner": "someone"})
desired_body = desired(pol)
repo_keys = managed_label_keys(desired_body)
m = merge_live(desired_body, ex)
out = captured(ex, m, repo_keys)
# The userLabels paragraph is what this P3 is about; alertStrategy may still
# correctly say "no live siblings" when only notificationPrompts is present.
ul = out.split("alertStrategy")[0]
check("preserved: owner" in ul,
      f"dry-run wording reports the extra live label as preserved (got {out!r})")
check("no live siblings to preserve" not in ul,
      "userLabels wording does not falsely claim no siblings when one was kept")
# the bug: keys taken from the already-merged body classify owner as managed
bug_out = captured(ex, m, managed_label_keys(m))
bug_ul = bug_out.split("alertStrategy")[0]
check("no live siblings to preserve" in bug_ul,
      "sanity: computing keys from merged body is the false wording we fixed")

ex2 = live_of({"team": "old", "priority": "p2"})
m2 = merge_live(desired(pol), ex2)
out = captured(ex2, m2, repo_keys)
check("no live siblings to preserve" in out,
      "dry-run wording when there are no extra live labels")

if fails:
    sys.exit(f"{len(fails)} check(s) failed")
print("all userLabels checks passed")
