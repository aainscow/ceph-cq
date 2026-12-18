"""Executor: runs ONE step as the submitting user, and writes result.json next to its log.

The broker starts it (as root: through systemd-run --uid in a per-user slice; in dev mode: directly), passing
the path of a step.json it wrote into the attempt directory. Nothing here needs privileges.

result.json: {status: passed|failed|error|timeout, rc, summary, counts: {ran, passed, failed, skipped,
              skip_reasons: [...], failed_names: [...]}, failure: "<excerpt where it failed>"}
"""
import fnmatch
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time

TAIL = 40


class Step:
    def __init__(self, path):
        with open(path) as f:
            self.s = json.load(f)
        self.dir = os.path.dirname(os.path.abspath(path))
        self.log_path = os.path.join(self.dir, "step.log")
        self.log = open(self.log_path, "a", buffering=1)
        self.deadline = time.time() + self.s.get("timeout", 3600)

    def say(self, msg):
        self.log.write(f"### {time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime())} UTC {msg}\n")

    def run(self, cmd, cwd, env=None, shell=False, timeout=None, keep_session=False):
        """Run a command in its own session, output to step.log. Returns (rc, timed_out). keep_session: a command
        that starts daemons meant to outlive it (vstart.sh: ceph-mds never leaves its session) keeps its session
        unless it timed out; the caller stops those daemons."""
        self.say(f"$ {cmd if shell else ' '.join(cmd)}   (in {cwd})")
        e = dict(os.environ)
        e.update({k: str(v) for k, v in (env or {}).items()})
        left = max(10, (timeout or self.deadline - time.time()))
        p = subprocess.Popen(cmd if not shell else ["bash", "-c", cmd], cwd=cwd, env=e, stdout=self.log,
                             stderr=subprocess.STDOUT, start_new_session=True)
        try:
            rc = p.wait(timeout=left)
            to = False
        except subprocess.TimeoutExpired:
            rc, to = -15, True
        except BaseException:           # a cancel (SIGTERM -> SystemExit): the command's session goes too
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(p.pid, sig)
                except ProcessLookupError:
                    break
                time.sleep(1)
            raise
        # the step's whole session goes: daemons a test forgot (or a killed test's) must not outlive it
        for sig in (signal.SIGTERM, signal.SIGKILL) if to or not keep_session else ():
            try:
                os.killpg(p.pid, sig)
            except ProcessLookupError:
                break
            time.sleep(2 if sig == signal.SIGTERM else 0)
        if to:
            self.say(f"TIMEOUT after {int(left)} s")
        else:
            self.say(f"rc={rc}")
        return rc, to

    def text(self):
        with open(self.log_path, errors="replace") as f:
            return f.read()

    def tail(self, n=TAIL):
        return "\n".join(self.text().splitlines()[-n:])


def ceph_env(build_dir, extra=None):
    """The environment qa/run-standalone.sh and vstart.sh give: the build's binaries and Python first.
    (Without it, `ceph` loads the host's installed bindings and rejects new commands: 2026-11-25.)"""
    src = os.path.dirname(build_dir.rstrip("/"))
    pp = [os.path.join(src, "src/pybind"), os.path.join(build_dir, "lib/cython_modules/lib.3"),
          os.path.join(src, "src/python-common")]
    e = {
        "PATH": f"{build_dir}/bin:{os.environ.get('PATH', '/usr/bin:/bin')}:/sbin:/usr/sbin",
        "LD_LIBRARY_PATH": f"{build_dir}/lib",
        "PYTHONPATH": ":".join(pp),
        "CEPH_ROOT": src, "CEPH_LIB": f"{build_dir}/lib", "CEPH_BIN": f"{build_dir}/bin", "LOCALRUN": "yes",
    }
    e.update({k: str(v) for k, v in (extra or {}).items()})    # env: {X: 1} in a plan is an int in YAML
    return e


# ---------------------------------------------------------------- builds
def do_build(st):
    s = st.s
    tree = s["tree_cfg"]
    if tree.get("external_build"):
        bdir = tree["external_build"]
        src = os.path.dirname(bdir.rstrip("/"))
        head = subprocess.run(["git", "-c", "safe.directory=*", "-C", src, "rev-parse", "HEAD"],
                              capture_output=True, text=True).stdout.strip()
        if head != s["sha"]:
            return {"status": "error", "summary": f"external build {bdir} is at {head[:11]}, not {s['sha'][:11]}; "
                    "cq does not switch external trees", "path": bdir}
        if not tree.get("build", True):
            return {"status": "passed", "summary": f"external build {bdir} at {head[:11]} used as-is", "path": bdir}
        return ninja(st, bdir, src, tree, incremental_only=True)
    top = s["build_path"]
    src = os.path.join(top, "src")
    bdir = os.path.join(src, "build")
    if not os.path.exists(os.path.join(src, ".git")):
        os.makedirs(top, exist_ok=True)
        # worktrees are registered in cq's own bare repo, never in the source repo (someone's working repo):
        # the bare repo borrows the source's objects through git alternates, so it costs no copy
        mirror = s["mirror"]
        err = ensure_mirror(st, mirror, tree["repo"])
        if err:
            return {"status": "error", "summary": err, "failure": st.tail()}
        # worktrees of older cq versions, deleted by hand, stay registered until pruned
        st.run(["git", "-c", "safe.directory=*", "-C", mirror, "worktree", "prune"], cwd=top)
        # a clone of its own, not a worktree: ceph's version module before 9023446167a (older branches') reads a
        # detached worktree's commit from the shared repo's HEAD, and cq's mirror's HEAD names no build's commit.
        # --shared borrows the mirror's objects (alternates), so it costs no copy either.
        rc, _ = st.run(["git", "-c", "safe.directory=*", "clone", "-q", "--shared", "--no-checkout", mirror, src],
                       cwd=top)
        if not rc:
            rc, _ = st.run(["git", "-c", "advice.detachedHead=false", "checkout", "-q", "--detach", s["sha"]], cwd=src)
        if rc:
            return {"status": "error", "summary": "git checkout of the build's commit failed", "failure": st.tail()}
        # submodules: the superproject's alternates (the mirror's, so the source's) + /../modules/<name>
        mirror_alt = os.path.join(mirror, "objects", "info", "alternates")
        if os.path.exists(mirror_alt):
            with open(os.path.join(src, ".git", "objects", "info", "alternates"), "a") as f:
                f.write(open(mirror_alt).read())
        for k, v in (("submodule.alternateLocation", "superproject"), ("submodule.alternateErrorStrategy", "info")):
            subprocess.run(["git", "-C", src, "config", k, v], capture_output=True)
        if tree.get("submodules", True) and os.path.exists(os.path.join(src, ".gitmodules")):
            rc, _ = st.run(["git", "submodule", "update", "--init", "--recursive", "--jobs", "8"], cwd=src)
            if rc:
                return {"status": "error", "summary": "submodule update failed", "failure": st.tail()}
    r = ninja(st, bdir, src, tree)
    r["path"] = bdir
    return r


def ensure_mirror(st, mirror, source):
    """A bare repo at `mirror` whose objects come from `source` (alternates). Returns an error string or None."""
    r = subprocess.run(["git", "-c", "safe.directory=*", "-C", source, "rev-parse", "--git-common-dir"],
                       capture_output=True, text=True)
    if r.returncode:
        return f"source repo {source} unreadable: {r.stderr.strip()[:200]}"
    objects = os.path.join(os.path.abspath(os.path.join(source, r.stdout.strip())), "objects")
    if not os.path.isdir(mirror):
        os.makedirs(os.path.dirname(mirror), exist_ok=True)
        rc, _ = st.run(["git", "init", "-q", "--bare", mirror], cwd=os.path.dirname(mirror))
        if rc:
            return "git init of cq's bare repo failed"
    # submodules: borrow the source's submodule objects too (<alternate>/../modules/<name>), so a new worktree's
    # `submodule update` fetches refs, not gigabytes
    for k, v in (("submodule.alternateLocation", "superproject"), ("submodule.alternateErrorStrategy", "info")):
        subprocess.run(["git", "-C", mirror, "config", k, v], capture_output=True)
    alt = os.path.join(mirror, "objects", "info", "alternates")
    os.makedirs(os.path.dirname(alt), exist_ok=True)
    have = open(alt).read().split() if os.path.exists(alt) else []
    if objects not in have:
        with open(alt, "a") as f:
            f.write(objects + "\n")
        # the source's own alternates (if any) must be reachable too
        src_alt = os.path.join(objects, "info", "alternates")
        if os.path.exists(src_alt):
            with open(alt, "a") as f:
                f.write(open(src_alt).read())
    return None


