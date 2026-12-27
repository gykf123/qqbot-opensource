# 架构设计与踩坑笔记

这份文档讲清楚"为什么这么写"，而不只是"写了什么"。大部分设计都是线上踩坑后修正的结果，照抄时可以直接避开。

---

## 1. 整体分层

```
┌─────────────────────────────────────────────────────────────┐
│  QQ 开放平台  ──WebSocket──►  nonebot-adapter-qq            │
└───────────────────────────┬─────────────────────────────────┘
                            │  GroupAtMessageCreateEvent / ...
                            ▼
┌─────────────────────────────────────────────────────────────┐
│  bot.py：适配器注册、插件按依赖顺序加载、CORS、/health        │
└───────────────────────────┬─────────────────────────────────┘
                            ▼
┌─────────────────────────────────────────────────────────────┐
│  消息入口层                                                  │
│  · _clean_text()  剥 @前缀 / 指令别名                         │
│  · _should_reply() 判定 @ / 点名 / 回复上一条                 │
│  · _check_block() 防注入与群管理越权（白名单跳过）            │
└───────────────────────────┬─────────────────────────────────┘
                            ▼
┌─────────────────────────────────────────────────────────────┐
│  AI 核心（plugins/ai.py）                                    │
│  _context / 群记忆 / 人设 → _chat() → 工具循环 _run_tool()    │
│       ▲                                    │                │
│       └──── 端点注册表 + 降级链 + 429 冷却 ◄┘                │
└───────────────────────────┬─────────────────────────────────┘
                            ▼
┌─────────────────────────────────────────────────────────────┐
│  发送出口层                                                  │
│  _clean_parts → 拆条/合并 → _strip_think_tags →              │
│  _faces_to_emoji → 【表情:名字】→ bot.send(event, message)    │
└───────────────────────────┬─────────────────────────────────┘
                            ▼
┌─────────────────────────────────────────────────────────────┐
│  旁路：/status · /dashboard · /archive-now（同进程 FastAPI）  │
│  持久化：GitHub 私有仓库（状态/绑定/群规/表情索引）           │
└─────────────────────────────────────────────────────────────┘
```

---

## 2. 双号隔离：为什么用 ContextVar 而不是全局变量

NoneBot 单进程挂两个 QQ 号，每条事件带 `event.self_id`。最容易踩的坑是**用全局变量记"当前号"**：A 号的任务 `await` 模型请求时，B 号任务进来把全局改成了 B，A 恢复后就读错配置了。

`plugins/ai.py` 的解法：

```python
_CURRENT_BOT: ContextVar[str] = ContextVar("ai_current_bot", default=_GL_BOT_ID)

def _this_bot() -> str: ...
def _bot_state() -> dict | None:      # 主号返回 None（用全局），第二号返回独立 dict
def _bot_val(name, global_val): ...   # 全链路统一按号取值
```

每个 asyncio task 有独立的 ContextVar 副本，`await` 前后互不干扰。第二号的独立配置档 `_DS_STATE` 覆盖 `model / fallback / base / key / thinking / endpoints / 429 冷却`，运行时切换模型也不会影响主号。

**踩坑**：`_apply_model_config()` 里给主号改全局时，必须排除第二号的保留模型名，否则会把独立档的端点覆盖掉；同名模型撞不同中转时，用 `model@provider` 别名注册端点，发请求前由 `_wire_model()` 换回真实模型名。

---

## 3. 多模型降级链

核心是**按模型名记住各自的 `(base, key)`**，而不是全局只存一套端点：

```python
_MODEL_ENDPOINTS: dict[str, tuple[str, str]] = {}   # model -> (base, key)
```

为什么必要：切到第三方中转后，全局 base/key 变成中转的；429 回退到 GLM 时如果共用全局端点，会打去中转站报 `model_not_found`，等于"降级"是假的。按模型路由后，GLM 天然回智谱官方。

降级策略（`_chat()`）：

1. 首选模型失败重试 2 次；
2. 429 时按模型写冷却（`-until` 时间戳），期间跳过；
3. 备选模型非 200 **不中断**，记日志后继续往下一个降级（以前一遇到非 200 就 raise，导致后面整条链失效）；
4. `thinking` 参数按模型能力下发 `_apply_thinking()`：老模型收这个字段会被静默忽略，看起来像"降级后突然变笨"。

**思考参数的两套语法**：GLM 4.5+ 认档位 `{"type": "low"/"high"}`；DeepSeek 中转只认开关 `{"type": "enabled"/"disabled"}`。部分"始终思考"的模型收到 `disabled` 会 400，此时去掉 `thinking` 字段重试一次。

**思考正文不回传**：有些中转只给 `usage.completion_tokens_details.reasoning_tokens`、不回 `reasoning_content`。轨迹里记 `think_tokens`，面板据此显示"模型思考了 N tokens，该服务端未回传正文"，以区分真思考和没思考。

