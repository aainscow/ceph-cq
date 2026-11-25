"""cq setup: make this host ready for cq, or check that it is. A cq instance has no owner: whoever runs setup
first installs it; later runs only check and repair.

- the root directory and the shared parts: shared/builds, ccache
- the shared ccache: the one site.yaml names (ccache_dir), else one per toolchain under <root>/ccache, usable
  by every user: world-writable directories and CCACHE_UMASK=000. (Group membership can't be relied on: most
  users of a host come from the directory service, not /etc/passwd.)
  cq never adopts or changes a system cache it did not create: /var/cache/ccache belongs to the ccache RPM,
  and /etc/profile.d/ccache.sh turns it on for every login shell the moment it is writable (2026-11-25).
- with --install-service (root): the cq-broker systemd unit
"""
import grp
import os
import pwd
import shutil
import subprocess
import sys

from .config import Site

UNIT = """[Unit]
Description=ceph-cq broker: the common Ceph test queue for every user of this host
After=network.target

[Service]
Type=simple
Environment=CQ_SITE={site}
Environment=PYTHONPATH={pkg}
ExecStart={python} -m cq.broker
KillMode=process
# graceful: running steps finish before the broker exits
TimeoutStopSec=6h
Restart=on-failure

[Install]
WantedBy=multi-user.target
"""


def say(ok, msg):
    print(f"  [{'ok' if ok else '!!'}] {msg}")


def setup(a):
    os.umask(0o022)
    site = Site()
    root = os.path.abspath(a.root or site.root)
    print(f"cq setup: site {site.path} ({'exists' if os.path.exists(site.path) else 'missing'}), root {root}")
    is_root = os.geteuid() == 0
    if not os.path.exists(site.path):
        if a.check:
            say(False, f"no site file at {site.path}")
        else:
            os.makedirs(os.path.dirname(site.path), exist_ok=True)
            with open(site.path, "w") as f:
                f.write(f"root: {root}\nmax_steps: 4\nmax_build_jobs: {max(4, (os.cpu_count() or 8) // 2)}\n"
                        "min_free_gb: 15\ntrees: {}\n# trees:\n#   main:\n#     repo: /path/to/ceph\n"
                        "#     toolchain: gcc13\n#     env_script: /opt/rh/gcc-toolset-13/enable\n"
                        "#     cmake_args: [-DCMAKE_BUILD_TYPE=Release, -DWITH_CCACHE=ON]\n")
            say(True, f"wrote {site.path}: add your trees")
            site = Site(site.path)
    for d in (root, os.path.join(root, "users"), os.path.join(root, "shared", "builds")):
        if not os.path.isdir(d):
            if a.check:
                say(False, f"missing {d}")
                continue
            os.makedirs(d, exist_ok=True)
        say(True, d)
    group = site["group"]
    gid = None
    try:
        gid = grp.getgrnam(group).gr_gid
    except KeyError:
        if is_root and a.install_service:
            subprocess.run(["groupadd", "--system", group], check=True)
            gid = grp.getgrnam(group).gr_gid
    say(gid is not None, f"group {group} (owns cq's shared directories; no members needed)")
    # ccache: the configured one, else one per toolchain under the root; never a system cache cq didn't create
    if site.get("ccache_dir"):
        dirs = [site["ccache_dir"]]
    else:
        dirs = sorted({site.ccache_dir(t["toolchain"]) for t in site.trees.values()})
    for d in dirs:
        if d.startswith("/var/cache/ccache"):
            say(False, f"ccache {d}: the ccache RPM's system cache; set ccache_dir to a directory cq owns")
            continue
        created = not os.path.isdir(d)
        if created and not a.check:
            os.makedirs(d, exist_ok=True)
            # sudo's umask (077) would leave the parents cq made unreachable: open them up to the cq root
            p = os.path.dirname(d)
            while p.startswith(root) and p != os.path.dirname(root):
                os.chmod(p, 0o755)
                p = os.path.dirname(p)
        if not os.path.isdir(d):
            say(False, f"missing ccache {d}")
            continue
        mine = created or os.path.exists(os.path.join(d, ".cq"))
        if mine and not a.check:
            open(os.path.join(d, ".cq"), "a").close()
            if gid is not None:
                try:
                    os.chown(d, -1, gid)
                except PermissionError:
                    pass
            os.chmod(d, 0o2777)          # every user may add to and read from it
            conf = os.path.join(d, "ccache.conf")
            if not os.path.exists(conf):
                with open(conf, "w") as f:
                    f.write(f"umask = 000\nmax_size = {site['ccache_max_size']}\n")
                os.chmod(conf, 0o644)
        say(True, f"ccache {d}" + ("" if mine else " (not created by cq: used, not modified)"))
    for t, tt in site.trees.items():
        src = tt.get("repo") or (os.path.dirname(tt["external_build"].rstrip("/")) if tt.get("external_build") else None)
        ok = bool(src) and os.path.isdir(src)
        say(ok, f"tree {t}: {src}" + ("" if ok else " (missing)"))
        if ok:
            tags = subprocess.run(["git", "-c", "safe.directory=*", "-C", src, "tag", "-l"], capture_output=True,
                                  text=True).stdout.split()
            if not tags:
                say(False, f"tree {t}: the repo has no git tags, so builds get a truncated sha as their version "
                           "(readable.sh and ok-to-upgrade.sh then pass or fail by sha)")
    if a.install_service:
        if not is_root:
            sys.exit("cq setup --install-service must run as root (sudo)")
        pkg = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        # the broker runs as root: its code must not be writable by anyone else, or any user who can edit it
        # gets root (2026-11-25: the first install ran from a user's checkout)
        for dp, dns, fns in os.walk(pkg):
            dns[:] = [d for d in dns if d not in (".git", "__pycache__")]
            for p in [dp] + [os.path.join(dp, f) for f in fns]:
                st = os.stat(p)
                if st.st_uid != 0 or st.st_mode & 0o022:
                    sys.exit(f"refusing to install: {p} is owned by uid {st.st_uid} or group/world-writable. "
                             "Install from a root-owned copy, e.g. sudo git clone <repo> /opt/ceph-cq")
        unit = UNIT.format(site=site.path, pkg=pkg, python=sys.executable)
        with open("/etc/systemd/system/cq-broker.service", "w") as f:
            f.write(unit)
        subprocess.run(["systemctl", "daemon-reload"], check=True)
        subprocess.run(["systemctl", "enable", "--now", "cq-broker"], check=True)
        say(True, "cq-broker.service installed and started")
    print("done" if not a.check else "checked")
