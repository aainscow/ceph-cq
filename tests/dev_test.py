#!/usr/bin/env python3
"""End-to-end test of cq in dev (shared-identity) mode on a toy git repo: builds, every phase-1 kind, the 0-test
guard, expect: fail with script_from, automatic base runs, flaky detection, port locks, alone, rebuild, holds,
cleanup, cancel and rename.

    python3 tests/dev_test.py [workdir]      (default: a new directory under /tmp; needs cmake, ninja, cc, git)
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CQ = [sys.executable, os.path.join(REPO, "bin", "cq")]
NAME = "cq dev test"
fails = []


def sh(cmd, cwd=None, check=True):
    r = subprocess.run(cmd, cwd=cwd, shell=isinstance(cmd, str), capture_output=True, text=True)
    if check and r.returncode:
        raise SystemExit(f"{cmd}: {r.stderr}")
    return r.stdout


def cq(*args, inp=None, check=True):
    r = subprocess.run([*CQ, "--name", NAME, *args], input=inp, capture_output=True, text=True, env=ENV)
    if check and r.returncode:
        raise SystemExit(f"cq {' '.join(args)}: {r.stderr}")
    return r.stdout


def check(cond, what):
    print(f"  {'ok  ' if cond else 'FAIL'} {what}")
    if not cond:
        fails.append(what)


def plan(name):
    return json.loads(cq("--json", "show", name))["plan"]


def wait_done(name, timeout=180):
    end = time.time() + timeout
    while time.time() < end:
        p = plan(name)
        if p["state"] == "done":
            return {t["name"]: t for t in p["tests"]}
        time.sleep(2)
    raise SystemExit(f"plan {name} not done after {timeout} s")


def make_toy(d):
    os.makedirs(f"{d}/qa/standalone/misc")
    os.makedirs(f"{d}/qa/standalone/conc")
    os.makedirs(f"{d}/qa/standalone/cwd")
    os.makedirs(f"{d}/qa/standalone/wrap")
    os.makedirs(f"{d}/qa/suites")
    os.makedirs(f"{d}/src")
    files = {
        "CMakeLists.txt": "cmake_minimum_required(VERSION 3.10)\nproject(toy C)\n"
                          "set(CMAKE_RUNTIME_OUTPUT_DIRECTORY ${CMAKE_BINARY_DIR}/bin)\nadd_executable(fake_gtest fake.c)\n"
                          "add_custom_target(slowdown ALL COMMAND sh -c \"test ! -f ${CMAKE_SOURCE_DIR}/SLOW || sleep 12\" VERBATIM)\n"
                          "add_custom_target(gitver ALL COMMAND sh ${CMAKE_SOURCE_DIR}/gitver.sh ${CMAKE_SOURCE_DIR})\n"
                          "add_custom_target(broken ALL COMMAND sh -c \"test ! -f ${CMAKE_SOURCE_DIR}/BROKEN\")\n"
                          "if(WITH_CRIMSON)\nadd_executable(crimson-osd fake.c)\nendif()\n"
                          "add_executable(ceph-osd toyosd.c)\n"
                          "enable_testing()\nadd_test(NAME t_ok COMMAND true)\n"
                          "add_test(NAME t_bug COMMAND sh -c \"test -f ${CMAKE_SOURCE_DIR}/FIXED\")\n",
        # what an old ceph GetGitRevisionDescription (before 9023446167a) takes as a detached checkout's commit:
        # HEAD of the git dir, or of its commondir in a worktree
        "gitver.sh": 'g=$1/.git\nif [ -f "$g" ]; then g=$(sed -n "s/^gitdir: //p" "$g"); fi\n'
                     'if [ -f "$g/commondir" ]; then c=$(cat "$g/commondir"); case $c in /*) g=$c;; *) g=$g/$c;; esac; fi\n'
                     'head -1 "$g/HEAD" > gitver.txt\n',
        "fake.c": r'''#include <stdio.h>
#include <string.h>
#include <stdlib.h>
#include <unistd.h>
int main(int c, char **v) {
  const char *f = "";
  for (int i = 1; i < c; i++) if (!strncmp(v[i], "--gtest_filter=", 15)) f = v[i] + 15;
  if (!strcmp(f, "None*")) { printf("[==========] 0 tests from 0 test suites ran. (0 ms total)\n[  PASSED  ] 0 tests.\n"); return 0; }
  if (getenv("NEED_BUILD_CWD") && access("bin/fake_gtest", X_OK)) {   /* a fixture that loads ./lib, as ctest runs it */
    printf("[==========] 1 test from 1 test suite ran. (1 ms total)\ndlopen(./lib/libec_jerasure.so): No such file\n"
           "[  PASSED  ] 0 tests.\n[  FAILED  ] 1 test, listed below:\n[  FAILED  ] Suite.NeedsBuildCwd\n"); return 1; }
  int flaky = getenv("FLAKY") && getpid() % 2;
  printf("[==========] 3 tests from 1 test suite ran. (1 ms total)\n");
  if (flaky) { printf("x.cc:1: Failure\n[  FAILED  ] Suite.Flaky\n[  PASSED  ] 2 tests.\n[  FAILED  ] 1 test, listed below:\n[  FAILED  ] Suite.Flaky\n"); return 1; }
  printf("x.cc:2: Skipped\nneeds a feature\n[  PASSED  ] 2 tests.\n[  SKIPPED ] 1 test, listed below:\n[  SKIPPED ] Suite.NeedsFeature\n"); return 0;
}
''',
        # an OSD for valgrind tests: runs until SIGTERM, then exits (so memcheck's leak check runs); leaks if asked
        "toyosd.c": r'''#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
static volatile sig_atomic_t stop;
static void on_term(int s) { stop = 1; }
void *volatile keep;     /* volatile: an optimized build must not drop the mallocs */
/* many blocks: one lost pointer can linger in a register and count as reachable at exit */
__attribute__((noinline)) void toy_leak(void) { for (int i = 0; i < 100; i++) { void *p = malloc(64); memset(p, 1, 64); keep = p; } keep = 0; }
/* sleep, not pause: a SIGTERM landing between the test and pause() would be lost (valgrind makes that likely) */
/* <conf dir>/osd.ready once running (valgrind can take seconds to reach main): the test waits for it */
int main(int c, char **v) {
  signal(SIGTERM, on_term);
  if (getenv("TOY_VG_LEAK")) toy_leak();
  if (getenv("TOY_VG_SETENV")) setenv("TOY_SET", "1", 1);   /* as tcmalloc does at library init */
  for (int i = 1; i + 1 < c; i++) if (!strcmp(v[i], "-c")) {
    char r[4096]; strncpy(r, v[i + 1], sizeof(r) - 16); r[sizeof(r) - 16] = 0;
    char *sl = strrchr(r, '/'); strcpy(sl ? sl + 1 : r, "osd.ready"); FILE *f = fopen(r, "w"); if (f) fclose(f); }
  while (!stop) sleep(1);
  return 0; }
''',
        "qa/valgrind.supp": "# the branch's suppressions (none in the toy)\n",
        "qa/toy-leak.supp": "{\n   toy_leak\n   Memcheck:Leak\n   match-leak-kinds: definite\n   fun:malloc\n   fun:toy_leak\n   ...\n}\n",
        "qa/suites/vg.yaml": "overrides:\n  ceph:\n    conf:\n      osd:\n        osd fast shutdown: false\n"
                             "    valgrind:\n      osd: [--tool=memcheck, --leak-check=full]\n",
        # a vstart.sh that says how it was called (a crimson test's arguments), then fails, unless asked for an MDS:
        # then a fake cluster comes up, an OSD that leaves vstart's session (as ceph-osd does) and an MDS that stays
        # in it (as ceph-mds does), with a bin/ceph that says the OSD is up
        "src/vstart.sh": '#!/bin/bash\necho "toy vstart: $*"\n[ "${MDS:-0}" -gt 0 ] || exit 1\n'
                         'mkdir -p bin "$VSTART_DEST/out"; echo osd-log > "$VSTART_DEST/out/osd.0.log"\n'
                         'printf \'#!/bin/sh\\necho "{\\\\"num_up_osds\\\\": 1}"\\n\' > bin/ceph; chmod +x bin/ceph\n'
                         # --valgrind_osd <tool>: as vstart.sh's run() does (prunb valgrind --tool=... <daemon> -f)
                         'vg=; p=; for a in "$@"; do [ "$p" = --valgrind_osd ] && vg=$a; p=$a; done\n'
                         'if [ -n "$vg" ]; then PATH=$PWD/bin:$PATH valgrind --tool="$vg" "$PWD/bin/ceph-osd" -i 0 '
                         '-c "$VSTART_DEST/ceph.conf" -f </dev/null >/dev/null 2>&1 &\nelse\n'
                         'setsid perl -e \'$0 = shift; sleep 600\' "ceph-osd -i 0 -c $VSTART_DEST/ceph.conf" '
                         '</dev/null >/dev/null 2>&1 &\nfi\n'
                         'perl -e \'$0 = shift; sleep 600\' "ceph-mds -i a -c $VSTART_DEST/ceph.conf" '
                         '</dev/null >/dev/null 2>&1 &\nexit 0\n',
        "qa/standalone/misc/pass.sh": '#!/bin/bash\nexport CEPH_MON="127.0.0.1:7999"\nTEST_ok() { echo fine; }\nTEST_ok\n',
        "qa/standalone/misc/leaves.sh": '#!/bin/bash\nmkdir -p td/leaves && echo daemon-log > td/leaves/osd.0.log\n'
                                        'TEST_x() { return 1; }\nTEST_x\n',
        # two scripts that run at once on one build: the fast one must not clean up the slow one's cluster dir
        "qa/standalone/conc/slow.sh": '#!/bin/bash\nmkdir -p td/slow && echo log > td/slow/osd.0.log\nsleep 8\n'
                                      'TEST_dir_kept() { test -f td/slow/osd.0.log || return 1; }\nTEST_dir_kept\n',
        "qa/standalone/conc/fast.sh": '#!/bin/bash\nmkdir -p td/fast\nsleep 2\n',
        # a script that leaves plain files in its cwd (mon-stretch-fail-recovery leaves crushmap*)
        "qa/standalone/cwd/litter.sh": '#!/bin/bash\necho map > crushmap && echo txt > crushmap.txt\n',
        # a wrapper that runs a sibling script, whose fixed port is in the sibling only (msg 189)
        "qa/standalone/wrap/inner.sh": '#!/bin/bash\nexport CEPH_MON="127.0.0.1:7998"\nsleep 3\n',
        "qa/standalone/wrap/outer.sh": '#!/bin/bash\nexec bash "$(dirname "$0")/inner.sh" "$@"\n',
        # a wrapper whose sibling is missing: the script never runs (rc=127), which is no evidence of anything
        "qa/standalone/wrap/gone.sh": '#!/bin/bash\nexec "$(dirname "$0")/no-such-script.sh" "$@"\n',
        "qa/standalone/misc/bug.sh": '#!/bin/bash\nexport CEPH_MON="127.0.0.1:7999"\n'
                                     'TEST_bug() { test -f $CEPH_ROOT/FIXED || return 1; }\nTEST_bug\n',
    }
    for f, c in files.items():
        with open(os.path.join(d, f), "w") as fh:
            fh.write(c)
    os.chmod(f"{d}/src/vstart.sh", 0o755)
    sh("git init -q -b main . && git -c user.name=t -c user.email=t@t add -A && "
       "git -c user.name=t -c user.email=t@t commit -qm base && git tag base", cwd=d)
    open(f"{d}/FIXED", "w").close()
    with open(f"{d}/qa/standalone/misc/newtest.sh", "w") as fh:
        fh.write('#!/bin/bash\nTEST_catches() { test -f $CEPH_ROOT/FIXED || return 1; }\nTEST_catches\n')
    sh("git add -A && git -c user.name=t -c user.email=t@t commit -qm fix && git branch fix", cwd=d)
    # a branch whose build is slow (for a rebuild while it builds)
    sh("git checkout -q -b slow base && touch SLOW && git add SLOW && git -c user.name=t -c user.email=t@t commit -qm slow "
       "&& git checkout -q main", cwd=d)
    # another slow commit, built only by the plan that is cancelled while it builds
    sh("git checkout -q -b slowc slow && git -c user.name=t -c user.email=t@t commit -q --allow-empty -m slowc "
       "&& git checkout -q main", cwd=d)
    # a commit where one unrelated target fails to build (as a release ref's test binary can)
    sh("git checkout -q -b broken fix && touch BROKEN && git add BROKEN && git -c user.name=t -c user.email=t@t commit "
       "-qm broken && git checkout -q main", cwd=d)
    # a commit two plans build separately (a cleanup must not delete it under the one still waiting for it)
    sh("git branch share2 fix && git checkout -q share2 && git -c user.name=t -c user.email=t@t commit -q --allow-empty "
       "-m share2 && git checkout -q main", cwd=d)
    sh("git branch share fix && git checkout -q share && git -c user.name=t -c user.email=t@t commit -q --allow-empty "
       "-m share && git checkout -q main", cwd=d)


def main():
    global ENV
    work = sys.argv[1] if len(sys.argv) > 1 else tempfile.mkdtemp(prefix="cq-dev-test-", dir=os.environ.get("CQ_TEST_DIR") or os.path.dirname(REPO))  # /tmp may be noexec
    toy = os.path.join(work, "toy")
    make_toy(toy)
    site = os.path.join(work, "site.yaml")
    shutil.copytree(os.path.join(REPO, "prompts"), os.path.join(work, "prompts"))
    with open(site, "w") as f:
        f.write(f"root: {work}/root\nmax_steps: 3\nmax_build_jobs: 4\nmin_free_gb: 1\nbuild_estimate_gb: 1\nccache_dir: {work}/ccache\n"
                f"port_base: 31000\ncluster_ram_dir: {work}/clusters-ram\nprompts_dir: {work}/prompts\n"
                f"local_prompts: {work}/local-prompts\ntrees:\n  toy: {{repo: {toy}, toolchain: system, targets: [all], submodules: false}}\n")
    os.makedirs(os.path.join(work, "local-prompts"))
    with open(os.path.join(work, "local-prompts", "guide-areas.md"), "w") as f:
        f.write("LOCAL TREE NOTE: the downstream tree here uses GCC 11.\n")
    ENV = dict(os.environ, CQ_SITE=site, CQ_ORPHAN_AGE="0",   # a build dir a rebuild just left is cleanable at once
               CQ_COREDUMP_JOURNAL=os.path.join(work, "fake-coredumps.json"))   # cores the tests fake
    for k in ("CLAUDE_CODE_SESSION_ID", "CLAUDE_CONFIG_DIR"):   # not the title of the chat running this test
        ENV.pop(k, None)
    broker = subprocess.Popen([sys.executable, os.path.join(REPO, "bin", "cq-broker")], env=ENV,
                              stdout=open(os.path.join(work, "broker.log"), "w"), stderr=subprocess.STDOUT)
    try:
        sock = os.path.join(work, "root", "broker.sock")
        for _ in range(720):            # a busy host can make startup take a minute or more
            if os.path.exists(sock):
                break
            time.sleep(0.25)
        print("hello")
        r = subprocess.run([*CQ, "hello", "--name", "host-12"], capture_output=True, text=True, env=ENV)
        check(r.returncode != 0 and "automatic" in r.stderr, "an automatic-looking name is refused")
        check("You are 'cq dev test'" in cq("hello", "--name", NAME), "hello registers the name")
        ph = "build-1ae3 (title not yet given)"
        subprocess.run([*CQ, "hello", "--name", ph], capture_output=True, text=True, env=ENV)
        r = subprocess.run([*CQ, "--name", ph, "submit", "-"], input="name: pph\nreview: {skip: dev}\ntests: "
                           "{x: {kind: shell, cmd: 'true'}}\n", capture_output=True, text=True, env=ENV)
        check(r.returncode != 0 and "placeholder" in r.stderr and "/rename" in r.stderr,
              "submit is refused under a placeholder name")
        r = subprocess.run([*CQ, "--name", NAME, "plans"], capture_output=True, text=True, env=ENV)
        check(f"cq: as '{NAME}'" in r.stderr.splitlines()[0], "every command says on stderr which name it runs as")
        d = os.path.join(work, "kport")
        os.makedirs(d, exist_ok=True)
        r = subprocess.run([*CQ, "hello", "--name", "kport"], capture_output=True, text=True, env=ENV, cwd=d)
        check(r.returncode != 0 and "working directory" in r.stderr, "a name that is just the working directory is refused")

        print("a Claude Code chat's name is its /rename title, which cq reads itself (chats could not see it)")
        cc = os.path.join(work, "claude-config")
        sid = "0b5e0c1a-1111-4222-8333-444455556666"
        tpath = os.path.join(cc, "projects", "-some-project", sid + ".jsonl")
        os.makedirs(os.path.dirname(tpath), exist_ok=True)

        def transcript(*titles):
            with open(tpath, "w") as f:
                f.write(json.dumps({"type": "user", "message": {"content": "hi"}}) + "\n")
                for t in titles:   # each title is followed by a big turn, so it lies far from the transcript's end
                    f.write(json.dumps({"type": "custom-title", "customTitle": t, "sessionId": sid}) + "\n")
                    f.write(json.dumps({"type": "assistant", "message": {"content": "x" * 3_000_000}}) + "\n")
        tenv = {k: v for k, v in ENV.items() if k != "CQ_NAME"}
        tenv.update(CLAUDE_CONFIG_DIR=cc, CLAUDE_CODE_SESSION_ID=sid)
        transcript("Titled Chat")
        r = subprocess.run([*CQ, "hello"], capture_output=True, text=True, env=tenv)
        check(r.returncode == 0 and "You are 'Titled Chat'" in r.stdout, "hello with no name takes the chat's title")
        transcript("Titled Chat", "Renamed Chat")
        r = subprocess.run([*CQ, "plans"], capture_output=True, text=True, env=dict(tenv, CQ_NAME="Titled Chat"))
        check(r.returncode == 0 and "cq: as 'Renamed Chat'" in r.stderr, "after a /rename the title wins over a stale CQ_NAME")
        r = subprocess.run([*CQ, "events"], capture_output=True, text=True, env=dict(tenv, CQ_NAME="Renamed Chat"))
        check("'Titled Chat' renamed to 'Renamed Chat'" in r.stdout, "the chat's old name is renamed, keeping its plans")
        r = subprocess.run([*CQ, "--name", NAME, "plans"], capture_output=True, text=True, env=tenv)
        check(f"cq: as '{NAME}'" in r.stderr, "an explicit --name still wins (a chat acting for another)")

        print("plan 1: kinds, guard, expect fail, base runs")
        cq("submit", "-", inp="""
