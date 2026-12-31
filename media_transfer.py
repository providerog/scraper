"""Transfer accessible source media between Telegram accounts and verify its bytes."""

import asyncio
import hashlib
import mimetypes
import os
import re
import shutil
import stat
import tempfile
from pathlib import Path

from mapping import ALBUM, buttons, caption, chunk_media_indices, media, require


def temp_prefix(session_directory):
    directory = str(Path(session_directory or ".").resolve()).encode()
    return "corning-" + hashlib.sha256(directory).hexdigest()[:16] + "-"


def clear_interrupted_downloads(session_directory):
    root = Path(tempfile.gettempdir())
    prefix = temp_prefix(session_directory)
    for pattern in (prefix + "transfer-*", prefix + "verify-*"):
        for path in root.glob(pattern):
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid():
                shutil.rmtree(path, ignore_errors=True)


def file_digest(path):
    digest = hashlib.sha256()
    with open(path, "rb") as file:
        for block in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


async def download(client, messages, directory, prefix, *, allow_protected=False):
    paths, digests = [], []
    for index, message in enumerate(messages):
        kind, item = media(message, allow_protected=allow_protected)
        original = getattr(item, "file_name", None) or ""
        suffix = Path(original.replace("\\", "/")).suffix
        if not re.fullmatch(r"\.[a-zA-Z0-9]{1,10}", suffix):
            suffix = mimetypes.guess_extension(
                getattr(item, "mime_type", "") or ""
            ) or {
                "photo": ".jpg",
                "video": ".mp4",
                "animation": ".mp4",
                "audio": ".mp3",
            }.get(kind, ".bin")
        path = str(Path(directory) / f"{prefix}-{index}{suffix}")
        actual = await client.download_media(message, file_name=path)
        require(actual and Path(actual).is_file(), "Media download failed")
        paths.append(actual)
        digests.append(await asyncio.to_thread(file_digest, actual))
    return paths, digests


def media_options(kind, item, message):
    options = {}
    if kind in ("photo", "video", "animation"):
        options["has_spoiler"] = bool(message.has_media_spoiler)
    if kind in ("video", "audio", "document", "animation"):
        name = getattr(item, "file_name", None)
        if name:
            options["file_name"] = os.path.basename(name.replace("\\", "/"))
    if kind in ("video", "animation"):
        options.update(
            duration=getattr(item, "duration", 0) or 0,
            width=getattr(item, "width", 0) or 0,
            height=getattr(item, "height", 0) or 0,
        )
    if kind == "audio":
        options.update(
            duration=getattr(item, "duration", 0) or 0,
            performer=getattr(item, "performer", None) or "",
            title=getattr(item, "title", None) or "",
        )
    return options


_UNSET = object()


async def upload(
    client,
    chat,
    messages,
    paths,
    *,
    allow_source_protected=False,
    media_only=False,
    fields_override=None,
    reply_markup_override=_UNSET,
):
    require(len(messages) == len(paths), "media count mismatch")
    if fields_override is not None:
        require(len(fields_override) == len(messages), "caption count mismatch")
    blank = {"caption": "", "caption_entities": []}
    entries = []
    for index, (message, path) in enumerate(zip(messages, paths, strict=True)):
        kind, item = media(message, allow_protected=allow_source_protected)
        if fields_override is not None:
            fields = dict(fields_override[index])
        elif media_only:
            from pyrogram import enums

            fields = {**blank, "parse_mode": enums.ParseMode.DISABLED}
        else:
            fields = caption(message, "", "after")
        if reply_markup_override is not _UNSET:
            markup = reply_markup_override
        else:
            markup = None if media_only else buttons(message)
        entries.append((message, path, kind, item, fields, markup))

    out = []
    for chunk in chunk_media_indices([e[2] for e in entries]):
        if len(chunk) == 1:
            message, path, kind, item, fields, markup = entries[chunk[0]]
            method = getattr(client, "send_" + kind)
            send_fields = dict(fields)
            if kind == "document":
                send_fields["force_document"] = True
            out.append(
                await method(
                    chat,
                    path,
                    reply_markup=markup,
                    **send_fields,
                    **media_options(kind, item, message),
                )
            )
            continue
        parts = []
        for idx in chunk:
            message, path, kind, item, fields, _ = entries[idx]
            require(kind in ALBUM, "unsupported album")
            parts.append(
                ALBUM[kind](
                    path,
                    **fields,
                    **media_options(kind, item, message),
                )
            )
        out.extend(await client.send_media_group(chat, parts))
    return out


