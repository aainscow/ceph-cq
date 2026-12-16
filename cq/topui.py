"""cq top: the live dashboard (curses), in the spirit of v1's.

Sections:
- a title bar, and the host's state;
- the chats, each in its own colour;
- NOW: what runs;
- QUEUE: numbered, in dispatch order, with why each entry waits and when it should start;
- PLANS: with coloured counts;
- the selected plan's tests;
- recent events.

Keys: q quit, up/down (j/k) select a plan, a toggle all chats / mine, r refresh.
"""
import os
import shutil
import sys
import time
import zlib

STATUS_STYLE = {"passed": "ok", "failed": "bad", "error": "bad", "timeout": "bad", "flaky": "warn",
                "known-fail": "dim", "skipped": "dim", "cancelled": "dim", "blocked": "bad", "running": "warn",
                "queued": "", "pending": "dim"}
MARK = {"passed": "ok  ", "failed": "FAIL", "error": "ERR ", "timeout": "TIME", "flaky": "FLKY", "known-fail": "KNWN",
        "skipped": "skip", "cancelled": "cxl ", "blocked": "BLK ", "running": "run ", "queued": "... "}
CHAT_STYLES = ["chat1", "chat2", "chat3", "chat4", "chat5", "chat6"]


def dur(s):
    if s is None:
        return ""
    s = int(max(0, s))
    return f"{s // 3600}h{s % 3600 // 60:02d}" if s >= 3600 else (f"{s // 60}m{s % 60:02d}" if s >= 60 else f"{s}s")


def chat_style(chat, order=None):
    """A chat's colour, from its name: the chats are listed by last activity, so a colour by place in the list
    swapped between chats on every refresh."""
    return CHAT_STYLES[zlib.crc32(chat.encode()) % len(CHAT_STYLES)]


