# ceph-cq

A Ceph test service for a shared build host. Chats (Claude Code or any agent) attach over ssh, submit **test
plans**, and drive the debugging themselves. cq builds, schedules, runs and records everything, with no AI in its
loop. See [DESIGN.md](DESIGN.md).

**Status: phase 1** (service core) of DESIGN.md §12:
- **Broker:** one root `cq-broker` per host holds the common queue. Identity comes from `SO_PEERCRED`; it does
  fair share between users, and port and slot leases. Every step runs as the submitting user through
  `systemd-run --uid` in a per-user slice.
- **Plans:** builds (git worktrees, cmake/ninja, shared ccache, one clean retry) and tests (`ctest`, `gtest`,
  `standalone`, `shell`, `vstart` clusters with gtest, io_sequence and shell workloads).
- **Per-test status and history:** re-runs, `flaky` detection, a 0-tests-ran guard, skip counts and reasons,
  `expect: fail` (with `script_from`), automatic base runs with a verdict, port locks for hard-coded
  standalone ports, `alone`.
- **Housekeeping:** `hold`, `clean`, `top`, `hello`, `setup`.

## Install on a host

```bash
git clone <this repo> /opt/ceph-cq
sudo /opt/ceph-cq/bin/cq setup                    # writes /etc/cq/site.yaml if missing; checks the host
sudoedit /etc/cq/site.yaml                         # add your trees (see below)
sudo /opt/ceph-cq/bin/cq setup --install-service   # group cq, shared ccache, cq-broker.service
```

A cq instance has no owner: whoever installs it first sets it up, and anyone may run `cq setup` later to check
it. Without root, run `bin/cq-broker` as one shared user ("shared-identity" mode: steps run as that user).

## site.yaml

```yaml
root: /extra/cq
max_steps: 4
max_build_jobs: 32
min_free_gb: 15
trees:
  main:
    repo: /extra/ceph            # refs are resolved and checked out (worktrees) from here
    toolchain: gcc13             # ccache is shared per toolchain
    env_script: /opt/rh/gcc-toolset-13/enable
    cmake_args: [-DCMAKE_BUILD_TYPE=Release, -DWITH_CCACHE=ON, -DWITH_RADOSGW=OFF, -DWITH_MGR_DASHBOARD_FRONTEND=OFF]
  existing:
    external_build: /extra/ceph/build   # an existing build, used as-is at its HEAD (ref '@build')
    build: false
```

## Use

```bash
cq hello --name "<your chat's name>"     # once per chat; prints the guide (prompts/primer.md)
cq --name "<name>" submit plan.yaml
cq --name "<name>" show <plan> -v
cq top --all
```

## Test

```bash
python3 tests/dev_test.py      # toy repo, dev-mode broker: 18 end-to-end checks
```
