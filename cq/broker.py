"""cq-broker: the common work queue and the host's shared resources.

Runs as root (one per host) or, in dev / shared-identity mode, as an ordinary user. Clients talk to it over a
Unix socket; the kernel tells it who they are (SO_PEERCRED). It never runs a client-supplied command as root:
every step runs as the submitting user, through systemd-run --uid (root mode) or as itself (dev mode).

Protocol: one JSON request per connection, one JSON reply: {"op": ..., ...} -> {"ok": true, ...} | {"ok": false,
"error": "..."}.
"""
import grp
import hashlib
import json
import os
import pwd
import re
import shutil
import socket
import socketserver
import struct
import subprocess
import sys
import threading
import time
import traceback

from . import plan as planmod
from . import review as reviewmod
from .config import Site
from .db import DB, jdump, jload

HERE = os.path.dirname(os.path.abspath(__file__))
EXECUTOR = os.path.join(HERE, "executor.py")
AUTO_NAME = re.compile(r"^(host|session|chat|claude)?[-_ ]?\d+$|^[0-9a-f]{8}-[0-9a-f-]{27}$|^\s*$", re.I)
# a name a chat gave itself while it had no title (the human can't tell which chat that is)
PLACEHOLDER = re.compile(r"not yet given|untitled|no title|placeholder|^[a-z]+-[0-9a-f]{4,8}$", re.I)
DONE = ("passed", "failed", "error", "timeout", "cancelled", "blocked", "flaky", "skipped", "known-fail")


def now():
    return time.time()


def fmt_t(t):
    return time.strftime("%H:%M", time.gmtime(t)) if t else "-"



def build_dir_name(b):
    """A build's directory: tree, commit and flavour, and a digest of the build's own options when it has any.
    Builds of one commit with different options (cmake_args, targets) are different builds: in one directory the
    second would reuse the first's cmake configuration (cmake runs only when there is no build.ninja) and
    silently drop its own cmake_args."""
    name = f"{b['tree']}-{b['sha'][:12]}-{b['flavour']}"
    if b.get("opts"):
        name += "-" + hashlib.sha1(b["opts"].encode()).hexdigest()[:8]
    return name


def step_properties(kind):
    """systemd properties of a test step's unit (root mode). A standalone script gets its own network namespace,
    with only loopback: its hard-coded mon ports (127.0.0.1:7108...) then clash with no other copy of it, any
    chat's, and need no lock (feature #9)."""
    return ["--property=PrivateNetwork=yes"] if kind == "standalone" else []

