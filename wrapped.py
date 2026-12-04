#!/usr/bin/env python3
"""Claude Wrapped: a year-in-review of your Claude Code usage, computed from local session logs.

    python wrapped.py                  # this year, opens the HTML slideshow
    python wrapped.py --share          # share-safe: project, session and file names hidden
    python wrapped.py --year all       # everything on disk
    python wrapped.py --no-open        # build only, print the summary

Security model (checked by tests/test_wrapped.py):
- Standard library only. No network module is imported, nothing is sent anywhere.
- Reads ~/.claude/projects/**/*.jsonl and nothing else. Writes only to the output folder
  (default ~/.claude/wrapped/).
- Never stores or shows prompt or response text: only counts, lengths, tool names and timestamps.
- --share replaces project, session and file names with neutral labels and scrubs anything that
  looks like a key or token from every label.

Inspired by natedemoss/Claude-Code-Wrapped-Skill (MIT). Rewritten from scratch: that version needs
~/.claude/stats-cache.json, which many installs (e.g. the desktop app) never write, and it counts
only tools, files and slash commands.
"""
import argparse
import collections
import datetime as dt
import hashlib
import html
import json
import os
import re
import sys
import time
from concurrent.futures import ProcessPoolExecutor

CACHE_VERSION = 6
PACK_VERSIONS = (3, 4, 5, 6)     # older device packs still merge; their newer stats count as 0
CLAUDE_DIR = os.path.join(os.path.expanduser("~"), ".claude")
PROJECTS = os.path.join(CLAUDE_DIR, "projects")
DEFAULT_OUT = os.path.join(CLAUDE_DIR, "wrapped")
BIG_LINE = 512 * 1024       # lines above this are tool results / request blobs: regex only, no JSON parse
GAP_FILL_MIN = 10           # minutes between events still counted as one working stretch

# API-equivalent prices, USD per million tokens: (input, output, cache read).
# Cache writes: 5-minute = 1.25 x input, 1-hour = 2 x input. Source: Anthropic price table (Nov 2026).
PRICES = [
    ("fable-5-2", (8.0, 40.0, 0.20)), ("mythos-5-2", (8.0, 40.0, 0.20)),
    ("fable-5", (10.0, 50.0, 1.00)), ("mythos-5", (10.0, 50.0, 1.00)),
    ("opus-5-5", (4.0, 20.0, 0.20)), ("opus-5", (5.0, 25.0, 0.50)),
    ("opus-4-8", (5.0, 25.0, 0.50)), ("opus-4-7", (5.0, 25.0, 0.50)), ("opus-4-6", (5.0, 25.0, 0.50)),
    ("opus-4-5", (5.0, 25.0, 0.50)), ("opus-4", (15.0, 75.0, 1.50)),
    ("sonnet-5-5", (2.0, 10.0, 0.10)), ("sonnet-5", (2.0, 10.0, 0.20)), ("sonnet-4", (3.0, 15.0, 0.30)),
    ("haiku-5-5", (0.10, 0.50, 0.01)), ("haiku-4-5", (1.0, 5.0, 0.10)), ("haiku", (0.80, 4.0, 0.08)),
]

EXT_LANG = {
    ".py": "Python", ".lua": "Luau", ".luau": "Luau", ".js": "JavaScript", ".mjs": "JavaScript",
    ".ts": "TypeScript", ".tsx": "TypeScript", ".jsx": "JavaScript", ".html": "HTML", ".css": "CSS",
    ".md": "Markdown", ".json": "JSON", ".jsonl": "JSON", ".ps1": "PowerShell", ".sh": "Shell", ".bat": "Batch",
    ".swift": "Swift", ".kt": "Kotlin", ".java": "Java", ".go": "Go", ".rs": "Rust", ".cs": "C#",
    ".cpp": "C++", ".c": "C", ".h": "C", ".yaml": "YAML", ".yml": "YAML", ".toml": "TOML",
    ".xml": "XML", ".sql": "SQL", ".vbs": "VBScript", ".txt": "Text", ".csv": "CSV",
}
BROWSER_HINTS = ("browser", "chrome", "computer-use", "playwright")
SECRETISH = re.compile(r"(sk-[A-Za-z0-9_\-]{8,}|gh[pousr]_[A-Za-z0-9]{10,}|xox[abp]-[A-Za-z0-9\-]{8,}|"
                       r"AKIA[0-9A-Z]{12,}|[A-Za-z0-9_\-]{32,})")
RE_TS = re.compile(rb'"timestamp":\s*"([0-9T:\-]{16})')
RE_ERR = re.compile(rb'"is_error":\s*true')
# Counted, never stored: only the number of matches leaves the parser.
RE_DA = re.compile(r"[æøå]|\b(jeg|ikke|hvad|hvordan|hvorfor|også|skal|kan du|det er|lige|godt|tak)\b")
RE_SWEAR = re.compile(r"\b(fuck\w*|shit\w*|damn|wtf|bullshit|crap|lort\w*|pis|pisse\w*|fanden|satan|helvede|kraftedeme)\b")
RE_POLITE = re.compile(r"\b(please|pls|plz|thanks|thank you|thx|tak|tusind tak)\b")


def _long(path):
    """Windows: allow paths over 260 characters (subagent and workflow folders get deep)."""
    if os.name == "nt":
        path = os.path.abspath(path)
        if not path.startswith("\\\\?\\"):
            return "\\\\?\\" + path
    return path


def list_logs(root=PROJECTS):
    """(path, is_subagent) for every session log under ~/.claude/projects (or another root)."""
    out = []
    root = _long(root)
    if not os.path.isdir(root):
        return out
    for proj in os.scandir(root):
        if not proj.is_dir(follow_symlinks=False):
            continue
        for base, _dirs, files in os.walk(proj.path, followlinks=False):
            sub = base != proj.path
            for f in files:
                if f.endswith(".jsonl"):
                    out.append((os.path.join(base, f), sub))
    return out


