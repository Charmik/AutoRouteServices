#!/usr/bin/env python3
"""Nightly check of AutoRoute master CI ("MR Workflow" runs on hz3), report to Telegram.

Runs on hz2 from run.sh (cron 03:00 Europe/Berlin). State and secrets live in ~/disk/ci-watch:
  data/github.env    GH_TOKEN=<fine-grained PAT on Charmik/AutoRoute: Actions read+write (to start the run),
                     Contents + Metadata read-only>
  data/telegram.env  TELEGRAM_BOT_TOKEN=..., TELEGRAM_CHAT_ID=...
  data/state.json    ids of runs already reported
  AutoRoute/         own clone for the investigation (never the deployed ~/disk/AutoRoute)
  work/<date>/       fetched logs, failure blocks, Claude output
  reports/<date>.txt the message that was sent

Every night it first starts its own "MR Workflow" run on master (workflow_dispatch, same tests as a push)
and waits for it, then reports that run plus every push run that finished since the last check.
The script decides everything and always sends a message. Claude (claude -p, read-only tools) only
writes the "why" for each failing test class when there are fewer than MAX_INVESTIGATED_CLASSES + 1.

  ci_watch.py              normal nightly run (starts a run, waits, reports)
  ci_watch.py --no-start   only report runs that already exist
  ci_watch.py --dry-run    print the message, don't send, don't save state, don't start a run
  ci_watch.py --no-claude  skip the investigation (for testing)
  ci_watch.py --log FILE --run ID   parse a local log instead of downloading it (testing)
"""
import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

REPO = "Charmik/AutoRoute"
WORKFLOW = "MR Workflow"
BRANCH = "master"
MAX_INVESTIGATED_CLASSES = 4  # "< 5 different test classes" -> investigate each one
MAX_LOGS_PER_NIGHT = 10
CLAUDE_TIMEOUT_SEC = 45 * 60
TELEGRAM_CHUNK = 3900
START_WAIT_SEC = 5 * 60      # for the started run to show up in the run list
FINISH_WAIT_SEC = 5 * 3600   # queue behind push runs on hz3 + 90 min job timeout
POLL_SEC = 120
EXPECTED_SUITES = 3  # unit, heavy, route: a run that printed fewer totals stopped early

HOME = Path.home()
BASE = Path(os.environ.get("CI_WATCH_HOME", HOME / "disk" / "ci-watch"))
DATA = BASE / "data"
CLONE = BASE / "AutoRoute"
SCRIPT_DIR = Path(__file__).resolve().parent

TS_RE = re.compile(r"^\d{4}-\d\d-\d\dT[\d:.]+Z ?")
CLASS_FAIL_RE = re.compile(r"Tests run: \d+, Failures: \d+, Errors: \d+, Skipped: \d+, .*<<< (?:FAILURE|ERROR)! -- in (\S+)")
METHOD_FAIL_RE = re.compile(r"^\[ERROR\] (\S+?) -- Time elapsed: .*<<< (FAILURE|ERROR)!")
SUITE_TOTAL_RE = re.compile(r"^\[(?:WARNING|INFO|ERROR)\] Tests run: (\d+), Failures: (\d+), Errors: (\d+), Skipped: (\d+)\s*$")
BLOCK_END_RE = re.compile(r"^\[(?:INFO|WARNING)\]|^\[ERROR\] Tests run:|^\[ERROR\] \S+ -- Time elapsed:|^\d\d:\d\d:\d\d\.\d+ ")
INFRA_MARKERS = [
    ("runner shutdown", "The runner has received a shutdown signal"),
    ("job timeout", "has exceeded the maximum execution time"),
    ("disk full", "No space left on device"),
    ("forked JVM crashed", "The forked VM terminated without properly saying goodbye"),
    ("compilation error", "COMPILATION ERROR"),
    ("out of memory", "java.lang.OutOfMemoryError"),
]


def log(msg):
    print(f"{dt.datetime.now():%H:%M:%S} {msg}", file=sys.stderr, flush=True)


