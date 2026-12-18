"""Site configuration (site.yaml) and paths.

Lookup order for the site file: $CQ_SITE, /etc/cq/site.yaml. Every key has a default, so a minimal site.yaml
only names the root and the trees.
"""
import os
import yaml

DEFAULTS = {
    "root": "/var/lib/cq",            # state, runs, builds, ccache (when cq creates it)
    "socket": None,                   # default: <root>/broker.sock
    "group": "cq",                    # shared group for ccache, base builds (root mode only)
    "max_steps": 4,                   # steps running at once, all users together
    "max_builds": 1,                  # builds running at once
    "max_clusters": 3,                # vstart clusters running at once
    "cluster_ram_dir": "/dev/shm/cq", # vstart clusters (fast; hides commit races: use disk: true for those)
    "cluster_disk_dir": None,         # disk: true clusters; default: <root>/clusters
    "max_build_jobs": 32,             # ninja -j for a build
    "min_free_gb": 15,                # automatic cleanup below this
    "floor_keep_failed_h": 24,        # ...which never takes failure logs this young, nor any log of an active plan
    "floor_grace_h": 1,               # ...nor any log of a plan in the first hour after it ends
    "build_estimate_gb": 15,          # what a build of a tree cq has not built yet may write (a build starts only if
                                      # the disk stays above the floor after it; known trees use their last size)
    "disk_path": None,                # filesystem to watch; default: root
    "hold_max_days": 14,              # longest log/build hold
    "port_base": 20000,               # per-attempt port blocks: [port_base, port_base + port_blocks*port_block)
    "port_block": 100,
    "port_blocks": 50,
    "upgrade_source": None,           # where the broker gets new versions (a git URL or a root/sudo-owned repo)
    "upgrade_ref": "main",
    "upgrade_check_minutes": 30,      # check the source this often; never a downgrade
    "wake": {"enabled": False},       # nudge chats with unread messages: {enabled, model, after_s, interval_s}
    "prompts_dir": None,              # the guides cq serves; default: the install's prompts/
    "local_prompts": None,            # this host's additions: <dir>/primer.md, guide-<topic>.md are appended to
                                      # that guide under "On this host" (site-specific trees, policy, pitfalls)
    "kvm": None,                      # the KVM rig: {harness, setup, harness_base}; kind: kvm (root, sudo users only)
    "known_failures": [],             # [{test: <regex>, why: <reason>, tree: <optional>}]: failed -> known-fail
    "peer_review_hours": 2,           # a peer review that isn't answered in this long lets the plan run
    "intake_repos": [],               # shared bare repos: anyone pushes cq-in/<user>/...; cq fetches upstream
    "tools_venv": None,               # tox, pytest, cram for every user; default: <root>/tools/venv
    "noisy_cores": ["ceph-dencoder"],  # recorded, but don't fail a test (readable.sh makes hundreds by design)
    "shares": {},                     # uid or user name -> fair-share weight (default 1)
    "packages": "free",               # free | allowlist | ask (phase 6)
    "egress": "allowed",              # allowed | host-only (artifacts may not be fetched off the host)
    "ccache_dir": None,               # use this ccache; default: detect, else <root>/ccache/<toolchain>
    "ccache_max_size": "200G",
    "trees": {},                      # name -> {repo, toolchain, cmake_args, env_script, build_dir?}
}

TREE_DEFAULTS = {
    "repo": None,                     # git repo holding the refs
    "toolchain": "system",            # label used for the shared ccache
    "env_script": None,               # sourced before cmake/ninja (e.g. /opt/rh/gcc-toolset-13/enable)
    "cmake_args": [],
    "targets": ["all", "tests"],
    "submodules": True,
    "external_build": None,           # an existing configured build dir: cq builds/tests there (no worktrees)
}


class Site:
    def __init__(self, path=None):
        self.path = path or os.environ.get("CQ_SITE") or "/etc/cq/site.yaml"
        data = {}
        if True:
            try:
                with open(self.path) as f:
                    data = yaml.safe_load(f) or {}
            except FileNotFoundError:
                pass                    # no site file: defaults (a fresh host, before cq setup)
            except PermissionError:
                # an unreadable site file must not silently become "no site file" (wrong socket, wrong root)
                raise SystemExit(f"cq: {self.path} exists but is not readable by you; it must be world-readable "
                                 "(sudo chmod 644, and 755 on its directory)")
        self.c = dict(DEFAULTS)
        self.c.update(data)
        self.root = os.path.abspath(self.c["root"])
        self.socket = self.c["socket"] or os.path.join(self.root, "broker.sock")
        self.db = os.path.join(self.root, "cq.db")
        self.disk_path = self.c["disk_path"] or self.root
        self.cluster_disk_dir = self.c["cluster_disk_dir"] or os.path.join(self.root, "clusters")
        self.trees = {}
        for name, t in (self.c.get("trees") or {}).items():
            tt = dict(TREE_DEFAULTS)
            tt.update(t or {})
            self.trees[name] = tt

    def __getitem__(self, k):
        return self.c[k]

    def get(self, k, d=None):
        return self.c.get(k, d)

    # directory layout under root
    def user_dir(self, uid):
        return os.path.join(self.root, "users", str(uid))

    def runs_dir(self, uid):
        return os.path.join(self.user_dir(uid), "runs")

    def builds_dir(self, uid):
        return os.path.join(self.user_dir(uid), "builds")

    def shared_builds_dir(self):
        return os.path.join(self.root, "shared", "builds")

    def ccache_dir(self, toolchain):
        if self.c.get("ccache_dir"):
            return self.c["ccache_dir"]
        return os.path.join(self.root, "ccache", toolchain)