name: p1
review: {skip: 'dev test of the runners'}
refs: {branch: fix, base: base}
builds: {b: {tree: toy, ref: branch}, base: {tree: toy, ref: base}}
tests:
  unit:     {kind: ctest, build: b, compare_with: base}
  gt:       {kind: gtest, build: b, binary: fake_gtest}
  gt-empty: {kind: gtest, build: b, binary: fake_gtest, filter: 'None*'}
  gt-cwd:   {kind: gtest, build: b, binary: fake_gtest, env: {NEED_BUILD_CWD: '1'}}
  sa:       {kind: standalone, build: b, script: 'misc/*.sh'}
  repro:    {kind: standalone, build: base, script_from: b, script: misc/newtest.sh, expect: fail}
  bad:      {kind: shell, build: b, cmd: 'exit 3', compare_with: base}
  bug:      {kind: ctest, build: base, regex: t_bug}
""")
        t = wait_done("p1")
        check(t["unit"]["status"] == "passed", "ctest passes on the fix")
        check(t["gt"]["status"] == "passed" and t["gt"]["attempts"][-1]["counts"]["skipped"] == 1
              and t["gt"]["attempts"][-1]["counts"]["skip_reasons"] == ["needs a feature"], "gtest: skips and reasons counted")
        check(t["gt-empty"]["status"] == "error", "0 tests ran is an error, not a pass")
        check(t["gt-cwd"]["status"] == "passed", "gtest runs the binary from the build dir, as ctest does (feature "
              f"request #11: ./lib): {t['gt-cwd']['status']} {t['gt-cwd']['attempts'][-1]['summary']}")
        check(sorted(n for n in t if n.startswith("sa/")) == ["sa/bug", "sa/leaves", "sa/newtest", "sa/pass"],
              "glob: one test per script")
        check(t["repro"]["status"] == "passed" and "as expected" in t["repro"]["attempts"][-1]["summary"],
              "expect: fail + script_from: the new test fails on base code")
        check(t["bad"]["verdict"] == "same-on-base" and "bad@base" in t, "a failure gets an automatic base run and verdict")
        check(t["bug"]["status"] == "failed", "ctest failure counted")
        # a build that only supplies scripts (script_from) and that no test runs on must still be built (msg 184: it
        # stayed pending for an hour and its tests never ran)
        cq("submit", "-", inp="name: pscr\nreview: {skip: dev}\nbuilds: {b: {tree: toy, ref: fix}, base: {tree: toy, ref: base}}\n"
                              "tests: {repro: {kind: standalone, build: base, script_from: b, script: misc/newtest.sh, "
                              "expect: fail}}\n")
        for _ in range(90):
            if plan("pscr")["state"] == "done":
                break
            time.sleep(1)
        ps = plan("pscr")
        check(ps["state"] == "done", "a build only scripts come from (script_from) is built, and its test runs "
              f"({ps['state']}; builds {[(b['name'], b['status']) for b in ps['builds']]})")

        print("plan 2: flaky, ports, alone, rebuild")
        cq("submit", "-", inp="""
