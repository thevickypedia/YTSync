import asyncio
import logging
import math
import pathlib
from collections.abc import AsyncGenerator, Generator
from dataclasses import dataclass
from typing import Any, Dict, List, Tuple

import yt_dlp
from pydantic import HttpUrl
from yt_dlp.utils import YoutubeDLError

from ytsync.modules import config
from ytsync.remote import transfer
from ytsync.youtube import checkpoint

LOGGER = logging.getLogger("ytsync")
EXTRACT = asyncio.Semaphore(3)


def snake_to_pascal(snake_str: str) -> str:
    """Convert a snake_case string to PascalCase."""
    return "".join(word.capitalize() for word in snake_str.split("_"))


def stats_to_markdown(stats: Dict[str, int | List[str]]) -> Generator[str]:
    """Format statistics as Telegram Markdown."""
    for key, value in stats.items():
        if isinstance(value, int):
            yield f"*{snake_to_pascal(key)}*: {value}"
        elif isinstance(value, list):
            # Skip empty lists
            if value:
                joined = "\n".join(f"• {item}" for item in value)
                yield f"*{snake_to_pascal(key)}*:\n{joined}\n"


@dataclass
class PreProcessor:
    """Pre-process the information block.

    >>> PreProcessor

    """

    url_file_map: Dict[str, pathlib.Path]
    # This _preflight object should only be used to construct checkpoint.preflight
    _preflight: checkpoint.PreFlight
    total_files: int | None = None
    # Full playlist order (all entries in original playlist order), used for playlist creation
    playlist_order: List[str] | None = None
    # Full URL->filepath mapping in playlist order (before filtering existing files)
    # Used for playlist creation when all files already exist
    ordered_url_file_map: Dict[str, pathlib.Path] | None = None


async def playlist_map(preprocess_stats: PreProcessor) -> Dict[str, pathlib.Path]:
    """Ordered URL -> filepath map of playlist files that exist (remote when rsync is enabled, else local).

    Args:
        preprocess_stats: Preprocessed stats.

    Returns:
        Dict[str, pathlib.Path]:
        Returns a dict of all the URLs' and their projected filepath.
    """
    ordered_url_file_map = preprocess_stats.ordered_url_file_map or {}
    playlist_order = preprocess_stats.playlist_order or list(ordered_url_file_map)
    candidates = {url: ordered_url_file_map[url] for url in playlist_order if url in ordered_url_file_map}
    if not candidates:
        LOGGER.warning("No candidates found in ordered url file map")
        return {}
    LOGGER.debug("Candidates found in ordered url file map: %s", candidates)
    if transfer.rsync.is_enabled:
        existing = await transfer.rsync.remote_files_exist(list(candidates.values()))
    else:
        existing = {str(path) for path in candidates.values() if path.is_file()}
    LOGGER.info("Existing files found: %d; total: %d", len(existing), len(candidates))
    return {url: path for url, path in candidates.items() if str(path) in existing}


async def filter_existing(
    base_url_file_map: Dict[str, pathlib.Path], sfx: str, source_system: checkpoint.SourceSystem | None = None
) -> Dict[str, pathlib.Path]:
    """Filter out the existing files from the given URL-file map.

    Args:
        base_url_file_map: Base key-value map of URL to filepath.
        sfx: Suffix to add to the filename mapping.
        source_system: The source system to determine the filtering logic.

    Returns:
        Dict[str, pathlib.Path]:
        Returns a key-value map of URL to filepath that doesn't exist in the local/remote data directory.
    """
    if source_system:
        mapper = {}
        for url, destination in base_url_file_map.items():
            mapper[url] = destination.joinpath(destination.name).with_suffix(sfx)
        base_url_file_map = mapper
    # Exist check only applies for 'files', not directories, since the directory will be created if it doesn't exist
    if transfer.rsync.is_enabled:
        # Check files' presence in remote server
        existing = await transfer.rsync.remote_files_exist(list(base_url_file_map.values()))
    else:
        # Check files' presence in local data directory
        existing = {str(file) for file in base_url_file_map.values() if file.is_file()}

    # Redundant loop, but it's a necessary evil because of a cleaner remote check
    # Avoid modifying the original dict since python doesn't support dropping values from dict while looping on it
    url_file_map: Dict[str, pathlib.Path] = {}
    for url, local_path in base_url_file_map.items():
        # 'existing' is mapped to 'Set[str]'
        if str(local_path) in existing:
            LOGGER.info("'%s' already exists; skipping...", local_path)
            continue
        LOGGER.info("'%s' does not exist", local_path)
        url_file_map[url] = local_path
    return url_file_map


