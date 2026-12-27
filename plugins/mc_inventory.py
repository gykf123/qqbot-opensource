"""MC 背包/皮肤查询：复用社区账号绑定 token，查 Supabase mc-api，本地合成背包格子图。

设计（用户拍板）：
- 贴图等静态资源全部在沙箱预判好塞进 mc_assets/，bot 只做本地合成，一张网都不联。
- 凭证复用 sign.py 的 qq_bindings.json（token + 自动续签），用户无需任何新操作。
- 发图走 QQ 富媒体：MessageSegment.file_image(本地 bytes) → adapter 自动分片上传，
  不需要公网 URL / 图床。
"""
from __future__ import annotations

import asyncio
import io
import json
import os
import re
from pathlib import Path

import httpx
from nonebot.adapters.qq import MessageSegment
from nonebot.log import logger

# ---------------------------------------------------------------- 配置
# 查询入口：MC 服直连优先（插件 v1.1.0 内嵌 HttpServer，走本地缓存快路径），
# 但免费服不保证常在线——直连短超时快速失败，回退 Supabase Edge Function（权威）。
_API_BASE = os.environ.get("MC_API_BASE", "https://your-project.supabase.co/functions/v1/mc-api")
_LOCAL_BASE = os.environ.get("MC_LOCAL_BASE", "http://127.0.0.1:10349/mc-api")
_LOCAL_TIMEOUT = 6.0     # MC 服不在线时连接拒绝/超时，别让群友干等
_API_KEY = os.environ.get("MC_API_KEY", "")
_HERE = Path(__file__).resolve().parent
_ASSETS = _HERE / "mc_assets"
_ITEMS = _ASSETS / "items"
_BLOCKS = _ASSETS / "blocks"   # 方块类贴图（石头/泥土/木板等，items/ 里没有）
_SKINS = _ASSETS / "skins"     # 皮肤贴图本地缓存（bot 联网取一次后缓存）
_FONT = _ASSETS / "font.ttf"

# 背包格子：9 列（和 MC 快捷栏一致），物品贴图 16x16 放大到 40px
_COLS = 9
_CELL = 52          # 格子边长（含边距）
_ICON = 40          # 贴图绘制尺寸

# 皮肤预览框（对齐基岩版背包：正反两个小人 + 护甲槽环绕）
_SKIN_W = 120
_SKIN_H = 208

# 有耐久的物品 id 关键字：格子底部画绿色耐久条（接口没给 damage，先画满）
_DURABLE_KEYS = (
    "sword", "pickaxe", "axe", "shovel", "hoe", "bow", "crossbow", "trident",
    "helmet", "chestplate", "leggings", "boots", "elytra", "shield", "shears",
    "flint_and_steel", "fishing_rod", "carrot_on_a_stick", "warped_fungus_on_a_stick",
)

# 护甲材质主色：皮肤小人身上叠一层表示「穿着盔甲」（没有 armor layer 贴图的近似）
_ARMOR_TINT = {
    "leather": (150, 96, 64), "chainmail": (78, 80, 88), "iron": (205, 208, 214),
    "golden": (240, 198, 58), "diamond": (70, 218, 205), "netherite": (62, 52, 66),
    "turtle": (86, 150, 92),
}


# ---------------------------------------------------------------- 物品中文名（高频）
# 只给常见的做映射，其余回退显示 id（去掉 minecraft: 前缀）
_ITEM_CN = {
    "air": "空气", "stone": "石头", "granite": "花岗岩", "diorite": "闪长岩",
    "andesite": "安山岩", "cobblestone": "圆石", "mossy_cobblestone": "苔石",
    "dirt": "泥土", "grass_block": "草方块", "podzol": "灰化土", "sand": "沙子",
    "gravel": "砂砾", "bedrock": "基岩", "oak_log": "橡木原木", "birch_log": "白桦原木",
    "spruce_log": "云杉原木", "oak_planks": "橡木木板", "coal_ore": "煤矿石",
    "iron_ore": "铁矿石", "gold_ore": "金矿石", "diamond_ore": "钻石矿石",
    "emerald_ore": "绿宝石矿石", "coal": "煤炭", "iron_ingot": "铁锭",
    "gold_ingot": "金锭", "diamond": "钻石", "emerald": "绿宝石",
    "stick": "木棍", "flint": "燧石", "apple": "苹果", "bread": "面包",
    "cooked_beef": "熟牛肉", "beef": "生牛肉", "cooked_chicken": "熟鸡肉",
    "golden_apple": "金苹果", "diamond_sword": "钻石剑", "diamond_pickaxe": "钻石镐",
    "diamond_axe": "钻石斧", "diamond_shovel": "钻石铲", "diamond_hoe": "钻石锄",
    "diamond_helmet": "钻石头盔", "diamond_chestplate": "钻石胸甲",
    "diamond_leggings": "钻石护腿", "diamond_boots": "钻石靴子",
    "iron_sword": "铁剑", "iron_pickaxe": "铁镐", "iron_helmet": "铁头盔",
    "iron_chestplate": "铁胸甲", "iron_leggings": "铁护腿", "iron_boots": "铁靴子",
    "bow": "弓", "arrow": "箭", "torch": "火把", "ladder": "梯子",
    "chest": "箱子", "crafting_table": "工作台", "furnace": "熔炉",
    "anvil": "铁砧", "enchanting_table": "附魔台", "bookshelf": "书架",
    "ender_pearl": "末影珍珠", "blaze_rod": "烈焰棒", "nether_star": "下界之星",
    "obsidian": "黑曜石", "glass": "玻璃", "water_bucket": "水桶",
    "lava_bucket": "岩浆桶", "bucket": "桶", "flint_and_steel": "打火石",
    "string": "线", "feather": "羽毛", "leather": "皮革", "paper": "纸",
    "book": "书", "emerald_block": "绿宝石块", "diamond_block": "钻石块",
    "iron_block": "铁块", "gold_block": "金块", "hay_block": "干草块",
    "wheat": "小麦", "carrot": "胡萝卜", "potato": "土豆",
    "oak_door": "橡木门", "sign": "告示牌", "bed": "床",
    "spawner": "刷怪笼", "tnt": "TNT", "redstone": "红石粉",
    "comparator": "比较器", "repeater": "中继器", "piston": "活塞",
    "dispenser": "发射器", "hopper": "漏斗", "rail": "铁轨",
    "saddle": "马鞍", "name_tag": "命名牌", "experience_bottle": "经验瓶",
}


