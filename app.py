import asyncio
import base64
import fcntl
import hashlib
import html
import io
import logging
import os
import re
import tempfile
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import qrcode
from pyrogram import Client, enums, errors, filters, idle, types

from backup import (
    MAX_BACKUP_BYTES,
    apply_backup,
    export_backup,
    format_backup_summary,
    parse_backup_bytes,
    serialize_backup,
)
from mapping import Invalid, require
from media_transfer import clear_interrupted_downloads
from queue_store import ACTIVE, LINK, Store, expand_batch_links
from scheduler import (
    check_schedule_gate,
    format_duration,
    format_schedule_status,
    normalize_schedule,
    parse_duration_minutes,
    parse_hhmm,
)
from user_session import UserSession
from watermark import DEFAULT_POSITION, DEFAULT_TEXT, POSITIONS, normalize_config
from worker import Worker, summary

IST = timezone(timedelta(hours=5, minutes=30))
BUILD_VERSION = "v2.20"
OWNER_ONLY_COMMANDS = {"/login", "/logout", "/admin", "/update", "/backup", "/restore"}
ASSETS_DIR = Path(__file__).resolve().parent / "assets"
BANNER_TITLES = {
    "home": "✦ ᴄᴏʀɴɪɴɢ ᴄᴏɴᴛʀᴏʟ ʜᴜʙ",
    "settings": "◈ sᴇᴛᴛɪɴɢs & ʀᴏᴜᴛᴇs",
    "queue": "▸ ǫᴜᴇᴜᴇ & ᴘɪᴘᴇʟɪɴᴇ",
    "admin": "◈ ᴀᴄᴄᴇss & sʏsᴛᴇᴍ",
    "login": "◈ ᴄʜᴏᴏsᴇ ʏᴏᴜʀ ᴀᴄᴄᴇss",
}
_UI_DIVIDER = "<code>━━━━━━━━━━━━━━━━━━━━</code>"
_UI_CMD_RE = re.compile(r"(?<![\w/])(/[a-z_]{2,25})\b")
_UI_LABEL_RE = re.compile(
    r"^(Build|Time|User session|Mode|Caption|Position|Watermark|Watch|Schedule|Interval|Quiet hours|Channels|Routes|Bot routes|Source routes|Batch progress|Published|Failed IDs|Queue|Source|Sources|Destination|Filebot|Filebots|Admins|Status|Selected|Running|Paused|Backup|Restored|Bot restarted and is now online|Auto-added source\(s\))(?=:|\s|\(|$)",
)


def banner_for_command(text):
    """Pick a themed anime coder wallpaper key for a controller command (None for direct post links)."""
    parts = (text or "").strip().split()
    if not parts:
        return None
    cmd = parts[0].lower().split("@", 1)[0]
    if cmd == "/start":
        return "home"
    if cmd in ("/settings", "/source", "/destination", "/position", "/mode", "/caption", "/watermark", "/watch", "/schedule", "/route", "/set_forward_config"):
        return "settings"
    if cmd in ("/queue", "/batch"):
        return "queue"
    if cmd in ("/login", "/logout"):
        return "login"
    if cmd in ("/admin", "/filebot", "/update", "/backup", "/restore"):
        return "admin"
    return None


def _style_ui_line(line):
    escaped = html.escape(line, quote=False)
    # Bold key status labels at the start of a line.
    match = _UI_LABEL_RE.match(escaped)
    if match:
        escaped = f"<b>{match.group(1)}</b>" + escaped[match.end() :]
    # Render slash commands inside crisp monospace code pills.
    return _UI_CMD_RE.sub(r"<code>\1</code>", escaped)


_UI_CREDIT = "<i>ᴄʀᴇᴅɪᴛs:</i> <b>@bob_legendd</b> <i>(ᴀᴋᴀ ᴘʀᴏᴠɪᴅᴇʀ)</i>"


def format_ui_html(text, banner_key=None):
    """Format controller UI text into aesthetic Telegram HTML (bold labels, small-caps header, code commands)."""
    body = "\n".join(_style_ui_line(line) for line in (text or "(empty)").splitlines())
    title = BANNER_TITLES.get(banner_key)
    if title:
        return (
            f"<b>{html.escape(title, quote=False)}</b>\n"
            f"{_UI_DIVIDER}\n"
            f"<blockquote>{body}</blockquote>\n"
            f"{_UI_CREDIT}"
        )
    return body


def login_qr_image(token):
    encoded = base64.urlsafe_b64encode(token).rstrip(b"=").decode("ascii")
    image = qrcode.make(f"tg://login?token={encoded}")
    output = io.BytesIO()
    output.name = "telegram-login.png"
    image.save(output, format="PNG")
    output.seek(0)
    return output


BUTTON_COMMANDS = {
    "▸ sᴇᴛᴛɪɴɢs": "/settings",
    "▸ ǫᴜᴇᴜᴇ": "/queue",
    "▸ ʙᴀᴛᴄʜ": "/batch",
    "▸ ғɪʟᴇʙᴏᴛs": "/filebot list",
    "◈ ʟᴏɢɪɴ": "/login",
    "↻ ᴜᴘᴅᴀᴛᴇ": "/update",
}


def menu_keyboard(is_owner=True):
    rows = [
        [
            types.InlineKeyboardButton("▸ sᴇᴛᴛɪɴɢs", callback_data="settings:refresh"),
            types.InlineKeyboardButton("▸ ǫᴜᴇᴜᴇ", callback_data="queue:refresh"),
        ],
        [
            types.InlineKeyboardButton("▸ ʙᴀᴛᴄʜ", callback_data="batch:help"),
            types.InlineKeyboardButton("▸ ғɪʟᴇʙᴏᴛs", callback_data="filebot:list"),
        ],
    ]
    if is_owner:
        rows.append(
            [
                types.InlineKeyboardButton("◈ ᴀᴅᴍɪɴs", callback_data="admin:list"),
                types.InlineKeyboardButton("◈ ʟᴏɢɪɴ", callback_data="login:menu"),
            ]
        )
        rows.append(
            [
                types.InlineKeyboardButton("↻ ᴜᴘᴅᴀᴛᴇ", callback_data="update:status"),
                types.InlineKeyboardButton("✕ ᴄʟᴏsᴇ", callback_data="ui:close"),
            ]
        )
    else:
        rows.append([types.InlineKeyboardButton("✕ ᴄʟᴏsᴇ", callback_data="ui:close")])
    return types.InlineKeyboardMarkup(rows)


def login_keyboard(is_active=False):
    if is_active:
        return types.InlineKeyboardMarkup(
            [
                [
                    types.InlineKeyboardButton("✕ ʟᴏɢᴏᴜᴛ", callback_data="login:logout"),
                    types.InlineKeyboardButton("◂ ᴍᴇɴᴜ", callback_data="menu:home"),
                ],
                [types.InlineKeyboardButton("✕ ᴄʟᴏsᴇ", callback_data="ui:close")],
            ]
        )
    return types.InlineKeyboardMarkup(
        [
            [
                types.InlineKeyboardButton("◈ ᴘʜᴏɴᴇ ʟᴏɢɪɴ", callback_data="login:phone"),
                types.InlineKeyboardButton("◈ ǫʀ ʟᴏɢɪɴ", callback_data="login:qr"),
            ],
            [
                types.InlineKeyboardButton("◂ ᴍᴇɴᴜ", callback_data="menu:home"),
                types.InlineKeyboardButton("✕ ᴄʟᴏsᴇ", callback_data="ui:close"),
            ],
        ]
    )


def preview_keyboard(job):
    return types.InlineKeyboardMarkup(
        [
            [types.InlineKeyboardButton("▸ ᴏᴘᴇɴ ʟɪɴᴋ", url=job["link"])],
            [
                types.InlineKeyboardButton(
                    f"✓ ᴄᴏɴғɪʀᴍ #{job['id']}", callback_data=f"confirm:{job['id']}"
                ),
                types.InlineKeyboardButton(
                    "✕ ᴄᴀɴᴄᴇʟ", callback_data=f"cancel:{job['id']}"
                ),
            ],
        ]
    )


_TRANSIENT_FAILURE_TOKENS = (
    "floodwait",
    "timeout",
    "timedout",
    "internalservererror",
    "oserror",
    "connection",
    "network",
    "slowmodewait",
    "serviceunavailable",
    "badgateway",
)


def _is_transient_failure(reason):
    low = (reason or "").lower()
    return any(tok in low for tok in _TRANSIENT_FAILURE_TOKENS)


def batch_progress_text(stats, *, paused=False, auto_retrying=0):
    total = stats["total"]
    done = stats["done"]
    pct = int(round(100 * done / total)) if total else 0
    filled = int(round(10 * done / total)) if total else 0
    bar = "█" * filled + "░" * (10 - filled)
    lines = [
        f"Batch progress: #{stats['first_id']}–#{stats['last_id']}",
        f"[{bar}] {done}/{total} ({pct}%)",
        (
            f"Published: {stats['published']} • Failed: {stats['failed']} • "
            f"Skipped: {stats['skipped']} • Uncertain: {stats['uncertain']}"
        ),
    ]
    if stats["cancelled"]:
        lines[-1] += f" • Cancelled: {stats['cancelled']}"
    if stats["failed_ids"]:
        shown = ", ".join(f"#{i}" for i in stats["failed_ids"][:15])
        extra = f" (+{len(stats['failed_ids']) - 15} more)" if len(stats["failed_ids"]) > 15 else ""
        lines.append(f"Failed IDs: {shown}{extra}")
    if auto_retrying:
        lines.append(f"Auto-retrying {auto_retrying} failed job(s)...")
    elif stats["active"] == 0:
        lines.append("Batch completed.")
    elif paused:
        lines.append("Waiting for verification (auto-checking)...")
    else:
        lines.append(f"Running ({stats['active']} left)...")
    return "\n".join(lines)


def queue_keyboard(paused, has_failed=False):
    toggle_label = "▸ ʀᴇsᴜᴍᴇ" if paused else "⏸ ᴘᴀᴜsᴇ"
    toggle_data = "queue:resume" if paused else "queue:pause"
    rows = [
        [
            types.InlineKeyboardButton(toggle_label, callback_data=toggle_data),
            types.InlineKeyboardButton("↻ ʀᴇғʀᴇsʜ", callback_data="queue:refresh"),
        ],
    ]
    if has_failed:
        rows.append(
            [
                types.InlineKeyboardButton("↻ ʀᴇᴛʀʏ ғᴀɪʟᴇᴅ", callback_data="queue:retryfailed"),
                types.InlineKeyboardButton("◈ ᴄᴏᴍᴘʟᴇᴛᴇᴅ", callback_data="queue:done"),
            ]
        )
        rows.append([types.InlineKeyboardButton("◂ ᴍᴇɴᴜ", callback_data="menu:home")])
    else:
        rows.append(
            [
                types.InlineKeyboardButton("◈ ᴄᴏᴍᴘʟᴇᴛᴇᴅ", callback_data="queue:done"),
                types.InlineKeyboardButton("◂ ᴍᴇɴᴜ", callback_data="menu:home"),
            ]
        )
    rows.append([types.InlineKeyboardButton("✕ ᴄʟᴏsᴇ", callback_data="ui:close")])
    return types.InlineKeyboardMarkup(rows)


def settings_keyboard(is_owner=True):
    rows = [
        [
            types.InlineKeyboardButton("▸ ᴄᴀᴘᴛɪᴏɴ", callback_data="caption:toggle"),
            types.InlineKeyboardButton("▸ ғɪʟᴇʙᴏᴛs", callback_data="filebot:list"),
        ],
        [
            types.InlineKeyboardButton("▸ ᴘᴏsɪᴛɪᴏɴ", callback_data="position:toggle"),
        ],
    ]
    if is_owner:
        rows.append(
            [
                types.InlineKeyboardButton("◈ ᴀᴅᴍɪɴs", callback_data="admin:list"),
                types.InlineKeyboardButton("▸ ʙᴀᴄᴋᴜᴘ", callback_data="backup:export"),
            ]
        )
        rows.append(
            [types.InlineKeyboardButton("↻ ʀᴇғʀᴇsʜ", callback_data="settings:refresh")]
        )
    else:
        rows.append(
            [types.InlineKeyboardButton("↻ ʀᴇғʀᴇsʜ", callback_data="settings:refresh")]
        )
    rows.append(
        [
            types.InlineKeyboardButton("◂ ᴍᴇɴᴜ", callback_data="menu:home"),
            types.InlineKeyboardButton("✕ ᴄʟᴏsᴇ", callback_data="ui:close"),
        ]
    )
    return types.InlineKeyboardMarkup(rows)


