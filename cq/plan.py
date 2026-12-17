"""Test plans: validate a plan spec, resolve refs, expand globs, and write builds/tests rows."""
import fnmatch
import json
import os
import re
import subprocess
import time

from .db import jdump

KINDS = {
    "shell": {"required": ["cmd"], "optional": ["cwd", "env"]},
    "ctest": {"required": [], "optional": ["regex", "exclude", "jobs", "env"]},
    "gtest": {"required": ["binary"], "optional": ["filter", "args", "repeat", "env"]},
    "standalone": {"required": ["script"], "optional": ["function", "functions", "script_from", "env", "disk"]},
    "tox": {"required": [], "optional": ["dir", "envs", "posargs", "paths", "env"]},
    "kvm": {"required": ["cmd"], "optional": ["env", "cleanup", "harness_ref", "harness_base", "kernel", "cluster_log",
                                              "cluster_log_check", "log_ignorelist", "log_ignorelist_from"]},
    "vstart": {"required": ["workloads"], "optional": ["mons", "osds", "mgrs", "mdss", "disk", "pools", "commands",
                                                       "options", "retries", "env", "keep_on_fail",
                                                       "cluster_log_check", "log_ignorelist", "log_ignorelist_from",
                                                       "crimson", "crimson_smp", "objectstore", "vstart_args",
                                                       "valgrind", "valgrind_from", "valgrind_suppressions",
                                                       "expect_valgrind_errors", "valgrind_stop_timeout",
                                                       "valgrind_env_shim"]},
}
OBJECTSTORES = ("bluestore", "memstore", "cyanstore", "seastore")    # vstart.sh --<name>
CRIMSON_ONLY = ("cyanstore", "seastore")
WORKLOADS = {"gtest": ["binary"], "io_sequence": [], "shell": ["cmd"]}
VALGRIND_DAEMONS = ("mon", "osd", "mgr", "mds")    # vstart.sh --valgrind_<type>
COMMON = ["kind", "build", "timeout", "expect", "compare_with", "alone", "priority", "why", "known_cores"]
NO_BUILD_OK = ("shell", "kvm")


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
    for k in ("name", "tests"):
        if k not in spec:
            raise PlanError(f"plan is missing {k!r}")
    spec.setdefault("builds", {})
    for k in spec:
        if k not in ("name", "goal", "refs", "builds", "tests", "sequence", "known_failures", "review", "acceptance"):
            raise PlanError(f"unknown plan key {k!r}")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", str(spec["name"])):
        raise PlanError("plan name: letters, digits, . _ - (up to 64)")
    refs = spec.get("refs") or {}
    for bname, b in spec["builds"].items():
        if not isinstance(b, dict) or "tree" not in b:
            raise PlanError(f"build {bname!r} needs a tree")
        if "ref" not in b and "sha" not in b and b.get("ref") is None:
            b.setdefault("ref", "HEAD")
        for k in ("targets", "accept_failed", "cmake_args"):
            v = b.get(k)
            if v is not None and (not isinstance(v, list) or not v or not all(isinstance(x, str) and x for x in v)):
                raise PlanError(f"build {bname!r}: {k} must be a non-empty list of strings, e.g. {k}: [bin/ceph-osd]")
        if b.get("ref") in refs:
            b["ref_name"] = b["ref"]
            b["ref"] = refs[b["ref"]]
    for tname, t in spec["tests"].items():
        if not isinstance(t, dict):
            raise PlanError(f"test {tname!r} must be a mapping")
        kind = t.get("kind")
        if kind not in KINDS:
            raise PlanError(f"test {tname!r}: kind must be one of {', '.join(KINDS)} (phase 1)")
        if t.get("build") is None and kind in NO_BUILD_OK:
            pass
        elif t.get("build") not in spec["builds"]:
            raise PlanError(f"test {tname!r}: build {t.get('build')!r} is not in builds")
        for r in KINDS[kind]["required"]:
            if r not in t:
                raise PlanError(f"test {tname!r} ({kind}) needs {r!r}")
        unknown = set(t) - set(COMMON) - set(KINDS[kind]["required"]) - set(KINDS[kind]["optional"])
        if unknown:
            raise PlanError(f"test {tname!r}: unknown keys {sorted(unknown)}" +
                            (" (valgrind runs daemons of kind: vstart tests)" if any("valgrind" in k for k in unknown)
                             else ""))
        if t.get("expect", "pass") not in ("pass", "fail"):
            raise PlanError(f"test {tname!r}: expect is pass or fail")
        cw = t.get("compare_with")
        if cw and cw not in spec["builds"]:
            raise PlanError(f"test {tname!r}: compare_with {cw!r} is not a build")
        if kind == "vstart":
            if "crimson" in t and not isinstance(t["crimson"], bool):
                raise PlanError(f"test {tname!r}: crimson is true or false")
            smp = t.get("crimson_smp")
            if smp is not None and (not isinstance(smp, int) or isinstance(smp, bool) or smp < 1):
                raise PlanError(f"test {tname!r}: crimson_smp is a number of reactor cores per OSD (1 or more)")
            os_ = t.get("objectstore")
            if os_ is not None and os_ not in OBJECTSTORES:
                raise PlanError(f"test {tname!r}: objectstore is one of {', '.join(OBJECTSTORES)}")
            if os_ in CRIMSON_ONLY and not t.get("crimson"):
                raise PlanError(f"test {tname!r}: objectstore {os_} needs crimson: true")
            va = t.get("vstart_args")
            if va is not None and (not isinstance(va, list) or not all(isinstance(x, str) and x for x in va)):
                raise PlanError(f"test {tname!r}: vstart_args is a list of vstart.sh arguments, e.g. [--msgr2]")
            vg = t.get("valgrind")
            if vg is not None and not (isinstance(vg, dict) and vg and set(vg) <= set(VALGRIND_DAEMONS) and all(
                    isinstance(a, list) and a and all(isinstance(x, str) and x.startswith("--") for x in a)
                    for a in vg.values())):
                raise PlanError(f"test {tname!r}: valgrind is {{<daemon type>: [<valgrind args>]}} for types "
                                f"{', '.join(VALGRIND_DAEMONS)}, as the ceph task's, e.g. "
                                "{mon: [--tool=memcheck, --leak-check=full], osd: [--tool=memcheck]}")
            for k in ("valgrind_from", "valgrind_suppressions"):
                if t.get(k) is not None and not (isinstance(t[k], str) and t[k] and not t[k].startswith("/")
                                                 and ".." not in t[k].split("/")):
                    raise PlanError(f"test {tname!r}: {k} is a path in the tree under test, e.g. "
                                    + ("qa/suites/rados/verify/validater/valgrind.yaml" if k == "valgrind_from"
                                       else "qa/valgrind.supp"))
            if "valgrind_env_shim" in t and not isinstance(t["valgrind_env_shim"], bool):
                raise PlanError(f"test {tname!r}: valgrind_env_shim is true or false")
            if not vg and not t.get("valgrind_from"):
                for k in ("valgrind_suppressions", "expect_valgrind_errors", "valgrind_stop_timeout",
                          "valgrind_env_shim"):
                    if k in t:
                        raise PlanError(f"test {tname!r}: {k} needs valgrind: or valgrind_from:")
            for i, w in enumerate(t["workloads"]):
                wt = w.get("type") if isinstance(w, dict) else None
                if wt not in WORKLOADS:
                    raise PlanError(f"test {tname!r} workload {i}: type must be one of {', '.join(WORKLOADS)}")
                for r in WORKLOADS[wt]:
                    if r not in w:
                        raise PlanError(f"test {tname!r} workload {i} ({wt}) needs {r!r}")
                oa = w.get("osds_after")
                if oa is not None and oa != "any" and not (isinstance(oa, int) and not isinstance(oa, bool) and oa >= 0):
                    raise PlanError(f"test {tname!r} workload {i}: osds_after is 'any' or the number of OSDs the "
                                    "workload leaves running (it stops some on purpose)")
        if t.get("kernel") and t.get("kernel") not in spec["builds"]:
            raise PlanError(f"test {tname!r}: kernel {t['kernel']!r} is not a build (a build of a kernel tree)")
        if kind == "kvm" and t.get("cluster_log_check") and not t.get("cluster_log"):
            raise PlanError(f"test {tname!r}: cluster_log_check on a kvm test needs cluster_log: [<glob>] (where the "
                            "rig's cluster writes its cluster log, e.g. $CHAOS_DIR/out/cluster.mon.*.log)")
        al = t.get("alone")
        if isinstance(al, dict):
            extra = set(al) - {"max_outside_cpu", "outside_cpu_wait"}
            mo, ow = al.get("max_outside_cpu"), al.get("outside_cpu_wait", 900)
            if extra or (mo is not None and (isinstance(mo, bool) or not isinstance(mo, (int, float)) or mo < 0)) or \
                    isinstance(ow, bool) or not isinstance(ow, (int, float)) or ow < 0:
                raise PlanError(f"test {tname!r}: alone is true, or {{max_outside_cpu: <cores, >= 0>, "
                                f"outside_cpu_wait: <seconds, default 900>}}" + (f" (unknown: {sorted(extra)})" if extra else ""))
        elif al not in (None, True, False):
            raise PlanError(f"test {tname!r}: alone is true, or {{max_outside_cpu: <cores>, outside_cpu_wait: <seconds>}}")
        for j, kc in enumerate(t.get("known_cores") or []):
            if not isinstance(kc, dict) or not isinstance(kc.get("match"), str) or not kc.get("tracker"):
                raise PlanError(f"test {tname!r} known_cores[{j}]: {{match: <regex on the core's backtrace>, "
                                "tracker: <id>}} (a crash already filed, so a core that matches does not fail the test)")
            try:
                re.compile(kc["match"])
            except re.error as e:
                raise PlanError(f"test {tname!r} known_cores[{j}]: match is not a regex: {e}")
        sf = t.get("script_from")
        if sf and sf not in spec["builds"]:
            raise PlanError(f"test {tname!r}: script_from {sf!r} is not a build")
    for i, k in enumerate(spec.get("known_failures") or []):
        if not isinstance(k, dict) or "test" not in k or not k.get("why"):
            raise PlanError(f"known_failures[{i}]: {{test: <regex>, why: <reason>}}")
    seq = spec.get("sequence")
    if seq is not None:
        if not isinstance(seq, list):
            raise PlanError("sequence is a list of stages: {run: [tests]}, {when: {passed: [tests]}, run: [...]}")
        named = set()
        for i, stg in enumerate(seq):
            if not isinstance(stg, dict) or not stg.get("run"):
                raise PlanError(f"sequence stage {i}: needs run: [test names]")
            for n in stg["run"]:
                if n not in spec["tests"]:
                    raise PlanError(f"sequence stage {i}: no test {n!r}")
                if n in named:
                    raise PlanError(f"sequence: test {n!r} is in two stages")
                named.add(n)
            for k, names in (stg.get("when") or {}).items():
                if k not in ("passed", "failed"):
                    raise PlanError(f"sequence stage {i}: when takes passed: or failed:")
                for n in names:
                    if n not in named - set(stg["run"]):
                        raise PlanError(f"sequence stage {i}: when refers to {n!r}, which no earlier stage runs")
    return spec


