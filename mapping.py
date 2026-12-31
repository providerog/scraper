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
    r"https?://[^\s<>]+|(?:www\.)?t\.me/[^\s<>]+", re.IGNORECASE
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


def replace_links_in_caption(messages, link, position="after"):
    """Return (text, entities) with old links in the post caption replaced by link."""
    index = next((i for i, m in enumerate(messages) if m.caption), 0)
    source = messages[index]
    text = str(source.caption or "")
    entities = [copy(e) for e in (source.caption_entities or [])]
    replaced = False

    # 1. Update clickable TEXT_LINK entities in place without touching their label text.
    for e in entities:
        if e.type == enums.MessageEntityType.TEXT_LINK and e.url:
            e.url = link
            replaced = True

    # 2. Collect raw URL spans (from regex + Telegram URL entities) and replace right-to-left.
    spans = []
    for match in URL_PATTERN.finditer(text):
        end = match.end()
        while end > match.start() and text[end - 1] in ".,;!?:)]}>":
            end -= 1
        if end > match.start():
            spans.append((match.start(), end))
    for e in entities:
        if e.type == enums.MessageEntityType.URL:
            start = _utf16_to_py_index(text, e.offset)
            end = _utf16_to_py_index(text, e.offset + e.length)
            if 0 <= start < end <= len(text):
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

    if not replaced:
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

    require(_utf16_len(text) <= 4096, "caption too long; original retained")
    return text, entities


async def send_text_post(client, chat, messages, link, position="after"):
    """Send a text-only post to destination with old caption links replaced by link."""
    text, entities = replace_links_in_caption(messages, link, position)
    kwargs = {
        "parse_mode": enums.ParseMode.DISABLED,
        "disable_web_page_preview": True,
    }
    if entities:
        kwargs["entities"] = entities
    return [await client.send_message(chat, text, **kwargs)]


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