def _dhash(path):
    """Compute a 64-bit difference hash and dimensions for a photo."""
    from PIL import Image

    with Image.open(path) as img:
        size = img.size
        gray = img.convert("L").resize((9, 8))
        pixels = gray.tobytes()
        bits = 0
        for row in range(8):
            offset = row * 9
            for col in range(8):
                bits = (bits << 1) | (
                    1 if pixels[offset + col] > pixels[offset + col + 1] else 0
                )
        return bits, size


def _same_aspect_ratio(size_a, size_b, tolerance=0.08):
    wa, ha = size_a
    wb, hb = size_b
    if not (wa and ha and wb and hb):
        return False
    ra, rb = wa / ha, wb / hb
    return abs(ra - rb) / max(ra, rb) <= tolerance


def _same_video_metadata(src_item, db_item):
    src_dur = getattr(src_item, "duration", 0) or 0
    db_dur = getattr(db_item, "duration", 0) or 0
    src_w = getattr(src_item, "width", 0) or 0
    src_h = getattr(src_item, "height", 0) or 0
    db_w = getattr(db_item, "width", 0) or 0
    db_h = getattr(db_item, "height", 0) or 0
    if not (db_dur or (db_w and db_h)):
        return True
    if not (src_dur or (src_w and src_h)):
        return True
    if src_dur and db_dur and abs(db_dur - src_dur) > 2:
        return False
    if src_w and src_h and db_w and db_h:
        return _same_aspect_ratio((src_w, src_h), (db_w, db_h))
    return True


async def verify_hashes(
    client,
    messages,
    expected,
    prefix,
    *,
    source_client=None,
    source_messages=None,
    expected_dhashes=None,
):
    require(len(messages) == len(expected), "uploaded media count mismatch")
    if source_messages is not None:
        require(len(source_messages) == len(messages), "source media count mismatch")
    with tempfile.TemporaryDirectory(prefix=prefix + "verify-") as directory:
        db_paths, actual = await download(client, messages, directory, "db")
        for index, (db_msg, db_path, got, want) in enumerate(
            zip(messages, db_paths, actual, expected, strict=True)
        ):
            if got == want:
                continue
            kind, db_item = media(db_msg)
            if kind == "photo" and expected_dhashes and str(index) in expected_dhashes:
                src_hash, src_size = expected_dhashes[str(index)]
                try:
                    db_hash, db_size = await asyncio.to_thread(_dhash, db_path)
                except Exception:
                    require(
                        False,
                        "Uploaded photo differs from source; link blocked",
                    )
                distance = (src_hash ^ db_hash).bit_count()
                require(
                    distance <= 10 and _same_aspect_ratio(tuple(src_size), db_size),
                    f"Uploaded photo differs from source (dhash={distance}); link blocked",
                )
                continue
            if source_messages is not None:
                src_msg = source_messages[index]
                src_kind, src_item = media(src_msg, allow_protected=True)
                require(
                    src_kind == kind or {src_kind, kind} == {"video", "animation"},
                    f"Uploaded media differs from source ({kind} vs {src_kind}); link blocked",
                )
                # Telegram always re-compresses photos on upload; verify visually with dHash + aspect ratio.
                if kind == "photo" and source_client is not None:
                    src_paths, _ = await download(
                        source_client,
                        [src_msg],
                        directory,
                        f"src-{index}",
                        allow_protected=True,
                    )
                    try:
                        src_hash, src_size = await asyncio.to_thread(_dhash, src_paths[0])
                        db_hash, db_size = await asyncio.to_thread(_dhash, db_path)
                    except Exception:
                        require(
                            False,
                            "Uploaded photo differs from source; link blocked",
                        )
                    distance = (src_hash ^ db_hash).bit_count()
                    require(
                        distance <= 10 and _same_aspect_ratio(src_size, db_size),
                        f"Uploaded photo differs from source (dhash={distance}); link blocked",
                    )
                    continue
                # Telegram may remux MP4 containers (e.g. faststart moov atom); verify duration + dimensions.
                if kind in ("video", "animation"):
                    require(
                        Path(db_path).stat().st_size > 0
                        and _same_video_metadata(src_item, db_item),
                        f"Uploaded {kind} differs from source; link blocked",
                    )
                    continue
            require(
                False,
                f"Uploaded {kind} differs from source; link blocked",
            )
