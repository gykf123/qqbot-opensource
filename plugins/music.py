"""点歌技能 v3：网易云搜索 → 10 首候选列表（序号按钮）→ 用户选 → 歌曲卡片 → 发送语音。

用法：
  /点歌 海阔天空        → 搜 10 首候选列表（🎵 可发语音 / 🔗 仅链接）
  点序号按钮 / 回复「3」  → 该歌的卡片（带「🎤 发送语音」按钮）
  点「🎤 发送语音」       → 机器人把歌曲音频（语音条）发到群里
  /发语音 海阔天空      → 跳过选择，直接搜歌发语音
  自然语言：@机器人 我想听海阔天空 / 来首晴天 / 发送语音 童话
  AI 也可调用（music_play 列表 / music_voice 语音）。

说明：
  - 音源来自网易云公开 CDN 直链，仅限免费歌曲；VIP/下架歌曲标注 🔗，选了也发不了语音。
  - 语音走 QQ 群聊富媒体上传（file_type=3，平台服务端拉取 mp3 直链转存后下发语音条）。
  - 按钮回调走 INTERACTION_CREATE 事件；直链有有效期，发送时才重新获取，保证新鲜。
  - 候选列表按「群+用户」记忆 5 分钟，回复序号即选歌。
"""

from __future__ import annotations

import asyncio
import json
import re
import time

import httpx
from nonebot import get_bot, on_command, on_regex, on_type
from nonebot.adapters import Bot, Event
from nonebot.adapters.qq import InteractionCreateEvent, Message, MessageSegment
from nonebot.adapters.qq.models import MessageKeyboard
from nonebot.compat import type_validate_python
from nonebot.log import logger
from nonebot.matcher import Matcher
from nonebot.rule import Rule

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
    "Referer": "https://music.163.com/",
}

# 主动消息 msg_seq 自增（同一 msg_seq 会被平台判重丢弃）。
# 注意：QQ 的 msg_seq 不吃毫秒时间戳（超范围，实测 40011000 请求数据异常），
# 必须是小范围整数；取秒级时间戳对 100 万取模，重启后大概率不与上次撞车。
_seq_base = int(time.time()) % 1_000_000
_seq_lock = asyncio.Lock()


async def _next_seq() -> int:
    global _seq_base
    async with _seq_lock:
        _seq_base += 1
        return _seq_base


# 同一用户两次「发语音」最小间隔（秒），防连点
_VOICE_GAP = 20
_last_voice: dict[str, float] = {}

# 候选列表记忆：key -> (时间戳, songs, url_map)，TTL 5 分钟
_PICK_TTL = 300
_last_picks: dict[str, tuple[float, list[dict], dict]] = {}

# 同一群同一首歌的卡片冷却（秒）：按钮被平台重投、或用户连点「3」，
# 群里都会冒出两张一模一样的卡片。用户 2026-11-22 截图里就是这种情况。
_CARD_GAP = 300
_last_card: dict[str, float] = {}


def _pick_key(event: Event) -> str:
    gid = getattr(event, "group_openid", "") or ""
    uid = ""
    try:
        uid = event.get_user_id() or ""
    except Exception:  # noqa: BLE001
        pass
    return f"{gid}:{uid}"


# --------------------------------------------------------------------------- #
# 文本提取
# --------------------------------------------------------------------------- #
def _event_text(event: Event) -> str:
    try:
        msg = event.get_message()
    except Exception:  # noqa: BLE001
        return ""
    return "".join(str(seg.data.get("text", "")) for seg in msg if seg.type == "text")


def _fmt_duration(ms: int) -> str:
    s = int((ms or 0) / 1000)
    return f"{s // 60}:{s % 60:02d}"


