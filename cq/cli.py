"""cq: the client. Talks to cq-broker over its Unix socket; reads logs directly, with the caller's permissions."""
import argparse
import glob
import json
import os
import re
import socket
import subprocess
import sys
import time

import yaml

from .config import Site

HERE = os.path.dirname(os.path.abspath(__file__))
PROMPTS = os.path.join(os.path.dirname(HERE), "prompts")


def call(site, op, **kw):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.connect(site.socket)
    except OSError as e:
        die(f"cannot reach cq-broker at {site.socket}: {e}. Is it running? (cq setup; systemctl status cq-broker)")
    kw["op"] = op
    s.sendall((json.dumps(kw) + "\n").encode())
    data = b""
    while not data.endswith(b"\n"):
        chunk = s.recv(1 << 16)
        if not chunk:
            break
        data += chunk
    rep = json.loads(data or b'{"ok": false, "error": "no reply"}')
    if not rep.get("ok"):
        die(rep.get("error", "error"))
    return rep


def die(msg, code=2):
    print(f"cq: {msg}", file=sys.stderr)
    sys.exit(code)


def out(a, obj, text=None):
    if a.json or text is None:
        print(json.dumps(obj, indent=1, default=str))
    else:
        print(text)


def name_of(a):
    n = a.name or os.environ.get("CQ_NAME")
    if not n:
        die('say who you are: --name "<your chat\'s name>" (or CQ_NAME); run cq hello first')
    return n


def read_spec(path):
    text = sys.stdin.read() if path == "-" else open(path).read()
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError as e:
        die(f"plan is not valid YAML/JSON: {e}")


# ---------------------------------------------------------------- commands
def cmd_hello(site, a):
    r = call(site, "hello", name=a.name, was=a.was)
    if a.json:
        return out(a, r)
    c = r["client"]
    primer = open(os.path.join(PROMPTS, "primer.md")).read() if os.path.exists(os.path.join(PROMPTS, "primer.md")) else ""
    print(f"You are {c['name']!r} (user {c['user']}). That is the name the user sees next to your work in "
          f"`cq top`. If your chat is renamed, run: cq hello --name \"<new name>\" --was \"{c['name']}\"\n")
    print(f"Mode: {r['mode']}. Trees: " + ", ".join(f"{k} ({v['toolchain']}{', external' if v['external'] else ''})"
                                                   for k, v in r["site"]["trees"].items()))
    print(f"Egress: {r['site']['egress']}. Packages: {r['site']['packages']}. Log holds: up to "
          f"{r['site']['hold_max_days']} days.\n")
    if r["plans"]:
        print("Your plans:")
        for p in r["plans"]:
            print(f"  {p['name']} [{p['state']}] " + " ".join(f"{k}:{v}" for k, v in sorted(p["tests"].items())))
        print()
    intake = site.get("intake_repos") or []
    push = ""
    if intake:
        host = socket.gethostname()
        push = (f"\n## Getting your code here\n\nPush to the shared repo, into your own namespace (cq-in/{c['user']}/...):\n\n"
                f"    git push --receive-pack='git -c safe.directory={intake[0]} receive-pack' \\\n"
                f"        ssh://{host}{intake[0]} <branch>:refs/heads/cq-in/{c['user']}/<topic>\n\n"
                f"Then use `ref: cq-in/{c['user']}/<topic>` in a build. Upstream is there already: `upstream/main`, "
                "`upstream/<branch>`, and the release tags. (The --receive-pack part is needed because the repo is "
                "shared: git refuses repos owned by someone else otherwise.)\n")
    print(primer.replace("<NAME>", c["name"]) + push)
    try:
        ver = subprocess.run(["git", "-c", "safe.directory=*", "-C", os.path.dirname(HERE), "log", "-1",
                              "--format=%h %cd", "--date=short"], capture_output=True, text=True).stdout.strip()
    except OSError:
        ver = ""
    print(f"\n(cq {ver or 'version unknown'}; run hello again before each session: the guides change.)\n"
          f"Remember: you are {c['name']!r} on this host's cq; start with `cq hello --name \"{c['name']}\"`.")


