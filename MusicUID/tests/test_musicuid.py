"""Unit tests for MusicUID: pure helpers, parsing and card rendering.

这些用例全部离线运行：不发网络请求、不依赖 Core 进程。
"""

from __future__ import annotations

import sys
import json
import asyncio
import hashlib
from types import SimpleNamespace
from pathlib import Path

import pytest

from gsuid_core.models import Event, Message
from MusicUID.MusicUID import musicuid_resolve as resolve_module, musicuid_lifecycle as lifecycle_module
from MusicUID.MusicUID.utils.render import _env, close_browser
from MusicUID.MusicUID.musicuid_play import session as session_module, parse_platform, default_platform
from MusicUID.MusicUID.utils.delivery import ILLEGAL_NAME_CHARS, voice_segment, _safe_file_name
from MusicUID.MusicUID.utils.provider import (
    PROVIDERS,
    SongInfo,
    kugou as kugou_module,
    qqmusic as qq_module,
    get_provider,
    resolve_platform,
)
from MusicUID.MusicUID.musicuid_resolve import (
    URL_RE,
    QQ_SONGID_RE,
    KUGOU_HASH_RE,
    QQ_SONGMID_RE,
    KUGOU_CHAIN_RE,
    NETEASE_SONG_RE,
    NETEASE_COLLECTION_RE,
)
from MusicUID.MusicUID.utils.json_tools import (
    get_id,
    to_obj,
    get_int,
    get_obj,
    get_str,
    to_list,
    get_list,
    join_names,
)
from MusicUID.MusicUID.musicuid_play.session import get_session, session_key, save_session
from MusicUID.MusicUID.utils.provider.netease import parse_song, parse_songs


@pytest.fixture(autouse=True)
def _clean_sessions():
    """会话缓存是模块级全局，逐个用例清空避免串味。"""
    session_module._sessions.clear()
    yield
    session_module._sessions.clear()


@pytest.fixture(autouse=True)
def _isolate_accounts(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """凭据一律指向临时文件：测试绝不能读写真实账号，更不能因此发真请求。"""
    from MusicUID.MusicUID.utils import accounts
    from MusicUID.MusicUID.utils.login import qqmusic as qq_login

    monkeypatch.setattr(accounts, "ACCOUNTS_PATH", tmp_path / "accounts.json")
    monkeypatch.setattr(accounts, "LEGACY_NETEASE_PATH", tmp_path / "legacy_netease.json")
    monkeypatch.setattr(qq_login, "QQ_CREDENTIAL_PATH", tmp_path / "qqmusic_credential.json")
    yield


def _song(song_id: str = "1") -> SongInfo:
    return SongInfo(platform="netease", song_id=song_id, name="晴天", singers="周杰伦")


# ---------------------------------------------------------------- 平台解析


@pytest.mark.parametrize(
    ("word", "expected"),
    [
        ("QQ", "qq"),
        ("qq", "qq"),
        ("QQ音乐", "qq"),
        ("网易", "netease"),
        ("网易云音乐", "netease"),
        ("wyy", "netease"),
        ("酷狗", "kugou"),
        ("KG", "kugou"),
        (" 酷狗 ", "kugou"),
    ],
)
def test_resolve_platform_aliases(word: str, expected: str) -> None:
    assert resolve_platform(word) == expected


@pytest.mark.parametrize("word", ["", "晴天", "spotify", "123"])
def test_resolve_platform_unknown(word: str) -> None:
    assert resolve_platform(word) == ""


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("QQ 晴天", ("qq", "晴天")),
        ("酷狗 稻香", ("kugou", "稻香")),
        ("晴天", ("netease", "晴天")),
        ("", ("netease", "")),
        ("   ", ("netease", "")),
        ("QQ", ("qq", "")),
        ("spotify 晴天", ("netease", "spotify 晴天")),
    ],
)
def test_parse_platform(text: str, expected: tuple[str, str]) -> None:
    assert parse_platform(text, "netease") == expected


def test_default_platform_is_registered() -> None:
    assert default_platform() in PROVIDERS


# ---------------------------------------------------------------- provider 注册表


def test_provider_registry() -> None:
    assert set(PROVIDERS) == {"netease", "qq", "kugou"}
    # 三个平台都能取流：网易云走 weapi，QQ音乐匿名取免费曲，酷狗走免登录 CDN
    assert get_provider("netease").supports_play is True
    assert get_provider("qq").supports_play is True
    assert get_provider("kugou").supports_play is True


def test_kugou_play_url_signs_lowercased_hash(monkeypatch: pytest.MonkeyPatch) -> None:
    """酷狗 CDN 只认 md5(hash + kgcloudv2)，且 hash 必须是小写。"""
    captured: dict[str, object] = {}

    async def fake_get_json(url: str, params: object = None, headers: object = None) -> object:
        captured["url"] = url
        captured["params"] = params
        return {"status": 1, "url": ["http://fsandroid.example/song.mp3"]}

    monkeypatch.setattr(kugou_module, "get_json", fake_get_json)
    monkeypatch.setattr(kugou_module, "iter_cookies", lambda platform, limit=3: [])
    song = SongInfo(platform="kugou", song_id="3801C2F0", name="晴天", singers="周杰伦")
    assert asyncio.run(kugou_module.KugouProvider().play_url(song)) == "http://fsandroid.example/song.mp3"
    assert captured["url"] == kugou_module.CDN_URL
    params = captured["params"]
    assert isinstance(params, dict)
    assert params["hash"] == "3801c2f0"
    assert params["key"] == hashlib.md5(b"3801c2f0kgcloudv2").hexdigest()


def test_kugou_play_url_returns_empty_when_cdn_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_get_json(url: str, params: object = None, headers: object = None) -> object:
        return {"status": 2, "url": []}

    monkeypatch.setattr(kugou_module, "get_json", fake_get_json)
    monkeypatch.setattr(kugou_module, "iter_cookies", lambda platform, limit=3: [])
    song = SongInfo(platform="kugou", song_id="HASH", name="n", singers="s")
    assert asyncio.run(kugou_module.KugouProvider().play_url(song)) == ""


def test_kugou_play_url_uses_gateway_with_cookie(monkeypatch: pytest.MonkeyPatch) -> None:
    """填了 Cookie 时走网关 v5/url：带登录态与 signature，IsFreePart 固定 0。"""
    calls: list[dict[str, object]] = []

    async def fake_get_json(url: str, params: object = None, headers: object = None) -> object:
        calls.append({"url": url, "params": params, "headers": headers})
        return {"status": 1, "url": ["http://fsandroid.example/vip.mp3"]}

    cookie = "kg_mid=abc; t=TOKEN123; KugooID=2039242825; dfid=xyz"
    monkeypatch.setattr(kugou_module, "get_json", fake_get_json)
    monkeypatch.setattr(kugou_module, "iter_cookies", lambda platform, limit=3: [cookie])
    song = SongInfo(platform="kugou", song_id="ABC123", name="晴天", singers="周杰伦")
    assert asyncio.run(kugou_module.KugouProvider().play_url(song)) == "http://fsandroid.example/vip.mp3"
    assert calls[0]["url"] == kugou_module.GATEWAY_URL
    params = calls[0]["params"]
    assert isinstance(params, dict)
    assert params["hash"] == "abc123"
    assert params["token"] == "TOKEN123"
    assert params["userid"] == "2039242825"
    # 传 1 会把免费曲目也截成试听，必须固定 0 让服务端自行决定
    assert params["IsFreePart"] == 0
    # 网关校验 signature：上游 song_url.js 写的是 notSign，而 request.js 判断的是 notSignature，
    # 拼写不一致导致签名其实仍会生成——照字面省掉会被服务端以 err signature 拒绝
    assert "signature" in params
    mid = str(int(hashlib.md5(kugou_module.MID_SEED.encode()).hexdigest(), 16))
    assert params["mid"] == mid
    expected_key = hashlib.md5(
        f"abc123{kugou_module.KEY_SALT}{kugou_module.APP_ID}{mid}2039242825".encode()
    ).hexdigest()
    assert params["key"] == expected_key
    headers = calls[0]["headers"]
    assert isinstance(headers, dict)
    assert headers["x-router"] == kugou_module.GATEWAY_ROUTER
    assert headers["Cookie"] == cookie


