"""点歌 / 播放 / 选歌 / 歌词 指令。"""

from __future__ import annotations

import asyncio
from typing import Final

from pydantic_ai import RunContext

from gsuid_core.sv import SV
from gsuid_core.bot import Bot
from gsuid_core.logger import logger
from gsuid_core.models import Event
from gsuid_core.ai_core.models import ToolContext, KnowledgePoint
from gsuid_core.utils.cooldown import cooldown_tracker
from gsuid_core.ai_core.register import ai_alias, ai_tools, ai_entity
from gsuid_core.ai_core.trigger_bridge import ai_return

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


def _format_search_text(keyword: str, results: list[PlatformResult]) -> str:
    """把多平台搜索结果整理成 AI 可读文本，并明确标注「未播放」。

    Args:
        keyword: 用户搜索的关键词。
        results: 各平台的搜索结果。

    Returns:
        多行文本，编号与卡片上的序号一致。
    """
    lines = [f"搜索《{keyword}》结果（未播放）："]
    index = 0
    for result in results:
        if result.error:
            lines.append(f"- {result.display_name}：搜索失败（{result.error}）")
            continue
        for song in result.songs:
            index += 1
            vip = "VIP" if song.payplay else "免费"
            duration = song.duration_text or "未知时长"
            lines.append(
                f"{index}. {song.name} - {song.singers} | {result.display_name} | "
                f"{duration} | {vip} | id={song.song_id}"
            )
    if index == 0:
        lines.append("没有搜到相关歌曲")
    return "\n".join(lines)


def _ai_return_search(keyword: str, results: list[PlatformResult]) -> None:
    """把搜索结果摘要交给 AI；用户直接触发时静默。"""
    try:
        ai_return(_format_search_text(keyword, results))
    except Exception as e:  # noqa: BLE001 - 观测性代码不能影响点歌
        logger.warning(f"[MusicUID] ai_return 搜索结果提取失败：{e}")


def _ai_return_play(song: SongInfo, delivered: bool) -> None:
    """把本次播放结果交给 AI，明确写「已下发 / 未下发音频」。"""
    try:
        state = "已下发音频" if delivered else "未下发音频"
        platform = get_provider(song.platform).display_name
        ai_return(f"播放结果：{song.name} - {song.singers} | {platform} | {state}")
    except Exception as e:  # noqa: BLE001 - 观测性代码不能影响播放
        logger.warning(f"[MusicUID] ai_return 播放结果提取失败：{e}")


def _ai_return_lyric(song: SongInfo, body: str) -> None:
    """把歌词摘要交给 AI，避免把整首歌词塞进上下文。"""
    try:
        ai_return(f"歌词：{song.name} - {song.singers}\n{body.strip()[:600]}")
    except Exception as e:  # noqa: BLE001 - 观测性代码不能影响歌词发送
        logger.warning(f"[MusicUID] ai_return 歌词提取失败：{e}")


async def _play_for_ai(bot: Bot, ev: Event, keyword: str, platform: str) -> str:
    """AI 明确要求播放时使用的执行体；开关关闭时只返回提示。

    Args:
        bot: 当前会话的真实 Bot（由 ai_tools 的 ToolContext 注入）。
        ev: 当前事件。
        keyword: 歌名或「歌手 歌名」。
        platform: 指定平台；留空优先默认平台，再依次尝试其余平台。

    Returns:
        给 AI 的可读结果。
    """
    if not music_config.get_config("ai_allow_play").data:
        return "未开启 AI 直接播放：只能先搜索列表，用户回复「听N」播放"
    wait = cooldown_remaining(ev, "AI播放", 2.0)
    if wait > 0:
        return f"播放太频繁，请 {wait} 秒后再试"
    key = resolve_platform(platform) if platform else ""
    default = default_platform()
    candidates = (key,) if key else (default, *(p for p in SEARCH_ORDER if p != default))
    for candidate in candidates:
        try:
            songs = await search_songs(candidate, keyword)
        except MusicRequestError as e:
            logger.debug(f"[MusicUID] AI 播放搜索失败（{candidate}）：{e}")
            continue
        if not songs:
            continue
        save_session(ev, candidate, keyword, songs)
        await play_song(bot, songs[0])
        return f"已请求播放《{songs[0].name}》- {songs[0].singers}（{get_provider(candidate).display_name}）"
    return f"没有搜到「{keyword}」相关的歌曲"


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
    _ai_return_play(song, delivered=bool(send_voice or send_file) and not result)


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
    _ai_return_search(keyword, results)
    merged = [song for result in results for song in result.songs]
    if merged:
        # 编号全平台连续，会话里存合并后的列表即可让 听N 直接命中
        save_session(ev, platform or "multi", keyword, merged)
    await send_song_list(bot, keyword, results, "听1")


@sv_song_request.on_command(("播放", "点播"))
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