def cmd_submit(site, a):
    spec = read_spec(a.file)
    r = call(site, "submit", name=name_of(a), spec=spec, priority=a.priority)
    p = r["plan"]
    out(a, r, f"plan {p['name']}: {len(p['builds'])} builds, {len(p['tests'])} tests queued\n"
              + "\n".join(f"  {t['name']} ({t['kind']} on {t['build']})" for t in p["tests"]))


def cmd_plans(site, a):
    r = call(site, "plans", name=name_of(a))
    out(a, r, "\n".join(f"{p['name']:<28} {p['state']:<9} " + " ".join(f"{k}:{v}" for k, v in sorted(p["tests"].items()))
                        for p in r["plans"]) or "(no plans)")


def cmd_show(site, a):
    r = call(site, "plan", name=name_of(a), plan=a.plan)
    if a.json:
        return out(a, r)
    p = r["plan"]
    lines = [f"plan {p['name']} [{p['state']}]" + (f": {p['goal']}" if p["goal"] else "")]
    for b in p["builds"]:
        lines.append(f"  build {b['name']:<12} {b['status']:<9} {b['tree']} {b['sha'][:11]} {b['summary'] or ''}"[:160])
    for t in p["tests"]:
        last = t["attempts"][-1] if t["attempts"] else {}
        hist = "".join({"passed": "+", "failed": "x", "error": "E", "timeout": "T", "running": ">", "queued": ".",
                        "cancelled": "c", "blocked": "B", "skipped": "s"}.get(x["status"], "?") for x in t["attempts"])
        v = f"  ({t['verdict']})" if t["verdict"] else ""
        exp = " [expect fail]" if t["expect"] == "fail" else ""
        ind = "      " if t["base_of"] else "  "
        lines.append(f"{ind}{t['status']:<9} {t['name']:<40} {hist:<6} {last.get('summary') or ''}{exp}{v}"[:200])
        if a.verbose and last.get("failure"):
            lines += ["      | " + l for l in last["failure"].splitlines()[-25:]]
    print("\n".join(lines))


def cmd_rerun(site, a):
    r = call(site, "rerun", name=name_of(a), plan=a.plan, tests=a.tests, failed=a.failed, times=a.times,
             alone=a.alone, build=a.build, reset_history=a.reset_history)
    out(a, r, "queued: " + ", ".join(f"{q['test']} #{q['attempt']}" for q in r["queued"]))


def cmd_rebuild(site, a):
    r = call(site, "rebuild", name=name_of(a), plan=a.plan, build=a.build, ref=a.ref, no_rerun=a.no_rerun)
    out(a, r, f"build {a.build} -> {r['sha'][:11]}; {r['requeued']} tests queued again")


def cmd_cancel(site, a):
    r = call(site, "cancel", name=name_of(a), plan=a.plan, test=a.test)
    out(a, r, f"cancelled {r['cancelled']} attempts")


def attempt_dir(site, a):
    r = call(site, "attempt", name=name_of(a), plan=a.plan, test=a.test, attempt=a.attempt)
    if "dir" in r and "attempt" not in r:
        return r["dir"], r
    at = r["attempt"]
    if not at or not at.get("dir"):
        die(f"{a.test}: no attempt has run yet")
    if at.get("logs_deleted"):
        die(f"{a.test} #{at['n']}: logs were deleted by a cleanup; the summary is kept: {at['summary']}\n"
            f"failure excerpt:\n{at['failure'] or '(none)'}")
    return at["dir"], r


def cmd_logs(site, a):
    d, r = attempt_dir(site, a)
    if not os.access(d, os.R_OK):
        die(f"{d}: not readable by you (another user's run?)")
    files = []
    for dp, _, fs in os.walk(d):
        for f in fs:
            p = os.path.join(dp, f)
            files.append((os.path.relpath(p, d), os.path.getsize(p)))
    if a.json:
        return out(a, {"dir": d, "files": files, **r})
    at = r.get("attempt") or {}
    print(f"{d}" + (f"  (attempt #{at.get('n')}: {at.get('status')} {at.get('summary') or ''})" if at else ""))
    for f, s in sorted(files):
        print(f"  {s:>12,}  {f}")
    if at.get("failure"):
        print("\nwhere it failed:\n" + "\n".join("  | " + l for l in at["failure"].splitlines()[-30:]))