name: p2
review: {skip: 'dev test of the runners'}
builds: {b: {tree: toy, ref: fix}, base: {tree: toy, ref: base}}
tests:
  flaky:  {kind: gtest, build: b, binary: fake_gtest, env: {FLAKY: '1'}}
  sa-a:   {kind: standalone, build: b, script: misc/pass.sh}
  sa-b:   {kind: standalone, build: b, script: misc/pass.sh, env: {X: '1'}}
  timing: {kind: shell, build: b, cmd: 'sleep 1', alone: true}
  slow:   {kind: shell, build: b, cmd: 'sleep 3'}
  bug:    {kind: ctest, build: base, regex: t_bug}
""")
        wait_done("p2")
        cq("rerun", "p2", "flaky", "--times", "8")
        t = wait_done("p2")
        check(t["flaky"]["status"] == "flaky", "pass and fail on one commit: flaky")
        a, b = t["sa-a"]["attempts"][-1], t["sa-b"]["attempts"][-1]
        check(a["ended"] <= b["started"] or b["ended"] <= a["started"], "scripts sharing a hard-coded port never overlap")
        cq("submit", "-", inp="name: pwrap\nreview: {skip: dev}\nbuilds: {b: {tree: toy, ref: fix}}\ntests:\n"
                              "  w-in:  {kind: standalone, build: b, script: wrap/inner.sh}\n"
                              "  w-out: {kind: standalone, build: b, script: wrap/outer.sh}\n")
        tw = wait_done("pwrap")
        a, b = tw["w-in"]["attempts"][-1], tw["w-out"]["attempts"][-1]
        check(a["ended"] <= b["started"] or b["ended"] <= a["started"],
              "a wrapper that runs a sibling script never overlaps the sibling's fixed port")
        cq("submit", "-", inp="name: pgone\nreview: {skip: dev}\nbuilds: {b: {tree: toy, ref: fix}}\ntests:\n"
                              "  g: {kind: standalone, build: b, script: wrap/gone.sh, expect: fail}\n")
        g = wait_done("pgone")["g"]
        check(g["status"] == "error", "expect: fail does not take a script that never ran (rc=127) as the expected "
              f"failure ({g['status']}: {g['attempts'][-1]['summary']})")
        tm, sl = t["timing"]["attempts"][0], t["slow"]["attempts"][0]
        check(tm["started"] >= sl["ended"] or tm["ended"] <= sl["started"], "an alone test runs with the host to itself")
        cq("rebuild", "p2", "base", "--ref", "fix")
        t = wait_done("p2")
        check(t["bug"]["status"] == "passed", "rebuild onto the fix re-runs the build's tests")

        print("sequences")
        cq("submit", "-", inp="""
name: pseq
review: {skip: 'dev test of the runners'}
builds: {b: {tree: toy, ref: fix}, base: {tree: toy, ref: base}}
tests:
  first:   {kind: shell, build: b, cmd: 'sleep 2'}
  breaks:  {kind: ctest, build: base, regex: t_bug}
  after:   {kind: shell, build: b, cmd: 'true'}
  gated:   {kind: shell, build: b, cmd: 'true'}
  gated-ok: {kind: shell, build: b, cmd: 'true'}
sequence:
  - run: [first, breaks]
  - run: [after]
  - when: {passed: [breaks]}
    run: [gated]
  - when: {failed: [breaks]}
    run: [gated-ok]
""")
        t = wait_done("pseq")
        check(t["after"]["attempts"][0]["started"] >= t["first"]["attempts"][0]["ended"],
              "a later stage waits for the earlier ones")
        check(t["gated"]["status"] == "skipped" and "breaks not passed" in t["gated"]["attempts"][0]["summary"],
              "a stage whose condition fails is skipped, with the reason")
        check(t["gated-ok"]["status"] == "passed", "a stage whose condition holds runs")

        print("review: cq questions the plan before it runs")
        r = cq("submit", "-", inp="""
name: prev
refs: {branch: fix, base: base}
builds: {b: {tree: toy, ref: branch}, base: {tree: toy, ref: base}}
tests:
  unit: {kind: ctest, build: b}
""")
        p = plan("prev")
        ids = {q["id"] for q in p["review"]["questions"]}
        check(p["state"] == "review" and {"goal", "acceptance", "compare", "area-standalone-qa"} <= ids,
              f"a thin plan waits, with questions (asked: {sorted(ids)})")
        r = subprocess.run([*CQ, "--name", NAME, "answer", "prev", "goal", "short"], capture_output=True, text=True, env=ENV)
        check(r.returncode != 0 and "too short" in r.stderr, "a one-word answer is refused")
        cq("answer", "prev", "-", inp="goal: does the fix make t_bug pass without breaking t_ok?\n"
           "acceptance: unit passes on the fix; anything else is a no\ncompare: t_bug fails on base by design, comparing adds nothing\n")
        p = plan("prev")
        check(p["state"] == "review", "still waiting while a question is open")
        cq("submit", "--replace", "-", inp="""
name: prev
goal: does the fix make t_bug pass without breaking t_ok?
acceptance: unit passes; standalone scripts pass
review: {answers: {reproducer: 'ctest t_bug on base is the reproducer: it fails there and passes on the fix'}}
refs: {branch: fix, base: base}
builds: {b: {tree: toy, ref: branch}, base: {tree: toy, ref: base}}
tests:
  unit: {kind: ctest, build: b, compare_with: base}
  sa:   {kind: standalone, build: b, script: misc/pass.sh, compare_with: base}
""")
        t = wait_done("prev")
        check(plan("prev")["review"]["answers"].get("compare") is None and t["unit"]["status"] == "passed",
              "a revised plan that addresses the questions runs")

        print("known failures, td logs, build-less tests, locked, priority, eta")
        cq("submit", "-", inp="""
name: pmisc
review: {skip: dev}
known_failures: [{test: 't_bug', why: 'fails on base by design'}]
builds: {base: {tree: toy, ref: base}, b: {tree: toy, ref: fix}}
tests:
  kf:     {kind: ctest, build: base, regex: t_bug}
  leaves: {kind: standalone, build: b, script: misc/leaves.sh, disk: true}
  nob:    {kind: shell, cmd: 'echo no build here; pwd'}
  litter: {kind: standalone, build: b, script: cwd/litter.sh}
""")
        t = wait_done("pmisc")
        check(t["litter"]["status"] == "passed", "a standalone that leaves files in its cwd still passes "
              f"({t['litter']['status']}: {t['litter']['attempts'][-1].get('summary')})")
        check(t["kf"]["status"] == "known-fail", "a known failure is known-fail, not failed")
        d = t["leaves"]["attempts"][-1]["dir"]
        bdir = [b for b in plan("pmisc")["builds"] if b["name"] == "b"][0]["path"]
        check(os.path.exists(os.path.join(d, "td-logs.tgz")) and not os.path.exists(os.path.join(bdir, "td", "leaves")),
              "a failed standalone keeps its td logs and leaves no td dir behind")
        check(t["nob"]["status"] == "passed", "a shell test needs no build")
        bsha = [b for b in plan("pmisc")["builds"] if b["name"] == "b"][0]["sha"]
        gv = open(os.path.join(bdir, "gitver.txt")).read().strip() if os.path.exists(os.path.join(bdir, "gitver.txt")) else None
        check(gv == bsha, f"an old ceph tree's version module finds the build's commit in the checkout ({gv})")
        cq("submit", "-", inp="""
name: pconc
review: {skip: dev}
builds: {b: {tree: toy, ref: fix}}
tests:
  slow: {kind: standalone, build: b, script: conc/slow.sh}
  fast: {kind: standalone, build: b, script: conc/fast.sh}
""")
        t = wait_done("pconc")
        check(t["slow"]["status"] == "passed" and t["fast"]["status"] == "passed",
              "standalone scripts running at once on one build keep their own td dirs")
        tconc = t
        print("holds cover later attempts; rebuild during a build")
        cq("submit", "-", inp="""
name: phold
review: {skip: dev}
tests:
  x: {kind: shell, cmd: 'echo evidence'}
""")
        wait_done("phold")
        cq("hold", "phold", "--for", "1d", "--why", "dev: keep")
        cq("rerun", "phold", "x")
        t = wait_done("phold")
        cq("clean", "logs", "--plan", "phold")
        dirs = [a["dir"] for a in t["x"]["attempts"]]
        check(len(dirs) == 2 and all(os.path.isdir(d) for d in dirs),
              "a hold on a plan keeps the logs of attempts queued after it")
        fix_sha = sh("git rev-parse fix", cwd=toy).strip()
        cq("submit", "-", inp="""
name: prb
review: {skip: dev}
builds: {t: {tree: toy, ref: slow}}
tests:
  bug: {kind: ctest, build: t, regex: t_bug}
