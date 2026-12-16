# ceph-cq

A Ceph test service for a shared build host. Chats (Claude Code or any agent) attach over ssh, submit **test
plans**, and drive the debugging themselves. cq builds, schedules, runs and records everything, with no AI in its
loop. See [DESIGN.md](DESIGN.md).

**Status (2026-11-25): in production on one shared build host**:
- **Done:** phases 1 to 3 of DESIGN.md, plus parts of 4 and 6.
- **Broker:**
  - a root `cq-broker`, run from a root-owned install (`/opt/ceph-cq`, updated with `bin/cq-deploy`);
  - one common queue, identity from `SO_PEERCRED`, fair share between users;
  - port, cluster and build leases;
  - every step runs as the submitting user in its own systemd unit, in a per-user slice;
  - a restart or crash re-adopts running steps.
- **Shared intake repo:** anyone pushes to `cq-in/<user>/...`, and upstream's branches and tags are fetched in.
  Builds use per-user bare repos (git alternates): worktrees are never registered in anyone's repo.
- **Plans:**
  - builds: worktrees, cmake/ninja, a shared ccache per toolchain, one clean retry, external builds used as-is;
  - kinds: `ctest`, `gtest`, `standalone`, `shell`, `tox`, and `vstart` clusters (gtest, io_sequence and
    shell workloads);
  - sequences with conditions.
- **Results:**
  - per-test status and history, re-runs, `flaky` detection, `--reset-history`;
  - a 0-tests-ran guard, skip names and reasons;
  - `expect: fail` with `script_from`, automatic base runs with a verdict;
  - a network namespace per standalone script (port locks in dev mode), `alone`.
- **Debug services:** logs / cat / grep, `diff` (against the base run or another attempt), `env`; cores
  attributed to their step's own unit, with a backtrace; vstart `keep_on_fail`, `exec`, `release-cluster`.
- **Sharing:** `hold`, `clean` (anyone's unheld logs, builds nothing needs), automatic cleanup under the disk
  floor, `pkg` (dnf/pip installs by the root broker, visible to all), `top`.
- **Guides:** `hello` and `guide` (plan, areas, debug, pitfalls).

**Not yet:** prompt feedback and the PR service (DESIGN §9.4), KVM and kernel builds, local teuthology, build
flavours (pwl, asan, crimson), the optional tester-agent role.

## Install on a host

```bash
sudo git clone <this repo> /opt/ceph-cq        # root-owned: the broker runs as root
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
