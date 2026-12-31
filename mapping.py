"""Corning public /start format and Telegram post integrity checks."""

import base64
import hashlib
import inspect
import json
from copy import copy

from pyrogram import enums, raw, types


def _patch_pyrofork_messages():
    """Work around pyrofork 2.3.69 omitting required `topics` in send_media_group.py:549."""
    cls = raw.types.messages.Messages
    original_init = cls.__init__
    params = inspect.signature(original_init).parameters
    if (
        getattr(cls, "_corning_topics_patched", False)
        or "topics" not in params
        or params["topics"].default is not inspect.Parameter.empty
    ):
        return

    def __init__(self, *, messages, chats, users, topics=None):
        original_init(
            self,
            messages=messages,
            topics=[] if topics is None else topics,
            chats=chats,
            users=users,
        )

    cls.__init__ = __init__
    cls._corning_topics_patched = True


_patch_pyrofork_messages()


class Invalid(Exception):
    pass


def require(condition, reason="mapping mismatch"):
    if not condition:
        raise Invalid(reason)


def link_for(bot, db, ids):
    require(ids and 0 < ids[0] and len(ids) <= 10)
    require(
        ids == list(range(ids[0], ids[0] + len(ids))), "non-contiguous database album"
    )
    endpoints = ids if len(ids) == 1 else [ids[0], ids[-1]]
    raw = "get-" + "-".join(str(i * abs(db)) for i in endpoints)
    token = base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")
    require(len(token) <= 64, "Corning range exceeds Telegram start limit")
    return token, f"https://t.me/{bot}?start={token}"


ALBUM = {
    "video": types.InputMediaVideo,
    "photo": types.InputMediaPhoto,
    "document": types.InputMediaDocument,
    "audio": types.InputMediaAudio,
}


def media(m, *, allow_protected=False):
    require(
        m
        and not m.empty
        and m.chat
        and (
            allow_protected
            or (not m.has_protected_content and not m.chat.has_protected_content)
        ),
        "missing or protected post",
    )
    for kind in (*ALBUM, "animation"):
        item = getattr(m, kind, None)
        if item:
            require(item.file_unique_id and item.file_id, "missing file identity")
            return kind, item
    raise Invalid("unsupported media")


def identity(messages, chat, *, allow_protected=False):
    result = []
    for m in messages:
        kind, item = media(m, allow_protected=allow_protected)
        require(m.chat.id == chat)
        result.append([kind, item.file_unique_id])
    return result


def buttons(m):
    if isinstance(m.reply_markup, types.InlineKeyboardMarkup):
        rows = [
            [
                types.InlineKeyboardButton(b.text, url=b.url.strip())
                for b in row
                if b.url and b.url.strip().startswith(("https://", "http://"))
            ]
            for row in m.reply_markup.inline_keyboard
        ]
        if any(rows):
            return types.InlineKeyboardMarkup(list(filter(bool, rows)))


def fingerprint(messages, chat, *, allow_protected=False):
    data = [identity(messages, chat, allow_protected=allow_protected)]
    for m in messages:
        entities = [
            (
                e.type.name,
                e.offset,
                e.length,
                e.url,
                e.language,
                e.custom_emoji_id,
                getattr(e.user, "id", None),
            )
            for e in m.caption_entities or []
        ]
        data.append([m.id, m.media_group_id, m.caption, entities, str(buttons(m))])
    return hashlib.sha256(json.dumps(data).encode()).hexdigest()


def caption(m, link, position):
    original = str(m.caption or "")
    entities = [copy(e) for e in m.caption_entities or []]
    if link and position == "before":
        prefix = link + ("\n\n" if original else "")
        for e in entities:
            e.offset += len(prefix)  # generated URL is ASCII
        text = prefix + original
    else:
        text = original + ("\n\n" if original and link else "") + link
    require(
        len(text.encode("utf-16-le")) <= 2048, "caption too long; original retained"
    )
    return {
        "caption": text,
        "caption_entities": entities,
        "parse_mode": enums.ParseMode.DISABLED,
    }


import re


URL_PATTERN = re.compile(
    r"https?://[^\s<>]+|(?:www\.)?(?:t\.me|telegram\.me)/[^\s<>]+", re.IGNORECASE
)
BOT_START_PATTERN = re.compile(
    r"(?:https?://)?(?:t\.me|telegram\.me)/([a-zA-Z0-9_]{3,32})\?start=([A-Za-z0-9_-]{1,128})",
    re.IGNORECASE,
)


def _utf16_len(text):
    return len(text.encode("utf-16-le")) // 2


def _utf16_to_py_index(text, target_units):
    units = 0
    for idx, ch in enumerate(text):
        if units >= target_units:
            return idx
        units += _utf16_len(ch)
    return len(text)


def _trim_url_end(text, start, end):
    while end > start and text[end - 1] in ".,;!?:)]}>":
        end -= 1
    return end


def _is_bot_start_url(url):
    match = BOT_START_PATTERN.fullmatch(url.strip())
    return bool(match and match.group(1).lower().endswith("bot"))


