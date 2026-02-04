from __future__ import annotations

import asyncio
import shutil
import time
from pathlib import Path

import aiohttp
from telegram import Bot

from app.services.progress import ProgressReporter
from app.utils import human_bytes, telegram_retry

LOCAL_STORAGE_DIR = Path("/var/lib/telegram-bot-api")


async def _wait_for_local_download(
    path: Path,
    expected_size: int,
    progress: ProgressReporter,
    max_wait_seconds: float = 7200.0,
) -> None:
    start = time.monotonic()
    last_update = start
    last_pct = -1.0
    last_size = -1
    stable_ticks = 0

    while True:
        if time.monotonic() - start > max_wait_seconds:
            raise RuntimeError("Timed out waiting for local file download")

        if not path.exists():
            await progress.update_indeterminate("⬇️ Downloading ZIP", "Waiting for data...")
            await asyncio.sleep(1.0)
            continue

        size = path.stat().st_size
        now = time.monotonic()
        if expected_size > 0:
            percent = min(100.0, size / expected_size * 100.0)
            if (now - last_update) >= 1.0 or (percent - last_pct) >= 5.0:
                detail = f"{human_bytes(size)}/{human_bytes(expected_size)}"
                await progress.update("⬇️ Downloading ZIP", percent, detail)
                last_update = now
                last_pct = percent
            if size >= expected_size:
                return
        else:
            if size == last_size:
                stable_ticks += 1
            else:
                stable_ticks = 0
            last_size = size
            if (now - last_update) >= 1.0:
                await progress.update_indeterminate(
                    "⬇️ Downloading ZIP",
                    f"{human_bytes(size)} received",
                )
                last_update = now
            if stable_ticks >= 5:
                return

        await asyncio.sleep(1.0)


async def _copy_local_file(src_path: Path, dest_path: Path, progress: ProgressReporter) -> int:
    total = src_path.stat().st_size
    downloaded = 0
    start = time.monotonic()

    with src_path.open("rb") as src, dest_path.open("wb") as dst:
        while True:
            chunk = await asyncio.to_thread(src.read, 1024 * 1024)
            if not chunk:
                break
            dst.write(chunk)
            downloaded += len(chunk)
            elapsed = max(time.monotonic() - start, 0.01)
            speed = downloaded / elapsed
            percent = downloaded / total * 100.0 if total else 0.0
            speed_mb = speed / (1024 * 1024)
            detail = f"{human_bytes(downloaded)}/{human_bytes(total)} at {speed_mb:.2f} MB/s"
            await progress.update("⬇️ Downloading ZIP", percent, detail)

    await progress.update("⬇️ Downloading ZIP", 100.0, "Download complete", force=True)
    return downloaded


async def _copy_local_file_fast(src_path: Path, dest_path: Path) -> int:
    await asyncio.to_thread(shutil.copyfile, src_path, dest_path)
    return dest_path.stat().st_size


async def download_file(
    bot: Bot,
    file_id: str,
    dest_path: Path,
    progress: ProgressReporter,
) -> int:
    tg_file = await telegram_retry(bot.get_file, file_id)
    file_path = tg_file.file_path
    if not file_path:
        raise RuntimeError("Missing file path from Telegram")
    expected_size = tg_file.file_size or 0

    dest_path.parent.mkdir(parents=True, exist_ok=True)

    # Local Bot API returns absolute paths in local mode
    src_path = Path(file_path)
    if src_path.is_absolute() and LOCAL_STORAGE_DIR in src_path.parents:
        await _wait_for_local_download(src_path, expected_size, progress)
        # Local API already downloaded the file; copy it quickly into work dir.
        copied = await _copy_local_file_fast(src_path, dest_path)
        await progress.update("⬇️ Downloading ZIP", 100.0, "Download complete", force=True)
        return copied

    if file_path.startswith("http://") or file_path.startswith("https://"):
        url = file_path
    else:
        base = bot.base_file_url or ""
        base = base.rstrip("/")
        url = f"{base}/{file_path.lstrip('/')}"

    timeout = aiohttp.ClientTimeout(total=None, connect=10, sock_read=300)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(url) as resp:
            resp.raise_for_status()
            total = resp.content_length or 0
            downloaded = 0
            start = time.monotonic()
            last_update = start
            last_pct = -1.0

            with dest_path.open("wb") as f:
                async for chunk in resp.content.iter_chunked(1024 * 1024):
                    f.write(chunk)
                    downloaded += len(chunk)
                    now = time.monotonic()
                    if total:
                        percent = downloaded / total * 100.0
                        if (now - last_update) >= 1.0 or (percent - last_pct) >= 5.0:
                            elapsed = max(now - start, 0.01)
                            speed = downloaded / elapsed
                            speed_mb = speed / (1024 * 1024)
                            detail = (
                                f"{human_bytes(downloaded)}/{human_bytes(total)} "
                                f"at {speed_mb:.2f} MB/s"
                            )
                            await progress.update("⬇️ Downloading ZIP", percent, detail)
                            last_update = now
                            last_pct = percent
                    else:
                        if (now - last_update) >= 1.0:
                            detail = f"{human_bytes(downloaded)} downloaded"
                            await progress.update_indeterminate("⬇️ Downloading ZIP", detail)
                            last_update = now

    await progress.update("⬇️ Downloading ZIP", 100.0, "Download complete", force=True)
    return downloaded
