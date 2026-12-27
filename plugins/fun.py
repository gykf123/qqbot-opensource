"""活跃功能：积分榜、每日运势、猜数字（赢加分）、一言、roll、抛硬币。

游戏发分走 Supabase RPC ai_game_award（每用户每游戏每日 2 次、每日渠道上限 6 分），
需要绑定账号（带用户 JWT）；未绑定只能玩不给分，回复里会引导去绑定。
"""

from __future__ import annotations

import random
import re
import time

import httpx
import nonebot
from nonebot import on_command, on_message
from nonebot.adapters import Bot, Event
from nonebot.log import logger
from nonebot.matcher import Matcher
from nonebot.rule import Rule

from . import ui
from .sign import SUPABASE_ANON, SUPABASE_URL, _fkd_rpc, _gh_read_bindings, _qq_id, _find_binding, SITE_HINT

# ---------------------------------------------------------------- 猜数字游戏状态（内存，重启即清）

_GUESS: dict[str, dict] = {}
_GUESS_TTL = 600  # 单局 10 分钟有效
_GUESS_PRIZE = 3  # 猜中奖励（受 ai_game_award 日限保护）


def _fmt_points(x) -> str:
    """numeric 展示：47.3 -> 47.3，12.0 -> 12。"""
    try:
        return f"{float(x):g}"
    except (TypeError, ValueError):
        return "?"


def _clean_stale() -> None:
    now = time.time()
    for k in [k for k, v in _GUESS.items() if now - v["ts"] > _GUESS_TTL]:
        _GUESS.pop(k, None)


# ---------------------------------------------------------------- 各功能 handler