def extract_kw(text: str) -> str:
    """从用户原话里抠出歌曲关键词。"""
    t = (text or "").strip()
    # 去掉开头的 @提及（群里 @机器人 时常和文字连在一起）
    t = re.sub(r"^@\S+\s*", "", t)
    # 命令词长的放前面，避免「来首语音」被「来首」抢先
    t = re.sub(
        r"^[/／]?\s*(发送语音|发语音|来首语音|语音点歌|点歌|来首歌|来首|网易点歌|搜歌|music|song|语音)\s*",
        "",
        t,
    )
    t = re.sub(r"^(我想听|想听|播放|搜一?首?歌?|帮我点|放一?首?|来一?首?)\s*", "", t)
    return t.strip("，。,.!！?？~～ ")


_PICK_NUM_RE = re.compile(r"^\s*(?:选|第)?\s*(\d{1,2})\s*(?:个|首)?\s*[.。]?\s*$")


def extract_pick(text: str) -> int | None:
    """从用户回复里解析候选序号：'3' / '选3' / '第3个' / '3.'"""
    m = _PICK_NUM_RE.match(text or "")
    return int(m.group(1)) if m else None


# --------------------------------------------------------------------------- #
# 网易云：搜索 + 播放直链
# --------------------------------------------------------------------------- #
async def search_songs(keyword: str, limit: int = 10) -> list[dict]:
    async with httpx.AsyncClient(timeout=20, headers=_HEADERS) as client:
        resp = await client.get(
            "https://music.163.com/api/search/get",
            params={"s": keyword, "type": "1", "offset": "0", "limit": str(limit), "total": "true"},
        )
        data = resp.json()
    songs = (data.get("result") or {}).get("songs") or []
    out: list[dict] = []
    for s in songs:
        artists = "、".join(a.get("name", "") for a in (s.get("artists") or []))
        album = (s.get("album") or {}).get("name", "")
        out.append(
            {
                "id": s.get("id"),
                "name": s.get("name", ""),
                "artists": artists,
                "album": album,
                "duration": _fmt_duration(s.get("duration", 0)),
            }
        )
    return out


async def get_song_url(song_id: int | str) -> str | None:
    """网易云播放直链（免登录，仅免费歌曲；VIP/下架返回 None）。"""
    try:
        async with httpx.AsyncClient(timeout=15, headers=_HEADERS) as client:
            resp = await client.get(
                f"https://music.163.com/api/song/enhance/player/url/v1"
                f"?ids=%5B{song_id}%5D&level=standard&encodeType=mp3"
            )
            data = (resp.json().get("data") or [{}])[0]
            return data.get("url")
    except Exception:  # noqa: BLE001
        return None


async def build_url_map(songs: list[dict]) -> dict:
    """并发查每首的免费直链：song_id -> url | None"""
    urls = await asyncio.gather(*(get_song_url(s["id"]) for s in songs))
    return {s["id"]: u for s, u in zip(songs, urls)}


# --------------------------------------------------------------------------- #
# 候选列表（markdown + 序号按钮）
# --------------------------------------------------------------------------- #
def _song_line(i: int, song: dict, url: str | None) -> str:
    tag = "🎵" if url else "🔗"
    return f"{i}. {tag} **{song['name']}** - {song['artists'] or '未知歌手'} · {song['duration']}"


def pick_list(songs: list[dict], url_map: dict, kw: str) -> Message:
    """10 首候选列表 + 序号按钮（每行 5 个，最多 2 行）。"""
    lines = [_song_line(i, s, url_map.get(s["id"])) for i, s in enumerate(songs, 1)]
    playable = sum(1 for s in songs if url_map.get(s["id"]))
    md = (
        f"🔍 「{kw}」找到 {len(songs)} 首（{playable} 首可发语音）：\n\n"
        + "\n".join(lines)
        + "\n\n🎵 可发语音 · 🔗 仅链接\n点下方序号，或直接回复数字选歌"
    )
    buttons = []
    for i, s in enumerate(songs, 1):
        buttons.append(
            {
                "id": str(i),
                "render_data": {"label": str(i), "visited_label": str(i), "style": 0},
                "action": {
                    "type": 1,
                    "permission": {"type": 2},
                    "data": json.dumps({"pick": s["id"]}, ensure_ascii=False),
                    "unsupport_tips": "请升级到最新版 QQ",
                },
            }
        )
    rows = [{"buttons": buttons[i : i + 5]} for i in range(0, len(buttons), 5)]
    msg = Message()
    # markdown 传 str（classmethod 内部包成 MessageMarkdown 模型）；
    # keyboard 必须给 MessageKeyboard 模型实例——裸 dict 会一路带到
    # adapter.post_group_messages 才在 .dict() 上炸 AttributeError。
    msg += MessageSegment.markdown(md)
    msg += MessageSegment.keyboard(
        type_validate_python(MessageKeyboard, {"content": {"rows": rows}})
    )
    return msg