def extract_bot_start_links(messages, *, exclude_bot=None):
    """Return unique (bot_username_lower, payload) pairs from text/caption, entities, and inline buttons."""
    items = messages if isinstance(messages, (list, tuple)) else [messages]
    excluded = (exclude_bot or "").strip().lstrip("@").lower()
    found = []

    def add_url(url):
        match = BOT_START_PATTERN.fullmatch(url.strip())
        if match and match.group(1).lower().endswith("bot"):
            bot_name = match.group(1).lower()
            if excluded and bot_name == excluded:
                return
            pair = (bot_name, match.group(2))
            if pair not in found:
                found.append(pair)

    for message in items:
        text = str(getattr(message, "caption", None) or getattr(message, "text", None) or "")
        entities = getattr(message, "caption_entities", None) or getattr(message, "entities", None) or []
        for match in BOT_START_PATTERN.finditer(text):
            end = _trim_url_end(text, match.start(), match.end())
            add_url(text[match.start() : end])
        for e in entities:
            if e.type == enums.MessageEntityType.TEXT_LINK and e.url:
                add_url(e.url)
        markup = getattr(message, "reply_markup", None)
        if isinstance(markup, types.InlineKeyboardMarkup):
            for row in markup.inline_keyboard:
                for b in row:
                    if getattr(b, "url", None):
                        add_url(b.url)
    return found


def replace_links_in_buttons(message, link):
    """Copy inline URL buttons, replacing bot ?start= URLs with link. Returns (markup_or_None, replaced)."""
    markup = getattr(message, "reply_markup", None)
    if not isinstance(markup, types.InlineKeyboardMarkup):
        return None, False
    replaced = False
    rows = []
    for row in markup.inline_keyboard:
        out_row = []
        for b in row:
            url = (b.url or "").strip() if getattr(b, "url", None) else ""
            if url and url.startswith(("https://", "http://")):
                if _is_bot_start_url(url):
                    out_row.append(types.InlineKeyboardButton(b.text, url=link))
                    replaced = True
                else:
                    out_row.append(types.InlineKeyboardButton(b.text, url=url))
        if out_row:
            rows.append(out_row)
    if not rows:
        return None, replaced
    return types.InlineKeyboardMarkup(rows), replaced


def text_post_fingerprint(message, chat):
    """Compute a stable SHA-256 fingerprint for a text-only source post."""
    require(message and not message.empty and message.chat and message.chat.id == chat)
    text = str(message.text or "")
    entities = [
        (
            e.type.name,
            e.offset,
            e.length,
            e.url,
            e.language,
            e.custom_emoji_id,
            getattr(e.user, "id", None),
        )
        for e in (message.entities or [])
    ]
    data = [chat, message.id, text, entities, str(buttons(message))]
    return hashlib.sha256(json.dumps(data).encode()).hexdigest()


def replace_links_in_caption(
    messages, link, position="after", *, max_len=4096, append_if_missing=True
):
    """Return (text, entities) with old bot ?start= links (or all URLs if none) replaced by link."""
    index = next(
        (
            i
            for i, m in enumerate(messages)
            if (getattr(m, "caption", None) or getattr(m, "text", None))
        ),
        0,
    )
    source = messages[index]
    text = str(getattr(source, "caption", None) or getattr(source, "text", None) or "")
    raw_entities = (
        getattr(source, "caption_entities", None)
        or getattr(source, "entities", None)
        or []
    )
    entities = [copy(e) for e in raw_entities]
    replaced = False

    # Check if the post specifically contains bot ?start= fileshare links.
    has_bot_start = any(
        e.type == enums.MessageEntityType.TEXT_LINK and e.url and _is_bot_start_url(e.url)
        for e in entities
    ) or any(
        _is_bot_start_url(text[m.start() : _trim_url_end(text, m.start(), m.end())])
        for m in URL_PATTERN.finditer(text)
    )

    # 1. Update clickable TEXT_LINK entities in place without touching their label text.
    for e in entities:
        if e.type == enums.MessageEntityType.TEXT_LINK and e.url:
            if not has_bot_start or _is_bot_start_url(e.url):
                e.url = link
                replaced = True

    # 2. Collect raw URL spans (from regex + Telegram URL entities) and replace right-to-left.
    spans = []
    for match in URL_PATTERN.finditer(text):
        end = _trim_url_end(text, match.start(), match.end())
        if end > match.start():
            candidate = text[match.start() : end]
            if not has_bot_start or _is_bot_start_url(candidate):
                spans.append((match.start(), end))
    for e in entities:
        if e.type == enums.MessageEntityType.URL:
            start = _utf16_to_py_index(text, e.offset)
            end = _utf16_to_py_index(text, e.offset + e.length)
            if 0 <= start < end <= len(text):
                candidate = text[start:end]
                if not has_bot_start or _is_bot_start_url(candidate):
                    spans.append((start, end))

    # Merge overlapping spans so each old URL is replaced exactly once.
    merged = []
    for start, end in sorted(set(spans)):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))

    if merged:
        new_link_u16 = _utf16_len(link)
        for start, end in reversed(merged):
            span_u16_start = _utf16_len(text[:start])
            span_u16_end = _utf16_len(text[:end])
            delta = new_link_u16 - (span_u16_end - span_u16_start)
            text = text[:start] + link + text[end:]
            updated = []
            for e in entities:
                e_start = e.offset
                e_end = e.offset + e.length
                if e.type == enums.MessageEntityType.URL and e_start < span_u16_end and e_end > span_u16_start:
                    continue
                if e_start >= span_u16_end:
                    e.offset += delta
                elif e_end > span_u16_start:
                    e.length = max(0, e.length + delta)
                if e.length > 0:
                    updated.append(e)
            entities = updated
        replaced = True

    if not replaced and append_if_missing:
        if not text:
            text = link
        elif position == "before":
            prefix = link + "\n\n"
            shift = _utf16_len(prefix)
            for e in entities:
                e.offset += shift
            text = prefix + text
        else:
            text = text + "\n\n" + link

    require(_utf16_len(text) <= max_len, "caption too long; original retained")
    return text, entities