def _norm_item_id(raw: str) -> str:
    """把物品 id 规范化成贴图文件名（去命名空间、去数字后缀）。"""
    s = str(raw or "").strip().lower()
    if ":" in s:
        s = s.split(":", 1)[1]
    return s


def _item_cn(raw: str) -> str:
    s = _norm_item_id(raw)
    return _ITEM_CN.get(s, s)


def _item_texture(iid: str):
    """找物品贴图：items/ 优先（工具/食物等），blocks/ 兜底（方块类）。

    minecraft-assets 把方块贴图放在 blocks/，物品贴图放在 items/，
    只下 items/ 时石头/泥土/木板这类方块全画成文字。资源都在本地沙箱，不联网。
    """
    for d in (_ITEMS, _BLOCKS):
        p = d / f"{iid}.png"
        if p.exists():
            return p
    return None


# ---------------------------------------------------------------- 查询（复用 sign token）
async def _get_token(event) -> tuple[str | None, str]:
    """复用 sign.py 的绑定 token（过期自动续签）。返回 (token, 用户名/错误)。"""
    try:
        from . import sign as sign_plugin
    except Exception as exc:  # noqa: BLE001
        return None, f"绑定模块不可用：{exc}"
    qq_id = sign_plugin._qq_id(event)
    data = await sign_plugin._gh_read_bindings()
    qq_id, bind = sign_plugin._find_binding(data, qq_id)  # 别名反查：跨 bot 同人共用绑定
    if not bind or not bind.get("token"):
        return None, "你还没绑定社区账号。先发 /绑定 按引导绑定，再用签到那个账号查背包～"
    bind, err = await sign_plugin._ensure_token(qq_id, bind)
    if err:
        return None, err
    return bind["token"], str(bind.get("username") or "?")


def _normalize_query(d: dict, source: str) -> dict:
    """把两种入口的返回归一成同一结构，供绘图/文字统一消费。

    直连 /inventory：无 success 字段、坐标扁平 x/y/z、带 source=local-cache、无 synced_at。
    Supabase /query：success=True、坐标在 position:{x,y,z}、有 synced_at/skin_signature。
    """
    out = dict(d)
    # 坐标：直连是扁平 x/y/z，Supabase 是 position {}
    if not out.get("position"):
        if out.get("x") is not None:
            out["position"] = {"x": out.get("x"), "y": out.get("y"), "z": out.get("z")}
        else:
            out["position"] = {}
    out.setdefault("inventory", [])
    out.setdefault("armor", [])
    out.setdefault("ender_chest", [])
    out.setdefault("skin", "")
    out.setdefault("gamemode", "")
    out.setdefault("synced_at", "")
    out["_source"] = source
    return out


async def query_inventory(event, mc_uuid: str = "") -> dict:
    """查背包：MC 服直连 /inventory 优先，失败回退 Supabase /query。

    返回 {'ok':bool, 'data':dict|None, 'err':str}。凭证沿用 sign.py 的社区 JWT。
    MC 服不常在线，直连给 6s 短超时快速失败；验票权威仍在 Supabase。
    """
    token, who = await _get_token(event)
    if not token:
        return {"ok": False, "err": who}
    body = {}
    if mc_uuid:
        body["mc_uuid"] = mc_uuid
    headers = {
        "apikey": _API_KEY,
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }

    # ---- 1) MC 服直连（本地缓存快路径）
    try:
        async with httpx.AsyncClient(timeout=_LOCAL_TIMEOUT) as c:
            r = await c.post(f"{_LOCAL_BASE}/inventory", headers=headers, json=body)
            if r.status_code == 200:
                d = r.json()
                # 直连成功标志：有 inventory 字段且没报 error
                if isinstance(d, dict) and "inventory" in d and not d.get("error"):
                    data = _normalize_query(d, "mc服直连")
                    data["_who"] = who
                    return {"ok": True, "data": data}
            else:
                logger.info(f"[mc_inv] 直连 HTTP {r.status_code}，回退 Supabase")
    except Exception as exc:  # noqa: BLE001
        logger.info(f"[mc_inv] 直连不可用（{exc}），回退 Supabase")

    # ---- 2) Supabase 回退
    try:
        async with httpx.AsyncClient(timeout=25) as c:
            r = await c.post(f"{_API_BASE}/query", headers=headers, json=body)
        d = r.json()
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[mc_inv] Supabase query 失败: {exc}")
        return {"ok": False, "err": f"查询失败：{exc}"}
    if not d.get("success"):
        err = str(d.get("error") or d.get("msg") or "查询失败")
        return {"ok": False, "err": err}
    data = _normalize_query(d, "Supabase")
    data["_who"] = who
    return {"ok": True, "data": data}


