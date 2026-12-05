#!/usr/bin/env python3
"""Pre-merge validation for noetl/ops.

noetl/ai-meta#375.  This repo had no CI at all, while holding the prod
manifests, the Helm charts and the automation playbooks -- a broken YAML
here is not a style problem, it is a deploy that fails at apply time.

Design notes, because both were learned the hard way elsewhere in the fleet:

* **Populations are DISCOVERED, never listed.**  An enumerated file list is
  itself a representation: it drifts the moment someone adds a chart, and a
  check that silently stops covering half the repo reports the same green as
  a healthy one.  (ops#252's PodMonitoring enumerated four worker names, two
  of which never existed, while omitting one that did.)

* **Every check prints its denominator, and FAILS if that denominator is
  implausible.**  "0 failures" is also what a check that examined nothing
  looks like.  Each check here asserts a non-zero population, so a broken
  glob is a red build rather than a clean one.

Helm templates are deliberately excluded from the plain-YAML check: they
carry Go template syntax and are NOT valid YAML by design.  All 36 of them
"fail" a naive yaml.safe_load, which is exactly the false-positive flood that
would get this gate switched off.  They are validated by `helm lint` instead,
which understands the templating.
"""
from __future__ import annotations
import os
import subprocess
import sys

MIN = {"yaml": 200, "shell": 15, "python": 15, "charts": 1, "iap-shell": 10, "iap-labels": 10, "iap-state": 6, "runbook-targets": 10, "server-playbooks": 6}


def tracked(*globs: str) -> list[str]:
    out = subprocess.run(["git", "ls-files", *globs], capture_output=True, text=True)
    out.check_returncode()
    return [p for p in out.stdout.split("\n") if p]


def is_helm_template(path: str) -> bool:
    """A file inside a chart's templates/ dir -- identified by a sibling
    Chart.yaml, not by matching a path pattern."""
    parts = path.split("/")
    if "templates" not in parts:
        return False
    chart_root = "/".join(parts[: parts.index("templates")])
    return os.path.exists(os.path.join(chart_root, "Chart.yaml"))


def report(name: str, population: int, failures: list[str]) -> bool:
    floor = MIN.get(name, 1)
    print(f"\n── {name}: examined {population}, failures {len(failures)}")
    if population < floor:
        print(f"   ✗ POPULATION {population} IS BELOW THE FLOOR OF {floor}.")
        print("     The check did not look at what it claims to cover -- a broken")
        print("     glob, a moved directory, or a bad checkout.  Treating a result")
        print("     computed from too few files as a pass is how a gate goes inert.")
        return False
    for f in failures:
        print(f"   ✗ {f}")
    if not failures:
        print("   ✓ clean")
    return not failures


def check_yaml() -> bool:
    try:
        import yaml
    except ImportError:
        print("── yaml: PyYAML is not installed; cannot validate")
        return False
    files = [f for f in tracked("*.yaml", "*.yml") if not is_helm_template(f)]
    skipped = len(tracked("*.yaml", "*.yml")) - len(files)
    print(f"   (excluded {skipped} Helm templates -- Go-templated, not valid YAML;"
          f" helm lint covers them)")
    failures = []
    for f in files:
        try:
            with open(f, encoding="utf-8") as fh:
                list(yaml.safe_load_all(fh))
        except Exception as exc:
            failures.append(f"{f}: {str(exc).splitlines()[0]}")
    return report("yaml", len(files), failures)


def check_charts() -> bool:
    charts = [c[: -len("/Chart.yaml")] for c in tracked("*/Chart.yaml")]
    if not subprocess.run(["which", "helm"], capture_output=True).returncode == 0:
        print("── charts: helm not on PATH; cannot validate")
        return False
    failures = []
    for c in charts:
        r = subprocess.run(["helm", "lint", c], capture_output=True, text=True)
        if r.returncode != 0:
            first = next((ln for ln in r.stdout.splitlines() if "[ERROR]" in ln), "lint failed")
            failures.append(f"{c}: {first.strip()}")
    return report("charts", len(charts), failures)


