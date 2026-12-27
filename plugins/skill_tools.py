"""技能工具集：无需 LLM 即可直接执行的一组能力。

每个技能都是 async 函数，供 plugins/skills.py 调用。
全部使用免费、免 key 的公开 API。
"""

from __future__ import annotations

import html
import json
import os
import re
import sys
import urllib.parse
from typing import Any

import httpx
from bs4 import BeautifulSoup

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)

# ---------------------------------------------------------------- 天气

WMO = {
    0: "晴", 1: "晴间多云", 2: "多云", 3: "阴",
    45: "雾", 48: "霜雾", 51: "小毛毛雨", 53: "毛毛雨", 55: "大毛毛雨",
    61: "小雨", 63: "中雨", 65: "大雨", 66: "冻雨", 67: "强冻雨",
    71: "小雪", 73: "中雪", 75: "大雪", 77: "雪粒",
    80: "阵雨", 81: "强阵雨", 82: "暴雨", 85: "阵雪", 86: "强阵雪",
    95: "雷阵雨", 96: "雷阵雨伴冰雹", 99: "强雷暴",
}

# 内置城市表（沙箱内地理编码 API 不可用，用固定表覆盖常用城市）
CITIES: dict[str, tuple[float, float]] = {
    "北京": (39.9042, 116.4074), "上海": (31.2304, 121.4737),
    "广州": (23.1291, 113.2644), "深圳": (22.5431, 114.0579),
    "杭州": (30.2741, 120.1551), "南京": (32.0603, 118.7969),
    "成都": (30.5728, 104.0668), "重庆": (29.5630, 106.5516),
    "武汉": (30.5928, 114.3055), "西安": (34.3416, 108.9398),
    "天津": (39.3434, 117.3616), "苏州": (31.2989, 120.5853),
    "长沙": (28.2282, 112.9388), "郑州": (34.7466, 113.6254),
    "青岛": (36.0671, 120.3826), "沈阳": (41.8057, 123.4315),
    "大连": (38.9140, 121.6147), "哈尔滨": (45.8038, 126.5349),
    "济南": (36.6512, 117.1201), "合肥": (31.8206, 117.2272),
    "福州": (26.0745, 119.2965), "厦门": (24.4798, 118.0894),
    "昆明": (25.0389, 102.7183), "贵阳": (26.6470, 106.6302),
    "南宁": (22.8170, 108.3665), "太原": (37.8706, 112.5489),
    "石家庄": (38.0428, 114.5149), "南昌": (28.6820, 115.8579),
    "兰州": (36.0611, 103.8343), "乌鲁木齐": (43.8256, 87.6168),
    "拉萨": (29.6520, 91.1721), "呼和浩特": (40.8424, 111.7492),
    "海口": (20.0444, 110.1999), "三亚": (18.2528, 109.5119),
    "温州": (27.9938, 120.6994), "宁波": (29.8683, 121.5440),
    "无锡": (31.4912, 120.3119), "常州": (31.8107, 119.9735),
    "徐州": (34.2058, 117.2848), "南通": (31.9802, 120.8943),
    "扬州": (32.3936, 119.4127), "烟台": (37.4638, 121.4479),
    "洛阳": (34.6197, 112.4540), "潍坊": (36.7069, 119.1618),
    "唐山": (39.6303, 118.1804), "秦皇岛": (39.9354, 119.6005),
    "洛阳": (34.6197, 112.4540), "东莞": (23.0207, 113.7518),
    "佛山": (23.0219, 113.1216), "珠海": (22.2707, 113.5767),
    "中山": (22.5170, 113.3927), "惠州": (23.1115, 114.4162),
}

_ALIAS = {
    "北京市": "北京", "上海市": "上海", "广州市": "广州", "深圳市": "深圳",
    "杭州市": "杭州", "南京市": "南京", "成都市": "成都", "武汉市": "武汉",
    "西安市": "西安", "beijing": "北京", "shanghai": "上海", "guangzhou": "广州",
    "shenzhen": "深圳", "hangzhou": "杭州", "chengdu": "成都", "wuhan": "武汉",
}