async def handle_rank(event: Event) -> str:
    """/积分榜 —— 全站 Top10（anon 可查）。"""
    if not SUPABASE_URL or not SUPABASE_ANON:
        return "积分榜还没配置好，稍安勿躁。"
    url = f"{SUPABASE_URL}/rest/v1/rpc/ai_rank_list"
    headers = {"apikey": SUPABASE_ANON, "Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=20) as c:
            r = await c.post(url, headers=headers, json={"p_limit": 10})
        rows = r.json()
    except Exception as exc:  # noqa: BLE001
        return f"积分榜查询失败：{exc}"

    if not isinstance(rows, list) or not rows:
        return "榜单还是空的——第一个 /签到 的人就是你。"

    lines = ["🏆 社区积分榜 Top10"]
    medals = {1: "🥇", 2: "🥈", 3: "🥉"}
    for row in rows:
        rk = row.get("rank", "?")
        medal = medals.get(rk, f"{rk}.")
        name = row.get("nickname") or row.get("username") or "?"
        lines.append(f"{medal} {name} — {_fmt_points(row.get('points'))} 分")

    # 已绑定用户附带自己的名次（别名反查：跨 bot 同人共用绑定）
    try:
        _key, bind = _find_binding(await _gh_read_bindings(), _qq_id(event))
        if bind:
            ok2, mine = await _fkd_rpc("ai_my_rank", bind["token"], qq_id=_qq_id(event))
            if ok2 and mine.get("rank"):
                lines.append(f"\n你：第 {mine['rank']} / {mine.get('total', '?')}（{_fmt_points(mine.get('points'))} 分）")
    except Exception:  # noqa: BLE001
        pass
    lines.append("\n/签到 连签加分，向榜首冲！")
    return "\n".join(lines)


# ---------------------------------------------------------------- 每日运势（日期种子，同一天结果稳定）

_LUCK_TIERS = [
    ("大吉", 5, ["今天运气站在你这边，干啥啥顺。", "天时地利，适合搞点大的。"]),
    ("中吉", 20, ["运气不错，放手去做吧。", "稳中带旺，正常发挥就行。"]),
    ("小吉", 30, ["小有增益，积少成多。", "平稳向好，适合按计划推进。"]),
    ("平", 30, ["平平淡淡才是真。", "今天宜稳住，别浪。"]),
    ("小凶", 15, ["运气一般，重要决定缓一缓。", "宜苟住，忌头铁。"]),
]
_LUCK_COLORS = ["红", "橙", "黄", "绿", "青", "蓝", "紫", "粉", "黑", "白", "银", "金"]
_LUCK_GOOD = ["签到", "摸鱼", "喝水", "早睡", "表白", "下单", "删代码", "写文档", "打扫卫生", "请群友喝奶茶"]
_LUCK_BAD = ["熬夜", "嘴馋", "立 flag", "跟运营讲道理", "空腹喝咖啡", "在群里吵架", "反复横跳"]


def _seeded_rand(*parts: str) -> random.Random:
    seed = "|".join(parts)
    return random.Random(seed)


async def handle_luck(event: Event) -> str:
    """/运势 —— 每日一卦，同一天同一个人结果稳定。"""
    key = _qq_id(event)
    today = time.strftime("%Y-%m-%d")
    rng = _seeded_rand("luck", today, key)

    total = sum(w for _, w, _ in _LUCK_TIERS)
    roll = rng.uniform(0, total)
    acc = 0.0
    tier, _, descs = _LUCK_TIERS[-1]
    for name, weight, ds in _LUCK_TIERS:
        acc += weight
        if roll <= acc:
            tier, descs = name, ds
            break

    num = rng.randint(0, 99)
    color = rng.choice(_LUCK_COLORS)
    good = rng.sample(_LUCK_GOOD, 2)
    bad = rng.sample(_LUCK_BAD, 2)
    return (
        f"🔮 今日运势（{today}）\n"
        f"运势：{tier}\n"
        f"{rng.choice(descs)}\n"
        f"幸运数字：{num}｜幸运色：{color}\n"
        f"宜：{'、'.join(good)}\n"
        f"忌：{'、'.join(bad)}\n"
        f"（娱乐向，准不准都不退钱）"
    )


# ---------------------------------------------------------------- 一言（日期种子）

_ONE_LINERS = [
    "代码写得好，BUG 自然少。",
    "不是你菜，是对手太强——所以先签到攒点分。",
    "世界上最好的语言，是能跑起来的那个。",
    "生产环境的 bug，修一个少一个，乐观点。",
    "今天的努力，是明天的伏笔。",
    "会摸鱼的程序员，才是好程序员。",
    "重启能解决 90% 的问题，剩下 10% 靠重启两次。",
    "需求不会跑，但会变形。",
    "不要相信没有写测试的代码，包括你自己十分钟前写的。",
    "早上不写代码，早上只写 bug。",
    "所谓大神，就是把坑踩完的人。",
    "备份做得好，数据跑不了。",
    "优先级排序，是成年人最后的体面。",
    "框架会过时，基本功不会。",
    "报错信息是朋友，虽然它说话很难听。",
    "能自动化的活，绝不干第二遍。",
    "文档写清楚，半年后的你会感谢现在的你。",
    "小步快跑，比一次做对更重要。",
    "技术选型没有银弹，只有合不合适。",
    "Keep it simple, stupid. 真的。",
    "群友问会不会修电脑？回：会，但只修服务器。",
    "今日事今日毕，明日事明日虑。",
]


async def handle_one(event: Event) -> str:
    """/一言 —— 每日一句，当天不变。"""
    today = time.strftime("%Y-%m-%d")
    idx = int(_seeded_rand("one", today).random() * len(_ONE_LINERS))
    return f"💬 {_ONE_LINERS[idx % len(_ONE_LINERS)]}"


# ---------------------------------------------------------------- 猜数字


async def _game_award(event: Event, game: str, delta: int) -> tuple[bool, dict]:
    """带绑定 JWT 调 ai_game_award；未绑定返回 (False, {})。"""
    try:
        _key, bind = _find_binding(await _gh_read_bindings(), _qq_id(event))
    except Exception:  # noqa: BLE001
        return False, {}
    if not bind:
        return False, {}
    ok, d = await _fkd_rpc("ai_game_award", bind["token"], {"p_game": game, "p_delta": delta},
                           qq_id=_qq_id(event))
    return ok, d if isinstance(d, dict) else {}


async def handle_guess(event: Event, arg: str) -> str:
    """/猜数字 —— 1-100，5 次机会，猜中 +3 分（走游戏发分，有日限）。"""
    _clean_stale()
    key = _qq_id(event)
    arg = arg.strip()
    now = time.time()

    # 带数字 -> 猜；否则 -> 开新局
    if arg and re.fullmatch(r"\d{1,3}", arg):
        num = int(arg)
        if not (1 <= num <= 100):
            return "数字要在 1-100 之间哦。"
        game = _GUESS.get(key)
        if not game or now - game["ts"] > _GUESS_TTL:
            return "当前没有进行中的局。先发 /猜数字 开局（5 次机会，猜中 +3 分）。"
        game["ts"] = now
        game["tries"] -= 1
        if num == game["target"]:
            del _GUESS[key]
            ok, d = await _game_award(event, "guess", _GUESS_PRIZE)
            if ok:
                return (
                    f"🎉 猜中了！答案就是 {num}！\n"
                    f"积分 +{d.get('delta', _GUESS_PRIZE)}，余额 {_fmt_points(d.get('balance'))}（今天游戏额度还剩 {d.get('remain', '?')} 分）"
                )
            msg = d.get("msg", "")
            if msg:
                return f"🎉 猜中了！答案就是 {num}！\n（{msg}）"
            return (
                f"🎉 猜中了！答案就是 {num}！\n"
                f"绑定社区账号才能拿分：/绑定 <社区账号> <QQ号>（{SITE_HINT} 填 QQ 号 + 生成绑定码）"
            )
        hint = "大了" if num > game["target"] else "小了"
        if game["tries"] <= 0:
            del _GUESS[key]
            return f"❌ 次数用完，答案是 {game['target']}。发 /猜数字 再来一局！"
        return f"{hint}！还剩 {game['tries']} 次机会，继续猜～"

    # 开新局
    rng = random.SystemRandom()
    _GUESS[key] = {"target": rng.randint(1, 100), "tries": 5, "ts": now}
    return (
        "🎯 新的一局开始！我想了个 1-100 的数字\n"
        "直接发数字来猜（如「50」），共 5 次机会；猜中 +3 分（需绑定账号）。\n"
        "换一局就再发一次 /猜数字。"
    )


# ---------------------------------------------------------------- roll 骰子


async def handle_roll(event: Event, arg: str) -> str:
    """/roll [NdM] —— 默认 1d100。"""
    m = re.fullmatch(r"(\d{1,2})?[dD](\d{1,4})?", arg.strip())
    n = int(m.group(1) or 1) if m else 1
    sides = int(m.group(2) or 100) if m else 100
    if not (1 <= n <= 10):
        return "骰子数量 1-10 个，别贪心。"
    if not (2 <= sides <= 1000):
        return "骰子面数 2-1000。"
    rolls = [random.SystemRandom().randint(1, sides) for _ in range(n)]
    total = sum(rolls)
    if n == 1:
        return f"🎲 {rolls[0]}（1d{sides}）"
    return f"🎲 {rolls} = {total}（{n}d{sides}）"


async def handle_coin(event: Event) -> str:
    """/抛硬币 —— 正面/反面。"""
    r = random.SystemRandom().choice(["正面", "反面"])
    tail = r.choice(["", "愿好运常伴你左右。", "天意如此，不服再抛。", "这局你说了算。"])
    return f"🪙 {r}" + (f"\n{tail}" if tail else "")


# ---------------------------------------------------------------- 命令注册（block=True 防与 AI 双重回复）

rank_cmd = on_command("积分榜", block=True, aliases={"排行榜", "rank", "积分排行"})
luck_cmd = on_command("运势", block=True, aliases={"luck", "今日运势", "抽签"})
guess_cmd = on_command("猜数字", block=True, aliases={"猜数", "guess", "猜数字游戏"})
one_cmd = on_command("一言", block=True, aliases={"一句", "quote", "毒鸡汤"})
coin_cmd = on_command("抛硬币", block=True, aliases={"硬币", "coin", "抛硬币吧"})
roll_cmd = on_command("roll", block=True, aliases={"掷骰", "骰子", "roll点"})


@rank_cmd.handle()
async def _(matcher: Matcher, bot: Bot, event: Event):
    await ui.send_reply(matcher, bot, event, await handle_rank(event), ui.fun_kb())


@luck_cmd.handle()
async def _(matcher: Matcher, bot: Bot, event: Event):
    await ui.send_reply(matcher, bot, event, await handle_luck(event), ui.fun_kb())


@guess_cmd.handle()
async def _(matcher: Matcher, bot: Bot, event: Event):
    arg = ""
    try:
        arg = str(matcher.get_argument("message") or "")
    except Exception:  # noqa: BLE001
        pass
    await ui.send_reply(matcher, bot, event, await handle_guess(event, arg), ui.fun_kb())


@one_cmd.handle()
async def _(matcher: Matcher, bot: Bot, event: Event):
    await ui.send_reply(matcher, bot, event, await handle_one(event), ui.fun_kb())


@coin_cmd.handle()
async def _(matcher: Matcher, bot: Bot, event: Event):
    await ui.send_reply(matcher, bot, event, await handle_coin(event), ui.fun_kb())


@roll_cmd.handle()
async def _(matcher: Matcher, bot: Bot, event: Event):
    arg = ""
    try:
        arg = str(matcher.get_argument("message") or "")
    except Exception:  # noqa: BLE001
        pass
    await ui.send_reply(matcher, bot, event, await handle_roll(event, arg), ui.fun_kb())


# ---------------------------------------------------------------- 猜数字：裸数字输入
# 开新局提示「直接发数字来猜」，但裸数字只会被 music.pick_num（点歌选序号）先接，
# 没点歌时它又因 block=True 静默吞掉，永远到不了猜数字。故单独加一个 matcher：
# 仅当「纯数字 + 本人有未过期的局」才接管（priority=2，先于点歌的 3 和 AI 的 5）。


def _plain_text(event: Event) -> str:
    """取消息纯文本并剥掉开头的 @提及 / 命令斜杠（QQ 的 @ 一般单独成段，这里兜底）。"""
    try:
        t = event.get_plaintext() or ""
    except Exception:  # noqa: BLE001
        t = ""
    t = re.sub(r"<@[^>]*>", " ", t)
    t = re.sub(r"^\s*@\S+\s*", "", t)
    t = re.sub(r"^[/／\s]+", "", t)
    return t.strip()


def _guess_number_rule(event: Event) -> bool:
    """纯数字 + 本用户有未过期的猜数字局 -> 交给猜数字（不抢点歌/闲聊）。"""
    if not re.fullmatch(r"\d{1,3}", _plain_text(event)):
        return False
    _clean_stale()
    g = _GUESS.get(_qq_id(event))
    return bool(g) and time.time() - g["ts"] <= _GUESS_TTL


guess_num = on_message(rule=Rule(_guess_number_rule), priority=2, block=True)


@guess_num.handle()
async def _(matcher: Matcher, bot: Bot, event: Event):
    await ui.send_reply(matcher, bot, event, await handle_guess(event, _plain_text(event)), ui.fun_kb())


# ---------------------------------------------------------------- 活人小技能（本地，无外部依赖）

def _speaker_name(event: Event) -> str:
    a = getattr(event, "author", None)
    if a is None:
        return "这位群友"
    return getattr(a, "username", None) or getattr(a, "member_openid", None) or getattr(a, "id", "这位群友")


_FOOD_CATS = {
    "正餐": ["火锅", "烧烤", "麻辣烫", "黄焖鸡米饭", "盖浇饭", "牛肉拉面", "螺蛳粉", "煲仔饭", "水饺", "汉堡炸鸡", "日料", "韩式拌饭", "川菜小炒", "东北乱炖", "砂锅粥"],
    "夜宵": ["烤串", "小龙虾", "炒粉干", "关东煮", "炸鸡啤酒", "泡面加蛋", "生煎包", "卤味拼盘"],
    "饮品": ["奶茶", "咖啡", "果茶", "酸奶", "冰美式", "柠檬水", "椰子水"],
    "减脂": ["沙拉", "鸡胸肉杂粮饭", "清汤火锅", "蒸蛋羹", "凉拌菜"],
}
_PRAISE_TEMPLATES = [
    "{t}这人我罩了，又能打又能扛，群里少了你真不行。",
    "说实话，{t}是那种靠谱到让人安心的存在，和你共事/做群友都省心。",
    "{t}身上有种很稀有的劲儿——认真但不较真，这一点本身就挺了不起。",
    "别的不说，{t}的审美和品味一直在线，跟着你混准没错。",
    "{t}这种又聪明又肯兜底的人，建议原地封神。",
    "夸{t}不需要理由：你一来，气氛就对了。",
]
_WAKE_TEMPLATES = [
    "醒醒，别在群里演苦情剧了，天亮了该搬砖搬砖。",
    "兄弟，想都是问题，动才有答案。先把手从键盘上挪开，去做一件最小的事。",
    "你不是不行，是想太多做太少。今天先完成一件，哪怕很小。",
    "别等准备好了，哪有完全准备好的时候。先开枪再瞄准。",
    "焦虑的反义词是具体。把「我要变好」拆成「今天做哪一件」，就成了。",
]
_TONGUE_TWISTERS = [
    "红鲤鱼与绿鲤鱼与驴。",
    "四是四，十是十，十四是十四，四十是四十。",
    "吃葡萄不吐葡萄皮，不吃葡萄倒吐葡萄皮。",
    "板凳宽，扁担长，扁担想绑在板凳上。",
    "黑化肥发灰，灰化肥发黑。",
    "牛郎恋刘娘，刘娘念牛郎。",
]
_XIEHOU = [
    "泥菩萨过江——自身难保。",
    "擀面杖吹火——一窍不通。",
    "黄连树下弹琴——苦中作乐。",
    "半夜吃黄连——暗中叫苦。",
    "外甥打灯笼——照旧（舅）。",
    "小葱拌豆腐——一清二白。",
    "周瑜打黄盖——一个愿打一个愿挨。",
    "芝麻开花——节节高。",
    "骑驴看唱本——走着瞧。",
    "竹篮打水——一场空。",
]


async def handle_eat(event: Event, arg: str) -> str:
    """/吃什么 —— 帮选饭；可指定类别（正餐/夜宵/饮品/减脂）。"""
    arg = (arg or "").strip()
    cat = None
    for k in _FOOD_CATS:
        if k in arg:
            cat = k
            break
    if cat is None:
        cat = random.choice(list(_FOOD_CATS.keys()))
    picks = random.sample(_FOOD_CATS[cat], min(3, len(_FOOD_CATS[cat])))
    main, *others = picks
    tail = "（减脂期也别太狠，偶尔放纵一下）" if cat == "减脂" else ""
    return f"🍜 今天整这个：{main}\n备选：{'、'.join(others) if others else '就它了，别挑了'}\n{tail}"


async def handle_praise(event: Event, arg: str) -> str:
    """/夸夸 —— 夸人（默认夸发言者，可接名字）。"""
    arg = (arg or "").strip()
    t = arg if arg else _speaker_name(event)
    return "✨ " + random.choice(_PRAISE_TEMPLATES).format(t=t)


async def handle_wake(event: Event, arg: str) -> str:
    """/清醒 —— 温柔骂醒。"""
    return "☕ " + random.choice(_WAKE_TEMPLATES)


async def handle_tongue(event: Event) -> str:
    """/绕口令 —— 嘴皮子训练。"""
    return "👅 " + random.choice(_TONGUE_TWISTERS)


async def handle_xiehou(event: Event) -> str:
    """/歇后语 —— 俗语一条。"""
    return "📜 " + random.choice(_XIEHOU)


async def handle_choose(event: Event, arg: str) -> str:
    """/选 <a> <b> ... —— 抉择困难帮选。"""
    opts = [o for o in re.split(r"[\s,，、/]+", (arg or "").strip()) if o]
    if len(opts) < 2:
        return "把选项发给我，用空格或逗号隔开，比如「/选 火锅 烧烤 日料」"
    pick = random.choice(opts)
    rest = [o for o in opts if o != pick]
    return f"别纠结了，就选「{pick}」！\n（其余：{'、'.join(rest) if rest else '闭眼选，都行'}）"


# ---------------------------------------------------------------- 命令注册

eat_cmd = on_command("吃什么", block=True, aliases={"吃啥", "今天吃什么", "点菜", "吃啥好", "eat"})
praise_cmd = on_command("夸夸", block=True, aliases={"夸我", "夸一下", "彩虹屁", "表扬", "鼓励我", "praise"})
wake_cmd = on_command("清醒", block=True, aliases={"骂醒", "清醒一下", "醒醒", "wake"})
tongue_cmd = on_command("绕口令", block=True, aliases={"tongue", "顺口溜"})
xiehou_cmd = on_command("歇后语", block=True, aliases={"xiehou", "俗语", "谚语"})
choose_cmd = on_command("选", block=True, aliases={"选择", "抉择", "帮我选", "choose"})


@eat_cmd.handle()
async def _(matcher: Matcher, bot: Bot, event: Event):
    arg = ""
    try:
        arg = str(matcher.get_argument("message") or "")
    except Exception:  # noqa: BLE001
        pass
    await ui.send_reply(matcher, bot, event, await handle_eat(event, arg), ui.fun_kb())


@praise_cmd.handle()
async def _(matcher: Matcher, bot: Bot, event: Event):
    arg = ""
    try:
        arg = str(matcher.get_argument("message") or "")
    except Exception:  # noqa: BLE001
        pass
    await ui.send_reply(matcher, bot, event, await handle_praise(event, arg), ui.fun_kb())


@wake_cmd.handle()
async def _(matcher: Matcher, bot: Bot, event: Event):
    await ui.send_reply(matcher, bot, event, await handle_wake(event), ui.fun_kb())


@tongue_cmd.handle()
async def _(matcher: Matcher, bot: Bot, event: Event):
    await ui.send_reply(matcher, bot, event, await handle_tongue(event), ui.fun_kb())


@xiehou_cmd.handle()
async def _(matcher: Matcher, bot: Bot, event: Event):
    await ui.send_reply(matcher, bot, event, await handle_xiehou(event), ui.fun_kb())


@choose_cmd.handle()
async def _(matcher: Matcher, bot: Bot, event: Event):
    arg = ""
    try:
        arg = str(matcher.get_argument("message") or "")
    except Exception:  # noqa: BLE001
        pass
    await ui.send_reply(matcher, bot, event, await handle_choose(event, arg), ui.fun_kb())