def update_keyboard(state=None):
    if state in ("requested", "check"):
        top = [
            types.InlineKeyboardButton("↻ sᴛᴀᴛᴜs", callback_data="update:status"),
            types.InlineKeyboardButton("✕ ᴄᴀɴᴄᴇʟ", callback_data="update:cancel"),
        ]
    elif state in ("running", "replacing"):
        top = [types.InlineKeyboardButton("↻ sᴛᴀᴛᴜs", callback_data="update:status")]
    else:
        top = [
            types.InlineKeyboardButton("▸ sᴛᴀʀᴛ ᴜᴘᴅᴀᴛᴇ", callback_data="update:start"),
            types.InlineKeyboardButton("▸ ᴄʜᴇᴄᴋ", callback_data="update:check"),
        ]
    return types.InlineKeyboardMarkup(
        [
            top,
            [
                types.InlineKeyboardButton("◂ ᴍᴇɴᴜ", callback_data="menu:home"),
                types.InlineKeyboardButton("✕ ᴄʟᴏsᴇ", callback_data="ui:close"),
            ],
        ]
    )


def markup_for_command(store, text, is_owner=True):
    args = text.split()
    if not args:
        return None
    cmd = args[0].lower().split("@", 1)[0]
    sub = args[1:]
    if cmd == "/start":
        return menu_keyboard(is_owner=is_owner)
    if cmd in ("/settings", "/source", "/destination", "/position", "/mode", "/caption", "/admin", "/filebot", "/watch", "/set_forward_config", "/backup", "/restore"):
        return settings_keyboard(is_owner=is_owner)
    if cmd == "/queue" and (
        not sub or sub in (["done"], ["pause"], ["resume"], ["retryfailed"], ["retry-failed"])
    ):
        return queue_keyboard(bool(store.get("paused")), has_failed=bool(store.find("Failed")))
    if cmd == "/update":
        return update_keyboard(store.get("update", {}).get("state"))
    if cmd == "/preview":
        jobs = store.find(*ACTIVE)
        if jobs and jobs[0]["status"] == "Link generated" and jobs[0].get("link"):
            return preview_keyboard(jobs[0])
    return None


def bot_commands_menu():
    return [
        types.BotCommand("start", "Open inline control menu"),
        types.BotCommand("batch", "Queue a range of posts (first last)"),
        types.BotCommand("watch", "Auto-monitor sources (on/off/status)"),
        types.BotCommand("set_forward_config", "Set source then bulk dest channels"),
        types.BotCommand("schedule", "Post interval, quiet hours, multi-channel"),
        types.BotCommand("route", "Map each bot & source to its channels"),
        types.BotCommand("settings", "Show routes and settings"),
        types.BotCommand("queue", "View active queue"),
        types.BotCommand("mode", "Switch auto or preview mode"),
        types.BotCommand("caption", "Switch replace, link, or keep caption"),
        types.BotCommand("watermark", "DB photo watermark text, position, or off"),
        types.BotCommand("destination", "Set destination channel"),
        types.BotCommand("filebot", "Manage Corning bots"),
        types.BotCommand("source", "Manually add or remove source"),
        types.BotCommand("position", "Set link position before/after"),
        types.BotCommand("login", "Connect Telegram user account (owner)"),
        types.BotCommand("logout", "Disconnect user account (owner)"),
        types.BotCommand("admin", "Manage authorized admins (owner)"),
        types.BotCommand("backup", "Export non-secret config JSON (owner)"),
        types.BotCommand("restore", "Restore config JSON by reply/caption (owner)"),
        types.BotCommand("update", "Update deployment from GitHub (owner)"),
    ]


def get_bot_dests(store):
    raw = store.get("bot_dests") or {}
    out = {}
    if isinstance(raw, dict):
        for name, cids in raw.items():
            if not isinstance(cids, list):
                continue
            clean = []
            for c in cids:
                if isinstance(c, int) and c < -(10**12) and c not in clean:
                    clean.append(c)
            if clean:
                out[str(name).lstrip("@").lower()] = clean
    return out


def get_source_routes(store):
    raw = store.get("source_routes") or {}
    out = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            if isinstance(v, str) and v.strip():
                out[str(k)] = v.strip().lstrip("@").lower()
    return out


def format_routes_status(store, cfg):
    bots = store.get("bots", {})
    bot_dests = get_bot_dests(store)
    src_routes = get_source_routes(store)
    lines = ["Bot routes:"]
    if bots:
        for b in sorted(bots):
            dests = bot_dests.get(b)
            if dests:
                label = ", ".join(map(str, dests))
            elif cfg.dest is not None:
                label = f"{cfg.dest} (default)"
            else:
                label = "not set"
            lines.append(f"• @{b} → {label}")
    else:
        lines.append("• No bots added")
    lines.append("Source routes:")
    if src_routes:
        for src_id, b in sorted(src_routes.items()):
            lines.append(f"• {src_id} → @{b}")
    else:
        lines.append("• None (uses default bot)")
    lines.extend(
        [
            "/route bot @bot -100DEST1 [-100DEST2 ...]",
            "/route bot @bot add|remove -100DEST | clear",
            "/route source -100SOURCE @bot",
            "/route source remove -100SOURCE",
        ]
    )
    return "\n".join(lines)


def format_bot_pick_prompt(store, cfg, links):
    bots = sorted(store.get("bots", {}))
    bot_dests = get_bot_dests(store)
    lines = [
        f"Kis bot ke liye scrape karna hai? ({len(links)} post(s))",
        "Reply with number or @bot (or /cancel):",
    ]
    for idx, b in enumerate(bots, 1):
        dests = bot_dests.get(b)
        dest_label = (
            ", ".join(map(str, dests))
            if dests
            else (f"{cfg.dest} (default)" if cfg.dest is not None else "no dest set")
        )
        lines.append(f"{idx}. @{b} → {dest_label}")
    return "\n".join(lines)


def bot_pick_keyboard(pick_id, bot_names):
    rows = [
        [types.InlineKeyboardButton(f"@{b}", callback_data=f"pickbot:{pick_id}:{b}")]
        for b in bot_names
    ]
    rows.append([types.InlineKeyboardButton("✕ ᴄᴀɴᴄᴇʟ", callback_data=f"pickbot:{pick_id}:cancel")])
    return types.InlineKeyboardMarkup(rows)


def get_admins(store):
    raw = store.get("admins", [])
    return sorted({int(x) for x in raw if isinstance(x, int) and x > 0})


def is_authorized(store, cfg, user_id):
    return bool(user_id) and (user_id == cfg.owner or user_id in get_admins(store))


def source_ids_from_links(parts):
    found = []
    for token in parts:
        match = LINK.fullmatch(token)
        if not match:
            return None
        channel, _ = map(int, match.groups())
        src = -1000000000000 - channel
        if src not in found:
            found.append(src)
    return found


def startup_message(client, store, cfg, user_session):
    bot_name = f"@{client.me.username}" if getattr(client.me, "username", None) else "bot account"
    now = datetime.now(IST).strftime("%d %b %Y, %H:%M:%S IST")
    session_client = getattr(user_session, "client", None)
    session_state = (
        "Active"
        if session_client and getattr(session_client, "is_initialized", False)
        else "Offline"
    )
    active_count = len(store.find(*ACTIVE))
    uncertain_count = len(store.find("Uncertain"))
    queue_state = "Paused" if store.get("paused") else "Running"
    selected = store.get("selected") or "not set"
    admins_count = len(get_admins(store))
    mode = store.get("mode", getattr(cfg, "mode", "auto"))
    caption_mode = store.get("caption_mode", getattr(cfg, "caption_mode", "replace"))
    wm = normalize_config(store.get("watermark"))
    wm_label = f"ON ({wm['text']}, {wm['position']})" if wm["enabled"] else "OFF"
    watch_label = "ON" if store.get("watch_enabled") else "OFF"
    sched = normalize_schedule(store.get("schedule"))
    if sched["enabled"]:
        sched_parts = [format_duration(sched["interval_minutes"])]
        if sched["quiet_start"]:
            sched_parts.append(f"quiet {sched['quiet_start']}–{sched['quiet_end']} IST")
        if sched["dests"]:
            sched_parts.append(f"+{len(sched['dests'])} extra ch")
        sched_label = f"ON ({', '.join(sched_parts)})"
    else:
        sched_label = "OFF"
    paused_reason = store.get("paused_reason")
    if store.get("paused") and isinstance(paused_reason, dict) and paused_reason.get("kind") == "verification":
        queue_state = f"Paused (verification #{paused_reason.get('job_id')})"
    lines = [
        f"Bot restarted and is now online ({bot_name}).",
        f"Build: {BUILD_VERSION}",
        f"Time: {now}",
        f"User session: {session_state}",
        f"Mode: {mode} • Caption: {caption_mode}",
        f"Watermark: {wm_label} • Watch: {watch_label}",
        f"Schedule: {sched_label}",
        f"Queue: {queue_state} ({active_count} active"
        + (f", {uncertain_count} uncertain)" if uncertain_count else ")"),
        f"Sources: {len(cfg.sources)} • Destination: {cfg.dest or 'not set'}",
        f"Filebot: {selected if selected == 'not set' else '@' + selected} • Admins: {admins_count}",
    ]
    return "\n".join(lines)


def settings():
    require(
        all(
            os.environ.get(k, "").strip()
            for k in ("API_ID", "API_HASH", "BOT_TOKEN", "OWNER_ID")
        ),
        "missing credentials",
    )
    bindings = {}
    for row in os.environ.get("CORNING_BINDINGS", "").split(","):
        row = row.strip()
        if not row:
            continue
        name, uid, db = row.lower().lstrip("@").split(":")
        require(
            re.fullmatch(r"[a-z0-9_]{2,29}bot", name) and name not in bindings,
            "invalid bot",
        )
        bindings[name] = [int(uid), int(db)]
    sources = {
        int(x.strip())
        for x in os.environ.get("SOURCE_CHANNELS", "").split(",")
        if x.strip()
    }
    raw_dest = os.environ.get("DESTINATION_CHANNEL", "").strip()
    dest = int(raw_dest) if raw_dest else None
    cfg = SimpleNamespace(
        bindings=bindings,
        sources=sources,
        dest=dest,
        position=os.getenv("LINK_POSITION", "after").strip() or "after",
        mode=os.getenv("PUBLISH_MODE", "auto").strip() or "auto",
        caption_mode=os.getenv("CAPTION_MODE", "replace").strip() or "replace",
        owner=int(os.environ["OWNER_ID"].strip()),
    )
    require(cfg.mode in ("auto", "preview"), "invalid publish mode")
    require(cfg.caption_mode in ("replace", "link", "keep"), "invalid caption mode")
    validate_routes(cfg)
    return cfg


def validate_routes(cfg):
    sources, dest, bindings, position = (
        cfg.sources,
        cfg.dest,
        cfg.bindings,
        cfg.position,
    )
    channels = [
        *sources,
        *([dest] if dest is not None else []),
        *(db for uid, db in bindings.values()),
    ]
    require(
        len(set(channels)) == len(channels) and all(x < -(10**12) for x in channels),
        "channels must be distinct",
    )
    require(
        len({uid for uid, db in bindings.values()}) == len(bindings), "duplicate bot id"
    )
    require(position in ("before", "after"), "invalid link position")


def load_routes(store, cfg):
    routes = store.get("routes")
    if routes is not None:
        cfg.sources = set(routes["sources"])
        cfg.dest = routes["dest"]
        cfg.bindings = routes["bindings"]
        cfg.position = routes["position"]
        validate_routes(cfg)


def set_routes(store, cfg, **changes):
    routes = {
        "sources": sorted(cfg.sources),
        "dest": cfg.dest,
        "bindings": dict(cfg.bindings),
        "position": cfg.position,
    }
    routes.update(changes)
    candidate = SimpleNamespace(**routes)
    validate_routes(candidate)
    store.set("routes", routes)
    load_routes(store, cfg)


