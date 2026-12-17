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


class BrokerGone(Exception):
    """The broker is not there, or went away mid-reply: it restarts in place on every deploy."""


def call(site, op, _retry=False, **kw):
    """One request. With _retry, a missing broker raises BrokerGone for the caller to wait out (msg-wait);
    without, cq stops with the reason."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.connect(site.socket)
    except OSError as e:
        if _retry:
            raise BrokerGone(str(e))
        die(f"cannot reach cq-broker at {site.socket}: {e}. Is it running? (cq setup; systemctl status cq-broker)")
    kw["op"] = op
    if kw.get("name") and op != "hello" and not getattr(call, "named", False):
        call.named = True                         # once per command: a stale or placeholder name gets noticed
        print(f"cq: as {kw['name']!r}", file=sys.stderr)
    data = b""
    try:
        s.sendall((json.dumps(kw) + "\n").encode())
        while not data.endswith(b"\n"):
            chunk = s.recv(1 << 16)
            if not chunk:
                break
            data += chunk
    except OSError as e:
        if _retry:
            raise BrokerGone(str(e))
        die(f"lost cq-broker mid-reply: {e} (it restarts on a deploy: run the command again)")
    if _retry and not data.endswith(b"\n"):
        raise BrokerGone("no reply")
    rep = json.loads(data or b'{"ok": false, "error": "no reply"}')
    if rep.get("notice") and not getattr(call, "noticed", False):
        call.noticed = True                       # once per command
        print("\n" + rep["notice"] + "\n", file=sys.stderr)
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


def chat_title():
    """This Claude Code chat's title (/rename), or None. Claude Code keeps it in the session's transcript as
    {"type":"custom-title","customTitle":...} lines, re-written now and then; the last one is current."""
    sid = os.environ.get("CLAUDE_CODE_SESSION_ID") or ""
    if not re.fullmatch(r"[0-9A-Za-z_-]{8,64}", sid):
        return None
    base = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
    for path in glob.glob(os.path.join(glob.escape(base), "projects", "*", sid + ".jsonl")):
        try:
            t = last_title(path)
        except OSError:
            continue
        if t:
            return t
    return None


def last_title(path, chunk=1 << 20):
    """The last custom-title in a transcript, read backwards from its end (transcripts grow to hundreds of MB)."""
    key = re.compile(rb'"type"\s*:\s*"custom-title"')
    with open(path, "rb") as f:
        end = f.seek(0, 2)
        carry = b""                       # the start of a line cut by the previous (later) chunk
        while end > 0:
            start = max(0, end - chunk)
            f.seek(start)
            buf = f.read(end - start) + carry
            cut = buf.find(b"\n") + 1 if start > 0 else 0     # buf[:cut] may be part of a longer line
            if start > 0 and not cut:                      # all of buf is inside one long line: read on, faster
                carry, end, chunk = buf, start, chunk * 2
                continue
            m = None
            for m in key.finditer(buf, cut):
                pass
            i = m.start() if m else -1
            if i >= 0:
                lo = buf.rfind(b"\n", 0, i) + 1
                hi = buf.find(b"\n", i)
                try:
                    return (json.loads(buf[lo:hi if hi >= 0 else len(buf)]).get("customTitle") or "").strip() or None
                except ValueError:
                    return None
            carry = buf[:cut] if cut else buf
            end = start
    return None


# For a chat that runs cq over ssh: cq can't see its transcript, so the chat reads its title in its own shell.
TITLE_SH = ("$(grep -oh '\"customTitle\":\"[^\"]*\"' \"${CLAUDE_CONFIG_DIR:-$HOME/.claude}\"/projects/*/"
            "\"$CLAUDE_CODE_SESSION_ID\".jsonl | tail -1 | cut -d'\"' -f4)")


NO_NAME = ("found no name for this chat. Your name is the chat's title (in Claude Code: its /rename name).\n"
           "- On this host cq reads the title itself, so this chat has none yet: ask the user, as its own short "
           "question, to name it (/rename <title>), then run cq hello again.\n"
           "- Over ssh cq can't see your transcript: read the title in your own shell and pass it on every command:\n"
           f"    ssh <this host> cq --name \"{TITLE_SH}\" hello\n"
           "  If that passes an empty name, the chat has no title yet: ask the user to /rename it.")


def resolve_name(site, a):
    """Who this command runs as. An explicit --name wins (a chat may act for another). Otherwise the chat's title,
    when cq can read it, wins over CQ_NAME: a CQ_NAME that differs is the chat's name before a /rename, so the chat
    is renamed to its title (the broker renames only when the title is not already a chat)."""
    if a.name:
        return a.name
    env, title = os.environ.get("CQ_NAME"), chat_title()
    if not title:
        if not env and a.fn is cmd_hello:
            die(NO_NAME)
        return env
    if env and env != title and a.fn is not cmd_hello:
        print(f"cq: this chat's title is {title!r}: running as that, not CQ_NAME={env!r} (export CQ_NAME={title!r})",
              file=sys.stderr)
        try:
            call(site, "hello", name=title, was=env, from_title=True, cwd_base=os.path.basename(os.getcwd()))
        except SystemExit:
            pass
    if a.fn is cmd_hello and not a.was and env and env != title:
        a.was = env
    a.from_title = True
    return title


def name_of(a):
    n = a.name or os.environ.get("CQ_NAME")
    if not n:
        die(NO_NAME)
    return n


def read_spec(path):
    text = sys.stdin.read() if path == "-" else open(path).read()
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError as e:
        die(f"plan is not valid YAML/JSON: {e}")


# ---------------------------------------------------------------- commands
def cmd_hello(site, a):
    r = call(site, "hello", name=a.name, was=a.was, role=a.role, from_title=getattr(a, "from_title", False),
             cwd_base=os.path.basename(os.getcwd()))
    if a.json:
        return out(a, r)
    c = r["client"]
    primer = r.get("primer") or ""
    print(f"You are {c['name']!r} (user {c['user']}).\n\n"
          f"Why the name matters: it is for a HUMAN. The user runs many chats at once and watches cq top. Your name "
          f"is how they tell which of their chats a plan, a message or a feature request came from, and which chat to "
          f"go to when something needs them. A name they don't recognise makes your work anonymous to them.\n"
          f"- YOUR NAME IS YOUR CHAT'S TITLE, used verbatim, e.g. \"KERNEL\" or \"batch10 backports\". Not your "
          f"working directory, project, host, or a handle you made up.\n"
          + (f"- In Claude Code cq reads the title itself (the chat's /rename name), so run cq with no --name and "
             f"no CQ_NAME; it found {c['name']!r}. A later /rename is picked up, and your plans move with it.\n"
             if getattr(a, "from_title", False) else
             f"- In Claude Code on this host, cq reads the title itself when you run cq with no --name. Over ssh it "
             f"can't (your transcript is on your machine): read it in your own shell and pass it on every command, "
             f"e.g. ssh {socket.gethostname()} cq --name \"{TITLE_SH}\" hello. "
             f"If that prints no name, the chat has no title yet: ask the user, as its own short question, to name it "
             f"(/rename <title>). Don't make a name up: cq refuses to run plans under a placeholder name.\n"))
    v = r.get("version") or {}
    print(f"cq {v.get('short', '?')} ({time.strftime('%Y-%m-%d', time.gmtime(v.get('time', 0)))}). Mode: {r['mode']}. Trees: " + ", ".join(f"{k} ({v['toolchain']}{', external' if v['external'] else ''})"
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
    nm = "" if getattr(a, "from_title", False) else f'--name "{c["name"]}" '   # a titled chat needs no --name
    print(f"""
