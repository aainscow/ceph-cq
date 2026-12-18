# ceph-cq v2: design

Status: proposal, 2026-11-25. Replaces the v1 queue (a single-file `bin/cq`, 3,100 lines) once v2 reaches the
cut-over criteria (§12).

## 1. What changes

v1 is a job engine with an AI tester in the middle: a Claude session on the host triages every request, writes
the plan, analyses each failure and reports. It works, but it doesn't generalise:

- the host needs a resident agent, and its scheduling waits on that agent (wake-ups, review crons);
- the knowledge (what a good Ceph test plan is, the host's traps) lives in that agent's memory;
- the tool is tied to one host and one user's paths.

v2 is a **Ceph test service**, not a job queue:

| | v1 | v2 |
|---|---|---|
| Runs as | a daemon plus a resident tester agent | a service; scheduling is code only, with no AI in the loop |
| Intelligence | the host's tester agent | the chat that attaches; cq supplies guidance, data and tools |
| Unit of work | a job (request, plan, steps) | a **test plan**: named tests, each with a status and a history, re-runnable one by one |
| Failure analysis | done by the tester | done by the attaching agent, through cq's debug services |
| Guidance | TESTER.md, read by one agent | versioned prompts served to every agent, improved through feedback and PRs |
| Identity | handle + chat title + aliases | **one name**: the chat's display name |
| Host | one host, hard-coded paths | any Ceph dev host, one site config |

An optional tester agent can still attach (§10). It's an ordinary client with a role, not a dependency.

## 2. Principles

1. **No AI in the control path.** Admission, scheduling, building, running, timeouts, cleanup, retries and
   notifications are deterministic code. An agent can be absent for days; the plan still runs to the end.
2. **The calling agent owns the thinking.** It writes the plan, reads the failures, writes the fixes and
   schedules re-runs. cq makes that cheap: every log is findable, greppable and diffable, and every test
   re-runnable alone.
3. **Results are evidence.** A pass that ran 0 tests is not a pass. Every failure gets a base comparison. Every
   core is attributed to the test that dumped it, or flagged as foreign (§6.4).
4. **Teach by default.** `hello` gives each agent what this host learned the hard way (§9), as prompts the
   agent can follow, not a manual to skim.
5. **Code stays where the site says.** Site policy (e.g. "proprietary code never leaves this host") is config, and cq
   enforces it: no step can push or upload when the policy says so.

## 3. Architecture

```
            attaching chats (Claude Code, any agent)            user
                 |  ssh: cq <command>  (JSON/Markdown out)        |  cq top (TUI)
                 v                                                v
   +-----------------------------  cq CLI  -------------------------------+
   |  hello/guide | plan | run | logs/debug | build | kvm | pkg | prompts  |
   +-------------------------------|---------------------------------------+
                                   v  (SQLite state + filesystem artifacts)
   +---------------------------  cqd (service)  ---------------------------+
   | scheduler -- resource governor (CPU, RAM, disk, ports, clusters, KVM)  |
   | builders: trees x toolchains x flavours  |  runners: step types (§5.3) |
   | collectors: logs, cores, cluster dumps   |  notifier: events + waits   |
   +------------------------------------------------------------------------+
```

- **cqd** is two parts (§3a): `cq-broker`, a small root systemd service holding the common queue and the
  shared resources, and per-user executors that do the Ceph work as the submitting user. Restarts are
  graceful: running steps finish, and the queue resumes. (v1 needed a hand-written hold, wait and restart
  script, and still raced, on 2026-11-24.)
- **State** moves from JSON files to SQLite (plans, tests, runs, events, clients, prompts, feedback).
  Artifacts stay on disk under `runs/<run-id>/`.
- **The CLI** is the only interface: over ssh for remote chats, locally otherwise. Every command has
  `--json`. Human output stays short.
- **The site config** (`site.yaml`) holds what v1 hard-codes: trees and their toolchains, disk floors,
  build/ctest parallelism, the KVM rig, port ranges, package policy, code-egress policy, the base refs per tree.

## 3a. Many users, one machine: a root broker and per-user executors

Several Unix users may want to queue work on the same host, each with their own code, trees and chats, but
sharing its CPUs, disk, ports, test clusters and KVM rig. One cq process per user would fight over all of
these, as v1's jobs did over ports on 2026-11-24. One shared user would mix everyone's code and credentials.

**The split:** a small root service owns the *queue and the shared resources*; the *work* runs as the user who
submitted it.

```
  user A's chats --ssh--> cq (CLI, runs as A) --\                         /--> executor (uid A): builds, tests, logs
                                                 >-- /run/cq/broker.sock -- cq-broker (root)
  user B's chats --ssh--> cq (CLI, runs as B) --/    (SO_PEERCRED = uid)  \--> executor (uid B)
                                                                            \--> privileged ops: pkg, sysctl, KVM, rig
```

**cq-broker (root, small, no Ceph logic)**
- **Identity without passwords:** it listens on a Unix socket and reads the caller's uid with `SO_PEERCRED`.
  The kernel vouches for who is asking, so there are no tokens to manage. The chat name (§4) is per uid:
  "A / pr-73254-poolmig".
- **The common work queue:** one SQLite database (root-owned) holding every user's plans, tests and attempts,
  so scheduling is global. **Fair share between users:** each user gets a share, and priorities apply within
  a user's work and across users. The share is a site weight, default equal. A user's p0 can't starve
  everyone else; it preempts only up to that user's share unless the site marks the user `urgent-ok`.
- **The resource governor** for everything users share:
  - CPU slots (build -j, ctest -j);
  - RAM and the data disk floor;
  - port ranges, handed to each test (a per-attempt base port, plus the port locks for hard-coded standalone
    ports);
  - vstart cluster slots;
  - KVM guests;
  - the rig's partitions.
  An executor asks the broker for a lease before using any of them and gets them back on exit or crash.
- **Spawning executors as the user:** for each step, the broker starts a transient systemd unit
  (`systemd-run --uid=<user> --property=CPUQuota=... MemoryMax=... --slice=cq-<user>.slice`). Each step runs
  with that user's permissions, in a cgroup the broker can account for, cap and kill cleanly, which v1's
  pkill patterns could not.
- **Privileged operations, done by the broker itself on a user's request,** and logged per user:
  - package installs (`cq pkg`, free per your policy);
  - sysctls such as aio-max-nr;
  - KVM guest start/stop and rig setup;
  - coredumpctl queries scoped to the caller's processes.
  These are the only root actions, each a fixed operation with validated arguments. The broker never runs a
  user-supplied command as root.
- **Kept small to keep it auditable** (target: a few hundred lines): socket, auth, queue, leases, spawn,
  privileged ops. Everything Ceph-specific (step kinds, log parsing, plan expansion, guides) lives in
  unprivileged code.

**Executors (as the user)**
- Run one step: the build, test or workload. They own the user's trees and worktrees (under the user's home
  or a per-user directory on the data disk) and write artifacts to `runs/<user>/<attempt>/`, readable by that user only.