# 省份/自治区 → 代表城市（问「陕西天气」按省会西安处理）
_PROVINCE_CITY = {
    "陕西": "西安", "广东": "广州", "江苏": "南京", "浙江": "杭州",
    "四川": "成都", "湖北": "武汉", "湖南": "长沙", "河南": "郑州",
    "山东": "济南", "河北": "石家庄", "山西": "太原", "安徽": "合肥",
    "福建": "福州", "江西": "南昌", "辽宁": "沈阳", "吉林": "长春",
    "黑龙江": "哈尔滨", "青海": "西宁", "甘肃": "兰州",
    "云南": "昆明", "贵州": "贵阳", "海南": "海口",
    "广西": "南宁", "内蒙古": "呼和浩特", "宁夏": "银川",
    "新疆": "乌鲁木齐", "西藏": "拉萨",
}


def _find_city(name: str) -> tuple[str, float, float] | None:
    key = name.strip().replace("市", "").replace(" ", "")
    key = _ALIAS.get(key, key)
    for cand in (key, name.strip(), name.strip().replace("市", "")):
        if cand in CITIES:
            lat, lon = CITIES[cand]
            return cand, lat, lon
    for cname, (lat, lon) in CITIES.items():
        if cname in name:
            return cname, lat, lon
    return None


async def skill_weather(city: str) -> str:
    """查询城市天气。"""
    found = _find_city(city)
    if not found:
        cities = "、".join(list(CITIES.keys())[:20])
        return f"没找到城市「{city}」，目前支持：{cities} 等常用城市。"
    cname, lat, lon = found
    url = (
        "https://api.open-meteo.com/v1/forecast"
        f"?latitude={lat}&longitude={lon}"
        "&current=temperature_2m,relative_humidity_2m,weather_code,wind_speed_10m"
        "&daily=temperature_2m_max,temperature_2m_min&timezone=Asia%2FShanghai&forecast_days=1"
    )
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.get(url)
        d = r.json()
    cur = d["current"]
    daily = d["daily"]
    code = cur["weather_code"]
    return (
        f"{cname}：{WMO.get(code, '未知')}，{cur['temperature_2m']}°C"
        f"（今日 {daily['temperature_2m_min'][0]}~{daily['temperature_2m_max'][0]}°C）"
        f"，湿度 {cur['relative_humidity_2m']}%，风速 {cur['wind_speed_10m']}km/h"
    )


# ---------------------------------------------------------------- 翻译

_LANG_NAMES = {
    "中文": "中文", "英文": "英文", "英语": "英文", "日文": "日文", "日语": "日文",
    "韩文": "韩文", "法文": "法文", "德文": "德文", "俄文": "俄文",
    "西班牙文": "西班牙文", "泰文": "泰文", "越南语": "越南语", "繁体中文": "繁体中文",
}

# 翻译走智谱模型（免费），避免第三方接口的每日配额限制
_TRANSLATE_API = "https://open.bigmodel.cn/api/paas/v4/chat/completions"
_TRANSLATE_KEY = os.environ.get("TRANSLATE_KEY", "")
_TRANSLATE_MODEL = "glm-4-flash"


def _norm_lang(name: str) -> str:
    n = name.strip()
    for kw, val in _LANG_NAMES.items():
        if kw in n:
            return val
    if re.fullmatch(r"(zh|en|ja|ko|fr|de|ru|es|th|vi)", n, re.I):
        return {"zh": "中文", "en": "英文"}.get(n.lower(), n)
    return "中文"


async def skill_translate(text: str, to_lang: str = "中文") -> str:
    """翻译文本到指定语言（走智谱模型）。"""
    text = text.strip()
    if not text:
        return "没东西可翻。"
    target = _norm_lang(to_lang)
    payload = {
        "model": _TRANSLATE_MODEL,
        "messages": [
            {
                "role": "user",
                "content": (
                    f"请把下面这段文本翻译成{target}。\n"
                    f"只输出翻译结果，不要任何解释、不要引号。\n\n"
                    f"原文：{text}"
                ),
            }
        ],
        "temperature": 0.3,
        "max_tokens": 2048,
    }
    headers = {
        "Authorization": f"Bearer {_TRANSLATE_KEY}",
        "Content-Type": "application/json",
    }
    async with httpx.AsyncClient(timeout=40) as c:
        r = await c.post(_TRANSLATE_API, json=payload, headers=headers)
        if r.status_code != 200:
            return f"翻译接口出错（HTTP {r.status_code}）。"
        d = r.json()
    out = (d["choices"][0]["message"]["content"] or "").strip()
    if not out:
        return "翻译失败，稍后再试。"
    return f"译文：{out}"



# ---------------------------------------------------------------- 汇率