def do_kbuild(st):
    """A kernel for the KVM rig, from a ref of a kernel tree (site trees with kernel: true), with the rig's own
    kbuild.sh: configured, built, its modules installed and registered as <kvm.kernels>/<id>, where the rig's
    scripts find it by K=<id>. The id names the commit and the flavour, so a kernel built once is reused."""
    s = st.s
    tree, rig = s["tree_cfg"], s["kvm"]
    kid = s["kernel_id"]
    kdir = os.path.join(rig.get("kernels", "/var/lib/cq/kernels"), kid)
    if os.path.isdir(kdir) and os.listdir(kdir):
        return {"status": "passed", "summary": f"kernel {kid} already built ({kdir})", "path": kid}
    top = s["build_path"]
    src = os.path.join(top, "src")
    if not os.path.exists(os.path.join(src, ".git")):
        os.makedirs(top, exist_ok=True)
        err = ensure_mirror(st, s["mirror"], tree["repo"])
        if err:
            return {"status": "error", "summary": err, "failure": st.tail()}
        st.run(["git", "-c", "safe.directory=*", "-C", s["mirror"], "worktree", "prune"], cwd=top)
        rc, _ = st.run(["git", "-c", "safe.directory=*", "-C", s["mirror"], "worktree", "add", "--detach", src,
                        s["sha"]], cwd=top)
        if rc:
            return {"status": "error", "summary": "git worktree add failed", "failure": st.tail()}
    rc, to = st.run(["bash", os.path.join(rig["harness"], "kbuild.sh"), kid, src, s.get("flavour") or "debug"],
                    cwd=rig["harness"], env={"KJ": str(s.get("jobs", 20))}, timeout=4 * 3600)
    if rc == 0 and os.path.isdir(kdir):
        # the worktree's object of interest is the registered kernel; the source tree can go
        shutil.rmtree(src, ignore_errors=True)
        subprocess.run(["git", "-c", "safe.directory=*", "-C", s["mirror"], "worktree", "prune"], capture_output=True)
        return {"status": "passed", "summary": f"kernel {kid} built and registered", "path": kid}
    return {"status": "timeout" if to else "failed", "summary": f"kbuild.sh rc={rc}", "failure": excerpt_build(st.text())}


# ---- the end-of-run cluster log check (teuthology's), with an ignorelist
def ignorelist(t, roots):
    """The test's log_ignorelist, plus overrides: ceph: log-ignorelist (or log-whitelist) from suite YAML files."""
    import yaml as _y
    pats = list(t.get("log_ignorelist") or [])
    for f in t.get("log_ignorelist_from") or []:
        path = f if os.path.isabs(f) else next((os.path.join(r, f) for r in roots if r and os.path.exists(os.path.join(r, f))), f)
        try:
            for doc in _y.safe_load_all(open(path)):
                ceph = ((doc or {}).get("overrides") or {}).get("ceph") or {}
                pats += ceph.get("log-ignorelist") or ceph.get("log-whitelist") or []
        except (OSError, _y.YAMLError) as e:
            raise RuntimeError(f"log_ignorelist_from {f}: {e}")
    return pats


def cluster_log_problems(globs, pats, since=0):
    """[ERR]/[WRN]/[SEC] lines in the cluster logs that no ignorelist pattern matches (teuthology's end-of-run
    check). Lines are matched as teuthology does: a pattern anywhere in the line."""
    import glob as _g
    import re as _re
    rx = [_re.compile(p) for p in pats]
    bad = []
    for g in globs:
        for f in sorted(_g.glob(g)):
            try:
                for line in open(f, errors="replace"):
                    if not _re.search(r"\[(ERR|WRN|SEC)\]", line):
                        continue
                    if any(r.search(line) for r in rx):
                        continue
                    bad.append(f"{os.path.basename(f)}: {line.strip()[:240]}")
            except OSError:
                continue
    return bad


# what a build's flavour adds to the tree's cmake_args (other flavours only name the build dir)
FLAVOUR_CMAKE_ARGS = {"crimson": ["-DWITH_CRIMSON=ON"]}


def flavour_cmake_args(flavour, src):
    args = list(FLAVOUR_CMAKE_ARGS.get(flavour or "", []))
    if "-DWITH_CRIMSON=ON" in args:
        # WITH_CRIMSON_SPDK defaults on, and its configure fails without the src/spdk/dpdk submodule
        dpdk = os.path.join(src, "src", "spdk", "dpdk")
        if not (os.path.isdir(dpdk) and os.listdir(dpdk)):
            args.append("-DWITH_CRIMSON_SPDK=OFF")
    return args


def configure(st, bdir, src, tree, env):
    os.makedirs(bdir, exist_ok=True)
    # the tree's args, then the flavour's, then the build's own (cmake takes the last -D of a name)
    args = ["cmake", "-G", "Ninja", "-S", src, "-B", bdir, *tree.get("cmake_args", []),
            *flavour_cmake_args(st.s.get("flavour"), src), *(st.s.get("cmake_args") or [])]
    if tree.get("env_script"):
        cmd = f". {tree['env_script']} && " + " ".join(sh(a) for a in args)
        return st.run(cmd, cwd=bdir, env=env, shell=True)
    return st.run(args, cwd=bdir, env=env)


def sh(a):
    return "'" + a.replace("'", "'\\''") + "'" if re.search(r"[^\w@%+=:,./-]", a) else a


def ninja(st, bdir, src, tree, incremental_only=False):
    s = st.s
    env = {"CCACHE_DIR": s["ccache_dir"], "CCACHE_UMASK": "000", "CCACHE_BASEDIR": src}
    fresh = not os.path.exists(os.path.join(bdir, "build.ninja"))
    for attempt in (1, 2):
        if not os.path.exists(os.path.join(bdir, "build.ninja")):
            rc, to = configure(st, bdir, src, tree, env)
            if rc:
                return {"status": "timeout" if to else "failed", "summary": "cmake failed",
                        "failure": excerpt_build(st.text())}
        targets = s.get("targets") or tree.get("targets") or ["all"]
        cmd = ["nice", "-n", "5", "ninja", f"-j{s.get('jobs', 8)}", "-k", "0", *targets]
        if tree.get("env_script"):
            rc, to = st.run(f". {tree['env_script']} && " + " ".join(cmd), cwd=bdir, env=env, shell=True)
        else:
            rc, to = st.run(cmd, cwd=bdir, env=env)
        if rc == 0:
            return {"status": "passed", "summary": f"built {s['sha'][:11]} ({'fresh' if fresh else 'incremental'}"
                    f"{', after a clean retry' if attempt == 2 else ''})"}
        if to:
            return {"status": "timeout", "summary": "build timed out", "failure": excerpt_build(st.text())}
        failed = sorted(set(re.findall(r"^FAILED: (\S+)", st.text(), re.M)))
        ok_fail = s.get("accept_failed") or []
        if failed and ok_fail and all(any(fnmatch.fnmatch(f, pat) for pat in ok_fail) for f in failed):
            # the plan said these may fail (e.g. a release ref's test binary that doesn't link with this toolchain)
            return {"status": "passed", "summary": f"built {s['sha'][:11]} except {len(failed)} accepted failed "
                    f"target(s): {', '.join(failed[:6])}{'...' if len(failed) > 6 else ''}",
                    "counts": {"failed_names": failed[:50]}}
        if attempt == 1 and not fresh and not incremental_only:
            st.say(f"incremental build failed ({len(failed)} targets); retrying once from a clean build dir")
            shutil.rmtree(bdir, ignore_errors=True)
            fresh = True
            continue
        return {"status": "failed", "summary": f"ninja rc={rc}, {len(failed)} failed targets",
                "counts": {"failed_names": failed[:50]}, "failure": excerpt_build(st.text())}


def excerpt_build(text):
    lines = text.splitlines()
    for i, l in enumerate(lines):
        if l.startswith("FAILED: ") or " error: " in l or "CMake Error" in l:
            return "\n".join(lines[max(0, i - 2):i + 25])
    return "\n".join(lines[-TAIL:])


# ---------------------------------------------------------------- tests
def do_shell(st):
    s, t = st.s, st.s["test"]
    extra = dict(t.get("env") or {}, CQ_RUN_DIR=st.dir, CQ_PORT_BASE=str(s["port_base"]))
    if s.get("build_dir"):
        cwd = {"build": s["build_dir"], "src": s["src_dir"], "run": st.dir}[t.get("cwd", "build")]
        env = ceph_env(s["build_dir"], extra)
    else:                                   # a test without a build (an ad-hoc command, cq locked)
        cwd, env = st.dir, extra
    rc, to = st.run(t["cmd"], cwd=cwd, env=env, shell=True)
    status = "timeout" if to else ("passed" if rc == 0 else "failed")
    return {"status": status, "rc": rc, "summary": f"rc={rc}", "failure": None if rc == 0 else st.tail()}


def do_ctest(st):
    s, t = st.s, st.s["test"]
    cmd = ["ctest", "--output-on-failure", "-j", str(t.get("jobs", 8)), "--timeout", str(t.get("test_timeout", 1800))]
    if t.get("regex"):
        cmd += ["-R", t["regex"]]
    if t.get("exclude"):
        cmd += ["-E", t["exclude"]]
    rc, to = st.run(cmd, cwd=s["build_dir"], env=ceph_env(s["build_dir"], t.get("env")))
    text = st.text()
    m = re.search(r"(\d+)% tests passed, (\d+) tests? failed out of (\d+)", text)
    if not m:
        if "No tests were found" in text:
            return {"status": "error", "rc": rc, "summary": "ctest found no tests matching the filter",
                    "counts": {"ran": 0}}
        return {"status": "timeout" if to else "error", "rc": rc, "summary": "no ctest summary", "failure": st.tail()}
    failed, total = int(m.group(2)), int(m.group(3))
    names = re.findall(r"^\s*\d+ - (\S+) \((?:Failed|Timeout|SEGFAULT|Subprocess aborted|Not Run|Child aborted)",
                       text, re.M)
    counts = {"ran": total, "passed": total - failed, "failed": failed, "failed_names": names}
    if total == 0:
        return {"status": "error", "rc": rc, "summary": "0 tests ran", "counts": counts}
    st_ = "timeout" if to else ("passed" if failed == 0 and rc == 0 else "failed")
    fail = None
    if failed:
        first = names[0] if names else None
        fail = section(text, rf"Start\s+\d+: {re.escape(first)}\b", 60) if first else st.tail()
    return {"status": st_, "rc": rc, "summary": f"{total - failed}/{total} passed" + (
        f"; failed: {', '.join(names[:8])}" if names else ""), "counts": counts, "failure": fail}


