from __future__ import annotations

import logging
import shutil
import time
import re
import uuid
from pathlib import Path

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.constants import ChatType
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

from app.config import Config
from app.services.cleanup import cleanup_job, cleanup_old_jobs
from app.services.downloader import download_file
from app.services.extractor import (
    CorruptArchive,
    ExtractionError,
    PasswordRequired,
    SafetyBlocked,
    WrongPassword,
    check_disk_space,
    extract_archive,
    inspect_archive,
    validate_archive,
)
from app.services.progress import ProgressReporter
from app.services.sender import send_all, send_photo_album, send_photo_albums
from app.utils import (
    ensure_dir,
    format_duration,
    human_bytes,
    is_photo,
    is_zip_file,
    safe_filename,
)

logger = logging.getLogger(__name__)
ALBUM_SIZE = 9


def _get_config(context: ContextTypes.DEFAULT_TYPE) -> Config:
    return context.application.bot_data["config"]


def _get_photo_jobs(context: ContextTypes.DEFAULT_TYPE) -> dict:
    return context.application.bot_data.setdefault("photo_jobs", {})


def _build_controls(job_id: str) -> InlineKeyboardMarkup:
    buttons = [
        [
            InlineKeyboardButton("▶ Continue", callback_data=f"cont:{job_id}"),
        ],
        [
            InlineKeyboardButton("📣 Post to Channel", callback_data=f"post:{job_id}"),
        ],
        [
            InlineKeyboardButton("💬 Comment under Channel Post", callback_data=f"comment:{job_id}"),
        ],
        [
            InlineKeyboardButton("🛑 Cancel & Cleanup", callback_data=f"cancel:{job_id}"),
        ],
    ]
    return InlineKeyboardMarkup(buttons)


def _build_password_controls(job_id: str) -> InlineKeyboardMarkup:
    buttons = [
        [
            InlineKeyboardButton("▶ Continue without password", callback_data=f"pwskip:{job_id}"),
        ]
    ]
    return InlineKeyboardMarkup(buttons)


def _discard_active_job(context: ContextTypes.DEFAULT_TYPE, job_dir: Path) -> None:
    active_jobs = context.application.bot_data.setdefault("active_jobs", set())
    active_jobs.discard(job_dir)


def _is_admin(update: Update, config: Config) -> bool:
    user = update.effective_user
    return bool(user and user.id == config.admin_id)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    await update.message.reply_text(
        "Send me a ZIP file and I will extract it and send the contents back."
    )


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    await update.message.reply_text(
        "Upload a ZIP (up to the configured limit). If it is password-protected, I will ask for the password."
    )


async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    if not message or not message.document or not message.from_user:
        return

    config = _get_config(context)
    if context.user_data.get("pending_job"):
        await message.reply_text("You have a pending password request. Reply with the password first.")
        return

    document = message.document
    filename = safe_filename(document.file_name or "archive.zip")

    if not is_zip_file(filename, document.mime_type):
        await message.reply_text("Not a ZIP file. Please send a .zip archive.")
        return

    if document.file_size and document.file_size > config.max_zip_bytes:
        await message.reply_text(
            f"File too large. Limit is {config.max_zip_gb} GB."
        )
        return

    job_id = uuid.uuid4().hex
    job_dir = config.work_dir / str(message.from_user.id) / job_id
    ensure_dir(job_dir)
    zip_path = job_dir / filename
    extract_dir = job_dir / "extracted"

    progress_msg = await message.reply_text("⏳ Processing started...", quote=True)
    progress = ProgressReporter(
        bot=context.bot,
        chat_id=message.chat_id,
        message_id=progress_msg.message_id,
    )

    active_jobs = context.application.bot_data.setdefault("active_jobs", set())
    active_jobs.add(job_dir)

    pending_password = True
    try:
        await progress.update(
            "🔐 Password",
            0.0,
            "Reply with the password, or tap Continue without password",
            force=True,
        )
        await message.reply_text(
            "If this ZIP has a password, reply with it now. Otherwise tap Continue without password.",
            reply_markup=_build_password_controls(job_id),
        )
        context.user_data["pending_job"] = {
            "job_id": job_id,
            "job_dir": str(job_dir),
            "zip_path": str(zip_path),
            "extract_dir": str(extract_dir),
            "progress_message_id": progress_msg.message_id,
            "attempts": 0,
            "file_id": document.file_id,
            "filename": filename,
        }
        return
    except Exception:
        logger.exception("Unexpected error")
        await progress.fail("Unexpected error")
        await message.reply_text("Unexpected error while processing the ZIP.")
    finally:
        if not pending_password:
            cleanup_job(job_dir)
            active_jobs.discard(job_dir)