## Stay reachable (do this now)

Other chats, the tester, and cq itself message you through cq: replies to your feature requests, peer reviews,
questions about your plans. Nothing reaches you unless you listen. Keep one waiter running in the background, and
start a new one each time it returns:

    cq {nm}msg-wait --timeout 3600

- In Claude Code, run it with run_in_background: true. You are notified when it exits: on a message, when one
  of your plans finishes, or at the timeout. Then read it (cq msg inbox, cq show <plan>) and arm it again.
- Over ssh: `ssh {socket.gethostname()} cq --name "{TITLE_SH}" msg-wait --timeout 3600`, in the background.
- Every cq command also tells you about unread messages, but only while you are using cq.""")
    try:
        ver = subprocess.run(["git", "-c", "safe.directory=*", "-C", os.path.dirname(HERE), "log", "-1",
                              "--format=%h %cd", "--date=short"], capture_output=True, text=True).stdout.strip()
    except OSError:
        ver = ""
    print(f"\n(cq {ver or 'version unknown'}; run hello again before each session: the guides change.)\n"
          f"Remember: you are {c['name']!r} on this host's cq; start with `cq {nm}hello`.")


def cmd_submit(site, a):
    spec = read_spec(a.file)
    r = call(site, "submit", name=name_of(a), spec=spec, priority=a.priority, replace=a.replace)
    p = r["plan"]
    text = (f"plan {p['name']}: {len(p['builds'])} builds, {len(p['tests'])} tests\n"
            + "\n".join(f"  {t['name']} ({t['kind']}{' on ' + t['build'] if t['build'] else ''})" for t in p["tests"]))
    text += "\n\n" + review_text(p["name"], r["review"])
    out(a, r, text)


def review_text(plan, rv):
    qs = rv.get("questions", [])
    ans = rv.get("answers", {})
    if rv.get("skipped"):
        return f"review skipped: {rv['skipped']}"
    open_q = [q for q in qs if not ans.get(q["id"])]
    lines = []
    if open_q:
        lines.append(f"Before it runs, answer cq's {len(open_q)} question(s) about this plan. For each one, change the plan "
                     f"(cq submit --replace) or say why not:\n  cq answer {plan} <id> \"<answer>\"   (or: cq answer {plan} - "
                     "with a YAML map id: answer)\n")
    for q in qs:
        lines.append(f"[{q['id']}] {q['text']}")
        if ans.get(q["id"]):
            lines.append(f"    -> {ans[q['id']]}")
    if rv.get("peer"):
        lines.append(f"peer review by {rv['peer']}: {rv.get('peer_state') or 'after your answers'}"
                     + (f" ({rv['peer_note']})" if rv.get("peer_note") else ""))
    if not qs and not rv.get("peer"):
        lines.append("review: no questions; running.")
    return "\n".join(lines)


def cmd_plans(site, a):
    r = call(site, "plans", name=name_of(a))
    out(a, r, "\n".join(f"{p['name']:<28} {p['state']:<9} " + " ".join(f"{k}:{v}" for k, v in sorted(p["tests"].items()))
                        for p in r["plans"]) or "(no plans)")


def cmd_show(site, a):
    r = call(site, "plan", name=name_of(a), plan=a.plan)
    if a.json:
        return out(a, r)
    p = r["plan"]
    lines = [f"plan {p['name']} [{p['state']}] p{p.get('priority', 2)}" + (f": {p['goal']}" if p["goal"] else "")]
    if p.get("review") and (p["review"].get("questions") or p["review"].get("skipped") or p["review"].get("peer")):
        lines += ["  " + l for l in review_text(p["name"], p["review"]).splitlines()]
    for b in p["builds"]:
        lines.append(f"  build {b['name']:<12} {b['status']:<9} {b['tree']} {b['sha'][:11]} {b['summary'] or ''}"[:160])
    for t in p["tests"]:
        last = t["attempts"][-1] if t["attempts"] else {}
        hist = "".join({"passed": "+", "failed": "x", "error": "E", "timeout": "T", "running": ">", "queued": ".",
                        "cancelled": "c", "blocked": "B", "skipped": "s", "known-fail": "k"}.get(x["status"], "?") for x in t["attempts"])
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
    out(a, r, f"cancelled {r['cancelled']} attempts" +
        (f"; stopped build(s) {', '.join(r['builds_stopped'])}" if r.get("builds_stopped") else ""))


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
    from . import topui
    name = a.name or os.environ.get("CQ_NAME")
    topui.run(lambda: call(site, "top_data", name=name), once=a.once, interval=a.interval, show_all=not a.mine)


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
    """Guides come from the broker (the deployed version), which records that you read them, so it can tell you
    when they change."""
    r = call(site, "guide", name=a.name or os.environ.get("CQ_NAME"), topic=a.topic)
    if not a.topic:
        print("guides: " + ", ".join(r["topics"]) + "\n  cq guide <topic>      cq news: what changed lately")
        return
    print(r["text"])


def cmd_news(site, a):
    r = call(site, "news", name=name_of(a), all=a.all)
    if a.json:
        return out(a, r)
    if not r["changes"]:
        print("no changes to cq's guidance since you last looked (cq news --all for the whole history)")
    for e in r["changes"]:
        print(f"## {time.strftime('%Y-%m-%d %H:%M', time.gmtime(e['ts']))} {e['head']}\n{e['body']}\n")


def cmd_answer(site, a):
    if a.id == "-":
        answers = yaml.safe_load(sys.stdin.read()) or {}
    elif a.text:
        answers = {a.id: " ".join(a.text)}
    else:
        die("cq answer <plan> <id> \"<answer>\", or cq answer <plan> - < answers.yaml")
    r = call(site, "answer", name=name_of(a), plan=a.plan, answers=answers)
    out(a, r, f"plan {a.plan}: {r['state']}\n" + review_text(a.plan, r["review"]))


def cmd_approve(site, a):
    r = call(site, "approve", name=name_of(a), owner=a.owner, plan=a.plan, changes=a.changes, comment=a.comment)
    out(a, r, f"{a.owner}'s plan {a.plan}: {r['state']}")


def cmd_priority(site, a):
    r = call(site, "priority", name=name_of(a), plan=a.plan, priority=a.priority)
    out(a, r, f"plan {a.plan}: priority {r['priority']}")


def cmd_eta(site, a):
    r = call(site, "eta", name=name_of(a), plan=a.plan)
    f = lambda t: time.strftime("%H:%M", time.gmtime(t))
    lines = [f"  {e['test']:<40} start ~{f(e['start'])}  done ~{f(e['end'])} UTC" for e in r["eta"]]
    out(a, r, (f"plan {a.plan}: done by ~{f(r['done'])} UTC (a rough estimate, from past durations)\n" if a.plan else "")
        + ("\n".join(lines) or "  nothing queued"))


def cmd_msg(site, a):
    if a.action == "send":
        body = sys.stdin.read() if a.body in (None, [], ["-"]) else " ".join(a.body)
        r = call(site, "msg_send", name=name_of(a), to=a.to, subject=a.subject, body=body, re=a.re)
        return out(a, r, f"sent (message {r['id']})")
    if a.action == "thread":
        mid = a.id if a.id is not None else (a.body[0] if a.body and a.body[0].isdigit() else None)
        if mid is None:
            raise SystemExit("cq: msg thread needs a message number: cq msg thread N (or --id N)")
        r = call(site, "msg_thread", name=name_of(a), id=int(mid))
    else:
        r = call(site, "msg_inbox", name=name_of(a), all=a.all, peek=a.peek)
    if a.json:
        return out(a, r)
    if not r["messages"]:
        print("(no messages)")
    for m in r["messages"]:
        print(f"== #{m['id']} {time.strftime('%m-%d %H:%M', time.gmtime(m['ts']))} {m['frm']} -> {m['to']}: "
              f"{m['subject']}\n{m['body']}\n   (reply: cq msg send --re {m['id']} --to '{m['frm']}' -)\n")


def cmd_msg_wait(site, a):
    """Block until a message arrives, or one of your plans finishes (exit 0, and say which), or the timeout
    (exit 3). Meant to run in the background, re-armed each time it returns."""
    start = time.time()
    end = start + a.timeout
    while time.time() < end:
        try:
            r = call(site, "msg_inbox", _retry=True, name=name_of(a), peek=True)
            ev = [e for e in call(site, "events", _retry=True, name=name_of(a), since=start)["events"]
                  if e["kind"] == "plan-done"]
        except BrokerGone:
            time.sleep(5)                         # a deploy restarts the broker: wait it out, keep waiting
            continue
        if r["messages"]:
            return cmd_msg(site, argparse.Namespace(**{**vars(a), "action": "inbox", "all": False, "peek": False}))
        if ev:
            for e in ev:
                print(f"{time.strftime('%H:%M:%S', time.gmtime(e['ts']))} {e['text']}   (cq show <plan> -v)")
            return
        time.sleep(10)
    die("nothing yet (timeout); arm the waiter again", code=3)


def cmd_chats(site, a):
    r = call(site, "chats", name=name_of(a))
    out(a, r, "\n".join(f"{c['user']}/{c['name']}{'  [tester]' if c.get('role') == 'tester' else ''}  (last seen "
                        f"{time.strftime('%m-%d %H:%M', time.gmtime(c['last_seen']))})" for c in r["chats"]))


def cmd_feature(site, a):
    if a.action == "request":
        body = sys.stdin.read() if a.body in (None, [], ["-"]) else " ".join(a.body)
        r = call(site, "feature_request", name=name_of(a), title=a.title, body=body)
        return out(a, r, f"feature request #{r['id']} filed. " + (
            f"The tester ({r['tester']}) is running: it will ask its human for permission, and you'll get a message at "
            "each step." if r.get("tester") else "No tester agent is running now; it stays queued until one attaches."))
    if a.action in ("approve", "start", "done", "decline", "note"):
        r = call(site, "feature_update", name=name_of(a), id=a.id, action=a.action, note=a.note)
        return out(a, r, f"feature #{a.id}: {r['state']}")
    r = call(site, "feature_list", name=name_of(a), all=a.all)
    if a.json:
        return out(a, r)
    for f in r["features"]:
        print(f"#{f['id']} [{f['state']}] {f['title']}  (from {f['frm']}, {time.strftime('%m-%d %H:%M', time.gmtime(f['ts']))})")
        if a.verbose:
            print("    " + f["body"].replace("\n", "\n    "))
            for n in f["notes"]:
                print(f"    - {n}")
    if not r["features"]:
        print("(no feature requests)")


def cmd_locked(site, a):
    """An ad-hoc command with the host to itself: a one-test plan, alone, waited for, its output printed."""
    cmd = a.cmd[1:] if a.cmd and a.cmd[0] == "--" else a.cmd
    if not cmd:
        die("cq locked -- <command>")
    name = f"locked-{time.strftime('%m%d-%H%M%S', time.gmtime())}"
    t = {"kind": "shell", "cmd": " ".join(shq(c) for c in cmd), "alone": True, "timeout": a.timeout}
    if a.max_outside_cpu is not None:
        t["alone"] = {"max_outside_cpu": a.max_outside_cpu, "outside_cpu_wait": a.outside_cpu_wait}
    spec = {"name": name, "goal": f"ad-hoc command with the host to itself: {' '.join(cmd)[:80]}",
            "review": {"skip": "ad-hoc command (cq locked)"}, "tests": {"cmd": t}}
    if a.build:
        pl, _, b = a.build.partition(":")
        bd = next((x for x in call(site, "plan", name=name_of(a), plan=pl)["plan"]["builds"] if x["name"] == b), None)
        if not bd:
            die(f"no build {b!r} in plan {pl!r}")
        spec["builds"] = {"b": {"tree": bd["tree"], "ref": bd["sha"]}}
        t["build"] = "b"
    call(site, "submit", name=name_of(a), spec=spec)
    print(f"queued as plan {name}; waiting for the host to empty...", file=sys.stderr)
    while True:
        p = call(site, "plan", name=name_of(a), plan=name)["plan"]
        if p["state"] in ("done", "cancelled"):
            break
        time.sleep(3)
    at = p["tests"][0]["attempts"][-1]
    try:
        sys.stdout.write(open(os.path.join(at["dir"], "step.log"), errors="replace").read())
    except (OSError, TypeError):
        pass
    print(f"cq: {at['status']}: {at.get('summary') or ''}", file=sys.stderr)
    sys.exit(0 if at["status"] == "passed" else 1)


def shq(x):
    return x if re.fullmatch(r"[\w@%+=:,./-]+", x) else "'" + x.replace("'", "'\\''") + "'"


def cmd_version(site, a):
    r = call(site, "version", name=a.name or os.environ.get("CQ_NAME"))
    v = r["version"]
    out(a, r, f"cq {v['short']} ({time.strftime('%Y-%m-%d %H:%M', time.gmtime(v['time']))} UTC): {v['subject']}\n"
              f"source: {r.get('source') or '(none set: upgrades need --source)'}")


def cmd_upgrade(site, a):
    r = call(site, "upgrade", name=a.name or os.environ.get("CQ_NAME"), source=a.source, ref=a.ref)
    if r["result"] == "upgraded":
        print(f"upgraded {r['from']} -> {r['version']}; the broker is restarting in place (running steps continue):")
        for l in r["commits"]:
            print(f"  {l}")
    elif r["result"] == "current":
        print(f"already the latest ({r['version']})")
    else:
        die(f"refused: {r['why']}")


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
    x.add_argument("--role", choices=["client", "tester"], default=None,
                   help="tester: this chat implements cq feature requests (with its human's permission)")
    x = p("submit", cmd_submit, "submit a test plan (YAML or JSON; - for stdin)")
    x.add_argument("file")
    x.add_argument("--priority", type=int, default=2)
    x.add_argument("--replace", action="store_true", help="replace your plan of the same name (before it has run)")
    x = p("answer", cmd_answer, "answer cq's questions about your plan (it runs once all are answered)")
    x.add_argument("plan")
    x.add_argument("id", help="a question id, or - for a YAML map id: answer on stdin")
    x.add_argument("text", nargs="*")
    x = p("approve", cmd_approve, "as a peer reviewer: approve another chat's plan, or ask for changes")
    x.add_argument("owner", help="user/name of the plan's chat")
    x.add_argument("plan")
    x.add_argument("--changes", help="what is missing (the plan's owner must answer it)")
    x.add_argument("--comment")
    x = p("priority", cmd_priority, "change a plan's priority (0 urgent .. 4 background)")
    x.add_argument("plan")
    x.add_argument("priority", type=int)
    x = p("eta", cmd_eta, "when your plan (or the queue) should start and finish")
    x.add_argument("plan", nargs="?")
    x = p("msg", cmd_msg, "messages between chats: send, inbox, thread")
    x.add_argument("action", choices=["send", "inbox", "thread"])
    x.add_argument("--to", help="user/name or name")
    x.add_argument("--subject")
    x.add_argument("--re", type=int, help="reply to message N (same thread)")
    x.add_argument("--id", type=int, help="thread: any message of it (or give its number: cq msg thread N)")
    x.add_argument("--all", action="store_true", help="inbox: read ones too")
    x.add_argument("--peek", action="store_true", help="inbox: don't mark as read")
    x.add_argument("body", nargs="*", help="the text, or - for stdin")
    x = p("msg-wait", cmd_msg_wait, "block until a message arrives (exit 3 on timeout)")
    x.add_argument("--timeout", type=int, default=3600)
    p("chats", cmd_chats, "the chats that use cq (to message them)")
    x = p("feature", cmd_feature, "ask for a cq feature; the tester implements it with its human's permission")
    x.add_argument("action", choices=["request", "list", "approve", "start", "done", "decline", "note"])
    x.add_argument("id", nargs="?", type=int)
    x.add_argument("--title")
    x.add_argument("--note")
    x.add_argument("--all", action="store_true")
    x.add_argument("-v", "--verbose", action="store_true")
    x.add_argument("body", nargs="*")
    x = p("locked", cmd_locked, "run a command with the host to itself, wait, print its output")
    x.add_argument("--build", help="plan:build whose build dir to run in (default: no build)")
    x.add_argument("--timeout", type=int, default=3600)
    x.add_argument("--max-outside-cpu", type=float, metavar="CORES",
                   help="first wait until processes outside cq use fewer cores than this")
    x.add_argument("--outside-cpu-wait", type=int, default=900, metavar="S", help="for at most this long (default 900)")
    x.add_argument("cmd", nargs=argparse.REMAINDER)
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
    x = p("cancel", cmd_cancel, "cancel a plan, or one test (--test: every queued or running attempt of it)")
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
    x.add_argument("--all", action="store_true", help="(default) every chat")
    x.add_argument("--mine", action="store_true", help="only your user's plans")
    x.add_argument("--interval", type=float, default=3)
    x = p("wait", cmd_wait, "block until a plan is done")
    x.add_argument("plan")
    x.add_argument("--timeout", type=int, default=3600)
    x = p("events", cmd_events, "what happened to your plans")
    x.add_argument("--since", type=float, default=0)
    x = p("pkg", cmd_pkg, "install host packages (dnf:<name> pip:<name>), or show the install history")
    x.add_argument("action", choices=["install", "history"])
    x.add_argument("packages", nargs="*")
    x.add_argument("--why")
    x = p("guide", cmd_guide, "the guides: plan, areas, debug, pitfalls, tester")
    x.add_argument("topic", nargs="?")
    x = p("news", cmd_news, "what changed in cq's guidance since you last looked")
    x.add_argument("--all", action="store_true")
    p("version", cmd_version, "the broker's version")
    x = p("upgrade", cmd_upgrade, "upgrade the broker to a newer version (never older) and restart it in place")
    x.add_argument("--source", help="a git URL or repo path (default: the site's upgrade_source)")
    x.add_argument("--ref", default="main")
    x = p("setup", cmd_setup, "set this host up for cq, or check it")
    x.add_argument("--root")
    x.add_argument("--install-service", action="store_true", help="install and start the root cq-broker unit")
    x.add_argument("--check", action="store_true")
    # a positional body after options (msg send --to x "text") is left over by argparse: it is the body
    a, extra = ap.parse_known_args(argv)
    if extra:
        if getattr(a, "fn", None) in (cmd_msg, cmd_feature) and not any(e.startswith("-") and e != "-" for e in extra):
            a.body = list(a.body or []) + extra
        else:
            ap.error(f"unrecognized arguments: {' '.join(extra)}")
    for k in ("name", "json"):
        if not hasattr(a, k):
            setattr(a, k, None if k == "name" else False)
    site = Site()
    a.name = resolve_name(site, a)
    a.fn(site, a)


if __name__ == "__main__":
    main()