def do_gtest(st):
    s, t = st.s, st.s["test"]
    binary = t["binary"] if os.path.isabs(t["binary"]) else os.path.join(s["build_dir"], "bin", t["binary"])
    cmd = [binary, *t.get("args", [])]
    if t.get("filter"):
        cmd.append(f"--gtest_filter={t['filter']}")
    if t.get("repeat"):
        cmd.append(f"--gtest_repeat={t['repeat']}")
    # from the build dir, as ctest runs it (add_ceph_unittest: WORKING_DIRECTORY ${CMAKE_BINARY_DIR}); fixtures load
    # ./lib from there. The log stays in the run dir.
    rc, to = st.run(cmd, cwd=s["build_dir"], env=ceph_env(s["build_dir"], t.get("env")))
    text = st.text()
    ran = sum(int(x) for x in re.findall(r"^\[=+\] (\d+) tests? from \d+ test (?:suites?|cases?) ran", text, re.M))
    passed = sum(int(x) for x in re.findall(r"^\[  PASSED  \] (\d+) tests?", text, re.M))
    skipped = sum(int(x) for x in re.findall(r"^\[  SKIPPED \] (\d+) tests?, listed below", text, re.M))
    failed_names = sorted(set(re.findall(r"^\[  FAILED  \] ([\w/.]+)", text, re.M)) - {"1"})
    failed_names = [n for n in failed_names if not n.isdigit()]
    skipped_names = sorted(set(re.findall(r"^\[  SKIPPED \] ([\w/.]+(?:, where GetParam\(\) = .*)?)\s*$", text, re.M)))
    # gtest prints "<file>:<line>: Skipped" and the GTEST_SKIP() message on the next line
    reasons = sorted(set(m.strip() for m in re.findall(r": Skipped\s*\n(.+)", text)))[:20]
    counts = {"ran": ran, "passed": passed, "failed": len(failed_names), "skipped": skipped,
              "failed_names": failed_names, "skipped_names": skipped_names[:50], "skip_reasons": reasons}
    if to:
        return {"status": "timeout", "rc": rc, "summary": "timed out", "counts": counts, "failure": st.tail()}
    if ran == 0:
        # a filter that matched nothing, or a binary with the tests compiled out, is not a pass
        return {"status": "error", "rc": rc, "summary": "0 tests ran (filter matched nothing, or the tests are "
                "not built)", "counts": counts, "failure": st.tail()}
    ok = rc == 0 and not failed_names
    fail = None
    if not ok:
        m = re.search(r"^.*: Failure$", text, re.M) or re.search(r"FAILED ceph_assert|Caught signal", text)
        fail = section_at(text, m.start(), 25) if m else st.tail()
    summ = f"{passed}/{ran} passed" + (f", {skipped} skipped" if skipped else "") + (
        f"; failed: {', '.join(failed_names[:6])}" if failed_names else "") + ("" if rc in (0, 1) else f"; rc={rc}")
    return {"status": "passed" if ok else "failed", "rc": rc, "summary": summ, "counts": counts, "failure": fail}


def do_standalone(st):
    s, t = st.s, st.s["test"]
    bdir = s["build_dir"]
    script_src = s.get("script_src_dir") or s["src_dir"]
    path = os.path.join(script_src, "qa/standalone", t["script"])
    if not os.path.exists(path):
        return {"status": "error", "summary": f"no such script {t['script']} in {script_src}"}
    funcs = t.get("functions") or ([t["function"]] if t.get("function") else [])
    if script_src != s["src_dir"]:
        # a script from another build (e.g. base code + the branch's test): it must still source this build's
        # ceph-helpers.sh, which it does through $CEPH_ROOT.
        st.say(f"script from {script_src}, run against {bdir}")
    # each attempt has its own td: attempts on one build run at once, and must never see (or clean up) each
    # other's cluster dirs (2026-11-26: the first to finish removed a sibling's td/osd-pool-migrate)
    run_dir, td, td_real = prepare_td(st, bdir, ram=not t.get("disk"))
    import signal as _sig

    def on_term(*_):
        raise SystemExit(143)         # a cancel or timeout: still remove this attempt's td (RAM) on the way out
    old_term = _sig.signal(_sig.SIGTERM, on_term)
    try:
        rc, to = st.run(["bash", "-x", path, *funcs], cwd=run_dir,
                        env=ceph_env(bdir, dict(t.get("env") or {}, CQ_PORT_BASE=str(s["port_base"]))))
        # keep the daemon logs of a failed script's cluster dirs
        made = sorted(os.path.join(td, e) for e in os.listdir(td)) if os.path.isdir(td) else []
        if rc != 0 and made:
            import tarfile
            with tarfile.open(os.path.join(st.dir, "td-logs.tgz"), "w:gz") as tf:
                for p in made:
                    for dp, _, fs in os.walk(p):
                        for f in fs:
                            if f.endswith(".log") or f in ("ceph.conf",):
                                fp = os.path.join(dp, f)
                                tf.add(fp, arcname=os.path.relpath(fp, td))
            st.say(f"kept the daemon logs of {len(made)} test dir(s) in td-logs.tgz")
    finally:
        _sig.signal(_sig.SIGTERM, old_term)
        cleanup_run_dir(run_dir, td_real)
    text = st.text()
    fail_at = re.findall(r"^\S+\.sh:\d+: (TEST_\w+):\s+return 1", text, re.M)
    crash = sum(1 for l in text.splitlines() if re.search(r"Caught signal|FAILED ceph_assert", l)
                and not re.search(r"\bgrep\b", l))
    status = "timeout" if to else ("passed" if rc == 0 else "failed")
    fail = None
    if status != "passed":
        m = re.search(r"^\S+\.sh:\d+: TEST_\w+:\s+return 1", text, re.M)
        fail = section_at(text, m.start(), 30, before=True) if m else st.tail()
    summ = f"rc={rc}" + (f", failed in {fail_at[0]}" if fail_at else "") + (f", {crash} crash/assert lines" if crash else "")
    return {"status": status, "rc": rc, "summary": summ, "counts": {"crash_lines": crash, "failed_names": fail_at[:5]},
            "failure": fail}


def prepare_td(st, bdir, ram=True):
    """Standalone scripts run in the build dir and keep their clusters in ./td. Each attempt gets its own copy
    of that view: <attempt>/cwd, a symlink to every entry of the build dir but td, and its own td (in RAM, the
    way v1 did, unless the test asked for disk). Scripts use ./bin, ./lib and ./td, so they work as in the build
    dir. Returns (run dir, td, the td's real dir)."""
    run_dir = os.path.join(st.dir, "cwd")
    shutil.rmtree(run_dir, ignore_errors=True)
    os.makedirs(run_dir)
    for e in os.listdir(bdir):
        if e != "td":
            os.symlink(os.path.join(bdir, e), os.path.join(run_dir, e))
    td = os.path.join(run_dir, "td")
    if not ram:
        os.makedirs(td)
        return run_dir, td, td
    real = os.path.join(st.s["cluster_ram_dir"], str(os.getuid()), "td",
                        re.sub(r"[^\w]+", "_", os.path.realpath(st.dir)).strip("_")[-120:])
    shutil.rmtree(real, ignore_errors=True)
    os.makedirs(real)
    os.symlink(real, td)
    return run_dir, td, real


def cleanup_run_dir(run_dir, td_real):
    """Remove an attempt's td and its view of the build dir: only links and the attempt's own td, never what
    they point to."""
    shutil.rmtree(td_real, ignore_errors=True)
    if os.path.isdir(run_dir):
        for e in os.listdir(run_dir):
            p = os.path.join(run_dir, e)
            if os.path.isdir(p) and not os.path.islink(p):
                shutil.rmtree(p, ignore_errors=True)    # dirs a script left in its cwd
            else:
                try:
                    os.unlink(p)                        # links, and files a script left in its cwd
                except OSError:
                    pass
        shutil.rmtree(run_dir, ignore_errors=True)      # never turn a finished run into an error


