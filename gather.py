#!/usr/bin/env python3
"""Gather hc (Herdr) job terminals across machines for /statis. Read-only.

Usage: gather.py [project] [repo path]. With no arguments, run from inside the
repo: the project is the repo folder's name (matched against the start of each
terminal's Herdr space) and pushed heads come from its origin.

Prints one JSON object per job: machine, terminal, name, status, age, step,
latest, blocked, pushed (head of origin/agent/<name>). Skips helper terminals
(usage, idle shells, other projects) unless they are working.
"""
import json
import os
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

# What this machine is called in the report: hc terminals on it have no "machine/" prefix.
# STATIS_MACHINE, else the first line of ~/.config/statis/machine (e.g. remote-2), else the short host name.
import socket as _socket


def _local_name():
    name = os.environ.get("STATIS_MACHINE", "").strip()
    if not name:
        try:
            with open(os.path.expanduser("~/.config/statis/machine")) as f:
                name = f.readline().strip()
        except OSError:
            name = ""
    return name or _socket.gethostname().split(".")[0]


LOCAL_NAME = _local_name()



def repo_root():
    """Main checkout of the git repo in the current folder (worktrees resolve to it)."""
    try:
        common = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
                                capture_output=True, text=True, timeout=10).stdout.strip()
    except Exception:
        return None
    return os.path.dirname(common) if common.endswith(".git") else None


REPO = sys.argv[2] if len(sys.argv) > 2 else repo_root()
PROJECT = sys.argv[1] if len(sys.argv) > 1 else (os.path.basename(REPO) if REPO else "")
# former names still used by herdr spaces and old checkouts
FORMER = {PROJECT: [n for n in os.environ.get("STATIS_FORMER_NAMES", "").split(",") if n]}
NAMES = [n for n in [PROJECT, *FORMER.get(PROJECT, [])] if n]

BLOCK_PATTERNS = [
    (r"Do you trust|trust this folder", "Trust-folder dialog open"),
    (r"Do you want to (proceed|make this edit|create)|❯ 1\. Yes", "Permission prompt open"),
    (r"Opt in to Code Mode|Code Mode\?", "Code Mode opt-in dialog open"),
    (r"usage limit|limit reached|resets at", "Usage limit hit"),
    (r"Please run /login|Invalid API key|OAuth token", "Needs login"),
]
SKIP_NAMES = re.compile(r"^(keep-awake|pc-usage|app-recv|cs-.*|.*-handover|.*usage.*)$")
JOBS_DIR = os.path.expanduser(os.environ.get("STATIS_JOBS_DIR") or f"~/.config/{(PROJECT or '').lower()}")
SPIN = re.compile(r"^\s*[✽✢✻✶✳·*]\s+(\S+…)\s*\((.*)\)")
AGE = re.compile(r"(\d+h \d+m \d+s|\d+h \d+m|\d+m \d+s|\d+s)")
DONE = re.compile(r"[✻✽✢✶]\s+\S+ for ([\dhms ]+)· done")


def sh(args, timeout=20):
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return r.stdout
    except Exception:
        return ""


def short_age(s):
    h = re.search(r"(\d+)h", s)
    m = re.search(r"(\d+)m", s)
    if h:
        return f"{h.group(1)}h{int(m.group(1)) if m else 0:02d}"
    if m:
        return f"{m.group(1)}m"
    return "-"


NICE = {"opus": "Opus 5.5", "sonnet": "Sonnet 5.5", "haiku": "Haiku 5.5", "fable": "Fable 5.2",
        "claude-opus-5-5": "Opus 5.5", "claude-sonnet-5-5": "Sonnet 5.5"}


def model_of(t):
    argv = t.get("argv")
    if not argv:
        try:
            argv = json.loads(sh(["hc", "get", t["address"]])).get("argv")
        except Exception:
            argv = None
    cmd = " ".join(argv or [])
    m = re.search(r"--model[ =](\S+)", cmd)
    e = re.search(r"--effort[ =](\S+)", cmd)
    if not m:
        return None
    name = m.group(1).strip("'\"")
    g = re.match(r"gemini-[\d.]+-(\w+)-(\w+)", name)
    if g:
        return f"{g.group(1).capitalize()} {g.group(2)}"
    label = NICE.get(name, name)
    return f"{label} {e.group(1).strip(chr(39)+chr(34))}" if e else label


def inspect(t):
    addr = t["address"]
    screen = sh(["hc", "read", addr, "--lines", "120"])
    lines = [l.rstrip() for l in screen.splitlines() if l.strip()]
    tail = "\n".join(lines[-40:])
    blocked = next((why for pat, why in BLOCK_PATTERNS if re.search(pat, tail)), None)
    step, age = None, "-"
    for l in reversed(lines):
        m = SPIN.match(l)
        if m:
            inner = m.group(2)
            parts = [p.strip() for p in inner.split("·")]
            a = AGE.search(inner)
            age = short_age(a.group(1)) if a else "-"
            step = parts[0] if parts and not AGE.fullmatch(parts[0]) else None
            break
        d = DONE.search(l)
        if d:
            age = short_age(d.group(1))
            step = "turn ended"
            break
    prose = []
    for l in reversed(lines):
        s = l.strip()
        if s.startswith(("⏺", "●")) and "Working…" not in s and not s[1:].strip().startswith(("Bash(", "Read(", "Edit(", "Write(", "Update(", "Search(")):
            prose.append(re.sub(r"\s*· summary$", "", s[1:].strip())[:200])
            if len(prose) == 2:
                break
    latest = prose[0] if prose else None
    finished = bool(re.search(r"done: success|· done \d", tail)) or t.get("status") == "idle"
    machine = addr.split("/")[0] if "/" in addr else LOCAL_NAME
    return {
        "machine": machine,
        "model": model_of(t),
        "terminal": addr,
        "name": t.get("name") or t.get("where"),
        "status": t.get("status") or t.get("state"),
        "age": age,
        "step": step,
        "latest": latest,
        "blocked": blocked,
        "previous": prose[1] if len(prose) > 1 else None,
        "finished": finished,
    }


