#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
huang1111 网盘（Cloudreve V3 系）单文件分享直链解析库

只做一件事：给定分享链接与已持有的提取码，自动完成"提交提取码 -> 解锁会话
-> 创建下载会话"，返回解析到的临时文件直链地址（字符串）。不含任何下载、
文件读写、命令行参数解析或打印输出。

接口链路（Cloudreve V3）：
  GET /api/v3/share/info/{id}?password=xxx   密码正确时服务端写入解锁 session
  PUT /api/v3/share/download/{id}            解锁后创建下载会话，返回 {"code":0,"data":"<直链>"}

依赖：pip install requests

用法：
    from huang1111_extract import get_direct_link, ExtractError

    url = get_direct_link("https://pan.huang1111.cn/s/3eDnaSm", "zh2sxh")
    # 提取码也可直接写在链接里：.../s/3eDnaSm?pwd=zh2sxh
    # 返回的直链带签名、会过期，拿到后尽快使用

关于 code=41709（"请更新页面后使用新版验证"）：
    站点自 2026-09-04 起启用 PoW 型新版验证码，服务端下发一道只能穷举求解的
    题目，由浏览器通过 Service Worker 预缓存的 WASM SIMD 脚本在本地算出答案，
    并逐步扩大覆盖范围到原先传统验证码不便覆盖的环节。当创建下载会话被纳入
    覆盖范围后，纯 requests 链路因不带该验证凭据会被拒绝，抛出
    VerificationRequiredError。

三条引擎，按"能否开浏览器"选：
    get_direct_link         纯 requests（最轻，遇 41709 抛 VerificationRequiredError）
    get_direct_link_browser Playwright 驱动真实 Chromium：让站点自己的前端跑完
                           PoW 验证，自动填提取码、关闭快传浮窗、点下载、拦截响应取直链
    get_direct_link_auto    先 requests，遇 41709 自动回退到 browser 引擎