# ---------------------------------------------------------------- 图片合成
def _font(size: int):
    from PIL import ImageFont
    if _FONT.exists():
        try:
            return ImageFont.truetype(str(_FONT), size)
        except Exception:  # noqa: BLE001
            pass
    # 兜底：系统字体（本地开发用；线上靠仓库里的 font.ttf）
    for p in ("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
              "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"):
        if os.path.exists(p):
            return ImageFont.truetype(p, size)
    return ImageFont.load_default()


# ---------------------------------------------------------------- 3D 皮肤渲染
# 真正的体素渲染：每个部位当 3D box，六个面按 MC 官方 UV 贴图，正交投影 +
# 深度排序 + overlay 外层叠加 + 面光照。参考 minecraft-skin-format / skinview3d。
# UV 顺序统一为 (top, bottom, right, front, left, back)，元素 (x,y,w,h)。

def _skin_uv_base(part: str, slim: bool = False):
    a = 3 if slim else 4
    U = {
        "head":  [(8,0,8,8),(16,0,8,8),(0,8,8,8),(8,8,8,8),(16,8,8,8),(24,8,8,8)],
        "body":  [(20,16,8,4),(16,16,8,4),(16,20,4,12),(20,20,8,12),(28,20,4,12),(32,20,8,12)],
        "rarm":  [(44,16,a,4),(40,16,a,4),(40,20,a,12),(44,20,a,12),(44+a,20,a,12),(48+a,20,a,12)],
        "larm":  [(36,16,a,4),(32,16,a,4),(32,20,a,12),(36,20,a,12),(36+a,20,a,12),(40+a,20,a,12)],
        "rleg":  [(4,16,4,4),(0,16,4,4),(0,20,4,12),(4,20,4,12),(8,20,4,12),(12,20,4,12)],
        "lleg":  [(20,16,4,4),(16,16,4,4),(16,20,4,12),(20,20,4,12),(24,20,4,12),(28,20,4,12)],
    }
    return U[part]


def _skin_uv_outer(part: str, slim: bool = False):
    a = 3 if slim else 4
    U = {
        "head":  [(40,0,8,8),(48,0,8,8),(32,8,8,8),(40,8,8,8),(48,8,8,8),(56,8,8,8)],
        "body":  [(20,32,8,4),(16,32,8,4),(16,36,4,12),(20,36,8,12),(28,36,4,12),(32,36,8,12)],
        "rarm":  [(44,32,a,4),(40,32,a,4),(40,36,a,12),(44,36,a,12),(44+a,36,a,12),(48+a,36,a,12)],
        "larm":  [(52,32,a,4),(48,32,a,4),(48,36,a,12),(52,36,a,12),(52+a,36,a,12),(56+a,36,a,12)],
        "rleg":  [(4,32,4,4),(0,32,4,4),(0,36,4,12),(4,36,4,12),(8,36,4,12),(12,36,4,12)],
        "lleg":  [(4,48,4,4),(0,48,4,4),(0,52,4,12),(4,52,4,12),(8,52,4,12),(12,52,4,12)],
    }
    return U[part]


def _parts_layout(slim: bool = False) -> dict:
    """各部位 (w,h,d, cx, cy_bottom, cz)。+x 观察者右，+z 朝观察者（正面）。"""
    a = 3 if slim else 4
    return {
        "head":  (8, 8, 8, 0, 24, 0),
        "body":  (8, 12, 4, 0, 12, 0),
        "rarm":  (a, 12, 4, -(4 + a / 2), 12, 0),  # 角色右臂 = 观察者左
        "larm":  (a, 12, 4, +(4 + a / 2), 12, 0),
        "rleg":  (4, 12, 4, -2, 0, 0),
        "lleg":  (4, 12, 4, +2, 0, 0),
    }


def _face_verts(w, h, d):
    """六个面的 4 个角点(左上,右上,右下,左下)，与 UV 语义对齐。"""
    x, y, z = w / 2, h / 2, d / 2
    return [
        [(-x,y,-z),(x,y,-z),(x,y,z),(-x,y,z)],      # top
        [(-x,-y,z),(x,-y,z),(x,-y,-z),(-x,-y,-z)],  # bottom
        [(x,y,z),(x,y,-z),(x,-y,-z),(x,-y,z)],      # right
        [(-x,y,z),(x,y,z),(x,-y,z),(-x,-y,z)],      # front
        [(-x,y,-z),(-x,y,z),(-x,-y,z),(-x,-y,-z)],  # left
        [(x,y,-z),(-x,y,-z),(-x,-y,-z),(x,-y,-z)],  # back
    ]


_SKIN_LIGHT = [1.0, 0.5, 0.74, 0.9, 0.62, 0.55]  # top,bottom,right,front,left,back


