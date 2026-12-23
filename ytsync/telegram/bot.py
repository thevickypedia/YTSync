# noinspection PyUnresolvedReferences
"""Module for TelegramAPI.

>>> Bot

"""

import asyncio
import logging
import time
from datetime import datetime
from enum import StrEnum
from typing import Dict, List

import httpx
from pydantic import HttpUrl, ValidationError
from yt_dlp.utils import DownloadError

from ytsync.database import queue, tracker
from ytsync.modules import config, exceptions
from ytsync.telegram import models, squire
from ytsync.youtube import checkpoint, youtube

BASE_URL = f"https://api.telegram.org/bot{config.env.bot_token}"
LOGGER = logging.getLogger("ytsync")


class RequestMethods(StrEnum):
    """Allowed request methods.

    >>> RequestMethods

    """

    GET = "GET"
    POST = "POST"


class Commands(StrEnum):
    """Allowed Telegram bot commands.

    >>> Commands

    """

    start = "/start"
    help = "/help"
    status = "/status"
    version = "/version"

    audio = "/audio"
    video = "/video"
    track = "/track"
    sync = "/sync"
    resync = "/resync"
    delete = "/delete"


def get_help(start: bool):
    """Get the help text for telegram interactions.

    Args:
        start: A boolean flag to indicate the help button should be a regular icon.
    """
    # Red emoji appears only when an invalid command is entered
    sos = "ℹ️" if start else "🆘"
    return (
        "🎵 *YTSync Bot Commands*\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        f"{sos} *{Commands.help}*\n"
        f"🆙 *{Commands.status}*\n"
        f"↪️ *{Commands.version}*\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        f"⬇️ *{Commands.audio}* `<URL>`\n"
        f"⬇️ *{Commands.video}* `<URL>`\n"
        "    Download content from any YT url.\n\n"
        f"⏱️ *{Commands.track}* `<URL>` `{' | '.join(config.AllowedCronSchedule.__members__)}`\n"
        "    Track a URL on a recurring schedule.\n\n"
        f"🚀 *{Commands.sync}* `<NAME>` [OR] `<URL>`\n"
        "    Ad-hoc sync an existing tracker by name or URL.\n\n"
        f"🔄 *{Commands.resync}*\n"
        "    Resync all available trackers.\n\n"
        f"🗑️ *{Commands.delete}* `<NAME>` [OR] `<URL>`\n"
        "    Delete an existing tracker by name or URL.\n\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "💡 *Tip:* Arguments in `<angle brackets>` are required."
    )


def intro() -> str:
    """Returns a welcome message as a string.

    Returns:
        str:
    """
    return f"\nTo start, send any YT link in the following format:\n\n{get_help(True)}"


async def _make_request(
    url: str,
    payload: dict,
    files: dict | None = None,
    method: RequestMethods = RequestMethods.POST,
    connect_timeout: int | float = 2,
    read_timeout: int | float = 3,
) -> httpx.Response:
    """Makes a POST request with a ``connect timeout`` of 2 seconds and ``read timeout`` of 3 seconds.

    Args:
        url: URL to submit the request.
        payload: Payload received, to extract information from.
        files: Take filename as an optional argument.

    Returns:
        httpx.Response:
        Httpx response object.
    """
    # MARK: Trade-off switching to httpx is that; GET requests cannot have a body - limited to query params
    if method == RequestMethods.GET:
        response = await config.ASYNC_CLIENT.get(
            url=url,
            params=payload,
            timeout=httpx.Timeout(None, connect=connect_timeout, read=read_timeout),
        )
    elif method == RequestMethods.POST:
        response = await config.ASYNC_CLIENT.post(
            url=url,
            data=payload,
            files=files,
            timeout=httpx.Timeout(None, connect=connect_timeout, read=read_timeout),
        )
    else:
        raise ValueError(f"Invalid request method received: '{method}'")
    if not response.is_success:
        LOGGER.debug(payload)
        LOGGER.debug(files)
        LOGGER.error(response.json())
    return response


async def reply_to(
    chat_id: int,
    message_id: int | None,
    response: str,
    parse_mode: str | None = "markdown",
    retry: bool = False,
) -> httpx.Response:
    """Generates a payload to reply to a message received.

    Args:
        chat_id: ChatId to respond to.
        message_id: MessageId to mark as reply.
        response: Message to be sent to the user.
        parse_mode: Parse mode. Defaults to ``markdown``
        retry: Retry reply in case reply failed because of parsing.

    Returns:
        httpx.Response:
        Httpx response object.
    """
    if not message_id:
        return await send_message(chat_id, response, parse_mode)
    result = await _make_request(
        url=BASE_URL + "/sendMessage",
        payload={
            "chat_id": chat_id,
            "reply_to_message_id": message_id,
            "text": response,
            "parse_mode": parse_mode,
        },
    )
    # Retry with response as plain text
    if result.status_code == 400 and parse_mode and not retry:
        LOGGER.warning("Retrying response as plain text with no parsing")
        await reply_to(chat_id, message_id, response, None, True)
    return result


