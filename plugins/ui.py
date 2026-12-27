"""QQ 原生按钮交互 + 欢迎语。

三块能力：
  1) 按钮工具：btn / kb / MENU_KB —— 各插件回复可附带 QQ 原生按钮（keyboard）
  2) InteractionCreateEvent 分发：用户点按钮 -> 解析 button_data（cmd:/xxx）
     -> 调对应业务 handler -> 带新按钮回复（bot.send 带 event_id 回调，按钮不转圈）
  3) 欢迎语：入群（GROUP_MEMBER_ADD）、机器人被拉进群（GROUP_ADD_ROBOT）、
     新好友（FRIEND_ADD）

注意：QQ 对 keyboard 消息（msg_type=2）有审核要求，未过审时发送可能被拒，
      统一走 _send() 的「带按钮 -> 失败降级纯文本」兜底，文本一定能到。
"""

from __future__ import annotations

import hashlib
import re
import time

from nonebot import on_notice, on_type
from nonebot.adapters import Bot
from nonebot.adapters.qq import (
    FriendAddEvent,
    GroupAddRobotEvent,
    GroupMemberAddEvent,
    InteractionCreateEvent,
    MessageSegment,
)
from nonebot.adapters.qq.models import (
    Action,
    Button,
    InlineKeyboard,
    InlineKeyboardRow,
    MessageKeyboard,
    RenderData,
)
from nonebot.log import logger
from nonebot.matcher import Matcher

SITE_HINT = "example.com/user"

# ---------------------------------------------------------------- 按钮工具


def btn(label: str, data: str, style: int = 0, visited: str | None = None) -> Button:
    """构造一个回调按钮（type=1：点击直接执行，不往输入框填字）。

    style: 0=灰底白字 1=蓝底 2=红底；visited: 点击后按钮变成的文字。
    """
    return Button(
        id=data,
        render_data=RenderData(label=label, visited_label=visited, style=style),
        action=Action(type=1, data=data),
    )


def kb(*rows: list[Button]) -> MessageSegment:
    """把若干按钮行拼成 keyboard 消息段。

    兼容两种调用：kb(行1, 行2) 或 kb([行1, 行2])
    （后者是常见笔误：整个列表被当成第一行会让 buttons 多套一层，
    pydantic 校验直接崩，回复发不出去。）
    """
    if len(rows) == 1 and rows[0] and isinstance(rows[0][0], (list, tuple)):
        rows = tuple(rows[0])
    return MessageSegment.keyboard(
        MessageKeyboard(
            content=InlineKeyboard(
                rows=[InlineKeyboardRow(buttons=r) for r in rows if r]
            )
        )
    )


def sign_kb() -> MessageSegment:
    """签到结果下方：[我的][积分榜][签到统计]"""
    return kb(
        [btn("我的积分", "cmd:/我的"), btn("积分榜", "cmd:/积分榜"),
         btn("签到统计", "cmd:/签到统计")]
    )


def menu_kb() -> MessageSegment:
    """主菜单：签到/我的/积分榜 + 绑定/统计/帮助"""
    return kb(
        [btn("每日签到", "cmd:/签到", 1, visited="已签到"), btn("我的", "cmd:/我的"),
         btn("积分榜", "cmd:/积分榜")],
        [btn("绑定账号", "cmd:/绑定"), btn("签到统计", "cmd:/签到统计"),
         btn("帮助", "cmd:/帮助")],
    )


def fun_kb() -> MessageSegment:
    """娱乐回复常驻按钮：只留 3 个高频，其余收进「更多玩法」。

    原来这里是 3 行 9 个按钮，每条娱乐回复下面都顶着一整块键盘，
    群聊里连着聊几句屏幕就被面板占满（用户反馈「每条都这样不太好」）。
    """
    return kb(
        [btn("今日运势", "cmd:/运势", 1), btn("猜数字", "cmd:/猜数字"),
         btn("更多玩法", "cmd:/菜单")]
    )