_CURRENCY_NAMES = {
    "美元": "USD", "美金": "USD", "人民币": "CNY", "元": "CNY", "人民币元": "CNY",
    "欧元": "EUR", "英镑": "GBP", "日元": "JPY", "韩元": "KRW", "港币": "HKD",
    "澳元": "AUD", "加元": "CAD", "新币": "SGD", "瑞士法郎": "CHF",
    "泰铢": "THB", "卢布": "RUB", "印度卢比": "INR", "巴西雷亚尔": "BRL",
}


def _to_code(name: str) -> str:
    n = name.strip().upper()
    if re.fullmatch(r"[A-Z]{3}", n):
        return n
    return _CURRENCY_NAMES.get(name.strip(), "")


async def skill_rate(base: str, target: str) -> str:
    """查询货币汇率。"""
    b = _to_code(base)
    t = _to_code(target)
    if not b or not t:
        return f"不认识的货币：{base if not b else target}，支持 USD/CNY/EUR/JPY/GBP/HKD/KRW 等。"
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.get(f"https://api.exchangerate-api.com/v4/latest/{b}")
        d = r.json()
    rate = d["rates"].get(t)
    if rate is None:
        return f"没有 {b}→{t} 的汇率数据。"
    inv = f"（1 {t} ≈ {1/rate:.4f} {b}）" if rate else ""
    return f"1 {b} = {rate:.4f} {t} {inv}｜数据日期 {d.get('date', '未知')}"


# ---------------------------------------------------------------- 搜索

async def skill_suggest(keyword: str) -> str:
    """搜索联想词（Baidu suggest，GBK 解码）。"""
    url = f"https://suggestion.baidu.com/su?action=opensearch&wd={httpx.QueryParams({'wd': keyword})['wd']}"
    async with httpx.AsyncClient(timeout=10) as c:
        r = await c.get(url)
    text = r.content.decode("gbk", errors="ignore")
    m = re.search(r"\[.*\]", text)
    if not m:
        return f"没有找到「{keyword}」的联想词。"
    import json

    try:
        data = json.loads(m.group(0))
        words = data[1] if len(data) > 1 else []
    except Exception:  # noqa: BLE001
        words = []
    if not words:
        return f"没有找到「{keyword}」的联想词。"
    return f"「{keyword}」相关搜索：\n" + "\n".join(f"· {w}" for w in words[:8])


async def skill_bilibili(keyword: str) -> str:
    """搜索 B 站视频。"""
    url = (
        "https://api.bilibili.com/x/web-interface/search/type"
        f"?search_type=video&keyword={httpx.QueryParams({'keyword': keyword})['keyword']}"
    )
    headers = {"User-Agent": UA, "Referer": "https://search.bilibili.com/"}
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.get(url, headers=headers)
    d = r.json()
    if d.get("code") != 0:
        return "B 站搜索失败，稍后再试。"
    results = (d.get("data") or {}).get("result") or []
    if not results:
        return f"没搜到和「{keyword}」相关的视频。"
    lines = []
    for item in results[:5]:
        title = re.sub(r"<[^>]+>", "", item.get("title", ""))
        author = item.get("author", "")
        play = item.get("play", 0)
        bvid = item.get("bvid", "")
        lines.append(f"· {title}\n  UP:{author} | 播放:{play} | https://www.bilibili.com/video/{bvid}")
    return f"「{keyword}」相关视频：\n" + "\n".join(lines)


# ---------------------------------------------------------------- 计算


async def skill_calc(expr: str) -> str:
    """计算数学表达式。"""
    expr = expr.strip()
    safe = re.sub(r"[^0-9+\-*/().%^ ]", "", expr)
    if not safe or len(safe) > 200:
        return "算式不合法或太长了。"
    try:
        val = eval(safe, {"__builtins__": {}}, {})  # noqa: S307 - 已做字符白名单过滤
    except Exception as exc:  # noqa: BLE001
        return f"算错了：{exc}"
    try:
        if isinstance(val, float) and val.is_integer():
            val = int(val)
    except Exception:  # noqa: BLE001
        pass
    return f"{expr} = {val}"


# ---------------------------------------------------------------- 时间