def cmd_cat(site, a):
    d, _ = attempt_dir(site, a)
    p = os.path.realpath(os.path.join(d, a.file))
    if not p.startswith(os.path.realpath(d)):
        die("file must be inside the attempt directory")
    with open(p, errors="replace") as f:
        lines = f.readlines()
    if a.tail:
        lines = lines[-a.tail:]
    elif a.lines:
        s, _, e = a.lines.partition(":")
        lines = lines[int(s or 1) - 1:int(e) if e else None]
    sys.stdout.write("".join(lines))


def cmd_grep(site, a):
    d, _ = attempt_dir(site, a)
    cmd = ["grep", "-rnaE", "-m", str(a.max)]
    if a.context:
        cmd += ["-C", str(a.context)]
    if a.files:
        cmd += ["--include", a.files]
    cmd += [a.regex, "."]
    r = subprocess.run(cmd, cwd=d, capture_output=True, text=True, errors="replace")
    sys.stdout.write(r.stdout[: 2 << 20])


def cmd_diff(site, a):
    """This test against its base run (default) or another attempt: test ids that failed/skipped only on one
    side, and error/lint lines (line numbers stripped) only on one side."""
    p = call(site, "plan", name=name_of(a), plan=a.plan)["plan"]
    t = next((x for x in p["tests"] if x["name"] == a.test), None)
    if not t or not t["attempts"]:
        die(f"{a.test}: no attempts")
    A = t["attempts"][-1]
    if a.with_ and a.with_.isdigit():
        B = next((x for x in t["attempts"] if x["n"] == int(a.with_)), None)
        label = f"attempt #{a.with_}"
    else:
        bt = next((x for x in p["tests"] if x["base_of"] and x["name"].startswith(a.test + "@")), None)
        if not bt or not bt["attempts"]:
            die(f"{a.test} has no base run (compare_with), and no --with N")
        B, label = bt["attempts"][-1], bt["name"]
    if not B:
        die("nothing to compare with")
    print(f"A: {a.test} #{A['n']} {A['status']} on {(A.get('sha') or '')[:11]}: {A.get('summary')}")
    print(f"B: {label} #{B['n']} {B['status']} on {(B.get('sha') or '')[:11]}: {B.get('summary')}")
    for key in ("failed_names", "skipped_names"):
        sa, sb = set(A["counts"].get(key) or []), set(B["counts"].get(key) or [])
        if sa or sb:
            print(f"\n{key}: only in A {sorted(sa - sb) or '-'}; only in B {sorted(sb - sa) or '-'}; both {len(sa & sb)}")
    la, lb = error_lines(A), error_lines(B)
    if la or lb:
        oa, ob = sorted(la - lb), sorted(lb - la)
        print(f"\nerror/lint lines (line numbers stripped): A {len(la)}, B {len(lb)}, only in A {len(oa)}, only in B {len(ob)}")
        for l in oa[:a.max]:
            print(f"  A+ {l[:200]}")
        for l in ob[:a.max]:
            print(f"  B+ {l[:200]}")


ERR = re.compile(r"^(\S+\.(?:py|cc|h|c|sh|cpp)):\d+(?::\d+)?:\s*(.*\S)|(FAILED ceph_assert.*)|(error: .*)")


def error_lines(att):
    if not att.get("dir") or att.get("logs_deleted"):
        return set()
    out = set()
    for f in ("step.log",):
        try:
            with open(os.path.join(att["dir"], f), errors="replace") as fh:
                for l in fh:
                    m = ERR.search(l)
                    if m:
                        out.add(f"{m.group(1)}: {m.group(2)}" if m.group(1) else (m.group(3) or m.group(4)).strip())
        except OSError:
            pass
    return out