# --------------------------------------------------------------------------- #
# 歌曲卡片（带「发送语音」按钮）
# --------------------------------------------------------------------------- #
def format_song(song: dict) -> str:
    return (
        f"🎵 {song['name']}\n"
        f"🎤 {song['artists'] or '未知歌手'}\n"
        f"💿 {song['album'] or '未知专辑'} · ⏱ {song['duration']}\n"
        f"🔗 https://music.163.com/#/song?id={song['id']}"
    )


def song_card(song: dict, extra: str = "") -> Message:
    """带「🎤 发送语音」按钮的歌曲卡片。"""
    payload = json.dumps(
        {
            "id": song["id"],
            "name": song["name"],
            "artists": song["artists"],
        },
        ensure_ascii=False,
    )
    md = (
        f"🎵 **{song['name']}**\n"
        f"🎤 {song['artists'] or '未知歌手'}\n"
        f"💿 {song['album'] or '未知专辑'} · ⏱ {song['duration']}\n\n"
        f"点下方按钮，我把这首歌的语音发到群里～{extra}"
    )
    keyboard = {
        "content": {
            "rows": [
                {
                    "buttons": [
                        {
                            "id": "1",
                            "render_data": {
                                "label": "🎤 发送语音",
                                "visited_label": "✅ 已发送",
                                "style": 1,
                            },
                            "action": {
                                "type": 1,
                                "permission": {"type": 2},
                                "data": payload,
                                "unsupport_tips": "请升级到最新版 QQ",
                            },
                        }
                    ]
                }
            ]
        }
    }
    msg = Message()
    msg += MessageSegment.markdown(md)
    msg += MessageSegment.keyboard(type_validate_python(MessageKeyboard, keyboard))
    return msg


# --------------------------------------------------------------------------- #
# 发送语音（QQ 群聊富媒体 file_type=3）
# --------------------------------------------------------------------------- #
async def send_voice(
    bot: Bot, group_openid: str, song: dict, event: object | None = None
) -> bool:
    """上传歌曲音频并以语音条发出。成功 True，失败 False（原因已尝试回复）。

    有 event 就走 bot.send(event, ...) —— adapter 会自动带上 msg_id/event_id，
    属于被动回复：不占主动消息配额，也不依赖群里「机器人主动在群聊内发言」开关。
    只有 AI 工具那条链路拿不到 event，才退回主动消息 + 全局 msg_seq。
    """

    async def _out(msg) -> None:
        if event is not None:
            await bot.send(event, msg)
        else:
            await bot.send_to_group(group_openid, msg, msg_seq=await _next_seq())

    url = await get_song_url(song["id"])
    if not url:
        await _out(
            f"「{song['name']}」没有免费音源（VIP 或已下架），语音发不了，送你链接："
            f"https://music.163.com/#/song?id={song['id']}"
        )
        return False
    try:
        await _out(MessageSegment.audio(url))
        return True
    except Exception as exc:  # noqa: BLE001
        # 直链可能过期：重新取一次再试
        url2 = await get_song_url(song["id"])
        if url2 and url2 != url:
            try:
                await _out(MessageSegment.audio(url2))
                return True
            except Exception as exc2:  # noqa: BLE001
                exc = exc2
        try:
            await _out(f"语音发送失败：{exc}")
        except Exception:  # noqa: BLE001
            pass
        return False


