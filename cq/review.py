"""Plan review: cq questions the agent that submitted a plan, before anything runs.

Deterministic, with no AI: cq looks at the plan and at what the branch changes, and asks concrete questions.
The agent answers each one, by changing the plan (resubmit with --replace) or by saying why not, and the
answers are kept with the plan, where the user can read the agent's reasoning. A plan may also ask another chat
to review it (review: {peer: <name>}); that conversation goes through cq's messages.
"""
import json
import os
import re
import subprocess

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
AREAS = os.path.join(os.path.dirname(HERE), "prompts", "areas.yaml")
CHECKED = ("ctest", "gtest", "standalone", "tox", "vstart")


def git(repo, *args):
    r = subprocess.run(["git", "-c", "safe.directory=*", "-C", repo, *args], capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else ""


def roles(spec):
    """(base builds, builds under test). Base: what tests compare with, or builds named base*."""
    builds = spec.get("builds") or {}
    base = {t.get("compare_with") for t in spec["tests"].values() if t.get("compare_with")}
    base |= {b for b in builds if b.lower().startswith("base")}
    under = {t.get("build") for t in spec["tests"].values() if t.get("build") and t.get("build") not in base}
    return base & set(builds), under & set(builds)


def shell_cmds(t):
    """A vstart test's shell commands: its commands and its shell workloads' cmd."""
    cmds = [c for c in t.get("commands") or [] if isinstance(c, str)]
    return cmds + [w["cmd"] for w in t.get("workloads") or [] if isinstance(w, dict) and isinstance(w.get("cmd"), str)]


def unbounded_bench(cmd):
    """A rados bench write with neither a block size nor an object limit."""
    for m in re.finditer(r"\brados\b[^;&|\n]*?\bbench\b[^;&|\n]*?\bwrite\b[^;&|\n]*", cmd):
        if not re.search(r"(^|\s)(-b|--block-size|-O|--object-size|--max-objects)(\s|=|$)", m.group(0)):
            return True
    return False


def questions(spec, resolved, repo_of):
    """resolved: build name -> (tree, sha); repo_of(tree) -> git repo. Returns [{id, text}]."""
    qs = []
    tests = spec["tests"]
    specs_json = {n: json.dumps(t, sort_keys=True) for n, t in tests.items()}
    goal = (spec.get("goal") or "").strip()
    if len(goal) < 15:
        qs.append({"id": "goal", "text": "What question does this plan answer? Add a goal (e.g. 'is this backport "
                   "safe to merge into the release branch?'): every test should change your answer to it."})
    if not (spec.get("acceptance") or "").strip():
        qs.append({"id": "acceptance", "text": "What result lets you merge, and what result means 'not yet'? Add "
                   "acceptance: to the plan, or answer here."})
    base, under = roles(spec)
    if not base:
        qs.append({"id": "base", "text": "There is no base build. When a test fails, how will you tell your change's "
                   "failures from pre-existing ones? (Add a base build and compare_with: base, or say why not.)"})
    else:
        bare = sorted(n for n, t in tests.items() if t.get("kind") in CHECKED and not t.get("compare_with")
                      and t.get("build") not in base and t.get("expect", "pass") != "fail")
        if bare:
            qs.append({"id": "compare", "text": f"These tests have no compare_with: {', '.join(bare[:12])}. If one "
                       "fails, how will you know it isn't pre-existing?"})
    bench = sorted(n for n, t in tests.items() if t.get("kind") == "vstart" and not t.get("disk")
                   and any(unbounded_bench(c) for c in shell_cmds(t)))
    if bench:
        qs.append({"id": "rados-bench-ram", "text": f"{', '.join(bench[:12])}: `rados bench ... write` with no -b or "
                   "--max-objects writes 4 MiB objects as fast as it can, into a cluster in the host's RAM dir (one "
                   "wrote 21 GB per OSD in 14 s and filled /dev/shm). cq caps each OSD's block file to fit, so the "
                   "cluster goes full and the bench stalls. Add -b 4096 or --max-objects N, or disk: true, or say "
                   "why not."})
    # what the branch changes, against base
    changed, commits = [], ""
    if len(base) == 1 and under:
        b = next(iter(base))
        btree, bsha = resolved[b]
        repo = repo_of(btree)
        for u in sorted(under):
            usha = resolved[u][1]
            changed += git(repo, "diff", "--name-only", f"{bsha}...{usha}").split()
            commits += git(repo, "log", "--format=%s%n%b", f"{bsha}..{usha}")
        changed = sorted(set(changed))
    if changed:
        try:
            areas = yaml.safe_load(open(AREAS)) or []
        except OSError:
            areas = []
        alltext = " ".join(specs_json.values())
        for a in areas:
            hit = [f for f in changed if any((re.match(p, f) if p.startswith("^") else f.startswith(p))
                                            for p in a["paths"])]
            if not hit:
                continue
            if any(re.search(c, alltext) for c in a.get("covered_by", [])):
                continue
            qs.append({"id": f"area-{a['name']}", "text": f"The branch changes {len(hit)} file(s) under "
                       f"{a['name']} ({', '.join(hit[:4])}{'...' if len(hit) > 4 else ''}), and no test in the plan "
                       f"looks like it covers them. Suggested: {a['suggest']}. Add tests, or say why not."})
        if re.search(r"\bfix|Fixes:|tracker\.ceph\.com/issues", commits, re.I) and \
                not any(t.get("expect") == "fail" for t in tests.values()):
            qs.append({"id": "reproducer", "text": "The commits say they fix something, but no test has "
                       "expect: fail. Which test fails without the fix? (A test with expect: fail on the base build, "
                       "script_from your branch if it is new, shows the fix is what makes it pass.)"})
        if any(f.startswith(("src/os/bluestore", "src/osd/")) for f in changed):
            vs = [n for n, t in tests.items() if t.get("kind") == "vstart"]
            if vs and not any(tests[n].get("disk") for n in vs):
                qs.append({"id": "disk", "text": "The branch changes OSD/BlueStore code and every cluster here runs "
                           "in RAM, which hides commit and crash races. Should one run with disk: true?"})
    elif base and under:
        qs.append({"id": "diff", "text": "cq could not diff the base against the builds under test (several bases, "
                   "or refs it can't compare). Which commits does this plan test, and which areas do they touch?"})
    return qs


def summary(plan_name, spec, rv):
    lines = [f"Plan {plan_name}: {spec.get('goal') or '(no goal)'}",
             f"builds: " + ", ".join(f"{n}={b.get('tree')}@{b.get('ref')}" for n, b in (spec.get('builds') or {}).items()),
             "tests: " + ", ".join(f"{n} ({t.get('kind')})" for n, t in spec["tests"].items()), ""]
    for q in rv.get("questions", []):
        lines.append(f"Q {q['id']}: {q['text']}")
        lines.append(f"A: {rv.get('answers', {}).get(q['id'], '(not answered)')}")
    return "\n".join(lines)
