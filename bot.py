"""QQ 机器人主入口：NoneBot2 + 官方 QQ 开放平台适配器（WebSocket）。"""

import os

import nonebot
from fastapi import WebSocket
from nonebot.adapters.qq import Adapter as QQAdapter
from starlette.middleware.cors import CORSMiddleware

nonebot.init()

driver = nonebot.get_driver()
driver.register_adapter(QQAdapter)

nonebot.load_plugin("plugins.echo")
nonebot.load_plugin("plugins.skills")
nonebot.load_plugin("plugins.ai")
nonebot.load_plugin("plugins.sign")
nonebot.load_plugin("plugins.ui")
nonebot.load_plugin("plugins.fun")
nonebot.load_plugin("plugins.group_admin")
# 群规自动处罚依赖 group_admin 的底层 API 封装，必须排在它之后加载
nonebot.load_plugin("plugins.moderation")
nonebot.load_plugin("plugins.qwen_image")
nonebot.load_plugin("plugins.music")
nonebot.load_plugin("plugins.mc_inventory")
nonebot.load_plugin("plugins.emoji_sticker")

# 健康检查路由：供 Render / 其他 PaaS 的 Web 服务健康检查使用
_app = nonebot.get_app()

# 跨域（CORS）：状态查询页 /status、/dashboard 若要从别的域名拉 JSON，
# 通过环境变量 AI_CORS_ORIGINS 配置允许的来源（逗号分隔，含 * 则完全放开）。
# 默认不开放跨域，状态数据公开且不使用凭据。
_cors_raw = (os.environ.get("AI_CORS_ORIGINS") or "").strip()
_cors_origins: list[str] = []
if _cors_raw:
    _extra = [o.strip() for o in _cors_raw.split(",") if o.strip()]
    _cors_origins = ["*"] if "*" in _extra else _extra
_app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_methods=["GET", "OPTIONS"],
    allow_headers=["*"],
    allow_credentials=False,
)


@_app.get("/")
async def _health():
    return {"status": "ok"}


# 临时探针：验证 PaaS 网关是否放行 WebSocket 升级（个人号接入前的前置验证）
@_app.websocket("/ws-probe")
async def _ws_probe(websocket: WebSocket):
    await websocket.accept()
    await websocket.send_text("ok")
    await websocket.close()


if __name__ == "__main__":
    nonebot.run()