def _solve8(A, B):
    """解 8×8 线性方程组（纯 Python 高斯消元，避免 numpy 依赖）。"""
    n = 8
    M = [list(A[i]) + [B[i]] for i in range(n)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(M[r][col]))
        if abs(M[piv][col]) < 1e-12:
            raise ValueError("homography singular")
        M[col], M[piv] = M[piv], M[col]
        pv = M[col][col]
        M[col] = [v / pv for v in M[col]]
        for r in range(n):
            if r == col:
                continue
            f = M[r][col]
            if f:
                M[r] = [M[r][c] - f * M[col][c] for c in range(n + 1)]
    return [M[i][n] for i in range(n)]


def _homography_coeff(src, dst):
    """PIL.PERSPECTIVE 系数：输出坐标(dst) → 源坐标(src)。src/dst 各 4 个对应点。"""
    A, B = [], []
    for (sx, sy), (dx, dy) in zip(src, dst):
        A.append([dx, dy, 1, 0, 0, 0, -sx * dx, -sx * dy]); B.append(sx)
        A.append([0, 0, 0, dx, dy, 1, -sy * dx, -sy * dy]); B.append(sy)
    return tuple(_solve8(A, B))


def _armor_tints(armor) -> dict:
    """护甲部位 -> 材质主色（皮肤小人身上叠色，近似「穿着盔甲」）。"""
    t = {"head": None, "body": None, "arms": None, "legs": None, "boots": None}
    for it in armor or []:
        if not isinstance(it, dict):
            continue
        iid = _norm_item_id(it.get("id", ""))
        color = next((c for mat, c in _ARMOR_TINT.items() if iid.startswith(mat)), None)
        if not color:
            continue
        if "helmet" in iid or "hood" in iid:
            t["head"] = color
        elif "chestplate" in iid or "elytra" in iid:
            t["body"] = t["arms"] = color
        elif "leggings" in iid:
            t["legs"] = color
        elif "boots" in iid:
            t["boots"] = color
    return t


def _render_skin_3d(path, back=False, model="wide", scale=7, yaw_deg=32,
                    pitch_deg=16):
    """把皮肤渲染成透明底的 3D 小人 RGBA 图（正交投影体素渲染）。"""
    import math
    from PIL import Image
    skin = Image.open(path).convert("RGBA")
    W0, H0 = skin.size
    if W0 < 64 or H0 < 32:
        raise ValueError(f"皮肤尺寸异常 {skin.size}")
    if H0 < 64:  # 64x32 老皮肤补成 64x64：右臂腿镜像到左臂腿区
        old = skin.copy()
        skin = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        skin.paste(old, (0, 0))
        skin.paste(old.crop((0, 0, 16, 32)).transpose(Image.Transpose.FLIP_LEFT_RIGHT), (36, 16))
        skin.paste(old.crop((0, 16, 16, 32)).transpose(Image.Transpose.FLIP_LEFT_RIGHT), (16, 48))
    slim = str(model).lower() == "slim"
    layout = _parts_layout(slim)
    ub = {k: _skin_uv_base(k, slim) for k in layout}
    uo = {k: _skin_uv_outer(k, slim) for k in layout}
    has_outer = H0 >= 64

    yaw = math.radians(yaw_deg + (180 if back else 0))
    pitch = math.radians(pitch_deg)
    cy, sy = math.cos(yaw), math.sin(yaw)
    cp, sp = math.cos(pitch), math.sin(pitch)
    cw, ch = int(34 * scale), int(44 * scale)
    img = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    ox, oy = cw // 2, ch - int(4 * scale)

    def project(p):
        x, y, z = p
        xr = x * cy + z * sy
        zr = -x * sy + z * cy
        yr = y * cp - zr * sp
        zr2 = y * sp + zr * cp
        return (ox + xr * scale, oy - yr * scale, zr2)

    faces = []
    for name, (w, h, d, cx, cb, cz) in layout.items():
        for fi, fv in enumerate(_face_verts(w, h, d)):
            world = [(px + cx, py + cb + h / 2, pz + cz) for px, py, pz in fv]
            proj = [project(p) for p in world]
            depth = sum(p[2] for p in proj) / 4
            faces.append((depth, fi, proj, ub[name][fi], uo[name][fi]))
    faces.sort(key=lambda f: f[0])  # 远 → 近

    for _depth, fi, proj, uvb, uvo in faces:
        for uv in ([uvb, uvo] if has_outer else [uvb]):
            ux, uy, uw, uh = uv
            tex = skin.crop((ux, uy, ux + uw, uy + uh))
            src = [(0, 0), (uw, 0), (uw, uh), (0, uh)]
            dst = [(p[0], p[1]) for p in proj]
            try:
                coeff = _homography_coeff(src, dst)
                layer = tex.transform(img.size, Image.Transform.PERSPECTIVE,
                                      coeff, resample=Image.BICUBIC)
            except Exception:  # noqa: BLE001
                continue
            light = _SKIN_LIGHT[fi]
            if light != 1.0:
                r, g, b, a = layer.split()
                lut = [min(255, int(i * light)) for i in range(256)]
                layer = Image.merge("RGBA", (r.point(lut), g.point(lut), b.point(lut), a))
            img.alpha_composite(layer)
    return img


