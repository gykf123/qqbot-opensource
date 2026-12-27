"""千问生图技能：调 ModelScope（魔搭）Qwen-Image 文生图，生成后主动推送到群。

用法：
  /千问生图 一只可爱的小猫
  自然语言：@机器人 画一只猫 / 生图 城堡 / 来张赛博朋克城市
  AI 也可调用（qwen_draw 工具）。

生图较慢（约 1-3 分钟）：先被动回一句“生图中”，后台任务完成后**主动推送**图片。
图走 QQ 富媒体上传（服务端拉取图片 URL），不依赖 markdown 域名白名单。
"""

from __future__ import annotations

import asyncio
import re

import httpx
from nonebot import get_bot, on_command
from nonebot.adapters import Bot, Event
from nonebot.adapters.qq import MessageSegment
from nonebot.matcher import Matcher


# --------------------------------------------------------------------------- #
# 配置（.env 可覆盖；默认沿用原插件内置的 ModelScope token 与模型）
# --------------------------------------------------------------------------- #
def _cfg(key: str, default: str = "") -> str:
    try:
        from nonebot import get_driver

        extra = get_driver().config.model_extra or {}
        v = extra.get(key.lower())
        return default if v is None else str(v)
    except Exception:  # noqa: BLE001
        return default


MS_TOKEN = _cfg("QWEN_MS_TOKEN", "")
MS_BASE = _cfg("QWEN_MS_BASE", "https://api-inference.modelscope.cn/").rstrip("/") + "/"
IMAGE_MODEL = _cfg("QWEN_IMAGE_MODEL", "Qwen/Qwen-Image-2.1")
EDIT_MODEL = _cfg("QWEN_IMAGE_EDIT_MODEL", "black-forest-labs/FLUX.2-klein-9B")
MAX_WAIT = int(_cfg("QWEN_IMAGE_MAX_WAIT", "180") or 180)
POLL_INTERVAL = 5

# 简单防刷：同一会话两次生图最小间隔（秒）
_MIN_GAP = 30
_last_draw: dict[str, float] = {}


# --------------------------------------------------------------------------- #
# 文本提取
# --------------------------------------------------------------------------- #
def _event_text(event: Event) -> str:
    try:
        msg = event.get_message()
    except Exception:  # noqa: BLE001
        return ""
    return "".join(str(seg.data.get("text", "")) for seg in msg if seg.type == "text")


def extract_prompt(text: str) -> str:
    """从用户原话里抠出画面描述。"""
    t = (text or "").strip()
    t = re.sub(r"^[/／]?\s*(千问生图|qwen生图|文生图|千问作图|生图|画图)\s*", "", t)
    t = re.sub(r"^(请|帮我|给我|麻烦|帮忙|替我)\s*", "", t)
    t = re.sub(r"^(画\s*[个只张条座幅]?|生成|制作|整一个|来个|来张|抽一?张|设计)\s*", "", t)
    return t.strip("，。,.!！?？~～ ")


# --------------------------------------------------------------------------- #
# ModelScope 文生图 API（异步模式：提交 task → 轮询结果）
# --------------------------------------------------------------------------- #
async def _submit(prompt: str) -> str | None:
    headers = {
        "Authorization": f"Bearer {MS_TOKEN}",
        "Content-Type": "application/json",
        "X-ModelScope-Async-Mode": "true",
    }
    payload = {"model": IMAGE_MODEL, "prompt": prompt}
    async with httpx.AsyncClient(timeout=120) as client:
        resp = await client.post(
            f"{MS_BASE}v1/images/generations", headers=headers, json=payload
        )
        resp.raise_for_status()
        return resp.json().get("task_id")


async def _poll(task_id: str) -> str | None:
    headers = {
        "Authorization": f"Bearer {MS_TOKEN}",
        "X-ModelScope-Task-Type": "image_generation",
    }
    loop = asyncio.get_event_loop()
    deadline = loop.time() + MAX_WAIT
    async with httpx.AsyncClient(timeout=30) as client:
        while loop.time() < deadline:
            try:
                resp = await client.get(
                    f"{MS_BASE}v1/tasks/{task_id}", headers=headers
                )
                data = resp.json()
            except Exception:  # noqa: BLE001
                await asyncio.sleep(POLL_INTERVAL)
                continue
            status = data.get("task_status")
            if status == "SUCCEED":
                imgs = data.get("output_images") or []
                return imgs[0] if imgs else None
            if status == "FAILED":
                return None
            await asyncio.sleep(POLL_INTERVAL)
    return None


async def draw_and_send(
    bot: Bot, group_openid: str, prompt: str, event: object | None = None
) -> None:
    """后台任务：生图完成后推送图片到群。

    带 event 就用 bot.send(event, ...) 被动回复（msg_id 60 分钟内有效，生图 1-3 分钟够用），
    不占主动配额；不带 event 才退回主动消息。
    """

    async def _out(msg) -> None:
        if event is not None:
            await bot.send(event, msg)
        else:
            await bot.send_to_group(group_openid, msg)

    try:
        task_id = await _submit(prompt)
        if not task_id:
            await _out("生图任务提交失败，请稍后重试")
            return
        url = await _poll(task_id)
        if not url:
            await _out("图片生成失败或超时了，请稍后重试")
            return
        await _out(MessageSegment.image(url))
    except Exception as exc:  # noqa: BLE001
        try:
            await _out(f"生图出错：{exc}")
        except Exception:  # noqa: BLE001
            pass


# --------------------------------------------------------------------------- #
# 统一入口：斜杠指令 / 自然语言 / AI 工具共用
# --------------------------------------------------------------------------- #
async def route_draw(event: Event, raw_text: str) -> str:
    """返回立即回复文本；同时在后台派发生图任务（成功后主动推图）。"""
    prompt = extract_prompt(raw_text)
    if not prompt:
        return "想画什么？例如：/千问生图 一只可爱的小猫"
    gid = getattr(event, "group_openid", None)
    if not gid:
        return "生图比较慢，请在群里 @我 使用～"

    key = f"{gid}:{getattr(event, 'get_user_id', lambda: '')()}"
    now = asyncio.get_event_loop().time()
    last = _last_draw.get(key, 0.0)
    if now - last < _MIN_GAP:
        return "别急，上一张还在画，稍等一会儿再来吧～"
    _last_draw[key] = now

    bot = get_bot()
    asyncio.create_task(draw_and_send(bot, gid, prompt, event))
    return f"🎨 少女冥想中：{prompt}\n预计 1-3 分钟，画好自动发出～"


# --------------------------------------------------------------------------- #
# 斜杠指令
# --------------------------------------------------------------------------- #
draw_cmd = on_command(
    "千问生图",
    block=True,
    aliases={"生图", "画图", "文生图", "qwen生图", "千问作图"},
)


@draw_cmd.handle()
async def _(matcher: Matcher, bot: Bot, event: Event):
    reply = await route_draw(event, _event_text(event))
    await matcher.finish(reply)
