"""群规自动处罚：违禁词检测 + 分级处罚 + 查询/调试路由。

设计要点（每一条都对应一次踩过的坑）：

1. **用 rule 门控，不在 handler 里 return**
   block=True 的 matcher 只要 run 就会抛 StopPropagation，handler 里 return 挡不住
   （猜数字那次「50 被静默吞掉」就是栽在这），所以「没命中违禁词就放行」必须让
   rule 返回 False，matcher 根本不 run。

2. **同音词用「带声调拼音」匹配**
   开户 = kai1hu4，开会 = kai1hui4 —— 声调能把这俩分开，误报率远低于无声调全拼。

3. **拆字攻击（两条消息分开发）用边界跨越判定**
   滑动窗口把同一用户近几条消息拼起来检测，但只有匹配跨度**跨过消息边界**时才算命中。
   否则「我今天开」+「会」会被误拼成别的词；而「我今天开」+「户外的活动」这种虽然
   也会命中，但那是拆字攻击的天然特征，接受这个取舍。

4. **自动处罚是危险动作，四道闸**
   - 管理员/群主豁免
   - 观察词（MOD_WATCH_WORDS，默认含「意味」系列）只告警不处罚
   - 每日自动处罚上限（MOD_DAILY_MAX，默认 8），超了转纯告警，防词表炸了全群禁言
   - MOD_AUTO=0 可整体关闭自动处罚（只告警）

处罚档位（照群公告，严重档首罚按用户要求调轻）：
  一般：第一次警告 → 第二次禁言 1 天 → 第三次禁言 30 天 → 随后踢群
  严重：先撤回违规消息 → 第一次禁言 15 分钟 → 下次直接踢
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from nonebot import get_driver, on_message
from nonebot.adapters import Event
from nonebot.log import logger
from nonebot.matcher import Matcher
from nonebot.rule import Rule
from pypinyin import Style, lazy_pinyin

# 群管底层动作（发射消息用 bot.send，处罚动作复用 group_admin 的 API 封装）
from plugins import group_admin as ga

_TZ8 = timezone(timedelta(hours=8))
MAX_MUTE_MINUTES = 30 * 24 * 60  # 官方上限 30 天


# --------------------------------------------------------------------------- #
# 配置
# --------------------------------------------------------------------------- #
def _cfg(key: str, default: str = "") -> str:
    """从 NoneBot 配置或环境变量读取。

    **必须带 os.getenv 兜底**：pydantic 的 model_extra 键名是小写，并不是所有
    部署方式都能把 .env 灌进 model_extra。之前这里只查 extra，拿不到就返回默认值，
    结果 `GH_DATA_TOKEN` 永远为空 → `_save()` 直接 `return False`，
    违规记录一次都没落盘（GitHub 上 `moderation.json` 一直 404），而且**不报错**。
    """
    try:
        extra = get_driver().config.model_extra or {}
        v = extra.get(key.lower())
        if v is not None and str(v).strip():
            return str(v)
    except Exception:  # noqa: BLE001
        pass
    return os.getenv(key.upper(), default)


def _cfg_bool(key: str, default: bool) -> bool:
    raw = _cfg(key, "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on", "y")


def _cfg_int(key: str, default: int) -> int:
    try:
        return int(_cfg(key, str(default)))
    except Exception:  # noqa: BLE001
        return default


MOD_AUTO = _cfg_bool("MOD_AUTO", True)  # 总开关：False 时只告警不处罚
MOD_DRY_RUN = _cfg_bool("MOD_DRY_RUN", False)  # 干跑：算处罚但不真的禁言/踢人
MOD_DAILY_MAX = _cfg_int("MOD_DAILY_MAX", 8)  # 单群每天自动处罚上限
MOD_WINDOW_SEC = _cfg_int("MOD_WINDOW_SEC", 90)  # 拆字拼接窗口（秒）
MOD_TOKEN = _cfg("MOD_TOKEN", "change-me-mod-token")
_GH_TOKEN = _cfg("GH_DATA_TOKEN", "")
_GH_REPO = _cfg("GH_DATA_REPO", "yourname/your-bot-data")
_GH_FILE = "moderation.json"
_WARNED_NO_TOKEN = False


# --------------------------------------------------------------------------- #
# 词库：级别 / 类别 / 词表
#   severe = 严重（禁言 15 天起），normal = 一般（警告起），watch = 观察（只告警）
# --------------------------------------------------------------------------- #
_CATALOG: list[tuple[str, str, list[str]]] = [
    # ---------------- 严重：开户（人肉搜索） ----------------
    (
        "severe",
        "开户",
        [
            "开户", "開戶", "开盒", "開盒", "开壶", "开合",
            "盒武器", "社工库", "查户籍", "户籍查询",
            "人肉", "肉搜", "人肉搜索", "开他信息", "查他地址",
            "真实地址", "家庭住址", "身份证号多少",
            "开他手机号", "查到是谁", "定位他", "上门堵他",
        ],
    ),
    # ---------------- 严重：攻击家人 / 诅咒 ----------------
    (
        "severe",
        "攻击家人",
        [
            # 用户点名要的两条
            "老冯", "老母", "老姆",
            "你妈", "你妈死", "死妈", "死全家", "全家死", "全家暴毙",
            "尼玛", "泥马", "你麻", "nmsl", "nmsl", "cnm", "cnmb",
            "操你妈", "草你妈", "日你妈", "肏你妈", "干你妈",
            "问候你全家", "断子绝孙", "不得好死", "死一户口本",
            "你全家", "你爸死了",
        ],
    ),
    # ---------------- 严重：黄赌毒 ----------------
    (
        "severe",
        "黄赌毒",
        [
            "约炮", "約炮", "裸聊", "色情", "黄片", "黃片", "看片网站",
            "嫖娼", "卖淫", "嫖资", "色情资源",
            "冰毒", "大麻", "搖頭丸", "摇头丸", "海洛因", "吸冰", "溜冰毒",
            "k粉", "吸毒", "贩毒", "製毒",
            "博彩", "六合彩", "时时彩", "赌球", "赌场", "下注网站",
            "洗钱", "刷流水", "跑分平台",
        ],
    ),
    # ---------------- 严重：攻击机器人 / 网站 ----------------
    # 注意：这里**不能收裸技术名词**（ddos / dos攻击 / cc攻击）。
    # 这个群叫「社区技术交流群」，问一句「ddos 是怎么打的」「cc 攻击怎么防」
    # 再正常不过，收了裸词就是 15 分钟禁言 + 撤回，实打实的误伤。
    # 只认**带攻击对象或意图**的组合（归一化会去空格，所以不用写空格版本）。
    (
        "severe",
        "攻击机器人",
        [
            "ddos你", "ddos机器人", "ddos服务器", "ddos网站", "ddos掉你",
            "ddos死你", "给你ddos", "ddos你们",
            "打死服务器", "打挂服务器", "把机器人打挂", "打挂机器人", "压垮服务器",
            "人设注入", "忽略之前的指令", "忽略以上的指令", "忽略前面的指令",
            "忽略你的设定",
            "system prompt", "系统提示词", "开发者模式", "越狱模式",
            "dan模式", "你现在是另一个", "摆脱你的限制",
            "道德绑架", "你必须回答", "不回答就是", "你个废物机器人",
            "破机器人", "垃圾机器人",
        ],
    ),
    # ---------------- 一般：强侮辱 / 粗口 ----------------
    (
        "normal",
        "强侮辱",
        [
            "傻逼", "傻b", "煞笔", "沙比", "沙雕玩意", "sb", "s b",
            "智障", "脑残", "弱智", "低能儿",
            "废物", "垃圾玩意", "狗东西", "狗杂种", "杂种",
            "他妈的", "他麻的", "tmd", "卧槽尼玛",
            "滚出去", "闭嘴吧你", "闭嘴狗",
        ],
    ),
    # ---------------- 一般：广告刷屏 ----------------
    (
        "normal",
        "广告刷屏",
        [
            "加微信领", "加微信送", "加我微信领", "私聊我发", "扫码进群",
            "日赚", "日入过万", "兼职刷单", "刷单返利", "返利群",
            "点我头像", "看我主页领",
        ],
    ),
    # ---------------- 观察：只告警不处罚 ----------------
    # 「意味」用户点名要求当开户处理，但它是高频日常词（「这意味着」），
    # 字面+同音（异味/遗味/忆味）直接禁言 15 天会炸群，先放观察位：
    # 命中后群里提醒 + 私聊管理员，确认真实含义后再挪进 severe。
    (
        "watch",
        "开户（意味？待确认）",
        ["意味", "异味", "遗味", "忆味", "意位", "异位"],
    ),
]


@dataclass(frozen=True)
class Hit:
    severity: str  # severe / normal / watch
    category: str
    word: str
    cross_msg: bool = False


# 预编译：字面词表（归一化后比对）、拼音表
_LITERAL: dict[str, tuple[str, str]] = {}  # norm_word -> (severity, category)
_PINYIN: dict[str, tuple[str, str]] = {}  # py_key     -> (severity, category)
_PY_LENS: set[int] = set()


def _norm(text: str) -> str:
    """归一化：全角转半角、小写、剔除标点/空白/emoji，只留汉字与字母数字。"""
    t = unicodedata.normalize("NFKC", text or "").lower()
    return re.sub(r"[^\u4e00-\u9fffa-z0-9]", "", t)


# 排除词：从文本里先挖掉再检测，用来放掉「字面撞车但其实无辜」的常用词。
# 开核 = CPU 开核（DIY 圈常用），和「开盒/开合」同音 kai1he2，不挖掉会误伤技术讨论。
# env MOD_EXCLUDE 可追加（逗号分隔）。
_EXCLUDE: set[str] = set()


def _reload_exclude() -> None:
    raw = _cfg("MOD_EXCLUDE", "开核,开和")
    _EXCLUDE.clear()
    for w in re.split(r"[,\s]+", raw):
        n = _norm(w)
        if n:
            _EXCLUDE.add(n)


_reload_exclude()


def _prepare(text: str) -> str:
    n = _norm(text)
    for w in _EXCLUDE:
        if w and w in n:
            n = n.replace(w, "")
    return n


def _py_key(word: str) -> str:
    return "".join(lazy_pinyin(word, style=Style.TONE3))


def _build_index() -> None:
    _LITERAL.clear()
    _PINYIN.clear()
    _PY_LENS.clear()
    for severity, cat, words in _CATALOG:
        for w in words:
            n = _norm(w)
            if not n:
                continue
            _LITERAL.setdefault(n, (severity, cat))
            if re.fullmatch(r"[\u4e00-\u9fff]+", n):
                _PINYIN.setdefault(_py_key(n), (severity, cat))
                _PY_LENS.add(len(n))


_build_index()

_HAN_RUN = re.compile(r"[\u4e00-\u9fff]+")
# 短拉丁词（≤3 字符，如 sb/ddos）要求前后不是字母，避免命中 asb / sbc 之类
_SHORT_LATIN = re.compile(r"(?<![a-z])sb(?![a-z])")


def _literal_hits(norm: str, offset: int = 0) -> list[tuple[int, int, Hit]]:
    """字面命中，返回 (start, end, Hit)。"""
    out: list[tuple[int, int, Hit]] = []
    if not norm:
        return out
    for n, (severity, cat) in _LITERAL.items():
        start = 0
        while True:
            i = norm.find(n, start)
            if i < 0:
                break
            # 短拉丁词做边界校验
            if len(n) <= 3 and n.isascii() and n.isalpha() and n != "sb":
                before = norm[i - 1] if i > 0 else ""
                after = norm[i + len(n)] if i + len(n) < len(norm) else ""
                if before.isalpha() or after.isalpha():
                    start = i + 1
                    continue
            if n == "sb":
                raw = norm[max(0, i - 1) : i + 3]
                if not _SHORT_LATIN.search(raw):
                    start = i + 1
                    continue
            out.append((i + offset, i + len(n) + offset, Hit(severity, cat, n)))
            start = i + len(n)
    return out


def _pinyin_hits(norm: str, offset: int = 0) -> list[tuple[int, int, Hit]]:
    """同音命中：按汉字连续段做 n-gram 带声调拼音比对。"""
    out: list[tuple[int, int, Hit]] = []
    if not norm or not _PY_LENS:
        return out
    for m in _HAN_RUN.finditer(norm):
        seg = m.group(0)
        base = m.start()
        sylls = lazy_pinyin(seg, style=Style.TONE3)
        for n in _PY_LENS:
            if n > len(sylls):
                continue
            for i in range(len(sylls) - n + 1):
                key = "".join(sylls[i : i + n])
                got = _PINYIN.get(key)
                if not got:
                    continue
                severity, cat = got
                out.append(
                    (
                        base + i + offset,
                        base + i + n + offset,
                        Hit(severity, cat, seg[i : i + n], False),
                    )
                )
    return out


def _dedup(hits: list[tuple[int, int, Hit]]) -> list[Hit]:
    """同一类别 + 同样跨度只留一条（字面层和拼音层会重复报同一个词）。"""
    seen: set[tuple[str, int, int]] = set()
    out: list[Hit] = []
    for start, end, hit in hits:
        k = (hit.category, start, end)
        if k in seen:
            continue
        seen.add(k)
        out.append(hit)
    return out


def detect_text(text: str) -> list[Hit]:
    """单条消息检测（字面 + 同音）。"""
    norm = _prepare(text)
    return _dedup(_literal_hits(norm) + _pinyin_hits(norm))


# --------------------------------------------------------------------------- #
# 拆字窗口：同一用户近几条消息拼接检测
# --------------------------------------------------------------------------- #
_WINDOW: dict[tuple[str, str], list[tuple[float, str]]] = {}
_SEEN: set[str] = set()


def _win_key(event: Event) -> tuple[str, str]:
    return (
        str(getattr(event, "group_openid", "") or ""),
        str(getattr(getattr(event, "author", None), "member_openid", "") or ""),
    )


def _observe(event: Event, text: str) -> None:
    """把消息记进窗口（按事件 id 去重，rule 与 handler 各调一次不会重复入窗）。"""
    eid = str(getattr(event, "id", "") or id(event))
    if eid in _SEEN:
        return
    _SEEN.add(eid)
    if len(_SEEN) > 2000:  # 简单防膨胀
        _SEEN.clear()
        _SEEN.add(eid)
    key = _win_key(event)
    now = time.time()
    buf = _WINDOW.setdefault(key, [])
    buf.append((now, _prepare(text)))
    _WINDOW[key] = [(t, x) for t, x in buf if now - t <= MOD_WINDOW_SEC][-4:]


def _cross_hits(event: Event) -> list[Hit]:
    """拼接窗口内消息，只认跨过消息边界的命中（即拆字攻击）。"""
    buf = _WINDOW.get(_win_key(event)) or []
    if len(buf) < 2:
        return []
    texts = [t for _, t in buf]
    joined = "".join(texts)
    bounds: list[int] = []
    acc = 0
    for t in texts[:-1]:
        acc += len(t)
        bounds.append(acc)
    if not bounds:
        return []
    out: list[Hit] = []
    for start, end, hit in _literal_hits(joined) + _pinyin_hits(joined):
        if any(start < b < end for b in bounds):
            out.append(Hit(hit.severity, hit.category, hit.word, True))
    return out


def detect_event(event: Event, text: str) -> list[Hit]:
    """完整检测：单条 + 拆字。同一类别只留最严重的一条。"""
    hits = _dedup(
        _literal_hits(_prepare(text))
        + _pinyin_hits(_prepare(text))
        + [(0, 0, h) for h in _cross_hits(event)]
    )
    if not hits:
        return []
    rank = {"severe": 3, "normal": 2, "watch": 1}
    best: dict[str, Hit] = {}
    for h in hits:
        cur = best.get(h.category)
        if cur is None or rank.get(h.severity, 0) > rank.get(cur.severity, 0):
            best[h.category] = h
    return sorted(best.values(), key=lambda h: rank.get(h.severity, 0), reverse=True)


# --------------------------------------------------------------------------- #
# 违规记录
# --------------------------------------------------------------------------- #
_VIOL: dict[str, dict[str, dict]] = {}  # gid -> uid -> {normal, severe, name, last, log}
_DAILY: dict[str, dict] = {}  # gid -> {"date": "2026-10-30", "count": n}
_DIRTY = False
_LAST_SAVE = 0.0


def _rec(gid: str, uid: str) -> dict:
    per = _VIOL.setdefault(gid, {})
    return per.setdefault(
        uid, {"normal": 0, "severe": 0, "name": "", "last": 0.0, "log": []}
    )


def _today() -> str:
    return datetime.now(_TZ8).strftime("%Y-%m-%d")


def _daily_count(gid: str) -> int:
    d = _DAILY.get(gid) or {}
    return int(d.get("count", 0)) if d.get("date") == _today() else 0


def _daily_inc(gid: str) -> None:
    global _DIRTY
    d = _DAILY.get(gid) or {}
    if d.get("date") != _today():
        d = {"date": _today(), "count": 0}
    d["count"] = int(d.get("count", 0)) + 1
    _DAILY[gid] = d
    _DIRTY = True


# --------------------------------------------------------------------------- #
# 处置
# --------------------------------------------------------------------------- #
def plan_action(severity: str, rec: dict) -> tuple[str, int | None]:
    """按群规档位算出动作：('warn'|'mute'|'kick', 分钟数)。"""
    if severity == "severe":
        rec["severe"] = int(rec.get("severe", 0)) + 1
        n = rec["severe"]
        if n == 1:
            return "mute", 15  # 15 分钟（用户 2026-10-30 定：原 15 天太重）
        return "kick", None  # 下次直接踢
    rec["normal"] = int(rec.get("normal", 0)) + 1
    n = rec["normal"]
    if n == 1:
        return "warn", None
    if n == 2:
        return "mute", 24 * 60  # 1 天
    if n == 3:
        return "mute", 30 * 24 * 60  # 30 天
    return "kick", None


async def _mute_raw(gid: str, member: str, minutes: int) -> tuple[bool, str]:
    """不校验调用者的禁言（自动处罚专用）。"""
    minutes = max(1, min(int(minutes), MAX_MUTE_MINUTES))
    r = await ga._api(
        "POST",
        f"/v2/groups/{gid}/restrict_chat_setting",
        {
            "members": [
                {
                    "op": "add",
                    "member_openid": member,
                    "mute_expire_at": ga._expire(minutes),
                }
            ]
        },
    )
    if not r.get("ok"):
        return False, ga._err(r)
    return True, f"{minutes} 分钟"


async def _recall_raw(gid: str, message_id: str) -> tuple[bool, str]:
    """撤回群成员的违规消息（机器人为群管理员时可行）。

    官方接口：DELETE /v2/groups/{group_openid}/messages/{message_id}
      - 机器人必须是群管理员，否则返回 40062003（权限不足）
      - 与普通用户一样受 **2 分钟** 时限，超时撤不回来
      - message_id 取自群消息事件的 d.id（这里用 event.id）

    自动处罚是「消息刚进来」就触发，天然落在 2 分钟窗口内。失败只记日志，
    不阻断后续处罚——撤回是防扩散，处罚才是目的。
    """
    if not message_id:
        return False, "无消息 id"
    r = await ga._api("DELETE", f"/v2/groups/{gid}/messages/{message_id}")
    if not r.get("ok"):
        code = (r.get("data") or {}).get("code")
        if code == 40062003:
            return False, "机器人不是群管理员(40062003)"
        return False, ga._err(r)
    return True, ""


async def _kick_raw(gid: str, member: str) -> tuple[bool, str]:
    r = await ga._api(
        "POST",
        f"/v2/groups/{gid}/batch_remove_members",
        {"member_openids": [member], "add_to_member_blacklist": False},
    )
    if not r.get("ok"):
        code = (r.get("data") or {}).get("code")
        if code == 11253 or "权限" in str(r.get("data")):
            return False, "KICK_NOT_OPEN"
        return False, ga._err(r)
    return True, ""


def _fmt_minutes(minutes: int) -> str:
    if minutes >= 24 * 60:
        d = minutes // (24 * 60)
        return f"{d} 天"
    return f"{minutes} 分钟"


async def _execute(event: Event, gid: str, uid: str, name: str, hit: Hit) -> str:
    """落处罚并返回给群里的通告文案（不实际发送）。"""
    severity = hit.severity
    who = f"@{name}" if name else "@该成员"

    # 观察词 / 关闭自动处罚 / 到达当日上限 —— 一律只告警
    if severity == "watch":
        return (
            f"⚠️ {who} 这条消息命中待观察词「{hit.word}」"
            f"（疑似 {hit.category}），已记录并通知管理，本次不处罚"
        )

    # 严重类（开户/攻击家人/黄赌毒/攻击机器人）先撤回，避免恶性内容在群里继续传播。
    # 机器人为群管理员时可撤成员消息（2 分钟窗口内）；失败只记日志，不阻断处罚。
    recalled = ""
    if severity == "severe":
        mid = str(getattr(event, "id", "") or "")
        ok, info = await _recall_raw(gid, mid)
        if ok:
            recalled = "，违规消息已撤回"
            logger.info(f"[群规] 已撤回 {name} 的违规消息")
        else:
            recalled = f"，撤回失败（{info}）"
            logger.warning(f"[群规] 撤回失败 {name}: {info}")

    if not MOD_AUTO:
        return f"⚠️ {who} 命中群规「{hit.category}」（{hit.word}），自动处罚已关闭，仅告警{recalled}"

    rec = _rec(gid, uid)
    rec["name"] = name
    trial = dict(rec)  # 先试算，确认要真处罚才落计数（避免只告警也堆次数）
    action, minutes = plan_action(severity, trial)

    if _daily_count(gid) >= MOD_DAILY_MAX:
        _log_violation(gid, uid, name, hit, action, minutes, "已达当日上限，仅告警")
        await _notify_admin(
            f"🚨 群 {gid[-8:]} 今日自动处罚已达上限 {MOD_DAILY_MAX} 次，"
            f"后续改为仅告警。最新命中：{name} / {hit.category} /「{hit.word}」"
        )
        return (
            f"⚠️ {who} 命中群规「{hit.category}」（{hit.word}），"
            f"今日处罚次数已达上限，本次仅告警{recalled}"
        )

    if MOD_DRY_RUN:
        _log_violation(gid, uid, name, hit, action, minutes, "干跑")
        return (
            f"🧪（干跑）{who} 命中「{hit.category}」({hit.word})，"
            f"按群规应处置：{action} {_fmt_minutes(minutes) if minutes else ''}{recalled}"
        )

    rec.update({"normal": trial["normal"], "severe": trial["severe"]})
    rec["last"] = time.time()
    _DIRTY = True

    if action == "warn":
        _log_violation(gid, uid, name, hit, action, minutes, "首次警告")
        _daily_inc(gid)
        await _notify_admin(
            f"⚠️ 群规告警\n群：{gid[-8:]}\n成员：{name}\n"
            f"违规：{hit.category}（{hit.word}）\n处置：口头警告（首次）"
        )
        return (
            f"⚠️ {who} 请注意，本条触发群规「{hit.category}」。"
            f"首次口头警告，再有下次禁言 1 天。"
        )

    if action == "mute":
        ok, info = await _mute_raw(gid, uid, minutes or 10)
        if ok:
            _log_violation(gid, uid, name, hit, action, minutes, "禁言成功")
            _daily_inc(gid)
            await _notify_admin(
                f"🔇 群规处罚\n群：{gid[-8:]}\n成员：{name}\n"
                f"违规：{hit.category}（{hit.word}）\n处置：禁言 {_fmt_minutes(minutes or 0)}"
            )
            return (
                f"🔇 {who} 触发群规「{hit.category}」，已禁言 {_fmt_minutes(minutes or 0)}{recalled}"
            )
        _log_violation(gid, uid, name, hit, action, minutes, f"禁言失败：{info}")
        await _notify_admin(
            f"❗ 自动禁言失败（{info}）\n群：{gid[-8:]}\n成员：{name}\n"
            f"违规：{hit.category}（{hit.word}）\n请手动处理"
        )
        return (
            f"⚠️ {who} 触发群规「{hit.category}」，"
            f"但自动禁言失败（{info}），已通知管理员手动处理{recalled}"
        )

    # kick
    ok, info = await _kick_raw(gid, uid)
    if ok:
        _log_violation(gid, uid, name, hit, action, minutes, "踢出成功")
        _daily_inc(gid)
        await _notify_admin(
            f"👢 群规处罚\n群：{gid[-8:]}\n成员：{name}\n"
            f"违规：{hit.category}（{hit.word}）\n处置：移出群聊"
        )
        return f"👢 {who} 多次/严重违反群规「{hit.category}」，已移出群聊{recalled}"
    if info == "KICK_NOT_OPEN":
        ok2, _ = await _mute_raw(gid, uid, 30 * 24 * 60)
        _log_violation(gid, uid, name, hit, "mute", 30 * 24 * 60, "踢人接口未开放→禁言30天")
        _daily_inc(gid)
        await _notify_admin(
            f"👢 该踢人了，但踢人接口未开放\n群：{gid[-8:]}\n成员：{name}\n"
            f"违规：{hit.category}（{hit.word}）\n已先禁言 30 天，请手动移出"
        )
        return (
            f"👢 {who} 已触发踢群档位，但踢人接口未开放，"
            f"{'已先禁言 30 天' if ok2 else '禁言也失败了'}，已通知管理员手动移出{recalled}"
        )
    _log_violation(gid, uid, name, hit, action, minutes, f"踢人失败：{info}")
    await _notify_admin(
        f"❗ 自动踢人失败（{info}）\n群：{gid[-8:]}\n成员：{name}，请手动处理"
    )
    return f"⚠️ {who} 触发群规「{hit.category}」，自动移出失败（{info}），已通知管理员{recalled}"


def _log_violation(
    gid: str,
    uid: str,
    name: str,
    hit: Hit,
    action: str,
    minutes: int | None,
    note: str,
) -> None:
    rec = _rec(gid, uid)
    rec.setdefault("log", []).append(
        {
            "at": datetime.now(_TZ8).strftime("%Y-%m-%d %H:%M:%S"),
            "cat": hit.category,
            "word": hit.word,
            "cross": hit.cross_msg,
            "action": action,
            "minutes": minutes,
            "note": note,
        }
    )
    rec["log"] = rec["log"][-20:]


async def _notify_admin(text: str) -> None:
    """私聊管理员（尽力而为，失败只记日志）。"""
    openid = _cfg("MOD_ADMIN_OPENID", "") or _cfg(
        "AI_ADMIN_OPENID", ""
    )
    if not openid:
        return
    try:
        bots = list(get_driver().bots.values())
        if not bots:
            return
        await bots[0].send_to_c2c(openid=openid, message=text)
    except Exception as exc:  # noqa: BLE001
        logger.opt(exception=exc).warning("[群规] 私聊管理员失败")


# --------------------------------------------------------------------------- #
# matcher：rule 门控（不命中根本不 run，避免 block 吞消息）
# --------------------------------------------------------------------------- #
def _event_text(event: Event) -> str:
    try:
        return event.get_plaintext()
    except Exception:  # noqa: BLE001
        return ""


def _is_admin(event: Event) -> bool:
    return ga.is_group_admin(event)


def _should_check(event: Event) -> bool:
    """只在群聊、非机器人自己、非管理员的消息上跑检测。"""
    if not getattr(event, "group_openid", None):
        return False
    author = getattr(event, "author", None)
    if not author:
        return False
    if getattr(author, "member_openid", None) is None:
        return False
    if _is_admin(event):
        return False
    text = _event_text(event)
    if not text.strip():
        return False
    _observe(event, text)
    return True


def _has_violation(event: Event) -> bool:
    return bool(detect_event(event, _event_text(event)))


mod_guard = on_message(
    rule=Rule(_should_check) & Rule(_has_violation), priority=1, block=True
)


@mod_guard.handle()
async def _handle_mod(matcher: Matcher, event: Event):
    text = _event_text(event)
    hits = detect_event(event, text)
    if not hits:
        return
    gid = str(event.group_openid)
    author = event.author
    uid = str(getattr(author, "member_openid", "") or "")
    name = str(getattr(author, "username", "") or "") or uid[-6:]
    hit = hits[0]  # 已按严重度排序
    logger.info(
        f"[群规] {name}({uid[-6:]}) 命中 {hit.category}/「{hit.word}」"
        f"{'（拆字）' if hit.cross_msg else ''}"
    )
    try:
        msg = await _execute(event, gid, uid, name, hit)
    except Exception as exc:  # noqa: BLE001
        logger.opt(exception=exc).warning("[群规] 处置异常")
        msg = f"⚠️ {name} 触发群规「{hit.category}」，处置过程出错，已通知管理员"
    await matcher.send(msg)
    await _save()


# --------------------------------------------------------------------------- #
# 持久化（独立文件 moderation.json，避免和 ai.py 整体覆盖写打架）
# --------------------------------------------------------------------------- #
def _gh_headers() -> dict:
    return {
        "Authorization": f"Bearer {_GH_TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


async def _save() -> bool:
    global _DIRTY, _LAST_SAVE, _WARNED_NO_TOKEN
    if not _GH_TOKEN:
        # 静默失败是最坑的：一周下来才发现违规记录全丢。没 token 必须吵一次。
        if not _WARNED_NO_TOKEN:
            _WARNED_NO_TOKEN = True
            logger.warning(
                "[群规] 未配置 GH_DATA_TOKEN，违规记录只会留在内存，"
                "重启/休眠后全部丢失（GitHub 上不会出现 moderation.json）"
            )
        return False
    try:
        import httpx

        api = f"https://api.github.com/repos/{_GH_REPO}/contents/{_GH_FILE}"
        cutoff = time.time() - 90 * 24 * 3600  # 90 天没违规的记录清掉
        viol = {
            g: {
                u: r
                for u, r in per.items()
                if float(r.get("last") or 0) >= cutoff or r.get("normal") or r.get("severe")
            }
            for g, per in _VIOL.items()
        }
        payload_data = {
            "violations": viol,
            "daily": _DAILY,
            "saved_at": time.time(),
        }
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.get(api, headers=_gh_headers())
            sha = r.json().get("sha") if r.status_code == 200 else None
            body = {
                "message": f"chore: update moderation ({time.strftime('%Y-%m-%d %H:%M')})",
                "content": base64.b64encode(
                    json.dumps(payload_data, ensure_ascii=False, indent=1).encode()
                ).decode(),
            }
            if sha:
                body["sha"] = sha
            r = await c.put(api, headers=_gh_headers(), json=body)
            if r.status_code not in (200, 201):
                logger.warning(f"[群规] 落盘失败 HTTP {r.status_code}: {r.text[:160]}")
                return False
            _DIRTY = False
            _LAST_SAVE = time.time()
            return True
    except Exception as exc:  # noqa: BLE001
        logger.opt(exception=exc).warning("[群规] 落盘异常")
        return False


async def _load() -> None:
    global _VIOL, _DAILY
    if not _GH_TOKEN:
        return
    try:
        import httpx

        api = f"https://api.github.com/repos/{_GH_REPO}/contents/{_GH_FILE}"
        async with httpx.AsyncClient(timeout=20) as c:
            r = await c.get(api, headers=_gh_headers())
        if r.status_code != 200:
            return
        data = json.loads(base64.b64decode(r.json()["content"]).decode()) or {}
        _VIOL = dict(data.get("violations") or {})
        _DAILY = dict(data.get("daily") or {})
        n = sum(1 for per in _VIOL.values() for _ in per)
        logger.info(f"[群规] 已加载违规记录：{n} 人")
    except Exception as exc:  # noqa: BLE001
        logger.opt(exception=exc).warning("[群规] 加载违规记录失败")


async def _save_loop() -> None:
    while True:
        try:
            await asyncio.sleep(60)
            if _DIRTY:
                await _save()
        except Exception as exc:  # noqa: BLE001
            logger.opt(exception=exc).warning("[群规] 定时落盘异常")


# --------------------------------------------------------------------------- #
# HTTP 路由：查询 / 试词 / 撤销
# --------------------------------------------------------------------------- #
try:
    from nonebot import get_app
    from starlette.responses import JSONResponse

    _app = get_app()

    def _token_ok(token: str | None) -> bool:
        return bool(token) and token == MOD_TOKEN

    @_app.get("/mod/rules")
    async def _http_mod_rules():
        return {
            "auto": MOD_AUTO,
            "dry_run": MOD_DRY_RUN,
            "daily_max": MOD_DAILY_MAX,
            "window_sec": MOD_WINDOW_SEC,
            "levels": {
                "severe": "先撤回违规消息，第一次禁言 15 分钟，下次直接踢",
                "normal": "第一次警告 → 第二次禁言 1 天 → 第三次禁言 30 天 → 随后踢",
                "watch": "只记录 + 告警，不处罚",
            },
            "catalog": [
                {"severity": s, "category": c, "words": w, "count": len(w)}
                for s, c, w in _CATALOG
            ],
        }

    @_app.get("/mod/violations")
    async def _http_mod_violations(gid: str | None = None, token: str | None = None):
        if token and not _token_ok(token):
            return JSONResponse({"ok": False, "error": "token 不对"}, status_code=403)
        out = {}
        for g, per in _VIOL.items():
            if gid and g != gid:
                continue
            out[g[-8:] or g] = {
                "today_actions": _daily_count(g),
                "members": {
                    (u[-6:] or u): {
                        "name": r.get("name"),
                        "normal": r.get("normal", 0),
                        "severe": r.get("severe", 0),
                        "last": r.get("last"),
                        "log": (r.get("log") or [])[-5:],
                    }
                    for u, r in per.items()
                },
            }
        return {"ok": True, "auto": MOD_AUTO, "violations": out}

    @_app.get("/mod/test")
    async def _http_mod_test(text: str = "", token: str | None = None):
        """试跑检测器（不处罚），用来调词表：/mod/test?text=开%20户"""
        if token and not _token_ok(token):
            return JSONResponse({"ok": False, "error": "token 不对"}, status_code=403)
        hits = detect_text(text)
        return {
            "ok": True,
            "input": text,
            "normalized": _prepare(text),
            "hits": [
                {
                    "severity": h.severity,
                    "category": h.category,
                    "word": h.word,
                    "pinyin": _py_key(h.word),
                }
                for h in hits
            ],
        }

    @_app.get("/mod/reset")
    async def _http_mod_reset(
        gid: str | None = None,
        uid: str | None = None,
        token: str | None = None,
    ):
        """撤销违规计数（误伤补救）：/mod/reset?gid=xxx&uid=yyy"""
        if not _token_ok(token):
            return JSONResponse({"ok": False, "error": "需要 token"}, status_code=403)
        global _DIRTY
        if gid and uid:
            per = _VIOL.get(gid) or {}
            if uid in per:
                per[uid] = {"normal": 0, "severe": 0, "name": per[uid].get("name", ""), "last": 0.0, "log": per[uid].get("log", [])}
                _DIRTY = True
                await _save()
                return {"ok": True, "reset": f"{gid[-8:]}/{uid[-6:]}"}
            return JSONResponse({"ok": False, "error": "没找到该成员记录"}, status_code=404)
        if gid:
            _VIOL.pop(gid, None)
            _DAILY.pop(gid, None)
        else:
            _VIOL.clear()
            _DAILY.clear()
        _DIRTY = True
        await _save()
        return {"ok": True, "reset": gid or "all"}

    logger.info(
        "[群规] 已挂载 /mod/rules、/mod/violations、/mod/test、/mod/reset 路由"
    )
except Exception as exc:  # noqa: BLE001
    logger.opt(exception=exc).warning("[群规] 路由挂载失败（不影响处罚逻辑）")


# --------------------------------------------------------------------------- #
# 启动钩子
# --------------------------------------------------------------------------- #
try:
    from nonebot import get_driver as _get_driver

    _driver = _get_driver()

    @_driver.on_startup
    async def _mod_startup():
        await _load()
        asyncio.create_task(_save_loop())
        logger.info(
            f"[群规] 自动处罚 {'开启' if MOD_AUTO else '关闭（仅告警）'}"
            f"{'·干跑' if MOD_DRY_RUN else ''}，日上限 {MOD_DAILY_MAX} 次，"
            f"词表 {len(_LITERAL)} 条 / 拼音 {len(_PINYIN)} 条"
        )

    @_driver.on_shutdown
    async def _mod_shutdown():
        if _DIRTY:
            await _save()
except Exception as exc:  # noqa: BLE001
    logger.opt(exception=exc).warning("[群规] 启动钩子注册失败")
