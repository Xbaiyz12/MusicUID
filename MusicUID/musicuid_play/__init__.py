"""点歌 / 播放 / 选歌 / 歌词 指令。"""

from __future__ import annotations

import asyncio
from typing import Final

from gsuid_core.sv import SV
from gsuid_core.bot import Bot
from gsuid_core.logger import logger
from gsuid_core.models import Event
from gsuid_core.utils.cooldown import cooldown_tracker

from .session import get_session, save_session
from ..utils.http import MusicRequestError
from ..musicuid_card import PlatformResult, send_song_list, send_text_card
from ..utils.delivery import deliver_audio
from ..utils.provider import PROVIDERS, DEFAULT_PLATFORM, SongInfo, get_provider, resolve_platform
from ..musicuid_config import music_config
from ..utils.music_card import send_music_card

sv_song_request = SV("点歌", priority=5)
sv_song_pick = SV("选歌播放", priority=5)
sv_song_lyric = SV("歌词", priority=5)

# 歌词与列表提示类文案的长度上限，避免超出平台单条消息限制
LYRIC_LIMIT = 1500

REQUEST_TIP = "请输入歌名，例如：点歌 晴天"
PLATFORM_TIP = "默认同时搜三个平台；也可只搜一个：点歌 QQ 晴天 / 点歌 酷狗 晴天 / 点歌 网易 晴天"

# 未指定平台时的搜索顺序，与卡片上的分组顺序一致
SEARCH_ORDER: Final[tuple[str, ...]] = ("netease", "qq", "kugou")


def cooldown_remaining(ev: Event, action: str, multiplier: float = 1.0) -> int:
    """返回本次操作还需等待的秒数；0 表示未命中冷却或冷却已关闭。

    Args:
        ev: 触发事件，用 user_id 区分用户。
        action: 操作名，用于拼冷却 key。
        multiplier: 在配置时长上的倍数，歌词用 2 倍。

    Returns:
        还需等待的秒数；未命中或配置为 0 时返回 0。
    """
    base = music_config.get_config("play_cooldown_sec").data
    if base <= 0:
        return 0
    seconds = max(1, int(base * multiplier))
    key = f"MusicUID:{ev.user_id}:{action}"
    return seconds if cooldown_tracker.is_on_cooldown(key, cooldown=seconds) else 0


def default_platform() -> str:
    """Read the configured default platform, falling back when invalid.

    Returns:
        A provider key that exists in the registry.
    """
    value = music_config.get_config("default_platform").data
    return value if value in PROVIDERS else DEFAULT_PLATFORM


def parse_platform(text: str, fallback: str) -> tuple[str, str]:
    """Split an optional leading platform word from the command text.

    Args:
        text: Event text after the command keyword.
        fallback: Platform used when no platform word is present.

    Returns:
        A ``(platform_key, remaining_text)`` tuple.
    """
    parts = text.strip().split(maxsplit=1)
    if not parts:
        return fallback, ""
    key = resolve_platform(parts[0])
    if not key:
        return fallback, text.strip()
    return key, parts[1].strip() if len(parts) > 1 else ""


async def search_songs(platform: str, keyword: str) -> list[SongInfo]:
    """Search a platform with the configured list size.

    Args:
        platform: Provider key.
        keyword: User supplied keywords.

    Returns:
        Matching songs, possibly empty.

    Raises:
        MusicRequestError: The platform request failed.
    """
    limit = music_config.get_config("max_list").data
    return await get_provider(platform).search(keyword, limit)


async def search_platform(platform: str, keyword: str) -> PlatformResult:
    """Search one platform, turning a request failure into a displayable result.

    Args:
        platform: Provider key.
        keyword: User supplied keywords.

    Returns:
        The platform outcome; never raises for a plain search failure.
    """
    try:
        songs = await search_songs(platform, keyword)
    except MusicRequestError as e:
        logger.warning(f"[MusicUID] {platform} 搜索失败：{e}")
        return PlatformResult(platform=platform, error=f"搜索失败（{e}）")
    return PlatformResult(platform=platform, songs=songs)


