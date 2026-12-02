"""Shared async HTTP client for the music platforms."""

import socket
import asyncio
import ipaddress
from typing import Final
from pathlib import Path
from urllib.parse import urljoin, urlparse, parse_qsl, urlencode, urlunparse
from collections.abc import Mapping, Callable, Awaitable

import httpx

USER_AGENT: Final[str] = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)

DEFAULT_TIMEOUT: Final[float] = 20.0

# 流式下载的分块大小：小到能及时卡住超限内容，又不至于每 4KB 就过一次线程
_CHUNK_SIZE: Final[int] = 64 * 1024

# 判定「内网 / 环回 / 链路本地」用的显式网段。刻意不用 ``ip.is_private``：
# 它会把 RFC 2544 的 198.18.0.0/15（本地代理 / VPN 常用的 fake-IP 段）也算进去，
# 开着代理的机器上所有外部域名都解析到该段，会被整片误判成内网、下载全部被拒。
_BLOCKED_NETWORKS: Final[tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]] = (
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)

# 下载不可信直链时手动跟随重定向的最大跳数（每跳都会重新校验主机）
_MAX_REDIRECTS: Final[int] = 3

# 查询参数名里出现这些片段就按敏感参数处理（access_token / api_key / sign 等都要盖住）
_SENSITIVE_PARTS: Final[tuple[str, ...]] = (
    "token",
    "cookie",
    "password",
    "secret",
    "sign",
    "auth",
    "key",
    "userid",
    "session",
)

_client: httpx.AsyncClient | None = None


class MusicRequestError(Exception):
    """Raised when a music platform request cannot be completed."""


def get_client() -> httpx.AsyncClient:
    """Return the process-wide async HTTP client, creating it on first use.

    Returns:
        The shared client; callers must not close it directly.
    """
    global _client
    if _client is None or _client.is_closed:
        _client = httpx.AsyncClient(
            timeout=httpx.Timeout(DEFAULT_TIMEOUT),
            headers={"User-Agent": USER_AGENT},
            follow_redirects=True,
            # 少走系统代理：httpx 只在建 client 时读一次代理配置并固化下来，
            # core 常驻后 Clash 一关，之后所有请求都会 ConnectError（三家同时断）
            trust_env=False,
        )
    return _client


async def close_client() -> None:
    """Close the shared client; called when the plugin is unloaded."""
    global _client
    client, _client = _client, None
    if client is not None and not client.is_closed:
        await client.aclose()


async def points_to_private_host(url: str) -> bool:
    """判断 URL 是否指向内网 / 环回 / 链路本地地址。

    自建音源与平台返回的直链都属于不可信输入，直接请求会让 core 变成内网探测器，
    所以解析 DNS 后逐个地址校验；解析不出来时按不安全处理。

    Args:
        url: 待检查的绝对 URL。

    Returns:
        ``True`` 表示指向内网 / 不可解析，应拒绝请求。
    """
    host = urlparse(url).hostname
    if not host:
        return True
    try:
        infos = await asyncio.to_thread(socket.getaddrinfo, host, None)
    except OSError:
        return True
    for info in infos:
        address = info[4][0]
        try:
            parsed = ipaddress.ip_address(address)
        except ValueError:
            return True
        if any(parsed in net for net in _BLOCKED_NETWORKS):
            return True
    return False


def clean_url_for_log(url: str) -> str:
    """Strip sensitive query params from URL for safe logging/error messages."""
    try:
        parsed = urlparse(url)
        if not parsed.query:
            return url
        params: list[tuple[str, str]] = []
        for key, value in parse_qsl(parsed.query, keep_blank_values=True):
            if any(part in key.lower() for part in _SENSITIVE_PARTS):
                params.append((key, "***"))
            else:
                params.append((key, value))
        return urlunparse(parsed._replace(query=urlencode(params)))
    except ValueError:
        return url.split("?")[0]


