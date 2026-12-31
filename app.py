import asyncio
import base64
import fcntl
import hashlib
import html
import io
import logging
import os
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import qrcode
from pyrogram import Client, enums, errors, filters, idle, types

from mapping import Invalid, require
from media_transfer import clear_interrupted_downloads
from queue_store import ACTIVE, LINK, Store, expand_batch_links
from user_session import UserSession
from watermark import DEFAULT_POSITION, DEFAULT_TEXT, POSITIONS, normalize_config
from worker import Worker, summary

IST = timezone(timedelta(hours=5, minutes=30))
BUILD_VERSION = "v2.12"
OWNER_ONLY_COMMANDS = {"/login", "/logout", "/admin", "/update"}
ASSETS_DIR = Path(__file__).resolve().parent / "assets"
BANNER_TITLES = {
    "home": "✦ ᴄᴏʀɴɪɴɢ ᴄᴏɴᴛʀᴏʟ ʜᴜʙ",
    "settings": "◈ sᴇᴛᴛɪɴɢs & ʀᴏᴜᴛᴇs",
    "queue": "▸ ǫᴜᴇᴜᴇ & ᴘɪᴘᴇʟɪɴᴇ",
    "admin": "◈ ᴀᴄᴄᴇss & sʏsᴛᴇᴍ",
    "login": "◈ ᴄʜᴏᴏsᴇ ʏᴏᴜʀ ᴀᴄᴄᴇss",
}
_UI_DIVIDER = "<code>━━━━━━━━━━━━━━━━━━━━</code>"
_UI_CMD_RE = re.compile(r"(?<![\w/])(/[a-z]{2,15})\b")
_UI_LABEL_RE = re.compile(
    r"^(Build|Time|User session|Mode|Caption|Position|Watermark|Queue|Sources|Destination|Filebot|Filebots|Admins|Status|Selected|Running|Paused|Bot restarted and is now online|Auto-added source\(s\))(?=:|\s|\(|$)",
)


def banner_for_command(text):
    """Pick a themed anime coder wallpaper key for a controller command (None for direct post links)."""
    parts = (text or "").strip().split()
    if not parts:
        return None
    cmd = parts[0].lower().split("@", 1)[0]
    if cmd == "/start":
        return "home"
    if cmd in ("/settings", "/source", "/destination", "/position", "/mode", "/caption", "/watermark"):
        return "settings"
    if cmd in ("/queue", "/batch"):
        return "queue"
    if cmd in ("/login", "/logout"):
        return "login"
    if cmd in ("/admin", "/filebot", "/update"):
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