# --------------------------------------------------------------------------- #
# 入口一：/点歌 → 候选列表
# --------------------------------------------------------------------------- #
async def route_song_card(event: Event, raw_text: str) -> Message | str:
    """搜 10 首 → 候选列表（序号按钮），记忆列表供回复序号选歌。"""
    kw = extract_kw(raw_text)
    if not kw:
        return "想听什么？例如：/点歌 海阔天空"
    try:
        songs = await search_songs(kw, 10)
    except Exception as exc:  # noqa: BLE001
        return f"搜歌出错：{exc}"
    if not songs:
        return f"没搜到「{kw}」相关歌曲，换个关键词试试～"
    url_map = await build_url_map(songs)
    _last_picks[_pick_key(event)] = (time.time(), songs, url_map)
    return pick_list(songs, url_map, kw)


# --------------------------------------------------------------------------- #
# 入口二：选歌（序号回复 / 序号按钮回调）→ 歌曲卡片
# --------------------------------------------------------------------------- #
def _find_pick(event: Event) -> tuple[list[dict], dict] | None:
    entry = _last_picks.get(_pick_key(event))
    if not entry:
        return None
    ts, songs, url_map = entry
    if time.time() - ts > _PICK_TTL:
        _last_picks.pop(_pick_key(event), None)
        return None
    return songs, url_map


async def _card_for(event: Event, song: dict, url: str | None) -> Message | str:
    if url:
        return song_card(song)
    url = await get_song_url(song["id"])  # 选的时候再查一次，可能刚放开
    if url:
        return song_card(song)
    return format_song(song) + "\n\n⚠️ 这首没有免费音源，发不了语音，换首 🎵 的吧"


async def route_pick(event: Event, raw_text: str) -> Message | str | None:
    """用户回复序号选歌。没有候选列表时返回 None（交给其他逻辑）。"""
    idx = extract_pick(raw_text)
    if idx is None:
        return None
    found = _find_pick(event)
    if not found:
        return "没有进行中的候选列表，先 /点歌 搜一首吧～"
    songs, url_map = found
    if not (1 <= idx <= len(songs)):
        return f"序号得在 1-{len(songs)} 之间，再看看上面的列表～"
    song = songs[idx - 1]
    return await _card_for(event, song, url_map.get(song["id"]))


async def pick_by_id(event: Event, song_id) -> Message | str | None:
    """按钮回调按 song_id 选歌。"""
    found = _find_pick(event)
    if not found:
        return "没有进行中的候选列表，先 /点歌 搜一首吧～"
    songs, url_map = found
    song = next((s for s in songs if str(s["id"]) == str(song_id)), None)
    if not song:
        return None
    return await _card_for(event, song, url_map.get(song["id"]))


# --------------------------------------------------------------------------- #
# 入口三：/发语音（跳过选择，直接发语音）
# --------------------------------------------------------------------------- #
async def route_voice(event: Event, raw_text: str) -> str:
    """搜歌并直接发送语音（后台执行，先回一句）。"""
    kw = extract_kw(raw_text)
    if not kw:
        return "想听什么？例如：/发语音 海阔天空"
    gid = getattr(event, "group_openid", None)
    if not gid:
        return "发语音请在群里 @我 使用～"

    user = getattr(event, "get_user_id", lambda: "")()
    now = time.time()
    if now - _last_voice.get(f"{gid}:{user}", 0.0) < _VOICE_GAP:
        return "别急，上一首还在路上，稍等几秒～"
    _last_voice[f"{gid}:{user}"] = now

    try:
        songs = await search_songs(kw, 10)
    except Exception as exc:  # noqa: BLE001
        return f"搜歌出错：{exc}"
    if not songs:
        return f"没搜到「{kw}」相关歌曲，换个关键词试试～"
    song, url = await pick_with_url(songs)
    if not song:
        return (
            f"「{songs[0]['name']}」没有免费音源，语音发不了，送你链接："
            f"https://music.163.com/#/song?id={songs[0]['id']}"
        )

    try:
        bot = get_bot()
    except Exception:  # noqa: BLE001
        return "机器人内部状态异常，稍后再试～"
    asyncio.create_task(_voice_task(bot, gid, song))
    return f"🎤 准备发送语音《{song['name']}》…"