def check_shell() -> bool:
    files = tracked("*.sh")
    failures = []
    for f in files:
        r = subprocess.run(["bash", "-n", f], capture_output=True, text=True)
        if r.returncode != 0:
            failures.append(f"{f}: {r.stderr.strip().splitlines()[0] if r.stderr.strip() else 'syntax error'}")
    return report("shell", len(files), failures)


def check_python() -> bool:
    files = tracked("*.py")
    failures = []
    for f in files:
        r = subprocess.run([sys.executable, "-m", "py_compile", f], capture_output=True, text=True)
        if r.returncode != 0:
            tail = r.stderr.strip().splitlines()
            failures.append(f"{f}: {tail[-1] if tail else 'compile error'}")
    ok = report("python", len(files), failures)
    subprocess.run(["find", ".", "-name", "__pycache__", "-prune", "-exec", "rm", "-rf", "{}", "+"],
                   capture_output=True)
    return ok


def _iap_playbooks() -> list[str]:
    """Infrastructure-as-Playbook playbooks that drive kubectl: every *.yaml
    under automation/iap/kind/ (discovered)."""
    return [p for p in tracked("automation/iap/kind/*.yaml", "automation/iap/kind/**/*.yaml")]


def check_iap_shell() -> bool:
    """Every `kind: shell` block in an IaP playbook parses as bash once its
    `{{ ... }}` templates are rendered to a placeholder, and every arc points at
    a step that exists.  A shell syntax error in a provisioning playbook is
    otherwise found mid-apply, with half the stack converged."""
    import re
    import yaml
    blocks, failures = 0, []
    for f in _iap_playbooks():
        try:
            doc = yaml.safe_load(open(f))
        except yaml.YAMLError as e:
            failures.append(f"{f}: not valid YAML: {str(e).splitlines()[0]}")
            continue
        steps = doc.get("workflow") or []
        names = {s["step"] for s in steps}
        for s in steps:
            for arc in ((s.get("next") or {}).get("arcs") or []):
                if arc["step"] not in names:
                    failures.append(f"{f}: step {s['step']} -> unknown step {arc['step']}")
            tool = s.get("tool") or {}
            if tool.get("kind") != "shell":
                continue
            cmds = tool.get("cmds") or []
            for i, cmd in enumerate(cmds if isinstance(cmds, list) else [cmds]):
                blocks += 1
                rendered = re.sub(r"\{\{.*?\}\}", "X", cmd, flags=re.S)
                r = subprocess.run(["bash", "-n"], input=rendered, capture_output=True, text=True)
                if r.returncode != 0:
                    failures.append(f"{f}: step {s['step']} cmd {i}: {r.stderr.strip().splitlines()[0]}")
    return report("iap-shell", blocks, failures)


def check_iap_labels() -> bool:
    """Every object in a NoETL-provisioned stack carries the ownership labels:
    they are the inventory that drift (orphans) and destroy select on, so an
    unlabelled object is one destroy would silently leave behind."""
    import yaml
    objs, failures = 0, []
    for f in tracked("ci/manifests/log-analytics/*.yaml"):
        for d in yaml.safe_load_all(open(f)):
            if not d:
                continue
            objs += 1
            labels = (d.get("metadata") or {}).get("labels") or {}
            name = f"{f}: {d.get('kind')}/{(d.get('metadata') or {}).get('name')}"
            if labels.get("noetl.io/stack") != "log-analytics" or labels.get("app.kubernetes.io/managed-by") != "noetl":
                failures.append(f"{name}: missing noetl.io/stack / managed-by labels")
            tmpl = ((d.get("spec") or {}).get("template") or {}).get("metadata")
            if tmpl is not None and (tmpl.get("labels") or {}).get("noetl.io/stack") != "log-analytics":
                failures.append(f"{name}: pod template not labelled noetl.io/stack")
    return report("iap-labels", objs, failures)


