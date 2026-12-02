"""生命周期钩子：启动时补齐渲染依赖，进程关闭 / 插件重载时释放常驻资源。"""

from __future__ import annotations

import sys
import asyncio
import importlib.util
from pathlib import Path

from PIL import Image

from gsuid_core.aps import scheduler
from gsuid_core.logger import logger
from gsuid_core.server import on_core_start, on_core_shutdown
from gsuid_core.status.plugin_status import register_status

from ..utils.http import close_client
from ..utils.fonts import register_bundled_fonts
from ..utils.login import auto_refresh_qq_job
from ..utils.render import render_ready, close_browser, reclaim_stale_browser
from ..musicuid_tasks import auto_daily_task_job
from ..musicuid_config import music_config
from ..utils.resource.RESOURCE_PATH import TEMP_PATH

# 单个释放动作的等待上限，避免拖住进程退出
RELEASE_TIMEOUT_SEC = 10
# 补依赖要跑 pip 并下载 Chromium 内核，给足时间但别无限等
INSTALL_TIMEOUT_SEC = 900

_RENDER_PACKAGE = "playwright"
_background_tasks: set[asyncio.Task[None]] = set()


def clean_temp_files() -> int:
    """Delete audio and card files left in the temp directory.

    Returns:
        Number of files removed.
    """
    removed = 0
    for path in TEMP_PATH.iterdir():
        if path.is_file():
            path.unlink(missing_ok=True)
            removed += 1
    return removed


async def _run_setup(cmd: list[str]) -> bool:
    """Run one setup command, logging only its outcome.

    Args:
        cmd: Command and its arguments.

    Returns:
        ``True`` when the command exited successfully.
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
    except OSError as e:
        logger.warning(f"[MusicUID] 无法执行 {' '.join(cmd)}：{e}")
        return False
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=INSTALL_TIMEOUT_SEC)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        logger.warning(f"[MusicUID] {' '.join(cmd)} 超时，已放弃")
        return False
    if proc.returncode == 0:
        return True
    tail = " / ".join((out or b"").decode("utf-8", errors="ignore").strip().splitlines()[-3:])
    logger.warning(f"[MusicUID] {' '.join(cmd)} 失败（退出码 {proc.returncode}）：{tail}")
    return False


async def install_render_deps() -> None:
    """Install the playwright package when missing, then download Chromium.

    Chromium 内核有上百 MB，所以整个过程只在后台跑；任何一步失败都只降级为纯文本，
    不影响其他指令。
    """
    python = sys.executable
    logger.info("[MusicUID] 卡片渲染环境不完整，开始自动安装依赖（可能耗时数分钟）")
    if importlib.util.find_spec(_RENDER_PACKAGE) is None:
        if not await _run_setup([python, "-m", "pip", "install", _RENDER_PACKAGE]):
            logger.warning("[MusicUID] playwright 安装失败，卡片将继续以纯文本返回")
            return
    # Linux 上除了内核本体还会缺一堆系统库，--with-deps 会用包管理器一并补齐
    chromium_cmd = [python, "-m", _RENDER_PACKAGE, "install"]
    if sys.platform.startswith("linux"):
        chromium_cmd.append("--with-deps")
    chromium_cmd.append("chromium")
    if not await _run_setup(chromium_cmd):
        logger.warning("[MusicUID] Chromium 内核下载失败，卡片将继续以纯文本返回")
        return
    if await render_ready():
        logger.info("[MusicUID] 卡片渲染环境已就绪，下次点歌即可收到图片卡片")
    else:
        logger.warning("[MusicUID] 依赖已装上但浏览器仍无法启动，建议重载一次插件")


def pytakumi_available() -> bool:
    """Report whether GsCore's built-in pytakumi renderer is importable.

    这是主渲染路径：纯本地、不需要浏览器，所以只要它在，就完全不必碰 Chromium。

    Returns:
        ``True`` when pytakumi can be imported.
    """
    return importlib.util.find_spec("pytakumi") is not None


@on_core_start
async def prepare_render_env() -> None:
    """启动时检测渲染环境，并登记 QQ 音乐凭证定时保活任务。"""
    # 热重载不会触发 on_core_shutdown，上一代实例的 Chromium 只能在这里回收
    await reclaim_stale_browser()
    scheduler.add_job(
        auto_refresh_qq_job,
        "interval",
        hours=12,
        id="musicuid_auto_refresh_qq",
        replace_existing=True,
    )
    logger.info("[MusicUID] 已登记 QQ 音乐移动端凭证定时巡检与自动续签任务（每12小时）")

    # 23:30 而不是凌晨：这时当天的听歌任务已经完成，能把当天攒的云贝一起领掉
    scheduler.add_job(
        auto_daily_task_job,
        "cron",
        hour=23,
        minute=30,
        id="musicuid_netease_daily_task",
        replace_existing=True,
    )
    logger.info("[MusicUID] 已登记网易云每日任务（每天 23:30，控制台开关默认关闭）")

    if pytakumi_available():
        logger.info("[MusicUID] 卡片渲染就绪（pytakumi，无需浏览器）")
        register_bundled_fonts()
        return
    logger.info("[MusicUID] 未检测到 pytakumi，将尝试浏览器渲染回退")
    if await render_ready():
        logger.info("[MusicUID] 浏览器渲染可用，图片卡片就绪")
        return
    if not music_config.get_config("auto_install_render").data:
        logger.warning(
            "[MusicUID] 浏览器渲染不可用，且自动安装已关闭；如需图片卡片请手动执行："
            "python -m pip install playwright && python -m playwright install chromium。"
            "未安装不影响点歌，长文本会回退纯文本"
        )
        return
    logger.info("[MusicUID] 浏览器渲染不可用，将在后台自动下载 Chromium")
    task = asyncio.create_task(install_render_deps())
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


@on_core_shutdown
async def release_resources() -> None:
    """关闭常驻 Chromium 与共享 HTTP 连接池，并清掉遗留临时文件。

    钩子有总时间预算，超时会被强制中止，所以每步都限时且不向外抛异常。
    """
    for label, closer in (("Chromium", close_browser), ("HTTP 客户端", close_client)):
        try:
            await asyncio.wait_for(closer(), timeout=RELEASE_TIMEOUT_SEC)
        except Exception as e:
            logger.warning(f"[MusicUID] 释放{label}失败：{e}")
    from ..musicuid_login import cancel_login_tasks

    await cancel_login_tasks()
    removed = clean_temp_files()
    if removed:
        logger.info(f"[MusicUID] 已清理 {removed} 个临时文件")


_ICON_PATH = Path(__file__).parents[2] / "ICON.png"
if _ICON_PATH.is_file():
    with Image.open(_ICON_PATH) as _opened:
        _ICON = _opened.convert("RGBA")
else:
    _ICON = Image.new("RGBA", (64, 64), (255, 255, 255, 0))


async def get_account_num() -> int:
    """账号池里的账号总数（只读本地 accounts.json）。"""
    from ..utils.accounts import load_accounts

    return sum(len(load_accounts(platform)) for platform in ("netease", "qq", "kugou"))


async def get_active_num() -> int:
    """启用中的账号数。"""
    from ..utils.accounts import load_accounts

    return sum(1 for platform in ("netease", "qq", "kugou") for item in load_accounts(platform) if item.active)


register_status(_ICON, "MusicUID", {"账号总数": get_account_num, "启用账号": get_active_num})