def _render_skin(img, path, x, y, box_w, box_h, back=False, armor=None,
                 model: str = "wide") -> bool:
    """把 3D 皮肤小人缩放后贴到背包图的框里。"""
    from PIL import Image, ImageDraw
    dr = ImageDraw.Draw(img)
    dr.rectangle((x, y, x + box_w - 1, y + box_h - 1),
                 fill=(26, 29, 34), outline=(74, 82, 94), width=2)
    try:
        scale = max(6, int(box_h / 30))  # 高分辨率渲染，放大不糊
        figure = _render_skin_3d(path, back=back, model=model, scale=scale)
        # 裁掉透明留白，让小人尽量撑满框（之前画布四周空太多显得小）
        bbox = figure.getbbox()
        if bbox:
            figure = figure.crop(bbox)
        max_w, max_h = box_w - 6, box_h - 6
        ratio = min(max_w / figure.width, max_h / figure.height)
        nw, nh = max(1, int(figure.width * ratio)), max(1, int(figure.height * ratio))
        figure = figure.resize((nw, nh), Image.LANCZOS)
        px = x + (box_w - nw) // 2
        py = y + (box_h - nh) // 2
        img.paste(figure, (px, py), figure)
    except Exception as exc:  # noqa: BLE001
        logger.info(f"[mc_inv] 3D 皮肤渲染失败: {exc}")
        return False
    return True


def _paste_skin_front(img, path, x: int, y: int, box_w: int = 52, box_h: int = 68) -> bool:
    """兼容旧调用：只画正面、不叠护甲。"""
    return _render_skin(img, path, x, y, box_w, box_h, back=False, armor=None)


def _skin_cache_path(url: str):
    """皮肤 URL -> 本地缓存路径（按 URL hash 命名）。"""
    import hashlib
    _SKINS.mkdir(parents=True, exist_ok=True)
    key = hashlib.md5((url or "").encode()).hexdigest()[:16]
    return _SKINS / f"{key}.png"


def _skin_url(raw) -> tuple[str, str]:
    """从 mc-api 的 skin 字段解析出真实贴图 URL + 模型（slim/wide）。

    服务端 2026-12-13 起把皮肤缓存成 Mojang 风格的 profile：
      skin = base64url(JSON)  →  {"textures":{"SKIN":{"url":"https://littleskin.cn/textures/<hash>","metadata":{"model":"slim"}}}}
    老接口/直连可能直接给图片 URL。两种都兼容。返回 (url, model)。
    """
    import base64
    model = "wide"
    s = str(raw or "").strip()
    if not s:
        return "", model
    # 直链：http(s) 开头，直接用
    if s.startswith(("http://", "https://")):
        u = "https://" + s[7:] if s.startswith("http://") else s
        return u, model
    # base64 profile：解出 JSON 取 textures.SKIN.url
    try:
        pad = "=" * (-len(s) % 4)
        raw_json = base64.urlsafe_b64decode(s.replace("-", "+").replace("_", "/") + pad)
        prof = json.loads(raw_json.decode("utf-8"))
        tex = (prof.get("textures") or {}).get("SKIN") or {}
        u = str(tex.get("url") or "").strip()
        if u.startswith("http://"):
            u = "https://" + u[7:]
        model = str((tex.get("metadata") or {}).get("model") or "wide").lower()
        return u, model
    except Exception:  # noqa: BLE001
        return "", model


async def _fetch_skin(url, retries: int = 3):
    """下载皮肤贴图并缓存到本地，返回 (本地路径, model)；失败返回 (None, model)（回退剪影）。

    入口兼容 base64 profile / 直链。littleskin.cn 等外链偶发 DNS 波动超时，
    重试几次；缓存按 URL hash 命名，命中直接返回。
    """
    u, model = _skin_url(url)
    if not u:
        return None, model
    cache = _skin_cache_path(u)
    if cache.exists() and cache.stat().st_size > 0:
        return cache, model
    last = ""
    for i in range(retries):
        try:
            async with httpx.AsyncClient(timeout=10) as c:
                r = await c.get(u, headers={"User-Agent": "Mozilla/5.0"})
            if r.status_code == 200 and len(r.content) > 100:
                cache.write_bytes(r.content)
                logger.info(f"[mc_inv] 皮肤已缓存 {cache.name} ({len(r.content)}B, {model})")
                return cache, model
            last = f"HTTP {r.status_code}"
        except Exception as exc:  # noqa: BLE001
            last = str(exc)[:80]
        if i < retries - 1:
            await asyncio.sleep(0.5 * (i + 1))
    logger.info(f"[mc_inv] 皮肤下载失败（回退剪影）: {last}")
    return None, model


def _armor_slots(armor: list) -> dict:
    """归一成 {0:头盔,1:胸甲,2:护腿,3:靴子}。

    mc-api 的 armor 用 slot 0=脚/1=腿/2=身/3=头（和 NBT 的 100=头 正好相反），
    所以优先按 id 后缀判部位，slot 只作兜底——之前按 slot 直接画，顺序全反了。
    """
    out = {}
    for i, it in enumerate(armor or []):
        if not isinstance(it, dict):
            continue
        iid = _norm_item_id(it.get("id", ""))
        kind = None
        for idx, key in ((0, "helmet"), (1, "chestplate"), (2, "leggings"), (3, "boots")):
            if key in iid:
                kind = idx
                break
        if kind is None and "elytra" in iid:
            kind = 1
        if kind is None:
            if "slot" in it:
                try:
                    sv = int(it.get("slot", -1))
                except Exception:  # noqa: BLE001
                    sv = -1
                if 100 <= sv <= 103:
                    kind = sv - 100
                elif 0 <= sv <= 3:
                    kind = 3 - sv
            if kind is None:
                kind = i  # 裸数组按输入顺序（头→脚）
        out[kind] = it
    return out


