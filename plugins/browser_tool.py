"""真浏览器工具：Playwright + Chromium（带反检测 + 可交互）。

为什么这么写（2026-12-13 用户）：
  第一版只做了"打开页面、读正文"，网站一眼就看出是机器人：
  navigator.webdriver=true、window.chrome 缺失、navigator.plugins 为空、
  WebGL renderer 是 SwiftShader……随便一个指纹脚本就能判定 headless。
  而且它只能读，不能点——遇到"点击展开""下一页""搜索结果要点进去"就废了。

现在两件事：
  1. 反检测：注入 stealth 脚本抹掉自动化特征 + 关掉 --enable-automation，
     UA / 语言 / 时区 / 屏幕 / WebGL 全部对齐一台普通 Windows 上的 Chrome；
  2. 可交互：browser_open 打开后页面留在会话里（按群/私聊隔离，3 分钟空闲回收），
     browser_act 可以点击 / 输入 / 回车 / 滚动 / 后退，每次操作返回新的页面快照
     和带编号的可点元素，模型就能"看—点—看"地真操作网页。

图像延迟加载策略：交互模式只拦视频流（media），图片和字体放行——拦截图片
本身就是个明显的机器人特征，而且 CSS 背景图不加载会让页面高度算错。
纯读模式（browser_read，给 web_fetch 兜底用）仍然拦图片，快。
"""

from __future__ import annotations

import asyncio
import os
import random
import re
import shutil
import subprocess
import time

from bs4 import BeautifulSoup

# UA 版本在浏览器启动后按真实 Chromium 版本回填，避免 UA 与 sec-ch-ua 打架
_UA_TMPL = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/{ver} Safari/537.36"
)
_UA_VERSION = "131.0.0.0"

# 单浏览器实例 + 单页并发：Chromium 内存不小（~200MB），群里并发两条就爆
_PW = None
_BROWSER = None
_LOCK = asyncio.Lock()
_PAGE_SEM = asyncio.Semaphore(1)
_FAILED_AT = 0.0          # 上次启动失败时间
_FAIL_COOLDOWN = 600.0    # 失败后 10 分钟内不再尝试，避免每条消息都卡 25s
_LAUNCH_TIMEOUT = 25.0

# 交互会话：同一群/私聊复用一张页面，3 分钟没人用就关掉
_SESSIONS: dict[str, "_Session"] = {}
_SESSION_TTL = 180.0
_MAX_SESSIONS = 3


def _log(msg: str, level: str = "info") -> None:
    from nonebot.log import logger
    getattr(logger, level)(f"[浏览器] {msg}")


# ---------------------------------------------------------------- 反检测脚本

