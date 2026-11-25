"""Test plans: validate a plan spec, resolve refs, expand globs, and write builds/tests rows."""
import fnmatch
import os
import re
import subprocess
import time

from .db import jdump

KINDS = {
    "shell": {"required": ["cmd"], "optional": ["cwd", "env"]},
    "ctest": {"required": [], "optional": ["regex", "exclude", "jobs", "env"]},
    "gtest": {"required": ["binary"], "optional": ["filter", "args", "repeat", "env"]},
    "standalone": {"required": ["script"], "optional": ["function", "functions", "script_from", "env"]},
    "vstart": {"required": ["workloads"], "optional": ["mons", "osds", "mgrs", "mdss", "disk", "pools", "commands",
                                                       "options", "retries", "env", "keep_on_fail"]},
}
WORKLOADS = {"gtest": ["binary"], "io_sequence": [], "shell": ["cmd"]}
COMMON = ["kind", "build", "timeout", "expect", "compare_with", "alone", "priority"]


class PlanError(Exception):
    pass


def git(repo, *args):
    r = subprocess.run(["git", "-c", "safe.directory=*", "-C", repo, *args], capture_output=True, text=True)
    if r.returncode:
        raise PlanError(f"git {' '.join(args)} in {repo}: {r.stderr.strip()[:300]}")
    return r.stdout


def tree_repo(site, tree):
    t = site.trees.get(tree)
    if not t:
        raise PlanError(f"unknown tree {tree!r}; this site has: {', '.join(sorted(site.trees)) or '(none)'}")
    repo = t["repo"] or (os.path.dirname(t["external_build"].rstrip("/")) if t["external_build"] else None)
    if not repo:
        raise PlanError(f"tree {tree!r} has neither repo nor external_build in site.yaml")
    return repo


def resolve(site, tree, ref):
    repo = tree_repo(site, tree)
    t = site.trees[tree]
    if t["external_build"] and ref in (None, "", "HEAD", "@build"):
        return git(repo, "rev-parse", "HEAD").strip()
    return git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}").strip()


def expand_scripts(site, tree, sha, pattern):
    """qa/standalone/<pattern> -> concrete script paths at that commit (one test per script)."""
    if not any(c in pattern for c in "*?["):
        return [pattern]
    repo = tree_repo(site, tree)
    d = os.path.dirname(pattern)
    names = git(repo, "ls-tree", "--name-only", sha, f"qa/standalone/{d}/").split()
    out = sorted(n[len("qa/standalone/"):] for n in names
                 if n.endswith(".sh") and fnmatch.fnmatch(n[len("qa/standalone/"):], pattern))
    if not out:
        raise PlanError(f"standalone glob {pattern!r} matches nothing at {sha[:11]}")
    return out


def validate(spec):
    if not isinstance(spec, dict):
        raise PlanError("a plan is a mapping with name, builds and tests")
    for k in ("name", "builds", "tests"):
        if k not in spec:
            raise PlanError(f"plan is missing {k!r}")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", str(spec["name"])):
        raise PlanError("plan name: letters, digits, . _ - (up to 64)")
    refs = spec.get("refs") or {}
    for bname, b in spec["builds"].items():
        if not isinstance(b, dict) or "tree" not in b:
            raise PlanError(f"build {bname!r} needs a tree")
        if "ref" not in b and "sha" not in b and b.get("ref") is None:
            b.setdefault("ref", "HEAD")
        if b.get("ref") in refs:
            b["ref_name"] = b["ref"]
            b["ref"] = refs[b["ref"]]
    for tname, t in spec["tests"].items():
        if not isinstance(t, dict):
            raise PlanError(f"test {tname!r} must be a mapping")
        kind = t.get("kind")
        if kind not in KINDS:
            raise PlanError(f"test {tname!r}: kind must be one of {', '.join(KINDS)} (phase 1)")
        if t.get("build") not in spec["builds"]:
            raise PlanError(f"test {tname!r}: build {t.get('build')!r} is not in builds")
        for r in KINDS[kind]["required"]:
            if r not in t:
                raise PlanError(f"test {tname!r} ({kind}) needs {r!r}")
        unknown = set(t) - set(COMMON) - set(KINDS[kind]["required"]) - set(KINDS[kind]["optional"])
        if unknown:
            raise PlanError(f"test {tname!r}: unknown keys {sorted(unknown)}")
        if t.get("expect", "pass") not in ("pass", "fail"):
            raise PlanError(f"test {tname!r}: expect is pass or fail")
        cw = t.get("compare_with")
        if cw and cw not in spec["builds"]:
            raise PlanError(f"test {tname!r}: compare_with {cw!r} is not a build")
        if kind == "vstart":
            for i, w in enumerate(t["workloads"]):
                wt = w.get("type") if isinstance(w, dict) else None
                if wt not in WORKLOADS:
                    raise PlanError(f"test {tname!r} workload {i}: type must be one of {', '.join(WORKLOADS)}")
                for r in WORKLOADS[wt]:
                    if r not in w:
                        raise PlanError(f"test {tname!r} workload {i} ({wt}) needs {r!r}")
        sf = t.get("script_from")
        if sf and sf not in spec["builds"]:
            raise PlanError(f"test {tname!r}: script_from {sf!r} is not a build")
    return spec