""")
        for _ in range(60):
            if [b for b in plan("prb")["builds"] if b["name"] == "t"][0]["status"] == "building":
                break
            time.sleep(0.5)
        cq("rebuild", "prb", "t", "--ref", "fix")
        t = wait_done("prb")
        a = t["bug"]["attempts"][-1]
        check(t["bug"]["status"] == "passed" and (a.get("sha") or "").startswith(fix_sha[:11]),
              f"a rebuild during a build: tests run on the new ref, not the old build ({t['bug']['status']}, {a.get('sha')})")
        print("a rebuild of a build whose ref is a plan alias (refs:)")
        base_sha = sh("git rev-parse base", cwd=toy).strip()
        cq("submit", "-", inp="name: palias\nreview: {skip: dev}\nrefs: {old: base, new: fix}\n"
                              "builds: {b: {tree: toy, ref: old}}\ntests: {x: {kind: shell, build: b, cmd: 'true'}}\n")
        wait_done("palias")
        r = subprocess.run([*CQ, "--name", NAME, "rebuild", "palias", "b", "--no-rerun"], capture_output=True, text=True,
                           env=ENV)
        b = plan("palias")["builds"][0]
        check(r.returncode == 0 and b["sha"] == base_sha,
              f"rebuild without --ref uses the alias's ref, not a git ref named 'old' ({r.stderr.strip()[-90:]})")
        r = subprocess.run([*CQ, "--name", NAME, "rebuild", "palias", "b", "--ref", "new", "--no-rerun"],
                           capture_output=True, text=True, env=ENV)
        b = plan("palias")["builds"][0]
        check(r.returncode == 0 and b["sha"] == fix_sha, f"rebuild --ref takes a plan alias ({r.stderr.strip()[-90:]})")
        print("a rebuild onto another commit leaves no orphan build dir")
        cq("submit", "-", inp="name: porph\nreview: {skip: dev}\nbuilds: {b: {tree: toy, ref: share}}\n"
                              "tests: {x: {kind: shell, build: b, cmd: 'true'}}\n")
        wait_done("porph")
        old_top = os.path.dirname(os.path.dirname(plan("porph")["builds"][0]["path"].rstrip("/")))
        cq("rebuild", "porph", "b", "--ref", "slow")
        wait_done("porph")
        r = json.loads(cq("--json", "clean", "builds", "--dry-run"))
        check(os.path.isdir(old_top) and old_top in [i["path"] for i in r["items"]],
              f"cleanup finds the dir a rebuild left behind ({os.path.basename(old_top)})")
        print("per-build targets and accepted failed targets")
        one = "\ntests: {x: {kind: shell, build: b, cmd: 'test -x $CEPH_BIN/fake_gtest'}}\n"
        cq("submit", "-", inp="name: pbrk\nreview: {skip: dev}\nbuilds: {b: {tree: toy, ref: broken}}" + one)
        t = wait_done("pbrk")
        b = plan("pbrk")["builds"][0]
        check(b["status"] == "failed" and t["x"]["status"] == "blocked", f"one failed target fails the build ({b['status']})")
        cq("submit", "-", inp="name: pacc\nreview: {skip: dev}\nbuilds: {b: {tree: toy, ref: broken, "
                              "accept_failed: ['CMakeFiles/broken*']}}" + one)
        t = wait_done("pacc")
        b = plan("pacc")["builds"][0]
        check(b["status"] == "ready" and "broken" in (b["summary"] or "") and t["x"]["status"] == "passed",
              f"accept_failed: the build is ready, and says what failed ({b['status']}: {b['summary']})")
        cq("submit", "-", inp="name: ptgt\nreview: {skip: dev}\nbuilds: {b: {tree: toy, ref: broken, "
                              "targets: [fake_gtest]}}" + one)
        t = wait_done("ptgt")
        b = plan("ptgt")["builds"][0]
        check(b["status"] == "ready" and t["x"]["status"] == "passed" and "reused" not in (b["summary"] or ""),
              f"targets: only those are built, and a build with other options is not reused ({b['summary']})")
        r = subprocess.run([*CQ, "--name", NAME, "submit", "-"], capture_output=True, text=True, env=ENV,
                           input="name: pbad\nreview: {skip: dev}\nbuilds: {b: {tree: toy, ref: fix, targets: fake_gtest}}" + one)
        check(r.returncode != 0 and "targets" in r.stderr, "targets must be a list")
        print("cq top: a chat keeps its colour when the chats' order changes (they are listed by last activity)")
        sys.path.insert(0, REPO)
        from cq import topui
        a, b = topui.chat_style("u/A", []), topui.chat_style("u/A", ["u/B", "u/C"])
        check(a == b, f"a chat's colour does not depend on its place in the list ({a} vs {b})")
        print("feature #9: a standalone step's unit gets its own network namespace (root mode)")
        from cq import broker as brokermod
        check("--property=PrivateNetwork=yes" in brokermod.step_properties("standalone")
              and not brokermod.step_properties("vstart") and not brokermod.step_properties("gtest"),
              f"only standalone units get PrivateNetwork ({brokermod.step_properties('standalone')})")
        print("crimson: a crimson build, crimson OSDs in a vstart test, teardown and crash checks that see crimson-osd")
        cq("submit", "-", inp="name: pcrim\nreview: {skip: dev}\nbuilds: {b: {tree: toy, ref: fix, flavour: crimson, "
                              "cmake_args: ['-DTOYFLAG=on']}}\ntests:\n"
                              "  osd: {kind: shell, build: b, cmd: 'test -x $CEPH_BIN/crimson-osd'}\n"
                              "  cache: {kind: shell, build: b, cmd: \"grep -q '^WITH_CRIMSON_SPDK:[A-Z]*=OFF' CMakeCache.txt && "
                              "grep -q '^TOYFLAG:[A-Z]*=on' CMakeCache.txt\"}\n")
        t = wait_done("pcrim")
        check(t["osd"]["status"] == "passed", f"flavour crimson builds with WITH_CRIMSON=ON ({t['osd']['status']})")
        check(t["cache"]["status"] == "passed",
              f"no spdk/dpdk checkout: WITH_CRIMSON_SPDK=OFF; a build's cmake_args reach cmake ({t['cache']['status']})")
        r = subprocess.run([*CQ, "--name", NAME, "submit", "-"], capture_output=True, text=True, env=ENV,
                           input="name: pcrimvs\nreview: {skip: dev}\nbuilds: {b: {tree: toy, ref: fix}}\ntests:\n"
                                 "  vs: {kind: vstart, build: b, crimson: true, objectstore: cyanstore, retries: 0, "
                                 "workloads: [{type: shell, cmd: 'true'}]}\n")
        check(r.returncode == 0, f"a vstart test takes crimson and objectstore ({r.stderr.strip()[:100]})")
        if r.returncode == 0:
            wait_done("pcrimvs")
        vlog = subprocess.run([*CQ, "--name", NAME, "logs", "pcrimvs", "vs"], capture_output=True, text=True, env=ENV).stdout
        m = re.search(r"toy vstart: (.*)", vlog)
        va = m.group(1).split() if m else []
        check(all(a in va for a in ("--crimson", "--cyanstore", "--no-restart", "--redirect-output"))
              and "--crimson-smp" in va and va[va.index("--crimson-smp") + 1] == "1",
              f"crimson: true, objectstore: cyanstore reach vstart.sh ({m.group(1) if m else 'no toy vstart line'})")
        for bad, why in (("crimson: yes-please", "crimson"), ("objectstore: filestorez", "objectstore")):
            r = subprocess.run([*CQ, "--name", NAME, "submit", "-"], capture_output=True, text=True, env=ENV,
                               input="name: pcrimbad\nreview: {skip: dev}\nbuilds: {b: {tree: toy, ref: fix}}\n"
                                     f"tests: {{v: {{kind: vstart, build: b, {bad}, workloads: [{{type: shell, cmd: 'true'}}]}}}}\n")
            check(r.returncode != 0 and why in r.stderr and "unknown keys" not in r.stderr, f"a bad {why} value is refused ({r.stderr.strip()[:100]})")
        print("builds of one commit with other cmake_args: their own dir, configured with them")
        cq("submit", "-", inp="name: pcrim2\nreview: {skip: dev}\nbuilds: {b: {tree: toy, ref: fix, flavour: crimson, "
                              "cmake_args: ['-DTOYFLAG=two']}}\ntests:\n"
                              "  cache: {kind: shell, build: b, cmd: \"grep -q '^TOYFLAG:[A-Z]*=two' CMakeCache.txt\"}\n")
        t = wait_done("pcrim2")
        p1, p2 = plan("pcrim")["builds"][0]["path"], plan("pcrim2")["builds"][0]["path"]
        check(t["cache"]["status"] == "passed" and p1 != p2,
              f"a second build of a commit with other cmake_args does not reuse the first's configuration "
              f"({t['cache']['status']}; {p1} vs {p2})")
        print("cancelling a plan stops its running build")
        cq("submit", "-", inp="name: pcanb\nreview: {skip: dev}\nbuilds: {b: {tree: toy, ref: slowc}}\n"
                              "tests: {x: {kind: shell, build: b, cmd: 'true'}}\n")
        for _ in range(120):
            if plan("pcanb")["builds"][0]["status"] == "building":
                break
            time.sleep(0.25)
        t0 = time.time()
        said = cq("cancel", "pcanb")
        st = "building"
        while time.time() - t0 < 30 and st == "building":
            time.sleep(0.25)
            st = plan("pcanb")["builds"][0]["status"]
        took = time.time() - t0
        check(st == "failed" and took < 8 and "stopped build(s) b" in said,
              f"cancel stops the plan's running build ({st} after {took:.1f} s; {said.strip()})")
        sys.path.insert(0, REPO)
        from cq import executor
        D = os.path.join(work, "crimson-cluster")
        os.makedirs(os.path.join(D, "out"))
        # a process that looks like a crimson OSD of the cluster in D
        proc = subprocess.Popen(["perl", "-e", "$0 = shift; sleep 60", f"crimson-osd -i 0 -c {D}/ceph.conf"])
        time.sleep(1)
        got = executor.cluster_check(D, 1, set())
        check(got == "", f"the crash check counts crimson-osd processes ({got!r})")
        # vstart runs a crimson OSD under a ceph-run shell wrapper whose command line names the OSD too, and a
        # --mkfs run of the next OSD can overlap: neither is an OSD of the cluster (it read 6/3: msg 174)
        extra = [subprocess.Popen(["perl", "-e", "$0 = shift; sleep 60", c]) for c in (
            f"/bin/sh /x/src/ceph-run --no-restart /x/build/bin/crimson-osd -i 0 -c {D}/ceph.conf -f",
            f"/x/build/bin/crimson-osd -i 1 -c {D}/ceph.conf --mkfs --key AQ== --osd-uuid u")]
        time.sleep(1)
        got = executor.cluster_check(D, 1, set())
        for x in extra:
            x.kill()
        check(got == "", f"the crash check counts only OSD daemons, not ceph-run wrappers or --mkfs runs ({got!r})")
        with open(os.path.join(D, "out", "osd.0.log"), "w") as f:
            f.write("ERROR 2026-11-30 crimson: ../src/osd/ECBackend.cc:12 : In function 'void handle_sub_write()', "
                    "ceph_assert(data_features == other.data_features)\nAborting on shard 0.\n")
        got = executor.cluster_check(D, 1, set())
        check("assert" in got, f"the crash check sees a crimson assert ({got!r})")

        class _St:
            def say(self, m):
                pass
        executor.stop_cluster(_St(), D)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass
        check(proc.poll() is not None, "teardown stops the cluster's crimson-osd")
        proc.kill()
        print("a vstart test with mdss: the MDS daemons outlive vstart.sh (feature #7)")
        cq("submit", "-", inp="name: pmds\nreview: {skip: dev}\nbuilds: {b: {tree: toy, ref: fix}}\ntests:\n"
                              "  fs: {kind: vstart, build: b, osds: 1, mdss: 1, retries: 0, "
                              "workloads: [{type: shell, cmd: 'pgrep -f \"ceph-md[s] -i a -c $VSTART_DEST/\"'}]}\n")
        t = wait_done("pmds")
        check(t["fs"]["status"] == "passed", f"the MDS vstart started is still running for the workloads ({t['fs']['status']})")
        left = subprocess.run(["pgrep", "-f", f"ceph-(osd|md[s]) -i . -c {work}/clusters-ram"], capture_output=True, text=True).stdout
        check(not left.strip(), f"teardown stops the cluster's MDS and OSD ({left.split()})")
        check(not os.path.exists(os.path.join(t["fs"]["attempts"][-1]["dir"], "out-logs.tgz")),
              "a vstart test that passed keeps no out-logs.tgz")
        print("osds_after: a workload that stops the OSDs on purpose is not failed by the OSD count (T34, msg 178)")
        stop = "pkill -TERM -f \"ceph-os[d] -i 0 -c $VSTART_DEST/ceph.conf\"; sleep 1"
        cq("submit", "-", inp="name: posda\nreview: {skip: dev}\nbuilds: {b: {tree: toy, ref: fix}}\ntests:\n"
                              f"  any:  {{kind: vstart, build: b, osds: 1, mdss: 1, workloads: [{{type: shell, cmd: '{stop}', osds_after: any}}]}}\n"
                              f"  zero: {{kind: vstart, build: b, osds: 1, mdss: 1, workloads: [{{type: shell, cmd: '{stop}', osds_after: 0}}]}}\n"
                              f"  none: {{kind: vstart, build: b, osds: 1, mdss: 1, workloads: [{{type: shell, cmd: '{stop}'}}]}}\n")
        t = wait_done("posda")
        check(t["any"]["status"] == "passed" and t["zero"]["status"] == "passed",
              f"osds_after: any / 0 pass a workload that stops its OSDs ({t['any']['status']}, {t['zero']['status']})")
        check(t["none"]["status"] == "failed" and "osd processes 0/1" in (t["none"]["attempts"][-1]["summary"] or ""),
              f"without osds_after the count still fails it ({t['none']['attempts'][-1]['summary']})")
        r = subprocess.run([*CQ, "--name", NAME, "submit", "-"], input="name: posdb\nreview: {skip: dev}\nbuilds: {b: {tree: toy, ref: fix}}\n"
                           "tests: {v: {kind: vstart, build: b, workloads: [{type: shell, cmd: 'true', osds_after: some}]}}\n",
                           capture_output=True, text=True, env=ENV)
        check(r.returncode != 0 and "osds_after" in r.stderr, f"osds_after: some is refused ({r.stderr.strip()[-90:]})")
        print("a vstart test whose workloads pass but which leaves a core keeps its cluster logs (feature request #10)")
        fake = os.path.join(work, "fake-coredumps.json")       # the broker reads it in place of journalctl
        with open(os.path.join(work, "fakecore.sh"), "w") as fh:
            fh.write('printf \'{"__REALTIME_TIMESTAMP": "%s", "COREDUMP_UNIT": "session-1.scope", "COREDUMP_UID": "%s", '
                     '"COREDUMP_CWD": "/x/builds/toy", "COREDUMP_EXE": "/x/bin/crimson-osd", "COREDUMP_PID": "999999", '
                     '"COREDUMP_SIGNAL_NAME": "SIGSEGV", "MESSAGE": "Process 999999 (crimson-osd) dumped core. '
                     f'Stack trace: #0 _ZN13ECExtentCache3LRU7discardEv (crimson-osd + 0x1) #1 _ZN9ECBackendD1Ev (crimson-osd + 0x2)"}}\\n\' "$(date +%s%6N)" "$(id -u)" > {fake}\n')
        cq("submit", "-", inp="name: pcore\nreview: {skip: dev}\nbuilds: {b: {tree: toy, ref: fix}}\ntests:\n"
                              f"  vc: {{kind: vstart, build: b, osds: 1, mdss: 1, retries: 0, "
                              f"workloads: [{{type: shell, cmd: 'bash {work}/fakecore.sh'}}]}}\n")
        t = wait_done("pcore")
        os.remove(fake)
        tgz = os.path.join(t["vc"]["attempts"][-1]["dir"], "out-logs.tgz")
        check(t["vc"]["status"] == "failed" and "core(s)" in (t["vc"]["attempts"][-1]["summary"] or ""),
              f"a core fails a vstart test whose workloads passed ({t['vc']['status']}: {t['vc']['attempts'][-1]['summary']})")
        names = []
        if os.path.exists(tgz):
            import tarfile
            with tarfile.open(tgz) as tf:
                names = tf.getnames()
        check("osd.0.log" in names, f"the failed-by-core test kept out-logs.tgz with the OSD log ({names})")
        print("known_cores: a core whose backtrace matches a filed crash is reported, and does not fail the test (#10)")
        cq("submit", "-", inp="name: pknown\nreview: {skip: dev}\nbuilds: {b: {tree: toy, ref: fix}}\ntests:\n"
                              f"  kn: {{kind: vstart, build: b, osds: 1, mdss: 1, workloads: [{{type: shell, cmd: 'bash {work}/fakecore.sh'}}], "
                              "known_cores: [{match: 'ECExtentCache::LRU::discard', tracker: 84446}]}\n"
                              f"  un: {{kind: vstart, build: b, osds: 1, mdss: 1, workloads: [{{type: shell, cmd: 'bash {work}/fakecore.sh'}}], "
                              "known_cores: [{match: 'PG::something_else', tracker: 1}]}\n")
        t = wait_done("pknown")
        os.remove(fake)
        sk, su = t["kn"]["attempts"][-1]["summary"] or "", t["un"]["attempts"][-1]["summary"] or ""
        check(t["kn"]["status"] == "passed" and "known core(s) (tracker 84446)" in sk,
              f"a known core passes, and is named in the summary ({t['kn']['status']}: {sk})")
        check(t["un"]["status"] == "failed" and "1 core(s)" in su, f"a core known_cores does not match still fails ({su})")
        r = subprocess.run([*CQ, "--name", NAME, "submit", "-"], input="name: pknownbad\nreview: {skip: dev}\n"
                           "builds: {b: {tree: toy, ref: fix}}\ntests: {x: {kind: shell, build: b, cmd: 'true', "
                           "known_cores: [{match: '(unclosed', tracker: 1}]}}\n", capture_output=True, text=True, env=ENV)
        check(r.returncode != 0 and "known_cores" in r.stderr, f"a bad known_cores regex is refused ({r.stderr.strip()[-80:]})")
        print("alone: CPU used outside cq is waited for, sampled and reported (#12)")
        try:
            from cq import executor as exmod
            snap = lambda t, busy, inside, procs: {"t": t, "busy": busy, "irq": 0.0, "inside": inside, "procs": procs}
            d = exmod.outside_delta(snap(0, 10.0, 1.0, {1: (5.0, "falcon", False), 2: (1.0, "mine", True)}),
                                    snap(2, 14.0, 2.0, {1: (6.0, "falcon", False), 2: (2.0, "mine", True)}))
            check(abs(d["cores"] - 1.5) < 1e-6 and d["procs"] == {"falcon": 0.5},
                  f"outside cores = host busy - cq's own, and cq's processes are not named ({d})")
        except (ImportError, AttributeError) as e:
            check(False, f"executor.outside_delta exists ({e!r})")
        burner = subprocess.Popen([sys.executable, "-c", "open('/proc/self/comm','w').write('cqburn')\nwhile 1: pass"])
        try:
            time.sleep(1)
            cq("submit", "-", inp="name: pocpu\nreview: {skip: dev}\ntests:\n"
                                  "  rec: {kind: shell, cmd: 'sleep 12', alone: {max_outside_cpu: 64}}\n"
                                  "  waits: {kind: shell, cmd: 'true', alone: {max_outside_cpu: 0.01, outside_cpu_wait: 6}}\n"
                                  "  plain: {kind: shell, cmd: 'sleep 6', alone: true}\n")
            t = wait_done("pocpu")
        finally:
            burner.kill()
        sr, sw, sp = (t[n]["attempts"][-1]["summary"] or "" for n in ("rec", "waits", "plain"))
        tsv = os.path.join(t["rec"]["attempts"][-1]["dir"], "outside-cpu.tsv")
        rows = open(tsv).read() if os.path.exists(tsv) else ""
        m = re.search(r"outside cq: mean ([\d.]+), peak ([\d.]+) cores", sr)
        check(t["rec"]["status"] == "passed" and m and float(m.group(1)) >= 0.7 and "cqburn" in sr,
              f"an alone step reports the mean and peak cores used outside cq, and the top process ({sr})")
        check(rows.count("\n") >= 3 and "cqburn" in rows, f"outside-cpu.tsv has the samples ({rows[:200]!r})")
        check(t["waits"]["status"] == "passed" and "busy" in sw and "0.01" in sw,
              f"a step whose host never quiets runs after outside_cpu_wait, and says so ({sw})")
        check("outside cq: mean" in sp, f"alone: true is sampled too ({sp})")
        for i, bad in enumerate(("{max_outside_cpu: -1}", "{max_outside_cpu: 1, bogus: 2}", "{outside_cpu_wait: x}")):
            r = subprocess.run([*CQ, "--name", NAME, "submit", "-"], input=f"name: pocpubad{i}\nreview: {{skip: dev}}\n"
                               f"tests: {{x: {{kind: shell, cmd: 'true', alone: {bad}}}}}\n", capture_output=True,
                               text=True, env=ENV)
            check(r.returncode != 0 and "alone" in r.stderr, f"alone: {bad} is refused ({r.stderr.strip()[-90:]})")
        print("vstart daemons under valgrind, as teuthology runs them (feature #13)")
        # a libc whose environment functions start with a breakpoint (a tracing agent's uprobes): under valgrind the
        # toy OSD dies with SIGTRAP at exit (libc's freeres calls clearenv), so these tests need the shim there
        import ctypes
        _libc = ctypes.CDLL("libc.so.6")
        patched = [n for n in ("setenv", "putenv", "clearenv")
                   if ctypes.string_at(ctypes.cast(getattr(_libc, n), ctypes.c_void_p).value, 1) == b"\xcc"]
        vgt = "{kind: vstart, build: b, osds: 1, mdss: 1, retries: 0, "
        vgs = "valgrind_env_shim: true, " if patched else ""
        here = ('workloads: [{type: shell, cmd: \'for i in $(seq 60); do test -f $VSTART_DEST/osd.ready && break; sleep 1; done; '
                'pgrep -af "valgrin[d] .*--xml=yes.*ceph-osd -i 0 -c $VSTART_DEST/"\'}]')
        r = subprocess.run([*CQ, "--name", NAME, "submit", "-"], input="name: pvg\nreview: {skip: dev}\n"
                           "builds: {b: {tree: toy, ref: fix}}\ntests:\n"
                           f"  clean: {vgt}{vgs}valgrind: {{osd: [--tool=memcheck, --leak-check=full]}}, {here}}}\n"
                           f"  leak: {vgt}{vgs}valgrind: {{osd: [--tool=memcheck, --leak-check=full]}}, env: {{TOY_VG_LEAK: 1}}, {here}}}\n"
                           f"  supp: {vgt}{vgs}valgrind: {{osd: [--tool=memcheck, --leak-check=full]}}, env: {{TOY_VG_LEAK: 1}}, "
                           f"valgrind_suppressions: qa/toy-leak.supp, {here}}}\n"
                           f"  expect: {vgt}{vgs}valgrind: {{osd: [--tool=memcheck, --leak-check=full]}}, env: {{TOY_VG_LEAK: 1}}, "
                           f"expect_valgrind_errors: true, {here}}}\n"
                           f"  expnone: {vgt}{vgs}valgrind: {{osd: [--tool=memcheck]}}, expect_valgrind_errors: true, {here}}}\n"
                           f"  from: {vgt}{vgs}valgrind_from: qa/suites/vg.yaml, env: {{TOY_VG_LEAK: 1}}, {here}}}\n",
                           capture_output=True, text=True, env=ENV)
        check(r.returncode == 0, f"a plan with valgrind options is accepted ({r.stderr.strip()[-120:]})")
        if r.returncode == 0:
            t = wait_done("pvg", timeout=300)
            sm = {n: t[n]["attempts"][-1]["summary"] or "" for n in t}
            check(t["clean"]["status"] == "passed",
                  f"the OSD runs under valgrind with teuthology's args, and the OSD count sees it ({t['clean']['status']}: {sm['clean']})")
            xml = os.path.join(t["clean"]["attempts"][-1]["dir"], "valgrind", "osd.0.log")
            body = open(xml).read() if os.path.exists(xml) else ""
            check("</valgrindoutput>" in body, f"the XML is kept, complete: the OSD was stopped with SIGTERM and exited ({xml})")
            check(t["leak"]["status"] == "failed" and "osd.0" in sm["leak"] and "Leak_DefinitelyLost" in sm["leak"]
                  and "toy_leak" in sm["leak"], f"a leak fails the test, naming daemon, kind and frame ({sm['leak']})")
            v = json.loads(cq("--json", "show", "-v", "pvg"))
            fl = next((x["attempts"][-1].get("failure") or "" for x in v["plan"]["tests"] if x["name"] == "leak"), "")
            check("fun:toy_leak" in fl, f"the failure has valgrind's generated suppression ({fl[:150]!r})")
            check(t["supp"]["status"] == "passed", f"valgrind_suppressions: the branch's file suppresses it ({sm['supp']})")
            check(t["expect"]["status"] == "passed", f"expect_valgrind_errors: a leak passes ({sm['expect']})")
            check(t["expnone"]["status"] == "failed" and "expected valgrind errors" in sm["expnone"],
                  f"expect_valgrind_errors: no error fails ({sm['expnone']})")
            lg = open(os.path.join(t["from"]["attempts"][-1]["dir"], "step.log")).read()
            check(t["from"]["status"] == "failed" and "Leak_DefinitelyLost" in sm["from"] and "-o osd fast shutdown = false" in lg,
                  f"valgrind_from: the yaml's valgrind args and conf are used ({sm['from']})")
        for i, bad in enumerate(("{kind: shell, cmd: 'true', valgrind: {osd: [--tool=memcheck]}}",
                                 f"{vgt}valgrind: {{rgw: [--tool=memcheck]}}, workloads: [{{type: shell, cmd: 'true'}}]}}",
                                 f"{vgt}valgrind: {{osd: memcheck}}, workloads: [{{type: shell, cmd: 'true'}}]}}",
                                 f"{vgt}expect_valgrind_errors: true, workloads: [{{type: shell, cmd: 'true'}}]}}")):
            r = subprocess.run([*CQ, "--name", NAME, "submit", "-"], input=f"name: pvgbad{i}\nreview: {{skip: dev}}\n"
                               f"builds: {{b: {{tree: toy, ref: fix}}}}\ntests: {{x: {bad}}}\n", capture_output=True,
                               text=True, env=ENV)
            check(r.returncode != 0 and "valgrind" in r.stderr, f"refused: {bad[:70]} ({r.stderr.strip()[-90:]})")
        print("valgrind where libc's environment functions start with a breakpoint (msg 355): valgrind_env_shim")
        r = subprocess.run([*CQ, "--name", NAME, "submit", "-"], input="name: pvgenv\nreview: {skip: dev}\n"
                           "builds: {b: {tree: toy, ref: fix}}\ntests:\n"
                           f"  shim: {vgt}valgrind: {{osd: [--tool=memcheck, --leak-check=full]}}, valgrind_env_shim: true, "
                           f"env: {{TOY_VG_SETENV: 1}}, {here}}}\n"
                           f"  plain: {vgt}valgrind: {{osd: [--tool=memcheck, --leak-check=full]}}, env: {{TOY_VG_SETENV: 1}}, {here}}}\n",
                           capture_output=True, text=True, env=ENV)
        check(r.returncode == 0, f"valgrind_env_shim is accepted ({r.stderr.strip()[-120:]})")
        if r.returncode == 0:
            t = wait_done("pvgenv", timeout=300)
            sm = {n: t[n]["attempts"][-1]["summary"] or "" for n in t}
            check(t["shim"]["status"] == "passed" and "differs from QA" in sm["shim"],
                  f"valgrind_env_shim: an OSD that calls setenv runs, and the summary says how it differs from QA "
                  f"({t['shim']['status']}: {sm['shim']})")
            w = open(os.path.join(t["shim"]["attempts"][-1]["dir"], "valgrind-bin", "valgrind")).read()
            check("LD_PRELOAD=" in w and "vgenv.so" in w and "--run-libc-freeres=no" in w,
                  "the wrapper preloads the shim and turns off libc's freeres")
            if patched:
                check(t["plain"]["status"] == "failed" and "SIGTRAP" in sm["plain"] and "valgrind_env_shim" in sm["plain"],
                      f"without it, on this host ({', '.join(patched)} patched), the SIGTRAP fails the test and the "
                      f"summary names the key ({sm['plain']})")
            else:
                check(t["plain"]["status"] == "passed", f"without it, on a host with a plain libc, setenv is fine ({sm['plain']})")
        r = subprocess.run([*CQ, "--name", NAME, "submit", "-"], input="name: pvgenvbad\nreview: {skip: dev}\n"
                           "builds: {b: {tree: toy, ref: fix}}\ntests:\n"
                           f"  x: {vgt}valgrind_env_shim: true, workloads: [{{type: shell, cmd: 'true'}}]}}\n",
                           capture_output=True, text=True, env=ENV)
        check(r.returncode != 0 and "valgrind_env_shim" in r.stderr, f"valgrind_env_shim without valgrind is refused "
              f"({r.stderr.strip()[-90:]})")
        print("a cancelled vstart test leaves no cluster dir in the RAM dir (msg 324: 3 x 21G block files in /dev/shm)")
        cq("submit", "-", inp="name: pcancel\nreview: {skip: dev}\nbuilds: {b: {tree: toy, ref: fix}}\ntests:\n"
                              "  c: {kind: vstart, build: b, osds: 1, mdss: 1, retries: 0, workloads: [{type: shell, cmd: 'sleep 120'}]}\n")
        cd = None
        for _ in range(120):
            a = (plan("pcancel")["tests"][0]["attempts"] or [{}])[-1]
            if a.get("status") == "running" and os.path.isdir(os.path.join(work, "clusters-ram", str(os.getuid()), f"a{a['id']}")):
                cd = os.path.join(work, "clusters-ram", str(os.getuid()), f"a{a['id']}")
                break
            time.sleep(1)
        check(cd is not None, "the vstart test is running, with its cluster dir in the RAM dir")
        if cd:
            time.sleep(2)
            cq("cancel", "pcancel")
            for _ in range(60):
                if plan("pcancel")["tests"][0]["status"] != "running":
                    break
                time.sleep(1)
            time.sleep(2)
            left = subprocess.run(["pgrep", "-f", f"ceph-(osd|md[s]) -i . -c {cd}/"], capture_output=True, text=True).stdout
            check(not os.path.exists(cd) and not left.strip(),
                  f"after cq cancel, the cluster dir is gone and its daemons stopped ({os.listdir(cd) if os.path.exists(cd) else 'gone'}, {left.split()})")
        print("a RAM-dir cluster's OSD block files fit the RAM dir (msg 324: a 4 MiB rados bench filled /dev/shm)")
        cq("submit", "-", inp="name: pshm\nreview: {skip: dev}\nbuilds: {b: {tree: toy, ref: fix}}\ntests:\n"
                              "  capped: {kind: vstart, build: b, osds: 1, mdss: 1, retries: 0, workloads: [{type: shell, cmd: 'true'}]}\n"
                              "  own: {kind: vstart, build: b, osds: 1, mdss: 1, retries: 0, options: ['bluestore_block_size = 1G'], "
                              "workloads: [{type: shell, cmd: 'true'}]}\n"
                              "  ondisk: {kind: vstart, build: b, osds: 1, mdss: 1, retries: 0, disk: true, "
                              "workloads: [{type: shell, cmd: 'true'}]}\n")
        t = wait_done("pshm")
        lg = {n: open(os.path.join(t[n]["attempts"][-1]["dir"], "step.log")).read() for n in t}
        m = re.search(r"-o bluestore_block_size = (\d+)", lg["capped"])
        free = shutil.disk_usage(os.path.join(work, "clusters-ram")).free
        # the toy cluster has one OSD (its bin/ceph says 1 up)
        roomy = free * 0.8 - (2 << 30) >= 100 << 30    # the default 100G fits: nothing to cap
        check((m is None) if roomy else (m is not None and int(m.group(1)) <= free),
              f"the OSD's block file is capped to fit the RAM dir's {free >> 30} GiB free ({m.group(0) if m else 'no cap'})")
        check(roomy or "RAM dir" in lg["capped"], "the step log says why")
        check(len(re.findall(r"bluestore_block_size", lg["own"].split("toy vstart:")[-1].splitlines()[0])) == 1,
              "a plan's own bluestore_block_size is kept, not capped")
        check(not re.search(r"-o bluestore_block_size = \d+", lg["ondisk"]), "disk: true is not capped")
        cq("submit", "-", inp="name: pbench\nbuilds: {b: {tree: toy, ref: fix}}\ntests:\n"
                              "  big: {kind: vstart, build: b, workloads: [{type: shell, cmd: 'bin/rados -p rbd bench 20 write'}]}\n"
                              "  small: {kind: vstart, build: b, workloads: [{type: shell, cmd: 'bin/rados -p rbd bench 20 write -b 4096'}]}\n"
                              "  bounded: {kind: vstart, build: b, commands: ['true'], workloads: [{type: shell, cmd: 'bin/rados -p rbd bench 20 write --max-objects 100'}]}\n"
                              "  disk: {kind: vstart, build: b, disk: true, workloads: [{type: shell, cmd: 'bin/rados -p rbd bench 20 write'}]}\n")
        q = next((q["text"] for q in plan("pbench")["review"]["questions"] if q["id"] == "rados-bench-ram"), "")
        check(q.split(": ")[0] == "big",      # the question starts with the tests it is about
              f"the review asks about a RAM-dir rados bench write without -b or --max-objects ({q[:160]!r})")
        cq("cancel", "pbench")
        print("a cleanup keeps a build that a waiting test of another plan needs")
        share = "review: {skip: dev}\nbuilds: {b: {tree: toy, ref: share}}\ntests: {x: {kind: shell, build: b, cmd: 'true'}}\n"
        cq("submit", "-", inp="name: pshA\n" + share)
        wait_done("pshA")
        cq("clean", "builds")                       # pshA's row is now deleted, as after a floor cleanup
        cq("submit", "-", inp="name: pshB\n" + share)
        wait_done("pshB")                           # a fresh row of the same commit, in the same dir
        cq("submit", "-", inp="name: pshblk\nreview: {skip: dev}\ntests: {s: {kind: shell, cmd: 'sleep 15', alone: true}}\n")
        for _ in range(60):
            if plan("pshblk")["tests"][0]["status"] == "running":
                break
            time.sleep(0.5)
        cq("rerun", "pshA", "x")                    # waits behind the alone test, on pshA's deleted row
        top = subprocess.run([*CQ, "--name", NAME, "top", "--once"], capture_output=True, text=True, env=ENV).stdout
        row = [l for l in top.splitlines() if "pshA/x" in l]
        check(row and "alone test pshblk/s" in row[0],
              f"the queue says a test waits for the alone test that has the host {row}")
        share_sha = sh("git rev-parse share", cwd=toy).strip()
        r = json.loads(cq("--json", "clean", "builds", "--dry-run"))
        check(all("toy-" + share_sha[:12] not in i["path"] for i in r["items"]),
              "a build dir a queued test (of another plan's row) needs is not cleanable")
        wait_done("pshA")
        ram_td = os.path.join(work, "clusters-ram", str(os.getuid()), "td")
        left = [e for e in (os.listdir(ram_td) if os.path.isdir(ram_td) else []) if "pconc" in e]
        check(not left and not os.path.exists(os.path.join(tconc["slow"]["attempts"][-1]["dir"], "cwd")),
              f"an attempt removes its own RAM td and run dir {left}")
        out = subprocess.run([*CQ, "--name", NAME, "locked", "--", "echo", "alone-ok"], capture_output=True, text=True,
                             env=ENV, timeout=120)
        check(out.returncode == 0 and "alone-ok" in out.stdout, "cq locked runs a command and prints its output")
        cq("priority", "pmisc", "0")
        check(plan("pmisc")["priority"] == 0, "priority can change after submitting")
        check("done by" in cq("eta", "pmisc"), "eta answers")
        r = subprocess.run([*CQ, "--name", NAME, "submit", "-"], input="name: pk\nreview: {skip: dev}\ntests: "
                           "{k: {kind: kvm, cmd: 'true'}}\n", capture_output=True, text=True, env=ENV)
        t = wait_done("pk", 30)
        check(t["k"]["status"] == "error" and "rig" in (t["k"]["attempts"][-1]["summary"] or ""),
              "a kvm step is refused where there is no rig")

        print("messages, peer review, feature requests")
        PEER = "cq dev peer"
        peer = lambda *a, inp=None: subprocess.run([*CQ, "--name", PEER, *a], input=inp, capture_output=True,
                                                    text=True, env=ENV)
        peer("hello", "--name", PEER, "--role", "tester")
        cq("msg", "send", "--to", PEER, "--subject", "hi", "please look at prev")
        r = peer("msg", "inbox")
        check("please look at prev" in r.stdout, "a chat's message reaches another chat")
        # the thread of a message, by its number as typed (cq msg thread N) or with --id; without one, a clear refusal
        # (it raised a TypeError in the broker)
        mid = json.loads(peer("--json", "msg", "inbox", "--all").stdout)["messages"][-1]["id"]
        th = peer("msg", "thread", str(mid))
        bare = peer("msg", "thread")
        check(th.returncode == 0 and "please look at prev" in th.stdout and bare.returncode != 0
              and "message" in bare.stderr and "Traceback" not in bare.stderr + th.stderr,
              f"cq msg thread N shows the thread; without N it says what is missing ({th.stderr.strip()[:80]!r}, "
              f"{bare.stderr.strip()[:80]!r})")
        cq("submit", "-", inp=f"""