def check_iap_state() -> bool:
    """The IaC state fold in automation/iap/kind/*.yaml keeps the semantics of
    noetl-tools `provider_state::fold_facts` (the fold `noetl provider` uses):
    applied ensure (changed|noop) and adopt (adopted) own a URN, delete
    (deleted|absent) tombstones it, `planned` never moves state, a later ensure
    revives a tombstone, and the model is scoped to one stack.  The jq program is
    extracted from the playbook itself, so the test cannot drift from the code."""
    import json
    import re
    src = open("automation/iap/kind/log_analytics.yaml").read()
    m = re.search(r"FOLD=\$\(cat <<'JQ'\n(.*?)\n\s*JQ\n", src, re.S)
    if not m:
        return report("iap-state", 0, ["FOLD program not found in log_analytics.yaml"])
    prog = "\n".join(line[10:] if line.startswith(" " * 10) else line for line in m.group(1).split("\n"))
    def f(urn, verb, outcome, stack="s", e=1, d="x"):
        return {"urn": urn, "provider": "kubernetes", "service": "core", "resource_type": "ConfigMap",
                "verb": verb, "stack": stack, "desired": {"digest": d}, "execution_id": e, "outcome": outcome}
    cases = [
        ("ensure changed owns", [f("a", "ensure", "changed")], {"a"}, set()),
        ("ensure noop owns", [f("a", "ensure", "noop")], {"a"}, set()),
        ("planned is intent only", [f("a", "ensure", "planned")], set(), set()),
        ("delete tombstones", [f("a", "ensure", "changed"), f("a", "delete", "deleted")], set(), {"a"}),
        ("absent tombstones", [f("a", "delete", "absent")], set(), {"a"}),
        ("re-ensure revives", [f("a", "ensure", "changed"), f("a", "delete", "deleted"), f("a", "ensure", "changed", e=3)], {"a"}, set()),
        ("adopt owns", [f("a", "adopt", "adopted")], {"a"}, set()),
        ("scoped to stack", [f("a", "ensure", "changed"), f("b", "ensure", "changed", stack="other")], {"a"}, set()),
        ("last desired wins", [f("a", "ensure", "changed", d="1"), f("a", "ensure", "changed", e=2, d="2")], {"a"}, set()),
    ]
    failures = []
    for name, facts, owned, tomb in cases:
        r = subprocess.run(["jq", "-s", "-c", "--arg", "stack", "s", prog],
                           input="\n".join(json.dumps(x) for x in facts), capture_output=True, text=True)
        if r.returncode != 0:
            failures.append(f"{name}: jq failed: {r.stderr.strip()[:200]}")
            continue
        model = json.loads(r.stdout)
        if set(model["owned"]) != owned or set(model["tombstoned"]) != tomb:
            failures.append(f"{name}: owned={sorted(model['owned'])} tombstoned={sorted(model['tombstoned'])}")
        if name == "last desired wins" and model["owned"]["a"]["last_desired"]["digest"] != "2":
            failures.append(f"{name}: last_desired not the newest")
    return report("iap-state", len(cases), failures)


def check_runbook_targets() -> bool:
    """noetl/ehdb#444.  A runbook an alert links to must name the workload
    that actually serves prod.  `noetl-ehdb-mirror-async.md`'s one-line revert
    said `deployment/noetl-server`; prod serves from
    `statefulset/noetl-server-rust-embedded` and the old deployments are 0/0, so
    the documented revert was a silent no-op during the 2026-11-28 alert flood.

    The serving name is read from the as-built manifest, not hardcoded here, and
    the runbooks are discovered from the alert definitions that link them:
    `gmp/rules-*.yaml`, `vmrule-*.yaml`, and `alertpolicies.json`. Widened
    after #403 to also cover the CQRS flip and state-builder wedge runbooks."""
    import re
    import yaml
    serving = None
    for d in yaml.safe_load_all(open("ci/manifests/noetl/server-rust-embedded-sts-prod.yaml")):
        if isinstance(d, dict) and d.get("kind") == "StatefulSet":
            serving = d["metadata"]["name"]
    if not serving:
        return report("runbook-targets", 0, ["no StatefulSet in server-rust-embedded-sts-prod.yaml"])
    linked: set[str] = set()
    for f in tracked("ci/manifests/noetl/gmp/rules-*.yaml", "ci/manifests/noetl/vmrule-*.yaml", "ci/monitoring/alertpolicies.json"):
        linked.update(re.findall(r"runbooks/[a-z0-9-]+\.md", open(f).read()))
    if not linked:
        return report("runbook-targets", 0, ["no alert links a runbook"])
    pat = re.compile(r"kubectl[^\n`]*?\b(deployment|deploy|statefulset|sts)[/ ](noetl-server[a-z0-9-]*)")
    refs, failures = 0, []
    for rb in sorted(linked):
        if not os.path.exists(rb):
            failures.append(f"{rb}: linked from an alert but does not exist")
            continue
        for i, line in enumerate(open(rb), 1):
            for m in pat.finditer(line):
                refs += 1
                kind, name = m.group(1), m.group(2)
                if name != serving or kind not in ("statefulset", "sts"):
                    failures.append(f"{rb}:{i}: targets {kind}/{name}; prod serves from statefulset/{serving}")
    return report("runbook-targets", refs, failures)


