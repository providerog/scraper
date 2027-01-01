import asyncio
import tempfile
import time
import traceback
from pathlib import Path

from pyrogram import enums, errors

from mapping import (
    ALBUM,
    Invalid,
    extract_bot_start_links,
    fingerprint,
    format_quoted_link_post,
    identity,
    link_for,
    media,
    ready_post_parts,
    require,
    send,
    send_ready_post,
    send_text_post,
    text_post_fingerprint,
)
from media_transfer import (
    _dhash,
    download,
    file_digest,
    temp_prefix,
    upload,
    verify_hashes,
)
from scheduler import (
    check_schedule_gate,
    effective_targets,
    mark_posted,
    normalize_schedule,
)
from source_reader import SourceReader
from watermark import apply_text_watermark, normalize_config


def _has_supported_media(m):
    return bool(m and not m.empty and any(getattr(m, k, None) for k in (*ALBUM, "animation")))


class _SkipAlbum(Exception):
    pass


class _VerificationRequired(Invalid):
    pass


class Worker:
    def __init__(self, client, store, config, user_session=None, *, check_cache_ttl=0):
        self.tg, self.store, self.cfg = client, store, config
        self.user_session = user_session
        self._check_cache_ttl = max(0, check_cache_ttl)
        self._check_cache = {}
        self._title_cache = {}

    async def _get_channel_title(self, chat_id):
        now = time.monotonic()
        cached = self._title_cache.get(chat_id)
        if cached and now < cached[1]:
            return cached[0]
        try:
            chat = await self.tg.get_chat(chat_id)
            title = (getattr(chat, "title", None) or "").strip() or None
        except Exception:  # noqa: BLE001 - never block publishing if title lookup fails
            return None
        self._title_cache[chat_id] = (title, now + 600)
        return title

    def source_client(self):
        client = self.user_session.client if self.user_session else None
        return client if client and client.is_initialized else self.tg

    async def check_source(self, channel):
        source = self.source_client()
        if source is not self.tg:
            return await SourceReader(source).resolve(channel)
        try:
            chat = await self.tg.get_chat(channel)
            require(
                chat.id == channel and chat.type == enums.ChatType.CHANNEL,
                "expected source channel",
            )
            require(
                not chat.has_protected_content,
                "protected source requires a connected user account; use /login",
            )
            try:
                await self.admin(channel, "me", False)
            except Invalid as exc:
                raise Invalid(
                    "Source inaccessible to bot. Connect your user account with /login."
                ) from exc
            return chat
        except (
            errors.ChannelPrivate,
            errors.ChannelInvalid,
            errors.PeerIdInvalid,
            errors.UserNotParticipant,
            errors.Forbidden,
        ) as exc:
            raise Invalid(
                "Source inaccessible to bot. Connect your user account with /login."
            ) from exc

    async def admin(self, chat, user, write=True):
        member = await self.tg.get_chat_member(chat, user)
        require(
            member.status == enums.ChatMemberStatus.ADMINISTRATOR
            and (not write or member.privileges.can_post_messages),
            "missing channel admin rights",
        )
        return member.user

    async def check(self, j):
        bot_dests = (self.store.get("bot_dests") or {}).get(j["bot"]) or []
        dest_allowed = j["dest"] == self.cfg.dest or j["dest"] in bot_dests
        require(
            j["src"] in self.cfg.sources and dest_allowed,
            "route disabled",
        )
        require(
            self.cfg.bindings.get(j["bot"]) == [j["uid"], j["db"]], "untrusted database"
        )
        cache_key = (j["src"], j["db"], j["dest"], j["bot"], j["uid"], id(self.source_client()))
        if self._check_cache_ttl > 0:
            now = asyncio.get_running_loop().time()
            expires = self._check_cache.get(cache_key)
            if expires and now < expires:
                return
        await self.check_source(j["src"])
        for cid in (j["db"], j["dest"]):
            chat = await self.tg.get_chat(cid)
            require(
                chat.id == cid and chat.type == enums.ChatType.CHANNEL,
                "expected channel",
            )
            if cid == j["db"]:
                require(not chat.has_protected_content, "protected channel")
            await self.admin(cid, "me")
        try:
            bot = await self.admin(j["db"], j["uid"])
        except errors.PeerIdInvalid:
            resolved = await self.tg.get_users(j["bot"])
            require(resolved and resolved.id == j["uid"], "Corning identity mismatch")
            bot = await self.admin(j["db"], j["uid"])
        require(
            bot.is_bot
            and bot.id == j["uid"]
            and (bot.username or "").lower() == j["bot"],
            "Corning identity mismatch",
        )
        if self._check_cache_ttl > 0:
            self._check_cache[cache_key] = asyncio.get_running_loop().time() + self._check_cache_ttl

    async def fetch_from_bot(self, bot_username, payload, *, timeout=40, settle=1.8):
        """Send /start <payload> to an old file-sharing bot via user session and collect returned media."""
        source = self.source_client()
        require(
            source is not self.tg,
            "Bot link conversion requires a connected user account; use /login",
        )
        last_id = 0
        try:
            try:
                async for m in source.get_chat_history(bot_username, limit=1):
                    last_id = m.id
                    break
            except (errors.PeerIdInvalid, errors.ChannelInvalid, errors.BadRequest):
                last_id = 0
            await source.send_message(bot_username, f"/start {payload}")
        except (
            errors.AuthKeyUnregistered,
            errors.SessionRevoked,
            errors.SessionExpired,
        ) as exc:
            raise Invalid("User session expired; use /logout then /login") from exc
        except (errors.FloodWait, errors.InternalServerError):
            raise
        except errors.RPCError as exc:
            raise Invalid(f"Cannot send /start to @{bot_username}") from exc

        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        last_found_at = None
        found = {}
        while loop.time() < deadline:
            await asyncio.sleep(2.0)
            new_this_poll = False
            page_limit = 25
            seen_in_poll = 0
            hit_old = False
            async for m in source.get_chat_history(bot_username, limit=page_limit):
                seen_in_poll += 1
                if m.id <= last_id:
                    hit_old = True
                    break
                if not m.outgoing and _has_supported_media(m) and m.id not in found:
                    found[m.id] = m
                    new_this_poll = True
            if not hit_old and seen_in_poll == page_limit:
                async for m in source.get_chat_history(bot_username, limit=100):
                    if m.id <= last_id:
                        break
                    if not m.outgoing and _has_supported_media(m) and m.id not in found:
                        found[m.id] = m
                        new_this_poll = True
            if new_this_poll:
                last_found_at = loop.time()
            elif found and last_found_at is not None and (loop.time() - last_found_at) >= settle:
                break

        if not found:
            raise _VerificationRequired(
                f"@{bot_username} did not send media directly (may require join or verification)"
            )
        media_items = [found[mid] for mid in sorted(found)]
        require(
            len(media_items) <= 100,
            f"@{bot_username} sent {len(media_items)} files; max 100 supported per link",
        )
        return media_items

    async def _resolve_bot_media(self, j, bot_links, *, has_preview):
        require(
            self.source_client() is not self.tg,
            "Bot link conversion requires a connected user account; use /login",
        )
        source = self.source_client()
        saved = j.get("bot_source")
        if saved and any(
            saved.get("bot") == b and saved.get("payload") == p for b, p in bot_links
        ):
            try:
                try:
                    raw_msgs = await source.get_messages(saved["chat"], saved["mids"], replies=0)
                except errors.PeerIdInvalid:
                    await source.get_users(saved["bot"])
                    raw_msgs = await source.get_messages(saved["chat"], saved["mids"], replies=0)
                media_items = raw_msgs if isinstance(raw_msgs, list) else [raw_msgs]
                media_chat = saved["chat"]
                identity(media_items, media_chat, allow_protected=True)
                j["bot_source"] = {**saved, "has_preview": bool(has_preview)}
                return media_items, media_chat
            except (Invalid, errors.BadRequest):
                if j.get("uploads"):
                    raise
                j.pop("bot_source", None)

        last_err = None
        last_verify_err = None
        for bot_name, payload in bot_links:
            try:
                media_items = await self.fetch_from_bot(bot_name, payload)
                media_chat = media_items[0].chat.id
                identity(media_items, media_chat, allow_protected=True)
                j["bot_source"] = {
                    "bot": bot_name,
                    "payload": payload,
                    "chat": media_chat,
                    "mids": [m.id for m in media_items],
                    "has_preview": bool(has_preview),
                }
                return media_items, media_chat
            except _VerificationRequired as exc:
                last_verify_err = exc
                last_err = exc
            except Invalid as exc:
                last_err = exc
        raise last_verify_err or last_err or Invalid("No bot link returned media directly")

    async def _publish_ready_post(
        self, j, chat, caption_items, *, link_only=True, channel_title=None
    ):
        allow_protected = self.source_client() is not self.tg
        try:
            return await send_ready_post(
                self.tg,
                chat,
                caption_items,
                j["link"],
                j["position"],
                allow_source_protected=allow_protected,
                link_only=link_only,
                channel_title=channel_title,
            )
        except errors.BadRequest:
            if not allow_protected:
                raise
            prefix = temp_prefix(getattr(self.user_session, "directory", None))
            with tempfile.TemporaryDirectory(prefix=prefix + "transfer-") as directory:
                paths, _ = await download(
                    self.source_client(),
                    caption_items,
                    directory,
                    "preview",
                    allow_protected=True,
                )
                index, text, entities, markup = ready_post_parts(
                    caption_items,
                    j["link"],
                    j["position"],
                    max_len=2048,
                    link_only=link_only,
                    channel_title=channel_title,
                )
                fields_override = [
                    {
                        "caption": text if i == index else "",
                        "caption_entities": entities if i == index else [],
                        "parse_mode": enums.ParseMode.DISABLED,
                    }
                    for i in range(len(caption_items))
                ]
                return await upload(
                    self.tg,
                    chat,
                    caption_items,
                    paths,
                    allow_source_protected=True,
                    fields_override=fields_override,
                    reply_markup_override=markup,
                )

    async def source(self, j):
        source = self.source_client()
        try:
            first = await source.get_messages(j["src"], j["mid"], replies=0)
        except (
            errors.AuthKeyUnregistered,
            errors.SessionRevoked,
            errors.SessionExpired,
        ) as exc:
            raise Invalid("User session expired; use /logout then /login") from exc
        except (errors.FloodWait, errors.InternalServerError):
            raise
        except errors.RPCError as exc:
            raise Invalid("Logged-in account cannot read the source post") from exc
        allow_protected = source is not self.tg
        require(first and not first.empty and first.chat and first.chat.id == j["src"])
        require(first.id == j["mid"])

        # Text-only source post carrying an old bot ?start= fileshare link.
        if not _has_supported_media(first):
            bot_links = extract_bot_start_links(first, exclude_bot=j["bot"])
            if not bot_links:
                identity([first], j["src"], allow_protected=allow_protected)
            digest = text_post_fingerprint(first, j["src"])
            require(j.get("digest", digest) == digest, "source changed")
            media_items, media_chat = await self._resolve_bot_media(
                j, bot_links, has_preview=False
            )
            j.update(members=[first.id], digest=digest)
            return media_items, [first], media_chat

        identity([first], j["src"], allow_protected=allow_protected)
        items = [first]
        if first.media_group_id:
            try:
                items = sorted(
                    await source.get_media_group(j["src"], first.id), key=lambda m: m.id
                )
            except (
                errors.AuthKeyUnregistered,
                errors.SessionRevoked,
                errors.SessionExpired,
            ) as exc:
                raise Invalid("User session expired; use /logout then /login") from exc
            except (errors.FloodWait, errors.InternalServerError):
                raise
            except errors.RPCError as exc:
                raise Invalid("Logged-in account cannot read the source album") from exc
            require(
                2 <= len(items) <= 10
                and all(m.media_group_id == first.media_group_id for m in items),
                "incomplete album",
            )
        members = [m.id for m in items]
        require(first.id in members and len(set(members)) == len(items))
        digest = fingerprint(items, j["src"], allow_protected=allow_protected)
        require(j.get("digest", digest) == digest, "source changed")
        if j.get("batch_id") and len(items) > 1:
            for other in self.store.find(
                "Queued",
                "Processing",
                "Uploading",
                "Publishing",
                "Link generated",
                "Published",
                "Uncertain",
            ):
                if (
                    other["id"] < j["id"]
                    and other.get("batch_id") == j["batch_id"]
                    and other["src"] == j["src"]
                    and other["dest"] == j["dest"]
                    and set(other.get("members", [])).intersection(members)
                ):
                    raise _SkipAlbum("skipped album item")

        # Media post carrying an old bot ?start= link: fetch real media from old bot, keep source as preview.
        bot_links = extract_bot_start_links(items, exclude_bot=j["bot"])
        if bot_links:
            media_items, media_chat = await self._resolve_bot_media(
                j, bot_links, has_preview=True
            )
            j.update(members=members, digest=digest)
            return media_items, items, media_chat

        j.pop("bot_source", None)
        j.update(members=members, digest=digest)
        return items, items, j["src"]

    async def write(
        self,
        j,
        items,
        publish=False,
        media_messages=None,
        *,
        link_only=False,
        text_only=False,
        ready_post=False,
        media_only=False,
        caption_items=None,
        media_chat=None,
    ):
        field, chat = ("published", j["dest"]) if publish else ("uploads", j["db"])
        channel_title = (
            await self._get_channel_title(chat) if publish and link_only else None
        )
        self.store.save(j, "Publishing" if publish else "Uploading")
        try:
            if publish and ready_post:
                sent = await self._publish_ready_post(
                    j,
                    chat,
                    caption_items or items,
                    link_only=link_only,
                    channel_title=channel_title,
                )
            elif publish and text_only:
                sent = await send_text_post(
                    self.tg,
                    chat,
                    caption_items or items,
                    j["link"],
                    j["position"],
                    link_only=link_only,
                    channel_title=channel_title,
                )
            else:
                sent = await send(
                    self.tg,
                    chat,
                    items,
                    j["link"] if publish else "",
                    j["position"],
                    media_messages=media_messages,
                    allow_source_protected=self.source_client() is not self.tg,
                    link_only=publish and link_only,
                    media_only=not publish and media_only,
                    channel_title=channel_title,
                )
        except (Invalid, errors.FloodWait, errors.BadRequest, errors.Forbidden):
            self.store.save(j, "Processing", "send rejected")
            raise
        require(
            sent and all(m and getattr(m, "id", 0) > 0 for m in sent),
            "invalid sent messages",
        )
        raw_ids = [m.id for m in sent]
        if len(raw_ids) == len(set(raw_ids)) and raw_ids != sorted(raw_ids):
            sent = sorted(sent, key=lambda m: m.id)
        if publish and ready_post:
            preview_items = caption_items or items
            actual_kinds = [x[0] for x in identity(sent, chat)]
            expected_kinds = [
                x[0]
                for x in identity(
                    preview_items,
                    j["src"],
                    allow_protected=self.source_client() is not self.tg,
                )
            ]
            require(actual_kinds == expected_kinds, "invalid published preview post")
        elif publish and text_only:
            require(
                len(sent) == 1
                and sent[0]
                and sent[0].chat
                and sent[0].chat.id == chat
                and sent[0].id > 0,
                "invalid published text message",
            )
        else:
            expected = (
                identity(media_messages, j["db"])
                if media_messages is not None
                else identity(
                    items,
                    j["src"] if media_chat is None else media_chat,
                    allow_protected=self.source_client() is not self.tg,
                )
            )
            require(identity(sent, chat) == expected)
        ids = [m.id for m in sent]
        require(ids == sorted(set(ids)) and ids and min(ids) > 0, f"invalid uploaded IDs: {ids}")
        j[field] = ids
        self.store.save(
            j, "Published" if publish else "Processing", uploaded=not publish
        )

    async def upload_from_user(
        self, j, items, *, media_only=False, media_chat=None, watermark=None
    ):
        require(
            watermark or self.source_client() is not self.tg,
            "User account is not connected",
        )
        prefix = temp_prefix(getattr(self.user_session, "directory", None))
        wm_active = bool(watermark and watermark.get("enabled"))
        with tempfile.TemporaryDirectory(prefix=prefix + "transfer-") as directory:
            paths, hashes = await download(
                self.source_client(), items, directory, "source", allow_protected=True
            )
            transfer_dhashes = {}
            if wm_active:
                for idx, (item_msg, path) in enumerate(zip(items, paths, strict=True)):
                    kind, _ = media(item_msg, allow_protected=True)
                    if kind == "photo":
                        try:
                            await asyncio.to_thread(
                                apply_text_watermark,
                                path,
                                watermark["text"],
                                watermark["position"],
                            )
                            hashes[idx] = await asyncio.to_thread(file_digest, path)
                            dh, sz = await asyncio.to_thread(_dhash, path)
                            transfer_dhashes[str(idx)] = [dh, list(sz)]
                        except Exception:  # noqa: BLE001 - never block post if watermark fails
                            pass
            j["transfer_hashes"] = hashes
            if transfer_dhashes:
                j["transfer_dhashes"] = transfer_dhashes
            else:
                j.pop("transfer_dhashes", None)
            self.store.save(j, "Uploading")
            try:
                sent = await upload(
                    self.tg,
                    j["db"],
                    items,
                    paths,
                    allow_source_protected=True,
                    media_only=media_only,
                )
            except (Invalid, errors.FloodWait, errors.BadRequest, errors.Forbidden):
                j.pop("transfer_hashes", None)
                j.pop("transfer_dhashes", None)
                j.pop("upload_order", None)
                self.store.save(j, "Processing", "upload rejected")
                raise
            uploaded_identity = identity(sent, j["db"])
            expected_kinds = [
                item[0]
                for item in identity(
                    items,
                    j["src"] if media_chat is None else media_chat,
                    allow_protected=True,
                )
            ]
            actual_kinds = [item[0] for item in uploaded_identity]
            types_ok = len(actual_kinds) == len(expected_kinds) and all(
                a == b or {a, b} == {"video", "animation"}
                for a, b in zip(actual_kinds, expected_kinds)
            )
            require(
                types_ok,
                f"uploaded media type mismatch (expected {expected_kinds}, got {actual_kinds})",
            )
            # Telegram/Pyrofork can return album updates out of message-ID order; sort consistently.
            raw_ids = [message.id for message in sent]
            require(
                raw_ids and len(raw_ids) == len(set(raw_ids)) and min(raw_ids) > 0,
                f"invalid uploaded IDs: {raw_ids}",
            )
            order = sorted(range(len(sent)), key=lambda i: sent[i].id)
            if order != list(range(len(sent))):
                sent = [sent[i] for i in order]
                uploaded_identity = [uploaded_identity[i] for i in order]
                hashes = [hashes[i] for i in order]
                transfer_dhashes = {
                    str(new_i): transfer_dhashes[str(old_i)]
                    for new_i, old_i in enumerate(order)
                    if str(old_i) in transfer_dhashes
                }
                j["transfer_hashes"] = hashes
                if transfer_dhashes:
                    j["transfer_dhashes"] = transfer_dhashes
                else:
                    j.pop("transfer_dhashes", None)
                j["upload_order"] = order
            else:
                j.pop("upload_order", None)
            ids = [message.id for message in sent]
            j["uploads"] = ids
            j["uploaded_identity"] = uploaded_identity
            self.store.save(j, "Processing", uploaded=True)

    async def step(self, j):
        await self.check(j)
        items, caption_items, media_chat = await self.source(j)
        mode = self.store.get("mode", getattr(self.cfg, "mode", "preview"))
        caption_mode = self.store.get(
            "caption_mode", getattr(self.cfg, "caption_mode", "keep")
        )
        watermark = normalize_config(self.store.get("watermark"))
        is_replace = caption_mode == "replace"
        link_only = caption_mode == "link"
        bot_source = j.get("bot_source")
        is_bot_conversion = bool(bot_source)
        has_preview = bool(bot_source and bot_source.get("has_preview"))
        upload_media_only = is_replace or is_bot_conversion
        publish_ready_post = is_bot_conversion and has_preview
        publish_text_only = (is_bot_conversion and not has_preview) or (
            not is_bot_conversion and is_replace
        )
        dest_link_only = is_replace or link_only or is_bot_conversion
        if not j["uploads"]:
            require(not j["link"] and not j.get("approved"))
            j.pop("transfer_hashes", None)
            j.pop("transfer_dhashes", None)
            j.pop("upload_order", None)
            j.pop("uploaded_identity", None)
            has_db_photo = any(
                media(m, allow_protected=True)[0] == "photo" for m in items
            )
            if watermark["enabled"] and has_db_photo:
                await self.upload_from_user(
                    j,
                    items,
                    media_only=upload_media_only,
                    media_chat=media_chat,
                    watermark=watermark,
                )
            else:
                try:
                    await self.write(
                        j, items, media_only=upload_media_only, media_chat=media_chat
                    )
                except errors.BadRequest:
                    if self.source_client() is self.tg:
                        raise
                    await self.upload_from_user(
                        j, items, media_only=upload_media_only, media_chat=media_chat
                    )
        self.store.receipt(j)
        ids = j["uploads"]
        stored = await self.tg.get_messages(j["db"], ids, replies=0)
        require([m.id for m in stored] == ids)
        if j.get("transfer_hashes") is not None:
            require(identity(stored, j["db"]) == j.get("uploaded_identity"))
            upload_order = j.get("upload_order")
            check_items = (
                [items[i] for i in upload_order]
                if upload_order and len(upload_order) == len(items)
                else items
            )
            await verify_hashes(
                self.tg,
                stored,
                j["transfer_hashes"],
                temp_prefix(getattr(self.user_session, "directory", None)),
                source_client=self.source_client(),
                source_messages=check_items,
                expected_dhashes=j.get("transfer_dhashes"),
            )
        else:
            require(
                identity(stored, j["db"])
                == identity(
                    items,
                    media_chat,
                    allow_protected=self.source_client() is not self.tg,
                )
            )
        token, url = link_for(j["bot"], j["db"], ids)
        if j["link"]:
            require((token, url) == (j["token"], j["link"]))
        else:
            j.update(token=token, link=url)
        if j.get("approved") or mode == "auto":
            sched = normalize_schedule(self.store.get("schedule"))
            per_bot_dests = (self.store.get("bot_dests") or {}).get(j["bot"]) or []
            if per_bot_dests:
                ds = sched.get("dest_settings", {})
                targets = (
                    [d for d in per_bot_dests if ds.get(str(d), {}).get("enabled", True)]
                    if sched["enabled"]
                    else list(per_bot_dests)
                )
            else:
                targets = effective_targets(j["dest"], sched) if sched["enabled"] else [j["dest"]]
            primary_enabled = j["dest"] in targets
            if primary_enabled:
                await self.write(
                    j,
                    items,
                    True,
                    media_messages=stored,
                    link_only=dest_link_only,
                    text_only=publish_text_only,
                    ready_post=publish_ready_post,
                    caption_items=caption_items,
                    media_chat=media_chat,
                )
                if sched["enabled"]:
                    sched = mark_posted(sched, j["dest"])
                    self.store.set("schedule", sched)
            else:
                j["published"] = []
                self.store.save(j, "Published", "primary channel paused in /schedule")
            extra_dests = [d for d in targets if d != j["dest"]]
            if extra_dests:
                extra_done = list(j.get("extra_published", []))
                pending = list(self.store.get("scheduled_deliveries", []))
                for dest_id in extra_dests:
                    if dest_id in extra_done:
                        continue
                    allowed, _, _ = check_schedule_gate(sched, dest_id)
                    if allowed:
                        try:
                            await self._publish_extra_dest(
                                j,
                                dest_id,
                                items,
                                stored,
                                caption_items=caption_items,
                                media_chat=media_chat,
                                link_only=dest_link_only,
                                text_only=publish_text_only,
                                ready_post=publish_ready_post,
                            )
                            extra_done.append(dest_id)
                            sched = mark_posted(sched, dest_id)
                            self.store.set("schedule", sched)
                        except Exception:  # noqa: BLE001 - queue retry for extra dest without failing primary
                            if not any(
                                p.get("job_id") == j["id"] and p.get("dest") == dest_id
                                for p in pending
                            ):
                                pending.append(
                                    {
                                        "job_id": j["id"],
                                        "dest": dest_id,
                                        "link": j["link"],
                                        "link_only": bool(dest_link_only),
                                        "text_only": bool(publish_text_only),
                                        "ready_post": bool(publish_ready_post),
                                        "src": j["src"],
                                        "members": list(j.get("members", [j["mid"]])),
                                        "db": j["db"],
                                        "uploads": list(j.get("uploads", [])),
                                        "position": j["position"],
                                        "bot": j["bot"],
                                        "attempts": 0,
                                    }
                                )
                    else:
                        if not any(
                            p.get("job_id") == j["id"] and p.get("dest") == dest_id
                            for p in pending
                        ):
                            pending.append(
                                {
                                    "job_id": j["id"],
                                    "dest": dest_id,
                                    "link": j["link"],
                                    "link_only": bool(dest_link_only),
                                    "text_only": bool(publish_text_only),
                                    "ready_post": bool(publish_ready_post),
                                    "src": j["src"],
                                    "members": list(j.get("members", [j["mid"]])),
                                    "db": j["db"],
                                    "uploads": list(j.get("uploads", [])),
                                    "position": j["position"],
                                    "bot": j["bot"],
                                    "attempts": 0,
                                }
                            )
                j["extra_published"] = extra_done
                self.store.save(j, j["status"], j["reason"])
                self.store.set("scheduled_deliveries", pending)
            return
        self.store.save(j, "Processing")
        if publish_ready_post:
            await self._publish_ready_post(
                j, self.cfg.owner, caption_items, link_only=dest_link_only
            )
        elif publish_text_only:
            await send_text_post(
                self.tg,
                self.cfg.owner,
                caption_items,
                url,
                j["position"],
                link_only=dest_link_only,
            )
        else:
            await send(
                self.tg,
                self.cfg.owner,
                items,
                url,
                j["position"],
                media_messages=stored,
                allow_source_protected=self.source_client() is not self.tg,
                link_only=link_only,
            )
        self.store.save(j, "Link generated")

    async def recover_upload(self, j, ids):
        require(
            j["status"] == "Uncertain" and not j["uploads"] and not j["link"]
            and not j.get("approved") and j.get("digest"),
            "Only an unverified database upload can be recovered this way",
        )
        # Validate the exact Corning range before even fetching candidate messages.
        link_for(j["bot"], j["db"], ids)
        await self.check(j)
        items, _, media_chat = await self.source(j)
        require(len(ids) == len(items), "DB message count must match the source post")
        stored = await self.tg.get_messages(j["db"], ids, replies=0)
        require([m.id for m in stored] == ids, "DB message IDs mismatch")
        actual = identity(stored, j["db"])
        groups = {m.media_group_id for m in stored}
        require(
            len(groups) == 1 and ((None in groups) == (len(ids) == 1)),
            "DB album membership mismatch",
        )
        caption_mode = self.store.get(
            "caption_mode", getattr(self.cfg, "caption_mode", "keep")
        )
        db_captions = [str(m.caption or "") for m in stored]
        source_captions = [str(m.caption or "") for m in items]
        valid_captions = (
            db_captions in ([""] * len(items), source_captions)
            if (caption_mode == "replace" or j.get("bot_source"))
            else db_captions == source_captions
        )
        require(valid_captions, "DB captions differ from the source")
        self.store.check_recovery(
            j, ids, [int(m.date.timestamp()) if m.date else None for m in stored]
        )
        expected = identity(
            items, media_chat, allow_protected=self.source_client() is not self.tg
        )
        if j.get("transfer_hashes") is not None:
            types_ok = len(actual) == len(expected) and all(
                a[0] == b[0] or {a[0], b[0]} == {"video", "animation"}
                for a, b in zip(actual, expected)
            )
            require(
                types_ok,
                f"DB media type mismatch (expected {[x[0] for x in expected]}, got {[x[0] for x in actual]})",
            )
            upload_order = j.get("upload_order")
            check_items = (
                [items[i] for i in upload_order]
                if upload_order and len(upload_order) == len(items)
                else items
            )
            await verify_hashes(
                self.tg,
                stored,
                j["transfer_hashes"],
                temp_prefix(getattr(self.user_session, "directory", None)),
                source_client=self.source_client(),
                source_messages=check_items,
                expected_dhashes=j.get("transfer_dhashes"),
            )
            j["uploaded_identity"] = actual
        else:
            require(actual == expected, "DB media identity mismatch")
        j["uploads"] = ids
        self.store.save(j, "Queued", "Verified DB upload; preparing preview", uploaded=True)
        return summary(j)

    async def run_job(self, j):
        self.store.save(j, "Processing")
        for attempt in range(4):
            try:
                await self.step(j)
                prev_reason = self.store.get("paused_reason")
                if isinstance(prev_reason, dict) and prev_reason.get("job_id") == j["id"]:
                    self.store.set("paused_reason", None)
                break
            except _SkipAlbum as exc:
                prev_reason = self.store.get("paused_reason")
                if isinstance(prev_reason, dict) and prev_reason.get("job_id") == j["id"]:
                    self.store.set("paused_reason", None)
                self.store.save(j, "Cancelled", str(exc))
                break
            except _VerificationRequired as exc:
                j.pop("bot_source", None)
                reason = str(exc)
                prev = self.store.get("paused_reason")
                same_job = (
                    isinstance(prev, dict)
                    and prev.get("kind") == "verification"
                    and prev.get("job_id") == j["id"]
                )
                checks = int(prev.get("checks", 0)) + 1 if same_job else 1
                delay = min(120, 45 + (checks - 1) * 15)
                self.store.set("paused", True)
                self.store.set(
                    "paused_reason",
                    {
                        "kind": "verification",
                        "job_id": j["id"],
                        "reason": reason,
                        "src": j["src"],
                        "mid": j["mid"],
                        "checks": checks,
                        "next_check_at": time.time() + delay,
                        "notified": bool(prev.get("notified")) if same_job else False,
                    },
                )
                self.store.save(j, "Queued", reason)
                break
            except Exception as exc:  # noqa: BLE001 - keep queue alive and sanitize errors
                if isinstance(exc, Invalid):
                    reason = str(exc)
                elif isinstance(exc, errors.FloodWait):
                    reason = f"FloodWait ({exc.value}s)"
                else:
                    reason = type(exc).__name__
                if isinstance(exc, (TypeError, errors.PeerIdInvalid, errors.BadRequest)):
                    frame = traceback.extract_tb(exc.__traceback__)[-1]
                    reason += f" ({Path(frame.filename).name}:{frame.lineno}, {frame.name})"
                if j["status"] in ("Uploading", "Publishing"):
                    self.store.save(j, "Uncertain", j["status"] + ": " + reason)
                    break
                transient = isinstance(
                    exc, (errors.FloodWait, errors.InternalServerError, OSError)
                )
                if not transient or attempt == 3:
                    self.store.save(j, "Failed", reason)
                    break
                self.store.save(j, "Processing", reason)
                await asyncio.sleep(
                    (exc.value + 2) if isinstance(exc, errors.FloodWait) else 2**attempt
                )
        return summary(j)

    async def _publish_extra_dest(
        self,
        j,
        dest_id,
        items,
        media_messages,
        *,
        caption_items=None,
        media_chat=None,
        link_only=True,
        text_only=False,
        ready_post=False,
    ):
        await self.admin(dest_id, "me")
        channel_title = await self._get_channel_title(dest_id) if link_only else None
        if ready_post:
            return await self._publish_ready_post(
                j,
                dest_id,
                caption_items or items,
                link_only=link_only,
                channel_title=channel_title,
            )
        if text_only:
            return await send_text_post(
                self.tg,
                dest_id,
                caption_items or items,
                j["link"],
                j["position"],
                link_only=link_only,
                channel_title=channel_title,
            )
        return await send(
            self.tg,
            dest_id,
            items,
            j["link"],
            j["position"],
            media_messages=media_messages,
            allow_source_protected=self.source_client() is not self.tg,
            link_only=link_only,
            channel_title=channel_title,
        )

    async def deliver_scheduled(self):
        """Deliver one pending scheduled extra-destination post whose schedule gate is open."""
        pending = list(self.store.get("scheduled_deliveries", []))
        if not pending or self.store.get("paused"):
            return None
        sched = normalize_schedule(self.store.get("schedule"))
        for idx, item in enumerate(pending):
            dest_id = item["dest"]
            allowed, _, _ = check_schedule_gate(sched, dest_id)
            if not allowed:
                continue
            try:
                fake_job = {
                    "id": item["job_id"],
                    "link": item["link"],
                    "position": item["position"],
                    "src": item["src"],
                    "bot": item["bot"],
                    "db": item["db"],
                }
                if item.get("text_only") and item.get("link_only"):
                    await self.admin(dest_id, "me")
                    channel_title = await self._get_channel_title(dest_id)
                    text, entities = format_quoted_link_post(item["link"], channel_title)
                    kwargs = {
                        "parse_mode": enums.ParseMode.DISABLED,
                        "disable_web_page_preview": True,
                    }
                    if entities:
                        kwargs["entities"] = entities
                    await self.tg.send_message(dest_id, text, **kwargs)
                elif item.get("ready_post"):
                    source = self.source_client()
                    raw_src = await source.get_messages(
                        item["src"], item["members"], replies=0
                    )
                    src_items = raw_src if isinstance(raw_src, list) else [raw_src]
                    await self._publish_extra_dest(
                        fake_job,
                        dest_id,
                        src_items,
                        None,
                        caption_items=src_items,
                        link_only=item.get("link_only", True),
                        ready_post=True,
                    )
                else:
                    stored = await self.tg.get_messages(
                        item["db"], item["uploads"], replies=0
                    )
                    stored_list = stored if isinstance(stored, list) else [stored]
                    await self._publish_extra_dest(
                        fake_job,
                        dest_id,
                        stored_list,
                        stored_list,
                        media_chat=item["db"],
                        link_only=item.get("link_only", True),
                        text_only=item.get("text_only", False),
                    )
                pending.pop(idx)
                self.store.set("scheduled_deliveries", pending)
                sched = mark_posted(sched, dest_id)
                self.store.set("schedule", sched)
                try:
                    j = self.store.job(item["job_id"])
                    extra_done = list(j.get("extra_published", []))
                    if dest_id not in extra_done:
                        extra_done.append(dest_id)
                        j["extra_published"] = extra_done
                        self.store.save(j, j["status"], j["reason"])
                except Invalid:
                    pass
                return f"#{item['job_id']} Scheduled post published → {dest_id}\n{item['link']}"
            except errors.FloodWait as exc:
                await asyncio.sleep(min(30, int(getattr(exc, "value", 5)) + 2))
                return None
            except Exception as exc:  # noqa: BLE001 - keep queue alive and retry up to 3 times
                attempts = int(item.get("attempts", 0)) + 1
                if attempts >= 3:
                    pending.pop(idx)
                    self.store.set("scheduled_deliveries", pending)
                    detail = str(exc) if isinstance(exc, Invalid) else type(exc).__name__
                    return f"#{item['job_id']} Scheduled delivery failed → {dest_id}: {detail}"
                pending[idx] = {**item, "attempts": attempts}
                self.store.set("scheduled_deliveries", pending)
                return None
        return None

    async def tick(self):
        if self.store.get("paused"):
            return
        jobs = self.store.find("Queued", "Link generated")
        if jobs and jobs[0]["status"] == "Queued":
            return await self.run_job(jobs[0])


def summary(j):
    text = f"#{j['id']} {j['status']} @{j['bot']} → {j['dest']} {j['reason']}"
    if j["status"] == "Link generated":
        text += f"\n{j['link']}\n/confirm {j['id']} or /queue cancel"
    elif j["status"] == "Published" and j.get("link"):
        text += f"\n{j['link']}"
    return text
