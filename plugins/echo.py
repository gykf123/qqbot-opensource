from nonebot import on_command
from nonebot.adapters.qq import MessageSegment
from nonebot.matcher import Matcher

echo = on_command("echo", block=True, aliases={"复读"})


@echo.handle()
async def handle_echo(matcher: Matcher):
    args = matcher.get_argument("text", arg_type=str)
    await matcher.finish(MessageSegment.text(args or "（复读机空空如也）"))