def ready_post_parts(messages, link, position="after", *, max_len=2048):
    """Prepare (index, text, entities, markup) for a ready-made post with ?start= links replaced."""
    index = next(
        (
            i
            for i, m in enumerate(messages)
            if (getattr(m, "caption", None) or getattr(m, "text", None))
        ),
        0,
    )
    markup, btn_replaced = replace_links_in_buttons(messages[index], link)
    if not btn_replaced and len(messages) == 1:
        markup, btn_replaced = replace_links_in_buttons(messages[0], link)
    text, entities = replace_links_in_caption(
        messages,
        link,
        position,
        max_len=max_len,
        append_if_missing=not btn_replaced,
    )
    return index, text, entities, markup


async def send_text_post(client, chat, messages, link, position="after"):
    """Send a text-only post to destination with old caption/button links replaced by link."""
    _, text, entities, markup = ready_post_parts(
        messages, link, position, max_len=4096
    )
    kwargs = {
        "parse_mode": enums.ParseMode.DISABLED,
        "disable_web_page_preview": True,
    }
    if entities:
        kwargs["entities"] = entities
    if markup:
        kwargs["reply_markup"] = markup
    return [await client.send_message(chat, text, **kwargs)]


async def send_ready_post(
    client, chat, messages, link, position="after", *, allow_source_protected=False
):
    """Send the source post's preview media with old ?start= links replaced by link."""
    index, text, entities, markup = ready_post_parts(
        messages, link, position, max_len=2048
    )
    parts = []
    for i, m in enumerate(messages):
        kind, item = media(m, allow_protected=allow_source_protected)
        fields = {
            "caption": text if i == index else "",
            "caption_entities": entities if i == index else [],
            "parse_mode": enums.ParseMode.DISABLED,
        }
        if len(messages) == 1:
            return [
                await client.send_cached_media(
                    chat,
                    item.file_id,
                    reply_markup=markup,
                    has_spoiler=bool(m.has_media_spoiler),
                    **fields,
                )
            ]
        require(kind in ALBUM, "unsupported album")
        if kind in ("video", "photo"):
            fields["has_spoiler"] = bool(m.has_media_spoiler)
        parts.append(ALBUM[kind](item.file_id, **fields))
    return await client.send_media_group(chat, parts)


async def send(
    client,
    chat,
    messages,
    link="",
    position="after",
    media_messages=None,
    *,
    allow_source_protected=False,
    link_only=False,
    media_only=False,
):
    source_media = media_messages is None
    media_messages = messages if media_messages is None else media_messages
    require(len(media_messages) == len(messages), "media count mismatch")
    index = next((i for i, m in enumerate(messages) if m.caption), 0)
    parts = []
    for i, m in enumerate(messages):
        kind, _ = media(m, allow_protected=allow_source_protected)
        stored_kind, item = media(
            media_messages[i], allow_protected=source_media and allow_source_protected
        )
        require(kind == stored_kind, "media type mismatch")
        if media_only:
            fields = {
                "caption": "",
                "caption_entities": [],
                "parse_mode": enums.ParseMode.DISABLED,
            }
            markup = None
        elif link_only:
            fields = {
                "caption": link if i == 0 else "",
                "caption_entities": [],
                "parse_mode": enums.ParseMode.DISABLED,
            }
            markup = None
        else:
            fields = caption(m, link if i == index else "", position)
            markup = buttons(m)
        if len(messages) == 1:
            return [
                await client.send_cached_media(
                    chat,
                    item.file_id,
                    reply_markup=markup,
                    has_spoiler=bool(m.has_media_spoiler),
                    **fields,
                )
            ]
        require(kind in ALBUM, "unsupported album")
        if kind in ("video", "photo"):
            fields["has_spoiler"] = bool(m.has_media_spoiler)
        parts.append(ALBUM[kind](item.file_id, **fields))
    return await client.send_media_group(chat, parts)