def stages(spec):
    """test name -> (stage number, condition). Tests the sequence doesn't name run in stage 0, at once."""
    out = {}
    for i, stg in enumerate(spec.get("sequence") or []):
        for n in stg["run"]:
            out[n] = (i + 1, stg.get("when"))
    return out


def build_opts(b):
    """A build's own options (targets, accept_failed, cmake_args) as stored JSON, or None for the tree's defaults. Builds of one
    commit with different options are different builds for reuse."""
    o = {k: b[k] for k in ("targets", "accept_failed", "cmake_args") if b.get(k)}
    return json.dumps(o, sort_keys=True) if o else None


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
                "INSERT INTO builds(plan_id, uid, name, tree, ref, sha, flavour, shared, opts) VALUES (?,?,?,?,?,?,?,?,?)",
                pid, client["uid"], bname, tree, b.get("ref_name") or b.get("ref"), sha,
                b.get("flavour", "default"), 1 if b.get("shared") else 0, build_opts(b))
        for tname, t in spec["tests"].items():
            if t.get("build") is None:
                stg, cond = stages(spec).get(tname, (0, None))
                tid = add_test(db, pid, tname, t, builds, priority, now)
                if stg:
                    db.x("UPDATE tests SET stage=?, cond=? WHERE id=?", stg, jdump(cond) if cond else None, tid)
                continue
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
            stg, cond = stages(spec).get(tname, (0, None))
            for n, tt in names:
                tid = add_test(db, pid, n, tt, builds, priority, now)
                if stg:
                    db.x("UPDATE tests SET stage=?, cond=? WHERE id=?", stg, jdump(cond) if cond else None, tid)
    db.event("plan", f"plan {spec['name']} submitted: {len(spec['builds'])} builds, "
             f"{db.one('SELECT count(*) c FROM tests WHERE plan_id=?', pid)['c']} tests",
             uid=client["uid"], plan_id=pid)
    return pid


def add_test(db, pid, name, t, builds, priority, now):
    if t.get("script_from"):
        t = dict(t, script_from_build=builds[t["script_from"]])
    if t.get("kernel"):
        t = dict(t, kernel_build=builds[t["kernel"]])
    bid = builds.get(t.get("build")) if t.get("build") else None
    tid = db.x("INSERT INTO tests(plan_id, name, kind, spec, build_id, expect, compare_with, status, priority, "
               "created, alone) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
               pid, name, t["kind"], jdump(t), bid, t.get("expect", "pass"),
               t.get("compare_with"), "queued", t.get("priority", priority), now, 1 if t.get("alone") else 0)
    db.x("INSERT INTO attempts(test_id, n, uid, build_id, status, queued) "
         "SELECT ?, 1, uid, ?, 'queued', ? FROM plans WHERE id=?", tid, bid, now, pid)
    return tid