@sv_song_pick.on_regex(r"^听\s*(?P<index>\d+)$", block=True)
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
    _ai_return_lyric(songs[0], body)
    if len(body) > LYRIC_LIMIT:
        body = body[:LYRIC_LIMIT] + "\n……（歌词过长已截断）"
    await send_text_card(bot, f"🎵 {songs[0].name} - {songs[0].singers}\n\n{body}", "歌词")


@ai_tools(
    category="common",
    capability_domain="音乐点歌",
    covers=["音乐搜索", "点歌", "歌曲列表", "歌手", "歌单", "网易云", "QQ音乐", "酷狗"],
    aliases=["音乐·点歌", "音乐·搜歌", "音乐·找歌"],
    brief="按关键词搜索网易云/QQ音乐/酷狗歌曲并返回列表，不自动播放",
)
async def music_search_tool(ev: Event, keyword: str, platform: str = "") -> str:
    """搜索歌曲并返回结构化列表（不会自动发音频）。

    当用户想听歌、找歌、问某首歌在哪个平台、或要求推荐歌曲时调用。
    调用后把列表告诉用户，由用户回复「听N」再播放。

    Args:
        keyword: 歌名或「歌手 歌名」，例如 "晴天"、"周杰伦 晴天"
        platform: 可选，netease / qq / kugou；留空则三平台都搜
    """
    wait = cooldown_remaining(ev, "AI搜索", 12.0)
    if wait > 0:
        return f"搜索太频繁，请 {wait} 秒后再试"
    key = resolve_platform(platform) if platform else ""
    platforms = (key,) if key else SEARCH_ORDER
    results = [await search_platform(p, keyword) for p in platforms]
    return _format_search_text(keyword, results)


@ai_tools(
    category="common",
    approval="user",
    code_callable=False,
    timeout=120.0,
    capability_domain="音乐点歌",
    covers=["播放歌曲", "点歌播放", "来一首", "放首歌", "AI 点歌"],
    aliases=["音乐·播放", "音乐·来一首"],
    brief="用户明确要求播放时，搜索并下发第一首歌曲（需要用户确认）",
)
async def music_play_tool(ctx: RunContext[ToolContext], keyword: str, platform: str = "") -> str:
    """搜索并播放第一首歌曲（仅在用户明确要求播放时调用）。

    当用户说「你挑一首放」「直接播一首」「放首晴天」时调用。
    只是聊到歌名、问歌词、问平台时不要调用。
    本工具需要用户确认一次才会真正下发音频。

    Args:
        keyword: 歌名或「歌手 歌名」，例如 "晴天"、"周杰伦 晴天"
        platform: 可选，netease / qq / kugou；留空优先默认平台
    """
    bot, ev = ctx.deps.bot, ctx.deps.ev
    if bot is None or ev is None:
        return "缺少会话上下文，无法播放"
    return await _play_for_ai(bot, ev, keyword, platform)


@ai_tools(
    category="default",
    capability_domain="音乐歌词",
    covers=["歌词", "歌曲歌词", "查歌词"],
    aliases=["音乐·查歌词", "音乐·歌词"],
    brief="查询指定歌曲的歌词文本",
)
async def music_lyric_tool(keyword: str, platform: str = "") -> str:
    """查询歌曲歌词。

    Args:
        keyword: 歌名或「歌手 歌名」
        platform: 可选，netease / qq / kugou，留空用默认平台
    """
    key = resolve_platform(platform) if platform else default_platform()
    if not key:
        key = default_platform()
    try:
        songs = await search_songs(key, keyword)
        if not songs:
            return f"没有搜到「{keyword}」相关的歌曲"
        lyrics = await get_provider(key).lyric(songs[0])
    except MusicRequestError as e:
        return f"歌词查询失败：{e}"
    if not lyrics.strip():
        return f"《{songs[0].name}》暂无歌词"
    return f"《{songs[0].name}》- {songs[0].singers}\n{lyrics.strip()[:1200]}"


ai_entity(
    KnowledgePoint(
        id="musicuid_commands",
        plugin="MusicUID",
        title="MusicUID 点歌插件使用指南",
        content="""# MusicUID 点歌
- 点歌 <关键词> / 点歌 QQ <关键词>：搜索并返回列表，编号全平台连续
- 听N：播放当前列表第 N 首
- 歌词 <关键词>：查询歌词
- 音乐帮助：查看完整指令
AI 默认只返回列表，播放需用户回复「听N」；开启「允许 AI 直接播放」后，AI 可在用户明确要求并经确认后播放。
""",
        tags=["MusicUID", "点歌", "音乐", "帮助"],
    )
)

ai_alias("网易云音乐", ["网易云", "云音乐", "netease", "wyy"], scope="MusicUID")
ai_alias("QQ音乐", ["QQ 音乐", "qq音乐", "腾讯音乐", "qq"], scope="MusicUID")
ai_alias("酷狗音乐", ["酷狗", "kugou", "kg"], scope="MusicUID")
