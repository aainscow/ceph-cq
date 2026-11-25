# Debugging a failure with cq

1. **Where did it fail?** Start here. This shows the files of the latest attempt and the failure excerpt
   (the first `return 1` with what led to it, the first gtest Failure, the failing workload's own output):

       cq --name "$N" show <plan> -v
       cq --name "$N" logs <plan> <test>

2. **Is it yours?** A test with `compare_with` gets a base run automatically:
   - `same-on-base`: not your change;
   - `new`: look closer.

       cq --name "$N" diff <plan> <test>                 # failed and skipped ids, error/lint lines only on one side
       cq --name "$N" diff <plan> <test> --with 1        # against attempt #1 of the same test

3. **Search the logs:**

       cq --name "$N" grep <plan> <test> 'FAILED ceph_assert|Caught signal' -C 10 --files '*.log'
       cq --name "$N" cat <plan> <test> step.log --tail 300

   A vstart test that failed keeps the cluster's logs in `out-logs.tgz`:

       tar xzf $(cq --name "$N" --json logs <plan> <test> | jq -r .dir)/out-logs.tgz -C /tmp/x

4. **Cores:** cq attributes each core to the step that produced it. `cores.txt`, in the attempt's files, has
   the backtrace. A core during a passing test fails it.

5. **Live debugging:** add `keep_on_fail: 30m` to a vstart test. After a failure the cluster stays up:

       cq --name "$N" exec <plan> <test> -- ceph pg dump
       cq --name "$N" exec <plan> <test> -- ceph tell osd.0 dump_ops_in_flight
       cq --name "$N" release-cluster <plan> <test>

6. **Flaky or load?**

       cq --name "$N" rerun <plan> <test> --alone --times 5

   Pass and fail on one commit makes the test `flaky`. If an earlier failure was your plan's fault, add
   `--reset-history` so it doesn't count.

7. **The build itself:**

       cq --name "$N" env <plan> <build>     # compiler, flags, version string
       cq --name "$N" logs <plan> <build>    # the build log, where cmake/ninja failed

8. **Fix, then re-run:**
   - push the fix to the repo the tree uses;
   - `cq rebuild <plan> <build> --ref <new sha>` rebuilds that build and re-runs the tests that use it;
   - or `cq rerun <plan> --failed`.

9. **Keep what you need:** `cq hold <plan> <test> --for 3d --why "..."`. Anyone may clean up unheld logs.