def cmd_env(site, a):
    p = call(site, "plan", name=name_of(a), plan=a.plan)["plan"]
    b = next((x for x in p["builds"] if x["name"] == a.build), None)
    if not b or not b.get("path"):
        die(f"no ready build {a.build!r}")
    bd = b["path"]
    src = os.path.dirname(bd.rstrip("/"))
    print(f"build {b['name']}: tree {b['tree']}, {b['sha'][:11]} ({b.get('ref')}), {bd}")
    try:
        cache = open(os.path.join(bd, "CMakeCache.txt"), errors="replace").read()
        for k in ("CMAKE_CXX_COMPILER", "CMAKE_BUILD_TYPE", "WITH_CCACHE", "ENABLE_GIT_VERSION", "WITH_RBD_RWL",
                  "WITH_RBD_SSD_CACHE", "WITH_CRIMSON", "WITH_ASAN", "WITH_RADOSGW", "WITH_MGR_DASHBOARD_FRONTEND"):
            m = re.search(rf"^{k}:\w+=(.*)$", cache, re.M)
            print(f"  {k:<28} {m.group(1) if m else '(unset)'}")
        m = None
        for f in glob.glob(os.path.join(bd, "CMakeFiles/*/CMakeCXXCompiler.cmake")):
            m = re.search(r'set\(CMAKE_CXX_COMPILER_VERSION "([^"]+)"', open(f).read()) or m
        print(f"  {'compiler version':<28} {m.group(1) if m else '?'}")
    except OSError as e:
        print(f"  (no CMakeCache: {e})")
    r = subprocess.run([os.path.join(bd, "bin/ceph-dencoder"), "version"], capture_output=True, text=True,
                       env=dict(os.environ, LD_LIBRARY_PATH=os.path.join(bd, "lib")))
    v = r.stdout.strip()
    print(f"  {'version string':<28} {v or '?'}" + ("   <- not a release version (no git tags?): version-gated tests "
                                                    "(readable.sh, ok-to-upgrade.sh) behave by sha" if v and not re.match(r"\d+\.\d+", v) else ""))


def cmd_exec(site, a):
    d, _ = attempt_dir(site, a)
    try:
        c = json.load(open(os.path.join(d, "cluster.json")))
    except OSError:
        die(f"{a.test}: no kept cluster (vstart with keep_on_fail, and only after a failure, until it is released)")
    from .executor import ceph_env
    env = dict(os.environ, **ceph_env(c["build_dir"], {"CEPH_CONF": c["conf"]}))
    cmd = a.cmd[1:] if a.cmd and a.cmd[0] == "--" else a.cmd
    sys.exit(subprocess.run(cmd, cwd=c["build_dir"], env=env).returncode)


def cmd_release_cluster(site, a):
    d, _ = attempt_dir(site, a)
    open(os.path.join(d, "release"), "w").close()
    print("released: the cluster stops within a few seconds")


def cmd_hold(site, a):
    days = parse_days(a.for_)
    r = call(site, "hold", name=name_of(a), plan=a.plan, target=a.target, attempt=a.attempt, what=a.what, days=days,
             why=a.why)
    out(a, r, f"held until {time.strftime('%Y-%m-%d %H:%M', time.gmtime(r['until']))} UTC")


def cmd_release(site, a):
    call(site, "release", name=name_of(a), plan=a.plan)
    print("released")


def cmd_clean(site, a):
    r = call(site, "clean", name=name_of(a), what=a.what, dry_run=a.dry_run, older_than_h=a.older_than,
             user=a.user, status=a.status, plan=a.plan, bigger_than_mb=a.bigger_than)
    lines = [f"{'would free' if r['dry_run'] else 'freed'} {r['freed'] / 2**30:.1f} GB in {len(r['items'])} items"]
    lines += [f"  {i['bytes'] / 2**20:>9.0f} MB  {i['what']:<5} {i['owner']:<30} {i['path']}" for i in r["items"][:50]]
    out(a, r, "\n".join(lines))


def cmd_top(site, a):
    while True:
        r = call(site, "top", name=a.name or os.environ.get("CQ_NAME"), all=a.all)
        if a.once:
            print(r["text"])
            return
        sys.stdout.write("\x1b[H\x1b[2J" + r["text"] + "\n")
        sys.stdout.flush()
        time.sleep(a.interval)


