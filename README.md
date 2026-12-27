# QQ Bot · NoneBot2 多机器人架构参考

一个基于 **NoneBot2 + QQ 开放平台官方 WebSocket 网关** 的群聊机器人参考实现。不依赖 NapCat / 客户端登录，单进程可挂多个 QQ 号，带多模型降级、工具调用、表情包、群管、签到、背包、状态面板等完整模块。

> 这是**脱敏后的开源参考版**：所有 API Key、机器人 AppID/Secret、管理员标识、社区域名、私有数据仓库地址均已改为环境变量或占位值；第三方版权图片素材未随仓库分发，需按文末说明自行准备。

## 亮点

- **官方网关接入**：`nonebot-adapter-qq` + WebSocket，按 `self_id` 支持双号同群在线，各自独立人设、模型、记忆与冷却。
- **多模型降级**：主模型 429/超时自动按链降级；每个模型名路由到各自的 `(base, key)` 端点，避免"降级到 GLM 却打去 DS 中转"的假降级。
- **工具调用闭环**：模型通过 `send_message` 等工具产出多条消息，发送前经过拆条、人设关卡、思考标签剥离、表情标记解析。
- **表情库**：内置情绪 GIF + 带台词的梗图（带描述/标签/情绪检索）+ 群友收藏，AI 可在文本里写 `【表情:名字】` 真发图片。
- **运行状态面板**：复用 NoneBot 的 FastAPI 应用挂载 `/status`（JSON）与 `/dashboard`（网页），展示在线状态、模型档位、思考 token、调用轨迹。
- **跨重启持久化**：对话状态、签到绑定、群规、表情收藏可落到 GitHub 私有仓库，容器重启不丢。

## 架构速览

```
QQ 开放平台 (WebSocket)
        │
   bot.py / NoneBot2
        │  event.self_id ──► ContextVar 当前机器人号
        ▼
plugins/*.py  ──► _chat() ◄── 多模型端点注册表 + 降级链 + 429 冷却
        │               ▲
        │ 工具调用       │ 多轮上下文 / 群记忆 / 状态持久化
        ▼               │
_clean_parts → _faces_to_emoji → 表情标记解析 → bot.send(event, ...)
        │
/status · /dashboard (同进程 FastAPI 路由)
```

详细设计、踩坑记录和扩展方法见 **[ARCHITECTURE.md](ARCHITECTURE.md)**。

## 目录结构

| 路径 | 说明 |
|---|---|
| `bot.py` | 主入口：注册 QQ 适配器、按依赖顺序加载插件、CORS、`/health` |
| `plugins/ai.py` | 核心：双号隔离、LLM 接入、工具循环、人设、记忆归档、状态面板 |
| `plugins/skills.py` / `skill_tools.py` | 斜杠技能入口与实现（天气/翻译/汇率/搜索/B站/计算/时间…） |
| `plugins/sign.py` / `fun.py` | 站点账号绑定、每日签到、积分排行榜（需对接自建站点） |
| `plugins/ui.py` | 帮助、进群欢迎、群资料卡的动态渲染 |
| `plugins/group_admin.py` / `moderation.py` | 群管指令、群规检索与违规自动处罚、Web 管理接口 |
| `plugins/emoji_sticker.py` | 表情收藏、检索、AI 自动发图 |
| `plugins/mc_inventory.py` | Minecraft 背包/皮肤查询与体素 3D 皮肤渲染 |
| `plugins/music.py` / `qwen_image.py` | 音乐检索 / ModelScope 文生图 |
| `plugins/meme_encyclopedia/` | 通用网络梗百科数据与查询脚本 |
| `plugins/echo.py` | `/echo` 调试指令 |
| `.env.example` | 全量配置模板（85 个键，按模块分组） |

## 快速开始

### 1. 准备 QQ 官方机器人

