import asyncio
import functools
import logging
import pathlib
import time
from typing import Any, Awaitable, Dict, List, Tuple

import yt_dlp
from yt_dlp.utils import DownloadError

from ytsync.modules import config
from ytsync.remote import transfer
from ytsync.youtube import checkpoint, cli, hooks, squire

LOGGER = logging.getLogger("ytsync")


def generate_params(audio_only: bool, destination: pathlib.Path, stats: Dict[str, List[str]]) -> Dict[str, Any]:
    """Generate the parameters for the yt_dlp module.

    Args:
        audio_only: Bool flag to indicate if only audio should be downloaded.
        destination: Destination path.
        stats: Statistics dictionary.

    Returns:
        Dict[str, Any]:
        Returns the parameters for the yt_dlp module.
    """
    options: Dict[str, Any] = {
        "logger": LOGGER,
        "quiet": True,
        "format": "bestaudio/best" if audio_only else "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]",
        "ignoreerrors": False,
        "outtmpl": str(destination.joinpath(config.YT_FILENAME_TEMPLATE)),
        "writethumbnail": True,
    }
    if audio_only:
        options["postprocessors"] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "0",
            },
            {
                "key": "FFmpegMetadata",
            },
            {
                "key": "EmbedThumbnail",
            },
        ]
    else:
        options["postprocessors"] = [
            {
                "key": "FFmpegVideoRemuxer",
                "preferedformat": "mp4",
            },
            {
                "key": "FFmpegMetadata",
            },
            {
                "key": "EmbedThumbnail",
            },
        ]
        options["progress_hooks"] = [
            functools.partial(
                hooks.download_progress_hook,
                stats=stats,
            )
        ]

    return squire.add_optional_params(options)


def _batched(items: List[Tuple[str, pathlib.Path]], size: int) -> List[List[Tuple[str, pathlib.Path]]]:
    """Split a list of (url, filepath) pairs into chunks of at most 'size' items.

    Args:
        items: List of (url, filepath) pairs to split.
        size: Maximum number of items per chunk.

    Returns:
        List[List[Tuple[str, pathlib.Path]]]:
        A list of chunks, each with at most 'size' items.
    """
    return [items[index : index + size] for index in range(0, len(items), size)]  # noqa: E203


async def download_ydl(
    ydl: yt_dlp.YoutubeDL, url: str, filepath: pathlib.Path, stats: Dict[str, List[str]], audio_only: bool
) -> None:
    """Downloads using the yt-dlp library."""
    with ydl:
        if await asyncio.to_thread(ydl.download, [url]):
            raise DownloadError(msg=f"Download failed for url: {url} -> {filepath.name}")
        if audio_only:
            LOGGER.info("Download successful for url: %s -> %s", url, filepath.name)
            stats["downloaded"].append(filepath.name)


async def download_cli(
    url: str,
    filepath: pathlib.Path,
    stats: Dict[str, List[str]],
    audio_only: bool,
    destination: pathlib.Path,
) -> Tuple[bool, Awaitable | None]:
    """Downloads using the yt-dlp CLI."""
    LOGGER.warning("Download failed for url: %s -> %s", url, filepath.name)
    cli_attempt = await cli.download_track(url, destination, audio_only)
    if cli_attempt and transfer.rsync.is_enabled:
        stats["downloaded"].append(filepath.name)
        LOGGER.info("CLI attempt was successful, file saved at: %s; initiating rsync...", str(filepath))
        task = hooks.postprocess_hook(
            local_path=str(filepath),
            stats=stats,
        )
        return cli_attempt, task
    elif cli_attempt:
        stats["downloaded"].append(filepath.name)
        LOGGER.info("CLI attempt was successful, file saved at: %s", str(filepath))
    return cli_attempt, None