def do_kvm(st):
    """A command in the KVM rig (site.yaml kvm:), as root. Only users who already have sudo here may submit one,
    so it is no escalation. rig setup first (idempotent); a harness_ref's diff is applied to the harness for the
    step and reversed after; the cleanup command runs after a cancel or a timeout (rig daemons leave the step's
    process group)."""
    import signal as _sig
    s, t = st.s, st.s["test"]
    rig = s["kvm"]
    hdir = rig["harness"]
    if rig.get("setup"):
        rc, _ = st.run(["bash", "-c", rig["setup"]], cwd=hdir, timeout=1800)
        if rc:
            return {"status": "error", "summary": "rig setup failed: the rig is not ready", "failure": st.tail()}
    env = {k: str(v) for k, v in (t.get("env") or {}).items()}
    if s.get("build_dir"):
        env.setdefault("CEPH_BUILD", s["build_dir"])
        env.setdefault("CEPH_BIN", os.path.join(s["build_dir"], "bin"))
    if s.get("kernel_id"):
        env["K"] = s["kernel_id"]                    # the rig's scripts boot the kernel named by K
        st.say(f"kernel under test: K={s['kernel_id']}")
    patch = None
    if t.get("harness_ref"):
        base = t.get("harness_base") or rig.get("harness_base", "HEAD")
        d = subprocess.run(["git", "-c", "safe.directory=*", "-C", hdir, "diff", "--binary", base, t["harness_ref"]],
                           capture_output=True, text=True)
        if d.returncode:
            return {"status": "error", "summary": f"harness diff {base}..{t['harness_ref']}: {d.stderr.strip()[:200]}"}
        if d.stdout.strip():
            patch = os.path.join(st.dir, "harness.patch")
            with open(patch, "w") as f:
                f.write(d.stdout)
            a = subprocess.run(["git", "-c", "safe.directory=*", "-C", hdir, "apply", patch], capture_output=True, text=True)
            if a.returncode:
                return {"status": "error", "summary": f"harness_ref does not apply on the rig: {a.stderr.strip()[:200]}"}
            st.say(f"harness: applied {base}..{t['harness_ref']}")
    stopped = {"sig": False}

    def on_term(*_):
        stopped["sig"] = True
        raise KeyboardInterrupt
    old = _sig.signal(_sig.SIGTERM, on_term)
    rc, to = -1, False
    try:
        rc, to = st.run(["bash", "-c", t["cmd"]], cwd=hdir, env=env)
    except KeyboardInterrupt:
        st.say("cancelled")
    finally:
        _sig.signal(_sig.SIGTERM, old)
        if t.get("cleanup") and (to or stopped["sig"]):
            c = subprocess.run(["bash", "-c", t["cleanup"]], cwd=hdir, env=dict(os.environ, **env), capture_output=True,
                               text=True, timeout=600)
            st.say(f"cleanup after {'cancel' if stopped['sig'] else 'timeout'}: rc={c.returncode} "
                   f"{(c.stdout + c.stderr).strip()[-300:]}")
        if patch:
            r = subprocess.run(["git", "-c", "safe.directory=*", "-C", hdir, "apply", "-R", patch], capture_output=True,
                               text=True)
            st.say("harness: reverted" if r.returncode == 0 else f"harness: REVERT FAILED: {r.stderr.strip()[:300]}")
    tail = [l for l in st.text().splitlines() if not l.startswith("### ")][-6:]
    verdict = [l for l in tail if re.search(r"PASS|FAIL|passed|FAILED|RESULT", l)]
    status = "cancelled" if stopped["sig"] else ("timeout" if to else ("passed" if rc == 0 else "failed"))
    summary = f"rc={rc} | " + " / ".join(l[:140] for l in (verdict or tail[-2:]))
    failure = None if rc == 0 else st.tail()
    if t.get("cluster_log") and status in ("passed", "failed"):
        # where the rig's cluster writes its cluster log differs per command: the test names it (env expanded)
        globs = [re.sub(r"\$\{?(\w+)\}?", lambda m: env.get(m.group(1), os.environ.get(m.group(1), "")), g)
                 for g in t["cluster_log"]]
        try:
            pats = ignorelist(t, [hdir, s.get("src_dir")])
            bad = cluster_log_problems(globs, pats)
        except RuntimeError as e:
            bad, pats = [str(e)], []
        st.say(f"cluster log check ({', '.join(globs)}): {len(bad)} unexpected [ERR]/[WRN] line(s), "
               f"{len(pats)} ignorelist patterns")
        for l in bad[:30]:
            st.log.write(f"  {l}\n")
        if bad:
            status = "failed"
            summary += f"; cluster log: {len(bad)} unexpected [ERR]/[WRN]: {bad[0][:120]}"
            failure = "\n".join(bad[:30])
        else:
            summary += "; cluster log clean"
    return {"status": status, "rc": rc, "summary": summary, "failure": failure}


def do_tox(st):
    """tox from a clean `git archive` of the build's commit (never inside a shared source tree: tox writes .tox,
    coverage files...), with the tox environments kept per user in a work dir so they aren't rebuilt each run.
    Each failing env and each FAILED/ERROR pytest id is reported, so a diff against base compares them one by one."""
    s, t = st.s, st.s["test"]
    d = t.get("dir", "src/pybind/mgr")
    # the whole commit by default (tox configs reach for files all over the tree, e.g. src/mypy-constrains.txt);
    # git leaves the submodules out, and the copy is deleted after the run. `paths` narrows it.
    tree = os.path.join(st.dir, "src")
    os.makedirs(tree, exist_ok=True)
    ls = []
    if t.get("paths"):
        ls = subprocess.run(["git", "-c", "safe.directory=*", "-C", s["repo"], "ls-tree", "--name-only", s["sha"],
                             *sorted(set(t["paths"] + [d]))], capture_output=True, text=True).stdout.split()
        if not ls:
            return {"status": "error", "summary": f"none of {t['paths']} exist at {s['sha'][:11]}"}
    rc, _ = st.run(f"git -c safe.directory='*' -C {sh(s['repo'])} archive {s['sha']} {' '.join(sh(p) for p in ls)} "
                   f"| tar -x -C {sh(tree)}", cwd=st.dir, shell=True, timeout=900)
    if rc:
        return {"status": "error", "summary": "git archive failed", "failure": st.tail()}
    cwd = os.path.join(tree, d)
    if not os.path.isdir(cwd):
        return {"status": "error", "summary": f"no directory {d} at {s['sha'][:11]}"}
    cmd = [s["tox"], "--workdir", s["tox_work"]]
    envs = t.get("envs")
    if envs:
        cmd += ["-e", ",".join(envs) if isinstance(envs, list) else str(envs)]
    if t.get("posargs"):
        cmd += ["--", *t["posargs"]]
    rc, to = st.run(cmd, cwd=cwd, env=dict(t.get("env") or {}, PATH=f"{os.path.dirname(s['tox'])}:{os.environ.get('PATH', '')}"))
    text = st.text()
    env_res = dict(re.findall(r"^  ([\w.-]+): (OK|FAIL|SKIP)", text, re.M))
    ids = sorted(set(re.findall(r"^(?:FAILED|ERROR) ([^\s]+(?:::|\.py)[^\s]*)", text, re.M)))
    totals = re.findall(r"=+ (?:(\d+) failed, )?(\d+) passed(?:, (\d+) skipped)?.* in [\d.]+s", text)
    failed_envs = [e for e, r in env_res.items() if r == "FAIL"]
    counts = {"ran": len(env_res), "passed": sum(1 for r in env_res.values() if r == "OK"), "failed": len(failed_envs),
              "skipped": sum(1 for r in env_res.values() if r == "SKIP"),
              "failed_names": [f"env:{e}" for e in failed_envs] + ids[:300],
              "pytest": [{"failed": int(a or 0), "passed": int(b), "skipped": int(c or 0)} for a, b, c in totals]}
    shutil.rmtree(tree, ignore_errors=True)
    if not env_res:
        return {"status": "timeout" if to else "error", "rc": rc, "summary": "no tox env results", "counts": counts,
                "failure": st.tail()}
    summ = " ".join(f"{e}:{r}" for e, r in env_res.items()) + (f"; {len(ids)} failing test ids" if ids else "")
    fail = None
    if rc:
        m = re.search(r"^(?:FAILED|ERROR) |^\S+:\d+:\d+: [A-Z]\d+|error:", text, re.M)
        fail = section_at(text, m.start(), 30) if m else st.tail()
    return {"status": "timeout" if to else ("passed" if rc == 0 else "failed"), "rc": rc, "summary": summ,
            "counts": counts, "failure": fail}


# valgrind on vstart daemons, as teuthology runs them (qa/tasks/ceph_manager.py get_valgrind_args, ceph.py
# valgrind_post). vstart.sh's run() starts each daemon type given --valgrind_<type> as
# `valgrind --tool=<x> [valgrind_args] <daemon> ... -f`, finding valgrind on PATH: cq puts a wrapper first on that
# PATH which drops vstart's arguments and runs teuthology's command line instead.
VALGRIND_STOP = 1200            # teuthology's stop-daemons-timeout: the leak check runs only when a daemon exits
VALGRIND_SLOW = 10              # how much slower daemons are under memcheck: cluster start waits grow by this
LIBC_ENV_FUNCS = ("setenv", "putenv", "clearenv")
VALGRIND_SHIM_NOTE = "env shim, no libc freeres: differs from QA"


def libc_breakpoints():
    """The libc environment functions whose first byte is an int3 in this process: a tracing agent's uprobes. The
    kernel handles them natively; valgrind runs the int3 as a real SIGTRAP (valgrind_env_shim works around it)."""
    try:
        import ctypes
        libc = ctypes.CDLL("libc.so.6")
        return [n for n in LIBC_ENV_FUNCS
                if ctypes.string_at(ctypes.cast(getattr(libc, n), ctypes.c_void_p).value, 1) == b"\xcc"]
    except (OSError, AttributeError, ValueError):
        return []


def valgrind_config(st, t):
    """None, or {"types": {type: [args]}, "conf": [(key, value)], "supp": path}."""
    import yaml as _y
    src = st.s.get("src_dir") or ""
    types, conf = {}, []
    if t.get("valgrind_from"):
        path = os.path.join(src, t["valgrind_from"])
        try:
            docs = list(_y.safe_load_all(open(path)))
        except (OSError, _y.YAMLError) as e:
            raise RuntimeError(f"valgrind_from {t['valgrind_from']}: {e}")
        for doc in docs:
            ceph = ((doc or {}).get("overrides") or {}).get("ceph") or {}
            for k, v in (ceph.get("valgrind") or {}).items():
                types[k] = [str(x) for x in (v if isinstance(v, list) else [v])]
            for sect, kv in (ceph.get("conf") or {}).items():
                for k, v in (kv or {}).items():
                    conf.append((sect, str(k), "true" if v is True else "false" if v is False else str(v)))
        if not types:
            raise RuntimeError(f"valgrind_from {t['valgrind_from']}: no overrides: ceph: valgrind: in it")
    for k, v in (t.get("valgrind") or {}).items():
        types[k] = list(v)
    if not types:
        return None
    other = sorted(set(types) - {"mon", "osd", "mgr", "mds"})
    if other:
        raise RuntimeError(f"valgrind for {', '.join(other)}: cq runs mon, osd, mgr and mds under valgrind")
    supp = os.path.join(src, t.get("valgrind_suppressions") or "qa/valgrind.supp")
    if not os.path.isfile(supp):
        raise RuntimeError(f"no suppressions file {supp} in the tree under test")
    return {"types": types, "conf": conf, "supp": supp, "shim": bool(t.get("valgrind_env_shim"))}


