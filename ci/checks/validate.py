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
import math
import os
import subprocess
import sys

MIN = {"yaml": 200, "shell": 15, "python": 15, "charts": 1, "iap-shell": 10, "iap-labels": 10, "iap-state": 6, "runbook-targets": 10, "retry-blocks": 100, "server-playbooks": 6, "retired-framework": 100}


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
        # A chart with `required` values ships ci/lint-values.yaml (the helm
        # chart-testing convention) so lint can render it.
        lint_values = os.path.join(c, "ci", "lint-values.yaml")
        extra = ["-f", lint_values] if os.path.exists(lint_values) else []
        r = subprocess.run(["helm", "lint", c, *extra], capture_output=True, text=True)
        if r.returncode != 0:
            first = next((ln for ln in r.stdout.splitlines() if "[ERROR]" in ln), "lint failed")
            failures.append(f"{c}: {first.strip()}")
    return report("charts", len(charts), failures)


GATEWAY_CHART = "automation/helm/gateway"
_KV = "kv.example.invalid:9107"
_FEED = "feed.example.invalid:9105"


def _render_gateway(*sets: str) -> subprocess.CompletedProcess:
    args = ["helm", "template", "t", GATEWAY_CHART]
    for s in sets:
        args += ["--set-string" if s.startswith("str:") else "--set", s.removeprefix("str:")]
    return subprocess.run(args, capture_output=True, text=True)


def _gateway_env(rendered: str) -> dict[str, str] | None:
    import yaml
    for d in yaml.safe_load_all(rendered):
        if isinstance(d, dict) and d.get("kind") == "Deployment":
            c = d["spec"]["template"]["spec"]["containers"][0]
            return {e["name"]: e.get("value") for e in c.get("env") or []}
    return None


def check_gateway_chart() -> bool:
    """product-fix plan #1.  The gateway chart defaulted GATEWAY_AUTH_BYPASS to "true"
    (any non-guest token becomes admin user 0) and never rendered the EHDB
    addresses gateway v3.22 needs at startup.  Pin the fixed contract:
    bypass is off by default and needs an explicit DEV ONLY acknowledgement
    whatever the Service type, both EHDB addresses are required, and the
    retired NATS env is gone."""
    if subprocess.run(["which", "helm"], capture_output=True).returncode != 0:
        print("── gateway-chart: helm not on PATH; cannot validate")
        return False
    addrs = (f"str:env.kvAddr={_KV}", f"str:env.eventFeedAddr={_FEED}")
    ack_err = "allowInsecureAuthBypass"
    cases: list[tuple[str, tuple[str, ...], dict[str, str] | None, str | None]] = [
        # (name, --set args, expected env subset, expected failure substring)
        ("default render", addrs,
         {"GATEWAY_AUTH_BYPASS": "false", "NOETL_KV_ADDR": _KV, "NOETL_EVENT_FEED_ADDR": _FEED}, None),
        ("bypass without ack fails", (*addrs, "env.authBypass=true"), None, ack_err),
        ("bypass string without ack fails", (*addrs, "str:env.authBypass=true"), None, ack_err),
        ("bypass '1' without ack fails", (*addrs, "str:env.authBypass=1"), None, ack_err),
        ("bypass without ack fails on NodePort",
         (*addrs, "env.authBypass=true", "service.type=NodePort", "service.nodePort=30090"), None, ack_err),
        ("bypass without ack fails on ClusterIP",
         (*addrs, "env.authBypass=true", "service.type=ClusterIP"), None, ack_err),
        ("bypass with ack renders true",
         (*addrs, "str:env.authBypass=true", "allowInsecureAuthBypass=true"), {"GATEWAY_AUTH_BYPASS": "true"}, None),
        ("explicit false renders false", (*addrs, "env.authBypass=false"), {"GATEWAY_AUTH_BYPASS": "false"}, None),
        ("missing kvAddr fails", (addrs[1],), None, "env.kvAddr is required"),
        ("missing eventFeedAddr fails", (addrs[0],), None, "env.eventFeedAddr is required"),
        ("empty kvAddr fails", ("str:env.kvAddr=", addrs[1]), None, "env.kvAddr is required"),
        # Fixtures mirroring the in-repo callers' value sets.
        ("caller: kind dev (automation/infrastructure/gateway.yaml)",
         (*addrs, "str:env.authBypass=true", "allowInsecureAuthBypass=true",
          "service.type=NodePort", "service.nodePort=30090"), {"GATEWAY_AUTH_BYPASS": "true"}, None),
        ("caller: IAP GKE with defaults (no EHDB writer) refuses to render",
         ("str:env.authBypass=false", "str:env.kvAddr=", "str:env.eventFeedAddr=",
          "service.type=LoadBalancer", "ingress.enabled=true"), None, "is required"),
        ("caller: IAP GKE with addresses", (*addrs, "str:env.authBypass=false",
          "service.type=ClusterIP", "ingress.enabled=true"), {"GATEWAY_AUTH_BYPASS": "false"}, None),
    ]
    failures = []
    for name, sets, want_env, want_err in cases:
        r = _render_gateway(*sets)
        if want_err is not None:
            if r.returncode == 0:
                failures.append(f"{name}: rendered, expected failure containing {want_err!r}")
            elif want_err not in r.stderr:
                failures.append(f"{name}: failed with {r.stderr.strip()[:200]!r}, expected {want_err!r}")
            continue
        if r.returncode != 0:
            failures.append(f"{name}: render failed: {r.stderr.strip()[:200]}")
            continue
        env = _gateway_env(r.stdout)
        if env is None:
            failures.append(f"{name}: no Deployment in render")
            continue
        for k, v in (want_env or {}).items():
            if env.get(k) != v:
                failures.append(f"{name}: {k}={env.get(k)!r}, expected {v!r}")
        nats = sorted(k for k in env if k.startswith("NATS_"))
        if nats:
            failures.append(f"{name}: retired NATS env still rendered: {', '.join(nats)}")
    return report("gateway-chart", len(cases), failures)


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