# ---------------------------------------------------------------- per-file parsing (worker process)
def parse_file(args):
    path, is_sub = args
    tz_cache = {}

    def minute(ts16):
        m = tz_cache.get(ts16)
        if m is None:
            try:
                t = dt.datetime.strptime(ts16, "%Y-%m-%dT%H:%M").replace(tzinfo=dt.timezone.utc)
                m = int(t.timestamp() // 60)
            except ValueError:
                m = -1
            tz_cache[ts16] = m
        return m

    d = {
        "sub": is_sub, "cwd": "", "title": "", "agent": "", "minutes": set(),
        "prompts": 0, "prompt_chars": 0, "slash": collections.Counter(), "images_in": 0,
        "interrupts": 0, "rejections": 0, "tool_errors": 0, "assistant_turns": 0,
        "tools": collections.Counter(), "mcp": collections.Counter(), "skills": collections.Counter(),
        "agents": collections.Counter(), "langs": collections.Counter(), "files": collections.Counter(),
        "file_hashes": set(), "lines_written": 0, "commits": 0, "pushes": 0, "tests": 0,
        "web_searches": 0, "absolutely_right": 0, "out_chars": 0, "thinking_tokens": 0,
        "models": {}, "fast_turns": 0, "first": None, "last": None,
        # v4
        "auto_prompts": collections.Counter(), "platform": collections.Counter(), "lang": collections.Counter(),
        "swears": 0, "polite": 0, "effort": collections.Counter(), "thinking_ms": 0, "max_context": 0,
        "auto_run": 0, "longest_auto": 0, "domains": collections.Counter(), "commands": collections.Counter(),
        "compactions": 0, "api_errors": 0, "wakeups": 0, "denials": collections.Counter(),
        "versions": set(), "branches": set(),
    }
    seen_msg = set()
    try:
        fh = open(path, "rb")
    except OSError:
        return path, None
    with fh:
        for raw in fh:
            mt = RE_TS.search(raw, 0, 4096) or (RE_TS.search(raw) if len(raw) < BIG_LINE else None)
            if mt:
                m = minute(mt.group(1).decode())
                if m > 0:
                    d["minutes"].add(m)
            if len(raw) > BIG_LINE and b'"type":"assistant"' not in raw:
                d["tool_errors"] += len(RE_ERR.findall(raw, 0, 65536))
                continue
            try:
                rec = json.loads(raw)
            except ValueError:
                continue
            t = rec.get("type")
            if not d["cwd"] and rec.get("cwd"):
                d["cwd"] = rec["cwd"]
            if rec.get("version"):
                d["versions"].add(str(rec["version"])[:20])
            if rec.get("gitBranch") and rec["gitBranch"] != "HEAD":
                d["branches"].add(hashlib.sha1(f"{rec.get('cwd')}|{rec['gitBranch']}".encode()).hexdigest()[:10])
            if rec.get("wakeupSource"):
                d["wakeups"] += 1
            if rec.get("toolDenialKind"):
                d["denials"][str(rec["toolDenialKind"])[:24]] += 1
            if t == "system":
                st = rec.get("subtype")
                d["compactions"] += st == "compact_boundary"
                d["api_errors"] += st == "api_error"
            elif t == "custom-title":
                d["title"] = rec.get("customTitle") or d["title"]
            elif t == "agent-name":
                d["agent"] = rec.get("agentName") or d["agent"]
            elif t == "user":
                _user(rec, d)
            elif t == "assistant":
                _assistant(rec, d, seen_msg)
    mins = sorted(d["minutes"])
    filled = set()
    for a, b in zip(mins, mins[1:]):
        filled.add(a)
        if b - a <= GAP_FILL_MIN:
            filled.update(range(a + 1, b))
    if mins:
        filled.add(mins[-1])
        d["first"], d["last"] = mins[0], mins[-1]
    d["minutes"] = sorted(filled)
    d["file_hashes"] = sorted(d["file_hashes"])
    d["versions"] = sorted(d["versions"])
    d["branches"] = sorted(d["branches"])
    d.pop("auto_run", None)
    for k, v in list(d.items()):
        if isinstance(v, collections.Counter):
            d[k] = dict(v)
    return path, d


def _user(rec, d):
    if rec.get("isMeta") or rec.get("isSidechain") and not d["sub"]:
        return
    c = (rec.get("message") or {}).get("content")
    texts, has_result = [], False
    if isinstance(c, str):
        texts = [c]
    elif isinstance(c, list):
        for b in c:
            if not isinstance(b, dict):
                continue
            bt = b.get("type")
            if bt == "tool_result":
                has_result = True
                if b.get("is_error"):
                    d["tool_errors"] += 1
                    body = b.get("content")
                    if isinstance(body, str) and "doesn't want to proceed" in body:
                        d["rejections"] += 1
            elif bt == "text":
                texts.append(b.get("text") or "")
            elif bt == "image" and not has_result:
                d["images_in"] += 1
    if has_result or d["sub"]:
        return
    text = "\n".join(texts).strip()
    if not text:
        return
    if text.startswith("[Request interrupted"):
        d["interrupts"] += 1
        return
    origin = rec.get("origin") if isinstance(rec.get("origin"), dict) else {}
    kind = origin.get("kind") or rec.get("turnOrigin") or ""
    if kind and kind != "human" or not kind and rec.get("promptSource") in ("system", "sdk"):
        # scheduled runs, other sessions, task notifications: real prompts, but not typed by you
        d["auto_prompts"][(kind or rec.get("promptSource") or "other").replace("-", "_")[:30]] += 1
        return
    if text.startswith("<") and not text.startswith("<command-name>"):
        return  # system reminders, hook output, notifications: not a human prompt
    d["prompts"] += 1
    d["auto_run"] = 0
    d["prompt_chars"] += len(text)
    plat = rec.get("clientPlatform") or ""
    d["platform"]["phone" if plat in ("ios", "android") else "desktop app" if plat == "desktop_app"
                  else "desktop app" if rec.get("entrypoint") == "claude-desktop"
                  else "terminal" if rec.get("entrypoint") in (None, "cli") else "other"] += 1
    low = f" {text.lower()} "
    d["lang"]["Danish" if RE_DA.search(low) else "English"] += 1
    d["swears"] += len(RE_SWEAR.findall(low))
    d["polite"] += len(RE_POLITE.findall(low))
    cmd = re.match(r"<command-name>\s*(/[\w:\-]+)", text) or re.match(r"(/[\w:\-]+)", text)
    if cmd:
        d["slash"][cmd.group(1)[:40]] += 1


def _assistant(rec, d, seen):
    msg = rec.get("message") or {}
    model = msg.get("model") or ""
    mid = msg.get("id") or rec.get("requestId") or rec.get("uuid")
    if model and not model.startswith("<") and mid not in seen:
        seen.add(mid)
        d["assistant_turns"] += 1
        u = msg.get("usage") or {}
        cc = u.get("cache_creation") or {}
        w1h = cc.get("ephemeral_1h_input_tokens") or 0
        w5m = cc.get("ephemeral_5m_input_tokens")
        if w5m is None:
            w5m = max(0, (u.get("cache_creation_input_tokens") or 0) - w1h)
        m = d["models"].setdefault(model, [0, 0, 0, 0, 0, 0])
        m[0] += u.get("input_tokens") or 0
        m[1] += u.get("output_tokens") or 0
        m[2] += u.get("cache_read_input_tokens") or 0
        m[3] += w5m
        m[4] += w1h
        m[5] += 1
        ctx = (u.get("input_tokens") or 0) + (u.get("cache_read_input_tokens") or 0) + w5m + w1h
        d["max_context"] = max(d["max_context"], ctx)
        if rec.get("effort"):
            d["effort"][str(rec["effort"])[:12]] += 1
        d["thinking_ms"] += rec.get("thinkingDurationMs") or 0
        d["thinking_tokens"] += (u.get("output_tokens_details") or {}).get("thinking_tokens") or 0
        d["web_searches"] += (u.get("server_tool_use") or {}).get("web_search_requests") or 0
        if u.get("speed") == "fast":
            d["fast_turns"] += 1
    for b in msg.get("content") or []:
        if not isinstance(b, dict):
            continue
        bt = b.get("type")
        if bt == "text":
            txt = b.get("text") or ""
            d["out_chars"] += len(txt)
            d["absolutely_right"] += len(re.findall(r"absolutely right", txt, re.I))
        elif bt == "tool_use":
            _tool(b.get("name") or "?", b.get("input") or {}, d)


def _domain(url):
    m = re.match(r"https?://([^/:?#]+)", str(url or ""))
    return m.group(1).lower().removeprefix("www.")[:60] if m else ""


def _tool(name, inp, d):
    d["tools"][name] += 1
    d["auto_run"] += 1
    d["longest_auto"] = max(d["longest_auto"], d["auto_run"])
    if name.startswith("mcp__"):
        parts = name.split("__")
        server = parts[1] if len(parts) > 2 else name
        d["mcp"][re.sub(r"^[0-9a-f\-]{20,}$", "connector", server)] += 1
    if not isinstance(inp, dict):
        return
    if name == "Skill":
        d["skills"][str(inp.get("skill") or "?")[:40]] += 1
    elif name in ("Agent", "Task"):
        d["agents"][str(inp.get("subagent_type") or "general-purpose")[:40]] += 1
    elif name in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
        fp = str(inp.get("file_path") or inp.get("notebook_path") or "")
        if fp:
            base = re.split(r"[\\/]", fp)[-1]
            d["files"][base[:60]] += 1
            d["file_hashes"].add(hashlib.sha1(fp.lower().encode("utf-8", "ignore")).hexdigest()[:12])
            ext = os.path.splitext(base)[1].lower()
            d["langs"][EXT_LANG.get(ext, ext or "other")] += 1
        if name == "Write":
            d["lines_written"] += str(inp.get("content") or "").count("\n") + 1
        elif name == "Edit":
            d["lines_written"] += str(inp.get("new_string") or "").count("\n") + 1
        elif name == "MultiEdit":
            for e in inp.get("edits") or []:
                if isinstance(e, dict):
                    d["lines_written"] += str(e.get("new_string") or "").count("\n") + 1
    elif name == "WebFetch" or name.endswith("__navigate") or name.endswith("preview_start"):
        dom = _domain(inp.get("url"))
        if dom and dom not in ("localhost", "127.0.0.1") and not dom.startswith("192.168."):
            d["domains"][dom] += 1
    if name in ("Bash", "PowerShell"):
        cmd = str(inp.get("command") or "")
        first = re.match(r"\s*(?:cd [^&;|]+(?:&&|;)\s*)?([A-Za-z][\w.\-]*)(?![\w.\-]*=)", cmd)
        if first:
            d["commands"][first.group(1).lower()[:24]] += 1
        d["commits"] += len(re.findall(r"\bgit\b[^\n|;&]*\bcommit\b", cmd))
        d["pushes"] += len(re.findall(r"\bgit\b[^\n|;&]*\bpush\b", cmd))
        d["tests"] += len(re.findall(r"\b(pytest|npm (run )?test|cargo test|go test|unittest|selftest)\b", cmd))


# ---------------------------------------------------------------- cache
def load_cache(out_dir):
    p = os.path.join(out_dir, "cache.json")
    try:
        with open(p, encoding="utf-8") as f:
            c = json.load(f)
        if c.get("v") == CACHE_VERSION:
            return c["files"]
    except (OSError, ValueError, KeyError):
        pass
    return {}


def save_cache(out_dir, files):
    p = os.path.join(out_dir, "cache.json")
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"v": CACHE_VERSION, "files": files}, f)
    os.replace(tmp, p)