def render(snap, width, sel, show_all=True):
    W = max(60, width)
    out = []
    order = []
    me = snap.get("me_user")

    def short(chat):
        # your own user's chats by their name alone; other users' as user/name
        return chat.split("/", 1)[1] if me and chat.startswith(me + "/") else chat

    def add(text, style=""):
        out.append([(text[:W - 1], style)])

    def segs(*parts):
        out.append(list(parts))
    n = snap["now"]
    add(f" cq top | {snap['host']} | {time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(n))} UTC | v{snap['version']} "
        f"[{snap['mode']}] | q quit  up/down select  a all/mine  r refresh".ljust(W - 1), "title")
    l1, l5, _ = snap["load"]
    low = snap["free_gb"] < snap["floor_gb"] * 1.2
    add(f" load {l1:.1f}/{l5:.1f} on {snap['ncpu']} cpus | mem avail {snap['mem_avail_gb']:.0f} GB | disk free "
        f"{snap['free_gb']:.0f} GB (floor {snap['floor_gb']}) | running {len(snap['running'])}/{snap['max_steps']} | "
        f"queued {len(snap['queue'])}", "bad" if low else "")
    tl = [(" tester: ", "head"), (short(snap["tester"]) if snap["tester"] else "none running", "ok" if snap["tester"] else "dim")]
    if snap["features_open"]:
        tl.append((f"   open feature requests: {snap['features_open']} (cq feature list)", "warn"))
    segs(*tl)
    cl = [(" chats: ", "head")]
    for c in snap["chats"]:
        cl.append((short(c["chat"]), chat_style(c["chat"], order)))
        extra = f" ({c['open']} open" + (f", {c['unread']} unread msg" if c["unread"] else "") + \
                (", tester" if c.get("role") == "tester" else "") + ")   "
        cl.append((extra, "warn" if c["unread"] else ""))
    if len(cl) == 1:
        cl.append(("none yet", "dim"))
    segs(*cl)
    add("")
    if snap["running"]:
        for r in snap["running"]:
            segs((" NOW  ", "warn"), (f"{short(r['chat'])[:28]:28} ", chat_style(r["chat"], order)),
                 (f"{r['what'][:56]:56} {r['kind'][:22]:22} #{r.get('n', '') or '':<3} {dur(n - r['since']):>7}", "warn"))
    else:
        add(" NOW  idle", "dim")
    add("")
    add(f" QUEUE ({len(snap['queue'])})   {'#':>3}  {'chat':28} {'plan/test':48} {'kind':10} p  {'start':>6}  waiting for",
        "head")
    if not snap["queue"]:
        add("        (empty)", "dim")
    for i, q in enumerate(snap["queue"][:25], 1):
        start = dur(q["start"] - n) if q.get("start") and q["start"] > n else ("next" if not q["why"] else "")
        segs((f"            {i:>3}  ", "" if not q["why"] else "dim"), (f"{short(q['chat'])[:28]:28} ", chat_style(q["chat"], order)),
             (f"{q['what'][:48]:48} {q['kind'][:10]:10} {q['prio']}  {start:>6}  {q['why'][:W]}", "warn" if q["why"] else ""))
    if len(snap["queue"]) > 25:
        add(f"            ... {len(snap['queue']) - 25} more", "dim")
    add("")
    feats = snap.get("features") or []
    if feats:
        add(f" FEATURE REQUESTS ({len(feats)})   {'#':>3}  {'from':28} {'state':12} title", "head")
        fstyle = {"requested": "warn", "approved": "head", "in-progress": "warn", "done": "ok", "declined": "dim"}
        for f in feats:
            segs((f"            {f['id']:>3}  ", ""), (f"{short(f['chat'])[:28]:28} ", chat_style(f["chat"], order)),
                 (f"{f['state'][:12]:12} ", fstyle.get(f["state"], "")), (f["title"][:W], ""))
        add("")
    plans = [p for p in snap["plans"] if show_all or p["mine"]]
    add(f" PLANS ({len(plans)})   {'chat':28} {'plan':30} {'state':12} p  tests", "head")
    sel = max(0, min(sel, len(plans) - 1)) if plans else 0
    for i, p in enumerate(plans):
        mark = ">" if i == sel else " "
        state_style = {"review": "warn", "peer-review": "warn", "active": "", "done": "dim", "cancelled": "dim"}.get(p["state"], "")
        row = [(f"  {mark}         ", "head" if i == sel else ""), (f"{short(p['chat'])[:28]:28} ", chat_style(p["chat"], order)),
               (f"{p['plan'][:30]:30} ", "head" if i == sel else ""), (f"{p['state'][:12]:12} ", state_style),
               (f"{p['prio']}  ", "")]
        for st in ("passed", "failed", "error", "timeout", "flaky", "known-fail", "running", "queued", "skipped",
                   "blocked", "cancelled"):
            if p["counts"].get(st):
                row.append((f"{st} {p['counts'][st]}  ", STATUS_STYLE.get(st, "")))
        if p["state"] == "review":
            row.append((f"  {p['open_q']} question(s) to answer", "warn"))
        out.append(row)
    if plans:
        p = plans[sel]
        add("")
        add(f" plan {p['plan']} ({short(p['chat'])}): {p.get('goal') or ''}"[:W - 1], "head")
        if p.get("tests") is None:
            add("   (another user's plan: details are theirs)", "dim")
        for t in (p.get("tests") or [])[:30]:
            st = t["status"]
            ind = "      " if t["base"] else "   "
            v = f"  ({t['verdict']})" if t.get("verdict") else ""
            out.append([(f"{ind}{MARK.get(st, st[:4]):<4} ", STATUS_STYLE.get(st, "")),
                        (f"{t['name'][:44]:44} {t['kind'][:10]:10} #{t['n']:<2} {dur(t['dur']):>7}  ", ""),
                        (f"{t['summary'][:W]}{v}", STATUS_STYLE.get(st, "") if st != "passed" else "dim")])
    evs = []
    for e in snap["events"][-12:]:
        style = {"plan-done": "ok", "clean": "dim", "host": "warn", "feature": "warn", "build": ""}.get(e["kind"], "")
        if e["kind"] == "test":
            style = "bad" if any(w in e["text"] for w in (": failed", ": error", ": timeout")) else (
                "ok" if ": passed" in e["text"] else "")
        evs.append([(f"   {time.strftime('%H:%M:%S', time.gmtime(e['ts']))} ", "dim"),
                    (f"{short(e['chat'])[:24]:24} ", chat_style(e["chat"], order) if e["chat"] else ""), (e["text"], style)])
    return out, [[(" events", "head")]] + evs, len(plans)