async def pick_with_url(songs: list[dict]) -> tuple[dict | None, str | None]:
    """从候选歌里挑第一首能拿到免费直链的。"""
    if not songs:
        return None, None
    url_map = await build_url_map(songs[:3])
    for song in songs[:3]:
        if url_map.get(song["id"]):
            return song, url_map[song["id"]]
    return None, None


async def _voice_task(
    bot: Bot, gid: str, song: dict, event: object | None = None
) -> None:
    try:
        await send_voice(bot, gid, song, event)
    except Exception as exc:  # noqa: BLE001
        try:
            if event is not None:
                await bot.send(event, f"语音发送失败：{exc}")
            else:
                await bot.send_to_group(gid, f"语音发送失败：{exc}")
        except Exception:  # noqa: BLE001
            pass


# --------------------------------------------------------------------------- #
# 入口四：AI 工具（music_play → 候选列表文本）
# --------------------------------------------------------------------------- #
async def do_song(event: Event, keyword: str) -> str:
    """AI 工具用：10 首候选列表文本（用户回复序号即选歌）。"""
    kw = (keyword or "").strip()
    if not kw:
        return "想听什么？例如：/点歌 海阔天空"
    try:
        songs = await search_songs(kw, 10)
    except Exception as exc:  # noqa: BLE001
        return f"搜歌出错：{exc}"
    if not songs:
        return f"没搜到「{kw}」相关歌曲，换个关键词试试～"
    url_map = await build_url_map(songs)
    _last_picks[_pick_key(event)] = (time.time(), songs, url_map)
    lines = []
    for i, s in enumerate(songs, 1):
        tag = "🎵" if url_map.get(s["id"]) else "🔗"
        lines.append(f"{i}. {tag} {s['name']} - {s['artists']} · {s['duration']}")
    playable = sum(1 for s in songs if url_map.get(s["id"]))
    return (
        f"🔍 「{kw}」找到 {len(songs)} 首（{playable} 首可发语音）：\n"
        + "\n".join(lines)
        + "\n\n回复序号（1-10）选歌，🎵 的可发语音"
    )


# --------------------------------------------------------------------------- #
# 入口五：按钮点击回调（INTERACTION_CREATE）
# --------------------------------------------------------------------------- #
async def handle_interaction(bot: Bot, event: InteractionCreateEvent) -> None:
    gid = getattr(event, "group_openid", None)
    if not gid:
        return
    # 平台要求 3 秒内 PUT 回应，否则客户端一直 loading；ui 的 ack_matcher 已经抢先回应过
    if not getattr(event, "_gl_acked", False):
        try:
            await bot.put_interaction(interaction_id=event.id, code=0)
        except Exception:  # noqa: BLE001
            pass
    resolved = getattr(event.data, "resolved", None)
    if resolved is None:
        return
    raw = getattr(resolved, "button_data", None) or ""
    if not raw.startswith("{"):
        return
    try:
        payload = json.loads(raw)
    except Exception:  # noqa: BLE001
        return

    # 候选序号按钮 → 发歌曲卡片
    if payload.get("pick"):
        ck = f"{gid}:{payload['pick']}"
        now = time.time()
        if now - _last_card.get(ck, 0.0) < _CARD_GAP:
            logger.info(f"[点歌] 群里已有这张卡片，{int(_CARD_GAP)}s 内不重复发")
            return
        _last_card[ck] = now
        card = await pick_by_id(event, payload["pick"])
        if card:
            # 按钮交互走 event_id 被动回复，不占主动配额
            await bot.send(event, card)
        return

    # 「发送语音」按钮 → 发语音
    song = {
        "id": payload.get("id"),
        "name": payload.get("name") or "这首歌",
        "artists": payload.get("artists") or "",
    }
    if not song["id"]:
        return
    user = getattr(event, "group_member_openid", "") or ""
    now = time.time()
    if now - _last_voice.get(f"{gid}:{user}", 0.0) < _VOICE_GAP:
        return
    _last_voice[f"{gid}:{user}"] = now
    # 上传 + 服务端拉流转码要好几秒，先吼一声免得看着像卡死
    try:
        await bot.send(event, f"🎤 准备发送语音《{song['name']}》…")
    except Exception:  # noqa: BLE001
        pass  # 提示发不出不影响语音本身
    await _voice_task(bot, gid, song, event)