def valgrind_wrapper(st, vg):
    """Write <attempt>/valgrind-bin/valgrind; returns its directory (to go first on vstart's PATH)."""
    import shlex
    real = shutil.which("valgrind")
    if not real:
        raise RuntimeError("valgrind is not installed on this host")
    vdir = os.path.join(st.dir, "valgrind")
    bdir = os.path.join(st.dir, "valgrind-bin")
    os.makedirs(vdir, exist_ok=True)
    os.makedirs(bdir, exist_ok=True)
    q = lambda xs: " ".join(shlex.quote(x) for x in xs)
    pre_env, vg_opts = "", ""
    if vg.get("shim"):
        cc = shutil.which("cc") or shutil.which("gcc")
        if not cc:
            raise RuntimeError("valgrind_env_shim: no C compiler (cc) on this host to build the shim")
        so = os.path.join(bdir, "vgenv.so")
        r = subprocess.run([cc, "-shared", "-fPIC", "-O2", "-o", so,
                            os.path.join(os.path.dirname(os.path.abspath(__file__)), "vgenv.c"), "-lpthread"],
                           capture_output=True, text=True)
        if r.returncode:
            raise RuntimeError(f"valgrind_env_shim: building the shim failed: {r.stderr.strip()[-500:]}")
        pre_env = f"LD_PRELOAD={shlex.quote(so)}${{LD_PRELOAD:+:$LD_PRELOAD}} "
        # glibc's __libc_freeres calls clearenv internally at exit, where the shim cannot interpose
        vg_opts = "--run-libc-freeres=no "
    cases = []
    for typ, args in sorted(vg["types"].items()):
        xml = "--tool=memcheck" in args or "--tool=helgrind" in args
        pre = (["--num-callers=50"] if xml else []) + [f"--suppressions={vg['supp']}", "--gen-suppressions=all"] + \
            (["--xml=yes"] if xml else [])
        out_file = ("--xml-file=" if xml else "--log-file=") + vdir + "/"
        cases.append(f"  {typ}) a=({q(pre)}); o={shlex.quote(out_file)}; t=({q(args)});;")
    body = f"""#!/bin/bash
# cq: vstart.sh's run() calls `valgrind --tool=<x> [valgrind_args] <daemon> ... -f`; run the daemon as teuthology's
# get_valgrind_args does instead (qa/tasks/ceph_manager.py)
while [ $# -gt 0 ] && [ "${{1#--}}" != "$1" ]; do shift; done
id=; p=; for x in "$@"; do [ "$p" = -i ] && id=$x; p=$x; done
case "$(basename "$1")" in
  ceph-mon) typ=mon;; ceph-osd|crimson-osd) typ=osd;; ceph-mgr) typ=mgr;; ceph-mds) typ=mds;; *) typ=;;
esac
case "$typ" in
{chr(10).join(cases)}
  *) exec "$@";;
esac
exec env {pre_env}OPENSSL_ia32cap='~0x1000000000000000' {shlex.quote(real)} {vg_opts}--trace-children=no --child-silent-after-fork=yes \\
  '--soname-synonyms=somalloc=*tcmalloc*' "${{a[@]}}" "$o$typ.$id.log" --time-stamp=yes --vgdb=yes \\
  --exit-on-first-error=yes --error-exitcode=42 "${{t[@]}}" "$@"
"""
    path = os.path.join(bdir, "valgrind")
    with open(path, "w") as f:
        f.write(body)
    os.chmod(path, 0o755)
    return bdir


def valgrind_errors(vdir):
    """[{daemon, kind, what, frames, suppression}] from memcheck's XML (teuthology's valgrind_post: any <error>
    fails), plus an entry for a daemon whose XML never closed (killed: no leak check)."""
    import glob as _g
    import html
    errs = []
    for f in sorted(_g.glob(os.path.join(vdir, "*.log"))):
        d = os.path.basename(f)[:-4]
        text = open(f, errors="replace").read()
        if "<valgrindoutput" not in text:
            continue
        for e in re.findall(r"<error>(.*?)</error>", text, re.S):
            kind = (re.search(r"<kind>(.*?)</kind>", e) or [None, "?"])[1]
            what = re.search(r"<(?:what|xwhat)>\s*(?:<text>)?(.*?)(?:</text>|</what>)", e, re.S)
            frames = []
            for fr in re.findall(r"<frame>(.*?)</frame>", e, re.S):
                fn = re.search(r"<fn>(.*?)</fn>", fr, re.S)
                obj = re.search(r"<obj>(.*?)</obj>", fr, re.S)
                frames.append(html.unescape(fn.group(1) if fn else "???") +
                              (f" ({os.path.basename(obj.group(1))})" if obj else ""))
            sup = re.search(r"<rawtext>\s*<!\[CDATA\[(.*?)\]\]>\s*</rawtext>", e, re.S)
            errs.append({"daemon": d, "kind": kind, "what": html.unescape(what.group(1).strip()) if what else "",
                         "frames": frames, "suppression": sup.group(1).strip() if sup else ""})
        for fs in re.findall(r"<fatal_signal>(.*?)</fatal_signal>", text, re.S):
            sig = (re.search(r"<signame>(.*?)</signame>", fs) or [None, "a signal"])[1]
            frames = []
            for fr in re.findall(r"<frame>(.*?)</frame>", fs, re.S):
                fn = re.search(r"<fn>(.*?)</fn>", fr, re.S)
                obj = re.search(r"<obj>(.*?)</obj>", fr, re.S)
                frames.append(html.unescape(fn.group(1) if fn else "???") +
                              (f" ({os.path.basename(obj.group(1))})" if obj else ""))
            errs.append({"daemon": d, "kind": "FatalSignal", "what": f"killed by {sig}", "signal": sig,
                         "frames": frames, "suppression": ""})
        if "</valgrindoutput>" not in text:
            errs.append({"daemon": d, "kind": "Incomplete", "what": "the XML never closed: the daemon did not exit "
                         "(killed?), so its leak check never ran", "frames": [], "suppression": ""})
    return errs


def valgrind_row(st, vg, t):
    vdir = os.path.join(st.dir, "valgrind")
    errs = valgrind_errors(vdir)
    real = [e for e in errs if e["kind"] not in ("Incomplete", "FatalSignal")]
    n_files = len([f for f in os.listdir(vdir) if f.endswith(".log")]) if os.path.isdir(vdir) else 0
    lines = []
    for e in errs:
        lines.append(f"{e['daemon']}: {e['kind']}: {e['what']}")
        lines += [f"    {fr}" for fr in e["frames"][:12]]
        if e["suppression"]:
            lines.append(e["suppression"])
    with open(os.path.join(vdir, "errors.txt"), "w") as f:
        f.write("\n".join(lines) + "\n")
    for l in lines[:200]:
        st.log.write(f"  {l}\n")
    alloc = re.compile(r"(malloc|calloc|realloc|memalign|posix_memalign|operator new|operator delete|free|tc_\w+)\b")
    brief = "; ".join(f"{e['daemon']} {e['kind']} " + " < ".join(
        [n for n in (fr.split(" (")[0] for fr in e["frames"]) if not alloc.match(n)][:3] or e["frames"][:1])
        for e in errs[:3])
    # a daemon killed by SIGTRAP inside libc's environment functions: their first byte is a breakpoint on this host
    trap = next((e for e in errs if e.get("signal") == "SIGTRAP" and e["frames"]
                 and e["frames"][0].split(" (")[0] in LIBC_ENV_FUNCS and "libc" in e["frames"][0]), None)
    if t.get("expect_valgrind_errors"):
        ok = bool(real) and not any(e["kind"] == "FatalSignal" for e in errs)
        summ = (f"{len(real)} valgrind error(s), as expected: {brief}" if ok else
                f"expected valgrind errors and found none ({n_files} log(s))")
    else:
        ok = not errs
        summ = f"{len(errs)} valgrind error(s): {brief}" if errs else f"no valgrind errors ({n_files} log(s))"
    if trap:
        fn = trap["frames"][0].split(" (")[0]
        hint = (f"{trap['daemon']} SIGTRAP in libc {fn}" +
                ("" if vg.get("shim") else ": set valgrind_env_shim: true"))
        summ = f"{hint}; {summ}"
        lines.insert(0, f"{hint}. On this host libc's {', '.join(libc_breakpoints()) or fn} start with an int3 "
                        "(a tracing agent's uprobes): the kernel handles it natively, valgrind executes it as a real "
                        "SIGTRAP. valgrind_env_shim: true preloads a shim for setenv/putenv/clearenv and adds "
                        "--run-libc-freeres=no.")
    if vg.get("shim"):
        summ += f"; {VALGRIND_SHIM_NOTE}"
    st.say(f"valgrind: {summ}")
    return {"name": "valgrind", "ok": ok, "timeout": False, "seconds": 0, "summary": summ,
            "log_from": len(st.text()), "failure": "\n".join(lines)[:15000]}


