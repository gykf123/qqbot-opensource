# 表情素材目录（需自行准备）

出于第三方版权考虑，本仓库不随附图片素材。缺失时 `emoji_sticker.py` 会给出 warning 并自动跳过，不影响机器人启动。

## 目录约定

| 目录 | 内容 | 文件名约定 |
|---|---|---|
| `bigfish/` | 12 张情绪 GIF | `moyu.gif`、`aojiao.gif`、`wuyu.gif`、`kaixin.gif`、`shengqi.gif`、`chigua.gif`、`jiayou.gif`、`kunle.gif`、`zhenjing.gif`、`deyi.gif`、`daku.gif`、`xianqi.gif` |
| `whale/` | 带描述的梗图 | `manifest.json` + 其中 `file` 字段指向的 PNG |
| `collected/` | 群友收藏缓存 | 运行时生成 `*.img`，已 gitignore |

## `manifest.json` 条目格式

```json
[
  {
    "id": "w001",
    "no": "001",
    "name": "便宜货",
    "aliases": ["真当我是便宜货啊", "气鼓鼓"],
    "emotion": "shy",
    "tags": ["傲娇", "便宜货"],
    "caption": "原始台词/标题",
    "story": "梗科普描述（也可被关键词检索命中）",
    "source": "https://example.com/meme/001",
    "file": "001.png"
  }
]
```

`emotion` 建议使用标准键：`happy / sad / angry / confused / tired / smug / funny / refuse / shy / comfort / daily / other`。

## 版权提醒

社区二创表情常见 CC BY-NC / CC BY-NC-SA（署名 + 非商用）限制，使用前请确认原作者许可并保留署名；商用需另行授权。