async def skill_time(city: str = "北京时间") -> str:
    """查询当前时间。"""
    from datetime import datetime, timedelta, timezone

    now_utc = datetime.now(timezone.utc)
    offset = 8 if "北京" in city or "utc+8" in city.lower() else 0
    tz = timezone(timedelta(hours=offset))
    now = now_utc.astimezone(tz)
    week = "一二三四五六日"[now.weekday()]
    return f"{city}：{now.strftime('%Y-%m-%d %H:%M:%S')}（周{week}）"


# ---------------------------------------------------------------- 笑话

_JOKES = [
    "程序员最怕的三件事：需求变更、上线报错、以及老板说“很简单，就改一行”。",
    "我昨天在键盘上看到了一个 bug，今天它就变成两个了。",
    "程序员的浪漫：我把你写进了注释里，这样你就永远和我在一起了。",
    "世界上最大的 IDE 是互联网，因为它里面什么都有。",
    "问：代码和咖啡的关系？答：没有咖啡，代码就无法编译成快乐。",
    "AI 说它很自信。医生说它需要休息。程序员说：都别吵了，先看日志。",
]


async def skill_joke() -> str:
    """随机来条段子。"""
    import random

    return random.choice(_JOKES)


# ---------------------------------------------------------------- 梗百科（离线查梗）

# 梗百科 skill 目录：脚本自己定位 data/，无需切工作目录，仅依赖标准库。
# 与代码同目录部署（COPY . .），路径相对本文件，不受启动 cwd 影响。
_MEME_SKILL_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "meme_encyclopedia")
_MEME_LOOKUP = os.path.join(_MEME_SKILL_DIR, "scripts", "lookup.py")


async def skill_meme(query: str) -> str:
    """离线查中文网络梗/缩写/黑话的含义、出处、年代、用法。

    调用梗百科 skill 的 lookup.py（纯标准库、无网络），返回人类可读的词条。
    传给模型后由模型按「含义→出处→用法→易错点」自然复述，不整段粘贴。
    """
    import asyncio

    q = (query or "").strip()
    if not q:
        return "查梗需要先给个梗名或关键词。"
    # 拒绝把整句长文直接塞进去；模型侧应先抽梗名，这里再做一层兜底截断
    if len(q) > 80:
        q = q[:80]
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, _MEME_LOOKUP, q,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await asyncio.wait_for(proc.communicate(), timeout=15)
    except asyncio.TimeoutError:
        return "查梗超时了，换个说法再试。"
    except Exception as exc:  # noqa: BLE001
        return f"查梗暂时不可用：{exc}"
    text = out.decode("utf-8", "replace").strip()
    if not text:
        detail = err.decode("utf-8", "replace").strip()
        return f"本地梗库没查到「{q}」" + (f"（{detail[:100]}）" if detail else "")
    return text


# ---------------------------------------------------------------- LLM 轻量提炼（复用智谱免费模型）