async def download_alt(
    ydl: yt_dlp.YoutubeDL,
    url: str,
    filepath: pathlib.Path,
    stats: Dict[str, List[str]],
    audio_only: bool,
    destination: pathlib.Path,
) -> Awaitable | None:
    """Downloader function for alternative download methods.

    Args:
        ydl: YoutubeDL object.
        url: URL to submit the request.
        filepath: Path to the file to download.
        stats: Dictionary to store/append statistics.
        audio_only: Whether to download only the audio.
        destination: Path to save the downloaded file.

    Returns:
        Awaitable | None:
        Returns an awaitable task if there is an async task to gather.
    """
    task = None
    # MARK: Edge case where a parent directory can be missing when downloading the filepath
    filepath.parent.mkdir(exist_ok=True, parents=True)
    # MARK: If the file already exists [OR] download tester is enabled, skip the download and initiate rsync if enabled
    # A filepath can exist and be present in the url_file_map, if the file is available locally, but missing in remote
    # Partially downloaded files WILL NEVER have the same file extension as the final file, so '> 0' check is sufficient
    if config.env.download_tester or (filepath.exists() and filepath.stat().st_size > 0):
        if config.env.download_tester:
            LOGGER.info("Download tester enabled, skipping [%s] - %s", url, filepath)
            filepath.touch(mode=0o644, exist_ok=True)
        else:
            LOGGER.info(
                "File already exists, skipping [%s] - %s [%s]",
                url,
                filepath,
                squire.size_converter(filepath.stat().st_size),
            )
        stats["downloaded"].append(filepath.name)
        if transfer.rsync.is_enabled:
            return hooks.postprocess_hook(
                local_path=str(filepath),
                stats=stats,
            )
        return None
    try:
        await download_ydl(ydl, url, filepath, stats, audio_only)
    except DownloadError as error:
        # 'task' exists only when 'cli_result' is a non-zero value
        cli_result, task = await download_cli(url, filepath, stats, audio_only, destination)
        if not cli_result:
            LOGGER.warning("CLI attempt failed, assuming download failed")
            LOGGER.error(error)
            stats["download_failed"].append(filepath.name)
    return task


async def download(
    checkpoint_stats: checkpoint.Checkpoint,
    preprocess_stats: squire.PreProcessor,
) -> checkpoint.Checkpoint:
    """Downloads the content from a given url and returns download/transfer statistics.

    Args:
        checkpoint_stats: Checkpoint object.
        preprocess_stats: PreProcessor object.

    Returns:
        checkpoint.Checkpoint:
        Returns the updated Checkpoint object.
    """
    start = time.time()
    checkpoint_stats.download_start = config.now()
    stats: Dict[str, List[str]] = {
        "downloaded": [],
        "download_failed": [],
    }

    name = checkpoint_stats.name
    url_file_map = preprocess_stats.url_file_map
    total_files = preprocess_stats.total_files or len(preprocess_stats.url_file_map)
    destination = checkpoint_stats.initial_destination
    audio_only = checkpoint_stats.source_system.audio_only
    extension = ".mp3" if audio_only else ".mp4"
    options = generate_params(audio_only=audio_only, destination=destination, stats=stats)
    if len(url_file_map) == 1 and checkpoint_stats.preflight.total > 1:
        LOGGER.warning(
            "'url_file_map' contains a single entry, while the total URLs in preflight is %d",
            checkpoint_stats.preflight.total,
        )
        # yt-dlp's own pacing for whole-playlist runs
        options.update(sleep_interval=1, max_sleep_interval=3)
    transfer_pool = []
    if transfer.rsync.is_enabled:
        stats.update(
            {
                "transferred": [],
                "transfer_failed": [],
            }
        )

        def hook(local_path: str) -> None:
            """Function to create a post-process hook to initiate rsync in the background."""
            # noinspection bad-argument-type
            if pending_task := hooks.postprocess_hook(
                local_path=local_path,
                stats=stats,
            ):
                transfer_pool.append(pending_task)

        options["post_hooks"] = [hook]

    # noinspection bad-argument-type
    with yt_dlp.YoutubeDL(options) as ydl:
        # yt_dlp is single threaded, but it will fail or skip based on 'ignoreerrors' flag
        # This monotonic loop is to properly capture individual errors and attach custom handlers
        # MARK: Files are processed in 'max_sequence' sized batches. Each batch starts 'cooldown_interval' seconds
        # after the previous batch STARTED (not after it finished), which matches the schedule planned in
        # 'queue.plan'. If a batch overruns the cooldown, the next one starts after a minimum 3s pause.
        # This keeps a large playlist from hammering the source with hundreds of back-to-back requests, while
        # a small request isn't held up by work that belongs to a different job entirely.
        # Within a batch, each url is also followed by a 1s pause for pacing.
        loop = asyncio.get_running_loop()
        started = loop.time()
        batches = list(_batched(list(url_file_map.items()), config.env.max_sequence))
        for batch_index, batch in enumerate(batches):
            if batch_index and not config.env.download_tester:
                # Anchor to the plan (start + index * cooldown), but always pause at least a few seconds
                wait = max(3.0, started + batch_index * config.env.cooldown_interval - loop.time())
                LOGGER.info(
                    "Cooling down for %ds before batch %d/%d (%d files) for %r",
                    wait,
                    batch_index + 1,
                    len(batches),
                    len(batch),
                    name,
                )
                await asyncio.sleep(wait)
            for url, filepath in batch:
                if task := await download_alt(ydl, url, filepath, stats, audio_only, destination):
                    transfer_pool.append(task)
                await asyncio.sleep(1)

    if len(stats["download_failed"]) == len(url_file_map):
        if total_files is None:
            raise RuntimeError(f"Failed to download {name!r}")
        else:
            joined = "\n".join(f"• {item}" for item in stats["download_failed"])
            raise RuntimeError(f"{len(url_file_map)} download(s) failed for {name!r}\n{joined}")
    checkpoint_stats.downloaded = stats["downloaded"]
    checkpoint_stats.download_failed = stats["download_failed"]
    if transfer.rsync.is_enabled:
        LOGGER.info("Waiting on transfers for: %s", name)
        await asyncio.gather(*transfer_pool)
        checkpoint_stats.transferred = stats["transferred"]
        checkpoint_stats.transfer_failed = stats["transfer_failed"]
        transferred = len(stats["transferred"])
        transfer_failed = len(stats["transfer_failed"])
        if not any((transferred, transfer_failed)):
            raise RuntimeError(f"No files transferred for {name!r}")
        if not transferred and transfer_failed:
            joined = "\n".join(f"• {item}" for item in stats["transfer_failed"])
            raise RuntimeError(f"All transfers failed for {name!r}\n{joined}")
        LOGGER.info("All transfers completed for %s (successful=%d, failed=%d)", name, transferred, transfer_failed)
        try:
            playlist_map_result = await squire.playlist_map(preprocess_stats)
            playlist_id = (
                await transfer.rsync.create_playlist(
                    destination,
                    extension,
                    ordered_files=[v.name for v in playlist_map_result.values()],
                )
                if checkpoint_stats.is_playlist
                else None
            )
        except Exception as error:
            LOGGER.exception("Failed to create remote playlist for %s: %s", name, error)
            playlist_id = "Failed to create remote playlist for {!r}: {}".format(name, error)
    else:
        try:
            playlist_map_result = await squire.playlist_map(preprocess_stats)
            playlist_id = (
                await create_local_playlist(
                    destination,
                    extension,
                    resolved_urls=preprocess_stats.playlist_order,
                    url_file_map=playlist_map_result,
                )
                if checkpoint_stats.is_playlist
                else None
            )
        except Exception as error:
            LOGGER.exception("Failed to create local playlist for %s: %s", name, error)
            playlist_id = "Failed to create playlist for {!r}: {}".format(name, error)
    checkpoint_stats.playlist_id = playlist_id
    checkpoint_stats.runtime = float(round(time.time() - start, 2))
    return checkpoint_stats