async def get_json(
    url: str,
    params: dict[str, str | int] | None = None,
    headers: dict[str, str] | None = None,
) -> object:
    """GET a JSON document from a platform endpoint.

    Args:
        url: Absolute endpoint URL.
        params: Optional query parameters.
        headers: Optional per-request headers (e.g. platform Referer).

    Returns:
        The decoded JSON payload, unvalidated.

    Raises:
        MusicRequestError: The transport failed or the body is not JSON.
    """
    try:
        res = await get_client().get(url, params=params, headers=headers)
        res.raise_for_status()
    except httpx.HTTPError as e:
        safe_url = clean_url_for_log(str(e.request.url if hasattr(e, "request") and e.request else url))
        raise MusicRequestError(f"请求失败（{safe_url}）：{type(e).__name__}") from e
    try:
        return res.json()
    except ValueError as e:
        safe_url = clean_url_for_log(url)
        raise MusicRequestError(f"接口返回了非 JSON 数据（{safe_url}）") from e


async def post_json(
    url: str,
    data: Mapping[str, object],
    headers: dict[str, str] | None = None,
    as_json: bool = False,
) -> object:
    """POST a body and decode the JSON response.

    Args:
        url: Absolute endpoint URL.
        data: Form fields, or the whole JSON document when ``as_json`` is set.
        headers: Optional per-request headers (Cookie / Referer).
        as_json: Send ``data`` as a JSON body instead of form encoding.

    Returns:
        The decoded JSON payload, unvalidated.

    Raises:
        MusicRequestError: The transport failed or the body is not JSON.
    """
    try:
        if as_json:
            res = await get_client().post(url, json=dict(data), headers=headers)
        else:
            res = await get_client().post(url, data=dict(data), headers=headers)
        res.raise_for_status()
    except httpx.HTTPError as e:
        safe_url = clean_url_for_log(str(e.request.url if hasattr(e, "request") and e.request else url))
        raise MusicRequestError(f"请求失败（{safe_url}）：{type(e).__name__}") from e
    try:
        return res.json()
    except ValueError as e:
        safe_url = clean_url_for_log(url)
        raise MusicRequestError(f"接口返回了非 JSON 数据（{safe_url}）") from e


async def get_text(
    url: str,
    params: dict[str, str | int] | None = None,
    headers: dict[str, str] | None = None,
) -> str:
    """GET a plain-text document from a platform endpoint.

    Args:
        url: Absolute endpoint URL.
        params: Optional query parameters.
        headers: Optional per-request headers.

    Returns:
        The decoded response body.

    Raises:
        MusicRequestError: The transport failed.
    """
    try:
        res = await get_client().get(url, params=params, headers=headers)
        res.raise_for_status()
    except httpx.HTTPError as e:
        raise MusicRequestError(f"请求失败（{clean_url_for_log(url)}）：{e}") from e
    return res.text


async def get_location(url: str) -> tuple[int, str]:
    """Follow no redirects and report the status code plus the ``Location`` header.

    调用方必须同时看状态码：只看 Location 会把 403/429 之类的前置拒绝
    误判成「拿到了可播放地址」。

    Args:
        url: Absolute endpoint URL that is expected to redirect.

    Returns:
        ``(status_code, location)``; ``location`` is empty when there is none.

    Raises:
        MusicRequestError: The transport failed.
    """
    try:
        res = await get_client().get(url, follow_redirects=False)
    except httpx.HTTPError as e:
        raise MusicRequestError(f"请求失败（{clean_url_for_log(url)}）：{e}") from e
    return res.status_code, res.headers.get("location", "")


ChunkSink = Callable[[bytes], Awaitable[None]]


def _content_length(headers: httpx.Headers) -> int | None:
    """读取 Content-Length；缺失或不是纯数字时返回 ``None``。"""
    raw = headers.get("content-length")
    if raw is None or not raw.strip().isdigit():
        return None
    return int(raw.strip())


