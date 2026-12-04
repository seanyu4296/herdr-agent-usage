"""Read Antigravity quota and emit window, used percent, reset epoch.

Verified on this machine against `agy -p "/usage" --output-format json`:
- Structured quota lives at `envelope["command"]["data"]["groups"][].buckets[]`
  with `window` ("5h" / "weekly"), `remaining_fraction` (0-1 remaining), and
  UTC ISO-8601 `reset_time` ("1970-01-01T00:00:00Z" when a window is untouched).
- `envelope["response"]` carries a TSV summary as a fallback.
- Authentication, location-eligibility, and license failures arrive in
  `envelope["error"]`.
"""

import fcntl
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

REFRESH_SECS = 300   # how often to call the CLI
SERVE_SECS = 3600    # how long a cached answer stays usable
CALL_TIMEOUT = 90    # the CLI authenticates and hits the network per call


def classify(envelope):
    """Map a print-mode envelope to (state, detail)."""
    status = (envelope.get("status") or "").lower()
    error = envelope.get("error") or ""
    if status in ("ok", "success") and not error:
        return "ok", ""
    low = error.lower()
    if "not eligible" in low or "not currently available in your location" in low:
        return "ineligible", error
    if "authentication" in low or "log in" in low or "sign in" in low:
        return "unauthenticated", error
    if "license" in low:
        return "unlicensed", error
    return "error", error or f"status={status or 'unknown'}"


def parse_reset(value):
    """Convert an ISO-8601 UTC timestamp or Unix epoch to an int UTC epoch (0 if unset)."""
    if isinstance(value, (int, float)):
        return max(0, int(value))
    if not isinstance(value, str) or not value.strip():
        return 0
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return 0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    epoch = int(dt.timestamp())
    return max(0, epoch)


def window_kind(hint):
    """Classify a bucket window name/id into ('5h'|'weekly'|raw, sort_rank)."""
    low = (hint or "").lower()
    if re.search(r"5\s*h|five|session", low):
        return "5h", 0
    if re.search(r"week|7\s*d|seven", low):
        return "weekly", 1
    return low or "other", 2


def bucket_key(group_index, group_name, kind):
    """Map (group_index, group_name, kind) to the shared row key vocabulary."""
    if group_index == 0:
        if kind == "5h":
            return "five_hour"
        if kind == "weekly":
            return "seven_day"
        return f"{kind}:{group_name}"
    if kind == "5h":
        return f"five_hour:{group_name}"
    if kind == "weekly":
        return f"week:{group_name}"
    return f"{kind}:{group_name}"


def parse_quota(envelope):
    """Emit (key, used_percent, reset_epoch) rows from a /usage envelope or response text.

    Keys reuse the shared vocabulary so the renderer stays generic:
    five_hour / seven_day for the first model group, five_hour:<group> / week:<group>
    for additional model groups. Within each group, 5h is emitted before weekly.
    """
    rows = []

    if isinstance(envelope, str):
        envelope = {"response": envelope}
    if not isinstance(envelope, dict):
        return rows

    def to_used(remaining):
        val = float(remaining)
        used = round((1.0 - val) * 100) if 0.0 <= val <= 1.0 else round(val)
        return max(0, min(100, used))

    # 1. Primary path: structured CLI command payload (`command.data.groups[].buckets[]`).
    command = envelope.get("command") or {}
    data = command.get("data") if isinstance(command, dict) else None
    groups = data.get("groups") if isinstance(data, dict) else None

    if isinstance(groups, list):
        for index, group in enumerate(groups):
            if not isinstance(group, dict):
                continue
            name = group.get("name") or group.get("label") or f"group{index + 1}"
            buckets = group.get("buckets")
            if not isinstance(buckets, list):
                continue
            group_rows = []
            for pos, bucket in enumerate(buckets):
                if not isinstance(bucket, dict):
                    continue
                remaining = bucket.get(
                    "remaining_fraction",
                    bucket.get("remainingFraction", bucket.get("remaining")),
                )
                if not isinstance(remaining, (int, float)):
                    continue
                hint = bucket.get("window") or bucket.get("id") or bucket.get("name") or ""
                kind, rank = window_kind(hint)
                reset = parse_reset(
                    bucket.get("reset_time", bucket.get("resetTime", bucket.get("resetsAt", 0)))
                )
                group_rows.append((rank, pos, bucket_key(index, name, kind), to_used(remaining), reset))
            group_rows.sort(key=lambda item: (item[0], item[1]))
            for _, _, key, used, reset in group_rows:
                rows.append((key, used, reset))

    # 2. Fallback: TSV / text lines in `response` ("<group>\t<window>\t<pct>%\t<iso>").
    response = envelope.get("response") or ""
    if not rows and isinstance(response, str) and response.strip():
        group_order = {}
        grouped = {}
        for pos, line in enumerate(response.splitlines()):
            pct = re.search(r"(\d{1,3})\s*%\s*(remaining|used)?", line, re.IGNORECASE)
            if not pct:
                continue
            parts = line.split("\t")
            name = parts[0].strip() if len(parts) >= 3 and parts[0].strip() else "group1"
            if name not in group_order:
                group_order[name] = len(group_order)
                grouped[name] = []
            idx = group_order[name]
            value = int(pct.group(1))
            used = value if (pct.group(2) or "").lower() == "used" else 100 - value
            used = max(0, min(100, used))
            iso = re.search(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?)", line)
            stamp = parse_reset(iso.group(1)) if iso else 0
            hint = parts[1] if len(parts) >= 2 else line
            kind, rank = window_kind(hint)
            grouped[name].append((rank, pos, bucket_key(idx, name, kind), used, stamp))
        for name in group_order:
            grouped[name].sort(key=lambda item: (item[0], item[1]))
            for _, _, key, used, stamp in grouped[name]:
                rows.append((key, used, stamp))

    seen = set()
    unique = []
    for row in rows:
        if row[0] in seen:
            continue
        seen.add(row[0])
        unique.append(row)
    return unique


