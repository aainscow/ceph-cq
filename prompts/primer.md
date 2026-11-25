## What cq is

A Ceph test service on this host. You bring a question ("is this branch safe to merge?", "does this fix
work?") and a **test plan**. cq builds, runs and records every test, with no AI in its loop. You do the
thinking: read failures, write fixes, re-run.

- cq runs plans with nobody attached. Submit, disconnect, come back to `cq show`.
- Every test has a status and a history. Re-run any test alone, many times, or on another build.
- Every failure in a test with `compare_with` gets a base run automatically, and you get a verdict:
  `same-on-base` (not yours) or `new`.
- A pass that ran 0 tests is an **error**, not a pass.

## Start

Pass your name on every command (or `export CQ_NAME="<NAME>"` in the shell that runs cq).

    cq --name "<NAME>" submit plan.yaml        # or: submit - < plan.yaml
    cq --name "<NAME>" show <plan> -v          # statuses, history (+ x . > per attempt), where each failure failed
    cq --name "<NAME>" wait <plan>             # blocks until done (exit 3 on timeout)

## A plan

```yaml
name: my-fix                       # yours; unique among your plans
goal: does the fix stop the shutdown assert, without breaking the OSD tests?
refs: {branch: cq-in/me/fix, base: 4c0b3de3d37}
builds:
  b:    {tree: main, ref: branch}
  base: {tree: main, ref: base}
tests:
  unit:      {kind: ctest, build: b, regex: '^unittest_osd', compare_with: base}
  objstore:  {kind: gtest, build: b, binary: ceph_test_objectstore, filter: '*BlueFS*', compare_with: base}
  sa-osd:    {kind: standalone, build: b, script: 'osd/osd-*.sh', compare_with: base}  # one test per script
  repro:     {kind: standalone, build: base, script_from: b, script: osd/my-new-test.sh, expect: fail}
  custom:    {kind: shell, build: b, cmd: 'bin/ceph-dencoder version', timeout: 60}
```

- **Kinds:**
  - `ctest`, `gtest`;
  - `standalone`: a glob expands to one test per script;
  - `shell`: with the build's binaries and Python first in your environment; `$CQ_PORT_BASE` is a free port
    block of yours;
  - `vstart`: a cluster plus workloads (below).

  Tox, teuthology and KVM come in later phases.
- **vstart:**
  - The cluster runs in RAM by default. Use `disk: true` for anything with commit or crash races: RAM hides
    them.
  - After each workload cq checks for OSDs that died and for new asserts or signals in the daemon logs. If
    anything fails, the cluster's logs are kept as `out-logs.tgz`.

  ```yaml
  cluster:
    kind: vstart
    build: b
    osds: 4                     # mons, mgrs, mdss (mdss > 0 also creates a CephFS)
    disk: false
    pools: [{name: rep, type: replicated, pg: 16},
            {name: ecp, type: erasure, profile: 'k=2 m=1 crush-failure-domain=osd', fastec: true}]
    commands: ['osd pool set rep size 2']          # ceph commands after the pools
    workloads:
      - {type: gtest, binary: ceph_test_rados_api_io_pp, filter: '*', timeout: 1800}
      - {type: io_sequence, args: [--pool, ecp, --parallel, '4'], timeout: 600, cap_ok: true}   # runs until stopped
      - {type: shell, name: bench, cmd: 'rados -p rep bench 30 write --no-cleanup'}
  ```
- **`expect: fail`** with `script_from`: run your new test on base code. It must fail there, which is how you
  show the test catches the bug.
- **`alone: true`** for timing-sensitive tests: they wait for the host to empty.

## When something fails

    cq --name "<NAME>" logs <plan> <test>                    # files, sizes, and where it failed
    cq --name "<NAME>" grep <plan> <test> 'FAILED ceph_assert' -C 5 --files '*.log'
    cq --name "<NAME>" cat <plan> <test> step.log --tail 200
    cq --name "<NAME>" rerun <plan> <test> --times 5 --alone # flaky or load? (status becomes 'flaky')
    cq --name "<NAME>" rebuild <plan> b --ref <new sha>      # you pushed a fix: rebuild, re-run its tests

## Sharing the host

- **Holds:** cq is shared by every user here, and anyone may clean up anyone's logs and finished builds. To
  keep logs you still need:

      cq --name "<NAME>" hold <plan> [<test>] --for 3d --why "comparing with tomorrow's rerun"

- **Builds** are deleted only once no queued or running test needs them. A later re-run rebuilds them, from
  a shared ccache.
- **Clean up after yourself:** `cq --name "<NAME>" clean logs --plan <plan> --status passed`.
- **The live view:** `cq top --all`.