async def _llm_chat(prompt: str, sys_prompt: str = "", max_tokens: int = 800) -> str:
    """用智谱 GLM 免费模型做轻量文本处理（提炼/摘要）。失败返回空串。"""
    msgs = []
    if sys_prompt:
        msgs.append({"role": "system", "content": sys_prompt})
    msgs.append({"role": "user", "content": prompt})
    payload = {"model": _TRANSLATE_MODEL, "messages": msgs, "temperature": 0.3, "max_tokens": max_tokens}
    headers = {"Authorization": f"Bearer {_TRANSLATE_KEY}", "Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=45) as c:
            r = await c.post(_TRANSLATE_API, json=payload, headers=headers)
            if r.status_code != 200:
                return ""
            d = r.json()
        return (d["choices"][0]["message"]["content"] or "").strip()
    except Exception:  # noqa: BLE001
        return ""


# ---------------------------------------------------------------- 联网：搜索 + 阅读网页

async def skill_web_fetch(
    url: str, max_chars: int = 3500, browser: bool = False, auto_browser: bool = True
) -> str:
    """抓取并阅读网页正文（去除脚本/样式/导航/广告等噪声，返回纯文本）。

    browser=True 或静态抓取拿到的正文太少（JS 壳页面）/提示需要 JavaScript 时，
    自动换无头 Chromium 真渲染一遍再取正文（见 plugins/browser_tool.py）。
    """
    if not re.match(r"https?://", url or ""):
        return "只支持 http/https 链接。"

    async def _by_browser() -> str | None:
        # import / 启动失败都当「没有浏览器」处理，别把静态抓取一起带崩
        try:
            from .browser_tool import browser_read
            out = await browser_read(url, max_chars)
        except Exception:  # noqa: BLE001
            return None
        # 浏览器不可用/打不开时返回 None，让调用方退回静态结果
        if out.startswith(("浏览器不可用", "浏览器打开失败")):
            return None
        return out

    if browser:
        got = await _by_browser()
        if got:
            return got

    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=True, headers={"User-Agent": UA}) as c:
            r = await c.get(url)
            r.raise_for_status()
            raw = r.text
    except Exception as exc:  # noqa: BLE001
        # 静态抓不动（403/证书/超时）→ 试真浏览器
        got = await _by_browser() if auto_browser else None
        return got or f"抓取失败：{exc}"
    try:
        soup = BeautifulSoup(raw, "lxml")
        for tag in soup(("script", "style", "noscript", "svg", "iframe", "form", "nav", "footer", "header", "aside")):
            tag.decompose()
        title = soup.title.get_text(strip=True) if soup.title else ""
        root = soup.find("article") or soup.body or soup
        blocks = []
        seen: set[str] = set()
        for el in root.find_all(["p", "h1", "h2", "h3", "li"]):
            t = el.get_text(" ", strip=True)
            if len(t) < 15 or t in seen:
                continue
            if any(k in t for k in ("立即下载", "客户端下载", "扫码下载", "点击下载")):
                continue
            seen.add(t)
            blocks.append(t)
        content = "\n".join(blocks)
        if len(content) < 200:
            for el in root.find_all("div"):
                t = el.get_text(" ", strip=True)
                if len(t) >= 30:
                    blocks.append(t)
            content = "\n".join(blocks)
        content = re.sub(r"\n{2,}", "\n", content).strip()
        if not content:
            content = (root.get_text("\n", strip=True) or "")[:max_chars]
        if len(content) > max_chars:
            content = content[:max_chars] + "\n…（正文已截断，更多见原链接）"
        # 正文太少，或页面自己说「要启用 JavaScript」→ 静态抓的是壳，换真浏览器
        low = content.lower()
        if auto_browser and (
            len(content) < 200 or "请启用javascript" in low or "enable javascript" in low
        ):
            got = await _by_browser()
            if got:
                return got
        return f"【{title}】\n来源：{url}\n\n{content}"
    except Exception as exc:  # noqa: BLE001
        return f"解析正文失败：{exc}"


# ---------------------------------------------------------------- 实时热榜


async def skill_hot_list(n: int = 8) -> str:
    """实时热搜榜：微博热搜 top N（60s API，免 key）。供「今日热点/热搜」类查询直接取真数据。"""
    try:
        async with httpx.AsyncClient(timeout=12, headers={"User-Agent": UA}) as c:
            r = await c.get("https://60s.viki.moe/v2/weibo")
        items = ((r.json() or {}).get("data")) or []
        rows = []
        for i, it in enumerate(items[:n], 1):
            title = str(it.get("title") or "").strip()
            if not title:
                continue
            hot = it.get("hot_value")
            rows.append(f"{i}. {title}" + (f"（热度 {hot}）" if hot else ""))
        if rows:
            return "微博实时热搜榜：\n" + "\n".join(rows)
        return "热搜榜暂时没拿到数据。"
    except Exception as exc:  # noqa: BLE001
        return f"热搜榜获取失败：{exc}"


async def _resolve_jump(c: "httpx.AsyncClient", url: str) -> str:
    """解析搜索引擎的跳转链接（搜狗 /link?url=、360 /link?m=）拿到真实地址。

    拿不到就原样返回——有个能点的链接总比没有强。
    """
    if not url:
        return url
    try:
        r = await c.get(url, follow_redirects=False)
        loc = r.headers.get("location") or ""
        if loc.startswith("http"):
            return loc
    except Exception:  # noqa: BLE001
        pass
    return url


def _parse_serp(html_text: str, base: str, limit: int = 5) -> list[tuple[str, str]]:
    """从搜索引擎结果页提取 (标题, 链接)。

    通用做法：所有 h2/h3 里的 a 标签都算候选，再过滤站内导航/聚合页。
    比给每个源写专用正则抗结构改动——搜狗、360、必应改版都能兜住。
    """
    soup = BeautifulSoup(html_text, "lxml")
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for h in soup.find_all(["h2", "h3"]):
        a = h.find("a", href=True)
        if not a:
            continue
        title = a.get_text(" ", strip=True)
        href = a["href"].strip()
        if not title or len(title) < 6 or title in seen:
            continue
        if href.startswith("//"):
            href = "https:" + href
        elif href.startswith("/"):
            href = base.rstrip("/") + href
        if not href.startswith("http"):
            continue
        # 过滤站内聚合页/无关导航
        if any(k in href for k in ("/link?url=", "/link?m=")):
            pass  # 跳转链接，后面再解析
        elif any(b in href for b in ("sogou.com", "so.com", "baidu.com", "bing.com")):
            continue
        seen.add(title)
        out.append((title, href))
        if len(out) >= limit:
            break
    return out