async def generate_file_map(
    ydl: yt_dlp.YoutubeDL,
    entries: List[Dict[str, Any]],
    destination: pathlib.Path,
    extension: str,
) -> AsyncGenerator[Tuple[str, pathlib.Path]]:
    """Generate a file map for the given entries.

    Args:
        ydl: YoutubeDL object.
        entries: List of entries to generate the file map for.
        destination: Destination path.
        extension: File extension to use for the generated files.

    Returns:
        AsyncGenerator[Tuple[str, pathlib.Path]]:
        Yields tuples of URL and filepath.
    """
    for entry in entries:
        if not entry or not entry.get("url"):
            LOGGER.warning("Invalid entry found: %s", entry or "None")
            continue
        try:
            with ydl:
                # noinspection bad-argument-type
                filename = (
                    pathlib.Path(
                        ydl.prepare_filename(entry, outtmpl=str(destination.joinpath(config.YT_FILENAME_TEMPLATE)))
                    )
                    .with_suffix(extension)
                    .name
                )
        except YoutubeDLError as error:
            LOGGER.exception(error)
            continue
        yield entry["url"], destination.joinpath(filename)


async def get_missing_entries(
    url: HttpUrl,
    ydl: yt_dlp.YoutubeDL,
    info: Dict[str, Any],
    destination: pathlib.Path,
    source_system: checkpoint.SourceSystem,
) -> PreProcessor:
    """Get missing entries from a parent URL either in the local directory or remote server.

    Args:
        url: Parent URL.
        ydl: YouTube download object.
        info: Block of entries needed.
        destination: Local path to the destination.
        source_system: The source system to determine the filtering logic.

    Returns:
        PreProcessor:
        Returns a PreProcessor object with the URL-file map and preflight information.
    """
    sfx = ".mp3" if source_system.audio_only else ".mp4"
    preflight = checkpoint.PreFlight()
    if generator := info.get("entries", []):
        async with EXTRACT:
            # noinspection bad-argument-type
            entries = await asyncio.to_thread(list, generator)
        preflight.total = len(entries)
        LOGGER.debug("Found %d entries", preflight.total)
    else:
        # No entries found, likely a single video/audio file, no preflight check needed
        LOGGER.debug("No entries found; returning the parent URL as-is")
        return PreProcessor(
            url_file_map=await filter_existing({str(url): destination}, sfx, source_system), _preflight=preflight
        )

    # Preserve the full playlist order from metadata (used for .m3u creation)
    playlist_order = [entry["url"] for entry in entries if entry and entry.get("url")]
    base_url_file_map: Dict[str, pathlib.Path] = {}
    async for url, filepath in generate_file_map(ydl, entries, destination, sfx):
        base_url_file_map[url] = filepath
    if base_url_file_map:
        # Calculate the number of files for which the filename resolution failed
        preflight.error = len(entries) - len(base_url_file_map)
        LOGGER.debug("Generated file map: %s", base_url_file_map)
    else:
        # Unable to check if there are any child URLs within the parent URL, include base preflight
        preflight.error = len(entries)
        LOGGER.debug("Unable to generate URL file map; returning the parent URL as-is")
        LOGGER.debug(preflight.model_dump(mode="json"))
        return PreProcessor(
            url_file_map=await filter_existing({str(url): destination}, sfx, source_system),
            _preflight=preflight,
            playlist_order=playlist_order,
            ordered_url_file_map=base_url_file_map,
        )

    # Store the full ordered map BEFORE filtering (used for playlist creation when all files exist)
    ordered_url_file_map = base_url_file_map

    if url_file_map := await filter_existing(base_url_file_map, sfx):
        preflight.unavailable = len(url_file_map)
        preflight.available = len(base_url_file_map) - preflight.unavailable
    else:
        LOGGER.debug(preflight.model_dump(mode="json"))
        # No files need to be downloaded, but we still have the full playlist order and ordered map
        return PreProcessor(
            url_file_map={},
            _preflight=preflight,
            playlist_order=playlist_order,
            ordered_url_file_map=ordered_url_file_map,
        )

    # Likely a playlist file
    LOGGER.info(preflight.model_dump(mode="json"))
    # If there are items marked as unavailable,
    # don't care about error count since they'll likely fail to download for the same reason
    if preflight.unavailable:
        return PreProcessor(
            url_file_map=url_file_map,
            _preflight=preflight,
            total_files=len(url_file_map),
            playlist_order=playlist_order,
            ordered_url_file_map=ordered_url_file_map,
        )
    # If there are more than N% of errors, then let's not take a chance - just try and download the entire playlist
    if preflight.error > preflight.total * (config.env.max_error_threshold / 100):
        LOGGER.info(
            "Error count %d EXCEEDS the acceptable threshold of %d pct", preflight.error, config.env.max_error_threshold
        )
        return PreProcessor(
            url_file_map=await filter_existing({str(url): destination}, sfx),
            _preflight=preflight,
            playlist_order=playlist_order,
            ordered_url_file_map=ordered_url_file_map,
        )
    # Happy path - no unavailability and error rate is within the acceptable bounds
    LOGGER.info(
        "Error count %d is within the acceptable threshold of %d pct", preflight.error, config.env.max_error_threshold
    )
    return PreProcessor(
        url_file_map=url_file_map,
        _preflight=preflight,
        total_files=len(url_file_map),
        playlist_order=playlist_order,
        ordered_url_file_map=ordered_url_file_map,
    )