def _draw_item(img, dr, it, x: int, y: int, f_num, number: int = 0,
               durability: bool = False) -> None:
    """画一个 MC 立体格子：底框 + 贴图（或中文名兜底）+ 数量角标 + 可选耐久条/数字。"""
    from PIL import Image

    dr.rectangle((x, y, x + _CELL - 2, y + _CELL - 2), fill=(54, 58, 64))
    dr.line((x, y, x + _CELL - 3, y), fill=(102, 110, 120))
    dr.line((x, y, x, y + _CELL - 3), fill=(102, 110, 120))
    dr.line((x, y + _CELL - 3, x + _CELL - 3, y + _CELL - 3), fill=(28, 32, 38))
    dr.line((x + _CELL - 3, y, x + _CELL - 3, y + _CELL - 3), fill=(28, 32, 38))
    if number:
        dr.text((x + 3, y + 2), str(number), font=f_num, fill=(158, 166, 178))
    if not it:
        return
    iid = _norm_item_id(it.get("id", ""))
    png = _item_texture(iid)
    if png:
        try:
            tex = Image.open(png).convert("RGBA")
            tex = tex.resize((_ICON, _ICON), Image.NEAREST)
            img.paste(tex, (x + 5, y + 5), tex)
        except Exception:  # noqa: BLE001
            dr.text((x + 6, y + 16), _item_cn(iid)[:5], font=f_num, fill=(215, 222, 232))
    else:
        dr.text((x + 5, y + 17), _item_cn(iid)[:5], font=f_num, fill=(215, 222, 232))
    cnt = it.get("count", 1)
    try:
        cnt = int(cnt)
    except Exception:  # noqa: BLE001
        cnt = 1
    if cnt > 1:
        label = str(cnt)
        tw = dr.textlength(label, font=f_num)
        dr.text((x + _CELL - tw - 5, y + _CELL - 21), label, font=f_num,
                fill=(255, 255, 255), stroke_width=2, stroke_fill=(0, 0, 0))
    if durability and any(k in iid for k in _DURABLE_KEYS):
        # 接口没给 damage，画满耐久绿条（对齐原版工具下方的耐久条）
        dr.rectangle((x + 5, y + _CELL - 10, x + _CELL - 7, y + _CELL - 5), fill=(0, 0, 0))
        dr.rectangle((x + 6, y + _CELL - 9, x + _CELL - 8, y + _CELL - 6), fill=(0, 216, 0))


