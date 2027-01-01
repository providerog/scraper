"""IST-aware post scheduler supporting intervals, quiet hours, and multi-destination channels."""

import re
from datetime import datetime, timedelta, timezone

from mapping import Invalid, require

IST = timezone(timedelta(hours=5, minutes=30))
_HHMM_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
_DURATION_RE = re.compile(r"^(?:(\d+)h)?(?:(\d+)m)?$|^(\d+)$", re.IGNORECASE)


def parse_hhmm(value):
    """Parse 24-hour HH:MM time string into normalized 'HH:MM'."""
    match = _HHMM_RE.fullmatch((value or "").strip())
    require(match, "Use 24-hour HH:MM format (e.g. 00:00 or 06:00)")
    hour, minute = int(match.group(1)), int(match.group(2))
    return f"{hour:02d}:{minute:02d}"


def _hhmm_minutes(hhmm):
    h, m = map(int, hhmm.split(":", 1))
    return h * 60 + m


def parse_duration_minutes(value):
    """Parse duration like '30', '30m', '2h', '1h30m', '0', or 'off' into minutes (0..1440)."""
    raw = (value or "").strip().lower()
    if raw in ("0", "0m", "0h", "off", "none", "instant"):
        return 0
    match = _DURATION_RE.fullmatch(raw)
    require(match, "Use minutes/hours like 15m, 2h, 1h30m, or off")
    if match.group(3) is not None:
        total = int(match.group(3))
    else:
        hours = int(match.group(1) or 0)
        mins = int(match.group(2) or 0)
        total = hours * 60 + mins
    require(0 <= total <= 1440, "Interval must be between 0 and 1440 minutes (24h)")
    return total


def format_duration(minutes):
    minutes = int(minutes or 0)
    if minutes <= 0:
        return "instant (no gap)"
    hours, mins = divmod(minutes, 60)
    if hours and mins:
        return f"{hours}h {mins}m"
    if hours:
        return f"{hours}h"
    return f"{mins}m"


def format_wait(seconds):
    seconds = max(0, int(round(seconds)))
    hours, rem = divmod(seconds, 3600)
    mins, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h {mins}m"
    if mins:
        return f"{mins}m {secs}s"
    return f"{secs}s"


def normalize_schedule(raw):
    """Return a clean, fully-typed schedule configuration dict."""
    if not isinstance(raw, dict):
        return {
            "enabled": False,
            "interval_minutes": 0,
            "quiet_start": None,
            "quiet_end": None,
            "dests": [],
            "dest_settings": {},
            "last_post_at": {},
        }
    try:
        interval = max(0, min(1440, int(raw.get("interval_minutes") or 0)))
    except (TypeError, ValueError):
        interval = 0
    q_start = raw.get("quiet_start")
    q_end = raw.get("quiet_end")
    try:
        q_start = parse_hhmm(q_start) if q_start else None
        q_end = parse_hhmm(q_end) if q_end else None
    except Invalid:
        q_start = q_end = None
    if bool(q_start) != bool(q_end) or (q_start and q_start == q_end):
        q_start = q_end = None

    dests = []
    for item in raw.get("dests") or []:
        if isinstance(item, int) and item < -(10**12) and item not in dests:
            dests.append(item)

    dest_settings = {}
    raw_ds = raw.get("dest_settings")
    if isinstance(raw_ds, dict):
        for k, v in raw_ds.items():
            if not isinstance(v, dict):
                continue
            entry = {"enabled": bool(v.get("enabled", True))}
            if v.get("interval_minutes") is not None:
                try:
                    entry["interval_minutes"] = max(
                        0, min(1440, int(v["interval_minutes"]))
                    )
                except (TypeError, ValueError):
                    pass
            ds_q1, ds_q2 = v.get("quiet_start"), v.get("quiet_end")
            if ds_q1 and ds_q2:
                try:
                    p1, p2 = parse_hhmm(ds_q1), parse_hhmm(ds_q2)
                    if p1 != p2:
                        entry["quiet_start"], entry["quiet_end"] = p1, p2
                except Invalid:
                    pass
            dest_settings[str(k)] = entry

    last_post_at = {}
    raw_lp = raw.get("last_post_at")
    if isinstance(raw_lp, dict):
        for k, v in raw_lp.items():
            try:
                last_post_at[str(k)] = float(v)
            except (TypeError, ValueError):
                pass

    return {
        "enabled": bool(raw.get("enabled")),
        "interval_minutes": interval,
        "quiet_start": q_start,
        "quiet_end": q_end,
        "dests": dests,
        "dest_settings": dest_settings,
        "last_post_at": last_post_at,
    }


def in_quiet_hours(now_dt, start_str, end_str):
    """Return True if now_dt (converted to IST) falls inside [start_str, end_str)."""
    if not start_str or not end_str or start_str == end_str:
        return False
    ist_dt = now_dt.astimezone(IST)
    cur = ist_dt.hour * 60 + ist_dt.minute
    start = _hhmm_minutes(start_str)
    end = _hhmm_minutes(end_str)
    if start < end:
        return start <= cur < end
    # Overnight range e.g. 22:00 -> 06:00
    return cur >= start or cur < end