async def create_local_playlist(
    destination: pathlib.Path,
    extension: str,
    resolved_urls: list | None = None,
    url_file_map: dict | None = None,
) -> str | None:
    """Create a .m3u file on the local machine preserving playlist order.

    Args:
        destination: Destination directory.
        extension: File extension to filter (e.g., '.mp3' or '.mp4').
        resolved_urls: List of URLs in playlist order (from metadata).
        url_file_map: Mapping of URL to filepath.
    """
    destination = destination.resolve()
    destination.mkdir(parents=True, exist_ok=True)
    filepath = destination / f"{destination.name}.m3u"

    # If we have playlist order information, use it to create the playlist
    if resolved_urls and url_file_map:
        files = []
        for url in resolved_urls:
            if url in url_file_map:
                file_path = url_file_map[url]
                if file_path.exists():
                    files.append(file_path.name)
        if files:
            LOGGER.info("Creating local playlist: %s with %d files (preserving order)", filepath, len(files))
            with filepath.open("w", encoding="utf-8") as playlist_file:
                playlist_file.write("\n".join(files) + "\n")
            return str(filepath)

    # Fallback: use filesystem order (alphabetical by filename)
    # Filter out macOS AppleDouble resource fork files (._*)
    if files := [file.name for file in destination.glob(f"*{extension}") if not file.name.startswith("._")]:
        LOGGER.info("Creating local playlist: %s with %d files (filesystem order)", filepath, len(files))
        with filepath.open("w", encoding="utf-8") as playlist_file:
            playlist_file.write("\n".join(files) + "\n")
        return str(filepath)
    LOGGER.warning("No eligible files found in %s", destination)
    return None