---

## 4. 工具调用与发送链路

模型在 `send_message` 的 `text` 里产出要发的话，链路经过几层清洗：

| 层 | 函数 | 做的事 |
|---|---|---|
| 拆条 | `_clean_parts()` | 按换行 / `\|\|` / 短问句+空格拆分；带代码围栏整段发；合并过碎的口头禅和列表项 |
| 标签剥离 | `_strip_think_tags()` | 剥掉模型误吐进 `content` 的 `<thinking>…</thinking>`，空壳不会发成独立消息 |
| 表情转换 | `_faces_to_emoji()` | `[狗头]` → 🐶；认不出的方括号保留 |
| 人设关卡 | `_needs_persona_polish()` | 只改一眼像"客服/百科腔"的短回答，长回答和代码跳过 |
| 富媒体 | `emoji_sticker.markup_to_message()` | `【表情:名字】` → `MessageSegment.file_image(bytes)`，一条消息只能一张图，文字留到下一条 |

全部发送统一走 `bot.send(event, message)`（被动回复，带 `event.id` 当 `msg_id`），**不占主动消息配额**，也不依赖"允许主动在群聊发言"开关。条与条之间 `AI_TOOL_GAP_MIN~MAX` 随机停顿，像真人打字。

**踩坑**：`matcher.finish()` 靠抛 `FinishedException` 终止流程，绝不能放进 `try` 里被 `except` 吃掉，否则会回退再发一遍造成双发。单条发送失败只跳过该条。

---

## 5. 表情库设计

`plugins/emoji_sticker.py` 三级来源合并检索：

1. **内置情绪 GIF**（`BUILTIN`）：固定 12 个情绪 id；
2. **带描述的梗图**（`GALLERY`）：`whale/manifest.json` 提供 `name / aliases / emotion / tags / caption / story`，`_load_gallery()` 加载；
3. **群友收藏**（`_collected`）：回复图片 + `/收藏表情 名字`，图片 base64 与索引写 GitHub 数据仓库，本地留缓存。

`_match_score()` 四级打分：精确 100 > 名字子串 70 > 别名/标签子串 60 > 台词/描述关键词 20。中文情绪映射（开心/愤怒/难过/催更/抱抱…）走 `_EMOTION_CN`。短词条（1 字）禁止反向子串匹配，避免"笑"让"笑话"误命中。

给 AI 的提示词不硬塞全部名字，而是 `prompt_memes()` 按情绪分组 + 场景关键词引导，图多了也不爆 token。

---

## 6. 状态持久化与面板

- **持久化**：`_gh_read()` / `_gh_write()` 读写 GitHub 私有仓库的 JSON（对话状态、绑定、群规、表情索引）。容器重启会丢本地文件，所以状态不落本地。写云失败时留本地并告警，不阻断功能。
- **面板**：`/status` 与 `/dashboard` 直接注册在 NoneBot 的 FastAPI 应用上，零额外进程，能读到进程内存里的实时状态；落盘带 `last_saved_at` 心跳，容器休眠时外部查看器可判断数据新鲜度。
- **鉴权**：`/dashboard` 默认展示但管理操作（`AI_ADMIN_TOKEN` 或两步问题验证）才放行；密钥只以打码形式进页面源码。

---

## 7. 上线前检查清单

1. `.env` 里所有 `change-me-*` 口令已改，密钥齐全且不进版本库；
2. `QQ_BOTS` 的 intent 与开放平台开通项严格一致；
3. `GL_BOT_ID` / `DS_BOT_ID` 与 `QQ_BOTS` 的 AppID 对应；
4. 如启用持久化，`GH_DATA_REPO` 与 `GH_DATA_TOKEN` 可用（PAT 只给单仓库 Contents 权限）；
5. 如启用群管自动处罚，先保持 `MOD_DRY_RUN=true` 观察几天；
6. `/health` 与 `/status?detail=1` 返回正常，日志无 `InvalidSession` / `refresh` 报错。

---

## 8. 常见故障速查

| 现象 | 常见原因 |
|---|---|
| WebSocket 无限重连 / `InvalidSession` | `QQ_BOTS` 写了平台未开通的 intent |
| 降级后"突然变笨" | 老模型不认 `thinking` 字段，或降级端点共用全局 key |
| 群里出现 `<thinking>` 字样 | 中转把思考标签吐进 `content`，需在发送出口剥离 |
| 面板显示"思考了 N tokens 但无正文" | 中转只回 `reasoning_tokens`、不回 `reasoning_content`，属服务端行为 |
| 消息重复发两遍 | 在 `try` 里调用了 `matcher.finish()`，异常被吞后回退重发 |
| 容器重启后绑定/记忆丢失 | 未配置 `GH_DATA_TOKEN` / `GH_DATA_REPO` |
| 表情不显示 | 未放入 `emoji_assets/` 素材，或 `manifest.json` 字段缺失 |
