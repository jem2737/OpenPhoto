"""Access key and client address checks for the HTTP API."""

import hmac
import os
from collections.abc import Iterable
from ipaddress import IPv4Network, IPv6Address, IPv6Network, ip_address, ip_network

IPNetwork = IPv4Network | IPv6Network


def api_key() -> str | None:
    return os.environ.get("OPENPHOTO_API_KEY", "").strip() or None


def _has_invalid_token_characters(token: str) -> bool:
    return any(not "!" <= char <= "~" for char in token)


def key_problem(key: str) -> str | None:
    if _has_invalid_token_characters(key):
        return "must contain only printable ASCII characters (0x21-0x7E) without whitespace"
    if len(key) < 16:
        return "must be at least 16 characters"
    return None


def is_loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    try:
        address = ip_address(host)
    except ValueError:
        return False
    if isinstance(address, IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped.is_loopback
    return address.is_loopback


def bearer_matches(header: str | None, key: str) -> bool:
    if header is None:
        return False
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token or _has_invalid_token_characters(token):
        return False
    return hmac.compare_digest(token.encode(errors="surrogatepass"), key.encode(errors="surrogatepass"))


def client_networks(value: str) -> tuple[IPNetwork, ...]:
    return tuple(ip_network(network.strip(), strict=False) for network in value.split(",") if network.strip())


def client_allowed(host: str, networks: Iterable[IPNetwork]) -> bool:
    if is_loopback(host):
        return True
    try:
        address = ip_address(host)
    except ValueError:
        return False
    if isinstance(address, IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return any(address in network for network in networks)