def command(store, cfg, text, resolved_bot=None, actor_id=None):
    normalized = BUTTON_COMMANDS.get(text.strip(), text)
    args = normalized.split()
    require(args, "send private post links")
    cmd = args.pop(0).lower().split("@", 1)[0]
    if actor_id is not None and cmd in OWNER_ONLY_COMMANDS:
        require(actor_id == cfg.owner, "owner only")
    if cmd == "/start":
        return (
            "/login • /login qr • /logout • /settings • /source • /destination • "
            "/position • /mode • /caption • /watermark • /watch • /schedule • /set_forward_config • /route • /filebot • /queue • /batch • /admin • /backup • /restore • /update\n"
            "Send private post links directly (auto-publishes without confirm) or use /batch <first_link> <last_link>."
        )
    if cmd == "/set_forward_config":
        require(
            args,
            "Use /set_forward_config -100SOURCE -100DEST1 [-100DEST2 ...] (or /set_forward_config @bot -100SOURCE -100DEST1 ...)",
        )
        raw_tokens = []
        for tok in args:
            raw_tokens.extend(t.strip() for t in tok.split(",") if t.strip())
        target_bot = None
        if raw_tokens and raw_tokens[0].startswith("@"):
            target_bot = raw_tokens.pop(0).lstrip("@").lower()
            require(
                target_bot in store.get("bots", {}),
                f"unknown bot @{target_bot}; add it with /filebot add first",
            )
        require(
            len(raw_tokens) >= 2,
            "Use /set_forward_config -100SOURCE -100DEST1 [-100DEST2 ...]",
        )
        source_tok, dest_tokens = raw_tokens[0], raw_tokens[1:]
        try:
            source_id = int(source_tok)
        except ValueError:
            raise Invalid(f"invalid source channel ID: {source_tok}")
        require(source_id < -(10**12), "source channel ID must start with -100")
        db_ids = {db for _, db in cfg.bindings.values()}
        require(source_id not in db_ids, "source channel conflicts with a database channel")
        sched = normalize_schedule(store.get("schedule"))
        bot_dests = get_bot_dests(store)
        existing_dests = set(sched["dests"]) | {
            cid for ids in bot_dests.values() for cid in ids
        }
        if cfg.dest is not None:
            existing_dests.add(cfg.dest)
        require(
            source_id not in existing_dests,
            f"source channel {source_id} conflicts with an existing destination channel",
        )
        reserved = set(cfg.sources) | {source_id} | db_ids
        valid_ids = []
        bad_tokens = []
        for tok in dest_tokens:
            try:
                cid = int(tok)
            except ValueError:
                bad_tokens.append(f"{tok} (invalid ID)")
                continue
            if cid >= -(10**12):
                bad_tokens.append(f"{tok} (must start with -100)")
                continue
            if cid in reserved:
                bad_tokens.append(f"{cid} (conflicts with source/DB)")
                continue
            if cid not in valid_ids:
                valid_ids.append(cid)
        require(valid_ids, "No valid destination channels found: " + ", ".join(bad_tokens))
        source_added = source_id not in cfg.sources
        if target_bot:
            if source_added:
                set_routes(store, cfg, sources=sorted(cfg.sources | {source_id}))
            src_routes = get_source_routes(store)
            src_routes[str(source_id)] = target_bot
            store.set("source_routes", src_routes)
            cur = list(bot_dests.get(target_bot, []))
            added, existed = [], []
            for cid in valid_ids:
                if cid in cur:
                    existed.append(cid)
                else:
                    cur.append(cid)
                    added.append(cid)
            bot_dests[target_bot] = cur
            store.set("bot_dests", bot_dests)
            lines = [f"Forward config updated for @{target_bot}:"]
            lines.append(
                f"Source: {source_id} ({'added' if source_added else 'already set'}) → @{target_bot}"
            )
            lines.append(f"Added: {len(added)} ({', '.join(map(str, added)) or 'none'})")
            if existed:
                lines.append(f"Already set: {len(existed)}")
            if bad_tokens:
                lines.append(f"Skipped: {', '.join(bad_tokens)}")
            lines.append(format_routes_status(store, cfg))
            return "\n".join(lines)
        added, existed = [], []
        route_changes = {}
        if source_added:
            route_changes["sources"] = sorted(cfg.sources | {source_id})
        if cfg.dest is None:
            route_changes["dest"] = valid_ids[0]
            added.append(valid_ids[0])
            rest = valid_ids[1:]
        else:
            rest = valid_ids
        if route_changes:
            set_routes(store, cfg, **route_changes)
        for cid in rest:
            if cid == cfg.dest or cid in sched["dests"]:
                existed.append(cid)
            else:
                sched["dests"].append(cid)
                added.append(cid)
        sched["enabled"] = True
        store.set("schedule", sched)
        lines = ["Forward config updated (Scheduler ON):"]
        lines.append(f"Source: {source_id} ({'added' if source_added else 'already set'})")
        lines.append(f"Added: {len(added)} ({', '.join(map(str, added)) or 'none'})")
        if existed:
            lines.append(f"Already set: {len(existed)}")
        if bad_tokens:
            lines.append(f"Skipped: {', '.join(bad_tokens)}")
        lines.append(format_schedule_status(sched, cfg.dest))
        return "\n".join(lines)
    if cmd == "/route":
        if not args or args[0].lower() in ("list", "status"):
            return format_routes_status(store, cfg)
        sub = args[0].lower()
        bots = store.get("bots", {})
        if sub == "bot":
            require(len(args) >= 2, "Use /route bot @bot -100DEST1 [-100DEST2 ...]")
            bname = args[1].lstrip("@").lower()
            require(bname in bots, f"unknown bot @{bname}; add it with /filebot add first")
            bot_dests = get_bot_dests(store)
            if len(args) == 2:
                return format_routes_status(store, cfg)
            mode_arg = args[2].lower()
            if mode_arg == "clear":
                removed = set(bot_dests.pop(bname, []))
                store.set("bot_dests", bot_dests)
                if removed:
                    pending = [
                        p
                        for p in store.get("scheduled_deliveries", [])
                        if not (p.get("bot") == bname and p.get("dest") in removed)
                    ]
                    store.set("scheduled_deliveries", pending)
                return format_routes_status(store, cfg)
            reserved = set(cfg.sources) | {db for _, db in cfg.bindings.values()}
            if mode_arg in ("add", "remove"):
                require(len(args) == 4, f"Use /route bot @{bname} {mode_arg} -100DEST")
                try:
                    cid = int(args[3])
                except ValueError:
                    raise Invalid("invalid channel ID")
                require(cid < -(10**12), "expected channel ID starting with -100")
                cur = list(bot_dests.get(bname, []))
                if mode_arg == "add":
                    require(
                        cid not in reserved,
                        "destination channel conflicts with source or database channel",
                    )
                    if cid not in cur:
                        cur.append(cid)
                    bot_dests[bname] = cur
                else:
                    require(cid in cur, "channel is not in this bot's routes")
                    cur.remove(cid)
                    if cur:
                        bot_dests[bname] = cur
                    else:
                        bot_dests.pop(bname, None)
                    pending = [
                        p
                        for p in store.get("scheduled_deliveries", [])
                        if not (p.get("bot") == bname and p.get("dest") == cid)
                    ]
                    store.set("scheduled_deliveries", pending)
                store.set("bot_dests", bot_dests)
                return format_routes_status(store, cfg)
            new_dests = []
            for raw_id in args[2:]:
                try:
                    cid = int(raw_id)
                except ValueError:
                    raise Invalid("invalid channel ID")
                require(cid < -(10**12), "expected channel ID starting with -100")
                require(
                    cid not in reserved,
                    "destination channel conflicts with source or database channel",
                )
                if cid not in new_dests:
                    new_dests.append(cid)
            bot_dests[bname] = new_dests
            store.set("bot_dests", bot_dests)
            return format_routes_status(store, cfg)
        if sub == "source":
            require(len(args) == 3, "Use /route source -100SOURCE @bot or /route source remove -100SOURCE")
            src_routes = get_source_routes(store)
            if args[1].lower() == "remove":
                try:
                    src_id = int(args[2])
                except ValueError:
                    raise Invalid("invalid source channel ID")
                require(str(src_id) in src_routes, "unknown source route")
                src_routes.pop(str(src_id), None)
                store.set("source_routes", src_routes)
                return format_routes_status(store, cfg)
            try:
                src_id = int(args[1])
            except ValueError:
                raise Invalid("invalid source channel ID")
            require(src_id < -(10**12), "expected channel ID starting with -100")
            bname = args[2].lstrip("@").lower()
            require(bname in bots, f"unknown bot @{bname}; add it with /filebot add first")
            reserved = {db for _, db in cfg.bindings.values()}
            require(src_id not in reserved, "source channel conflicts with database channel")
            if src_id not in cfg.sources:
                set_routes(store, cfg, sources=sorted(cfg.sources | {src_id}))
            src_routes[str(src_id)] = bname
            store.set("source_routes", src_routes)
            return format_routes_status(store, cfg)
        raise Invalid(
            "Use /route, /route bot @bot -100DEST..., /route source -100SRC @bot, or /route source remove -100SRC"
        )
    if cmd == "/schedule":
        sched = normalize_schedule(store.get("schedule"))
        if not args or args[0].lower() == "status":
            return format_schedule_status(sched, cfg.dest)
        sub = args[0].lower()
        if sub == "on":
            sched["enabled"] = True
            store.set("schedule", sched)
            return format_schedule_status(sched, cfg.dest)
        if sub == "off":
            sched["enabled"] = False
            store.set("schedule", sched)
            return format_schedule_status(sched, cfg.dest)
        if sub == "every":
            require(len(args) == 2, "Use /schedule every 30m (or 2h, 1h30m, off)")
            mins = parse_duration_minutes(args[1])
            sched["interval_minutes"] = mins
            if mins > 0:
                sched["enabled"] = True
            store.set("schedule", sched)
            return format_schedule_status(sched, cfg.dest)
        if sub == "quiet":
            if len(args) == 2 and args[1].lower() in ("off", "none", "disable"):
                sched["quiet_start"] = None
                sched["quiet_end"] = None
                store.set("schedule", sched)
                return format_schedule_status(sched, cfg.dest)
            require(len(args) == 3, "Use /schedule quiet 00:00 06:00 (or /schedule quiet off)")
            q1, q2 = parse_hhmm(args[1]), parse_hhmm(args[2])
            require(q1 != q2, "Quiet start and end times must be different")
            sched["quiet_start"], sched["quiet_end"] = q1, q2
            sched["enabled"] = True
            store.set("schedule", sched)
            return format_schedule_status(sched, cfg.dest)
        if sub == "dest":
            if len(args) == 1 or args[1].lower() == "list":
                return format_schedule_status(sched, cfg.dest)
            action = args[1].lower()
            require(len(args) >= 3, "Use /schedule dest add|remove|on|off|every|quiet -100CHANNEL_ID ...")
            try:
                cid = int(args[2])
            except ValueError:
                raise Invalid("invalid channel ID")
            require(cid < -(10**12), "expected channel ID starting with -100")
            key = str(cid)
            if action == "add":
                require(len(args) >= 3, "Use /schedule dest add -100CHANNEL_ID [-100CHANNEL_ID ...]")
                reserved = set(cfg.sources) | {db for _, db in cfg.bindings.values()}
                raw_ids = []
                for tok in args[2:]:
                    raw_ids.extend(t.strip() for t in tok.split(",") if t.strip())
                for tok in raw_ids:
                    try:
                        one_id = int(tok)
                    except ValueError:
                        raise Invalid("invalid channel ID")
                    require(one_id < -(10**12), "expected channel ID starting with -100")
                    require(
                        one_id not in reserved,
                        "destination channel conflicts with source or database channel",
                    )
                    if one_id == cfg.dest:
                        entry = dict(sched["dest_settings"].get(str(one_id), {}))
                        entry["enabled"] = True
                        sched["dest_settings"][str(one_id)] = entry
                    elif one_id not in sched["dests"]:
                        sched["dests"].append(one_id)
                sched["enabled"] = True
                store.set("schedule", sched)
                return format_schedule_status(sched, cfg.dest)
            if action == "remove":
                require(len(args) == 3, "Use /schedule dest remove -100CHANNEL_ID")
                require(cid != cfg.dest, "cannot remove primary destination here; change /destination set instead")
                require(cid in sched["dests"], "unknown extra destination channel")
                sched["dests"].remove(cid)
                sched["dest_settings"].pop(key, None)
                sched["last_post_at"].pop(key, None)
                pending = [p for p in store.get("scheduled_deliveries", []) if p.get("dest") != cid]
                store.set("scheduled_deliveries", pending)
                store.set("schedule", sched)
                return format_schedule_status(sched, cfg.dest)
            known_dests = {
                *([cfg.dest] if cfg.dest is not None else []),
                *sched["dests"],
                *(d for ds in get_bot_dests(store).values() for d in ds),
            }
            if action in ("on", "off"):
                require(len(args) == 3, f"Use /schedule dest {action} -100CHANNEL_ID")
                require(
                    cid in known_dests,
                    "add channel first with /schedule dest add or /route bot",
                )
                entry = dict(sched["dest_settings"].get(key, {}))
                entry["enabled"] = action == "on"
                sched["dest_settings"][key] = entry
                sched["enabled"] = True
                store.set("schedule", sched)
                return format_schedule_status(sched, cfg.dest)
            if action == "every":
                require(len(args) == 4, "Use /schedule dest every -100CHANNEL_ID 60m|default")
                require(
                    cid in known_dests,
                    "add channel first with /schedule dest add or /route bot",
                )
                entry = dict(sched["dest_settings"].get(key, {"enabled": True}))
                if args[3].lower() == "default":
                    entry.pop("interval_minutes", None)
                else:
                    entry["interval_minutes"] = parse_duration_minutes(args[3])
                sched["dest_settings"][key] = entry
                sched["enabled"] = True
                store.set("schedule", sched)
                return format_schedule_status(sched, cfg.dest)
            if action == "quiet":
                require(
                    cid in known_dests,
                    "add channel first with /schedule dest add or /route bot",
                )
                entry = dict(sched["dest_settings"].get(key, {"enabled": True}))
                if len(args) == 4 and args[3].lower() in ("default", "off", "none"):
                    entry.pop("quiet_start", None)
                    entry.pop("quiet_end", None)
                else:
                    require(
                        len(args) == 5,
                        "Use /schedule dest quiet -100CHANNEL_ID 00:00 06:00|default",
                    )
                    q1, q2 = parse_hhmm(args[3]), parse_hhmm(args[4])
                    require(q1 != q2, "Quiet start and end times must be different")
                    entry["quiet_start"], entry["quiet_end"] = q1, q2
                sched["dest_settings"][key] = entry
                sched["enabled"] = True
                store.set("schedule", sched)
                return format_schedule_status(sched, cfg.dest)
        raise Invalid(
            "Use /schedule, /schedule on|off, /schedule every 30m, /schedule quiet 00:00 06:00, or /schedule dest ..."
        )
    if cmd == "/watch":
        enabled = bool(store.get("watch_enabled"))
        cursors = store.get("watch_cursors", {})
        if not args or args == ["status"]:
            return (
                f"Watch: {'ON' if enabled else 'OFF'}\n"
                f"Sources: {len(cfg.sources)} • Tracked cursors: {len(cursors)}\n"
                "Checks every 45s for new posts (skips old history on first run).\n"
                "Use /watch on • /watch off • /watch status"
            )
        sub = args[0].lower()
        require(len(args) == 1 and sub in ("on", "off"), "Use /watch on|off|status")
        store.set("watch_enabled", sub == "on")
        if sub == "on":
            return (
                f"Watch: ON ({len(cfg.sources)} source(s))\n"
                "New posts will be queued automatically after initial cursor sync."
            )
        return "Watch: OFF"
    if cmd == "/mode":
        require(
            len(args) == 1 and args[0] in ("auto", "preview"),
            "Use /mode auto|preview",
        )
        store.set("mode", args[0])
        cfg.mode = args[0]
        return command(store, cfg, "/settings", actor_id=actor_id)
    if cmd == "/caption":
        require(
            len(args) == 1 and args[0] in ("replace", "link", "keep"),
            "Use /caption replace|link|keep",
        )
        store.set("caption_mode", args[0])
        cfg.caption_mode = args[0]
        return command(store, cfg, "/settings", actor_id=actor_id)
    if cmd == "/watermark":
        wm = normalize_config(store.get("watermark"))
        if not args or args == ["status"]:
            state = f"ON ({wm['text']}, {wm['position']})" if wm["enabled"] else f"OFF ({wm['text']}, {wm['position']})"
            return (
                f"Watermark: {state}\n"
                f"Positions: {', '.join(POSITIONS)}\n"
                "Use /watermark @FreeDish1 • /watermark pos bottom-right • /watermark on|off"
            )
        sub = args[0].lower()
        if sub == "off":
            wm["enabled"] = False
            store.set("watermark", wm)
            return "Watermark: OFF"
        if sub == "on":
            wm["enabled"] = True
            store.set("watermark", wm)
            return f"Watermark: ON ({wm['text']}, {wm['position']})"
        if sub == "pos":
            require(
                len(args) == 2 and args[1].lower() in POSITIONS,
                f"Use /watermark pos {'|'.join(POSITIONS)}",
            )
            wm["position"] = args[1].lower()
            store.set("watermark", wm)
            return f"Watermark position: {wm['position']} ({'ON' if wm['enabled'] else 'OFF'})"
        new_text = " ".join(args).strip()
        require(1 <= len(new_text) <= 40, "Watermark text must be 1–40 characters")
        wm.update(enabled=True, text=new_text)
        store.set("watermark", wm)
        return f"Watermark: ON ({wm['text']}, {wm['position']})"
    if cmd == "/admin":
        admins = get_admins(store)
        if not args or args == ["list"]:
            listing = "\n".join(str(uid) for uid in admins) or "No extra admins"
            return (
                f"Owner: {cfg.owner}\nAdmins ({len(admins)}):\n{listing}\n"
                "/admin add USER_ID\n/admin remove USER_ID\n/admin clear"
            )
        if args == ["clear"]:
            store.set("admins", [])
            return "All authorized admins removed."
        require(
            len(args) == 2
            and args[0] in ("add", "remove")
            and re.fullmatch(r"[1-9][0-9]{0,14}", args[1]),
            "Use /admin add|remove USER_ID, /admin list, or /admin clear",
        )
        uid = int(args[1])
        require(uid != cfg.owner, "owner is already authorized")
        if args[0] == "add":
            require(uid not in admins, "user is already an admin")
            admins.append(uid)
            store.set("admins", sorted(admins))
            return f"Authorized admin added: {uid}"
        require(uid in admins, "unknown admin")
        admins.remove(uid)
        store.set("admins", sorted(admins))
        return f"Admin removed: {uid}"
    if cmd == "/settings":
        mode = store.get("mode", getattr(cfg, "mode", "auto"))
        caption_mode = store.get("caption_mode", getattr(cfg, "caption_mode", "replace"))
        wm = normalize_config(store.get("watermark"))
        wm_label = f"ON ({wm['text']}, {wm['position']})" if wm["enabled"] else "OFF"
        watch_label = "ON" if store.get("watch_enabled") else "OFF"
        sched = normalize_schedule(store.get("schedule"))
        if sched["enabled"]:
            sched_parts = [format_duration(sched["interval_minutes"])]
            if sched["quiet_start"]:
                sched_parts.append(f"quiet {sched['quiet_start']}–{sched['quiet_end']} IST")
            if sched["dests"]:
                sched_parts.append(f"+{len(sched['dests'])} extra ch")
            sched_label = f"ON ({', '.join(sched_parts)})"
        else:
            sched_label = "OFF"
        return (
            f"Build: {BUILD_VERSION}\n"
            f"Sources: {', '.join(map(str, sorted(cfg.sources))) or 'not set'}\n"
            f"Destination: {cfg.dest or 'not set'}\n"
            f"Mode: {mode} • Caption: {caption_mode} • Position: {cfg.position}\n"
            f"Watermark: {wm_label} • Watch: {watch_label}\n"
            f"Schedule: {sched_label}\n"
            f"Routes: {len(get_bot_dests(store))} bot • {len(get_source_routes(store))} source\n"
            f"Admins: {len(get_admins(store))}\n"
            + command(store, cfg, "/filebot list")
            + "\n/source add|remove -100CHANNEL_ID (or just send a post link)"
            "\n/destination set -100CHANNEL_ID"
            "\n/filebot add botusername -100DB_ID [-100DEST_ID]"
            "\n/watermark @FreeDish1 | pos bottom-right | on|off"
            "\n/watch on|off|status"
            "\n/schedule every 30m | quiet 00:00 06:00 | dest add -100ID"
            "\n/set_forward_config -100SOURCE -100DEST1 -100DEST2 ..."
            "\n/route bot @bot -100DEST... | source -100SRC @bot"
            "\n/admin add|remove USER_ID"
            "\n/backup • /restore (reply to .json)"
        )
    if cmd == "/source":
        require(
            len(args) == 2 and args[0] in ("add", "remove"),
            "Use /source add|remove -100CHANNEL_ID",
        )
        try:
            channel = int(args[1])
        except ValueError:
            raise Invalid("invalid channel ID")
        sources = set(cfg.sources)
        if args[0] == "add":
            sources.add(channel)
        else:
            require(channel in sources, "unknown source")
            sources.remove(channel)
        set_routes(store, cfg, sources=sorted(sources))
        return command(store, cfg, "/settings")
    if cmd == "/destination":
        require(
            len(args) == 2 and args[0] == "set", "Use /destination set -100CHANNEL_ID"
        )
        try:
            channel = int(args[1])
        except ValueError:
            raise Invalid("invalid channel ID")
        set_routes(store, cfg, dest=channel)
        return command(store, cfg, "/settings")
    if cmd == "/position":
        require(
            len(args) == 1 and args[0] in ("before", "after"),
            "Use /position before|after",
        )
        set_routes(store, cfg, position=args[0])
        return command(store, cfg, "/settings")
    if cmd == "/update":
        current = store.get("update", {})
        if args == ["status"]:
            if current.get("state") in ("requested", "check", "running", "replacing"):
                return "Update: " + current["state"]
            return "Update: " + (
                current.get("message") or current.get("state") or "idle"
            )
        if args == ["check"]:
            require(
                current.get("state") not in ("requested", "check", "running", "replacing"),
                "Update already running",
            )
            store.set(
                "update",
                {
                    "state": "check",
                    "id": uuid.uuid4().hex,
                },
            )
            return "Checking GitHub for new updates..."
        if args == ["cancel"]:
            store.cancel_requested_update()
            return "Waiting update cancelled"
        require(not args, "Use /update, /update check, /update status or /update cancel")
        require(
            current.get("state") not in ("requested", "check", "running", "replacing"),
            "Update already running",
        )
        store.set(
            "update",
            {
                "state": "requested",
                "id": uuid.uuid4().hex,
                "previous_paused": bool(store.get("paused")),
            },
        )
        return "Update requested. Pulling latest code from GitHub and restarting..."
    if cmd == "/filebot":
        bots = store.get("bots", {})
        selected = store.get("selected")
        if args == ["list"]:
            return (
                "\n".join(
                    f"{'*' if selected == b else ''}@{b} {db}"
                    for b, (_, db) in bots.items()
                )
                or "No bots"
            )
        if args == ["off"]:
            store.set("selected", None)
            return "New submissions disabled"
        action = args[0].lower() if args else ""
        require(
            len(args) >= 2 and (args[1].startswith("@") or action in ("add", "use", "remove")),
            "expected action @BotUsername",
        )
        name = args[1].lstrip("@").lower()
        if action == "add" and len(args) in (3, 4):
            dest_override = None
            if len(args) == 4:
                try:
                    dest_override = int(args[3])
                except ValueError:
                    raise Invalid("invalid destination channel ID")
            binding = cfg.bindings.get(name)
            if resolved_bot is not None:
                require(
                    re.fullmatch(r"[a-z0-9_]{2,29}bot", name), "invalid bot username"
                )
                try:
                    proposed = [int(resolved_bot), int(args[2])]
                except ValueError:
                    raise Invalid("invalid channel ID")
                require(
                    not binding or binding == proposed,
                    f"existing bot/database binding cannot be changed — run /filebot remove @{name} first",
                )
                new_bindings = dict(cfg.bindings)
                new_bindings[name] = proposed
                route_updates = {"bindings": new_bindings}
                if dest_override is not None:
                    route_updates["dest"] = dest_override
                set_routes(store, cfg, **route_updates)
                binding = proposed
            elif dest_override is not None:
                set_routes(store, cfg, dest=dest_override)
            require(
                binding and str(binding[1]) == args[2], "check bot/database pairing"
            )
            bots[name] = binding
            store.set("bots", bots)
            if dest_override is not None:
                store.set("selected", name)
                return (
                    command(store, cfg, "/filebot list")
                    + f"\nDestination: {cfg.dest}"
                )
        elif name in bots and action == "use":
            store.set("selected", name)
        elif action == "remove" and (name in bots or name in cfg.bindings):
            bots.pop(name, None)
            store.set("bots", bots)
            if name == selected:
                store.set("selected", None)
            bot_dests = get_bot_dests(store)
            if name in bot_dests:
                bot_dests.pop(name, None)
                store.set("bot_dests", bot_dests)
            src_routes = get_source_routes(store)
            new_src_routes = {k: v for k, v in src_routes.items() if v != name}
            if len(new_src_routes) != len(src_routes):
                store.set("source_routes", new_src_routes)
            if name in cfg.bindings:
                new_bindings = dict(cfg.bindings)
                del new_bindings[name]
                set_routes(store, cfg, bindings=new_bindings)
        else:
            raise Invalid("unknown command or bot")
        return command(store, cfg, "/filebot list")
    if cmd == "/batch":
        require(
            len(args) == 2,
            "Use /batch https://t.me/c/1234567890/10 https://t.me/c/1234567890/50",
        )
        return store.enqueue(expand_batch_links(args[0], args[1]), cfg, max_links=500)
    if cmd not in ("/queue", "/preview", "/confirm"):
        return store.enqueue([cmd, *args], cfg)
    jobs = store.find(*ACTIVE)
    if cmd in ("/preview", "/confirm"):
        require(jobs and jobs[0]["status"] == "Link generated", "no pending preview")
        j = jobs[0]
        if cmd == "/confirm":
            require(args == [str(j["id"])], "wrong preview ID")
            j["approved"] = True
        store.save(j, "Queued")
        return summary(j)
    if not args or args == ["done"]:
        states = (
            ("Published", "Cancelled", "Failed", "Uncertain")
            if args
            else (*ACTIVE, "Failed", "Uncertain")
        )
        rows = store.find(*states)
        return (
            ("Paused" if store.get("paused") else "Running")
            + f" ({len(rows)})\n"
            + "\n".join(summary(j) for j in (rows[-50:] if args else rows[:50]))
        )
    if args in (["pause"], ["resume"]):
        store.set("paused", args == ["pause"])
        store.set("paused_reason", None)
        return "Paused after current operation" if store.get("paused") else "Running"
    if args in (["retryfailed"], ["retry-failed"]):
        count = store.retry_failed()
        require(count > 0, "no failed jobs")
        return f"Re-queued {count} failed job(s)."
    if args in (["cancel"], ["discard"]):
        waiting = [j for j in jobs if j["status"] in ("Queued", "Link generated")]
        require(waiting, "no waiting job")
        targets = waiting[:1] if args == ["cancel"] else waiting
        cancelled_ids = {j["id"] for j in targets}
        for j in targets:
            store.save(j, "Cancelled")
        pr = store.get("paused_reason")
        if isinstance(pr, dict) and pr.get("job_id") in cancelled_ids:
            store.set("paused_reason", None)
        return f"Cancelled {len(targets)} waiting job(s)"
    if args[0] == "resolve" and len(args) >= 2 and args[1].isdigit():
        j = store.job(int(args[1]))
        require(j["status"] in ("Failed", "Uncertain"), "job not recoverable")
        if j["status"] == "Uncertain":
            if args[2:] == ["cancel"]:
                store.save(j, "Cancelled", "owner closed after inspection")
                return summary(j)
            if args[2:] != ["retry"]:
                return (
                    summary(j)
                    + "\nInspect DB and destination. If the DB upload is present, use "
                    f"/queue resolve {j['id']} upload DB_MESSAGE_ID [DB_MESSAGE_ID ...]."
                    "\nAppend retry only if not sent, or cancel to close."
                )
        j["approved"] = False
        store.save(j, "Queued")
        return summary(j)
    raise Invalid("unknown queue command")