def cmd_wait(site, a):
    since = time.time() - 1
    end = time.time() + a.timeout
    while time.time() < end:
        r = call(site, "plan", name=name_of(a), plan=a.plan)
        p = r["plan"]
        if p["state"] in ("done", "cancelled"):
            cmd_show(site, argparse.Namespace(**{**vars(a), "verbose": False}))
            return
        time.sleep(10)
    die(f"still running after {a.timeout} s", code=3)


def cmd_events(site, a):
    r = call(site, "events", name=name_of(a), since=a.since)
    out(a, r, "\n".join(f"{time.strftime('%m-%d %H:%M:%S', time.gmtime(e['ts']))} {e['kind']:<9} {e['text']}"
                        for e in r["events"]))


def cmd_pkg(site, a):
    if a.action == "history":
        r = call(site, "pkg_history", name=name_of(a))
        return out(a, r, "\n".join(f"{time.strftime('%m-%d %H:%M', time.gmtime(e['ts']))} {e['text']}"
                                    for e in r["events"]) or "(no installs)")
    r = call(site, "pkg", name=name_of(a), packages=a.packages, why=a.why)
    out(a, r, f"installing {', '.join(r['started'])} in the background; the result shows in `cq events` and "
              "`cq pkg history`")


def cmd_guide(site, a):
    topics = sorted(f[6:-3] for f in os.listdir(PROMPTS) if f.startswith("guide-") and f.endswith(".md"))
    if not a.topic:
        print("guides: " + ", ".join(topics) + "\n  cq guide <topic>")
        return
    if a.topic not in topics:
        die(f"no guide {a.topic!r}; there are: {', '.join(topics)}")
    print(open(os.path.join(PROMPTS, f"guide-{a.topic}.md")).read())


def cmd_setup(site, a):
    from .setup import setup
    setup(a)


def parse_days(s):
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([dhm]?)", s or "")
    if not m:
        die("--for takes e.g. 3d, 12h, 90m")
    v = float(m.group(1))
    return v * {"d": 1, "h": 1 / 24, "m": 1 / 1440, "": 1}[m.group(2)]


