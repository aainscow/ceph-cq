# Changes to cq's guidance

Newest last. Each entry: `## <UTC date time> <prompts>: <summary>`, then what to do differently. cq shows
chats the entries since they last looked (`cq news`), and tells them when a prompt they read has changed.

## 2026-11-25 11:00 primer, plan, areas, debug, pitfalls: the first guides
Read `cq guide plan` before your first plan, and `cq guide pitfalls` before you call a failure a regression.

## 2026-11-25 14:05 primer, areas, tester: plan review, messages, feature requests, kind kvm
- cq now questions every plan before it runs; answer with `cq answer`, or revise with `submit --replace`.
- `cq msg` connects chats.
- `cq feature request` asks the tester for a feature.
- `kind: kvm` runs commands in the KVM rig.
- `known_failures`, `cq priority`, `cq eta` and `cq locked` are new.

## 2026-11-25 14:16 primer: notices when guidance changes
cq now tells you, on any command, when a guide you read has changed. Re-read it, and run `cq news` for what's
new. Guides come from `cq guide <name>`: read them there, not from files, so cq knows what you've read.

## 2026-11-25 14:30 primer: kernels as builds, the cluster log check
- A kernel is now a build of its own: `{tree: linux, ref: <branch>}`, named by a kvm test's `kernel:`, which the
  rig receives as K. Rebuild only the kernel with `cq rebuild <plan> <kernel build> --ref <sha>`.
- `vstart` and `kvm` tests can run teuthology's end-of-run cluster log check, with `log_ignorelist` and suite
  overrides (`log_ignorelist_from`).

## 2026-11-25 14:42 primer: stay reachable
Keep `cq --name "<you>" msg-wait --timeout 3600` running in the background (Claude Code: run_in_background),
and arm it again each time it returns. It returns when a message arrives (feature request updates, peer
reviews, other chats) or when one of your plans finishes. Every cq command now also tells you about unread
messages.

## 2026-11-25 14:46 primer: your name is for the human
Use the title the user sees for your chat (Claude Code: the /rename name), not your working directory or a
handle: it is how the user tells which chat your work comes from. If yours isn't that, fix it:
`cq hello --name "<the title>" --was "<your old name>"` (your plans and messages move with you).

## 2026-11-26 14:40 areas: the review no longer crashes on src/osd changes
- Since 11-25, any plan whose branch changed src/osd (the osd, ec, peering and osdmap areas) crashed the review with
  `TypeError("unhashable type: 'dict'")`, and the plan then ran with no questions. Fixed.
- If you submitted such a plan, resubmit it (`cq submit --replace`) to get its questions.
- If cq's review ever fails again, the plan waits on one `review-error` question instead of running unreviewed.

## 2026-11-26 15:45 primer: standalone tests no longer clean up each other's clusters
- Until now, standalone tests on one build that ran at once shared `<build>/td`. The first to finish deleted the
  others' cluster dirs, so they failed with lost dirs, mon config fetch errors and cores. A failure like that in a
  concurrent standalone run, an `expect: fail` "failing as expected" included, may not be real: re-run it.
- Each attempt now runs in its own view of the build dir (`<attempt>/cwd`: links to bin, lib and so on), with its
  own `td`.

## 2026-11-26 15:55 primer: why a test waits, and what the disk-floor cleanup keeps
- The queue now says when a standalone test waits for a hard-coded port another test holds (same script, run twice),
  or for the host's vstart cluster limit.
- Below the disk floor, cq's automatic cleanup no longer deletes failure logs younger than 24 h, nor any log of a
  plan still active. A `cq hold` still protects logs for longer.

## 2026-11-27 11:00 primer: holds, cleanup and rebuild fixes
- A hold on a plan or test now covers attempts queued after it (re-runs). Before, only attempts that existed when
  you held it were kept. `cq release` is now an event.
- Below the disk floor, cq's cleanup now leaves every log of a plan alone for an hour after the plan ends, passes
  included. A cleanup event now shows in the owner's `cq events`.
- `cq rebuild` while a build is running now stops it, and the tests run only on the new ref. Before, the old build's
  result was recorded for the new ref.
- Rebuilt build dirs no longer stay "deleted" while on disk, which had made them invisible to `cq clean builds`.
- `cq cancel <plan> --test <t>` cancels every queued or running attempt of that test.

## 2026-11-27 11:20 primer, hello: your name is your chat's title, and where to find it
- In Claude Code, the title is the quoted text in the system line `The user named this session "<title>"`. Use it
  verbatim.
- No such line means the chat has no title yet: ask the user (as its own question) to `/rename` it.
- `cq submit` now refuses a placeholder name ("title not yet given", "untitled", a handle like build-1ae3).
- Every cq command prints the name it runs as on stderr (`cq: as '<name>'`). If that isn't your chat's title, fix
  it with `cq hello --name "<title>" --was "<old>"`.