# A RAM-dir cluster's OSD block files are sparse (bluestore_block_size, 100G by default) and grow as the cluster is
# written: a 4 MiB rados bench grew three to 21G each in 14 s, filled /dev/shm, and every OSD aborted on a short aio
# write (msg 324). Capped to fit, the cluster goes full instead. Per OSD: block.db/block.wal files, logs.
BLOCK_DEFAULT = 100 << 30       # bluestore_block_size's default
BLOCK_OVERHEAD = 2 << 30
BLOCK_MIN = 1 << 30
BLOCK_SHARE = 0.8               # of the RAM dir's free space, for this cluster's block files


def block_size_cap(st, t, nosd):
    """['-o', 'bluestore_block_size = N'] for a RAM-dir bluestore cluster that would not fit at the default."""
    if t.get("disk") or t.get("objectstore") not in (None, "bluestore") or nosd < 1:
        return []
    args = [str(a) for a in t.get("vstart_args") or []]
    if any(a in ("--memstore", "--cyanstore", "--seastore") for a in args):
        return []
    if any(re.match(r"\s*bluestore[ _]block[ _]size\s*=", o) for o in t.get("options") or []):
        return []
    base = os.path.dirname(vstart_dir(st))
    free = shutil.disk_usage(base).free
    per = (int(free * BLOCK_SHARE / nosd) - BLOCK_OVERHEAD) >> 20 << 20
    if per >= BLOCK_DEFAULT:
        return []
    if per < BLOCK_MIN:
        raise RuntimeError(f"the RAM dir {base} has {free / 2**30:.1f} GiB free, too little for {nosd} OSD block "
                           "files: use disk: true or fewer OSDs, or set bluestore_block_size in options")
    st.say(f"bluestore_block_size = {per} ({per / 2**30:.1f} GiB) per OSD: {nosd} OSDs' block files must fit the RAM "
           f"dir {base} ({free / 2**30:.1f} GiB free); a cluster written past that goes full rather than its OSDs "
           "aborting. Set bluestore_block_size in options, or disk: true, to choose otherwise.")
    return ["-o", f"bluestore_block_size = {per}"]


def vstart_dir(st):
    s, t = st.s, st.s["test"]
    base = s["cluster_disk_dir"] if t.get("disk") else s["cluster_ram_dir"]
    return os.path.join(base, str(os.getuid()), f"a{s['attempt_id']}")


def do_vstart(st):
    """do_vstart_body, but a cancel or timeout (SIGTERM) still stops the cluster and removes its dir: in the RAM
    dir, a cancelled test's OSD block files held /dev/shm (msg 324: 3 x 21G, no other cluster could start)."""
    import signal as _sig

    def on_term(*_):
        raise SystemExit(143)
    old_term = _sig.signal(_sig.SIGTERM, on_term)
    try:
        return do_vstart_body(st)
    except SystemExit:
        _sig.signal(_sig.SIGTERM, _sig.SIG_IGN)       # finish the cleanup: the unit's KILL comes later anyway
        D = vstart_dir(st)
        st.say("cancelled (SIGTERM): stopping the cluster and removing its dir")
        try:
            stop_cluster(st, D, term_wait=15)
        finally:
            shutil.rmtree(D, ignore_errors=True)
        raise
    finally:
        _sig.signal(_sig.SIGTERM, old_term)