def render_inventory_png(data: dict, skin_img_path=None, skin_model: str = "wide") -> bytes:
    """把 query 数据画成基岩版风格背包图，返回 PNG bytes。

    布局对齐 MC 原版：
      顶部左：护甲 4 格竖排（头盔/胸甲/护腿/靴子）+ 皮肤正面小人
      顶部右：皮肤背面小人 + 副手格
      中部：主背包 3 行 × 9 列（slot 9-35）
      底部：快捷栏 1 行（slot 0-8，带 1-9 数字 + 工具耐久条）
    slot 36-40 是护甲/副手（mc-api 同时塞进 inventory），不再当主背包画。
    skin_img_path 是异步下好的 64x64 皮肤本地路径，缺则画剪影。
    """
    from PIL import Image, ImageDraw

    inv = data.get("inventory") or []
    binding = data.get("binding") or {}
    mc_name = binding.get("mc_name") or data.get("mc_name") or "?"
    gamemode = data.get("gamemode") or "—"
    synced = data.get("synced_at") or "—"
    source = data.get("_source") or ""

    slots = {}
    for it in inv:
        try:
            slots[int(it.get("slot", -1))] = it
        except Exception:  # noqa: BLE001
            continue
    armor = _armor_slots(data.get("armor"))
    # inventory 里的 36-39 也是护甲（armor 字段优先，缺的补齐）
    for i, sidx in enumerate((39, 38, 37, 36)):  # 36=靴 37=腿 38=胸 39=头
        if i not in armor and sidx in slots:
            armor[i] = slots[sidx]
    offhand = slots.get(40)  # 副手（盾牌）

    # slot 约定：0-8 快捷栏，9-35 主背包，36-40 装备不进这两块
    hotbar = {s: it for s, it in slots.items() if 0 <= s <= 8}
    main = {s: it for s, it in slots.items() if s >= 9 and s <= 35}
    main_rows = 3
    pad = 16
    head_h = _SKIN_H + 40        # 顶部护甲+皮肤区
    hotbar_gap = 18
    grid_w = _COLS * _CELL
    grid_h = main_rows * _CELL + hotbar_gap + _CELL
    W = pad * 2 + grid_w
    H = pad + head_h + grid_h + pad + 26

    img = Image.new("RGB", (W, H), (30, 34, 40))
    dr = ImageDraw.Draw(img)
    f_title = _font(20)
    f_sub = _font(13)
    f_num = _font(12)

    # ---- 信息条
    name_show = str(mc_name)
    if len(name_show) > 12:
        name_show = name_show[:12] + "…"
    dr.text((pad, 10), f"背包 · {name_show}", font=f_title, fill=(74, 222, 128))
    gm_cn = {"survival": "生存", "creative": "创造", "adventure": "冒险", "spectator": "旁观"}.get(
        str(gamemode).lower(), str(gamemode))
    src_tag = " · " + source if source else ""
    mode_line = f"模式：{gm_cn}{src_tag}"  # 不拼坐标
    dr.text((pad, 38), f"{mode_line} · 同步 {str(synced)[5:16]}",
            font=f_sub, fill=(139, 148, 158))

    def draw_item(it, x, y, number=0, durability=False):
        _draw_item(img, dr, it, x, y, f_num, number=number, durability=durability)

    # ---- 顶部区：左侧护甲竖排 + 皮肤正面 | 皮肤背面 + 右侧副手
    top_y = pad + head_h - _SKIN_H + 6
    armor_x = pad
    _ARMOR_ICON = ("empty_armor_slot_helmet", "empty_armor_slot_chestplate",
                   "empty_armor_slot_leggings", "empty_armor_slot_boots")
    for i in range(4):
        ax, ay = armor_x, top_y + i * 46
        draw_item(armor.get(i), ax, ay)

    # 皮肤正/背两面并排（居中于顶部区）
    front_x = pad + 74
    back_x = front_x + _SKIN_W + 14
    if skin_img_path:
        try:
            _render_skin(img, skin_img_path, front_x, top_y, _SKIN_W, _SKIN_H,
                         back=False, armor=list(armor.values()), model=skin_model)
            _render_skin(img, skin_img_path, back_x, top_y, _SKIN_W, _SKIN_H,
                         back=True, armor=list(armor.values()), model=skin_model)
        except Exception:  # noqa: BLE001
            _draw_skin_silhouette(dr, front_x, top_y)
            _draw_skin_silhouette(dr, back_x, top_y)
    else:
        _draw_skin_silhouette(dr, front_x, top_y)
        _draw_skin_silhouette(dr, back_x, top_y)

    # 副手格（右侧竖排最下）
    off_x = back_x + _SKIN_W + 12
    draw_item(offhand, off_x, top_y)

    gx0, gy0 = pad, pad + head_h

    # ---- 主背包：slot 9-35，3 行 × 9 列
    for r in range(main_rows):
        for c in range(_COLS):
            draw_item(main.get(9 + r * _COLS + c), gx0 + c * _CELL, gy0 + r * _CELL)

    # ---- 快捷栏：slot 0-8，带 1-9 数字 + 耐久条
    hb_y = gy0 + main_rows * _CELL + hotbar_gap
    sep_y = hb_y - 9
    dr.line((gx0, sep_y, gx0 + grid_w, sep_y), fill=(58, 68, 82), width=1)
    dr.text((gx0, hb_y - 20), "快捷栏", font=f_num, fill=(120, 135, 155))
    for c in range(_COLS):
        draw_item(hotbar.get(c), gx0 + c * _CELL, hb_y, number=c + 1, durability=True)

    dr.text((pad, H - 22), f"槽位 {len(slots)} 件 · 社区账号绑定查询", font=f_num, fill=(90, 100, 114))

    out = io.BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