def add_optional_params(options: Dict[str, Any]) -> Dict[str, Any]:
    """Adds optional parameters based on environment variables.

    Args:
        options: Existing subset of options.

    Returns:
        Dict[str, Any]:
        Returns the final options mapping.
    """
    if config.env.cookie_file:
        options["cookiefile"] = str(config.env.cookie_file)
    if config.env.source_address:
        options["source_address"] = str(config.env.source_address)
    if config.env.proxy_url:
        options["proxy"] = str(config.env.proxy_url)
    return options


async def get_info(url: str) -> Tuple[yt_dlp.YoutubeDL, Dict[str, Any]]:
    """Get info based on the given YT URL.

    Args:
        url: Download URL.

    Returns:
        Tuple[yt_dlp.YoutubeDL, Dict[str, Any]]:
        Returns a tuple of YoutubeDL object, and a dictionary of information block.
    """
    options = add_optional_params({})

    def _extract() -> Tuple[yt_dlp.YoutubeDL, Dict[str, Any]]:
        """Extracts info from the given URL."""
        # noinspection bad-argument-type
        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(url, download=False, process=False)
        return ydl, info

    async with EXTRACT:
        return await asyncio.to_thread(_extract)


def size_converter(byte_size: int | float) -> str:
    """Gets the current memory consumed and converts it to human friendly format.

    Args:
        byte_size: Receives byte size as argument.

    Returns:
        str:
        Converted human understandable size.
    """
    if byte_size == 0:
        return "0 B"
    size_name = ("B", "KB", "MB", "GB", "TB", "PB", "EB", "ZB", "YB")
    index = int(math.floor(math.log(byte_size, 1024)))
    return f"{round(byte_size / pow(1024, index), 2)} {size_name[index]}"


def convert_seconds(seconds: int | float, n_elem: int = 2) -> str:
    """Calculate years, months, days, hours, minutes, seconds, and milliseconds from given input.

    Args:
        seconds: Number of seconds to convert (supports float values).
        n_elem: Number of elements required from the converted list.

    Returns:
        str:
        Returns a humanized string notion of the number of seconds.
    """
    if not seconds:
        return "0s"
    elif seconds < 1:
        return f"{seconds * 1000:.0f}ms"

    seconds_in_year = 365 * 24 * 3600
    seconds_in_month = 30 * 24 * 3600

    years = seconds // seconds_in_year
    seconds %= seconds_in_year

    months = seconds // seconds_in_month
    seconds %= seconds_in_month

    days = seconds // (24 * 3600)
    seconds %= 24 * 3600

    hours = seconds // 3600
    seconds %= 3600

    minutes = seconds // 60
    seconds %= 60

    milliseconds = round((seconds % 1) * 1000)
    seconds = int(seconds)  # Convert remaining seconds to int for display

    time_parts = []

    if years > 0:
        time_parts.append(f"{int(years)} year{'s' if years > 1 else ''}")
    if months > 0:
        time_parts.append(f"{int(months)} month{'s' if months > 1 else ''}")
    if days > 0:
        time_parts.append(f"{int(days)} day{'s' if days > 1 else ''}")
    if hours > 0:
        time_parts.append(f"{int(hours)} hour{'s' if hours > 1 else ''}")
    if minutes > 0:
        time_parts.append(f"{int(minutes)} minute{'s' if minutes > 1 else ''}")
    if seconds > 0 or milliseconds > 0:
        if seconds > 0 and milliseconds > 0:
            time_parts.append(f"{seconds + milliseconds / 1000:.1f}s")
        elif seconds > 0:
            time_parts.append(f"{seconds}s")
        else:
            time_parts.append(f"{milliseconds}ms")

    if len(time_parts) == 1:
        return time_parts[0]

    list_ = time_parts[:n_elem]
    if len(list_) > 2:
        return ", ".join(list_[:-1]) + f", and {list_[-1]}"
    return " and ".join(list_)
