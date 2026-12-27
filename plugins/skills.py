"""技能插件：把 skill_tools 的能力挂成 QQ 指令。

用法：
  /天气 北京
  /翻译 hello 英文
  /汇率 美元 人民币
  /搜索 python
  /b站 python
  /计算 (1+2)*3
  /时间
  /笑话
  /技能          —— 列出所有可用技能
"""

from __future__ import annotations

import re

from nonebot import on_command
from nonebot.adapters import Bot, Event
from nonebot.matcher import Matcher

from .skill_tools import (
    skill_bilibili,
    skill_calc,
    skill_ip,
    skill_joke,
    skill_rate,
    skill_suggest,
    skill_time,
    skill_translate,
    skill_weather,
)

HELP = """我是 gl，下面这些都会。发指令给我，或者直接点按钮：

/天气 <城市>      例：/天气 成都
/翻译 <文本> [语言] 例：/翻译 hello 英文
/汇率 <币1> <币2>  例：/汇率 美元 人民币
/搜索 <关键词>     例：/搜索 python
/b站 <关键词>      例：/b站 三体
/计算 <算式>       例：/计算 (1+2)*3
/时间
/笑话
/ip [IP地址]     查 IP 归属地（不填查机器人自己的出口 IP）
/技能

签到（社区积分，无需密码）：
/绑定 <社区账号> <QQ号>   开始绑定（按引导去站点填 QQ 号 + 生成绑定码）
/绑定 <绑定码>            回填 8 位绑定码，两边 QQ 号一致即绑定成功
/签到                     每日签到，连签加分
/我的                     连签状态 + 全站排名
/签到统计                 全站签到人数
/解绑                     解除账号绑定

娱乐小功能（无需绑定）：
/积分榜                  全站活跃积分 Top10
/运势                    今日运势（当天结果稳定）
/猜数字 [数字]            1-100 猜数字，5 次机会，猜中 +3 分（需绑定账号）
/一言                     每日一句话
/roll [NdM]               掷骰子，默认 1d100（例：/roll 2d6）
/抛硬币                  正面 / 反面

点歌 / 画图：
/点歌 <歌名>              网易云搜歌，回歌曲卡片，卡片上能点「发语音」
/发语音 <歌名>            直接发语音条（VIP 歌自动降级成链接）
/生图 <描述>              千问文生图，出图后直接发到群里
  例：/生图 一只在写代码的柴犬

群管（需要机器人在群里有管理权限）：
/禁言 @某人 [分钟]        默认 10 分钟
/解禁 @某人
/禁言列表
/撤回                     撤回机器人上一条消息
/踢人 @某人

图片理解：直接发图片给我（群里 @我 发图），我能描述图片、提取图中文字、分析图表。

活人小技能（无需绑定，纯属找乐子）：
/吃什么 [类别]     帮选饭（类别：正餐/夜宵/饮品/减脂），如 /吃什么 减脂
/夸夸 [名字]       夸人，不写名字就夸你自己
/清醒              温柔骂醒一下
/绕口令           嘴皮子训练
/歇后语           俗语一条
/选 <a> <b> <c>   抉择困难帮选，如 /选 火锅 烧烤 日料

也可以直接用自然语言问我，比如「北京今天天气怎么样」。
唤醒 AI 的界面在 example.com/reopenai"""


def _event_text(event: Event) -> str:
    """从事件消息里拼出纯文本（只取 text 段，忽略 @/表情等）。"""
    msg = event.get_message()
    return "".join(str(seg.data.get("text", "")) for seg in msg if seg.type == "text")


def _cmd_tail(text: str) -> str:
    """去掉开头的命令词（/翻译、/b站 等），返回命令之后内容。"""
    return re.sub(r"^[/／]?\s*\S+", "", text, count=1).strip()


def _arg(event: Event, default: str = "") -> str:
    """取命令之后的第一个词（适合 /天气 北京 这类单参数）。"""
    tail = _cmd_tail(_event_text(event))
    parts = tail.split()
    return parts[0] if parts else default


def _tail(event: Event) -> str:
    """取命令之后的剩余原始文本（保留空格，适合翻译/计算/搜索）。"""
    return _cmd_tail(_event_text(event))


skills_cmd = on_command("技能", block=True, aliases={"帮助", "help", "skill"})
weather_cmd = on_command("天气", block=True, aliases={"weather"})
translate_cmd = on_command("翻译", block=True, aliases={"translate", "translatecn"})
rate_cmd = on_command("汇率", block=True, aliases={"rate", "exchange"})
search_cmd = on_command("搜索", block=True, aliases={"search", "百度"})
bili_cmd = on_command("b站", block=True, aliases={"bili", "bilibili", "视频"})
calc_cmd = on_command("计算", block=True, aliases={"calc", "算"})
time_cmd = on_command("时间", block=True, aliases={"time"})
joke_cmd = on_command("笑话", block=True, aliases={"joke", "段子"})
ip_cmd = on_command("ip", block=True, aliases={"IP", "ip查询", "归属地", "IP归属地"})


@skills_cmd.handle()
async def _(matcher: Matcher, bot: Bot, event: Event):
    from . import ai, ui
    text = HELP
    # /帮助 两号都能发，但开头那句「我是 xx」得跟着号走，别让 DS 号自称 gl。
    if str(getattr(bot, "self_id", "")) == ai._DS_BOT_ID:
        text = HELP.replace("我是 gl，", "我是 ds（鲸鱼娘），", 1)
    await ui.send_reply(matcher, bot, event, text, ui.menu_kb())


@weather_cmd.handle()
async def _(matcher: Matcher, event: Event):
    city = _arg(event) or "北京"
    await matcher.finish(await skill_weather(city))


@translate_cmd.handle()
async def _(matcher: Matcher, event: Event):
    text = _tail(event)
    parts = text.split()
    if len(parts) >= 2:
        lang = parts[-1]
        body = " ".join(parts[:-1])
    else:
        lang, body = "中文", text
    if not body:
        await matcher.finish("用法：/翻译 hello 英文")
        return
    await matcher.finish(await skill_translate(body, lang))


@rate_cmd.handle()
async def _(matcher: Matcher, event: Event):
    args = _tail(event).split()
    if len(args) < 2:
        await matcher.finish("用法：/汇率 美元 人民币")
        return
    await matcher.finish(await skill_rate(args[0], args[1]))


@search_cmd.handle()
async def _(matcher: Matcher, event: Event):
    kw = _tail(event)
    if not kw:
        await matcher.finish("用法：/搜索 python")
        return
    await matcher.finish(await skill_suggest(kw))


@bili_cmd.handle()
async def _(matcher: Matcher, event: Event):
    kw = _tail(event)
    if not kw:
        await matcher.finish("用法：/b站 三体")
        return
    await matcher.finish(await skill_bilibili(kw))


@calc_cmd.handle()
async def _(matcher: Matcher, event: Event):
    expr = _tail(event)
    if not expr:
        await matcher.finish("用法：/计算 (1+2)*3")
        return
    await matcher.finish(await skill_calc(expr))


@time_cmd.handle()
async def _(matcher: Matcher, event: Event):
    await matcher.finish(await skill_time())


@joke_cmd.handle()
async def _(matcher: Matcher, event: Event):
    await matcher.finish(await skill_joke())


@ip_cmd.handle()
async def _(matcher: Matcher, event: Event):
    target = _tail(event)
    await matcher.finish(await skill_ip(target))
