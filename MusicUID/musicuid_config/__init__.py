"""Plugin configuration schema and the shared config instance."""

from typing import Dict

from gsuid_core.utils.plugins_config.models import (
    GSC,
    GsIntConfig,
    GsStrConfig,
    GsBoolConfig,
    GsListStrConfig,
)
from gsuid_core.utils.plugins_config.gs_config import StringConfig

from ..utils.resource.RESOURCE_PATH import CONFIG_PATH

CONFIG_DEFAULT: Dict[str, GSC] = {
    "default_platform": GsStrConfig(
        "默认平台",
        "点歌未指定平台时使用的音乐平台",
        "netease",
        options=["netease", "qq", "kugou"],
    ),
    "login_whitelist": GsListStrConfig(
        "登录权限白名单",
        "允许扫码登录与配置凭据的用户 ID 列表（主人默认拥有全部权限，无需在此额外添加）",
        [],
    ),
    "netease_cookie": GsStrConfig(
        "网易云 Cookie",
        "填入 MUSIC_U 的值后 VIP 歌曲与高音质才生效；留空只能播放免费曲目。"
        "获取方式：浏览器登录 music.163.com → F12 → Application → Cookies → 复制 MUSIC_U 的 Value",
        "",
        secret=True,
    ),
    "qqmusic_cookie": GsStrConfig(
        "QQ音乐 Cookie",
        "填入浏览器 y.qq.com 的完整 Cookie 后，会员曲目与 320kbps 档位才可播放；留空只能播放免费曲目。"
        "Cookie 必须含 uin 与 qm_keyst 两个字段。"
        "获取方式：浏览器登录 y.qq.com → F12 → Application → Cookies → 复制整条 Cookie",
        "",
        secret=True,
    ),
    "kugou_cookie": GsStrConfig(
        "酷狗 Cookie",
        "填入浏览器酷狗网页版的完整 Cookie 后，需要单独购买专辑的曲目（周杰伦等原唱）可播放 60 秒试听片段，"
        "完整版仍需在酷狗购买该专辑；免费曲目始终是完整版，不受影响。"
        "获取方式：浏览器登录 kugou.com → F12 → Application → Cookies → 复制整条 Cookie",
        "",
        secret=True,
    ),
    "netease_level": GsStrConfig(
        "网易云音质",
        "weapi 取流时优先尝试的档位，拿不到会自动降到标准档；lossless 体积很大（单曲可达 100MB+），群里发歌建议 exhigh",
        "exhigh",
        options=["standard", "exhigh", "lossless"],
    ),
    "max_list": GsIntConfig(
        "每平台条数",
        "每个平台最多列出多少首；未指定平台时会三平台同时搜索，卡片总数 = 每平台条数 × 平台数",
        5,
        10,
    ),
    "render_card": GsBoolConfig(
        "图片卡片",
        "用图片卡片展示结果；关闭或渲染环境缺失时自动回退纯文本",
        True,
    ),
    "auto_install_render": GsBoolConfig(
        "自动安装渲染依赖",
        "默认关闭。开启后启动时检测卡片所需的 playwright 与 Chromium 内核，缺失则自动下载安装"
        "（Chromium 约 150MB，视网络需数分钟，期间不影响其他指令）；"
        "关闭时只提示手动安装，缺失也不影响点歌，长文本会自动回退纯文本。"
        "主渲染路径是框架内置的 pytakumi，通常无需浏览器",
        False,
    ),
    "send_voice": GsBoolConfig("语音发送", "以语音消息发送音频（歌曲较长时体验更好）", True),
    "send_file": GsBoolConfig("文件发送", "额外再发一份音频文件；语音能正常收听时无需开启", False),
    "send_music_card": GsBoolConfig(
        "音乐卡片发送",
        "请确保通过OneBotUID插件连接至协议端，其他适配器暂不支持卡片发送",
        False,
    ),
    "music_card_sign_url": GsStrConfig(
        "音乐卡片签名地址",
        "接收音乐文件直链并返回签名卡片的服务地址，默认使用 OIAPI；也可换成自建服务",
        "https://itapi.top/api/QQMusicJSONArk",
    ),
    "music_card_params": GsStrConfig(
        "自定义请求参数",
        "写法为{key}:{value}；可用于需要传递验证令牌的场景，可空",
        "",
        secret=True,
    ),
    "music_card_formats": GsListStrConfig(
        "签名服务器平台format",
        "请按照顺序网易云、qq、酷狗填入配置",
        ["qq", "163", "kugou"],
    ),
    "local_file_ref": GsBoolConfig(
        "强制本机路径引用",
        "默认按渠道自动选择：QQ 官方发 file:// 本机路径（它的适配器认不出无后缀的 base64 音频），"
        "其余渠道发 base64。开启此项则所有渠道都用 file://（要求 core 与适配器同机）",
        False,
    ),
    "enable_resolve": GsBoolConfig("链接自动解析", "自动识别聊天中的网易云分享链接并播放", True),
    "download_timeout": GsIntConfig("下载超时", "音频下载超时时间（秒）", 60, 300),
    "download_hint": GsBoolConfig(
        "下载提示",
        "点歌后先回一句「正在准备」再发音频，避免用户以为命令没触发。QQ 官方通道每次回复都算额度，介意可关掉",
        True,
    ),
    "play_cooldown_sec": GsIntConfig(
        "点歌冷却",
        "同一用户两次点歌/播放之间的最小间隔（秒），0 表示关闭；歌词按两倍时长冷却。"
        "用于防刷屏与平台风控，群聊里不建议超过 10 秒",
        5,
        60,
    ),
    "write_meta": GsBoolConfig(
        "写入歌曲信息",
        "用内置 mutagen 把标题/歌手/专辑/专辑歌手写进音频文件（纯 Python，不重编码），"
        "发送后右键属性就能看到，不依赖 ffmpeg",
        True,
    ),
    "voice_max_mb": GsIntConfig(
        "语音体积上限",
        "语音文件超过该体积时才会压缩，调大能保留更高码率。QQ 官方机器人软限 20MB、推荐填 10"
        "（超过软限会被降级成「文件」发送）；普通 QQ / OneBot 等渠道限制更严，过大可能被静默丢弃",
        10,
        20,
    ),
    "voice_bitrate": GsIntConfig(
        "语音压缩码率上限",
        "压缩时允许的最高 mp3 码率（kbps）。实际码率按「体积上限 ÷ 时长」在该值以内取最大，"
        "所以调大只会让短歌更保真，不会撑破体积上限",
        192,
        320,
    ),
    "keep_temp_sec": GsIntConfig("临时文件保留", "音频与卡片临时文件保留秒数", 60, 600),
    "netease_task_enable": GsBoolConfig(
        "网易云每日任务",
        "开启后每天 23:30 自动执行网易云签到并领取已完成任务的云贝"
        "（只做签到与领取，不刷听歌时长等动作）；也可随时发送「音乐签到」手动执行",
        False,
    ),
    "netease_task_notify": GsStrConfig(
        "签到结果通知目标（已废弃）",
        "兼容旧配置：填群号（如 123456）或 p:QQ号 仍会推一份并打日志；"
        "新部署请让群成员发送「开启点歌签到推送」，订阅跨群、跨适配器、重启不丢，本项将在下个大版本移除",
        "",
    ),
    "open_login": GsBoolConfig(
        "放开登录权限",
        "开启后任何人（不限白名单）都能扫码或导入凭据。新账号会先验会员（网易云 / QQ 音乐）："
        "有会员才参与取流轮换，没有只挂起留着，续费后自动启用（酷狗无法校验，按可用处理）",
        False,
    ),
    "ai_allow_play": GsBoolConfig(
        "允许 AI 直接播放",
        "默认关闭。开启后 AI 在用户明确要求播放时，仍需用户确认一次才会下发音频；"
        "关闭时 AI 只能搜索并返回列表，由用户回复「听N」播放",
        False,
    ),
    "custom_api_url": GsStrConfig(
        "自建/第三方音源API",
        "填入自建 QQMusicApi / 音源微服务地址（如 http://127.0.0.1:3300 或支持占位符的接口 URL）；"
        "留空则默认仅使用官方原生/移动端协议取流",
        "",
    ),
    "custom_api_priority": GsStrConfig(
        "自建API优先级",
        "fallback_only: 优先官方直链/移动长效凭据，受限/无VIP时自动回退自建API；"
        "custom_first: 优先调用自建API解析，失败时回退官方接口",
        "fallback_only",
        options=["fallback_only", "custom_first"],
    ),
    "custom_api_token": GsStrConfig(
        "自建API认证Token",
        "自建服务若启用了 Authorization 密钥鉴权可在此填写；未开启鉴权请留空",
        "",
        secret=True,
    ),
}

music_config = StringConfig("MusicUID", CONFIG_PATH, CONFIG_DEFAULT)