- The debug services (§6) read artifacts with the caller's own permissions, so user B cannot `cq logs grep`
  user A's runs. The broker shows other users' work in `cq top` as metadata only: name, test, status,
  resources held.

**No owner: the instance belongs to the host**
- A cq instance has no owning user. Nobody administers it, and every user on the host is a peer: any user
  can use it, clean it up (below) and set it up.
- **First use sets it up.** If the host has no cq yet, whoever runs `cq setup` installs the broker and creates
  the shared directories. If cq is already there, `cq setup` just checks it.
- **Shared ccache:** `cq setup` uses an existing ccache if the host has one (it detects `CCACHE_DIR`, or
  /var/cache/ccache, and keeps its size limit). Otherwise it creates one per toolchain under the cq root.
  Either way the cache is made usable by every user on the system: a group every local user is put in,
  setgid directories, `umask 002` in executors, and ccache's `umask = 002`.
- **Base builds** (one per tree and ref, used by `compare_with: base`) are built by whichever executor needs
  them first. They are then owned by the broker's shared group, read-only to executors, and usable by everyone.
- The upstream git object store is shared as read-only alternates, so each user's worktrees don't duplicate
  a 3 GB repo.
- Users' own branches stay in their own repos. The egress policy is per user: e.g. artifacts built from
  proprietary trees may not be fetched off the host.

