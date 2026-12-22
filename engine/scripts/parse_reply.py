#!/usr/bin/env python3
"""usage: parse_reply.py <raw claude -p json> <out json> <expected type> [--same-as <file>]   (scripts/router.sh)
The role's reply is one JSON object in "result". Tolerated: text or a fence around it, and a reply whose tail
slid into tool-call markup (`...}]</parameter><parameter name="findings">[]</parameter>...</invoke>`): the
fields given as <parameter> tags are merged into the JSON head. A verdict must carry verdict approve or
changes_requested and a findings list. When "result" holds none (the session went on after printing it, e.g. after a
background job), the last valid one in the session transcript (~/.claude/projects/*/<session_id>.jsonl) is taken.
A reply with a non-ASCII string or key is not written to <out>: it goes to <out>.rejected (the router asks again in
English). --same-as <file>: the resent reply must keep the decisive fields of that rejected one (changed()).
Exit 0 written, 1 no valid reply or changed fields (nothing is written), 3 valid but not ASCII."""
import glob, json, os, re, sys

PARAM = re.compile(r'<parameter name="([A-Za-z_]+)">(.*?)</parameter>', re.S)


def decode(text):
    """the reply object, or raises ValueError"""
    if "{" not in text:
        raise ValueError("no JSON object")
    try:
        return json.loads(text[text.index("{"):text.rindex("}") + 1])
    except ValueError:
        pass
    cut = text.find("</parameter>")
    if cut < 0:
        raise ValueError("not JSON and no parameter markup")
    head = text[text.index("{"):cut].rstrip()
    for tail in ("}", "]}", "}]}", '"}]}'):
        try:
            msg = json.loads(head + tail)
            break
        except ValueError:
            continue
    else:
        raise ValueError("the JSON head before the markup does not close")
    for k, v in PARAM.findall(text[cut:]):
        try:
            msg.setdefault(k, json.loads(v))
        except ValueError:
            msg.setdefault(k, v.strip())
    return msg


def valid(msg, expect):
    if expect == "report":
        return msg.get("type") in ("report", "blocked")
    if msg.get("type") != expect:
        return False
    if expect == "verdict":
        return msg.get("verdict") in ("approve", "changes_requested") and isinstance(msg.get("findings", []), list)
    return True


def from_transcript(session_id, expect):
    """the last assistant text of the session that decodes to a valid <expect>, or None"""
    if not re.match(r"^[0-9a-f-]{20,}$", session_id or ""):
        return None
    texts = []
    for path in glob.glob(os.path.expanduser(f"~/.claude/projects/*/{session_id}.jsonl")):
        for line in open(path, errors="replace"):
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if d.get("type") == "assistant":
                for b in (d.get("message") or {}).get("content") or []:
                    if isinstance(b, dict) and b.get("type") == "text":
                        texts.append(b.get("text", ""))
    for t in reversed(texts):
        try:
            msg = decode(t.strip())
        except ValueError:
            continue
        if isinstance(msg, dict) and valid(msg, expect):
            return msg
    return None


def non_ascii(msg, path=""):
    """the paths of the strings (values and keys) of msg that are not ASCII; the paths themselves are ASCII"""
    if isinstance(msg, str):
        return [] if msg.isascii() else [path]
    if isinstance(msg, list):
        return [p for i, v in enumerate(msg) for p in non_ascii(v, f"{path}[{i}]")]
    found = []
    if isinstance(msg, dict):
        for k, v in msg.items():
            sub = f"{path}.{k}" if path else k
            sub = sub.encode("ascii", "backslashreplace").decode()
            found += ([] if k.isascii() else [sub]) + non_ascii(v, sub)
    return found


def decisive(msg):
    """{field: value or list of tuples} of everything a resend must not change"""
    def rows(items, *keys):
        return [tuple(x.get(k) if isinstance(x, dict) else x for k in keys) for x in items or []]
    return {"type": msg.get("type"), "verdict": msg.get("verdict"), "commit": msg.get("commit"),
            "design_issue": bool(msg.get("design_issue")),
            "requirement_level_issue": bool(msg.get("requirement_level_issue")),
            "findings": rows(msg.get("findings"), "file", "line", "severity"),
            "checks": rows(msg.get("checks"), "result"), "self_review": bool(msg.get("self_review"))}


def changed(msg, old):
    """names of the decisive fields that differ; an old string that is not ASCII is not compared"""
    def same(a, b):
        if isinstance(a, str) and not a.isascii():
            return True
        if isinstance(a, (list, tuple)):
            return isinstance(b, (list, tuple)) and len(a) == len(b) and all(map(same, a, b))
        return a == b
    new, was = decisive(msg), decisive(old)
    return [k for k in was if not same(was[k], new[k])]


def main():
    raw, out, expect = sys.argv[1:4]
    opts = sys.argv[4:]
    # read first: a second rejection writes to the same path
    old = json.load(open(opts[1])) if opts[:1] == ["--same-as"] else None
    d = json.load(open(raw))
    text = d.get("result", "").strip()
    try:
        msg = decode(text)
        why = "" if isinstance(msg, dict) and valid(msg, expect) else f"not a valid {expect}"
    except ValueError as e:
        msg, why = None, str(e)
    if why:
        msg = from_transcript(d.get("session_id", ""), expect)
        if msg is None:
            print(f"bad reply: {why} (and none in the session transcript)", file=sys.stderr)
            return 1
        print(f"reply taken from the session transcript: the final result held {why}", file=sys.stderr)
    if expect == "verdict":
        msg.setdefault("findings", [])
    bad = non_ascii(msg)
    if bad:
        json.dump(msg, open(out + ".rejected", "w"), indent=1)
        print(f"not plain English ASCII: {', '.join(bad[:8])}", file=sys.stderr)
        return 3
    diff = changed(msg, old) if old is not None else []
    if diff:
        print(f"the resend changed {', '.join(diff)}", file=sys.stderr)
        return 1
    json.dump(msg, open(out, "w"), indent=1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
