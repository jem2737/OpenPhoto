"""List the machine's reachable network interfaces, so the UI can show every address."""
import ipaddress
import json
import socket
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Literal

from openphoto.security import IPNetwork, client_allowed

Kind = Literal["ethernet", "wifi", "tailscale", "wireguard", "vpn", "other"]

_SKIPPED_PREFIXES = ("docker", "br-", "veth", "virbr", "l4tbr")
_KINDS: tuple[tuple[tuple[str, ...], Kind], ...] = (
    (("tailscale",), "tailscale"),
    (("wg",), "wireguard"),
    (("tun", "tap", "zt", "ppp"), "vpn"),
    (("wl", "wlan"), "wifi"),
    (("en", "eth"), "ethernet"),
)


@dataclass(frozen=True)
class Interface:
    name: str
    kind: Kind
    addresses: tuple[str, ...]
    networks: tuple[str, ...]


def _kind(name: str) -> Kind:
    for prefixes, kind in _KINDS:
        if name.startswith(prefixes):
            return kind
    return "other"


def _usable(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if address.version == 4:
        return not (address.is_loopback or address.is_link_local)
    return not (address.is_loopback or address.is_link_local) and (address.is_global or address.is_private)


CACHE_SECONDS = 30
_cache_lock = threading.Lock()
_cached: tuple[float, list[Interface]] | None = None


def clear_cache() -> None:
    global _cached
    with _cache_lock:
        _cached = None


def list_interfaces(run=None, *, clock=time.monotonic) -> list[Interface]:
    """Return the interfaces that are up and have a usable address. Never raises.

    The default scan runs `ip` and is cached for 30 seconds. Passing `run` always scans fresh.
    """
    global _cached
    if run is not None:
        return _scan(run)
    with _cache_lock:
        now = clock()
        if _cached is None or now - _cached[0] >= CACHE_SECONDS:
            _cached = (now, _scan(subprocess.run))
        return list(_cached[1])


def _scan(run) -> list[Interface]:
    try:
        result = run(["ip", "-j", "addr", "show"], capture_output=True, text=True, timeout=5, check=True)
        entries = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return []
    interfaces = []
    for entry in entries if isinstance(entries, list) else []:
        try:
            name = entry["ifname"]
            if name == "lo" or name.startswith(_SKIPPED_PREFIXES) or entry.get("operstate") not in ("UP", "UNKNOWN"):
                continue
            addresses, networks = [], []
            for info in entry.get("addr_info", []):
                if info.get("family") not in ("inet", "inet6") or "local" not in info:
                    continue
                address = ipaddress.ip_address(info["local"])
                if not _usable(address):
                    continue
                addresses.append(str(address))
                prefix = info.get("prefixlen")
                if isinstance(prefix, int):
                    networks.append(str(ipaddress.ip_interface(f"{address}/{prefix}").network))
            if addresses:
                interfaces.append(Interface(name, _kind(name), tuple(addresses), tuple(networks)))
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
    return interfaces


def server_addresses(
    host: str, port: int, interfaces: list[Interface], *, networks: tuple[IPNetwork, ...] = (),
) -> list[str]:
    """The URLs a browser can use to reach a server bound to `host`."""
    host = host.removeprefix("[").removesuffix("]")
    if host not in ("0.0.0.0", "::"):
        return [f"http://[{host}]:{port}" if ":" in host else f"http://{host}:{port}"]
    found = [address for interface in interfaces for address in interface.addresses]
    if host == "::":
        found = [address for address in found if ":" in address]
    if networks:
        found = [address for address in found if client_allowed(address, networks)]
        if host == "0.0.0.0" and not socket.has_dualstack_ipv6():
            found = [address for address in found if ":" not in address]
    urls = [f"http://{a}:{port}" for a in found if ":" not in a]
    urls += [f"http://[{a}]:{port}" for a in found if ":" in a]
    return urls + [f"http://localhost:{port}"]