def fun_all_kb() -> MessageSegment:
    """完整玩法面板：只在 /菜单、/帮助 这类「我要看功能」的场景出现。"""
    return kb(
        [btn("今日运势", "cmd:/运势", 1), btn("猜数字", "cmd:/猜数字"),
         btn("一言", "cmd:/一言")],
        [btn("吃什么", "cmd:/吃什么"), btn("夸夸", "cmd:/夸夸"),
         btn("绕口令", "cmd:/绕口令")],
        [btn("抛硬币", "cmd:/抛硬币"), btn("roll 点", "cmd:/roll"),
         btn("帮助", "cmd:/帮助")],
    )


# ---------------------------------------------------------------- 统一发送（按钮失败降级纯文本）


# 群/私聊会话 -> 按钮不可用的解禁时间。
# QQ 群消息里 keyboard 只能随 msg_type=2（markdown）下发，机器人没有 markdown
# 权限时整条消息会被 40034011「无效 markdown content」拒掉。没权限的会话记下来，
# 1 小时内直接发纯文本，别每条都先撞一次 400 再降级（白等 1-2 秒）。
_KB_FAIL_UNTIL: dict[str, float] = {}
_KB_RETRY_AFTER = 3600


def _kb_key(event) -> str:
    gid = getattr(event, "group_openid", None)
    if gid:
        return f"g:{gid}"
    uid = getattr(getattr(event, "author", None), "id", None) or getattr(event, "user_openid", "")
    return f"u:{uid}"


def kb_available(event) -> bool:
    """这个会话现在还能不能带按钮发消息。"""
    key = _kb_key(event)
    until = _KB_FAIL_UNTIL.get(key, 0.0)
    if until and time.time() >= until:
        _KB_FAIL_UNTIL.pop(key, None)
        return True
    return not until


# 会话 -> (键盘签名, 上次挂出的时间)。
# 同一会话里同一套按钮 _KB_GAP 秒内只挂一次，其余回复走纯文本：
# 按钮是「顺手的入口」，不该每条消息都糊一整块面板在脸上。
_KB_LAST: dict[str, float] = {}
_KB_GAP = 300.0
# 用户主动点按钮时的冷却：短得多。点按钮本身就是「我要用这个面板」，
# 回一条没有按钮的消息会让人以为面板消失；只防连点二十下刷屏。
_KB_GAP_CLICK = 45.0


def _kb_sig(keyboard: MessageSegment) -> str:
    """键盘内容的短签名，用来区分「同一套按钮」和「换了内容的按钮」。"""
    try:
        raw = repr(getattr(keyboard, "data", keyboard))
    except Exception:  # noqa: BLE001
        raw = "?"
    return hashlib.md5(raw.encode("utf-8", "ignore")).hexdigest()[:12]


def kb_throttled(event, keyboard: MessageSegment, gap: float | None = None) -> bool:
    """同一会话、同一套按钮在冷却期内是否已挂过（True=这次别挂了）。

    gap 用来按场景覆盖冷却窗口：节流本来是为了压住「被动回复每条都挂面板」，
    但用户自己点按钮时，回复里没按钮会显得按钮坏了，所以按钮交互路径用更短的窗口
    （见 handle_interaction 传的 _KB_GAP_CLICK）。
    """
    key = f"{_kb_key(event)}|{_kb_sig(keyboard)}"
    last = _KB_LAST.get(key, 0.0)
    return bool(last) and time.time() - last < (gap if gap is not None else _KB_GAP)


def mark_kb_sent(event, keyboard: MessageSegment) -> None:
    """按钮真的发出去之后才记账。

    失败的那次已经由 _KB_FAIL_UNTIL 把整个会话禁了 1 小时，不必再记节流；
    否则「先失败、再重试成功」会被自己的冷却挡住。
    """
    now = time.time()
    _KB_LAST[f"{_kb_key(event)}|{_kb_sig(keyboard)}"] = now
    if len(_KB_LAST) > 1000:
        # 顺手清理过期项，别让常驻进程的字典无限长
        for k, t in list(_KB_LAST.items()):
            if now - t > _KB_GAP:
                _KB_LAST.pop(k, None)


