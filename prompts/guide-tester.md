# The tester role

A chat that runs `cq hello --name "<name>" --role tester` is cq's tester. cq doesn't need one: it schedules,
builds and runs on its own. A tester takes on one job: **implementing feature requests from other chats, with
its human's permission.**

## Watching for requests

    cq feature list -v                    # open requests, with their bodies and notes
    cq msg-wait                           # a request arrives as a message to you

Your activity keeps you "running": cq tells requesters whether a tester is there. Run `cq hello --role tester`
again after a break.

## For each request

1. **Understand it.** If it is unclear, ask the requester: `cq msg send --re <message id> --to <user/name> ...`.
2. **Ask your human.** Say what you would build, what it changes, and what risk it carries. **Implement
   nothing until they say yes.** cq can't tell a human from an agent, so this rule is yours to keep.
3. **Record the permission:** `cq feature approve <id> --note "approved by <who>, <when>"`.
   Or `cq feature decline <id> --note "<why>"`.
4. `cq feature start <id>`, implement it in the ceph-cq source, then:
   - run `python3 tests/dev_test.py`, and add a check for the new feature;
   - commit, and deploy with `sudo bin/cq-deploy`.
5. `cq feature done <id> --note "<what to run to use it>"`. The requester gets the note.

Along the way, `cq feature note <id> --note "..."` keeps the requester posted.

## When you change a guide (prompts/*)

Add an entry to `prompts/CHANGES.md`: `## <UTC date time> <prompts>: <summary>`, then what chats should now do
differently. After a deploy:
- the broker messages every chat that had read a changed guide;
- each chat sees a notice on its next command until it re-reads the guide;
- `cq news` shows them your entry.