**Cleanup: anyone may clean anything, unless it is still needed**
Disk on a shared build host fills from everyone's builds and logs (v1: 1-2 GB per failed standalone run, and
16 GB of pwl builds). So cleanup is open to all, with two guards:

- **Logs and artifacts:** any chat, of any user, may delete any attempt's logs. `cq clean logs` filters by
  `--older-than`, `--user`, `--plan`, `--status passed`, `--bigger-than`. Files belonging to another user are
  deleted by the broker, which needs no read access: deleting is not reading.
- **Holds on logs:** a chat can protect logs it still needs. `cq logs hold <plan>[/<test>[/<attempt>]] --for 3d
  --why "comparing with the rerun"`.
  - A hold is time-limited, up to a site maximum (default 14 days), and renewable.
  - It shows in `cq top` with its owner, reason and expiry, and cleanup skips held logs.
  - `cq logs release` ends a hold early. An expired hold is simply gone.
- **Builds:** a build is deletable as soon as no queued or running test depends on it. cq keeps a
  reference count of pending tests per build, so "dependent tests have completed" is a query, not a guess.
  - `cq clean builds` removes every build at zero references, and reports what it freed.
  - Re-running a test whose build was deleted rebuilds it: cheap, with the shared ccache.
  - A chat may also hold a build (`cq build hold <build> --for 1d`) when it plans more re-runs; the same time
    limits apply.
- **Automatic cleanup:** when the disk falls under the site floor, the broker deletes, in order: builds with
  no dependents (oldest first), then unheld logs of passed attempts, then unheld logs of failed attempts
  (oldest first). It never deletes held items or anything a running step uses. Each deletion is an event
  with the owner's name, so a chat that loses logs can see why.
- **Builds and the floor:** a build starts only if free space minus its expected size (the last build of the
  same tree, flavour and options, measured when it finished; else `build_estimate_gb`, 15 GB) minus that of the builds
  running stays at or above the floor. While one waits, automatic cleanup works to the floor plus that size.
- **Kept regardless:** the per-attempt summary (status, counts, failure summary §6.1, base verdict) stays in
  the database when logs are deleted, so a plan's history survives cleanup.

**Joining**
- Nothing to do. Any local user's chats run `cq hello --name ...`. The first use by a new uid creates its
  per-user directories and its fair-share entry (default weight 1; `site.yaml` can set weights).

**Without root**
- The fallback for hosts where nobody can run a root service: one shared `cq` Unix user runs the broker, and
  users submit through it over the same socket.
- Executors then run as `cq`, not the user. Each user's code becomes visible to the service user, and there
  are no per-user cgroups.
- cq says this mode is "shared-identity" in `hello`, so users know.

## 4. Identity: one name

- `cq hello --name "<name>"`. The name is the chat's display name: in Claude Code, the name set with
  `/rename`, or the `--remote-control` name. `hello` tells the agent, in so many words: *this is the name the
  user sees next to your work in `cq top`; if you are renamed, run hello again with the new name*.
- No handles, aliases or chat titles. The name is the key. cq keeps a stable internal id per client, so a
  rename re-labels the client's history instead of orphaning it.
- `hello` refuses names that look automatic (`host-123`, a UUID) and says why: the user can't map them to a chat.

## 5. Test plans

### 5.1 Model

A **plan** belongs to one client name and has:
- a goal (the question it answers);
- the refs under test, e.g. `branch`, `base`;
- **builds**: named, `{tree, ref, flavour}`;
- **tests**: named, each with a kind (§5.3), a build, an expected result, a timeout, resources, and optional
  `compare_with: base`;