def main(argv=None):
    ap = argparse.ArgumentParser(prog="cq", description="ceph-cq: a Ceph test service. Start with: cq hello --name ...")
    ap.add_argument("--name", help="your chat's name (or CQ_NAME)")
    ap.add_argument("--json", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def p(name, fn, help_):
        x = sub.add_parser(name, help=help_)
        x.set_defaults(fn=fn)
        x.add_argument("--name", default=argparse.SUPPRESS)
        x.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
        return x

    x = p("hello", cmd_hello, "register your chat's name; prints the guide and your state")
    x.add_argument("--was", help="your previous name, after a rename")
    x = p("submit", cmd_submit, "submit a test plan (YAML or JSON; - for stdin)")
    x.add_argument("file")
    x.add_argument("--priority", type=int, default=2)
    p("plans", cmd_plans, "your plans")
    x = p("show", cmd_show, "a plan: builds, tests, statuses, history")
    x.add_argument("plan")
    x.add_argument("-v", "--verbose", action="store_true", help="include where each failed test failed")
    x = p("rerun", cmd_rerun, "re-run tests")
    x.add_argument("plan")
    x.add_argument("tests", nargs="*")
    x.add_argument("--failed", action="store_true", help="every failed/error/timeout/blocked/flaky test")
    x.add_argument("--times", type=int, default=1)
    x.add_argument("--alone", action="store_true", help="with the host to itself")
    x.add_argument("--build", help="on another build of the plan")
    x.add_argument("--reset-history", action="store_true",
                   help="earlier attempts failed for reasons now fixed (plan, harness): don't count them as flaky")
    x = p("rebuild", cmd_rebuild, "point a build at a new ref (after a fix) and re-run its tests")
    x.add_argument("plan")
    x.add_argument("build")
    x.add_argument("--ref")
    x.add_argument("--no-rerun", action="store_true")
    x = p("cancel", cmd_cancel, "cancel a plan, or one test")
    x.add_argument("plan")
    x.add_argument("--test")
    for nm, fn, h in (("logs", cmd_logs, "an attempt's files, and where it failed"),):
        x = p(nm, fn, h)
        x.add_argument("plan")
        x.add_argument("test", help="a test name, or a build name for its build log")
        x.add_argument("--attempt", type=int)
    x = p("cat", cmd_cat, "print a file of an attempt")
    x.add_argument("plan")
    x.add_argument("test")
    x.add_argument("file")
    x.add_argument("--attempt", type=int)
    x.add_argument("--tail", type=int)
    x.add_argument("--lines", help="A:B")
    x = p("grep", cmd_grep, "grep an attempt's files")
    x.add_argument("plan")
    x.add_argument("test")
    x.add_argument("regex")
    x.add_argument("--attempt", type=int)
    x.add_argument("--files", help="glob, e.g. 'osd.*.log'")
    x.add_argument("-C", "--context", type=int)
    x.add_argument("--max", type=int, default=200)
    x = p("diff", cmd_diff, "a test against its base run, or another attempt (--with N)")
    x.add_argument("plan")
    x.add_argument("test")
    x.add_argument("--with", dest="with_")
    x.add_argument("--max", type=int, default=40)
    x = p("env", cmd_env, "a build's compiler, cmake flags and version string")
    x.add_argument("plan")
    x.add_argument("build")
    x = p("exec", cmd_exec, "run a command against a failed test's kept cluster (vstart keep_on_fail)")
    x.add_argument("plan")
    x.add_argument("test")
    x.add_argument("--attempt", type=int)
    x.add_argument("cmd", nargs=argparse.REMAINDER)
    x = p("release-cluster", cmd_release_cluster, "stop a kept cluster now")
    x.add_argument("plan")
    x.add_argument("test")
    x.add_argument("--attempt", type=int)
    x = p("hold", cmd_hold, "keep logs (or a build) from cleanup for a while")
    x.add_argument("plan")
    x.add_argument("target", nargs="?", help="a test (default: the whole plan) or, with --build, a build")
    x.add_argument("--attempt", type=int)
    x.add_argument("--build", dest="what", action="store_const", const="build", default="logs")
    x.add_argument("--for", dest="for_", required=True, help="e.g. 3d, 12h")
    x.add_argument("--why", required=True)
    x = p("release", cmd_release, "drop your holds on a plan")
    x.add_argument("plan")
    x = p("clean", cmd_clean, "delete builds nothing depends on, or logs; anyone's, unless held")
    x.add_argument("what", choices=["builds", "logs"])
    x.add_argument("--dry-run", action="store_true")
    x.add_argument("--older-than", type=float, help="hours")
    x.add_argument("--user")
    x.add_argument("--status")
    x.add_argument("--plan")
    x.add_argument("--bigger-than", type=float, help="MB")
    x = p("top", cmd_top, "the live view")
    x.add_argument("--once", action="store_true")
    x.add_argument("--all", action="store_true", help="every chat, not only yours")
    x.add_argument("--interval", type=float, default=5)
    x = p("wait", cmd_wait, "block until a plan is done")
    x.add_argument("plan")
    x.add_argument("--timeout", type=int, default=3600)
    x = p("events", cmd_events, "what happened to your plans")
    x.add_argument("--since", type=float, default=0)
    x = p("pkg", cmd_pkg, "install host packages (dnf:<name> pip:<name>), or show the install history")
    x.add_argument("action", choices=["install", "history"])
    x.add_argument("packages", nargs="*")
    x.add_argument("--why")
    x = p("guide", cmd_guide, "the guides: plan, areas, debug, pitfalls")
    x.add_argument("topic", nargs="?")
    x = p("setup", cmd_setup, "set this host up for cq, or check it")
    x.add_argument("--root")
    x.add_argument("--install-service", action="store_true", help="install and start the root cq-broker unit")
    x.add_argument("--check", action="store_true")
    a = ap.parse_args(argv)
    for k in ("name", "json"):
        if not hasattr(a, k):
            setattr(a, k, None if k == "name" else False)
    a.fn(Site(), a)


if __name__ == "__main__":
    main()