class Broker:
    def __init__(self, site):
        self.site = site
        self.root_mode = os.geteuid() == 0
        self.PROMPTS = site.get("prompts_dir") or os.path.join(os.path.dirname(HERE), "prompts")
        os.umask(0o022)        # don't inherit sudo's 077: users must reach the socket and their own dirs
        for d, mode in ((site.root, 0o755), (os.path.join(site.root, "users"), 0o755),
                        (os.path.join(site.root, "shared"), 0o755), (site.shared_builds_dir(), 0o2777)):
            os.makedirs(d, exist_ok=True)
            os.chmod(d, mode)
        # vstart cluster directories: every user creates its own subdirectory (sticky, like /tmp)
        for d in (site["cluster_ram_dir"], site.cluster_disk_dir):
            os.makedirs(d, exist_ok=True)
            if os.stat(d).st_mode & 0o7777 != 0o1777:
                try:
                    os.chmod(d, 0o1777)
                except PermissionError:
                    print(f"cq-broker: {d} is not mode 1777 and not ours to change; other users can't start "
                          "clusters there", file=sys.stderr)
        if self.root_mode:
            try:
                os.chown(site.shared_builds_dir(), -1, grp.getgrnam(site["group"]).gr_gid)
            except KeyError:
                pass
        self.db = DB(site.db)
        # the queue holds every user's plans: only the broker reads it (clients go through the socket)
        for f in (site.db, site.db + "-wal", site.db + "-shm"):
            if os.path.exists(f):
                os.chmod(f, 0o600)
        self.running = {}          # attempt or build key -> {"proc", "kind", "uid", "ports", "locks", "alone"}
        self.locked_ports = {}     # hard-coded port -> holder key
        self.port_blocks = {}      # block index -> holder key
        self.lock = threading.RLock()
        self.stop = False
        self.readopt()
        try:
            self.broadcast_prompt_changes()
        except Exception:
            traceback.print_exc()

    def readopt(self):
        """Steps a previous broker started. In root mode each runs in its own systemd unit, which outlives the
        broker: still active -> watch it again (with its port leases); finished -> reap its result.json; gone
        without a result -> queue it again. (A restart or a crash never runs a step twice, and a deploy never
        waits for an hours-long build.)"""
        rows = [("a", r) for r in self.db.q("SELECT * FROM attempts WHERE status IN ('running','starting')")] + \
               [("b", r) for r in self.db.q("SELECT * FROM builds WHERE status='building'")]
        booted = boot_time()
        rerun = []
        for kind, r in rows:
            key = (kind, r["id"])
            d = r["dir"] if kind == "a" else self.build_log_dir(r)
            active = bool(r.get("unit")) and unit_active(r["unit"])
            res = read_json(os.path.join(d, "result.json")) if d else None
            if kind == "a":
                began = r.get("started")
            else:
                try:
                    began = os.path.getmtime(os.path.join(d, "step.json"))
                except OSError:
                    began = None
            if not active and began and began < booted and not (res and res.get("status") == "passed"):
                # the host went down under it (e.g. the weekly patch reboot): whatever it wrote while being killed
                # (cancelled, failed) is not its result. Run it again; a pass written before the shutdown stands.
                if kind == "a":
                    self.db.x("UPDATE attempts SET status='queued', started=NULL, summary=? WHERE id=?",
                              "waiting: re-queued: the host rebooted while it ran", r["id"])
                    t = self.db.one("SELECT t.name, t.plan_id, p.name pname FROM tests t JOIN plans p ON t.plan_id=p.id "
                                    "WHERE t.id=?", r["test_id"])
                    what = f"{t['pname']}/{t['name']} #{r['n']}"
                    self.db.event("rerun", f"{what} re-queued: the host rebooted while it ran"
                                  f"{' (it had ' + res['status'] + ')' if res else ''}", uid=r["uid"], plan_id=t["plan_id"])
                else:
                    self.db.x("UPDATE builds SET status='pending' WHERE id=?", r["id"])
                    p = self.db.one("SELECT name FROM plans WHERE id=?", r["plan_id"])
                    what = f"{p['name'] if p else '?'}/build {r['name']}"
                    self.db.event("build", f"{what}: building again: the host rebooted while it built",
                                  uid=r["uid"], plan_id=r["plan_id"])
                rerun.append(what)
                continue
            if active:
                ports = jload(r.get("ports"), {}) if kind == "a" else {}
                block = ports.get("base")
                if block is not None:
                    self.port_blocks[(block - self.site["port_base"]) // self.site["port_block"]] = key
                for p in ports.get("locked") or []:
                    self.locked_ports[p] = key
                test_kind = None
                if kind == "a":
                    test_kind = self.db.one("SELECT kind FROM tests WHERE id=?", r["test_id"])["kind"]
                self.running[key] = {"proc": None, "unit": r["unit"], "kind": "test" if kind == "a" else "build",
                                     "uid": r["uid"], "ports": block, "locks": ports.get("locked") or [], "alone": False,
                                     "dir": d, "started": r.get("started") or now(), "test_kind": test_kind}
                print(f"cq-broker: re-adopted {r['unit']}", flush=True)
            elif res:
                self.running[key] = {"proc": None, "unit": None, "kind": "test" if kind == "a" else "build",
                                     "uid": r["uid"], "ports": None, "locks": [], "alone": False, "dir": d,
                                     "started": r.get("started") or now(), "done": True}
            elif kind == "a":
                self.db.x("UPDATE attempts SET status='queued', started=NULL WHERE id=?", r["id"])
            else:
                self.db.x("UPDATE builds SET status='pending' WHERE id=?", r["id"])
        if rerun:
            self.db.event("host", f"the host booted at {time.strftime('%m-%d %H:%M', time.gmtime(booted))} UTC while "
                          f"{len(rerun)} step(s) ran; they run again: {', '.join(rerun[:8])}"
                          f"{'...' if len(rerun) > 8 else ''}")

    # ------------------------------------------------------------------ prompts: versions and notices
    _pv = {"t": 0, "v": {}}

    def prompt_versions(self):
        """name -> short content hash, for every prompt (primer, guide-*, areas). Re-read at most every 10 s."""
        if now() - self._pv["t"] > 10:
            import hashlib
            v = {}
            for f in sorted(os.listdir(self.PROMPTS)):
                if f.endswith((".md", ".yaml")) and f != "CHANGES.md":
                    name = f.rsplit(".", 1)[0]
                    name = name[6:] if name.startswith("guide-") else name
                    v[name] = hashlib.sha256(self.prompt_text(f).encode()).hexdigest()[:12]
            self._pv = {"t": now(), "v": v}
        return self._pv["v"]

    def mark_seen(self, c, names):
        seen = jload(c.get("seen"), {}) or {}
        v = self.prompt_versions()
        for n in names:
            if n in v:
                seen[n] = v[n]
        seen["_all"] = sorted(v)                     # the prompts that existed when it last looked
        self.db.x("UPDATE clients SET seen=? WHERE id=?", jdump(seen), c["id"])

    def changes(self, since):
        """CHANGES.md entries ('## YYYY-MM-DD HH:MM <prompts>: summary', then lines) newer than `since`."""
        out = []
        try:
            text = open(os.path.join(self.PROMPTS, "CHANGES.md")).read()
        except OSError:
            return out
        for block in re.split(r"(?m)^## ", text)[1:]:
            head, _, body = block.partition("\n")
            m = re.match(r"(\d{4}-\d\d-\d\d \d\d:\d\d)\s+(.*)", head)
            if not m:
                continue
            t = time.mktime(time.strptime(m.group(1), "%Y-%m-%d %H:%M")) - time.timezone
            if t > since:
                out.append({"ts": t, "head": m.group(2).strip(), "body": body.strip()})
        return out

    def notice(self, uid, name):
        """What a chat should re-read: prompts it read that changed since, and prompts that are new to it."""
        if not name:
            return None
        c = self.db.one("SELECT * FROM clients WHERE uid=? AND name=?", uid, name)
        if not c:
            return None
        parts = []
        um = self.db.q("SELECT m.*, f.user fu, f.name fn FROM messages m JOIN clients f ON m.from_client=f.id WHERE "
                       "m.to_client=? AND m.read=0 ORDER BY m.id", c["id"])
        if um:
            last = um[-1]
            parts.append(f"You have {len(um)} unread cq message(s); the latest from {last['fu']}/{last['fn']}: "
                         f"\"{last['subject'][:100]}\". Read them now: cq --name \"{c['name']}\" msg inbox")
        g = self.guide_notice(c)
        if g:
            parts.append(g)
        return "\n\n".join(parts) or None

    def guide_notice(self, c):
        if not c.get("seen"):
            return None
        seen = jload(c["seen"], {})
        v = self.prompt_versions()
        changed = [n for n in v if n in seen and n != "_all" and seen[n] != v[n]]
        new = [n for n in v if n not in (seen.get("_all") or []) and n not in seen]
        if not changed and not new:
            return None
        how = {"primer": "cq hello --name ...", "areas": "cq guide areas"}
        lines = ["cq's guidance changed since you last read it; re-read what you use, and adopt the new behaviour:"]
        for n in changed:
            lines.append(f"  changed: {n}  ({how.get(n, f'cq guide {n}')})")
        for n in new:
            lines.append(f"  new:     {n}  ({how.get(n, f'cq guide {n}')})")
        ch = self.changes(c.get("news_seen") or 0)
        if ch:
            lines.append("what changed (cq news for all of it):")
            lines += [f"  - {e['head']}" for e in ch[-5:]]
        return "\n".join(lines)

    def op_news(self, uid, req):
        c = self.client(uid, req.get("name"))
        ch = self.changes(0 if req.get("all") else (c.get("news_seen") or 0))
        self.db.x("UPDATE clients SET news_seen=? WHERE id=?", now(), c["id"])
        return {"changes": ch}

    def prompt_text(self, fname):
        """A guide as chats see it: the repo's text, then this host's addition (site local_prompts), if any."""
        text = open(os.path.join(self.PROMPTS, fname)).read()
        local = self.site.get("local_prompts")
        if local and fname.endswith(".md"):
            try:
                extra = open(os.path.join(local, fname)).read().strip()
            except OSError:
                extra = ""
            if extra:
                text = text.rstrip() + "\n\n## On this host\n\n" + extra + "\n"
        return text

    def op_guide(self, uid, req):
        c = self.client(uid, req.get("name")) if req.get("name") else None
        v = self.prompt_versions()
        topics = sorted(n for n in v if n not in ("primer",))
        t = req.get("topic")
        if not t:
            return {"topics": topics}
        if t not in topics:
            raise ValueError(f"no guide {t!r}; there are: {', '.join(topics)}")
        f = os.path.join(self.PROMPTS, (f"guide-{t}.md" if os.path.exists(os.path.join(self.PROMPTS, f"guide-{t}.md"))
                                        else f"{t}.yaml"))
        if c:
            self.mark_seen(c, [t])
        return {"text": self.prompt_text(os.path.basename(f)), "version": v[t]}

    def broadcast_prompt_changes(self):
        """At start (a deploy): if prompts changed since the last broadcast, message every chat that had read a
        changed one, so chats waiting in msg-wait learn of it too."""
        v = self.prompt_versions()
        last = jload((self.db.one("SELECT v FROM kv WHERE k='prompt_versions'") or {}).get("v"), {})
        if last == v:
            return
        self.db.x("INSERT OR REPLACE INTO kv(k, v) VALUES ('prompt_versions', ?)", jdump(v))
        if not last:
            return                                   # the first start: nothing to announce
        changed = sorted(n for n in v if last.get(n) != v[n])
        sysc = self.db.one("SELECT * FROM clients WHERE uid=0 AND name='cq'")
        if not sysc:
            cid = self.db.x("INSERT INTO clients(uid, user, name, first_seen, last_seen) VALUES (0,'root','cq',?,?)",
                            now(), now())
            sysc = self.db.one("SELECT * FROM clients WHERE id=?", cid)
        ch = self.changes(now() - 7 * 86400)
        body = ("cq's guidance changed: " + ", ".join(changed) + ".\nRe-read the ones you use (cq hello for the "
                "primer, cq guide <name> for the rest), and adopt the new behaviour.\n")
        if ch:
            body += "\nRecent changes (cq news):\n" + "\n".join(f"- {e['head']}" for e in ch[-5:])
        for c in self.db.q("SELECT * FROM clients WHERE uid!=0 AND seen IS NOT NULL"):
            seen = jload(c["seen"], {})
            if any(n in seen for n in changed) or any(n not in (seen.get("_all") or []) for n in changed):
                self.send_message(sysc, c, "cq's guidance changed: " + ", ".join(changed), body)

    # ------------------------------------------------------------------ identity
    def client(self, uid, name, create=False):
        if not name:
            raise ValueError("say who you are: --name \"<your chat's name>\" (run cq hello first)")
        c = self.db.one("SELECT * FROM clients WHERE uid=? AND name=?", uid, name)
        if c:
            self.db.x("UPDATE clients SET last_seen=? WHERE id=?", now(), c["id"])
            return c
        if not create:
            raise ValueError(f"no chat named {name!r} for your user; run: cq hello --name \"{name}\"")
        try:
            user = pwd.getpwuid(uid).pw_name
        except KeyError:
            user = str(uid)
        cid = self.db.x("INSERT INTO clients(uid, user, name, first_seen, last_seen) VALUES (?,?,?,?,?)",
                        uid, user, name, now(), now())
        return self.db.one("SELECT * FROM clients WHERE id=?", cid)

    def plan_for(self, uid, req):
        c = self.client(uid, req.get("name"))
        p = self.db.one("SELECT * FROM plans WHERE client_id=? AND name=?", c["id"], req.get("plan"))
        if not p:
            raise ValueError(f"no plan {req.get('plan')!r} for {c['name']!r}")
        return c, p

    # ------------------------------------------------------------------ ops
    def op_hello(self, uid, req):
        name = (req.get("name") or "").strip()
        cwdb = (req.get("cwd_base") or "").strip()
        if name and (name == cwdb or name == socket.gethostname().split(".")[0]) and not req.get("was") \
                and not req.get("from_title"):          # the chat's own title (cq read it) is its name, whatever it is
            raise ValueError(f"{name!r} is your working directory (or this host), not your chat's name. The name is for "
                             "the human: it is how they tell which of their chats your plans, messages and requests "
                             "come from. Use the title they see for this chat in their Claude app (in Claude Code: the "
                             "/rename name). If you are not sure what it is, ask them before you run hello.")
        if AUTO_NAME.match(name) or len(name) > 80:
            raise ValueError(f"{name!r} looks automatic or is too long. The name is for the human: it is how they tell "
                             "which of their chats your work comes from. Use the title they see for this chat (in "
                             "Claude Code: the /rename name); if you are not sure, ask them.")
        if req.get("was"):
            old = self.db.one("SELECT * FROM clients WHERE uid=? AND name=?", uid, req["was"])
            if old and not self.db.one("SELECT id FROM clients WHERE uid=? AND name=?", uid, name):
                self.db.x("UPDATE clients SET name=? WHERE id=?", name, old["id"])
                self.db.event("client", f"{req['was']!r} renamed to {name!r}", uid=uid)
        c = self.client(uid, name, create=True)
        if req.get("role"):
            self.db.x("UPDATE clients SET role=? WHERE id=?", req["role"], c["id"])
            c = self.db.one("SELECT * FROM clients WHERE id=?", c["id"])
        plans = self.plan_rows(c["id"])
        self.mark_seen(c, ["primer"])
        try:
            primer = self.prompt_text("primer.md")
        except OSError:
            primer = ""
        return {"client": c, "plans": plans, "primer": primer, "version": self.version(), "mode": "root" if self.root_mode else "shared-identity",
                "site": {"trees": {k: {"toolchain": v["toolchain"], "external": bool(v["external_build"])}
                                   for k, v in self.site.trees.items()},
                         "hold_max_days": self.site["hold_max_days"], "egress": self.site["egress"],
                         "packages": self.site["packages"]}}

    def op_submit(self, uid, req):
        c = self.client(uid, req.get("name"))
        if PLACEHOLDER.search(c["name"]):
            raise ValueError(f"{c['name']!r} is a placeholder, not your chat's title, and the human can't tell which "
                             "chat this plan is from. Ask the user, as its own short question, to name this chat "
                             "(in Claude Code: /rename <title>; a line 'The user named this session \"<title>\"' then "
                             f"appears), then: cq hello --name \"<title>\" --was \"{c['name']}\", and submit again.")
        spec = req["spec"]
        old = self.db.one("SELECT * FROM plans WHERE client_id=? AND name=?", c["id"], (spec or {}).get("name"))
        carried = {}
        if old and req.get("replace"):
            ran = self.db.one("SELECT count(*) n FROM attempts a JOIN tests t ON a.test_id=t.id WHERE t.plan_id=? AND "
                              "a.status NOT IN ('queued')", old["id"])["n"]
            if ran:
                raise ValueError(f"plan {old['name']} has already run tests; give the new plan another name")
            carried = (jload(old["review"], {}) or {}).get("answers", {})
            self.delete_plan(old["id"])
        pid = planmod.load_into_db(self.db, self.site, c, spec, priority=int(req.get("priority", 2)))
        rv = self.start_review(pid, c, carried)
        return {"plan_id": pid, "plan": self.plan_detail(pid), "review": rv}

    def delete_plan(self, pid):
        tids = [r["id"] for r in self.db.q("SELECT id FROM tests WHERE plan_id=?", pid)]
        for tid in tids:
            self.db.x("DELETE FROM attempts WHERE test_id=?", tid)
        self.db.x("DELETE FROM tests WHERE plan_id=?", pid)
        self.db.x("DELETE FROM builds WHERE plan_id=?", pid)
        self.db.x("DELETE FROM plans WHERE id=?", pid)

    # ------------------------------------------------------------------ review
    def start_review(self, pid, c, carried=None):
        """cq questions the submitting agent before anything runs (see review.py). Answers carried over from a
        replaced plan count when the question is the same."""
        p = self.db.one("SELECT * FROM plans WHERE id=?", pid)
        spec = jload(p["spec"])
        rcfg = spec.get("review") or {}
        if rcfg.get("skip"):
            # allowed, but on the record: the reason shows with the plan
            rv = {"questions": [], "answers": {}, "skipped": str(rcfg["skip"])}
            self.db.x("UPDATE plans SET review=? WHERE id=?", jdump(rv), pid)
            return rv
        resolved = {b["name"]: (b["tree"], b["sha"]) for b in self.db.q("SELECT * FROM builds WHERE plan_id=?", pid)}
        try:
            qs = reviewmod.questions(spec, resolved, lambda tree: planmod.tree_repo(self.site, tree))
        except Exception as e:
            # a bug in cq's review must not let a plan run unreviewed: it waits, with the error as its question
            print(f"cq-broker: review of plan {pid} failed:\n{traceback.format_exc()}", file=sys.stderr, flush=True)
            self.db.event("host", f"cq's plan review failed on plan {p['name']} ({e!r}): a cq bug, tell the tester"[:250],
                          uid=p["uid"])
            qs = [{"id": "review-error", "text": f"cq's own review failed on this plan ({e!r}), so it could not ask "
                   "its questions. This is a cq bug: tell the tester (cq msg send --to <tester> ...). Meanwhile, say "
                   "which areas your branch changes and which tests cover them, and the plan runs."}]
        answers = {q["id"]: (carried or {}).get(q["id"]) for q in qs if (carried or {}).get(q["id"])}
        for q in qs:
            a = (spec.get("review") or {}).get("answers", {}).get(q["id"])
            if a:
                answers[q["id"]] = a
        rv = {"questions": qs, "answers": answers, "peer": rcfg.get("peer"), "peer_state": None}
        self.db.x("UPDATE plans SET review=? WHERE id=?", jdump(rv), pid)
        self.advance_review(pid)
        return jload(self.db.one("SELECT review FROM plans WHERE id=?", pid)["review"])

    def advance_review(self, pid):
        p = self.db.one("SELECT * FROM plans WHERE id=?", pid)
        rv = jload(p["review"], {})
        open_q = [q for q in rv.get("questions", []) if not rv.get("answers", {}).get(q["id"])]
        if open_q:
            self.db.x("UPDATE plans SET state='review' WHERE id=?", pid)
            return
        if rv.get("peer") and rv.get("peer_state") not in ("approved", "timed-out"):
            if rv.get("peer_state") != "asked":
                self.ask_peer(p, rv)
            self.db.x("UPDATE plans SET state='peer-review' WHERE id=?", pid)
            return
        if p["state"] in ("review", "peer-review"):
            self.db.x("UPDATE plans SET state='active' WHERE id=?", pid)
            self.db.event("plan", f"plan {p['name']} reviewed: running", uid=p["uid"], plan_id=pid)

    def ask_peer(self, p, rv):
        owner = self.db.one("SELECT * FROM clients WHERE id=?", p["client_id"])
        peer = self.find_client(rv["peer"])
        if not peer:
            rv["peer_state"] = "timed-out"
            rv["peer_note"] = f"no chat named {rv['peer']!r} has run cq hello: running without a peer review"
            self.db.x("UPDATE plans SET review=? WHERE id=?", jdump(rv), p["id"])
            return
        body = (reviewmod.summary(p["name"], jload(p["spec"]), rv) +
                f"\n\nPlease review this plan. Approve it with:\n  cq approve '{owner['user']}/{owner['name']}' "
                f"{p['name']}\nor ask for changes with:\n  cq approve '{owner['user']}/{owner['name']}' {p['name']} "
                "--changes 'what is missing'\n(or reply to this message to discuss).")
        self.send_message(owner, peer, f"review request: plan {p['name']}", body, plan_id=p["id"])
        rv["peer_state"], rv["peer_asked"] = "asked", now()
        self.db.x("UPDATE plans SET review=? WHERE id=?", jdump(rv), p["id"])

    def op_answer(self, uid, req):
        """Answers to cq's questions: {question id: answer}. An answer says what you changed or why not; it is
        kept with the plan, where the user sees it."""
        c, p = self.plan_for(uid, req)
        rv = jload(p["review"], {})
        ids = {q["id"] for q in rv.get("questions", [])}
        for k, v in (req.get("answers") or {}).items():
            if k not in ids:
                raise ValueError(f"no question {k!r}; the questions are: {', '.join(sorted(ids))}")
            if len(str(v).strip()) < 10:
                raise ValueError(f"answer {k!r} is too short: say what you changed, or why not")
            rv.setdefault("answers", {})[k] = str(v).strip()
        self.db.x("UPDATE plans SET review=? WHERE id=?", jdump(rv), p["id"])
        self.advance_review(p["id"])
        p = self.db.one("SELECT * FROM plans WHERE id=?", p["id"])
        return {"state": p["state"], "review": jload(p["review"])}

    def op_approve(self, uid, req):
        """A peer chat's verdict on a plan it was asked to review."""
        me = self.client(uid, req.get("name"))
        owner = self.find_client(req.get("owner"))
        if not owner:
            raise ValueError(f"no chat {req.get('owner')!r}")
        p = self.db.one("SELECT * FROM plans WHERE client_id=? AND name=?", owner["id"], req.get("plan"))
        if not p:
            raise ValueError(f"{req.get('owner')} has no plan {req.get('plan')!r}")
        rv = jload(p["review"], {})
        if self.find_client(rv.get("peer") or "") is None or self.find_client(rv["peer"])["id"] != me["id"]:
            raise ValueError("you are not this plan's reviewer")
        if req.get("changes"):
            n = sum(1 for q in rv.get("questions", []) if q["id"].startswith("peer-")) + 1
            rv["questions"].append({"id": f"peer-{n}", "text": f"{me['name']} asks: {req['changes']}"})
            rv["peer_state"] = None
            self.send_message(me, owner, f"plan {p['name']}: changes requested", req["changes"], plan_id=p["id"])
        else:
            rv["peer_state"] = "approved"
            rv["peer_note"] = f"approved by {me['user']}/{me['name']}" + (f": {req['comment']}" if req.get("comment") else "")
            self.send_message(me, owner, f"plan {p['name']}: approved", req.get("comment") or "approved", plan_id=p["id"])
        self.db.x("UPDATE plans SET review=? WHERE id=?", jdump(rv), p["id"])
        self.advance_review(p["id"])
        return {"state": self.db.one("SELECT state FROM plans WHERE id=?", p["id"])["state"]}

    def peer_timeouts(self):
        for p in self.db.q("SELECT * FROM plans WHERE state='peer-review'"):
            rv = jload(p["review"], {})
            limit = self.site.get("peer_review_hours", 2) * 3600
            if rv.get("peer_asked") and now() - rv["peer_asked"] > limit:
                rv["peer_state"] = "timed-out"
                rv["peer_note"] = f"{rv.get('peer')} did not answer within {limit // 3600} h: running without it"
                self.db.x("UPDATE plans SET review=? WHERE id=?", jdump(rv), p["id"])
                self.advance_review(p["id"])

    # ------------------------------------------------------------------ messages between chats
    def find_client(self, who):
        """'user/name' or a name (unique across users)."""
        if not who:
            return None
        if "/" in who:
            user, _, name = who.partition("/")
            return self.db.one("SELECT * FROM clients WHERE user=? AND name=?", user, name)
        rows = self.db.q("SELECT * FROM clients WHERE name=?", who)
        if len(rows) > 1:
            raise ValueError(f"several users have a chat named {who!r}: say user/name")
        return rows[0] if rows else None

    def send_message(self, frm, to, subject, body, re_id=None, plan_id=None):
        thread = None
        if re_id:
            m = self.db.one("SELECT * FROM messages WHERE id=?", re_id)
            thread = m["thread"] or m["id"] if m else None
        mid = self.db.x("INSERT INTO messages(ts, from_client, to_client, thread, subject, body, plan_id) VALUES "
                        "(?,?,?,?,?,?,?)", now(), frm["id"], to["id"], thread, subject, body, plan_id)
        if not thread:
            self.db.x("UPDATE messages SET thread=? WHERE id=?", mid, mid)
        return mid

    def op_msg_send(self, uid, req):
        me = self.client(uid, req.get("name"))
        to = self.find_client(req.get("to"))
        if not to:
            raise ValueError(f"no chat {req.get('to')!r} has run cq hello (cq chats lists them)")
        if not (req.get("body") or "").strip():
            raise ValueError("empty message")
        subj = req.get("subject")
        if req.get("re"):
            m = self.db.one("SELECT * FROM messages WHERE id=? AND (to_client=? OR from_client=?)", int(req["re"]),
                            me["id"], me["id"])
            if not m:
                raise ValueError(f"no message {req['re']} of yours")
            subj = subj or ("re: " + m["subject"] if not m["subject"].startswith("re: ") else m["subject"])
        mid = self.send_message(me, to, subj or "(no subject)", req["body"], re_id=req.get("re"))
        return {"id": mid}

    def msg_row(self, m):
        f = self.db.one("SELECT user, name FROM clients WHERE id=?", m["from_client"])
        t = self.db.one("SELECT user, name FROM clients WHERE id=?", m["to_client"])
        return dict(m, frm=f"{f['user']}/{f['name']}", to=f"{t['user']}/{t['name']}")

    def op_msg_inbox(self, uid, req):
        me = self.client(uid, req.get("name"))
        rows = self.db.q("SELECT * FROM messages WHERE to_client=?" + (" AND read=0" if not req.get("all") else "") +
                         " ORDER BY id", me["id"])
        out = [self.msg_row(m) for m in rows]
        if not req.get("peek"):
            self.db.x("UPDATE messages SET read=? WHERE to_client=? AND read=0", now(), me["id"])
        return {"messages": out}

    def op_msg_thread(self, uid, req):
        me = self.client(uid, req.get("name"))
        if not str(req.get("id") or "").isdigit():
            raise ValueError("msg thread needs a message number: cq msg thread N")
        m = self.db.one("SELECT * FROM messages WHERE id=? AND (to_client=? OR from_client=?)", int(req["id"]), me["id"],
                        me["id"])
        if not m:
            raise ValueError("no such message of yours")
        return {"messages": [self.msg_row(x) for x in self.db.q("SELECT * FROM messages WHERE thread=? ORDER BY id",
                                                                 m["thread"])]}

    def op_chats(self, uid, req):
        return {"chats": self.db.q("SELECT user, name, role, last_seen FROM clients ORDER BY last_seen DESC")}

    # ------------------------------------------------------------------ feature requests
    def tester(self):
        """The tester agent that is running: a chat with role tester, seen in the last hour."""
        return self.db.one("SELECT * FROM clients WHERE role='tester' AND last_seen>? ORDER BY last_seen DESC",
                           now() - 3600)

    def op_feature_request(self, uid, req):
        me = self.client(uid, req.get("name"))
        title, body = (req.get("title") or "").strip(), (req.get("body") or "").strip()
        if len(title) < 8 or len(body) < 30:
            raise ValueError("give a --title, and a body that says what you need and why (what you couldn't do)")
        fid = self.db.x("INSERT INTO features(ts, client_id, title, body, updated) VALUES (?,?,?,?,?)", now(), me["id"],
                        title, body, now())
        t = self.tester()
        if t:
            self.send_message(me, t, f"feature request #{fid}: {title}", body + f"\n\n(cq feature list -v; ask your "
                              f"human before you implement it: cq feature approve {fid} --note 'approved by <who>')")
        self.db.event("feature", f"{me['user']}/{me['name']} requested feature #{fid}: {title}", uid=uid)
        return {"id": fid, "tester": f"{t['user']}/{t['name']}" if t else None}

    def op_feature_list(self, uid, req):
        me = self.client(uid, req.get("name"))
        rows = self.db.q("SELECT f.*, c.user, c.name cname FROM features f JOIN clients c ON f.client_id=c.id " +
                         ("" if req.get("all") else "WHERE f.state NOT IN ('done','declined') ") + "ORDER BY f.id")
        return {"features": [dict(r, frm=f"{r['user']}/{r['cname']}", notes=jload(r["notes"], [])) for r in rows]}

    FEATURE_STATES = {"approve": "approved", "start": "in-progress", "done": "done", "decline": "declined", "note": None}

    def op_feature_update(self, uid, req):
        """The tester moves a request along. 'approve' records the human's permission: the tester must have it
        (from its human, in its chat) before it implements anything."""
        me = self.client(uid, req.get("name"))
        if me.get("role") != "tester":
            raise ValueError("only the tester agent (cq hello --role tester) updates feature requests")
        f = self.db.one("SELECT * FROM features WHERE id=?", int(req["id"] or 0))
        if not f:
            raise ValueError(f"no feature request #{req.get('id')}")
        act = req.get("action")
        note = (req.get("note") or "").strip()
        if act == "approve" and len(note) < 8:
            raise ValueError("say who gave permission: --note 'approved by <the human>, <when>'")
        if act in ("start", "done") and f["state"] not in ("approved", "in-progress"):
            raise ValueError(f"#{f['id']} is {f['state']}: it needs its human's approval first (cq feature approve)")
        state = self.FEATURE_STATES[act] or f["state"]
        notes = jload(f["notes"], []) + [f"{time.strftime('%m-%d %H:%M', time.gmtime())} {act}: {note}".strip()]
        self.db.x("UPDATE features SET state=?, notes=?, updated=? WHERE id=?", state, jdump(notes), now(), f["id"])
        owner = self.db.one("SELECT * FROM clients WHERE id=?", f["client_id"])
        self.send_message(me, owner, f"feature #{f['id']} ({f['title']}): {state}", note or state)
        self.db.event("feature", f"feature #{f['id']} {state}: {note[:100]}", uid=uid)
        return {"state": state}

    # ------------------------------------------------------------------ priority, eta
    def op_priority(self, uid, req):
        _, p = self.plan_for(uid, req)
        pr = int(req["priority"])
        if not 0 <= pr <= 4:
            raise ValueError("priority is 0 (urgent) .. 4 (background)")
        self.db.x("UPDATE plans SET priority=? WHERE id=?", pr, p["id"])
        self.db.x("UPDATE tests SET priority=? WHERE plan_id=?", pr, p["id"])
        return {"priority": pr}

    def op_eta(self, uid, req):
        """A rough forecast: queued attempts in dispatch order on max_steps slots, each lasting what that test
        took last time (else the median of its kind), running ones finishing on the same estimate."""
        hist = {}
        for r in self.db.q("SELECT t.name, t.kind, a.started, a.ended FROM attempts a JOIN tests t ON a.test_id=t.id "
                           "WHERE a.ended IS NOT NULL AND a.started IS NOT NULL AND a.status IN ('passed','failed')"):
            hist.setdefault(("n", r["name"]), []).append(r["ended"] - r["started"])
            hist.setdefault(("k", r["kind"]), []).append(r["ended"] - r["started"])

        def est(name, kind):
            v = hist.get(("n", name)) or hist.get(("k", kind)) or [600]
            return sorted(v)[len(v) // 2]
        slots = []
        for key, r in self.running.items():
            if key[0] == "a":
                a = self.db.one("SELECT t.name, t.kind FROM attempts a JOIN tests t ON a.test_id=t.id WHERE a.id=?", key[1])
                slots.append(r["started"] + est(a["name"], a["kind"]))
            else:
                slots.append(r["started"] + 1800)
        slots += [now()] * max(0, self.site["max_steps"] - len(slots))
        slots.sort()
        queued = self.db.q("SELECT a.*, t.name tname, t.kind, t.priority tprio, t.plan_id FROM attempts a JOIN tests t "
                           "ON a.test_id=t.id JOIN plans p ON t.plan_id=p.id WHERE a.status='queued' AND "
                           "p.state='active' ORDER BY t.priority, a.queued")
        _, p = self.plan_for(uid, req) if req.get("plan") else (None, None)
        out = []
        for a in queued:
            start = max(slots[0], now())
            end = start + est(a["tname"], a["kind"])
            slots[0] = end
            slots.sort()
            if p is None or a["plan_id"] == p["id"]:
                out.append({"test": a["tname"], "start": start, "end": end})
        return {"eta": out, "done": max([o["end"] for o in out], default=now())}

    def op_plans(self, uid, req):
        c = self.client(uid, req.get("name"))
        return {"plans": self.plan_rows(c["id"])}

    def op_plan(self, uid, req):
        _, p = self.plan_for(uid, req)
        return {"plan": self.plan_detail(p["id"])}

    def op_rerun(self, uid, req):
        _, p = self.plan_for(uid, req)
        names = req.get("tests") or []
        tests = self.db.q("SELECT * FROM tests WHERE plan_id=? AND base_of IS NULL", p["id"])
        if req.get("failed"):
            tests = [t for t in tests if t["status"] in ("failed", "error", "timeout", "blocked", "flaky")]
        elif names:
            sel = [t for t in tests if t["name"] in names or any(t["name"].startswith(n + "/") for n in names)]
            missing = [n for n in names if not any(t["name"] == n or t["name"].startswith(n + "/") for t in tests)]
            if missing:
                raise ValueError(f"no such tests in {p['name']}: {', '.join(missing)}")
            tests = sel
        else:
            raise ValueError("name tests to re-run, or --failed")
        build_id = None
        if req.get("build"):
            b = self.db.one("SELECT * FROM builds WHERE plan_id=? AND name=?", p["id"], req["build"])
            if not b:
                raise ValueError(f"no build {req['build']!r} in {p['name']}")
            build_id = b["id"]
        times = max(1, min(int(req.get("times", 1)), 50))
        out = []
        # a re-run of a test whose build failed retries the build (the agent may have fixed the host or the ref)
        for bid in {build_id or t["build_id"] for t in tests}:
            self.db.x("UPDATE builds SET status='pending', summary=NULL WHERE id=? AND status='failed'", bid)
        for t in tests:
            if req.get("reset_history"):
                # earlier attempts failed for reasons now fixed (the plan, the harness): they no longer count
                # towards 'flaky'
                nxt = (self.db.one("SELECT max(n) m FROM attempts WHERE test_id=?", t["id"])["m"] or 0) + 1
                self.db.x("UPDATE tests SET hist_from=? WHERE id=?", nxt, t["id"])
            if req.get("alone"):
                self.db.x("UPDATE tests SET alone=1 WHERE id=?", t["id"])
            for _ in range(times):
                out.append(self.queue_attempt(t, build_id or t["build_id"]))
        self.db.event("rerun", f"re-run of {len(tests)} tests x{times}", uid=uid, plan_id=p["id"])
        return {"queued": out}

    def op_rebuild(self, uid, req):
        """Point a build at a new ref (the agent pushed a fix) and queue its tests again."""
        _, p = self.plan_for(uid, req)
        b = self.db.one("SELECT * FROM builds WHERE plan_id=? AND name=?", p["id"], req.get("build"))
        if not b:
            raise ValueError(f"no build {req.get('build')!r} in {p['name']}")
        # the build's ref, or --ref, may be one of the plan's aliases (refs: {base: <git ref>}): the builds table keeps
        # the alias, so resolve it through the plan's refs
        ref = req.get("ref") or b["ref"]
        aliases = jload(p["spec"]).get("refs") or {}
        sha = planmod.resolve(self.site, b["tree"], aliases.get(ref, ref))
        r = self.running.get(("b", b["id"]))
        if r:
            # a build of the old ref is still running: stop it, and never let its result stand for the new ref
            r["superseded"] = True
            if r.get("unit"):
                subprocess.run(["systemctl", "stop", "--no-block", r["unit"] + ".service"], capture_output=True)
            if r.get("proc") is not None:
                terminate(r["proc"])
        self.db.x("UPDATE builds SET sha=?, ref=?, status='pending', path=NULL, summary=NULL WHERE id=?",
                  sha, ref, b["id"])
        n = 0
        if not req.get("no_rerun"):
            for t in self.db.q("SELECT * FROM tests WHERE build_id=? AND base_of IS NULL", b["id"]):
                self.queue_attempt(t, b["id"])
                n += 1
        self.db.event("rebuild", f"build {b['name']} now {sha[:11]}; {n} tests queued", uid=uid, plan_id=p["id"])
        return {"sha": sha, "requeued": n}

    def op_cancel(self, uid, req):
        _, p = self.plan_for(uid, req)
        rows = self.db.q("SELECT a.id FROM attempts a JOIN tests t ON a.test_id=t.id WHERE t.plan_id=? AND "
                         "a.status IN ('queued','starting','running')" + (" AND t.name=?" if req.get("test") else ""),
                         p["id"], *([req["test"]] if req.get("test") else []))
        for r in rows:
            self.cancel_attempt(r["id"])
        stopped = []
        if not req.get("test"):
            self.db.x("UPDATE plans SET state='cancelled' WHERE id=?", p["id"])
            # and the plan's running builds: with nothing left to wait for them, they would hold the build slot
            # (max_builds) for an hour or more. Build rows are per plan, so no other plan's test waits on these; a
            # plan that needs the same commit builds it again when its turn comes.
            for b in self.db.q("SELECT * FROM builds WHERE plan_id=? AND status='building'", p["id"]):
                r = self.running.get(("b", b["id"]))
                if not r:
                    continue
                r["cancelled"] = True
                if r.get("unit"):
                    subprocess.run(["systemctl", "stop", "--no-block", r["unit"] + ".service"], capture_output=True)
                if r.get("proc") is not None:
                    terminate(r["proc"])
                stopped.append(b["name"])
        try:
            c = self.client(uid, req.get("name"))
            who = f"{c['user']}/{c['name']}"
        except ValueError:
            who = f"uid {uid}"
        what = f"{p['name']}/{req['test']}" if req.get("test") else p["name"]
        self.db.event("plan", f"{what} cancelled by {who}: {len(rows)} queued or running attempt(s) stopped"
                      + (f", and build(s) {', '.join(stopped)}" if stopped else ""), uid=p["uid"], plan_id=p["id"])
        return {"cancelled": len(rows), "builds_stopped": stopped}

    def op_attempt(self, uid, req):
        """Where an attempt's files are, for the client to read with its own permissions."""
        _, p = self.plan_for(uid, req)
        t = self.db.one("SELECT * FROM tests WHERE plan_id=? AND name=?", p["id"], req.get("test"))
        if not t:
            b = self.db.one("SELECT * FROM builds WHERE plan_id=? AND name=?", p["id"], req.get("test"))
            if b:
                return {"build": b, "dir": self.build_log_dir(b)}
            raise ValueError(f"no test or build {req.get('test')!r} in {p['name']}")
        q = "SELECT * FROM attempts WHERE test_id=? " + ("AND n=? " if req.get("attempt") else "") + "ORDER BY n DESC LIMIT 1"
        a = self.db.one(q, t["id"], *([int(req["attempt"])] if req.get("attempt") else []))
        return {"test": t, "attempt": a}

    def op_hold(self, uid, req):
        c = self.client(uid, req.get("name"))
        days = float(req.get("days", 3))
        if days <= 0 or days > self.site["hold_max_days"]:
            raise ValueError(f"a hold lasts up to {self.site['hold_max_days']} days")
        until = now() + days * 86400
        why = (req.get("why") or "").strip()
        if not why:
            raise ValueError("say why (--why): other users see it in cq top")
        _, p = self.plan_for(uid, req)
        if req.get("what") == "build":
            n = self.db.x("UPDATE builds SET hold_until=?, hold_by=?, hold_why=? WHERE plan_id=? AND name=?",
                          until, c["name"], why, p["id"], req["target"])
        else:
            sql = ("UPDATE attempts SET hold_until=?, hold_by=?, hold_why=? WHERE test_id IN "
                   "(SELECT id FROM tests WHERE plan_id=?" + (" AND (name=? OR name LIKE ?)" if req.get("target") else "")
                   + ")" + (" AND n=?" if req.get("attempt") else ""))
            args = [until, c["name"], why, p["id"]]
            if req.get("target"):
                args += [req["target"], req["target"] + "/%"]
            if req.get("attempt"):
                args.append(int(req["attempt"]))
            self.db.x(sql, *args)
            if not req.get("attempt"):
                hs = [h for h in self.plan_holds(p["id"]) if h["until"] > now()]
                hs.append({"target": req.get("target"), "until": until, "by": c["name"], "why": why})
                self.db.x("INSERT OR REPLACE INTO kv(k, v) VALUES (?, ?)", f"holds:{p['id']}", jdump(hs))
        self.db.event("hold", f"{c['name']} holds {req.get('what', 'logs')} {p['name']}/{req.get('target') or '*'} "
                      f"until {time.strftime('%Y-%m-%d %H:%M', time.gmtime(until))} UTC: {why}", uid=uid, plan_id=p["id"])
        return {"until": until}

    def plan_holds(self, pid):
        return jload((self.db.one("SELECT v FROM kv WHERE k=?", f"holds:{pid}") or {}).get("v"), []) or []

    def held_until(self, pid, tname):
        """The latest plan or test hold that covers a test of a plan (0 if none)."""
        return max([h["until"] for h in self.plan_holds(pid)
                    if not h.get("target") or tname == h["target"] or tname.startswith(h["target"] + "/")] or [0])

    def op_release(self, uid, req):
        c = self.client(uid, req.get("name"))
        _, p = self.plan_for(uid, req)
        self.db.x("DELETE FROM kv WHERE k=?", f"holds:{p['id']}")
        self.db.event("hold", f"{c['name']} released the holds on {p['name']}", uid=uid, plan_id=p["id"])
        self.db.x("UPDATE attempts SET hold_until=0 WHERE test_id IN (SELECT id FROM tests WHERE plan_id=?)", p["id"])
        self.db.x("UPDATE builds SET hold_until=0 WHERE plan_id=?", p["id"])
        return {}

    def op_clean(self, uid, req):
        """Anyone may clean anything that is not held and not needed. Deleting is not reading."""
        c = self.client(uid, req.get("name"))
        what = req.get("what")
        dry = bool(req.get("dry_run"))
        if what == "builds":
            items = self.cleanable_builds(req)
        elif what == "logs":
            items = self.cleanable_logs(req)
        else:
            raise ValueError("clean builds | clean logs")
        freed = 0
        done = []
        for it in items:
            sz = du(it["path"])
            if not dry:
                self.delete_item(it, by=c["name"])
            freed += sz
            done.append({"what": it["kind"], "owner": it["owner"], "path": it["path"], "bytes": sz})
        return {"items": done, "freed": freed, "dry_run": dry}

    PKG = re.compile(r"^(dnf|pip):([A-Za-z0-9][A-Za-z0-9._+-]{0,80})(==[A-Za-z0-9._+-]{1,40})?$")

    def op_pkg(self, uid, req):
        """Install a host package for a chat (site policy 'free': any user may). Only `dnf install <name>` or
        `pip install <name>`: fixed commands with validated names, never a client-supplied command line. Runs in
        the background (a slow dnf must not block the queue); the result is an event and in cq pkg history."""
        c = self.client(uid, req.get("name"))
        if self.site["packages"] != "free":
            raise ValueError(f"this site's package policy is {self.site['packages']!r}: ask the host's admin")
        if not self.root_mode:
            raise ValueError("installing packages needs the root broker (this one runs in shared-identity mode)")
        why = (req.get("why") or "").strip()
        if not why:
            raise ValueError("say why (--why): every install is shown to all users")
        specs = req.get("packages") or []
        for sp in specs:
            if not self.PKG.match(sp):
                raise ValueError(f"{sp!r}: give dnf:<name> or pip:<name>[==<version>]")
        if not specs:
            raise ValueError("name the packages: dnf:<name> pip:<name>")

        def work():
            for sp in specs:
                mgr, _, name = sp.partition(":")
                cmd = ["dnf", "-y", "install", name] if mgr == "dnf" else [sys.executable, "-m", "pip", "install", name]
                try:
                    r = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
                    ok, tail = r.returncode == 0, (r.stdout + r.stderr).strip().splitlines()[-1:] or [""]
                except subprocess.TimeoutExpired:
                    ok, tail = False, ["timed out"]
                with self.lock:
                    self.db.event("host", f"{c['user']}/{c['name']} {'installed' if ok else 'FAILED to install'} "
                                  f"{sp} ({why}): {tail[0][:150]}", uid=uid)
        threading.Thread(target=work, daemon=True).start()
        return {"started": specs}

    def op_pkg_history(self, uid, req):
        return {"events": self.db.q("SELECT * FROM events WHERE kind='host' ORDER BY id DESC LIMIT 100")}

    def op_events(self, uid, req):
        c = self.client(uid, req.get("name"))
        since = float(req.get("since", 0))
        rows = self.db.q("SELECT e.* FROM events e LEFT JOIN plans p ON e.plan_id=p.id WHERE e.ts>? AND "
                         "(p.client_id=? OR e.plan_id IS NULL AND e.uid=?) ORDER BY e.id", since, c["id"], uid)
        return {"events": rows, "now": now()}

    def op_top_data(self, uid, req):
        """A structured snapshot for cq top: host, running steps, the queue in dispatch order (with why each entry
        waits and when it should start), plans by chat (other users' as summaries only), recent events."""
        df = shutil.disk_usage(self.site.disk_path)
        try:
            load = os.getloadavg()
            mem = {l.split(":")[0]: int(l.split()[1]) for l in open("/proc/meminfo") if l.split(":")[0] in
                   ("MemAvailable", "MemTotal")}
        except OSError:
            load, mem = (0, 0, 0), {}
        v = self.version()
        t = self.tester()
        eta = {}
        try:
            for e in self.op_eta(uid, {"name": None})["eta"]:
                eta.setdefault(e["test"], e)
        except Exception:
            pass
        running = []
        for key, r in self.running.items():
            if key[0] == "a":
                a = self.db.one("SELECT a.n, t.name tname, t.kind, p.name pname, c.user, c.name cname FROM attempts a "
                                "JOIN tests t ON a.test_id=t.id JOIN plans p ON t.plan_id=p.id JOIN clients c ON "
                                "p.client_id=c.id WHERE a.id=?", key[1])
                if a:
                    running.append({"what": f"{a['pname']}/{a['tname']}", "kind": a["kind"], "n": a["n"],
                                    "chat": f"{a['user']}/{a['cname']}", "since": r["started"], "mine": r["uid"] == uid})
            else:
                b = self.db.one("SELECT b.name, b.tree, b.sha, p.name pname, c.user, c.name cname FROM builds b JOIN "
                                "plans p ON b.plan_id=p.id JOIN clients c ON p.client_id=c.id WHERE b.id=?", key[1])
                if b:
                    running.append({"what": f"{b['pname']}/build {b['name']}", "kind": f"build {b['tree']} "
                                    f"{b['sha'][:9]}", "chat": f"{b['user']}/{b['cname']}", "since": r["started"],
                                    "mine": r["uid"] == uid})
        queued = self.db.q(
            "SELECT a.*, t.priority tprio, t.alone, t.kind, t.plan_id, t.spec tspec, t.name tname, t.stage, p.state pstate, "
            "p.name pname, c.user, c.name cname FROM attempts a JOIN tests t ON a.test_id=t.id JOIN plans p ON "
            "t.plan_id=p.id JOIN clients c ON p.client_id=c.id WHERE a.status='queued' AND p.state!='cancelled'")
        per_uid = {}
        for r in self.running.values():
            per_uid[r["uid"]] = per_uid.get(r["uid"], 0) + 1
        queued.sort(key=lambda a: (a["pstate"] in ("review", "peer-review"),
                                   per_uid.get(a["uid"], 0) / self.shares(a["uid"]), a["tprio"], a["queued"]))
        # an alone test gates everything: one that runs has the host; one that waits (first in dispatch order with
        # anything running) holds back every entry after it, builds included (see dispatch)
        alone_now = next((self.holder_name(k) for k, r in self.running.items() if r.get("alone") and k[0] == "a"), None)
        blocker, behind = None, set()
        if not alone_now and self.running:
            for a in sorted((a for a in queued if a["pstate"] not in ("review", "peer-review")),
                            key=lambda a: (per_uid.get(a["uid"], 0) / self.shares(a["uid"]), a["tprio"], a["queued"])):
                if blocker:
                    behind.add(a["id"])
                elif a["alone"]:
                    blocker = f"{a['pname']}/{a['tname']}"
        queue = []
        for a in queued:
            why = ""
            if a["pstate"] in ("review", "peer-review"):
                why = "plan waits for review answers" if a["pstate"] == "review" else "plan waits for its peer reviewer"
            elif alone_now:
                why = f"the alone test {alone_now} has the host; nothing starts, builds included, until it ends"
            elif a["id"] in behind:
                why = f"behind the alone test {blocker}, which waits for the host to empty; nothing jumps it"
            elif a["build_id"]:
                b = self.db.one("SELECT status, name FROM builds WHERE id=?", a["build_id"])
                if b and b["status"] != "ready":
                    why = f"build {b['name']} {b['status']}"
                    if b["status"] == "pending" and (a["summary"] or "").startswith("waiting:"):
                        why = a["summary"][9:]
            if not why and a["stage"] and a["n"] == 1:
                earlier = self.db.one("SELECT count(*) n FROM tests WHERE plan_id=? AND stage<? AND base_of IS NULL AND "
                                      "status IN ('queued','running','pending')", a["plan_id"], a["stage"])["n"]
                if earlier:
                    why = f"stage {a['stage']}: earlier stages first"
            if not why and a["alone"]:
                why = "alone: waits for the host to empty"
            if not why and a["summary"] and a["summary"].startswith("waiting:"):
                why = a["summary"][9:]
            e = eta.get(a["tname"])
            queue.append({"what": f"{a['pname']}/{a['tname']}", "kind": a["kind"], "n": a["n"], "prio": a["tprio"],
                          "chat": f"{a['user']}/{a['cname']}", "why": why, "start": e["start"] if e else None,
                          "end": e["end"] if e else None, "mine": a["uid"] == uid})
        plans = []
        for p in self.db.q("SELECT p.*, c.user, c.name cname FROM plans p JOIN clients c ON p.client_id=c.id WHERE "
                           "p.state NOT IN ('done','cancelled') OR p.created>? ORDER BY p.id DESC LIMIT 40",
                           now() - 86400):
            tests = self.db.q("SELECT * FROM tests WHERE plan_id=? ORDER BY id", p["id"])
            cnt = {}
            for x in tests:
                if not x["base_of"]:
                    cnt[x["status"]] = cnt.get(x["status"], 0) + 1
            rv = jload(p["review"], {})
            item = {"plan": p["name"], "chat": f"{p['user']}/{p['cname']}", "state": p["state"], "prio": p["priority"],
                    "counts": cnt, "mine": p["uid"] == uid, "goal": p["goal"],
                    "open_q": len([q for q in rv.get("questions", []) if not rv.get("answers", {}).get(q["id"])])}
            if p["uid"] == uid:
                item["tests"] = []
                for x in tests:
                    a = self.db.one("SELECT * FROM attempts WHERE test_id=? ORDER BY n DESC LIMIT 1", x["id"])
                    item["tests"].append({"name": x["name"], "status": x["status"], "kind": x["kind"],
                                          "base": bool(x["base_of"]), "verdict": self.verdict(x),
                                          "n": a["n"] if a else 0, "summary": (a or {}).get("summary") or "",
                                          "dur": (a["ended"] - a["started"]) if a and a["ended"] and a["started"] else None})
            plans.append(item)
        chats = []
        for c in self.db.q("SELECT * FROM clients WHERE uid!=0 ORDER BY last_seen DESC LIMIT 12"):
            op = self.db.one("SELECT count(*) n FROM plans WHERE client_id=? AND state NOT IN ('done','cancelled')",
                             c["id"])["n"]
            unread = self.db.one("SELECT count(*) n FROM messages WHERE to_client=? AND read=0", c["id"])["n"]
            chats.append({"chat": f"{c['user']}/{c['name']}", "open": op, "unread": unread if c["uid"] == uid else 0,
                          "role": c.get("role"), "seen": c["last_seen"]})
        ev = self.db.q("SELECT e.*, p.name pname, c.user, c.name cname FROM events e LEFT JOIN plans p ON e.plan_id=p.id "
                       "LEFT JOIN clients c ON p.client_id=c.id WHERE e.uid=? OR e.kind IN ('clean','host','feature') "
                       "ORDER BY e.id DESC LIMIT 30", uid)
        nf = self.db.one("SELECT count(*) n FROM features WHERE state NOT IN ('done','declined')")["n"]
        feats = [{"id": f["id"], "title": f["title"], "state": f["state"], "chat": f"{f['user']}/{f['cname']}",
                  "ts": f["ts"], "updated": f["updated"]}
                 for f in self.db.q("SELECT f.*, c.user, c.name cname FROM features f JOIN clients c ON "
                                    "f.client_id=c.id WHERE f.state NOT IN ('done','declined') OR f.updated>? "
                                    "ORDER BY f.id", now() - 86400)]
        return {"features": feats, "me_user": self.user_ids(uid)[2], "host": socket.gethostname(), "now": now(), "version": v["short"], "mode": "root" if self.root_mode
                else "shared-identity", "load": load, "ncpu": os.cpu_count(), "mem_avail_gb":
                mem.get("MemAvailable", 0) / 2**20, "free_gb": df.free / 2**30, "floor_gb": self.site["min_free_gb"],
                "max_steps": self.site["max_steps"], "running": running, "queue": queue, "plans": plans,
                "chats": chats, "tester": f"{t['user']}/{t['name']}" if t else None, "features_open": nf,
                "events": [{"ts": e["ts"], "kind": e["kind"], "text": e["text"], "chat": f"{e['user']}/{e['cname']}"
                            if e.get("user") else ""} for e in reversed(ev)]}

    def op_top(self, uid, req):
        return {"text": self.top_text(uid, req.get("name"), all_=bool(req.get("all")))}

    # ------------------------------------------------------------------ views
    def plan_rows(self, cid):
        out = []
        for p in self.db.q("SELECT * FROM plans WHERE client_id=? ORDER BY id", cid):
            st = self.db.q("SELECT status, count(*) n FROM tests WHERE plan_id=? AND base_of IS NULL GROUP BY status",
                           p["id"])
            out.append({"name": p["name"], "goal": p["goal"], "state": p["state"], "created": p["created"],
                        "tests": {r["status"]: r["n"] for r in st}})
        return out

    def plan_detail(self, pid):
        p = self.db.one("SELECT * FROM plans WHERE id=?", pid)
        builds = self.db.q("SELECT id, name, tree, ref, sha, flavour, status, path, summary, hold_until, deleted "
                           "FROM builds WHERE plan_id=?", pid)
        tests = []
        for t in self.db.q("SELECT * FROM tests WHERE plan_id=? ORDER BY id", pid):
            atts = self.db.q("SELECT id, n, status, summary, counts, started, ended, sha, failure, dir, logs_deleted, "
                             "hold_until FROM attempts WHERE test_id=? ORDER BY n", t["id"])
            for a in atts:
                a["counts"] = jload(a["counts"], {})
            base = self.db.one("SELECT name, status FROM tests WHERE base_of=?", t["id"])
            tests.append({"name": t["name"], "kind": t["kind"], "status": t["status"], "expect": t["expect"],
                          "compare_with": t["compare_with"], "base_of": t["base_of"], "verdict": self.verdict(t),
                          "build": next((b["name"] for b in builds if b["id"] == t["build_id"]), None),
                          "attempts": atts, "base_test": base})
        return {"name": p["name"], "goal": p["goal"], "state": p["state"], "builds": builds, "tests": tests,
                "priority": p["priority"], "review": jload(p["review"], {})}

    def verdict(self, t):
        if t["base_of"] or t["status"] not in ("failed", "error", "timeout"):
            return None
        b = self.db.one("SELECT * FROM tests WHERE base_of=?", t["id"])
        if not t["compare_with"]:
            return None
        if not b or b["status"] in ("queued", "running", "pending"):
            return "base-pending"
        return f"same-on-{t['compare_with']}" if b["status"] in ("failed", "error", "timeout") else "new"

    def top_text(self, uid, name=None, all_=False):
        out = []
        df = shutil.disk_usage(self.site.disk_path)
        run = list(self.running.values())
        q = self.db.one("SELECT count(*) n FROM attempts WHERE status='queued'")["n"]
        out.append(f"cq @ {socket.gethostname()}  {time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime())} UTC  "
                   f"[{'root' if self.root_mode else 'shared-identity'}]  running {len(run)}/{self.site['max_steps']}  "
                   f"queued {q}  free {df.free // 2**30} GB (floor {self.site['min_free_gb']})")
        out.append("")
        clients = self.db.q("SELECT c.*, (SELECT max(created) FROM plans WHERE client_id=c.id) last FROM clients c "
                            "ORDER BY last DESC")
        for c in clients:
            mine = c["uid"] == uid
            plans = self.db.q("SELECT * FROM plans WHERE client_id=? AND (state='active' OR created>?) ORDER BY id",
                              c["id"], now() - 2 * 86400)
            if not plans:
                continue
            if name and not all_ and not (mine and c["name"] == name):
                continue
            unread = self.db.one("SELECT count(*) n FROM messages WHERE to_client=? AND read=0", c["id"])["n"]
            out.append(f"{c['user']} / {c['name']}" + (f"   [{unread} unread message(s): cq msg inbox]" if unread and mine
                                                         else ""))
            for p in plans:
                tests = self.db.q("SELECT * FROM tests WHERE plan_id=? ORDER BY id", p["id"])
                cnt = {}
                for t in tests:
                    if not t["base_of"]:
                        cnt[t["status"]] = cnt.get(t["status"], 0) + 1
                summ = "  ".join(f"{k} {v}" for k, v in sorted(cnt.items()))
                rv = jload(p["review"], {})
                open_q = [q["id"] for q in rv.get("questions", []) if not rv.get("answers", {}).get(q["id"])]
                extra = ""
                if p["state"] == "review":
                    extra = f"  waiting for answers to {len(open_q)} question(s): cq show {p['name']}"
                elif p["state"] == "peer-review":
                    extra = f"  waiting for {rv.get('peer')}'s review"
                out.append(f"  {p['name']}  [{p['state']}]  {summ}{extra}")
                if not mine:
                    continue        # other users: metadata only
                for b in self.db.q("SELECT * FROM builds WHERE plan_id=?", p["id"]):
                    if b["status"] != "ready":
                        out.append(f"    build {b['name']:<14} {b['status']:<9} {b['sha'][:11]}  {b['summary'] or ''}"[:150])
                for t in tests:
                    a = self.db.one("SELECT * FROM attempts WHERE test_id=? ORDER BY n DESC LIMIT 1", t["id"])
                    v = self.verdict(t)
                    mark = {"passed": "ok ", "failed": "FAIL", "known-fail": "KNWN", "skipped": "skip", "error": "ERR", "timeout": "TIME", "flaky": "FLKY",
                            "running": "run ", "queued": "... ", "blocked": "BLK ", "cancelled": "cxl "}.get(t["status"], t["status"][:4])
                    n = a["n"] if a else 0
                    s = (a["summary"] or "") if a else ""
                    hold = "  [held]" if a and a["hold_until"] > now() else ""
                    indent = "      " if t["base_of"] else "    "
                    out.append(f"{indent}{mark:<4} {t['name'][:44]:<44} #{n} {s[:60]}{'  (' + v + ')' if v else ''}{hold}"[:160])
            out.append("")
        t = self.tester()
        nf = self.db.one("SELECT count(*) n FROM features WHERE state NOT IN ('done','declined')")["n"]
        if t or nf:
            out.append(f"tester: {t['user'] + '/' + t['name'] if t else 'none running'}; open feature requests: {nf}"
                       + ("  (cq feature list)" if nf else ""))
            out.append("")
        holds = self.db.q("SELECT 'logs' w, t.name tname, a.hold_by, a.hold_why, a.hold_until FROM attempts a JOIN tests t "
                          "ON a.test_id=t.id WHERE a.hold_until>? UNION ALL SELECT 'build', name, hold_by, hold_why, "
                          "hold_until FROM builds WHERE hold_until>?", now(), now())
        if holds:
            out.append("holds:")
            seen = set()
            for h in holds:
                k = (h["w"], h["tname"], h["hold_by"])
                if k in seen:
                    continue
                seen.add(k)
                out.append(f"  {h['w']} {h['tname']} by {h['hold_by']} until "
                           f"{time.strftime('%m-%d %H:%M', time.gmtime(h['hold_until']))}: {h['hold_why']}"[:150])
        ev = self.db.q("SELECT e.*, c.name cname FROM events e LEFT JOIN plans p ON e.plan_id=p.id LEFT JOIN clients c "
                       "ON p.client_id=c.id WHERE e.uid=? OR e.kind IN ('clean','host') ORDER BY e.id DESC LIMIT 8", uid)
        if ev:
            out.append("recent:")
            for e in reversed(ev):
                out.append(f"  {fmt_t(e['ts'])} {e['text']}"[:150])
        return "\n".join(out)

    # ------------------------------------------------------------------ queue mechanics
    def queue_attempt(self, t, build_id):
        n = (self.db.one("SELECT max(n) m FROM attempts WHERE test_id=?", t["id"])["m"] or 0) + 1
        uid = self.db.one("SELECT uid FROM plans WHERE id=?", t["plan_id"])["uid"]
        aid = self.db.x("INSERT INTO attempts(test_id, n, uid, build_id, status, queued, hold_until) VALUES "
                        "(?,?,?,?,?,?,?)", t["id"], n, uid, build_id, "queued", now(), self.held_until(t["plan_id"], t["name"]))
        self.db.x("UPDATE tests SET status='queued' WHERE id=?", t["id"])
        self.db.x("UPDATE plans SET state='active' WHERE id=?", t["plan_id"])
        return {"test": t["name"], "attempt": n}

    def cancel_attempt(self, aid):
        key = ("a", aid)
        r = self.running.get(key)
        if r:
            r["cancelled"] = True
            if r.get("unit"):
                subprocess.run(["systemctl", "stop", "--no-block", r["unit"] + ".service"], capture_output=True)
            if r["proc"] is not None:
                terminate(r["proc"])
        else:
            self.db.x("UPDATE attempts SET status='cancelled', ended=? WHERE id=? AND status='queued'", now(), aid)
            a = self.db.one("SELECT test_id FROM attempts WHERE id=?", aid)
            self.refresh_test(a["test_id"])

    def shares(self, uid):
        try:
            user = pwd.getpwuid(uid).pw_name
        except KeyError:
            user = str(uid)
        sh = self.site["shares"] or {}
        return float(sh.get(user, sh.get(str(uid), 1)))

    def tick(self):
        with self.lock:
            self.reap()
            self.auto_clean()
            self.peer_timeouts()
            self.dispatch()
        self.refresh_intake()
        self.auto_upgrade()
        self.wake_chats()

    last_wake_scan = 0
    last_floor_warn = 0
    floor_need = 0              # GB a build waiting on the floor needs on top of it (auto_clean cleans for that too)

    def build_estimate(self, b):
        """GB a new build of b's tree may write: the size of the last one of the same tree, flavour and options
        (other options can differ by GBs: debug info), else the site's build_estimate_gb."""
        r = self.db.one("SELECT size_gb FROM builds WHERE tree=? AND flavour=? AND COALESCE(opts,'')=? AND size_gb>0 "
                        "ORDER BY built DESC LIMIT 1", b["tree"], b["flavour"], b.get("opts") or "")
        return float(r["size_gb"]) if r else float(self.site["build_estimate_gb"])

    def floor_room(self, b):
        """(fits, free GB, this build's GB, GB held for running builds): a build starts only if the disk stays above
        the floor once it and the builds already running have written what they may write."""
        free = shutil.disk_usage(self.site.disk_path).free / 2**30
        est = self.build_estimate(b)
        held = 0.0
        for key, r in self.running.items():
            if r["kind"] == "build" and key[1] != b["id"]:
                rb = self.db.one("SELECT * FROM builds WHERE id=?", key[1])
                if rb and not (self.site.trees.get(rb["tree"]) or {}).get("kernel"):
                    held += self.build_estimate(rb)
        return free - est - held >= self.site["min_free_gb"], free, est, held

    def floor_text(self, b):
        _, free, est, held = self.floor_room(b)
        return (f"not enough disk for build {b['name']}: {free:.0f} GB free, it needs ~{est:.0f} GB"
                + (f" and running builds ~{held:.0f} GB" if held else "") + f" above the {self.site['min_free_gb']} GB "
                "floor; it starts when cq has cleaned what no test needs, or someone frees space")

    def wake_chats(self):
        """Best effort, like v1's wake: a chat with a message unread for a minute gets a nudge in its Claude Code
        session (a one-shot relay, run as the chat's user, that SendMessages the session by its name: the chat's cq
        name). Only a pointer goes out, never the message. At most every wake_interval_s per chat. Chats should
        not rely on it: they keep `cq msg-wait` running (hello says so)."""
        w = self.site.get("wake") or {}
        if not w.get("enabled") or now() - self.last_wake_scan < 30:
            return
        self.last_wake_scan = now()
        with self.lock:
            rows = self.db.q("SELECT c.*, count(m.id) n, min(m.ts) oldest, max(m.id) lastid FROM clients c JOIN messages m "
                             "ON m.to_client=c.id AND m.read=0 WHERE c.uid!=0 GROUP BY c.id")
        for c in rows:
            if now() - c["oldest"] < w.get("after_s", 60):
                continue
            key = f"wake:{c['id']}"
            st = jload((self.db.one("SELECT v FROM kv WHERE k=?", key) or {}).get("v"), {}) or {}
            # one nudge per new message; a nudge that did not get through is retried (up to 3 tries)
            same = st.get("lastid") == c["lastid"]
            if (same and (st.get("ok", False) or st.get("tries", 1) >= 3)) or now() - st.get("t", 0) < w.get("interval_s", 900):
                continue
            tries = st.get("tries", 1) + 1 if same else 1
            self.db.x("INSERT OR REPLACE INTO kv(k, v) VALUES (?, ?)", key,
                      jdump({"t": now(), "lastid": c["lastid"], "ok": False, "tries": tries}))
            text = (f"cq on {socket.gethostname()}: you ({c['name']}) have {c['n']} unread cq message(s). Read them: "
                    f"cq --name \"{c['name']}\" msg inbox  (and keep `cq msg-wait` running in the background so you "
                    "hear of the next ones).")
            threading.Thread(target=self.relay, args=(c, text, w, key, tries), daemon=True).start()

    def relay(self, c, text, w, key=None, tries=1):
        prompt = ("You are a one-shot message relay. Call the SendMessage tool exactly once, with to set to "
                  f"\"{c['name']}\" and message set to the text between the BEGIN and END marker lines, copied exactly. "
                  "If SendMessage is not loaded, load it with ToolSearch first; if no session has that name (ListAgents), "
                  "do nothing. Then print one line: DELIVERED if the tool reported success, otherwise FAILED: and why."
                  f"\n-----BEGIN-----\n{text}\n-----END-----")
        u0, _, _ = self.user_ids(c["uid"])
        try:
            home0 = pwd.getpwuid(u0).pw_dir
        except KeyError:
            home0 = ""
        # a unit has no login PATH: use the user's own claude (Claude Code installs it in ~/.local/bin)
        exe = w.get("claude") or next((x for x in (os.path.join(home0, ".local/bin/claude"), "/usr/local/bin/claude",
                                                   "/usr/bin/claude") if os.path.exists(x)), "claude")
        cmd = [exe, "-p", "--model", w.get("model", "claude-haiku-5-5"), "--permission-mode", "auto",
               "--no-session-persistence", "--tools", "ListAgents,SendMessage,ToolSearch", "--", prompt]
        u, g, user = self.user_ids(c["uid"])
        outfile = None
        if self.root_mode and u != 0:
            home = pwd.getpwuid(u).pw_dir
            udir = self.site.user_dir(c["uid"])
            self.mkdir_for(udir, c["uid"])
            outfile = os.path.join(udir, "relay.out")
            # - a unit may not exec a binary labelled as home data (SELinux data_home_t: exit 203), but bash may;
            # - the broker (unconfined_service_t) may not hand systemd a pipe or file (--pipe: "Connection reset by
            #   peer"), and systemd may not create files here (default_t), so the unit writes its own output
            cmd = ["/bin/bash", "-c", 'exec "$0" "$@" >"$CQ_RELAY_OUT" 2>&1', *cmd]
            cmd = ["systemd-run", "--quiet", "--wait", "--collect", f"--uid={u}", f"--gid={g}",
                   f"--setenv=HOME={home}", f"--setenv=CQ_RELAY_OUT={outfile}", f"--working-directory={home}",
                   f"--slice=cq-{user}.slice", *cmd]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=300, stdin=subprocess.DEVNULL)
            text_out, err = r.stdout, r.stderr
            if outfile:
                try:
                    with open(outfile, errors="replace") as fh:
                        text_out = fh.read()
                    os.unlink(outfile)
                except OSError:
                    pass
                err = err or text_out
            res = [l for l in text_out.splitlines() if l.startswith(("DELIVERED", "FAILED"))]
            out = res[-1] if res else f"no result (rc={r.returncode} {err.strip()[-120:]})"
        except Exception as e:
            out = f"relay error {e!r}"
        with self.lock:
            if key and out.startswith("DELIVERED"):
                st = jload((self.db.one("SELECT v FROM kv WHERE k=?", key) or {}).get("v"), {}) or {}
                st["ok"] = True
                self.db.x("INSERT OR REPLACE INTO kv(k, v) VALUES (?, ?)", key, jdump(st))
            self.db.event("wake", f"nudged {c['user']}/{c['name']} about {c['n']} unread message(s)"
                          f"{f' (try {tries})' if tries > 1 else ''}: {out}"[:250], uid=c["uid"])

    # ------------------------------------------------------------------ versions and upgrades
    restart_requested = False
    last_upgrade_check = 0

    def version(self):
        repo = os.path.dirname(HERE)
        r = subprocess.run(["git", "-c", "safe.directory=*", "-C", repo, "log", "-1", "--format=%H %ct %s"],
                           capture_output=True, text=True)
        h, _, rest = r.stdout.strip().partition(" ")
        ct, _, subj = rest.partition(" ")
        return {"sha": h, "short": h[:11], "time": int(ct or 0), "subject": subj, "dir": repo}

    def op_version(self, uid, req):
        return {"version": self.version(), "source": self.site.get("upgrade_source")}

    def source_trusted(self, source):
        """Code from `source` will run as root. A URL is trusted only if it is the site's upgrade_source; a local
        repo, only if root or a user with sudo owns it (they could run code as root anyway)."""
        if "://" in source or source.startswith("git@"):
            return source == self.site.get("upgrade_source")
        try:
            st = os.stat(source)
        except OSError:
            return False
        if st.st_uid == 0:
            return True
        try:
            owner = pwd.getpwuid(st.st_uid).pw_name
        except KeyError:
            return False
        r = subprocess.run(["sudo", "-n", "-l", "-U", owner], capture_output=True, text=True)
        return r.returncode == 0 and "(ALL" in r.stdout

    def op_upgrade(self, uid, req):
        """Upgrade the broker to a newer version and restart it in place (running steps are re-adopted). Never a
        downgrade: the new commit must descend from the running one. The site's source by default; another source
        only for users with sudo."""
        source = req.get("source") or self.site.get("upgrade_source")
        if not source:
            raise ValueError("no upgrade source: give --source, or set upgrade_source in site.yaml")
        if req.get("source") and req["source"] != self.site.get("upgrade_source"):
            _, _, user = self.user_ids(uid)
            r = subprocess.run(["sudo", "-n", "-l", "-U", user], capture_output=True, text=True)
            if r.returncode != 0 or "(ALL" not in r.stdout:
                raise ValueError("only users with sudo may upgrade cq from a source other than the site's")
        if not self.root_mode:
            raise ValueError("upgrades are for the root broker (a dev broker runs from its checkout)")
        if not self.source_trusted(source):
            raise ValueError(f"{source} is not a trusted source: it must be the site's upgrade_source, or a repo "
                             "owned by root or by a user with sudo (its code will run as root)")
        return self.do_upgrade(source, req.get("ref") or "main", who=uid)

    def do_upgrade(self, source, ref, who=None):
        repo = os.path.dirname(HERE)
        g = lambda *a: subprocess.run(["git", "-c", "safe.directory=*", "-C", repo, *a], capture_output=True, text=True)
        f = g("fetch", "-q", source, ref)
        if f.returncode:
            raise ValueError(f"fetch {source} {ref}: {f.stderr.strip()[-300:]}")
        new = g("rev-parse", "FETCH_HEAD").stdout.strip()
        cur = g("rev-parse", "HEAD").stdout.strip()
        if new == cur:
            return {"result": "current", "version": cur[:11]}
        if g("merge-base", "--is-ancestor", cur, new).returncode != 0:
            # older, or unrelated: never go backwards
            return {"result": "refused", "version": cur[:11],
                    "why": f"{new[:11]} does not descend from the running {cur[:11]}: cq never downgrades"}
        # check the new code before switching: compile it in a staging copy
        import tempfile
        stage = tempfile.mkdtemp(prefix="cq-upgrade-")
        try:
            a = subprocess.run(f"git -c safe.directory='*' -C {repo} archive {new} | tar -x -C {stage}", shell=True,
                               capture_output=True, text=True)
            c = subprocess.run([sys.executable, "-m", "py_compile", *[os.path.join(stage, "cq", f) for f in
                                os.listdir(os.path.join(stage, "cq")) if f.endswith(".py")]], capture_output=True,
                               text=True) if a.returncode == 0 else a
            if c.returncode:
                return {"result": "refused", "version": cur[:11],
                        "why": f"{new[:11]} does not compile: {c.stderr.strip()[-300:]}"}
        finally:
            shutil.rmtree(stage, ignore_errors=True)
        r = g("reset", "-q", "--hard", new)
        if r.returncode:
            raise ValueError(f"switching to {new[:11]}: {r.stderr.strip()[-300:]}")
        subprocess.run(["chown", "-R", "root:root", repo], capture_output=True)
        log = g("log", "--oneline", f"{cur}..{new}").stdout.strip().splitlines()
        self.db.event("host", f"cq upgraded {cur[:11]} -> {new[:11]} ({len(log)} commits): restarting in place",
                      uid=who)
        self.restart_requested = True
        return {"result": "upgraded", "from": cur[:11], "version": new[:11], "commits": log[:20]}

    def auto_upgrade(self):
        """Always run the latest: check the site's source every upgrade_check_minutes."""
        src = self.site.get("upgrade_source")
        mins = self.site.get("upgrade_check_minutes", 30)
        if not src or not self.root_mode or not mins or now() - self.last_upgrade_check < mins * 60:
            return
        self.last_upgrade_check = now()
        try:
            if self.source_trusted(src):
                with self.lock:
                    r = self.do_upgrade(src, self.site.get("upgrade_ref", "main"))
                if r.get("result") == "refused":
                    self.db.event("host", f"auto-upgrade refused: {r['why']}")
        except Exception as e:
            self.db.event("host", f"auto-upgrade failed: {e!r}"[:200])

    last_intake = 0

    def refresh_intake(self):
        """Every 6 h, fetch upstream's branches and tags into the shared intake repos (in the background)."""
        if not self.site.get("intake_repos") or now() - self.last_intake < 6 * 3600:
            return
        self.last_intake = now()

        def work():
            for repo in self.site["intake_repos"]:
                r = subprocess.run(["git", "-c", "safe.directory=*", "-C", repo, "fetch", "-q", "--prune", "upstream"],
                                   capture_output=True, text=True, timeout=3600)
                with self.lock:
                    self.db.event("host", f"intake {repo}: upstream fetch " + ("ok" if r.returncode == 0 else
                                  f"FAILED: {r.stderr.strip()[-150:]}"))
        threading.Thread(target=work, daemon=True).start()

    def dispatch(self):
        cap = self.site["max_steps"]
        alone_running = any(r.get("alone") for r in self.running.values())
        if alone_running:
            return
        per_uid = {}
        for r in self.running.values():
            per_uid[r["uid"]] = per_uid.get(r["uid"], 0) + 1
        queued = self.db.q(
            "SELECT a.*, t.priority tprio, t.alone, t.kind, t.plan_id, t.spec tspec, t.name tname FROM attempts a "
            "JOIN tests t ON a.test_id=t.id JOIN plans p ON t.plan_id=p.id WHERE a.status='queued' "
            "AND p.state NOT IN ('cancelled','review','peer-review') ORDER BY a.queued")
        if not queued:
            return
        queued = [a for a in queued if self.stage_ready(a)]
        # fair share: least (running / share) first, then priority, then age
        queued.sort(key=lambda a: (per_uid.get(a["uid"], 0) / self.shares(a["uid"]), a["tprio"], a["queued"]))
        builds_running = sum(1 for r in self.running.values() if r["kind"] == "build")
        for a in queued:
            if len(self.running) >= cap:
                break
            try:
                if self.dispatch_one(a, per_uid, builds_running) == "stop":
                    break
                builds_running = sum(1 for r in self.running.values() if r["kind"] == "build")
            except Exception as e:
                # one broken attempt must not stall the queue for everyone
                traceback.print_exc()
                self.free_key(("a", a["id"]))
                self.finish_attempt(a["id"], {"status": "error", "summary": f"broker error starting it: {e!r}"[:300]})

    def dispatch_one(self, a, per_uid, builds_running):
        spec = jload(a["tspec"])
        if a["kind"] == "kvm":
            why = self.kvm_refusal(a["uid"])
            if why:
                self.finish_attempt(a["id"], {"status": "error", "summary": why})
                return
            if any(r.get("test_kind") == "kvm" for r in self.running.values()):
                return                       # one rig step at a time
            if spec.get("kernel_build"):
                kb = self.db.one("SELECT * FROM builds WHERE id=?", spec["kernel_build"])
                if kb["status"] == "failed":
                    self.finish_attempt(a["id"], {"status": "blocked", "summary": f"kernel build {kb['name']} failed: "
                                                  f"{kb['summary'] or ''}"[:200]})
                    return
                if kb["status"] != "ready":
                    if kb["status"] == "pending" and builds_running < self.site["max_builds"]:
                        self.start_build(kb)
                    return
        if a["build_id"] is None:
            if a["alone"] and self.running:
                return "stop"
            if self.start_attempt(a, None, spec, []):
                per_uid[a["uid"]] = per_uid.get(a["uid"], 0) + 1
                if a["alone"]:
                    return "stop"
            return
        b = self.db.one("SELECT * FROM builds WHERE id=?", a["build_id"])
        if b["status"] == "failed" or b["deleted"] and b["status"] == "failed":
            self.finish_attempt(a["id"], {"status": "blocked", "summary": f"build {b['name']} failed: "
                                          f"{b['summary'] or ''}"[:200]})
            return
        if b["status"] == "pending" and self.ready_external(b):
            b = self.db.one("SELECT * FROM builds WHERE id=?", a["build_id"])
        if b["status"] != "ready":
            if b["status"] == "pending" and builds_running < self.site["max_builds"] and \
                    ("b", b["id"]) not in self.running:          # a superseded build still stopping
                started = self.start_build(b)
                if started == "floor":
                    self.set_waiting(a, self.floor_text(b))
                    return
                if a["summary"] and a["summary"].startswith("waiting:"):
                    self.db.x("UPDATE attempts SET summary=NULL WHERE id=?", a["id"])
                if started:
                    builds_running += 1
                    per_uid[b["uid"]] = per_uid.get(b["uid"], 0) + 1
            return
        if spec.get("script_from_build"):
            # the build the test's scripts come from: no test may run on it, so start it here, as for the test's own
            sb = self.db.one("SELECT * FROM builds WHERE id=?", spec["script_from_build"])
            if sb and sb["status"] == "pending" and self.ready_external(sb):
                sb = self.db.one("SELECT * FROM builds WHERE id=?", sb["id"])
            if sb and sb["status"] == "failed":
                self.finish_attempt(a["id"], {"status": "blocked", "summary": f"build {sb['name']} (its scripts) "
                                              f"failed: {sb['summary'] or ''}"[:200]})
                return
            if sb and sb["status"] != "ready":
                if sb["status"] == "pending" and builds_running < self.site["max_builds"] and \
                        ("b", sb["id"]) not in self.running:
                    started = self.start_build(sb)
                    if started == "floor":
                        self.set_waiting(a, self.floor_text(sb))
                    elif started:
                        per_uid[sb["uid"]] = per_uid.get(sb["uid"], 0) + 1
                return
        if a["alone"] and self.running:
            return "stop"            # an alone test waits for the host to empty, and nothing jumps it
        busy = self.foreign_users(b)
        if busy:
            self.db.x("UPDATE attempts SET summary=? WHERE id=?", f"waiting: {busy} uses the tree outside cq", a["id"])
            return
        if a["kind"] == "vstart" and sum(1 for r in self.running.values() if r.get("test_kind") == "vstart") \
                >= self.site["max_clusters"]:
            self.set_waiting(a, f"the host's cluster limit ({self.site['max_clusters']} vstart clusters) is reached")
            return
        locks = []
        if a["kind"] == "standalone" and not self.root_mode:
            # root mode runs each standalone script in its own network namespace (PrivateNetwork=yes on its unit),
            # so a fixed port can clash with nothing; dev mode has no units, so it locks the script's fixed ports
            locks = self.script_ports(b, spec)
            held = [p for p in locks if p in self.locked_ports]
            if held:
                self.set_waiting(a, f"the script's hard-coded port {held[0]} is in use by "
                                    f"{self.holder_name(self.locked_ports[held[0]])}")
                return
        if self.start_attempt(a, b, spec, locks):
            per_uid[a["uid"]] = per_uid.get(a["uid"], 0) + 1
            if a["alone"]:
                return "stop"

    def set_waiting(self, a, why):
        if a["summary"] != f"waiting: {why}":
            self.db.x("UPDATE attempts SET summary=? WHERE id=?", f"waiting: {why}", a["id"])

    def holder_name(self, key):
        if key and key[0] == "a":
            r = self.db.one("SELECT t.name, p.name pname FROM attempts a JOIN tests t ON a.test_id=t.id JOIN plans p "
                            "ON t.plan_id=p.id WHERE a.id=?", key[1])
            if r:
                return f"{r['pname']}/{r['name']}"
        return "another step"

    def kvm_refusal(self, uid):
        """KVM rig steps run as root: only for users who already have sudo here (so it is no escalation), and only
        if the site has a rig."""
        if not self.site.get("kvm"):
            return "this site has no KVM rig (site.yaml kvm:)"
        if not self.root_mode:
            return "KVM rig steps need the root broker"
        _, _, user = self.user_ids(uid)
        r = subprocess.run(["sudo", "-n", "-l", "-U", user], capture_output=True, text=True)
        if r.returncode != 0 or "(ALL" not in r.stdout:
            return f"KVM rig steps run as root, so only users with sudo on this host may submit them ({user} has none)"
        return None

    _foreign = {"t": 0, "procs": []}

    def foreign_users(self, b):
        """An external build is someone's own tree: while a process outside cq (a person's manual test, v1) works
        in it, cq waits rather than collide (v1's foreign-process check). Returns a description, or ''."""
        tree = self.site.trees.get(b["tree"]) or {}
        if not tree.get("external_build"):
            return ""
        if now() - self._foreign["t"] > 5:
            procs = []
            for pid in os.listdir("/proc"):
                if not pid.isdigit():
                    continue
                try:
                    cg = open(f"/proc/{pid}/cgroup").read()
                    if "/cq.slice/" in cg or "cq-broker" in cg:
                        continue
                    cwd = os.readlink(f"/proc/{pid}/cwd")
                    cmd = open(f"/proc/{pid}/cmdline", "rb").read().replace(b"\0", b" ").decode(errors="replace")
                    procs.append((pid, cwd, cmd))
                except OSError:
                    continue
            self._foreign = {"t": now(), "procs": procs}
        root = os.path.dirname(tree["external_build"].rstrip("/"))
        for pid, cwd, cmd in self._foreign["procs"]:
            if (cwd.startswith(root + "/") or cwd == root) and re.search(r"ceph-(osd|mon|mgr|mds)|vstart|ctest|"
                                                                          r"standalone|ninja|unittest_|ceph_test", cmd):
                return f"pid {pid} ({cmd[:60]})"
        return ""

    def stage_ready(self, a):
        """A sequenced test's first attempt waits for every earlier stage of its plan to finish; then its stage's
        condition decides whether it runs or is skipped. Re-runs (attempt > 1) are never gated."""
        t = self.db.one("SELECT * FROM tests WHERE id=?", a["test_id"])
        if not t["stage"] or a["n"] > 1:
            return True
        earlier = self.db.one("SELECT count(*) n FROM tests WHERE plan_id=? AND stage<? AND base_of IS NULL AND "
                              "status IN ('queued','running','pending')", t["plan_id"], t["stage"])["n"]
        if earlier:
            return False
        cond = jload(t["cond"]) if t["cond"] else None
        if cond:
            bad = []
            for want, names in cond.items():
                for n in names:
                    rows = self.db.q("SELECT status FROM tests WHERE plan_id=? AND (name=? OR name LIKE ?) AND "
                                     "base_of IS NULL", t["plan_id"], n, n + "/%")
                    if not rows or any(r["status"] != want for r in rows):
                        bad.append(f"{n} not {want}")
            if bad:
                self.finish_attempt(a["id"], {"status": "skipped", "summary": "skipped: " + "; ".join(bad)})
                return False
        return True

    def script_ports(self, b, spec):
        src = os.path.dirname(b["path"].rstrip("/")) if b["path"] else None
        if spec.get("script_from_build"):
            sb = self.db.one("SELECT * FROM builds WHERE id=?", spec["script_from_build"])
            if sb and sb["path"]:
                src = os.path.dirname(sb["path"].rstrip("/"))
        if not src:
            return []
        # the script's fixed ports, and those of the scripts it names in its own directory (a wrapper that execs or
        # sources a sibling carries no port of its own); not ceph-helpers.sh, whose examples name ports nobody binds
        ports, todo, seen = set(), [os.path.join(src, "qa/standalone", spec["script"])], set()
        while todo and len(seen) < 8:
            path = os.path.realpath(todo.pop())
            if path in seen:
                continue
            seen.add(path)
            try:
                with open(path, errors="replace") as f:
                    text = f.read()
            except OSError:
                continue
            ports.update(int(p) for p in re.findall(r"127\.0\.0\.1:(\d{4,5})", text))
            for n in set(re.findall(r"[\w.+-]+\.sh\b", text)):
                sib = os.path.join(os.path.dirname(path), n)
                if n != "ceph-helpers.sh" and os.path.isfile(sib):
                    todo.append(sib)
        return sorted(ports)

    def alloc_block(self, key):
        for i in range(self.site["port_blocks"]):
            if i not in self.port_blocks:
                self.port_blocks[i] = key
                return self.site["port_base"] + i * self.site["port_block"]
        return None

    def user_ids(self, uid):
        try:
            pw = pwd.getpwuid(uid)
            return pw.pw_uid, pw.pw_gid, pw.pw_name
        except KeyError:
            return uid, uid, str(uid)

    def mkdir_for(self, path, uid, shared=False):
        os.makedirs(path, exist_ok=True)
        if self.root_mode:
            u, g, _ = self.user_ids(uid)
            if shared:
                try:
                    g = grp.getgrnam(self.site["group"]).gr_gid
                except KeyError:
                    pass
            p = path
            # chown the path and the parents cq created for this user, up to (and including) the user's own
            # top directory, never the shared ones above it (users/ must stay root-owned and traversable)
            stop = self.site.shared_builds_dir() if shared else self.site.user_dir(uid)
            if not path.startswith(stop):
                stop = path
            while p.startswith(stop):
                try:
                    st = os.stat(p)
                    if st.st_uid == 0:
                        os.chown(p, u, g)
                        os.chmod(p, 0o2777 if shared else 0o750)
                except OSError:
                    pass
                p = os.path.dirname(p)

    def spawn(self, uid, step_path, key, kind, ports, locks, alone=False, shared=False, as_root=False, props=()):
        u, g, name = self.user_ids(uid)
        unit = None
        cmd = [sys.executable, EXECUTOR, step_path]
        if self.root_mode and as_root:
            # a root step (the KVM rig) of a user who already has sudo here: still its own unit, in the user's slice
            unit = f"cq-{kind}-{key[1]}-{int(now())}"
            cmd = ["systemd-run", "--quiet", "--wait", "--collect", "--pipe", f"--slice=cq-{name}.slice",
                   f"--unit={unit}", "--property=KillMode=control-group", *cmd]
        elif self.root_mode and u != 0:
            if shared:
                try:
                    g = grp.getgrnam(self.site["group"]).gr_gid
                except KeyError:
                    pass
            unit = f"cq-{kind}-{key[1]}-{int(now())}"
            cmd = ["systemd-run", "--quiet", "--wait", "--collect", "--pipe", f"--uid={u}", f"--gid={g}",
                   f"--slice=cq-{name}.slice", f"--unit={unit}",
                   "--property=KillMode=control-group", *props, "--setenv=CCACHE_UMASK=000", *cmd]
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True)
        for p in locks:
            self.locked_ports[p] = key
        if unit:
            self.db.x(f"UPDATE {'attempts' if key[0] == 'a' else 'builds'} SET unit=? WHERE id=?", unit, key[1])
        self.running[key] = {"proc": proc, "kind": kind, "uid": uid, "ports": ports, "locks": locks, "unit": unit,
                             "alone": alone, "dir": os.path.dirname(step_path), "started": now()}
        return proc

    def start_build(self, b):
        tree = self.site.trees.get(b["tree"])
        if not tree:
            self.db.x("UPDATE builds SET status='failed', summary=? WHERE id=?", f"unknown tree {b['tree']}", b["id"])
            return False
        # reuse a ready build of the same commit: the user's own, or a shared one
        same = self.db.one("SELECT * FROM builds WHERE tree=? AND sha=? AND flavour=? AND status='ready' AND deleted=0 "
                           "AND path IS NOT NULL AND (uid=? OR shared=1) AND id!=? AND coalesce(opts,'')=?",
                           b["tree"], b["sha"], b["flavour"], b["uid"], b["id"], b.get("opts") or "")
        if same and (os.path.exists(same["path"]) or (tree.get("kernel") and os.path.isdir(
                os.path.join((self.site.get("kvm") or {}).get("kernels", "/var/lib/cq/kernels"), same["path"])))):
            self.db.x("UPDATE builds SET status='ready', path=?, summary=?, built=?, deleted=0 WHERE id=?", same["path"],
                      f"reused {same['path']}", now(), b["id"])
            return False
        if tree.get("kernel"):
            return self.start_kernel_build(b, tree)
        if tree.get("external_build"):
            path = tree["external_build"]
            top = None
        else:
            # a build takes GBs: it waits unless the disk stays above the floor once it (and the builds running)
            # have written theirs (after auto_clean has done what it can). Starting at the floor let one end at 4.7 GB.
            fits, _, est, held = self.floor_room(b)
            if not fits:
                self.floor_need = max(self.floor_need, est + held)
                return "floor"
            base = self.site.shared_builds_dir() if b["shared"] else self.site.builds_dir(b["uid"])
            top = os.path.join(base, build_dir_name(b))
            path = os.path.join(top, "src", "build")
        ldir = self.build_log_dir(b)
        self.mkdir_for(ldir, b["uid"], shared=bool(b["shared"]))
        if top:
            self.mkdir_for(os.path.dirname(top), b["uid"], shared=bool(b["shared"]))
            self.mkdir_for(os.path.dirname(self.mirror_path(b)), b["uid"], shared=bool(b["shared"]))
        cc = self.site.ccache_dir(tree["toolchain"])
        step = {"kind": "build", "tree": b["tree"], "tree_cfg": tree, "sha": b["sha"], "build_path": top,
                "mirror": self.mirror_path(b), "flavour": b["flavour"],
                "ccache_dir": cc, "jobs": self.site["max_build_jobs"], "timeout": 4 * 3600,
                **(json.loads(b["opts"]) if b.get("opts") else {})}
        sp = os.path.join(ldir, "step.json")
        for f in ("step.log", "result.json"):
            try:
                os.remove(os.path.join(ldir, f))
            except OSError:
                pass
        with open(sp, "w") as f:
            json.dump(step, f)
        self.chown(sp, b["uid"])
        self.db.x("UPDATE builds SET status='building', path=?, deleted=0 WHERE id=?", path, b["id"])
        self.spawn(b["uid"], sp, ("b", b["id"]), "build", None, [], shared=bool(b["shared"]))
        self.db.event("build", f"building {b['name']} ({b['tree']} {b['sha'][:11]})", uid=b["uid"], plan_id=b["plan_id"])
        return True

    def mirror_path(self, b):
        """cq's bare repo for a tree (worktrees are registered there, not in the user's source repo)."""
        base = os.path.join(self.site.root, "shared") if b["shared"] else self.site.user_dir(b["uid"])
        return os.path.join(base, "repos", f"{b['tree']}.git")

    def ready_external(self, b):
        """An external build used as-is (build: false) needs no build slot: check its HEAD here and mark it ready
        (or failed) at once. Returns True if it decided."""
        tree = self.site.trees.get(b["tree"]) or {}
        if not tree.get("external_build") or tree.get("build", True):
            return False
        bdir = tree["external_build"]
        r = subprocess.run(["git", "-c", "safe.directory=*", "-C", os.path.dirname(bdir.rstrip("/")), "rev-parse", "HEAD"],
                           capture_output=True, text=True)
        head = r.stdout.strip()
        if head == b["sha"]:
            self.db.x("UPDATE builds SET status='ready', path=?, built=?, summary=? WHERE id=?", bdir, now(),
                      f"external build {bdir} at {head[:11]} used as-is", b["id"])
        else:
            self.db.x("UPDATE builds SET status='failed', summary=? WHERE id=?",
                      f"external build {bdir} is at {head[:11]}, not {b['sha'][:11]}; cq does not switch external trees",
                      b["id"])
        return True

    def kernel_id(self, b):
        return f"cq-{b['tree']}-{b['sha'][:12]}-{b['flavour'] if b['flavour'] != 'default' else 'debug'}"

    def start_kernel_build(self, b, tree):
        """Kernels are built as root with the rig's kbuild.sh (sudo users only, like kvm steps), one at a time."""
        why = self.kvm_refusal(b["uid"])
        if why:
            self.db.x("UPDATE builds SET status='failed', summary=? WHERE id=?", why, b["id"])
            return False
        top = os.path.join(self.site.builds_dir(b["uid"]), f"kernel-{b['tree']}-{b['sha'][:12]}")
        ldir = self.build_log_dir(b)
        self.mkdir_for(ldir, b["uid"])
        kid = self.kernel_id(b)
        step = {"kind": "kbuild", "tree": b["tree"], "tree_cfg": tree, "sha": b["sha"], "build_path": top,
                "mirror": self.mirror_path(b), "kvm": self.site["kvm"], "kernel_id": kid,
                "flavour": b["flavour"] if b["flavour"] != "default" else "debug",
                "jobs": self.site["max_build_jobs"], "timeout": 4 * 3600}
        sp = os.path.join(ldir, "step.json")
        for f in ("step.log", "result.json"):
            try:
                os.remove(os.path.join(ldir, f))
            except OSError:
                pass
        with open(sp, "w") as f:
            json.dump(step, f)
        self.db.x("UPDATE builds SET status='building', path=? WHERE id=?", kid, b["id"])
        self.spawn(b["uid"], sp, ("b", b["id"]), "build", None, [], as_root=True)
        self.db.event("build", f"building kernel {b['name']} ({b['tree']} {b['sha'][:11]}) as {kid}", uid=b["uid"],
                      plan_id=b["plan_id"])
        return True

    def build_log_dir(self, b):
        return os.path.join(self.site.runs_dir(b["uid"]), f"plan-{b['plan_id']}", f"build-{b['name']}")

    def chown(self, path, uid):
        if self.root_mode:
            u, g, _ = self.user_ids(uid)
            os.chown(path, u, g)

    def start_attempt(self, a, b, spec, locks):
        key = ("a", a["id"])
        block = self.alloc_block(key)
        if block is None:
            return False
        p = self.db.one("SELECT * FROM plans WHERE id=?", a["plan_id"])
        d = os.path.join(self.site.runs_dir(a["uid"]), f"plan-{p['id']}-{p['name']}",
                         re.sub(r"[^\w.@-]+", "_", a["tname"]), str(a["n"]))
        if os.path.exists(d):
            shutil.rmtree(d, ignore_errors=True)
        self.mkdir_for(d, a["uid"])
        bdir = b["path"] if b else None
        step = {"kind": a["kind"], "test": spec, "build_dir": bdir,
                "src_dir": os.path.dirname(bdir.rstrip("/")) if bdir else None,
                "port_base": block, "timeout": int(spec.get("timeout", 3600)), "attempt_id": a["id"],
                "cluster_ram_dir": self.site["cluster_ram_dir"], "cluster_disk_dir": self.site.cluster_disk_dir}
        if a["alone"]:
            # the executor waits for, and samples, CPU used outside cq (alone: {max_outside_cpu, outside_cpu_wait})
            step["alone"] = spec["alone"] if isinstance(spec.get("alone"), dict) else {}
        if a["kind"] == "kvm":
            step["kvm"] = self.site["kvm"]
            if spec.get("kernel_build"):
                kb = self.db.one("SELECT * FROM builds WHERE id=?", spec["kernel_build"])
                step["kernel_id"] = kb["path"]
        if a["kind"] == "tox":
            tree = self.site.trees.get(b["tree"], {})
            step["repo"] = self.mirror_path(b) if os.path.isdir(self.mirror_path(b)) else planmod.tree_repo(self.site, b["tree"])
            step["sha"] = b["sha"]
            step["tox"] = os.path.join(self.site["tools_venv"] or os.path.join(self.site.root, "tools", "venv"), "bin", "tox")
            slug = re.sub(r"[^\w]+", "_", spec.get("dir", "src/pybind/mgr"))
            work = os.path.join(self.site.user_dir(a["uid"]), "toxwork", f"{b['tree']}-{slug}")
            self.mkdir_for(work, a["uid"])
            step["tox_work"] = work
        if spec.get("script_from_build"):
            sb = self.db.one("SELECT * FROM builds WHERE id=?", spec["script_from_build"])
            if not sb or sb["status"] != "ready":
                self.free_key(key)
                return False
            step["script_src_dir"] = os.path.dirname(sb["path"].rstrip("/"))
        sp = os.path.join(d, "step.json")
        with open(sp, "w") as f:
            json.dump(step, f)
        self.chown(sp, a["uid"])
        self.db.x("UPDATE attempts SET status='running', summary=NULL, started=?, dir=?, sha=?, ports=? WHERE id=?",
                  now(), d, b["sha"] if b else None, jdump({"base": block, "locked": locks}), a["id"])
        self.db.x("UPDATE tests SET status='running' WHERE id=?", a["test_id"])
        self.spawn(a["uid"], sp, key, "test", block, locks, alone=bool(a["alone"]), as_root=a["kind"] == "kvm",
                   props=step_properties(a["kind"]))
        self.running[key]["test_kind"] = a["kind"]
        return True

    def free_key(self, key):
        for i, k in list(self.port_blocks.items()):
            if k == key:
                del self.port_blocks[i]
        for p, k in list(self.locked_ports.items()):
            if k == key:
                del self.locked_ports[p]

    def reap(self):
        for key, r in list(self.running.items()):
            if r.get("done"):
                pass
            elif r["proc"] is not None:
                if r["proc"].poll() is None:
                    continue
            elif unit_active(r["unit"]):
                continue
            del self.running[key]
            self.free_key(key)
            res = read_json(os.path.join(r["dir"], "result.json")) or {
                "status": "cancelled" if r.get("cancelled") else "error",
                "summary": "cancelled" if r.get("cancelled") else f"executor exited {r['proc'].returncode} without a result"}
            if r.get("cancelled"):
                res["status"] = "cancelled"
            if key[0] == "a":
                self.remove_cluster_dirs(key[1], r["uid"])
                self.attribute_cores(r, res)
                if res.get("status") == "passed":       # logs the executor kept in case a core failed the test
                    for f in res.get("drop_if_passed") or []:
                        try:
                            os.remove(os.path.join(r["dir"], os.path.basename(f)))
                        except OSError:
                            pass
            if key[0] == "b":
                self.finish_build(key[1], res, r)
            else:
                self.finish_attempt(key[1], res)

    def remove_cluster_dirs(self, aid, uid):
        """A vstart attempt's cluster dir, once its step has ended: the executor removes it, but not when it was
        killed (a SIGKILL, or a unit stopped before its handler ran), and in the RAM dir leftover OSD block files
        starve every other cluster (msg 324)."""
        for base in (self.site["cluster_ram_dir"], self.site.cluster_disk_dir):
            d = os.path.join(base, str(uid), f"a{aid}")
            if os.path.isdir(d):
                shutil.rmtree(d, ignore_errors=True)
                self.db.event("host", f"removed the cluster dir {d} its step left behind")

    def attribute_cores(self, r, res):
        """Cores this step produced. Root mode: the journal names the crashing process's unit, and each step has
        its own transient unit, so a core from another job (or from a person's manual work) is never blamed on
        this test. Dev mode: same uid, inside the step's time window and directories ('probable')."""
        try:
            if os.environ.get("CQ_COREDUMP_JOURNAL"):       # tests: journal entries from a file, not journalctl
                with open(os.environ["CQ_COREDUMP_JOURNAL"]) as f:
                    out = "\n".join(l for l in f.read().splitlines()
                                     if int(json.loads(l).get("__REALTIME_TIMESTAMP", 0)) >= (int(r["started"]) - 1) * 10**6)
            else:
                out = subprocess.run(["journalctl", "-o", "json", "--since", f"@{int(r['started']) - 1}",
                                      "MESSAGE_ID=fc2e22bc6ee647b6b90729ab34a250b1"], capture_output=True, text=True,
                                     timeout=60).stdout
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return
        known_cores = ((read_json(os.path.join(r["dir"], "step.json")) or {}).get("test") or {}).get("known_cores") or []
        cores = []
        for line in out.splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue
            unit = e.get("COREDUMP_UNIT", "")
            if r.get("unit"):
                if unit != r["unit"] + ".service":
                    continue
                how = "exact"
            else:
                if str(e.get("COREDUMP_UID")) != str(r["uid"]) or not unit.startswith("session-"):
                    continue
                cwd = e.get("COREDUMP_CWD", "")
                if not (cwd.startswith(r["dir"]) or "/builds/" in cwd or "/trees/" in cwd):
                    continue
                how = "probable"
            exe = e.get("COREDUMP_EXE", "?")
            # systemd-coredump's journal MESSAGE carries the stack trace: a test's known_cores match on it
            trace = e.get("MESSAGE") if isinstance(e.get("MESSAGE"), str) else ""
            known = None
            if known_cores and trace:
                trace = demangle(trace)       # the journal's frames are mangled (_ZN13ECExtentCache3LRU...)
                known = next((kc for kc in known_cores if re.search(kc["match"], trace)), None)
            cores.append({"exe": exe, "pid": e.get("COREDUMP_PID"), "signal": e.get("COREDUMP_SIGNAL_NAME"),
                          "attribution": how, "noisy": os.path.basename(exe) in (self.site.get("noisy_cores") or []),
                          "known": str(known["tracker"]) if known else None})
        if not cores:
            return
        res.setdefault("counts", {})["cores"] = cores[:50]
        known = [c for c in cores if c["known"] and not c["noisy"]]
        real = [c for c in cores if not c["noisy"] and not c["known"]]
        names = sorted({os.path.basename(c["exe"]) for c in real})
        if known:
            # a crash already filed (tracker): reported, but it does not fail the test
            res["summary"] = (res.get("summary") or "") + f"; {len(known)} known core(s) (tracker " + \
                ", ".join(sorted({c["known"] for c in known})) + ")"
        if real:
            res["summary"] = (res.get("summary") or "") + f"; {len(real)} core(s): {', '.join(names)[:120]}"
            if res.get("status") == "passed":
                res["status"] = "failed"        # something crashed during a 'passing' test: not a pass
        # backtraces for the agent, next to the logs (coredumpctl needs root for other users' cores)
        try:
            with open(os.path.join(r["dir"], "cores.txt"), "w") as f:
                for c in (real + known)[:5]:
                    f.write(f"===== {c['exe']} pid {c['pid']} {c['signal']} ({c['attribution']})\n")
                    f.write(subprocess.run(["coredumpctl", "info", "--no-pager", str(c["pid"])], capture_output=True,
                                           text=True, timeout=300).stdout[-60000:])
            self.chown(os.path.join(r["dir"], "cores.txt"), r["uid"])
        except (OSError, subprocess.TimeoutExpired):
            pass

    def finish_build(self, bid, res, r=None):
        b = self.db.one("SELECT * FROM builds WHERE id=?", bid)
        built = (read_json(os.path.join(r["dir"], "step.json")) or {}).get("sha") if r and r.get("dir") else None
        if (r and r.get("superseded")) or (built and built != b["sha"]):
            # `cq rebuild` moved the row to another ref while this build ran: its result is not the row's
            self.db.x("UPDATE builds SET status='pending', path=NULL, summary=NULL WHERE id=?", bid)
            self.db.event("build", f"build {b['name']}: the build of {(built or '?')[:11]} was superseded by a rebuild "
                          f"to {b['sha'][:11]}; building that next", uid=b["uid"], plan_id=b["plan_id"])
            return
        ok = res["status"] == "passed"
        path = res.get("path") or b["path"]
        self.db.x("UPDATE builds SET status=?, path=?, built=?, summary=? WHERE id=?",
                  "ready" if ok else "failed", path, now(), res.get("summary"), bid)
        tree = self.site.trees.get(b["tree"]) or {}
        if ok and path and path.rstrip("/").endswith("src/build") and not tree.get("kernel") \
                and not tree.get("external_build"):
            # what the build wrote, for the next one's floor check (in a thread: a walk of a big build takes seconds)
            top = os.path.dirname(os.path.dirname(path.rstrip("/")))
            threading.Thread(target=lambda: self.db.x("UPDATE builds SET size_gb=? WHERE id=?",
                                                      disk_blocks(top) / 2**30, bid), daemon=True).start()
        self.db.event("build", f"build {b['name']} {'ready' if ok else 'FAILED'}: {res.get('summary')}",
                      uid=b["uid"], plan_id=b["plan_id"])

    def finish_attempt(self, aid, res):
        a = self.db.one("SELECT * FROM attempts WHERE id=?", aid)
        t = self.db.one("SELECT * FROM tests WHERE id=?", a["test_id"])
        st = res.get("status", "error")
        summary = res.get("summary") or ""
        if st == "failed" and t["expect"] != "fail":
            known = self.known_failure(t, res)
            if known:
                st, summary = "known-fail", f"{summary}; known: {known}"
        if t["expect"] == "fail" and st == "failed" and res.get("rc") in (126, 127):
            # the shell could not run a command (126: not executable, 127: not found): a script that never ran is no
            # evidence of the failure it was meant to show
            st, summary = "error", (f"did not run as expected to fail: rc={res['rc']} "
                                    f"(command {'not executable' if res['rc'] == 126 else 'not found'}): {summary}")
        if t["expect"] == "fail" and st in ("passed", "failed"):
            st, summary = ("passed", f"failed as expected: {summary}") if st == "failed" else (
                "failed", f"expected to fail, but passed: {summary}")
        self.db.x("UPDATE attempts SET status=?, ended=?, summary=?, counts=?, failure=? WHERE id=?",
                  st, now(), summary[:500], jdump(res.get("counts") or {}), (res.get("failure") or "")[:20000], aid)
        self.refresh_test(t["id"])
        t = self.db.one("SELECT * FROM tests WHERE id=?", t["id"])
        p = self.db.one("SELECT * FROM plans WHERE id=?", t["plan_id"])
        self.db.event("test", f"{p['name']}/{t['name']} #{a['n']}: {st} {summary[:120]}", uid=a["uid"],
                      plan_id=p["id"], test_id=t["id"])
        # every failure gets a base answer, automatically
        if st in ("failed", "error", "timeout") and t["compare_with"] and not t["base_of"]:
            self.queue_base(t, p)
        self.check_plan_done(p["id"])

    def known_failure(self, t, res):
        """Every failed name (or the test's own name) matches a known failure of the site (per tree) or the plan."""
        p = self.db.one("SELECT * FROM plans WHERE id=?", t["plan_id"])
        b = self.db.one("SELECT tree FROM builds WHERE id=?", t["build_id"]) if t["build_id"] else None
        known = [k for k in (self.site.get("known_failures") or []) if not k.get("tree") or (b and k["tree"] == b["tree"])]
        known += jload(p["spec"]).get("known_failures") or []
        if not known:
            return None
        names = (res.get("counts") or {}).get("failed_names") or [t["name"]]
        whys = []
        for n in names:
            k = next((k for k in known if re.search(k["test"], n) or re.search(k["test"], t["name"])), None)
            if not k:
                return None
            whys.append(k["why"])
        return "; ".join(sorted(set(whys)))[:200]

    def queue_base(self, t, p):
        bt = self.db.one("SELECT * FROM tests WHERE base_of=?", t["id"])
        b = self.db.one("SELECT * FROM builds WHERE plan_id=? AND name=?", p["id"], t["compare_with"])
        if bt:
            if bt["status"] in ("queued", "running"):
                return
            if self.db.one("SELECT id FROM attempts WHERE test_id=? AND sha=? AND status NOT IN ('cancelled')",
                           bt["id"], b["sha"]):
                return   # base already answered for this base commit
            self.queue_attempt(bt, b["id"])
            return
        spec = jload(t["spec"])
        spec = dict(spec, build=t["compare_with"])
        spec.pop("compare_with", None)
        tid = self.db.x("INSERT INTO tests(plan_id, name, kind, spec, build_id, expect, base_of, status, priority, "
                        "created, alone) VALUES (?,?,?,?,?,?,?,?,?,?,?)", p["id"], f"{t['name']}@{t['compare_with']}",
                        t["kind"], jdump(spec), b["id"], t["expect"], t["id"], "queued", t["priority"], now(), t["alone"])
        self.queue_attempt(self.db.one("SELECT * FROM tests WHERE id=?", tid), b["id"])

    def refresh_test(self, tid):
        atts = self.db.q("SELECT * FROM attempts WHERE test_id=? ORDER BY n", tid)
        if not atts:
            return
        live = [a for a in atts if a["status"] in ("queued", "running", "starting")]
        last = [a for a in atts if a["status"] not in ("cancelled",)]
        if live:
            st = "running" if any(a["status"] == "running" for a in live) else "queued"
        elif not last:
            st = "cancelled"
        else:
            st = last[-1]["status"]
            # flaky: both results on the same commit
            by_sha = {}
            hist_from = self.db.one("SELECT hist_from FROM tests WHERE id=?", tid)["hist_from"] or 1
            for a in last:
                if a["n"] < hist_from:
                    continue
                if a["status"] in ("passed", "failed"):
                    by_sha.setdefault(a["sha"], set()).add(a["status"])
            if any(len(v) == 2 for v in by_sha.values()) and last[-1]["sha"] in by_sha and len(by_sha[last[-1]["sha"]]) == 2:
                st = "flaky"
        self.db.x("UPDATE tests SET status=? WHERE id=?", st, tid)

    def check_plan_done(self, pid):
        busy = self.db.one("SELECT count(*) n FROM tests WHERE plan_id=? AND status IN ('queued','running','pending')", pid)
        if busy["n"]:
            return
        p = self.db.one("SELECT * FROM plans WHERE id=?", pid)
        if p["state"] == "done":
            return
        cnt = self.db.q("SELECT status, count(*) n FROM tests WHERE plan_id=? AND base_of IS NULL GROUP BY status", pid)
        self.db.x("UPDATE plans SET state='done' WHERE id=?", pid)
        self.db.event("plan-done", f"plan {p['name']} done: " + ", ".join(f"{r['n']} {r['status']}" for r in cnt),
                      uid=p["uid"], plan_id=pid)

    # ------------------------------------------------------------------ cleanup
    def build_refs(self, bid):
        return self.db.one("SELECT count(*) n FROM attempts WHERE build_id=? AND status IN ('queued','running','starting')",
                           bid)["n"] + self.db.one("SELECT count(*) n FROM builds WHERE id=? AND status='building'", bid)["n"]

    def cleanable_builds(self, req=None):
        """Builds nothing needs. A user's filters (cq clean builds --plan/--user/--status/--older-than/--bigger-than)
        narrow the list as they do for logs; --plan and --user match any live plan sharing the build's dir, and the
        owner names every chat sharing it, so a chat freeing its own build sees who else used it."""
        req = req or {}
        out = []
        seen = set()
        for b in self.db.q("SELECT b.*, c.name cname FROM builds b JOIN plans p ON b.plan_id=p.id JOIN clients c ON "
                           "p.client_id=c.id WHERE b.deleted=0 AND b.path IS NOT NULL AND b.status IN ('ready','failed') "
                           "ORDER BY b.built"):
            if b["hold_until"] > now() or self.build_refs(b["id"]):
                continue
            tree = self.site.trees.get(b["tree"], {})
            if tree.get("external_build") and b["path"] == tree["external_build"]:
                continue        # never delete an external tree
            if tree.get("kernel"):
                continue        # a registered rig kernel (<kvm.kernels>/<id>): the rig manages those
            # a path shared by several build rows: every one of them must be free, deleted rows too (a queued test
            # on a deleted row would reuse this dir, or rebuild it here), and rows of the same commit that may reuse it
            others = self.db.q("SELECT * FROM builds WHERE id!=? AND (path=? OR (tree=? AND sha=? AND flavour=? AND "
                               "(uid=? OR shared=1)))", b["id"], b["path"], b["tree"], b["sha"], b["flavour"], b["uid"])
            if any(o["hold_until"] > now() or self.build_refs(o["id"]) for o in others):
                continue
            top = os.path.dirname(os.path.dirname(b["path"].rstrip("/")))   # .../<tree>-<sha>-<flavour>
            if top in seen:
                continue
            seen.add(top)
            users = self.db.q("SELECT DISTINCT c.name cname, c.user cuser, p.name pname, p.state pstate FROM builds o JOIN plans p ON "
                              "o.plan_id=p.id JOIN clients c ON p.client_id=c.id WHERE o.deleted=0 AND (o.id=? OR o.path=?) "
                              "ORDER BY o.id", b["id"], b["path"])
            if req.get("plan") and (req["plan"] not in {u["pname"] for u in users} or any(
                    u["pname"] != req["plan"] and u["pstate"] not in ("done", "cancelled") for u in users)):
                continue        # --plan frees that plan's builds: not one another live plan still shares
            if req.get("user") and req["user"] not in {u["cuser"] for u in users}:
                continue
            if req.get("status") and b["status"] != req["status"]:
                continue
            if req.get("older_than_h") and (b["built"] or 0) > now() - float(req["older_than_h"]) * 3600:
                continue
            if req.get("bigger_than_mb") and du(top) < float(req["bigger_than_mb"]) * 2**20:
                continue
            owner = ", ".join(dict.fromkeys(u["cname"] for u in users)) or b["cname"]
            out.append({"kind": "build", "id": b["id"], "path": top, "owner": owner, "uid": b["uid"], "plan_id": b["plan_id"], "tree": b["tree"],
                        "sha": b["sha"], "repo": self.mirror_path(b)})
        orphans = [] if req.get("plan") or req.get("user") or req.get("status") else self.orphan_builds(seen)
        if req.get("older_than_h"):
            orphans = [o for o in orphans if mtime(o["path"]) < now() - float(req["older_than_h"]) * 3600]
        if req.get("bigger_than_mb"):
            orphans = [o for o in orphans if du(o["path"]) >= float(req["bigger_than_mb"]) * 2**20]
        return orphans + out

    def orphan_builds(self, seen):
        """Build dirs no build row points at: a rebuild onto another commit, or an older cq, left them. Pure waste,
        so they come first. Kernel dirs belong to the rig; a dir younger than ten minutes is left alone."""
        out = []
        bases = [(os.path.join(self.site.root, "shared", "builds"), None)]
        users = os.path.join(self.site.root, "users")
        for u in (os.listdir(users) if os.path.isdir(users) else []):
            if u.isdigit():
                bases.append((self.site.builds_dir(int(u)), int(u)))
        for base, uid in bases:
            try:
                names = os.listdir(base)
            except OSError:
                continue
            for n in sorted(names):
                m = re.fullmatch(r"(.+)-([0-9a-f]{12})-([^/]+)", n)
                top = os.path.join(base, n)
                if not m or n.startswith("kernel-") or top in seen or not os.path.isdir(top):
                    continue
                if self.db.one("SELECT id FROM builds WHERE path=? OR path LIKE ?", top, top + "/%"):
                    continue
                try:
                    if now() - os.stat(top).st_mtime < float(os.environ.get("CQ_ORPHAN_AGE", 600)):
                        continue
                except OSError:
                    continue
                repo = os.path.join(os.path.dirname(base), "repos", f"{m.group(1)}.git")
                out.append({"kind": "build", "id": None, "path": top, "owner": "no build (left by a rebuild)",
                            "uid": uid, "plan_id": None, "tree": m.group(1), "sha": m.group(2), "repo": repo})
        return out

    def cleanable_logs(self, req):
        sql = ("SELECT a.*, t.name tname, t.plan_id tplan, c.name cname, c.user cuser FROM attempts a JOIN tests t ON a.test_id=t.id "
               "JOIN plans p ON t.plan_id=p.id JOIN clients c ON p.client_id=c.id WHERE a.logs_deleted=0 AND "
               "a.dir IS NOT NULL AND a.status NOT IN ('queued','running','starting') AND a.hold_until<?")
        args = [now()]
        if req.get("older_than_h"):
            sql += " AND a.ended<?"
            args.append(now() - float(req["older_than_h"]) * 3600)
        if req.get("user"):
            sql += " AND c.user=?"
            args.append(req["user"])
        if req.get("status"):
            sql += " AND a.status=?"
            args.append(req["status"])
        if req.get("plan"):
            sql += " AND p.name=?"
            args.append(req["plan"])
        rows = self.db.q(sql + " ORDER BY a.ended", *args)
        out = []
        for a in rows:
            if self.held_until(a["tplan"], a["tname"]) > now():
                continue
            if req.get("bigger_than_mb") and du(a["dir"]) < float(req["bigger_than_mb"]) * 2**20:
                continue
            out.append({"kind": "logs", "id": a["id"], "path": a["dir"], "owner": f"{a['cuser']}/{a['cname']}",
                        "uid": a["uid"], "plan_id": a["tplan"], "ended": a["ended"]})
        return out

    def delete_item(self, it, by):
        if it["kind"] == "build":
            src = os.path.join(it["path"], "src")
            if it.get("repo") and os.path.exists(os.path.join(src, ".git")):
                subprocess.run(["git", "-c", "safe.directory=*", "-C", it["repo"], "worktree", "remove", "--force",
                                src], capture_output=True)
            shutil.rmtree(it["path"], ignore_errors=True)
            if it.get("repo") and os.path.isdir(os.path.join(it["repo"], "worktrees")):
                # the records of worktree checkouts (older cq) whose dirs are now gone: GBs of submodule repos each
                subprocess.run(["git", "-c", "safe.directory=*", "-C", it["repo"], "worktree", "prune"],
                               capture_output=True)
            self.db.x("UPDATE builds SET deleted=1, status='pending' WHERE path LIKE ? AND status!='building'",
                      it["path"] + "/%")
        else:
            # keep the small, useful part: the result and the failure excerpt stay in the database
            shutil.rmtree(it["path"], ignore_errors=True)
            self.db.x("UPDATE attempts SET logs_deleted=1 WHERE id=?", it["id"])
        self.db.event("clean", f"{by} deleted {it['kind']} of {it['owner']}: {it['path']}", uid=it.get("uid"),
                      plan_id=it.get("plan_id"))

    def auto_clean(self):
        # the floor, plus what a build waiting on it needs (dispatch sets that again each pass while one waits)
        need, self.floor_need = self.floor_need, 0
        floor = self.site["min_free_gb"] * 2**30
        if shutil.disk_usage(self.site.disk_path).free >= floor + need * 2**30:
            return
        # what a chat may still be reading goes last, or not at all: failure logs younger than floor_keep_failed_h
        # and every log of a plan still active (2026-11-26: a failure's logs went minutes after it failed)
        keep_h = float(self.site.get("floor_keep_failed_h", 24))
        active = {r["id"] for r in self.db.q("SELECT id FROM attempts a WHERE a.test_id IN (SELECT t.id FROM tests t "
                                              "JOIN plans p ON t.plan_id=p.id WHERE p.state NOT IN ('done','cancelled'))")}
        old_enough = {it["id"] for it in self.cleanable_logs({"older_than_h": keep_h})}
        # and nothing of a plan in its first hour after it ends: its chat wakes on plan-done and reads the logs then
        grace = float(self.site.get("floor_grace_h", 1))
        recent = {r["id"] for r in self.db.q(
            "SELECT a.id FROM attempts a JOIN tests t ON a.test_id=t.id WHERE t.plan_id IN (SELECT t2.plan_id FROM "
            "attempts a2 JOIN tests t2 ON a2.test_id=t2.id GROUP BY t2.plan_id HAVING max(a2.ended)>?)", now() - grace * 3600)}
        active |= recent
        order = self.cleanable_builds() + \
            [it for it in self.cleanable_logs({"status": "passed"}) if it["id"] not in active] + \
            [it for it in self.cleanable_logs({}) if it["id"] not in active and it["id"] in old_enough]
        for it in order:
            if shutil.disk_usage(self.site.disk_path).free >= floor * 1.2 + need * 2**30:
                return
            self.delete_item(it, by="cq (disk below the floor)")
        if shutil.disk_usage(self.site.disk_path).free < floor and now() - self.last_floor_warn > 3600:
            self.last_floor_warn = now()
            self.db.event("host", f"disk below the floor ({self.site['min_free_gb']} GB) and only logs still in use "
                          f"are left (active plans, failures under {keep_h:g} h): free space outside cq, or "
                          f"`cq clean logs` what you have read")


