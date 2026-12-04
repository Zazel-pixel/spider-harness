"""Count, per arm, the tool steps of the turn logs by the way they ended. One block per step."""
import collections, glob, re, sys
runs = sys.argv[1]
CATS = [
    ("shell syntax", re.compile(r"Syntax error|Bad substitution|bad substitution|syntax error near|time: not found|\[\[: not found|source: not found")),
    ("missing tool", re.compile(r"exit_code=127|: not found|command not found|No such file or directory: '(?:python|pip|node)")),
    ("time limit", re.compile(r"Timeout after \d+s")),
    ("blocked pivot", re.compile(r"\[BLOCKED_PIVOT\]")),
    ("duplicate blocked", re.compile(r"\[DUPLICATE_BLOCKED\]")),
]
for arm in ("spider-r6", "spider-r7"):
    tot = collections.Counter(); trials = collections.defaultdict(collections.Counter); logs = steps = failed = 0
    for d in sorted(glob.glob(f"{runs}/tb7-{arm}-*/*/agent/spider-turns")):
        files = glob.glob(d + "/*.md")
        if not files:
            continue
        logs += 1
        key = d.split("/")[-4].replace(f"tb7-{arm}-", "")
        for f in files:
            n = len(re.findall(r"^### Step \d+ — time_rewind", open(f, errors="replace").read(), flags=re.M))
            if n:
                tot["rewind"] += n; trials["rewind"][key] += n
            blocks = re.split(r"^### Step \d+ — tool_call\n", open(f, errors="replace").read(), flags=re.M)[1:]
            for b in blocks:
                steps += 1
                b = re.split(r"^## |^### ", b, flags=re.M)[0]
                status = re.search(r"- Status: `(\w+)`", b)
                result = b.split("```text", 1)[1] if "```text" in b else ""
                if status and status.group(1) == "failed":
                    failed += 1
                done = False
                for name, rx in CATS:
                    if rx.search(result):
                        if name in ("shell syntax", "missing tool") and done:
                            continue
                        tot[name] += 1; trials[name][key] += 1
                        done = done or name == "shell syntax"
    print(f"{arm}: {logs} logs, {steps} tool steps, {failed} failed")
    for name in [c[0] for c in CATS] + ["rewind"]:
        t = trials[name]
        print(f"   {name:18s} {tot[name]:3d} in {len(t):2d} trials   {dict(t.most_common(5))}")
