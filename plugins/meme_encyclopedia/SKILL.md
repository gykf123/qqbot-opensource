---
name: meme-encyclopedia
display_name: 梗百科
description: 梗百科（Meme Encyclopedia）。内置 264 条中文网络梗、流行语与黑话，提供离线查梗工具，覆盖含义、出处、年代、例句、别名与易错提示。当用户询问「XX 是什么梗 / 什么意思 / 什么出处 / 怎么用」，出现 yyds、xswl、awsl、emo、显眼包、i人e人、班味儿、丝瓜汤、滚木、抽象、City不City、养龙虾 等看不懂的网络词，需要解释、翻译、考据、玩梗接梗、按分类整理流行语，或在写文案与回复前确认某梗的感情色彩和使用边界时，应使用本技能。This skill should be used when a user asks about the meaning, origin, era, or usage of Chinese internet slang, memes, abbreviations, buzzwords, or catchphrases, or when an unfamiliar online term must be looked up before answering.
agent_created: true
---

# 梗百科

## 概览

把「这个梗到底啥意思」变成一个可离线检索的确定性问题。技能自带 264 条结构化词条，分布在 14 个分类的 JSON 数据文件里；查梗一律走脚本，避免凭记忆编造出处、年代和用法。

## 何时使用

- 用户问某个网络词、缩写、弹幕用语、饭圈黑话的含义、出处、流行年代或例句。
- 用户贴出一段看不懂的网络表达，要求翻译、解释、接梗或判断语气。
- 需要对比近义梗（躺平 vs 摆烂、内耗 vs 外耗、破防 vs 绷不住）。
- 写文案、回复、标题前，需要确认某个梗的褒贬色彩与使用边界。
- 需要按分类或年代批量整理流行语、随机抽梗做内容素材。

普通词语释义、成语出处、专业术语不必走本技能。用户明确要查「今天刚出现的新梗」时，仍需联网检索，但核实后的结果应回写进本地库。

## 快速开始

以技能目录为 `<skill-dir>`（用户级安装路径：`~/.workbuddy/skills/meme-encyclopedia`，Windows 下为 `C:/Users/13119/.workbuddy/skills/meme-encyclopedia`）。脚本自行定位 `data/`，无需切换工作目录，仅依赖 Python 标准库。

```bash
python "<skill-dir>/scripts/lookup.py" yyds                  # 查单个梗
python "<skill-dir>/scripts/lookup.py" 显眼包 滚木            # 一次查多个
python "<skill-dir>/scripts/lookup.py" "YYDS是什么意思"        # 疑问整句也能识别
python "<skill-dir>/scripts/lookup.py" --category 2026        # 按分类浏览
python "<skill-dir>/scripts/lookup.py" --tag 职场 -n 10       # 按标签筛选
python "<skill-dir>/scripts/lookup.py" --list --category 年度流行语
python "<skill-dir>/scripts/lookup.py" --categories          # 分类与条数
python "<skill-dir>/scripts/lookup.py" --random 5            # 随机抽 5 条
python "<skill-dir>/scripts/lookup.py" 滚木 --json           # 结构化输出
```

| 参数 | 作用 |
| --- | --- |
| `query`（位置参数） | 一个或多个梗名／别名／关键词，空格分隔 |
| `--exact` | 只返回名称或别名的精确命中 |
| `--category / -c` | 分类筛选，支持简称（如「谐音」「2026」） |
| `--tag / -t` | 标签筛选（如 职场、谐音、官方年度榜） |
| `--era` | 年代筛选（如 2025、2013、古早） |
| `--limit / -n` | 最多显示条数，默认 5 |
| `--all` | 显示全部命中，忽略条数限制 |
| `--json` | 输出 JSON，便于程序化处理 |
| `--list` | 列出条目清单（名称／分类／年代／摘要） |
| `--categories` / `--stats` | 分类清单 / 梗库统计 |
| `--random / -r N` | 随机抽取 N 条，默认 3 |

输出中的「近似匹配」标记表示只靠模糊匹配命中，须先与用户核对梗名，不要当成确定答案。

## 查梗工作流

1. **判定意图**：确认用户是在问网络用语的含义、出处或用法，而非普通词汇。
2. **抽取关键词**：从原话里取出梗名本身；整句提问也可直接传入，脚本会过滤「什么意思」「出处」等疑问词。一次问多个梗就传多个词。
3. **调用查询脚本**：优先用默认的人类可读输出；需要程序化处理时加 `--json`。命中多条时按分数从高到低取用，必要时加 `--all`。
4. **组织回答**：用自然语言复述「含义 → 出处／年代 → 用法与例句 → 易错点」，不要把脚本输出整段原样粘贴。用户只问「啥意思」时先给两三句解释，需要考据再展开出处。
5. **处理未收录**：按下方规则执行，不要跳过查询步骤直接凭印象作答。

## 回答规范（硬性要求）

- 只依据词条字段作答；不为凑内容补造出处、年份、当事人姓名或「据说」。
- 词条含 `caution` 时，必须把易错点或使用边界传达给用户，尤其是「滚木」「私生饭」「玉玉了」「996」「俯卧撑」「外耗」等条目。
- 多义梗先给主流义，再提示另一种用法：拔草、绝绝子、抽象、早 C 晚 A、外耗、就这。
- 出处存在多个版本时用「网传」「说法之一」「改编自游戏台词」等措辞，不要断言具体节目、人物或发起人。
- 不把网络用语当作临床心理判断、科学人格判断或投资建议。
- 圈层黑话（抽象语、对线话术、涉及真人的戏谑梗）只解释语义，不在正式文本、对外沟通或面向不熟对象时主动使用，也不复述针对具体人物的调侃内容。
- 涉及地域口音的梗保持善意描述，避免刻板化任何地域与人群。

## 未收录时怎么办

脚本会明确输出「未收录」及处理原则。据此执行：

1. 直接说明本地梗库暂无该词条，不要按字面猜义，更不要编造出处或年份。
2. 需要答案时联网核实，优先采信官方年度流行语榜单、权威媒体报道、多来源一致的社区百科；或请用户补充平台、年代、原句。
3. 核实后用 `scripts/add_meme.py` 收录，字段规范与来源分级见 `references/guide.md`。
4. 收录后重新查询验证一次。

## 扩展与维护

```bash
python "<skill-dir>/scripts/add_meme.py" --list-categories
python "<skill-dir>/scripts/add_meme.py" --name "新梗名" --category "2026新梗" \
  --era 2026 --meaning "核实过的含义" --origin "核实过的出处" \
  --example "例句" --aliases "别名A,别名B" --tags "谐音,抽象" --related "yyds,滚木"
python "<skill-dir>/scripts/add_meme.py" --name "新梗名" --meaning "修订后的解释" --update
```

同名或同别名会自动去重；新分类自动新建数据文件；`--update` 只覆盖本次提供的字段。收录前必须核实含义与出处，来源存疑时写进 `caution`。

## 资源

- `data/*.json` — 14 个分类文件、264 条词条，UTF-8，字段一致。
- `scripts/lookup.py` — 离线查询：精确／别名／模糊／分类／标签／年代／清单／随机／JSON。
- `scripts/add_meme.py` — 收录与更新，自动去重、自动选择数据文件。
- `references/guide.md` — 分类体系、字段规范、回答模板、常见易错出处清单、来源可靠性分级、风险边界与维护流程；处理考据类或多梗批量任务时先读它。