def _log_send_fail(msg: str, exc: BaseException) -> None:
    """发送失败日志：QQ 接口拒绝（ActionFailed）只打一行原因。

    这类异常一天能刷几十条，带完整栈会把真正的错误淹没（排查时 grep 全是
    adapters/qq 的调用链）。其余未知异常保留 traceback，别把线索也丢了。
    """
    name = type(exc).__name__
    if "ActionFailed" in name or "ApiNotImplemented" in name:
        logger.warning(f"{msg}：{exc}")
    else:
        logger.opt(exception=exc).warning(msg)


def _md_text(text: str) -> str:
    """把纯文本转成 markdown 能保留换行的形式。

    CommonMark 把单个换行当空格，多行回复会挤成一段（帮助菜单、签到结果直接变一坨）。
    行尾补两个空格是标准的硬换行写法；空行保留，它本身就是分段。
    """
    if "\n" not in text:
        return text
    return "\n".join(line + "  " if line.strip() else line for line in text.split("\n"))


async def send_reply(
    matcher: Matcher,
    bot: Bot,
    event,
    text: str,
    keyboard: MessageSegment | None = None,
    kb_gap: float | None = None,
) -> None:
    """发送回复；带 keyboard 时若被 QQ 拒（无 markdown 权限/审核），降级成纯文本重发。

    另外做了两层「少打扰」：会话已知发不出按钮（_KB_FAIL_UNTIL）直接纯文本；
    同一会话同一套按钮冷却期内（_KB_GAP）只挂一次，其余纯文本。
    """
    plain = (
        (keyboard is None)
        or (not kb_available(event))
        or kb_throttled(event, keyboard, kb_gap)
    )
    if plain:
        # 不带按钮就走 text 段：markdown 会吃掉单换行，纯文本反而保留原样
        try:
            await bot.send(event, MessageSegment.text(text))
        except Exception as exc:  # noqa: BLE001
            _log_send_fail("回复发送失败（纯文本）", exc)
        await matcher.finish()
        return
    try:
        # 必须带 markdown 段：只有 keyboard 时 adapter 会把纯文本 content 当
        # markdown 校验 → 40034011「无效 markdown content」。msg_type=2 的规范是
        # markdown 字段必填、content 可空，所以只传 markdown + keyboard。
        await bot.send(event, MessageSegment.markdown(_md_text(text)) + keyboard)
        mark_kb_sent(event, keyboard)
    except Exception as exc:  # noqa: BLE001
        _KB_FAIL_UNTIL[_kb_key(event)] = time.time() + _KB_RETRY_AFTER
        _log_send_fail(
            f"带按钮发送失败，该会话 {_KB_RETRY_AFTER // 60} 分钟内改纯文本", exc
        )
        try:
            await bot.send(event, MessageSegment.text(text))
        except Exception as exc2:  # noqa: BLE001
            _log_send_fail("纯文本兜底也失败", exc2)
    await matcher.finish()


# ---------------------------------------------------------------- 按钮点击分发

