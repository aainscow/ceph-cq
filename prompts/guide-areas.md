# Which tests cover which part of Ceph

A starting map from changed paths to tests. Add what your change needs, and say what you couldn't test.

| changed | unit / gtest | standalone (qa/standalone) | cluster (vstart) | also |
|---|---|---|---|---|
| `src/osd`, `src/osd/ECBackend*`, `ECCommon*`, `ECTransaction*` | `unittest_ecbackend`, `unittest_peeringstate`, `unittest_osdmap`, `ceph_test_rados_api_*` (need a cluster) | `osd/*.sh`, `erasure-code/*.sh`, `scrub/*.sh` | librados API gtests on replicated + EC (FastEC and legacy) pools, `io_sequence` on EC, OSD kill -9 rounds on disk | crash counters, `ceph crash ls` |
| `src/osd/PeeringState*`, `PG*` | `unittest_peeringstate` | `osd/osd-*.sh`, `osd-backfill/*.sh`, `osd/repeer-*` | kill -9 / restart rounds during I/O, pg_num changes | count every abort |
| `src/mon` | `unittest_mon_*`, `unittest_osdmap` | `mon/*.sh` (all of them: mon changes are broad) | cluster with 3 mons, leader failover (`ceph mon fail`) | |
| `src/os/bluestore` | `ceph_test_objectstore` (filters: `*BlueStore*`, `*Deferred*`, `*BlueFS*`), `unittest_bluefs`, `unittest_bluestore_types` | `osd/osd-bluefs-volume-ops.sh` | kill -9 / `ceph-bluestore-tool fsck` / restart rounds, on **disk** | timing tests in unittest_bluefs are flaky under load |
| `src/msg` | `unittest_msgr`, `ceph_test_msgr` | `mon/mon-bind.sh` | cluster with restarts | |
| `src/auth`, `src/mon/AuthMonitor*` | `unittest_auth`, `test_auth` | `mon/mkfs.sh`, `mon/misc.sh` | cephx client auth in a cluster | keys: new clusters use aes256k |
| `src/mgr`, `src/pybind/mgr` | `unittest_mgr_*`; tox `src/pybind/mgr` (envs py3, flake8, mypy); pytest | `misc/ok-to-stop.sh`, `misc/ok-to-upgrade.sh` | mgr modules load (no Traceback in mgr log), prometheus scrape, balancer rounds | modules may need host Python packages (`cq pkg`) |
| `src/pybind/mgr/cephadm`, `src/cephadm`, `src/python-common` | tox `src/cephadm`, `src/python-common`, `src/pybind/mgr` | | | real deployments need teuthology: say so |
| `src/pybind/mgr/dashboard`, `monitoring/` | tox `src/pybind/mgr/dashboard` (py3), `monitoring/ceph-mixin` | | | frontend not built here |
| `src/librbd`, `src/tools/rbd*`, `src/pybind/rbd` | `unittest_librbd` (pwl tests need the pwl flavour), run-rbd-unit-tests | `rbd/*.sh` | `ceph_test_librbd`, pybind `test_rbd.py` with `RBD_FEATURES=61` | krbd, udev, rbdnamer: KVM |
| `src/mds`, `src/client`, `src/libcephfs*` | `unittest_mds_*`, `unittest_client`, `ceph_test_libcephfs` (cluster) | `mds/*.sh` | cluster with MDSs (`mdss: 3`), ceph-fuse workload, MDS failover; teuthology classes `tasks.cephfs.*` | kernel client: KVM |
| `src/common`, `src/include` | the unit tests of what includes them; `readable.sh` (encodings) | | | encoding changes: `ceph-dencoder`, corpus |
| `src/crimson` | needs the crimson flavour | | | |
| `qa/` only | run the changed scripts themselves; check they fail without the code fix | | | |
| `src/nvmeof`, `src/mon/NVMeofGw*` | `test_nvmeof_mon_encoding` | | `ceph nvme-gw` commands on a cluster | gateways with beacons: teuthology |

**Base for comparison:**
- a backport: the branch it targets, at the commit the branch starts from;
- an upstream PR: main at the PR's merge base.

Upstream main needs a recent compiler (GCC 13): build it on a tree whose toolchain is new enough. A downstream
tree may use an older one. `cq hello` lists this host's trees and their toolchains.