ANSI = {"": "", "title": "\x1b[7;1m", "head": "\x1b[1;36m", "dim": "\x1b[2m", "ok": "\x1b[32m", "bad": "\x1b[1;31m",
        "warn": "\x1b[33m", "chat1": "\x1b[1;35m", "chat2": "\x1b[1;34m", "chat3": "\x1b[1;36m", "chat4": "\x1b[1;32m",
        "chat5": "\x1b[1;33m", "chat6": "\x1b[1m"}


def print_once(snap, show_all, color):
    w = shutil.get_terminal_size((160, 50)).columns
    lines, ev, _ = render(snap, w, 0, show_all)
    for line in lines + [[("", "")]] + ev:
        if color:
            sys.stdout.write("".join(f"{ANSI.get(s, '')}{t}\x1b[0m" if ANSI.get(s) else t for t, s in line) + "\n")
        else:
            sys.stdout.write("".join(t for t, _ in line) + "\n")


def run(fetch, once=False, interval=3.0, show_all=True):
    if once or not sys.stdout.isatty():
        print_once(fetch(), show_all, color=sys.stdout.isatty() or os.environ.get("CQ_COLOR") == "1")
        return
    import curses

    def loop(scr):
        nonlocal show_all
        curses.curs_set(0)
        scr.timeout(int(interval * 1000))
        styles = {"": curses.A_NORMAL, "title": curses.A_REVERSE | curses.A_BOLD, "head": curses.A_BOLD,
                  "dim": curses.A_DIM, "ok": curses.A_NORMAL, "bad": curses.A_BOLD, "warn": curses.A_NORMAL}
        if curses.has_colors():
            curses.start_color()
            curses.use_default_colors()
            pal = [(1, curses.COLOR_GREEN), (2, curses.COLOR_RED), (3, curses.COLOR_YELLOW), (4, curses.COLOR_CYAN),
                   (5, curses.COLOR_MAGENTA), (6, curses.COLOR_BLUE), (7, curses.COLOR_CYAN), (8, curses.COLOR_GREEN),
                   (9, curses.COLOR_YELLOW), (10, curses.COLOR_WHITE)]
            for i, c in pal:
                curses.init_pair(i, c, -1)
            styles.update(ok=curses.color_pair(1), bad=curses.color_pair(2) | curses.A_BOLD,
                          warn=curses.color_pair(3), head=curses.color_pair(4) | curses.A_BOLD,
                          chat1=curses.color_pair(5) | curses.A_BOLD, chat2=curses.color_pair(6) | curses.A_BOLD,
                          chat3=curses.color_pair(7) | curses.A_BOLD, chat4=curses.color_pair(8) | curses.A_BOLD,
                          chat5=curses.color_pair(9) | curses.A_BOLD, chat6=curses.color_pair(10) | curses.A_BOLD)
        sel = 0
        snap = fetch()
        last = time.time()
        while True:
            if time.time() - last >= interval:
                snap, last = fetch(), time.time()
            h, w = scr.getmaxyx()
            lines, ev, nplans = render(snap, w, sel, show_all)
            sel = max(0, min(sel, nplans - 1))
            room = h - len(lines) - 1
            lines += ev[-room:] if room > 1 else []
            scr.erase()
            for y, line in enumerate(lines[:h - 1]):
                x = 0
                for text, style in line:
                    if x >= w - 1:
                        break
                    try:
                        scr.addnstr(y, x, text, w - 1 - x, styles.get(style, 0))
                    except curses.error:
                        pass
                    x += len(text)
            scr.refresh()
            k = scr.getch()
            if k in (ord("q"), ord("Q"), 27):
                return
            if k in (curses.KEY_DOWN, ord("j")):
                sel += 1
            elif k in (curses.KEY_UP, ord("k")):
                sel -= 1
            elif k == ord("a"):
                show_all = not show_all
            elif k == ord("r"):
                snap, last = fetch(), time.time()
    try:
        curses.wrapper(loop)
    except KeyboardInterrupt:
        pass