async def _search_bing(c: "httpx.AsyncClient", q: str, n: int) -> list[tuple[str, str]] | None:
    """主源：必应。机房 IP 常被风控成验证页（200 但无 h2 结果），失败就换源。"""
    r = await c.get(f"https://cn.bing.com/search?q={q}")
    r.raise_for_status()
    items = re.findall(r"<h2><a[^>]*href=\"([^\"]+)\"[^>]*>(.*?)</a>", r.text, re.S)
    results: list[tuple[str, str]] = []
    for href, title in items:
        title = html.unescape(re.sub(r"<[^>]+>", "", title)).strip()
        if href.startswith("http") and title and "bing.com" not in href:
            results.append((title, href))
        if len(results) >= n:
            break
    return results or None


async def _search_sogou(c: "httpx.AsyncClient", q: str, n: int) -> list[tuple[str, str]] | None:
    """备源 1：搜狗。结果标题干净，链接是 /link?url= 跳转，逐个解析真实地址。"""
    r = await c.get(
        f"https://www.sogou.com/web?query={q}",
        headers={"Referer": "https://www.sogou.com/"},
    )
    r.raise_for_status()
    r.encoding = r.encoding or "utf-8"
    hits = _parse_serp(r.text, "https://www.sogou.com", n)
    if not hits:
        return None
    return [(t, await _resolve_jump(c, u)) for t, u in hits]


async def _search_so(c: "httpx.AsyncClient", q: str, n: int) -> list[tuple[str, str]] | None:
    """备源 2：360 搜索。同样有 /link?m= 跳转。"""
    r = await c.get(
        f"https://www.so.com/s?q={q}",
        headers={"Referer": "https://www.so.com/"},
    )
    r.raise_for_status()
    hits = _parse_serp(r.text, "https://www.so.com", n)
    if not hits:
        return None
    return [(t, await _resolve_jump(c, u)) for t, u in hits]


async def skill_web_search(query: str, n: int = 5) -> str:
    """联网搜索：多源 fallback（必应 → 搜狗 → 360 → 百度联想）。

    单个爬虫源在云厂商出口 IP 上迟早被风控，所以不把宝押在一个站点上；
    每个源独立超时，任一成功即返回，全挂才告诉用户「稍后再试」。
    """
    from nonebot.log import logger

    q = urllib.parse.quote((query or "").strip() or "今日热点")
    # 每个源的超时单独压：主源 10s、备源 8s。总耗时上限 ≈ 26s，
    # 再往上用户那边「正在处理」就压不住了。
    sources: list[tuple[str, object, float]] = [
        ("必应", _search_bing, 10.0),
        ("搜狗", _search_sogou, 8.0),
        ("360", _search_so, 8.0),
    ]
    results: list[tuple[str, str]] = []
    used = ""
    for label, fn, tmo in sources:
        try:
            async with httpx.AsyncClient(
                timeout=tmo,
                headers={"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"},
                follow_redirects=True,
            ) as c:
                got = await fn(c, q, n)
            if got:
                results, used = got, label
                break
            logger.warning(f"[搜索] {label} 无结果（可能被风控），换下一个源")
        except Exception as exc:  # noqa: BLE001
            logger.opt(exception=exc).warning(f"[搜索] {label} 失败，换下一个源")

    if not results:
        # 回退：百度联想词（GBK 编码）。至少给用户几个可换的关键词。
        try:
            async with httpx.AsyncClient(timeout=8) as c:
                r2 = await c.get(f"https://suggestion.baidu.com/su?wd={q}")
            data = json.loads(r2.content.decode("gbk", "ignore"))
            sugg = data.get("s", [])
            if sugg:
                return "（搜索引擎暂不可用，百度联想词）搜索「{}」：\n".format(query) + "\n".join(
                    f"- {s}" for s in sugg[:8]
                )
        except Exception:  # noqa: BLE001
            # 这个接口对云 IP 经常返回空/HTML 错误页，属于常态，别刷 traceback
            logger.debug("[搜索] 百度联想兜底失败（可能被风控）")
        return f"联网搜索「{query}」暂时失败，稍后再试。"

    # 自动抓取前 2 条正文，提炼成要点，让模型能直接阅读作答
    summaries = []
    for t, h in results[:2]:
        # 搜索阶段的补充阅读不自动开浏览器：每条 5~10s，两条就能把回复拖到超时。
        # 真需要 JS 渲染时，交给模型自己决定是否调 browser_open。
        s = await skill_web_fetch(h, auto_browser=False)
        if s.startswith("抓取失败") or s.startswith("解析正文失败"):
            continue
        summaries.append(s)
    parts = []
    if summaries:
        brief = await _llm_chat(
            f"以下是关于「{query}」的搜索结果正文。请提炼成最多 3 条要点，"
            f"每条一句中文、包含关键事实，不要编造；若信息不足就如实说。\n\n"
            + "\n\n".join(summaries)[:6000]
        )
        if brief:
            parts.append(f"关于「{query}」的检索要点：\n{brief}")
        else:
            parts.append("检索到的部分正文：\n" + "\n\n".join(summaries[:1]))
    else:
        parts.append(f"搜索引擎（{used}）返回的结果标题：\n"
                     + "\n".join(f"- {t}" for t, _ in results)
                     + "\n（正文没抓到，需要时对具体链接调 browser_open 用真浏览器打开）")
    # 来源链接放在末尾，避免开头一堆 URL 干扰模型对资料的利用
    parts.append(
        "来源链接：\n" + "\n".join(f"- {t} {h}" for t, h in results)
    )
    return "\n".join(parts)