def collect(out_dir, workers, quiet=False, root=PROJECTS):
    logs = list_logs(root)
    cache = load_cache(out_dir)
    todo, result = [], {}
    for path, sub in logs:
        try:
            st = os.stat(path)
        except OSError:
            continue
        key = f"{st.st_size}:{int(st.st_mtime)}"
        hit = cache.get(path)
        if hit and hit.get("k") == key:
            result[path] = hit
        else:
            todo.append(((path, sub), key))
    if todo:
        total = sum(os.path.getsize(p) for (p, _), _ in todo if os.path.exists(p))
        if not quiet:
            print(f"  reading {len(todo)} new or changed logs ({total / 1e9:.1f} GB), {len(result)} cached ...",
                  flush=True)
        keys = {p: k for (p, _), k in todo}
        done, t0 = 0, time.time()
        with ProcessPoolExecutor(max_workers=workers) as ex:
            for path, d in ex.map(parse_file, [a for a, _ in todo], chunksize=4):
                done += 1
                if d is not None:
                    d["k"] = keys[path]
                    result[path] = d
                if not quiet and (done % 200 == 0 or done == len(todo)):
                    print(f"    {done}/{len(todo)}  {time.time() - t0:.0f}s", flush=True)
        save_cache(out_dir, result)
    return result


# ---------------------------------------------------------------- other devices (Mac, laptop, ...)
PACK_KIND = "claude-wrapped-device-pack"


def this_device():
    return {"darwin": "Mac", "win32": "Windows PC"}.get(sys.platform, "Linux")


def _rle(mins):
    """Sorted minutes -> [[start, length], ...]. Sessions are mostly contiguous, so this is tiny."""
    out = []
    for m in mins:
        if out and m == out[-1][0] + out[-1][1]:
            out[-1][1] += 1
        else:
            out.append([m, 1])
    return out


def _unrle(runs):
    return [s + i for s, n in runs for i in range(n)]


def export_pack(files, device, path):
    """Counts-only pack of this machine's usage, to merge on another machine with --add.
    No paths: the working folder is reduced to its project name, log paths become numbers."""
    packed = {}
    for i, d in enumerate(files.values()):
        e = {k: v for k, v in d.items() if k not in ("k", "minutes", "file_hashes", "cwd")}
        e["project"] = nice_project(d.get("cwd", ""))
        e["minutes"] = _rle(d["minutes"])
        e["file_hashes"] = [h[:12] for h in d.get("file_hashes") or []]
        packed[str(i)] = e
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"kind": PACK_KIND, "v": CACHE_VERSION, "device": device, "files": packed}, f,
                  separators=(",", ":"))
    return len(packed)


def load_pack(path):
    with open(path, encoding="utf-8") as f:
        p = json.load(f)
    if p.get("kind") != PACK_KIND or p.get("v") not in PACK_VERSIONS:
        raise ValueError(f"{path} is not a device pack from this version of wrapped.py")
    dev = str(p.get("device") or "Other device")[:40]
    out = {}
    for i, e in p["files"].items():
        e["minutes"] = _unrle(e["minutes"])
        e["cwd"] = e.pop("project", "")
        e["device"] = dev
        out[f"{dev}:{i}"] = e
    return dev, out


# ---------------------------------------------------------------- aggregation
def price_for(model):
    m = model.lower()
    for key, p in PRICES:
        if key in m:
            return p
    return (3.0, 15.0, 0.30)


def nice_project(cwd):
    if not cwd:
        return "Unknown"
    parts = [p for p in re.split(r"[\\/]", cwd) if p]
    if any("scratch" in p for p in parts):
        return "No-folder chats"
    if len(parts) <= 3 and len(parts) >= 2 and parts[-2].lower() in ("users", "home"):
        return "Home folder"
    if "worktrees" in parts:
        i = parts.index("worktrees")
        if i >= 2:
            return parts[i - 2]
    return parts[-1] if parts else cwd


def scrub(label):
    return SECRETISH.sub("***", str(label))


DEVICE_KEYS = ("my_hours", "agent_hours", "sessions", "subagent_runs", "prompts", "tool_calls", "lines_written",
               "commits", "active_days", "best_streak", "peak_parallel", "night_share", "cost", "cache_rate")


def aggregate(files, year, share, split=True):
    """Fused totals over every device; with several devices also one compact summary per device."""
    s = _aggregate(files, year, share)
    if s is None or not split:
        return s
    by_dev = collections.defaultdict(dict)
    for p, d in files.items():
        by_dev[d.get("device") or this_device()][p] = d
    per = []
    if len(by_dev) > 1:
        for dev, sub in by_dev.items():
            t = _aggregate(sub, year, share)
            if t is None:
                continue
            row = {"device": dev, **{k: t[k] for k in DEVICE_KEYS}}
            row["tokens"] = sum(t["tokens"].values())
            row["top_project"] = t["top_projects"][0]["name"] if t["top_projects"] and not share else ""
            row["top_tool"] = t["tools"][0][0] if t["tools"] else ""
            row["archetype"] = t["archetype"][0]
            per.append(row)
        per.sort(key=lambda r: -r["my_hours"])
    s["per_device"] = per
    return s