RETIRED_FRAMEWORK = "framework: noetl is retired; use kind: playbook with return_result"


def _retired_framework_lines(text: str) -> list[int]:
    """1-based line numbers of every mapping entry whose key is `framework`
    and whose value is the scalar `noetl`, judged on the PARSED YAML node graph
    (any quoting, `!!str` tags, flow or block style, anchors) rather than on
    the source text, so a block scalar that merely mentions the phrase is not
    a hit.  A document that does not parse raises; the caller reports it."""
    import yaml
    hits: set[int] = set()
    seen: set[int] = set()
    stack = [n for n in yaml.compose_all(text, Loader=yaml.SafeLoader) if n is not None]
    while stack:
        node = stack.pop()
        if id(node) in seen:  # aliases share node objects
            continue
        seen.add(id(node))
        if isinstance(node, yaml.MappingNode):
            for key, value in node.value:
                if (isinstance(key, yaml.ScalarNode) and isinstance(value, yaml.ScalarNode)
                        and key.value.strip() == "framework"
                        and value.value.strip().lower() == "noetl"):
                    hits.add(key.start_mark.line + 1)
                stack.extend((key, value))
        elif isinstance(node, yaml.SequenceNode):
            stack.extend(node.value)
    return sorted(hits)


def _retired_framework_template_lines(text: str) -> list[int]:
    """Text-level counterpart for Helm templates, which are Go-templated and
    do not parse as YAML.  Flags `framework:` followed by optional quotes and
    `noetl` (case-insensitive) on any non-comment line."""
    import re
    pat = re.compile(r"""(?<![\w-])["']?framework["']?\s*:\s*["']?noetl(?![\w-])""",
                     re.IGNORECASE)
    return [i for i, line in enumerate(text.splitlines(), 1)
            if not line.lstrip().startswith("#") and pat.search(line)]


def _retired_framework_files() -> tuple[list[str], list[str]]:
    """(parsed-YAML files, Helm-template files) the retirement lint covers.
    Together they are every tracked YAML file under automation/, plus the
    charts' `.tpl` partials."""
    yaml_files, templates = [], []
    for f in tracked("automation/*.yaml", "automation/*.yml"):
        (templates if is_helm_template(f) else yaml_files).append(f)
    templates += [f for f in tracked("automation/*.tpl") if is_helm_template(f)]
    return yaml_files, templates