async def send_message(
    chat_id: int,
    response: str,
    parse_mode: str | None = "markdown",
    retry: bool = False,
) -> httpx.Response:
    """Generates a payload to reply to a message received.

    Args:
        chat_id: Chat ID.
        response: Message to be sent to the user.
        parse_mode: Parse mode. Defaults to ``markdown``
        retry: Retry reply in case reply failed because of parsing.

    Returns:
        httpx.Response:
        Httpx response object.
    """
    result = await _make_request(
        url=BASE_URL + "/sendMessage",
        payload={"chat_id": chat_id, "text": response, "parse_mode": parse_mode},
    )
    # Retry with response as plain text
    if result.status_code == 400 and parse_mode and not retry:
        LOGGER.warning("Retrying response as plain text with no parsing")
        await send_message(chat_id=chat_id, response=response, parse_mode=None, retry=True)
    return result


async def poll_for_messages(offset: int) -> None | int:
    """Polls ``api.telegram.org`` for new messages.

    Args:
        offset: Offset in messages to poll.

    Raises:
        BotInUse:
            - When a new polling is initiated using the same token.
        ConnectionError:
            - If unable to connect to the endpoint.

    See Also:
        Swaps ``offset`` value during every iteration to avoid reprocessing messages.
    """
    response = await _make_request(
        url=BASE_URL + "/getUpdates",
        payload={"offset": offset, "timeout": 60},
        method=RequestMethods.GET,
        connect_timeout=5,
        read_timeout=65,
    )
    if response.is_success:
        results = response.json().get("result", [])
        if not results:
            return None

        last_update_id = offset
        for result in results:
            if payload := result.get("message"):
                await process_request(payload)
            else:
                LOGGER.error("Received empty payload!!")
            last_update_id = result["update_id"]

        return last_update_id + 1

    # Handle errors
    error_data = response.json()
    err_desc = error_data.get("description", "")

    if response.status_code == 409:
        if "webhook" in err_desc.lower():
            raise exceptions.BotWebhookConflict(err_desc)
        raise exceptions.BotInUse(err_desc)
    if response.status_code == 401:
        raise exceptions.BotTokenInvalid(error_data)
    raise ConnectionError(error_data)


async def process_request(payload: Dict[str, int | dict]) -> None:
    """Processes the request via Telegram messages.

    Args:
        payload: Payload as received.
    """
    LOGGER.debug(payload)
    # noinspection not-mapping
    chat = models.Chat(**{**payload, **payload["chat"], **payload["from"]})
    if not await authenticate(chat):
        LOGGER.warning(payload)
        return
    if not await verify_timeout(chat):
        LOGGER.warning(payload)
        return
    if payload.get("text"):
        chat.message_type = "text"
        await process_text(chat, models.Text(**payload))
    elif payload.get("voice"):
        chat.message_type = "voice"
        # noinspection not-mapping
        await process_voice(chat, models.Voice(**payload["voice"]))
    elif payload.get("document"):
        chat.message_type = "document"
        # noinspection not-mapping
        await process_document(chat, models.Document(**payload["document"]))
    elif payload.get("video"):
        chat.message_type = "video"
        # noinspection not-mapping
        await process_video(chat, models.Video(**payload["video"]))
    elif payload.get("audio"):
        chat.message_type = "audio"
        # noinspection not-mapping
        await process_audio(chat, models.Audio(**payload["audio"]))
    elif payload.get("photo"):
        # Matches for compressed images
        chat.message_type = "photo"
        # noinspection not-mapping,not-iterable
        await process_photo(chat, [models.PhotoFragment(**d) for d in payload["photo"]])
    else:
        await reply_to(chat.id, chat.message_id, "Payload type is not allowed.")


async def authenticate(chat: models.Chat) -> bool:
    """Authenticates the user with ``userId`` and ``userName``.

    Args:
        chat: Required section of the payload as a Chat object.

    Returns:
        bool:
        Returns a boolean to indicate whether the user is authenticated.
    """
    identifier = chat.username or chat.first_name
    if chat.is_bot:
        LOGGER.error("Bot request from %s", identifier or "bot")
        await send_message(
            chat_id=chat.id,
            response=f"Sorry {identifier or 'bot'}! I can't process your request.",
        )
        return False
    for profile in config.env.profiles:
        if chat.id == profile.bot_chat_id:
            return True
    else:
        LOGGER.error("Unauthorized chatID [%d] - %s", chat.id, identifier)
        await send_message(chat_id=chat.id, response=f"401 Unauthorized user: ({identifier})")
        return False