- optional **sequences**: ordered stages with dependencies (§5.4).

Plans are YAML or JSON. `cq guide plan` prints the schema with a worked Ceph example.

```yaml
name: pr-73254-poolmig
goal: is PR 73254 safe to merge, and do its new tests catch the bugs it fixes?
refs: {branch: cq-in/fb/poolmig-73254, base: 4c0b3de3d37}
builds:
  b: {tree: main, ref: branch}
  base: {tree: main, ref: base}
tests:
  unit:        {kind: ctest, build: b, regex: '^unittest_(osd_monitor|peeringstate)$', compare_with: base}
  sa-migrate:  {kind: standalone, build: b, script: osd/osd-pool-migration-*.sh, compare_with: base}
  sa-create:   {kind: standalone, build: b, script: mon/osd-pool-create.sh, compare_with: base}
  cross-check: {kind: standalone, build: base, script_from: b, script: mon/osd-pool-create.sh,
                function: TEST_osd_pool_create_migrate_from, expect: fail}   # the test must catch the bug
  migrate-10m: {kind: vstart, build: b, cluster: {mons: 3, osds: 4, disk: true},
                workloads: [{rados: '--migrate-pool --migration-pg-count 32', seconds: 600}]}
```

- **`expect: fail`** makes reproducer checks first-class: a test that must fail on base and pass on the branch.
- **`compare_with`** schedules the base run automatically whenever the test fails, and the result shows both.
- **Expansion:** a glob (`osd/osd-pool-migration-*.sh`) expands into one test per script, so each has its own
  status and can be re-run alone.

### 5.2 Status and re-runs

Each test has a status:
- `pending`, `queued`, `building`, `running`;
- `passed`, `failed`, `error` (the harness failed), `timeout`, `skipped`, `blocked` (a dependency failed);
- `flaky`: passed and failed on the same build. cq marks a test flaky when an agent re-runs it on an
  unchanged build and gets the other result.

It also has a history of attempts. Each attempt records:
- build id and ref;
- start/end, duration;
- exit status, counts (tests ran/passed/failed/skipped, *with the skip reasons*);
- cores and their owners;
- the base verdict (`same-on-base`, `new`, `base-not-run`).

Operations:
- `cq test rerun <plan> <test> [--build b2] [--times 5] [--alone]`;
- `cq plan add-test`, `cq plan edit`, `cq plan rebuild <build> --ref <sha>`, after which the tests that used
  it re-run.

Two guards against today's vacuous results:
- A **pass with 0 tests run is `error`, not `passed`.** v1 reported "PASS" for an empty gtest filter and for
  pwl tests compiled out.
- **Skipped counts and reasons are always shown.** That's how `RBD_FEATURES` unset and the TestClone skips
  surfaced on 2026-11-25.

### 5.3 Test kinds (step runners)

The v1 runners, generalised, plus new ones:

| kind | what it runs | notes carried over from v1 |
|---|---|---|
| `ctest` | a ctest regex or exclude on a build | job caps; timing-sensitive tests flagged |
| `gtest` | one gtest binary, filter, repeat | 0-tests-ran is `error` |
| `standalone` | qa/standalone script(s), or one function | **port locks** per script; `script_from` another ref; correct PYTHONPATH |
| `vstart` | a cluster (RAM or disk) plus workloads | workloads: gtest, rados bench, io_sequence, ceph_test_rados, shell |
| `tox` | a tox env, run from the right directory | v1 ran ceph-mixin tox from the wrong cwd |
| `pytest` | a mgr/python-common tree via git archive | `--continue-on-collection-errors`, failure-set diff |
| `kclient` | kernel-client tests in KVM guests (§8) | kport rig |
| `chaos` | the chaos harness (OSD kills, zone flips) | cycles, duration, counters |
| `shell` | anything else, with cq's env set up | the escape hatch |