def check_retired_framework() -> bool:
    """Product-fix plan #9.  `kind: agent` with `framework: noetl` is retired: the Rust
    worker's agent tool only knows claude / claude-code / remote, so such a step
    fails at dispatch.  Sub-playbook calls use `kind: playbook` with
    `return_result: true` (and an explicit `result_step`) instead."""
    try:
        import yaml  # noqa: F401
    except ImportError:
        print("── retired-framework: PyYAML is not installed; cannot validate")
        return False
    # Positive/negative controls, so a detector regression is a red build
    # rather than a check that silently matches nothing.
    controls = {
        "tool:\n  framework: noetl\n": [2],
        "tool: { kind: agent, framework: 'noetl' }\n": [1],
        'tool: {"framework": noetl}\n': [1],
        '"framework": noetl\n': [1],
        "framework: !!str noetl\n": [1],
        "framework: NoETL\n": [1],
        "a: &t {framework: noetl}\nb: *t\n": [1],
        "steps:\n  - tool:\n      kind: agent\n      framework: noetl\n": [4],
        "doc: one\n---\nframework: noetl\n": [3],
        "# framework: noetl (retired)\nx: 1\n": [],
        "desc: |\n  framework: noetl is retired\n": [],
        "desc: 'framework: noetl'\n": [],
        "framework: noetl_v2\n": [],
        "framework: claude\n": [],
        "frameworks: noetl\n": [],
    }
    failures = []
    for s, want in controls.items():
        try:
            got = _retired_framework_lines(s)
        except Exception as exc:
            got = f"error: {exc}"
        if got != want:
            failures.append(f"self-test: {s!r} -> {got}, want {want}")
    template_controls = {
        "tool:\n  framework: noetl\n": [2],
        "  framework: \"noetl\"\n": [1],
        "  framework: 'NoETL'  # retired\n": [1],
        "tool: {kind: agent, framework: noetl}\n": [1],
        "{{- if .Values.x }}\n  framework: noetl\n{{- end }}\n": [2],
        "# framework: noetl (retired)\n": [],
        "    # framework: noetl\n": [],
        "framework: noetl_v2\n": [],
        "framework: noetl-next\n": [],
        "frameworks: noetl\n": [],
        "my-framework: noetl\n": [],
        "framework: {{ .Values.framework }}\n": [],
    }
    for s, want in template_controls.items():
        got = _retired_framework_template_lines(s)
        if got != want:
            failures.append(f"self-test (template): {s!r} -> {got}, want {want}")
    files, templates = _retired_framework_files()
    # Discovery regression: every tracked automation/ YAML file must land in
    # exactly one bucket, so no file (e.g. a Helm template) escapes the lint.
    every = set(tracked("automation/*.yaml", "automation/*.yml"))
    covered = set(files) | set(templates)
    if every - covered:
        failures.append(f"discovery: uncovered files {sorted(every - covered)}")
    if set(files) & set(templates):
        failures.append(f"discovery: files in both buckets {sorted(set(files) & set(templates))}")
    if any(is_helm_template(f) for f in files):
        failures.append("discovery: a Helm template was routed to the YAML parser")
    for f in templates:
        with open(f, encoding="utf-8") as fh:
            for ln in _retired_framework_template_lines(fh.read()):
                failures.append(f"{f}:{ln}: {RETIRED_FRAMEWORK}")
    for f in files:
        with open(f, encoding="utf-8") as fh:
            try:
                lines = _retired_framework_lines(fh.read())
            except Exception as exc:
                failures.append(f"{f}: cannot parse YAML: {str(exc).splitlines()[0]}")
                continue
        for ln in lines:
            failures.append(f"{f}:{ln}: {RETIRED_FRAMEWORK}")
    return report("retired-framework", len(files) + len(templates), failures)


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