# cmd:/xxx 里的命令 -> 该命令回复下方带哪个键盘
def _kb_for(cmd: str) -> MessageSegment:
    head = cmd.lstrip("/／").split()[0] if cmd else ""
    if head in ("签到", "sign", "打卡"):
        return sign_kb()
    if head in ("我的", "me", "积分"):
        return kb([[btn("签到", "cmd:/签到", 1), btn("积分榜", "cmd:/积分榜")]])
    if head in ("积分榜", "排行榜", "rank"):
        return kb([[btn("签到", "cmd:/签到", 1), btn("我的", "cmd:/我的")]])
    if head in ("绑定", "bind", "绑定码", "解绑", "unbind"):
        return kb([[btn("帮助", "cmd:/帮助")]])
    if head in ("签到统计", "签到榜", "签到排行"):
        # 不加这条会落到默认的 menu_kb（2 行 6 个），一个统计数字配一整块面板太重
        return kb([[btn("签到", "cmd:/签到", 1), btn("我的", "cmd:/我的")]])
    if head in ("运势", "luck"):
        return kb([[btn("猜数字", "cmd:/猜数字"), btn("一言", "cmd:/一言")]])
    if head in ("吃什么", "吃啥", "点菜", "eat", "夸夸", "夸我", "praise",
                "清醒", "wake", "骂醒", "绕口令", "tongue", "歇后语", "xiehou",
                "选", "选择", "抉择", "choose"):
        return fun_kb()
    if head in ("猜数字", "猜数"):
        return kb([[btn("运势", "cmd:/运势"), btn("一言", "cmd:/一言")]])
    if head in ("帮助", "help", "技能", "菜单", "menu"):
        # 主动要菜单的人才需要完整面板
        return fun_all_kb()
    return menu_kb()


async def _dispatch(cmd: str, event) -> str | None:
    """把 cmd:/xxx 分发给业务 handler，返回回复文本（None 表示不认识）。"""
    t = cmd.lstrip("/／").strip()
    head = t.split()[0] if t else ""
    try:
        if head in ("绑定", "bind", "绑定码", "解绑", "unbind"):
            from . import sign
            return await sign.handle_bind(event, "/" + t) if head in ("绑定", "bind", "绑定码") \
                else await sign.handle_unbind(event)
        if head in ("签到", "sign", "打卡"):
            from . import sign
            return await sign.handle_sign(event)
        if head in ("我的", "me") or head.startswith("积分"):
            # 「积分排名」「积分排行」「积分榜」是排行榜，不是我的积分——
            # 之前 head 只看第一个词，一律进了 /我的，用户看到的全是自己的签到状态
            if head.startswith("积分") and re.search(r"(排名|排行|榜)", t):
                from . import fun
                return await fun.handle_rank(event)
            from . import sign
            return await sign.handle_status(event)
        if head in ("签到统计", "签到榜", "签到排行"):
            from . import sign
            return await sign.handle_stats(event)
        if head in ("积分榜", "排行榜", "rank"):
            from . import fun
            return await fun.handle_rank(event)
        if head in ("运势", "luck"):
            from . import fun
            return await fun.handle_luck(event)
        if head in ("猜数字", "猜数", "guess"):
            from . import fun
            return await fun.handle_guess(event, t[len(head):].strip())
        if head in ("一言", "一句", "quote"):
            from . import fun
            return await fun.handle_one(event)
        if head in ("抛硬币", "硬币", "coin"):
            from . import fun
            return await fun.handle_coin(event)
        if head in ("roll", "掷骰", "骰子"):
            from . import fun
            return await fun.handle_roll(event, t[len(head):].strip())
        if head in ("帮助", "help", "技能", "菜单", "menu"):
            from . import skills
            return skills.HELP
        if head in ("吃什么", "吃啥", "点菜", "eat"):
            from . import fun
            return await fun.handle_eat(event, t[len(head):].strip())
        if head in ("夸夸", "夸我", "praise"):
            from . import fun
            return await fun.handle_praise(event, t[len(head):].strip())
        if head in ("清醒", "wake", "骂醒"):
            from . import fun
            return await fun.handle_wake(event)
        if head in ("绕口令", "tongue"):
            from . import fun
            return await fun.handle_tongue(event)
        if head in ("歇后语", "xiehou"):
            from . import fun
            return await fun.handle_xiehou(event)
        if head in ("选", "选择", "抉择", "choose"):
            from . import fun
            return await fun.handle_choose(event, t[len(head):].strip())
    except Exception as exc:  # noqa: BLE001
        logger.opt(exception=exc).error(f"按钮分发失败: {cmd}")
        return "这个功能刚开了点小差，再点一次试试？"
    return None