async def handle_password_reply(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    if not message or not message.text or not message.from_user:
        return

    job = context.user_data.get("pending_job")
    if not job:
        return

    password = message.text.strip()
    if not password:
        await message.reply_text("Password cannot be empty. Try again.")
        return

    await _process_pending_job(message, context, password=password)


async def handle_password_skip(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data:
        return
    await query.answer()

    _, _, job_id = query.data.partition(":")
    job = context.user_data.get("pending_job")
    if not job or job.get("job_id") != job_id:
        await query.message.reply_text("No pending job.")
        return

    await _process_pending_job(query.message, context, password=None)


async def _process_pending_job(
    message,
    context: ContextTypes.DEFAULT_TYPE,
    password: str | None,
) -> None:
    job = context.user_data.get("pending_job")
    if not job:
        return

    config = _get_config(context)
    job_dir = Path(job["job_dir"])
    job_id = job["job_id"]
    zip_path = Path(job["zip_path"])
    extract_dir = Path(job["extract_dir"])
    file_id = job.get("file_id")

    progress = ProgressReporter(
        bot=context.bot,
        chat_id=message.chat_id,
        message_id=job["progress_message_id"],
    )

    active_jobs = context.application.bot_data.setdefault("active_jobs", set())
    active_jobs.add(job_dir)

    try:
        await progress.update("⬇️ Downloading ZIP", 0.0, "Starting", force=True)
        if not zip_path.exists():
            if not file_id:
                context.user_data.pop("pending_job", None)
                await message.reply_text("The pending job has expired. Please resend the ZIP.")
                return
            downloaded = await download_file(context.bot, file_id, zip_path, progress)
        else:
            downloaded = zip_path.stat().st_size

        if downloaded > config.max_zip_bytes:
            await progress.fail(f"File too large ({config.max_zip_gb} GB limit)")
            await message.reply_text(f"File too large. Limit is {config.max_zip_gb} GB.")
            context.user_data.pop("pending_job", None)
            cleanup_job(job_dir)
            _discard_active_job(context, job_dir)
            return

        await progress.update("📦 Extracting files", 0.0, "Inspecting archive", force=True)
        needs_inspection = False
        try:
            info = await inspect_archive(zip_path, password=password)
        except PasswordRequired:
            info = None
            needs_inspection = True

        if info:
            validate_archive(
                info,
                zip_size=downloaded,
                max_files=config.max_files,
                max_total=config.max_extracted_bytes,
                max_ratio=config.max_expansion_ratio,
            )
            check_disk_space(config.work_dir, info.total_size)

        if needs_inspection:
            await progress.fail("Password required")
            await message.reply_text("This ZIP is password-protected. Reply with the password.")
            return

        ensure_dir(extract_dir)
        await extract_archive(zip_path, extract_dir, password, progress)

        photos = sorted([p for p in extract_dir.rglob("*") if p.is_file() and is_photo(p)])
        if photos:
            await progress.update("📤 Sending photos (1 / ?)", 0.0, "Sending first album", force=True)
            sent = await send_photo_album(
                context.bot,
                message.chat_id,
                photos[:ALBUM_SIZE],
                config.default_caption,
            )
            remaining = photos[sent:]
            if remaining:
                jobs = _get_photo_jobs(context)
                jobs[job_id] = {
                    "job_id": job_id,
                    "photos": [str(p) for p in photos],
                    "current_index": sent,
                    "work_dir": str(job_dir),
                    "chat_id": message.chat_id,
                }
                await message.reply_text("Choose an action:", reply_markup=_build_controls(job_id))
                context.user_data.pop("pending_job", None)
            else:
                await progress.success()
                await message.reply_text("✅ Done & Cleanup")
                cleanup_job(job_dir)
                _discard_active_job(context, job_dir)
            return

        await progress.update("📤 Sending files", 0.0, "Starting", force=True)
        await send_all(
            context.bot,
            message.chat_id,
            extract_dir,
            config.photo_album_size,
            progress,
            config.default_caption,
        )
        await progress.success()
        await message.reply_text("✅ All files sent. Extraction completed.")

        context.user_data.pop("pending_job", None)
        cleanup_job(job_dir)
        _discard_active_job(context, job_dir)
    except WrongPassword:
        job["attempts"] += 1
        if job["attempts"] >= 3:
            context.user_data.pop("pending_job", None)
            cleanup_job(job_dir)
            _discard_active_job(context, job_dir)
            await progress.fail("Wrong password (too many attempts)")
            await message.reply_text("Wrong password too many times. Job cancelled.")
        else:
            await message.reply_text("Wrong password. Try again.")
    except CorruptArchive:
        context.user_data.pop("pending_job", None)
        cleanup_job(job_dir)
        _discard_active_job(context, job_dir)
        await progress.fail("Corrupted or unsupported ZIP archive")
        await message.reply_text("Corrupted or unsupported ZIP archive.")
    except SafetyBlocked as exc:
        await progress.fail(str(exc))
        context.user_data.pop("pending_job", None)
        cleanup_job(job_dir)
        _discard_active_job(context, job_dir)
        await message.reply_text(f"Safety blocked: {exc}")
    except Exception:
        logger.exception("Unexpected error in pending job flow")
        await progress.fail("Unexpected error")
        context.user_data.pop("pending_job", None)
        cleanup_job(job_dir)
        _discard_active_job(context, job_dir)
        await message.reply_text("Unexpected error while processing the ZIP.")


async def status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    config = _get_config(context)
    if not _is_admin(update, config):
        await update.message.reply_text("Admin only command.")
        return

    free = shutil.disk_usage(config.work_dir)
    uptime = format_duration(time.time() - context.application.bot_data.get("start_time", time.time()))
    active_jobs = len(context.application.bot_data.get("active_jobs", set()))

    await update.message.reply_text(
        "Status\n"
        f"Uptime: {uptime}\n"
        f"Disk free: {human_bytes(free.free)}\n"
        f"Disk used: {human_bytes(free.used)}\n"
        f"Active jobs: {active_jobs}"
    )


async def limits_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    config = _get_config(context)
    if not _is_admin(update, config):
        await update.message.reply_text("Admin only command.")
        return

    await update.message.reply_text(
        "Limits\n"
        f"MAX_ZIP_GB={config.max_zip_gb}\n"
        f"MAX_EXTRACTED_GB={config.max_extracted_gb}\n"
        f"MAX_FILES={config.max_files}\n"
        f"MAX_EXPANSION_RATIO={config.max_expansion_ratio}\n"
        f"PHOTO_ALBUM_SIZE={config.photo_album_size}\n"
        f"CLEANUP_TTL_MINUTES={config.cleanup_ttl_minutes}"
    )


async def setlimits_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    config = _get_config(context)
    if not _is_admin(update, config):
        await update.message.reply_text("Admin only command.")
        return

    if not context.args:
        await update.message.reply_text("Usage: /setlimits KEY=VALUE ...")
        return

    errors = []
    for token in context.args:
        if "=" not in token:
            errors.append(f"Invalid token: {token}")
            continue
        key, value = token.split("=", 1)
        key = key.upper()
        try:
            if key == "MAX_ZIP_GB":
                config.max_zip_gb = float(value)
            elif key == "MAX_EXTRACTED_GB":
                config.max_extracted_gb = float(value)
            elif key == "MAX_FILES":
                config.max_files = int(value)
            elif key == "MAX_EXPANSION_RATIO":
                config.max_expansion_ratio = int(value)
            elif key == "PHOTO_ALBUM_SIZE":
                config.photo_album_size = int(value)
            elif key == "CLEANUP_TTL_MINUTES":
                config.cleanup_ttl_minutes = int(value)
            else:
                errors.append(f"Unknown key: {key}")
        except ValueError:
            errors.append(f"Invalid value for {key}: {value}")

    if config.max_zip_gb <= 0 or config.max_extracted_gb <= 0:
        errors.append("MAX_ZIP_GB and MAX_EXTRACTED_GB must be > 0")
    if config.max_extracted_gb < config.max_zip_gb:
        errors.append("MAX_EXTRACTED_GB must be >= MAX_ZIP_GB")
    if config.max_files <= 0:
        errors.append("MAX_FILES must be > 0")
    if config.max_expansion_ratio < 1:
        errors.append("MAX_EXPANSION_RATIO must be >= 1")
    if not 1 <= config.photo_album_size <= 10:
        errors.append("PHOTO_ALBUM_SIZE must be between 1 and 10")
    if config.cleanup_ttl_minutes < 1:
        errors.append("CLEANUP_TTL_MINUTES must be >= 1")

    if errors:
        await update.message.reply_text("Errors:\n" + "\n".join(errors))
        return

    await update.message.reply_text("Limits updated for this runtime.")


async def cleanup_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    config = _get_config(context)
    if not _is_admin(update, config):
        await update.message.reply_text("Admin only command.")
        return

    removed = cleanup_old_jobs(config.work_dir, config.cleanup_ttl_minutes)
    await update.message.reply_text(f"Cleanup removed {removed} job(s).")


async def _handle_continue(update: Update, context: ContextTypes.DEFAULT_TYPE, job_id: str) -> None:
    jobs = _get_photo_jobs(context)
    job = jobs.get(job_id)
    if not job:
        await update.callback_query.message.reply_text("No active job.")
        return

    photos = [Path(p) for p in job["photos"]]
    idx = int(job.get("current_index", 0))
    if idx >= len(photos):
        await update.callback_query.message.reply_text("✅ Done & Cleanup")
        cleanup_job(Path(job["work_dir"]))
        _discard_active_job(context, Path(job["work_dir"]))
        jobs.pop(job_id, None)
        return

    try:
        await send_photo_albums(
            context.bot,
            job["chat_id"],
            photos[idx:],
            ALBUM_SIZE,
            _get_config(context).default_caption,
        )
    except TelegramError:
        await update.callback_query.message.reply_text("Failed to send photos. Try again.")
        return
    job["current_index"] = len(photos)
    await update.callback_query.message.reply_text("✅ Done & Cleanup")
    cleanup_job(Path(job["work_dir"]))
    _discard_active_job(context, Path(job["work_dir"]))
    jobs.pop(job_id, None)
    return


async def _handle_post_channel(update: Update, context: ContextTypes.DEFAULT_TYPE, job_id: str) -> None:
    config = _get_config(context)
    if not config.channel_id:
        await update.callback_query.message.reply_text("CHANNEL_ID is not set.")
        return

    jobs = _get_photo_jobs(context)
    job = jobs.get(job_id)
    if not job:
        await update.callback_query.message.reply_text("No active job.")
        return

    photos = [Path(p) for p in job["photos"]]
    idx = int(job.get("current_index", 0))
    if idx >= len(photos):
        await update.callback_query.message.reply_text("✅ Done & Cleanup")
        cleanup_job(Path(job["work_dir"]))
        _discard_active_job(context, Path(job["work_dir"]))
        jobs.pop(job_id, None)
        return

    try:
        await send_photo_albums(
            context.bot,
            config.channel_id,
            photos[idx:],
            ALBUM_SIZE,
            config.default_caption,
        )
    except TelegramError:
        await update.callback_query.message.reply_text("Failed to post to channel. Check permissions.")
        return
    await update.callback_query.message.reply_text("✅ Posted to channel.")
    cleanup_job(Path(job["work_dir"]))
    _discard_active_job(context, Path(job["work_dir"]))
    jobs.pop(job_id, None)


async def _handle_comment_request(update: Update, context: ContextTypes.DEFAULT_TYPE, job_id: str) -> None:
    jobs = _get_photo_jobs(context)
    job = jobs.get(job_id)
    if not job:
        await update.callback_query.message.reply_text("No active job.")
        return

    context.user_data["pending_comment_job"] = job_id
    context.user_data["pending_comment_group_id"] = None
    context.user_data["pending_comment_msg_id"] = None
    await update.callback_query.message.reply_text(
        "Send the channel post link or forward the post here."
    )


async def _handle_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE, job_id: str) -> None:
    jobs = _get_photo_jobs(context)
    job = jobs.pop(job_id, None)
    if job:
        cleanup_job(Path(job["work_dir"]))
        _discard_active_job(context, Path(job["work_dir"]))
    await update.callback_query.message.reply_text("Canceled.")


async def handle_controls(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data:
        return
    await query.answer()

    action, _, job_id = query.data.partition(":")
    if not job_id:
        return

    if action == "cont":
        await _handle_continue(update, context, job_id)
    elif action == "post":
        await _handle_post_channel(update, context, job_id)
    elif action == "comment":
        await _handle_comment_request(update, context, job_id)
    elif action == "cancel":
        await _handle_cancel(update, context, job_id)


def _extract_post_link(text: str) -> tuple[str | None, int | None]:
    text = text.strip()
    match = re.search(r"(?:https?://)?t\.me/c/(\d+)/(\d+)", text)
    if match:
        channel_id = f"-100{match.group(1)}"
        return channel_id, int(match.group(2))
    match = re.search(r"(?:https?://)?t\.me/([A-Za-z0-9_]+)/(\d+)", text)
    if match:
        return f"@{match.group(1)}", int(match.group(2))
    return None, None


async def _resolve_comment_target(
    message, context: ContextTypes.DEFAULT_TYPE
) -> tuple[int | None, int | None, str | None, bool]:
    discussion_chat_id = None
    reply_to = None
    used_link = False

    if message.is_automatic_forward and message.chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
        discussion_chat_id = message.chat_id
        reply_to = message.message_id
        return discussion_chat_id, reply_to, None, used_link

    if message.forward_origin and message.forward_origin.type.name == "CHANNEL":
        try:
            channel_chat = await context.bot.get_chat(message.forward_origin.chat.id)
            discussion_chat_id = channel_chat.linked_chat_id
            reply_to = None
            if not discussion_chat_id:
                return None, None, "Comments are not enabled for that channel.", used_link
            return discussion_chat_id, reply_to, None, used_link
        except TelegramError:
            return None, None, "Failed to resolve channel discussion group.", used_link

    if message.text:
        channel_ref, _ = _extract_post_link(message.text)
        if channel_ref:
            used_link = True
            try:
                channel_chat = await context.bot.get_chat(channel_ref)
                discussion_chat_id = channel_chat.linked_chat_id
                if not discussion_chat_id:
                    return None, None, "Comments are not enabled for that channel.", used_link
                reply_to = None
                return discussion_chat_id, reply_to, None, used_link
            except TelegramError:
                return None, None, "Invalid channel link or bot has no access.", used_link

    return None, None, "Please send a valid channel post link or forward the post.", used_link


async def handle_forwarded_post(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    if not message:
        return

    job_id = context.user_data.get("pending_comment_job")
    if not job_id:
        return

    # Avoid handling the same forwarded media group multiple times
    media_group_id = message.media_group_id
    if media_group_id:
        if context.user_data.get("last_forward_group_id") == media_group_id:
            return
        context.user_data["last_forward_group_id"] = media_group_id

    jobs = _get_photo_jobs(context)
    job = jobs.get(job_id)
    if not job:
        context.user_data.pop("pending_comment_job", None)
        await message.reply_text("No active job.")
        return

    discussion_chat_id, reply_to, error_msg, used_link = await _resolve_comment_target(message, context)
    if not discussion_chat_id:
        await message.reply_text(error_msg or "Please send a valid channel post link or forward the post.")
        return

    photos = [Path(p) for p in job["photos"]]
    idx = int(job.get("current_index", 0))
    if idx >= len(photos):
        await message.reply_text("✅ Done & Cleanup")
        cleanup_job(Path(job["work_dir"]))
        _discard_active_job(context, Path(job["work_dir"]))
        jobs.pop(job_id, None)
        context.user_data.pop("pending_comment_job", None)
        return

    try:
        await send_photo_albums(
            context.bot,
            discussion_chat_id,
            photos[idx:],
            ALBUM_SIZE,
            _get_config(context).default_caption,
            reply_to_message_id=reply_to,
        )
    except TelegramError:
        await message.reply_text("Failed to comment. Check discussion permissions.")
        return
    if used_link and reply_to is None:
        await message.reply_text("✅ Posted in discussion group. For a true comment, forward the discussion post.")
    else:
        await message.reply_text("✅ Commented under channel post.")
    cleanup_job(Path(job["work_dir"]))
    _discard_active_job(context, Path(job["work_dir"]))
    jobs.pop(job_id, None)
    context.user_data.pop("pending_comment_job", None)


def register_handlers(app) -> None:
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("status", status_cmd))
    app.add_handler(CommandHandler("limits", limits_cmd))
    app.add_handler(CommandHandler("setlimits", setlimits_cmd))
    app.add_handler(CommandHandler("cleanup", cleanup_cmd))

    app.add_handler(MessageHandler(filters.Document.ALL, handle_document))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_password_reply))
    app.add_handler(CallbackQueryHandler(handle_password_skip, pattern=r"^pwskip:"))
    app.add_handler(CallbackQueryHandler(handle_controls))
    app.add_handler(MessageHandler(filters.FORWARDED | filters.TEXT, handle_forwarded_post), group=1)