def load_into_db(db, site, client, spec, priority=2):
    """Create the plan, its builds and tests. Returns the plan id. Replaces nothing: names must be new."""
    validate(spec)
    if db.one("SELECT id FROM plans WHERE client_id=? AND name=?", client["id"], spec["name"]):
        raise PlanError(f"you already have a plan named {spec['name']!r}; use plan add-test / plan edit, "
                        "or another name")
    now = time.time()
    builds = {}
    resolved = {}
    for bname, b in spec["builds"].items():
        sha = b.get("sha") or resolve(site, b["tree"], b.get("ref"))
        resolved[bname] = (b["tree"], sha)
    with db.tx():
        pid = db.x("INSERT INTO plans(client_id, uid, name, goal, spec, priority, created) VALUES (?,?,?,?,?,?,?)",
                   client["id"], client["uid"], spec["name"], spec.get("goal"), jdump(spec), priority, now)
        for bname, b in spec["builds"].items():
            tree, sha = resolved[bname]
            builds[bname] = db.x(
                "INSERT INTO builds(plan_id, uid, name, tree, ref, sha, flavour, shared) VALUES (?,?,?,?,?,?,?,?)",
                pid, client["uid"], bname, tree, b.get("ref_name") or b.get("ref"), sha,
                b.get("flavour", "default"), 1 if b.get("shared") else 0)
        for tname, t in spec["tests"].items():
            tree, sha = resolved[t["build"]]
            names = [(tname, t)]
            if t["kind"] == "standalone":
                src_tree, src_sha = resolved[t.get("script_from") or t["build"]]
                scripts = expand_scripts(site, src_tree, src_sha, t["script"])
                if len(scripts) == 1:
                    names = [(tname, dict(t, script=scripts[0]))]     # a glob with one match: the real path
                else:
                    names = []
                    for s in scripts:
                        tt = dict(t, script=s)
                        names.append((f"{tname}/{os.path.basename(s)[:-3]}", tt))
            for n, tt in names:
                add_test(db, pid, n, tt, builds, priority, now)
    db.event("plan", f"plan {spec['name']} submitted: {len(spec['builds'])} builds, "
             f"{db.one('SELECT count(*) c FROM tests WHERE plan_id=?', pid)['c']} tests",
             uid=client["uid"], plan_id=pid)
    return pid


def add_test(db, pid, name, t, builds, priority, now):
    if t.get("script_from"):
        t = dict(t, script_from_build=builds[t["script_from"]])
    tid = db.x("INSERT INTO tests(plan_id, name, kind, spec, build_id, expect, compare_with, status, priority, "
               "created, alone) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
               pid, name, t["kind"], jdump(t), builds[t["build"]], t.get("expect", "pass"),
               t.get("compare_with"), "queued", t.get("priority", priority), now, 1 if t.get("alone") else 0)
    db.x("INSERT INTO attempts(test_id, n, uid, build_id, status, queued) "
         "SELECT ?, 1, uid, ?, 'queued', ? FROM plans WHERE id=?", tid, builds[t["build"]], now, pid)
    return tid