async def verify_timeout(chat: models.Chat) -> bool:
    """Verifies whether the message was received in the past 60 seconds.

    Args:
        chat: Required section of the payload as a Chat object.

    Returns:
        bool:
        True or False flag to indicate if the request timed out.
    """
    if int(time.time()) - chat.date < 60:
        return True
    if not chat.date:
        return False
    # Convert Unix timestamp to datetime in the specific timezone
    local_dt = datetime.fromtimestamp(chat.date, tz=config.env.tz)
    current_dt = datetime.now(tz=config.env.tz)
    # Format the datetime objects
    request_time = local_dt.strftime("%m-%d-%Y %H:%M:%S")
    processed_time = current_dt.strftime("%m-%d-%Y %H:%M:%S")
    LOGGER.warning("Request timed out [%s] for %s", request_time, chat.username or chat.first_name)
    await reply_to(
        chat.id,
        chat.message_id,
        f"Request timed out\nRequested: {request_time}\nProcessed: {processed_time}",
    )
    return False


async def process_photo(chat: models.Chat, data_class: List[models.PhotoFragment]) -> None:
    """Processes a photo input.

    Args:
        chat: Required section of the payload as a Chat object.
        data_class: Required section of the payload as a Photo object.
    """
    LOGGER.info(data_class)
    await reply_to(
        chat.id,
        chat.message_id,
        "Image fragments are not supported. If you're sending a compressed image, "
        "please try sending it without compression.",
    )


async def process_audio(chat: models.Chat, data_class: models.Audio) -> None:
    """Processes an audio input.

    Args:
        chat: Required section of the payload as a Chat object.
        data_class: Required section of the payload as an Audio object.
    """
    await process_document(chat, data_class)


async def process_video(chat: models.Chat, data_class: models.Video) -> None:
    """Processes a video input.

    Args:
        chat: Required section of the payload as a Chat object.
        data_class: Required section of the payload as a Video object.
    """
    await process_document(chat, data_class)


async def process_voice(chat: models.Chat, data_class: models.Voice) -> None:
    """Processes the audio file in the payload received after checking for authentication.

    Args:
        chat: Required section of the payload as a Chat object.
        data_class: Required section of the payload as a Voice object.
    """
    if not data_class:
        LOGGER.warning("Requested to process voice, but no voice note was received!")
        raise ValueError("No document received")
    await reply_to(chat.id, chat.message_id, "Audio inputs are not supported at the moment. Please try text input.")


async def process_document(chat: models.Chat, data_class: models.Document | models.Audio | models.Video) -> None:
    """Processes the document in the payload received after checking for authentication.

    Args:
        chat: Required section of the payload as a Chat object.
        data_class: Required section of the payload as a Document object.
    """
    if not data_class:
        LOGGER.warning("Requested to process document, but no document was received!")
        raise ValueError("No document received")
    await reply_to(chat.id, chat.message_id, "Document inputs are not supported at the moment. Please try text input.")


async def get_channel() -> str:
    """Get the channel text for telegram interactions."""
    txt = "🌐 *Channel:* "
    if config.telegram_beat.poll_for_messages:
        txt += "Polling"
    elif config.env.bot_webhook:
        txt += f"Webhook via {str(config.env.bot_webhook).strip(config.env.bot_webhook.path)}"
        if config.env.bot_webhook_ip:
            if config.env.bot_webhook_ip == "auto":
                if resolved_ip := await squire.resolve_ip(config.env.bot_webhook):
                    txt += f" - [{resolved_ip}]"
            else:
                txt += f" - [{config.env.bot_webhook_ip}]"
    else:
        txt += "Unknown"
    return txt


async def process_text(chat: models.Chat, data_class: models.Text) -> None:
    """Processes the text in the payload received after checking for authentication.

    Args:
        chat: Required section of the payload as a Chat object.
        data_class: Required section of the payload as a Text object.
    """
    profile = config.get_profile_by_bot_id(chat_id=chat.id)
    if data_class.text:
        data_class.text = data_class.text.strip()
    else:
        await send_message(chat_id=chat.id, response="Un-processable payload")
        return
    if data_class.text in (Commands.start, Commands.help):
        await send_message(chat.id, intro())
        return
    # "status", "stats", "test"
    if data_class.text == Commands.status:
        txt = await get_channel()
        if config.env.download_tester:
            txt += "\n\n⚠️ *Download tester is enabled*"
        try:
            txt += await tracker.stringified_get(profile_name=profile.name)
        except Exception as error:
            LOGGER.exception(error)
            txt += "\n\n🕰️ *Trackers:* Failed to get trackers."
        if pending := await queue.count(profile.name):
            txt += f"\n\n⏳ *Pending downloads:* {pending}"
        final = (
            f"🕐 *Server Timestamp:* `{config.now()}`\n\n⚙️ *Server Version:* `{config.API.version}`\n\n{txt.strip()}"
        )
        await reply_to(chat.id, chat.message_id, final)
        return
    if data_class.text == Commands.version:
        await send_message(chat.id, f"\n[v{config.API.version}]({config.API.version_link})\n")
        return
    try:
        await executor(profile, data_class.text, chat)
    except Exception as error:
        LOGGER.exception(error)
        await reply_to(chat.id, chat.message_id, f"❌ *Error*\n\n`{error}`")