def mtime(path):
    try:
        return os.stat(path).st_mtime
    except OSError:
        return now()


def disk_blocks(path):
    """Bytes the files under path take on disk (sparse files and holes count as they are)."""
    tot = 0
    for dp, _, fs in os.walk(path):
        for f in fs:
            try:
                tot += os.lstat(os.path.join(dp, f)).st_blocks * 512
            except OSError:
                pass
    return tot


def du(path):
    tot = 0
    for dp, _, fs in os.walk(path):
        for f in fs:
            try:
                tot += os.lstat(os.path.join(dp, f)).st_size
            except OSError:
                pass
    return tot


def demangle(text):
    """C++ names in a stack trace, readable: what a known_cores regex is written against."""
    try:
        return subprocess.run(["c++filt"], input=text, capture_output=True, text=True, timeout=30).stdout or text
    except (OSError, subprocess.TimeoutExpired):
        return text


def read_json(p):
    try:
        with open(p) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def boot_time():
    """When this host booted (epoch s). CQ_BOOT_TIME overrides it, for tests."""
    if os.environ.get("CQ_BOOT_TIME"):
        return float(os.environ["CQ_BOOT_TIME"])
    with open("/proc/stat") as f:
        for line in f:
            if line.startswith("btime "):
                return float(line.split()[1])
    return 0.0