def do_vstart_body(st):
    """A vstart cluster, workloads against it, a crash check after each, teardown. Cluster logs are kept (as
    out-logs.tgz) when anything failed."""
    import fcntl
    import glob
    import tarfile
    s, t = st.s, st.s["test"]
    bdir = s["build_dir"]
    D = vstart_dir(st)
    shutil.rmtree(D, ignore_errors=True)
    os.makedirs(D)
    conf = os.path.join(D, "ceph.conf")
    env = ceph_env(bdir, dict(t.get("env") or {}, VSTART_DEST=D, CEPH_CONF=conf, CEPH_PORT=str(s["port_base"]),
                              CQ_PORT_BASE=str(s["port_base"])))
    nosd, mdss = int(t.get("osds", 3)), int(t.get("mdss", 0))
    venv = dict(env, MON=str(t.get("mons", 1)), MGR=str(t.get("mgrs", 1)), MDS=str(mdss), OSD=str(nosd),
                FS="1" if mdss else "0")
    vcmd = [os.path.join(s["src_dir"], "src/vstart.sh"), "-n", "-x", "--without-dashboard"]
    if t.get("crimson"):
        # as crimson developers run it: the OSDs' output in out/ (where the crash check reads it), and no restart
        # wrapper, so a crashed OSD stays down
        vcmd += ["--crimson", "--crimson-smp", str(t.get("crimson_smp", 1)), "--no-restart", "--redirect-output"]
    if t.get("objectstore"):
        vcmd.append("--" + t["objectstore"])
    vcmd += [str(a) for a in t.get("vstart_args") or []]
    for o in t.get("options") or []:
        vcmd += ["-o", o]
    vcmd += block_size_cap(st, t, nosd)
    vg = valgrind_config(st, t)
    slow = 1
    if vg:
        slow = VALGRIND_SLOW
        venv["PATH"] = valgrind_wrapper(st, vg) + ":" + venv.get("PATH", os.environ.get("PATH", ""))
        for typ in sorted(vg["types"]):
            vcmd += [f"--valgrind_{typ}", "memcheck"]
        merged = {}
        for sect, k, v in vg["conf"]:
            # vstart.sh puts -o settings in every section; the per-section options of the ceph task's conf are
            # daemon options, so that is what they mean (a key in two sections: the later one wins, as logged)
            if k in merged and merged[k] != v:
                st.say(f"valgrind_from conf: {k} = {v} ([{sect}]) replaces {merged[k]}")
            merged[k] = v
        for k, v in merged.items():
            vcmd += ["-o", f"{k} = {v}"]
        st.say(f"valgrind: {', '.join(f'{k} {v}' for k, v in sorted(vg['types'].items()))}; suppressions "
               f"{vg['supp']}; XML in {os.path.join(st.dir, 'valgrind')}")
        bps = libc_breakpoints()
        if vg["shim"]:
            st.say(f"valgrind_env_shim: daemons get a setenv/putenv/clearenv shim and --run-libc-freeres=no "
                   f"({VALGRIND_SHIM_NOTE}){'; libc here has breakpoints in ' + ', '.join(bps) if bps else ''}")
        elif bps:
            st.say(f"valgrind: libc's {', '.join(bps)} start with a breakpoint on this host; a daemon that calls them "
                   "under valgrind dies with SIGTRAP (tcmalloc's init calls setenv): valgrind_env_shim: true avoids it")
    ceph = [os.path.join(bdir, "bin/ceph"), "-c", conf]

    def ceph_q(*args, timeout=30):
        try:
            r = subprocess.run(ceph + list(args), capture_output=True, text=True, cwd=bdir, env=dict(os.environ, **env),
                               timeout=timeout)
            return r.stdout
        except subprocess.TimeoutExpired:
            return ""

    # cluster starts are serialized host-wide (cephx and port races when several clusters start at once)
    lockdir = os.path.join(s["cluster_ram_dir"], ".locks")
    os.makedirs(lockdir, exist_ok=True)
    up, n_up = False, 0
    for attempt in range(1 + int(t.get("retries", 2))):
        with open(os.path.join(lockdir, "vstart-start"), "a") as lf:
            try:
                os.chmod(lf.name, 0o666)
            except OSError:
                pass
            fcntl.flock(lf, fcntl.LOCK_EX)
            # the cluster's daemons outlive vstart.sh; stop_cluster stops them (by -c D/ceph.conf)
            rc, to = st.run(vcmd, cwd=bdir, env=venv, timeout=1200 * min(slow, 3), keep_session=True)
            if rc == 0:
                # vstart can report success with OSDs that never joined (the cephx start-up race)
                for _ in range(24 * slow):
                    try:
                        n_up = json.loads(ceph_q("osd", "stat", "-f", "json") or "{}").get("num_up_osds", 0)
                    except ValueError:
                        n_up = 0
                    if n_up == nosd:
                        up = True
                        break
                    time.sleep(5)
        if up:
            break
        st.say(f"vstart rc={rc}, {n_up}/{nosd} OSDs up; restarting the cluster (attempt {attempt + 1})")
        stop_cluster(st, D, term_wait=60 if not vg else 300)
        time.sleep(20)
    rows = []
    seen = set()
    if up:
        sh = lambda c: st.run(" ".join(ceph) + " " + c, cwd=bdir, env=env, shell=True, timeout=300)
        for p in t.get("pools") or []:
            name = p["name"]
            if p.get("type", "replicated") == "erasure":
                sh(f"osd erasure-code-profile set {name}-prof {p.get('profile', 'k=2 m=1 crush-failure-domain=osd')}")
                sh(f"osd pool create {name} {p.get('pg', 16)} {p.get('pg', 16)} erasure {name}-prof")
                if p.get("overwrites", True):
                    sh(f"osd pool set {name} allow_ec_overwrites true")
                if "fastec" in p:
                    sh(f"osd pool set {name} allow_ec_optimizations {'true' if p['fastec'] else 'false'}")
            else:
                sh(f"osd pool create {name} {p.get('pg', 16)}")
            if p.get("application"):
                sh(f"osd pool application enable {name} {p['application']}")
        for c in t.get("commands") or []:
            sh(c)
        for i, w in enumerate(t.get("workloads") or []):
            wname = w.get("name") or w.get("binary") or w.get("type")
            tw = time.time()
            mark = len(st.text())
            wt = w.get("timeout", 1800)
            if w["type"] == "gtest":
                cmd = [os.path.join(bdir, "bin", w["binary"]), *w.get("args", [])]
                if w.get("filter"):
                    cmd.append(f"--gtest_filter={w['filter']}")
                rc, to = st.run(cmd, cwd=st.dir, env=env, timeout=wt)
                seg = st.text()[mark:]
                ran = sum(int(x) for x in re.findall(r"^\[=+\] (\d+) tests? from \d+ test (?:suites?|cases?) ran", seg, re.M))
                fl = sorted(set(n for n in re.findall(r"^\[  FAILED  \] ([\w/.]+)", seg, re.M) if not n.isdigit()))
                ok = rc == 0 and ran > 0 and not fl
                summ = f"{ran} ran" + (f", failed: {', '.join(fl[:5])}" if fl else "") + ("" if ran else " (0 tests ran)")
            elif w["type"] == "io_sequence":
                rc, to = st.run([os.path.join(bdir, "bin/ceph_test_rados_io_sequence"), *w.get("args", [])], cwd=st.dir,
                                env=env, timeout=wt)
                errs = len(re.findall(r"FAILED|Miscompare|mismatch", st.text()[mark:]))
                ok = (rc == 0 or (to and w.get("cap_ok", True))) and not errs
                summ = f"rc={rc}{' (ran to its time cap)' if to else ''}, error lines {errs}"
            else:  # shell
                rc, to = st.run(w["cmd"], cwd=bdir, env=env, shell=True, timeout=wt)
                ok = rc == 0 or bool(to and w.get("cap_ok"))
                summ = f"rc={rc}"
            # osds_after: a workload that stops OSDs on purpose says how many it leaves up ('any': no count)
            oa = w.get("osds_after", nosd)
            crash = cluster_check(D, None if oa == "any" else int(oa), seen)
            if crash:
                ok = False
                summ += f"; {crash}"
            rows.append({"name": wname, "ok": ok, "timeout": to, "summary": summ, "seconds": int(time.time() - tw),
                         "log_from": mark})
        if t.get("cluster_log_check") or t.get("log_ignorelist") or t.get("log_ignorelist_from"):
            pats = []
            try:
                pats = ignorelist(t, [s.get("src_dir")])
                bad = cluster_log_problems([os.path.join(D, "out", "cluster.mon.*.log")], pats)
            except RuntimeError as e:
                bad = [str(e)]
            st.say(f"cluster log check: {len(bad)} unexpected [ERR]/[WRN] line(s) ({len(pats)} ignorelist patterns)")
            for l in bad[:30]:
                st.log.write(f"  {l}\n")
            rows.append({"name": "cluster log check", "ok": not bad, "timeout": False, "seconds": 0,
                         "summary": f"{len(bad)} unexpected [ERR]/[WRN]" + (f": {bad[0][:120]}" if bad else ""),
                         "log_from": len(st.text())})
        end_mark = len(st.text())
        for j, r in enumerate(rows):          # each workload's own part of the log, for its failure excerpt
            r["log_to"] = rows[j + 1]["log_from"] if j + 1 < len(rows) else end_mark
        st.run(" ".join(ceph) + " health detail; " + " ".join(ceph) + " crash ls", cwd=bdir, env=env, shell=True,
               timeout=120)
    ok = up and rows and all(r["ok"] for r in rows)
    keep = parse_minutes(t.get("keep_on_fail"))
    if up and not ok and keep:
        # leave the failed cluster up for the agent: `cq exec <plan> <test> -- ceph pg dump`, then
        # `cq release-cluster` (or the time runs out)
        until = time.time() + keep * 60
        with open(os.path.join(st.dir, "cluster.json"), "w") as f:
            json.dump({"conf": conf, "dir": D, "build_dir": bdir, "port_base": s["port_base"], "until": until}, f)
        st.say(f"failed: cluster kept until {time.strftime('%H:%M', time.gmtime(until))} UTC for debugging "
               "(cq exec / cq release-cluster)")
        while time.time() < until and not os.path.exists(os.path.join(st.dir, "release")):
            time.sleep(5)
        st.say("releasing the kept cluster")
        try:
            os.remove(os.path.join(st.dir, "cluster.json"))
        except OSError:
            pass
    stop_cluster(st, D, term_wait=90 if not vg else int(t.get("valgrind_stop_timeout", VALGRIND_STOP)))
    if vg and up:
        rows.append(valgrind_row(st, vg, t))
        rows[-1]["log_to"] = len(st.text())
        ok = bool(rows) and all(r["ok"] for r in rows)
    out = os.path.join(D, "out")
    if os.path.isdir(out):
        # kept even when the workloads passed: a core at stop (seen only by the broker, afterwards) still fails the
        # test, and these logs tell which crash it was. The broker deletes them if the test stays passed.
        with tarfile.open(os.path.join(st.dir, "out-logs.tgz"), "w:gz", compresslevel=9 if not ok else 1) as tf:
            for p in glob.glob(os.path.join(out, "*.log")):
                tf.add(p, arcname=os.path.basename(p))
    shutil.rmtree(D, ignore_errors=True)
    with open(os.path.join(st.dir, "workloads.json"), "w") as f:
        json.dump(rows, f, indent=1)
    counts = {"ran": len(rows), "passed": sum(r["ok"] for r in rows), "failed": sum(not r["ok"] for r in rows),
              "failed_names": [r["name"] for r in rows if not r["ok"]]}
    if not up:
        summ, fail = f"vstart did not come up ({n_up}/{nosd} OSDs)", excerpt_build(st.text())
        if vg:
            vr = valgrind_row(st, vg, t)
            summ += f"; valgrind: {vr['summary']}"
            fail = (vr["failure"] + "\n\n" + fail) if vr["failure"] else fail
        return {"status": "error", "summary": summ, "counts": counts, "failure": fail}
    if not rows:
        return {"status": "error", "summary": "no workloads ran", "counts": counts}
    summ = "; ".join(f"{r['name']}: {'ok' if r['ok'] else 'FAIL'} ({r['summary'][:80]})" for r in rows)
    fail = None
    if not ok:
        r = next(r for r in rows if not r["ok"])
        fail = f"workload {r['name']}: {r['summary']}\n" + (r.get("failure") or "\n".join(
            st.text()[r["log_from"]:r.get("log_to")].splitlines()[-30:]))
    return {"status": "passed" if ok else ("timeout" if any(r["timeout"] and not r["ok"] for r in rows) else "failed"),
            "summary": summ, "counts": counts, "failure": fail, "drop_if_passed": ["out-logs.tgz"]}


def parse_minutes(v):
    if not v:
        return 0
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([mh]?)", str(v))
    if not m:
        return 0
    return min(float(m.group(1)) * (60 if m.group(2) == "h" else 1), 240)