def queue_keyboard(paused):
    toggle_label = "▸ ʀᴇsᴜᴍᴇ" if paused else "⏸ ᴘᴀᴜsᴇ"
    toggle_data = "queue:resume" if paused else "queue:pause"
    return types.InlineKeyboardMarkup(
        [
            [
                types.InlineKeyboardButton(toggle_label, callback_data=toggle_data),
                types.InlineKeyboardButton("↻ ʀᴇғʀᴇsʜ", callback_data="queue:refresh"),
            ],
            [
                types.InlineKeyboardButton("◈ ᴄᴏᴍᴘʟᴇᴛᴇᴅ", callback_data="queue:done"),
                types.InlineKeyboardButton("◂ ᴍᴇɴᴜ", callback_data="menu:home"),
            ],
            [types.InlineKeyboardButton("✕ ᴄʟᴏsᴇ", callback_data="ui:close")],
        ]
    )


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
                types.InlineKeyboardButton("↻ ʀᴇғʀᴇsʜ", callback_data="settings:refresh"),
            ]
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
    if state == "requested":
        top = [
            types.InlineKeyboardButton("↻ sᴛᴀᴛᴜs", callback_data="update:status"),
            types.InlineKeyboardButton("✕ ᴄᴀɴᴄᴇʟ", callback_data="update:cancel"),
        ]
    elif state in ("running", "replacing"):
        top = [types.InlineKeyboardButton("↻ sᴛᴀᴛᴜs", callback_data="update:status")]
    else:
        top = [
            types.InlineKeyboardButton("▸ sᴛᴀʀᴛ ᴜᴘᴅᴀᴛᴇ", callback_data="update:start"),
            types.InlineKeyboardButton("↻ sᴛᴀᴛᴜs", callback_data="update:status"),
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
    if cmd in ("/settings", "/source", "/destination", "/position", "/mode", "/caption", "/admin", "/filebot"):
        return settings_keyboard(is_owner=is_owner)
    if cmd == "/queue" and (
        not sub or sub in (["done"], ["pause"], ["resume"])
    ):
        return queue_keyboard(bool(store.get("paused")))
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
        types.BotCommand("update", "Update deployment from GitHub (owner)"),
    ]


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
    lines = [
        f"Bot restarted and is now online ({bot_name}).",
        f"Build: {BUILD_VERSION}",
        f"Time: {now}",
        f"User session: {session_state}",
        f"Mode: {mode} • Caption: {caption_mode}",
        f"Watermark: {wm_label}",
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
            "/position • /mode • /caption • /filebot • /queue • /batch • /admin • /update\n"
            "Send private post links directly (auto-publishes without confirm) or use /batch <first_link> <last_link>."
        )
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
        return (
            f"Build: {BUILD_VERSION}\n"
            f"Sources: {', '.join(map(str, sorted(cfg.sources))) or 'not set'}\n"
            f"Destination: {cfg.dest or 'not set'}\n"
            f"Mode: {mode} • Caption: {caption_mode} • Position: {cfg.position}\n"
            f"Watermark: {wm_label}\n"
            f"Admins: {len(get_admins(store))}\n"
            + command(store, cfg, "/filebot list")
            + "\n/source add|remove -100CHANNEL_ID (or just send a post link)"
            "\n/destination set -100CHANNEL_ID"
            "\n/filebot add botusername -100DB_ID [-100DEST_ID]"
            "\n/watermark @FreeDish1 | pos bottom-right | on|off"
            "\n/admin add|remove USER_ID"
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
            if current.get("state") in ("requested", "running", "replacing"):
                return "Update: " + current["state"]
            return "Update: " + (
                current.get("message") or current.get("state") or "idle"
            )
        if args == ["cancel"]:
            store.cancel_requested_update()
            return "Waiting update cancelled"
        require(not args, "Use /update, /update status or /update cancel")
        require(
            current.get("state") not in ("requested", "running", "replacing"),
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
        return "Update requested. Queue waits until the update finishes."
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
        return "Paused after current operation" if store.get("paused") else "Running"
    if args in (["cancel"], ["discard"]):
        waiting = [j for j in jobs if j["status"] in ("Queued", "Link generated")]
        require(waiting, "no waiting job")
        targets = waiting[:1] if args == ["cancel"] else waiting
        for j in targets:
            store.save(j, "Cancelled")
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
                media = banner_file_ids.get(banner) or str(banner_path)
                try:
                    sent = await client.send_photo(
                        target,
                        media,
                        caption=caption_html,
                        parse_mode=enums.ParseMode.HTML,
                        reply_markup=markup,
                    )
                except errors.FloodWait as e:
                    await asyncio.sleep(e.value)
                    sent = await client.send_photo(
                        target,
                        media,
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
                media = banner_file_ids.get(banner) or str(banner_path)
                try:
                    updated = await query.message.edit_media(
                        types.InputMediaPhoto(
                            media=media,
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

    @client.on_message(
        filters.private & authorized_filter & filters.text & filters.incoming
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
                effective_text = (
                    m.text
                    if in_owner_login
                    else BUTTON_COMMANDS.get(m.text.strip(), m.text)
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
                auto_links = (
                    parts[1:]
                    if parts
                    and parts[0].lower().split("@", 1)[0] == "/batch"
                    and len(parts) == 3
                    else parts
                    if parts and not parts[0].startswith("/") and 1 <= len(parts) <= 50
                    else None
                )
                if (
                    auto_links
                    and cfg.dest is not None
                    and store.get("selected") in store.get("bots", {})
                ):
                    sources_in_links = source_ids_from_links(auto_links)
                    if sources_in_links:
                        reserved = {cfg.dest, *(db for _, db in cfg.bindings.values())}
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
                cmd_head = parts[0].lower().split("@", 1)[0] if parts else ""
                sub_head = parts[1].lower() if len(parts) > 1 else ""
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
                if (len(parts) == 3 and parts[:2] == ["/source", "add"]) or (
                    len(parts) == 3 and parts[:2] == ["/destination", "set"]
                ):
                    try:
                        channel = int(parts[2])
                    except ValueError:
                        raise Invalid("invalid channel ID")
                    if parts[0] == "/source":
                        await worker.check_source(channel)
                    else:
                        chat = await client.get_chat(channel)
                        require(
                            chat.type == enums.ChatType.CHANNEL and chat.id == channel,
                            "expected channel",
                        )
                        await worker.admin(channel, "me")
                if len(parts) >= 4 and parts[:2] == ["/queue", "resolve"] and parts[3] == "upload":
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
                if response_markup is not None or (parts and parts[0].lower().split("@", 1)[0] in ("/start", "/settings", "/queue", "/batch", "/admin", "/login", "/logout", "/filebot", "/update"))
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
                        query, response, queue_keyboard(bool(store.get("paused"))), banner="queue"
                    )
                elif data == "queue:done":
                    response = command(store, cfg, "/queue done", actor_id=actor)
                    await query.answer("Completed jobs")
                    await edit_panel(
                        query, response, queue_keyboard(bool(store.get("paused"))), banner="queue"
                    )
                elif data in ("queue:pause", "queue:resume"):
                    action = data.split(":", 1)[1]
                    command(store, cfg, f"/queue {action}", actor_id=actor)
                    response = command(store, cfg, "/queue", actor_id=actor)
                    await query.answer("Paused" if action == "pause" else "Running")
                    await edit_panel(
                        query, response, queue_keyboard(bool(store.get("paused"))), banner="queue"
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
                elif data == "update:cancel":
                    response = command(store, cfg, "/update cancel", actor_id=actor)
                    await query.answer("Cancelled")
                    await edit_panel(query, response, update_keyboard(), banner="admin")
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

    async def loop():
        while True:
            preview_markup = None
            async with operation_lock:
                update = store.get("update", {})
                if update.get("state") in ("requested", "running", "replacing"):
                    result = None
                elif update.get("state") in ("done", "failed"):
                    result = update.get("message") or "Update finished"
                else:
                    result = await worker.tick()
                    if result:
                        active_jobs = store.find(*ACTIVE)
                        if (
                            active_jobs
                            and active_jobs[0]["status"] == "Link generated"
                            and active_jobs[0].get("link")
                            and result == summary(active_jobs[0])
                        ):
                            preview_markup = preview_keyboard(active_jobs[0])
            if result and not result.endswith("skipped album item"):
                try:
                    await notify(result, reply_markup=preview_markup)
                    if update.get("state") in ("done", "failed"):
                        async with operation_lock:
                            if store.get("update", {}).get("id") == update.get("id"):
                                store.set("update", {})
                except Exception as exc:  # noqa: BLE001 - keep queue alive after notification errors
                    print("Notification failed:", type(exc).__name__, flush=True)
            await asyncio.sleep(1.5 if result else 0.5)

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
                    tasks = [asyncio.create_task(fn()) for fn in (loop, health, idle)]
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