def call_cli():
    binary = os.environ.get("AGY_BIN", "agy")
    env = dict(os.environ, AGY_CLI_DISABLE_AUTO_UPDATE="true")
    try:
        done = subprocess.run(
            [binary, "-p", "/usage", "--output-format", "json"],
            capture_output=True, text=True, timeout=CALL_TIMEOUT, env=env,
            cwd=Path(__file__).resolve().parent, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as failure:
        return {"status": "ERROR", "error": f"{type(failure).__name__}: {failure}"}
    for candidate in (done.stdout, done.stderr):
        for line in (candidate or "").splitlines():
            line = line.strip()
            if line.startswith("{"):
                try:
                    return json.loads(line)
                except ValueError:
                    continue
    return {"status": "ERROR", "error": (done.stderr or done.stdout or "no output").strip()[:300]}


def refresh(state):
    envelope = call_cli()
    state_kind, detail = classify(envelope)
    now = int(time.time())
    # Preserve a still-usable good snapshot on transient CLI/network errors;
    # auth/eligibility failures replace it immediately so the user sees why.
    if state_kind == "error":
        previous = read_cache(state)
        if previous and previous.get("state") == "ok" and now - previous.get("at", 0) < SERVE_SECS:
            return previous
    payload = {
        "at": now,
        "state": state_kind,
        "detail": detail[:300],
        "rows": parse_quota(envelope) if state_kind == "ok" else [],
    }
    pending = state / "agy-usage.tmp"
    pending.write_text(json.dumps(payload), encoding="utf-8")
    pending.replace(state / "agy-usage.json")
    return payload


def read_cache(state):
    try:
        return json.loads((state / "agy-usage.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def spawn_refresh(state):
    """Start one detached refresh, at most every REFRESH_SECS."""
    lock = state / "agy-refresh.lock"
    try:
        with lock.open("a+") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            stamp = os.fstat(handle.fileno())
            if stamp.st_size and time.time() - stamp.st_mtime < REFRESH_SECS:
                return
            handle.write(".")
            handle.flush()
            handle.truncate(1)
    except OSError:
        return
    subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), str(state), "--refresh"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def cached(state):
    """Cache-only read: the tab bar must never block on the CLI."""
    payload = read_cache(state)
    age = time.time() - payload.get("at", 0) if payload else float("inf")
    if age >= REFRESH_SECS:
        spawn_refresh(state)
    if payload and age < SERVE_SECS:
        return payload
    return {"at": 0, "state": "pending", "detail": "reading quota", "rows": []}


if __name__ == "__main__":
    directory = Path(sys.argv[1])
    directory.mkdir(parents=True, exist_ok=True)
    result = refresh(directory) if "--refresh" in sys.argv else cached(directory)
    if result.get("state") == "ok":
        now = int(time.time())
        for key, used, reset in result.get("rows") or []:
            if not reset or reset > now:
                print(key, used, reset, sep="\t")
    else:
        print(result.get("state", "unknown"), result.get("detail", ""), sep="\t")