# 目标：让页面里的 JS 看到的是"一台装了 Chrome 的 Windows 电脑"。
# 覆盖的是公开指纹库里最常查的十几项，不求 100%（CDP 层面的检测做不到），
# 但足以过掉绝大多数站点的机器人判定。
_STEALTH_JS = r"""
(() => {
  const proto = Object.getPrototypeOf(navigator);
  const define = (obj, prop, val) => {
    try { Object.defineProperty(obj, prop, {get: () => val, configurable: true}); } catch (e) {}
  };

  // 1. navigator.webdriver —— 最基础的检测点，连属性都删掉
  try { delete proto.webdriver; } catch (e) {}
  try { delete navigator.webdriver; } catch (e) {}

  // 2. 语言 / 硬件 / 触屏
  define(proto, 'language', 'zh-CN');
  define(proto, 'languages', ['zh-CN', 'zh', 'en']);
  define(proto, 'hardwareConcurrency', 8);
  define(proto, 'deviceMemory', 8);
  define(proto, 'maxTouchPoints', 0);
  define(proto, 'pdfViewerEnabled', true);

  // 3. plugins / mimeTypes —— headless 下是空数组，太显眼
  const pluginNames = [
    'PDF Viewer', 'Chrome PDF Viewer', 'Chromium PDF Viewer',
    'Microsoft Edge PDF Viewer', 'WebKit built-in PDF'
  ];
  const fakePlugins = pluginNames.map((n) => ({
    name: n, filename: 'internal-pdf-viewer',
    description: 'Portable Document Format', length: 1
  }));
  const pluginFind = (n) => {
    for (let i = 0; i < fakePlugins.length; i++) {
      if (fakePlugins[i].name === n) return fakePlugins[i];
    }
    return null;
  };
  fakePlugins.item = (i) => fakePlugins[i] || null;
  fakePlugins.namedItem = (n) => pluginFind(n);
  fakePlugins.refresh = () => {};
  try { Object.setPrototypeOf(fakePlugins, PluginArray.prototype); } catch (e) {}
  define(proto, 'plugins', fakePlugins);

  const fakeMimes = [{
    type: 'application/pdf', suffixes: 'pdf',
    description: 'Portable Document Format', enabledPlugin: fakePlugins[0]
  }];
  fakeMimes.item = (i) => fakeMimes[i] || null;
  fakeMimes.namedItem = (n) => {
    for (let i = 0; i < fakeMimes.length; i++) {
      if (fakeMimes[i].type === n) return fakeMimes[i];
    }
    return null;
  };
  try { Object.setPrototypeOf(fakeMimes, MimeTypeArray.prototype); } catch (e) {}
  define(proto, 'mimeTypes', fakeMimes);

  // 4. window.chrome —— 真 Chrome 一定有
  if (!window.chrome) window.chrome = {};
  window.chrome.runtime = window.chrome.runtime || {};
  window.chrome.app = window.chrome.app || {
    isInstalled: false,
    InstallState: {DISABLED: 'disabled', INSTALLED: 'installed', NOT_INSTALLED: 'not_installed'},
    RunningState: {CANNOT_RUN: 'cannot_run', READY_TO_RUN: 'ready_to_run', RUNNING: 'running'}
  };
  window.chrome.csi = window.chrome.csi || function () { return {}; };
  window.chrome.loadTimes = window.chrome.loadTimes || function () { return {}; };

  // 5. 通知权限：headless 里是 denied，真浏览器第一次访问是 prompt（default）
  try {
    if (window.Notification) define(Notification, 'permission', 'default');
    const origQuery = navigator.permissions.query.bind(navigator.permissions);
    navigator.permissions.query = (params) => (params && params.name === 'notifications')
      ? Promise.resolve({state: 'prompt', onchange: null})
      : origQuery(params);
  } catch (e) {}

  // 6. WebGL 厂商/渲染器 —— SwiftShader 是 headless 的铁证
  for (const Ctx of [window.WebGLRenderingContext, window.WebGL2RenderingContext]) {
    if (!Ctx || !Ctx.prototype.getParameter) continue;
    const orig = Ctx.prototype.getParameter;
    Ctx.prototype.getParameter = function (p) {
      if (p === 37445) return 'Intel Inc.';
      if (p === 37446) return 'Intel Iris OpenGL Engine';
      if (p === 37447) return 'WebGL 1.0 (OpenGL ES 2.0 Chromium)';
      return orig.call(this, p);
    };
  }

  // 7. 窗口外框尺寸：headless 的 outerWidth/outerHeight 是 0
  try {
    if (!window.outerWidth) define(window, 'outerWidth', window.innerWidth || 1366);
    if (!window.outerHeight) define(window, 'outerHeight', (window.innerHeight || 900) + 85);
  } catch (e) {}

  // 8. 页面永远"有焦点"——后台标签页的 document.hasFocus() 是 false
  try { document.hasFocus = () => true; } catch (e) {}
})();
"""

# 页面快照：给每个可交互元素打编号，模型下一轮直接用编号操作
_SNAP_JS = r"""
() => {
  const vis = (el) => {
    const r = el.getBoundingClientRect();
    if (r.width < 4 || r.height < 4) return false;
    const s = getComputedStyle(el);
    return s.visibility !== 'hidden' && s.display !== 'none' && s.opacity !== '0';
  };
  document.querySelectorAll('[data-ai-idx]').forEach((e) => e.removeAttribute('data-ai-idx'));
  const sel = 'a[href],button,input,textarea,select,[role="button"],[role="link"],' +
              '[role="tab"],[onclick],[contenteditable="true"]';
  const els = [];
  let i = 0;
  for (const el of document.querySelectorAll(sel)) {
    if (i >= 40) break;
    if (!vis(el)) continue;
    i += 1;
    el.setAttribute('data-ai-idx', String(i));
    const label = (el.innerText || el.value || el.getAttribute('aria-label') ||
                   el.getAttribute('placeholder') || el.getAttribute('title') || '')
                  .replace(/\s+/g, ' ').trim().slice(0, 40);
    els.push({
      i: i,
      tag: el.tagName.toLowerCase(),
      type: (el.getAttribute('type') || '').toLowerCase(),
      label: label,
      href: (el.getAttribute('href') || '').slice(0, 90)
    });
  }
  return {
    title: document.title || '',
    url: location.href,
    text: (document.body ? document.body.innerText : '').slice(0, 4000),
    elements: els,
    scrollY: Math.round(window.pageYOffset || document.documentElement.scrollTop || 0),
    scrollH: Math.round(Math.max(
      document.body ? document.body.scrollHeight : 0,
      document.documentElement ? document.documentElement.scrollHeight : 0
    ))
  };
}
"""


class _Session:
    """一次打开、多次操作的页面会话。"""

    __slots__ = ("ctx", "page", "ts")

    def __init__(self, ctx, page):
        self.ctx = ctx
        self.page = page
        self.ts = time.time()

    def touch(self) -> None:
        self.ts = time.time()


