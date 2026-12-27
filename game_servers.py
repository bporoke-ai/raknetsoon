"""Server list for a single tutorial queue, without probing game endpoints."""

import asyncio
from http.client import HTTPException
from ipaddress import AddressValueError, IPv4Address
import json
import re
from urllib.request import HTTPRedirectHandler, Request, build_opener


CATALOG = "https://api.blackrussia.online/client/servers.json"
MAX_BYTES = 256 * 1024


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def public_ipv4(value):
    if not isinstance(value, str):
        raise AddressValueError()
    ip = IPv4Address(value)
    if not ip.is_global or ip.is_multicast or ip.is_reserved:
        raise AddressValueError()
    return str(ip)


def game_port(value):
    if not re.fullmatch(r"[0-9]{1,5}", str(value)) or not 1 <= int(value) <= 65535:
        raise ValueError()
    return int(value)


def read_servers(path):
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        return []
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"Не удалось прочитать {path.name}. Проверьте права доступа и кодировку UTF-8.") from exc
    servers = {}
    for number, line in enumerate(lines, 1):
        value = line.partition("#")[0].strip()
        if not value:
            continue
        try:
            host, port = re.split(r"\s*:\s*|\s+", value)
            servers[public_ipv4(host), game_port(port)] = None
        except ValueError as exc:
            raise ValueError(
                f"Проверьте строку {number} в {path.name}. Укажите публичный IPv4 и порт от 1 до 65535 в формате IP:порт."
            ) from exc
    return list(servers)


def fetch_servers():
    # One HTTPS request to a fixed host. Do not follow redirects or use URLs in the JSON.
    request = Request(CATALOG, headers={"Accept": "application/json"})
    with build_opener(NoRedirects).open(request, timeout=4) as response:
        if response.status != 200:
            return []
        raw = response.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        return []
    data = json.loads(raw)
    if not isinstance(data, list):
        return []
    servers = {}
    for row in data:
        if not isinstance(row, dict):
            continue
        try:
            servers[public_ipv4(row.get("ip")), game_port(row.get("port"))] = None
        except ValueError:
            continue
    return list(servers)


async def tutorial_servers(root):
    """Keep local overrides strict so a typo cannot silently select a different server."""
    servers = read_servers(root / "servers.txt")
    if servers:
        return servers, "Использую ваш список servers.txt."
    try:
        servers = await asyncio.wait_for(asyncio.to_thread(fetch_servers), timeout=5)
    except (asyncio.TimeoutError, OSError, HTTPException, ValueError, RecursionError):
        servers = []
    if servers:
        return servers, "Список получен с api.blackrussia.online."
    try:
        servers = read_servers(root / "servers_fallback.txt")
    except ValueError:
        servers = []
    if servers:
        return servers, "⚠️ Не удалось обновить список. Использую резервную копию servers_fallback.txt."
    return [], "⚠️ Списки недоступны. После выбора количества введите IP и порт."
