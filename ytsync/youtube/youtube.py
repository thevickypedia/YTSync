import logging
import pathlib
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict

from pydantic import HttpUrl

from ytsync.database import queue
from ytsync.modules import config
from ytsync.remote import transfer
from ytsync.youtube import checkpoint, downloader, squire

LOGGER = logging.getLogger("ytsync")


async def is_playlist(base_url: HttpUrl, preprocessed: squire.PreProcessor, info: Dict[str, Any]) -> bool:
    """Checks if a given input URL is a playlist.

    See Also:
        - First check if the ``url_file_map`` (number of files to download) contains more than 1 entry.
        - Next check if the input url itself contains the keyword "playlist".
        - Then check if the metadata information contains a ``_type=playlist`` field.

    Args:
        base_url: Base URL given by the user.
        preprocessed: Preprocessor object.
        info: Metadata information block.

    Returns:
        bool:
        Returns a boolean flag.
    """
    if len(preprocessed.url_file_map) > 1 or "playlist" in str(base_url):
        return True
    return info.get("_type", "") == "playlist"


async def queue_download(
    url: HttpUrl,
    source_system: checkpoint.SourceSystem,
) -> str:
    """Queue an input url to download per the next available time."""
    queue_text = "queued for download and transfer" if transfer.rsync.is_enabled else "queued for download"
    if queued := await queue.is_pending(source_system.profile_name, url, source_system.audio_only):
        LOGGER.info("%s is already queued for %s; skipping", url, source_system.profile_name)
        local_start = (
            datetime.fromisoformat(queued.scheduled_time).astimezone(tz=config.env.tz).strftime("%a %b %d %Y %H:%M %Z")
        )
        if source_system.api:
            return (
                f"{queued.checkpoint.name!r} with {queued.checkpoint.preflight.total or 1} file(s) "
                f"is already {queue_text} at: {local_start}"
            )
        return (
            "ℹ️ *Already queued*\n\n"
            f"*{queued.checkpoint.name}* with {queued.checkpoint.preflight.total or 1} file(s) is {queue_text}.\n\n"
            f"*Scheduled Start*: `{local_start}`\n\n"
            f"*Intended Path*: `{queued.checkpoint.final_destination}`"
        )
    LOGGER.debug("Input URL: %s", url)
    ydl, info = await squire.get_info(str(url))
    name = info.get("title", None) or None
    if not name or not isinstance(name, str):
        LOGGER.error("'title' not found in info dict: %s", info)
        raise ValueError("Failed to extract the title from the URL")
    subdir = re.sub(r'[<>:"/\\|?*]', "_", name)
    if source_system.audio_only:
        destination = config.env.audio_dir.joinpath(source_system.profile_name).joinpath(subdir)
    else:
        destination = config.env.video_dir.joinpath(source_system.profile_name).joinpath(subdir)
    destination.mkdir(exist_ok=True, parents=True)

    preprocessed = await squire.get_missing_entries(url, ydl, info, destination, source_system)
    intended_path = transfer.rsync.get_remote_path(destination) if transfer.rsync.is_enabled else destination
    if not preprocessed.url_file_map:
        if not preprocessed._preflight:
            raise ValueError("Something went wrong! Neither URLs, nor preflight status were received!")
        sfx = ".mp3" if source_system.audio_only else ".mp4"
        existing_url_file_map = await squire.playlist_map(preprocessed)
        if transfer.rsync.is_enabled:
            await transfer.rsync.create_playlist(
                destination=destination,
                extension=sfx,
                ordered_files=[filepath.name for filepath in existing_url_file_map.values()],
            )
        else:
            await downloader.create_local_playlist(
                destination=destination,
                extension=sfx,
                resolved_urls=preprocessed.playlist_order,
                url_file_map=existing_url_file_map,
            )
        if source_system.api:
            return (
                f"{name!r} with {preprocessed._preflight.total or 1} file(s) is already available at: {intended_path}"
            )
        return (
            "ℹ️ *Already available*\n\n"
            f"*{name}* with {preprocessed._preflight.total or 1} file(s) is already available at:\n"
            f"`{intended_path}`"
        )

    checkpoint_stats = checkpoint.Checkpoint(
        source_system=source_system,
        input_url=url,
        resolved_urls=list(map(HttpUrl, preprocessed.url_file_map.keys())),
        is_playlist=await is_playlist(base_url=url, preprocessed=preprocessed, info=info),
        initial_destination=destination,
        final_destination=pathlib.Path(intended_path),
        name=name,
        preflight=preprocessed._preflight,
    )

    cooldown = await queue.submit(
        profile_name=source_system.profile_name,
        name=name,
        checkpoint_stats=checkpoint_stats,
        preprocessor_stats=preprocessed,
    )

    scheduled_time = datetime.now(timezone.utc) + timedelta(seconds=cooldown)
    if preprocessed.total_files is None:
        parsed_len = " "
    else:
        parsed_len = f" - {preprocessed.total_files} file(s) "
    if cooldown == 0:
        if source_system.api:
            txt = f"{name!r}{parsed_len}has been {queue_text}."
        else:
            txt = f"✅ *Download queued*\n\n*{name}*{parsed_len}{queue_text}."
    else:
        zoned_time = scheduled_time.astimezone(config.env.tz)
        t_string = zoned_time.strftime("%a %b %d %H:%M %Y %Z")
        if source_system.api:
            txt = f"{name!r}{parsed_len}will be {queue_text} at {t_string!r}"
        else:
            txt = f"✅ *Download queued*\n\n*{name}*{parsed_len}will be {queue_text} at {t_string}"

    # Add a text block about callback notification when 'source_system' is 'telegram'
    if source_system.telegram:
        spacer = " " if source_system.api else "\n\n"
        tele_src = (
            f"@{source_system.telegram.username}"
            if source_system.telegram.username
            else f"{source_system.telegram.id!r}"
        )
        txt += f"{spacer}You will receive a notification at {tele_src} when the process completes."

    return txt
