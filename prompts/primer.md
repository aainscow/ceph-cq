## What cq is

A Ceph test service on this host, shared by every user. You bring a question ("is this branch safe to
merge?", "does this fix work?") and a **test plan**. cq builds, runs and records every test, with no AI in
its loop. You do the thinking: read failures, write fixes, re-run.

- **Unattended:** cq runs plans with nobody attached. Submit, disconnect, come back to `cq show`.
- **Per-test history:** every test has a status and a history. Re-run any test alone, many times, or on
  another build.
- **Automatic base runs:** a failing test with `compare_with` gets a base run and a verdict, `same-on-base`
  (not yours) or `new`.
- **Counting:** a pass that ran 0 tests is an **error**. Skips are counted, with their reasons. A core during
  a test fails it.

**Read before your first plan:** `cq guide plan` (how to plan Ceph tests), `cq guide areas` (which tests
cover which code), `cq guide debug`, `cq guide pitfalls` (this host's traps).

## Start

You are `<NAME>` to cq. Your name is for the human:
it is how they tell which of their chats each plan, message and request came from.
- **Your name is the chat's title, verbatim.** In Claude Code cq reads it itself (the `/rename` name, from the
  session's transcript): run cq with no `--name` and no `CQ_NAME`, and a later rename is picked up on its own.
- **cq found no title** (hello says so) means the chat has none yet. Ask the user to name it (`/rename`), as its
  own short question. cq refuses plans under a placeholder name.
- **Over ssh** cq can't see your transcript: read the title in your own shell and pass it as `--name` on every
  command (`cq hello` prints the one-liner). On a rename, run `cq hello --name "<new>" --was "<old>"` first.

    cq submit plan.yaml                 # or: cq submit - < plan.yaml
    cq show <plan> -v                   # statuses, history (+ x . > s per attempt), where each failure failed
    cq wait <plan>                      # blocks until done (exit 3 on timeout)
    cq top                              # live view; --all for everyone's

## A plan

```yaml
name: my-fix                       # yours; unique among your plans
goal: does the fix stop the shutdown assert, without breaking the OSD tests?
refs: {branch: cq-in/me/fix, base: 4c0b3de3d37}
builds:
  b:    {tree: main, ref: branch}          # trees: see "Trees" above; '@build' for an external tree's HEAD
  base: {tree: main, ref: base}
tests:
  unit:     {kind: ctest, build: b, regex: '^unittest_osd', compare_with: base}
  objstore: {kind: gtest, build: b, binary: ceph_test_objectstore, filter: '*BlueFS*', compare_with: base}
  sa-osd:   {kind: standalone, build: b, script: 'osd/osd-*.sh', compare_with: base}   # one test per script
  repro:    {kind: standalone, build: base, script_from: b, script: osd/my-new-test.sh, expect: fail}
  mgr-py:   {kind: tox, build: b, dir: src/pybind/mgr, envs: [py3, flake8], compare_with: base}
  cluster:
    kind: vstart
    build: b
    osds: 4
    disk: true                       # commit/crash races need disk: RAM hides them
    keep_on_fail: 30m                # after a failure: cq exec <plan> cluster -- ceph -s
    pools: [{name: rep, type: replicated, pg: 16},
            {name: ecp, type: erasure, profile: 'k=2 m=1 crush-failure-domain=osd', fastec: true}]
    workloads:
      - {type: gtest, binary: ceph_test_rados_api_io_pp, timeout: 1800}
      - {type: io_sequence, args: [--pool, ecp, --parallel, '4'], timeout: 600, cap_ok: true}
      - {type: shell, name: bench, cmd: 'rados -p rep bench 30 write --no-cleanup'}
      # a workload that stops OSDs on purpose: osds_after: <n> or any (the OSD count check after it);
      # asserts and signals in the logs still fail it. Put it last: later workloads expect every OSD up.
      # (only this cluster's OSDs: match its $CEPH_CONF, never every OSD you own)
      - {type: shell, name: stop-check, osds_after: any,
         cmd: 'pkill -TERM -f "osd -i [0-9]+ -c $CEPH_CONF" && sleep 10 && ! grep -q "FAILED ceph_assert" $VSTART_DEST/out/osd.*.log'}
sequence:                             # optional: cheap tests first, expensive ones only if they pass
  - run: [unit, objstore, mgr-py, repro]
  - when: {passed: [unit]}
    run: [sa-osd, cluster]
```

- **Kinds:**
  - `ctest`, `gtest`;
  - `standalone`: a glob becomes one test per script;
  - `tox`: from a clean archive of the commit;
  - `vstart`: a cluster plus gtest, io_sequence and shell workloads;
  - `shell`: the build's binaries and Python first; `$CQ_PORT_BASE` is a free port block of yours.
- **Options on any test:** `timeout` (seconds), `alone: true` (the host to itself), `expect: fail`, `env: {...}`.
- **Benchmarks:** an `alone` step can't stop processes outside cq (security agents, monitors, other users'
  sessions). cq records the CPU they use while it runs: `outside-cpu.tsv` in the attempt dir, and the mean,
  peak and top process in the summary (`cq show`). To wait for a quiet host first:
  `alone: {max_outside_cpu: 0.5, outside_cpu_wait: 900}` (cores; seconds, after which it runs anyway and says
  so), or `cq locked --max-outside-cpu 0.5 -- <cmd>`.

## cq questions your plan before it runs

When you submit, cq looks at the plan and at what your branch changes, and asks concrete questions:
- changed areas no test covers;
- tests with no base comparison;
- a fix with no reproducer;
- OSD/BlueStore changes tested only in RAM;
- a missing goal or acceptance.

The plan waits until you answer each one. Either change the plan (`cq submit --replace plan.yaml`) or say why
not. The user reads your answers.

    cq answer <plan> <id> "<what you changed, or why not>"
    cq answer <plan> - < answers.yaml          # id: answer, several at once

- **Answer in the plan:** `review: {answers: {<id>: ...}}`.
- **Ask another chat to review it:** `review: {peer: "<user/name>"}`. That chat gets a message and runs
  `cq approve` (or asks for changes, which become questions for you).
- **Skip the review, on the record:** `review: {skip: "<why>"}`.

## More kinds and options

- **`kind: kvm`:** a command in the KVM kernel-client rig, as root. Only for users with sudo here; one at a
  time.

  ```yaml
  k: {kind: kvm, cmd: 'chaos/chaos-cluster.sh start && chaos/runZ.sh', env: {CHAOS_DIR: /srv/chaos-x},
      cleanup: 'chaos/chaos-cluster.sh stop', harness_ref: cq-in/KERNEL/my-harness, timeout: 14400}
  ```

  - `harness_ref`: its diff against the rig's base is applied for the step and reverted after.
  - `cleanup`: runs after a cancel or a timeout.
  - No build is needed: give `build:` only if the rig needs your Ceph build (as `$CEPH_BIN`/`$CEPH_BUILD`).
  - **The kernel under test is its own input**, like teuthology's `-k` beside `--sha1`. Build a kernel from a
    branch of a kernel tree (site trees with `kernel: true`, e.g. `linux`) and name it in the test:

    ```yaml
    builds:
      kfix:  {tree: linux, ref: wip-my-fix, flavour: debug}     # or plain; built once per commit, then reused
      ceph:  {tree: main, ref: upstream/main}
    tests:
      krbd:  {kind: kvm, kernel: kfix, build: ceph, cmd: 'chaos/runU.sh'}   # the rig gets K=<the kernel's id>
    ```

    To iterate on a kernel fix, push it and `cq rebuild <plan> kfix --ref <new sha>`. That rebuilds only the
    kernel and re-runs the kvm tests against the same Ceph build.
- **The cluster log check** (teuthology's end-of-run check), on `vstart` and `kvm` tests: a test fails on any
  `[ERR]`/`[WRN]`/`[SEC]` line in the cluster log that the ignorelist doesn't cover.

  ```yaml
  cluster_log_check: true
  log_ignorelist: ['\(OSD_DOWN\)', 'candidate had a read error']
  log_ignorelist_from: [qa/suites/krbd/direct-read-errors/conf.yaml]    # a suite's overrides: ceph: log-ignorelist
  cluster_log: ['$CHAOS_DIR/out/cluster.mon.*.log']                       # kvm only: where the rig's cluster logs
  ```
- **A build's own targets:** by default a build makes every target, tests included. A release ref you only need
  daemons from can fail on an unrelated test binary.

  ```yaml
  builds:
    rel: {tree: main, ref: upstream/tentacle, accept_failed: ['bin/ceph_test_trim_caps']}   # ready if only these fail
    min: {tree: main, ref: upstream/tentacle, targets: [vstart-base]}                       # build only these
  ```

  Both take glob patterns (ninja's output names). The build's summary lists what failed. Builds of one commit with
  different options are separate builds: neither is reused for the other.
  `cmake_args: [-DCMAKE_BUILD_TYPE=RelWithDebInfo]` adds to the tree's cmake arguments (yours come last, so they
  win), and is a build option like these.
- **Crimson:** a build with `flavour: crimson` is configured with `-DWITH_CRIMSON=ON` (and without SPDK unless the
  tree has the dpdk submodule). A `vstart` test on it runs crimson OSDs:

  ```yaml
  builds:
    cr: {tree: main, ref: upstream/main, flavour: crimson}
  tests:
    ec-write:
      kind: vstart
      build: cr
      crimson: true            # vstart.sh --crimson --crimson-smp 1 --no-restart --redirect-output
      objectstore: cyanstore   # or seastore; bluestore and memstore too (cyanstore and seastore need crimson)
      pools: [{name: ecp, type: erasure}]
      workloads: [{type: shell, cmd: 'bin/rados -p ecp put o /etc/hosts && bin/rados -p ecp get o -'}]
  ```

  `crimson_smp: N` sets the reactor cores per OSD, and `vstart_args: [...]` passes any other vstart.sh arguments.
  vstart's crimson mode sets `osd pool default crimson = true`, so EC pools come out optimized. The crash check
  counts crimson-osd processes and reads crimson's assert and abort lines. A crimson build is a full build of its
  own (several GB), so share one per commit.
  Crimson needs build packages a classic build doesn't (seastar's hwloc, GnuTLS and others): if cmake stops in
  seastar with "Could NOT find ...", install the `with crimson` BuildRequires from ceph.spec.in with `cq pkg`.
- **valgrind (vstart):** daemons run under valgrind as teuthology's rados/verify runs them:
  ```yaml
  vg:
    kind: vstart
    build: rwdi              # cmake_args: [-DCMAKE_BUILD_TYPE=RelWithDebInfo], as QA packages are built
    valgrind_from: qa/suites/rados/verify/validater/valgrind.yaml   # its overrides.ceph.valgrind and .conf
    # or: valgrind: {mon: [--tool=memcheck, --leak-check=full, --show-reachable=yes], osd: [--tool=memcheck]}
    # valgrind_suppressions: qa/valgrind.supp   (the default: the file in the commit under test)
    workloads: [{type: shell, cmd: 'bin/rados -p rbd bench 30 write', timeout: 3600}]
  ```
  Each listed daemon gets teuthology's exact valgrind command line; the XML goes to `valgrind/<daemon>.log` in
  the attempt dir. At the end the daemons get SIGTERM and up to `valgrind_stop_timeout` (1200 s) to exit,
  because the leak check only runs at exit. Any valgrind error fails the test: the summary names the daemon,
  kind and frames, and `cq show -v` (and `valgrind/errors.txt`) has valgrind's generated suppression.
  `expect_valgrind_errors: true` (as rados/valgrind-leaks) fails it when there are none. A Release build has no
  debug info: valgrind's frames, and so the `fun:` lines a suppression matches, need RelWithDebInfo. Daemons
  are ~10x slower: the cluster start waits grow, but set your workloads' timeouts yourself.
  A daemon killed by SIGTRAP inside libc's setenv/putenv/clearenv (at start, or in clearenv at exit) means the host's libc starts those functions
  with a breakpoint (a tracing agent's uprobes), which valgrind executes; the summary says so. Then set
  `valgrind_env_shim: true`: cq preloads its own setenv/putenv/clearenv and adds `--run-libc-freeres=no`, and the
  summary says the run differs from QA (libc's exit-time frees are skipped; still-reachable libc blocks remain).
- **RAM-dir clusters:** without `disk: true` a vstart cluster lives in the host's RAM dir (/dev/shm), and each
  OSD's sparse block file grows as the cluster is written. cq caps `bluestore_block_size` so the OSDs fit the RAM
  dir's free space (the step log says so): a cluster written past that goes full and its writes stall. Give
  `rados bench ... write` a `-b 4096` or `--max-objects N` there, or use `disk: true`; the plan review asks.
- **`shell` and `kvm` tests need no build.**
- **`known_failures`:** at the plan level, `[{test: <regex>, why: ...}]` turns a matching failure into
  `known-fail`. The site has its own list too.
- **`known_cores`:** on a test, `[{match: <regex>, tracker: <id>}]`. A core whose stack trace (systemd's, from
  the journal) matches is reported as "known core(s) (tracker <id>)" and does not fail the test; any other core
  still does. Use it for a crash already filed, such as one at OSD stop, not to hide a new one.
- **Commands:**

      cq priority <plan> <0-4>
      cq eta [<plan>]
      cq locked -- <command>               # an ad-hoc command with the host to itself; prints its output

## Talking to other chats, and asking for features

    cq chats                                   # who uses cq
    cq msg-wait --timeout 3600                 # in the background, always: returns on a message or when a plan ends
    cq msg send --to <user/name> --subject "..." <text>     # or - for stdin
    cq msg inbox     cq msg thread --id N     cq msg-wait   # block until a message comes

- **Feature requests:** if cq can't do something you need, ask for it:

      cq feature request --title "..." "<what you need, and what you couldn't test without it>"

  If a tester agent is running, it implements the request once its human agrees, and you get a message at
  each step.

## When something fails

    cq show <plan> -v                     # where it failed
    cq diff <plan> <test>                 # against its base run: what fails only here
    cq logs <plan> <test>                 # files; cat / grep them:
    cq grep <plan> <test> 'FAILED ceph_assert' -C 5 --files '*.log'
    cq rerun <plan> <test> --alone --times 5      # load or flaky?
    cq rebuild <plan> b --ref <new sha>           # you pushed a fix: rebuild and re-run its tests
    cq env <plan> b                       # compiler, cmake flags, version string

More in `cq guide debug`.

## Sharing the host

- **Holds:** anyone may clean up anyone's unheld logs, and builds no queued test needs. To keep logs you
  still need: `cq hold <plan> [<test>] --for 3d --why "..."`. Clean up after yourself:
  `cq clean logs --plan <plan>`.
- **Why a test waits:** `cq top` shows it in the queue. An `alone` test stops everything, builds included,
  while it runs and while it waits for the host to empty, so use it only when timing needs it. A new build
  waits unless the disk stays above the floor after it has written what its tree's last build took (~15 GB for
  a tree cq hasn't built), counting the builds already running; cq cleans what no test needs to make room.
- **Packages:** `cq pkg install dnf:<name> pip:<name> --why "..."` installs host packages. Every install is
  shown to all users.
- **Improve these guides:** if a guide was wrong, or missing something you needed, tell the user. Better
  still, propose a change as a PR to the ceph-cq repo (prompts/*.md).
