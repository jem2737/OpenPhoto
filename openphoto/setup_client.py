"""Direct local HTTP calls for the setup wizard and service status."""
import http.client
import ipaddress
import json
import time

from openphoto.database.config import ConfigError
from openphoto.netinfo import list_interfaces
from openphoto.settings import Settings


def request(settings: Settings, key: str | None, path: str, *, method="GET", body=None) -> dict:
    host = settings.host or "127.0.0.1"
    host = host.strip("[]")
    if host in ("0.0.0.0", "localhost"):
        host = "127.0.0.1"
    elif host == "::":
        host = "::1"
    try:
        address = ipaddress.ip_address(host)
    except ValueError as exc:
        raise ConfigError("Cannot contact the service through a non-local bind address.") from exc
    if not address.is_loopback and not any(host in item.addresses for item in list_interfaces()):
        raise ConfigError("Cannot contact the service through a non-local bind address.")

    headers = {"Authorization": f"Bearer {key}"} if key else {}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body)
    connection = http.client.HTTPConnection(host, settings.port or 8000, timeout=2)
    try:
        connection.request(method, "/api/v1" + path, data, headers)
        response = connection.getresponse()
        if not 200 <= response.status < 300:
            raise ConfigError(f"OpenPhoto service returned HTTP {response.status}.")
        try:
            result = json.load(response)
        except ValueError as exc:
            raise ConfigError("OpenPhoto service returned invalid JSON.") from exc
        if not isinstance(result, dict):
            raise ConfigError("OpenPhoto service returned an invalid response.")
        return result
    except http.client.HTTPException as exc:
        raise ConfigError("OpenPhoto service returned an invalid HTTP response.") from exc
    finally:
        connection.close()


def wait_ready(settings: Settings, key: str | None, *, timeout: float = 30) -> dict:
    deadline = time.monotonic() + timeout
    while True:
        try:
            return request(settings, key, "/index/status")
        except (OSError, ConfigError) as exc:
            if time.monotonic() >= deadline:
                raise ConfigError("OpenPhoto service did not become ready. Check openphoto logs.") from exc
        time.sleep(0.25)
