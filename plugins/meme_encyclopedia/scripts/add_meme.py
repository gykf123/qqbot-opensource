#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""梗百科 · 收录 / 更新一条新梗

先联网核实含义与出处，再用本脚本写入本地梗库；写入后可立即用 lookup.py 查到。

示例：
  python add_meme.py --list-categories
  python add_meme.py --name "新梗名" --category "2026新梗" --era 2026 \
      --meaning "它的含义" --origin "出处" --example "例句" \
      --aliases "别名1,别名2" --tags "谐音,抽象" --related "yyds,滚木"
  python add_meme.py --name "新梗名" --meaning "更准确的解释" --update
"""

from __future__ import annotations

import argparse
import hashlib
import json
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
LOOKUP = ROOT / "scripts" / "lookup.py"


def norm(text) -> str:
    return unicodedata.normalize("NFKC", str(text)).lower().strip()


def split_list(text):
    if not text:
        return []
    return [x.strip() for x in re.split(r"[,，、;；]", text) if x.strip()]


def load_all():
    """返回 (全部条目, 分类->文件名映射, 文件名->条目列表)。"""
    memes, cat_map, files = [], {}, {}
    for path in sorted(DATA_DIR.glob("*.json")):
        with path.open(encoding="utf-8") as fp:
            data = json.load(fp)
        files[path.name] = data
        for meme in data:
            meme["_file"] = path.name
            memes.append(meme)
            cat_map.setdefault(norm(meme.get("category", "")), path.name)
    return memes, cat_map, files


def clean(meme):
    return {k: v for k, v in meme.items() if not k.startswith("_")}


def save(path_name, data):
    path = DATA_DIR / path_name
    with path.open("w", encoding="utf-8") as fp:
        json.dump([clean(m) for m in data], fp, ensure_ascii=False, indent=2)
        fp.write("\n")
    return path


def surfaces(meme):
    return {norm(x) for x in [meme.get("name", ""), *meme.get("aliases", [])]}


def main():
    parser = argparse.ArgumentParser(
        description="梗百科 · 把新梗写入本地库（写入前请先核实含义与出处）"
    )
    parser.add_argument("--name", help="梗的主名称（必填，除非用 --list-categories）")
    parser.add_argument("--meaning", help="含义解释（必填，除非 --update）")
    parser.add_argument("--aliases", help="别名，逗号或顿号分隔")
    parser.add_argument("--category", default="自定义梗", help="分类名，默认「自定义梗」")
    parser.add_argument("--era", default="不详", help="流行年代，如 2026 / 2021 / 古早")
    parser.add_argument("--origin", default="", help="出处与来源")
    parser.add_argument("--example", default="", help="例句")
    parser.add_argument("--related", help="相关梗，逗号分隔（可填梗名或 id）")
    parser.add_argument("--tags", help="标签，逗号分隔")
    parser.add_argument("--caution", default="", help="易错点 / 使用边界提示")
    parser.add_argument("--id", dest="meme_id", help="自定义英文 id，省略则自动生成")
    parser.add_argument("--file", help="指定写入的数据文件名，如 custom.json")
    parser.add_argument("--update", action="store_true", help="同名梗已存在时更新它，而不是拒绝写入")
    parser.add_argument("--list-categories", action="store_true", help="列出现有分类及对应文件")
    args = parser.parse_args()

    memes, cat_map, files = load_all()

    if args.list_categories:
        seen = {}
        for m in memes:
            seen.setdefault(m.get("category", "未分类"), m["_file"])
        for cat, file_name in sorted(seen.items()):
            print("{}\t{}".format(cat, file_name))
        return 0

    if not args.name:
        parser.error("缺少 --name；或用 --list-categories 查看现有分类")

    # 去重检查：主名称、别名、id 任一撞上就算已存在
    new_surfaces = {norm(args.name), *[norm(x) for x in split_list(args.aliases)]}
    existing = next((m for m in memes if surfaces(m) & new_surfaces), None)
    if args.meme_id:
        existing = existing or next((m for m in memes if norm(m.get("id")) == norm(args.meme_id)), None)

    if existing and not args.update:
        print("已存在：{}（{} / {}）".format(existing["name"], existing["_file"], existing.get("id")))
        print("如需修订，加 --update；或用 lookup.py 查现有解释。")
        return 2

    if existing:
        target_file = existing["_file"]
        data = files[target_file]
        meme = next(m for m in data if m.get("id") == existing.get("id"))
        updates = {
            "meaning": args.meaning, "aliases": split_list(args.aliases),
            "category": args.category if args.category != "自定义梗" else meme.get("category"),
            "era": args.era if args.era != "不详" else meme.get("era"),
            "origin": args.origin, "example": args.example,
            "related": split_list(args.related), "tags": split_list(args.tags),
            "caution": args.caution,
        }
        for key, value in updates.items():
            if value:  # 空值表示「这次不改这个字段」
                meme[key] = value
        action = "已更新"
    else:
        mid = args.meme_id or "meme-" + hashlib.md5(args.name.encode("utf-8")).hexdigest()[:8]
        mid = re.sub(r"[^a-z0-9-]", "-", mid.lower()).strip("-")
        meme = {
            "id": mid,
            "name": args.name,
            "aliases": split_list(args.aliases),
            "category": args.category,
            "era": args.era,
            "meaning": args.meaning or "（待补充含义）",
            "origin": args.origin,
            "example": args.example,
            "related": split_list(args.related),
            "tags": split_list(args.tags),
        }
        if args.caution:
            meme["caution"] = args.caution

        if args.file:
            target_file = args.file
        else:
            target_file = cat_map.get(norm(args.category))
            if not target_file:
                # 给新分类单独开一个文件，避免混类
                used = {p.name for p in DATA_DIR.glob("custom*.json")}
                n = 1
                while "custom{}.json".format(n) in used:
                    n += 1
                target_file = "custom{}.json".format(n)
        data = files.get(target_file, [])
        data.append(meme)
        action = "已收录"

    path = save(target_file, data)
    print("{}：{}（id={}，分类={}）".format(action, meme["name"], meme["id"], meme["category"]))
    print("写入：{}".format(path))
    if not args.meaning:
        print("提醒：这次没填 --meaning，含义留了占位文本，核实后请用 --update 补上。")
    print("验证：python \"{}\" {}".format(LOOKUP, meme["name"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
