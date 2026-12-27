#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""梗百科 · 本地梗库查询工具

所有查询都基于技能内置的 data/*.json，不联网、不依赖第三方库。

常用示例：
  python lookup.py yyds
  python lookup.py 显眼包 滚木
  python lookup.py --category 谐音与空耳
  python lookup.py --tag 职场 --limit 10
  python lookup.py --list --category 2026新梗
  python lookup.py --categories
  python lookup.py --random 5
  python lookup.py yyds --json
"""

from __future__ import annotations

import argparse
import difflib
import json
import random
import re
import sys
import unicodedata
from pathlib import Path

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"

# 用户经常把整句问题传进来，这些词单独搜会产生大量噪音
STOPWORDS = {
    "什么意思", "是什么意思", "什么含义", "意思", "含义", "解释", "出处", "来源",
    "网络用语", "网络梗", "这个梗", "梗", "请问", "告诉我", "查一下", "查查",
    "一下", "这个", "那个", "什么", "怎么", "为什么", "帮我", "我想知道",
    "什么意思啊", "是啥", "啥意思", "由来", "科普", "介绍一下", "什么意思呀",
}

SEP = "─" * 52


def norm(text) -> str:
    """大小写折叠 + 全半角统一，便于匹配中英混写与缩写。"""
    return unicodedata.normalize("NFKC", str(text)).lower().strip()


def load_memes():
    items = []
    for path in sorted(DATA_DIR.glob("*.json")):
        with path.open(encoding="utf-8") as fp:
            data = json.load(fp)
        for meme in data:
            meme["_file"] = path.name
            items.append(meme)
    return items


def build_index(memes):
    by_id = {}
    by_surface = {}
    for meme in memes:
        by_id[norm(meme.get("id"))] = meme["name"]
        for surface in [meme["name"], *meme.get("aliases", [])]:
            by_surface[norm(surface)] = meme["name"]
    return by_id, by_surface


def resolve(label, by_id, by_surface):
    key = norm(label)
    return by_id.get(key) or by_surface.get(key) or label


def score(meme, query) -> int:
    """单条梗与单个查询词的相关度，0 表示不相关。"""
    q = norm(query)
    if len(q) < 2 or q in STOPWORDS:
        return 0

    name = norm(meme["name"])
    aliases = [norm(a) for a in meme.get("aliases", [])]
    surfaces = [name, *aliases]

    # 精确命中（含别名）
    if q in surfaces:
        return 100
    # 名称/别名包含查询词
    if q in name:
        return 85
    if any(q in a for a in aliases):
        return 80
    # 长查询里含完整梗名，例如「YYDS是什么意思」「滚木是什么梗」
    # 两字中文名必须在句首才认，避免把 "DS" 之类的短别名当成 "yyds" 的子串
    for a in surfaces:
        if len(a) >= 2 and a in q and len(q) - len(a) >= 2:
            if len(a) >= 3 or (q.startswith(a) and not re.fullmatch(r"[a-z0-9]+", a)):
                return 90
    # 标签
    if any(q in norm(t) for t in meme.get("tags", [])):
        return 55
    # 正文命中
    body = " ".join(str(meme.get(k, "")) for k in ("meaning", "origin", "example", "caution"))
    if q in norm(body):
        return 30
    # 兜底模糊匹配，救打错字；限定长度相近的候选，避免两字母缩写乱入
    candidates = [s for s in surfaces if len(s) >= 2 and abs(len(s) - len(q)) <= 1]
    best = max((difflib.SequenceMatcher(None, q, s).ratio() for s in candidates), default=0.0)
    if len(q) >= 2 and best >= 0.6:
        return int(best * 30)
    return 0


def apply_filters(memes, args):
    result = memes
    if args.category:
        c = norm(args.category)
        result = [m for m in result if c in norm(m.get("category", "")) or norm(m.get("category", "")) in c]
    if args.tag:
        t = norm(args.tag)
        result = [m for m in result if any(t in norm(x) or norm(x) in t for x in m.get("tags", []))]
    if args.era:
        e = norm(args.era)
        result = [m for m in result if e in norm(m.get("era", ""))]
    return result


def search(memes, queries, exact=False):
    if not queries:
        return []
    hits = {}
    for q in queries:
        for meme in memes:
            s = score(meme, q)
            if s == 0 or (exact and s < 100):
                continue
            key = meme["id"]
            hits[key] = hits.get(key, 0) + s
    ranked = [(hits[m["id"]], m) for m in memes if m["id"] in hits]
    ranked.sort(key=lambda pair: (-pair[0], pair[1]["name"]))
    # 有强命中时，压掉模糊匹配与正文命中带来的噪音
    if any(total >= 80 for total, _ in ranked):
        ranked = [(total, m) for total, m in ranked if total >= 50]
    return ranked


def render(meme, by_id, by_surface) -> str:
    lines = [
        "【{}】  {} · {}".format(
            meme["name"], meme.get("category", "未分类"), meme.get("era", "年代不详")
        )
    ]
    lines.append("含义：" + str(meme.get("meaning", "")))
    if meme.get("origin"):
        lines.append("出处：" + meme["origin"])
    if meme.get("example"):
        lines.append("例句：" + meme["example"])
    if meme.get("aliases"):
        lines.append("别名：" + "、".join(meme["aliases"]))
    if meme.get("tags"):
        lines.append("标签：" + "、".join(meme["tags"]))
    if meme.get("related"):
        lines.append("相关：" + "、".join(resolve(r, by_id, by_surface) for r in meme["related"]))
    if meme.get("caution"):
        lines.append("注意：" + meme["caution"])
    return "\n".join(lines)


def as_json(memes):
    return json.dumps(
        [{k: v for k, v in m.items() if not k.startswith("_")} for m in memes],
        ensure_ascii=False,
        indent=2,
    )


def print_stats(memes):
    cats = {}
    for m in memes:
        cats[m.get("category", "未分类")] = cats.get(m.get("category", "未分类"), 0) + 1
    files = len(list(DATA_DIR.glob("*.json")))
    print("梗百科 · 本地梗库")
    print("  条目：{} 条 / 分类：{} 类 / 数据文件：{} 个".format(len(memes), len(cats), files))
    for cat, count in sorted(cats.items(), key=lambda kv: (-kv[1], kv[0])):
        print("    {:12s} {:>3d} 条".format(cat, count))
    print("  数据目录：" + str(DATA_DIR))


def print_help(parser, memes):
    parser.print_help()
    print()
    print_stats(memes)


def no_hit_message(queries, memes, args):
    print("梗百科 · 未收录「{}」".format(" ".join(queries)))
    print()
    print("本地梗库没有找到可靠匹配。处理原则：")
    print("  1) 明确告知用户该梗暂未收录，不要凭字面猜测、更不要编造出处或年份。")
    print("  2) 可以联网检索核实，或请用户补充上下文（平台、年代、原句）。")
    print("  3) 核实后按 references/guide.md 的字段规范，用 scripts/add_meme.py 收录进本地库。")
    # 给一点可能的近似词，帮 AI 判断是不是记错了名字
    if queries:
        cand = []
        for q in queries:
            for m in memes:
                s = score(m, q)
                if s > 0:
                    cand.append((s, m["name"]))
        cand.sort(reverse=True)
        near = []
        for _, name in cand:
            if name not in near:
                near.append(name)
        if near:
            print("  4) 库中相近条目（仅供核对，不是答案）：" + "、".join(near[:8]))


def main():
    parser = argparse.ArgumentParser(
        description="梗百科 · 查网络梗的含义、出处、用法与易错点",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="数据全部来自技能内置 data/*.json，无需联网。",
    )
    parser.add_argument("query", nargs="*", help="要查的梗名、别名或关键词，可传多个")
    parser.add_argument("-c", "--category", help="按分类筛选（支持简称，如「谐音」「2026」）")
    parser.add_argument("-t", "--tag", help="按标签筛选，如 职场、谐音、年度热词")
    parser.add_argument("--era", help="按年代筛选，如 2025、2013、古早")
    parser.add_argument("-n", "--limit", type=int, default=5, help="最多显示几条，默认 5")
    parser.add_argument("--all", action="store_true", help="显示全部命中结果（忽略 --limit）")
    parser.add_argument("--exact", action="store_true", help="只返回名称/别名精确命中")
    parser.add_argument("--json", action="store_true", help="输出 JSON，便于程序处理")
    parser.add_argument("--list", action="store_true", help="列出条目清单（名称/分类/年代/摘要）")
    parser.add_argument("--categories", action="store_true", help="列出所有分类及条目数")
    parser.add_argument("--stats", action="store_true", help="显示梗库统计")
    parser.add_argument("-r", "--random", nargs="?", const=3, type=int, default=0, metavar="N",
                        help="随机抽 N 条，默认 3")
    args = parser.parse_args()

    memes = load_memes()
    if not memes:
        print("梗库为空或数据损坏：" + str(DATA_DIR))
        return 1

    by_id, by_surface = build_index(memes)
    pool = apply_filters(memes, args)

    if args.categories:
        cats = {}
        for m in memes:
            cats[m.get("category", "未分类")] = cats.get(m.get("category", "未分类"), 0) + 1
        for cat, count in sorted(cats.items(), key=lambda kv: (-kv[1], kv[0])):
            print("{}\t{} 条".format(cat, count))
        return 0

    if args.stats:
        print_stats(memes)
        return 0

    if args.random:
        picks = random.sample(pool, min(args.random, len(pool)))
        if args.json:
            print(as_json(picks))
        else:
            print("梗百科 · 随机 {} 条".format(len(picks)))
            for m in picks:
                print(SEP)
                print(render(m, by_id, by_surface))
        return 0

    if args.list:
        if args.json:
            print(as_json(pool))
        else:
            print("梗百科 · 共 {} 条".format(len(pool)))
            for i, m in enumerate(pool, 1):
                summary = m.get("meaning", "").split("。")[0][:42]
                print("{:>3d}. {} | {} | {} | {}".format(
                    i, m["name"], m.get("category", ""), m.get("era", ""), summary))
        return 0

    if not args.query and not args.category and not args.tag and not args.era:
        print_help(parser, memes)
        return 0

    # 只有筛选条件、没有关键词时，把筛选结果当清单输出
    if not args.query:
        if args.json:
            print(as_json(pool))
        else:
            print("梗百科 · 筛选命中 {} 条".format(len(pool)))
            for i, m in enumerate(pool[: (len(pool) if args.all else args.limit)], 1):
                print("{:>3d}. {} | {} | {}".format(
                    i, m["name"], m.get("category", ""), m.get("era", "")))
            if not args.all and len(pool) > args.limit:
                print("（仅显示前 {} 条，加 --all 查看全部）".format(args.limit))
        return 0

    ranked = search(pool, args.query, exact=args.exact)
    if not ranked:
        no_hit_message(args.query, memes, args)
        return 0

    chosen = [(s, m) for s, m in ranked][: (len(ranked) if args.all else args.limit)]
    if args.json:
        print(as_json([m for _, m in chosen]))
    else:
        print("梗百科 · 命中 {} 条（查询：{}）".format(len(ranked), " ".join(args.query)))
        for total, meme in chosen:
            print(SEP)
            if total < 50:
                print("（近似匹配，非精确命中，请核对名称）")
            print(render(meme, by_id, by_surface))
        if not args.all and len(ranked) > args.limit:
            print(SEP)
            print("（仅显示前 {} 条，加 --all 或 -n 数量 查看全部）".format(args.limit))
    return 0


if __name__ == "__main__":
    sys.exit(main())