def _draw_skin_silhouette(dr, x, y) -> None:
    """皮肤缺失时的默认 Steve 剪影（灰蓝）。"""
    dr.rectangle((x, y, x + _SKIN_W - 1, y + _SKIN_H - 1),
                 fill=(40, 44, 52), outline=(74, 82, 94), width=2)
    cx = x + _SKIN_W // 2
    bw, bh = 34, 54
    hw, hh = 34, 34
    aw, ah = 12, 54
    lw, lh = 15, 56
    by = y + hh + 8
    body = (96, 116, 146)
    dr.rectangle((cx - hw // 2, y + 6, cx + hw // 2, y + 6 + hh), fill=body)
    dr.rectangle((cx - bw // 2, by, cx + bw // 2, by + bh), fill=body)
    dr.rectangle((cx - bw // 2 - aw - 2, by, cx - bw // 2 - 2, by + ah), fill=body)
    dr.rectangle((cx + bw // 2 + 2, by, cx + bw // 2 + aw + 2, by + ah), fill=body)
    dr.rectangle((cx - bw // 2 + 2, by + bh, cx - 2, by + bh + lh), fill=body)
    dr.rectangle((cx + 2, by + bh, cx + bw // 2 - 2, by + bh + lh), fill=body)


def render_ender_chest_png(data: dict) -> bytes | None:
    """把 ender_chest 数据画成 27 格（3×9）末影箱图；空则返回 None。"""
    from PIL import Image, ImageDraw

    ec = data.get("ender_chest") or []
    slots = {}
    for it in ec:
        try:
            slots[int(it.get("slot", -1))] = it
        except Exception:  # noqa: BLE001
            continue
    if not slots:
        return None

    binding = data.get("binding") or {}
    mc_name = binding.get("mc_name") or data.get("mc_name") or "?"
    pad = 16
    head_h = 60
    rows = max(3, (max(slots) // _COLS) + 1)
    grid_w = _COLS * _CELL
    grid_h = rows * _CELL
    W = pad * 2 + grid_w
    H = pad + head_h + grid_h + pad + 22

    img = Image.new("RGB", (W, H), (18, 22, 28))
    dr = ImageDraw.Draw(img)
    f_title = _font(19)
    f_num = _font(12)
    dr.text((pad, 12), f"末影箱 · {str(mc_name)[:12]}", font=f_title, fill=(199, 128, 255))
    dr.text((pad, 40), f"{len(slots)} 件物品", font=f_num, fill=(139, 148, 158))

    gx0, gy0 = pad, pad + head_h
    for r in range(rows):
        for c in range(_COLS):
            _draw_item(img, dr, slots.get(r * _COLS + c), gx0 + c * _CELL, gy0 + r * _CELL, f_num)

    dr.text((pad, H - 20), "社区账号绑定查询", font=f_num, fill=(90, 100, 114))
    out = io.BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


def text_summary(data: dict) -> str:
    """文字兜底：模型可读性好的背包清单（图发失败或模型要看内容时用）。"""
    inv = data.get("inventory") or []
    binding = data.get("binding") or {}
    lines = [f"{binding.get('mc_name', '?')} 的背包（{len(inv)} 件）："]
    for it in inv[:60]:
        lines.append(f"  [槽{it.get('slot')}] {_item_cn(it.get('id',''))} x{it.get('count',1)}")
    if len(inv) > 60:
        lines.append(f"  …还有 {len(inv)-60} 件")
    return "\n".join(lines)


# ---------------------------------------------------------------- 发图（工具入口）
async def _build_images(data: dict) -> list[tuple[bytes, str]]:
    """异步下皮肤 + 合成背包图/末影箱图。返回 [(png_bytes, 文件名), ...]。"""
    skin_path, skin_model = await _fetch_skin(data.get("skin") or "")  # 失败返回 None，回退剪影
    images = []
    try:
        images.append((render_inventory_png(data, skin_path, skin_model), "inventory.png"))
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[mc_inv] 背包图合成失败: {exc}")
    try:
        ec = render_ender_chest_png(data)
        if ec:
            images.append((ec, "ender_chest.png"))
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[mc_inv] 末影箱图合成失败: {exc}")
    return images


async def send_inventory(event, mc_uuid: str = "") -> tuple[str, list[tuple[bytes, str]]]:
    """查 + 合成（不发送）。返回 (给模型回填的文本, [(png_bytes, 文件名), ...])。

    发送交给调用方（_run_tool / route_inventory）用 bot.send + file_image 完成。
    """
    res = await query_inventory(event, mc_uuid)
    if not res.get("ok"):
        return res["err"], []
    data = res["data"]
    images = await _build_images(data)
    if not images:
        return f"背包图合成失败，文字清单如下：\n{text_summary(data)}", []
    return text_summary(data), images


async def route_inventory(event, mc_uuid: str = "", bot=None) -> str:
    """AI 工具 / 指令统一入口：查背包，合成图，直接发图，返回简短文本。

    bot 传入则用传入的（指令 handler 里现成）；工具链路没传就 nonebot.get_bot()。
    event 有就被动回复（不占主动配额），没有才退回主动消息。
    """
    res = await query_inventory(event, mc_uuid)
    if not res.get("ok"):
        return res["err"]
    data = res["data"]
    images = await _build_images(data)
    if not images:
        return f"背包图合成失败，先报文字：\n{text_summary(data)}"

    # 发图：有 event 走被动回复，没有就退回主动消息；背包图 + 末影箱图依次发
    try:
        if bot is None:
            import nonebot
            bot = nonebot.get_bot()
        gid = getattr(event, "group_openid", None)
        for png, name in images:
            msg = MessageSegment.file_image(png, name)
            if event is not None:
                await bot.send(event, msg)
            elif gid:
                await bot.send_to_group(gid, msg)
            else:
                return f"背包图已生成，但找不到发送目标。文字清单：\n{text_summary(data)}"
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[mc_inv] 发图失败: {exc}")
        return f"背包图发送失败，先报文字：\n{text_summary(data)}"

    inv = data.get("inventory") or []
    ec_n = len(data.get("ender_chest") or [])
    who = (data.get("binding") or {}).get("mc_name") or data.get("mc_name") or "?"
    extra = f"，末影箱 {ec_n} 件" if ec_n else ""
    return f"已把 {who} 的背包图发出来啦，共 {len(inv)} 件物品{extra}。"


# ---------------------------------------------------------------- 指令注册
try:
    from nonebot import on_command
    from nonebot.adapters.qq.event import C2CMessageCreateEvent, GroupAtMessageCreateEvent
    from nonebot.matcher import Matcher

    _bag_cmd = on_command("背包", aliases={"mc背包", "查背包"}, block=True)

    @_bag_cmd.handle()
    async def _(matcher: Matcher, bot, event):
        raw = str(event.get_message()).strip()
        arg = re.sub(r"^[/／]?\s*(背包|mc背包|查背包)\s*", "", raw).strip()
        await matcher.send("📦 正在查背包并合成图…")
        try:
            await matcher.send(await route_inventory(event, arg, bot=bot))
        except Exception as exc:  # noqa: BLE001
            await matcher.send(f"查背包出错：{exc}")

except Exception as _e:  # noqa: BLE001
    logger.warning(f"[mc_inv] 指令注册跳过（nonebot 未初始化）: {_e}")