# Tool-level `retry:` contract (product-fix plan #8).  Mirrors the noetl
# server's registration check (catalog `tool_retry_findings`, errors only),
# which is itself aligned key for key with the noetl-tools parser
# (`RetryConfig::from_value`).  Since the tools engine now really retries, a
# block the parser refuses fails the playbook at register/run time; catch it
# here before merge instead.
RETRY_ALLOWED_KEYS = (
    "max_retries", "max_attempts",
    "initial_delay_ms", "initial_delay", "backoff_seconds", "backoff",
    "max_delay_ms", "max_delay",
    "backoff_multiplier", "retry_on_status", "retry_on",
)
# Keys the parser names explicitly as unsupported (policy rules do this).
RETRY_POLICY_ONLY_KEYS = frozenset({"retry_when", "stop_when"})
RETRY_BACKOFF_MODES = frozenset({"exponential", "linear", "fixed", "constant"})
# `connection` / `connection_error` are aliases for http, io and database.
RETRY_ON_CATEGORIES = (
    "timeout", "http", "database", "io", "process", "execution",
    "connection", "connection_error",
)
# Kinds that start a child execution: a retry there would start another child
# playbook/agent run, so the server refuses it.
RETRY_FORBIDDEN_KINDS = frozenset({"playbook", "playbooks", "agent"})


def _is_template(v) -> bool:
    return isinstance(v, str) and "{{" in v


def _retry_f64(v):
    """A finite, non-negative number; numeric strings count (tools `as_f64`)."""
    if isinstance(v, bool):
        return None
    try:
        if isinstance(v, (int, float)):
            n = float(v)
        elif isinstance(v, str):
            n = float(v.strip())
        else:
            return None
    except (ValueError, OverflowError):
        # OverflowError: an int too large for a float (e.g. 10**400) is not a
        # finite f64, so tools rejects it too.
        return None
    return n if math.isfinite(n) and n >= 0 else None


U64_MAX = 2**64 - 1


def _retry_u64(v):
    """A non-negative integer that fits a u64; integral floats and numeric
    strings count.  Mirrors the server's `retry_u64` (catalog.rs): an in-range
    integer is taken as is, anything else must be an integral finite number
    `<= u64::MAX as f64` (which is 2**64 after rounding; the Rust cast then
    saturates to u64::MAX)."""
    if isinstance(v, int) and not isinstance(v, bool):
        if 0 <= v <= U64_MAX:
            return v
        if v < 0:
            return None
        try:  # an over-range YAML integer is read as a float by the server
            v = float(v)
        except OverflowError:
            return None
    n = _retry_f64(v)
    if n is None or n != int(n) or n > float(U64_MAX):
        return None
    return min(int(n), U64_MAX)


def _retry_list(v) -> list:
    return v if isinstance(v, list) else [v]


def _backoff_strategy(v) -> bool:
    return isinstance(v, str) and v.strip().lower() in RETRY_BACKOFF_MODES


def _retry_value_problem(key: str, v):
    """Type-check one retry value; None when acceptable (templates always are)."""
    if _is_template(v):
        return None
    if key in ("max_retries", "max_attempts", "initial_delay_ms", "max_delay_ms"):
        return None if _retry_u64(v) is not None else "must be a non-negative integer"
    if key in ("initial_delay", "backoff_seconds", "max_delay"):
        return None if _retry_f64(v) is not None else "must be a non-negative number"
    if key == "backoff_multiplier":
        n = _retry_f64(v)
        return None if n is not None and n >= 1 else "must be a number >= 1"
    if key == "backoff":
        if _backoff_strategy(v) or _retry_f64(v) is not None:
            return None
        return "must be a number of seconds or one of exponential, linear, fixed"
    if key == "retry_on_status":
        for i in _retry_list(v):
            code = None if _is_template(i) else _retry_u64(i)
            if not _is_template(i) and not (code is not None and 100 <= code <= 599):
                return "entries must be HTTP status codes (100-599)"
        return None
    if key == "retry_on":
        for i in _retry_list(v):
            if _is_template(i):
                continue
            if not isinstance(i, str):
                return "entries must be strings"
            c = i.strip().lower()
            if c not in RETRY_ON_CATEGORIES:
                return f"has unknown category '{c}'; expected one of {', '.join(RETRY_ON_CATEGORIES)}"
    return None