def _aggregate(files, year, share):
    local = dt.datetime.now().astimezone().tzinfo

    def in_range(m):
        if year == "all":
            return True
        return dt.datetime.fromtimestamp(m * 60, local).year == int(year)

    main = {p: d for p, d in files.items() if not d["sub"]}
    subs = {p: d for p, d in files.items() if d["sub"]}
    S = collections.Counter()
    C = {k: collections.Counter() for k in ("tools", "mcp", "skills", "agents", "langs", "files", "slash",
                                            "auto_prompts", "platform", "lang", "effort", "domains", "commands",
                                            "denials")}
    models = collections.defaultdict(lambda: [0] * 6)
    hashes, versions, branches = set(), set(), set()
    max_context = longest_auto = 0
    priciest = (0.0, "", "")
    union = collections.Counter()           # minute -> number of main sessions active
    agent_minutes = 0
    per_project = collections.Counter()
    sessions = []
    dev_minutes = collections.defaultdict(set)

    for p, d in files.items():
        mins = [m for m in d["minutes"] if in_range(m)]
        if not mins:
            continue
        if d["sub"]:
            S["subagent_runs"] += 1
            agent_minutes += len(mins)
        else:
            S["sessions"] += 1
            dev_minutes[d.get("device") or this_device()].update(mins)
            for m in mins:
                union[m] += 1
            proj = nice_project(d["cwd"])
            per_project[proj] += len(mins)
            sessions.append((len(mins), d.get("title") or "", proj, mins[0]))
        for k in ("prompts", "prompt_chars", "images_in", "interrupts", "rejections", "tool_errors",
                  "assistant_turns", "lines_written", "commits", "pushes", "tests", "web_searches",
                  "absolutely_right", "out_chars", "thinking_tokens", "fast_turns",
                  "swears", "polite", "thinking_ms", "compactions", "api_errors", "wakeups"):
            S[k] += d.get(k, 0)
        for k in C:
            C[k].update(d.get(k) or {})
        hashes.update(d.get("file_hashes") or [])
        versions.update(d.get("versions") or [])
        branches.update(d.get("branches") or [])
        max_context = max(max_context, d.get("max_context", 0))
        longest_auto = max(longest_auto, d.get("longest_auto", 0))
        fcost = 0.0
        for model, v in (d.get("models") or {}).items():
            mv = models[model]
            for i in range(6):
                mv[i] += v[i]
            pi, po, pr = price_for(model)
            fcost += (v[0] * pi + v[1] * po + v[2] * pr + v[3] * pi * 1.25 + v[4] * pi * 2.0) / 1e6
        if not d["sub"] and fcost > priciest[0]:
            priciest = (fcost, d.get("title") or "", nice_project(d.get("cwd", "")))

    if not union and not S["subagent_runs"]:
        return None

    # time
    my_minutes = len(union)
    days = collections.Counter()
    hours = collections.Counter()
    weekdays = collections.Counter()
    months = collections.Counter()
    night = 0
    for m in union:
        t = dt.datetime.fromtimestamp(m * 60, local)
        days[t.date()] += 1
        hours[t.hour] += 1
        weekdays[t.strftime("%a")] += 1
        months[t.strftime("%Y-%m")] += 1
        if t.hour < 5:
            night += 1
    streak = best = 0
    prev = None
    for day in sorted(days):
        streak = streak + 1 if prev and (day - prev).days == 1 else 1
        best = max(best, streak)
        prev = day
    busiest_day, busiest_min = days.most_common(1)[0] if days else (None, 0)
    peak_parallel = max(union.values()) if union else 0
    peak_minute = max(union, key=union.get) if union else None
    sessions.sort(reverse=True)
    longest = sessions[0] if sessions else (0, "", "", 0)

    # tokens and cost
    tok = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}
    cost, by_model = 0.0, []
    for model, v in models.items():
        pi, po, pr = price_for(model)
        c = (v[0] * pi + v[1] * po + v[2] * pr + v[3] * pi * 1.25 + v[4] * pi * 2.0) / 1e6
        cost += c
        tok["input"] += v[0]
        tok["output"] += v[1]
        tok["cache_read"] += v[2]
        tok["cache_write"] += v[3] + v[4]
        by_model.append({"model": model, "turns": v[5], "tokens": sum(v[:5]), "cost": round(c, 2)})
    by_model.sort(key=lambda x: -x["tokens"])
    prompt_side = tok["input"] + tok["cache_read"] + tok["cache_write"]
    cache_rate = tok["cache_read"] / prompt_side if prompt_side else 0.0

    tools_total = sum(C["tools"].values())

    def share_of(names):
        return sum(v for k, v in C["tools"].items() if k in names) / tools_total if tools_total else 0

    browser = sum(v for k, v in C["tools"].items() if any(h in k.lower() for h in BROWSER_HINTS))
    scores = {
        "conductor": (share_of({"Agent", "Task", "Workflow", "SendMessage"}) * 10
                      + min(S["subagent_runs"] / max(S["sessions"], 1), 20) / 10),
        "night": night / my_minutes * 4 if my_minutes else 0,
        "builder": share_of({"Edit", "Write", "MultiEdit"}) * 3,
        "investigator": share_of({"Read", "Grep", "Glob"}) * 2.5,
        "operator": share_of({"Bash", "PowerShell"}) * 3,
        "researcher": share_of({"WebSearch", "WebFetch"}) * 8,
        "pilot": (browser / tools_total * 8) if tools_total else 0,
        "marathon": 1.2 if longest[0] > 6 * 60 else 0,
        "multitask": min(peak_parallel, 10) / 6,
    }
    ranked = sorted(scores.items(), key=lambda kv: -kv[1])

    # labels (share mode hides names)
    proj_names = {}

    def proj_label(name):
        if not share:
            return scrub(name)
        if name not in proj_names:
            proj_names[name] = f"Project {chr(65 + len(proj_names))}"
        return proj_names[name]

    top_projects = [{"name": proj_label(n), "hours": round(m / 60, 1)} for n, m in per_project.most_common(6) if m >= 6]
    top_files = ([] if share else [{"name": scrub(n), "edits": c} for n, c in C["files"].most_common(5)])
    first_m, last_m = min(union) if union else 0, max(union) if union else 0
    fmt = lambda m: dt.datetime.fromtimestamp(m * 60, local).strftime("%d %b %Y")  # noqa: E731

    return {
        "year": year, "share": share, "generated": dt.datetime.now(local).strftime("%Y-%m-%d %H:%M"),
        "range": [fmt(first_m), fmt(last_m)] if union else ["", ""],
        "sessions": S["sessions"], "subagent_runs": S["subagent_runs"],
        "prompts": S["prompts"], "avg_prompt": round(S["prompt_chars"] / S["prompts"]) if S["prompts"] else 0,
        "assistant_turns": S["assistant_turns"], "tool_calls": tools_total,
        "my_hours": round(my_minutes / 60, 1),
        "agent_hours": round((agent_minutes + sum(per_project.values())) / 60, 1),
        "active_days": len(days), "best_streak": best,
        "busiest_day": busiest_day.strftime("%A %d %b") if busiest_day else "",
        "busiest_day_hours": round(busiest_min / 60, 1),
        "peak_parallel": peak_parallel,
        "peak_parallel_when": fmt(peak_minute) if peak_minute else "",
        "longest_hours": round(longest[0] / 60, 1),
        "longest_name": ("A long one" if share else scrub(longest[1] or longest[2])),
        "night_share": round(night / my_minutes * 100) if my_minutes else 0,
        "hours": [hours.get(h, 0) for h in range(24)],
        "weekdays": [[w, weekdays.get(w, 0)] for w in ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")],
        "months": sorted([[k, round(v / 60, 1)] for k, v in months.items()]),
        "top_projects": top_projects,
        "tools": C["tools"].most_common(10),
        "mcp": C["mcp"].most_common(6),
        "skills": C["skills"].most_common(8) if not share else [[f"skill {i + 1}", c] for i, (_, c) in
                                                                  enumerate(C["skills"].most_common(8))],
        "agent_types": C["agents"].most_common(6),
        "langs": C["langs"].most_common(8),
        "slash": C["slash"].most_common(8),
        "top_files": top_files, "files_touched": len(hashes), "lines_written": S["lines_written"],
        "commits": S["commits"], "pushes": S["pushes"], "tests": S["tests"],
        "web_searches": S["web_searches"] + C["tools"].get("WebSearch", 0),
        "browser_actions": browser,
        "tool_errors": S["tool_errors"],
        "error_rate": round(S["tool_errors"] / tools_total * 100, 1) if tools_total else 0,
        "interrupts": S["interrupts"], "rejections": S["rejections"], "images_in": S["images_in"],
        "absolutely_right": S["absolutely_right"], "fast_turns": S["fast_turns"],
        "tokens": tok, "thinking_tokens": S["thinking_tokens"], "cache_rate": round(cache_rate * 100, 1),
        "cost": round(cost, 2), "by_model": by_model[:6],
        "archetype": [k for k, v in ranked[:3] if v > 0] or ["allround"],
        "auto_prompts": dict(C["auto_prompts"]), "platform": C["platform"].most_common(),
        "lang": C["lang"].most_common(), "swears": S["swears"], "polite": S["polite"],
        "effort": C["effort"].most_common(), "thinking_hours": round(S["thinking_ms"] / 3.6e6, 1),
        "max_context": max_context, "longest_auto": longest_auto,
        "domains": [] if share else C["domains"].most_common(8),
        "commands": C["commands"].most_common(10),
        "compactions": S["compactions"], "api_errors": S["api_errors"], "wakeups": S["wakeups"],
        "denials": dict(C["denials"]), "versions": len(versions), "branches": len(branches),
        "priciest": {"cost": round(priciest[0], 2),
                     "name": "One session" if share else scrub(priciest[1] or priciest[2])},
        "devices": sorted([[k, round(len(v) / 60, 1)] for k, v in dev_minutes.items()], key=lambda x: -x[1]),
    }


# ---------------------------------------------------------------- output
ARCH = {
    "conductor": ("The Conductor", "You don't write the code. You run the orchestra that does."),
    "night": ("The Night Shift", "Most people sleep. You ship."),
    "builder": ("The Builder", "Edit, write, repeat. Things exist because of you."),
    "investigator": ("The Investigator", "You read every line before you touch one."),
    "operator": ("The Operator", "If it has a command line, it answers to you."),
    "researcher": ("The Researcher", "You go to the source before you guess."),
    "pilot": ("The Pilot", "You fly the browser like it owes you money."),
    "marathon": ("The Marathoner", "Sessions measured in hours, not minutes."),
    "multitask": ("The Multitasker", "Several Claudes at once, all of them busy."),
    "allround": ("The All-Rounder", "A bit of everything, done properly."),
}


def n(x):
    x = float(x)
    for unit, div in (("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if abs(x) >= div:
            return f"{x / div:.1f}{unit}"
    return f"{x:.0f}" if x == int(x) else f"{x:.1f}"


def print_summary(s):
    a = ARCH[s["archetype"][0]]
    lines = [
        f"CLAUDE WRAPPED {s['year']}   ({s['range'][0]} - {s['range'][1]})",
        f"  {s['sessions']} sessions, {s['subagent_runs']} subagent runs, {n(s['prompts'])} prompts from you",
        f"  {s['my_hours']} h with Claude running, {s['agent_hours']} h of total agent time, {s['active_days']} active days,"
        f" best streak {s['best_streak']} days",
        f"  {n(s['tool_calls'])} tool calls, {n(s['lines_written'])} lines written, {s['files_touched']} files,"
        f" {s['commits']} git commit commands",
        f"  peak: {s['peak_parallel']} sessions at once; longest-running session {s['longest_hours']} h active",
        f"  tokens: {n(sum(s['tokens'].values()))} ({s['cache_rate']} % from cache),"
        f" API-equivalent ${s['cost']:,.0f}",
        f"  you are {a[0]}: {a[1]}",
        f"  typed by you {n(s['prompts'])} (phone {dict(s['platform']).get('phone', 0)}), automatic"
        f" {n(sum(s['auto_prompts'].values()))}; {s['swears']} swears, {s['polite']} pleases/thanks;"
        f" thinking {s['thinking_hours']} h; {s['longest_auto']} tool calls in a row; {s['compactions']} compactions",
    ]
    if s.get("per_device"):
        lines[0] += "   ALL DEVICES"
        for r in s["per_device"]:
            lines.append(f"  {r['device']}: {r['my_hours']} h, {r['sessions']} sessions, {r['subagent_runs']} subagent runs,"
                         f" {n(r['tool_calls'])} tool calls, {n(r['lines_written'])} lines, {n(r['tokens'])} tokens,"
                         f" ${r['cost']:,.0f}, {ARCH[r['archetype']][0]}"
                         + (f", top project {r['top_project']}" if r["top_project"] else ""))
    print("\n".join(lines))


def write_html(s, path):
    data = json.dumps(s, ensure_ascii=False).replace("</", "<\\/")
    arch = json.dumps({k: list(v) for k, v in ARCH.items()}, ensure_ascii=False)
    doc = HTML.replace("__DATA__", data).replace("__ARCH__", arch).replace(
        "__TITLE__", html.escape(f"Claude Wrapped {s['year']}"))
    with open(path, "w", encoding="utf-8") as f:
        f.write(doc)


HTML = r"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>__TITLE__</title>
<style>
:root{--bg1:#0b0b12;--fg:#f4f1ea;--dim:#a9a3b6;--acc:#d97757}
*{box-sizing:border-box;margin:0}html,body{height:100%;background:var(--bg1);color:var(--fg);
font-family:"Segoe UI",system-ui,-apple-system,sans-serif;overflow:hidden}
.slide{position:absolute;inset:0;display:none;flex-direction:column;justify-content:center;padding:6vh 8vw;
animation:in .5s ease both}.slide.on{display:flex}
@keyframes in{from{opacity:0;transform:translateY(24px)}to{opacity:1;transform:none}}
.k{font-size:clamp(14px,1.6vw,22px);letter-spacing:.18em;text-transform:uppercase;color:var(--dim)}
.big{font-size:clamp(56px,11vw,170px);font-weight:800;line-height:.95;margin:.15em 0}
.mid{font-size:clamp(26px,3.6vw,52px);font-weight:700;line-height:1.1}
.sub{font-size:clamp(16px,1.8vw,26px);color:var(--dim);margin-top:.6em;max-width:60ch}
.row{display:flex;flex-wrap:wrap;gap:4vw;margin-top:4vh}.row>div{min-width:14ch}
.row b{display:block;font-size:clamp(28px,4vw,60px);font-weight:800}
.bars{margin-top:3vh;display:grid;gap:1.1vh;max-width:70ch}
.bar{display:grid;grid-template-columns:16ch 1fr 9ch;align-items:center;gap:1.2ch;font-size:clamp(14px,1.5vw,22px)}
.bar i{display:block;height:1.1em;border-radius:6px;background:var(--acc);transform-origin:left;
animation:grow .9s ease both}.bar span:last-child{text-align:right;color:var(--dim)}
@keyframes grow{from{transform:scaleX(0)}to{transform:scaleX(1)}}
.clock{display:flex;align-items:flex-end;gap:.5%;height:30vh;margin-top:4vh}
.clock div{flex:1;background:var(--acc);border-radius:4px 4px 0 0;animation:grow2 .8s ease both}
@keyframes grow2{from{transform:scaleY(0);transform-origin:bottom}to{transform:scaleY(1);transform-origin:bottom}}
.axis{display:flex;justify-content:space-between;color:var(--dim);font-size:14px;margin-top:.6em}
.cmp{margin-top:3vh;border-collapse:collapse;font-size:clamp(14px,1.6vw,24px)}
.cmp th,.cmp td{padding:.35em 1.2em;text-align:right;border-bottom:1px solid #ffffff1a}
.cmp th{color:var(--acc);font-weight:800}.cmp td:first-child{text-align:left;color:var(--dim)}
@media(max-width:600px){.slide{padding:8vh 6vw 10vh;justify-content:flex-start;overflow-y:auto}
.bar{grid-template-columns:minmax(0,11ch) minmax(0,1fr) 7ch}.bar span:first-child{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.row{gap:5vw}.row>div{min-width:40%}.cmp th,.cmp td{padding:.3em .5em}.hint{display:none}}
nav{position:fixed;left:0;right:0;bottom:3vh;display:flex;justify-content:center;gap:8px}
nav i{width:8px;height:8px;border-radius:50%;background:#ffffff40}nav i.on{background:var(--fg)}
.hint{position:fixed;right:3vw;bottom:2.5vh;color:var(--dim);font-size:13px}
.g0{background:radial-gradient(120% 90% at 10% 10%,#5b2a86 0,#0b0b12 60%)}
.g1{background:radial-gradient(120% 90% at 90% 20%,#a3402a 0,#0b0b12 60%)}
.g2{background:radial-gradient(120% 90% at 20% 90%,#1d5c63 0,#0b0b12 60%)}
.g3{background:radial-gradient(120% 90% at 80% 80%,#7a5d10 0,#0b0b12 60%)}
.g4{background:radial-gradient(120% 90% at 50% 0%,#2a3f8f 0,#0b0b12 60%)}
</style></head><body><div id="deck"></div><nav id="dots"></nav>
<div class="hint">Space / arrows to move &middot; F for full screen</div>
<script>
const S=__DATA__, A=__ARCH__;
const f=x=>{x=+x;for(const[u,d]of[["B",1e9],["M",1e6],["K",1e3]])if(Math.abs(x)>=d)return(x/d).toFixed(1)+u;
return Number.isInteger(x)?String(x):x.toFixed(1)};
const e=s=>String(s).replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const bars=(rows,unit="")=>{const m=Math.max(1,...rows.map(r=>r[1]));return`<div class="bars">${rows.map((r,i)=>
`<div class="bar"><span>${e(r[0])}</span><i style="width:${Math.max(2,r[1]/m*100)}%;animation-delay:${i*.07}s"></i><span>${f(r[1])}${unit}</span></div>`).join("")}</div>`};
const slides=[];const add=(h)=>slides.push(h);
add(`<div class="k">${e(S.range[0])} &ndash; ${e(S.range[1])}</div><div class="big">Claude<br>Wrapped ${e(S.year)}</div>
<div class="sub">Your year with Claude Code, counted from the logs on your own machine. Nothing left it.</div>`);
add(`<div class="k">You and your agents</div><div class="big">${f(S.sessions)}</div><div class="mid">sessions</div>
<div class="row"><div><b>${f(S.subagent_runs)}</b>subagent runs</div><div><b>${f(S.prompts)}</b>prompts from you</div>
<div><b>${f(S.tool_calls)}</b>tool calls</div></div>`);
add(`<div class="k">Time</div><div class="big">${f(S.my_hours)} h</div><div class="mid">with at least one Claude session running</div>
<div class="sub">Counted together, your sessions and subagents worked ${f(S.agent_hours)} hours. You were active on ${S.active_days} days, best streak ${S.best_streak} days in a row.</div>`);
const PD=S.per_device||[];
if(PD.length>1){
add(`<div class="k">Across your machines</div><div class="mid">${PD.length} devices, one year</div>${bars(PD.map(r=>[r.device,r.my_hours])," h")}
<div class="sub">The hours overlap when both ran at once, so together they are ${f(S.my_hours)} h, not the sum.</div>`);
const rows=[["Hours with Claude running","my_hours"],["Sessions","sessions"],["Subagent runs","subagent_runs"],["Prompts from you","prompts"],
["Tool calls","tool_calls"],["Lines written","lines_written"],["Git commit commands","commits"],["Active days","active_days"],
["Sessions at once (peak)","peak_parallel"],["Night share %","night_share"],["Tokens","tokens"],["API-equivalent $","cost"]];
add(`<div class="k">Device vs device</div><table class="cmp"><tr><th></th>${PD.map(r=>`<th>${e(r.device)}</th>`).join("")}</tr>
${rows.map(([l,k])=>`<tr><td>${l}</td>${PD.map(r=>`<td>${f(r[k])}</td>`).join("")}</tr>`).join("")}
<tr><td>Personality</td>${PD.map(r=>`<td>${e(A[r.archetype][0])}</td>`).join("")}</tr>
<tr><td>Most used tool</td>${PD.map(r=>`<td>${e(r.top_tool)}</td>`).join("")}</tr>
${PD.some(r=>r.top_project)?`<tr><td>Top project</td>${PD.map(r=>`<td>${e(r.top_project)}</td>`).join("")}</tr>`:""}</table>`);}
add(`<div class="k">When you work</div><div class="mid">${S.night_share}% of your hours were between midnight and 5 am</div>
<div class="clock">${S.hours.map((v,i)=>`<div title="${i}:00" style="height:${Math.max(2,v/Math.max(1,...S.hours)*100)}%;animation-delay:${i*.03}s"></div>`).join("")}</div>
<div class="axis"><span>00</span><span>06</span><span>12</span><span>18</span><span>23</span></div>`);
add(`<div class="k">Biggest moments</div><div class="row">
<div><b>${e(S.busiest_day)}</b>busiest day, ${S.busiest_day_hours} h</div>
<div><b>${S.peak_parallel}</b>sessions at once (${e(S.peak_parallel_when)})</div>
<div><b>${S.longest_hours} h</b>active in one session: ${e(S.longest_name)}</div>
${S.priciest&&S.priciest.cost?`<div><b>$${f(S.priciest.cost)}</b>priciest single session: ${e(S.priciest.name)}</div>`:""}</div>`);
const AP=S.auto_prompts||{},apN=Object.values(AP).reduce((x,y)=>x+y,0),pl=Object.fromEntries(S.platform||[]),lg=Object.fromEntries(S.lang||[]);
const apL={peer:"from other Claude sessions",scheduled:"scheduled runs",task_notification:"task notifications",system:"system / automatic",sdk:"apps and scripts",host_synthetic:"made by the app itself"};
add(`<div class="k">How you talk to Claude</div><div class="big">${f(S.prompts)}</div><div class="mid">prompts typed by you</div>
<div class="row">${pl.phone?`<div><b>${f(pl.phone)}</b>sent from your phone</div>`:""}
${lg.Danish?`<div><b>${Math.round(lg.Danish/S.prompts*100)}%</b>in Danish</div>`:""}
<div><b>${f(S.polite)}</b>pleases and thanks</div><div><b>${f(S.swears)}</b>swear words</div></div>
${apN?`<div class="sub">Plus ${f(apN)} prompts nobody typed: ${Object.entries(AP).sort((x,y)=>y[1]-x[1]).map(([k,v])=>f(v)+" "+(apL[k]||k.replace(/_/g," "))).join(", ")}.</div>`:""}`);
add(`<div class="k">Under the hood</div><div class="row">
${S.thinking_hours?`<div><b>${f(S.thinking_hours)} h</b>Claude spent thinking</div>`:""}
<div><b>${f(S.longest_auto)}</b>tool calls in a row without you</div>
<div><b>${f(S.max_context)}</b>tokens in the biggest single context</div>
<div><b>${f(S.compactions)}</b>times the memory filled up and was compacted</div>
${S.wakeups?`<div><b>${f(S.wakeups)}</b>times Claude woke itself up</div>`:""}
<div><b>${f(S.versions)}</b>Claude Code versions</div>${S.branches?`<div><b>${f(S.branches)}</b>git branches</div>`:""}</div>
${(S.effort||[]).length?`<div class="sub">Effort: ${S.effort.map(([k,v])=>e(k)+" "+Math.round(v/S.assistant_turns*100)+"%").join(", ")}</div>`:""}`);
if((S.commands||[]).length)add(`<div class="k">Commands Claude ran for you</div><div class="mid">${e(S.commands[0][0])} came first</div>${bars(S.commands.slice(0,8))}`);
if((S.domains||[]).length)add(`<div class="k">Where Claude went on the web</div><div class="mid">${e(S.domains[0][0])}</div>${bars(S.domains.slice(0,8))}`);
if(S.top_projects.length)add(`<div class="k">Where the session hours went</div><div class="mid">${e(S.top_projects[0].name)}</div>
${bars(S.top_projects.map(p=>[p.name,p.hours])," h")}`);
add(`<div class="k">Your toolbox</div><div class="mid">${e(S.tools[0]?S.tools[0][0]:"")} was your most used tool</div>${bars(S.tools)}`);
add(`<div class="k">What got built</div><div class="big">${f(S.lines_written)}</div><div class="mid">lines written (rewrites included)</div>
<div class="row"><div><b>${f(S.files_touched)}</b>files touched</div><div><b>${f(S.commits)}</b>git commit commands</div>
<div><b>${f(S.tests)}</b>test runs</div></div>${S.langs.length?bars(S.langs.slice(0,6)):""}`);
if(S.agent_types.length||S.skills.length)add(`<div class="k">Delegation</div><div class="mid">${f(S.subagent_runs)} subagents did work for you</div>
${bars([...S.agent_types.slice(0,4),...S.skills.slice(0,4)])}`);
if(S.mcp.length||S.web_searches||S.browser_actions)add(`<div class="k">Reaching out</div><div class="row">
<div><b>${f(S.web_searches)}</b>web searches</div><div><b>${f(S.browser_actions)}</b>browser actions</div>
<div><b>${f(S.images_in)}</b>images you showed Claude</div></div>${S.mcp.length?bars(S.mcp):""}`);
add(`<div class="k">Tokens</div><div class="big">${f(S.tokens.input+S.tokens.output+S.tokens.cache_read+S.tokens.cache_write)}</div>
<div class="mid">tokens through the models</div><div class="sub">${S.cache_rate}% came from the prompt cache. Thinking: ${f(S.thinking_tokens)} tokens.
At API prices this would have cost about $${f(S.cost)}.</div>${bars(S.by_model.map(m=>[m.model.replace("claude-",""),m.tokens]))}`);
add(`<div class="k">Honest numbers</div><div class="row"><div><b>${f(S.tool_errors)}</b>tool errors (${S.error_rate}%)</div>
<div><b>${f(S.interrupts)}</b>times you hit stop</div><div><b>${f(S.rejections)}</b>tool calls you refused</div>
<div><b>${f(S.absolutely_right)}</b>"absolutely right"s</div>
${S.api_errors?`<div><b>${f(S.api_errors)}</b>API errors Claude rode out</div>`:""}
${(S.denials||{})["permission-rule"]?`<div><b>${f(S.denials["permission-rule"])}</b>calls your permission rules blocked</div>`:""}</div>`);
const a=A[S.archetype[0]]||A.allround;
add(`<div class="k">Your Claude personality</div><div class="big">${e(a[0])}</div><div class="sub">${e(a[1])}</div>
<div class="sub">Also: ${S.archetype.slice(1).map(k=>e((A[k]||A.allround)[0])).join(", ")||"one of a kind"}.</div>`);
const deck=document.getElementById("deck"),dots=document.getElementById("dots");
slides.forEach((h,i)=>{const d=document.createElement("section");d.className="slide g"+(i%5);d.innerHTML=h;deck.appendChild(d);
const o=document.createElement("i");dots.appendChild(o)});
let cur=0;const show=i=>{cur=Math.max(0,Math.min(slides.length-1,i));[...deck.children].forEach((s,j)=>{
s.classList.toggle("on",j===cur);if(j===cur){s.style.animation="none";s.offsetHeight;s.style.animation=""}});
[...dots.children].forEach((o,j)=>o.classList.toggle("on",j===cur))};
addEventListener("keydown",k=>{if([" ","ArrowRight","Enter","PageDown"].includes(k.key))show(cur+1);
else if(["ArrowLeft","Backspace","PageUp"].includes(k.key))show(cur-1);
else if(k.key==="f"||k.key==="F")document.documentElement.requestFullscreen&&document.documentElement.requestFullscreen()});
let tx=null,ty=0,swiped=false;
addEventListener("touchstart",t=>{tx=t.touches[0].clientX;ty=t.touches[0].clientY;swiped=false},{passive:true});
addEventListener("touchend",t=>{if(tx===null)return;const dx=t.changedTouches[0].clientX-tx,dy=t.changedTouches[0].clientY-ty;
if(Math.abs(dx)>50&&Math.abs(dx)>Math.abs(dy)){swiped=true;show(cur+(dx<0?1:-1))}tx=null},{passive:true});
addEventListener("click",ev=>{if(swiped){swiped=false;return}show(cur+(ev.clientX<innerWidth/3?-1:1))});
if(new URLSearchParams(location.search).has("auto"))setInterval(()=>show((cur+1)%slides.length),7000);
show(parseInt(location.hash.slice(1))||0);
</script></body></html>"""

# ---------------------------------------------------------------- demo data (--demo, screenshots, tests)
def make_demo_logs(root, year):
    """Write a made-up but realistic set of session logs: same format as Claude Code, no real data."""
    import random
    r = random.Random(int(year))
    projects = ["shop-backend", "pixel-game", "ml-pipeline", "mobile-app", "infra", "docs-site", "cli-tools"]
    models = ["claude-opus-5-5"] * 6 + ["claude-sonnet-5-5"] * 3 + ["claude-haiku-5-5"]
    exts = [".py", ".py", ".ts", ".tsx", ".go", ".md", ".css", ".sql", ".rs"]
    domains = ["github.com", "docs.python.org", "developer.mozilla.org", "stackoverflow.com", "pkg.go.dev"]
    cmds = ["git status", "git commit -m wip", "pytest -q", "npm test", "npm run build", "ls src",
            "grep -rn TODO src", "git push", "docker compose up -d", "go test ./...", "python -m build"]
    prompts = ["add tests for the parser", "why is the build failing?", "please refactor this module",
               "thanks, now ship it", "make the page load faster", "/review", "fix the flaky test",
               "write the migration", "what does this function do?", "ok wtf, try again"]
    tools = ["Read"] * 30 + ["Edit"] * 20 + ["Bash"] * 18 + ["Grep"] * 10 + ["Write"] * 6 + ["Glob"] * 5 + \
        ["WebFetch"] * 3 + ["Agent"] * 3 + ["TodoWrite"] * 3 + ["mcp__github__create_pr", "Skill"]
    hours = [3, 2, 1, 1, 0, 0, 0, 1, 2, 4, 5, 5, 4, 5, 6, 6, 5, 4, 5, 7, 8, 8, 7, 5]
    start = dt.datetime(int(year), 7, 1, tzinfo=dt.timezone.utc)
    uid = 0

    def ts(t):
        return t.strftime("%Y-%m-%dT%H:%M:%S.000Z")

    def tool_input(name, proj):
        f = f"/home/dev/{proj}/src/{r.choice(['app', 'api', 'models', 'utils', 'views'])}{r.choice(exts)}"
        if name == "Write":
            return {"file_path": f, "content": "\n".join(["x"] * r.randint(10, 220))}
        if name == "Edit":
            return {"file_path": f, "old_string": "a", "new_string": "\n".join(["y"] * r.randint(1, 30))}
        if name == "Bash":
            return {"command": r.choice(cmds)}
        if name == "WebFetch":
            return {"url": f"https://{r.choice(domains)}/docs"}
        if name == "Agent":
            return {"subagent_type": r.choice(["Explore", "general-purpose", "Plan", "code-reviewer"])}
        if name == "Skill":
            return {"skill": "review"}
        return {"file_path": f}

    def assistant(t, ctx, names):
        nonlocal uid
        uid += 1
        content = [{"type": "text", "text": "You're absolutely right." if r.random() < 0.002 else "On it."}]
        content += [{"type": "tool_use", "name": n, "input": tool_input(n, proj)} for n in names]
        return {"type": "assistant", "timestamp": ts(t), "effort": r.choice(["high", "high", "medium"]),
                "thinkingDurationMs": r.randint(0, 9000), "message": {
                    "id": f"msg_{uid}", "model": r.choice(models), "content": content,
                    "usage": {"input_tokens": r.randint(5, 60), "output_tokens": r.randint(150, 2500),
                              "cache_read_input_tokens": ctx,
                              "cache_creation": {"ephemeral_1h_input_tokens": r.randint(500, 8000),
                                                 "ephemeral_5m_input_tokens": 0}}}}

    for s in range(150):
        proj = r.choices(projects, [9, 7, 5, 4, 3, 2, 2])[0]
        t = start + dt.timedelta(days=r.randrange(155), hours=r.choices(range(24), hours)[0],
                                 minutes=r.randrange(60))
        folder = os.path.join(root, "-home-dev-" + proj)
        sid = f"demo-{s:04d}"
        os.makedirs(folder, exist_ok=True)
        recs = [{"type": "custom-title", "customTitle": f"{proj} task {s}", "sessionId": sid}]
        ctx, subs = 20_000, 0
        for step in range(r.randint(15, 160)):
            base = {"timestamp": ts(t), "cwd": f"/home/dev/{proj}", "version": "2.1.300",
                    "gitBranch": r.choice(["main", "main", f"feature-{s % 9}"])}
            if step % 8 == 0:
                rec = dict(base, type="user", message={"role": "user", "content": r.choice(prompts)})
                if r.random() < 0.08:
                    rec["origin"] = {"kind": r.choice(["scheduled", "peer", "task-notification"])}
                elif r.random() < 0.12:
                    rec["clientPlatform"] = "ios"
                recs.append(rec)
            names = [r.choice(tools) for _ in range(r.choice([1, 1, 1, 2]))]
            recs.append(dict(base, **assistant(t, ctx, names)))
            recs.append(dict(base, type="user", message={"content": [
                {"type": "tool_result", "is_error": r.random() < 0.04, "content": "ok"} for _ in names]}))
            ctx = min(ctx + r.randint(1_000, 9_000), 600_000)
            if ctx >= 600_000:
                recs.append(dict(base, type="system", subtype="compact_boundary"))
                ctx = 30_000
            if "Agent" in names:
                subs += 1
                sub = os.path.join(folder, sid, "subagents")
                os.makedirs(sub, exist_ok=True)
                st, srecs = t, []
                for _ in range(r.randint(5, 40)):
                    st += dt.timedelta(seconds=r.randint(10, 90))
                    srecs.append(assistant(st, 15_000, [r.choice(["Read", "Grep", "Glob", "Bash"])]))
                with open(os.path.join(sub, f"agent-{subs}.jsonl"), "w", encoding="utf-8") as f:
                    f.writelines(json.dumps(x) + "\n" for x in srecs)
            t += dt.timedelta(minutes=r.randint(1, 4))
        with open(os.path.join(folder, sid + ".jsonl"), "w", encoding="utf-8") as f:
            f.writelines(json.dumps(x) + "\n" for x in recs)


def main():
    ap = argparse.ArgumentParser(description="Claude Wrapped: your Claude Code year in review (local only).")
    ap.add_argument("--year", default=str(dt.date.today().year), help="a year, or 'all'")
    ap.add_argument("--share", action="store_true", help="hide project, session and file names")
    ap.add_argument("--out", default=DEFAULT_OUT, help="output folder (default ~/.claude/wrapped)")
    ap.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2) - 2))
    ap.add_argument("--no-open", action="store_true", help="do not open the slideshow")
    ap.add_argument("--json", action="store_true", help="print the summary JSON to stdout")
    ap.add_argument("--export", metavar="FILE", help="write a counts-only pack of this machine for --add elsewhere")
    ap.add_argument("--device", default=this_device(), help="device name used by --export (default: Mac/Windows PC)")
    ap.add_argument("--add", metavar="FILE", action="append", default=[],
                    help="merge a device pack made with --export on another machine (repeatable)")
    ap.add_argument("--logs", default=PROJECTS, help="folder with session logs (default ~/.claude/projects)")
    ap.add_argument("--demo", action="store_true", help="build from made-up logs: try it without any history")
    args = ap.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if args.demo:
        args.out = os.path.join(args.out, "demo")
        args.logs = os.path.join(args.out, "logs")
        if not os.path.isdir(args.logs):
            make_demo_logs(args.logs, args.year if args.year.isdigit() else str(dt.date.today().year))
    os.makedirs(args.out, exist_ok=True)
    files = collect(args.out, args.workers, quiet=args.json, root=args.logs)
    if args.export:
        count = export_pack(files, args.device, args.export)
        print(f"  device pack: {args.export}  ({count} logs, {os.path.getsize(args.export) / 1e6:.1f} MB,"
              f" counts only)")
        return 0
    auto = [] if args.demo else sorted(os.path.join(args.out, f) for f in os.listdir(args.out)
                                       if f.endswith("-pack.json"))
    for pack in dict.fromkeys(args.add + auto):   # packs saved in the output folder are always merged
        dev, extra = load_pack(pack)
        files.update(extra)
        if not args.json:
            print(f"  added {len(extra)} logs from {dev}")
    s = aggregate(files, args.year, args.share)
    if s is None:
        print(f"No Claude Code activity found for {args.year}.")
        return 1
    tag = f"{args.year}{'-share' if args.share else ''}"
    jpath = os.path.join(args.out, f"wrapped-{tag}.json")
    hpath = os.path.join(args.out, f"wrapped-{tag}.html")
    with open(jpath, "w", encoding="utf-8") as f:
        json.dump(s, f, ensure_ascii=False, indent=1)
    write_html(s, hpath)
    if args.json:
        print(json.dumps(s, ensure_ascii=False))
    else:
        print_summary(s)
        print(f"\n  slideshow: {hpath}\n  data:      {jpath}")
    if not args.no_open and not args.json:
        try:
            os.startfile(hpath) if os.name == "nt" else None  # noqa: S606 (local file, no shell)
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