async def play_song(bot: Bot, song: SongInfo) -> None:
    """Resolve and deliver one song, reporting failures to the user.

    Args:
        bot: Bot wrapper bound to the current event.
        song: Song chosen by the user.
    """
    provider = get_provider(song.platform)
    if not provider.supports_play:
        await bot.send(f"{provider.display_name} 暂不支持音频下发，只提供搜索与信息展示")
        return
    # 配置在本次发送内只读一次：既减少重复查找，也保证整首歌用同一套参数
    send_voice = music_config.get_config("send_voice").data
    send_file = music_config.get_config("send_file").data
    send_card = music_config.get_config("send_music_card").data
    if not any((send_voice, send_file, send_card)):
        await bot.send("语音、文件、卡片发送均已关闭，请在配置里至少开启一项才能收到歌曲")
        return
    download_hint = music_config.get_config("download_hint").data
    local_ref = music_config.get_config("local_file_ref").data
    timeout = float(music_config.get_config("download_timeout").data)
    keep_sec = music_config.get_config("keep_temp_sec").data
    voice_max_mb = music_config.get_config("voice_max_mb").data
    voice_bitrate = music_config.get_config("voice_bitrate").data
    write_meta = music_config.get_config("write_meta").data
    # 取流加下载可能要十几秒，先回一句，免得用户以为命令没触发
    if download_hint:
        await bot.send(f"⏬ 正在准备《{song.name}》，稍等…")
    try:
        audio_url = await provider.play_url(song)
    except MusicRequestError as e:
        await bot.send(f"获取播放地址失败：{e}")
        return
    except Exception as e:  # noqa: BLE001 - 未预期异常也不该让点歌静默失败
        logger.warning(f"[MusicUID] 取流异常（{song.platform}）：{e}")
        await bot.send("获取播放地址失败，请稍后重试或换一首")
        return
    if not audio_url:
        if song.payplay:
            await bot.send(f"《{song.name}》需要 {provider.display_name} 会员或购买该专辑才能播放")
        else:
            await bot.send(f"《{song.name}》暂时取不到音源：可能已下架或版权受限")
        return

    header = f"🎵 {song.name} - {song.singers}"
    if song.album:
        header += f"\n💽 {song.album}"
    card_task = asyncio.create_task(_send_card_quietly(bot, song, audio_url))
    result = ""
    try:
        result, _ = await asyncio.gather(
            deliver_audio(
                bot,
                song,
                audio_url,
                header=header,
                send_voice=send_voice,
                send_file=send_file,
                local_ref=local_ref,
                timeout=timeout,
                keep_sec=keep_sec,
                voice_max_mb=voice_max_mb,
                voice_bitrate=voice_bitrate,
                write_meta=write_meta,
            ),
            card_task,
        )
    finally:
        # 主链路异常时卡片任务会失去引用继续跑，必须显式取消并回收
        if not card_task.done():
            card_task.cancel()
            await asyncio.gather(card_task, return_exceptions=True)
    if result:
        await bot.send(result)


async def _send_card_quietly(bot: Bot, song: SongInfo, audio_url: str) -> bool:
    """卡片是附加消息，任何异常都不能向音频链路传播。"""
    try:
        return await send_music_card(bot, song, audio_url)
    except Exception as e:  # noqa: BLE001 - 卡片失败不能影响语音/文件
        logger.debug(f"[MusicUID] 音乐卡片发送异常：{e}")
        return False