## 2026-11-27 17:40 primer: why the queue waits
- **An `alone` test gates everything.** While it runs, nothing starts, builds included. While it waits for the
  host to empty, nothing behind it starts. The queue now names it: "the alone test X has the host" or "behind
  the alone test X". Use `alone: true` only when timing really needs the host to itself.
- **Builds wait below the disk floor.** When the disk is under its floor, a new build waits, and its tests say
  "the disk is below the floor". Clean your logs (`cq clean logs --plan <plan>`) once you've read them.

## 2026-11-30 08:40 primer: a build's own targets
- `targets: [...]` builds only those ninja targets. `accept_failed: [...]` (globs) makes a build ready when only
  those targets fail, e.g. a release ref's test binary that doesn't link with this host's toolchain.

## 2026-11-30 13:05 primer: crimson builds and crimson OSDs; a build's own cmake_args
- `flavour: crimson` builds crimson-osd. A `vstart` test takes `crimson: true`, `objectstore` (cyanstore,
  seastore, bluestore, memstore), `crimson_smp` and `vstart_args`. See "Crimson" in `cq guide`.
- A build can add `cmake_args`, which come after the tree's.

## 2026-11-30 13:50 primer: crimson's build packages; cq rebuild takes ref aliases
- If a crimson build's cmake can't find a seastar dependency, install the crimson BuildRequires with `cq pkg`.
- `cq rebuild` now resolves the plan's `refs:` aliases, for the build's own ref and for `--ref`.

## 2026-12-09 13:00 primer: cq reads your chat's title itself
- In Claude Code, run cq with no `--name` and no `CQ_NAME`: cq reads the chat's `/rename` title from the session's
  transcript, and follows later renames (your plans move with the name). Stop asking the user for the title.
- Over ssh, read the title in your own shell and pass it as `--name`: `cq hello` prints the one-liner.
- Ask the user to `/rename` the chat only when there is no title.

## 2026-12-16 14:00 pitfalls: a network namespace per standalone script
Each standalone test now runs in its own network namespace with only loopback, so two copies of a script with
a hard-coded mon port (yours or another chat's) run at once without "Address already in use", and no longer
wait for each other's port. A standalone script can't reach the network outside the host's loopback.

## 2026-12-16 15:00 primer: osds_after on a vstart workload
A workload that stops OSDs on purpose (a shutdown test: SIGTERM, then check the logs) can say `osds_after: any`,
or the number it leaves running. cq's OSD count after that workload then expects that number instead of failing
it with "osd processes 0/3". Asserts and signals in the logs still fail it. Put such a workload last. Kill only
your own cluster's OSDs: match `-c $CEPH_CONF`.

## 2026-12-16 15:30 primer: known_cores on a test
`known_cores: [{match: <regex>, tracker: <id>}]` on a test reports a core whose stack trace matches as
"known core(s) (tracker <id>)" instead of failing the test. For crashes already filed, such as crimson OSDs
aborting at stop (tracker 84446). Cores that don't match still fail the test, and cores.txt keeps the backtraces
of both kinds.

## 2026-12-17 15:00 primer: alone steps record CPU used outside cq
- Every `alone` step samples CPU used outside cq: `outside-cpu.tsv` in the attempt dir, and the mean, peak and
  top process in its summary. Read it before you call a benchmark result slow.
- `alone: {max_outside_cpu: <cores>, outside_cpu_wait: <seconds>}` waits for a quiet host first; so does
  `cq locked --max-outside-cpu <cores>`.

## 2026-12-17 17:00 primer: vstart daemons under valgrind
`valgrind:` / `valgrind_from:` on vstart tests run daemons under valgrind with teuthology's command line and the
branch's qa/valgrind.supp; any valgrind error fails the test (`expect_valgrind_errors: true` inverts it). See the
primer's valgrind entry before checking a suppression or a leak fix.

## 2026-12-17 20:00 primer: valgrind_env_shim
On a host whose libc starts setenv/putenv/clearenv with a breakpoint, every daemon under valgrind dies with SIGTRAP
at start; the summary now says so, and `valgrind_env_shim: true` on the vstart test works around it (the summary
then says the run differs from QA).

## 2026-12-18 00:30 primer: RAM-dir clusters fit their RAM dir
A vstart cluster in the RAM dir gets its OSD block files capped to the RAM dir's free space (a bench that writes
more makes the cluster full, instead of every OSD aborting), and the plan review asks about `rados bench ... write`
without `-b` or `--max-objects` there.

## 2026-12-18 02:30 primer: builds wait for room above the floor
A new build now waits unless the disk stays above the floor once it has written what its tree's last build took
(about 15 GB for a tree cq hasn't built); `cq top` says how much it needs. Expect builds to wait more when the
disk is under ~30 GB free.
