import asyncio
import ipaddress
import logging
import socket
from typing import Dict, Literal

import httpx
from pydantic import HttpUrl

from ytsync.modules import config
from ytsync.telegram import bot

LOGGER = logging.getLogger("ytsync")
webhook_timeout = httpx.Timeout(None, connect=3, read=10)


async def check_ip_version(ip_addr: str) -> ipaddress.IPv4Address | None:
    """Check if IP address is a valid IPv4 notation.

    Args:
        ip_addr: IP address as string.

    Returns:
        ipaddress.IPv4Address | None:
        Returns the IPv4Address object if the string is valid.
    """
    try:
        ip_obj = ipaddress.ip_address(ip_addr)
        if ip_obj.version == 4:
            return ipaddress.IPv4Address(ip_obj)
    except ValueError:
        LOGGER.error("Invalid IP address: %s", ip_addr)
    return None


async def resolve_ip(webhook: HttpUrl) -> ipaddress.IPv4Address | None:
    """Resolves a given hostname to an IPv4 address.

    Returns:
        ipaddress.IPv4Address | None:
        Resolved IPv4Address object.
    """
    if not (hostname := webhook.host):
        return None
    loop = asyncio.get_running_loop()
    info_lib = await loop.getaddrinfo(
        hostname,
        None,
        family=socket.AF_INET,  # IPv4 only → sockaddr is always (addr, port)
        type=socket.SOCK_STREAM,
    )
    for family, socktype, proto, canonname, sockaddr in info_lib:
        ip_addr, port = sockaddr  # 2-tuple for AF_INET
        LOGGER.info("%s → %s", hostname, ip_addr)
        if ip_obj := await check_ip_version(ip_addr):
            LOGGER.debug("IP version passed for v4")
            return ip_obj
        LOGGER.warning("IP version failed for v4")
    LOGGER.error("IP lookup for %s failed", hostname)
    return None


async def get_webhook() -> Dict[str, str] | None:
    """Get webhook information.

    References:
        https://core.telegram.org/bots/api#getwebhookinfo
    """
    get_info = f"{bot.BASE_URL}/getWebhookInfo"
    response = await config.ASYNC_CLIENT.get(url=get_info, timeout=webhook_timeout)
    if response.is_success:
        LOGGER.info(response.json())
        return response.json()
    response.raise_for_status()
    return None


async def delete_webhook() -> Dict[str, str] | None:
    """Delete webhook.

    References:
        https://core.telegram.org/bots/api#deletewebhook
    """
    del_info = f"{bot.BASE_URL}/setWebhook"
    response = await config.ASYNC_CLIENT.post(url=del_info, params=dict(url=None), timeout=webhook_timeout)
    if response.is_success:
        LOGGER.info("Webhook has been removed.")
        return response.json()
    response.raise_for_status()
    return None


async def set_webhook(
    webhook: HttpUrl,
    secret_token: str,
    webhook_ip: ipaddress.IPv4Address | Literal["auto"] | None = None,
) -> bool:
    """Set webhook.

    Args:
        webhook: The webhook URL to set.
        secret_token: The secret token to set for the webhook.
        webhook_ip: The IP address to set for the webhook.

    References:
        https://core.telegram.org/bots/api#setwebhook
    """
    put_info = f"{bot.BASE_URL}/setWebhook"
    payload = dict(url=str(webhook), secret_token=secret_token)
    if webhook_ip and webhook_ip == "auto":
        if resolved_ip := await resolve_ip(webhook):
            payload["ip_address"] = resolved_ip.__str__()
        else:
            LOGGER.error("Failed to resolve the IP address for: %s", webhook)
    elif webhook_ip:
        payload["ip_address"] = webhook_ip.__str__()
    LOGGER.debug(payload)
    try:
        if config.env.bot_certificate:
            response = await config.ASYNC_CLIENT.post(
                url=put_info,
                data=payload,
                files={
                    "certificate": (
                        config.env.bot_certificate.stem + config.env.bot_certificate.suffix,
                        config.env.bot_certificate.certificate.open(mode="rb"),
                    )
                },
            )
        else:
            # noinspection bad-argument-type
            response = await config.ASYNC_CLIENT.post(url=put_info, params=payload, timeout=webhook_timeout)
        response.raise_for_status()
        if response.is_success:
            LOGGER.info("Webhook has been set to: %s", webhook)
            LOGGER.info(response.json())
            return response.is_success
    except httpx.HTTPError as error:
        LOGGER.error(error)
    return False
