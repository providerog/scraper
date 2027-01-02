"""Regression tests for bug fixes and redesigned small-caps button controls."""

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, patch

from pyrogram import Client, enums, errors, handlers, types

import app
from mapping import buttons
from media_transfer import clear_interrupted_downloads, media_options
from queue_store import Store
from user_session import UserSession


class ButtonAndFixTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(str(Path(self.tmp.name) / "queue.sqlite"))
        self.addCleanup(self.store.sql.close)
        self.env = {
            "API_ID": "1",
            "API_HASH": "fake",
            "BOT_TOKEN": "fake",
            "OWNER_ID": "1",
            "SOURCE_CHANNELS": " -1001234567890 , , ",
            "DESTINATION_CHANNEL": " -1001234567891 ",
            "CORNING_BINDINGS": " , ExampleBot:111:-1001234567892 , ",
            "LINK_POSITION": " after ",
        }
        with patch.dict(os.environ, self.env, clear=True):
            self.cfg = app.settings()

    def test_settings_strips_whitespace_and_blank_entries(self):
        self.assertEqual(self.cfg.sources, {-1001234567890})
        self.assertEqual(self.cfg.dest, -1001234567891)
        self.assertEqual(self.cfg.bindings, {"examplebot": [111, -1001234567892]})
        self.assertEqual(self.cfg.position, "after")

    def test_styled_button_labels_and_bot_suffix_commands(self):
        self.assertIn("Sources:", app.command(self.store, self.cfg, "▸ sᴇᴛᴛɪɴɢs"))
        self.assertIn("Running", app.command(self.store, self.cfg, "▸ ǫᴜᴇᴜᴇ"))
        self.assertIn("No bots", app.command(self.store, self.cfg, "▸ ғɪʟᴇʙᴏᴛs"))
        self.assertIn("/update", app.command(self.store, self.cfg, "/start@ExampleBot"))
        self.assertIn("/logout", app.command(self.store, self.cfg, "/start"))

    async def test_all_keyboards_are_serializable_with_new_style(self):
        menu_owner = app.menu_keyboard(is_owner=True)
        menu_admin = app.menu_keyboard(is_owner=False)
        login_off = app.login_keyboard(False)
        login_on = app.login_keyboard(True)
        preview = app.preview_keyboard({"id": 7, "link": "https://t.me/bot?start=abc"})
        queue_run = app.queue_keyboard(False)
        queue_pause = app.queue_keyboard(True)
        settings_owner = app.settings_keyboard(is_owner=True)
        settings_admin = app.settings_keyboard(is_owner=False)
        upd_req = app.update_keyboard("requested")
        upd_run = app.update_keyboard("running")
        upd_idle = app.update_keyboard("idle")

        for markup in (
            menu_owner,
            menu_admin,
            login_off,
            login_on,
            preview,
            queue_run,
            queue_pause,
            settings_owner,
            settings_admin,
            upd_req,
            upd_run,
            upd_idle,
        ):
            await markup.write(None)
            self.assertIsInstance(markup, types.InlineKeyboardMarkup)

        owner_cbs = [b.callback_data for row in menu_owner.inline_keyboard for b in row]
        admin_cbs = [b.callback_data for row in menu_admin.inline_keyboard for b in row]
        self.assertIn("login:menu", owner_cbs)
        self.assertIn("admin:list", owner_cbs)
        self.assertIn("update:status", owner_cbs)
        self.assertNotIn("login:menu", admin_cbs)
        self.assertNotIn("admin:list", admin_cbs)
        self.assertNotIn("update:status", admin_cbs)
        self.assertEqual(preview.inline_keyboard[0][0].text, "▸ ᴏᴘᴇɴ ʟɪɴᴋ")
        self.assertEqual(preview.inline_keyboard[1][0].callback_data, "confirm:7")
        self.assertEqual(preview.inline_keyboard[1][1].callback_data, "cancel:7")
        self.assertEqual(queue_run.inline_keyboard[0][0].callback_data, "queue:pause")
        self.assertEqual(queue_pause.inline_keyboard[0][0].callback_data, "queue:resume")
        self.assertEqual(upd_req.inline_keyboard[0][1].callback_data, "update:cancel")
        self.assertEqual(upd_idle.inline_keyboard[0][0].callback_data, "update:start")
        self.assertEqual(upd_run.inline_keyboard[0][0].callback_data, "update:status")
        self.assertEqual(login_off.inline_keyboard[0][1].callback_data, "login:qr")
        self.assertEqual(login_on.inline_keyboard[0][0].callback_data, "login:logout")
        self.assertFalse(hasattr(app, "main_keyboard"))
        self.assertTrue(any(c.command == "start" for c in app.bot_commands_menu()))
        self.assertTrue(any(c.command == "admin" for c in app.bot_commands_menu()))

    def test_audio_metadata_defaults_to_empty_strings(self):
        opts = media_options(
            "audio",
            Obj(duration=None, performer=None, title=None, file_name="dir/song.mp3"),
            Obj(has_media_spoiler=False),
        )
        self.assertEqual(opts["duration"], 0)
        self.assertEqual(opts["performer"], "")
        self.assertEqual(opts["title"], "")
        self.assertEqual(opts["file_name"], "song.mp3")

    def test_clear_interrupted_downloads_ignores_vanished_dir(self):
        with patch("media_transfer.Path.glob", return_value=[Path("/nonexistent/corning-missing")]):
            clear_interrupted_downloads("session-x")

    def test_buttons_strip_whitespace_and_reject_invalid_scheme(self):
        msg = Obj(
            reply_markup=types.InlineKeyboardMarkup(
                [
                    [
                        types.InlineKeyboardButton("OK", url="  https://example.com/a "),
                        types.InlineKeyboardButton("Bad", url="javascript:alert(1)"),
                    ]
                ]
            )
        )
        result = buttons(msg)
        self.assertEqual(len(result.inline_keyboard), 1)
        self.assertEqual(result.inline_keyboard[0][0].url, "https://example.com/a")
        self.assertEqual(len(result.inline_keyboard[0]), 1)

    async def test_logout_clears_local_session_on_remote_errors(self):
        for exc in (errors.AuthKeyUnregistered(), RuntimeError("network")):
            session = UserSession(self.tmp.name, 1, "api-hash")
            session.session_file.write_bytes(b"encrypted")
            fake = Obj(
                is_initialized=True,
                is_connected=True,
                log_out=AsyncMock(side_effect=exc),
                stop=AsyncMock(),
            )
            session.client = fake
            session.stage = "code"
            result = await session.logout()
            self.assertEqual(result, "User account disconnected.")
            self.assertFalse(session.session_file.exists())
            self.assertIsNone(session.client)
            self.assertIsNone(session.stage)
            if isinstance(exc, RuntimeError):
                fake.stop.assert_awaited_once()

    async def test_callback_query_toggle_and_confirm(self):
        class SyntheticCallback:
            def __init__(self, user_id, data):
                self.user_id = user_id
                self.data = data

        class SyntheticMessage:
            def __init__(self, user_id, text):
                self.user_id = user_id
                self.text = text

        done = asyncio.Event()
        answers, edits, sends = [], [], []

        async def start(client):
            client.is_connected = True
            client.skip_updates = True
            client.me = types.User(id=20, first_name="Bot", is_bot=True, username="ExampleBot")

            async def parse_msg(update, users, chats):
                return types.Message(
                    id=1,
                    chat=types.Chat(id=update.user_id, type=enums.ChatType.PRIVATE),
                    from_user=types.User(id=update.user_id, first_name="Owner"),
                    text=update.text,
                    outgoing=False,
                ), handlers.MessageHandler

            async def parse_cb(update, users, chats):
                async def edit_text(text, **kwargs):
                    edits.append((text, kwargs.get("reply_markup")))

                msg = Obj(
                    id=2,
                    chat=types.Chat(id=update.user_id, type=enums.ChatType.PRIVATE),
                    edit_text=edit_text,
                    delete=AsyncMock(),
                )
                return Obj(
                    id="cb1",
                    data=update.data,
                    inline_message_id=None,
                    from_user=types.User(id=update.user_id, first_name="Owner"),
                    message=msg,
                    answer=AsyncMock(side_effect=lambda *a, **kw: answers.append((update.data, a, kw))),
                ), handlers.CallbackQueryHandler

            client.dispatcher.update_parsers[SyntheticMessage] = parse_msg
            client.dispatcher.update_parsers[SyntheticCallback] = parse_cb
            await client.dispatcher.start()
            client.dispatcher.updates_queue.put_nowait((SyntheticMessage(1, "▸ ǫᴜᴇᴜᴇ"), {}, {}))
            client.dispatcher.updates_queue.put_nowait((SyntheticCallback(2, "queue:pause"), {}, {}))
            client.dispatcher.updates_queue.put_nowait((SyntheticCallback(1, "queue:pause"), {}, {}))
            client.dispatcher.updates_queue.put_nowait((SyntheticCallback(1, "queue:resume"), {}, {}))
            return client

        async def stop(client):
            client.is_connected = False
            await client.dispatcher.stop()

        async def fake_send(client, chat_id, text, **kwargs):
            sends.append((chat_id, text, kwargs.get("reply_markup")))

        async def fake_idle():
            for _ in range(50):
                if len(answers) >= 2:
                    done.set()
                    return
                await asyncio.sleep(0.05)
            raise TimeoutError("callbacks did not execute")

        with tempfile.TemporaryDirectory() as directory:
            env = {
                "API_ID": "123",
                "API_HASH": "synthetic",
                "BOT_TOKEN": "synthetic",
                "OWNER_ID": "1",
                "DATA_DIR": directory,
            }
            with (
                patch.dict(os.environ, env, clear=True),
                patch.object(Client, "start", start),
                patch.object(Client, "stop", stop),
                patch.object(Client, "send_message", fake_send),
                patch.object(app, "idle", fake_idle),
            ):
                await app.main()

        self.assertEqual(len(sends), 2)
        self.assertIn("Bot restarted and is now online", sends[0][1])
        self.assertIn("Running", sends[1][1])
        self.assertIsInstance(sends[1][2], types.InlineKeyboardMarkup)
        self.assertEqual([a[0] for a in answers], ["queue:pause", "queue:resume"])
        self.assertIn("Paused", edits[0][0])
        self.assertIn("Running", edits[1][0])
        self.assertEqual(edits[0][1].inline_keyboard[0][0].callback_data, "queue:resume")
        self.assertEqual(edits[1][1].inline_keyboard[0][0].callback_data, "queue:pause")

    def test_admin_management_and_owner_only_guards(self):
        from mapping import Invalid

        self.assertIn("No extra admins", app.command(self.store, self.cfg, "/admin list", actor_id=1))
        self.assertIn("222", app.command(self.store, self.cfg, "/admin add 222", actor_id=1))
        self.assertTrue(app.is_authorized(self.store, self.cfg, 1))
        self.assertTrue(app.is_authorized(self.store, self.cfg, 222))
        self.assertFalse(app.is_authorized(self.store, self.cfg, 333))
        self.assertIn("Admins: 1", app.command(self.store, self.cfg, "/settings", actor_id=222))
        self.assertIn("Running", app.command(self.store, self.cfg, "/queue", actor_id=222))
        for forbidden in ("/admin list", "/admin add 444", "/update", "/update status", "/login", "/logout"):
            with self.assertRaisesRegex(Invalid, "owner only"):
                app.command(self.store, self.cfg, forbidden, actor_id=222)
        with self.assertRaises(Invalid):
            app.command(self.store, self.cfg, "/admin add 1", actor_id=1)
        with self.assertRaises(Invalid):
            app.command(self.store, self.cfg, "/admin add 222", actor_id=1)
        self.assertIn("removed: 222", app.command(self.store, self.cfg, "/admin remove 222", actor_id=1))
        self.assertFalse(app.is_authorized(self.store, self.cfg, 222))
        app.command(self.store, self.cfg, "/admin add 555", actor_id=1)
        self.assertIn("removed", app.command(self.store, self.cfg, "/admin clear", actor_id=1))
        self.assertEqual(app.get_admins(self.store), [])

    async def test_pyrofork_messages_accepts_missing_topics(self):
        from pyrogram import raw, utils

        msg_list = raw.types.messages.Messages(messages=[], users=[], chats=[])
        self.assertEqual(msg_list.topics, [])
        parsed = await utils.parse_messages(None, msg_list)
        self.assertEqual(parsed, [])

    async def test_verify_hashes_handles_reencoded_photo_and_remuxed_video(self):
        from PIL import Image
        from mapping import Invalid
        from media_transfer import verify_hashes

        with tempfile.TemporaryDirectory() as tmp:
            src_img = Path(tmp) / "src.png"
            reenc_img = Path(tmp) / "db.jpg"
            wrong_img = Path(tmp) / "wrong.jpg"

            # High-contrast horizontal/vertical gradient image survives JPEG re-encoding.
            base = Image.new("RGB", (64, 64))
            for y in range(64):
                for x in range(64):
                    base.putpixel((x, y), (x * 4, y * 4, ((x + y) * 2) % 255))
            base.save(src_img, format="PNG")
            base.resize((48, 48)).save(reenc_img, format="JPEG", quality=40)

            inverted = Image.new("RGB", (64, 64))
            for y in range(64):
                for x in range(64):
                    inverted.putpixel((x, y), (255 - x * 4, 255 - y * 4, 0))
            inverted.save(wrong_img, format="JPEG", quality=80)

            class FakeDownloader:
                def __init__(self, payload_path):
                    self.payload_path = payload_path

                async def download_media(self, msg, file_name):
                    Path(file_name).write_bytes(Path(self.payload_path).read_bytes())
                    return file_name

            def photo_msg(mid):
                return types.Message(
                    id=mid,
                    chat=types.Chat(id=-1001234567892, type=enums.ChatType.CHANNEL),
                    photo=Obj(file_id=f"p-{mid}", file_unique_id=f"pu-{mid}"),
                )

            # Re-encoded JPEG photo passes via perceptual dHash + aspect ratio.
            await verify_hashes(
                FakeDownloader(reenc_img),
                [photo_msg(1)],
                ["0" * 64],
                "corning-test-",
                source_client=FakeDownloader(src_img),
                source_messages=[photo_msg(1)],
            )

            # Completely different photo is blocked.
            with self.assertRaisesRegex(Invalid, "Uploaded photo differs"):
                await verify_hashes(
                    FakeDownloader(wrong_img),
                    [photo_msg(1)],
                    ["0" * 64],
                    "corning-test-",
                    source_client=FakeDownloader(src_img),
                    source_messages=[photo_msg(1)],
                )

            # Remuxed video with matching duration + dimensions passes; mismatched duration fails.
            vid_bytes = Path(tmp) / "vid.mp4"
            vid_bytes.write_bytes(b"remuxed-video-bytes")

            def video_msg(mid, duration, width, height):
                return types.Message(
                    id=mid,
                    chat=types.Chat(id=-1001234567892, type=enums.ChatType.CHANNEL),
                    video=Obj(
                        file_id=f"v-{mid}",
                        file_unique_id=f"vu-{mid}",
                        duration=duration,
                        width=width,
                        height=height,
                    ),
                )

            await verify_hashes(
                FakeDownloader(vid_bytes),
                [video_msg(1, 120, 1280, 720)],
                ["0" * 64],
                "corning-test-",
                source_client=FakeDownloader(vid_bytes),
                source_messages=[video_msg(1, 120, 1280, 720)],
            )
            with self.assertRaisesRegex(Invalid, "Uploaded video differs"):
                await verify_hashes(
                    FakeDownloader(vid_bytes),
                    [video_msg(1, 30, 1280, 720)],
                    ["0" * 64],
                    "corning-test-",
                    source_client=FakeDownloader(vid_bytes),
                    source_messages=[video_msg(1, 120, 1280, 720)],
                )

            # Document still enforces strict SHA-256 match.
            doc_msg = types.Message(
                id=1,
                chat=types.Chat(id=-1001234567892, type=enums.ChatType.CHANNEL),
                document=Obj(file_id="d-1", file_unique_id="du-1", file_name="a.bin"),
            )
            with self.assertRaisesRegex(Invalid, "Uploaded document differs"):
                await verify_hashes(
                    FakeDownloader(vid_bytes),
                    [doc_msg],
                    ["0" * 64],
                    "corning-test-",
                    source_client=FakeDownloader(vid_bytes),
                    source_messages=[doc_msg],
                )

    async def test_auto_publish_replace_and_link_modes(self):
        from mapping import replace_links_in_caption
        from worker import Worker

        src, dest, db = -1001234567890, -1001234567891, -1001234567892
        url = "https://t.me/c/1234567890/"

        # Unit checks for replace_links_in_caption (emoji UTF-16 offsets, raw ?start= URL, TEXT_LINK, strip channel/promo URLs & mentions, no link, empty).
        new_link = "https://t.me/examplebot?start=NEW"
        m_mixed = types.Message(
            id=1,
            chat=types.Chat(id=src, type=enums.ChatType.CHANNEL),
            caption="🔥 Watch: https://t.me/oldbot?start=OLD. Click!\nJoin: https://t.me/mychannel\nBackup: @mybackup",
            caption_entities=[
                types.MessageEntity(
                    type=enums.MessageEntityType.URL, offset=10, length=29
                ),
                types.MessageEntity(
                    type=enums.MessageEntityType.TEXT_LINK,
                    offset=41,
                    length=6,
                    url="https://t.me/oldbot?start=OLD2",
                ),
                types.MessageEntity(
                    type=enums.MessageEntityType.MENTION,
                    offset=83,
                    length=9,
                ),
            ],
        )
        replaced_text, replaced_ents = replace_links_in_caption([m_mixed], new_link)
        self.assertEqual(
            replaced_text,
            f"🔥 Watch: {new_link}. Click!",
        )
        self.assertEqual(len(replaced_ents), 1)
        self.assertEqual(replaced_ents[0].type, enums.MessageEntityType.TEXT_LINK)
        self.assertEqual(replaced_ents[0].url, new_link)
        u16_click = replaced_text.encode("utf-16-le")[
            replaced_ents[0].offset * 2 : (replaced_ents[0].offset + replaced_ents[0].length) * 2
        ].decode("utf-16-le")
        self.assertEqual(u16_click, "Click!")

        m_promo_tl = types.Message(
            id=4,
            chat=types.Chat(id=src, type=enums.ChatType.CHANNEL),
            caption="Title\nJoin Channel\nhttps://t.me/oldbot?start=OLD",
            caption_entities=[
                types.MessageEntity(
                    type=enums.MessageEntityType.TEXT_LINK,
                    offset=6,
                    length=12,
                    url="https://t.me/mychannel",
                ),
            ],
        )
        tl_text, tl_ents = replace_links_in_caption([m_promo_tl], new_link)
        self.assertEqual(tl_text, f"Title\n{new_link}")
        self.assertEqual(tl_ents, [])

        m_nolink = types.Message(
            id=2,
            chat=types.Chat(id=src, type=enums.ChatType.CHANNEL),
            caption="Fresh post",
        )
        self.assertEqual(
            replace_links_in_caption([m_nolink], new_link, "after")[0],
            f"Fresh post\n\n{new_link}",
        )
        self.assertEqual(
            replace_links_in_caption([m_nolink], new_link, "before")[0],
            f"{new_link}\n\nFresh post",
        )
        m_empty = types.Message(
            id=3,
            chat=types.Chat(id=src, type=enums.ChatType.CHANNEL),
            caption="",
        )
        self.assertEqual(replace_links_in_caption([m_empty], new_link)[0], new_link)

        class FakeTG:
            def __init__(self, album=False):
                self.album = album
                self.store = {}
                self.sent_args = []
                self.text_posts = []

            async def get_chat(self, c):
                return Obj(id=c, type=enums.ChatType.CHANNEL, has_protected_content=False)

            async def get_chat_member(self, c, u):
                return Obj(
                    status=enums.ChatMemberStatus.ADMINISTRATOR,
                    privileges=Obj(can_post_messages=True),
                    user=Obj(is_bot=True, id=u, username="examplebot"),
                )

            def msg(self, c, i, file, text):
                return types.Message(
                    id=i,
                    chat=types.Chat(id=c, type=enums.ChatType.CHANNEL),
                    video=Obj(file_id=file, file_unique_id=file),
                    caption=text,
                    media_group_id=99 if self.album else None,
                    caption_entities=[
                        types.MessageEntity(
                            type=enums.MessageEntityType.BOLD, offset=0, length=4
                        )
                    ],
                    reply_markup=types.InlineKeyboardMarkup(
                        [[types.InlineKeyboardButton("Promo", url="https://example.com")]]
                    ),
                )

            async def get_messages(self, c, i, replies=0):
                if c == src:
                    return self.msg(c, i, f"vid-{i}", "Movie Link: https://t.me/oldchannel/123")
                return [self.store[c, k] for k in i]

            async def get_media_group(self, c, i):
                return [
                    self.msg(c, 1, "vid-1", "Album: https://t.me/oldchannel/124"),
                    self.msg(c, 2, "vid-2", ""),
                ]

            async def send_cached_media(self, c, file_id, **kwargs):
                self.sent_args.append((c, file_id, kwargs))
                mid = 201 + sum(chat == c for chat, _ in self.store)
                self.store[c, mid] = self.msg(c, mid, file_id, kwargs.get("caption", ""))
                return self.store[c, mid]

            async def send_media_group(self, c, parts):
                out = []
                for p in parts:
                    self.sent_args.append(
                        (c, p.media, {"caption": p.caption, "caption_entities": p.caption_entities})
                    )
                    mid = 201 + sum(chat == c for chat, _ in self.store)
                    self.store[c, mid] = self.msg(c, mid, p.media, p.caption)
                    out.append(self.store[c, mid])
                return out

            async def send_message(self, c, text, **kwargs):
                self.text_posts.append((c, text, kwargs))
                mid = 501 + len(self.text_posts)
                return types.Message(
                    id=mid,
                    chat=types.Chat(id=c, type=enums.ChatType.CHANNEL),
                    text=text,
                )

        # Default mode=auto + caption_mode=replace: media-only in DB, text-only with replaced link in DEST.
        for is_album in (False, True):
            with tempfile.TemporaryDirectory() as tmp:
                store = Store(str(Path(tmp) / "queue.sqlite"))
                self.addCleanup(store.sql.close)
                with patch.dict(os.environ, self.env, clear=True):
                    cfg = app.settings()
                self.assertEqual(cfg.mode, "auto")
                self.assertEqual(cfg.caption_mode, "replace")
                app.command(store, cfg, f"/filebot add @ExampleBot {db}", 111)
                app.command(store, cfg, "/filebot use @ExampleBot")
                tg = FakeTG(album=is_album)
                worker = Worker(tg, store, cfg)
                store.enqueue([url + "1"], cfg)
                res = await worker.tick()
                self.assertIn("Published", res)
                self.assertIn("https://t.me/examplebot?start=", res)
                db_sends = [s for s in tg.sent_args if s[0] == db]
                dest_media_sends = [s for s in tg.sent_args if s[0] == dest]
                self.assertEqual(dest_media_sends, [])
                self.assertTrue(all(s[2]["caption"] == "" for s in db_sends))
                if not is_album:
                    self.assertIsNone(db_sends[0][2]["reply_markup"])
                self.assertEqual(len(tg.text_posts), 1)
                self.assertEqual(tg.text_posts[0][0], dest)
                self.assertNotIn("oldchannel", tg.text_posts[0][1])
                self.assertTrue(
                    tg.text_posts[0][1].startswith("https://t.me/examplebot?start=")
                )
                self.assertNotIn("Album:", tg.text_posts[0][1])
                self.assertNotIn("Movie Link:", tg.text_posts[0][1])

        # Optional caption_mode=link still publishes exact media + link-only caption.
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(str(Path(tmp) / "queue.sqlite"))
            self.addCleanup(store.sql.close)
            with patch.dict(os.environ, self.env, clear=True):
                cfg = app.settings()
            app.command(store, cfg, f"/filebot add @ExampleBot {db}", 111)
            app.command(store, cfg, "/filebot use @ExampleBot")
            app.command(store, cfg, "/caption link")
            tg = FakeTG(album=False)
            worker = Worker(tg, store, cfg)
            store.enqueue([url + "1"], cfg)
            res = await worker.tick()
            self.assertIn("Published", res)
            dest_sends = [s for s in tg.sent_args if s[0] == dest]
            self.assertEqual(len(dest_sends), 1)
            self.assertEqual(len(tg.text_posts), 0)
            self.assertTrue(dest_sends[0][2]["caption"].startswith("https://t.me/examplebot?start="))

    async def test_text_only_bot_start_link_conversion(self):
        from mapping import extract_bot_start_links
        from worker import Worker

        src, dest, db, old_bot_chat = -1001234567890, -1001234567891, -1001234567892, 999888
        old_link = "https://t.me/HIPHUB_FAMP_BOT?start=Z2V0LTI1NzY1Njg2MzU0MDU2MjQ4LTI1NzY1Njg2MzU0MDU2MjQ4"
        post_text = f"🔥 Watch now:\n{old_link}\nJoin: https://t.me/mychannel"

        src_msg = types.Message(
            id=1,
            chat=types.Chat(id=src, type=enums.ChatType.CHANNEL),
            text=post_text,
        )
        self.assertEqual(
            extract_bot_start_links(src_msg),
            [("hiphub_famp_bot", "Z2V0LTI1NzY1Njg2MzU0MDU2MjQ4LTI1NzY1Njg2MzU0MDU2MjQ4")],
        )

        class FakeUser:
            is_connected = True
            is_initialized = True

            def __init__(self, send_media=True):
                self.send_media = send_media
                self.started = []

            async def get_chat(self, channel):
                return Obj(id=channel, type=enums.ChatType.CHANNEL, has_protected_content=False)

            async def get_chat_member(self, channel, who):
                return Obj(status=enums.ChatMemberStatus.MEMBER)

            async def get_chat_history(self, target, limit=1):
                if target == src:
                    yield src_msg
                    return
                if not self.started:
                    yield Obj(id=10, outgoing=False)
                    return
                if self.send_media:
                    yield types.Message(
                        id=12,
                        chat=types.Chat(id=old_bot_chat, type=enums.ChatType.BOT),
                        video=Obj(
                            file_id="old-bot-vid",
                            file_unique_id="old-bot-uniq",
                            duration=60,
                            width=1280,
                            height=720,
                        ),
                        outgoing=False,
                    )
                else:
                    yield types.Message(
                        id=12,
                        chat=types.Chat(id=old_bot_chat, type=enums.ChatType.BOT),
                        text="Please join channel first",
                        outgoing=False,
                    )

            async def send_message(self, target, text):
                self.started.append((target, text))

            async def get_messages(self, chat, ids, replies=0):
                if chat == src:
                    return src_msg
                return [
                    types.Message(
                        id=12,
                        chat=types.Chat(id=old_bot_chat, type=enums.ChatType.BOT),
                        video=Obj(
                            file_id="old-bot-vid",
                            file_unique_id="old-bot-uniq",
                            duration=60,
                            width=1280,
                            height=720,
                        ),
                    )
                ]

        class FakeBot:
            def __init__(self):
                self.db_store = {}
                self.db_uploads = []
                self.dest_posts = []

            async def get_chat(self, c):
                return Obj(id=c, type=enums.ChatType.CHANNEL, has_protected_content=False)

            async def get_chat_member(self, c, u):
                return Obj(
                    status=enums.ChatMemberStatus.ADMINISTRATOR,
                    privileges=Obj(can_post_messages=True),
                    user=Obj(is_bot=True, id=u, username="examplebot"),
                )

            async def send_cached_media(self, c, file_id, **kwargs):
                self.db_uploads.append((c, file_id, kwargs))
                m = types.Message(
                    id=77,
                    chat=types.Chat(id=c, type=enums.ChatType.CHANNEL),
                    video=Obj(
                        file_id="db-vid",
                        file_unique_id="old-bot-uniq",
                        duration=60,
                        width=1280,
                        height=720,
                    ),
                    caption=kwargs.get("caption", ""),
                )
                self.db_store[77] = m
                return m

            async def get_messages(self, c, ids, replies=0):
                return [self.db_store[i] for i in ids]

            async def send_message(self, c, text, **kwargs):
                self.dest_posts.append((c, text, kwargs))
                return types.Message(
                    id=88,
                    chat=types.Chat(id=c, type=enums.ChatType.CHANNEL),
                    text=text,
                )

        # Success case: fetches video from old bot, uploads media-only to DB, replaces ?start= link in DEST text post.
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(str(Path(tmp) / "queue.sqlite"))
            self.addCleanup(store.sql.close)
            with patch.dict(os.environ, self.env, clear=True):
                cfg = app.settings()
            app.command(store, cfg, f"/filebot add @ExampleBot {db}", 111)
            app.command(store, cfg, "/filebot use @ExampleBot")
            user = FakeUser(send_media=True)
            bot = FakeBot()
            worker = Worker(bot, store, cfg, Obj(client=user))
            store.enqueue(["https://t.me/c/1234567890/1"], cfg)
            with patch("worker.asyncio.sleep", new=AsyncMock()):
                res = await worker.tick()
            self.assertIn("Published", res)
            self.assertEqual(
                user.started,
                [("hiphub_famp_bot", "/start Z2V0LTI1NzY1Njg2MzU0MDU2MjQ4LTI1NzY1Njg2MzU0MDU2MjQ4")],
            )
            self.assertEqual(len(bot.db_uploads), 1)
            self.assertEqual(bot.db_uploads[0][0], db)
            self.assertEqual(bot.db_uploads[0][2]["caption"], "")
            self.assertEqual(len(bot.dest_posts), 1)
            self.assertEqual(bot.dest_posts[0][0], dest)
            self.assertNotIn("HIPHUB_FAMP_BOT", bot.dest_posts[0][1])
            self.assertTrue(
                bot.dest_posts[0][1].startswith("https://t.me/examplebot?start=")
            )
            self.assertNotIn("Watch now", bot.dest_posts[0][1])
            self.assertNotIn("mychannel", bot.dest_posts[0][1])
            self.assertNotIn("Join:", bot.dest_posts[0][1])
            self.assertNotIn("reply_markup", bot.dest_posts[0][2])

        # Gate case: old bot refuses / asks to join channel -> fails cleanly without uploading.
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(str(Path(tmp) / "queue.sqlite"))
            self.addCleanup(store.sql.close)
            with patch.dict(os.environ, self.env, clear=True):
                cfg = app.settings()
            app.command(store, cfg, f"/filebot add @ExampleBot {db}", 111)
            app.command(store, cfg, "/filebot use @ExampleBot")
            user = FakeUser(send_media=False)
            bot = FakeBot()
            worker = Worker(bot, store, cfg, Obj(client=user))
            store.enqueue(["https://t.me/c/1234567890/1"], cfg)
            real_loop = asyncio.get_running_loop()
            ticks = {"n": 0}

            def fast_time():
                ticks["n"] += 10
                return ticks["n"]

            with (
                patch("worker.asyncio.sleep", new=AsyncMock()),
                patch.object(real_loop, "time", side_effect=fast_time),
            ):
                res = await worker.tick()
            self.assertIn("did not send media directly", res)
            self.assertEqual(bot.db_uploads, [])
            self.assertEqual(bot.dest_posts, [])

    async def test_media_post_with_bot_start_link_conversion(self):
        from pyrogram import errors
        from mapping import Invalid, extract_bot_start_links
        from worker import Worker

        src, dest, db, old_bot_chat = -1001234567890, -1001234567891, -1001234567892, 999888
        old_link = "https://t.me/HIPHUB_FAMP_BOT?start=Z2V0LTI1NzY1Njg2MzU0MDU2MjQ4LTI1NzY1Njg2MzU0MDU2MjQ4"
        other_link = "https://t.me/OTHER_FILE_BOT?start=OTk5"

        # Self-bot exclusion and inline button extraction.
        self_msg = types.Message(
            id=10,
            chat=types.Chat(id=src, type=enums.ChatType.CHANNEL),
            caption=f"Already ours: https://t.me/ExampleBot?start=ABC",
        )
        self.assertEqual(extract_bot_start_links(self_msg, exclude_bot="examplebot"), [])

        btn_only_msg = types.Message(
            id=1,
            chat=types.Chat(id=src, type=enums.ChatType.CHANNEL),
            photo=Obj(file_id="preview-photo", file_unique_id="preview-uniq"),
            caption="🔥 Full video inside!",
            reply_markup=types.InlineKeyboardMarkup(
                [
                    [types.InlineKeyboardButton("Watch Now", url=old_link)],
                    [types.InlineKeyboardButton("Join Channel", url="https://t.me/mychannel")],
                ]
            ),
        )
        self.assertEqual(
            extract_bot_start_links(btn_only_msg, exclude_bot="examplebot"),
            [("hiphub_famp_bot", "Z2V0LTI1NzY1Njg2MzU0MDU2MjQ4LTI1NzY1Njg2MzU0MDU2MjQ4")],
        )

        # Bare t.me link (without https://) also detected.
        bare_msg = types.Message(
            id=12,
            chat=types.Chat(id=src, type=enums.ChatType.CHANNEL),
            caption="Watch: t.me/HIPHUB_FAMP_BOT?start=XYZ123",
        )
        self.assertEqual(
            extract_bot_start_links(bare_msg, exclude_bot="examplebot"),
            [("hiphub_famp_bot", "XYZ123")],
        )

        def make_src_msg(caption_text, markup=None):
            return types.Message(
                id=1,
                chat=types.Chat(id=src, type=enums.ChatType.CHANNEL),
                photo=Obj(file_id="preview-photo", file_unique_id="preview-uniq"),
                caption=caption_text,
                caption_entities=[
                    types.MessageEntity(
                        type=enums.MessageEntityType.BOLD, offset=0, length=4
                    )
                ],
                reply_markup=markup,
            )

        bot_fetched_media = types.Message(
            id=50,
            chat=types.Chat(id=old_bot_chat, type=enums.ChatType.BOT),
            video=Obj(
                file_id="real-bot-vid",
                file_unique_id="real-bot-vid-uniq",
                duration=90,
                width=1280,
                height=720,
            ),
            caption="Auto delete in 10 min",
            outgoing=False,
        )

        class FakeUser:
            is_connected = True
            is_initialized = True

            def __init__(self, src_post):
                self.src_post = src_post
                self.started = []
                self.downloads = []

            async def get_chat(self, channel):
                return Obj(id=channel, type=enums.ChatType.CHANNEL, has_protected_content=False)

            async def get_chat_member(self, channel, who):
                return Obj(status=enums.ChatMemberStatus.MEMBER)

            async def get_chat_history(self, target, limit=1):
                if target == src:
                    yield self.src_post
                    return
                if not self.started:
                    yield Obj(id=10, outgoing=False)
                    return
                yield bot_fetched_media

            async def send_message(self, target, text):
                self.started.append((target, text))

            async def get_messages(self, chat, ids, replies=0):
                if chat == src:
                    return self.src_post
                return [bot_fetched_media]

            async def download_media(self, msg, file_name):
                self.downloads.append((msg.id, file_name))
                Path(file_name).write_bytes(b"preview-bytes")
                return file_name

        class FakeBot:
            def __init__(self, fail_dest_cached=False):
                self.fail_dest_cached = fail_dest_cached
                self.db_store = {}
                self.db_uploads = []
                self.dest_cached = []
                self.dest_uploaded = []
                self.dest_text = []

            async def get_chat(self, c):
                return Obj(id=c, type=enums.ChatType.CHANNEL, has_protected_content=False)

            async def get_chat_member(self, c, u):
                return Obj(
                    status=enums.ChatMemberStatus.ADMINISTRATOR,
                    privileges=Obj(can_post_messages=True),
                    user=Obj(is_bot=True, id=u, username="examplebot"),
                )

            async def send_cached_media(self, c, file_id, **kwargs):
                if c == db:
                    self.db_uploads.append((c, file_id, kwargs))
                    m = types.Message(
                        id=77,
                        chat=types.Chat(id=c, type=enums.ChatType.CHANNEL),
                        video=Obj(
                            file_id="db-real-vid",
                            file_unique_id="real-bot-vid-uniq",
                            duration=90,
                            width=1280,
                            height=720,
                        ),
                        caption=kwargs.get("caption", ""),
                    )
                    self.db_store[77] = m
                    return m
                if self.fail_dest_cached:
                    raise errors.BadRequest("file reference expired")
                self.dest_cached.append((c, file_id, kwargs))
                return types.Message(
                    id=88,
                    chat=types.Chat(id=c, type=enums.ChatType.CHANNEL),
                    photo=Obj(file_id="dest-photo", file_unique_id="preview-uniq"),
                    caption=kwargs.get("caption", ""),
                )

            async def send_photo(self, c, path, **kwargs):
                self.dest_uploaded.append((c, path, kwargs))
                return types.Message(
                    id=89,
                    chat=types.Chat(id=c, type=enums.ChatType.CHANNEL),
                    photo=Obj(file_id="dest-reup-photo", file_unique_id="dest-new-uniq"),
                    caption=kwargs.get("caption", ""),
                )

            async def get_messages(self, c, ids, replies=0):
                return [self.db_store[i] for i in ids]

            async def send_message(self, c, text, **kwargs):
                self.dest_text.append((c, text, kwargs))
                return types.Message(
                    id=90,
                    chat=types.Chat(id=c, type=enums.ChatType.CHANNEL),
                    text=text,
                )

        # 1. Media preview post with old ?start= link in caption AND button:
        #    DB gets ONLY the bot's returned video (no junk caption), DEST gets the ready-made preview photo post.
        markup = types.InlineKeyboardMarkup(
            [
                [types.InlineKeyboardButton("Watch Now", url=old_link)],
                [types.InlineKeyboardButton("Join Channel", url="https://t.me/mychannel")],
            ]
        )
        src_post = make_src_msg(
            f"Movie Title\n{old_link}\nJoin: https://t.me/mychannel",
            markup=markup,
        )
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(str(Path(tmp) / "queue.sqlite"))
            self.addCleanup(store.sql.close)
            with patch.dict(os.environ, self.env, clear=True):
                cfg = app.settings()
            app.command(store, cfg, f"/filebot add @ExampleBot {db}", 111)
            app.command(store, cfg, "/filebot use @ExampleBot")
            user = FakeUser(src_post)
            bot = FakeBot(fail_dest_cached=False)
            worker = Worker(bot, store, cfg, Obj(client=user))
            store.enqueue(["https://t.me/c/1234567890/1"], cfg)
            with patch("worker.asyncio.sleep", new=AsyncMock()):
                res = await worker.tick()
            self.assertIn("Published", res)
            self.assertEqual(
                user.started,
                [("hiphub_famp_bot", "/start Z2V0LTI1NzY1Njg2MzU0MDU2MjQ4LTI1NzY1Njg2MzU0MDU2MjQ4")],
            )
            self.assertEqual(len(bot.db_uploads), 1)
            self.assertEqual(bot.db_uploads[0][1], "real-bot-vid")
            self.assertEqual(bot.db_uploads[0][2]["caption"], "")
            self.assertEqual(len(bot.dest_text), 0)
            self.assertEqual(len(bot.dest_cached), 1)
            dest_file_id, dest_kwargs = bot.dest_cached[0][1], bot.dest_cached[0][2]
            self.assertEqual(dest_file_id, "preview-photo")
            self.assertTrue(
                dest_kwargs["caption"].startswith("https://t.me/examplebot?start=")
            )
            self.assertNotIn("HIPHUB_FAMP_BOT", dest_kwargs["caption"])
            self.assertNotIn("Movie Title", dest_kwargs["caption"])
            self.assertNotIn("mychannel", dest_kwargs["caption"])
            self.assertNotIn("Join:", dest_kwargs["caption"])
            self.assertIsNone(dest_kwargs["reply_markup"])

        # 2. Protected/uncached preview photo fallback + button-only ?start= link (caption is strictly the new link, no buttons).
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(str(Path(tmp) / "queue.sqlite"))
            self.addCleanup(store.sql.close)
            with patch.dict(os.environ, self.env, clear=True):
                cfg = app.settings()
            app.command(store, cfg, f"/filebot add @ExampleBot {db}", 111)
            app.command(store, cfg, "/filebot use @ExampleBot")
            user = FakeUser(btn_only_msg)
            bot = FakeBot(fail_dest_cached=True)
            worker = Worker(bot, store, cfg, Obj(client=user))
            store.enqueue(["https://t.me/c/1234567890/1"], cfg)
            with patch("worker.asyncio.sleep", new=AsyncMock()):
                res = await worker.tick()
            self.assertIn("Published", res)
            self.assertEqual(len(bot.db_uploads), 1)
            self.assertEqual(bot.db_uploads[0][1], "real-bot-vid")
            self.assertEqual(len(bot.dest_uploaded), 1)
            up_kwargs = bot.dest_uploaded[0][2]
            self.assertTrue(
                up_kwargs["caption"].startswith("https://t.me/examplebot?start=")
            )
            self.assertNotIn("Full video inside", up_kwargs["caption"])
            self.assertIsNone(up_kwargs["reply_markup"])

        # 3. Multiple distinct old bot ?start= links: tries next link automatically if first fails.
        multi_post = make_src_msg(f"{other_link}\n{old_link}")
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(str(Path(tmp) / "queue.sqlite"))
            self.addCleanup(store.sql.close)
            with patch.dict(os.environ, self.env, clear=True):
                cfg = app.settings()
            app.command(store, cfg, f"/filebot add @ExampleBot {db}", 111)
            app.command(store, cfg, "/filebot use @ExampleBot")
            user = FakeUser(multi_post)
            bot = FakeBot()
            worker = Worker(bot, store, cfg, Obj(client=user))

            async def selective_fetch(bot_name, payload, **kwargs):
                if bot_name == "other_file_bot":
                    raise Invalid("@other_file_bot did not send media directly")
                return [bot_fetched_media]

            store.enqueue(["https://t.me/c/1234567890/1"], cfg)
            with patch.object(worker, "fetch_from_bot", side_effect=selective_fetch):
                res = await worker.tick()
            self.assertIn("Published", res)
            self.assertEqual(len(bot.db_uploads), 1)
            self.assertEqual(bot.db_uploads[0][1], "real-bot-vid")
            self.assertTrue(
                bot.dest_cached[0][2]["caption"].startswith("https://t.me/examplebot?start=")
            )

    def test_chunk_media_indices_and_large_link_for(self):
        from mapping import chunk_media_indices, link_for

        # 12 videos split cleanly into [0..9] and [10..11].
        self.assertEqual(
            chunk_media_indices(["video"] * 12),
            [list(range(10)), [10, 11]],
        )
        # Mixed incompatible types split cleanly without losing order.
        self.assertEqual(
            chunk_media_indices(["photo", "video", "document", "document", "animation", "audio"]),
            [[0, 1], [2, 3], [4], [5]],
        )
        # link_for accepts >10 (up to 100) contiguous DB messages.
        token, url = link_for("corning1_bot", -1001234567892, list(range(101, 126)))
        self.assertTrue(token and url.startswith("https://t.me/corning1_bot?start="))
        # /settings and startup include BUILD_VERSION.
        self.assertIn(app.BUILD_VERSION, app.command(self.store, self.cfg, "/settings"))

    def test_banners_html_and_credits(self):
        for key in ("home", "settings", "queue", "admin", "login"):
            self.assertTrue((app.ASSETS_DIR / f"{key}.jpg").is_file(), f"missing {key}.jpg")
        self.assertEqual(app.banner_for_command("/start"), "home")
        self.assertEqual(app.banner_for_command("/settings"), "settings")
        self.assertEqual(app.banner_for_command("/queue"), "queue")
        self.assertEqual(app.banner_for_command("/batch"), "queue")
        self.assertEqual(app.banner_for_command("/login"), "login")
        self.assertEqual(app.banner_for_command("/admin"), "admin")
        self.assertIsNone(app.banner_for_command("https://t.me/c/1234567890/1"))

        styled = app.format_ui_html("Build: v2.5\nUse /start <ok> & enjoy", "home")
        self.assertIn("<b>✦ ᴄᴏʀɴɪɴɢ ᴄᴏɴᴛʀᴏʟ ʜᴜʙ</b>", styled)
        self.assertIn("<b>Build</b>: v2.5", styled)
        self.assertIn("<code>/start</code>", styled)
        self.assertIn("&lt;ok&gt; &amp; enjoy", styled)
        self.assertIn("@bob_legendd", styled)
        self.assertIn("ᴀᴋᴀ ᴘʀᴏᴠɪᴅᴇʀ", styled)

    def test_filebot_remove_clears_binding_for_readd(self):
        from mapping import Invalid

        app.command(self.store, self.cfg, "/filebot add @Meloni_robot -1001111111111", 555)
        app.command(self.store, self.cfg, "/filebot use @Meloni_robot")
        with self.assertRaises(Invalid) as ctx:
            app.command(self.store, self.cfg, "/filebot add @Meloni_robot -1003992019843", 555)
        self.assertIn("run /filebot remove @meloni_robot first", str(ctx.exception))

        # Remove clears both bots list and cfg.bindings, allowing re-add with a new DB channel.
        app.command(self.store, self.cfg, "/filebot remove @Meloni_robot")
        self.assertNotIn("meloni_robot", self.store.get("bots", {}))
        self.assertNotIn("meloni_robot", self.cfg.bindings)
        self.assertIsNone(self.store.get("selected"))

        app.command(self.store, self.cfg, "/filebot add @Meloni_robot -1003992019843", 555)
        self.assertEqual(self.cfg.bindings["meloni_robot"], [555, -1003992019843])

        # Also recovers stale binding already removed from bots list (older version bug).
        self.store.set("bots", {})
        app.command(self.store, self.cfg, "/filebot remove @Meloni_robot")
        self.assertNotIn("meloni_robot", self.cfg.bindings)

        # Shorthand: /Filebot add botusername db_id dest_id (no @, sets destination & auto-selects bot).
        res = app.command(
            self.store,
            self.cfg,
            "/Filebot add Meloni_robot -1003992019843 -1004444444444",
            555,
        )
        self.assertEqual(self.cfg.bindings["meloni_robot"], [555, -1003992019843])
        self.assertEqual(self.cfg.dest, -1004444444444)
        self.assertEqual(self.store.get("selected"), "meloni_robot")
        self.assertIn("*@meloni_robot -1003992019843", res)
        self.assertIn("Destination: -1004444444444", res)

    async def test_db_photo_watermark_and_command(self):
        from PIL import Image
        from media_transfer import _dhash, file_digest, verify_hashes
        from watermark import apply_text_watermark

        # Command lifecycle.
        self.assertIn("OFF", app.command(self.store, self.cfg, "/watermark"))
        self.assertIn("ON (@FreeDish1, bottom-right)", app.command(self.store, self.cfg, "/watermark @FreeDish1"))
        self.assertIn("top-left", app.command(self.store, self.cfg, "/watermark pos top-left"))
        self.assertEqual(app.command(self.store, self.cfg, "/watermark off"), "Watermark: OFF")
        self.assertIn("ON (@FreeDish1, top-left)", app.command(self.store, self.cfg, "/watermark on"))
        self.assertIn("Watermark: ON (@FreeDish1, top-left)", app.command(self.store, self.cfg, "/settings"))
        self.assertEqual(app.banner_for_command("/watermark @FreeDish1"), "settings")

        # Image rendering actually changes corner pixels and preserves dimensions.
        with tempfile.TemporaryDirectory() as tmp:
            img_path = Path(tmp) / "sample.jpg"
            Image.new("RGB", (640, 360), (40, 90, 180)).save(img_path, format="JPEG", quality=95)
            before_sha = file_digest(img_path)
            apply_text_watermark(img_path, "@FreeDish1", "bottom-right")
            after_sha = file_digest(img_path)
            self.assertNotEqual(before_sha, after_sha)
            with Image.open(img_path) as out:
                self.assertEqual(out.size, (640, 360))

            # verify_hashes uses expected_dhashes directly without calling source_client.
            recompressed = Path(tmp) / "recomp.jpg"
            with Image.open(img_path) as out:
                out.save(recompressed, format="JPEG", quality=60)
            dh, sz = _dhash(img_path)
            msg = types.Message(
                id=5,
                chat=types.Chat(id=-1001, type=enums.ChatType.CHANNEL),
                photo=Obj(file_id="p1", file_unique_id="u1"),
            )

            class FakeBot:
                async def download_media(self, m, file_name):
                    Path(file_name).write_bytes(recompressed.read_bytes())
                    return file_name

            await verify_hashes(
                FakeBot(),
                [msg],
                ["different-bytes-hash"],
                "test-wm-",
                expected_dhashes={"0": [dh, list(sz)]},
            )

    async def test_out_of_order_uploaded_ids_and_peer_id_recovery(self):
        from pyrogram import errors
        from worker import Worker

        src, dest, db = -1009000000001, -1009000000002, -1009000000003

        class PeerFakeBot:
            def __init__(self):
                self.resolved = False
                self.got_users = []

            async def get_chat(self, c):
                return Obj(id=c, type=enums.ChatType.CHANNEL, has_protected_content=False)

            async def get_users(self, username):
                self.got_users.append(username)
                self.resolved = True
                return Obj(id=555, is_bot=True, username="meloni_robot")

            async def get_chat_member(self, c, u):
                if c == db and u == 555 and not self.resolved:
                    raise errors.PeerIdInvalid()
                return Obj(
                    status=enums.ChatMemberStatus.ADMINISTRATOR,
                    privileges=Obj(can_post_messages=True),
                    user=Obj(is_bot=True, id=u, username="meloni_robot"),
                )

            async def send_media_group(self, c, parts):
                # Simulate Telegram/Pyrofork returning album IDs out of order: [102, 101].
                return [
                    types.Message(
                        id=102,
                        chat=types.Chat(id=c, type=enums.ChatType.CHANNEL),
                        video=Obj(file_id="up2", file_unique_id="u2", duration=10, width=640, height=360),
                    ),
                    types.Message(
                        id=101,
                        chat=types.Chat(id=c, type=enums.ChatType.CHANNEL),
                        video=Obj(file_id="up1", file_unique_id="u1", duration=10, width=640, height=360),
                    ),
                ]

        class FakeUser:
            is_connected = True
            is_initialized = True

            async def get_chat(self, c):
                return Obj(id=c, type=enums.ChatType.CHANNEL, has_protected_content=False)

            async def get_chat_member(self, c, u):
                return Obj(status=enums.ChatMemberStatus.MEMBER)

            async def get_chat_history(self, c, limit=1):
                if False:
                    yield None

            async def download_media(self, m, file_name):
                Path(file_name).write_bytes(b"v-" + str(m.id).encode())
                return file_name

        with tempfile.TemporaryDirectory() as tmp:
            store = Store(str(Path(tmp) / "queue.sqlite"))
            self.addCleanup(store.sql.close)
            with patch.dict(os.environ, self.env, clear=True):
                cfg = app.settings()
            app.set_routes(store, cfg, sources=[src])
            app.command(store, cfg, f"/filebot add @Meloni_robot {db} {dest}", 555)
            bot = PeerFakeBot()
            worker = Worker(bot, store, cfg, Obj(client=FakeUser()))
            j = {
                "id": 32,
                "src": src,
                "mid": 1,
                "members": [1, 2],
                "bot": "meloni_robot",
                "uid": 555,
                "db": db,
                "dest": dest,
                "position": "after",
                "uploads": [],
                "published": [],
                "token": None,
                "link": None,
                "digest": "abc",
            }
            store.save(j, "Queued")
            await worker.check(j)
            self.assertEqual(bot.got_users, ["meloni_robot"])

            items = [
                types.Message(
                    id=1,
                    chat=types.Chat(id=src, type=enums.ChatType.CHANNEL),
                    video=Obj(file_id="s1", file_unique_id="su1", duration=10, width=640, height=360),
                ),
                types.Message(
                    id=2,
                    chat=types.Chat(id=src, type=enums.ChatType.CHANNEL),
                    video=Obj(file_id="s2", file_unique_id="su2", duration=10, width=640, height=360),
                ),
            ]
            await worker.upload_from_user(j, items, media_only=True)
            self.assertEqual(j["uploads"], [101, 102])
            self.assertEqual(j["upload_order"], [1, 0])
            self.assertEqual([x[1] for x in j["uploaded_identity"]], ["u1", "u2"])

    def test_prepare_bot_session_persists_and_invalidates_on_token_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            session_file = data_dir / "automation.session"
            journal_file = data_dir / "automation.session-journal"

            app.prepare_bot_session(data_dir, 12345, "token-A")
            session_file.write_bytes(b"session-a")
            journal_file.write_bytes(b"journal-a")

            # Same API_ID + BOT_TOKEN keeps existing session intact.
            app.prepare_bot_session(data_dir, 12345, "token-A")
            self.assertTrue(session_file.exists())
            self.assertEqual(session_file.read_bytes(), b"session-a")

            # Changing BOT_TOKEN removes stale session files.
            app.prepare_bot_session(data_dir, 12345, "token-B")
            self.assertFalse(session_file.exists())
            self.assertFalse(journal_file.exists())

    def test_batch_range_command_and_menu_update(self):
        from mapping import Invalid
        from queue_store import expand_batch_links

        links = expand_batch_links(
            "https://t.me/c/1234567890/4743",
            "https://t.me/c/1234567890/4799",
        )
        self.assertEqual(len(links), 57)
        self.assertEqual(links[0], "https://t.me/c/1234567890/4743")
        self.assertEqual(links[-1], "https://t.me/c/1234567890/4799")

        # Reversed order auto-swaps cleanly.
        self.assertEqual(
            expand_batch_links(
                "https://t.me/c/1234567890/5", "https://t.me/c/1234567890/3"
            ),
            [
                "https://t.me/c/1234567890/3",
                "https://t.me/c/1234567890/4",
                "https://t.me/c/1234567890/5",
            ],
        )

        # Different channels or oversized range rejected.
        with self.assertRaises(Invalid):
            expand_batch_links(
                "https://t.me/c/1234567890/1", "https://t.me/c/9999999999/5"
            )
        with self.assertRaises(Invalid):
            expand_batch_links(
                "https://t.me/c/1234567890/1", "https://t.me/c/1234567890/600"
            )

        # /batch works with newlines too and summarizes large queues concisely.
        app.command(self.store, self.cfg, "/filebot add @ExampleBot -1001234567892", 111)
        app.command(self.store, self.cfg, "/filebot use @ExampleBot")
        res = app.command(
            self.store,
            self.cfg,
            "/batch\nhttps://t.me/c/1234567890/4743\nhttps://t.me/c/1234567890/4799",
        )
        self.assertEqual(res, "Queued 57 jobs (#1–#57)")
        self.assertEqual(len(self.store.find("Queued")), 57)

        cmds = {c.command for c in app.bot_commands_menu()}
        self.assertIn("batch", cmds)
        self.assertNotIn("confirm", cmds)
        self.assertNotIn("preview", cmds)

    def test_source_ids_from_links_and_startup_message(self):
        self.assertEqual(
            app.source_ids_from_links(
                [
                    "https://t.me/c/3664590902/10",
                    "https://t.me/c/3664590902/11?single",
                    "https://t.me/c/3664590903/5",
                ]
            ),
            [-1003664590902, -1003664590903],
        )
        self.assertIsNone(app.source_ids_from_links(["https://t.me/c/1/2", "not-a-link"]))
        msg = app.startup_message(
            Obj(me=Obj(username="MyCtrlBot")),
            self.store,
            self.cfg,
            Obj(client=Obj(is_initialized=True)),
        )
        self.assertIn("Bot restarted and is now online (@MyCtrlBot).", msg)
        self.assertIn("IST", msg)
        self.assertIn("User session: Active", msg)
        self.assertIn("Admins: 0", msg)

    async def test_auto_fetch_source_and_dynamic_admin_dispatch(self):
        from test_user_source import Reader

        class SyntheticMessage:
            def __init__(self, user_id, text):
                self.user_id = user_id
                self.text = text

        sends = []
        done = asyncio.Event()

        class Session:
            def __init__(self):
                self.client = Reader()
                self.stage = None

            async def restore(self):
                return True

            async def close(self):
                pass

        async def start(client):
            client.is_connected = True
            client.skip_updates = True
            client.me = types.User(id=20, first_name="Bot", is_bot=True, username="ExampleBot")

            async def parse(update, users, chats):
                return types.Message(
                    id=1,
                    chat=types.Chat(id=update.user_id, type=enums.ChatType.PRIVATE),
                    from_user=types.User(id=update.user_id, first_name="User"),
                    text=update.text,
                    outgoing=False,
                ), handlers.MessageHandler

            client.dispatcher.update_parsers[SyntheticMessage] = parse
            await client.dispatcher.start()
            for msg in (
                SyntheticMessage(2, "/settings"),
                SyntheticMessage(1, "/admin add 2"),
                SyntheticMessage(2, "/login"),
                SyntheticMessage(2, "https://t.me/c/3664590902/1"),
            ):
                client.dispatcher.updates_queue.put_nowait((msg, {}, {}))
                await asyncio.sleep(0.05)
            return client

        async def stop(client):
            client.is_connected = False
            await client.dispatcher.stop()

        async def fake_send(client, chat_id, text, **kwargs):
            sends.append((chat_id, text))
            if len(sends) >= 4:
                done.set()

        async def fake_idle():
            await asyncio.wait_for(done.wait(), timeout=5)

        with tempfile.TemporaryDirectory() as directory:
            store = Store(str(Path(directory) / "queue.sqlite"))
            store.set("bots", {"examplebot": [111, -1001234567892]})
            store.set("selected", "examplebot")
            store.set(
                "routes",
                {
                    "sources": [],
                    "dest": -1001234567891,
                    "bindings": {"examplebot": [111, -1001234567892]},
                    "position": "after",
                },
            )
            store.sql.close()
            env = {
                "API_ID": "123",
                "API_HASH": "synthetic",
                "BOT_TOKEN": "synthetic",
                "OWNER_ID": "1",
                "DATA_DIR": directory,
            }
            with (
                patch.dict(os.environ, env, clear=True),
                patch.object(app, "UserSession", return_value=Session()),
                patch.object(Client, "start", start),
                patch.object(Client, "stop", stop),
                patch.object(Client, "send_message", fake_send),
                patch.object(app, "idle", fake_idle),
            ):
                await app.main()

        startup = [m for m in sends if m[0] == 1 and "Bot restarted and is now online" in m[1]]
        replies = [m for m in sends if "Bot restarted and is now online" not in m[1]]
        self.assertEqual(len(startup), 1)
        self.assertEqual(replies[0][0], 1)
        self.assertIn("Authorized admin added: 2", replies[0][1])
        self.assertEqual(replies[1][0], 2)
        self.assertIn("owner only", replies[1][1])
        self.assertEqual(replies[2][0], 2)
        self.assertIn("#1", replies[2][1])
        self.assertIn("Auto-added source(s)</b>: -1003664590902", replies[2][1])

    async def test_verification_pause_resume_and_retry_flow(self):
        from worker import Worker

        src, dest, db, old_bot_chat = -1001234567890, -1001234567891, -1001234567892, 999888
        old_link = "https://t.me/GATE_BOT?start=Z2V0LTEyMw"
        src_msg = types.Message(
            id=5,
            chat=types.Chat(id=src, type=enums.ChatType.CHANNEL),
            text=old_link,
        )

        class FakeUser:
            is_connected = True
            is_initialized = True

            def __init__(self):
                self.verified = False
                self.started = []
                self.last_msg = types.Message(
                    id=1,
                    chat=types.Chat(id=old_bot_chat, type=enums.ChatType.BOT),
                    text="hi",
                    outgoing=False,
                )
                self.next_id = 2

            async def get_chat(self, channel):
                return Obj(id=channel, type=enums.ChatType.CHANNEL, has_protected_content=False)

            async def get_chat_member(self, channel, who):
                return Obj(status=enums.ChatMemberStatus.MEMBER)

            async def get_chat_history(self, target, limit=1):
                if target == src:
                    yield src_msg
                    return
                yield self.last_msg

            async def send_message(self, target, text):
                self.started.append((target, text))
                mid = self.next_id
                self.next_id += 1
                if not self.verified:
                    self.last_msg = types.Message(
                        id=mid,
                        chat=types.Chat(id=old_bot_chat, type=enums.ChatType.BOT),
                        text="Verify token to continue",
                        outgoing=False,
                    )
                else:
                    self.last_msg = types.Message(
                        id=mid,
                        chat=types.Chat(id=old_bot_chat, type=enums.ChatType.BOT),
                        photo=Obj(file_id="v-photo", file_unique_id="v-uniq"),
                        outgoing=False,
                    )

            async def get_messages(self, chat, ids, replies=0):
                if chat == src:
                    return src_msg
                return [self.last_msg]

        class FakeBot:
            def __init__(self):
                self.db_store = {}
                self.dest_posts = []

            async def get_chat(self, c):
                return Obj(id=c, type=enums.ChatType.CHANNEL, has_protected_content=False)

            async def get_chat_member(self, c, u):
                return Obj(
                    status=enums.ChatMemberStatus.ADMINISTRATOR,
                    privileges=Obj(can_post_messages=True),
                    user=Obj(is_bot=True, id=u, username="examplebot"),
                )

            async def send_cached_media(self, c, file_id, **kwargs):
                m = types.Message(
                    id=44,
                    chat=types.Chat(id=c, type=enums.ChatType.CHANNEL),
                    photo=Obj(file_id="db-photo", file_unique_id="v-uniq"),
                    caption=kwargs.get("caption", ""),
                )
                self.db_store[44] = m
                return m

            async def get_messages(self, c, ids, replies=0):
                return [self.db_store[i] for i in ids]

            async def send_message(self, c, text, **kwargs):
                self.dest_posts.append((c, text))
                return types.Message(
                    id=88, chat=types.Chat(id=c, type=enums.ChatType.CHANNEL), text=text
                )

        app.command(self.store, self.cfg, f"/filebot add @ExampleBot {db}", 111)
        app.command(self.store, self.cfg, "/filebot use @ExampleBot")
        self.store.enqueue(["https://t.me/c/1234567890/5"], self.cfg)
        user = FakeUser()
        bot = FakeBot()
        worker = Worker(bot, self.store, self.cfg, Obj(client=user))
        real_loop = asyncio.get_running_loop()
        ticks = {"n": 0}

        def fast_time():
            ticks["n"] += 15
            return ticks["n"]

        with (
            patch("worker.asyncio.sleep", new=AsyncMock()),
            patch.object(real_loop, "time", side_effect=fast_time),
        ):
            res1 = await worker.tick()
        self.assertIn("Queued", res1)
        self.assertIn("did not send media directly", res1)
        self.assertTrue(self.store.get("paused"))
        pr = self.store.get("paused_reason")
        self.assertEqual(pr["kind"], "verification")
        self.assertEqual(pr["checks"], 1)
        self.assertFalse(pr["notified"])
        self.assertGreater(pr["next_check_at"], 0)
        self.assertEqual(self.store.job(1)["status"], "Queued")
        self.assertIsNone(self.store.job(1).get("bot_source"))
        self.assertEqual(bot.dest_posts, [])

        # While paused, tick() does nothing.
        self.assertIsNone(await worker.tick())

        # Simulating automatic wake-up after user completes verification (no button click!).
        user.verified = True
        self.store.set("paused", False)
        with patch("worker.asyncio.sleep", new=AsyncMock()):
            res2 = await worker.tick()
        self.assertIn("Published", res2)
        self.assertIsNone(self.store.get("paused_reason"))
        self.assertEqual(len(bot.dest_posts), 1)
        self.assertEqual(len(user.started), 2)

    async def test_batch_stats_retry_failed_and_watch_command(self):
        from mapping import Invalid

        self.assertEqual(app.BUILD_VERSION, "v2.20")
        cmds = {c.command for c in app.bot_commands_menu()}
        self.assertIn("watch", cmds)
        self.assertTrue(app._is_transient_failure("FloodWait (30s)"))
        self.assertTrue(app._is_transient_failure("TimeoutError"))
        self.assertFalse(app._is_transient_failure("source or message not authorized"))

        app.command(self.store, self.cfg, "/filebot add @ExampleBot -1001234567892", 111)
        app.command(self.store, self.cfg, "/filebot use @ExampleBot")
        self.store.enqueue(
            [
                "https://t.me/c/1234567890/1",
                "https://t.me/c/1234567890/2",
                "https://t.me/c/1234567890/3",
                "https://t.me/c/1234567890/4",
            ],
            self.cfg,
        )
        j1, j2, j3, j4 = (self.store.job(i) for i in (1, 2, 3, 4))
        batch_id = j1["batch_id"]
        self.store.save(j1, "Published")
        self.store.save(j2, "Failed", "timeout")
        self.store.save(j3, "Cancelled", "skipped album item")
        self.store.save(j4, "Queued")

        stats = self.store.batch_stats(batch_id)
        self.assertEqual(stats["total"], 4)
        self.assertEqual(stats["published"], 1)
        self.assertEqual(stats["failed"], 1)
        self.assertEqual(stats["skipped"], 1)
        self.assertEqual(stats["active"], 1)
        self.assertEqual(stats["done"], 3)
        self.assertEqual(stats["failed_ids"], [2])

        card = app.batch_progress_text(stats)
        self.assertIn("3/4 (75%)", card)
        self.assertIn("Failed IDs: #2", card)
        retrying_card = app.batch_progress_text(stats, auto_retrying=1)
        self.assertIn("Auto-retrying 1 failed job(s)...", retrying_card)
        waiting_card = app.batch_progress_text(stats, paused=True)
        self.assertIn("Waiting for verification (auto-checking)...", waiting_card)

        self.assertFalse(hasattr(app, "verification_pause_keyboard"))
        self.assertFalse(hasattr(app, "batch_card_keyboard"))

        self.assertEqual(
            app.command(self.store, self.cfg, "/queue retryfailed"),
            "Re-queued 1 failed job(s).",
        )
        self.assertEqual(self.store.job(2)["status"], "Queued")
        with self.assertRaisesRegex(Invalid, "no failed jobs"):
            app.command(self.store, self.cfg, "/queue retryfailed")

        # /watch command lifecycle and status lines
        self.assertIn("Watch: OFF", app.command(self.store, self.cfg, "/watch"))
        self.assertIn("Watch: ON", app.command(self.store, self.cfg, "/watch on"))
        self.assertTrue(self.store.get("watch_enabled"))
        self.assertIn("Watch: ON", app.command(self.store, self.cfg, "/settings"))
        self.assertIn("Watch: ON", app.command(self.store, self.cfg, "/watch status"))
        self.assertEqual(app.command(self.store, self.cfg, "/watch off"), "Watch: OFF")
        self.assertFalse(self.store.get("watch_enabled"))
        with self.assertRaises(Invalid):
            app.command(self.store, self.cfg, "/watch maybe")

    async def test_audit_bug_fixes(self):
        from PIL import Image
        from watermark import apply_text_watermark
        from worker import Worker

        # 1. Watermark handles narrow image + long text without crashing and keeps WEBP format.
        webp_path = Path(self.tmp.name) / "narrow.webp"
        Image.new("RGB", (100, 120), (30, 60, 90)).save(webp_path, format="WEBP")
        apply_text_watermark(webp_path, "@" + "A" * 35, "bottom-right")
        with Image.open(webp_path) as out:
            self.assertEqual(out.format, "WEBP")
            self.assertEqual(out.size, (100, 120))

        # 2. retry_failed clears auto_retries budget.
        app.command(self.store, self.cfg, "/filebot add @ExampleBot -1001234567892", 111)
        app.command(self.store, self.cfg, "/filebot use @ExampleBot")
        self.store.enqueue(["https://t.me/c/1234567890/9"], self.cfg)
        j = self.store.job(1)
        j["auto_retries"] = 2
        self.store.save(j, "Failed", "timeout")
        self.assertEqual(self.store.retry_failed(), 1)
        self.assertNotIn("auto_retries", self.store.job(1))

        # 3. /queue cancel clears stale paused_reason for the cancelled job.
        self.store.set("paused_reason", {"kind": "verification", "job_id": 1})
        app.command(self.store, self.cfg, "/queue cancel")
        self.assertIsNone(self.store.get("paused_reason"))

        # 4. fetch_from_bot handles PeerIdInvalid on initial history lookup (brand-new bot)
        #    and _resolve_bot_media re-fetches fresh when cached bot_source was deleted.
        class FreshBotUser:
            is_connected = True
            is_initialized = True

            def __init__(self):
                self.history_calls = 0
                self.started = []

            async def get_chat_history(self, target, limit=1):
                self.history_calls += 1
                if self.history_calls == 1:
                    raise errors.PeerIdInvalid()
                yield types.Message(
                    id=5,
                    chat=types.Chat(id=777, type=enums.ChatType.BOT),
                    photo=Obj(file_id="f-5", file_unique_id="u-5"),
                    outgoing=False,
                )

            async def send_message(self, target, text):
                self.started.append((target, text))

            async def get_messages(self, chat, ids, replies=0):
                # Cached message was deleted by user -> empty message triggers fresh fetch.
                return [types.Message(id=ids[0], empty=True)]

        user = FreshBotUser()
        worker = Worker(Obj(), self.store, self.cfg, Obj(client=user))
        job = {"id": 2, "bot_source": {"bot": "newbot", "payload": "p1", "chat": 777, "mids": [1]}}
        with patch("worker.asyncio.sleep", new=AsyncMock()):
            items, chat = await worker._resolve_bot_media(job, [("newbot", "p1")], has_preview=False)
        self.assertEqual(chat, 777)
        self.assertEqual([m.id for m in items], [5])
        self.assertEqual(user.started, [("newbot", "/start p1")])

        # 5. Worker.write sorts out-of-order sent album before identity check.
        src, db = -1001234567890, -1001234567892
        p_src = types.Message(
            id=1,
            chat=types.Chat(id=src, type=enums.ChatType.CHANNEL),
            photo=Obj(file_id="sp", file_unique_id="up"),
        )
        v_src = types.Message(
            id=2,
            chat=types.Chat(id=src, type=enums.ChatType.CHANNEL),
            video=Obj(file_id="sv", file_unique_id="uv"),
        )
        p_db = types.Message(
            id=10,
            chat=types.Chat(id=db, type=enums.ChatType.CHANNEL),
            photo=Obj(file_id="dp", file_unique_id="up"),
        )
        v_db = types.Message(
            id=11,
            chat=types.Chat(id=db, type=enums.ChatType.CHANNEL),
            video=Obj(file_id="dv", file_unique_id="uv"),
        )
        self.store.enqueue(["https://t.me/c/1234567890/1"], self.cfg)
        j2 = self.store.job(2)
        j2.update(digest="abc", uploads=[], published=[])
        self.store.save(j2, "Queued")
        w2 = Worker(Obj(), self.store, self.cfg)
        with patch("worker.send", new=AsyncMock(return_value=[v_db, p_db])):
            await w2.write(j2, [p_src, v_src], publish=False, media_only=True)
        self.assertEqual(j2["uploads"], [10, 11])

    async def test_scheduler_quiet_hours_and_multi_dest(self):
        from datetime import datetime
        from mapping import Invalid
        from scheduler import (
            IST,
            check_schedule_gate,
            in_quiet_hours,
            mark_posted,
            parse_duration_minutes,
            parse_hhmm,
            seconds_until_quiet_end,
        )
        from worker import Worker

        # Parser checks
        self.assertEqual(parse_hhmm("0:05"), "00:05")
        self.assertEqual(parse_hhmm("23:59"), "23:59")
        with self.assertRaises(Invalid):
            parse_hhmm("25:00")
        self.assertEqual(parse_duration_minutes("30m"), 30)
        self.assertEqual(parse_duration_minutes("2h"), 120)
        self.assertEqual(parse_duration_minutes("1h30m"), 90)
        self.assertEqual(parse_duration_minutes("off"), 0)

        # Quiet hours 00:00 -> 06:00 IST and overnight 22:00 -> 06:00 IST
        t_night = datetime(2027, 1, 1, 2, 30, tzinfo=IST)
        t_day = datetime(2027, 1, 1, 10, 0, tzinfo=IST)
        t_late = datetime(2027, 1, 1, 23, 0, tzinfo=IST)
        self.assertTrue(in_quiet_hours(t_night, "00:00", "06:00"))
        self.assertFalse(in_quiet_hours(t_day, "00:00", "06:00"))
        self.assertEqual(seconds_until_quiet_end(t_night, "00:00", "06:00"), 3 * 3600 + 30 * 60)
        self.assertTrue(in_quiet_hours(t_late, "22:00", "06:00"))
        self.assertTrue(in_quiet_hours(t_night, "22:00", "06:00"))
        self.assertFalse(in_quiet_hours(t_day, "22:00", "06:00"))

        # Command lifecycle + conflict checks
        self.assertIn("schedule", {c.command for c in app.bot_commands_menu()})
        self.assertIn("Schedule: OFF", app.command(self.store, self.cfg, "/schedule"))
        out = app.command(self.store, self.cfg, "/schedule every 30m")
        self.assertIn("Schedule: ON", out)
        self.assertIn("Interval: 30m", out)
        out = app.command(self.store, self.cfg, "/schedule quiet 00:00 06:00")
        self.assertIn("Quiet hours: 00:00–06:00 IST", out)
        self.assertIn("Schedule: ON", app.command(self.store, self.cfg, "/settings"))

        extra_now = -1001234567895
        extra_later = -1001234567896
        app.command(self.store, self.cfg, f"/schedule dest add {extra_now}")
        app.command(self.store, self.cfg, f"/schedule dest add {extra_later}")
        app.command(self.store, self.cfg, f"/schedule dest every {extra_later} 60m")
        with self.assertRaisesRegex(Invalid, "conflicts"):
            app.command(self.store, self.cfg, "/schedule dest add -1001234567890")  # source channel
        with self.assertRaisesRegex(Invalid, "conflicts"):
            app.command(self.store, self.cfg, "/schedule dest add -1001234567892")  # DB channel

        # Interval gating check
        sched = self.store.get("schedule")
        sched = mark_posted(sched, extra_later, now_ts=t_day.timestamp())
        self.store.set("schedule", sched)
        ok_now, _, _ = check_schedule_gate(sched, extra_now, now_ts=t_day.timestamp())
        ok_later, wait_later, reason_later = check_schedule_gate(
            sched, extra_later, now_ts=t_day.timestamp() + 600
        )
        ok_night, _, reason_night = check_schedule_gate(
            sched, extra_now, now_ts=t_night.timestamp()
        )
        self.assertTrue(ok_now)
        self.assertFalse(ok_later)
        self.assertGreater(wait_later, 0)
        self.assertIn("1h", reason_later)
        self.assertIn("50m 0s left", reason_later)
        self.assertFalse(ok_night)
        self.assertIn("00:00–06:00", reason_night)

        # Worker multi-destination fan-out: 1 DB upload, immediate send to primary + extra_now, deferred send to extra_later
        src, dest, db = -1001234567890, -1001234567891, -1001234567892
        app.command(self.store, self.cfg, f"/filebot add @ExampleBot {db}", 111)
        app.command(self.store, self.cfg, "/filebot use @ExampleBot")
        # Clear quiet hours so live datetime.now() never blocks the test in CI.
        app.command(self.store, self.cfg, "/schedule quiet off")
        app.command(self.store, self.cfg, "/schedule every off")
        app.command(self.store, self.cfg, f"/schedule dest every {extra_later} 60m")
        s = self.store.get("schedule")
        s = mark_posted(s, extra_later)
        self.store.set("schedule", s)

        class MultiTG:
            def __init__(self):
                self.db_store = {}
                self.db_sends = 0
                self.dest_posts = []

            async def get_chat(self, c):
                return Obj(id=c, type=enums.ChatType.CHANNEL, has_protected_content=False)

            async def get_chat_member(self, c, u):
                return Obj(
                    status=enums.ChatMemberStatus.ADMINISTRATOR,
                    privileges=Obj(can_post_messages=True),
                    user=Obj(is_bot=True, id=u, username="examplebot"),
                )

            async def get_messages(self, c, i, replies=0):
                if c == src:
                    return types.Message(
                        id=i,
                        chat=types.Chat(id=c, type=enums.ChatType.CHANNEL),
                        video=Obj(file_id="v1", file_unique_id="u1"),
                        caption="old",
                    )
                return [self.db_store[k] for k in i]

            async def send_cached_media(self, c, file_id, **kwargs):
                self.db_sends += 1
                m = types.Message(
                    id=50,
                    chat=types.Chat(id=c, type=enums.ChatType.CHANNEL),
                    video=Obj(file_id="v1", file_unique_id="u1"),
                    caption=kwargs.get("caption", ""),
                )
                self.db_store[50] = m
                return m

            async def send_message(self, c, text, **kwargs):
                self.dest_posts.append((c, text))
                return types.Message(
                    id=90 + len(self.dest_posts),
                    chat=types.Chat(id=c, type=enums.ChatType.CHANNEL),
                    text=text,
                )

        tg = MultiTG()
        self.store.enqueue(["https://t.me/c/1234567890/1"], self.cfg)
        w = Worker(tg, self.store, self.cfg)
        res = await w.tick()
        self.assertIn("Published", res)
        self.assertEqual(tg.db_sends, 1)  # uploaded ONCE to DB
        self.assertEqual([c for c, _ in tg.dest_posts], [dest, extra_now])
        self.assertEqual(tg.dest_posts[0][1], tg.dest_posts[1][1])
        self.assertEqual(len(self.store.get("scheduled_deliveries", [])), 1)
        self.assertEqual(self.store.get("scheduled_deliveries")[0]["dest"], extra_later)

        # Before extra_later's interval elapses -> deliver_scheduled does nothing.
        self.assertIsNone(await w.deliver_scheduled())
        self.assertEqual(len(tg.dest_posts), 2)

        # Once extra_later's interval clears -> deliver_scheduled sends automatically!
        s = self.store.get("schedule")
        s["last_post_at"][str(extra_later)] = 0
        self.store.set("schedule", s)
        dres = await w.deliver_scheduled()
        self.assertIn(f"→ {extra_later}", dres)
        self.assertEqual(len(tg.dest_posts), 3)
        self.assertEqual(tg.dest_posts[2][0], extra_later)
        self.assertEqual(tg.dest_posts[2][1], tg.dest_posts[0][1])
        self.assertEqual(self.store.get("scheduled_deliveries", []), [])

    async def test_per_bot_routing_and_bot_picker(self):
        from mapping import Invalid
        from worker import Worker

        self.assertIn("route", {c.command for c in app.bot_commands_menu()})
        src1, src2 = -1001234567890, -1001234567897
        db1, db2 = -1001234567898, -1001234567899
        ch1, ch2, ch3, ch4 = -1001234567891, -1001234567894, -1001234567895, -1001234567896

        app.command(self.store, self.cfg, f"/filebot add @CorningBot {db1}", 333)
        app.command(self.store, self.cfg, f"/filebot add @MeloniBot {db2}", 444)
        app.command(self.store, self.cfg, "/filebot use @CorningBot")

        # Separate destinations for each bot + source->bot routes
        out = app.command(self.store, self.cfg, f"/route bot @CorningBot {ch1} {ch2}")
        self.assertIn(f"@corningbot → {ch1}, {ch2}", out)
        out = app.command(self.store, self.cfg, f"/route bot @MeloniBot {ch3} {ch4}")
        self.assertIn(f"@melonibot → {ch3}, {ch4}", out)
        app.command(self.store, self.cfg, f"/route source {src1} @CorningBot")
        app.command(self.store, self.cfg, f"/route source {src2} @MeloniBot")
        self.assertEqual(app.get_source_routes(self.store)[str(src2)], "melonibot")

        # Prompt text + keyboard serialization
        prompt = app.format_bot_pick_prompt(
            self.store, self.cfg, ["https://t.me/c/1234567890/1"]
        )
        self.assertIn("Kis bot ke liye scrape karna hai?", prompt)
        self.assertIn("1. @corningbot", prompt)
        self.assertIn("2. @melonibot", prompt)
        kb = app.bot_pick_keyboard("abc123", ["corningbot", "melonibot"])
        await kb.write(None)
        self.assertEqual(kb.inline_keyboard[0][0].callback_data, "pickbot:abc123:corningbot")
        self.assertEqual(kb.inline_keyboard[1][0].callback_data, "pickbot:abc123:melonibot")

        # Worker sends @MeloniBot job strictly to ch3 & ch4 (NEVER ch1 or ch2!)
        # Also verify /schedule dest rules accept per-bot channels and /route bot remove cleans orphan deliveries.
        sched_out = app.command(self.store, self.cfg, f"/schedule dest every {ch3} 30m")
        self.assertIn("Schedule: ON", sched_out)
        self.store.set("scheduled_deliveries", [{"job_id": 99, "bot": "melonibot", "dest": ch4}])
        app.command(self.store, self.cfg, f"/route bot @MeloniBot remove {ch4}")
        self.assertEqual(self.store.get("scheduled_deliveries", []), [])
        app.command(self.store, self.cfg, f"/route bot @MeloniBot add {ch4}")
        app.command(self.store, self.cfg, "/schedule off")

        class TwoBotTG:
            def __init__(self):
                self.db_store = {}
                self.dest_posts = []

            async def get_chat(self, c):
                return Obj(id=c, type=enums.ChatType.CHANNEL, has_protected_content=False)

            async def get_chat_member(self, c, u):
                name = "melonibot" if u == 444 else "corningbot"
                return Obj(
                    status=enums.ChatMemberStatus.ADMINISTRATOR,
                    privileges=Obj(can_post_messages=True),
                    user=Obj(is_bot=True, id=u, username=name),
                )

            async def get_messages(self, c, i, replies=0):
                if c in (src1, src2):
                    return types.Message(
                        id=i,
                        chat=types.Chat(id=c, type=enums.ChatType.CHANNEL),
                        video=Obj(file_id="v1", file_unique_id="u1"),
                        caption="old",
                    )
                return [self.db_store[k] for k in i]

            async def send_cached_media(self, c, file_id, **kwargs):
                m = types.Message(
                    id=70,
                    chat=types.Chat(id=c, type=enums.ChatType.CHANNEL),
                    video=Obj(file_id="v1", file_unique_id="u1"),
                    caption=kwargs.get("caption", ""),
                )
                self.db_store[70] = m
                return m

            async def send_message(self, c, text, **kwargs):
                self.dest_posts.append((c, text))
                return types.Message(
                    id=100 + len(self.dest_posts),
                    chat=types.Chat(id=c, type=enums.ChatType.CHANNEL),
                    text=text,
                )

        self.store.enqueue(
            [f"https://t.me/c/{abs(src2) - 1000000000000}/5"],
            self.cfg,
            bot_override="melonibot",
        )
        tg = TwoBotTG()
        w = Worker(tg, self.store, self.cfg)
        res = await w.tick()
        self.assertIn("Published", res)
        self.assertEqual([c for c, _ in tg.dest_posts], [ch3, ch4])
        self.assertTrue(all("melonibot" in t for _, t in tg.dest_posts))

        # Removing @MeloniBot clears its bot_dests and source_routes entries.
        app.command(self.store, self.cfg, "/filebot remove @MeloniBot")
        self.assertNotIn("melonibot", app.get_bot_dests(self.store))
        self.assertNotIn(str(src2), app.get_source_routes(self.store))
        with self.assertRaises(Invalid):
            app.command(self.store, self.cfg, f"/route source {src2} @MeloniBot")

    async def test_dispatcher_multi_bot_picker_prompt_and_reply(self):
        class SyntheticMessage:
            def __init__(self, user_id, text):
                self.user_id = user_id
                self.text = text

        sends = []
        done = asyncio.Event()

        async def start(client):
            client.is_connected = True
            client.skip_updates = True
            client.me = types.User(id=20, first_name="Bot", is_bot=True, username="CtrlBot")

            async def parse(update, users, chats):
                return types.Message(
                    id=1,
                    chat=types.Chat(id=update.user_id, type=enums.ChatType.PRIVATE),
                    from_user=types.User(id=update.user_id, first_name="Owner"),
                    text=update.text,
                    outgoing=False,
                ), handlers.MessageHandler

            client.dispatcher.update_parsers[SyntheticMessage] = parse
            await client.dispatcher.start()
            client.dispatcher.updates_queue.put_nowait(
                (SyntheticMessage(1, "https://t.me/c/1234567890/42"), {}, {})
            )
            await asyncio.sleep(0.08)
            client.dispatcher.updates_queue.put_nowait((SyntheticMessage(1, "2"), {}, {}))
            return client

        async def stop(client):
            client.is_connected = False
            await client.dispatcher.stop()

        async def fake_send(client, chat_id, text, **kwargs):
            sends.append((chat_id, text, kwargs.get("reply_markup")))
            if len(sends) >= 3:
                done.set()

        async def fake_idle():
            await asyncio.wait_for(done.wait(), timeout=5)

        with tempfile.TemporaryDirectory() as directory:
            store = Store(str(Path(directory) / "queue.sqlite"))
            store.set(
                "bots",
                {
                    "corningbot": [111, -1001234567892],
                    "melonibot": [222, -1001234567893],
                },
            )
            store.set("selected", "corningbot")
            store.set("bot_dests", {"corningbot": [-1001234567891], "melonibot": [-1001234567895]})
            store.set("paused", True)
            store.set(
                "routes",
                {
                    "sources": [-1001234567890],
                    "dest": -1001234567891,
                    "bindings": {
                        "corningbot": [111, -1001234567892],
                        "melonibot": [222, -1001234567893],
                    },
                    "position": "after",
                },
            )
            store.sql.close()
            env = {
                "API_ID": "123",
                "API_HASH": "synthetic",
                "BOT_TOKEN": "synthetic",
                "OWNER_ID": "1",
                "DATA_DIR": directory,
            }
            with (
                patch.dict(os.environ, env, clear=True),
                patch.object(Client, "start", start),
                patch.object(Client, "stop", stop),
                patch.object(Client, "send_message", fake_send),
                patch.object(app, "idle", fake_idle),
            ):
                await app.main()

            check_store = Store(str(Path(directory) / "queue.sqlite"))
            self.addCleanup(check_store.sql.close)
            j = check_store.job(1)
            self.assertEqual(j["bot"], "melonibot")
            self.assertEqual(j["dest"], -1001234567895)

        replies = [m for m in sends if "Bot restarted and is now online" not in m[1]]
        self.assertEqual(len(replies), 2)
        self.assertIn("Kis bot ke liye scrape karna hai?", replies[0][1])
        self.assertIsInstance(replies[0][2], types.InlineKeyboardMarkup)
        self.assertIn("@melonibot", replies[1][1])
        self.assertIn("-1001234567895", replies[1][1])

    async def test_quoted_channel_title_and_link_format(self):
        from mapping import format_quoted_link_post
        from worker import Worker

        link = "https://t.me/Corning1_bot?start=Z2V0LTExMQ"
        title = "Movies Hub 🔥"
        text, ents = format_quoted_link_post(link, title)
        self.assertEqual(text, f"{title}\n\nHere is the link:\n{link}")
        self.assertEqual(len(ents), 2)
        self.assertTrue(all(e.type == enums.MessageEntityType.BLOCKQUOTE for e in ents))
        u16 = text.encode("utf-16-le")
        self.assertEqual(
            u16[ents[0].offset * 2 : (ents[0].offset + ents[0].length) * 2].decode("utf-16-le"),
            title,
        )
        self.assertEqual(
            u16[ents[1].offset * 2 : (ents[1].offset + ents[1].length) * 2].decode("utf-16-le"),
            f"Here is the link:\n{link}",
        )

        # Multi-channel fan-out uses EACH destination channel's own title!
        src, dest, db = -1001234567890, -1001234567891, -1001234567892
        extra = -1001234567895
        titles = {dest: "Main Channel 🔥", extra: "Backup Vault", db: "DB"}
        app.command(self.store, self.cfg, f"/filebot add @ExampleBot {db}", 111)
        app.command(self.store, self.cfg, "/filebot use @ExampleBot")
        app.command(self.store, self.cfg, f"/schedule dest add {extra}")

        class TitledTG:
            def __init__(self):
                self.db_store = {}
                self.posts = []

            async def get_chat(self, c):
                return Obj(
                    id=c,
                    type=enums.ChatType.CHANNEL,
                    has_protected_content=False,
                    title=titles.get(c, ""),
                )

            async def get_chat_member(self, c, u):
                return Obj(
                    status=enums.ChatMemberStatus.ADMINISTRATOR,
                    privileges=Obj(can_post_messages=True),
                    user=Obj(is_bot=True, id=u, username="examplebot"),
                )

            async def get_messages(self, c, i, replies=0):
                if c == src:
                    return types.Message(
                        id=i,
                        chat=types.Chat(id=c, type=enums.ChatType.CHANNEL),
                        video=Obj(file_id="v1", file_unique_id="u1"),
                        caption="old",
                    )
                return [self.db_store[k] for k in i]

            async def send_cached_media(self, c, file_id, **kwargs):
                m = types.Message(
                    id=50,
                    chat=types.Chat(id=c, type=enums.ChatType.CHANNEL),
                    video=Obj(file_id="v1", file_unique_id="u1"),
                    caption=kwargs.get("caption", ""),
                )
                self.db_store[50] = m
                return m

            async def send_message(self, c, text, **kwargs):
                self.posts.append((c, text, kwargs.get("entities", [])))
                return types.Message(
                    id=90 + len(self.posts),
                    chat=types.Chat(id=c, type=enums.ChatType.CHANNEL),
                    text=text,
                )

        tg = TitledTG()
        self.store.enqueue(["https://t.me/c/1234567890/1"], self.cfg)
        w = Worker(tg, self.store, self.cfg)
        await w.tick()
        self.assertEqual(len(tg.posts), 2)
        self.assertTrue(tg.posts[0][1].startswith("Main Channel 🔥\n\nHere is the link:\nhttps://t.me/examplebot?start="))
        self.assertEqual(len(tg.posts[0][2]), 2)
        self.assertTrue(tg.posts[1][1].startswith("Backup Vault\n\nHere is the link:\nhttps://t.me/examplebot?start="))
        self.assertEqual(len(tg.posts[1][2]), 2)

    async def test_set_forward_config_and_update_check(self):
        from mapping import Invalid

        self.assertIn("set_forward_config", {c.command for c in app.bot_commands_menu()})
        # Only 1 ID (missing destinations) must be rejected.
        with self.assertRaises(Invalid):
            app.command(self.store, self.cfg, "/set_forward_config -1003912236286")
        # First ID is source; remaining IDs are bulk destinations.
        res = app.command(
            self.store,
            self.cfg,
            "/set_forward_config -1008888888881 -1003912236286 -1003579804200 -1003425793197, -1005759435467 -1006055996770 -1001234567890",
        )
        self.assertIn("Source: -1008888888881 (added)", res)
        self.assertIn(-1008888888881, self.cfg.sources)
        self.assertIn("Added: 5", res)
        self.assertIn("Skipped:", res)
        self.assertIn("-1001234567890", res)
        self.assertEqual(
            self.store.get("schedule")["dests"],
            [
                -1003912236286,
                -1003579804200,
                -1003425793197,
                -1005759435467,
                -1006055996770,
            ],
        )
        self.assertTrue(self.store.get("schedule")["enabled"])

        # Per-bot bulk config: first ID is source (also mapped in source_routes), rest are bot_dests.
        app.command(self.store, self.cfg, "/filebot add @ExampleBot -1001234567892", 111)
        # Source conflicting with DB or existing destination is rejected.
        with self.assertRaises(Invalid):
            app.command(self.store, self.cfg, "/set_forward_config -1001234567892 -1007000000009")
        with self.assertRaises(Invalid):
            app.command(self.store, self.cfg, "/set_forward_config -1003912236286 -1007000000009")
        res2 = app.command(
            self.store,
            self.cfg,
            "/set_forward_config @ExampleBot -1008888888882 -1003912236286 -1003579804200",
        )
        self.assertIn("for @examplebot", res2)
        self.assertIn("Source: -1008888888882 (added) → @examplebot", res2)
        self.assertIn(-1008888888882, self.cfg.sources)
        self.assertEqual(app.get_source_routes(self.store)["-1008888888882"], "examplebot")
        self.assertEqual(
            app.get_bot_dests(self.store)["examplebot"],
            [-1003912236286, -1003579804200],
        )

        # Multi-ID /schedule dest add
        app.command(self.store, self.cfg, "/schedule dest add -1007000000001 -1007000000002")
        self.assertIn(-1007000000001, self.store.get("schedule")["dests"])
        self.assertIn(-1007000000002, self.store.get("schedule")["dests"])

        # /update check button + command
        kb = app.update_keyboard("idle")
        await kb.write(None)
        self.assertEqual(kb.inline_keyboard[0][1].callback_data, "update:check")
        msg = app.command(self.store, self.cfg, "/update check", actor_id=1)
        self.assertIn("Checking GitHub", msg)
        self.assertEqual(self.store.get("update")["state"], "check")
        self.assertEqual(app.command(self.store, self.cfg, "/update status", actor_id=1), "Update: check")

    async def test_backup_and_restore_module(self):
        import json
        from types import SimpleNamespace
        import backup
        from mapping import Invalid

        # Populate full config plus ephemeral/runtime keys that must never appear in backup.
        app.command(self.store, self.cfg, "/filebot add @CorningBot -1001234567898", 333)
        app.command(self.store, self.cfg, "/filebot add @MeloniBot -1001234567899", 444)
        app.command(self.store, self.cfg, "/filebot use @CorningBot")
        app.command(self.store, self.cfg, "/set_forward_config -1001234567890 -1003912236286 -1003579804200")
        app.command(self.store, self.cfg, "/schedule every 45m")
        app.command(self.store, self.cfg, "/schedule quiet 00:00 06:00")
        app.command(self.store, self.cfg, "/schedule dest every -1003912236286 90m")
        app.command(self.store, self.cfg, "/route bot @CorningBot -1003912236286")
        app.command(self.store, self.cfg, "/route source -1001234567890 @MeloniBot")
        app.command(self.store, self.cfg, "/caption keep")
        app.command(self.store, self.cfg, "/mode preview")
        app.command(self.store, self.cfg, "/position before")
        app.command(self.store, self.cfg, "/watermark @MyPromo")
        app.command(self.store, self.cfg, "/watch off")
        app.command(self.store, self.cfg, "/admin add 777", actor_id=1)

        sched = self.store.get("schedule")
        sched["last_post_at"] = {"-1003912236286": 123456.0}
        self.store.set("schedule", sched)
        self.store.set("paused", True)
        self.store.set("update", {"state": "done", "message": "old"})
        self.store.set("watch_cursors", {"-1001234567890": 99})
        self.store.set("pending_bot_pick", {"1": {"links": []}})

        payload = backup.export_backup(self.store, self.cfg, build_version=app.BUILD_VERSION)
        raw = backup.serialize_backup(payload)
        raw_text = raw.decode("utf-8")
        self.assertEqual(payload["format"], backup.BACKUP_FORMAT)
        self.assertEqual(payload["data"]["schedule"]["last_post_at"], {})
        for forbidden in ("watch_cursors", "pending_bot_pick", "BOT_TOKEN", "session_string"):
            self.assertNotIn(forbidden, raw_text)

        # Round-trip restore into a completely fresh Store and cfg.
        with tempfile.TemporaryDirectory() as directory:
            fresh_store = Store(str(Path(directory) / "fresh.sqlite"))
            self.addCleanup(fresh_store.sql.close)
            fresh_cfg = SimpleNamespace(
                owner=1,
                sources=set(),
                dest=None,
                bindings={},
                position="after",
                mode="auto",
                caption_mode="replace",
            )
            fresh_store.set(
                "scheduled_deliveries",
                [
                    {"job_id": 1, "bot": "corningbot", "dest": -1003912236286},
                    {"job_id": 2, "bot": "corningbot", "dest": -1009999999999},
                ],
            )
            validated = backup.parse_backup_bytes(
                raw, owner_id=fresh_cfg.owner, validate_routes_fn=app.validate_routes
            )
            summary_msg = backup.apply_backup(
                fresh_store, fresh_cfg, validated, load_routes_fn=app.load_routes
            )
            self.assertIn("Restored: 2 bot(s)", summary_msg)
            self.assertEqual(fresh_store.get("selected"), "corningbot")
            self.assertEqual(fresh_store.get("admins"), [777])
            self.assertEqual(fresh_store.get("mode"), "preview")
            self.assertEqual(fresh_store.get("caption_mode"), "keep")
            self.assertFalse(fresh_store.get("watch_enabled"))
            self.assertEqual(fresh_store.get("watermark")["text"], "@MyPromo")
            self.assertEqual(fresh_cfg.position, "before")
            self.assertEqual(fresh_cfg.sources, {-1001234567890})
            self.assertEqual(app.get_bot_dests(fresh_store)["corningbot"], [-1003912236286])
            self.assertEqual(app.get_source_routes(fresh_store)["-1001234567890"], "melonibot")
            self.assertEqual(fresh_store.get("schedule")["interval_minutes"], 45)
            self.assertEqual(fresh_store.get("schedule")["quiet_start"], "00:00")
            self.assertEqual(fresh_store.get("schedule")["dest_settings"]["-1003912236286"]["interval_minutes"], 90)
            self.assertEqual(fresh_store.get("pending_bot_pick"), {})
            # Orphan delivery for unconfigured channel is pruned.
            self.assertEqual(
                fresh_store.get("scheduled_deliveries"),
                [{"job_id": 1, "bot": "corningbot", "dest": -1003912236286}],
            )

        # Reject tampered/invalid backups cleanly.
        bad_secret = dict(payload, data=dict(payload["data"], bot_token="leak"))
        with self.assertRaises(Invalid):
            backup.parse_backup_bytes(json.dumps(bad_secret).encode("utf-8"))

        bad_fmt = dict(payload, format="other-bot")
        with self.assertRaises(Invalid):
            backup.parse_backup_bytes(json.dumps(bad_fmt).encode("utf-8"))

        bad_overlap = json.loads(raw_text)
        bad_overlap["data"]["routes"]["dest"] = -1001234567898  # same as DB channel
        with self.assertRaises(Invalid):
            backup.parse_backup_bytes(
                json.dumps(bad_overlap).encode("utf-8"),
                validate_routes_fn=app.validate_routes,
            )

        with self.assertRaises(Invalid):
            backup.parse_backup_bytes(b"x" * (backup.MAX_BACKUP_BYTES + 1))

        # Owner-only button visibility & menu entries.
        cmds = {c.command for c in app.bot_commands_menu()}
        self.assertIn("backup", cmds)
        self.assertIn("restore", cmds)
        owner_kb = app.settings_keyboard(is_owner=True)
        await owner_kb.write(None)
        owner_cbs = [btn.callback_data for row in owner_kb.inline_keyboard for btn in row]
        self.assertIn("backup:export", owner_cbs)
        admin_kb = app.settings_keyboard(is_owner=False)
        await admin_kb.write(None)
        admin_cbs = [btn.callback_data for row in admin_kb.inline_keyboard for btn in row]
        self.assertNotIn("backup:export", admin_cbs)

    async def test_dispatcher_backup_and_restore_owner_only(self):
        class SyntheticMsg:
            def __init__(self, user_id, text=None, caption=None, doc=None, reply_doc=None):
                self.user_id = user_id
                self.text = text
                self.caption = caption
                self.doc = doc
                self.reply_doc = reply_doc

        exported_docs = []
        sends = []
        exported_event = asyncio.Event()
        done = asyncio.Event()
        backup_bytes_holder = []

        async def feed_updates(client):
            # 1) Non-owner denied /backup
            client.dispatcher.updates_queue.put_nowait((SyntheticMsg(99, text="/backup"), {}, {}))
            # 2) Owner exports /backup
            client.dispatcher.updates_queue.put_nowait((SyntheticMsg(1, text="/backup"), {}, {}))
            await asyncio.wait_for(exported_event.wait(), timeout=3)
            doc_obj = types.Document(
                file_id="f1",
                file_unique_id="u1",
                file_name="corning-backup.json",
                mime_type="application/json",
                file_size=len(backup_bytes_holder[0]),
            )
            # 3) Owner restores via reply
            client.dispatcher.updates_queue.put_nowait(
                (SyntheticMsg(1, text="/restore", reply_doc=doc_obj), {}, {})
            )
            # 4) Owner restores via document caption
            client.dispatcher.updates_queue.put_nowait(
                (SyntheticMsg(1, caption="/restore", doc=doc_obj), {}, {})
            )

        async def start(client):
            client.is_connected = True
            client.skip_updates = True
            client.me = types.User(id=20, first_name="Bot", is_bot=True, username="CtrlBot")

            async def parse(update, users, chats):
                reply = (
                    types.Message(
                        id=10,
                        chat=types.Chat(id=update.user_id, type=enums.ChatType.PRIVATE),
                        document=update.reply_doc,
                    )
                    if update.reply_doc is not None
                    else None
                )
                return types.Message(
                    id=11,
                    chat=types.Chat(id=update.user_id, type=enums.ChatType.PRIVATE),
                    from_user=types.User(id=update.user_id, first_name="User"),
                    text=update.text,
                    caption=update.caption,
                    document=update.doc,
                    reply_to_message=reply,
                    outgoing=False,
                ), handlers.MessageHandler

            client.dispatcher.update_parsers[SyntheticMsg] = parse
            await client.dispatcher.start()
            asyncio.create_task(feed_updates(client))
            return client

        async def stop(client):
            client.is_connected = False
            await client.dispatcher.stop()

        async def fake_send_document(client, chat_id, document, caption="", **kwargs):
            content = Path(document).read_bytes()
            exported_docs.append((chat_id, kwargs.get("file_name"), content, caption))
            backup_bytes_holder.append(content)
            exported_event.set()

        async def fake_download(client, message, file_name):
            Path(file_name).write_bytes(backup_bytes_holder[0])
            return file_name

        def record_text(chat_id, text):
            sends.append((chat_id, text))
            if sum(1 for _, t in sends if "Restored" in t) >= 2:
                done.set()

        async def fake_send(client, chat_id, text, **kwargs):
            record_text(chat_id, text)

        async def fake_send_photo(client, chat_id, photo, caption="", **kwargs):
            from types import SimpleNamespace

            record_text(chat_id, caption)
            return SimpleNamespace(photo=SimpleNamespace(file_id="b1"))

        async def fake_idle():
            await asyncio.wait_for(done.wait(), timeout=5)

        with tempfile.TemporaryDirectory() as directory:
            store = Store(str(Path(directory) / "queue.sqlite"))
            store.set("admins", [99])
            store.set("bots", {"corningbot": [111, -1001234567892]})
            store.set("selected", "corningbot")
            store.set(
                "routes",
                {
                    "sources": [-1001234567890],
                    "dest": -1001234567891,
                    "bindings": {"corningbot": [111, -1001234567892]},
                    "position": "after",
                },
            )
            store.set("watermark", {"enabled": True, "text": "@FreeDish1", "position": "bottom-right"})
            store.set("paused", True)
            store.sql.close()
            env = {
                "API_ID": "123",
                "API_HASH": "synthetic",
                "BOT_TOKEN": "synthetic",
                "OWNER_ID": "1",
                "DATA_DIR": directory,
            }
            with (
                patch.dict(os.environ, env, clear=True),
                patch.object(Client, "start", start),
                patch.object(Client, "stop", stop),
                patch.object(Client, "send_message", fake_send),
                patch.object(Client, "send_photo", fake_send_photo),
                patch.object(Client, "send_document", fake_send_document),
                patch.object(Client, "download_media", fake_download),
                patch.object(app, "idle", fake_idle),
            ):
                await app.main()

        self.assertTrue(any(uid == 99 and "owner only" in txt for uid, txt in sends))
        self.assertEqual(len(exported_docs), 1)
        self.assertEqual(exported_docs[0][0], 1)
        self.assertTrue(exported_docs[0][1].endswith(".json"))
        self.assertIn("No tokens", exported_docs[0][3])
        self.assertEqual(sum(1 for uid, t in sends if uid == 1 and "Restored" in t), 2)