# ---------------------------------------------------------------- 按钮点击
# 两个 matcher，分工明确：
#   ack_matcher(priority=0)：只做 ack，不拦事件。QQ 客户端点完按钮 3 秒内收不到回应
#       就弹「请求第三方失败」，而 _dispatch 里可能要走签到 RPC / AI，肯定超 3 秒。
#   interaction_matcher(priority=10)：真正处理 cmd:/xxx。
# 注意必须用 on_type(InteractionCreateEvent) 而不是 on_notice —— Interaction 虽然继承
# NoticeEvent，但 on_notice 的默认 rule 只认「真正的新通知」，按钮点击会被判不匹配，
# 于是按钮永远没回应（2026-11-22 用户报「一会成功一会失败，还什么都不输出」）。
ack_matcher = on_type(InteractionCreateEvent, priority=0, block=False)


@ack_matcher.handle()
async def _ack_interaction(bot: Bot, event: InteractionCreateEvent):
    """先回应客户端（否则转圈/报第三方失败），再交给后面的 matcher 干活。"""
    try:
        await bot.put_interaction(interaction_id=event.id, code=0)
        object.__setattr__(event, "_gl_acked", True)
    except Exception as exc:  # noqa: BLE001
        # 已经 ack 过 / 交互过期都会报错，不值得刷日志
        logger.debug(f"[按钮] ack 未成功：{exc}")


interaction_matcher = on_type(InteractionCreateEvent, priority=10, block=True)


@interaction_matcher.handle()
async def handle_interaction(matcher: Matcher, bot: Bot, event: InteractionCreateEvent):
    """用户点击消息里的按钮 -> 执行对应指令 -> 带新按钮回复。"""
    data = ""
    try:
        resolved = event.data.resolved
        data = (resolved.button_data or resolved.button_id or "").strip()
    except Exception:  # noqa: BLE001
        data = ""
    if not data.startswith("cmd:"):
        # 点歌按钮（{"pick":...}）由 music 的 matcher 处理，走到这里说明是别的未知按钮
        logger.info(f"[按钮] 未识别的 button_data: {data[:60]!r}")
        return

    cmd = data[4:].strip()
    # chat_type 用 getattr 兜一下：适配器某些事件不带这个字段，直接点会 AttributeError，
    # 一条日志把整个按钮链路打断得不偿失。
    logger.info(
        f"[按钮] {cmd} from={event.get_user_id()} "
        f"chat_type={getattr(event, 'chat_type', '?')}"
    )
    reply = await _dispatch(cmd, event)
    if not reply:
        # 分发返回空 = 这个按钮没有对应实现，或 handler 内部吞掉了异常。
        # 静默返回的话，用户只看到客户端「操作成功」，群里什么都没有——正是
        # 2026-11-22 「点了一直没反应」的观感，所以这里必须出声。
        logger.warning(f"[按钮] {cmd} 没有产出回复，改回兜底文案")
        reply = "这个按钮我这边还没接上，先发 /帮助 看看有哪些能用的。"
    # 用户点按钮触发的回复用短冷却：45 秒内连点同一套按钮才会掉成纯文本
    await send_reply(matcher, bot, event, reply, _kb_for(cmd), kb_gap=_KB_GAP_CLICK)


# ---------------------------------------------------------------- 欢迎语

# 同一目标 N 秒内只欢迎一次，防刷（入群风暴/被反复拉进群）
_WELCOME_GAP = 60.0
_LAST_WELCOME: dict[str, float] = {}


def _welcome_ok(key: str) -> bool:
    now = time.time()
    if now - _LAST_WELCOME.get(key, 0) < _WELCOME_GAP:
        return False
    _LAST_WELCOME[key] = now
    return True