# ---------------------------------------------------------------- IP 归属地

async def skill_ip(target: str = "") -> str:
    """查询 IP 归属地。留空查机器人自己的出口 IP；给了 IP 或含 IP 的文本就查那个。"""
    import asyncio as _asyncio

    m = re.search(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b", target or "")
    ip = m.group(1) if m else ""
    if ip and any(int(o) > 255 for o in ip.split(".")):
        return f"「{ip}」不是合法的 IPv4 地址。"
    # 主源 ip-api（限流 15次/分钟），失败重试一次，再挂走备用源 ipwho.is
    for attempt in range(2):
        url = f"http://ip-api.com/json/{ip}?lang=zh-CN&fields=status,message,country,regionName,city,isp,query"
        try:
            async with httpx.AsyncClient(timeout=15) as c:
                r = await c.get(url)
            d = r.json()
            if d.get("status") == "success":
                q = d.get("query") or ip or "（机器人出口 IP）"
                loc = " ".join(x for x in [d.get("country", ""), d.get("regionName", ""), d.get("city", "")] if x)
                isp = d.get("isp", "")
                return f"IP {q}：{loc or '未知地区'}" + (f"｜{isp}" if isp else "")
            if d.get("status") == "fail" and "rate" not in str(d.get("message", "")).lower() and "limit" not in str(d.get("message", "")).lower():
                return f"查不到「{ip or '本机'}」的归属地：{d.get('message', '未知错误')}"
        except Exception:  # noqa: BLE001
            pass
        await _asyncio.sleep(1.5)
    # 备用源
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.get(f"https://ipwho.is/{ip}")
        d = r.json()
        if d.get("success"):
            loc = " ".join(x for x in [d.get("country", ""), d.get("region", ""), d.get("city", "")] if x)
            isp = (d.get("connection") or {}).get("isp", "")
            return f"IP {d.get('ip') or ip}：{loc or '未知地区'}" + (f"｜{isp}" if isp else "")
        return f"查不到「{ip or '本机'}」的归属地（{d.get('message', '未知错误')}）。"
    except Exception as exc:  # noqa: BLE001
        return f"IP 查询接口暂时不可用（{exc}）。"


# ---------------------------------------------------------------- 注册表

SKILLS: dict[str, Any] = {
    "weather": skill_weather,
    "translate": skill_translate,
    "rate": skill_rate,
    "suggest": skill_suggest,
    "bilibili": skill_bilibili,
    "calc": skill_calc,
    "time": skill_time,
    "joke": skill_joke,
    "ip": skill_ip,
    "search": skill_web_search,
    "fetch": skill_web_fetch,
}