@sv_song_request.on_command(("点歌", "搜歌", "搜索歌曲"), block=True, to_ai="搜索指定歌曲并返回音乐卡片列表")
async def song_request(bot: Bot, ev: Event) -> None:
    """搜索歌曲并列出结果：未指定平台时三平台并发搜索。

    Args:
        bot: Bot wrapper bound to the current event.
        ev: The triggering event.
    """
    platform, keyword = parse_platform(ev.text, "")
    if not keyword:
        await bot.send(f"{REQUEST_TIP}\n{PLATFORM_TIP}")
        return

    clean_kw = keyword.strip().lower()

    # 只保留帮助分流；登录、Cookie、白名单等管理命令由各自的 SV 命中，
    # 不再从歌名里猜关键词，否则「点歌 状态」「点歌 登录」会被吞掉
    if clean_kw in ("帮助", "help", "菜单", "menu"):
        from ..musicuid_help import send_help

        await send_help(bot, ev)
        return

    if (wait := cooldown_remaining(ev, "点歌")) > 0:
        await bot.send(f"⏰ 点歌太频繁，{wait} 秒后再试")
        return

    if platform:
        results = [await search_platform(platform, keyword)]
    else:
        results = list(await asyncio.gather(*(search_platform(p, keyword) for p in SEARCH_ORDER)))
    merged = [song for result in results for song in result.songs]
    if merged:
        # 编号全平台连续，会话里存合并后的列表即可让 听N 直接命中
        save_session(ev, platform or "multi", keyword, merged)
    await send_song_list(bot, keyword, results, "听1")


@sv_song_request.on_command(("播放", "点播"), to_ai="搜索指定歌曲并直接播放第一首")
async def song_play(bot: Bot, ev: Event) -> None:
    """搜索并直接播放第一首结果。

    Args:
        bot: Bot wrapper bound to the current event.
        ev: The triggering event.
    """
    platform, keyword = parse_platform(ev.text, default_platform())
    if not keyword:
        await bot.send(f"请输入歌名，例如：播放 晴天\n{PLATFORM_TIP}")
        return
    if (wait := cooldown_remaining(ev, "播放")) > 0:
        await bot.send(f"⏰ 播放太频繁，{wait} 秒后再试")
        return
    try:
        songs = await search_songs(platform, keyword)
    except MusicRequestError as e:
        await bot.send(f"搜索失败：{e}")
        return
    if not songs:
        await bot.send(f"没有搜到「{keyword}」相关的歌曲")
        return
    save_session(ev, platform, keyword, songs)
    await play_song(bot, songs[0])


@sv_song_pick.on_regex(r"^听\s*(?P<index>\d+)$", block=True, to_ai="播放点歌列表中的指定序号歌曲")
async def song_pick(bot: Bot, ev: Event) -> None:
    """播放当前列表中的第 N 首歌曲。

    Args:
        bot: Bot wrapper bound to the current event.
        ev: The triggering event.
    """
    session = get_session(ev)
    if session is None:
        await bot.send("当前没有可选的歌曲列表，请先发送「点歌 歌名」")
        return
    index = int(ev.regex_dict["index"])
    if index < 1 or index > len(session.songs):
        await bot.send(f"序号超出范围，当前列表共 {len(session.songs)} 首")
        return
    await play_song(bot, session.songs[index - 1])


@sv_song_lyric.on_command("歌词", to_ai="查询指定歌曲的歌词文本")
async def song_lyric(bot: Bot, ev: Event) -> None:
    """查询并返回指定歌曲的歌词文本。

    Args:
        bot: Bot wrapper bound to the current event.
        ev: The triggering event.
    """
    platform, keyword = parse_platform(ev.text, default_platform())
    if not keyword:
        await bot.send(f"请输入歌名，例如：歌词 晴天\n{PLATFORM_TIP}")
        return
    if (wait := cooldown_remaining(ev, "歌词", 2.0)) > 0:
        await bot.send(f"⏰ 歌词查询太频繁，{wait} 秒后再试")
        return
    try:
        songs = await search_songs(platform, keyword)
        if not songs:
            await bot.send(f"没有搜到「{keyword}」相关的歌曲")
            return
        lyrics = await get_provider(platform).lyric(songs[0])
    except MusicRequestError as e:
        await bot.send(f"歌词查询失败：{e}")
        return
    if not lyrics.strip():
        await bot.send(f"《{songs[0].name}》暂无歌词（{get_provider(platform).display_name}）")
        return
    body = lyrics.strip()
    if len(body) > LYRIC_LIMIT:
        body = body[:LYRIC_LIMIT] + "\n……（歌词过长已截断）"
    await send_text_card(bot, f"🎵 {songs[0].name} - {songs[0].singers}\n\n{body}", "歌词")