def prepare_bot_session(data_dir, api_id, bot_token, session_name="automation"):
    """Keep bot auth key on disk inside data_dir; clear stale session if API_ID or BOT_TOKEN changes."""
    fp = hashlib.sha256(f"{api_id}:{bot_token}".encode()).hexdigest()
    fp_path = data_dir / f"{session_name}.fingerprint"
    old_fp = fp_path.read_text().strip() if fp_path.exists() else None
    if old_fp and old_fp != fp:
        for stale in data_dir.glob(f"{session_name}.session*"):
            try:
                stale.unlink()
            except FileNotFoundError:
                pass
    fp_path.write_text(fp)
    try:
        fp_path.chmod(0o600)
    except OSError:
        pass
    session_file = data_dir / f"{session_name}.session"
    if session_file.exists():
        try:
            session_file.chmod(0o600)
        except OSError:
            pass


async def main():
    cfg = settings()
    path = Path(os.getenv("DATA_DIR", "data"))
    path.mkdir(exist_ok=True)
    lock = (path / "worker.lock").open("a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    store = Store(path / "queue.sqlite")
    load_routes(store, cfg)
    store.set("mode", "auto")
    cfg.mode = "auto"
    store.set("caption_mode", "replace")
    cfg.caption_mode = "replace"
    if store.get("watermark") is None:
        store.set(
            "watermark",
            {"enabled": True, "text": DEFAULT_TEXT, "position": DEFAULT_POSITION},
        )
    if store.get("watch_enabled") is None:
        store.set("watch_enabled", True)
    for pending_job in store.find("Link generated"):
        pending_job["approved"] = True
        store.save(pending_job, "Queued")
    api_id = int(os.environ["API_ID"])
    bot_token = os.environ["BOT_TOKEN"]
    prepare_bot_session(path, api_id, bot_token)
    client = Client(
        "automation",
        api_id=api_id,
        api_hash=os.environ["API_HASH"],
        bot_token=bot_token,
        workdir=str(path),
        in_memory=False,
        workers=1,
        parse_mode=enums.ParseMode.DISABLED,
        sleep_threshold=0,
    )
    session_directory = path / "user-session"
    session_directory.mkdir(mode=0o700, exist_ok=True)
    session_directory.chmod(0o700)
    clear_interrupted_downloads(session_directory)
    user_session = UserSession(
        session_directory, int(os.environ["API_ID"]), os.environ["API_HASH"]
    )
    worker = Worker(client, store, cfg, user_session, check_cache_ttl=60)
    operation_lock = asyncio.Lock()
    qr_task = None

    banner_file_ids = {}

    async def _send_html_text(target, chunk, reply_markup, parse_mode):
        kwargs = {"disable_web_page_preview": True, "reply_markup": reply_markup}
        if parse_mode is not None:
            kwargs["parse_mode"] = parse_mode
        try:
            return await client.send_message(target, chunk, **kwargs)
        except errors.FloodWait as e:
            await asyncio.sleep(e.value)
            return await client.send_message(target, chunk, **kwargs)

    async def notify(text, reply_markup=None, chat_id=None, banner=None):
        text = text or "(empty)"
        target = cfg.owner if chat_id is None else chat_id
        markup = reply_markup
        banner_path = ASSETS_DIR / f"{banner}.jpg" if banner in BANNER_TITLES else None
        if (
            banner_path
            and banner_path.is_file()
            and len(text) <= 850
            and hasattr(client, "send_photo")
        ):
            caption_html = format_ui_html(text, banner)
            if len(caption_html) <= 1020:
                cached_id = banner_file_ids.get(banner)
                try:
                    if cached_id:
                        try:
                            sent = await client.send_photo(
                                target,
                                cached_id,
                                caption=caption_html,
                                parse_mode=enums.ParseMode.HTML,
                                reply_markup=markup,
                            )
                        except errors.FloodWait as e:
                            await asyncio.sleep(e.value)
                            sent = await client.send_photo(
                                target,
                                cached_id,
                                caption=caption_html,
                                parse_mode=enums.ParseMode.HTML,
                                reply_markup=markup,
                            )
                    else:
                        with open(banner_path, "rb") as photo_file:
                            try:
                                sent = await client.send_photo(
                                    target,
                                    photo_file,
                                    caption=caption_html,
                                    parse_mode=enums.ParseMode.HTML,
                                    reply_markup=markup,
                                )
                            except errors.FloodWait as e:
                                await asyncio.sleep(e.value)
                                photo_file.seek(0)
                                sent = await client.send_photo(
                                    target,
                                    photo_file,
                                    caption=caption_html,
                                    parse_mode=enums.ParseMode.HTML,
                                    reply_markup=markup,
                                )
                except Exception:  # noqa: BLE001 - fall back to text if photo fails
                    sent = None
                if sent is not None:
                    if getattr(sent, "photo", None) and getattr(sent.photo, "file_id", None):
                        banner_file_ids[banner] = sent.photo.file_id
                    return

        chunks = [text[offset : offset + 3500] for offset in range(0, len(text), 3500)]
        for index, chunk in enumerate(chunks):
            chunk_markup = markup if index == len(chunks) - 1 else None
            styled = format_ui_html(chunk, banner if index == 0 else None)
            try:
                await _send_html_text(
                    target, styled, chunk_markup, enums.ParseMode.HTML
                )
            except TypeError:
                await _send_html_text(target, chunk, chunk_markup, None)
            except errors.BadRequest:
                await _send_html_text(target, chunk, chunk_markup, None)

    async def edit_panel(query, text, reply_markup=None, banner=None):
        text = (text or "(empty)")[:4000]
        styled = format_ui_html(text, banner)
        is_photo = bool(getattr(query.message, "photo", None))
        banner_path = ASSETS_DIR / f"{banner}.jpg" if banner in BANNER_TITLES else None
        if is_photo and len(styled) <= 1020:
            if banner_path and banner_path.is_file() and hasattr(query.message, "edit_media"):
                cached_id = banner_file_ids.get(banner)
                try:
                    if cached_id:
                        updated = await query.message.edit_media(
                            types.InputMediaPhoto(
                                media=cached_id,
                                caption=styled,
                                parse_mode=enums.ParseMode.HTML,
                            ),
                            reply_markup=reply_markup,
                        )
                    else:
                        with open(banner_path, "rb") as photo_file:
                            updated = await query.message.edit_media(
                                types.InputMediaPhoto(
                                    media=photo_file,
                                    caption=styled,
                                    parse_mode=enums.ParseMode.HTML,
                                ),
                                reply_markup=reply_markup,
                            )
                    if (
                        updated
                        and getattr(updated, "photo", None)
                        and getattr(updated.photo, "file_id", None)
                    ):
                        banner_file_ids[banner] = updated.photo.file_id
                    return
                except errors.MessageNotModified:
                    return
                except errors.FloodWait as e:
                    await asyncio.sleep(e.value)
                    return
                except Exception:  # noqa: BLE001 - fall back to edit_caption
                    pass
            if hasattr(query.message, "edit_caption"):
                try:
                    await query.message.edit_caption(
                        styled,
                        parse_mode=enums.ParseMode.HTML,
                        reply_markup=reply_markup,
                    )
                    return
                except errors.MessageNotModified:
                    return
                except errors.FloodWait as e:
                    await asyncio.sleep(e.value)
                    await query.message.edit_caption(
                        styled,
                        parse_mode=enums.ParseMode.HTML,
                        reply_markup=reply_markup,
                    )
                    return
                except Exception:  # noqa: BLE001 - fall back to edit_text
                    pass
        try:
            await query.message.edit_text(
                styled,
                parse_mode=enums.ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=reply_markup,
            )
        except errors.MessageNotModified:
            pass
        except TypeError:
            await query.message.edit_text(
                text,
                disable_web_page_preview=True,
                reply_markup=reply_markup,
            )
        except errors.BadRequest:
            try:
                await query.message.edit_text(
                    text,
                    disable_web_page_preview=True,
                    reply_markup=reply_markup,
                )
            except errors.MessageNotModified:
                pass
        except errors.FloodWait as e:
            await asyncio.sleep(e.value)
            await query.message.edit_text(
                styled,
                parse_mode=enums.ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=reply_markup,
            )

    async def _authorized(_, __, update):
        return bool(update.from_user) and is_authorized(
            store, cfg, update.from_user.id
        )

    authorized_filter = filters.create(_authorized)

    async def qr_login():
        qr_message = None
        try:
            while True:
                async with operation_lock:
                    if user_session.stage != "qr":
                        return
                    result = await user_session.qr_exchange()
                    if qr_message:
                        try:
                            await qr_message.delete()
                        except Exception:
                            pass
                        qr_message = None
                    if isinstance(result, str):
                        await notify(result)
                        return
                    qr_message = await client.send_photo(
                        cfg.owner,
                        login_qr_image(result.token),
                        caption=(
                            "On a device already signed in to your account, open Telegram "
                            "Settings > Devices > Link Desktop Device and scan this QR. "
                            "Only scan it yourself; it grants account access. "
                            "This code refreshes automatically. /login cancel stops login."
                        ),
                    )
                    expires = result.expires
                await user_session.wait_for_qr_update(expires)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - do not leak login tokens
            async with operation_lock:
                await user_session.close()
            try:
                detail = str(exc) if isinstance(exc, Invalid) else type(exc).__name__
                await notify("QR login failed: " + detail)
            except Exception:
                pass
        finally:
            if qr_message:
                try:
                    await qr_message.delete()
                except Exception:
                    pass

    async def send_config_backup(chat_id):
        payload = export_backup(store, cfg, build_version=BUILD_VERSION)
        raw = serialize_backup(payload)
        stamp = datetime.now(IST).strftime("%Y%m%d-%H%M%S")
        filename = f"corning-backup-{stamp}.json"
        summary_text = format_backup_summary(payload["data"], prefix="Backup")
        caption_text = (
            f"{summary_text}\n\n"
            "No tokens, API keys, or user session included.\n"
            "Reply to this file with /restore to reload on any VPS."
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / filename
            path.write_bytes(raw)
            await client.send_document(
                chat_id,
                str(path),
                caption=caption_text[:1024],
                file_name=filename,
            )

    @client.on_message(
        filters.private
        & authorized_filter
        & (filters.text | filters.document)
        & filters.incoming
    )
    async def handle(_, m):
        nonlocal qr_task
        actor = m.from_user.id
        is_owner = actor == cfg.owner
        response_markup = None
        try:
            async with operation_lock:
                resolved_bot = None
                auto_added = []
                in_owner_login = is_owner and bool(user_session.stage)
                msg_text = m.text if m.text is not None else (m.caption or "")
                # Ignore plain document uploads that are not /restore commands (unless in login flow).
                if m.text is None and not in_owner_login:
                    doc_cmd = msg_text.strip().split()[0].lower().split("@", 1)[0] if msg_text.strip() else ""
                    if doc_cmd != "/restore":
                        return
                effective_text = (
                    msg_text
                    if in_owner_login
                    else BUTTON_COMMANDS.get(msg_text.strip(), msg_text)
                )
                parts = effective_text.split()
                if parts:
                    parts[0] = parts[0].lower().split("@", 1)[0]
                if parts and parts[0] in ("/login", "/logout") and not is_owner:
                    raise Invalid("owner only")
                if is_owner and parts == ["/login", "cancel"]:
                    if user_session.stage:
                        if qr_task and not qr_task.done():
                            qr_task.cancel()
                        await user_session.close()
                        response = "Login cancelled."
                    else:
                        response = "No login in progress."
                elif is_owner and user_session.stage == "qr":
                    response = "Scan the QR code or send /login cancel."
                elif is_owner and user_session.stage:
                    try:
                        deleted = await m.delete()
                        require(deleted, "Login message was not deleted")
                    except Exception:  # noqa: BLE001 - fail closed if a credential cannot be deleted
                        await user_session.close()
                        raise Invalid(
                            "Could not delete the login message; login cancelled. Delete it manually."
                        )
                    if m.text is None:
                        raise Invalid("Send login reply as text or /login cancel.")
                    response = await user_session.reply(m.text)
                elif is_owner and parts == ["/login"]:
                    response = await user_session.begin()
                elif is_owner and parts == ["/login", "qr"]:
                    response = await user_session.begin_qr()
                    if user_session.stage == "qr":
                        qr_task = asyncio.create_task(qr_login())
                elif is_owner and parts == ["/logout"]:
                    response = await user_session.logout()
                else:
                    response = None
                if response is not None:
                    await notify(response, chat_id=actor)
                    return

                cmd_head = parts[0].lower().split("@", 1)[0] if parts else ""
                sub_head = parts[1].lower() if len(parts) > 1 else ""

                if cmd_head == "/backup":
                    require(is_owner, "owner only")
                    await send_config_backup(actor)
                    return

                if cmd_head == "/restore":
                    require(is_owner, "owner only")
                    reply_msg = getattr(m, "reply_to_message", None)
                    doc = getattr(m, "document", None) or (
                        getattr(reply_msg, "document", None) if reply_msg else None
                    )
                    target_msg = m if getattr(m, "document", None) else reply_msg
                    require(
                        doc is not None,
                        "Reply to a .json backup file with /restore (or upload it with caption /restore).",
                    )
                    doc_name = str(getattr(doc, "file_name", "") or "")
                    doc_mime = str(getattr(doc, "mime_type", "") or "").lower()
                    require(
                        doc_name.lower().endswith(".json") or doc_mime == "application/json",
                        "Backup file must be a .json file.",
                    )
                    doc_size = int(getattr(doc, "file_size", 0) or 0)
                    require(
                        doc_size <= MAX_BACKUP_BYTES,
                        "Backup file exceeds 256 KB limit.",
                    )
                    with tempfile.TemporaryDirectory() as tmpdir:
                        dl_path = Path(tmpdir) / "restore.json"
                        saved = await client.download_media(target_msg, file_name=str(dl_path))
                        require(saved, "Failed to download backup file.")
                        actual_path = Path(saved)
                        require(
                            actual_path.stat().st_size <= MAX_BACKUP_BYTES,
                            "Backup file exceeds 256 KB limit.",
                        )
                        raw_bytes = actual_path.read_bytes()
                    validated = parse_backup_bytes(
                        raw_bytes,
                        owner_id=cfg.owner,
                        validate_routes_fn=validate_routes,
                    )
                    summary_msg = apply_backup(
                        store, cfg, validated, load_routes_fn=load_routes
                    )
                    if not (user_session.client and user_session.client.is_initialized):
                        summary_msg += "\n\nNote: User session is offline — run /login or /login qr to reconnect."
                    await notify(
                        summary_msg,
                        reply_markup=settings_keyboard(is_owner=True),
                        chat_id=actor,
                        banner="admin",
                    )
                    return

                pending_picks = dict(store.get("pending_bot_pick") or {})
                actor_key = str(actor)
                pending = pending_picks.get(actor_key)
                if pending and time.time() - float(pending.get("created_at", 0)) > 600:
                    pending_picks.pop(actor_key, None)
                    store.set("pending_bot_pick", pending_picks)
                    pending = None

                if pending and (not effective_text.strip().startswith("/") or cmd_head == "/cancel"):
                    if cmd_head == "/cancel":
                        pending_picks.pop(actor_key, None)
                        store.set("pending_bot_pick", pending_picks)
                        await notify("Cancelled bot selection.", chat_id=actor)
                        return
                    bots_list = sorted(store.get("bots", {}))
                    choice_raw = effective_text.strip()
                    picked_bot = None
                    if choice_raw.isdigit():
                        idx = int(choice_raw) - 1
                        if 0 <= idx < len(bots_list):
                            picked_bot = bots_list[idx]
                    else:
                        candidate = choice_raw.lstrip("@").lower()
                        if candidate in bots_list:
                            picked_bot = candidate
                    if picked_bot:
                        links_to_queue = pending["links"]
                        is_batch_pick = bool(pending.get("is_batch"))
                        sources_in_links = source_ids_from_links(links_to_queue)
                        if sources_in_links:
                            reserved = {*(db for _, db in cfg.bindings.values())}
                            new_sources = [s for s in sources_in_links if s not in cfg.sources]
                            for src in new_sources:
                                require(
                                    src not in reserved,
                                    "source channel conflicts with database channel",
                                )
                                await worker.check_source(src)
                            if new_sources:
                                set_routes(
                                    store,
                                    cfg,
                                    sources=sorted(cfg.sources | set(new_sources)),
                                )
                                auto_added = new_sources
                        pending_picks.pop(actor_key, None)
                        store.set("pending_bot_pick", pending_picks)
                        queued = store.enqueue(
                            links_to_queue,
                            cfg,
                            max_links=500 if is_batch_pick else 50,
                            bot_override=picked_bot,
                        )
                        p_dests = get_bot_dests(store).get(picked_bot) or (
                            [cfg.dest] if cfg.dest is not None else []
                        )
                        msg = f"Bot: @{picked_bot} → {', '.join(map(str, p_dests))}\n{queued}"
                        if auto_added:
                            msg += "\nAuto-added source(s): " + ", ".join(map(str, auto_added))
                        await notify(msg, chat_id=actor, banner="queue")
                        return
                    raise Invalid(
                        "Invalid choice. Reply with bot number (1, 2, ...), @botname, or /cancel."
                    )

                auto_links = (
                    parts[1:]
                    if cmd_head == "/batch" and len(parts) == 3
                    else parts
                    if parts and not parts[0].startswith("/") and 1 <= len(parts) <= 50
                    else None
                )
                bots_map = store.get("bots", {})
                has_any_dest = cfg.dest is not None or bool(get_bot_dests(store))
                if auto_links and has_any_dest and bots_map:
                    sources_in_links = source_ids_from_links(auto_links)
                    if sources_in_links:
                        reserved = {*(db for _, db in cfg.bindings.values())}
                        if len(bots_map) < 2 and cfg.dest is not None:
                            reserved.add(cfg.dest)
                        new_sources = [s for s in sources_in_links if s not in cfg.sources]
                        for src in new_sources:
                            require(
                                src not in reserved,
                                "source channel conflicts with destination or database channel",
                            )
                            await worker.check_source(src)
                        if new_sources:
                            set_routes(
                                store,
                                cfg,
                                sources=sorted(cfg.sources | set(new_sources)),
                            )
                            auto_added = new_sources
                    if len(bots_map) >= 2:
                        if cmd_head == "/batch":
                            links_to_queue = expand_batch_links(parts[1], parts[2])
                            is_batch_pick = True
                        else:
                            if not all(LINK.fullmatch(tok) for tok in auto_links):
                                links_to_queue = None
                            else:
                                links_to_queue = list(auto_links)
                                is_batch_pick = False
                        if links_to_queue:
                            pick_id = uuid.uuid4().hex[:10]
                            pending_picks[actor_key] = {
                                "id": pick_id,
                                "links": links_to_queue,
                                "is_batch": is_batch_pick,
                                "created_at": time.time(),
                            }
                            store.set("pending_bot_pick", pending_picks)
                            prompt_text = format_bot_pick_prompt(store, cfg, links_to_queue)
                            if auto_added:
                                prompt_text += "\nAuto-added source(s): " + ", ".join(
                                    map(str, auto_added)
                                )
                            await notify(
                                prompt_text,
                                reply_markup=bot_pick_keyboard(pick_id, sorted(bots_map)),
                                chat_id=actor,
                                banner="queue",
                            )
                            return

                if cmd_head == "/filebot" and sub_head == "add" and len(parts) in (4, 5):
                    bot = await client.get_users(parts[2].lstrip("@"))
                    require(
                        bot.is_bot
                        and (bot.username or "").lower()
                        == parts[2].lstrip("@").lower(),
                        "bot identity mismatch",
                    )
                    try:
                        channel = int(parts[3])
                    except ValueError:
                        raise Invalid("invalid channel ID")
                    await worker.admin(channel, "me")
                    await worker.admin(channel, bot.id)
                    if len(parts) == 5:
                        try:
                            dest_channel = int(parts[4])
                        except ValueError:
                            raise Invalid("invalid destination channel ID")
                        dest_chat = await client.get_chat(dest_channel)
                        require(
                            dest_chat.type == enums.ChatType.CHANNEL
                            and dest_chat.id == dest_channel,
                            "expected destination channel",
                        )
                        await worker.admin(dest_channel, "me")
                    resolved_bot = bot.id
                if (len(parts) == 3 and [cmd_head, sub_head] == ["/source", "add"]) or (
                    len(parts) == 3 and [cmd_head, sub_head] == ["/destination", "set"]
                ):
                    try:
                        channel = int(parts[2])
                    except ValueError:
                        raise Invalid("invalid channel ID")
                    if cmd_head == "/source":
                        await worker.check_source(channel)
                    else:
                        chat = await client.get_chat(channel)
                        require(
                            chat.type == enums.ChatType.CHANNEL and chat.id == channel,
                            "expected channel",
                        )
                        await worker.admin(channel, "me")
                if len(parts) >= 4 and [cmd_head, sub_head] == ["/schedule", "dest"] and parts[2].lower() == "add":
                    extra_tokens = []
                    for tok in parts[3:]:
                        extra_tokens.extend(t.strip() for t in tok.split(",") if t.strip())
                    for tok in extra_tokens:
                        try:
                            extra_ch = int(tok)
                        except ValueError:
                            raise Invalid("invalid channel ID")
                        extra_chat = await client.get_chat(extra_ch)
                        require(
                            extra_chat.type == enums.ChatType.CHANNEL and extra_chat.id == extra_ch,
                            "expected channel",
                        )
                        await worker.admin(extra_ch, "me")
                if cmd_head == "/set_forward_config" and len(parts) >= 2:
                    raw_fc = []
                    for tok in parts[1:]:
                        raw_fc.extend(t.strip() for t in tok.split(",") if t.strip())
                    prefix_bot = [raw_fc.pop(0)] if raw_fc and raw_fc[0].startswith("@") else []
                    require(
                        len(raw_fc) >= 2,
                        "Use /set_forward_config -100SOURCE -100DEST1 [-100DEST2 ...]",
                    )
                    src_tok, dest_fc_tokens = raw_fc[0], raw_fc[1:]
                    try:
                        fc_src_id = int(src_tok)
                    except ValueError:
                        raise Invalid(f"invalid source channel ID: {src_tok}")
                    require(fc_src_id < -(10**12), "source channel ID must start with -100")
                    await worker.check_source(fc_src_id)
                    ok_tokens = []
                    skipped_notes = []
                    for tok in dest_fc_tokens:
                        try:
                            fc_id = int(tok)
                        except ValueError:
                            skipped_notes.append(f"{tok} (invalid ID)")
                            continue
                        if fc_id >= -(10**12):
                            skipped_notes.append(f"{tok} (must start with -100)")
                            continue
                        try:
                            fc_chat = await client.get_chat(fc_id)
                            require(
                                fc_chat.type == enums.ChatType.CHANNEL and fc_chat.id == fc_id,
                                "not a channel",
                            )
                            await worker.admin(fc_id, "me")
                            ok_tokens.append(str(fc_id))
                        except Exception as exc:  # noqa: BLE001 - report per-channel skip cleanly
                            detail = str(exc) if isinstance(exc, Invalid) else type(exc).__name__
                            skipped_notes.append(f"{fc_id} ({detail})")
                    require(
                        ok_tokens,
                        "No valid destination channels found: " + (", ".join(skipped_notes) or "none"),
                    )
                    effective_text = " ".join(["/set_forward_config", *prefix_bot, str(fc_src_id), *ok_tokens])
                    if skipped_notes:
                        auto_added_skip_note = "Skipped (admin/ID issue): " + ", ".join(skipped_notes)
                    else:
                        auto_added_skip_note = ""
                else:
                    auto_added_skip_note = ""
                if cmd_head == "/route" and sub_head == "bot" and len(parts) >= 4:
                    mode_tok = parts[3].lower()
                    ch_tokens = (
                        [parts[4]]
                        if mode_tok == "add" and len(parts) == 5
                        else parts[3:]
                        if mode_tok not in ("add", "remove", "clear")
                        else []
                    )
                    for raw_cid in ch_tokens:
                        try:
                            r_cid = int(raw_cid)
                        except ValueError:
                            raise Invalid("invalid channel ID")
                        r_chat = await client.get_chat(r_cid)
                        require(
                            r_chat.type == enums.ChatType.CHANNEL and r_chat.id == r_cid,
                            "expected channel",
                        )
                        await worker.admin(r_cid, "me")
                if cmd_head == "/route" and sub_head == "source" and len(parts) == 4 and parts[2].lower() != "remove":
                    try:
                        s_cid = int(parts[2])
                    except ValueError:
                        raise Invalid("invalid source channel ID")
                    await worker.check_source(s_cid)
                if len(parts) >= 4 and [cmd_head, sub_head] == ["/queue", "resolve"] and parts[3].lower() == "upload":
                    require(
                        5 <= len(parts) <= 14
                        and all(re.fullmatch(r"[1-9][0-9]{0,9}", p) for p in [parts[2], *parts[4:]]),
                        "Use /queue resolve JOB_ID upload DB_MESSAGE_ID [DB_MESSAGE_ID ...]",
                    )
                    ids = [int(p) for p in parts[4:]]
                    require(all(i < 2**31 for i in ids), "Invalid DB message ID")
                    response = await worker.recover_upload(store.job(int(parts[2])), ids)
                else:
                    response_markup = markup_for_command(
                        store, effective_text, is_owner=is_owner
                    )
                    response = command(
                        store, cfg, effective_text, resolved_bot, actor_id=actor
                    )
                    if auto_added:
                        response += "\nAuto-added source(s): " + ", ".join(
                            map(str, auto_added)
                        )
                    if auto_added_skip_note:
                        response += "\n" + auto_added_skip_note
                    if parts and parts[0] in ("/queue", "/update"):
                        response_markup = markup_for_command(
                            store, effective_text, is_owner=is_owner
                        )
        except Invalid as e:
            response = str(e)
            response_markup = None
        except Exception as e:  # noqa: BLE001 - report type only; never disclose credentials
            response = type(e).__name__
            response_markup = None
        try:
            reply_banner = (
                banner_for_command(effective_text)
                if response_markup is not None or (parts and parts[0].lower().split("@", 1)[0] in ("/start", "/settings", "/queue", "/batch", "/admin", "/login", "/logout", "/filebot", "/update", "/watermark", "/watch", "/schedule", "/route", "/set_forward_config", "/backup", "/restore"))
                else None
            )
            await notify(
                response,
                reply_markup=response_markup,
                chat_id=actor,
                banner=reply_banner,
            )
        except Exception as exc:  # noqa: BLE001 - avoid leaking exception details or tokens
            print("Reply failed:", type(exc).__name__, flush=True)

    @client.on_callback_query(authorized_filter)
    async def handle_callback(_, query):
        nonlocal qr_task
        data = query.data or ""
        actor = query.from_user.id
        is_owner = actor == cfg.owner
        try:
            if data == "ui:close":
                await query.answer()
                try:
                    await query.message.delete()
                except Exception:
                    pass
                return
            async with operation_lock:
                if data == "menu:home":
                    response = command(store, cfg, "/start", actor_id=actor)
                    await query.answer("Menu")
                    await edit_panel(
                        query, response, menu_keyboard(is_owner=is_owner), banner="home"
                    )
                elif data.startswith("pickbot:"):
                    seg = data.split(":", 2)
                    require(len(seg) == 3, "invalid bot choice")
                    _, pick_id, choice = seg
                    pending_picks = dict(store.get("pending_bot_pick") or {})
                    actor_key = str(actor)
                    pending = pending_picks.get(actor_key)
                    require(
                        pending and pending.get("id") == pick_id,
                        "Bot prompt expired; resend the link.",
                    )
                    if choice == "cancel":
                        pending_picks.pop(actor_key, None)
                        store.set("pending_bot_pick", pending_picks)
                        await query.answer("Cancelled")
                        await edit_panel(query, "Cancelled bot selection.", banner="queue")
                    else:
                        require(choice in store.get("bots", {}), "unknown bot")
                        pending_picks.pop(actor_key, None)
                        store.set("pending_bot_pick", pending_picks)
                        queued = store.enqueue(
                            pending["links"],
                            cfg,
                            max_links=500 if pending.get("is_batch") else 50,
                            bot_override=choice,
                        )
                        p_dests = get_bot_dests(store).get(choice) or (
                            [cfg.dest] if cfg.dest is not None else []
                        )
                        await query.answer(f"Queued for @{choice}")
                        await edit_panel(
                            query,
                            f"Bot: @{choice} → {', '.join(map(str, p_dests))}\n{queued}",
                            banner="queue",
                        )
                elif data == "batch:help":
                    await query.answer(
                        "Use /batch <first_link> <last_link> (max 500 posts)",
                        show_alert=True,
                    )
                elif data == "preview:show":
                    jobs = store.find(*ACTIVE)
                    if jobs and jobs[0]["status"] == "Link generated" and jobs[0].get("link"):
                        await query.answer("Preview")
                        await edit_panel(
                            query, summary(jobs[0]), preview_keyboard(jobs[0]), banner="queue"
                        )
                    else:
                        await query.answer("No pending preview", show_alert=True)
                elif data.startswith("confirm:") and data[8:].isdigit():
                    job_id = data[8:]
                    response = command(store, cfg, f"/confirm {job_id}", actor_id=actor)
                    await query.answer(f"Confirmed #{job_id}")
                    await edit_panel(query, response, banner="queue")
                elif data.startswith("cancel:") and data[7:].isdigit():
                    j = store.job(int(data[7:]))
                    require(
                        j["status"] in ("Queued", "Link generated"),
                        "job is not waiting",
                    )
                    store.save(j, "Cancelled", "cancelled via button")
                    await query.answer(f"Cancelled #{j['id']}")
                    await edit_panel(query, summary(j), banner="queue")
                elif data == "queue:refresh":
                    response = command(store, cfg, "/queue", actor_id=actor)
                    await query.answer("Refreshed")
                    await edit_panel(
                        query,
                        response,
                        queue_keyboard(bool(store.get("paused")), has_failed=bool(store.find("Failed"))),
                        banner="queue",
                    )
                elif data == "queue:done":
                    response = command(store, cfg, "/queue done", actor_id=actor)
                    await query.answer("Completed jobs")
                    await edit_panel(
                        query,
                        response,
                        queue_keyboard(bool(store.get("paused")), has_failed=bool(store.find("Failed"))),
                        banner="queue",
                    )
                elif data in ("queue:pause", "queue:resume"):
                    action = data.split(":", 1)[1]
                    command(store, cfg, f"/queue {action}", actor_id=actor)
                    response = command(store, cfg, "/queue", actor_id=actor)
                    await query.answer("Paused" if action == "pause" else "Running")
                    await edit_panel(
                        query,
                        response,
                        queue_keyboard(bool(store.get("paused")), has_failed=bool(store.find("Failed"))),
                        banner="queue",
                    )
                elif data == "queue:retryfailed":
                    msg = command(store, cfg, "/queue retryfailed", actor_id=actor)
                    response = msg + "\n\n" + command(store, cfg, "/queue", actor_id=actor)
                    await query.answer(msg)
                    await edit_panel(
                        query,
                        response,
                        queue_keyboard(bool(store.get("paused")), has_failed=bool(store.find("Failed"))),
                        banner="queue",
                    )
                elif data == "settings:refresh":
                    response = command(store, cfg, "/settings", actor_id=actor)
                    await query.answer("Refreshed")
                    await edit_panel(
                        query, response, settings_keyboard(is_owner=is_owner), banner="settings"
                    )
                elif data == "filebot:list":
                    response = command(store, cfg, "/filebot list", actor_id=actor)
                    await query.answer("Filebots")
                    await edit_panel(
                        query, response, settings_keyboard(is_owner=is_owner), banner="admin"
                    )
                elif data == "mode:toggle":
                    current = store.get("mode", getattr(cfg, "mode", "auto"))
                    next_mode = "preview" if current == "auto" else "auto"
                    response = command(store, cfg, f"/mode {next_mode}", actor_id=actor)
                    await query.answer(f"Mode: {next_mode}")
                    await edit_panel(
                        query, response, settings_keyboard(is_owner=is_owner), banner="settings"
                    )
                elif data == "caption:toggle":
                    order = ("replace", "link", "keep")
                    current = store.get("caption_mode", getattr(cfg, "caption_mode", "replace"))
                    next_cap = order[(order.index(current) + 1) % len(order)] if current in order else "replace"
                    response = command(store, cfg, f"/caption {next_cap}", actor_id=actor)
                    await query.answer(f"Caption: {next_cap}")
                    await edit_panel(
                        query, response, settings_keyboard(is_owner=is_owner), banner="settings"
                    )
                elif data == "position:toggle":
                    next_pos = "before" if cfg.position == "after" else "after"
                    response = command(store, cfg, f"/position {next_pos}", actor_id=actor)
                    await query.answer(f"Position: {next_pos}")
                    await edit_panel(
                        query, response, settings_keyboard(is_owner=is_owner), banner="settings"
                    )
                elif data == "admin:list":
                    response = command(store, cfg, "/admin list", actor_id=actor)
                    await query.answer("Admins")
                    await edit_panel(
                        query, response, settings_keyboard(is_owner=is_owner), banner="admin"
                    )
                elif data == "login:menu":
                    require(is_owner, "owner only")
                    active = bool(
                        user_session.client and user_session.client.is_initialized
                    )
                    status_text = "Active" if active else "Offline"
                    await query.answer("Login menu")
                    await edit_panel(
                        query,
                        f"User session: {status_text}\nChoose a login option or use /login, /login qr, /login cancel, /logout.",
                        login_keyboard(active),
                        banner="login",
                    )
                elif data == "login:phone":
                    require(is_owner, "owner only")
                    response = await user_session.begin()
                    await query.answer("Phone login")
                    await notify(response, chat_id=actor, banner="login")
                elif data == "login:qr":
                    require(is_owner, "owner only")
                    response = await user_session.begin_qr()
                    if user_session.stage == "qr":
                        qr_task = asyncio.create_task(qr_login())
                    await query.answer("QR login")
                    await notify(response, chat_id=actor, banner="login")
                elif data == "login:logout":
                    require(is_owner, "owner only")
                    response = await user_session.logout()
                    await query.answer("Logged out")
                    await edit_panel(query, response, login_keyboard(False), banner="login")
                elif data == "update:start":
                    response = command(store, cfg, "/update", actor_id=actor)
                    await query.answer("Update requested")
                    await edit_panel(
                        query,
                        response,
                        update_keyboard(store.get("update", {}).get("state")),
                        banner="admin",
                    )
                elif data == "update:status":
                    response = command(store, cfg, "/update status", actor_id=actor)
                    await query.answer("Status updated")
                    await edit_panel(
                        query,
                        response,
                        update_keyboard(store.get("update", {}).get("state")),
                        banner="admin",
                    )
                elif data == "update:check":
                    response = command(store, cfg, "/update check", actor_id=actor)
                    await query.answer("Checking GitHub")
                    await edit_panel(
                        query,
                        response,
                        update_keyboard(store.get("update", {}).get("state")),
                        banner="admin",
                    )
                elif data == "update:cancel":
                    response = command(store, cfg, "/update cancel", actor_id=actor)
                    await query.answer("Cancelled")
                    await edit_panel(query, response, update_keyboard(), banner="admin")
                elif data == "backup:export":
                    require(is_owner, "owner only")
                    await query.answer("Sending backup")
                    await send_config_backup(actor)
                else:
                    await query.answer("Unknown action", show_alert=True)
        except Invalid as e:
            try:
                await query.answer(str(e)[:190], show_alert=True)
            except Exception:
                pass
        except Exception as exc:  # noqa: BLE001 - never expose credentials
            try:
                await query.answer(type(exc).__name__, show_alert=True)
            except Exception:
                pass

    async def update_batch_card(batch_id, stats, *, paused=False, auto_retrying=0):
        text = batch_progress_text(stats, paused=paused, auto_retrying=auto_retrying)
        styled = format_ui_html(text, "queue")
        cards = dict(store.get("batch_cards", {}))
        card = cards.get(batch_id)
        if card and hasattr(client, "edit_message_text"):
            try:
                await client.edit_message_text(
                    card["chat_id"],
                    card["msg_id"],
                    styled,
                    parse_mode=enums.ParseMode.HTML,
                    disable_web_page_preview=True,
                )
                return
            except errors.MessageNotModified:
                return
            except errors.FloodWait:
                return
            except (TypeError, errors.BadRequest):
                pass
        sent = None
        try:
            sent = await _send_html_text(cfg.owner, styled, None, enums.ParseMode.HTML)
        except (TypeError, errors.BadRequest):
            sent = await _send_html_text(cfg.owner, text, None, None)
        if sent is not None and getattr(sent, "id", None):
            cards[batch_id] = {"chat_id": cfg.owner, "msg_id": sent.id}
            while len(cards) > 20:
                cards.pop(next(iter(cards)))
            store.set("batch_cards", cards)

    async def loop():
        while True:
            preview_markup = None
            tick_batch_id = None
            tick_job_id = None
            pause_alert = None
            batch_update = None
            is_update_msg = False
            async with operation_lock:
                update = store.get("update", {})
                if update.get("state") in ("requested", "check", "running", "replacing"):
                    result = None
                elif update.get("state") in ("done", "failed"):
                    result = update.get("message") or "Update finished"
                    is_update_msg = True
                else:
                    paused_reason = store.get("paused_reason")
                    if (
                        store.get("paused")
                        and isinstance(paused_reason, dict)
                        and paused_reason.get("kind") == "verification"
                        and time.time() >= float(paused_reason.get("next_check_at", 0))
                    ):
                        store.set("paused", False)
                    result = await worker.deliver_scheduled()
                    if result is None:
                        active_before = store.find(*ACTIVE)
                        if active_before and active_before[0]["status"] == "Queued":
                            tick_job_id = active_before[0]["id"]
                            tick_batch_id = active_before[0].get("batch_id")
                            sched = normalize_schedule(store.get("schedule"))
                            can_run = True
                            if sched["enabled"]:
                                p_dest = active_before[0]["dest"]
                                ds = sched.get("dest_settings", {})
                                primary_on = ds.get(str(p_dest), {}).get("enabled", True)
                                if primary_on:
                                    can_run, _, _ = check_schedule_gate(sched, p_dest)
                                else:
                                    per_bot = get_bot_dests(store).get(active_before[0]["bot"])
                                    extra_pool = per_bot if per_bot else sched.get("dests", [])
                                    extras = [
                                        d
                                        for d in extra_pool
                                        if d != p_dest and ds.get(str(d), {}).get("enabled", True)
                                    ]
                                    can_run = any(
                                        check_schedule_gate(sched, d)[0] for d in extras
                                    )
                            if can_run:
                                result = await worker.tick()
                        else:
                            result = await worker.tick()
                    if result:
                        paused_reason = store.get("paused_reason")
                        if (
                            store.get("paused")
                            and isinstance(paused_reason, dict)
                            and paused_reason.get("kind") == "verification"
                            and paused_reason.get("job_id") == tick_job_id
                        ):
                            if not paused_reason.get("notified"):
                                src_id = paused_reason.get("src", 0)
                                post_ref = (
                                    f"https://t.me/c/{abs(src_id) - 1000000000000}/{paused_reason.get('mid')}"
                                    if src_id < -1000000000000
                                    else str(src_id)
                                )
                                pause_alert = (
                                    f"Verification pending — auto-waiting at #{paused_reason['job_id']}.\n"
                                    f"Post: {post_ref}\n"
                                    f"Reason: {paused_reason.get('reason', 'did not send media directly')}\n"
                                    "Verify in your Telegram account — bot checks again automatically every 45–120s and continues on its own."
                                )
                                updated_reason = dict(paused_reason, notified=True)
                                store.set("paused_reason", updated_reason)
                            if tick_batch_id:
                                stats = store.batch_stats(tick_batch_id)
                                if stats["total"] > 1:
                                    batch_update = (tick_batch_id, stats, True, 0)
                        else:
                            active_jobs = store.find(*ACTIVE)
                            if (
                                active_jobs
                                and active_jobs[0]["status"] == "Link generated"
                                and active_jobs[0].get("link")
                                and result == summary(active_jobs[0])
                            ):
                                preview_markup = preview_keyboard(active_jobs[0])
                            if tick_batch_id:
                                stats = store.batch_stats(tick_batch_id)
                                auto_retrying = 0
                                if stats["active"] == 0 and stats["failed_ids"]:
                                    for fid in stats["failed_ids"]:
                                        fj = store.job(fid)
                                        if (
                                            fj.get("auto_retries", 0) < 2
                                            and _is_transient_failure(fj.get("reason", ""))
                                        ):
                                            fj["auto_retries"] = fj.get("auto_retries", 0) + 1
                                            fj["approved"] = False
                                            fj.pop("bot_source", None)
                                            store.save(fj, "Queued", "auto-retry")
                                            auto_retrying += 1
                                    if auto_retrying:
                                        stats = store.batch_stats(tick_batch_id)
                                if stats["total"] > 1:
                                    batch_update = (
                                        tick_batch_id,
                                        stats,
                                        bool(store.get("paused")),
                                        auto_retrying,
                                    )
            if batch_update:
                try:
                    await update_batch_card(
                        batch_update[0],
                        batch_update[1],
                        paused=batch_update[2],
                        auto_retrying=batch_update[3],
                    )
                except Exception as exc:  # noqa: BLE001 - keep queue alive after card errors
                    print("Batch card update failed:", type(exc).__name__, flush=True)
            if pause_alert:
                try:
                    await notify(pause_alert, banner="queue")
                except Exception as exc:  # noqa: BLE001 - keep queue alive after notification errors
                    print("Pause alert failed:", type(exc).__name__, flush=True)
            elif result and not result.endswith("skipped album item"):
                suppress_batch_item = (
                    batch_update is not None
                    and not is_update_msg
                    and preview_markup is None
                    and " Uncertain " not in result
                )
                if not suppress_batch_item:
                    try:
                        await notify(result, reply_markup=preview_markup)
                        if is_update_msg:
                            async with operation_lock:
                                if store.get("update", {}).get("id") == update.get("id"):
                                    store.set("update", {})
                    except Exception as exc:  # noqa: BLE001 - keep queue alive after notification errors
                        print("Notification failed:", type(exc).__name__, flush=True)
            await asyncio.sleep(1.5 if result else 0.5)

    async def watch_loop():
        await asyncio.sleep(10)
        while client.is_connected:
            sleep_for = 45
            try:
                async with operation_lock:
                    update = store.get("update", {})
                    source = worker.source_client()
                    bots_map = store.get("bots", {})
                    bot_dests_map = get_bot_dests(store)
                    src_routes = get_source_routes(store)
                    has_dest = cfg.dest is not None or bool(bot_dests_map)
                    has_bot = store.get("selected") in bots_map or bool(src_routes)
                    ready = (
                        bool(store.get("watch_enabled"))
                        and not store.get("paused")
                        and update.get("state") not in ("requested", "running", "replacing")
                        and has_dest
                        and has_bot
                        and source is not client
                        and bool(cfg.sources)
                    )
                    if ready:
                        cursors = dict(store.get("watch_cursors", {}))
                        seen_groups_map = dict(store.get("watch_seen_groups", {}))
                        changed = False
                        groups_changed = False
                        for src in sorted(cfg.sources):
                            if src >= -1000000000000:
                                continue
                            key = str(src)
                            target_bot = src_routes.get(key)
                            if target_bot and target_bot not in bots_map:
                                target_bot = None
                            effective_bot = target_bot or store.get("selected")
                            if effective_bot not in bots_map:
                                continue
                            effective_dest = (
                                bot_dests_map[effective_bot][0]
                                if bot_dests_map.get(effective_bot)
                                else cfg.dest
                            )
                            if effective_dest is None:
                                continue
                            try:
                                recent = []
                                async for m in source.get_chat_history(src, limit=10):
                                    recent.append(m)
                                if (
                                    key in cursors
                                    and len(recent) == 10
                                    and min(m.id for m in recent) > int(cursors[key])
                                ):
                                    recent = []
                                    async for m in source.get_chat_history(src, limit=50):
                                        recent.append(m)
                            except errors.FloodWait as exc:
                                sleep_for = max(sleep_for, int(getattr(exc, "value", 30)) + 5)
                                break
                            except Exception as exc:  # noqa: BLE001 - skip unavailable channel
                                print("Watch poll error:", type(exc).__name__, flush=True)
                                continue
                            if not recent:
                                continue
                            max_id = max(m.id for m in recent)
                            if key not in cursors:
                                cursors[key] = max_id
                                changed = True
                                continue
                            last_mid = int(cursors[key])
                            if max_id <= last_mid:
                                continue
                            new_msgs = sorted(
                                (
                                    m
                                    for m in recent
                                    if m.id > last_mid and not getattr(m, "service", None) and not getattr(m, "empty", False)
                                ),
                                key=lambda m: m.id,
                            )
                            seen_groups = list(seen_groups_map.get(key, []))
                            seen_set = set(seen_groups)
                            ch = abs(src) - 1000000000000
                            links = []
                            for m in new_msgs:
                                gid = getattr(m, "media_group_id", None)
                                if gid is not None:
                                    gkey = str(gid)
                                    if gkey in seen_set:
                                        continue
                                    seen_set.add(gkey)
                                    seen_groups.append(gkey)
                                    groups_changed = True
                                links.append(f"https://t.me/c/{ch}/{m.id}")
                            if len(seen_groups) > 100:
                                seen_groups = seen_groups[-100:]
                            seen_groups_map[key] = seen_groups
                            cursors[key] = max_id
                            changed = True
                            if links:
                                queued = store.enqueue(
                                    links,
                                    cfg,
                                    max_links=max(50, len(links)),
                                    bot_override=effective_bot,
                                )
                                print(
                                    f"Watch queued from {src} (@{effective_bot}): {queued}",
                                    flush=True,
                                )
                        if changed:
                            store.set("watch_cursors", cursors)
                        if groups_changed:
                            store.set("watch_seen_groups", seen_groups_map)
            except Exception as exc:  # noqa: BLE001 - keep monitor loop alive
                print("Watch loop error:", type(exc).__name__, flush=True)
            await asyncio.sleep(sleep_for)

    async def health():
        while client.is_connected:
            (path / "heartbeat").write_text(str(time.time()))
            await asyncio.sleep(20)

    print("Connecting to Telegram...", flush=True)
    try:
        while True:
            try:
                async with client:
                    session_file = path / "automation.session"
                    if session_file.exists():
                        try:
                            session_file.chmod(0o600)
                        except OSError:
                            pass
                    print(
                        "Telegram connected:",
                        f"@{client.me.username}" if client.me.username else "bot account",
                        flush=True,
                    )
                    async with operation_lock:
                        try:
                            await asyncio.wait_for(user_session.restore(), timeout=15)
                        except (TimeoutError, asyncio.TimeoutError):
                            await user_session.close()
                            print("User session restore timed out; use /login", flush=True)
                    try:
                        await client.set_bot_commands(bot_commands_menu())
                    except Exception:
                        pass
                    try:
                        await notify(
                            startup_message(client, store, cfg, user_session),
                            reply_markup=types.ReplyKeyboardRemove(),
                            banner="home",
                        )
                    except Exception as exc:  # noqa: BLE001 - never block startup on notification errors
                        print("Startup notify failed:", type(exc).__name__, flush=True)
                    tasks = [asyncio.create_task(fn()) for fn in (loop, watch_loop, health, idle)]
                    done, pending = await asyncio.wait(
                        tasks, return_when=asyncio.FIRST_COMPLETED
                    )
                    for task in pending:
                        task.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)
                    for task in done:
                        task.result()
                break
            except errors.FloodWait as exc:
                if getattr(client, "is_connected", False):
                    try:
                        await client.disconnect()
                    except Exception:
                        pass
                wait = max(1, int(getattr(exc, "value", 30)) + 5)
                print(
                    f"Telegram FloodWait ({wait}s) during startup; sleeping before retry...",
                    flush=True,
                )
                await asyncio.sleep(wait)
    finally:
        try:
            if qr_task:
                qr_task.cancel()
                await asyncio.gather(qr_task, return_exceptions=True)
            await user_session.close()
        finally:
            store.sql.close()
            lock.close()


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    try:
        asyncio.run(main())
    except Exception as e:  # noqa: BLE001 - avoid printing connection secrets
        detail = (
            str(e)
            if isinstance(e, Invalid)
            else f"FloodWait ({e.value}s)"
            if isinstance(e, errors.FloodWait)
            else type(e).__name__
        )
        print("Startup/worker failed:", detail)
        raise SystemExit(1)