def gh(*args, check=True):
    p = subprocess.run(["gh", *args, "-R", REPO], capture_output=True, text=True)
    if check and p.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args)} failed: {p.stderr.strip()[:500]}")
    return p.stdout


def git(*args, cwd=CLONE):
    p = subprocess.run(["git", "-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential", *args],
                       cwd=cwd, capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {p.stderr.strip()[:500]}")
    return p.stdout


# ---------- log parsing ----------

def clean_lines(raw):
    """gh --log lines are 'job<TAB>step<TAB>timestamp text'; keep only the text."""
    out = []
    for line in raw.splitlines():
        parts = line.split("\t", 2)
        text = parts[2] if len(parts) == 3 else line
        out.append(TS_RE.sub("", text))
    return out


def parse_log(lines):
    classes = []  # ordered, distinct
    methods = []  # (class, method, kind, block)
    for i, line in enumerate(lines):
        m = CLASS_FAIL_RE.search(line)
        if m and m.group(1) not in classes:
            classes.append(m.group(1))
    for i, line in enumerate(lines):
        m = METHOD_FAIL_RE.match(line)
        if not m:
            continue
        full = m.group(1)
        cls = next((c for c in sorted(classes, key=len, reverse=True) if full.startswith(c + ".")), None)
        if cls is None:
            cls = full.rsplit(".", 1)[0]
            if cls not in classes:
                classes.append(cls)
        block = [line]
        for nxt in lines[i + 1:i + 80]:
            if BLOCK_END_RE.match(nxt):
                break
            block.append(nxt)
        methods.append((cls, full[len(cls) + 1:], m.group(2), "\n".join(block)))
    # class-level failures without a method line (e.g. @BeforeAll): keep the lines after the class line
    for cls in classes:
        if any(c == cls for c, *_ in methods):
            continue
        for i, line in enumerate(lines):
            if CLASS_FAIL_RE.search(line) and line.rstrip().endswith(cls):
                methods.append((cls, "<class>", "ERROR", "\n".join(lines[i:i + 60])))
                break
    totals = [tuple(int(x) for x in m.groups()) for m in (SUITE_TOTAL_RE.match(l) for l in lines) if m]
    infra = [name for name, marker in INFRA_MARKERS if any(marker in l for l in lines)]
    goal_errors = [l for l in lines if l.startswith("[ERROR] Failed to execute goal")][:3]
    return {"classes": classes, "methods": methods, "totals": totals, "infra": infra, "goal_errors": goal_errors}


# ---------- GitHub ----------

def list_runs():
    out = gh("run", "list", "--workflow", WORKFLOW, "--branch", BRANCH, "-L", "100", "--json",
             "databaseId,status,conclusion,headSha,displayTitle,createdAt,updatedAt,url,event")
    return sorted(json.loads(out), key=lambda r: r["databaseId"])


def start_run():
    """Start MR Workflow on master and wait until it finishes. Returns the run id, or None (reason logged)."""
    before = {r["databaseId"] for r in list_runs()}
    out = gh("workflow", "run", WORKFLOW, "--ref", BRANCH)
    m = re.search(r"/actions/runs/(\d+)", out)
    run_id = int(m.group(1)) if m else None
    deadline = time.time() + START_WAIT_SEC
    while run_id is None and time.time() < deadline:
        time.sleep(15)
        fresh = [r for r in list_runs() if r["databaseId"] not in before and r["event"] == "workflow_dispatch"]
        run_id = fresh[-1]["databaseId"] if fresh else None
    if run_id is None:
        log("started run did not show up")
        return None
    log(f"started run {run_id}, waiting")
    deadline = time.time() + FINISH_WAIT_SEC
    while time.time() < deadline:
        run = json.loads(gh("run", "view", str(run_id), "--json", "status"))
        if run["status"] == "completed":
            log(f"run {run_id} finished")
            return run_id
        time.sleep(POLL_SEC)
    log(f"run {run_id} still not finished after {FINISH_WAIT_SEC // 3600} h")
    return run_id


def failed_steps(run_id):
    jobs = json.loads(gh("run", "view", str(run_id), "--json", "jobs"))["jobs"]
    return [f"{s['name']}: {s['conclusion']}" for j in jobs for s in j.get("steps", [])
            if s.get("conclusion") not in ("success", "skipped", None)]


def fetch_log(run_id, work):
    path = work / f"run-{run_id}.log"
    if not path.exists():
        raw = gh("run", "view", str(run_id), "--log-failed", check=False)
        if len(raw) < 1000:
            raw = gh("run", "view", str(run_id), "--log", check=False)
        path.write_text(raw)
    return path


def analyse_run(run, work, local_log=None):
    path = Path(local_log) if local_log else fetch_log(run["databaseId"], work)
    lines = clean_lines(path.read_text(errors="replace"))
    res = parse_log(lines)
    res["log_path"] = str(path)
    res["steps"] = [] if local_log else failed_steps(run["databaseId"])
    if res["classes"]:
        res["kind"] = "tests failed"
    elif res["infra"] or res["goal_errors"]:
        res["kind"] = "infra/build"
    else:
        res["kind"] = "unknown"
    return res


# ---------- Claude investigation ----------

def ensure_clone(sha):
    if not (CLONE / ".git").exists():
        log("cloning AutoRoute (first run)")
        git("clone", "--single-branch", "--branch", BRANCH, f"https://github.com/{REPO}.git", str(CLONE), cwd=BASE)
    git("fetch", "--quiet", "origin", BRANCH)
    git("checkout", "--quiet", "--detach", "--force", sha)


def investigate(run, res, last_green, work):
    ctx = work / "context.md"
    parts = [f"# Run {run['databaseId']} ({run['url']})",
             f"Commit: {run['headSha']} \"{run['displayTitle']}\"",
             f"Failed steps: {', '.join(res['steps']) or 'n/a'}",
             f"Infra markers in log: {', '.join(res['infra']) or 'none'}",
             f"Suite totals printed (run, failures, errors, skipped): {res['totals']}",
             f"Full log of the failed job: {res['log_path']}"]
    if last_green:
        parts.append(f"Last green master run: {last_green['databaseId']} at commit {last_green['headSha']}")
        try:
            parts.append("Commits since last green:\n" + git("log", "--oneline", f"{last_green['headSha']}..{run['headSha']}"))
        except RuntimeError as e:
            parts.append(f"(git log since last green failed: {e})")
    else:
        parts.append("No green master run in the last 100 runs.")
    parts.append("\n# Failing tests (surefire output)")
    for cls, method, kind, block in res["methods"]:
        parts.append(f"\n## {cls}.{method} ({kind})\n```\n{block}\n```")
    ctx.write_text("\n".join(parts))

    prompt = (SCRIPT_DIR / "prompt.md").read_text().replace("{{CONTEXT_FILE}}", str(ctx))
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GH_", "GITHUB_", "TELEGRAM_"))}
    tools = ",".join(["Read", "Grep", "Glob",
                      "Bash(git log:*)", "Bash(git show:*)", "Bash(git diff:*)", "Bash(git blame:*)",
                      "Bash(psql:*)", "Bash(grep:*)", "Bash(sed -n:*)", "Bash(head:*)", "Bash(tail:*)",
                      "Bash(wc:*)", "Bash(ls:*)", "Bash(find:*)"])
    cmd = ["claude", "-p", prompt, "--allowedTools", tools, "--disallowedTools", "Write,Edit,NotebookEdit,WebFetch,WebSearch",
           "--add-dir", str(work), "--no-session-persistence", "--output-format", "text"]
    log(f"claude investigating {len(res['classes'])} class(es)")
    try:
        p = subprocess.run(cmd, cwd=CLONE, env=env, capture_output=True, text=True, timeout=CLAUDE_TIMEOUT_SEC)
    except subprocess.TimeoutExpired:
        return None, f"claude timed out after {CLAUDE_TIMEOUT_SEC // 60} min"
    (work / "claude.out").write_text(p.stdout + "\n--- stderr ---\n" + p.stderr)
    if p.returncode != 0 or not p.stdout.strip():
        return None, f"claude exit {p.returncode}: {(p.stderr or p.stdout).strip()[:300]}"
    return p.stdout.strip(), None


# ---------- report ----------

def short(run):
    tag = " [nightly]" if run.get("event") == "workflow_dispatch" else ""
    return f"#{run['databaseId']}{tag} {run['headSha'][:8]} \"{run['displayTitle'][:60]}\""


def compose(runs, new_done, pending, analyses, target, investigation, inv_error, last_green, start_note):
    out = []
    if start_note:
        out.append(start_note)
    latest = runs[-1] if runs else None
    latest_done = next((r for r in reversed(runs) if r["status"] == "completed"), None)
    if latest_done and latest_done["conclusion"] == "success":
        out.append(f"AutoRoute master CI: GREEN ✅\nLatest completed: {short(latest_done)}\n{latest_done['url']}")
    elif latest_done:
        out.append(f"AutoRoute master CI: RED ❌ ({latest_done['conclusion']})\nLatest completed: {short(latest_done)}\n{latest_done['url']}")
    else:
        out.append("AutoRoute master CI: no completed runs found")
    if last_green and latest_done and last_green is not latest_done:
        out.append(f"Last green: {short(last_green)} ({last_green['createdAt'][:16].replace('T', ' ')} UTC)")
    if pending:
        out.append(f"Still running/queued: {len(pending)} ({', '.join('#' + str(r['databaseId']) for r in pending[:5])}); reported tomorrow")

    out.append(f"\nNew completed runs since last check: {len(new_done)}")
    for r in list(reversed(new_done))[:15]:
        a = analyses.get(r["databaseId"])
        line = f"• {short(r)}: {r['conclusion']}"
        if a:
            if a["classes"]:
                line += f" — {len(a['classes'])} class(es), {len(a['methods'])} test(s): " + ", ".join(c.rsplit('.', 1)[-1] for c in a["classes"][:6])
                if len(a["classes"]) > 6:
                    line += ", …"
            if a["infra"]:
                line += f" [{', '.join(a['infra'])}]"
            if len(a["totals"]) < EXPECTED_SUITES:
                line += f" [stopped early: {len(a['totals'])}/{EXPECTED_SUITES} suites finished, counts are a lower bound]"
            if a["kind"] == "unknown":
                line += " [no test failure found in log]"
        elif r["conclusion"] != "success":
            line += " (log not analysed)"
        out.append(line)
    if len(new_done) > 15:
        out.append(f"• … {len(new_done) - 15} older runs")

    if target:
        a = analyses[target["databaseId"]]
        n_cls = len(a["classes"])
        out.append(f"\nFailing tests in {short(target)}: {n_cls} class(es), {len(a['methods'])} test(s)")
        if n_cls > MAX_INVESTIGATED_CLASSES:
            for cls in a["classes"]:
                n = sum(1 for c, *_ in a["methods"] if c == cls)
                out.append(f"• {cls.rsplit('.', 1)[-1]}: {n}")
            out.append(f"More than {MAX_INVESTIGATED_CLASSES} classes, so no per-test investigation.")
        elif investigation:
            out.append("\n" + investigation)
        else:
            out.append(f"Investigation failed: {inv_error}")
            for cls, method, kind, block in a["methods"]:
                msg = " ".join(l.strip() for l in block.splitlines()[1:4] if l.strip() and not l.lstrip().startswith("at "))
                out.append(f"• {cls.rsplit('.', 1)[-1]}.{method} ({kind}): {msg[:300]}")
    return "\n".join(out)


def send_telegram(text):
    token, chat = os.environ["TELEGRAM_BOT_TOKEN"], os.environ["TELEGRAM_CHAT_ID"]
    chunks, cur = [], ""
    for line in text.splitlines(keepends=True):
        while len(line) > TELEGRAM_CHUNK:
            chunks.append(cur) if cur else None
            cur = ""
            chunks.append(line[:TELEGRAM_CHUNK])
            line = line[TELEGRAM_CHUNK:]
        if len(cur) + len(line) > TELEGRAM_CHUNK:
            chunks.append(cur)
            cur = ""
        cur += line
    if cur.strip():
        chunks.append(cur)
    for i, chunk in enumerate(chunks):
        body = chunk if len(chunks) == 1 else f"({i + 1}/{len(chunks)})\n{chunk}"
        data = urllib.parse.urlencode({"chat_id": chat, "text": body, "disable_web_page_preview": "true"}).encode()
        with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data, timeout=30) as r:
            resp = json.load(r)
        if not resp.get("ok"):
            raise RuntimeError(f"telegram: {resp}")