def test_kugou_play_url_skips_gateway_when_cookie_incomplete(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cookie 里缺 t / KugooID 时不发网关请求，直接回退免登录 CDN。"""
    urls: list[str] = []

    async def fake_get_json(url: str, params: object = None, headers: object = None) -> object:
        urls.append(url)
        return {"status": 1, "url": ["http://cdn.example/free.mp3"]}

    monkeypatch.setattr(kugou_module, "get_json", fake_get_json)
    monkeypatch.setattr(kugou_module, "iter_cookies", lambda platform, limit=3: ["kg_mid=abc; dfid=xyz"])
    song = SongInfo(platform="kugou", song_id="HASH", name="n", singers="s")
    assert asyncio.run(kugou_module.KugouProvider().play_url(song)) == "http://cdn.example/free.mp3"
    assert urls == [kugou_module.CDN_URL]


def test_kugou_play_url_falls_back_when_gateway_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    """网关拒绝（例如凭证过期）时要回退 CDN，而不是直接放弃。"""
    urls: list[str] = []

    async def fake_get_json(url: str, params: object = None, headers: object = None) -> object:
        urls.append(url)
        if url == kugou_module.GATEWAY_URL:
            return {"status": 2, "fail_process": ["pkg", "buy"]}
        return {"status": 1, "url": ["http://cdn.example/free.mp3"]}

    monkeypatch.setattr(kugou_module, "get_json", fake_get_json)
    monkeypatch.setattr(kugou_module, "iter_cookies", lambda platform, limit=3: ["t=TOKEN; KugooID=123"])
    song = SongInfo(platform="kugou", song_id="HASH", name="n", singers="s")
    assert asyncio.run(kugou_module.KugouProvider().play_url(song)) == "http://cdn.example/free.mp3"
    assert urls == [kugou_module.GATEWAY_URL, kugou_module.CDN_URL]


def test_kugou_search_marks_paid_tracks(monkeypatch: pytest.MonkeyPatch) -> None:
    """酷狗 privilege > 0 表示需要会员或单独购买专辑，必须标进 payplay 供提示区分。"""
    payload = {
        "data": {
            "info": [
                {"hash": "A" * 32, "songname": "烟火", "singername": "h3R3刘清云", "privilege": 10},
                {"hash": "B" * 32, "songname": "晴天", "singername": "蓝心羽", "privilege": 0},
            ]
        }
    }

    async def fake_get_json(url: str, params: object = None, headers: object = None) -> object:
        return payload

    monkeypatch.setattr(kugou_module, "get_json", fake_get_json)
    songs = asyncio.run(kugou_module.KugouProvider().search("烟火", 5))
    assert [song.payplay for song in songs] == [True, False]


def test_kugou_detail_marks_paid_track(monkeypatch: pytest.MonkeyPatch) -> None:
    """分享链接解析出的歌曲同样要带付费标记。"""
    payload = {"songName": "烟火", "author_name": "h3R3刘清云", "hash": "C" * 32, "privilege": "10"}

    async def fake_get_json(url: str, params: object = None, headers: object = None) -> object:
        return payload

    monkeypatch.setattr(kugou_module, "get_json", fake_get_json)
    song = asyncio.run(kugou_module.KugouProvider().detail("D" * 32))
    assert song is not None
    assert song.name == "烟火"
    assert song.song_id == "C" * 32
    assert song.payplay is True


def test_qq_search_uses_musicu_desktop_cgi(monkeypatch: pytest.MonkeyPatch) -> None:
    """搜索必须走 musicu.fcg 的桌面 CGI —— 旧的 client_search_cp 已被腾讯关闭（HTTP 500）。"""
    calls: list[dict[str, object]] = []

    async def fake_post_json(url: str, data: object, headers: object = None, as_json: bool = False) -> object:
        calls.append({"url": url, "data": data, "as_json": as_json})
        return {
            "req": {
                "data": {
                    "body": {
                        "song": {
                            "list": [
                                {
                                    "mid": "0039MnYb0qxYhV",
                                    "title": "晴天",
                                    "singer": [{"name": "周杰伦"}],
                                    "album": {"mid": "000MkMni19ClKG", "name": "叶惠美"},
                                    "interval": 269,
                                    "pay": {"pay_play": 1},
                                }
                            ]
                        }
                    }
                }
            }
        }

    cookie = "uin=675457315; qm_keyst=Q_H_L_xxx"
    monkeypatch.setattr(qq_module, "post_json", fake_post_json)
    monkeypatch.setattr(qq_module.music_config, "get_config", lambda name: SimpleNamespace(data=cookie))
    songs = asyncio.run(qq_module.QqMusicProvider().search("晴天", 5))

    assert calls[0]["url"] == qq_module.MUSICU_URL
    assert calls[0]["as_json"] is True
    data = calls[0]["data"]
    assert isinstance(data, dict)
    req = data["req"]
    assert isinstance(req, dict)
    assert req["method"] == "DoSearchForQQMusicDesktop"
    param = req["param"]
    assert isinstance(param, dict)
    assert param["num_per_page"] == 5
    assert param["query"] == "晴天"

    assert len(songs) == 1
    song = songs[0]
    assert song.song_id == "0039MnYb0qxYhV"
    assert song.name == "晴天"
    assert song.singers == "周杰伦"
    assert song.album == "叶惠美"
    assert song.duration_sec == 269
    assert song.payplay is True
    assert "000MkMni19ClKG" in song.cover_url


def test_qq_play_url_sends_anonymous_vkey_request(monkeypatch: pytest.MonkeyPatch) -> None:
    """匿名取流固定 guid=10000 / uin=0，filename 里的 songmid 要拼两遍。"""
    calls: list[dict[str, object]] = []

    async def fake_post_json(url: str, data: object, headers: object = None, as_json: bool = False) -> object:
        calls.append({"url": url, "data": data, "as_json": as_json, "headers": headers})
        return {
            "req_1": {
                "data": {
                    "sip": ["http://aqqmusic.example/"],
                    "midurlinfo": [{"purl": "M800abc.mp3?vkey=1"}],
                }
            }
        }

    monkeypatch.setattr(qq_module, "post_json", fake_post_json)
    monkeypatch.setattr(qq_module.music_config, "get_config", lambda name: SimpleNamespace(data=""))
    song = SongInfo(platform="qq", song_id="0039MnYb0qxYhV", name="晴天", singers="周杰伦")
    assert asyncio.run(qq_module.QqMusicProvider().play_url(song)) == "http://aqqmusic.example/M800abc.mp3?vkey=1"
    assert calls[0]["url"] == qq_module.VKEY_URL
    assert calls[0]["as_json"] is True
    data = calls[0]["data"]
    assert isinstance(data, dict)
    req = data["req_1"]
    assert isinstance(req, dict)
    param = req["param"]
    assert isinstance(param, dict)
    assert param["filename"] == ["M8000039MnYb0qxYhV0039MnYb0qxYhV.mp3"]
    assert param["guid"] == "10000"
    assert param["uin"] == "0"
    assert param["loginflag"] == 1
    assert data["loginUin"] == "0"


def test_qq_play_url_uses_cookie_uin(monkeypatch: pytest.MonkeyPatch) -> None:
    """填了 Cookie 时要改用真实 QQ 号并带上登录态，否则会员曲目一律 104003。"""
    calls: list[dict[str, object]] = []

    async def fake_post_json(url: str, data: object, headers: object = None, as_json: bool = False) -> object:
        calls.append({"data": data, "headers": headers})
        return {
            "req_1": {
                "data": {
                    "sip": ["http://aqqmusic.example/"],
                    "midurlinfo": [{"purl": "M800vip.mp3?vkey=9"}],
                }
            }
        }

    cookie = "pgv_pvid=1; uin=675457315; qm_keyst=Q_H_L_xxx; qqmusic_key=Q_H_L_xxx"
    monkeypatch.setattr(qq_module, "post_json", fake_post_json)
    monkeypatch.setattr(qq_module.music_config, "get_config", lambda name: SimpleNamespace(data=cookie))
    song = SongInfo(platform="qq", song_id="0039MnYb0qxYhV", name="晴天", singers="周杰伦")
    assert asyncio.run(qq_module.QqMusicProvider().play_url(song)) == "http://aqqmusic.example/M800vip.mp3?vkey=9"
    data = calls[0]["data"]
    assert isinstance(data, dict)
    param = data["req_1"]["param"]  # type: ignore[index]
    assert param["uin"] == "675457315"
    assert data["loginUin"] == "675457315"
    assert data["comm"]["uin"] == "675457315"  # type: ignore[index]
    headers = calls[0]["headers"]
    assert isinstance(headers, dict)
    assert headers["Cookie"] == cookie


def test_qq_play_url_falls_back_to_lower_tier(monkeypatch: pytest.MonkeyPatch) -> None:
    """320kbps 拿不到时（免费曲目返回 104003）要退到 m4a。"""
    tried: list[str] = []

    async def fake_post_json(url: str, data: object, headers: object = None, as_json: bool = False) -> object:
        assert isinstance(data, dict)
        req = data["req_1"]
        assert isinstance(req, dict)
        param = req["param"]
        assert isinstance(param, dict)
        name = param["filename"][0]
        assert isinstance(name, str)
        tried.append(name.rsplit(".", 1)[-1])
        purl = "" if name.endswith(".mp3") else "C400abc.m4a"
        return {"req_1": {"data": {"sip": ["http://s.example/"], "midurlinfo": [{"purl": purl, "result": 104003}]}}}

    monkeypatch.setattr(qq_module, "post_json", fake_post_json)
    monkeypatch.setattr(qq_module.music_config, "get_config", lambda name: SimpleNamespace(data=""))
    song = SongInfo(platform="qq", song_id="MID", name="n", singers="s")
    assert asyncio.run(qq_module.QqMusicProvider().play_url(song)) == "http://s.example/C400abc.m4a"
    assert tried == ["mp3", "m4a"]


def test_get_provider_falls_back_to_default() -> None:
    assert get_provider("not-a-platform").platform == "netease"


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [(0, ""), (-1, ""), (59, "00:59"), (269, "04:29"), (3600, "60:00")],
)
def test_duration_text(seconds: int, expected: str) -> None:
    song = SongInfo(platform="qq", song_id="x", name="n", singers="s", duration_sec=seconds)
    assert song.duration_text == expected


# ---------------------------------------------------------------- JSON 读取器


def test_to_obj_and_to_list_reject_wrong_types() -> None:
    assert to_obj({"a": 1}) == {"a": 1}
    assert to_obj([1, 2]) == {}
    assert to_obj("text") == {}
    assert to_obj(None) == {}
    assert to_list([1, 2]) == [1, 2]
    assert to_list({"a": 1}) == []


def test_to_obj_drops_non_string_keys() -> None:
    assert to_obj({1: "a", "b": 2}) == {"b": 2}


def test_scalar_readers_narrow_types() -> None:
    payload: dict[str, object] = {
        "s": "晴天",
        "n": 5,
        "f": 4.9,
        "numeric_str": "12",
        "bad_str": "abc",
        "flag_int": 1,
        "flag_bool": False,
        "wrong": [1],
    }
    assert get_str(payload, "s") == "晴天"
    assert get_str(payload, "n", "fallback") == "fallback"
    assert get_int(payload, "n") == 5
    assert get_int(payload, "f") == 4
    assert get_int(payload, "numeric_str") == 12
    assert get_int(payload, "bad_str", -1) == -1
    assert get_int(payload, "missing", 7) == 7
    assert get_id(payload, "n") == "5"
    assert get_id(payload, "s") == "晴天"
    assert get_id(payload, "wrong") == ""


def test_get_obj_and_get_list_nested() -> None:
    payload: dict[str, object] = {"a": {"b": 1}, "c": [1, 2], "d": "x"}
    assert get_obj(payload, "a") == {"b": 1}
    assert get_obj(payload, "d") == {}
    assert get_list(payload, "c") == [1, 2]
    assert get_list(payload, "d") == []


def test_join_names() -> None:
    assert join_names([{"name": "周杰伦"}]) == "周杰伦"
    assert join_names([{"name": "A"}, {"name": "B"}]) == "A/B"
    assert join_names([{"other": "x"}, {"name": "B"}]) == "B"
    assert join_names(None) == ""
    assert join_names("not-a-list") == ""


# ---------------------------------------------------------------- 文件名清洗


def test_safe_file_name_strips_illegal_chars() -> None:
    song = SongInfo(platform="netease", song_id="1", name="A/B:C", singers="D*E?F")
    name = _safe_file_name(song, ".mp3")
    assert name.endswith(".mp3")
    assert not any(ch in name for ch in ILLEGAL_NAME_CHARS)


def test_safe_file_name_truncates_and_falls_back() -> None:
    long_song = SongInfo(platform="netease", song_id="1", name="歌" * 100, singers="s")
    assert len(_safe_file_name(long_song, ".mp3")) <= 64 + len(".mp3")
    empty_song = SongInfo(platform="netease", song_id="1", name="", singers="")
    assert _safe_file_name(empty_song, ".mp3") == "music.mp3"


def test_safe_file_name_without_artist() -> None:
    song = SongInfo(platform="netease", song_id="1", name="纯音乐", singers="")
    assert _safe_file_name(song, ".mp3") == "纯音乐.mp3"


def test_voice_segment_uses_local_uri_for_qq_official(tmp_path: Path) -> None:
    audio = tmp_path / "song.mp3"
    audio.write_bytes(b"ID3" + b"\x00" * 64)
    seg = voice_segment(audio, "qq_official", False)
    assert seg.type == "record"
    assert str(seg.data).startswith("file://")
    assert "song.mp3" in str(seg.data)


def test_voice_segment_inlines_base64_for_other_channels(tmp_path: Path) -> None:
    audio = tmp_path / "song.mp3"
    audio.write_bytes(b"ID3" + b"\x00" * 64)
    for bot_id in ("onebot", "AstrBot"):
        seg = voice_segment(audio, bot_id, False)
        assert seg.type == "record"
        assert str(seg.data).startswith("base64://")


def test_voice_segment_honours_force_local(tmp_path: Path) -> None:
    audio = tmp_path / "song.mp3"
    audio.write_bytes(b"ID3" + b"\x00" * 64)
    seg = voice_segment(audio, "onebot", True)
    assert str(seg.data).startswith("file://")


# ---------------------------------------------------------------- 会话缓存


def test_session_key_scopes_by_group_and_user() -> None:
    # 群聊内按用户隔离：同群不同用户各拿各的 key，互不覆盖
    assert session_key(Event(user_id="u1", group_id="g1")) == "g1:u1"
    assert session_key(Event(user_id="u2", group_id="g1")) == "g1:u2"
    assert session_key(Event(user_id="u1")) == "u1"


def test_session_roundtrip() -> None:
    ev = Event(user_id="u1", group_id="g1")
    assert get_session(ev) is None
    save_session(ev, "netease", "晴天", [_song()])
    session = get_session(ev)
    assert session is not None
    assert session.platform == "netease"
    assert session.keyword == "晴天"
    assert session.songs[0].name == "晴天"


def test_session_expires(monkeypatch: pytest.MonkeyPatch) -> None:
    ev = Event(user_id="u1", group_id="g1")
    save_session(ev, "qq", "稻香", [_song()])
    monkeypatch.setattr(session_module, "SESSION_TTL_SEC", -1)
    assert get_session(ev) is None


def test_sessions_are_isolated_per_user_and_group() -> None:
    # 同一群里两个用户各点各的歌，列表互不覆盖——这正是「后点歌顶掉前一个」的回归点
    save_session(Event(user_id="u1", group_id="g1"), "qq", "a", [_song("1")])
    save_session(Event(user_id="u2", group_id="g1"), "kugou", "b", [_song("2")])
    first = get_session(Event(user_id="u1", group_id="g1"))
    second = get_session(Event(user_id="u2", group_id="g1"))
    assert first is not None and first.keyword == "a"
    assert second is not None and second.keyword == "b"

    # 跨群同样隔离
    save_session(Event(user_id="u1", group_id="g2"), "netease", "c", [_song("3")])
    other = get_session(Event(user_id="u1", group_id="g2"))
    again = get_session(Event(user_id="u1", group_id="g1"))
    assert other is not None and other.keyword == "c"
    assert again is not None and again.keyword == "a"

    # 没点过歌的用户取不到别人的列表
    assert get_session(Event(user_id="u3", group_id="g1")) is None


# ---------------------------------------------------------------- 分享链接解析


@pytest.mark.parametrize(
    ("url", "expected_id"),
    [
        ("https://music.163.com/song?id=186016", "186016"),
        ("https://music.163.com/#/song?id=1330348068", "1330348068"),
        ("https://y.music.163.com/m/song?id=123&userid=1", "123"),
    ],
)
def test_song_id_pattern(url: str, expected_id: str) -> None:
    match = NETEASE_SONG_RE.search(url)
    assert match is not None
    assert match.group(1) == expected_id


@pytest.mark.parametrize(
    ("url", "expected_kind", "expected_id"),
    [
        ("https://music.163.com/playlist?id=3778678", "playlist", "3778678"),
        ("https://music.163.com/#/album?id=32311", "album", "32311"),
        ("https://music.163.com/playlist?id=1&userid=2", "playlist", "1"),
    ],
)
def test_collection_pattern_captures_kind_and_id(url: str, expected_kind: str, expected_id: str) -> None:
    assert NETEASE_SONG_RE.search(url) is None
    match = NETEASE_COLLECTION_RE.search(url)
    assert match is not None
    assert match.group(1) == expected_kind
    assert match.group(2) == expected_id


@pytest.mark.parametrize(
    ("url", "expected_id"),
    [
        ("https://i.y.qq.com/v8/playsong.html?songid=726576025#webchat_redirect", "726576025"),
        ("https://i.y.qq.com/v8/playsong.html?songid=123&ADTAG=wechat", "123"),
        ("https://y.qq.com/n/ryqq/songDetail/0039MnYb0qxYhV", "0039MnYb0qxYhV"),
        # App 分享卡片的 jump_url 用的是 songmid 参数（20:37 那条真实卡片）
        (
            "https://i.y.qq.com/v8/playsong.html?platform=11&appshare=android_qq&appversion=20080508"
            "&hosteuin=null&songmid=000cflsu1FG3rW&type=0&appsongtype=1&_wv=1&source=qq&ADTAG=qfshare",
            "000cflsu1FG3rW",
        ),
    ],
)
def test_qq_share_link_patterns(url: str, expected_id: str) -> None:
    """QQ音乐三种分享格式都要能取出 id（songid / songmid 参数 / songDetail 路径）。"""
    match = QQ_SONGID_RE.search(url) or QQ_SONGMID_RE.search(url)
    assert match is not None
    assert match.group(1) == expected_id


def test_qq_patterns_ignore_netease_url() -> None:
    """网易云链接不能被 QQ音乐的正则误吃。"""
    netease = "https://music.163.com/song?id=186016"
    assert QQ_SONGID_RE.search(netease) is None
    assert QQ_SONGMID_RE.search(netease) is None


def test_qq_songid_and_songmid_do_not_cross_match() -> None:
    """songid 与 songmid 只差一个字母，两个正则不能互相误匹配。"""
    mid_url = "https://i.y.qq.com/v8/playsong.html?songmid=000cflsu1FG3rW"
    id_url = "https://i.y.qq.com/v8/playsong.html?songid=726576025"
    assert QQ_SONGID_RE.search(mid_url) is None
    assert QQ_SONGMID_RE.search(mid_url) is not None
    assert QQ_SONGMID_RE.search(id_url) is None


def test_qq_card_jump_url_from_real_payload() -> None:
    """真实卡片正文（官机把 jump_url 拼进 raw_text）要被完整解析出来。"""
    card = (
        "[卡片消息] 图文H5\n摘要: [分享]雨爱\ntitle: 雨爱\ndesc: 杨丞琳\n"
        "jump_url: https://i.y.qq.com/v8/playsong.html?platform=11&appshare=android_qq&appversion=20080508"
        "&hosteuin=null&songmid=000cflsu1FG3rW&type=0&appsongtype=1&_wv=1&source=qq&ADTAG=qfshare\n"
        "tag: QQ音乐"
    )
    url_match = URL_RE.search(card)
    assert url_match is not None
    song = QQ_SONGID_RE.search(url_match.group(0)) or QQ_SONGMID_RE.search(url_match.group(0))
    assert song is not None
    assert song.group(1) == "000cflsu1FG3rW"


def test_decode_card_reads_qq_music_meta() -> None:
    """QQ音乐卡片的 meta.music 要能读出来（野机 json 段场景）。"""
    raw = (
        '{"app":"com.tencent.music.lua","bizsrc":"qqconnect.sdkshare_music",'
        '"meta":{"music":{"title":"晴天","desc":"周杰伦",'
        '"jumpUrl":"https://i.y.qq.com/v8/playsong.html?songmid=0039MnYb0qxYhV",'
        '"musicUrl":"https://isure.stream.qqmusic.qq.com/C4000039MnYb0qxYhV.m4a?vkey=abc"}},'
        '"prompt":"[QQ音乐]晴天","ver":"0.0.0.1","view":"music"}'
    )
    music = resolve_module.decode_card(raw)
    assert get_str(music, "title") == "晴天"
    assert get_str(music, "desc") == "周杰伦"


def test_iter_music_cards_from_json_segment() -> None:
    """json 段形态下也要找到卡片，songmid 从 jumpUrl 里取。"""
    raw = (
        '{"app":"com.tencent.music.lua","meta":{"music":{"title":"晴天","desc":"周杰伦",'
        '"jumpUrl":"https://y.qq.com/n/ryqq/songDetail/0039MnYb0qxYhV"}}}'
    )
    ev = Event(content=[Message(type="json", data={"data": raw})])
    cards = resolve_module.iter_music_cards(ev)
    assert len(cards) == 1
    assert cards[0].songmid == "0039MnYb0qxYhV"
    assert cards[0].title == "晴天"
    assert cards[0].singers == "周杰伦"


def test_iter_music_cards_from_plain_json_string() -> None:
    """AstrBot 适配器把整个卡片序列化成字符串上报，这种形态也要认。"""
    raw = (
        '{"app":"com.tencent.music.lua","meta":{"music":{"title":"晴天","desc":"周杰伦",'
        '"jumpUrl":"https://y.qq.com/n/ryqq/songDetail/0039MnYb0qxYhV"}}}'
    )
    ev = Event(content=[Message(type="json", data=raw)])
    cards = resolve_module.iter_music_cards(ev)
    assert len(cards) == 1
    assert cards[0].songmid == "0039MnYb0qxYhV"
    assert cards[0].title == "晴天"


def test_iter_music_cards_ignores_other_cards() -> None:
    """小程序等其它卡片不能被误判成歌曲。"""
    raw = '{"app":"com.tencent.miniapp_01","meta":{"detail_1":{"title":"某小程序"}}}'
    ev = Event(content=[Message(type="json", data={"data": raw})])
    assert resolve_module.iter_music_cards(ev) == []
    assert resolve_module.has_card_segment(ev) is True
    assert resolve_module.has_card_segment(Event()) is False


def test_iter_music_cards_from_cq_text() -> None:
    """适配器把卡片折成 [json:data=...] 文本时也要认。"""
    raw = (
        '{"app":"com.tencent.music.lua","meta":{"music":{"title":"夜曲","desc":"周杰伦",'
        '"jumpUrl":"https://y.qq.com/n/ryqq/songDetail/001zMQr71F1Qo8"}}}'
    )
    ev = Event(raw_text=f"[json:data={raw}]")
    cards = resolve_module.iter_music_cards(ev)
    assert len(cards) == 1
    assert cards[0].songmid == "001zMQr71F1Qo8"


def test_iter_card_urls_from_netease_card() -> None:
    """其它平台的卡片没有 songmid，从卡片里捞跳转链接再走链接解析。"""
    raw = (
        '{"app":"com.tencent.structmsg","meta":{"news":{"title":"晴天 - 周杰伦",'
        '"jumpUrl":"https://music.163.com/song?id=186016"}}}'
    )
    ev = Event(content=[Message(type="json", data={"data": raw})])
    assert resolve_module.iter_card_urls(ev) == ["https://music.163.com/song?id=186016"]


def test_iter_card_urls_from_kugou_card() -> None:
    """酷狗卡片同样只给链接，hash 由链接解析那一步提。"""
    raw = (
        '{"app":"com.tencent.structmsg","meta":{"news":{"title":"晴天",'
        '"jumpUrl":"https://www.kugou.com/song/#hash=0123456789abcdef0123456789abcdef"}}}'
    )
    ev = Event(content=[Message(type="json", data={"data": raw})])
    assert resolve_module.iter_card_urls(ev) == ["https://www.kugou.com/song/#hash=0123456789abcdef0123456789abcdef"]


def test_iter_card_urls_skips_qq_music_card() -> None:
    """QQ音乐卡片走 songmid 精确取歌，不能再按链接重复播一次。"""
    raw = (
        '{"app":"com.tencent.music.lua","meta":{"music":{"title":"晴天",'
        '"jumpUrl":"https://y.qq.com/n/ryqq/songDetail/0039MnYb0qxYhV"}}}'
    )
    ev = Event(content=[Message(type="json", data={"data": raw})])
    assert resolve_module.iter_card_urls(ev) == []


def test_iter_card_urls_ignores_media_and_miniapp() -> None:
    """卡片里的图片/文件链接和无关小程序卡片都不能当音乐链接。"""
    raw = (
        '{"app":"com.tencent.miniapp_01","meta":{"news":{"title":"某小程序",'
        '"preview":"https://multimedia.nt.qq.com.cn/download?fileid=abc"}}}'
    )
    ev = Event(content=[Message(type="json", data={"data": raw})])
    assert resolve_module.iter_card_urls(ev) == []


def test_kugou_card_link_carries_hash() -> None:
    """酷狗卡片/长链直接带 32 位 hash，它就是取流用的 song_id。"""
    card = (
        "[卡片消息] 图文H5\n摘要: [分享]烟火\ntag: 酷狗音乐\n"
        "jump_url: https://m.kugou.com/share/?h1=136207460293682183381058566546195238363&h2=-&action=single"
        "&hash=12a52a850fac1b49cc1ad255cfbe4404&chl=qq_client&album_id=78493803\n"
    )
    url_match = URL_RE.search(card)
    assert url_match is not None
    match = KUGOU_HASH_RE.search(url_match.group(0))
    assert match is not None
    assert match.group(1) == "12a52a850fac1b49cc1ad255cfbe4404"


def test_kugou_plain_share_link_only_has_chain() -> None:
    """App 分享的纯链接只带 chain，没有 hash——这正是之前识别不到的原因。"""
    text = "分享h3R3刘清云的单曲《烟火》https://m.kugou.com/share/song.html?chain=5mx6L78G5V2 （@酷狗音乐）"
    url_match = URL_RE.search(text)
    assert url_match is not None
    url = url_match.group(0)
    assert KUGOU_HASH_RE.search(url) is None
    match = KUGOU_CHAIN_RE.search(url)
    assert match is not None
    assert match.group(1) == "5mx6L78G5V2"


def test_kugou_hash_and_chain_do_not_cross_match() -> None:
    card = "https://m.kugou.com/share/?action=single&hash=12a52a850fac1b49cc1ad255cfbe4404&album_id=78493803"
    chain = "https://m.kugou.com/share/song.html?chain=5mx6L78G5V2"
    assert KUGOU_CHAIN_RE.search(card) is None
    assert KUGOU_HASH_RE.search(chain) is None


def test_resolve_kugou_chain_extracts_first_hash(monkeypatch: pytest.MonkeyPatch) -> None:
    """chain 页面内嵌 JSON 里可能有两个 hash，取先出现的那个（detail 会再做规范化）。"""
    html = '{"data":{"hash":"12a52a850fac1b49cc1ad255cfbe4404","other":{"hash":"8317E1B4A7B76666B3110D3363AE0D08"}}}'

    async def fake_get_text(url: str, params: object = None, headers: object = None) -> str:
        return html

    monkeypatch.setattr(resolve_module, "get_text", fake_get_text)
    assert asyncio.run(resolve_module.resolve_kugou_chain("5mx6L78G5V2")) == "12a52a850fac1b49cc1ad255cfbe4404"


def test_resolve_kugou_chain_returns_empty_without_hash(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_get_text(url: str, params: object = None, headers: object = None) -> str:
        return "<html>nothing here</html>"

    monkeypatch.setattr(resolve_module, "get_text", fake_get_text)
    assert asyncio.run(resolve_module.resolve_kugou_chain("x")) == ""


def test_parse_song_reads_full_field_names() -> None:
    item: dict[str, object] = {
        "id": 186016,
        "name": "晴天",
        "artists": [{"name": "周杰伦"}],
        "album": {"name": "叶惠美", "picUrl": "https://cdn/cover.jpg"},
        "duration": 269000,
        "fee": 0,
    }
    song = parse_song(item)
    assert song is not None
    assert song.song_id == "186016"
    assert song.singers == "周杰伦"
    assert song.album == "叶惠美"
    assert song.duration_sec == 269
    assert song.cover_url.endswith("cover.jpg")
    assert song.payplay is False


def test_parse_song_reads_abbreviated_field_names() -> None:
    # 歌单接口返回的是简写字段（ar / al / dt）
    item: dict[str, object] = {
        "id": 1,
        "name": "热歌",
        "ar": [{"name": "A/B"}],
        "al": {"name": "专辑"},
        "dt": 61000,
        "fee": 1,
    }
    song = parse_song(item)
    assert song is not None
    assert song.singers == "A/B"
    assert song.album == "专辑"
    assert song.duration_sec == 61
    assert song.payplay is True


def test_parse_songs_skips_items_without_id() -> None:
    songs = parse_songs([{"id": 1, "name": "a"}, {"name": "no-id"}, "junk", 42])
    assert len(songs) == 1
    assert songs[0].name == "a"
    assert parse_songs("not-a-list") == []


def test_url_pattern_extracts_from_message() -> None:
    text = "分享单曲 https://music.163.com/song?id=186016 一起听"
    match = URL_RE.search(text)
    assert match is not None
    assert match.group(0) == "https://music.163.com/song?id=186016"


# ---------------------------------------------------------------- 卡片模板


def _card_data(keyword: str) -> dict[str, object]:
    return {
        "theme": "multi",
        "eyebrow": "全平台 · SEARCH",
        "keyword": keyword,
        "total": 1,
        "subtitle": "QQ音乐 共 1 首",
        "groups": [
            {
                "platform": "qq",
                "platform_name": "QQ音乐",
                "songs": [
                    {
                        "index": 1,
                        "cover": "",
                        "songName": "晴天",
                        "singerName": "周杰伦",
                        "albumName": "叶惠美",
                        "duration": "04:29",
                        "payplay": True,
                    }
                ],
                "playable": False,
                "empty_text": "没有搜到相关歌曲",
            }
        ],
        "tip": "该平台暂不可播放",
        "footer_left": "QQ音乐 · 数据来自公开接口",
    }


def test_card_template_renders() -> None:
    html = _env.get_template("song_list.html").render(data=_card_data("晴天"))
    assert "晴天" in html
    assert "周杰伦" in html
    assert "QQ音乐" in html
    assert 'class="multi"' in html
    assert "p-qq" in html
    assert html.startswith("<!DOCTYPE html>")
    assert "</html>" in html


def test_card_template_handles_empty_group() -> None:
    data: dict[str, object] = {
        "theme": "multi",
        "eyebrow": "全平台 · SEARCH",
        "keyword": "晴天",
        "total": 0,
        "subtitle": "无结果",
        "groups": [
            {
                "platform": "qq",
                "platform_name": "QQ音乐",
                "songs": [],
                "playable": False,
                "empty_text": "搜索失败（超时）",
            }
        ],
        "tip": "x",
        "footer_left": "x",
    }
    html = _env.get_template("song_list.html").render(data=data)
    assert "搜索失败（超时）" in html


def test_card_template_escapes_user_input() -> None:
    html = _env.get_template("song_list.html").render(data=_card_data("<script>alert(1)</script>"))
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;" in html


def test_close_browser_is_idempotent() -> None:
    # 从未启动过浏览器时也必须能安全收尾（插件重载 / 进程退出都会调它）
    asyncio.run(close_browser())
    asyncio.run(close_browser())


# ---------------------------------------------------------------- 渲染依赖自检与自动安装


def test_pytakumi_is_available_in_this_env() -> None:
    """core 自带 pytakumi，主渲染路径应能探测到（探测到就不必碰浏览器）。"""
    assert lifecycle_module.pytakumi_available() is True


def test_run_setup_returns_false_for_missing_command() -> None:
    """命令不存在时返回 False，不能向调用方抛异常（否则会打断启动钩子）。"""
    assert asyncio.run(lifecycle_module._run_setup(["definitely-not-a-real-command-xyz"])) is False


def test_install_render_deps_downloads_chromium(monkeypatch: pytest.MonkeyPatch) -> None:
    """playwright 包已存在时应只下载 Chromium 内核（这正是别的设备缺的那步）。"""
    calls: list[list[str]] = []

    async def fake_run(cmd: list[str]) -> bool:
        calls.append(cmd)
        return True

    async def fake_ready() -> bool:
        return True

    monkeypatch.setattr(lifecycle_module, "_run_setup", fake_run)
    monkeypatch.setattr(lifecycle_module, "render_ready", fake_ready)
    asyncio.run(lifecycle_module.install_render_deps())
    assert calls == [[sys.executable, "-m", "playwright", "install", "chromium"]]


def test_install_render_deps_adds_with_deps_on_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    """Linux 上必须带 --with-deps：只装内核本体仍会因缺系统库起不来。"""
    calls: list[list[str]] = []

    async def fake_run(cmd: list[str]) -> bool:
        calls.append(cmd)
        return True

    async def fake_ready() -> bool:
        return True

    monkeypatch.setattr(lifecycle_module, "_run_setup", fake_run)
    monkeypatch.setattr(lifecycle_module, "render_ready", fake_ready)
    monkeypatch.setattr(lifecycle_module.sys, "platform", "linux")
    asyncio.run(lifecycle_module.install_render_deps())
    assert calls == [[sys.executable, "-m", "playwright", "install", "--with-deps", "chromium"]]


def test_install_render_deps_gives_up_on_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """下载失败时立即收手，不继续后续步骤，也不抛异常。"""
    calls: list[list[str]] = []

    async def fake_run(cmd: list[str]) -> bool:
        calls.append(cmd)
        return False

    monkeypatch.setattr(lifecycle_module, "_run_setup", fake_run)
    asyncio.run(lifecycle_module.install_render_deps())
    assert len(calls) == 1


def test_prepare_render_env_skips_when_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """关闭「自动安装渲染依赖」后连检测都不该做。"""
    probed: list[str] = []

    async def fake_ready() -> bool:
        probed.append("ready")
        return True

    monkeypatch.setattr(lifecycle_module.music_config, "get_config", lambda name: SimpleNamespace(data=False))
    monkeypatch.setattr(lifecycle_module, "render_ready", fake_ready)
    asyncio.run(lifecycle_module.prepare_render_env())
    assert probed == []


# ---------------------------------------------------------------- 登录与凭据测试


def test_make_qr_image() -> None:
    from MusicUID.MusicUID.utils.login.base import make_qr_image

    qr_bytes = make_qr_image("https://music.163.com")
    assert isinstance(qr_bytes, bytes)
    assert len(qr_bytes) > 0
    # PNG 图片文件头魔数
    assert qr_bytes.startswith(b"\x89PNG\r\n\x1a\n")


@pytest.mark.parametrize(
    ("name", "expected_platform"),
    [
        ("网易云", "netease"),
        ("163", "netease"),
        ("netease", "netease"),
        ("酷狗", "kugou"),
        ("kg", "kugou"),
        ("kugou", "kugou"),
        ("qq", "qq"),
        ("QQ", "qq"),
        ("QQ音乐", "qq"),
    ],
)
def test_get_login_provider(name: str, expected_platform: str) -> None:
    from MusicUID.MusicUID.utils.login import get_login_provider

    provider = get_login_provider(name)
    assert provider is not None
    assert provider.platform_name == expected_platform


def test_qq_cookie_parser_and_format() -> None:
    from MusicUID.MusicUID.utils.login.qqmusic import parse_qq_cookie, format_qq_cookie

    raw = "uin=123456789; qm_keyst=Q_H_L_abc; pgv_pvid=987654; random_field=xyz"
    parsed = parse_qq_cookie(raw)
    assert parsed["uin"] == "123456789"
    assert parsed["qm_keyst"] == "Q_H_L_abc"

    formatted = format_qq_cookie(raw)
    assert "uin=123456789" in formatted
    assert "qm_keyst=Q_H_L_abc" in formatted
    assert "pgv_pvid" not in formatted


def test_kugou_signature_web_params() -> None:
    from MusicUID.MusicUID.utils.login.kugou import _signature_web_params

    params = {"appid": 1014, "plat": 4, "srcappid": 2919}
    sig = _signature_web_params(params)
    assert isinstance(sig, str)
    assert len(sig) == 32
    assert sig == _signature_web_params(params)  # 确定性


def test_login_authorization_and_whitelist(monkeypatch: pytest.MonkeyPatch) -> None:
    from MusicUID.MusicUID.musicuid_login import is_master, _extract_user_ids, is_login_authorized
    from MusicUID.MusicUID.musicuid_config import music_config

    # 1. 主人直接通过（user_pm <= 1）
    ev_master = Event(user_id="10001", user_pm=1)
    ev_console = Event(user_id="10000", user_pm=0)
    assert is_master(ev_master) is True
    assert is_login_authorized(ev_master) is True
    assert is_login_authorized(ev_console) is True

    # 2. 普通用户且不在白名单 -> 拒绝
    ev_normal = Event(user_id="20002", user_pm=6)
    monkeypatch.setattr(music_config, "get_config", lambda name: SimpleNamespace(data=[]))
    assert is_master(ev_normal) is False
    assert is_login_authorized(ev_normal) is False

    # 3. 普通用户在白名单 -> 通过
    monkeypatch.setattr(music_config, "get_config", lambda name: SimpleNamespace(data=["20002", "30003"]))
    assert is_login_authorized(ev_normal) is True

    # 4. 用户提取解析（含 at、at_list 与文本）
    ev_extract = Event(
        user_id="10001",
        user_pm=1,
        at="55555",
        at_list=["66666", "77777"],
        text="88888 99999",
    )
    extracted = _extract_user_ids(ev_extract)
    assert extracted == ["55555", "66666", "77777", "88888", "99999"]


def test_help_card_template_render() -> None:
    from MusicUID.MusicUID.utils.render import _env

    data = {
        "sections": [
            {
                "type": "search",
                "title": "测试分类",
                "commands": [
                    {"cmd": "点歌", "desc": "测试描述", "tag": "标签", "tag_type": "vip"},
                ],
            }
        ]
    }
    html = _env.get_template("help.html").render(data=data)
    assert "MusicUID 帮助菜单" in html
    assert "点歌插件使用指南" in html
    assert "测试分类" in html
    assert "测试描述" in html


def test_send_help_card_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    from MusicUID.MusicUID.musicuid_card import send_help_card
    from MusicUID.MusicUID.musicuid_help import HELP_SECTIONS
    from MusicUID.MusicUID.musicuid_config import music_config

    sent_messages: list[object] = []

    class MockBot:
        async def send(self, msg: object) -> None:
            sent_messages.append(msg)

    # 1. 当 render_card 为 False 时，直接发送纯文本兜底
    monkeypatch.setattr(music_config, "get_config", lambda name: SimpleNamespace(data=False))
    bot = MockBot()
    asyncio.run(send_help_card(bot, HELP_SECTIONS, "纯文本帮助信息"))
    assert sent_messages == ["纯文本帮助信息"]


def test_help_sections_are_single_source() -> None:
    """帮助图与纯文本兜底必须来自同一份数据，否则会出现改了图没改文本的情况。"""
    from MusicUID.MusicUID.musicuid_help import HELP_TEXT, HELP_SECTIONS

    for section in HELP_SECTIONS:
        assert section.title in HELP_TEXT
        for item in section.items:
            assert item.cmd in HELP_TEXT
            assert item.desc in HELP_TEXT

    # 这几轮新加的功能必须出现在帮助里
    for keyword in ("网易云登录 <手机号>", "点歌账号", "音乐签到", "酷狗登录", "设置自建api"):
        assert keyword in HELP_TEXT


def test_status_card_template_render() -> None:
    from MusicUID.MusicUID.utils.render import _env

    data = {
        "summary": "共 4 项音源 · 已绑定 3 项凭据",
        "platforms": [
            {
                "key": "netease",
                "icon": "🔴",
                "name": "网易云音乐",
                "state": "ok",
                "state_text": "已绑定",
                "value": "MUSIC_U=12****89",
                "note": "VIP 歌曲与高音质档位已生效",
            },
            {
                "key": "custom",
                "icon": "🌐",
                "name": "自建 / 第三方音源",
                "state": "off",
                "state_text": "未配置",
                "value": "未绑定外部音源服务",
                "note": "",
            },
        ],
        "tips": [{"label": "网易云", "text": "发送「网易云cookie 你的值」完成绑定"}],
    }
    html = _env.get_template("status.html").render(data=data)
    assert "音乐平台凭据状态" in html
    assert "共 4 项音源 · 已绑定 3 项凭据" in html
    assert "网易云音乐" in html
    assert "state s-ok" in html
    assert "state s-off" in html


def test_status_entries_and_card_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    from MusicUID.MusicUID import musicuid_card as card_module, musicuid_login as login_module
    from MusicUID.MusicUID.musicuid_config import music_config

    sent_messages: list[object] = []

    class MockBot:
        async def send(self, msg: object) -> None:
            sent_messages.append(msg)

    # 1. 状态条目：未配置/已配置分别落到 off 与 ok
    assert login_module._netease_status("")["state"] == "off"
    assert login_module._netease_status("test_music_u_value")["state"] == "ok"
    assert login_module._kugou_status("")["state"] == "off"
    custom = login_module._custom_api_status("http://127.0.0.1:3300", "custom_first")
    assert custom["state"] == "ok"
    assert "优先自建" in str(custom["note"])

    # 2. 纯文本回退仍带状态标题（旧指令行为不变）
    text = login_module._status_text([login_module._netease_status("")])
    assert "MusicUID 音乐平台凭据与音源状态" in text

    # 3. render_card 关闭时直接发纯文本
    monkeypatch.setattr(music_config, "get_config", lambda name: SimpleNamespace(data=False))
    bot = MockBot()
    payload: dict[str, object] = {"platforms": [], "summary": "", "tips": []}
    asyncio.run(card_module.send_status_card(bot, payload, "纯文本状态"))
    assert sent_messages == ["纯文本状态"]

    # 4. render_card 打开且渲染成功时发送图片段
    sent_messages.clear()
    monkeypatch.setattr(music_config, "get_config", lambda name: SimpleNamespace(data=True))

    async def fake_render(template: str, data: dict[str, object]) -> bytes:
        assert template == "status.html"
        return b"\x89PNG-fake"

    monkeypatch.setattr(card_module, "render_card", fake_render)
    asyncio.run(card_module.send_status_card(bot, payload, "纯文本状态"))
    assert len(sent_messages) == 1
    assert "image" in str(sent_messages[0])


def test_song_request_does_not_intercept_control_words(monkeypatch: pytest.MonkeyPatch) -> None:
    """登录/状态/白名单等词现在按歌名搜索，不再被管理指令吞掉。"""
    from MusicUID.MusicUID import musicuid_play
    from MusicUID.MusicUID.musicuid_play import song_request
    from MusicUID.MusicUID.musicuid_config import music_config

    searched: list[str] = []
    sent_messages: list[object] = []

    class MockBot:
        async def send(self, msg: object) -> None:
            sent_messages.append(msg)

    async def fake_search(platform: str, keyword: str) -> musicuid_play.PlatformResult:
        searched.append(keyword)
        return musicuid_play.PlatformResult(platform=platform, songs=[])

    monkeypatch.setattr(music_config, "get_config", lambda name: SimpleNamespace(data=False))
    monkeypatch.setattr(musicuid_play, "search_platform", fake_search)

    # 1. 这些词都应当作为关键词进入搜索，而不是被路由到登录/状态/白名单
    for word in ("白名单", "状态", "登录"):
        searched.clear()
        sent_messages.clear()
        ev = Event(user_id="10001", user_pm=1, text=word, command="点歌")
        asyncio.run(song_request(MockBot(), ev))
        assert searched == [word, word, word]
        assert not any("MusicUID 登录白名单" in str(msg) or "凭据与音源状态" in str(msg) for msg in sent_messages)

    # 2. 帮助仍走显式分流
    sent_messages.clear()
    ev_help = Event(user_id="10001", user_pm=1, text="帮助", command="点歌")
    asyncio.run(song_request(MockBot(), ev_help))
    assert len(sent_messages) >= 1
    assert "🎵 MusicUID · 多平台点歌" in str(sent_messages[0])


def test_cooldown_remaining_uses_plugin_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    """冷却 key 必须带插件前缀，歌词按两倍时长；配置为 0 时关闭。"""
    from MusicUID.MusicUID import musicuid_play

    calls: list[tuple[str, float]] = []

    class FakeTracker:
        def is_on_cooldown(self, key: str, cooldown: float) -> bool:
            calls.append((key, cooldown))
            return True

    monkeypatch.setattr(musicuid_play, "cooldown_tracker", FakeTracker())
    monkeypatch.setattr(musicuid_play.music_config, "get_config", lambda name: SimpleNamespace(data=5))
    ev = Event(user_id="42", user_pm=1)
    assert musicuid_play.cooldown_remaining(ev, "点歌") == 5
    assert musicuid_play.cooldown_remaining(ev, "歌词", 2.0) == 10
    assert calls == [("MusicUID:42:点歌", 5), ("MusicUID:42:歌词", 10)]

    monkeypatch.setattr(musicuid_play.music_config, "get_config", lambda name: SimpleNamespace(data=0))
    assert musicuid_play.cooldown_remaining(ev, "点歌") == 0


def test_song_request_honours_cooldown(monkeypatch: pytest.MonkeyPatch) -> None:
    """命中冷却时直接提示，不发起搜索请求。"""
    from MusicUID.MusicUID import musicuid_play

    sent_messages: list[object] = []
    searched: list[str] = []

    class FakeTracker:
        def is_on_cooldown(self, key: str, cooldown: float) -> bool:
            return True

    class MockBot:
        async def send(self, msg: object) -> None:
            sent_messages.append(msg)

    async def fake_search(platform: str, keyword: str) -> musicuid_play.PlatformResult:
        searched.append(keyword)
        return musicuid_play.PlatformResult(platform=platform, songs=[])

    monkeypatch.setattr(musicuid_play, "cooldown_tracker", FakeTracker())
    monkeypatch.setattr(musicuid_play, "search_platform", fake_search)
    monkeypatch.setattr(musicuid_play.music_config, "get_config", lambda name: SimpleNamespace(data=5))

    ev = Event(user_id="42", user_pm=1, text="晴天", command="点歌")
    asyncio.run(musicuid_play.song_request(MockBot(), ev))

    assert searched == []
    assert "点歌太频繁" in str(sent_messages[0])


def test_qq_cookie_direct_command(monkeypatch: pytest.MonkeyPatch) -> None:
    from MusicUID.MusicUID.musicuid_login import handle_set_cookie
    from MusicUID.MusicUID.musicuid_config import music_config

    saved_config: dict[str, object] = {}
    monkeypatch.setattr(music_config, "set_config", lambda k, v: saved_config.update({k: v}))
    monkeypatch.setattr(music_config, "get_config", lambda name: SimpleNamespace(data=[]))

    sent_messages: list[object] = []

    class MockBot:
        async def send(self, msg: object) -> None:
            sent_messages.append(msg)

    # 1. 用户只发送 "QQ音乐cookie"（无参数） -> 发送指引教程
    bot = MockBot()
    ev_guide = Event(user_id="10001", user_pm=1, command="qq音乐cookie", text="")
    asyncio.run(handle_set_cookie(bot, ev_guide))
    assert "QQ音乐 Cookie 极简配置教程" in str(sent_messages[0])

    # 2. 用户发送 "QQ音乐cookie uin=123; qm_keyst=abc" -> 成功更新
    sent_messages.clear()
    ev_set = Event(user_id="10001", user_pm=1, command="qq音乐cookie", text="uin=123; qm_keyst=abc")
    asyncio.run(handle_set_cookie(bot, ev_set))
    assert "已成功更新【QQ 音乐】Cookie" in str(sent_messages[0])
    assert "uin=123; qm_keyst=abc" in str(saved_config.get("qqmusic_cookie"))


def test_handle_login_direct_trigger(monkeypatch: pytest.MonkeyPatch) -> None:
    from MusicUID.MusicUID.musicuid_login import handle_login
    from MusicUID.MusicUID.musicuid_config import music_config

    sent_messages: list[object] = []

    class MockBot:
        async def send(self, msg: object) -> None:
            sent_messages.append(msg)

    monkeypatch.setattr(music_config, "get_config", lambda name: SimpleNamespace(data=[]))

    # 1. 仅发送 "点歌登录" (无参数) -> 输出平台登录指引菜单
    bot = MockBot()
    ev_menu = Event(user_id="10001", user_pm=1, command="点歌登录", text="")
    asyncio.run(handle_login(bot, ev_menu))
    assert len(sent_messages) >= 1
    assert "手机扫码一键登录" in str(sent_messages[0])

    # 2. 发送 "酷狗登录" (command 为 酷狗登录, text 为 "") -> 发起扫码流程
    sent_messages.clear()
    ev_kg = Event(user_id="10001", user_pm=1, command="酷狗登录", text="")
    asyncio.run(handle_login(bot, ev_kg))
    assert len(sent_messages) >= 1
    assert "正在生成【酷狗音乐】登录二维码" in str(sent_messages[0])

    # 3. 发送 "网易云登录" -> 先提示官方会拒绝扫码，再发二维码
    sent_messages.clear()
    ev_wyy = Event(user_id="10001", user_pm=1, command="网易云登录", text="")
    asyncio.run(handle_login(bot, ev_wyy))
    joined = "".join(str(item) for item in sent_messages)
    assert "会在手机确认时拒绝第三方扫码" in joined
    assert "正在生成【网易云音乐】登录二维码" in joined

    # 4. 发送 "QQ登录" -> 直接进入移动端扫码流程
    sent_messages.clear()
    ev_qq = Event(user_id="10001", user_pm=1, command="QQ登录", text="")
    asyncio.run(handle_login(bot, ev_qq))
    assert len(sent_messages) >= 1
    assert "正在生成【QQ音乐】登录二维码" in str(sent_messages[0])


def test_netease_task_report_format() -> None:
    from MusicUID.MusicUID.musicuid_tasks import (
        ClaimedTask,
        NeteaseTaskResult,
        format_task_report,
    )

    result = NeteaseTaskResult(
        ok=True,
        sign_point=2,
        sign_message="签到成功，云贝 +2",
        claimed=(ClaimedTask(name="听音乐30分钟", point=300),),
        claimed_known=True,
        balance=38319,
    )
    text = format_task_report(result)
    assert "签到成功，云贝 +2" in text
    assert "云贝余额：38319" in text
    assert "共 +300" in text
    assert "听音乐30分钟 +300" in text

    empty = NeteaseTaskResult(ok=True, sign_point=0, sign_message="重复签到", claimed=(), claimed_known=True)
    empty_text = format_task_report(empty)
    assert "今天没有已完成待领取的任务" in empty_text
    assert "App 里手动做" in empty_text
    # 读不到余额时不能凭空编一个数字出来
    assert "云贝余额" not in empty_text

    unknown = NeteaseTaskResult(
        ok=False, sign_point=0, sign_message="未配置网易云 Cookie", claimed=(), claimed_known=False
    )
    assert "未能读取待领取列表" in format_task_report(unknown)


def test_netease_task_requires_cookie(monkeypatch: pytest.MonkeyPatch) -> None:
    from MusicUID.MusicUID import musicuid_tasks
    from MusicUID.MusicUID.musicuid_config import music_config

    # 没配 Cookie 时不该有任何账号目标，也就不会发出网络请求
    monkeypatch.setattr(music_config, "get_config", lambda name: SimpleNamespace(data=""))
    assert musicuid_tasks._account_targets() == []
    assert asyncio.run(musicuid_tasks.run_all_netease_tasks()) == []


def test_notify_target_parsing() -> None:
    from MusicUID.MusicUID import musicuid_tasks

    # 目标为空时必须直接返回，不触碰适配器（否则会误发到任意群）
    assert asyncio.run(musicuid_tasks.notify_task_result("", "x")) is False
    assert asyncio.run(musicuid_tasks.notify_task_result("   ", "x")) is False


def test_accounts_pool_roundtrip(tmp_path: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    from MusicUID.MusicUID.utils import accounts

    monkeypatch.setattr(accounts, "ACCOUNTS_PATH", tmp_path / "accounts.json")
    assert accounts.load_accounts("netease") == []

    assert accounts.save_account("netease", "主号", "MUSIC_U=abc; os=pc") is True
    assert accounts.save_account("netease", "小号", "def") is True
    assert [item.name for item in accounts.load_accounts("netease")] == ["主号", "小号"]

    # 平台之间互不干扰；酷狗按 KugooID 去重（kg_mid 是设备号，不同设备会变）
    assert accounts.save_account("kugou", "酷狗主号", "KugooID=2039242825; kg_mid=xyz") is True
    assert len(accounts.load_accounts("kugou")) == 1
    assert len(accounts.load_accounts("netease")) == 2
    assert accounts.save_account("kugou", "酷狗改名", "KugooID=2039242825; token=newer") is True
    kugou = accounts.load_accounts("kugou")
    assert len(kugou) == 1
    assert kugou[0].name == "酷狗改名"

    # 同一个 MUSIC_U 再存一次只更新备注名，不新增条目
    assert accounts.save_account("netease", "主号改名", "abc") is True
    loaded = accounts.load_accounts("netease")
    assert len(loaded) == 2
    assert {item.name for item in loaded} == {"主号改名", "小号"}
    # 落盘的 Cookie 只保留 MUSIC_U
    renamed = [item for item in loaded if item.name == "主号改名"]
    assert renamed[0].cookie == "MUSIC_U=abc; os=pc"

    # 删除按序号，但保存顺序不保证，所以只校验数量与合法性
    assert accounts.remove_account("netease", 1) in {"主号改名", "小号"}
    assert len(accounts.load_accounts("netease")) == 1
    assert accounts.remove_account("netease", 9) == ""

    # 账号池非空时轮询取号；只剩一个号时每次都取它
    assert accounts.iter_cookies("netease", limit=1)[0].startswith("MUSIC_U=")


def test_pick_cookie_falls_back_to_config(monkeypatch: pytest.MonkeyPatch) -> None:
    from MusicUID.MusicUID.utils import accounts
    from MusicUID.MusicUID.musicuid_config import music_config

    # 账号池为空时必须回退配置项，单账号用户不受影响
    monkeypatch.setattr(accounts, "load_accounts", lambda platform: [])
    monkeypatch.setattr(music_config, "get_config", lambda name: SimpleNamespace(data="fallback_u"))
    assert accounts.iter_cookies("netease", limit=1) == ["MUSIC_U=fallback_u; os=pc"]
    # 酷狗不做 MUSIC_U / os=pc 之类的改写
    assert accounts.iter_cookies("kugou", limit=1) == ["fallback_u"]


def test_pick_cookie_skips_suspended(tmp_path: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """挂起账号不参与轮换：没 VIP 的号绝不能被取流选中。"""
    from MusicUID.MusicUID.utils import accounts

    monkeypatch.setattr(accounts, "ACCOUNTS_PATH", tmp_path / "accounts.json")
    monkeypatch.setattr(accounts, "LEGACY_NETEASE_PATH", tmp_path / "legacy.json")
    assert accounts.save_account("netease", "免费号", "free_u", active=False) is True
    assert accounts.save_account("netease", "会员号", "vip_u", active=True) is True

    # 池里同时有挂起与启用的号时，只会取到启用那个
    assert accounts.iter_cookies("netease", limit=1) == ["MUSIC_U=vip_u; os=pc"]

    # 只剩挂起账号时回退配置项，而不是拿挂起号去取流
    monkeypatch.setattr(
        accounts,
        "load_accounts",
        lambda platform: [
            accounts.MusicAccount(name="免费号", cookie="MUSIC_U=free_u; os=pc", added_at="", active=False)
        ],
    )
    monkeypatch.setattr(accounts.music_config, "get_config", lambda name: SimpleNamespace(data="cfg_u"))
    assert accounts.iter_cookies("netease", limit=1) == ["MUSIC_U=cfg_u; os=pc"]


def test_activate_account_revives(tmp_path: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """复查到续费后能把挂起账号重新启用。"""
    from MusicUID.MusicUID.utils import accounts

    monkeypatch.setattr(accounts, "ACCOUNTS_PATH", tmp_path / "accounts.json")
    monkeypatch.setattr(accounts, "LEGACY_NETEASE_PATH", tmp_path / "legacy.json")
    accounts.save_account("netease", "免费号", "free_u", active=False)
    key = accounts.account_key("netease", "MUSIC_U=free_u; os=pc")

    assert accounts.activate_account("netease", key) is True
    assert accounts.load_accounts("netease")[0].active is True
    # 已启用的账号不再重复处理
    assert accounts.activate_account("netease", key) is False


def test_failure_suspends_account(tmp_path: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """连续取流失败到阈值就自动挂起，成功一次则清零。"""
    from MusicUID.MusicUID.utils import accounts

    monkeypatch.setattr(accounts, "ACCOUNTS_PATH", tmp_path / "accounts.json")
    monkeypatch.setattr(accounts, "LEGACY_NETEASE_PATH", tmp_path / "legacy.json")
    accounts.save_account("netease", "坏号", "bad_u")
    cookie = "MUSIC_U=bad_u; os=pc"

    assert accounts.record_failure("netease", cookie) is False  # 第 1 次
    assert accounts.record_failure("netease", cookie) is False  # 第 2 次
    assert accounts.record_failure("netease", cookie) is True  # 第 3 次 → 挂起
    item = accounts.load_accounts("netease")[0]
    assert item.active is False
    assert item.fail_count == 0  # 挂起时计数归零，复活后要重新数满一轮

    # 挂起后不再参与取流，回退到配置项
    monkeypatch.setattr(accounts.music_config, "get_config", lambda name: SimpleNamespace(data="cfg_u"))
    assert accounts.iter_cookies("netease", limit=1) == ["MUSIC_U=cfg_u; os=pc"]

    # 复活后成功一次就能把计数清零
    key = accounts.account_key("netease", cookie)
    assert accounts.activate_account("netease", key) is True
    accounts.record_failure("netease", cookie)
    accounts.reset_failure("netease", cookie)
    assert accounts.load_accounts("netease")[0].fail_count == 0


def test_vip_check_reports_no_conclusion(monkeypatch: pytest.MonkeyPatch) -> None:
    """VIP 校验失败必须能与「确认无 VIP」区分，否则网络抖动会误挂账号。"""
    from MusicUID.MusicUID.utils import vip
    from MusicUID.MusicUID.utils.http import MusicRequestError

    async def boom(*args: object, **kwargs: object) -> object:
        raise MusicRequestError("模拟网络异常")

    monkeypatch.setattr(vip, "post_json", boom)
    assert asyncio.run(vip.check_netease_vip("MUSIC_U=x")) == (False, "", False)

    # 没有凭据时同样只是「没结论」，不能被当成无 VIP
    assert asyncio.run(vip.check_netease_vip("")) == (False, "", False)


def test_qq_account_key_accepts_web_cookie(tmp_path: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """QQ 入池的是网页 Cookie，去重键必须认 uin —— 否则写入端会静默全部失败。"""
    from MusicUID.MusicUID.utils import accounts

    monkeypatch.setattr(accounts, "ACCOUNTS_PATH", tmp_path / "accounts.json")
    monkeypatch.setattr(accounts, "LEGACY_NETEASE_PATH", tmp_path / "legacy.json")
    assert accounts.save_account("qq", "主号", "uin=123456; qm_keyst=abc") is True
    loaded = accounts.load_accounts("qq")
    assert len(loaded) == 1
    assert accounts.account_key("qq", loaded[0].cookie) == "123456"

    # 同一个 uin 再存一次只更新备注名，不新增条目
    assert accounts.save_account("qq", "改名", "uin=123456; qm_keyst=newer") is True
    renamed = accounts.load_accounts("qq")
    assert len(renamed) == 1
    assert renamed[0].name == "改名"


def test_kugou_gateway_parses_scanned_cookie_format() -> None:
    """酷狗扫码写出的字段名必须能被网关取流解析（t= / KugooID=）。"""
    import re

    # 与 utils/login/kugou.py 扫码成功时写出的形态保持一致
    scanned = "t=TOKEN123; KugooID=2039242825"
    assert re.search(r"(?:^|;\s*)t=([^;]*)", scanned)
    assert re.search(r"(?:^|;\s*)KugooID=([^;]*)", scanned)
    # 旧写法（token= / userid=）解析不出来，所以那个形态是被修掉的 bug
    broken = "token=TOKEN123; userid=2039242825"
    assert re.search(r"(?:^|;\s*)t=([^;]*)", broken) is None


def test_qq_missing_fields_rejects_p_uin() -> None:
    """字段校验必须按 ; 分段，否则 `p_uin=` 会被当成 `uin=` 蒙混过关。"""
    from MusicUID.MusicUID.musicuid_login import _cookie_missing_fields

    assert _cookie_missing_fields("qq", "uin=123456; qm_keyst=abc") == ""
    assert _cookie_missing_fields("qq", "p_uin=123456; qm_keyst=abc") != ""
    assert _cookie_missing_fields("qq", "uin=; qm_keyst=abc") != ""
    assert _cookie_missing_fields("qq", "uin=123456") != ""


def test_text_card_template_renders_content() -> None:
    """render_card 只注入 `data`；模板用裸变量会渲染成空卡片（曾让账号池/签到图全空白）。"""
    from MusicUID.MusicUID.utils.render import _env

    tpl = _env.get_template("text.html")
    html = tpl.render(
        data={
            "title": "标题甲",
            "sections": [{"heading": "小标题乙", "lines": ["正文丙"]}],
        }
    )
    assert "标题甲" in html
    assert "小标题乙" in html
    assert "正文丙" in html


def test_split_sections_accepts_inline_headings() -> None:
    """【标题】允许带前缀与后续说明；旧判据要求整行恰好是【标题】，导致分段永不生效。"""
    from MusicUID.MusicUID.musicuid_card import split_sections

    # 独占一行
    plain = split_sections("【标题甲】\n正文一")
    assert len(plain) == 1
    assert plain[0].heading == "标题甲"
    assert "正文一" in plain[0].lines

    # 带 emoji 前缀与后续说明（账号池 / 签到回执的真实形态）
    inline = split_sections("🎵【网易云音乐】共 2 个，其中 1 个已启用：\n  1. 主号\n\n【小号】签到与云贝\n❌ 失败")
    assert [s.heading for s in inline] == ["网易云音乐", "小号"]
    assert any("共 2 个" in line for line in inline[0].lines)
    assert any("失败" in line for line in inline[1].lines)

    # 没有小标题时整段作为一段
    flat = split_sections("第一行\n第二行")
    assert len(flat) == 1
    assert flat[0].heading == ""
    assert flat[0].lines == ("第一行", "第二行")


def _minimal_flac_bytes() -> bytes:
    """构造一个能被 mutagen 识别的最小 FLAC 文件。"""
    stream_info = (4096).to_bytes(2, "big") * 2 + b"\x00\x00\x00" * 2
    packed = (44100 << 44) | (1 << 41) | (15 << 36)
    stream_info += packed.to_bytes(8, "big") + b"\x00" * 16
    return b"fLaC" + b"\x80\x00\x00\x22" + stream_info


def test_sniff_audio_suffix_detects_container() -> None:
    """文件头兜底只返回确定的后缀，未知内容不能伪装成 MP3。"""
    from MusicUID.MusicUID.utils.delivery import sniff_audio_suffix

    assert sniff_audio_suffix(b"fLaC" + b"\x00" * 8) == ".flac"
    assert sniff_audio_suffix(b"\x00\x00\x00\x20ftypM4A " + b"\x00" * 4) == ".m4a"
    assert sniff_audio_suffix(b"OggS" + b"\x00" * 8) == ".ogg"
    assert sniff_audio_suffix(b"RIFF" + b"\x00" * 4 + b"WAVE") == ".wav"
    assert sniff_audio_suffix(b"FORM" + b"\x00" * 4 + b"AIFF") == ".aiff"
    assert sniff_audio_suffix(b"ID3" + b"\x00" * 9) == ".mp3"
    assert sniff_audio_suffix(b"\xff\xfb\x90\x00") == ".mp3"
    assert sniff_audio_suffix(b"\xff\xf1\x50\x40") == ".aac"
    assert sniff_audio_suffix(b"") == ""
    assert sniff_audio_suffix(b"<html>not audio</html>") == ""


def test_detect_audio_suffix_uses_file_content(tmp_path: pytest.TempPathFactory) -> None:
    """中性临时文件应由 mutagen 按实际内容识别成 .flac。"""
    from MusicUID.MusicUID.utils.delivery import detect_audio_suffix

    audio = tmp_path / "download.part"
    audio.write_bytes(_minimal_flac_bytes())
    assert detect_audio_suffix(audio) == ".flac"

    aac = tmp_path / "aac.part"
    aac.write_bytes(b"\xff\xf1\x50\x40" + b"\x00" * 64)
    assert detect_audio_suffix(aac) == ".aac"

    unknown = tmp_path / "unknown.part"
    unknown.write_bytes(b"<html>not audio</html>")
    assert detect_audio_suffix(unknown) == ""


def test_container_for_lossless_is_flac() -> None:
    """选无损必须让服务端下发 flac；encodeType=mp3 会把无损强制转成 mp3。"""
    from MusicUID.MusicUID.utils.provider.netease import _container_for

    assert _container_for("lossless") == "flac"
    assert _container_for("hires") == "flac"
    assert _container_for("exhigh") == "mp3"
    assert _container_for("standard") == "mp3"


def test_write_song_meta_uses_mutagen_for_flac(
    tmp_path: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FLAC 套 .mp3 临时名时由 mutagen 按内容识别并写标签，不调用 ffmpeg。"""
    from mutagen import File as MutagenFile

    from MusicUID.MusicUID.utils import delivery
    from MusicUID.MusicUID.utils.provider import SongInfo

    async def boom(*args: object, **kwargs: object) -> object:
        raise AssertionError("写标签不应调用外部进程")

    monkeypatch.setattr(delivery.asyncio, "create_subprocess_exec", boom)
    audio = tmp_path / "download.mp3"
    audio.write_bytes(_minimal_flac_bytes())
    song = SongInfo(platform="netease", song_id="1", name="晴天", singers="周杰伦", album="叶惠美")

    assert asyncio.run(delivery.write_song_meta(audio, song)) is True
    tagged = MutagenFile(audio, easy=True)
    assert tagged is not None
    assert tagged["title"] == ["晴天"]
    assert tagged["artist"] == ["周杰伦"]
    assert tagged["albumartist"] == ["周杰伦"]
    assert tagged["album"] == ["叶惠美"]
    assert audio.read_bytes().startswith(b"fLaC")


def test_ffmpeg_exe_prefers_bundled_and_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """优先用 imageio-ffmpeg 自带二进制；它缺失时必须回退系统 ffmpeg 而不是崩。"""
    from MusicUID.MusicUID.utils import delivery

    monkeypatch.setattr(delivery, "_ffmpeg_cmd", None)
    bundled = delivery._ffmpeg_exe()
    assert bundled
    assert "imageio_ffmpeg" in bundled or bundled == "ffmpeg"

    # 模拟未安装 imageio-ffmpeg（sys.modules 置 None 会让 import 直接抛 ImportError）
    monkeypatch.setattr(delivery, "_ffmpeg_cmd", None)
    monkeypatch.setitem(sys.modules, "imageio_ffmpeg", None)
    assert delivery._ffmpeg_exe() == "ffmpeg"


def test_deliver_audio_renames_before_metadata_and_send(
    tmp_path: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """下载先写 .part，识别后改名，再写标签和发送。"""
    from MusicUID.MusicUID.utils import delivery
    from MusicUID.MusicUID.utils.provider import SongInfo

    payload = b"fLaC" + b"\x00" * (delivery.MIN_AUDIO_BYTES + 64)
    metadata_paths: list[Path] = []

    async def fake_download(url: str, path: Path, timeout: float, max_bytes: int) -> int:
        path.write_bytes(payload)
        return len(payload)

    async def fake_meta(path: Path, song: SongInfo) -> bool:
        metadata_paths.append(path)
        return True

    monkeypatch.setattr(delivery, "TEMP_PATH", tmp_path)
    monkeypatch.setattr(delivery, "download_to_file", fake_download)
    monkeypatch.setattr(delivery, "detect_audio_suffix", lambda path: ".flac")
    monkeypatch.setattr(delivery, "write_song_meta", fake_meta)
    monkeypatch.setattr(delivery, "_schedule_cleanup", lambda path, keep_sec: None)

    class FakeBot:
        bot_id = "onebot"

        def __init__(self) -> None:
            self.messages: list[object] = []

        async def send(self, message: object) -> None:
            self.messages.append(message)

    bot = FakeBot()
    song = SongInfo(platform="netease", song_id="1", name="晴天", singers="周杰伦", album="叶惠美")
    reason = asyncio.run(
        delivery.deliver_audio(
            bot,
            song,
            "https://example.com/audio",
            header="header",
            send_voice=False,
            send_file=True,
            local_ref=False,
            timeout=5,
            keep_sec=10,
            voice_max_mb=10,
            voice_bitrate=128,
            write_meta=True,
        )
    )

    assert reason == ""
    assert len(metadata_paths) == 1
    assert metadata_paths[0].suffix == ".flac"
    assert metadata_paths[0].exists()
    assert not list(tmp_path.glob("*.part"))
    assert bot.messages


def test_deliver_audio_skips_download_when_voice_and_file_are_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only the card switch on should not trigger an audio download."""
    from MusicUID.MusicUID.utils import delivery

    async def boom(*args: object, **kwargs: object) -> int:
        raise AssertionError("voice/file off should skip download")

    monkeypatch.setattr(delivery, "download_to_file", boom)

    class FakeBot:
        bot_id = "onebot"

        async def send(self, message: object) -> None:
            raise AssertionError("nothing to send")

    song = SongInfo(platform="qq", song_id="MID", name="晴天", singers="周杰伦")
    reason = asyncio.run(
        delivery.deliver_audio(
            FakeBot(),
            song,
            "https://example.com/audio",
            header="header",
            send_voice=False,
            send_file=False,
            local_ref=False,
            timeout=5,
            keep_sec=10,
            voice_max_mb=10,
            voice_bitrate=128,
            write_meta=False,
        )
    )
    assert reason == ""


def test_download_to_file_rejects_declared_oversize(
    tmp_path: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Content-Length 超限时在读取响应体前就拒绝，避免为超大文件建流。"""
    from MusicUID.MusicUID.utils import http

    class FakeHeaders(dict[str, str]):
        pass

    class FakeResponse:
        is_redirect = False
        headers = FakeHeaders({"content-length": str(10 * 1024 * 1024), "content-type": "audio/mpeg"})

        def raise_for_status(self) -> None:
            return None

        async def aiter_bytes(self, size: int) -> object:
            yield b"x"

    class FakeStream:
        async def __aenter__(self) -> FakeResponse:
            return FakeResponse()

        async def __aexit__(self, *args: object) -> bool:
            return False

    class FakeClient:
        def stream(self, *args: object, **kwargs: object) -> FakeStream:
            return FakeStream()

    async def fake_private(url: str) -> bool:
        return False

    monkeypatch.setattr(http, "get_client", lambda: FakeClient())
    monkeypatch.setattr(http, "points_to_private_host", fake_private)

    target = tmp_path / "audio.part"
    with pytest.raises(http.MusicRequestError, match="体积上限"):
        asyncio.run(http.download_to_file("https://example.com/a.mp3", target, 5, 1024 * 1024))


def test_music_card_is_off_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    from MusicUID.MusicUID.utils import music_card
    from MusicUID.MusicUID.musicuid_config import CONFIG_DEFAULT

    assert CONFIG_DEFAULT["send_music_card"].data is False
    assert CONFIG_DEFAULT["music_card_sign_url"].data == "https://itapi.top/api/QQMusicJSONArk"
    assert CONFIG_DEFAULT["music_card_params"].data == ""
    assert CONFIG_DEFAULT["music_card_formats"].data == ["qq", "163", "kugou"]

    async def boom(*args: object, **kwargs: object) -> object:
        raise AssertionError("disabled card should not call OneBotUID")

    monkeypatch.setattr(music_card, "_load_call_bot_api", lambda: boom)
    bot = SimpleNamespace(ev=Event(user_id="1", user_type="direct"), bot_self_id="10001")
    song = SongInfo(platform="qq", song_id="MID", name="晴天", singers="周杰伦")
    assert asyncio.run(music_card.send_music_card(bot, song, "https://example.com/a.mp3")) is False


def test_music_card_missing_onebotuid_is_silent(monkeypatch: pytest.MonkeyPatch) -> None:
    from MusicUID.MusicUID.utils import music_card

    config_values: dict[str, object] = {
        "send_music_card": True,
        "music_card_sign_url": "https://itapi.top/api/QQMusicJSONArk",
        "music_card_params": "",
        "music_card_formats": ["qq", "163", "kugou"],
    }
    monkeypatch.setattr(
        music_card.music_config,
        "get_config",
        lambda name: SimpleNamespace(data=config_values[name]),
    )
    monkeypatch.setattr(music_card, "_load_call_bot_api", lambda: None)
    bot = SimpleNamespace(ev=Event(user_id="1", user_type="direct"), bot_self_id="10001")
    song = SongInfo(platform="qq", song_id="MID", name="晴天", singers="周杰伦")
    assert asyncio.run(music_card.send_music_card(bot, song, "https://example.com/a.mp3")) is False


@pytest.mark.parametrize(
    ("user_type", "target_id", "action", "id_key"),
    [
        ("group", 7777, "send_group_msg", "group_id"),
        ("direct", 10001, "send_private_msg", "user_id"),
    ],
)
def test_music_card_calls_onebot_api(
    monkeypatch: pytest.MonkeyPatch,
    user_type: str,
    target_id: int,
    action: str,
    id_key: str,
) -> None:
    from MusicUID.MusicUID.utils import music_card

    card_json = (
        '{"app":"com.tencent.music.lua","view":"music","config":{"token":"t"},'
        '"meta":{"music":{"musicUrl":"https://example.com/a.mp3","jumpUrl":"https://y.qq.com/n/ryqq/songDetail/MID"}}}'
    )
    calls: list[tuple[str, dict[str, object], str]] = []

    async def fake_sign(sign_url: str, info: object, custom_params: object = None) -> str:
        assert sign_url == "https://itapi.top/api/QQMusicJSONArk"
        return card_json

    async def fake_call(action_name: str, params: dict[str, object], self_id: str) -> object:
        calls.append((action_name, params, self_id))
        return {"message_id": "1"}

    config_values: dict[str, object] = {
        "send_music_card": True,
        "music_card_sign_url": "https://itapi.top/api/QQMusicJSONArk",
        "music_card_params": "",
        "music_card_formats": ["qq", "163", "kugou"],
    }
    monkeypatch.setattr(
        music_card.music_config,
        "get_config",
        lambda name: SimpleNamespace(data=config_values[name]),
    )
    monkeypatch.setattr(music_card, "sign_music_card", fake_sign)
    monkeypatch.setattr(music_card, "_load_call_bot_api", lambda: fake_call)
    ev = (
        Event(user_id="10001", user_type="group", group_id=str(target_id))
        if user_type == "group"
        else Event(user_id=str(target_id), user_type="direct")
    )
    bot = SimpleNamespace(ev=ev, bot_self_id="2074093811")
    song = SongInfo(platform="qq", song_id="MID", name="晴天", singers="周杰伦")

    assert asyncio.run(music_card.send_music_card(bot, song, "https://example.com/a.mp3")) is True
    assert calls == [
        (
            action,
            {
                id_key: target_id,
                "message": [{"type": "json", "data": {"data": card_json}}],
            },
            "2074093811",
        )
    ]


def test_music_card_sign_failure_is_silent(monkeypatch: pytest.MonkeyPatch) -> None:
    from MusicUID.MusicUID.utils import music_card
    from MusicUID.MusicUID.utils.http import MusicRequestError

    async def boom(*args: object, **kwargs: object) -> str:
        raise MusicRequestError("签名服务不可用")

    config_values: dict[str, object] = {
        "send_music_card": True,
        "music_card_sign_url": "https://itapi.top/api/QQMusicJSONArk",
        "music_card_params": "",
        "music_card_formats": ["qq", "163", "kugou"],
    }
    monkeypatch.setattr(
        music_card.music_config,
        "get_config",
        lambda name: SimpleNamespace(data=config_values[name]),
    )
    monkeypatch.setattr(music_card, "sign_music_card", boom)
    monkeypatch.setattr(music_card, "_load_call_bot_api", lambda: boom)
    bot = SimpleNamespace(ev=Event(user_id="1", user_type="direct"), bot_self_id="10001")
    song = SongInfo(platform="qq", song_id="MID", name="晴天", singers="周杰伦")
    assert asyncio.run(music_card.send_music_card(bot, song, "https://example.com/a.mp3")) is False


def test_music_card_send_failure_is_silent(monkeypatch: pytest.MonkeyPatch) -> None:
    from MusicUID.MusicUID.utils import music_card

    card_json = (
        '{"app":"com.tencent.music.lua","view":"music","config":{"token":"t"},'
        '"meta":{"music":{"musicUrl":"https://example.com/a.mp3","jumpUrl":"https://y.qq.com/n/ryqq/songDetail/MID"}}}'
    )

    async def fake_sign(sign_url: str, info: object, custom_params: object = None) -> str:
        return card_json

    async def boom(*args: object, **kwargs: object) -> object:
        raise RuntimeError("协议端拒绝")

    config_values: dict[str, object] = {
        "send_music_card": True,
        "music_card_sign_url": "https://itapi.top/api/QQMusicJSONArk",
        "music_card_params": "",
        "music_card_formats": ["qq", "163", "kugou"],
    }
    monkeypatch.setattr(
        music_card.music_config,
        "get_config",
        lambda name: SimpleNamespace(data=config_values[name]),
    )
    monkeypatch.setattr(music_card, "sign_music_card", fake_sign)
    monkeypatch.setattr(music_card, "_load_call_bot_api", lambda: boom)
    bot = SimpleNamespace(ev=Event(user_id="1", user_type="direct"), bot_self_id="10001")
    song = SongInfo(platform="qq", song_id="MID", name="晴天", singers="周杰伦")
    assert asyncio.run(music_card.send_music_card(bot, song, "https://example.com/a.mp3")) is False


def test_music_card_uses_signed_message_verbatim() -> None:
    from MusicUID.MusicUID.utils import music_card

    info = music_card.MusicCardInfo(
        audio_url="https://example.com/a.mp3",
        source_url="https://y.qq.com/n/ryqq/songDetail/MID",
        title="晴天",
        artist="周杰伦",
    )
    raw = (
        '{"app":"com.tencent.music.lua","view":"music","config":{"token":"t"},'
        '"meta":{"music":{"musicUrl":"https://example.com/a.mp3","jumpUrl":"https://y.qq.com/n/ryqq/songDetail/MID"}}}'
    )
    assert music_card._signed_message({"code": 1, "message": raw}) == raw
    assert music_card._validate_card(raw, info) is True
    assert music_card._signed_message({"code": -1, "message": raw}) == ""
    assert music_card._signed_message({"code": 1, "data": raw}) == ""
    assert music_card._signed_message({"code": 200, "data": json.loads(raw)}).startswith(
        '{"app":"com.tencent.music.lua"'
    )


def test_music_card_parse_custom_params() -> None:
    from MusicUID.MusicUID.utils.music_card import parse_custom_params

    assert parse_custom_params("") == {}
    assert parse_custom_params("key:abc") == {"key": "abc"}
    assert parse_custom_params("key:abc\ntoken:x:y") == {"key": "abc", "token": "x:y"}
    assert parse_custom_params("key:abc,token:xyz") == {"key": "abc", "token": "xyz"}
    assert parse_custom_params("bad,key:") == {"key": ""}
    assert parse_custom_params(None) == {}


def test_music_card_platform_format_order() -> None:
    from MusicUID.MusicUID.utils.music_card import platform_format

    assert platform_format("netease", ["qq", "163", "kugou"]) == "163"
    assert platform_format("qq", ["qq", "163", "kugou"]) == "qq"
    assert platform_format("kugou", ["qq", "163", "kugou"]) == "kugou"
    assert platform_format("netease", ["a", "b", "c"]) == "b"
    assert platform_format("netease", []) == "163"
    assert platform_format("netease", ["x"]) == "163"
    assert platform_format("unknown", ["qq", "163", "kugou"]) == ""


def test_music_card_sign_request_uses_audio_url(monkeypatch: pytest.MonkeyPatch) -> None:
    from MusicUID.MusicUID.utils import music_card

    captured: dict[str, object] = {}
    card_json = (
        '{"app":"com.tencent.music.lua","view":"music","config":{"token":"t"},'
        '"meta":{"music":{"musicUrl":"https://cdn.example/a.mp3","jumpUrl":"https://y.qq.com/n/ryqq/songDetail/MID"}}}'
    )

    async def fake_get_json(url: str, params: dict[str, str | int] | None = None) -> object:
        captured["url"] = url
        captured["params"] = params
        return {"code": 1, "message": card_json}

    monkeypatch.setattr(music_card, "get_json", fake_get_json)
    song = SongInfo(platform="qq", song_id="MID", name="晴天", singers="周杰伦")
    info = music_card.build_card_info(song, "https://cdn.example/a.mp3")
    card = asyncio.run(music_card.sign_music_card("https://sign.example/api", info))
    assert card == card_json
    assert captured == {
        "url": "https://sign.example/api",
        "params": {
            "url": "https://cdn.example/a.mp3",
            "jump": "https://y.qq.com/n/ryqq/songDetail/MID",
            "song": "晴天",
            "singer": "周杰伦",
            "format": "qq",
        },
    }


def test_music_card_custom_params_are_appended_without_override(monkeypatch: pytest.MonkeyPatch) -> None:
    from MusicUID.MusicUID.utils import music_card

    captured: dict[str, object] = {}
    card_json = (
        '{"app":"com.tencent.music.lua","view":"music","config":{"token":"t"},'
        '"meta":{"music":{"musicUrl":"https://cdn.example/a.mp3","jumpUrl":"https://y.qq.com/n/ryqq/songDetail/MID"}}}'
    )

    async def fake_get_json(url: str, params: dict[str, str | int] | None = None) -> object:
        captured["params"] = params
        return {"code": 200, "data": json.loads(card_json)}

    monkeypatch.setattr(music_card, "get_json", fake_get_json)
    song = SongInfo(platform="qq", song_id="MID", name="晴天", singers="周杰伦")
    info = music_card.build_card_info(song, "https://cdn.example/a.mp3")
    card = asyncio.run(
        music_card.sign_music_card(
            "https://sign.example/api",
            info,
            {"key": "secret", "format": "hijack", "song": "hijack"},
        )
    )
    assert card == card_json
    params = captured["params"]
    assert isinstance(params, dict)
    assert params["key"] == "secret"
    assert params["format"] == "qq"
    assert params["song"] == "晴天"


def test_music_card_retries_with_direct_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """共享客户端被签名服务断开时，应换独立连接重试一次。"""
    from MusicUID.MusicUID.utils import music_card

    card_json = (
        '{"app":"com.tencent.music.lua","view":"music","config":{"token":"t"},'
        '"meta":{"music":{"musicUrl":"https://cdn.example/a.mp3","jumpUrl":"https://y.qq.com/n/ryqq/songDetail/MID"}}}'
    )
    calls: list[str] = []

    async def broken_shared(url: str, params: dict[str, str | int] | None = None) -> object:
        calls.append("shared")
        raise RuntimeError("SSL EOF")

    async def direct(url: str, params: dict[str, str | int]) -> object:
        calls.append("direct")
        return {"code": 200, "data": json.loads(card_json)}

    monkeypatch.setattr(music_card, "get_json", broken_shared)
    monkeypatch.setattr(music_card, "_get_json_direct", direct)
    song = SongInfo(platform="qq", song_id="MID", name="晴天", singers="周杰伦")
    info = music_card.build_card_info(song, "https://cdn.example/a.mp3")
    assert asyncio.run(music_card.sign_music_card("https://sign.example/api", info)) == card_json
    assert calls == ["shared", "direct"]


@pytest.mark.parametrize(
    ("platform", "source_url", "card_format"),
    [
        ("qq", "https://y.qq.com/n/ryqq/songDetail/MID", "qq"),
        ("netease", "https://music.163.com/song?id=MID", "163"),
        ("kugou", "https://www.kugou.com/song/#hash=MID", "kugou"),
    ],
)
def test_music_card_passes_platform_format(
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
    source_url: str,
    card_format: str,
) -> None:
    """签名服务按平台区分卡片样式：qq / 163 / kugou。"""
    from MusicUID.MusicUID.utils import music_card

    captured: dict[str, object] = {}
    card_json = (
        '{"app":"com.tencent.music.lua","view":"music","config":{"token":"t"},'
        f'"meta":{{"music":{{"musicUrl":"https://cdn.example/a.mp3","jumpUrl":"{source_url}"}}}}}}'
    )

    async def fake_get_json(url: str, params: dict[str, str | int] | None = None) -> object:
        captured["params"] = params
        return {"code": 1, "message": card_json}

    monkeypatch.setattr(music_card, "get_json", fake_get_json)
    song = SongInfo(platform=platform, song_id="MID", name="晴天", singers="周杰伦")
    info = music_card.build_card_info(song, "https://cdn.example/a.mp3")
    assert info.format == card_format
    assert asyncio.run(music_card.sign_music_card("https://sign.example/api", info)) == card_json
    params = captured["params"]
    assert isinstance(params, dict)
    assert params["url"] == "https://cdn.example/a.mp3"
    assert params["jump"] == source_url
    assert params["format"] == card_format


def test_music_card_independent_from_bot_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """Card availability comes from OneBotUID import, not bot_id."""
    from MusicUID.MusicUID.utils import music_card

    called: list[str] = []

    async def fake_sign(sign_url: str, info: object, custom_params: object = None) -> str:
        return (
            '{"app":"com.tencent.music.lua","view":"music","config":{"token":"t"},'
            '"meta":{"music":{"musicUrl":"https://example.com/a.mp3",'
            '"jumpUrl":"https://y.qq.com/n/ryqq/songDetail/MID"}}}'
        )

    async def fake_call(action: str, params: dict[str, object], self_id: str) -> object:
        called.append(action)
        return {"message_id": "1"}

    config_values: dict[str, object] = {
        "send_music_card": True,
        "music_card_sign_url": "https://itapi.top/api/QQMusicJSONArk",
        "music_card_params": "",
        "music_card_formats": ["qq", "163", "kugou"],
    }
    monkeypatch.setattr(
        music_card.music_config,
        "get_config",
        lambda name: SimpleNamespace(data=config_values[name]),
    )
    monkeypatch.setattr(music_card, "sign_music_card", fake_sign)
    monkeypatch.setattr(music_card, "_load_call_bot_api", lambda: fake_call)
    bot = SimpleNamespace(
        bot_id="AstrBot",
        real_bot_id="AstrBot",
        ev=Event(user_id="1", user_type="direct"),
        bot_self_id="10001",
    )
    song = SongInfo(platform="qq", song_id="MID", name="晴天", singers="周杰伦")
    assert asyncio.run(music_card.send_music_card(bot, song, "https://example.com/a.mp3")) is True
    assert called == ["send_private_msg"]


def test_play_song_card_only_sends_card_without_audio(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only the card switch on should not download audio or report a send failure."""
    from MusicUID.MusicUID import musicuid_play
    from MusicUID.MusicUID.utils import delivery
    from MusicUID.MusicUID.musicuid_play import play_song

    sent: list[object] = []
    cards: list[SongInfo] = []

    async def no_download(*args: object, **kwargs: object) -> int:
        raise AssertionError("card-only mode should not download audio")

    async def fake_card(bot: object, song: SongInfo, audio_url: str) -> bool:
        cards.append(song)
        assert audio_url == "https://example.com/audio"
        return True

    class FakeProvider:
        display_name = "QQ音乐"
        supports_play = True

        async def play_url(self, song: SongInfo) -> str:
            return "https://example.com/audio"

    class FakeBot:
        bot_id = "onebot"

        async def send(self, message: object) -> None:
            sent.append(message)

    monkeypatch.setattr(delivery, "download_to_file", no_download)
    monkeypatch.setattr(musicuid_play, "send_music_card", fake_card)
    monkeypatch.setattr(
        musicuid_play,
        "music_config",
        SimpleNamespace(
            get_config=lambda name: SimpleNamespace(
                data={
                    "download_hint": False,
                    "send_voice": False,
                    "send_file": False,
                    "send_music_card": True,
                    "local_file_ref": False,
                    "download_timeout": 5,
                    "keep_temp_sec": 10,
                    "voice_max_mb": 10,
                    "voice_bitrate": 128,
                    "write_meta": False,
                }[name]
            )
        ),
    )
    monkeypatch.setattr(musicuid_play, "get_provider", lambda platform: FakeProvider())
    song = SongInfo(platform="qq", song_id="MID", name="晴天", singers="周杰伦")
    asyncio.run(play_song(FakeBot(), song))
    assert cards == [song]
    assert sent == []


def test_play_song_card_failure_does_not_block_audio(monkeypatch: pytest.MonkeyPatch) -> None:
    """Card failure must not suppress voice/file delivery."""
    from MusicUID.MusicUID import musicuid_play
    from MusicUID.MusicUID.musicuid_play import play_song

    delivered: list[SongInfo] = []

    async def fake_card(bot: object, song: SongInfo, audio_url: str) -> bool:
        assert audio_url == "https://example.com/audio"
        raise RuntimeError("签名服务异常")

    async def fake_deliver(bot: object, song: SongInfo, audio_url: str, **kwargs: object) -> str:
        delivered.append(song)
        return ""

    class FakeProvider:
        display_name = "QQ音乐"
        supports_play = True

        async def play_url(self, song: SongInfo) -> str:
            return "https://example.com/audio"

    class FakeBot:
        bot_id = "onebot"

        async def send(self, message: object) -> None:
            return None

    monkeypatch.setattr(musicuid_play, "send_music_card", fake_card)
    monkeypatch.setattr(musicuid_play, "deliver_audio", fake_deliver)
    monkeypatch.setattr(
        musicuid_play,
        "music_config",
        SimpleNamespace(
            get_config=lambda name: SimpleNamespace(
                data={
                    "download_hint": False,
                    "send_voice": True,
                    "send_file": False,
                    "send_music_card": True,
                    "local_file_ref": False,
                    "download_timeout": 5,
                    "keep_temp_sec": 10,
                    "voice_max_mb": 10,
                    "voice_bitrate": 128,
                    "write_meta": False,
                }[name]
            )
        ),
    )
    monkeypatch.setattr(musicuid_play, "get_provider", lambda platform: FakeProvider())
    song = SongInfo(platform="qq", song_id="MID", name="晴天", singers="周杰伦")
    asyncio.run(play_song(FakeBot(), song))
    assert delivered == [song]


def test_play_song_reports_when_all_switches_are_off(monkeypatch: pytest.MonkeyPatch) -> None:
    from MusicUID.MusicUID import musicuid_play

    sent: list[object] = []

    class FakeBot:
        async def send(self, message: object) -> None:
            sent.append(message)

    monkeypatch.setattr(
        musicuid_play,
        "music_config",
        SimpleNamespace(
            get_config=lambda name: SimpleNamespace(
                data={
                    "send_voice": False,
                    "send_file": False,
                    "send_music_card": False,
                }[name]
            )
        ),
    )
    song = SongInfo(platform="qq", song_id="MID", name="晴天", singers="周杰伦")
    asyncio.run(musicuid_play.play_song(FakeBot(), song))
    assert sent == ["语音、文件、卡片发送均已关闭，请在配置里至少开启一项才能收到歌曲"]


def test_auto_install_render_defaults_to_off() -> None:
    """对外发布默认不自动装依赖，避免启动时执行 pip install。"""
    from MusicUID.MusicUID.musicuid_config import CONFIG_DEFAULT

    assert CONFIG_DEFAULT["auto_install_render"].data is False


def test_play_song_cancels_card_task_when_audio_delivery_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """音频链路抛异常时卡片任务必须被取消，不能留成孤儿协程。"""
    from MusicUID.MusicUID import musicuid_play
    from MusicUID.MusicUID.musicuid_play import play_song

    cancelled: list[bool] = []

    async def slow_card(bot: object, song: SongInfo, audio_url: str) -> bool:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise
        return True

    async def boom_deliver(bot: object, song: SongInfo, audio_url: str, **kwargs: object) -> str:
        raise RuntimeError("音频链路异常")

    class FakeProvider:
        display_name = "QQ音乐"
        supports_play = True

        async def play_url(self, song: SongInfo) -> str:
            return "https://example.com/audio"

    class FakeBot:
        bot_id = "onebot"

        async def send(self, message: object) -> None:
            return None

    monkeypatch.setattr(musicuid_play, "_send_card_quietly", slow_card)
    monkeypatch.setattr(musicuid_play, "deliver_audio", boom_deliver)
    monkeypatch.setattr(musicuid_play, "get_provider", lambda platform: FakeProvider())
    monkeypatch.setattr(
        musicuid_play,
        "music_config",
        SimpleNamespace(
            get_config=lambda name: SimpleNamespace(
                data={
                    "download_hint": False,
                    "send_voice": True,
                    "send_file": False,
                    "send_music_card": True,
                    "local_file_ref": False,
                    "download_timeout": 5,
                    "keep_temp_sec": 10,
                    "voice_max_mb": 10,
                    "voice_bitrate": 128,
                    "write_meta": False,
                }[name]
            )
        ),
    )
    song = SongInfo(platform="qq", song_id="MID", name="晴天", singers="周杰伦")

    async def runner() -> None:
        with pytest.raises(RuntimeError, match="音频链路异常"):
            await play_song(FakeBot(), song)

    asyncio.run(runner())
    assert cancelled == [True]


def test_netease_transport_error_is_not_account_failure(
    tmp_path: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """所有档位都传输失败时不能记账号失败，否则网络抖动会把好号挂起。"""
    from MusicUID.MusicUID.utils import accounts
    from MusicUID.MusicUID.utils.http import MusicRequestError
    from MusicUID.MusicUID.utils.provider import netease as nt
    from MusicUID.MusicUID.utils.provider.base import SongInfo

    monkeypatch.setattr(accounts, "ACCOUNTS_PATH", tmp_path / "accounts.json")
    monkeypatch.setattr(accounts, "LEGACY_NETEASE_PATH", tmp_path / "legacy.json")
    assert accounts.save_account("netease", "好号", "good_u") is True

    async def boom(*args: object, **kwargs: object) -> object:
        raise MusicRequestError("模拟超时")

    monkeypatch.setattr(nt, "post_json", boom)
    song = SongInfo(platform="netease", song_id="1", name="n", singers="s")
    assert asyncio.run(nt.NeteaseProvider()._weapi_play_url(song)) == ""
    # 传输错误不计失败：计数保持 0，不会被挂起
    item = accounts.load_accounts("netease")[0]
    assert item.fail_count == 0
    assert item.active is True


def test_qq_vip_check_uses_paid_song(monkeypatch: pytest.MonkeyPatch) -> None:
    """QQ 音乐会员靠付费专享曲取流反推：有直链算会员，104003 算无权限。"""
    from MusicUID.MusicUID.utils import vip

    responses = iter(
        [
            {"req_1": {"data": {"midurlinfo": [{"purl": "http://x/a.mp3", "result": 0}]}}},
            {"req_1": {"data": {"midurlinfo": [{"purl": "", "result": 104003}]}}},
            # 曲目下架（101404）不是「无会员」，必须算没结论
            {"req_1": {"data": {"midurlinfo": [{"purl": "", "result": 101404}]}}},
        ]
    )

    async def fake(*args: object, **kwargs: object) -> object:
        return next(responses)

    monkeypatch.setattr(vip, "post_json", fake)
    cookie = "uin=675457315; qm_keyst=abc"
    assert asyncio.run(vip.check_qq_vip(cookie)) == (True, "", True)
    assert asyncio.run(vip.check_qq_vip(cookie)) == (False, "", True)
    assert asyncio.run(vip.check_qq_vip(cookie)) == (False, "", False)

    # 没 uin 就定位不到账号，按「没结论」处理，不能据此挂起
    assert asyncio.run(vip.check_qq_vip("qm_keyst=abc")) == (False, "", False)


def test_revive_qq_account_checks_membership(tmp_path: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """挂起的 QQ 号按会员复查，没有会员就继续挂着，不能无条件放行。"""
    from MusicUID.MusicUID import musicuid_tasks
    from MusicUID.MusicUID.utils import vip, accounts

    monkeypatch.setattr(accounts, "ACCOUNTS_PATH", tmp_path / "accounts.json")
    monkeypatch.setattr(accounts, "LEGACY_NETEASE_PATH", tmp_path / "legacy.json")
    assert accounts.save_account("qq", "小号", "uin=123456; qm_keyst=abc", active=False) is True

    async def no_vip(cookie: str) -> tuple[bool, str, bool]:
        return False, "", True

    monkeypatch.setattr(vip, "check_qq_vip", no_vip)
    assert asyncio.run(musicuid_tasks._revive_suspended_accounts()) == []
    assert accounts.load_accounts("qq")[0].active is False

    async def has_vip(cookie: str) -> tuple[bool, str, bool]:
        return True, "", True

    monkeypatch.setattr(vip, "check_qq_vip", has_vip)
    assert asyncio.run(musicuid_tasks._revive_suspended_accounts()) == ["qq/小号"]
    assert accounts.load_accounts("qq")[0].active is True


def test_resave_keeps_suspended_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """凭据续期重写账号池不能把挂起的号重新启用，否则会员校验就被绕过了。"""
    from MusicUID.MusicUID.utils import accounts

    monkeypatch.setattr(accounts, "ACCOUNTS_PATH", tmp_path / "accounts.json")
    monkeypatch.setattr(accounts, "LEGACY_NETEASE_PATH", tmp_path / "legacy.json")
    assert accounts.save_account("qq", "小号", "uin=123456; qm_keyst=abc", active=False) is True

    # 续期只换 cookie，沿用原启用状态
    assert accounts.save_account("qq", "小号", "uin=123456; qm_keyst=refreshed") is True
    assert accounts.load_accounts("qq")[0].active is False

    # 没有历史状态的新号按启用处理
    assert accounts.save_account("qq", "新号", "uin=999888; qm_keyst=x") is True
    assert accounts.load_accounts("qq")[1].active is True


def test_bundled_korean_font_is_shipped() -> None:
    """韩文字体随插件分发：Docker 镜像没装系统字体时靠它兜底。"""
    from MusicUID.MusicUID.utils.fonts import KOREAN_FONT_PATH

    assert KOREAN_FONT_PATH.is_file()
    assert KOREAN_FONT_PATH.stat().st_size > 100_000


def test_bundled_font_missing_returns_false(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from MusicUID.MusicUID.utils import fonts as fonts_module

    monkeypatch.setattr(fonts_module, "KOREAN_FONT_PATH", tmp_path / "absent.ttf")
    assert fonts_module.register_bundled_fonts() is False


def test_bundled_font_enters_renderer_fallback() -> None:
    """注册成功后谚文脸必须进回退链，否则渲染时又会退回豆腐块。"""
    from gsuid_core.utils import html_render as html_render_module
    from MusicUID.MusicUID.utils.fonts import register_bundled_fonts

    if html_render_module._RendererCls is None:
        pytest.skip("pytakumi 未安装，无法验证真实注册")

    assert register_bundled_fonts() is True
    assert html_render_module.KOREAN_FONT_NAME in html_render_module._font_families("MiSans")


def test_message_dedup_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
    """同一 msg_id 只处理一次；过期或没有 msg_id 时不拦。"""
    from MusicUID.MusicUID import musicuid_resolve as resolve_module

    resolve_module._handled_messages.clear()
    clock = {"now": 1000.0}
    monkeypatch.setattr(resolve_module.time, "monotonic", lambda: clock["now"])

    ev = Event(msg_id="m1")
    assert resolve_module.is_message_handled(ev) is False
    resolve_module.mark_message_handled(ev)
    assert resolve_module.is_message_handled(ev) is True

    # 无 msg_id 的消息不参与去重
    assert resolve_module.is_message_handled(Event(msg_id="")) is False

    # 超过 TTL 后记录自动清理
    clock["now"] += resolve_module._HANDLED_TTL_SEC + 1
    assert resolve_module.is_message_handled(ev) is False


def test_account_pool_concurrent_saves_keep_all(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """并发写入不能互相覆盖：10 个线程各存一个号，池子里必须还是 10 个。"""
    import threading

    from MusicUID.MusicUID.utils import accounts

    monkeypatch.setattr(accounts, "ACCOUNTS_PATH", tmp_path / "accounts.json")
    monkeypatch.setattr(accounts, "LEGACY_NETEASE_PATH", tmp_path / "legacy.json")

    def worker(index: int) -> None:
        accounts.save_account("netease", f"号{index}", f"MUSIC_U=u{index}")

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(10)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(accounts.load_accounts("netease")) == 10


def test_subscribe_task_notice_registers(monkeypatch: pytest.MonkeyPatch) -> None:
    """订阅命令走 gs_subscribe，session 类型同一会话只保留一条。"""
    from MusicUID.MusicUID import musicuid_tasks as tasks_module

    calls: list[dict[str, object]] = []
    sent: list[object] = []

    async def fake_add(**kwargs: object) -> None:
        calls.append(kwargs)

    class MockBot:
        async def send(self, msg: object) -> None:
            sent.append(msg)

    monkeypatch.setattr(tasks_module.gs_subscribe, "add_subscribe", fake_add)
    monkeypatch.setattr(tasks_module, "is_login_authorized", lambda ev: True)

    ev = Event(user_id="1", user_pm=1, group_id="100")
    asyncio.run(tasks_module.subscribe_task_notice(MockBot(), ev))

    assert calls and calls[0]["subscribe_type"] == "session"
    assert calls[0]["task_name"] == tasks_module.SUBSCRIBE_TASK
    assert calls[0]["event"] is ev
    assert "已订阅" in str(sent[0])


def test_unsubscribe_task_notice_calls_delete(monkeypatch: pytest.MonkeyPatch) -> None:
    from MusicUID.MusicUID import musicuid_tasks as tasks_module

    calls: list[tuple[object, ...]] = []
    sent: list[object] = []

    async def fake_delete(*args: object) -> None:
        calls.append(args)

    class MockBot:
        async def send(self, msg: object) -> None:
            sent.append(msg)

    monkeypatch.setattr(tasks_module.gs_subscribe, "delete_subscribe", fake_delete)
    ev = Event(user_id="1", user_pm=1, group_id="100")
    asyncio.run(tasks_module.unsubscribe_task_notice(MockBot(), ev))

    assert calls == [("session", tasks_module.SUBSCRIBE_TASK, ev)]
    assert "已取消" in str(sent[0])


def test_push_to_subscribers_sends_all(monkeypatch: pytest.MonkeyPatch) -> None:
    """一个订阅失败不能影响其他订阅。"""
    from MusicUID.MusicUID import musicuid_tasks as tasks_module

    sent: list[object] = []

    class Sub:
        def __init__(self, fail: bool = False) -> None:
            self.fail = fail

        async def send(self, text: str) -> None:
            if self.fail:
                raise RuntimeError("会话不可用")
            sent.append(text)

    async def fake_get(**kwargs: object) -> list[Sub]:
        assert kwargs["task_name"] == tasks_module.SUBSCRIBE_TASK
        return [Sub(), Sub(fail=True), Sub()]

    monkeypatch.setattr(tasks_module.gs_subscribe, "get_subscribe", fake_get)
    assert asyncio.run(tasks_module.push_to_subscribers("签到结果")) == 2
    assert sent == ["签到结果", "签到结果"]


def test_format_search_text_marks_unplayed_and_indexes() -> None:
    """AI 拿到的列表要带连续编号、平台、时长、VIP 和「未播放」。"""
    from MusicUID.MusicUID import musicuid_play

    results = [
        musicuid_play.PlatformResult(
            platform="qq",
            songs=[
                SongInfo(platform="qq", song_id="MID1", name="晴天", singers="周杰伦", duration_sec=269, payplay=True)
            ],
        ),
        musicuid_play.PlatformResult(
            platform="netease",
            songs=[SongInfo(platform="netease", song_id="186016", name="晴天", singers="某翻唱", duration_sec=192)],
        ),
        musicuid_play.PlatformResult(platform="kugou", error="超时"),
    ]
    text = musicuid_play._format_search_text("晴天", results)

    assert "未播放" in text
    assert "1. 晴天 - 周杰伦 | QQ音乐 | 04:29 | VIP | id=MID1" in text
    assert "2. 晴天 - 某翻唱 | 网易云音乐 | 03:12 | 免费 | id=186016" in text
    assert "酷狗音乐：搜索失败（超时）" in text


def test_ai_return_search_records_text(monkeypatch: pytest.MonkeyPatch) -> None:
    from MusicUID.MusicUID import musicuid_play

    recorded: list[str] = []
    monkeypatch.setattr(musicuid_play, "ai_return", recorded.append)
    results = [
        musicuid_play.PlatformResult(
            platform="qq",
            songs=[SongInfo(platform="qq", song_id="1", name="晴天", singers="周杰伦")],
        )
    ]

    musicuid_play._ai_return_search("晴天", results)

    assert recorded and "未播放" in recorded[0]
    assert "晴天 - 周杰伦" in recorded[0]


def test_music_search_tool_returns_list_without_audio(monkeypatch: pytest.MonkeyPatch) -> None:
    """AI 工具只返回列表，不触发音频下发。"""
    from MusicUID.MusicUID import musicuid_play

    async def fake_search(platform: str, keyword: str) -> musicuid_play.PlatformResult:
        return musicuid_play.PlatformResult(
            platform=platform,
            songs=[SongInfo(platform=platform, song_id="1", name="晴天", singers="周杰伦")],
        )

    monkeypatch.setattr(musicuid_play, "search_platform", fake_search)
    text = asyncio.run(musicuid_play.music_search_tool(Event(user_id="1"), "晴天"))

    assert "未播放" in text
    assert "1. 晴天 - 周杰伦" in text


def test_status_metrics_count_accounts(monkeypatch: pytest.MonkeyPatch) -> None:
    """状态指标只读本地账号池：总数与启用数分开统计。"""
    from MusicUID.MusicUID import musicuid_lifecycle as lifecycle_module
    from MusicUID.MusicUID.utils import accounts
    from gsuid_core.status.plugin_status import plugins_status

    class Acc:
        def __init__(self, active: bool) -> None:
            self.active = active

    data = {"netease": [Acc(True), Acc(False)], "qq": [Acc(True)], "kugou": []}
    monkeypatch.setattr(accounts, "load_accounts", lambda platform: data.get(platform, []))

    assert asyncio.run(lifecycle_module.get_account_num()) == 3
    assert asyncio.run(lifecycle_module.get_active_num()) == 2
    assert "MusicUID" in plugins_status


def test_ai_allow_play_defaults_to_off() -> None:
    from MusicUID.MusicUID.musicuid_config import CONFIG_DEFAULT

    assert CONFIG_DEFAULT["ai_allow_play"].data is False


def test_play_for_ai_requires_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    """开关关闭时 AI 只能拿到提示，不能下发音频。"""
    from MusicUID.MusicUID import musicuid_play

    monkeypatch.setattr(musicuid_play.music_config, "get_config", lambda name: SimpleNamespace(data=False))
    result = asyncio.run(musicuid_play._play_for_ai(SimpleNamespace(), Event(user_id="1"), "晴天", ""))

    assert "未开启" in result


def test_play_for_ai_plays_first_result(monkeypatch: pytest.MonkeyPatch) -> None:
    """开关开启且用户确认后，播放第一条搜索结果。"""
    from MusicUID.MusicUID import musicuid_play

    values = {"ai_allow_play": True, "play_cooldown_sec": 0, "default_platform": "netease"}
    played: list[SongInfo] = []
    saved: list[tuple[object, ...]] = []

    async def fake_search(platform: str, keyword: str) -> list[SongInfo]:
        return [SongInfo(platform=platform, song_id="1", name="晴天", singers="周杰伦")]

    async def fake_play(bot: object, song: SongInfo) -> None:
        played.append(song)

    monkeypatch.setattr(musicuid_play.music_config, "get_config", lambda name: SimpleNamespace(data=values[name]))
    monkeypatch.setattr(musicuid_play, "search_songs", fake_search)
    monkeypatch.setattr(musicuid_play, "play_song", fake_play)
    monkeypatch.setattr(musicuid_play, "save_session", lambda *args: saved.append(args))

    result = asyncio.run(musicuid_play._play_for_ai(SimpleNamespace(), Event(user_id="1", group_id="100"), "晴天", ""))

    assert played and played[0].name == "晴天"
    assert saved
    assert "已请求播放" in result


def test_share_link_skips_message_already_handled(monkeypatch: pytest.MonkeyPatch) -> None:
    """卡片路径已处理的消息，链接路径不能再播一遍。"""
    from MusicUID.MusicUID import musicuid_resolve as resolve_module
    from MusicUID.MusicUID.musicuid_config import music_config

    expanded: list[str] = []

    async def fake_expand(url: str) -> str:
        expanded.append(url)
        return url

    monkeypatch.setattr(music_config, "get_config", lambda name: SimpleNamespace(data=True))
    monkeypatch.setattr(resolve_module, "is_message_handled", lambda ev: True)
    monkeypatch.setattr(resolve_module, "expand_short_link", fake_expand)

    ev = Event(msg_id="m1", raw_text="https://music.163.com/song?id=1")
    asyncio.run(resolve_module.resolve_share_link(SimpleNamespace(), ev))

    assert expanded == []
