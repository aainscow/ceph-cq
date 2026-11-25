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

Pass your name on every command, or `export CQ_NAME="<NAME>"` in the shell that runs cq.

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
- **Packages:** `cq pkg install dnf:<name> pip:<name> --why "..."` installs host packages. Every install is
  shown to all users.
- **Improve these guides:** if a guide was wrong, or missing something you needed, tell the user. Better
  still, propose a change as a PR to the ceph-cq repo (prompts/*.md).