SERVER_PLAYBOOKS = "ci/checks/server_playbooks.txt"


def _has_key(node, key: str) -> bool:
    if isinstance(node, dict):
        return key in node or any(_has_key(v, key) for v in node.values())
    if isinstance(node, list):
        return any(_has_key(v, key) for v in node)
    return False


def server_playbook_failures(path: str, doc) -> list[str]:
    """Rules for a playbook that runs on the NoETL server: the orchestrator
    starts at a workflow step named `start`, the worker shell tool only takes
    `command:` (not `cmds:`), every arc must point at a step that exists, and
    it must not declare the local executor profile."""
    if not isinstance(doc, dict):
        return [f"{path}: not a playbook mapping"]
    steps = [s for s in (doc.get("workflow") or []) if isinstance(s, dict)]
    names = {s.get("step") for s in steps}
    failures = []
    executor = doc.get("executor")
    if isinstance(executor, dict) and executor.get("profile") == "local":
        failures.append(f"{path}: declares `executor.profile: local` but is listed as server-run")
    if "start" not in names:
        failures.append(f"{path}: no workflow step named `start` (the server orchestrator requires it)")
    if _has_key(doc, "cmds"):
        failures.append(f"{path}: has a `cmds:` key; the worker shell tool only accepts `command:`")
    for s in steps:
        for arc in ((s.get("next") or {}).get("arcs") or []):
            if isinstance(arc, dict) and arc.get("step") not in names:
                failures.append(f"{path}: step {s.get('step')} -> unknown step {arc.get('step')}")
    return failures


def check_server_playbooks() -> bool:
    """product-fix plan #11.  Server-run playbooks are listed in
    ci/checks/server_playbooks.txt (whether a playbook runs on the server is a
    deployment decision, not something the YAML says).  A listed playbook that
    lacks a `start` step fails at submit time on the server, which is how the
    GUI's Kubernetes agent (automation/agents/kubernetes/runtime) broke."""
    import yaml
    paths = []
    for line in open(SERVER_PLAYBOOKS, encoding="utf-8"):
        line = line.split("#", 1)[0].strip()
        if line:
            paths.append(line)
    failures = []
    for p in paths:
        if not os.path.exists(p):
            failures.append(f"{p}: listed in {SERVER_PLAYBOOKS} but does not exist")
            continue
        try:
            doc = yaml.safe_load(open(p, encoding="utf-8"))
        except yaml.YAMLError as e:
            failures.append(f"{p}: not valid YAML: {str(e).splitlines()[0]}")
            continue
        failures.extend(server_playbook_failures(p, doc))
    return report("server-playbooks", len(paths), failures)


def main() -> int:
    print("noetl/ops pre-merge validation (noetl/ai-meta#375)")
    results = {
        "yaml": check_yaml(),
        "charts": check_charts(),
        "shell": check_shell(),
        "python": check_python(),
        "iap-shell": check_iap_shell(),
        "iap-labels": check_iap_labels(),
        "iap-state": check_iap_state(),
        "runbook-targets": check_runbook_targets(),
        "server-playbooks": check_server_playbooks(),
    }
    print("\n" + "─" * 60)
    for name, ok in results.items():
        print(f"  {name:<8} {'OK' if ok else 'FAIL'}")
    failed = [n for n, ok in results.items() if not ok]
    if failed:
        print(f"\nFAILED: {', '.join(failed)}")
        return 1
    print("\nAll checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