# ---------- main ----------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-claude", action="store_true")
    ap.add_argument("--no-start", action="store_true", help="don't start a run, only report existing ones")
    ap.add_argument("--log", help="local log file (testing)")
    ap.add_argument("--run", type=int, help="run id the --log belongs to")
    args = ap.parse_args()

    today = dt.date.today().isoformat()
    work = BASE / "work" / today
    work.mkdir(parents=True, exist_ok=True)
    (BASE / "reports").mkdir(exist_ok=True)
    state_path = DATA / "state.json"
    state = json.loads(state_path.read_text()) if state_path.exists() else {"reported": []}
    reported = set(state["reported"])

    start_note = None
    if not (args.no_start or args.run or args.dry_run):
        try:
            started = start_run()
            if started is None:
                start_note = "⚠️ Nightly run did not start (see log); reporting push runs only."
            elif not any(r["databaseId"] == started and r["status"] == "completed" for r in list_runs()):
                start_note = f"⚠️ Nightly run #{started} not finished after {FINISH_WAIT_SEC // 3600} h; reported tomorrow."
        except Exception as e:
            start_note = f"⚠️ Could not start nightly run: {str(e)[:300]}"
            log(start_note)

    runs = list_runs()
    done = [r for r in runs if r["status"] == "completed"]
    pending = [r for r in runs if r["status"] != "completed"]
    if args.run:
        new_done = [r for r in done if r["databaseId"] == args.run]
    elif reported:
        new_done = [r for r in done if r["databaseId"] not in reported]
    else:  # first run: last 24 h only
        cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=24)).isoformat()
        new_done = [r for r in done if r["createdAt"] >= cutoff[:19]]
    last_green = next((r for r in reversed(done) if r["conclusion"] == "success"), None)

    analyses = {}
    to_analyse = [r for r in new_done if r["conclusion"] not in ("success", "skipped")][-MAX_LOGS_PER_NIGHT:]
    for r in to_analyse:
        log(f"analysing run {r['databaseId']} ({r['conclusion']})")
        try:
            analyses[r["databaseId"]] = analyse_run(r, work, args.log if args.run == r["databaseId"] else None)
        except Exception as e:  # keep going, the message says the log was not analysed
            log(f"run {r['databaseId']}: {e}")

    target = next((r for r in reversed(new_done) if analyses.get(r["databaseId"], {}).get("classes")), None)
    investigation, inv_error = None, None
    if target and len(analyses[target["databaseId"]]["classes"]) <= MAX_INVESTIGATED_CLASSES:
        if args.no_claude:
            inv_error = "skipped (--no-claude)"
        else:
            try:
                ensure_clone(target["headSha"])
                green_before = next((r for r in reversed(done) if r["conclusion"] == "success"
                                     and r["databaseId"] < target["databaseId"]), None)
                investigation, inv_error = investigate(target, analyses[target["databaseId"]], green_before, work)
            except Exception as e:
                inv_error = str(e)[:400]

    text = compose(runs, new_done, pending, analyses, target, investigation, inv_error, last_green, start_note)
    if args.dry_run:
        print(text)
        return
    (BASE / "reports" / f"{today}.txt").write_text(text)
    send_telegram(text)
    state["reported"] = sorted(reported | {r["databaseId"] for r in done})[-1000:]
    state_path.write_text(json.dumps(state))
    log("sent")


if __name__ == "__main__":
    main()