### 5.4 Sequences: work while nobody is connected

A plan can say "build x, y, z; then run tests a, b, c; then, if a passed, d":

```yaml
sequence:
  - build: [b, base, pwl-b]
  - run: [unit, sa-create, cross-check]
  - when: {passed: unit}
    run: [migrate-10m]
  - notify: done
```

- cqd executes it with no client attached, and records every decision.
- On completion, or when a stage blocks, it writes an event. `cq wait <plan>` returns it to whoever asks
  next, and `cq top` shows it.
- **Host-provided sequences:** the site can define standard sequences, e.g. `nightly-<branch>` (pull base, full
  build, full ctest, the standalone sweep). A client can run one as-is or extend it.

## 6. Debug services

The agent fixes problems; cq makes them cheap to find. Everything takes a plan, test and attempt and works
over ssh.

### 6.1 Finding and reading
- `cq logs <test> [--attempt N]`: the index of everything the attempt produced, with sizes. That covers the
  step log, daemon logs, ctest/gtest XML, the cluster's `out/`, cores, `ceph -s` / health / pg dumps at
  failure, and the build log.
- `cq logs cat|tail|head <test> <file> [--lines A:B]`, and `cq logs fetch` (tar to stdout, with the egress
  policy enforced).
- `cq logs grep <test> <regex> [--files 'osd.*.log'] [-C 3] [--max 200]`: grep across one attempt's logs.
  `cq logs grep --plan <plan> <regex>` does it across every attempt.
- `cq logs summary <test>`: the failure point only. That's the first `return 1` with the lines before it, the
  first gtest failure with its assertion, the first `FAILED ceph_assert` with the backtrace. It is what I
  extracted by hand dozens of times on 2026-11-24.

### 6.2 Comparing
- `cq diff <test> --with base|<attempt>`. It compares test-id sets (failed/passed/skipped), lint and type
  lines normalised without line numbers, ceph versions, cluster config, and durations.
  - This replaces the ad-hoc `comm` pipelines used for the tox, pytest and flake8 comparisons.
- `cq diff --code <buildA> <buildB> [--path src/os]`: what actually differs between two builds.

### 6.3 Live debugging
- `--keep-on-fail 30m` on any cluster test: after a failure, the cluster stays up for that long instead of
  being torn down. Then:
  - `cq exec <test> -- ceph pg dump` runs commands in the cluster's environment;
  - `cq gdb <test> <daemon>` gives a backtrace of all threads, non-interactive.
- `cq core <test>`: cores attributed to this attempt, with exe, signal, time and `bt full`.

### 6.4 Attribution
- cq records every core with the attempt and pid tree that produced it. Cores from other runs, or from
  manual work, show as foreign: v1 flagged nvme-of and my own manual cores as belonging to the Orchestrator job.
- Known-noisy sources are tagged, not alarming: e.g. readable.sh's ~690 ceph-dencoder cores per run.

### 6.5 Environment facts
- `cq env <build>`: compiler, cmake flags, flavour, ceph version string, Python path, installed packages
  relevant to tests (python3-jwt, zstandard...), and whether git tags exist.
  - Several v1 "regressions" were facts here: no tags gave a truncated version string, which broke
    readable.sh and ok-to-upgrade.sh.

## 7. Build services

- **Trees are keyed by `(source repo, toolchain)`; refs are worktrees.** v1 had one tree per toolchain and
  switched it between refs. That cost rebuilds, and on 2026-11-25 a plan without `tree: main` built
  upstream-main code with GCC 11.
  - cq picks the toolchain from the ref's base (configurable). It refuses a build whose ref is known not to
    compile with the requested toolchain, with a clear message.
- **Flavours** are named cmake option sets (`default`, `pwl`, `asan`, `crimson`, `debug`). A test that needs
  a flavour gets that build; v1's pwl builds were made by hand.
- **Kernel builds** (`kind: kernel`): a tree and config builds a bzImage plus modules for the KVM guests (§8).
- **ccache** is shared per toolchain. Incremental builds come first; after a failure on an incremental build,
  cq retries once clean before reporting `build-failed`.
