"""群管插件：禁言 / 解禁 / 查询禁言 / 撤回消息 / 踢人。

权限模型（双保险，缺一不可触发）：
  1) 事件自带的群角色 event.author.member_role ∈ {admin, owner}；
  2) .env 里 GROUP_ADMINS 配置的 openid 白名单（额外授权通道）。
非管理员调用一律拒绝，不落到任何 API。

所有能力同时暴露为 AI（function-calling）可调用的工具（见 ai.py 的 _run_tool 分发）。
底层走 QQ 群机器人 v2 开放 API，复用适配器的 access_token 与 API base。
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

import httpx
from nonebot import get_bot, on_command
from nonebot.adapters import Event
from nonebot.matcher import Matcher

MAX_MUTE_MINUTES = 30 * 24 * 60  # 官方上限：最大禁言 30 天
_TZ8 = timezone(timedelta(hours=8))


# --------------------------------------------------------------------------- #
# 配置读取（.env 由 pydantic 加载，不进 os.environ，须从 driver.config 取）
# --------------------------------------------------------------------------- #
def _cfg(key: str, default: str = "") -> str:
    try:
        from nonebot import get_driver

        extra = get_driver().config.model_extra or {}
        v = extra.get(key.lower())
        return default if v is None else str(v)
    except Exception:  # noqa: BLE001
        return default


def _admin_openids() -> set[str]:
    raw = _cfg("GROUP_ADMINS", "")
    return {x.strip() for x in re.split(r"[,\s]+", raw) if x.strip()}


def _default_minutes() -> int:
    try:
        return max(1, int(_cfg("GROUP_MUTE_DEFAULT_MINUTES", "10")))
    except Exception:  # noqa: BLE001
        return 10


# --------------------------------------------------------------------------- #
# 权限 & 解析辅助
# --------------------------------------------------------------------------- #
def _role_of(event: Event) -> str | None:
    return getattr(getattr(event, "author", None), "member_role", None)


def is_group_admin(event: Event) -> bool:
    """调用者是否是群管理员/群主，或命中 .env 白名单。"""
    try:
        uid = event.get_user_id()
    except Exception:  # noqa: BLE001
        uid = None
    if uid and uid in _admin_openids():
        return True
    return _role_of(event) in ("admin", "owner")


def _guard(event: Event) -> tuple[str | None, str | None]:
    """返回 (group_openid, None) 放行；(None, 拒绝文案) 拦截。"""
    if not is_group_admin(event):
        return None, "⛔ 只有群管理员/群主能使用群管功能哦"
    gid = getattr(event, "group_openid", None)
    if not gid:
        return None, "这个功能只能在群里用～"
    return gid, None


def _plain_text(event: Event) -> str:
    try:
        msg = event.get_message()
    except Exception:  # noqa: BLE001
        return ""
    return "".join(str(seg.data.get("text", "")) for seg in msg if seg.type == "text")


def at_openid(event: Event) -> str | None:
    """取消息里第一个被 @ 的成员 openid（跳过 @机器人自己）。

    注意段类型差异：群里 @机器人 是 group_mention_user 段（字段 member_openid、is_you=True），
    而 @其他成员 是 mention_user 段（字段 user_id）——两种都要认，否则抓不到目标。
    """
    try:
        msg = event.get_message()
    except Exception:  # noqa: BLE001
        return None
    for seg in msg:
        data = seg.data or {}
        if seg.type == "group_mention_user":
            if data.get("is_you"):
                continue
            return data.get("member_openid") or data.get("id")
        if seg.type == "mention_user":
            return data.get("user_id") or data.get("member_openid")
    return None


def _minutes(text: str, default: int) -> int:
    """解析禁言时长（分钟）。支持 1m/1h/1d、30分钟/1小时/7天/一个月、纯数字(按分钟)。"""
    t = text or ""
    m = re.search(r"(\d+)\s*([mhd])", t, re.I)
    if m:
        mult = {"m": 1, "h": 60, "d": 1440}[m.group(2).lower()]
        return max(1, min(int(m.group(1)) * mult, MAX_MUTE_MINUTES))
    m = re.search(r"(\d+)\s*(分钟|小时|天|个月)", t)
    if m:
        mult = {"分钟": 1, "小时": 60, "天": 1440, "个月": 43200}[m.group(2)]
        return max(1, min(int(m.group(1)) * mult, MAX_MUTE_MINUTES))
    m = re.search(r"(\d+)", t)
    if m:
        return max(1, min(int(m.group(1)), MAX_MUTE_MINUTES))
    return default


def _expire(minutes: int) -> str:
    """禁言到期时间（RFC3339，+08:00）。"""
    return (datetime.now(_TZ8) + timedelta(minutes=minutes)).strftime(
        "%Y-%m-%dT%H:%M:%S+08:00"
    )


def _reply_message_id(event: Event) -> str | None:
    reply = getattr(event, "reply", None)
    if not reply:
        return None
    for attr in ("message_id", "id", "msg_id"):
        v = getattr(reply, attr, None)
        if v:
            return str(v)
    return None


# --------------------------------------------------------------------------- #
# 底层 API：复用适配器 access_token + API base
# --------------------------------------------------------------------------- #
async def _api(method: str, path: str, json_body: dict | None = None) -> dict:
    bot = get_bot()
    headers = await bot.get_authorization_header()
    base = str(bot.adapter.get_api_base()).rstrip("/")
    url = base + path
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.request(method, url, headers=headers, json=json_body)
    if resp.status_code >= 400:
        try:
            data = resp.json()
        except Exception:  # noqa: BLE001
            data = {"raw": resp.text[:200]}
        return {"ok": False, "status": resp.status_code, "data": data}
    if resp.status_code == 204 or not resp.content:
        return {"ok": True, "data": {}}
    try:
        return {"ok": True, "data": resp.json()}
    except Exception:  # noqa: BLE001
        return {"ok": True, "data": {}}


def _err(r: dict) -> str:
    d = r.get("data") or {}
    code = d.get("code")
    msg = d.get("message") or d.get("raw") or ""
    tail = f"{code} {msg}".strip()
    return f"HTTP {r.get('status')} {tail}".strip()


# --------------------------------------------------------------------------- #
# 群管动作（指令与 AI 工具共用；内部再做一次权限校验兜底）
# --------------------------------------------------------------------------- #
async def do_mute(event: Event, target: str | None = None, minutes: int | None = None) -> str:
    gid, err = _guard(event)
    if err:
        return err
    if not target:
        target = at_openid(event)
    if not target:
        return "要 @ 上想禁言的成员，比如「禁言 @某人 1」"
    if minutes is None:
        minutes = _minutes(_plain_text(event), _default_minutes())
    try:
        minutes = max(1, min(int(minutes), MAX_MUTE_MINUTES))
    except Exception:  # noqa: BLE001
        minutes = _default_minutes()
    r = await _api(
        "POST",
        f"/v2/groups/{gid}/restrict_chat_setting",
        {"members": [{"op": "add", "member_openid": target, "mute_expire_at": _expire(minutes)}]},
    )
    if not r["ok"]:
        return "禁言失败：" + _err(r) + "（要确认机器人已经是本群管理员）"
    return f"✅ 已禁言 {minutes} 分钟"


async def do_unmute(event: Event, target: str | None = None) -> str:
    gid, err = _guard(event)
    if err:
        return err
    if not target:
        target = at_openid(event)
    if not target:
        return "要 @ 上想解除禁言的成员"
    r = await _api(
        "POST",
        f"/v2/groups/{gid}/restrict_chat_setting",
        {"members": [{"op": "del", "member_openid": target, "mute_expire_at": ""}]},
    )
    if not r["ok"]:
        return "解禁失败：" + _err(r)
    return "✅ 已解除禁言"


async def do_mute_list(event: Event) -> str:
    gid, err = _guard(event)
    if err:
        return err
    r = await _api("GET", f"/v2/groups/{gid}/restrict_chat_setting")
    if not r["ok"]:
        return "查询失败：" + _err(r)
    data = r.get("data") or {}
    mode = (data.get("global_rule") or {}).get("mode", "none")
    members = data.get("members") or []
    if mode == "always":
        head = "当前全员禁言中"
    elif mode == "none":
        head = "当前未开启全员禁言"
    else:
        head = f"全员禁言模式：{mode}"
    if not members:
        return f"{head}，暂无成员被禁言"
    lines = [head + f"，被禁言成员 {len(members)} 人："]
    for m in members[:20]:
        exp = m.get("mute_expire_at") or m.get("expire_at") or "?"
        lines.append(f"· {m.get('username') or m.get('member_openid')} 至 {exp}")
    return "\n".join(lines)


async def do_recall(event: Event, message_id: str | None = None) -> str:
    gid, err = _guard(event)
    if err:
        return err
    mid = message_id or _reply_message_id(event) or getattr(event, "id", None)
    if not mid:
        return "没找到要撤回的消息（可以回复某条消息再撤回）"
    r = await _api("DELETE", f"/v2/groups/{gid}/messages/{mid}")
    if not r["ok"]:
        code = (r.get("data") or {}).get("code")
        if code == 40062003:
            return "撤回失败：机器人不是群管理员（40062003）"
        return "撤回失败：" + _err(r) + "（需管理员身份，且消息发出未超过 2 分钟）"
    return "✅ 已撤回"


async def do_kick(event: Event, target: str | None = None, blacklist: bool = False) -> str:
    gid, err = _guard(event)
    if err:
        return err
    if not target:
        target = at_openid(event)
    if not target:
        return "要 @ 上想移出的成员"
    r = await _api(
        "POST",
        f"/v2/groups/{gid}/batch_remove_members",
        {"member_openids": [target], "add_to_member_blacklist": bool(blacklist)},
    )
    if not r["ok"]:
        code = (r.get("data") or {}).get("code")
        if code == 11253 or "权限" in str(r.get("data")):
            return "踢人功能暂未开放（该接口还在内测，需要平台授权）"
        return "移出失败：" + _err(r)
    return "✅ 已移出该成员"


# --------------------------------------------------------------------------- #
# 斜杠指令
# --------------------------------------------------------------------------- #
mute_cmd = on_command("禁言", block=True, aliases={"mute", "闭嘴"})
unmute_cmd = on_command("解禁", block=True, aliases={"unmute", "取消禁言"})
mutelist_cmd = on_command("禁言列表", block=True, aliases={"禁言状态", "muteList"})
recall_cmd = on_command("撤回", block=True, aliases={"recall"})
kick_cmd = on_command("踢人", block=True, aliases={"kick", "移出群"})


@mute_cmd.handle()
async def _(matcher: Matcher, event: Event):
    gid, err = _guard(event)
    if err:
        await matcher.finish(err)
        return
    target = at_openid(event)
    if not target:
        await matcher.finish("要 @ 上想禁言的成员，比如「禁言 @某人 1」")
        return
    minutes = _minutes(_plain_text(event), _default_minutes())
    await matcher.finish(await do_mute(event, target, minutes))


@unmute_cmd.handle()
async def _(matcher: Matcher, event: Event):
    gid, err = _guard(event)
    if err:
        await matcher.finish(err)
        return
    target = at_openid(event)
    if not target:
        await matcher.finish("要 @ 上想解除禁言的成员")
        return
    await matcher.finish(await do_unmute(event, target))


@mutelist_cmd.handle()
async def _(matcher: Matcher, event: Event):
    await matcher.finish(await do_mute_list(event))


@recall_cmd.handle()
async def _(matcher: Matcher, event: Event):
    await matcher.finish(await do_recall(event))


@kick_cmd.handle()
async def _(matcher: Matcher, event: Event):
    gid, err = _guard(event)
    if err:
        await matcher.finish(err)
        return
    target = at_openid(event)
    if not target:
        await matcher.finish("要 @ 上想移出的成员")
        return
    blacklist = "拉黑" in _plain_text(event)
    await matcher.finish(await do_kick(event, target, blacklist))