1. 到 [QQ 开放平台](https://q.qq.com/) 创建机器人应用，拿到 **AppID** 和 **ClientSecret**。
2. 开通所需权限（intents）：`c2c_group_at_messages`、`group_members`、`at_messages`、`interaction` 等。
   > **重要**：`QQ_BOTS` 里写的 intent 必须与平台已开通项一一对应，多写一项未开通的会被网关拒绝并陷入 `InvalidSession` 无限重连。
3. 把机器人加入测试群。

### 2. 安装依赖

```bash
python3.11 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 3. 配置

```bash
cp .env.example .env
```

至少填写：

- `QQ_BOTS`：换成你的 AppID / ClientSecret / intent
- `GL_BOT_ID`：换成你的机器人 QQ 号
- `AI_API_KEY`：智谱 GLM 的 API Key（或其他 OpenAI 兼容服务，配合 `AI_API_BASE`）

单号部署即可直接启动；双号部署再填 `DS_BOT_ID` 与 `QQ_BOTS` 的第二个元素，并按需配置 `DS_*_KEY` 降级链。

### 4. 启动

```bash
python bot.py
```

或后台运行（带 pid 管理）：

```bash
./daemon.sh        # 启动
./stop.sh          # 停止
tail -f bot.log    # 日志
```

Docker / PaaS 部署直接用仓库自带的 `Dockerfile`，监听 `PORT`（默认 8080），`/` 是健康检查。

### 5. 验证

```bash
curl http://127.0.0.1:8080/                    # {"status":"ok"}
curl "http://127.0.0.1:8080/status?detail=1"   # 运行状态与最近对话轨迹
```

在群里 `@你的机器人 /帮助` 查看指令清单。

## 常用指令

| 类别 | 示例 |
|---|---|
| 对话 | `@机器人 你好`、回复机器人上一条消息 |
| 技能 | `/天气 成都`、`/翻译 hello 英文`、`/汇率 美元 人民币`、`/搜索 python`、`/b站 三体` |
| 表情（第二号） | `/发表情 摸鱼`、`/表情搜索 涨价`、`/收藏表情 名字`（回复图片）、`/表情列表` |
| 签到 | `/绑定 <站点账号> <QQ号>`、`/签到`、`/我的`、`/签到统计` |
| 群管 | `/禁言`、`/解禁`、`/群规` 等（见 `plugins/group_admin.py`） |
| 调试 | `/echo hello` |

## 图片素材准备

出于版权考虑，本仓库**不包含**第三方表情包和游戏贴图，运行时对应功能会自动降级（给提示、不报错）：

| 目录 | 用途 | 如何准备 |
|---|---|---|
| `plugins/emoji_assets/bigfish/` | 12 张情绪 GIF | 放入 `moyu.gif`、`aojiao.gif` 等 12 个文件；或自行修改 `emoji_sticker.py` 的 `BUILTIN` |
| `plugins/emoji_assets/whale/` | 带描述的梗图 | 放入 `manifest.json` 与对应 PNG；`manifest.json` 字段见源码 `_load_gallery()` |
| `plugins/mc_assets/items/`、`blocks/` | Minecraft 物品/方块贴图 | 从你有权使用的资源包放入 32×32 PNG |
| `plugins/mc_assets/font.ttf` | 背包图中文渲染字体 | 可替换为任意支持中文的 TTF |

`plugins/emoji_assets/collected/` 为运行时收藏缓存，已 gitignore。

## 安全提示

- **永远不要把 `.env` 提交到公开仓库**；`AI_ADMIN_TOKEN` 和 `MOD_TOKEN` 默认值是 `change-me-*`，上线前务必修改。
- `/status` 与 `/dashboard` 默认本机可用；若要跨域访问，通过 `AI_CORS_ORIGINS` 显式配置来源。状态页不返回 API Key。
- `GH_DATA_TOKEN` 用于写私有数据仓库，建议只授予单个私有仓库的 `Contents: read/write` 权限。
- 如需开放 `/archive-now` 等管理接口，请配好两步验证问题（`AI_ADMIN_QUESTION_*` / `AI_ADMIN_A*`）或强口令。

## 许可

代码采用 [MIT License](LICENSE)。第三方图片、字体、游戏素材的版权归各自权利人所有，本仓库不随附，请自行确认使用许可（例如社区二创表情常见 CC BY-NC 非商用限制）。
