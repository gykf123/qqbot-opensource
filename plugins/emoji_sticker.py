"""第二号表情库：内置情绪 GIF + 带描述的梗图 + 群友表情收藏（真图，走 QQ 富媒体）。

三件事：
  1) 内置两套表情素材（版权原因未随仓库分发，格式见 emoji_assets/README.md）：
     - 12 张情绪 GIF（BUILTIN）；
     - 若干张带台词/梗科普的梗图（GALLERY，由 whale/manifest.json 定义）；
  2) 群友发图 + `/收藏表情 名字` 收藏到表情库，索引和图片存 GitHub 数据仓库，
     容器重启不丢；
  3) AI 在 send_message 文本里写 `【表情:摸鱼】` 就能真发一张图（不是 Unicode emoji）。

发图和 mc_inventory 一样走 MessageSegment.file_image(bytes)：QQ adapter 自动分片上传，
不需要公网图床。表情包是「一条消息只能图」的富媒体，所以图片段单独发，
文字段另发一条，避免把图挤成 markdown 链接（官方群接口没有 face 类型）。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import time

import httpx
from nonebot import get_driver, on_command
from nonebot.adapters import Bot, Event
from nonebot.adapters.qq import Message, MessageSegment
from nonebot.log import logger
from nonebot.matcher import Matcher

# ------------------------------ 配置 ---------------------------------------


def _cfg(key: str, default: str = "") -> str:
    try:
        from nonebot import get_driver as _gd

        extra = _gd().config.model_extra or {}
        v = extra.get(key.lower())
        return default if v is None else str(v)
    except Exception:  # noqa: BLE001
        return default


GH_TOKEN = _cfg("GH_DATA_TOKEN")
GH_REPO = _cfg("GH_DATA_REPO", "yourname/your-bot-data")
DS_BOT_ID = str(_cfg("DS_BOT_ID", "1000000002"))  # 只有第二个机器人玩表情
INDEX_FILE = "emoji_stickers.json"
IMG_DIR = "emoji_files"
MAX_COLLECTED = 50
MAX_BYTES = 2 * 1024 * 1024       # 单张表情包上限 2MB

_HERE = os.path.dirname(os.path.abspath(__file__))
_BIGFISH_DIR = os.path.join(_HERE, "emoji_assets", "bigfish")
_GALLERY_DIR = os.path.join(_HERE, "emoji_assets", "whale")
_LOCAL_DIR = os.path.join(_HERE, "emoji_assets", "collected")

# id / 名字 / 别名（AI 和群友都能按这些叫）/ 图片文件
BUILTIN: list[dict] = [
    {"id": "moyu", "name": "摸鱼", "aliases": ["摸鱼中", "摆烂", "躺平"], "file": "moyu.gif"},
    {"id": "aojiao", "name": "傲娇", "aliases": ["才不是呢", "哼", "嘴硬", "害羞"], "file": "aojiao.gif"},
    {"id": "wuyu", "name": "无语", "aliases": ["无语了", "服了", "白眼", "尴尬", "汗"], "file": "wuyu.gif"},
    {"id": "kaixin", "name": "开心", "aliases": ["嘿嘿", "高兴", "笑"], "file": "kaixin.gif"},
    {"id": "shengqi", "name": "生气", "aliases": ["气鼓鼓", "怒了", "生气了"], "file": "shengqi.gif"},
    {"id": "chigua", "name": "吃瓜", "aliases": ["围观", "看戏"], "file": "chigua.gif"},
    {"id": "jiayou", "name": "加油", "aliases": ["加油！", "冲鸭", "打气"], "file": "jiayou.gif"},
    {"id": "kunle", "name": "困了", "aliases": ["困死了", "想睡", "熬夜"], "file": "kunle.gif"},
    {"id": "zhenjing", "name": "震惊", "aliases": ["啊？", "震惊", "惊了"], "file": "zhenjing.gif"},
    {"id": "deyi", "name": "得意", "aliases": ["嘿嘿嘿", "嘚瑟", "得意洋洋", "墨镜", "装酷"], "file": "deyi.gif"},
    {"id": "daku", "name": "大哭", "aliases": ["呜呜呜", "哭了", "委屈"], "file": "daku.gif"},
    {"id": "xianqi", "name": "嫌弃", "aliases": ["就这？", "就这", "鄙视", "倒赞", "差评"], "file": "xianqi.gif"},
]

# 梗图：梗鲸带台词/描述的精选蓝色大肥鱼表情（whale/manifest.json）
def _load_gallery() -> list[dict]:
    path = os.path.join(_GALLERY_DIR, "manifest.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            rows = json.load(f)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[表情] 梗图清单读取失败: {exc}")
        return []
    out: list[dict] = []
    for x in rows if isinstance(rows, list) else []:
        if not isinstance(x, dict) or not x.get("file") or not x.get("name"):
            continue
        item = dict(x)
        item["builtin"] = True
        item["_dir"] = _GALLERY_DIR
        out.append(item)
    return out


GALLERY: list[dict] = _load_gallery()

# 收藏库：id -> {name, aliases, tags, bot, from, at, url}
_collected: dict[str, dict] = {}
_loaded = False

# ------------------------------ 工具 ---------------------------------------


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", str(s or "")).lower()


def _event_text(event: Event) -> str:
    try:
        return (event.get_plaintext() or "").strip()
    except Exception:  # noqa: BLE001
        return ""


def _is_ds(event: Event) -> bool:
    return str(getattr(event, "self_id", "") or "") == DS_BOT_ID


def _gh_headers() -> dict:
    return {
        "Authorization": f"Bearer {GH_TOKEN}",
        "Accept": "application/vnd.github+json",
    }


def _gh_api(path: str) -> str:
    return f"https://api.github.com/repos/{GH_REPO}/contents/{path}"


async def _gh_get_text(path: str) -> str | None:
    if not GH_TOKEN:
        return None
    try:
        async with httpx.AsyncClient(timeout=20) as c:
            r = await c.get(_gh_api(path), headers=_gh_headers())
        if r.status_code != 200:
            return None
        raw = r.json().get("content") or ""
        return base64.b64decode(raw).decode("utf-8", errors="replace")
    except Exception as exc:  # noqa: BLE001
        logger.opt(exception=exc).warning(f"[表情] 读 GitHub {path} 失败")
        return None


async def _gh_put_text(path: str, content: str, msg: str) -> bool:
    if not GH_TOKEN:
        return False
    try:
        async with httpx.AsyncClient(timeout=30) as c:
            sha = None
            r = await c.get(_gh_api(path), headers=_gh_headers())
            if r.status_code == 200:
                sha = r.json().get("sha")
            payload = {
                "message": msg,
                "content": base64.b64encode(content.encode()).decode(),
            }
            if sha:
                payload["sha"] = sha
            r = await c.put(_gh_api(path), headers=_gh_headers(), json=payload)
            if r.status_code not in (200, 201):
                logger.warning(f"[表情] 写 GitHub {path} HTTP {r.status_code}: {r.text[:120]}")
                return False
        return True
    except Exception as exc:  # noqa: BLE001
        logger.opt(exception=exc).warning(f"[表情] 写 GitHub {path} 异常")
        return False


async def load_collected() -> None:
    """启动预热：从 GitHub 拉收藏索引（失败就当空库，不阻塞启动）。"""
    global _collected, _loaded
    raw = await _gh_get_text(INDEX_FILE)
    if raw:
        try:
            data = json.loads(raw)
            if isinstance(data, dict):
                _collected = {
                    str(k): v for k, v in data.items() if isinstance(v, dict)
                }
        except Exception as exc:  # noqa: BLE001
            logger.opt(exception=exc).warning("[表情] 收藏索引解析失败")
    _loaded = True


async def _save_index() -> bool:
    return await _gh_put_text(
        INDEX_FILE,
        json.dumps(_collected, ensure_ascii=False, indent=1),
        f"chore: update emoji stickers ({time.strftime('%Y-%m-%d %H:%M')})",
    )


def _local_path(sid: str) -> str:
    return os.path.join(_LOCAL_DIR, f"{sid}.img")


def _iter_all() -> list[dict]:
    items = [dict(x, builtin=True, _dir=_BIGFISH_DIR) for x in BUILTIN]
    items.extend(dict(x) for x in GALLERY)
    items.extend(dict(x, builtin=False) for x in _collected.values())
    return items


# 情绪中文别名：群友/模型说「开心」「生气」「无语」也能命中梗图（英文 emotion 键仍保留）
_EMOTION_CN: dict[str, tuple[str, ...]] = {
    "happy": ("开心", "高兴", "快乐", "庆祝", "夸赞"),
    "sad": ("伤心", "难过", "委屈", "哭", "大哭"),
    "angry": ("生气", "愤怒", "怒", "恼火"),
    "confused": ("无语", "懵", "疑惑", "困惑", "呆"),
    "tired": ("累", "困", "摸鱼", "睡觉", "摆烂", "催更"),
    "smug": ("得意", "傲娇", "自信", "装酷", "嘴硬"),
    "funny": ("搞笑", "吃瓜", "看戏", "玩梗", "整活"),
    "refuse": ("拒绝", "嫌弃", "鄙视"),
    "shy": ("害羞", "脸红", "撒娇", "傲娇"),
    "comfort": ("安慰", "抱抱", "贴贴"),
    "daily": ("日常", "打招呼"),
}
# 提示词分组标签（按情绪把梗图归类，别平铺几十个名字让模型看花眼）
_EMOTION_LABEL: dict[str, str] = {
    "happy": "开心庆祝", "sad": "委屈难过", "angry": "生气怼人", "confused": "无语懵圈",
    "tired": "摸鱼犯困/催更", "smug": "得意傲娇", "funny": "吃瓜玩梗", "refuse": "嫌弃拒绝",
    "shy": "害羞撒娇", "comfort": "安慰贴贴", "daily": "日常打招呼", "other": "其他",
}


def _emotion_words(it: dict) -> list[str]:
    emo = str(it.get("emotion") or "").strip().lower()
    return [_norm(w) for w in _EMOTION_CN.get(emo, ())]


def _surfaces(it: dict) -> set[str]:
    surfaces = {_norm(it.get("id")), _norm(it.get("name")), _norm(it.get("emotion"))}
    surfaces |= {_norm(a) for a in (it.get("aliases") or [])}
    surfaces |= {_norm(t) for t in (it.get("tags") or [])}
    surfaces |= set(_emotion_words(it))
    surfaces.discard("")
    return surfaces


def _match_score(it: dict, q: str) -> int:
    """匹配打分：精确 > 词条子串 > 词条被查询包含 > 台词/描述。
    关键修复：短别名（如「笑」「哼」）不许用 `s in q` 反向命中，否则「笑话」会误中开心。"""
    if q in _surfaces(it):
        return 100
    words = ([_norm(it.get("name") or "")]
             + [_norm(a) for a in (it.get("aliases") or [])]
             + [_norm(t) for t in (it.get("tags") or [])]
             + _emotion_words(it))
    score = 0
    for i, s in enumerate(words):
        if not s:
            continue
        # words[0] 是名字：名字子串比别名/标签更贴切，给更高分
        substr_score = 70 if i == 0 else 60
        if len(q) >= 2 and q in s:
            score = max(score, substr_score)   # 查询是词条的子串
        elif len(s) >= 2 and s in q:
            score = max(score, 40)             # 词条是查询的子串（词条至少 2 字，防单字误命中）
    if score:
        return score
    blob = _norm(str(it.get("caption") or "") + " " + str(it.get("story") or ""))
    if blob and len(q) >= 2 and q in blob:
        return 20
    return 0


def search(query: str, limit: int = 10) -> list[dict]:
    """返回按相关度排序的多个候选，供 /表情搜索 用。"""
    q = _norm(query)
    if not q:
        return []
    scored = [(score, it) for it in _iter_all() if (score := _match_score(it, q))]
    if not scored:
        return []
    scored.sort(key=lambda p: -p[0])  # 稳定排序，同分保持内置→梗图→收藏的顺序
    return [it for _, it in scored[:limit]]


def find(query: str) -> dict | None:
    """按名字/别名/标签/情绪/台词/描述找表情，取最匹配的一张。"""
    hits = search(query, 1)
    return hits[0] if hits else None


def prompt_memes() -> str:
    """给 AI 看的梗图清单：按情绪分组，比平铺 64 个名字更好选。"""
    groups: dict[str, list[str]] = {}
    for it in GALLERY:
        emo = str(it.get("emotion") or "other")
        groups.setdefault(emo, []).append(str(it.get("name") or ""))
    parts = []
    for emo, label in _EMOTION_LABEL.items():
        names = groups.get(emo)
        if names:
            parts.append(f"{label}({emo}):" + "/".join(names))
    return "；".join(parts)


def names() -> list[str]:
    return (
        [str(x.get("name") or "") for x in BUILTIN]
        + [str(x.get("name") or "") for x in GALLERY]
        + [str(x.get("name") or "") for x in _collected.values()]
    )


async def sticker_bytes(item: dict) -> tuple[bytes, str] | None:
    """取表情图片字节：内置读本地文件；收藏先看本地缓存，没有再拉 GitHub。"""
    sid = str(item.get("id") or "")
    if item.get("builtin"):
        base = item.get("_dir") or _BIGFISH_DIR
        path = os.path.join(base, str(item.get("file") or f"{sid}.gif"))
        try:
            with open(path, "rb") as f:
                return f.read(), os.path.basename(path)
        except OSError as exc:
            logger.warning(f"[表情] 内置图缺失 {path}: {exc}")
            return None
    local = _local_path(sid)
    if os.path.isfile(local):
        try:
            with open(local, "rb") as f:
                return f.read(), f"{sid}.jpg"
        except OSError:
            pass
    raw = await _gh_get_text(f"{IMG_DIR}/{sid}.txt")
    if not raw:
        return None
    try:
        data = base64.b64decode(raw)
    except Exception:  # noqa: BLE001
        return None
    if not data or len(data) > MAX_BYTES:
        return None
    try:
        os.makedirs(_LOCAL_DIR, exist_ok=True)
        with open(local, "wb") as f:
            f.write(data)
    except OSError:
        pass
    return data, f"{sid}.jpg"


async def _image_bytes_from_event(event: Event) -> tuple[bytes, str] | None:
    """从当前消息或它回复的那条消息里取第一张图。"""
    segs: list = []
    try:
        segs = list(event.get_message())
    except Exception:  # noqa: BLE001
        pass
    try:
        reply_msg = event.get_reply_message()  # 官方 adapter 提供
        if reply_msg is not None:
            segs += list(reply_msg)
    except Exception:  # noqa: BLE001
        pass
    urls = [
        (s.data or {}).get("url")
        for s in segs
        if getattr(s, "type", "") == "image" and (s.data or {}).get("url")
    ]
    if not urls:
        return None
    async with httpx.AsyncClient(timeout=25, follow_redirects=True) as c:
        for u in urls[:2]:
            try:
                r = await c.get(u)
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[表情] 下表情包失败: {exc}")
                continue
            if r.status_code != 200 or not r.content or len(r.content) > MAX_BYTES:
                continue
            ct = (r.headers.get("content-type") or "").split(";")[0].strip()
            if not ct.startswith("image/"):
                continue
            return r.content, str(u)
    return None


async def collect(name: str, data: bytes, source: str = "", bot: str = DS_BOT_ID) -> str:
    """收藏一张图，返回给用户的确认文本。"""
    global _collected
    if not _loaded:
        await load_collected()
    if len(_collected) >= MAX_COLLECTED:
        return f"表情库满了（{MAX_COLLECTED} 张），先删几张再收吧～"
    if not name or len(name) > 16:
        return "名字给一个吧，1-16 个字（例：/收藏表情 摸鱼）"
    sid = hashlib.md5(data).hexdigest()[:12]
    old = _collected.get(sid) or {}
    item = {
        "id": sid,
        "name": name.strip(),
        "aliases": old.get("aliases") or [],
        "tags": old.get("tags") or [],
        "bot": bot,
        "from": str(source or "")[:120],
        "at": time.time(),
    }
    os.makedirs(_LOCAL_DIR, exist_ok=True)
    try:
        with open(_local_path(sid), "wb") as f:
            f.write(data)
    except OSError as exc:
        logger.warning(f"[表情] 本地缓存失败: {exc}")
    ok_img = await _gh_put_text(
        f"{IMG_DIR}/{sid}.txt",
        base64.b64encode(data).decode(),
        f"chore: add sticker {name} ({sid})",
    )
    _collected[sid] = item
    ok_idx = await _save_index()
    if not (ok_img and ok_idx):
        return (
            f"收下了「{name}」，存在本机；云端备份没成功（重启可能丢），"
            f"图片 {ok_img} / 索引 {ok_idx}"
        )
    return f"收下了「{name}」，以后 /发表情 {name} 就能丢出来～"


async def markup_to_message(text: str, bot_id: str = DS_BOT_ID) -> Message | None:
    """把 `【表情:摸鱼】` 标记换成真图消息段；没有标记返回 None。

    标记可以夹在文字中间：文字会拼成一段，图另起一段（富媒体一条只能发图）。
    图找不到时把标记吃掉、只留文字，别把火星文发到群里。
    """
    if bot_id != DS_BOT_ID or ("表情:" not in text and "表情：" not in text):
        return None
    pat = re.compile(r"【\s*表情\s*[:：]\s*([^】]{1,20})\s*】")
    if not pat.search(text):
        return None
    msg = Message()
    buf: list[str] = []
    found = 0
    pos = 0
    for m in pat.finditer(text):
        buf.append(text[pos:m.start()])
        pos = m.end()
        item = find(m.group(1))
        # 一次最多一张：模型偶尔连写两三个标记，全发会刷屏
        got = await sticker_bytes(item) if item and found < 1 else None
        if got:
            lead = "".join(buf).strip()
            if lead:
                msg.append(MessageSegment.text(lead))
                buf = []
            data, fname = got
            msg.append(MessageSegment.file_image(data, fname))
            found += 1
        else:
            buf.append("")  # 图没找到，标记不发出去
    buf.append(text[pos:])
    tail = "".join(buf).strip()
    if tail:
        msg.append(MessageSegment.text(tail))
    return msg if found else None


async def send_sticker(bot: Bot, event: Event, query: str) -> str:
    """命令用：按名字找图并回复一张，返回给用户的结果文本。"""
    item = find(query)
    if not item:
        return f"没找到「{query}」这张表情。/表情列表 看看都有啥～"
    got = await sticker_bytes(item)
    if not got:
        return f"「{query}」的图暂时取不到，换一张试试？"
    data, fname = got
    try:
        await bot.send(event, MessageSegment.file_image(data, fname))
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[表情] 发图失败: {exc}")
        return "图发出去失败了，等会儿再试～"
    return ""


# ------------------------------ 命令 ---------------------------------------

collect_cmd = on_command("收藏表情", aliases={"收表情", "存表情", "表情收藏"}, block=True)
show_cmd = on_command("发表情", aliases={"丢表情", "来张表情"}, block=True)
list_cmd = on_command("表情列表", aliases={"我的表情", "表情库"}, block=True)
fish_cmd = on_command("鱼表情", aliases={"大肥鱼表情", "肥鱼表情"}, block=True)
search_cmd = on_command("表情搜索", aliases={"搜表情", "找表情"}, block=True)


@collect_cmd.handle()
async def _(matcher: Matcher, bot: Bot, event: Event):
    if not _is_ds(event):
        await matcher.finish("收藏表情是 ds 的活儿，喊它～")
    got = await _image_bytes_from_event(event)
    if not got:
        await matcher.finish("回着一张表情包再说「/收藏表情 名字」，我才能收下～")
    data, url = got
    name = _event_text(event) or "未命名"
    name = re.sub(r"^[/／]?\s*(收藏表情|收表情|存表情|表情收藏)\s*", "", name).strip()
    await matcher.finish(await collect(name, data, url))


@show_cmd.handle()
async def _(matcher: Matcher, bot: Bot, event: Event):
    if not _is_ds(event):
        await matcher.finish("发表情找 ds，它那儿才有大肥鱼～")
    q = re.sub(r"^[/／]?\s*(发表情|丢表情|来张表情)\s*", "", _event_text(event)).strip()
    if not q:
        await matcher.finish("说个名字，例：/发表情 摸鱼。/表情列表 看全部～")
    res = await send_sticker(bot, event, q)
    await matcher.finish(res if res else None)


@list_cmd.handle()
async def _(matcher: Matcher, event: Event):
    if not _is_ds(event):
        await matcher.finish("表情库在 ds 那儿，喊它看～")
    if not _loaded:
        await load_collected()
    builtin = "、".join(str(x["name"]) for x in BUILTIN)
    own = "、".join(str(x.get("name") or "") for x in _collected.values()) or "（还没收）"
    await matcher.finish(
        f"情绪表情（{len(BUILTIN)}）：{builtin}\n"
        f"大肥鱼梗图（{len(GALLERY)}）：按情绪收着呢，用「/表情搜索 关键词」找更快，"
        f"比如 /表情搜索 涨价、/表情搜索 认错、/表情搜索 摸鱼\n"
        f"收藏表情：{own}"
    )


@fish_cmd.handle()
async def _(matcher: Matcher, bot: Bot, event: Event):
    if not _is_ds(event):
        await matcher.finish("大肥鱼表情只有 ds 有，喊它～")
    q = re.sub(r"^[/／]?\s*(鱼表情|大肥鱼表情|肥鱼表情)\s*", "", _event_text(event)).strip()
    if not q:
        q = "摸鱼"
    res = await send_sticker(bot, event, q)
    await matcher.finish(res if res else None)


@search_cmd.handle()
async def _(matcher: Matcher, event: Event):
    if not _is_ds(event):
        await matcher.finish("表情搜索是 ds 的活儿，喊它～")
    q = re.sub(r"^[/／]?\s*(表情搜索|搜表情|找表情)\s*", "", _event_text(event)).strip()
    if not q:
        await matcher.finish("给个关键词，例：/表情搜索 涨价、/表情搜索 认错、/表情搜索 摸鱼")
    hits = search(q, limit=10)
    if not hits:
        await matcher.finish(f"没搜到「{q}」相关的表情，换个词试试～")
    lines = []
    for i, it in enumerate(hits, 1):
        kind = "梗图" if it.get("emotion") else ("收藏" if not it.get("builtin") else "表情")
        tag = str(it.get("emotion") or "")
        lines.append(f"{i}. {it.get('name')}（{kind}{'·' + tag if tag else ''}）")
    await matcher.finish(
        f"搜「{q}」找到这些，发哪张就 /发表情 名字：\n" + "\n".join(lines)
    )


get_driver().on_startup(load_collected)
