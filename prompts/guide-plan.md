# How to write a Ceph test plan

A plan answers a question. Write the question first, then choose tests that would change your answer.

## 1. Start from the question

- **Bad goal:** "run the tests". **Good goal:** "is this backport safe to merge into the release branch?", or "does the fix
  stop the shutdown assert, and does nothing else regress?"
- **Write down the acceptance:** what result lets you merge, and what result means "not yet".

## 2. Map what changed to tests

```bash
git diff --stat <base>..<branch>
git log --oneline <base>..<branch>
```

Then use `cq guide areas`: for each changed directory, the tests that exercise it. Cover **every commit**. If
something can't be tested here (udev rules, kernel paths without KVM, multi-node behaviour), say so in your
report; don't let a green plan imply it was tested.

## 3. Every failure needs a base answer

- **Give every test that might fail `compare_with: base`.** cq then runs the same test on base when it fails,
  and reports `same-on-base` (not yours) or `new`.
- **Build base at the branch's merge base**, or at the release it targets, not at whatever is lying around.
- **Large Python suites (tox, pytest):** compare failure sets, not counts: `cq diff <plan> <test>`. The same
  number of failures can hide one fixed and one new.

## 4. A fix needs a reproducer, and the reproducer must fail without the fix

```yaml
repro: {kind: standalone, build: base, script_from: branch, script: osd/my-new-test.sh, expect: fail}
```

- **The check:** a new test that passes on base code proves nothing. `expect: fail` on base, with
  `script_from` your branch, shows it catches the bug.
- **Prefer** a unit test (gtest) over a standalone script, and a standalone script over a cluster workload:
  the smallest test that fails is the best evidence.

## 5. Count what ran

- **0 tests ran** is an `error` in cq, not a pass. A filter typo or a compiled-out test does this.
- **Read the skips:** `counts.skipped_names` and `skip_reasons`. A skipped test is not a passed test:
  `RBD_FEATURES` unset, a missing feature, `requires new format`.
- **Check the build has what you test:**
  - `cq env <plan> <build>` shows the cmake flags.
  - pwl (`WITH_RBD_RWL`, `WITH_RBD_SSD_CACHE`), crimson and ASAN are off in default builds. Use a flavour, or
    say it's untested.

## 6. Make races reachable

- **Use disk for commit or crash races:** `vstart` with `disk: true`. A RAM filesystem hides them: the
  BlueStore shutdown race never reproduced in RAM.
- **Count every abort,** not only the one you're after: a fix can trade one crash for another.
- **Timing tests and smoke tests fail under load.** Before blaming the code, re-run alone:
  `cq rerun <plan> <test> --alone --times 5`.

## 7. Order the work when it helps (sequences)

```yaml
sequence:
  - run: [unit, objstore]                       # cheap first
  - when: {passed: [unit]}
    run: [cluster-kill-fsck, sa-osd]            # expensive, only if the cheap ones pass
```

## 8. Push back on yourself

Before you submit, ask what this plan would miss. Common gaps:
- the error path of a fix;
- the upgrade or old-client path (a feature bit, `require_min_compat_client`);
- EC pools when you only tested replicated, or FastEC when you only tested legacy EC;
- the read path when you only wrote;
- mixed versions.

## 9. Report like a tester

For each failure, say one of:
- **regression** from the change;
- **branch-only difference** (an adaptation the backport needed);
- **pre-existing** (same on base);
- **upstream bug** (same on upstream main);
- **environment** (this host).

Give the evidence: the base verdict, the failing assertion, the reproducer.
