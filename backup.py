from datetime import datetime, timezone
import json
import re
from types import SimpleNamespace

from mapping import Invalid, require
from scheduler import all_configured_dests, normalize_schedule
from watermark import normalize_config

BACKUP_FORMAT = "corning-scraper-backup"
BACKUP_VERSION = 1
MAX_BACKUP_BYTES = 256 * 1024
_BOT_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{3,31}$")
_ALLOWED_TOP_KEYS = {"format", "version", "build", "exported_at", "note", "data"}
_ALLOWED_DATA_KEYS = {
    "routes",
    "bots",
    "selected",
    "bot_dests",
    "source_routes",
    "schedule",
    "mode",
    "caption_mode",
    "watermark",
    "watch_enabled",
    "admins",
}
_SECRET_SUBSTRINGS = (
    "token",
    "secret",
    "session",
    "password",
    "api_hash",
    "api_id",
    "cookie",
    "credential",
    "private_key",
)


def _is_channel_id(value):
    return isinstance(value, int) and not isinstance(value, bool) and value < -(10**12)


def _is_pos_int(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _contains_secret_key(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            low = str(k).lower()
            if any(hint in low for hint in _SECRET_SUBSTRINGS):
                return str(k)
            found = _contains_secret_key(v)
            if found:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _contains_secret_key(item)
            if found:
                return found
    return None


def _clean_schedule_for_backup(raw):
    sched = normalize_schedule(raw)
    sched["last_post_at"] = {}
    return sched


def export_backup(store, cfg, *, build_version="unknown"):
    """Build a strictly non-secret JSON-serializable backup payload of bot configuration."""
    raw_bots = store.get("bots") or {}
    bots = {}
    for name, pair in sorted(raw_bots.items()):
        low = str(name).lstrip("@").lower()
        if (
            _BOT_NAME_RE.fullmatch(low)
            and isinstance(pair, (list, tuple))
            and len(pair) == 2
            and _is_pos_int(pair[0])
            and _is_channel_id(pair[1])
        ):
            bots[low] = [pair[0], pair[1]]

    bindings = {}
    for name, pair in sorted((cfg.bindings or {}).items()):
        low = str(name).lstrip("@").lower()
        if (
            _BOT_NAME_RE.fullmatch(low)
            and isinstance(pair, (list, tuple))
            and len(pair) == 2
            and _is_pos_int(pair[0])
            and _is_channel_id(pair[1])
        ):
            bindings[low] = [pair[0], pair[1]]

    sources = sorted({int(s) for s in (cfg.sources or ()) if _is_channel_id(s)})
    dest = cfg.dest if _is_channel_id(cfg.dest) else None
    position = cfg.position if cfg.position in ("before", "after") else "after"

    selected = store.get("selected")
    if isinstance(selected, str):
        selected = selected.lstrip("@").lower()
    if selected not in bots:
        selected = None

    bot_dests = {}
    for b, ids in sorted((store.get("bot_dests") or {}).items()):
        low = str(b).lstrip("@").lower()
        clean_ids = sorted({int(x) for x in (ids or []) if _is_channel_id(x)})
        if low in bots and clean_ids:
            bot_dests[low] = clean_ids

    source_routes = {}
    for src_key, b in sorted((store.get("source_routes") or {}).items()):
        try:
            src_id = int(src_key)
        except (TypeError, ValueError):
            continue
        low = str(b).lstrip("@").lower()
        if _is_channel_id(src_id) and low in bots:
            source_routes[str(src_id)] = low

    admins = sorted({int(x) for x in (store.get("admins") or []) if _is_pos_int(x)})

    mode = store.get("mode", getattr(cfg, "mode", "auto"))
    if mode not in ("auto", "preview"):
        mode = "auto"
    caption_mode = store.get("caption_mode", getattr(cfg, "caption_mode", "replace"))
    if caption_mode not in ("replace", "link", "keep"):
        caption_mode = "replace"

    return {
        "format": BACKUP_FORMAT,
        "version": BACKUP_VERSION,
        "build": str(build_version),
        "exported_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "note": "Non-secret config only. Tokens, API keys, and user session are excluded.",
        "data": {
            "routes": {
                "sources": sources,
                "dest": dest,
                "bindings": bindings,
                "position": position,
            },
            "bots": bots,
            "selected": selected,
            "bot_dests": bot_dests,
            "source_routes": source_routes,
            "schedule": _clean_schedule_for_backup(store.get("schedule")),
            "mode": mode,
            "caption_mode": caption_mode,
            "watermark": normalize_config(store.get("watermark")),
            "watch_enabled": bool(store.get("watch_enabled", True)),
            "admins": admins,
        },
    }


def serialize_backup(payload):
    raw = json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8")
    require(len(raw) <= MAX_BACKUP_BYTES, "backup exceeds maximum size (256 KB)")
    return raw


def parse_backup_bytes(raw_bytes, *, owner_id=None, validate_routes_fn=None):
    """Validate and normalize raw JSON backup bytes before applying."""
    require(raw_bytes, "backup file is empty")
    require(len(raw_bytes) <= MAX_BACKUP_BYTES, "backup file exceeds 256 KB limit")
    try:
        parsed = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise Invalid("invalid JSON backup file") from exc
    require(isinstance(parsed, dict), "backup root must be a JSON object")
    secret_key = _contains_secret_key(parsed)
    require(not secret_key, f"backup rejected: unexpected secret field ({secret_key})")
    unknown_top = set(parsed.keys()) - _ALLOWED_TOP_KEYS
    require(not unknown_top, "backup contains unsupported top-level fields")
    require(parsed.get("format") == BACKUP_FORMAT, "not a valid Corning backup file")
    require(parsed.get("version") == BACKUP_VERSION, "unsupported backup version")

    raw_data = parsed.get("data")
    require(isinstance(raw_data, dict), "backup data section is missing")
    unknown_data = set(raw_data.keys()) - _ALLOWED_DATA_KEYS
    require(not unknown_data, "backup contains unsupported config fields")

    # Routes
    raw_routes = raw_data.get("routes")
    require(isinstance(raw_routes, dict), "backup routes section is invalid")
    raw_sources = raw_routes.get("sources") or []
    require(isinstance(raw_sources, list), "backup sources must be a list")
    sources = []
    for s in raw_sources:
        require(_is_channel_id(s), "backup contains an invalid source channel ID")
        if s not in sources:
            sources.append(s)
    sources.sort()

    dest = raw_routes.get("dest")
    require(dest is None or _is_channel_id(dest), "backup contains an invalid destination ID")

    position = raw_routes.get("position", "after")
    require(position in ("before", "after"), "backup contains an invalid link position")

    raw_bindings = raw_routes.get("bindings") or {}
    require(isinstance(raw_bindings, dict), "backup bindings must be an object")
    bindings = {}
    for name, pair in raw_bindings.items():
        low = str(name).lstrip("@").lower()
        require(_BOT_NAME_RE.fullmatch(low), "backup contains an invalid bot username")
        require(
            isinstance(pair, list)
            and len(pair) == 2
            and _is_pos_int(pair[0])
            and _is_channel_id(pair[1]),
            "backup contains an invalid bot/DB binding",
        )
        bindings[low] = [pair[0], pair[1]]

    # Validate route invariants (distinct channel IDs, unique bot IDs, valid position)
    candidate = SimpleNamespace(
        sources=set(sources),
        dest=dest,
        bindings=bindings,
        position=position,
    )
    if validate_routes_fn is not None:
        validate_routes_fn(candidate)
    else:
        channels = [
            *sources,
            *([dest] if dest is not None else []),
            *(db for _, db in bindings.values()),
        ]
        require(
            len(set(channels)) == len(channels) and all(_is_channel_id(x) for x in channels),
            "backup channels must be distinct",
        )
        require(
            len({uid for uid, _ in bindings.values()}) == len(bindings),
            "backup contains duplicate bot IDs",
        )

    # Bots
    raw_bots = raw_data.get("bots") or {}
    require(isinstance(raw_bots, dict), "backup bots must be an object")
    bots = {}
    for name, pair in raw_bots.items():
        low = str(name).lstrip("@").lower()
        require(_BOT_NAME_RE.fullmatch(low), "backup contains an invalid bot username")
        require(
            isinstance(pair, list)
            and len(pair) == 2
            and _is_pos_int(pair[0])
            and _is_channel_id(pair[1]),
            "backup contains an invalid bot entry",
        )
        require(
            low in bindings and bindings[low] == [pair[0], pair[1]],
            f"backup bot @{low} does not match its binding",
        )
        bots[low] = [pair[0], pair[1]]

    selected = raw_data.get("selected")
    if isinstance(selected, str):
        selected = selected.lstrip("@").lower()
    elif selected is not None:
        raise Invalid("backup selected bot is invalid")
    if selected is not None and selected not in bots:
        selected = None

    # Per-bot destinations
    raw_bot_dests = raw_data.get("bot_dests") or {}
    require(isinstance(raw_bot_dests, dict), "backup bot_dests must be an object")
    reserved = set(sources) | {db for _, db in bindings.values()}
    bot_dests = {}
    for name, ids in raw_bot_dests.items():
        low = str(name).lstrip("@").lower()
        require(isinstance(ids, list), "backup bot_dests entry must be a list")
        if low not in bots:
            continue
        clean_ids = []
        for cid in ids:
            require(_is_channel_id(cid), "backup bot route has an invalid channel ID")
            require(cid not in reserved, "backup bot route conflicts with a source or DB channel")
            if cid not in clean_ids:
                clean_ids.append(cid)
        if clean_ids:
            bot_dests[low] = sorted(clean_ids)

    # Source -> bot routes
    raw_src_routes = raw_data.get("source_routes") or {}
    require(isinstance(raw_src_routes, dict), "backup source_routes must be an object")
    source_routes = {}
    for src_key, name in raw_src_routes.items():
        try:
            src_id = int(src_key)
        except (TypeError, ValueError) as exc:
            raise Invalid("backup source_routes has an invalid source ID") from exc
        require(_is_channel_id(src_id), "backup source_routes has an invalid source ID")
        low = str(name).lstrip("@").lower()
        if low in bots:
            source_routes[str(src_id)] = low

    # Schedule (always clear ephemeral timestamps)
    schedule = _clean_schedule_for_backup(raw_data.get("schedule"))
    for cid in schedule["dests"]:
        require(cid not in reserved, "backup schedule destination conflicts with a source or DB channel")

    mode = raw_data.get("mode", "auto")
    require(mode in ("auto", "preview"), "backup mode is invalid")

    caption_mode = raw_data.get("caption_mode", "replace")
    require(caption_mode in ("replace", "link", "keep"), "backup caption mode is invalid")

    watermark = normalize_config(raw_data.get("watermark"))
    watch_enabled = bool(raw_data.get("watch_enabled", True))

    raw_admins = raw_data.get("admins") or []
    require(isinstance(raw_admins, list), "backup admins must be a list")
    admins = []
    for aid in raw_admins:
        require(_is_pos_int(aid), "backup contains an invalid admin user ID")
        if owner_id is not None and aid == owner_id:
            continue
        if aid not in admins:
            admins.append(aid)
    admins.sort()

    return {
        "routes": {
            "sources": sources,
            "dest": dest,
            "bindings": bindings,
            "position": position,
        },
        "bots": bots,
        "selected": selected,
        "bot_dests": bot_dests,
        "source_routes": source_routes,
        "schedule": schedule,
        "mode": mode,
        "caption_mode": caption_mode,
        "watermark": watermark,
        "watch_enabled": watch_enabled,
        "admins": admins,
    }


def apply_backup(store, cfg, data, *, load_routes_fn):
    """Atomically apply validated backup data to SQLite settings and in-memory cfg."""
    valid_global_dests = set(all_configured_dests(data["routes"]["dest"], data["schedule"]))
    valid_bot_dests = {
        b: set(ids) for b, ids in data["bot_dests"].items()
    }
    raw_pending = store.get("scheduled_deliveries") or []
    pruned_pending = [
        p
        for p in raw_pending
        if isinstance(p, dict)
        and (
            p.get("dest") in valid_bot_dests.get(p.get("bot"), set())
            if valid_bot_dests.get(p.get("bot"))
            else p.get("dest") in valid_global_dests
        )
    ]

    with store.sql:
        for key, value in (
            ("routes", data["routes"]),
            ("bots", data["bots"]),
            ("selected", data["selected"]),
            ("bot_dests", data["bot_dests"]),
            ("source_routes", data["source_routes"]),
            ("schedule", data["schedule"]),
            ("mode", data["mode"]),
            ("caption_mode", data["caption_mode"]),
            ("watermark", data["watermark"]),
            ("watch_enabled", data["watch_enabled"]),
            ("admins", data["admins"]),
            ("pending_bot_pick", {}),
            ("scheduled_deliveries", pruned_pending),
        ):
            store.sql.execute(
                "INSERT OR REPLACE INTO settings VALUES(?,?)",
                (key, json.dumps(value)),
            )

    load_routes_fn(store, cfg)
    return format_backup_summary(data, prefix="Restored")


def format_backup_summary(data, *, prefix="Backup"):
    sched = data["schedule"]
    wm = data["watermark"]
    dest_count = len(all_configured_dests(data["routes"]["dest"], sched))
    bot_dest_count = sum(len(v) for v in data["bot_dests"].values())
    wm_label = f"ON ({wm['text']})" if wm.get("enabled") else "OFF"
    sched_label = (
        f"ON ({sched['interval_minutes']}m)"
        if sched.get("enabled") and sched.get("interval_minutes")
        else ("ON" if sched.get("enabled") else "OFF")
    )
    return "\n".join(
        [
            f"{prefix}: {len(data['bots'])} bot(s), {len(data['routes']['sources'])} source(s), {dest_count} destination(s)",
            f"Routes: {bot_dest_count} per-bot channel(s), {len(data['source_routes'])} source route(s)",
            f"Admins: {len(data['admins'])} | Schedule: {sched_label} | Watch: {'ON' if data['watch_enabled'] else 'OFF'}",
            f"Mode: {data['mode']} | Caption: {data['caption_mode']} | Watermark: {wm_label}",
        ]
    )
