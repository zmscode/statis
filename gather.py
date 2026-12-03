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

BLOCK_PATTERNS = [
    (r"Do you trust|trust this folder", "Trust-folder dialog open"),
    (r"Do you want to (proceed|make this edit|create)|❯ 1\. Yes", "Permission prompt open"),
    (r"Opt in to Code Mode|Code Mode\?", "Code Mode opt-in dialog open"),
    (r"usage limit|limit reached|resets at", "Usage limit hit"),
    (r"Please run /login|Invalid API key|OAuth token", "Needs login"),
]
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
    latest = None
    for l in reversed(lines):
        s = l.strip()
        if s.startswith(("⏺", "●")) and "Working…" not in s and not s[1:].strip().startswith(("Bash(", "Read(", "Edit(", "Write(", "Update(", "Search(")):
            latest = re.sub(r"\s*· summary$", "", s[1:].strip())[:160]
            break
    machine = addr.split("/")[0] if "/" in addr else "local"
    return {
        "machine": machine,
        "terminal": addr,
        "name": t.get("name") or t.get("where"),
        "status": t.get("status") or t.get("state"),
        "age": age,
        "step": step,
        "latest": latest,
        "blocked": blocked,
    }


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
        in_project = bool(PROJECT) and (where.startswith(PROJECT) or f"/{PROJECT}/" in cwd + "/")
        named_job = bool(t.get("name")) and is_agent
        helper = re.search(r"Usage|Antigravity", where) and t.get("status") != "working"
        if (in_project and named_job) or (in_project and t.get("status") == "working" and not helper):
            jobs.append(t)
    with ThreadPoolExecutor(8) as ex:
        rows = list(ex.map(inspect, jobs))
    heads = {}
    if REPO:
        out = sh(["git", "-C", REPO, "ls-remote", "origin", "refs/heads/agent/*"], timeout=30)
        for l in out.splitlines():
            sha, ref = l.split("\t")
            heads[ref.removeprefix("refs/heads/agent/")] = sha[:9]
    for r in rows:
        n = r["name"] or ""
        r["pushed"] = heads.get(n) or next((v for k, v in heads.items() if k.endswith(n) or n.endswith(k)), None)
        print(json.dumps(r, ensure_ascii=False))
    if offline:
        print(json.dumps({"offline_machines": offline}))


main()