def seconds_until_quiet_end(now_dt, start_str, end_str):
    """Seconds until quiet window ends in IST (0 if not currently in quiet hours)."""
    if not in_quiet_hours(now_dt, start_str, end_str):
        return 0
    ist_dt = now_dt.astimezone(IST)
    end_h, end_m = map(int, end_str.split(":", 1))
    target = ist_dt.replace(hour=end_h, minute=end_m, second=0, microsecond=0)
    if target <= ist_dt:
        target += timedelta(days=1)
    return max(1, int((target - ist_dt).total_seconds()))


def all_configured_dests(primary_dest, sched):
    """Return ordered unique list of primary_dest + extra scheduler destinations."""
    out = []
    if primary_dest is not None:
        out.append(primary_dest)
    for d in sched.get("dests", []):
        if d not in out:
            out.append(d)
    return out


def effective_targets(primary_dest, sched):
    """Return enabled destination channels in order."""
    ds = sched.get("dest_settings", {})
    out = []
    for cid in all_configured_dests(primary_dest, sched):
        if ds.get(str(cid), {}).get("enabled", True):
            out.append(cid)
    return out


def _channel_rule(sched, dest_id):
    ds = sched.get("dest_settings", {}).get(str(dest_id), {}) if dest_id is not None else {}
    interval = (
        ds["interval_minutes"]
        if "interval_minutes" in ds
        else sched.get("interval_minutes", 0)
    )
    if "quiet_start" in ds and "quiet_end" in ds:
        q_start, q_end = ds["quiet_start"], ds["quiet_end"]
    else:
        q_start, q_end = sched.get("quiet_start"), sched.get("quiet_end")
    enabled = ds.get("enabled", True)
    return enabled, interval, q_start, q_end


def check_schedule_gate(sched, dest_id=None, *, now_ts=None):
    """Return (allowed, wait_seconds, reason) for posting to dest_id right now."""
    if not sched or not sched.get("enabled"):
        return True, 0, ""
    now_ts = float(datetime.now(IST).timestamp() if now_ts is None else now_ts)
    now_dt = datetime.fromtimestamp(now_ts, tz=IST)
    enabled, interval, q_start, q_end = _channel_rule(sched, dest_id)
    if not enabled:
        return False, 60, f"channel {dest_id} paused in /schedule"
    q_wait = seconds_until_quiet_end(now_dt, q_start, q_end)
    if q_wait > 0:
        return False, q_wait, f"quiet hours {q_start}–{q_end} IST (resumes at {q_end} IST)"
    if interval > 0:
        lp = sched.get("last_post_at", {})
        key = str(dest_id) if dest_id is not None else "global"
        last = lp.get(key)
        if last is not None:
            gap = interval * 60
            elapsed = now_ts - float(last)
            if elapsed < gap:
                wait = max(1, int(gap - elapsed))
                return False, wait, f"interval {format_duration(interval)} ({format_wait(wait)} left)"
    return True, 0, ""


def mark_posted(sched, dest_id=None, *, now_ts=None):
    """Update last_post_at timestamps and return a new schedule dict."""
    out = normalize_schedule(sched)
    ts = float(datetime.now(IST).timestamp() if now_ts is None else now_ts)
    out["last_post_at"]["global"] = ts
    if dest_id is not None:
        out["last_post_at"][str(dest_id)] = ts
    return out


def format_schedule_status(sched, primary_dest=None, *, now_ts=None):
    s = normalize_schedule(sched)
    state = "ON" if s["enabled"] else "OFF"
    quiet = f"{s['quiet_start']}–{s['quiet_end']} IST" if s["quiet_start"] else "OFF"
    lines = [
        f"Schedule: {state}",
        f"Interval: {format_duration(s['interval_minutes'])}",
        f"Quiet hours: {quiet}",
    ]
    channels = all_configured_dests(primary_dest, s)
    if channels:
        ds = s.get("dest_settings", {})
        lines.append(f"Channels ({len(channels)}):")
        for cid in channels:
            tag = "primary" if cid == primary_dest else "extra"
            cfg = ds.get(str(cid), {})
            ch_state = "ON" if cfg.get("enabled", True) else "OFF"
            parts = [tag, ch_state]
            if "interval_minutes" in cfg:
                parts.append(f"every {format_duration(cfg['interval_minutes'])}")
            if "quiet_start" in cfg and "quiet_end" in cfg:
                parts.append(f"quiet {cfg['quiet_start']}–{cfg['quiet_end']} IST")
            lines.append(f"• {cid} ({', '.join(parts)})")
    else:
        lines.append("Channels: not set")

    if s["enabled"] and channels:
        allowed, wait, reason = check_schedule_gate(s, primary_dest, now_ts=now_ts)
        if not allowed and primary_dest is not None:
            lines.append(f"Status: Waiting — {reason}")
        else:
            lines.append("Status: Ready to post")

    lines.extend(
        [
            "/schedule on | off | status",
            "/schedule every 30m (or 2h, 1h30m, off)",
            "/schedule quiet 00:00 06:00 (or off)",
            "/schedule dest add|remove|on|off -100CHANNEL_ID",
            "/schedule dest every -100CHANNEL_ID 60m|default",
            "/schedule dest quiet -100CHANNEL_ID 00:00 06:00|default",
        ]
    )
    return "\n".join(lines)