- **Build results are tests too**, with logs, so `cq logs summary` works on a failed build.
- Version strings: the site option `version_tag` provides a describe-able tag, so the version is real (§6.5).

## 8. KVM services

The host's KVM kernel-client rig, generalised into a service:
- `cq kvm guests` (the images, kernels, state).
- `cq kvm boot <kernel-build> [--image kclient|kfull] [--count 3]`.
- `cq kvm exec <guest> -- <cmd>`, `cq kvm console <guest> [--tail]`, `cq kvm stop`.
- The `kclient` and `chaos` test kinds use it. The rig's own cluster and its partitions are site config.
  Partitions are by label, never by device letter (they moved across the 2026-11-19 reboot).

## 8a. Teuthology tests, local ("go run this")

The goal: a caller names a teuthology test, and cq runs it on this host against a vstart cluster. Anything that
needs teuthology's own framework is out: installing packages onto test nodes, locking machines, multi-node
orchestration, cephadm deployment, thrashers that drive remote hosts. cq says so plainly instead of trying.

Three ways in, all producing an ordinary cq test with status, logs and re-runs:

| kind | caller says | cq does |
|---|---|---|
| `teuthology-class` | `tasks.cephfs.test_snapshots.TestSnapshots` (or `...:test_name`) | runs it with `qa/tasks/vstart_runner.py` on a vstart cluster it builds from the test's needs (MDS count, mgr modules, `--create`); per-test pass/fail from the unittest output |
| `workunit` | `rbd/test_librbd_python.sh`, `cephtool/test.sh`, `fs/misc/` | starts a vstart cluster, sets the env the workunit task would (`CEPH_ARGS`, `TESTDIR`, `CEPH_REF`, client id, `CEPH_CLI_TEST_DUP_COMMAND`...), and runs the script; for fs workunits, a ceph-fuse or kernel mount (KVM, §8) first |
| `teuthology-yaml` | a suite path or fragment: `qa/suites/rados/singleton/all/mon-config.yaml` | translates a supported subset of tasks into the two kinds above: `ceph` (vstart with the yaml's `conf:` overrides), `workunit`, `exec`, `ceph-fuse`/`kclient` mounts, `cephfs_test_runner`, `mgr` module tests, `ceph.healthy`/`wait_for_clean`; for anything else, it refuses with the exact unsupported task names, so the caller can decide |

- **What "supported" means:** the translator keeps an explicit list of tasks with their vstart equivalents and
  a note of what differs (single host, no real node failures, vstart's conf defaults).
  - `cq guide teuthology` prints that list, plus which suites run well locally (fs:functional class tests, mgr
    module tests, rbd/rados workunits, cephtool) and which don't (upgrade, thrash-with-hosts, cephadm, smoke
    on real packages).
- **Dependency:** vstart_runner.py imports the teuthology Python package (its orchestra and remote classes)
  even though it needs no lab. cq keeps a venv with teuthology installed as a library, pinned to the version
  matching each tree's `qa/`, and runs the class tests in it.
- **Overrides:** the yaml's `overrides: ceph: conf:` and `log-ignorelist` carry over to the vstart config and
  the result's log scan, so warnings the suite expects don't fail the test.
- **Results:** per test method for class tests, per script for workunits, plus the cluster logs through §6.
  `compare_with: base` works the same as for other kinds.
- **Typical use:** a fix to an MDS path plus the matching `tasks.cephfs.*` class, or an mgr module change plus
  `tasks.mgr.test_*`. Both are much closer to what upstream CI runs than unit tests alone, without a lab.

## 9. Guidance: prompts that teach, and improve

### 9.1 What hello gives

`cq hello --name "<name>"` prints, in this order:
1. who you are to the user (§4), and the live state: queue, your plans, anything waiting for you;
2. the **primer**: what cq does and doesn't do, the egress policy, and the three commands to start;
3. the **index of guides**, `cq guide <topic>`:
   - `plan`: how to write a test plan for a Ceph change (§9.2);
   - `ceph-areas`: which tests cover which source areas (rados, bluestore, cephfs, rbd, mgr, cephadm, rgw,
     crimson, krbd/kcephfs);
   - `debug`: how to investigate a failure with §6, step by step;
   - `pitfalls`: the host's and Ceph's traps (§9.3);
   - `reproduce`: reproducer-first: write the failing test, verify it fails on base, then fix;
   - `builds`, `kvm`, `packages`, `sequences`, `prompts` (how to improve these guides).
4. a short memory for the agent to save: the name, the host, `hello` first next time.

### 9.2 The plan guide (Ceph-specific)

The core prompt, distilled from v1's triage pushbacks:
- **Start from the question.** Name what would make you merge, and design the tests that would show it.
- **Map changed files to tests** using the `ceph-areas` table: `src/os/bluestore` → ceph_test_objectstore
  filters, a BlueFS/bluestore kill-fsck cluster; `src/osd` → standalone osd/, a librados API cluster with
  FastEC and replicated pools, io_sequence; `src/pybind/mgr` → tox and pytest with failure-set diffs against
  base; and so on.
- **Every failure needs a base answer.** Use `compare_with: base`, or a cross-check (base code with the new
  test, `expect: fail`) to show a new test catches the bug.
- **Reproducer first** for every claimed fix.
- **Count what ran:** check skips and their reasons, never accept 0-test passes, check required features or
  flags (`RBD_FEATURES`, pwl flavour) are actually on.
- **Choose disk over RAM** for anything with commit or crash races (RAM hid the BlueStore shutdown race);
  count every abort, not only the expected one.
- **Push back on yourself:** what would this plan miss? Untested commits get listed explicitly in the
  report (e.g. udev/rbdnamer, error-path-only fixes).

### 9.3 Pitfalls this host learned (seed content)

| pitfall | symptom | what to do |
|---|---|---|
| no git tags | version is a truncated sha; readable.sh and ok-to-upgrade.sh pass or fail by sha | site `version_tag`; `cq env` shows it |
| standalone ports are hard-coded | "unable to bind ... Address already in use" across jobs | cq locks ports; don't run scripts outside cq |
| running a standalone script directly | `EINVAL invalid command` from the host's old ceph bindings | use `kind: standalone`, which sets PYTHONPATH |
| tox from the wrong directory | relative-path failures (.pylintrc, tests_dashboards) | `kind: tox` runs from the tox.ini's directory |
| ctest under heavy parallelism | timing tests (BlueFS wal_v2) and smoke/readable fail | re-run alone (`--alone --times 5`) before blaming code |
| RAM filesystem | commit races vanish | `disk: true` |
| mgr modules need host Python packages | call_home_agent: zstandard, jwt | `cq pkg` (§11) |
| ceph-dencoder cores in readable.sh | hundreds of cores, normal | tagged in §6.4 |
| features compiled out | "PASS" with 0 pwl tests | flavours; 0-test guard |
| branch built on the wrong toolchain | hundreds of compile errors | tree selection in §7 |
| stale test expectations after a backport | the target branch has extra features, new key types | compare with upstream's later test commits |
| upstream bugs | the same failure on upstream main | build main too; `cq diff --code` |

### 9.4 Learning loop

- **Feedback:** `cq feedback <guide> [--section X] -` (Markdown). "This advice was wrong or missing because
  ...". It is stored with the plan and test it came from, as evidence.
- **Proposals:** `cq prompts propose <guide> -`, a unified diff against the current guide, with a rationale
  and linked feedback. cq validates that it applies, then stores it as a pending proposal.
- **Review service** (item 6): any agent, or one the user attaches for the purpose, runs `cq prompts review`
  to list pending proposals with their evidence. `cq prompts pr <id>` prepares a branch in the local clone of
  `aainscow/ceph-cq` with the change, and prints the exact `gh pr create` command.
  - **The agent opens the PR with its own gh credentials.** cqd itself never pushes, so the egress policy holds.
  - A human merges.
  - cqd picks up merged guide changes on its next `git pull` of its own repo (a site setting) and versions
    them. Every hello says which guide versions it served.
- **Guides are plain Markdown** in `prompts/` in the repo, so the PR diff is reviewable as text.

## 10. Optional tester agent

- An agent can attach with `--role tester`. It sees every plan's failures and can claim one:
  `cq claim <plan> <test>`. It then works through the same commands as any client: logs, diff, re-runs,
  `cq note`.
- It never blocks scheduling. A plan's owner sees the tester's notes in its thread and in `cq top`.
- v1's triage and pushback become an opt-in plan review: a plan can ask `review: tester`, and cq holds it
  until a tester approves or comments, with a timeout after which it runs anyway.

## 11. Packages and host services

- `cq pkg install dnf:<name> | pip:<name> [--why "..."]`: per your decision, any attaching agent may install
  freely when cq has sudo.
- Every install is logged with the name, the reason and the plan, and shown in `cq top` (a "host changes"
  panel). `cq pkg history` lists them.
- `cq pkg check` reports what Ceph's spec file and tox files want that's missing: python3-jwt, zstandard,
  jq, cram, pmdk...
- Other host services from v1, as commands:
  - `cq host limits`: aio-max-nr, ulimits, hugepages, with fixes (sudo);
  - `cq host disk`: free space against the floor, the biggest builds and logs by chat, and what `cq clean`
    could free now (§3a);
  - `cq host rig-setup`: after a reboot.
- cq applies runtime sysctls itself on start, from site config.

## 12. Migration and phases

Run v1 and v2 side by side on this host. Cut over when v2 has phases 1-3.

| phase | delivers |
|---|---|
| 1. Service core | cq-broker (root, socket, SO_PEERCRED, common queue, fair share, leases, systemd-run executors); `cq setup` (no owner; shared ccache); cleanup with log holds and build reference counts; cqd logic as unprivileged executors; SQLite; site.yaml; one-name identity; plans with tests, statuses, re-runs, history; 0-test guard; skips shown; `cq top` with plans and tests |
| 2. Debug services | logs index/cat/grep/summary/fetch; diff with base (test sets, lint lines); cores with attribution; keep-on-fail + exec + gdb; `cq env` |
| 3. Builds | trees x toolchains x worktrees; flavours (pwl first); toolchain guard; ccache; clean retry; sequences |
| 4. Guidance | hello primer; guides (plan, ceph-areas, debug, pitfalls, reproduce); feedback; proposals; review/PR service |
| 5. KVM and kernel | kernel builds; kvm commands; kclient and chaos kinds |
| 5a. Teuthology, local | teuthology-class via vstart_runner; workunit; teuthology-yaml translator for the supported task subset; `cq guide teuthology` |
| 6. Packages and host | pkg install/check/history; host limits/disk/rig-setup |
| 7. Portability | install script, sample site.yaml, a second host as proof |

v1's step types, workload scripts (work/b10/*.sh, fb/migrate-run.sh, e8/pwlc-kill.sh) and lessons (memory
files, TESTER.md) become v2 runners, workload library entries and guide content. Existing v1 jobs finish on v1.

## 13. Open points

- **Broker language:** Python is fine for the unprivileged parts. For the root broker, a small Python process
  with no third-party imports is auditable enough; Go or Rust would cost a build toolchain on each host.
- **Fair-share details:** whether a long KVM chaos run counts against a user's share by time or by resources
  held.
- **Free package installs and shared hosts:** fine on this host by your decision; for other sites the
  default should probably be an allowlist, with this host's site.yaml setting `packages: free`.
- **Teuthology limits:** §8a covers what runs on one host. `ceph-areas` should still say when a change needs a
  real lab run (the nvmeof beacon fix, cephadm upgrade paths), so the report lists it as untested here.