def prompt_facts(name):
    """Card id, a one-line task and the prompt's age from $STATIS_JOBS_DIR/job-<name>.txt."""
    for f in (f"job-{name}.txt", f"{name}.txt"):
        path = os.path.join(JOBS_DIR, f)
        if os.path.exists(path):
            text = open(path, errors="replace").read()
            card = re.search(r"^Card:\s*(\S+)", text, re.M)
            task = re.search(r"^(Task|Goal)[^:]*:\s*(.+)$", text, re.M)
            import time
            age_min = int((time.time() - os.path.getmtime(path)) / 60)
            age = f"{age_min // 60}h{age_min % 60:02d}" if age_min >= 60 else f"{age_min}m"
            br = re.search(r"(?:on branch|branch|on) agent/([\w.-]+)", text)
            return (card.group(1) if card else None,
                    re.split(r"(?<=[.;:])\s", task.group(2))[0][:120] if task else None, age,
                    br.group(1).rstrip(".") if br else None)
    return None, None, None, None


def branch_facts(branch):
    """Last commit subject and age, commits ahead of main, handoff present."""
    ref = f"origin/agent/{branch}"
    log = sh(["git", "-C", REPO, "log", "-1", "--format=%h|%cr|%s", ref])
    if not log.strip():
        return None
    h, when, subj = log.strip().split("|", 2)
    ahead = sh(["git", "-C", REPO, "rev-list", "--count", f"origin/main..{ref}"]).strip()
    handoff = sh(["git", "-C", REPO, "ls-tree", "--name-only", ref, f"plan/handoff/agent-{branch}.md"]).strip()
    return {"branch": f"agent/{branch}", "head": h, "last_commit": subj[:120], "last_commit_age": when,
            "ahead_of_main": ahead, "handoff": bool(handoff)}


def main():
    try:
        data = json.loads(sh(["hc", "ls"]) or "{}")
    except json.JSONDecodeError:
        print(json.dumps({"error": "hc ls gave no JSON"}))
        return
    offline = [m["name"] for m in data.get("machines", []) if m.get("state") != "connected"]
    jobs = []
    for t in data.get("terminals", []):
        where = t.get("where") or ""
        is_agent = t.get("agent") in ("claude-code", "antigravity", "codex")
        cwd = (t.get("cwd") or "").replace("\\", "/")
        in_project = any(where.startswith(n) or f"/{n}/" in cwd + "/" for n in NAMES)
        name = t.get("name") or ""
        runner = t.get("agent") in ("bash", "powershell", "zsh") and t.get("state") == "live"
        named_job = bool(name) and (is_agent or runner) and not SKIP_NAMES.search(name)
        helper = re.search(r"Usage|Antigravity", where) and t.get("status") != "working"
        remote_named = bool(name) and is_agent and "/" in t["address"] and not SKIP_NAMES.search(name)
        if remote_named or (in_project and named_job) or (in_project and t.get("status") == "working" and not helper):
            jobs.append(t)
    with ThreadPoolExecutor(8) as ex:
        rows = list(ex.map(inspect, jobs))
    if REPO:
        sh(["git", "-C", REPO, "fetch", "-q", "origin"], timeout=60)
    heads = {}
    if REPO:
        out = sh(["git", "-C", REPO, "ls-remote", "origin", "refs/heads/agent/*"], timeout=30)
        for l in out.splitlines():
            sha, ref = l.split("\t")
            heads[ref.removeprefix("refs/heads/agent/")] = sha[:9]
    for r in rows:
        n = r["name"] or ""
        r["pushed"] = heads.get(n) or next((v for k, v in heads.items() if k.endswith(n) or n.endswith(k)), None)
        r["card"], r["task"], started, hint = prompt_facts(n)
        if r["age"] == "-" and started:
            r["age"] = started
        b = hint if hint in heads else n if n in heads else next((k for k in heads if k.endswith(n) or n.endswith(k)), None)
        if not b and r["card"] in heads:
            b = r["card"]
        r["git"] = branch_facts(b) if (REPO and b) else None
        print(json.dumps(r, ensure_ascii=False))
    cloud = os.path.join(JOBS_DIR, "cloud-jobs.txt")
    if REPO and os.path.exists(cloud):
        seen = {}
        for l in open(cloud):
            parts = l.split()
            if len(parts) >= 2:
                seen[parts[0]] = parts[1]
        for n, sid in seen.items():
            if n not in heads:
                continue  # branch gone: landed and deleted
            g = branch_facts(n)
            if g and g["ahead_of_main"] == "0":
                continue
            card, task, started, _ = prompt_facts(f"cloud-{n}") if os.path.exists(os.path.join(JOBS_DIR, f"cloud-{n}.txt")) else prompt_facts(n)
            print(json.dumps({"machine": "cloud", "terminal": sid, "name": n, "card": card, "task": task,
                              "age": started or "-", "git": g, "landed": bool(g and g["ahead_of_main"] == "0")},
                             ensure_ascii=False))
    if offline:
        print(json.dumps({"offline_machines": offline}))


main()