async def _close_session(key: str) -> None:
    sess = _SESSIONS.pop(key, None)
    if not sess:
        return
    for obj in (sess.page, sess.ctx):
        try:
            if obj is not None:
                await obj.close()
        except Exception:  # noqa: BLE001
            pass


async def _reap_sessions() -> None:
    """清掉过期的会话；顺手把超出上限的最旧会话关掉。"""
    now = time.time()
    for k, s in list(_SESSIONS.items()):
        if now - s.ts > _SESSION_TTL:
            await _close_session(k)
    while len(_SESSIONS) > _MAX_SESSIONS:
        oldest = min(_SESSIONS.items(), key=lambda kv: kv[1].ts)[0]
        await _close_session(oldest)


def _ua() -> str:
    return _UA_TMPL.format(ver=_UA_VERSION)


async def browser_ready() -> bool:
    """浏览器能不能用（启动过或能启动）。失败过一次就冷却，不反复重试。"""
    if _BROWSER is not None and _BROWSER.is_connected():
        return True
    if time.time() - _FAILED_AT < _FAIL_COOLDOWN:
        return False
    return True


_XVFB_PROC = None


def _ensure_display() -> str:
    """没有 DISPLAY 就自己起个 Xvfb。

    为什么非要它：容器里没有 X，ANGLE 初始化会 `xcb_connect() failed`，
    结果 canvas.getContext('webgl') 直接返回 null。真浏览器不可能没有 WebGL，
    这个缺失在指纹库里是红色的，比 navigator.webdriver 还显眼。
    起了虚拟屏之后 SwiftShader 能正常初始化，WebGL 就有了（渲染器名字由
    stealth 脚本改写成 Intel）。
    """
    global _XVFB_PROC
    cur = os.environ.get("DISPLAY")
    if cur:
        n = cur.lstrip(":").split(".")[0]
        # DISPLAY 写了不等于 X 真活着（容器里常见 :0 空挂），得看 socket
        if n.isdigit() and os.path.exists(f"/tmp/.X11-unix/X{n}"):
            return cur
    if shutil.which("Xvfb") is None:
        return ""
    for n in range(99, 110):
        sock = f"/tmp/.X11-unix/X{n}"
        if os.path.exists(sock):
            os.environ["DISPLAY"] = f":{n}"
            return os.environ["DISPLAY"]
        try:
            proc = subprocess.Popen(
                ["Xvfb", f":{n}", "-screen", "0", "1366x900x24", "-nolisten", "tcp"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except Exception:  # noqa: BLE001
            return ""
        for _ in range(40):
            if os.path.exists(sock):
                _XVFB_PROC = proc
                os.environ["DISPLAY"] = f":{n}"
                _log(f"Xvfb 虚拟屏已启动 :{n}")
                return os.environ["DISPLAY"]
            time.sleep(0.1)
        try:
            proc.terminate()
        except Exception:  # noqa: BLE001
            pass
    return ""


async def _get_browser():
    """懒启动单例 Chromium。失败返回 None（并记冷却）。"""
    global _PW, _BROWSER, _FAILED_AT, _UA_VERSION
    if _BROWSER is not None and _BROWSER.is_connected():
        return _BROWSER
    async with _LOCK:
        if _BROWSER is not None and _BROWSER.is_connected():
            return _BROWSER
        if time.time() - _FAILED_AT < _FAIL_COOLDOWN:
            return None
        try:
            # 必须在 async_playwright().start() 之前设好 DISPLAY：
            # playwright 的 driver（node）启动时就把 env 抄走了，之后再改不生效，
            # Chromium 会拿着空 DISPLAY 去 xcb_connect 然后 WebGL 全挂
            await asyncio.to_thread(_ensure_display)

            from playwright.async_api import async_playwright

            if _PW is None:
                _PW = await async_playwright().start()
            t0 = time.time()
            _BROWSER = await _PW.chromium.launch(
                headless=True,
                timeout=int(_LAUNCH_TIMEOUT * 1000),
                # 去掉 --enable-automation：它会打开 navigator.webdriver 并往
                # 命令行里留自动化痕迹，是"一眼机器人"的头号来源
                ignore_default_args=["--enable-automation"],
                args=[
                    "--no-sandbox",
                    "--disable-dev-shm-usage",   # 容器 /dev/shm 小，必须加
                    "--disable-extensions",
                    "--disable-background-networking",
                    # 容器没 GPU，但 WebGL 不能缺（缺了是最硬的机器人特征之一）：
                    # 用 ANGLE + SwiftShader 软件渲染，再显式允许（Chrome 137+ 默认禁）
                    "--use-gl=angle",
                    "--use-angle=swiftshader",
                    "--enable-unsafe-swiftshader",
                    "--disable-blink-features=AutomationControlled",
                    "--lang=zh-CN",
                    "--window-size=1366,900",
                ],
            )
            try:
                ver = (_BROWSER.version or "").split("-")[0]
                if ver:
                    _UA_VERSION = ver
            except Exception:  # noqa: BLE001
                pass
            _log(f"Chromium 启动完成（{time.time() - t0:.1f}s，{_UA_VERSION}）")
            return _BROWSER
        except Exception as exc:  # noqa: BLE001
            _FAILED_AT = time.time()
            _log(f"启动失败，10 分钟内不再尝试：{exc}", "warning")
            return None


async def _new_context(browser, *, interactive: bool):
    """建一个带伪装参数的浏览器上下文。"""
    ctx = await browser.new_context(
        user_agent=_ua(),
        locale="zh-CN",
        timezone_id="Asia/Shanghai",
        viewport={"width": 1366, "height": 900},
        screen={"width": 1366, "height": 900},
        device_scale_factor=1,
        is_mobile=False,
        has_touch=False,
        color_scheme="light",
        ignore_https_errors=True,
        java_script_enabled=True,
        extra_http_headers={
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "sec-ch-ua-platform": '"Windows"',
        },
    )
    await ctx.add_init_script(_STEALTH_JS)
    if interactive:
        # 只拦视频：图片/字体放行，否则 CSS 背景图缺失、页面高度算不对，
        # 更重要的是"不加载图片"本身就是可检测的机器人特征
        await ctx.route("**/*", _skip_media)
    return ctx


async def _open_page(ctx, url: str, timeout: int = 30000):
    page = await ctx.new_page()
    resp = await page.goto(url, wait_until="domcontentloaded", timeout=timeout)
    try:
        await page.wait_for_load_state("networkidle", timeout=4000)
    except Exception:  # noqa: BLE001
        pass
    await page.wait_for_timeout(500)
    return page, (resp.status if resp else None)


def _extract_text(raw: str, max_chars: int) -> tuple[str, str]:
    """从渲染后的 HTML 抽标题与正文纯文本（去脚本/样式/导航/广告）。"""
    try:
        soup = BeautifulSoup(raw, "lxml")
    except Exception:  # noqa: BLE001
        soup = BeautifulSoup(raw, "html.parser")
    for tag in soup(("script", "style", "noscript", "svg", "iframe", "form",
                     "nav", "footer", "header", "aside", "button")):
        tag.decompose()
    title = soup.title.get_text(strip=True) if soup.title else ""
    root = soup.find("article") or soup.find("main") or soup.body or soup
    blocks: list[str] = []
    seen: set[str] = set()
    for el in root.find_all(["p", "h1", "h2", "h3", "li", "blockquote", "td"]):
        t = el.get_text(" ", strip=True)
        if len(t) < 15 or t in seen:
            continue
        if any(k in t for k in ("立即下载", "客户端下载", "扫码下载", "点击下载", "登录后查看")):
            continue
        seen.add(t)
        blocks.append(t)
    content = "\n".join(blocks)
    if len(content) < 200:
        # 短页/结构不规范的：退一步按 div 聚一遍（B 站这类会用 div 当段落）
        for el in root.find_all("div"):
            t = el.get_text(" ", strip=True)
            if len(t) >= 30 and t not in seen:
                seen.add(t)
                blocks.append(t)
        content = "\n".join(blocks)
    content = re.sub(r"\n{2,}", "\n", content).strip()
    if not content:
        content = root.get_text("\n", strip=True)
    content = re.sub(r"[ \t]{2,}", " ", content)
    if len(content) > max_chars:
        content = content[:max_chars] + "\n…（正文已截断，更多见原链接）"
    return title, content


def _clean_inner_text(text: str, max_chars: int) -> str:
    """清理浏览器 innerText：去空行/重复行/图标残渣/下载诱导，压空白。

    比用 BeautifulSoup 重新解析整页 HTML 快得多（浏览器已经把可见文本算好了），
    首页类页面（新浪/百度）实测从 ~20s 降到 3~6s。
    """
    lines: list[str] = []
    seen: set[str] = set()
    for ln in (text or "").splitlines():
        s = re.sub(r"[ \t]+", " ", ln).strip()
        if not s or s in seen:
            continue
        if len(s) <= 2 and not s.isdigit():  # 图标/单字导航
            continue
        if any(k in s for k in ("立即下载", "客户端下载", "扫码下载", "登录后查看", "打开APP")):
            continue
        seen.add(s)
        lines.append(s)
    out = "\n".join(lines)
    if len(out) > max_chars:
        out = out[:max_chars] + "\n…（正文已截断，更多见原链接）"
    return out


_TAG_CN = {
    "a": "链接", "button": "按钮", "input": "输入框", "textarea": "输入框",
    "select": "下拉框", "div": "可点区域", "span": "可点区域", "li": "可点项",
}


def _fmt_snapshot(snap: dict, *, max_chars: int = 900, max_elems: int = 24,
                  action: str = "", note: str = "") -> str:
    """把页面快照格式化给模型看：标题/地址/正文/编号元素。"""
    title = (snap.get("title") or "").strip() or "（无标题）"
    url = snap.get("url") or ""
    text = _clean_inner_text(snap.get("text") or "", max_chars)
    el_lines: list[str] = []
    for e in (snap.get("elements") or [])[:max_elems]:
        tag = _TAG_CN.get(e.get("tag", ""), e.get("tag") or "")
        typ = e.get("type") or ""
        typ = f"[{typ}]" if typ else ""
        label = e.get("label") or ""
        href = e.get("href") or ""
        line = f"#{e.get('i')} {tag}{typ}「{label}」" if label else f"#{e.get('i')} {tag}{typ}"
        if href and not href.startswith("javascript"):
            line += f" → {href}"
        el_lines.append(line)
    total = len(snap.get("elements") or [])
    head = f"【{action}】\n" if action else ""
    out = [f"{head}【页面】{title}"]
    out.append(f"【地址】{url}")
    if snap.get("scrollH"):
        out.append(
            f"【滚动】{snap.get('scrollY', 0)}/{snap.get('scrollH')}px"
            f"（{'已到底' if snap.get('scrollY', 0) + 900 >= snap.get('scrollH', 0) else '可继续下滚'}）"
        )
    if note:
        out.append(f"【提示】{note}")
    out.append("")
    out.append("【正文】")
    out.append(text or "（空白：可能需要登录、反爬拦截，或内容在 canvas 里）")
    if el_lines:
        out.append("")
        out.append(f"【可操作元素】共 {total} 个，用 browser_act 的 target 填编号或文字：")
        out.extend(el_lines)
        if total > max_elems:
            out.append(f"…（还有 {total - max_elems} 个未列出，可先滚动再读）")
    out.append("")
    out.append("操作完页面编号会重排，以最新一次返回的编号为准。")
    return "\n".join(out)


# ---------------------------------------------------------------- 只读模式

async def browser_read(url: str, max_chars: int = 3500) -> str:
    """用无头 Chromium 打开页面，返回标题 + 最终地址 + 正文纯文本（不建会话）。"""
    if not re.match(r"https?://", url or ""):
        return "只支持 http/https 链接。"
    browser = await _get_browser()
    if browser is None:
        return (
            "浏览器不可用（服务器没装 Chromium 或启动失败）。"
            "这条链接只能退回静态抓取，JS 渲染的内容拿不到。"
        )

    async with _PAGE_SEM:
        ctx = None
        page = None
        try:
            ctx = await _new_context(browser, interactive=False)
            page = await ctx.new_page()
            # 纯读模式不加载图片/字体/媒体：正文是文本，不必为封面图买单
            await page.route("**/*", _skip_heavy)
            t0 = time.time()
            resp = await page.goto(url, wait_until="domcontentloaded", timeout=20000)
            status = resp.status if resp else None
            try:
                await page.wait_for_load_state("networkidle", timeout=4000)
            except Exception:  # noqa: BLE001
                pass
            await page.wait_for_timeout(700)

            async def _text() -> str:
                try:
                    return await page.evaluate(
                        "() => (document.body ? document.body.innerText : '')"
                    )
                except Exception:  # noqa: BLE001
                    return ""

            text = await _text()
            title = await page.title()
            # 首屏正文太少 → 滚到底触发懒加载，再取一次
            if len(text.strip()) < 800:
                try:
                    await page.evaluate(
                        "() => window.scrollTo(0, document.body.scrollHeight)"
                    )
                    await page.wait_for_timeout(700)
                    await page.evaluate("() => window.scrollTo(0, 0)")
                    more = await _text()
                    if len(more.strip()) > len(text.strip()):
                        text = more
                except Exception:  # noqa: BLE001
                    pass
            final_url = page.url
            cost = time.time() - t0

            # innerText 是浏览器算好的可见文本，比序列化整页 HTML 再解析快一个数量级
            content = _clean_inner_text(text, max_chars)
            if len(content) < 200:
                # 不够（正文全在 canvas/shadow DOM/怪结构里）→ 退回结构化抽取
                raw = await page.content()
                head, content2 = _extract_text(raw, max_chars)
                title = title or head
                if len(content2) > len(content):
                    content = content2
            title = title or "（无标题）"
            note = ""
            if final_url.rstrip("/") != url.rstrip("/"):
                note = f"（已跟随跳转，原链接 {url}）\n"
            if status and status >= 400:
                note += f"（HTTP {status}）\n"
            if not content.strip():
                return (
                    f"【{title}】\n{note}页面打开了但没有可读正文"
                    f"（可能要求登录 / 反爬 / 纯 canvas 渲染）。耗时 {cost:.1f}s。"
                )
            return f"【{title}】\n{note}最终地址：{final_url}\n\n{content}"
        except Exception as exc:  # noqa: BLE001
            return f"浏览器打开失败：{type(exc).__name__}: {str(exc)[:200]}"
        finally:
            for obj in (page, ctx):
                try:
                    if obj is not None:
                        await obj.close()
                except Exception:  # noqa: BLE001
                    pass


async def _skip_heavy(route) -> None:
    """路由拦截：图片/字体/媒体直接 abort，其他放行。"""
    try:
        rt = route.request.resource_type
        if rt in ("image", "font", "media"):
            await route.abort()
        else:
            await route.continue_()
    except Exception:  # noqa: BLE001
        try:
            await route.continue_()
        except Exception:  # noqa: BLE001
            pass


async def _skip_media(route) -> None:
    """交互模式：只拦视频/音频，图片字体正常加载（更像真环境）。"""
    try:
        if route.request.resource_type in ("media",):
            await route.abort()
        else:
            await route.continue_()
    except Exception:  # noqa: BLE001
        try:
            await route.continue_()
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------- 可交互模式

async def browser_open(url: str, session_key: str = "default",
                       max_chars: int = 1200) -> str:
    """打开页面并留在会话里，返回带编号元素的可操作快照。"""
    if not re.match(r"https?://", url or ""):
        return "只支持 http/https 链接。"
    browser = await _get_browser()
    if browser is None:
        return (
            "浏览器不可用（服务器没装 Chromium 或启动失败）。"
            "这条链接只能退回静态抓取，JS 渲染的内容拿不到。"
        )

    key = session_key or "default"
    await _reap_sessions()
    await _close_session(key)  # 同一会话重复 open：换新页面

    ctx = None
    page = None
    try:
        ctx = await _new_context(browser, interactive=True)
        page, status = await _open_page(ctx, url)
        sess = _Session(ctx, page)
        _SESSIONS[key] = sess
        # 页面自己弹新标签页（target=_blank）时也接管，不然点了等于没点
        ctx.on("page", lambda p: _adopt_page(sess, p))
        snap = await _snapshot(page)
        note = ""
        if page.url.rstrip("/") != url.rstrip("/"):
            note = f"已跟随跳转到 {page.url}"
        if status and status >= 400:
            note += f"（HTTP {status}）"
        if not snap.get("elements"):
            note = (note + " 页面没有可点元素，可能被反爬拦了").strip()
        return _fmt_snapshot(snap, max_chars=max_chars, action=f"打开 {url}", note=note)
    except Exception as exc:  # noqa: BLE001
        for obj in (page, ctx):
            try:
                if obj is not None:
                    await obj.close()
            except Exception:  # noqa: BLE001
                pass
        return f"浏览器打开失败：{type(exc).__name__}: {str(exc)[:200]}"


def _adopt_page(sess: _Session, page) -> None:
    """点击打开的新标签页接管为当前页。"""
    try:
        sess.page = page
        sess.touch()
    except Exception:  # noqa: BLE001
        pass


async def _snapshot(page) -> dict:
    try:
        return await page.evaluate(_SNAP_JS)
    except Exception:  # noqa: BLE001
        return {"title": "", "url": "", "text": "", "elements": []}


# 模型爱用中文叫法，站点常写英文/符号：找不到时按这张表再试一轮
_TARGET_ALIASES = {
    "下一页": ("Next", "next", "›", "»", "下一頁", "下页"),
    "上一页": ("Previous", "Prev", "prev", "‹", "«", "上一頁", "上页"),
    "搜索": ("Search", "Go", "搜索"),
    "登录": ("Login", "Log in", "Sign in"),
    "确定": ("OK", "Confirm", "确定"),
    "关闭": ("Close", "关闭"),
    "展开": ("More", "Show more", "Read more", "展开"),
    "加载更多": ("Load more", "More", "加载更多"),
}


async def _resolve(page, target: str):
    """把模型的 target（编号 / 文字 / 选择器）解析成 locator。"""
    t = (target or "").strip()
    if not t:
        return None, "没给 target"
    m = re.fullmatch(r"#?(\d{1,3})", t)
    if m:
        loc = page.locator(f'[data-ai-idx="{m.group(1)}"]')
        if await loc.count():
            return loc.first, ""
        return None, f"编号 {m.group(1)} 已失效（页面变了），请重新查看页面"
    if t.startswith(("//", "xpath=")):
        loc = page.locator(t)  # Playwright 认 // 开头为 xpath
        try:
            if await loc.count():
                return loc.first, ""
        except Exception:  # noqa: BLE001
            pass
    if t.startswith("text="):
        loc = page.get_by_text(t[5:], exact=False)
        if await loc.count():
            return loc.first, ""
        return None, f"页面上找不到文字「{t[5:]}」"
    # 先按 id / name / placeholder 属性找（表单字段常没有可见文字，靠 name 定位最稳）
    for sel in (f'[name="{t}"]', f'[id="{t}"]', f'[placeholder="{t}"]'):
        try:
            loc = page.locator(sel)
            if await loc.count():
                return loc.first, ""
        except Exception:  # noqa: BLE001
            pass
    # CSS 选择器（#id / .class / [attr] / tag > tag）
    if re.search(r"[.#\[\]>]", t):
        try:
            loc = page.locator(t)
            if await loc.count():
                return loc.first, ""
        except Exception:  # noqa: BLE001
            pass
    # 文字定位：先在"可点元素"里找，别命中同名的 div/热搜词。
    # 百度首页热搜里有「新闻」两个字，直接 get_by_text 会点到热搜而不是导航链接。
    try:
        clickable = page.locator(
            'a, button, [role="button"], [role="link"], [onclick], '
            'input[type="submit"], input[type="button"]'
        )
        loc = clickable.filter(has_text=t)
        if await loc.count():
            return loc.first, ""
    except Exception:  # noqa: BLE001
        pass
    # 再退回任意可见文字
    try:
        loc = page.get_by_text(t, exact=False)
        if await loc.count():
            return loc.first, ""
    except Exception:  # noqa: BLE001
        pass
    # 中文叫法 → 站点上的英文/符号文案
    for alt in _TARGET_ALIASES.get(t, ()):
        try:
            loc = page.get_by_text(alt, exact=False)
            if await loc.count():
                return loc.first, ""
        except Exception:  # noqa: BLE001
            pass
    return None, f"没找到 target「{t}」"


async def _human_click(page, loc) -> str:
    """先 hover 制造"手移过去"的停顿，再点。

    主路径用 locator.click()：它自带遮挡检测、自动滚动、失败重试，底层同样是
    CDP 派发真鼠标事件（isTrusted=true），和手搓 mouse.down/up 在可信度上没差别。
    之前纯手搓坐标点击线上点百度导航没反应（元素被浮层挡着，坐标算出来照样点空），
    所以坐标点击只作为兜底。
    """
    try:
        await loc.scroll_into_view_if_needed(timeout=4000)
        await loc.hover(timeout=4000)
        await asyncio.sleep(random.uniform(0.08, 0.22))
    except Exception:  # noqa: BLE001
        pass
    try:
        await loc.click(timeout=6000)
        return "点击元素"
    except Exception:  # noqa: BLE001
        pass
    box = None
    try:
        box = await loc.bounding_box()
    except Exception:  # noqa: BLE001
        pass
    if box and box.get("width", 0) > 2:
        x = box["x"] + box["width"] / 2
        y = box["y"] + box["height"] / 2
        await page.mouse.move(max(2, x - 40), max(2, y - 25))
        await page.mouse.move(x, y, steps=random.randint(8, 18))
        await asyncio.sleep(random.uniform(0.08, 0.25))
        await page.mouse.down()
        await asyncio.sleep(random.uniform(0.05, 0.13))
        await page.mouse.up()
        return f"坐标点击 ({x:.0f},{y:.0f})"
    raise RuntimeError("元素不可点击")


async def _human_type(page, loc, text: str) -> str:
    # 输入框要的是焦点，不是"点中"：百度/淘宝这类站点常把输入框压在弹层下面，
    # 坐标点击会超时，focus() 直接给焦点更稳
    try:
        await loc.scroll_into_view_if_needed(timeout=4000)
    except Exception:  # noqa: BLE001
        pass
    try:
        await loc.click(timeout=3000)
    except Exception:  # noqa: BLE001
        try:
            await loc.focus()
        except Exception:  # noqa: BLE001
            pass
    else:
        await asyncio.sleep(random.uniform(0.05, 0.15))
    try:
        await loc.fill("")
    except Exception:  # noqa: BLE001
        pass
    delay = random.randint(45, 110)
    try:
        await loc.press_sequentially(text, delay=delay)
    except Exception:  # noqa: BLE001
        await page.keyboard.type(text, delay=delay)
    return f"输入 {len(text)} 个字符（每字 {delay}ms）"


async def _settle(page) -> None:
    """操作后给页面一点时间：导航落地 + 网络安静 + 稳定渲染。

    先等 domcontentloaded：点链接/回车经常会触发整页跳转，如果这时直接等
    networkidle，会在旧页面就"安静"了，读回来的是上一页的内容（百度搜索踩过）。
    """
    await page.wait_for_timeout(500)
    try:
        await page.wait_for_load_state("domcontentloaded", timeout=8000)
    except Exception:  # noqa: BLE001
        pass
    try:
        await page.wait_for_load_state("networkidle", timeout=3000)
    except Exception:  # noqa: BLE001
        pass
    await page.wait_for_timeout(300)


async def browser_act(session_key: str, action: str, target: str = "",
                      text: str = "", key: str = "Enter",
                      amount: int = 600, direction: str = "down",
                      seconds: float = 1.5, max_chars: int = 900) -> str:
    """在已打开的页面上操作。action: click/type/press/scroll/back/read/wait。"""
    sess_key = session_key or "default"
    await _reap_sessions()
    sess = _SESSIONS.get(sess_key)
    if sess is None:
        return "没有打开的页面。先用 browser_open 打开一个链接，再进行点击/输入/滚动。"
    page = sess.page
    if page.is_closed():
        await _close_session(sess_key)
        return "页面已被关闭（可能过期），请重新 browser_open。"

    act = (action or "read").strip().lower()
    note = ""
    try:
        if act == "click":
            loc, err = await _resolve(page, target)
            if loc is None:
                return _fmt_snapshot(await _snapshot(page), max_chars=max_chars,
                                     note=err, action=f"点击失败（{target}）")
            try:
                info = await loc.evaluate(
                    "e => e.tagName.toLowerCase()"
                    " + (e.getAttribute('href') ? ' -> ' + e.getAttribute('href') : '')"
                )
            except Exception:  # noqa: BLE001
                info = ""
            # 新标签页太不可控：点完要切上下文、原页可能被回收，而且某些容器环境下
            # 弹窗直接被吞（线上点百度导航 href 对、click 成功，却什么也没发生）。
            # 把 target=_blank 摘掉，让链接在当前页跳转，行为可预期。
            try:
                await loc.evaluate(
                    "e => { if (e.tagName === 'A') e.removeAttribute('target'); }"
                )
            except Exception:  # noqa: BLE001
                pass
            pages_before = len(sess.ctx.pages)
            url_before = page.url
            how = await _human_click(page, loc)
            # 轮询最多 3s：等 URL 变化或新标签出现（有的站点点击后延迟跳转）
            for _ in range(15):
                if len(sess.ctx.pages) > pages_before or page.url != url_before:
                    break
                await asyncio.sleep(0.2)
            await asyncio.sleep(random.uniform(0.2, 0.4))
            await _settle(page)
            # 点了链接新开标签页：切过去
            if len(sess.ctx.pages) > pages_before:
                newp = sess.ctx.pages[-1]
                try:
                    await newp.wait_for_load_state("domcontentloaded", timeout=8000)
                    sess.page = newp
                    page = newp
                    note = "点击后打开了新标签页，已切换过去"
                except Exception:  # noqa: BLE001
                    pass
            note = (note + " " + how + (f" · {info}" if info else "")).strip()
        elif act in ("type", "fill", "input"):
            loc, err = await _resolve(page, target)
            if loc is None:
                return _fmt_snapshot(await _snapshot(page), max_chars=max_chars,
                                     note=err, action=f"输入失败（{target}）")
            how = await _human_type(page, loc, str(text))
            await _settle(page)
            note = f"{how}：{text[:40]}"
        elif act == "press":
            await page.keyboard.press(key or "Enter")
            await _settle(page)
            note = f"按键 {key}"
        elif act == "scroll":
            dy = abs(int(amount or 600))
            if (direction or "down").lower() == "up":
                dy = -dy
            for _ in range(3):
                await page.mouse.wheel(0, int(dy / 3))
                await asyncio.sleep(random.uniform(0.08, 0.18))
            await _settle(page)
            note = f"滚动 {dy}px"
        elif act == "back":
            try:
                await page.go_back(wait_until="domcontentloaded", timeout=15000)
                await _settle(page)
                note = "后退一页"
            except Exception as exc:  # noqa: BLE001
                note = f"后退失败：{str(exc)[:80]}"
        elif act == "wait":
            sec = max(0.2, min(float(seconds or 1.5), 15.0))
            await page.wait_for_timeout(sec * 1000)
            await _settle(page)
            note = f"等待 {sec}s"
        elif act == "read":
            note = "重新读取页面"
        else:
            return f"不支持的操作「{action}」。可用：click / type / press / scroll / back / read / wait。"

        snap = await _snapshot(page)
        sess.touch()
        return _fmt_snapshot(snap, max_chars=max_chars, action=f"{act} {target or ''}".strip(),
                             note=note)
    except Exception as exc:  # noqa: BLE001
        return f"操作失败：{type(exc).__name__}: {str(exc)[:200]}"