仅用于你有权访问、且已合法获得提取码的分享；不做提取码爆破。浏览器引擎复用
站点自身的前端与验证流程，不逆向、不替换其 PoW 实现。
"""

from __future__ import annotations

import os
import re
import shutil
import time
from dataclasses import dataclass
from typing import Any, Optional
from urllib.parse import parse_qs, unquote, urljoin, urlparse
from urllib.request import urlopen

try:
    import requests
except ImportError as _e:  # 库场景下不 sys.exit，转成可捕获的导入错误
    raise ImportError("huang1111_extract 需要 requests：pip install requests") from _e

__all__ = [
    "get_direct_link", "get_direct_link_browser", "get_direct_link_auto",
    "get_default_direct_link", "DEFAULT_SHARE_URL", "DEFAULT_SHARE_PASSWORD",
    "ExtractError", "VerificationRequiredError",
]

DEFAULT_BASE = "https://pan.huang1111.cn"
# LANChat 内置 CS1.6 的默认分享链接（config.toml 未配置 archive_url 时使用）
DEFAULT_SHARE_URL = "https://pan.huang1111.cn/s/NBB4Lf1"
DEFAULT_SHARE_PASSWORD = "nyh62d"
_API = "/api/v3/share"
_CODE_NEW_VERIFICATION = 41709
_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


class ExtractError(Exception):
    """解析失败：链接非法、提取码错误/缺失、分享失效、接口异常等"""


class VerificationRequiredError(ExtractError):
    """站点要求新版验证凭据（code=41709），与提取码是否正确无关"""


def _first(d: dict, *keys: str, default: Any = None) -> Any:
    """兼容不同版本/部署返回的字段名"""
    for k in keys:
        if k in d and d[k] not in (None, ""):
            return d[k]
    return default


@dataclass(frozen=True)
class _ShareRef:
    base: str
    share_id: str
    password: Optional[str]


def _parse_share(text: str, password: Optional[str] = None) -> _ShareRef:
    """解析分享链接。兼容 ?pwd= / ?password= / ?code= 与 /s/<id>/<码> 形式"""
    text = text.strip().strip('"\'')
    if not text.startswith(("http://", "https://")):
        text = "https://" + text
    p = urlparse(text)
    m = re.search(r"/s/([A-Za-z0-9_-]+)(?:/([^/?#]+))?", p.path)
    if not m:
        raise ExtractError(f"无法识别分享链接（缺少 /s/<id> 段）：{text}")
    share_id = m.group(1)
    in_path = m.group(2)

    q = parse_qs(p.query)
    qpwd = _first(q, "password", "pwd", "code", "extract_code")
    if isinstance(qpwd, list):
        qpwd = qpwd[0]

    # 显式传入优先，其次链接查询参数，最后路径内嵌
    pwd = password or qpwd or (unquote(in_path) if in_path else None)
    base = f"{p.scheme}://{p.netloc}" if p.netloc else DEFAULT_BASE
    return _ShareRef(base=base.rstrip("/"), share_id=share_id, password=pwd)


def _request(session: requests.Session, method: str, url: str, *,
             timeout: int, retries: int, **kw) -> requests.Response:
    last: Optional[Exception] = None
    for attempt in range(1, retries + 1):
        try:
            r = session.request(method, url, timeout=timeout, **kw)
            r.raise_for_status()
            return r
        except requests.RequestException as e:
            last = e
            if attempt < retries:
                time.sleep(min(2 ** attempt, 8))
    raise ExtractError(f"网络请求失败（{method} {url}）：{last}")


def _json(r: requests.Response) -> dict:
    try:
        return r.json()
    except ValueError:
        raise ExtractError(f"接口返回的不是 JSON：{r.text[:200]}") from None


def _check(j: dict, action: str) -> Any:
    # Cloudreve V3 成功码为 0；部分部署用 200
    code = j.get("code", 0)
    msg = j.get("msg") or j.get("message")
    if code == _CODE_NEW_VERIFICATION:
        raise VerificationRequiredError(
            f"{action}被站点的新版验证拦截（code=41709）：{msg}。"
            "站点已把该环节纳入 2026-09-04 启用的 PoW 新版验证码覆盖范围，"
            "需携带浏览器端 WASM 解题生成的验证凭据；这与提取码是否正确无关。"
            "请在浏览器打开分享页完成验证后，把该请求的 Cookie 与验证相关请求头"
            "通过 cookies= / headers= 传入 get_direct_link。"
        )
    if code not in (0, 200, None):
        raise ExtractError(f"{action}失败：code={code}, msg={msg}")
    return j.get("data")


def _is_dir(data: dict) -> bool:
    src_type = _first(data, "source_type", "type")
    flag = _first(data, "is_dir", "isDir", "file_type", "fileType")
    if isinstance(src_type, str) and src_type.lower() in ("dir", "folder", "directory"):
        return True
    if isinstance(flag, bool):
        return flag
    if isinstance(flag, str):
        return flag.lower() in ("dir", "folder", "directory")
    return False


def get_direct_link(share_url: str, password: Optional[str] = None, *,
                    base: Optional[str] = None, timeout: int = 20,
                    retries: int = 3, csrf_token: Optional[str] = None,
                    cookies: Any = None, headers: Optional[dict] = None) -> str:
    """解析单文件分享，返回临时文件直链地址（str）。

    参数：
        share_url   分享链接，如 https://pan.huang1111.cn/s/3eDnaSm
        password    提取码；也可写在链接 ?pwd= 里，或跟在 /s/<id>/<码> 后
        base        可选，覆盖站点地址（默认从链接推断）
        timeout     单次请求超时秒数
        retries     失败重试次数（带退避）
        csrf_token  可选，站点启用全局 CSRF 校验时传入
        cookies     可选，浏览器已完成新版验证后的会话 Cookie；dict 或原始
                    Cookie 字符串（DevTools -> Network -> 请求头 Cookie）
        headers     可选，额外请求头 dict，用于携带浏览器验证通过后的票据／
                    自定义校验头（如 X-... 开头的验证字段）；可覆盖默认头

    抛出 ExtractError：链接非法、目录分享、提取码错误/缺失、分享失效、接口异常。
    抛出 VerificationRequiredError：站点要求新版验证凭据（code=41709），
        需通过 cookies= / headers= 复用浏览器中已通过验证的会话。
    """
    ref = _parse_share(share_url, password)
    if base:
        ref = _ShareRef(base=base.rstrip("/"), share_id=ref.share_id, password=ref.password)

    session = requests.Session()
    session.headers.update({
        "User-Agent": _UA,
        "Accept": "application/json, text/plain, */*",
        "Referer": f"{ref.base}/s/{ref.share_id}",
    })
    if csrf_token:
        session.headers["X-Csrf-Token"] = csrf_token
    if cookies:
        if isinstance(cookies, str):
            session.headers["Cookie"] = cookies
        elif isinstance(cookies, dict):
            session.cookies.update(cookies)
        else:
            raise ExtractError("cookies 需为 dict 或原始 Cookie 字符串")
    if headers:
        session.headers.update(headers)

    root = ref.base + "/"
    # 1) 提交提取码，服务端在 session 中标记解锁
    params = {"password": ref.password} if ref.password else None
    r = _request(session, "GET", urljoin(root, f"{_API}/info/{ref.share_id}"),
                 timeout=timeout, retries=retries, params=params)
    data = _check(_json(r), "获取分享信息")
    if not isinstance(data, dict):
        raise ExtractError(f"分享信息格式异常：{data!r}")
    if _is_dir(data):
        raise ExtractError("这是目录（文件夹）分享，本库只处理单文件分享")

    # 2) 创建下载会话，取回临时直链
    r = _request(session, "PUT", urljoin(root, f"{_API}/download/{ref.share_id}"),
                 timeout=timeout, retries=retries)
    j = _json(r)
    try:
        link = _check(j, "创建下载会话")
    except VerificationRequiredError:
        raise
    except ExtractError as e:
        raise ExtractError(f"{e}；若未提供或提供错误提取码，请传入正确的 password") from e
    if isinstance(link, dict):
        link = _first(link, "url", "download_url", "link", "data")
    if not isinstance(link, str) or not link.strip():
        raise ExtractError(f"未从响应中解析出下载地址：{str(j)[:300]}")
    return urljoin(root, link.strip())


# ---------------------------------------------------------------------------
# 浏览器引擎：让站点自己的前端完成 PoW 验证，脚本只拦截结果
# ---------------------------------------------------------------------------

_PWD_SELECTORS = (
    'input[type="password"]',
    'input[placeholder*="提取码"]', 'input[placeholder*="访问密码"]',
    'input[placeholder*="密码"]', 'input[placeholder*="code" i]',
    'input[placeholder*="password" i]', 'input[name="password"]',
    'input[id*="password" i]', 'input[id*="pwd" i]',
)
_SUBMIT_TEXTS = ("确定", "确认", "提交", "提取", "验证", "解锁",
                 "OK", "Submit", "Unlock", "Continue")
_DOWNLOAD_TEXTS = (
    "立即下载", "下载文件", "下载", "获取文件", "保存到本地", "普通下载",
    "开始下载", "点此下载", "直接下载", "继续下载",
    "Download", "Get file", "Download file", "Save to",
)
# 右下角「有文件想发给别人？」文件快传浮窗的关闭按钮（DevTools Copy full XPath）
_QUICK_SHARE_CLOSE_XPATH = "/html/body/div[1]/div/div[2]/div/div/button"
_DOWNLOAD_SELECTORS = (
    '[aria-label*="下载"]', '[aria-label*="Download" i]',
    '[title*="下载"]', '[title*="Download" i]',
    'a[href*="download"]', 'button[class*="download" i]',
    '[class*="download" i]', '[data-testid*="download" i]',
    '[id*="download" i]', '[role="button"][class*="dl" i]',
    # MUI Button：文案在 span.MuiButton-label 内，jssNNN 类名是动态的不可用
    'button.MuiButton-root:has(span.MuiButton-label)',
    'button.MuiButtonBase-root:has-text("下载")',
    'span.MuiButton-label:text-is("下载")',
)
# 给前端渲染留时间：填码后按钮常常是 SPA 异步挂上来的
_CLICK_RETRY_INTERVAL = 1.0


def _link_from_payload(j: Any, root: str) -> Optional[str]:
    """从创建下载会话的响应体里抽出直链；失败返回 None"""
    if not isinstance(j, dict):
        return None
    code = j.get("code", 0)
    if code not in (0, 200, None):
        return None
    link = j.get("data")
    if isinstance(link, dict):
        link = _first(link, "url", "download_url", "link", "data")
    if not isinstance(link, str) or not link.strip():
        return None
    return urljoin(root, link.strip())


def _all_frames(page: Any) -> list:
    """主 frame + 所有子 frame（按钮常藏在 iframe 里）"""
    try:
        return [page.main_frame] + list(page.frames)
    except Exception:
        try:
            return list(page.frames)
        except Exception:
            return []


def _fill_input(loc: Any, value: str) -> bool:
    """填入输入框；被遮挡/React 受控组件时用 native setter + input 事件兜底"""
    try:
        loc.first.fill(value, timeout=3000)
        return True
    except Exception:
        pass
    try:
        return bool(loc.first.evaluate(
            """(el, v) => {
                const d = Object.getOwnPropertyDescriptor(
                    window.HTMLInputElement.prototype, 'value');
                if (d && d.set) d.set.call(el, v); else el.value = v;
                el.dispatchEvent(new Event('input', {bubbles: true}));
                el.dispatchEvent(new Event('change', {bubbles: true}));
                return el.value === v;
            }""",
            value,
        ))
    except Exception:
        return False


def _fill_password(page: Any, pwd: Optional[str]) -> bool:
    """在分享页自动填入提取码并提交；跨 frame 查找；无需密码时返回 False"""
    if not pwd:
        return False
    for frame in _all_frames(page):
        for sel in _PWD_SELECTORS:
            try:
                loc = frame.locator(sel)
                if not (loc.count() and loc.first.is_visible()):
                    continue
                if not _fill_input(loc, pwd):
                    continue
                try:
                    page.keyboard.press("Enter")
                except Exception:
                    pass
                for txt in _SUBMIT_TEXTS:
                    # DOM 原生 .click() 直接派发，不受 overlay/坐标命中影响，
                    # React/Vue 的 onClick 均能正常收到
                    if _js_click(frame, (txt,)):
                        return True
                    for b in (frame.get_by_role("button", name=txt, exact=False),
                              frame.locator("button", has_text=txt),
                              frame.locator(f'[role="button"]:has-text("{txt}")')):
                        if _try_click(b, 2000):
                            return True
                return True  # 已填入并回车，即便没找到提交按钮也算完成
            except Exception:
                continue
    return False


def _js_click(frame: Any, texts: tuple, index: int = 0) -> bool:
    """按可见文本调 DOM 原生 .click()，穿透 shadow DOM；index 轮换同名候选"""
    try:
        return bool(frame.evaluate(
            """(args) => {
                const [texts, idx] = args;
                const found = [];
                const walk = (root) => {
                    for (const el of [...root.querySelectorAll('*')]) {
                        // 只考虑可交互元素，避免把 html/body 这类文本容器当成按钮
                        if (el.matches('button,a,[role="button"],[tabindex],[onclick],'
                                       + 'span,label,i,em,div[class*="btn" i]')) {
                            const t = (el.innerText || el.textContent || '').trim();
                            const label = el.getAttribute('aria-label') || el.getAttribute('title') || '';
                            if (t.length <= 30 &&
                                texts.some(x => t.includes(x) || label.includes(x))) {
                                const st = getComputedStyle(el);
                                if (st && st.visibility !== 'hidden' && st.display !== 'none')
                                    found.push(el);
                            }
                        }
                        if (el.shadowRoot) walk(el.shadowRoot);
                    }
                };
                walk(document);
                if (!found.length) return false;
                found[idx % found.length].click();
                return true;
            }""",
            [list(texts), index],
        ))
    except Exception:
        return False


def _try_click(loc: Any, timeout: int = 3000, index: int = 0) -> bool:
    """点一次；index 用于轮换同名候选；被 ripple/overlay 拦截时 force 兜底"""
    try:
        n = loc.count()
        if not n:
            return False
        target = loc.nth(index % n)
        if not target.is_visible():
            return False
        target.click(timeout=timeout)
        return True
    except Exception:
        try:
            loc.nth(index % max(loc.count(), 1)).click(timeout=timeout, force=True)
            return True
        except Exception:
            return False


def _normalize_selector(s: str) -> str:
    """归一化 selector 表达式：XPath / text / id / CSS 都能喂给 locator()"""
    s = s.strip()
    if s.startswith(("xpath=", "text=", "css=", "id=")):
        return s
    # DevTools「Copy full XPath」给出的是 /html/body/... 绝对 DOM 路径，
    # 单斜杠开头同样是 XPath，不能当成 CSS 选择器
    if s.startswith(("//", "/", "./", "(")):
        return "xpath=" + s
    return s  # CSS


def _locator_from_click_by(frame: Any, by: Any) -> Any:
    """把"唯一标识"翻译成 Locator。

    by 可以是：
      字符串 —— 等同 click_selector，支持 CSS / XPath(// 开头或 xpath=) /
                text= / id= 等 Playwright selector 语法；
      字典   —— 支持键 id / testid / aria / text / xpath / css，
                另可加 nth（0 基序号）在多个同标识元素里精确取第 N 个，
                加 exact=False 放宽文案匹配。
    """
    if isinstance(by, str):
        return frame.locator(_normalize_selector(by)).first
    if not isinstance(by, dict):
        return None
    loc = None
    try:
        if by.get("xpath"):
            xp = by["xpath"]
            loc = frame.locator("xpath=" + (xp[6:] if xp.startswith("xpath=") else xp))
        elif by.get("css"):
            loc = frame.locator(by["css"])
        elif by.get("id"):
            loc = frame.locator(f'[id="{by["id"]}"]')
        elif by.get("testid") or by.get("data_testid"):
            v = by.get("testid") or by.get("data_testid")
            loc = frame.locator(f'[data-testid="{v}"]')
        elif by.get("aria") or by.get("aria_label"):
            v = by.get("aria") or by.get("aria_label")
            loc = frame.locator(f'[aria-label="{v}"]')
        elif by.get("text"):
            loc = frame.get_by_text(by["text"], exact=by.get("exact", True))
        else:
            return None
    except Exception:
        return None
    nth = by.get("nth")
    try:
        return loc.nth(int(nth)) if nth is not None else loc.first
    except Exception:
        return loc


def _close_quick_share_popup(page: Any) -> bool:
    """关闭右下角「文件快传」浮窗，避免遮挡下载按钮。返回是否点到关闭按钮。"""
    selector = "xpath=" + _QUICK_SHARE_CLOSE_XPATH
    for frame in _all_frames(page):
        try:
            loc = frame.locator(selector)
            if not loc.count():
                continue
            btn = loc.first
            if not btn.is_visible():
                continue
            clicked = False
            try:
                btn.click(timeout=1500)
                clicked = True
            except Exception:
                try:
                    btn.click(timeout=1000, force=True)
                    clicked = True
                except Exception:
                    try:
                        btn.evaluate("el => el.click()")
                        clicked = True
                    except Exception:
                        pass
            if not clicked:
                continue
            try:
                page.wait_for_timeout(150)
            except Exception:
                time.sleep(0.15)
            return True
        except Exception:
            continue
    return False


def _click_download(page: Any, click_selector: Optional[str] = None,
                    click_by: Any = None, variant: int = 0) -> bool:
    """触发页面自身的下载动作，使前端带上 PoW 验证凭据发请求。

    依次尝试：唯一标识 / 自定义选择器 -> DOM 原生 click -> 跨 frame 的
    role/文案 -> 常见属性选择器 -> JS click 兜底。
    返回是否成功触发过一次点击（不代表已拿到响应）。
    """
    frames = _all_frames(page)
    target = click_by if click_by is not None else click_selector
    if target is not None:
        # 允许传一组候选标识（list/tuple）：DOM 结构漂移时按序回退
        targets = list(target) if isinstance(target, (list, tuple)) else [target]
        for cand in targets:
            for frame in frames:
                try:
                    loc = _locator_from_click_by(frame, cand)
                    if loc is not None and _try_click(loc):
                        return True
                except Exception:
                    continue
        return False
    # DOM 原生 .click() 优先：React/Vue 的 onClick 能收到，且不受
    # MUI TouchRipple、overlay、坐标命中测试影响；variant 轮换同名候选
    for frame in frames:
        if _js_click(frame, _DOWNLOAD_TEXTS, variant):
            return True
    for frame in frames:
        for txt in _DOWNLOAD_TEXTS:
            for b in (frame.get_by_role("button", name=txt, exact=False),
                      frame.get_by_role("link", name=txt, exact=False),
                      frame.locator("button", has_text=txt),
                      frame.locator("a", has_text=txt),
                      frame.locator(f'[role="button"]:has-text("{txt}")')):
                if _try_click(b, index=variant):
                    return True
    for frame in frames:
        for sel in _DOWNLOAD_SELECTORS:
            try:
                if _try_click(frame.locator(sel), index=variant):
                    return True
            except Exception:
                continue
    for frame in frames:
        if _js_click(frame, _DOWNLOAD_TEXTS, variant):
            return True
    return False


def _diagnose_clickables(page: Any) -> str:
    """列出可见可点元素的唯一 XPath 标识，供回填 click_by={"xpath": ...}"""
    try:
        items = page.evaluate(
            """() => {
                // 生成合法且唯一的 DOM 路径 XPath：有 id 直接用 @id，
                // 否则按 标签[同名兄弟序号] 逐级回溯（不含 jssNNN 动态类名）
                const xp = (el) => {
                    if (el.id) return '//*[@id="' + el.id + '"]';
                    const seg = (c) => {
                        let i = 1, s = c.previousElementSibling;
                        while (s) { if (s.tagName === c.tagName) i++; s = s.previousElementSibling; }
                        return c.tagName.toLowerCase() + '[' + i + ']';
                    };
                    const parts = []; let c = el;
                    while (c && c.nodeType === 1) { parts.unshift(seg(c)); c = c.parentElement; }
                    return '/' + parts.join('/');
                };
                return [...document.querySelectorAll(
                     'button,a,[role="button"],[tabindex],[class*="btn" i],[class*="download" i]')]
                    .filter(e => { const s = getComputedStyle(e);
                        return s && s.visibility !== 'hidden' && s.display !== 'none'; })
                    .map(e => {
                        const t = (e.innerText || e.textContent || e.getAttribute('aria-label')
                                  || e.getAttribute('title') || '').trim();
                        const extra = e.id ? ' id=' + e.id :
                            (e.getAttribute('data-testid') ? ' testid=' + e.getAttribute('data-testid') : '');
                        return xp(e) + ' «' + t.slice(0, 30) + '»' + extra;
                    })
                    .filter(x => x.includes('«') && !x.endsWith('«»'))
                    .slice(0, 30);
            }"""
        )
        return " | ".join(dict.fromkeys(items))[:900] or "（页面无可见可点元素）"
    except Exception:
        return "（页面元素诊断不可用）"


def _eval_fetch(page: Any, share_id: str) -> Optional[dict]:
    """兜底：在页面上下文直接发 PUT（前端若用统一请求头注入则可能失败）"""
    try:
        return page.evaluate(
            """async (sid) => {
                const r = await fetch('/api/v3/share/download/' + sid, {method: 'PUT'});
                return await r.json();
            }""",
            share_id,
        )
    except Exception:
        return None


def _probe_cdp(url: str) -> bool:
    """探测本机是否已有开着调试端口的 Chromium 内核浏览器"""
    try:
        with urlopen(url.rstrip("/") + "/json/version", timeout=1) as r:
            return r.status == 200
    except Exception:
        return False


def _find_local_chromium() -> Optional[str]:
    """定位系统已安装的 Edge/Chrome/Chromium；找不到返回 None"""
    candidates = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ]
    la = os.environ.get("LOCALAPPDATA", "")
    if la:
        candidates += [
            os.path.join(la, r"Microsoft\Edge\Application\msedge.exe"),
            os.path.join(la, r"Google\Chrome\Application\chrome.exe"),
        ]
    for exe in ("chromium", "chromium-browser", "google-chrome", "chrome",
                "msedge", "microsoft-edge"):
        w = shutil.which(exe)
        if w:
            candidates.append(w)
    for c in candidates:
        if c and os.path.isfile(c):
            return c
    return None


def _launch_browser(p: Any, *, headless: bool, timeout: int,
                    executable_path: Optional[str], channel: Optional[str]) -> Any:
    """分层启动浏览器：显式指定 > 系统 channel > 本机二进制 > Playwright 自带。

    全程不下载任何浏览器；自带二进制不存在时只作为最后候选，失败即给出
    明确指引，不让 Playwright 抛出 "playwright install" 的大横幅。
    """
    base_kw: dict = {
        "headless": headless,
        "args": ["--disable-blink-features=AutomationControlled"],
        "timeout": timeout * 1000,
    }
    attempts: list = []
    if executable_path:
        attempts.append({**base_kw, "executable_path": executable_path})
    if channel:
        attempts.append({**base_kw, "channel": channel})
    if not executable_path and not channel:
        attempts.append({**base_kw, "channel": "msedge"})
        attempts.append({**base_kw, "channel": "chrome"})
        local = _find_local_chromium()
        if local:
            attempts.append({**base_kw, "executable_path": local})
        attempts.append(base_kw)  # Playwright 自带二进制（若已安装）

    last: Optional[Exception] = None
    for kw in attempts:
        try:
            return p.chromium.launch(**kw)
        except Exception as e:
            last = e
            continue
    raise ExtractError(
        "未能启动任何 Chromium 内核浏览器，且未执行任何下载。可选方案："
        "① 已装 Edge/Chrome 时用 cdp_url 接管（Edge 需带 --remote-debugging-port 启动）；"
        "② 传 executable_path 指向本机 msedge.exe/chrome.exe；"
        "③ 传 channel='msedge'；④ 另行执行 playwright install chromium。"
        f"（最后一次启动错误：{str(last)[:200]}）"
    )


def get_direct_link_browser(share_url: str, password: Optional[str] = None, *,
                            timeout: int = 60, wait: float = 3.0,
                            headless: bool = True, cdp_url: Optional[str] = None,
                            executable_path: Optional[str] = None,
                            channel: Optional[str] = None,
                            interactive: bool = False,
                            click_selector: Optional[str] = None,
                            click_by: Any = None) -> str:
    """用真实浏览器跑完站点的新版 PoW 验证，返回解析到的直链（str）。

    原理：不逆向验证码，而是让站点自己的前端（Service Worker 预缓存的
    WASM SIMD 解题脚本）在真实 Chromium 里完成验证；脚本自动填提取码、
    关闭右下角「文件快传」浮窗、触发下载，并拦截
    PUT /api/v3/share/download/{id} 的响应取回直链。
    不下载文件、不落盘；若页面直接产生下载事件，只取 url 后 cancel。

    参数：
        share_url        分享链接
        password         提取码（也可写在链接里）
        timeout          整体超时秒数
        wait             页面加载后留给 PoW 验证的等待秒数（官方实测约 0.3s）
        headless         是否无头；站点若有自动化检测可设 False
        cdp_url          可选，CDP 地址（如 http://127.0.0.1:9222），接管你
                         自己已打开的 Chrome/Edge，复用真实会话与已通过的验证。
                         该模式只 connect、不 launch，不需要 Playwright 浏览器
                         二进制（无需 playwright install chromium），也不会
                         关闭你的浏览器；并通过 CDP 把下载行为设为 deny。
                         传 "auto" 时自动探测本机 127.0.0.1:9222，探测不到
                         再走下面的启动策略。
        executable_path  可选，launch 模式下指定 Chromium/Chrome/Edge 可执行文件
        channel          可选，launch 模式下的 Playwright channel（"msedge" /
                         "chrome"），直接使用系统安装的浏览器，不下载二进制
        interactive      手动接管模式（前端按钮结构特殊、自动点击不中时用）：
                         True 时只打开页面、不自动填码也不自动点击，由你在
                         弹出的窗口里手动完成提取码输入与下载点击；脚本在
                         context 级别旁观所有页面（含新标签/弹窗）的响应，
                         截到直链立即返回。建议配合 headless=False 与较大的
                         timeout（如 300）。
        click_selector   可选，自定义下载按钮选择器，自动模式优先点它，跨 frame
                         查找并在超时窗口内反复重试。支持 CSS / XPath（// 开头
                         或 xpath=）/ text= / id=。针对 MUI 按钮（文案在
                         span.MuiButton-label、jssNNN 类名动态）推荐：
                           'button.MuiButton-root:has(span.MuiButton-label):has-text("下载")'
        click_by         优先于 click_selector 的"唯一标识"定位。可以是：
                         字符串（同 selector 语法，或 DevTools 复制的完整 XPath）
                         或字典，支持键：
                           {"id": "dl-btn"}          按 id
                           {"testid": "share-dl"}    按 data-testid
                           {"aria": "下载文件"}       按 aria-label
                           {"text": "下载"}           按精确文案
                           {"xpath": "/html/body/.../button[1]"}  按唯一 DOM 路径
                           {"css": "button.MuiButton-root"}
                         可附加 "nth": 0 在多个命中里取第 N 个、
                         "exact": False 放宽文案匹配；也可传 list/tuple 作为
                         一组候选标识，DOM 结构漂移时按序回退。
                         失败时异常消息会列出每个按钮的唯一 XPath 供直接复制。

    依赖：pip install playwright（Python 包自带 driver）。
          启动策略按 显式路径/channel -> channel=msedge -> channel=chrome ->
          本机二进制 -> Playwright 自带二进制 逐层尝试，全程不下载浏览器；
          全失败时抛 ExtractError 给出明确指引。
    抛出 ExtractError / VerificationRequiredError。
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as e:
        raise ImportError("浏览器引擎需要 playwright：pip install playwright") from e

    ref = _parse_share(share_url, password)
    root = ref.base + "/"
    captured: dict = {}

    def on_response(resp: Any) -> None:
        try:
            if (f"/api/v3/share/download/{ref.share_id}" in resp.url
                    and resp.request.method.upper() == "PUT"):
                body = resp.json()
                captured["body"] = body
                link = _link_from_payload(body, root)
                if link:
                    captured["link"] = link
        except Exception:
            pass

    def on_download(d: Any) -> None:
        try:
            u = d.url
            if u and u.startswith(("http://", "https://")):
                captured.setdefault("link", u)
            d.cancel()
        except Exception:
            pass

    # "auto"：本机已有开着调试端口的 Edge/Chrome 就直接接管，不启动新实例
    if cdp_url == "auto":
        cdp_url = "http://127.0.0.1:9222" if _probe_cdp("http://127.0.0.1:9222") else None

    deadline = time.monotonic() + timeout
    with sync_playwright() as p:
        browser = None
        page = None
        try:
            if cdp_url:
                browser = p.chromium.connect_over_cdp(cdp_url, timeout=timeout * 1000)
                ctx = browser.contexts[0] if browser.contexts else browser.new_context()
                page = ctx.new_page()
                # 接管模式下把下载行为直接扼杀在浏览器层：既不产生 download
                # 事件、也不写任何文件，连 on_download 的 cancel 都不必依赖
                try:
                    sess = ctx.new_cdp_session(page)
                    sess.send("Browser.setDownloadBehavior", {
                        "behavior": "deny", "eventsEnabled": True,
                    })
                except Exception:
                    pass
            else:
                browser = _launch_browser(
                    p, headless=headless, timeout=timeout,
                    executable_path=executable_path, channel=channel,
                )
                ctx = browser.new_context(
                    accept_downloads=True,
                    user_agent=_UA,
                    locale="zh-CN",
                )
                ctx.add_init_script(
                    "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
                )
                page = ctx.new_page()
                try:
                    sess = ctx.new_cdp_session(page)
                    sess.send("Browser.setDownloadBehavior", {
                        "behavior": "deny", "eventsEnabled": True,
                    })
                except Exception:
                    pass

            page.set_default_timeout(min(10000, timeout * 1000))
            # context 级监听：新标签页 / window.open 弹窗的响应也一并覆盖
            ctx.on("response", on_response)
            ctx.on("page", lambda pg: pg.on("download", on_download))
            page.on("download", on_download)

            page.goto(share_url, wait_until="domcontentloaded", timeout=timeout * 1000)
            # 给 Service Worker / WASM SIMD 留出本地解题时间
            page.wait_for_timeout(int(max(0.0, wait) * 1000))

            filled = bool(interactive)
            clicked = bool(interactive)
            if not interactive:
                filled = _fill_password(page, ref.password)
                page.wait_for_timeout(600)
                _close_quick_share_popup(page)
                clicked = (_click_download(page, click_selector, click_by)
                           if "link" not in captured else True)

            # 轮询拦截结果；点击动作与网络响应异步，手动模式则等用户操作。
            # SPA 常在填码/PoW 完成后才异步挂载下载按钮，故在窗口内反复重试
            last_try = time.monotonic()
            variant = 0
            target = click_by if click_by is not None else click_selector
            while "link" not in captured and time.monotonic() < deadline:
                try:
                    page.wait_for_timeout(200)
                except Exception:
                    time.sleep(0.2)
                body_now = captured.get("body")
                body_failed = (not isinstance(body_now, dict)
                               or body_now.get("code") not in (0, 200, None))
                if (not interactive and body_failed
                        and time.monotonic() - last_try >= _CLICK_RETRY_INTERVAL):
                    last_try = time.monotonic()
                    if not filled:
                        filled = _fill_password(page, ref.password)
                    _close_quick_share_popup(page)
                    # 40003/41709 说明上次点击没走到正确路径：
                    # 轮换到下一个同名候选再重点（唯一标识模式下 variant 恒为 0）
                    if target is None:
                        variant += 1
                    clicked = _click_download(page, click_selector, click_by,
                                              variant=variant)

            if "link" in captured:
                return captured["link"]

            if not interactive and not clicked:
                raise ExtractError(
                    "未在页面上找到/触发下载按钮（站点前端按钮结构特殊）。"
                    f"页面可点元素唯一标识：{_diagnose_clickables(page)}。"
                    "推荐改用 interactive=True + headless=False + timeout=300，"
                    "在弹出的窗口里手动点一次下载；也可按下方唯一 XPath 传 "
                    "click_by={'xpath': '...'} 或 click_selector= 指定按钮。"
                )

            # 交互模式完全依赖用户手动操作，不再用页面内 fetch 兜底（那条路径
            # 不带前端注入的验证凭据，反而会给出误导性的 41709）
            if not interactive and "body" not in captured:
                # 兜底：页面上下文直接发 PUT
                body = _eval_fetch(page, ref.share_id)
                if body:
                    captured["body"] = body
                    link = _link_from_payload(body, root)
                    if link:
                        captured["link"] = link

            if "link" in captured:
                return captured["link"]

            body = captured.get("body")
            if isinstance(body, dict) and body.get("code") == _CODE_NEW_VERIFICATION:
                raise VerificationRequiredError(
                    "浏览器引擎仍被新版验证拦截（code=41709）：页面 PoW 未完成或"
                    "浏览器被站点识别为自动化。可加大 wait、设 headless=False，"
                    "或用 cdp_url 接管你已通过验证的真实 Chrome。"
                )
            if interactive:
                raise ExtractError(
                    "交互模式超时：未捕获到创建下载会话的响应。请在弹出的窗口里"
                    "手动完成提取码输入并点击下载（页面 PoW 会自动完成）；"
                    "如点击后打开了新标签页/新窗口，本库的 context 级监听同样覆盖。"
                    f"页面可点元素唯一标识：{_diagnose_clickables(page)}。"
                    "必要时加大 timeout（如 300）。"
                )
            raise ExtractError(
                "浏览器引擎未能截获创建下载会话的响应："
                f"{str(body)[:200] if body is not None else '无响应'}。"
                "可检查页面是否需要额外交互、提取码是否填对，或提高 wait；"
                f"页面可点元素唯一标识：{_diagnose_clickables(page)}。"
            )
        except (ExtractError, ImportError):
            raise
        except Exception as e:
            raise ExtractError(f"浏览器引擎执行失败：{e}") from e
        finally:
            if page is not None:
                try:
                    page.close()
                except Exception:
                    pass
            if browser is not None and not cdp_url:
                try:
                    browser.close()
                except Exception:
                    pass


def get_direct_link_auto(share_url: str, password: Optional[str] = None, **kw) -> str:
    """先走纯 requests；遇 41709 自动回退到浏览器引擎。返回直链（str）。

    kw 会同时传给两个引擎，各自忽略不认识的参数；browser 专用参数
    （headless / cdp_url / wait / executable_path / channel / interactive /
    click_selector / click_by）仅浏览器引擎使用。
    默认 cdp_url="auto"：本机有调试端口就接管，没有则自动用系统 Edge/Chrome
    启动，全程不下载浏览器二进制。
    """
    req_keys = ("base", "timeout", "retries", "csrf_token", "cookies", "headers")
    br_keys = ("wait", "headless", "cdp_url", "executable_path", "channel",
               "interactive", "click_selector", "click_by")
    req_kw = {k: v for k, v in kw.items() if k in req_keys}
    br_kw = {k: v for k, v in kw.items() if k in br_keys}
    if "timeout" in kw:
        br_kw.setdefault("timeout", kw["timeout"])
    br_kw.setdefault("cdp_url", "auto")
    try:
        return get_direct_link(share_url, password, **req_kw)
    except VerificationRequiredError:
        return get_direct_link_browser(share_url, password, headless=False, 
                                       click_by="/html/body/div[1]/div/main/div[2]/div[3]/div[3]/div[2]/button", **br_kw)


def get_default_direct_link(**kw) -> str:
    """解析 LANChat 内置 CS1.6 的默认分享链接，返回临时直链（str）。

    kw 会传给 get_direct_link_auto（见其参数说明）。
    """
    return get_direct_link_auto(DEFAULT_SHARE_URL, DEFAULT_SHARE_PASSWORD, **kw)