# --------------------------------------------------------------------------- #
# 斜杠指令 / 正则兜底
# --------------------------------------------------------------------------- #
song_cmd = on_command(
    "点歌",
    block=True,
    aliases={"来首歌", "网易点歌", "搜歌", "music", "song"},
)


@song_cmd.handle()
async def _(matcher: Matcher, event: Event):
    kw = extract_kw(_event_text(event))
    if kw:
        # 搜索 + 并发查 10 首直链要好几秒，先吼一声，免得看着像卡死
        await matcher.send(f"🔍 正在搜索《{kw}》…")
    reply = await route_song_card(event, _event_text(event))
    await matcher.finish(reply)


voice_cmd = on_command(
    "发语音",
    block=True,
    aliases={"发送语音", "来首语音", "语音点歌", "放首歌"},
)


@voice_cmd.handle()
async def _(matcher: Matcher, event: Event):
    kw = extract_kw(_event_text(event))
    if kw:
        await matcher.send(f"🔍 正在搜索《{kw}》…")
    await matcher.finish(await route_voice(event, _event_text(event)))


# 兜底：用户直接回复序号（不带 @、不带命令词），5 分钟内有候选列表才接。
# priority=3 必须小于 ai.py 的 ai_chat(priority=5, block=True)，
# 否则「6」会被 ai.py 先接走并 block 掉，这个兜底永远轮不到。
# 关键：没有候选列表时必须让 rule 不命中（而不是在 handler 里 return）——
# block=True 只要 rule 命中就会 StopPropagation，return 挡不住，会把数字静默吞掉。
def _pick_ready(event: Event) -> bool:
    """存在未过期的点歌候选列表才接管数字，否则放行给猜数字 / AI。"""
    return _find_pick(event) is not None


pick_num = on_regex(_PICK_NUM_RE.pattern, rule=Rule(_pick_ready), priority=3, block=True)


@pick_num.handle()
async def _(matcher: Matcher, event: Event):
    if not _find_pick(event):
        return  # 兜底：理论上 rule 已保证有候选
    reply = await route_pick(event, _event_text(event))
    if reply:
        await matcher.finish(reply)


# 按钮点击回调（群聊/频道互动事件）。注意：需平台侧订阅 INTERACTION_CREATE 事件
def _is_song_button(event: InteractionCreateEvent) -> bool:
    """只接管点歌按钮（button_data 是 {"pick":...} / {"id":...} 这种 JSON）。

    之前这里是裸的 on_type(InteractionCreateEvent, block=True)，会把**所有**按钮点击
    都吃掉，ui.py 里 cmd:/签到 那套 matcher 永远轮不到 —— 用户点签到只看到
    「操作成功」却没有任何回复。加 rule 让点歌和通用指令各管各的。
    """
    try:
        raw = event.data.resolved.button_data or ""
    except Exception:  # noqa: BLE001
        return False
    return raw.lstrip().startswith("{")


interaction_matcher = on_type(
    InteractionCreateEvent, rule=Rule(_is_song_button), priority=5, block=True
)


@interaction_matcher.handle()
async def _(bot: Bot, event: InteractionCreateEvent):
    await handle_interaction(bot, event)
