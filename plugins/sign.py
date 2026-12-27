"""签到插件：绑定社区账号 + 每日签到（连签加分）。

绑定流程（不碰密码，防泄露）：
  1) QQ 里发  /绑定 <社区账号> <QQ号>   → 机器人记录申请
  2) 去 example.com/user 登录，在「账号绑定卡」把 QQ 号填成同样的号码，
     然后生成 QQ 绑定码（8 位）
  3) QQ 里发  /绑定 <绑定码>            → 机器人兑换绑定码，校验
     「站点资料里的 QQ 号」与「刚才在机器人里报的 QQ 号」一致才算鉴权通过

签到链路：
  /签到     → 用绑定的 token 调 Supabase RPC do_sign_in()（首日5分、连签+1/天、满7天+10、单日封顶20）
  /我的     → my_sign_status() + ai_my_rank()
  /签到统计 → sign_stats()（全站今日/昨日/7日连签人数）
  /解绑     → 删除绑定关系

数据存放：GitHub 私有仓库的 qq_bindings.json（PaaS 容器 容器重启会丢本地文件，放 GitHub 持久可靠）
  - 会话键 "g<群id>_<用户id>" / "c<用户id>" → {"username", "token", "qq", "bound_at"}
  - "_pending" → 进行中的绑定申请 {会话键: {"username", "qq", "created_at"}}
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import time

import httpx
import nonebot
from nonebot import on_command
from nonebot.adapters import Bot, Event
from nonebot.log import logger
from nonebot.matcher import Matcher


def _cfg(key: str, default: str = "") -> str:
    try:
        extra = nonebot.get_driver().config.model_extra or {}
        val = extra.get(key.lower())
        if val is not None:
            return val
    except Exception:  # noqa: BLE001
        pass
    return os.getenv(key.upper(), default)


SUPABASE_URL = _cfg("SUPABASE_URL", "").rstrip("/")
SUPABASE_ANON = _cfg("SUPABASE_ANON", "")
GH_TOKEN = _cfg("GH_DATA_TOKEN", "")
GH_DATA_REPO = _cfg("GH_DATA_REPO", "yourname/your-bot-data")
GH_DATA_FILE = "qq_bindings.json"

SITE_HINT = "example.com/user"
PENDING_KEY = "_pending"
# 站点发的长期续签凭据（qq-bind renew 用），存在 GitHub 私有仓库里
BIND_SECRET_KEY = "bind_secret"

# 同一时刻只允许一个 GitHub 写操作，避免 sha 冲突
_WRITE_LOCK = asyncio.Lock()


# ---------------------------------------------------------------- GitHub 数据仓库（绑定关系存储）

async def _gh_read_bindings() -> dict:
    """读取绑定表。失败返回空 dict。"""
    if not GH_TOKEN:
        return {}
    api = f"https://api.github.com/repos/{GH_DATA_REPO}/contents/{GH_DATA_FILE}"
    headers = {"Authorization": f"Bearer {GH_TOKEN}", "Accept": "application/vnd.github+json"}
    try:
        async with httpx.AsyncClient(timeout=20) as c:
            r = await c.get(api, headers=headers)
        if r.status_code == 200:
            content = base64.b64decode(r.json()["content"]).decode("utf-8")
            return json.loads(content)
    except Exception as exc:  # noqa: BLE001
        logger.opt(exception=exc).warning("读取绑定表失败")
    return {}


async def _gh_write_bindings(data: dict) -> bool:
    """写回绑定表（自动带 sha）。网络/接口异常都返回 False，由调用方降级提示。"""
    if not GH_TOKEN:
        return False
    api = f"https://api.github.com/repos/{GH_DATA_REPO}/contents/{GH_DATA_FILE}"
    headers = {"Authorization": f"Bearer {GH_TOKEN}", "Accept": "application/vnd.github+json"}
    try:
        async with httpx.AsyncClient(timeout=30) as c:
            sha = None
            r = await c.get(api, headers=headers)
            if r.status_code == 200:
                sha = r.json().get("sha")
            content = base64.b64encode(
                json.dumps(data, ensure_ascii=False, indent=1).encode("utf-8")
            ).decode()
            payload = {
                "message": f"chore: update qq_bindings ({time.strftime('%Y-%m-%d %H:%M')})",
                "content": content,
            }
            if sha:
                payload["sha"] = sha
            r = await c.put(api, headers=headers, json=payload)
            if r.status_code in (200, 201):
                return True
            logger.warning(f"写绑定表失败 HTTP {r.status_code}: {r.text[:200]}")
    except Exception as exc:  # noqa: BLE001
        logger.opt(exception=exc).warning("写绑定表异常")
    return False


# ---------------------------------------------------------------- 社区 / Supabase 调用

async def _qq_exchange(code: str) -> tuple[bool, dict]:
    """用绑定码换用户 JWT（调 qq-bind 边缘函数）。返回 (ok, data)。

    want_secret=True 让站点顺手发一个长期续签凭据（bind_secret）：
    老版本函数会忽略这个字段，所以新旧都能跑。
    """
    if not SUPABASE_URL or not SUPABASE_ANON:
        return False, {"msg": "签到服务未配置（缺少 SUPABASE_URL / SUPABASE_ANON）"}
    url = f"{SUPABASE_URL}/functions/v1/qq-bind"
    headers = {"apikey": SUPABASE_ANON, "Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.post(url, headers=headers,
                             json={"action": "exchange", "code": code, "want_secret": True})
        d = r.json()
    except Exception as exc:  # noqa: BLE001
        return False, {"msg": f"接口异常：{exc}"}
    if isinstance(d, dict) and d.get("ok") is False:
        return False, d
    if isinstance(d, dict) and d.get("token"):
        return True, d
    return False, {"msg": "兑换失败"}


async def _qq_renew(secret: str) -> tuple[bool, dict]:
    """用长期凭据换新 JWT（qq-bind 的 renew action）。"""
    if not SUPABASE_URL or not SUPABASE_ANON:
        return False, {"msg": "签到服务未配置"}
    url = f"{SUPABASE_URL}/functions/v1/qq-bind"
    headers = {"apikey": SUPABASE_ANON, "Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=20) as c:
            r = await c.post(url, headers=headers,
                             json={"action": "renew", "secret": secret})
        d = r.json()
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"续签请求异常：{exc}")
        return False, {"msg": f"接口异常：{exc}"}
    if isinstance(d, dict) and d.get("ok") is False:
        return False, d
    if isinstance(d, dict) and d.get("token"):
        return True, d
    return False, {"msg": "续签失败"}


async def _auto_renew(qq_id: str) -> str | None:
    """token 过期时用 bind_secret 续一张新的，成功返回新 token。

    失败一律返回 None（调用方退回「请重新绑定」提示），不抛异常。
    """
    async with _WRITE_LOCK:
        data = await _gh_read_bindings()
        bind = data.get(qq_id)
        if not isinstance(bind, dict):
            return None
        secret = bind.get(BIND_SECRET_KEY)
        if not secret:
            return None
        ok, d = await _qq_renew(secret)
        if not ok or not d.get("token"):
            logger.info(f"续签失败（{qq_id}）：{d.get('msg')}")
            return None
        token = d["token"]
        bind["token"] = token
        exp = _jwt_exp(token)
        if exp:
            bind["token_exp"] = exp
        bind["renewed_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        data[qq_id] = bind
        if not await _gh_write_bindings(data):
            # 写不进去不影响这次使用，下次会再续一次
            logger.warning(f"续签成功但写回失败（{qq_id}）")
        return token


def _jwt_exp(token: str) -> int | None:
    """取 JWT 的过期时间戳（秒）。读不出来返回 None，别抛异常影响主流程。"""
    try:
        seg = str(token or "").split(".")[1]
        seg += "=" * (-len(seg) % 4)
        exp = json.loads(base64.urlsafe_b64decode(seg)).get("exp")
        return int(exp) if exp else None
    except Exception:  # noqa: BLE001
        return None


def _expire_hint(site_hint: str, days: int | None = None) -> str:
    """登录态失效的统一引导。站点 JWT 7 天过期，这是常态不是故障。"""
    ago = f"（已经过期 {days} 天了）" if days else ""
    return (
        f"登录态过期了{ago}。站点登录凭证只有 7 天，到期就得换一张。\n"
        f"去 {site_hint} 的「账号绑定卡」点「生成 QQ 绑定码」，把 8 位码发我：\n"
        f"/绑定 <码>\n"
        f"这次不用再报账号和 QQ 号，码里带着。"
    )


async def _fkd_rpc(fn: str, token: str, body: dict | None = None,
                   qq_id: str = "") -> tuple[bool, dict]:
    """调 Supabase RPC。

    成功/失败有三层判定，别再只看 body.ok：
      1) HTTP 状态码 >= 400（401/403 基本就是 JWT 过期）
      2) body.ok is False（站点业务错误，HTTP 200）
      3) body 里带 code / error（PostgREST 的 PGRST3xx、PG 的 42501 等）
    失败时给 dict 补 http / expired 两个字段，调用方按需提示。
    传了 qq_id 且判定为过期时，会拿 bind_secret 自动续一张并重试一次。
    """
    if not SUPABASE_URL or not SUPABASE_ANON:
        return False, {"msg": "签到服务未配置"}
    url = f"{SUPABASE_URL}/rest/v1/rpc/{fn}"
    headers = {
        "apikey": SUPABASE_ANON,
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    try:
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.post(url, headers=headers, json=body or {})
        d = r.json()
    except Exception as exc:  # noqa: BLE001
        return False, {"msg": f"接口异常：{exc}"}
    if not isinstance(d, dict):
        d = {"data": d}
    if r.status_code < 400 and d.get("ok") is not False and not d.get("code") and not d.get("error"):
        return True, d

    msg = (
        d.get("msg")
        or d.get("message")
        or d.get("error")
        or f"HTTP {r.status_code}"
    )
    out = dict(d)
    out["msg"] = msg
    out["http"] = r.status_code
    code = str(d.get("code") or "")
    low = str(msg).lower()
    jwt_like = (
        code in ("PGRST301", "PGRST302", "PGRST303")
        or "jwt" in low
        or "expired" in low
    )
    # 403 也可能是 RLS 权限不足（42501），别一律当过期满世界提示重新绑定
    if jwt_like or (r.status_code == 401 and code != "42501"):
        out["expired"] = True
        if qq_id:
            fresh = await _auto_renew(qq_id)
            if fresh and fresh != token:
                logger.info(f"{fn} 登录态过期，已自动续签")
                return await _fkd_rpc(fn, fresh, body, qq_id="")
    return False, out


# ---------------------------------------------------------------- 通用帮助

def _qq_id(event: Event) -> str:
    """会话级用户标识：私聊用 user_id；群用 group+user，避免串号。"""
    try:
        gid = getattr(event, "group_openid", "") or ""
        uid = event.get_user_id()
        return f"g{gid}_{uid}" if gid else f"c{uid}"
    except Exception:  # noqa: BLE001
        return "unknown"


def _find_binding(data: dict, qq_id: str) -> tuple[str, dict | None]:
    """查绑定：精确 key 优先，再按 aliases 反查（跨 bot 同人）。

    QQ 官方 openid 按 appid 隔离，同一个真人在 gl / ds 两个号下 openid 不同，
    key 也不同。绑定记录里的 aliases 列出该真人在其他号下的 key，
    这样任一号发消息都能落到同一份绑定（token/续签凭据共用，不重复存储）。
    返回 (实际命中的 key, 绑定记录)；找不到返回 (qq_id, None)。
    """
    rec = data.get(qq_id)
    if isinstance(rec, dict) and rec.get("token"):
        return qq_id, rec
    for key, val in (data or {}).items():
        if not isinstance(val, dict) or key.startswith("_"):
            continue
        if qq_id in (val.get("aliases") or []) and val.get("token"):
            return key, val
    return qq_id, None


def _strip_cmd_word(text: str) -> str:
    """去掉行首的命令词（可带斜杠），返回剩余参数文本。"""
    t = str(text or "").strip()
    t = re.sub(
        r"^[/／]?\s*(绑定码|绑定|bind|签到|sign|打卡|我的|me|积分|签到统计|签到榜|签到排行|解绑|unbind)\s*",
        "", t, count=1,
    )
    return t.strip()


# ---------------------------------------------------------------- 核心逻辑（指令与 AI 路由共用）

async def handle_bind(event: Event, arg_text: str) -> str:
    """/绑定 —— 两种形态：开始申请（账号+QQ号）或 回填绑定码。"""
    args = _strip_cmd_word(arg_text).split()

    # 形态二：回填 8 位绑定码 → 完成绑定
    if len(args) == 1 and re.fullmatch(r"[A-Z2-9]{8}", args[0].upper()):
        return await _complete_bind(event, args[0].upper())

    # 形态一：开始申请
    if len(args) < 2:
        return (
            "用法：/绑定 <社区账号> <QQ号>\n"
            "绑定分两步：先发这个记录申请，然后去站点填 QQ 号 + 生成绑定码，再把码发给机器人。\n"
            "全程不需要密码。"
        )
    username, qq = args[0], args[1]
    if not re.fullmatch(r"[0-9]{5,12}", qq):
        return "QQ 号格式不正确：5-12 位纯数字，请检查后重发。"
    qq_id = _qq_id(event)
    async with _WRITE_LOCK:
        data = await _gh_read_bindings()
        pendings = data.get(PENDING_KEY) or {}
        pendings[qq_id] = {"username": username, "qq": qq,
                           "created_at": time.strftime("%Y-%m-%d %H:%M:%S")}
        data[PENDING_KEY] = pendings
        written = await _gh_write_bindings(data)
    if not written:
        return "绑定申请记录失败（存储仓库不可用），稍后再试。"
    return (
        f"绑定申请已记录：社区账号 {username}，QQ {qq}\n"
        f"下一步：去 {SITE_HINT} 登录，在「账号绑定卡」把 QQ 号填成 {qq}，"
        f"然后生成 QQ 绑定码（8 位，10 分钟有效），把码发给机器人。\n"
        f"站点资料和这里填的 QQ 号一致，才算绑定成功。"
    )


async def _complete_bind(event: Event, code: str) -> str:
    """回填绑定码：兑换 → 校验账号与 QQ 号两边一致 → 落库绑定。

    没有 pending 也放行（重绑短路径）：站点 JWT 7 天过期，老用户续绑不该再走
    「先报账号 + QQ 号」那一遍。此时以站点资料里的 QQ 号为凭据落库。
    """
    qq_id = _qq_id(event)
    data = await _gh_read_bindings()
    pending = (data.get(PENDING_KEY) or {}).get(qq_id)

    ok, d = await _qq_exchange(code)
    if not ok:
        return f"兑换失败：{d.get('msg', '未知错误')}"

    site_username = str(d.get("username") or "")
    site_qq = d.get("qq")

    if pending:
        if site_username != pending["username"]:
            return (
                f"账号不一致：这个绑定码属于社区账号「{site_username}」，"
                f"不是你申请时填的「{pending['username']}」。\n"
                f"请用对应账号生成的绑定码，或重新 /绑定。"
            )
        if not site_qq:
            return (
                f"你还没在站点填 QQ 号。\n"
                f"去 {SITE_HINT} 的「账号绑定卡」把 QQ 号填成 {pending['qq']}，"
                f"然后重新生成绑定码再发一次。"
            )
        if str(site_qq) != pending["qq"]:
            return (
                f"QQ 号不一致：站点资料里填的是 {site_qq}，你刚在机器人里报的是 {pending['qq']}。\n"
                f"两边改成一样再来（改站点资料，或重新 /绑定 <社区账号> <QQ号>）。"
            )
        bind_qq = pending["qq"]
    else:
        if not site_qq:
            return (
                f"这个绑定码对应的账号还没在站点填 QQ 号。\n"
                f"去 {SITE_HINT} 的「账号绑定卡」把 QQ 号填上，再重新生成绑定码发我。"
            )
        bind_qq = str(site_qq)

    token = d["token"]
    exp = _jwt_exp(token)
    # 鉴权通过：存绑定、清掉本会话的申请
    async with _WRITE_LOCK:
        data = await _gh_read_bindings()
        pendings = data.pop(PENDING_KEY, {})
        pendings.pop(qq_id, None)
        if pendings:
            data[PENDING_KEY] = pendings
        rec = {
            "username": site_username,
            "token": token,
            "qq": bind_qq,
            "bound_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        if exp:
            rec["token_exp"] = exp
        rt = d.get("refresh_token")
        if rt:
            rec["refresh_token"] = rt
        # 站点发的长期凭据：以后 token 过期就靠它自动续，用户不用管
        bs = d.get("bind_secret") or d.get("secret")
        if bs:
            rec[BIND_SECRET_KEY] = bs
        # 跨 bot 同人归并：站点 QQ 号跨号稳定。若已有同 QQ 号的绑定（可能是另一个
        # bot 下不同 openid 建的），把当前 key 作为别名挂过去、共用一份最新凭证，
        # 而不是新建一条。这样两个号查背包/签到都认同一份绑定，数据不重复不丢失。
        merged = None
        for key, val in data.items():
            if key.startswith("_") or not isinstance(val, dict):
                continue
            if str(val.get("qq") or "") == str(bind_qq) and key != qq_id:
                merged = key
                break
        if merged:
            old = data[merged]
            aliases = list(old.get("aliases") or [])
            if qq_id not in aliases:
                aliases.append(qq_id)
            # 用这次兑换到的新凭证刷新主记录，保留原 key 和原有历史字段。
            # 只更新主记录、不另建 qq_id 副本——两个号靠 aliases 反查到同一份，
            # 续签也只续主记录，token 永不分叉。
            old.update(rec)
            old["aliases"] = aliases
            rec = old  # 回话里展示用
            data[merged] = old
        else:
            rec["aliases"] = [qq_id]
            data[qq_id] = rec
        written = await _gh_write_bindings(data)
    if not written:
        return "绑定信息写入失败（存储仓库不可用），稍后再试。"
    tail = "现在可以 /签到 了，连签有加分。"
    if rec.get(BIND_SECRET_KEY):
        tail += "\n以后凭证到期我会自己续，你不用再管。"
    elif exp:
        left = max(0, exp - int(time.time()))
        if left < 86400:
            tail = f"现在可以 /签到 了。\n提醒一下：站点凭证 {left // 3600} 小时后到期，到时重发一次绑定码就行。"
    return (
        f"绑定成功：社区账号 {site_username}（QQ {bind_qq}）\n"
        f"{tail}"
    )


async def _ensure_token(qq_id: str, bind: dict) -> tuple[dict, str | None]:
    """确保绑定里的 token 可用：过期就先自动续，续不了返回提示文案。

    返回 (bind, err)：err 非空时直接把它回给用户。
    """
    exp = _jwt_exp(bind.get("token", ""))
    if not exp or exp >= int(time.time()):
        return bind, None
    fresh = await _auto_renew(qq_id)
    if fresh:
        bind = dict(bind, token=fresh)
        return bind, None
    return bind, _expire_hint(SITE_HINT, days=int((time.time() - exp) // 86400))


async def _already_signed(token: str, d: dict | None = None) -> str:
    """重复签到的正常回话：查得到状态就报连签和余额，查不到就只说签过了。"""
    d = d or {}
    streak = d.get("streak")
    balance = d.get("balance")
    if streak is None or balance is None:
        ok, st = await _fkd_rpc("my_sign_status", token)
        if ok and isinstance(st, dict):
            streak = st.get("streak", streak)
            if balance is None:
                balance = st.get("balance", st.get("points"))
    if streak is None:
        return "今天已经签过到了～明天再来。"
    tail = f"当前连签 {streak} 天"
    if balance not in (None, ""):
        tail += f"，积分余额 {balance}"
    return f"今天已经签过到了～\n{tail}"


async def handle_sign(event: Event) -> str:
    """/签到"""
    if not SUPABASE_URL or not SUPABASE_ANON:
        return "签到功能还没配置好（缺 Supabase 连接信息），稍安勿躁。"
    qq_id = _qq_id(event)
    data = await _gh_read_bindings()
    qq_id, bind = _find_binding(data, qq_id)  # 别名反查：跨 bot 同人共用一份绑定
    if not bind:
        return "你还没绑定社区账号。先发：/绑定 <社区账号> <QQ号>，按引导去站点填 QQ 号即可。"
    bind, err = await _ensure_token(qq_id, bind)
    if err:
        return err
    ok, d = await _fkd_rpc("do_sign_in", bind["token"], qq_id=qq_id)
    if not ok:
        if d.get("expired"):
            return _expire_hint(SITE_HINT)
        msg = str(d.get("msg") or "签到失败")
        if "未登录" in msg or "身份" in msg:
            return f"登录态失效（{msg}），请重新 /绑定 一次。"
        # 站点对「今天签过了」也走 ok:false，别把正常的重复签到说成失败
        if any(w in msg for w in ("已签到", "已签过", "签到过了", "重复签到", "明天再")):
            return await _already_signed(bind["token"], d)
        if msg.strip() in ("签到失败", "失败"):
            return "签到没成功，但站点没给原因。过两分钟再试一次，还不行我去查日志。"
        return f"签到失败：{msg}"
    delta = d.get("delta", 0)
    streak = d.get("streak", 1)
    # 站点老版本 do_sign_in 不返回 balance，直接 d.get("balance","?") 会打出「积分余额？」
    # 这种半截话。缺字段就回查一次 my_sign_status，再拿不到就显示 —（诚实点）。
    balance = d.get("balance")
    if balance is None:
        ok2, st = await _fkd_rpc("my_sign_status", bind["token"])
        if ok2 and isinstance(st, dict):
            balance = st.get("balance")
            if balance is None:
                balance = st.get("points")
    if balance is None or balance == "":
        balance = "—"
    if d.get("signed") is False:
        return f"今天已经签过到了～\n当前连签 {streak} 天，积分余额 {balance}"
    extra = ""
    if streak >= 7:
        extra = f"\n连签 {streak} 天，厉害啊！"
    if streak == 7:
        extra += "\n满 7 天额外 +10 分已到账。"
    return f"签到成功 +{delta} 分\n连签 {streak} 天｜积分余额 {balance}{extra}"


async def handle_status(event: Event) -> str:
    """/我的"""
    qq_id = _qq_id(event)
    data = await _gh_read_bindings()
    qq_id, bind = _find_binding(data, qq_id)  # 别名反查：跨 bot 同人共用一份绑定
    if not bind:
        return "你还没绑定社区账号。先发：/绑定 <社区账号> <QQ号>，按引导去站点填 QQ 号即可。"
    bind, err = await _ensure_token(qq_id, bind)
    if err:
        return err
    ok1, st = await _fkd_rpc("my_sign_status", bind["token"], qq_id=qq_id)
    ok2, rank = await _fkd_rpc("ai_my_rank", bind["token"], qq_id=qq_id)
    if not ok1:
        if st.get("expired"):
            return _expire_hint(SITE_HINT)
        msg = st.get("msg") or "查询失败"
        if "未登录" in str(msg) or "身份" in str(msg):
            return f"登录态失效（{msg}），请重新 /绑定 一次。"
        return f"查询失败：{msg}"
    signed = "已签" if st.get("signed_today") else "未签"
    lines = [
        f"账号：{bind.get('username', '?')}",
        f"今日：{signed}｜连签 {st.get('streak', 0)} 天｜上次签到 {st.get('last_date') or '从未'}",
        f"下次签到可得：+{st.get('next_delta', '?')} 分",
    ]
    if ok2 and isinstance(rank, dict) and rank.get("rank"):
        lines.append(f"全站排名：第 {rank['rank']} / {rank.get('total', '?')}（积分 {rank.get('points', '?')}）")
    return "\n".join(lines)


async def handle_stats(event: Event | None = None) -> str:
    """/签到统计"""
    if not SUPABASE_URL or not SUPABASE_ANON:
        return "签到功能还没配置好，稍安勿躁。"
    # 已绑定用户带上自己的 JWT 调；未绑定退回 anon（站点若未给 anon 放行会报 42501）
    headers = {"apikey": SUPABASE_ANON, "Content-Type": "application/json"}
    bound = False
    if event is not None:
        data = await _gh_read_bindings()
        _key, bind = _find_binding(data, _qq_id(event))  # 别名反查：跨 bot 同人
        if bind:
            headers["Authorization"] = f"Bearer {bind['token']}"
            bound = True
    try:
        async with httpx.AsyncClient(timeout=20) as c:
            r = await c.post(f"{SUPABASE_URL}/rest/v1/rpc/sign_stats",
                             headers=headers, json={})
        d = r.json()
    except Exception as exc:  # noqa: BLE001
        return f"统计查询失败：{exc}"
    if isinstance(d, dict) and (d.get("error") or d.get("code")):
        code = str(d.get("code") or "")
        msg = str(d.get("message") or d.get("error") or "")
        if r.status_code in (401, 403) or code in ("PGRST301", "PGRST302", "PGRST303") or "jwt" in msg.lower():
            if bound:
                return _expire_hint(SITE_HINT)
        if code == "42501" and not bound:
            return "全站签到统计暂只对已绑定用户开放，先 /绑定 一下就能看～"
        return f"统计查询失败：{d.get('message') or d.get('error')}"
    return (
        f"全站签到统计\n今日签到：{d.get('today', 0)} 人\n昨日：{d.get('yesterday', 0)} 人\n7日连签：{d.get('streak7', 0)} 人"
    )


async def handle_unbind(event: Event) -> str:
    """/解绑"""
    qq_id = _qq_id(event)
    async with _WRITE_LOCK:
        data = await _gh_read_bindings()
        if qq_id in data:
            uname = data[qq_id].get("username", "?")
            del data[qq_id]
            ok = await _gh_write_bindings(data)
        else:
            ok = False
            uname = None
    if uname:
        return f"已解绑 {uname}。" if ok else "解绑失败（存储写入失败），稍后再试。"
    return "你本来就没有绑定。"


# ---------------------------------------------------------------- QQ 侧命令

# block=True：命令命中后阻止事件继续传给 AI 插件，避免一条消息回两次
bind_cmd = on_command("绑定", aliases={"bind", "绑定码"}, block=True)
sign_cmd = on_command("签到", aliases={"sign", "打卡"}, block=True)
mystatus_cmd = on_command("我的", aliases={"me", "积分"}, block=True)
signstats_cmd = on_command("签到统计", aliases={"签到榜", "签到排行"}, block=True)
unbind_cmd = on_command("解绑", aliases={"unbind"}, block=True)


def _menu() -> "MessageSegment":
    """主菜单键盘（延迟 import 避免与 ui.py 循环依赖）。"""
    from . import ui
    return ui.menu_kb()


def _sign_kb() -> "MessageSegment":
    from . import ui
    return ui.sign_kb()


def _bind_kb() -> "MessageSegment":
    from . import ui
    return ui.kb([[ui.btn("帮助", "cmd:/帮助"), ui.btn("签到统计", "cmd:/签到统计")]])


def _status_kb() -> "MessageSegment":
    from . import ui
    return ui.kb([[ui.btn("签到", "cmd:/签到", 1, visited="已签到"), ui.btn("积分榜", "cmd:/积分榜")]])


async def _reply(matcher: Matcher, bot: Bot, event: Event, text: str, keyboard=None) -> None:
    from . import ui
    await ui.send_reply(matcher, bot, event, text, keyboard)


@bind_cmd.handle()
async def _(matcher: Matcher, bot: Bot, event: Event):
    raw = str(event.get_message()).strip()
    await _reply(matcher, bot, event, await handle_bind(event, raw), _bind_kb())


@sign_cmd.handle()
async def _(matcher: Matcher, bot: Bot, event: Event):
    await _reply(matcher, bot, event, await handle_sign(event), _sign_kb())


@mystatus_cmd.handle()
async def _(matcher: Matcher, bot: Bot, event: Event):
    await _reply(matcher, bot, event, await handle_status(event), _status_kb())


@signstats_cmd.handle()
async def _(matcher: Matcher, bot: Bot, event: Event):
    await _reply(matcher, bot, event, await handle_stats(event), _menu())


@unbind_cmd.handle()
async def _(matcher: Matcher, bot: Bot, event: Event):
    await _reply(matcher, bot, event, await handle_unbind(event), _menu())
