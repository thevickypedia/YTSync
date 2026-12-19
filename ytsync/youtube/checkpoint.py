import json
import os
import pathlib
import re
from collections.abc import AsyncGenerator
from ipaddress import IPv4Address
from typing import List, Tuple

import anyio
from pydantic import BaseModel, HttpUrl

from ytsync.modules import config
from ytsync.telegram import models


class APISource(BaseModel):
    """Source for API checkpoint.

    >>> APISource

    """

    host: str | IPv4Address
    x_fwd_for: str | None = None
    x_fwd_host: str | None = None
    host_header: str | HttpUrl | None = None


class SourceSystem(BaseModel):
    """Source system for checkpoint.

    >>> SourceSystem

    """

    profile_name: str
    api: APISource | None = None
    telegram: models.Chat | None = None
    schedule: config.AllowedCronSchedule | None = None
    audio_only: bool = True


class PreFlight(BaseModel):
    """Pre-flight model.

    >>> PreFlight

    """

    total: int = 0
    error: int = 0
    available: int = 0
    unavailable: int = 0


class Checkpoint(BaseModel):
    """Checkpoint model.

    >>> Checkpoint

    """

    # Can be determined before the download starts
    source_system: SourceSystem
    input_url: HttpUrl
    resolved_urls: List[HttpUrl]
    is_playlist: bool
    name: str
    initial_destination: pathlib.Path
    final_destination: pathlib.Path
    # Only applies for playlists; defaults to 0 if not a playlist
    preflight: PreFlight
    # Awaits download/transfer
    downloaded: List[str] = []
    download_failed: List[str] = []
    transferred: List[str] = []
    transfer_failed: List[str] = []
    runtime: float = 0.0
    playlist_id: str | None = None
    download_start: str = ""
    download_end: str = ""


async def ls(profile_name: str) -> AsyncGenerator[Tuple[str, List[int]]]:
    """List all the available checkpoints.

    Args:
        profile_name: Name of the profile.

    Returns:
        Dict[str, List[int]]:
        A dictionary with datestamps as keys and timestamps as values.
    """
    if not (config.checkpoints_dir / profile_name).exists():
        return
    async for parent in anyio.Path(config.checkpoints_dir / profile_name).iterdir():
        if not await parent.is_dir() or not config.is_valid_checkpoint_dir(parent.name):
            continue
        timestamps = [
            int(match.group())
            async for child in parent.iterdir()
            if child.suffix == ".json"
            if (match := re.search(r"\d+", child.name))
        ]
        yield parent.name, timestamps


def get(profile_name: str, datestamp: str, timestamp: int) -> Checkpoint:
    """Get a specific checkpoint.

    Args:
        profile_name: Name of the profile.
        datestamp: Datestamp of the checkpoint. Example: Aug_29_2026 (directory name)
        timestamp: Timestamp of the checkpoint. Example: 1788010080 (file name identifier)

    Returns:
        Checkpoint:
        The checkpoint object.
    """
    target = config.checkpoints_dir / profile_name / datestamp / f"checkpoint_{timestamp}.json"
    with open(target) as file:
        data = json.load(file)
    return Checkpoint(**data)


def delete(profile_name: str, datestamp: str, timestamp: int) -> None:
    """Delete a specific checkpoint.

    Args:
        profile_name: Name of the profile.
        datestamp: Datestamp of the checkpoint. Example: Aug_29_2026 (directory name)
        timestamp: Timestamp of the checkpoint. Example: 1788010080 (file name identifier)
    """
    directory = config.checkpoints_dir / profile_name / datestamp
    # If it's a single file, delete the directory
    if len([file for file in directory.iterdir() if file.suffix == ".json"]) == 1:
        directory.rmdir()
    else:
        target = directory / f"checkpoint_{timestamp}.json"
        os.remove(target)