def unit_active(unit):
    if not unit:
        return False
    r = subprocess.run(["systemctl", "show", "-p", "ActiveState", "--value", unit + ".service"], capture_output=True,
                       text=True)
    return r.stdout.strip() in ("active", "activating", "deactivating", "reloading")


def terminate(proc):
    try:
        os.killpg(proc.pid, 15)
    except ProcessLookupError:
        pass


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        creds = self.request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        _pid, uid, _gid = struct.unpack("3i", creds)
        try:
            req = json.loads(self.rfile.readline())
            fn = getattr(self.server.broker, "op_" + str(req.get("op")), None)
            if not fn:
                raise ValueError(f"unknown op {req.get('op')!r}")
            with self.server.broker.lock:
                rep = fn(uid, req)
                if req.get("op") not in ("guide", "news", "msg_inbox", "msg_thread"):
                    try:
                        n = self.server.broker.notice(uid, req.get("name"))
                        if n:
                            rep["notice"] = n
                    except Exception:
                        traceback.print_exc()
            rep["ok"] = True
        except (ValueError, KeyError, planmod.PlanError) as e:
            rep = {"ok": False, "error": str(e)}
        except Exception as e:
            traceback.print_exc()
            rep = {"ok": False, "error": f"broker error: {e!r}"}
        self.wfile.write((json.dumps(rep, default=str) + "\n").encode())


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def main():
    site = Site()
    br = Broker(site)
    try:
        os.unlink(site.socket)
    except OSError:
        pass
    srv = Server(site.socket, Handler)
    srv.broker = br
    os.chmod(site.socket, 0o666)    # anyone may connect; identity comes from SO_PEERCRED
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    print(f"cq-broker: {'root' if br.root_mode else 'shared-identity'} mode, socket {site.socket}, db {site.db}",
          flush=True)
    import signal as _s
    stop = {"now": False}

    def _term(*_):
        stop["now"] = True
    _s.signal(_s.SIGTERM, _term)
    _s.signal(_s.SIGINT, _term)
    while not stop["now"] and not br.restart_requested:
        try:
            br.tick()
        except Exception:
            traceback.print_exc()
        time.sleep(1)
    if br.restart_requested:
        # a new version is in place: hand over to it (same pid, so systemd keeps tracking us); the new broker
        # re-adopts the running steps from their units
        print("cq-broker: restarting into the new version", flush=True)
        time.sleep(1)                     # let the upgrade request's reply go out
        srv.shutdown()
        srv.server_close()
        os.execv(sys.executable, [sys.executable, "-m", "cq.broker"])
    if br.root_mode:
        # steps run in their own systemd units and outlive us; the next broker re-adopts them
        print(f"cq-broker: stopping; {len(br.running)} running steps continue in their units", flush=True)
        srv.shutdown()
        return
    # dev mode: steps are our children, so finish them first; nothing new starts
    print(f"cq-broker: stopping; waiting for {len(br.running)} running steps", flush=True)
    while br.running:
        with br.lock:
            br.reap()
        time.sleep(1)
    srv.shutdown()


if __name__ == "__main__":
    main()