async def executor(profile: config.Profile, command: str, chat: models.Chat) -> None:
    """Executes the command via offline communicator.

    Args:
        profile: Profile object.
        command: Command to be executed.
        chat: Required section of the payload as a Chat object.
    """
    LOGGER.info("Request: %s", command)
    # TODO: Write unit tests and code coverage pipeline in GHA
    if command.startswith((Commands.audio, Commands.video)):
        if url := command.replace(Commands.audio, "").replace(Commands.video, "").strip():
            try:
                response = await asyncio.wait_for(
                    youtube.queue_download(
                        url=HttpUrl(url),
                        source_system=checkpoint.SourceSystem(
                            profile_name=profile.name, telegram=chat, audio_only=command.startswith(Commands.audio)
                        ),
                    ),
                    timeout=config.env.response_timeout,
                )
            except (asyncio.TimeoutError, DownloadError, ValidationError, AssertionError, ValueError) as error:
                if isinstance(error, asyncio.TimeoutError):
                    LOGGER.warning("Request timed out")
                    response = (
                        "❌ *Metadata lookup failed*\n\n"
                        f"Failed to retrieve metadata within {config.env.response_timeout} seconds.\n\n"
                        "Please try a different URL for this content."
                    )
                else:
                    LOGGER.exception(error)
                    response = error.__str__()
        else:
            response = f"❌ *Invalid entry*\n\nURL is required.\n\nUsage: `{Commands.audio} <url>`"
    elif command.startswith(Commands.track):
        invalid_msg = (
            "❌ *Invalid entry*\n\n{pretext}A playlist URL is required, "
            f"followed by `{Commands.track}`\n\n"
            f"Optionally you can also add a schedule with one of {list(config.AllowedCronSchedule.__members__)}"
        )
        if (statement := command.replace(Commands.track, "").strip()).startswith("http"):
            payload = statement.split()
            LOGGER.info(payload)
            try:
                if len(payload) == 1:
                    url = HttpUrl(payload[0])
                    schedule = config.AllowedCronSchedule.UNSCHEDULED
                    response = str(await tracker.insert(profile.name, url, schedule, chat.id))
                elif len(payload) == 2:
                    url = HttpUrl(payload[0])
                    schedule = getattr(config.AllowedCronSchedule, payload[1].upper())
                    response = str(await tracker.insert(profile.name, url, schedule, chat.id))
                else:
                    response = invalid_msg.format(pretext="")
            except (AttributeError, ValidationError) as error:
                LOGGER.exception(error)
                response = invalid_msg.format(pretext=f"{error}\n\n")
        else:
            response = invalid_msg.format(pretext="")
    elif command.startswith(Commands.sync):
        if identifier := command.replace(Commands.sync, "").strip():
            if identifier.startswith("http"):
                response = await tracker.sync(profile_name=profile.name, chat=chat, url=identifier)
            else:
                response = await tracker.sync(profile_name=profile.name, chat=chat, name=identifier)
        else:
            response = f"❌ *Invalid entry*\n\nPlaylist name [OR] url is required, followed by `{Commands.sync}`."
    elif command.startswith(Commands.resync):
        ran = False
        # MARK: Respond for each iteration so the user doesn't have to wait for all the playlists to be visited
        async for sync_status in tracker.sync_all(profile_name=profile.name, chat=chat):
            await send_message(chat.id, f"🚀 **{sync_status[0]}** - {sync_status[1]}\n\n")
            ran = True
        if ran:
            return
        else:
            response = (
                "❌ *Expectation failed*\n\nNo trackers found to resync. "
                f"Use `{Commands.sync}` to track a playlist first."
            )
    elif command.startswith(Commands.delete):
        if identifier := command.replace(Commands.delete, "").strip():
            if identifier.startswith("http"):
                response = str(await tracker.delete(profile_name=profile.name, url=identifier, chat_id=chat.id))
            else:
                response = str(await tracker.delete(profile_name=profile.name, name=identifier, chat_id=chat.id))
        else:
            response = f"❌ *Invalid entry*\n\nPlaylist name [OR] url is required, followed by `{Commands.delete}`."
    else:
        await send_message(
            chat_id=chat.id,
            response=f"❌ *Invalid command*\n\nReceived: `{command}`\n\n{get_help(False)}",
        )
        return
    await reply_to(chat.id, chat.message_id, response)