def _too_large(max_bytes: int) -> MusicRequestError:
    """构造统一的超限错误，避免调用方各自拼文案。"""
    limit_mb = max(1, max_bytes // (1024 * 1024))
    return MusicRequestError(f"下载失败：内容超过体积上限（{limit_mb}MB）")


async def _stream_checked(url: str, timeout: float, sink: ChunkSink, max_bytes: int | None) -> str:
    """逐跳校验主机，把响应体分块交给 sink，并返回 content-type。

    共享 client 默认跟随重定向，若只在入口校验主机，攻击者用 302 指向 127.0.0.1
    即可绕过。这里手动跟随，每一跳都重新校验；同时用流式读取避免整包进内存。

    Args:
        url: 待请求的绝对 URL。
        timeout: 单跳超时（秒）。
        sink: 收到一块内容时调用的异步写入器。
        max_bytes: 体积上限；``None`` 表示不限制（仅用于很小的响应）。

    Returns:
        响应的 content-type，可能为空串。

    Raises:
        MusicRequestError: 目标不可信、超限、传输失败或返回空内容。
    """
    client = get_client()
    current = url
    for _ in range(_MAX_REDIRECTS + 1):
        if await points_to_private_host(current):
            raise MusicRequestError(f"请求被拒：目标指向内网地址（{clean_url_for_log(current)}）")
        try:
            async with client.stream(
                "GET",
                current,
                timeout=httpx.Timeout(timeout),
                follow_redirects=False,
            ) as res:
                if res.is_redirect:
                    location = res.headers.get("location")
                    if not location:
                        raise MusicRequestError(f"下载失败：重定向缺少目标（{clean_url_for_log(current)}）")
                    current = urljoin(current, location)
                    continue
                res.raise_for_status()
                declared = _content_length(res.headers)
                if max_bytes is not None and declared is not None and declared > max_bytes:
                    raise _too_large(max_bytes)
                total = 0
                async for chunk in res.aiter_bytes(_CHUNK_SIZE):
                    total += len(chunk)
                    if max_bytes is not None and total > max_bytes:
                        raise _too_large(max_bytes)
                    await sink(chunk)
                if total == 0:
                    raise MusicRequestError("下载失败：返回内容为空")
                return res.headers.get("content-type", "").split(";")[0].strip()
        except httpx.HTTPError as e:
            raise MusicRequestError(f"下载失败（{clean_url_for_log(url)}）：{e}") from e
    raise MusicRequestError(f"请求被拒：重定向次数过多（{clean_url_for_log(url)}）")


async def fetch_bytes_checked(url: str, timeout: float, max_bytes: int | None = None) -> tuple[bytes, str]:
    """下载不可信 URL 的原始字节与内容类型。

    Args:
        url: 待请求的绝对 URL。
        timeout: 单跳超时（秒）。
        max_bytes: 体积上限；封面等小资源务必传入。

    Returns:
        ``(响应体, content-type)``；content-type 缺失时回退 ``image/jpeg``。

    Raises:
        MusicRequestError: 目标不可信、超限、传输失败或返回错误状态码。
    """
    chunks: list[bytes] = []

    async def sink(chunk: bytes) -> None:
        chunks.append(chunk)

    mime = await _stream_checked(url, timeout, sink, max_bytes)
    return b"".join(chunks), mime or "image/jpeg"


async def download_to_file(url: str, path: Path, timeout: float, max_bytes: int) -> int:
    """把不可信 URL 的响应流式写入文件，超过上限立即中断。

    音频（尤其无损档）动辄上百 MB，先整包读进内存会造成并发点歌时的内存尖峰，
    所以这里边下边写；失败时由调用方删除残留的半成品文件。

    Args:
        url: 待请求的绝对 URL。
        path: 目标临时文件。
        timeout: 单跳超时（秒）。
        max_bytes: 体积上限（字节）。

    Returns:
        实际写入的字节数。

    Raises:
        MusicRequestError: 目标不可信、超限、传输失败或返回空内容。
    """
    await asyncio.to_thread(path.parent.mkdir, parents=True, exist_ok=True)
    handle = await asyncio.to_thread(path.open, "wb")
    total = 0

    async def sink(chunk: bytes) -> None:
        nonlocal total
        await asyncio.to_thread(handle.write, chunk)
        total += len(chunk)

    try:
        await _stream_checked(url, timeout, sink, max_bytes)
    finally:
        await asyncio.to_thread(handle.close)
    return total


async def download(url: str, timeout: float) -> bytes:
    """Download raw bytes from a CDN URL (用于很小的响应，音频请用 download_to_file)。

    这里的 URL 可能来自不可信的自建音源，因此走 :func:`fetch_bytes_checked`：
    手动逐跳跟随重定向并逐跳校验主机，避免被 302 到内网。

    Args:
        url: Absolute resource URL.
        timeout: Total timeout in seconds.

    Returns:
        The downloaded payload.

    Raises:
        MusicRequestError: The transport failed, the body is empty, or the URL
            points at a private/loopback address.
    """
    content, _ = await fetch_bytes_checked(url, timeout)
    if not content:
        raise MusicRequestError("音频下载失败：返回内容为空")
    return content