def stop_cluster(st, D, term_wait=90):
    """Stop the cluster in D: its daemons are the ones started with -c D/ceph.conf. FUSE clients first (a mount
    under D keeps the teardown waiting: v1, 2026-11-24)."""
    rD = os.path.realpath(D)
    try:
        mounts = [l.split()[1] for l in open("/proc/mounts") if l.split()[1].startswith(rD + "/")]
    except OSError:
        mounts = []
    for mp in mounts:
        subprocess.run(["fusermount", "-uz", mp], capture_output=True)
    uid = str(os.getuid())
    subprocess.run(["pkill", "-KILL", "-u", uid, "-f", rf"(ceph|rbd)-fuse .*-c {re.escape(D)}/ceph\.conf"])
    pat = rf"(ceph-(mon|osd|mgr|mds)|crimson-osd) .*-c {re.escape(D)}/ceph\.conf"
    for sig, wait in (("-TERM", term_wait), ("-KILL", 15)):
        if subprocess.run(["pgrep", "-u", uid, "-f", pat], capture_output=True).returncode != 0:
            break
        subprocess.run(["pkill", sig, "-u", uid, "-f", pat])
        for _ in range(wait // 3):
            time.sleep(3)
            if subprocess.run(["pgrep", "-u", uid, "-f", pat], capture_output=True).returncode != 0:
                break
    st.say(f"cluster {D} stopped" + (f" (lazy-unmounted {len(mounts)} leftover mounts)" if mounts else ""))


def cluster_check(D, nosd, seen):
    """A crash since the last check: OSD processes missing (unless nosd is None: no count), or a log newly
    showing an assert or a signal."""
    import glob
    pat = rf"(ceph|crimson)-osd .*-c {re.escape(D)}/ceph\.conf"
    out = subprocess.run(["pgrep", "-u", str(os.getuid()), "-af", pat], capture_output=True, text=True).stdout
    # only the daemons themselves: not the ceph-run shell wrapper vstart runs a crimson OSD under (its command line
    # names the OSD too), nor a --mkfs run of the next OSD
    # a daemon under valgrind: the command line starts with valgrind (its process is memcheck-amd64-linux)
    up = sum(1 for l in out.splitlines() if len(l.split()) > 1 and
             (re.fullmatch(r"(ceph|crimson)-osd", os.path.basename(l.split()[1])) or
              os.path.basename(l.split()[1]) == "valgrind") and "--mkfs" not in l.split())
    asserts = []
    for p in glob.glob(os.path.join(D, "out", "*.log")):
        b = os.path.basename(p)
        if b in seen:
            continue
        with open(p, "rb") as f:
            # classic: FAILED ceph_assert / Caught signal; crimson: "In function '...', ceph_assert(...)" and
            # seastar's "Aborting on shard N"
            if re.search(rb"FAILED ceph_assert|Caught signal \((?!Terminated)|In function '[^'\n]*', ceph_assert\("
                         rb"|Aborting on shard \d", f.read()):
                asserts.append(b)
    seen.update(asserts)
    bad = []
    if nosd is not None and up != nosd:
        bad.append(f"osd processes {up}/{nosd}")
    if asserts:
        bad.append("assert/signal in " + " ".join(asserts))
    return "; ".join(bad)


def section(text, pattern, n):
    m = re.search(pattern, text)
    return section_at(text, m.start(), n) if m else None


def section_at(text, pos, n, before=False):
    lines = text[:pos].count("\n")
    all_ = text.splitlines()
    a = max(0, lines - (n if before else 3))
    b = lines + (3 if before else n)
    return "\n".join(l[:300] for l in all_[a:b])


# CPU used outside cq, for alone steps: cq empties the host of its own work, but other processes (security agents,
# monitors, interactive sessions) keep running. "Inside cq" is every cq unit and the broker (by cgroup, in root mode;
# in dev mode: this step's process tree); everything else, kernel threads included, is outside.
CQ_CGROUP = re.compile(r"/cq-[^/]*\.slice/|/cq-broker\.service")
OUTSIDE_EVERY = 5


def cpu_snapshot():
    """{t, busy, irq, inside, procs: {pid: (cpu_s, comm, inside)}}: the host's busy and irq CPU seconds (/proc/stat),
    this step's own, and each process's (utime + stime)."""
    tick = os.sysconf("SC_CLK_TCK")
    with open("/proc/stat") as f:
        v = [int(x) for x in f.readline().split()[1:]]
    busy, irq = (v[0] + v[1] + v[2]) / tick, (v[5] + v[6]) / tick       # user nice system | irq softirq
    me = os.getpid()
    try:
        with open("/proc/self/cgroup") as f:
            mycg = f.read().strip().split("::")[-1]
    except OSError:
        mycg = ""
    own_unit = bool(CQ_CGROUP.search(mycg + "/"))
    procs, kids, raw = {}, {}, {}
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        try:
            with open(f"/proc/{d}/stat") as f:
                st = f.read()
            with open(f"/proc/{d}/cgroup") as f:
                cg = f.read().strip().split("::")[-1]
        except OSError:
            continue
        comm = st[st.index("(") + 1:st.rindex(")")]
        x = st[st.rindex(")") + 2:].split()
        pid, ppid = int(d), int(x[1])
        raw[pid] = (int(x[11]) + int(x[12])) / tick, (int(x[13]) + int(x[14])) / tick   # own, reaped children
        kids.setdefault(ppid, []).append(pid)
        procs[pid] = [raw[pid][0], comm, bool(CQ_CGROUP.search(cg + "/"))]
    tree, todo = set(), [me]
    while todo:
        p = todo.pop()
        if p not in tree:
            tree.add(p)
            todo.extend(kids.get(p, []))
    for p in tree:
        if p in procs:
            procs[p][2] = True
    # every cq unit (cq.slice holds the per-user slices) and the broker; plus, when this step is not in a cq unit
    # (dev mode), its own process tree, with what its finished children used
    inside = 0.0
    for cg in ("/cq.slice", "/system.slice/cq-broker.service"):
        try:
            with open(f"/sys/fs/cgroup{cg}/cpu.stat") as f:
                inside += int(f.readline().split()[1]) / 1e6
        except (OSError, ValueError, IndexError):
            pass
    if not own_unit:
        inside += sum(sum(raw[p]) for p in tree if p in raw)
    return {"t": time.time(), "busy": busy, "irq": irq, "inside": inside,
            "procs": {p: tuple(v) for p, v in procs.items()}}


def outside_delta(a, b):
    """Cores used outside cq between two snapshots, and by which processes (by name)."""
    dt = max(1e-6, b["t"] - a["t"])
    cores = max(0.0, (b["busy"] - a["busy"]) - (b["inside"] - a["inside"])) / dt
    by = {}
    for pid, (c, comm, ins) in b["procs"].items():
        old = a["procs"].get(pid)
        if ins or not old or old[1] != comm:
            continue
        if c > old[0]:
            by[comm] = by.get(comm, 0.0) + (c - old[0]) / dt
    return {"cores": cores, "irq": max(0.0, b["irq"] - a["irq"]) / dt, "procs": by}


def top_procs(by, n=3):
    return ", ".join(f"{k} {v:.2f}" for k, v in sorted(by.items(), key=lambda kv: -kv[1])[:n] if v >= 0.01)


class OutsideCpu:
    """Waits (before an alone step) for the host to quiet, then samples it while the step runs."""

    def __init__(self, st, opts):
        self.st, self.opts, self.rows, self.by = st, opts or {}, [], {}
        self.waited, self.quiet = 0.0, True
        self.stop = __import__("threading").Event()
        self.path = os.path.join(st.dir, "outside-cpu.tsv")

    def wait_quiet(self):
        lim = self.opts.get("max_outside_cpu")
        if lim is None:
            return
        limit_s, t0 = float(self.opts.get("outside_cpu_wait", 900)), time.time()
        self.st.say(f"alone: waiting until processes outside cq use under {lim} cores (up to {int(limit_s)} s)")
        prev = cpu_snapshot()
        while True:
            time.sleep(OUTSIDE_EVERY)
            cur = cpu_snapshot()
            d = outside_delta(prev, cur)
            prev = cur
            self.waited = time.time() - t0
            if d["cores"] < lim:
                self.st.say(f"alone: outside cq {d['cores']:.2f} cores after {int(self.waited)} s; starting")
                return
            if self.waited >= limit_s:
                self.quiet = False
                self.busy_at_start = (d["cores"], top_procs(d["procs"]))
                self.st.say(f"alone: outside cq still {d['cores']:.2f} cores ({top_procs(d['procs'])}) after "
                            f"{int(self.waited)} s; starting anyway")
                return

    def start(self):
        import threading
        self.prev = cpu_snapshot()
        with open(self.path, "w") as f:
            f.write("utc\toutside_cores\tirq_cores\ttop_outside\n")
        self.th = threading.Thread(target=self.loop, daemon=True)
        self.th.start()

    def sample(self):
        cur = cpu_snapshot()
        d = outside_delta(self.prev, cur)
        dt = cur["t"] - self.prev["t"]
        self.prev = cur
        if dt < 0.05:
            return
        self.rows.append((dt, d["cores"]))
        for k, v in d["procs"].items():
            self.by[k] = self.by.get(k, 0.0) + v * dt
        with open(self.path, "a") as f:
            f.write(f"{time.strftime('%H:%M:%S', time.gmtime(cur['t']))}\t{d['cores']:.2f}\t{d['irq']:.2f}\t"
                    f"{top_procs(d['procs'], 5)}\n")

    def loop(self):
        while not self.stop.wait(OUTSIDE_EVERY):
            try:
                self.sample()
            except Exception as e:      # sampling must never fail the step
                self.st.say(f"outside-cpu sampling: {e!r}")

    def finish(self, r):
        self.stop.set()
        self.th.join(timeout=10)
        try:
            self.sample()
        except Exception:
            pass
        total = sum(dt for dt, _ in self.rows)
        mean = sum(dt * c for dt, c in self.rows) / total if total else 0.0
        peak = max((c for _, c in self.rows), default=0.0)
        top = top_procs({k: v / total for k, v in self.by.items()}) if total else ""
        note = (f"outside cq: mean {mean:.2f}, peak {peak:.2f} cores" + (f" ({top})" if top else "")) if total \
            else "outside cq: not sampled (the step was too short)"
        if not self.quiet:
            c, tp = self.busy_at_start
            note += (f"; host still busy at start ({c:.2f} cores > max_outside_cpu "
                     f"{self.opts['max_outside_cpu']} after {int(self.waited)} s)")
        elif self.waited:
            note += f"; waited {int(self.waited)} s for the host to quiet"
        r["summary"] = f"{r.get('summary') or ''}; {note}".lstrip("; ")
        r.setdefault("counts", {})["outside_cpu"] = {"mean": round(mean, 3), "peak": round(peak, 3), "top": top,
                                                     "waited_s": int(self.waited), "quiet_at_start": self.quiet}


KIND_FN = {"build": do_build, "shell": do_shell, "ctest": do_ctest, "gtest": do_gtest, "standalone": do_standalone,
           "vstart": do_vstart, "tox": do_tox, "kvm": do_kvm, "kbuild": do_kbuild}


def main(path):
    st = Step(path)
    st.say(f"cq executor: {st.s['kind']} as uid {os.getuid()}")
    oc = OutsideCpu(st, st.s.get("alone")) if st.s.get("alone") is not None else None
    if oc:
        oc.wait_quiet()
        st.deadline = time.time() + st.s.get("timeout", 3600)     # the wait is not the step's time
        oc.start()
    try:
        r = KIND_FN[st.s["kind"]](st)
    except Exception as e:  # the harness failed, not the test
        import traceback
        st.log.write(traceback.format_exc())
        r = {"status": "error", "summary": f"executor error: {e!r}"[:300], "failure": st.tail()}
    r.setdefault("counts", {})
    if oc:
        oc.finish(r)
    with open(os.path.join(st.dir, "result.json.tmp"), "w") as f:
        json.dump(r, f)
    os.rename(os.path.join(st.dir, "result.json.tmp"), os.path.join(st.dir, "result.json"))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