# 欢迎语也是「第一印象」。2026-11-22 人设换成 gl（狐娘 / 摸鱼学图书管理员）后，
# 这里还留着「我是 QBot机器人」，新人一进群看到的就是旧身份，跟群里聊天的那个对不上。
# 名字统一叫 gl，旧名 qbot 提一句就够（老群友还这么叫）。
GROUP_WELCOME = (
    "欢迎新朋友 👋\n"
    "我是 gl，这群的摸鱼学图书管理员，业余负责陪聊。\n"
    "查天气/翻译/搜索、签到攒社区积分都能干，@我 或者发 /帮助 看全部功能。\n"
    "下面按钮可以直接点。"
)

C2C_WELCOME = (
    "嗨，谢谢加我 👋\n"
    "我是 gl。你可以：\n"
    "· 直接跟我说话，或者问我「你能干什么」\n"
    "· 发 /帮助 看全部技能\n"
    "· 发 /绑定 <社区账号> <QQ号> 绑定后每天签到攒积分\n"
    "· 扔张图片过来，我也能看懂\n"
    "来，先点个按钮试试？"
)

welcome_matcher = on_notice(priority=99, block=False)


def _is_ds_bot(bot) -> bool:
    """当前处理事件的号是不是 DS 号。延迟 import，避免 ui ↔ ai 循环依赖。"""
    try:
        from . import ai as _ai
        return str(getattr(bot, "self_id", "")) == _ai._DS_BOT_ID
    except Exception:  # noqa: BLE001
        return False


GROUP_WELCOME_DS = (
    "欢迎新朋友 👋\n"
    "我是 ds，这群的深海图书馆管理员，外号大肥鱼，叫肥鱼我也应。\n"
    "查天气/翻译/搜索、签到攒社区积分都能干，@我 或者发 /帮助 看全部功能。\n"
    "下面按钮可以直接点。"
)

C2C_WELCOME_DS = (
    "嗨，谢谢加我 👋\n"
    "我是 ds，一条爱吃白饭的鲸鱼娘。你可以：\n"
    "· 直接跟我说话，或者问我「你能干什么」\n"
    "· 发 /帮助 看全部技能\n"
    "· 发 /绑定 <社区账号> <QQ号> 绑定后每天签到攒积分\n"
    "· 扔张图片过来，我也能看懂\n"
    "来，先点个按钮试试？"
)

BOT_ADDED_WELCOME_DS = (
    "大家好，我是 ds 👋\n"
    "群里 @我 或者叫我名字（ds、大肥鱼、鲸鱼娘）就能聊。\n"
    "查天气/翻译/汇率/搜索/IP、签到攒社区积分、猜数字运势都会，\n"
    "发 /帮助 看全部功能，下方按钮可以直接点 👇"
)


@welcome_matcher.handle()
async def handle_welcome(matcher: Matcher, bot: Bot, event: GroupMemberAddEvent):
    if not _welcome_ok(f"m:{event.group_openid}"):
        return
    text = GROUP_WELCOME_DS if _is_ds_bot(bot) else GROUP_WELCOME
    await send_reply(matcher, bot, event, text, menu_kb())


@welcome_matcher.handle()
async def handle_bot_added(matcher: Matcher, bot: Bot, event: GroupAddRobotEvent):
    """机器人被拉进群：自我介绍 + 功能菜单。"""
    if not _welcome_ok(f"r:{event.group_openid}"):
        return
    await send_reply(
        matcher, bot, event,
        BOT_ADDED_WELCOME_DS if _is_ds_bot(bot) else (
            "大家好，我是 gl 👋\n"
            "群里 @我 或者叫我名字（gl，叫旧名 qbot 我也应）就能聊。\n"
            "查天气/翻译/汇率/搜索/IP、签到攒社区积分、猜数字运势都会，\n"
            "发 /帮助 看全部功能，下方按钮可以直接点 👇"
        ),
        menu_kb(),
    )


@welcome_matcher.handle()
async def handle_friend_add(matcher: Matcher, bot: Bot, event: FriendAddEvent):
    if not _welcome_ok(f"f:{event.openid}"):
        return
    text = C2C_WELCOME_DS if _is_ds_bot(bot) else C2C_WELCOME
    await send_reply(matcher, bot, event, text, menu_kb())
