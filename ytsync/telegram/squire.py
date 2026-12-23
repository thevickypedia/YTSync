import asyncio
import ipaddress
import logging
import socket

from pydantic import HttpUrl

LOGGER = logging.getLogger("ytsync")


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
    try:
        info_lib = await asyncio.wait_for(
            loop.getaddrinfo(
                hostname,
                None,
                family=socket.AF_INET,  # IPv4 only → sockaddr is always (addr, port)
                type=socket.SOCK_STREAM,
            ),
            timeout=10,
        )
    except (OSError, asyncio.TimeoutError) as error:  # OSError covers socket.gaierror
        LOGGER.error("IP resolution for %s failed: %s", hostname, error)
        return None
    for family, socktype, proto, canonname, sockaddr in info_lib:
        ip_addr, port = sockaddr  # 2-tuple for AF_INET
        LOGGER.info("%s → %s", hostname, ip_addr)
        if ip_obj := await check_ip_version(ip_addr):
            return ip_obj
        else:
            LOGGER.warning("IP version mismatch - [%s]", ip_addr)
    LOGGER.error("IP resolution for %s failed", hostname)
    return None
