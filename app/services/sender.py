from __future__ import annotations

from pathlib import Path

from telegram import InputMediaPhoto, InputMediaVideo
from telegram.error import TelegramError

from app.services.progress import ProgressReporter
from app.utils import chunked, is_photo, is_video, telegram_retry


def _collect_files(root_dir: Path) -> list[Path]:
    files: list[Path] = []
    for path in sorted(root_dir.rglob("*")):
        if path.is_file():
            files.append(path)
    return files


async def _send_photos(
    bot,
    chat_id: int,
    photos: list[Path],
    album_size: int,
    progress: ProgressReporter,
    sent: int,
    total: int,
    caption: str,
) -> int:
    for group in chunked(photos, album_size):
        handles = [p.open("rb") for p in group]
        media = []
        for idx, handle in enumerate(handles):
            item_caption = caption if idx == 0 else None
            media.append(InputMediaPhoto(media=handle, caption=item_caption))
        try:
            await telegram_retry(bot.send_media_group, chat_id=chat_id, media=media)
        except TelegramError:
            for path in group:
                with path.open("rb") as handle:
                    await telegram_retry(bot.send_document, chat_id=chat_id, document=handle)
        finally:
            for handle in handles:
                handle.close()
        sent += len(group)
        percent = sent / total * 100.0 if total else 100.0
        await progress.update(f"📤 Sending files ({sent} / {total})", percent, None)
    return sent


async def _send_videos(
    bot,
    chat_id: int,
    videos: list[Path],
    album_size: int,
    progress: ProgressReporter,
    sent: int,
    total: int,
    caption: str,
) -> int:
    for group in chunked(videos, album_size):
        handles = [p.open("rb") for p in group]
        media = []
        for idx, handle in enumerate(handles):
            item_caption = caption if idx == 0 else None
            media.append(
                InputMediaVideo(media=handle, caption=item_caption, supports_streaming=True)
            )
        try:
            await telegram_retry(bot.send_media_group, chat_id=chat_id, media=media)
        except TelegramError:
            for path in group:
                await _send_video(bot, chat_id, path, caption)
        finally:
            for handle in handles:
                handle.close()
        sent += len(group)
        percent = sent / total * 100.0 if total else 100.0
        await progress.update(f"📤 Sending files ({sent} / {total})", percent, None)
    return sent


async def send_photo_album(
    bot,
    chat_id: int,
    photos: list[Path],
    caption: str,
    reply_to_message_id: int | None = None,
) -> int:
    if not photos:
        return 0
    handles = [p.open("rb") for p in photos]
    media = []
    for idx, handle in enumerate(handles):
        item_caption = caption if idx == 0 else None
        media.append(InputMediaPhoto(media=handle, caption=item_caption))
    try:
        await telegram_retry(
            bot.send_media_group,
            chat_id=chat_id,
            media=media,
            reply_to_message_id=reply_to_message_id,
        )
    finally:
        for handle in handles:
            handle.close()
    return len(photos)


async def send_photo_albums(
    bot,
    chat_id: int,
    photos: list[Path],
    album_size: int,
    caption: str,
    progress: ProgressReporter | None = None,
    sent: int = 0,
    total: int | None = None,
    reply_to_message_id: int | None = None,
) -> int:
    total = total or len(photos)
    for group in chunked(photos, album_size):
        sent += await send_photo_album(bot, chat_id, group, caption, reply_to_message_id=reply_to_message_id)
        if progress:
            percent = sent / total * 100.0 if total else 100.0
            await progress.update(f"📤 Sending files ({sent} / {total})", percent, None)
    return sent


async def send_video_album(
    bot,
    chat_id: int,
    videos: list[Path],
    caption: str,
    reply_to_message_id: int | None = None,
) -> int:
    if not videos:
        return 0
    handles = [p.open("rb") for p in videos]
    media = []
    for idx, handle in enumerate(handles):
        item_caption = caption if idx == 0 else None
        media.append(
            InputMediaVideo(media=handle, caption=item_caption, supports_streaming=True)
        )
    try:
        await telegram_retry(
            bot.send_media_group,
            chat_id=chat_id,
            media=media,
            reply_to_message_id=reply_to_message_id,
        )
    finally:
        for handle in handles:
            handle.close()
    return len(videos)


async def send_video_albums(
    bot,
    chat_id: int,
    videos: list[Path],
    album_size: int,
    caption: str,
    progress: ProgressReporter | None = None,
    sent: int = 0,
    total: int | None = None,
    reply_to_message_id: int | None = None,
) -> int:
    total = total or len(videos)
    for group in chunked(videos, album_size):
        sent += await send_video_album(
            bot, chat_id, group, caption, reply_to_message_id=reply_to_message_id
        )
        if progress:
            percent = sent / total * 100.0 if total else 100.0
            await progress.update(f"📤 Sending files ({sent} / {total})", percent, None)
    return sent


async def _send_video(bot, chat_id: int, path: Path, caption: str) -> None:
    try:
        with path.open("rb") as handle:
            await telegram_retry(
                bot.send_video,
                chat_id=chat_id,
                video=handle,
                supports_streaming=True,
                caption=caption,
            )
    except TelegramError:
        with path.open("rb") as handle:
            await telegram_retry(bot.send_document, chat_id=chat_id, document=handle, caption=caption)


async def _send_document(bot, chat_id: int, path: Path, caption: str) -> None:
    with path.open("rb") as handle:
        await telegram_retry(bot.send_document, chat_id=chat_id, document=handle, caption=caption)


async def send_all(
    bot,
    chat_id: int,
    root_dir: Path,
    album_size: int,
    progress: ProgressReporter,
    caption: str,
) -> None:
    files = _collect_files(root_dir)
    total = len(files)
    if total == 0:
        await progress.update("📤 Sending files (0 / 0)", 100.0, "No files to send", force=True)
        return

    photos = [p for p in files if is_photo(p)]
    videos = [p for p in files if is_video(p)]
    others = [p for p in files if p not in photos and p not in videos]

    sent = 0
    if photos:
        sent = await _send_photos(bot, chat_id, photos, album_size, progress, sent, total, caption)

    if videos:
        sent = await _send_videos(bot, chat_id, videos, album_size, progress, sent, total, caption)

    for path in others:
        await _send_document(bot, chat_id, path, caption)
        sent += 1
        percent = sent / total * 100.0
        await progress.update(f"📤 Sending files ({sent} / {total})", percent, None)

    await progress.update(f"📤 Sending files ({sent} / {total})", 100.0, None, force=True)
