# Pitfalls: Ceph's, and this host's

Each of these cost real time once. Check them before you call something a regression.

| symptom | cause | what to do |
|---|---|---|
| `readable.sh` fails with hundreds of "failed to decode"; passes on another build of the same code | the version string: with no git tags on this host, a build's version is its commit hash minus one character, and readable.sh gates archives with `sort -V` on it. A hash starting with a digit reads as an ancient version. | `cq env <plan> <build>` shows the version. Compare builds whose hashes start alike, or call it environment. |
| `misc/ok-to-upgrade.sh` fails with "Invalid Ceph version (short) format" | the same version string | environment, not code |
| a standalone script fails with "unable to bind ... Address already in use" | another script with the same hard-coded port ran at the same time | cq runs each standalone script in its own network namespace (only loopback), so copies never share ports. If it still happens, the script itself started two daemons on one port. |
| `ceph` says "invalid command" for a command that exists | the CLI loaded the host's installed Python bindings instead of the build's | run through cq's kinds; in `shell`, cq already puts the build's Python first |
| tox fails on relative paths (.pylintrc, tests_dashboards, mypy-constrains.txt) | tox ran from the wrong directory, or with a partial tree | `kind: tox`, `dir:` = the directory holding tox.ini; cq archives the whole commit |
| smoke.sh, readable.sh, safe-to-destroy.sh, unittest_bluefs's timing test fail in a big ctest | load: ctest at high parallelism on a busy host | `rerun --alone --times 5`. Flaky on base too means not yours. |
| the BlueStore race you're chasing never reproduces | the cluster is in RAM | `disk: true` |
| a "PASS" with 0 tests | a filter matched nothing, or the tests are compiled out | cq reports `error` for 0 tests ran |
| pwl/rwl/ssd cache tests "pass" in no time | the default build has WITH_RBD_RWL / WITH_RBD_SSD_CACHE off | the pwl flavour; `cq env` to check |
| `TestClone` encryption tests skip | `RBD_FEATURES` unset: "requires new format" | `env: {RBD_FEATURES: '61'}` |
| mgr check fails on a module Traceback: `No module named 'zstandard'` or `'jwt'` | call_home_agent needs host Python packages | `cq pkg install pip:zstandard pip:PyJWT` (or say environment) |
| mgr log ERROR "No orchestrator configured" | prometheus on a cluster without cephadm | harmless |
| `mon/mkfs.sh` auth_cephx_keyring times out | the test hard-codes an old aes key; new clusters accept only aes256k | test fix upstream a44c56da876 |
| `mon/misc.sh` TEST_mon_features counts features | each release adds persistent features (e.g. cephx_auth_aes256k) | the test must match the release's list |
| hundreds of `ceph-dencoder` cores during readable.sh | by design | cq records them as noisy, not failures |
| a core "from your test" belongs to someone else | a concurrent job, or manual work | cq attributes cores by the step's own systemd unit |
| upstream main code fails to compile with hundreds of errors | built with an old toolchain (e.g. GCC 11) | a tree with GCC 13 (`cq hello` lists them) |
| a pool migration test stops with EPERM "target pool would be identical" | migrating with nothing to change | `--yes-i-really-mean-it`, or change something (pg_num, profile) |
| ... then with EBUSY "pg_num is changing" | migrating during a PG merge | wait for `pg_num == pg_num_pending` |
| a backported test fails on the target branch but passes upstream | the backport missed a later upstream test commit (new features, key types) | search upstream for the test file's next commits |