name: ppeer
goal: a plan that another chat must approve before it runs
acceptance: it runs after the peer approves
review: {{peer: '{PEER}', answers: {{base: 'no base needed for an echo'}}}}
tests:
  e: {{kind: shell, cmd: 'true'}}
""")
        check(plan("ppeer")["state"] == "peer-review", "a plan waits for its peer reviewer")
        me = json.loads(cq("--json", "hello", "--name", NAME))["client"]
        r = peer("approve", f"{me['user']}/{NAME}", "ppeer", "--changes", "add a second test")
        check(plan("ppeer")["state"] == "review", "a peer's requested changes become a question")
        cq("answer", "ppeer", "peer-1", "one echo is all this plan needs to show")
        r = peer("approve", f"{me['user']}/{NAME}", "ppeer", "--comment", "fine")
        t = wait_done("ppeer", 60)
        check(t["e"]["status"] == "passed", "approved by the peer, the plan runs")
        r = json.loads(cq("--json", "feature", "request", "--title", "a new kind of test",
                          "I need cq to run X because Y; today I cannot test Z without it."))
        check(r.get("tester"), "a feature request reaches the running tester")
        r = peer("feature", "start", str(r["id"]))
        check(r.returncode != 0 and "approval" in r.stderr, "a feature can't start without its human's approval")
        fid = json.loads(cq("--json", "feature", "list"))["features"][-1]["id"]
        peer("feature", "approve", str(fid), "--note", "approved by the user in the tester's chat")
        check("approved" in cq("msg", "inbox"), "the requester is told at each step")

        print("staying reachable: notices of unread messages, msg-wait")
        peer("msg", "send", "--to", NAME, "--subject", "ping from the peer", "are you there?")
        r = subprocess.run([*CQ, "--name", NAME, "plans"], capture_output=True, text=True, env=ENV)
        check("1 unread cq message" in r.stderr and "ping from the peer" in r.stderr,
              "any cq command tells a chat about its unread messages")
        cq("msg", "inbox")
        r = subprocess.run([*CQ, "--name", NAME, "plans"], capture_output=True, text=True, env=ENV)
        check("unread cq message" not in r.stderr, "the notice goes once the messages are read")
        w = subprocess.Popen([*CQ, "--name", NAME, "msg-wait", "--timeout", "120"], stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, env=ENV)
        time.sleep(2)
        cq("submit", "-", inp="name: pwait\nreview: {skip: dev}\ntests: {e: {kind: shell, cmd: 'true'}}\n")
        o, _ = w.communicate(timeout=120)
        check(w.returncode == 0 and "plan pwait done" in o, "msg-wait returns when one of your plans finishes")

        print("guidance changes: notices, news, broadcast")
        cq("guide", "plan")
        r = subprocess.run([*CQ, "--name", NAME, "plans"], capture_output=True, text=True, env=ENV)
        check("guidance changed" not in r.stderr, "no notice while nothing changed")
        with open(os.path.join(work, "prompts", "guide-plan.md"), "a") as f:
            f.write("\nNEW RULE: always run the new thing.\n")
        with open(os.path.join(work, "prompts", "CHANGES.md"), "a") as f:
            f.write("\n## 2099-01-01 00:00 plan: the new thing\nRun the new thing.\n")
        with open(os.path.join(work, "prompts", "guide-extra.md"), "w") as f:
            f.write("# a new guide\n")
        time.sleep(11)                                # the broker re-reads prompts every 10 s
        r = subprocess.run([*CQ, "--name", NAME, "plans"], capture_output=True, text=True, env=ENV)
        check("changed: plan" in r.stderr and "new:     extra" in r.stderr and "the new thing" in r.stderr,
              "a changed guide the chat read, and a new one, are announced on its next command")
        check("NEW RULE" in cq("guide", "plan"), "cq guide serves the current version")
        g = cq("guide", "areas")
        check("## On this host" in g and "LOCAL TREE NOTE" in g and "LOCAL TREE NOTE" not in open(
              os.path.join(work, "prompts", "guide-areas.md")).read(),
              "a guide gets this host's addition (site local_prompts), kept out of the repo's text")
        r = subprocess.run([*CQ, "--name", NAME, "plans"], capture_output=True, text=True, env=ENV)
        check("changed: plan" not in r.stderr, "re-reading a guide clears its notice")
        check("the new thing" in cq("news"), "cq news shows the changelog entries")

        print("cluster log check (feature #2), as functions")
        sys.path.insert(0, REPO)
        from cq import executor as ex
        cl = os.path.join(work, "cluster.mon.a.log")
        with open(cl, "w") as f:
            f.write("2026 mon.a [INF] fine\n2026 osd.3 [ERR] 1.2 shard 3 soid 1:abc : candidate had a read error\n"
                    "2026 mon.a [WRN] Health check failed: 1 osds down (OSD_DOWN)\n2026 mon.a [WRN] something unexpected\n")
        suite = os.path.join(work, "suite.yaml")
        with open(suite, "w") as f:
            f.write("overrides:\n  ceph:\n    log-ignorelist:\n      - candidate had a read error\n")
        pats = ex.ignorelist({"log_ignorelist": [r"\(OSD_DOWN\)"], "log_ignorelist_from": [suite]}, [])
        bad = ex.cluster_log_problems([cl], pats)
        check(len(bad) == 1 and "something unexpected" in bad[0],
              "the ignorelist (the test's and a suite's overrides) hides the expected [ERR]/[WRN], not the others")
        check(len(ex.cluster_log_problems([cl], [])) == 3, "without an ignorelist every [ERR]/[WRN] counts")

        print("holds, cleanup, cancel, rename")
        cq("hold", "p1", "bad", "--for", "1d", "--why", "test")
        r = json.loads(cq("--json", "clean", "logs", "--plan", "p1"))
        held = [i for i in r["items"] if "/bad/" in i["path"]]
        check(not held and r["items"], "clean logs skips held logs")
        check("logs were deleted" in subprocess.run([*CQ, "--name", NAME, "logs", "p1", "unit"], capture_output=True,
                                                     text=True, env=ENV).stderr, "deleted logs: summary kept, logs gone")
        cq("submit", "-", inp="name: p3\nreview: {skip: dev}\nbuilds: {b: {tree: toy, ref: fix}}\n"
                              "tests: {long: {kind: shell, build: b, cmd: 'sleep 300'}}\n")
        time.sleep(3)
        r = json.loads(cq("--json", "clean", "builds", "--dry-run"))
        check(all("toy-" + plan("p3")["builds"][0]["sha"][:12] not in i["path"] for i in r["items"]),
              "a build a running test needs is not cleanable")
        # chats free their own builds with --plan, so the filters must apply to builds as they do to logs
        some = [i for i in r["items"] if i["what"] == "build"]
        nosuch = json.loads(cq("--json", "clean", "builds", "--dry-run", "--plan", "no-such-plan"))
        huge = json.loads(cq("--json", "clean", "builds", "--dry-run", "--bigger-than", str(10**9)))
        check(some and not nosuch["items"] and not huge["items"],
              "clean builds honours --plan and --bigger-than (it listed every build)")
        # --plan frees a chat's own builds: not one that another live plan still shares (msg 178: it offered a
        # base build that an active plan was using, because a finished plan of the same chat had reused it)
        s2 = "review: {skip: dev}\nbuilds: {b: {tree: toy, ref: share2}}\n"
        cq("submit", "-", inp="name: ps2done\n" + s2 + "tests: {x: {kind: shell, build: b, cmd: 'true'}}\n")
        wait_done("ps2done")
        cq("submit", "-", inp="name: ps2live\n" + s2 + "tests: {x: {kind: shell, build: b, cmd: 'true'}, "
                              "hold: {kind: shell, cmd: 'sleep 300'}}\n")
        for _ in range(240):
            if {t["name"]: t["status"] for t in plan("ps2live")["tests"]}.get("x") == "passed":
                break
            time.sleep(0.25)
        mine = json.loads(cq("--json", "clean", "builds", "--dry-run", "--plan", "ps2done"))
        sdir = os.path.dirname(os.path.dirname(plan("ps2done")["builds"][0]["path"]))
        check(plan("ps2live")["state"] not in ("done", "cancelled") and
              all(i["path"] != sdir for i in mine["items"]),
              f"clean builds --plan skips a build another live plan shares ({[i['path'] for i in mine['items']]})")
        cq("cancel", "ps2live")
        cq("cancel", "p3")
        t = wait_done("p3", 30)
        check(t["long"]["status"] == "cancelled", "cancel stops a running test")
        ev = cq("events")
        check("p3 cancelled by" in ev, "a cancel is in the events, with who did it")
        out = cq("hello", "--name", "cq dev test 2", "--was", NAME)
        r = json.loads(subprocess.run([*CQ, "--name", "cq dev test 2", "--json", "plans"], capture_output=True,
                                      text=True, env=ENV).stdout)
        check(len(r["plans"]) >= 4, "rename keeps the chat's plans")
        peer("msg", "inbox")                          # read: the waiter below must wait for the next message
        pw = subprocess.Popen([*CQ, "--name", PEER, "msg-wait", "--timeout", "600"], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True, env=ENV)
        time.sleep(2)
        broker.terminate()
        broker.wait(180)
        time.sleep(12)                                # the waiter polls every 10 s: one poll finds no broker
        with open(os.path.join(work, "prompts", "guide-debug.md"), "a") as f:
            f.write("\nanother change\n")
        cq_ = lambda: None
        broker2 = subprocess.Popen([sys.executable, os.path.join(REPO, "bin", "cq-broker")], env=ENV,
                                   stdout=open(os.path.join(work, "broker2.log"), "w"), stderr=subprocess.STDOUT)
        for _ in range(720):            # as at the first start: a loaded host can take minutes
            if os.path.exists(os.path.join(work, "root", "broker.sock")):
                try:
                    r = subprocess.run([*CQ, "--name", "cq dev test 2", "msg", "inbox"], capture_output=True,
                                       text=True, env=ENV)
                    if r.returncode == 0:
                        break
                except Exception:
                    pass
            time.sleep(0.25)
        check("guidance changed" in r.stdout and "debug" in r.stdout,
              "a restart (deploy) with changed guides messages the chats that read them")
        subprocess.run([*CQ, "--name", "cq dev test 2", "msg", "send", "--to", PEER, "--subject", "after restart",
                        "still there?"], capture_output=True, text=True, env=ENV)
        try:
            pout, perr = pw.communicate(timeout=60)
        except subprocess.TimeoutExpired:
            pw.kill()
            pout, perr = pw.communicate()
        check(pw.returncode == 0 and "==" in pout and "Traceback" not in perr,
              f"a msg-wait outlives a broker restart (a deploy) and gets the next message (rc={pw.returncode}, "
              f"{perr.strip()[-120:]!r})")
        broker2.terminate()
        broker2.wait(180)
        print("no build starts below the disk floor")
        site_yaml = os.path.join(work, "site.yaml")
        with open(site_yaml) as f:
            conf = f.read()
        with open(site_yaml, "w") as f:
            f.write(conf.replace("min_free_gb: 1\n", "min_free_gb: 1000000\n"))
        sh("git checkout -q -b floor fix && git -c user.name=t -c user.email=t@t commit -q --allow-empty -m floor && "
           "git checkout -q main", cwd=toy)
        broker3 = subprocess.Popen([sys.executable, os.path.join(REPO, "bin", "cq-broker")], env=ENV,
                                   stdout=open(os.path.join(work, "broker3.log"), "w"), stderr=subprocess.STDOUT)
        try:
            for _ in range(120):
                if subprocess.run([*CQ, "--name", "cq dev test 2", "chats"], capture_output=True, env=ENV).returncode == 0:
                    break
                time.sleep(0.25)
            subprocess.run([*CQ, "--name", "cq dev test 2", "submit", "-"], capture_output=True, text=True, env=ENV,
                           input="name: pfloor\nreview: {skip: dev}\nbuilds: {b: {tree: toy, ref: floor}}\n"
                                 "tests: {x: {kind: shell, build: b, cmd: 'true'}}\n")
            time.sleep(8)
            p = json.loads(subprocess.run([*CQ, "--name", "cq dev test 2", "--json", "show", "pfloor"],
                                          capture_output=True, text=True, env=ENV).stdout)["plan"]
            top = subprocess.run([*CQ, "--name", "cq dev test 2", "top", "--once"], capture_output=True, text=True,
                                 env=ENV).stdout
            row = [l for l in top.splitlines() if "pfloor/x" in l and " shell " in l]     # the queue row, not events
            st = p["tests"][0]["status"]
            check(st == "queued" and row and "floor" in row[0],
                  f"below the disk floor a new build waits, and the queue says why (test {st}, {row})")
        finally:
            broker3.terminate()
            broker3.wait(30)
        print("a build starts only if the floor survives it (an rwdi build took the disk from above the floor to 4.7 GB)")
        free_gb = shutil.disk_usage(work).free >> 30
        # above the floor now, but not after a build of ~15 GB (options cq has no size for: the site's estimate)
        with open(site_yaml, "w") as f:
            f.write(conf.replace("min_free_gb: 1\n", f"min_free_gb: {max(free_gb - 3, 1)}\n")
                    .replace("build_estimate_gb: 1\n", "build_estimate_gb: 15\n"))
        sh("git checkout -q -b floor2 fix && git -c user.name=t -c user.email=t@t commit -q --allow-empty -m floor2 && "
           "git checkout -q main", cwd=toy)
        broker3 = subprocess.Popen([sys.executable, os.path.join(REPO, "bin", "cq-broker")], env=ENV,
                                   stdout=open(os.path.join(work, "broker3b.log"), "w"), stderr=subprocess.STDOUT)
        try:
            for _ in range(120):
                if subprocess.run([*CQ, "--name", "cq dev test 2", "chats"], capture_output=True, env=ENV).returncode == 0:
                    break
                time.sleep(0.25)
            subprocess.run([*CQ, "--name", "cq dev test 2", "submit", "-"], capture_output=True, text=True, env=ENV,
                           input="name: pfloor2\nreview: {skip: dev}\nbuilds: {b: {tree: toy, ref: floor2, cmake_args: [-DFLOOR2=1]}}\n"
                                 "tests: {x: {kind: shell, build: b, cmd: 'true'}}\n")
            time.sleep(8)
            p = json.loads(subprocess.run([*CQ, "--name", "cq dev test 2", "--json", "show", "pfloor2"],
                                          capture_output=True, text=True, env=ENV).stdout)["plan"]
            top = subprocess.run([*CQ, "--name", "cq dev test 2", "top", "--once"], capture_output=True, text=True,
                                 env=ENV).stdout
            row = [l for l in top.splitlines() if "pfloor2/x" in l and " shell " in l]
            st = p["tests"][0]["status"]
            check(free_gb - 3 > 1 and st == "queued" and row and "needs" in row[0],
                  f"with {free_gb} GB free and the floor at {free_gb - 3} GB, a build that may take ~15 GB waits, and "
                  f"the queue says why (test {st}, {row})")
            subprocess.run([*CQ, "--name", "cq dev test 2", "cancel", "pfloor2"], capture_output=True, env=ENV)
        finally:
            broker3.terminate()
            broker3.wait(30)
        print("after a reboot, steps the shutdown killed run again")
        with open(site_yaml, "w") as f:
            f.write(conf)                       # the normal floor again
        env4 = dict(ENV)
        broker4 = subprocess.Popen([sys.executable, os.path.join(REPO, "bin", "cq-broker")], env=env4,
                                   stdout=open(os.path.join(work, "broker4.log"), "w"), stderr=subprocess.STDOUT)
        n2 = "cq dev test 2"
        cq2 = lambda *a, inp=None: subprocess.run([*CQ, "--name", n2, *a], input=inp, capture_output=True, text=True,
                                                  env=ENV).stdout
        for _ in range(720):
            if subprocess.run([*CQ, "--name", n2, "chats"], capture_output=True, env=ENV).returncode == 0:
                break
            time.sleep(0.25)
        cq2("submit", "-", inp="name: pboot\nreview: {skip: dev}\ntests: {s: {kind: shell, cmd: 'sleep 12; echo slept'}}\n")
        adir = None
        for _ in range(120):
            p = json.loads(cq2("--json", "show", "pboot"))["plan"]
            at = p["tests"][0]["attempts"]
            if p["tests"][0]["status"] == "running" and at and at[-1].get("dir"):
                adir = at[-1]["dir"]
                break
            time.sleep(0.5)
        # the shutdown: the broker goes, the step is stopped and leaves the result an executor writes when systemd
        # stops it (seen 11-30 03:30: {status: cancelled, rc: -1}); written here, so the test doesn't race the handler
        broker4.kill()
        broker4.wait(30)
        # by exact argument, not pkill -f: a substring also matches the shell that started this test
        for pid in os.listdir("/proc"):
            try:
                argv = open(f"/proc/{pid}/cmdline", "rb").read().decode(errors="replace").split("\0")
            except (OSError, ValueError):
                continue
            if os.path.join(adir, "step.json") in argv or "sleep 12; echo slept" in argv:
                try:
                    os.kill(int(pid), 9)
                except (OSError, ValueError):
                    pass
        with open(os.path.join(adir, "result.json"), "w") as f:
            json.dump({"status": "cancelled", "rc": -1, "summary": "rc=-1 | stopped by the shutdown"}, f)
        killed = "cancelled"
        # the boot: a new broker, on a host that booted after the step started
        env5 = dict(ENV, CQ_BOOT_TIME=str(time.time()))
        broker5 = subprocess.Popen([sys.executable, os.path.join(REPO, "bin", "cq-broker")], env=env5,
                                   stdout=open(os.path.join(work, "broker5.log"), "w"), stderr=subprocess.STDOUT)
        try:
            for _ in range(720):
                if subprocess.run([*CQ, "--name", n2, "chats"], capture_output=True, env=ENV).returncode == 0:
                    break
                time.sleep(0.25)
            t = None
            for _ in range(60):
                p = json.loads(cq2("--json", "show", "pboot"))["plan"]
                if p["state"] == "done":
                    t = p["tests"][0]
                    break
                time.sleep(1)
            ev = cq2("events")
            check(killed in ("cancelled", "failed", "error") and t and t["status"] == "passed"
                  and "host rebooted" in ev,
                  f"a step the shutdown killed ({killed}) runs again after the boot and passes "
                  f"({t and t['status']}; event: {'host rebooted' in ev})")
        finally:
            broker5.terminate()
            broker5.wait(60)
        wt = sh(f"git -C {toy} worktree list")
        check(wt.count("\n") == 1, "builds never register worktrees in the source repo")
    finally:
        broker.terminate()
        broker.wait(180)
    print(f"\n{'ALL PASSED' if not fails else f'{len(fails)} FAILED: ' + '; '.join(fails)}  (work dir {work})")
    if not fails and len(sys.argv) < 2:
        sh(f"git -C {toy} worktree prune", check=False)
        shutil.rmtree(work, ignore_errors=True)
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