def _retry_slot(key: str, v):
    """Which mutually exclusive setting `key` fills (tools `claim`).  A
    strategy-name or templated `backoff` does not set the delay."""
    if key in ("max_retries", "max_attempts"):
        return "retry count"
    if key in ("initial_delay_ms", "initial_delay", "backoff_seconds"):
        return "initial delay"
    if key == "backoff" and not _backoff_strategy(v) and not _is_template(v):
        return "initial delay"
    if key in ("max_delay_ms", "max_delay"):
        return "max delay"
    return None


def retry_block_errors(kind, retry) -> list[str]:
    """Problems with one tool-level `retry:` value on a tool of `kind`.
    `retry: null` means no retry and is clean."""
    if retry is None:
        return []
    errs = []
    if isinstance(kind, str) and kind.lower() in RETRY_FORBIDDEN_KINDS:
        errs.append(f"retry is not allowed on kind '{kind}' (it would re-start a child execution)")
    if isinstance(retry, dict):
        slots: dict[str, str] = {}
        for k, v in retry.items():
            key = str(k)
            if key in RETRY_POLICY_ONLY_KEYS:
                errs.append(f"retry.{key} is not supported on a tool retry: block; "
                            "use a policy rule (spec.policy.rules with then: do: retry)")
                continue
            if key not in RETRY_ALLOWED_KEYS:
                errs.append(f"unknown retry key '{key}'; allowed: {', '.join(RETRY_ALLOWED_KEYS)}")
                continue
            problem = _retry_value_problem(key, v)
            if problem:
                errs.append(f"retry.{key} {problem}")
            slot = _retry_slot(key, v)
            if slot is None:
                continue
            if slot in slots:
                hint = " (max_attempts = total runs = max_retries + 1)" if slot == "retry count" else ""
                errs.append(f"retry keys '{slots[slot]}' and '{key}' both set the {slot}; use only one{hint}")
            else:
                slots[slot] = key
    elif _is_template(retry):
        pass  # only known after rendering on the worker
    elif isinstance(retry, (bool, int, float)):
        errs.append(f"retry: {retry!r} is not supported; write a mapping, e.g. "
                    "retry: {max_attempts: 3} (total runs) or retry: {max_retries: 2}; "
                    "omit retry: for none")
    else:
        errs.append(f"retry must be a mapping, got {type(retry).__name__}")
    return errs


def find_tool_retry_blocks(node, path: str = "$"):
    """Yield (path, kind, retry) for every mapping that carries both `kind`
    and `retry` -- a tool definition, wherever it is nested (step `tool:`,
    tool lists, loop bodies).  Policy rules (`do: retry`) have `retry` as a
    value, not a key, so they are never matched."""
    if isinstance(node, dict):
        if "retry" in node and "kind" in node:
            yield f"{path}.retry", node.get("kind"), node["retry"]
        for k, v in node.items():
            yield from find_tool_retry_blocks(v, f"{path}.{k}")
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from find_tool_retry_blocks(v, f"{path}[{i}]")


def check_retry_blocks() -> bool:
    import yaml
    files = tracked("automation/*.yaml", "automation/**/*.yaml", "automation/*.yml", "automation/**/*.yml")
    blocks, failures = 0, []
    for f in files:
        try:
            docs = list(yaml.safe_load_all(open(f, encoding="utf-8")))
        except yaml.YAMLError:
            continue  # the yaml check reports parse errors
        for d in docs:
            for where, kind, retry in find_tool_retry_blocks(d):
                blocks += 1
                failures.extend(f"{f}: {where} (kind {kind}): {e}" for e in retry_block_errors(kind, retry))
    print(f"   ({blocks} tool-level retry: blocks found)")
    return report("retry-blocks", len(files), failures)


def main() -> int:
    print("noetl/ops pre-merge validation (noetl/ai-meta#375)")
    results = {
        "yaml": check_yaml(),
        "charts": check_charts(),
        "gateway-chart": check_gateway_chart(),
        "shell": check_shell(),
        "python": check_python(),
        "iap-shell": check_iap_shell(),
        "iap-labels": check_iap_labels(),
        "iap-state": check_iap_state(),
        "runbook-targets": check_runbook_targets(),
        "retired-framework": check_retired_framework(),
        "server-playbooks": check_server_playbooks(),
        "retry-blocks": check_retry_blocks(),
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
