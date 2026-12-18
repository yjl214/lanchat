#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
lanzou_extract —— 蓝奏云分享链接分卷直链解析库（纯 requests）

只做一件事：给定蓝奏云分享链接与已持有的提取码，自动列全文件夹里的
分卷，按卷号排好序，逐个解析出临时下载直链，返回结构化条目 / 直链列表。
不含任何下载、文件读写、命令行参数解析或打印输出；不带浏览器引擎。

接口链路（蓝奏云分享页，均为站点自身的公开前端接口）：
  文件夹分享 /b<id>：
    GET  分享页                       -> HTML 里的 $.ajax data 块，含 fid/uid/t/k
                                        （t、k 是随机命名的 JS 变量，值在 var 赋值里）
    POST /filemoreajax.php            -> {"zt":1,"text":[{id, name_all, size, ...}]}
                                        pg 翻页，每页 50 条；pwd 携带提取码
  单文件详情页 /<id>：
    GET  详情页                      -> 必要时跟进 <iframe src="/fn?..."> 第二页
    从页面脚本取 ajaxm.php 路径与 sign（变量名不固定，兼容多种写法）
    POST /ajaxm.php?file=<fid>        -> {"zt":1,"dom":"https://...","url":"?...","inf":...}
    拼接 dom + "/file/" + url         -> 临时直链（带签名、会过期，拿到后尽快使用）

依赖：pip install requests

用法：
    from lanzou_extract import get_volume_links, get_volumes, ExtractError

    links = get_volume_links("https://www.lanzou.com/b01plymti", "dio9")
    # 提取码也可直接写在链接里：.../b01plymti?pwd=dio9
    # 返回按 .001/.002/... 卷号升序的直链列表，缺卷会抛 VolumeOrderError
    # 需要文件名、体积、详情页时用 get_volumes(...)，返回 list[Volume]

关于 acw_sc__v2：
    蓝奏云在部分线路上会下发 acw_sc__v2 挑战页（阿里云 WAF 的 JS 挑战）：
    页面脚本只用固定的字符置换与异或对页面上的 arg1 做本地计算并写入 cookie。
    没有交互式验证码，本库直接用纯 Python 复算该 cookie 并自动重试，无需手动
    复制 Cookie 或启动浏览器。仅当页面结构变化导致自动求解失败时才抛
    ChallengeRequiredError，此时可通过 cookies= / headers= 传入浏览器会话。
    prepare_download() 还会自动处理直链上的同类挑战与 302 跳转。

仅用于你有权访问、且已合法获得提取码的分享；不做提取码爆破、不做验证绕过。
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from html import unescape as _html_unescape
from typing import Any, Optional
from urllib.parse import parse_qs, urljoin, urlparse

try:
    import requests
except ImportError as _e:  # 库场景下不 sys.exit，转成可捕获的导入错误
    raise ImportError("lanzou_extract 需要 requests：pip install requests") from _e

__all__ = [
    "get_volume_links", "get_volumes", "Volume",
    "prepare_download", "solve_acw_sc_v2",
    "ExtractError", "ChallengeRequiredError", "VolumeOrderError",
]

_API_FOLDER = "/filemoreajax.php"
_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
_PAGE_SIZE = 50          # filemoreajax 每页固定 50 条
_CHALLENGE_MARK = "acw_sc__v2"
_ARG1_RE = re.compile(r"arg1\s*=\s*['\"]([0-9A-Fa-f]+)['\"]")
_ACW_POS_RE = re.compile(r"var\s+m\s*=\s*\[([0-9a-fx,\s]+)\]", re.I)
# acw_sc__v2 挑战页脚本里的固定字符置换表与异或密钥（算法确定，无需执行 JS）
_ACW_POS = (0xf, 0x23, 0x1d, 0x18, 0x21, 0x10, 0x1, 0x26, 0xa, 0x9,
            0x13, 0x1f, 0x28, 0x1b, 0x16, 0x17, 0x19, 0xd, 0x6, 0xb,
            0x27, 0x12, 0x14, 0x8, 0xe, 0x15, 0x20, 0x1a, 0x2, 0x1e,
            0x7, 0x4, 0x11, 0x5, 0x3, 0x1c, 0x22, 0x25, 0xc, 0x24)
_ACW_KEY = "3000176000856006061501533003690027800375"

# 分卷文件名的卷号识别：覆盖 .7z.001 / _1.zip / .part1.rar / .z01 / 1.zip 等
_VOL_INDEX_PATTERNS = (
    re.compile(r"\.(\d{2,3})$"),                 # CS16.7z.001
    re.compile(r"\.part(\d+)\.", re.I),          # CS16.part1.rar
    re.compile(r"\.z(\d{2})$", re.I),            # CS16.z01（zip 分卷）
    re.compile(r"[_\-](\d+)(?=\.[^.]+$)"),      # CS16_1.zip / CS16-1.zip
    re.compile(r"(?<![\d.])(\d{1,3})(?=\.[^.]+$)"),  # CS161.zip
)


class ExtractError(Exception):
    """解析失败：链接非法、提取码错误、分享失效、接口异常、页面结构变化等"""


class ChallengeRequiredError(ExtractError):
    """命中 acw_sc__v2 挑战页且自动求解失败，需手动传入浏览器 Cookie 兜底"""


class VolumeOrderError(ExtractError):
    """分卷编号不连续或重复（分卷是缺一卷全废的结构）"""


@dataclass(frozen=True)
class _ShareRef:
    base: str
    share_id: str
    password: Optional[str]
    kind: str                 # "folder" | "file"


@dataclass(frozen=True)
class Volume:
    """一个分卷 / 文件条目"""
    index: int                # 卷号，非分卷文件为 0
    name: str                 # 文件名（含后缀）
    size: str                 # 页面给出的体积字符串，如 "90.0 M"
    detail_url: str           # 单文件详情页
    direct_url: str           # 临时下载直链


def _first(d: dict, *keys: str, default: Any = None) -> Any:
    """兼容不同版本/部署返回的字段名"""
    for k in keys:
        if k in d and d[k] not in (None, ""):
            return d[k]
    return default


def _parse_share(text: str, password: Optional[str] = None) -> _ShareRef:
    """解析分享链接。兼容 /b<id> 文件夹、/<id> 单文件、/s/<id>、?pwd= 等"""
    text = text.strip().strip('"\'')
    if not text.startswith(("http://", "https://")):
        text = "https://" + text
    p = urlparse(text)
    path = p.path.strip("/")

    q = parse_qs(p.query)
    qpwd = _first(q, "pwd", "password", "code", "p", "extract_code")
    if isinstance(qpwd, list):
        qpwd = qpwd[0]

    kind, share_id = "file", ""
    m = re.match(r"^b([A-Za-z0-9_-]+)$", path)          # 文件夹分享
    if m:
        kind, share_id = "folder", m.group(1)
    else:
        m = re.match(r"^(?:s|tp)/([A-Za-z0-9_-]+)(?:/([^/?#]+))?$", path)
        if m:
            kind, share_id = "folder", m.group(1)
            if m.group(2) and not qpwd:
                qpwd = m.group(2)
        else:
            m = re.match(r"^([A-Za-z0-9_-]+)$", path)   # 单文件分享 /iXXX
            if m:
                share_id = m.group(1)
    if not share_id:
        raise ExtractError(f"无法识别蓝奏云分享链接：{text}")

    base = f"{p.scheme}://{p.netloc}" if p.netloc else "https://www.lanzou.com"
    return _ShareRef(base=base.rstrip("/"), share_id=share_id,
                     password=password or qpwd or None, kind=kind)


def _build_session(ref: _ShareRef, *, cookies: Any = None,
                   headers: Optional[dict] = None) -> requests.Session:
    session = requests.Session()
    session.headers.update({
        "User-Agent": _UA,
        "Accept": "text/html,application/xhtml+xml,application/json,*/*",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Referer": ref.base + "/",
    })
    if cookies:
        if isinstance(cookies, str):
            session.headers["Cookie"] = cookies
        elif isinstance(cookies, dict):
            session.cookies.update(cookies)
        else:
            raise ExtractError("cookies 需为 dict 或原始 Cookie 字符串")
    if headers:
        session.headers.update(headers)
    return session


def _throttle(session: requests.Session, delay: float) -> None:
    """相邻请求至少间隔 delay 秒，降低触发风控的概率"""
    if delay <= 0:
        return
    now = time.monotonic()
    last = getattr(session, "_lz_last_request", 0.0)
    wait = delay - (now - last)
    if wait > 0:
        time.sleep(wait)
    setattr(session, "_lz_last_request", time.monotonic())


def _html(r: requests.Response) -> str:
    """蓝奏云页面 JS 变量名/签名均为 ASCII，中文只出现在 JSON 响应里"""
    return r.content.decode("utf-8", "ignore")


def _page_title(html: str) -> str:
    """从详情页 <title> 提取文件名（形如 “xxx.zip - 蓝奏云”）"""
    m = _TITLE_RE.search(html)
    if not m:
        return ""
    title = _html_unescape(m.group(1)).strip()
    for suffix in (" - 蓝奏云", "- 蓝奏云", " - 蓝奏云盘"):
        if title.endswith(suffix):
            title = title[:-len(suffix)].strip()
            break
    return title


def _looks_challenge(r: requests.Response) -> bool:
    ctype = r.headers.get("Content-Type", "").lower()
    return "html" in ctype and _CHALLENGE_MARK in r.text[:20000]


def solve_acw_sc_v2(html: str) -> Optional[str]:
    """从 acw_sc__v2 挑战页计算 cookie 值；不是挑战页返回 None。

    蓝奏云部分线路会下发 acw_sc__v2 挑战页（阿里云 WAF）：页面脚本用
    固定的字符置换表与密钥对 arg1 做本地计算后写入 cookie 并刷新。
    该计算完全确定，这里用纯 Python 复算，不需要浏览器。
    """
    m = _ARG1_RE.search(html or "")
    if not m:
        return None
    arg1 = m.group(1)
    pos = _ACW_POS
    pm = _ACW_POS_RE.search(html)
    if pm:
        try:
            parsed = tuple(int(x.strip(), 0)
                           for x in pm.group(1).split(",") if x.strip())
        except ValueError:
            parsed = ()
        if len(parsed) == len(arg1):
            pos = parsed
    if len(pos) != len(arg1):
        return None
    ordered = [""] * len(pos)
    for index, ch in enumerate(arg1):
        for slot, number in enumerate(pos):
            if number == index + 1:
                ordered[slot] = ch
    joined = "".join(ordered)
    limit = min(len(joined), len(_ACW_KEY))
    out = []
    for i in range(0, limit - 1, 2):
        out.append(f"{int(joined[i:i + 2], 16) ^ int(_ACW_KEY[i:i + 2], 16):02x}")
    return "".join(out) or None


def _set_acw_cookie(session: requests.Session, value: str, url: str) -> bool:
    host = urlparse(url).hostname
    if not host or not value:
        return False
    session.cookies.set(_CHALLENGE_MARK, value, domain=host, path="/")
    return True


def _request(session: requests.Session, method: str, url: str, *,
             timeout: int, retries: int, delay: float = 0.0,
             **kw) -> requests.Response:
    last: Optional[Exception] = None
    for attempt in range(1, retries + 1):
        try:
            r = None
            for _ in range(3):
                _throttle(session, delay)
                r = session.request(method, url, timeout=timeout, **kw)
                if not _looks_challenge(r):
                    break
                value = solve_acw_sc_v2(r.text)
                if not (value and _set_acw_cookie(session, value, r.url or url)):
                    break
            if _looks_challenge(r):
                raise ChallengeRequiredError(
                    "命中蓝奏云 acw_sc__v2 挑战页且自动求解失败（不是提取码问题）。"
                    "可先在浏览器打开一次该分享页，把 Cookie 通过 cookies= 传入；"
                    "必要时连同 X-... 校验头用 headers= 传入。"
                )
            r.raise_for_status()
            return r
        except (ExtractError, ImportError):
            raise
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


def _check(j: dict, action: str) -> dict:
    """蓝奏云成功码为 zt=1；兼容部分部署的 code=0/200（zt=0 是失败）"""
    msg = _first(j, "info", "msg", "message", "error", default="")
    if "zt" in j:
        ok = str(j["zt"]) in ("1", "True", "true")
        code = j["zt"]
    else:
        code = _first(j, "code", "status", default=0)
        ok = str(code) in ("0", "200", "True", "true")
    if not ok:
        raise ExtractError(f"{action}失败：zt/code={code}, info={msg}")
    return j


# ---------------------------------------------------------------------------
# 变量表 / 页面 data 块：蓝奏云的 JS 变量名随机（多次赋值取末次）
# ---------------------------------------------------------------------------

_VAR_RE = re.compile(
    r"(?:var\s+|let\s+|const\s+)?([A-Za-z_$][\w$]*)\s*=\s*['\"]([^'\"]*)['\"]\s*;"
)
_NUM_VAR_RE = re.compile(
    r"(?:var\s+|let\s+|const\s+)?([A-Za-z_$][\w$]*)\s*=\s*(-?\d+)\s*;"
)
_DATA_BLOCK_RE = re.compile(r"data\s*:\s*\{([^{}]{0,4000}?)\}", re.S)
_KV_RE = re.compile(
    r"['\"]?([A-Za-z_$][\w$]*)['\"]?\s*:\s*([^,}\n]+)"
)


def _var_table(html: str) -> dict:
    """收集页面里的 var xxx = '...' / 数字变量；重复赋值取末次"""
    table: dict = {}
    for name, value in _VAR_RE.findall(html):
        table[name] = value
    for name, value in _NUM_VAR_RE.findall(html):
        table.setdefault(name, value)
    return table


def _data_blocks(html: str) -> list:
    """返回所有 $.ajax({ data : { ... } }) 中的 data 字典"""
    out = []
    for block in _DATA_BLOCK_RE.findall(html):
        d = {}
        for key, raw in _KV_RE.findall(block):
            d[key] = raw.strip().rstrip(",").strip()
        if d:
            out.append(d)
    return out


def _resolve_value(raw: str, table: dict) -> Optional[str]:
    """data 块里的值可能是字面量、数字，也可能是随机命名的变量引用"""
    v = raw.strip().strip("'\"").strip()
    if not v:
        return None
    if v in table:
        return table[v]
    if re.fullmatch(r"[A-Za-z_$][\w$]*", v):
        return None                      # 变量没在页面里赋值，别把变量名当值
    return v


def _data_params(block: dict, table: dict) -> dict:
    out = {}
    for key, raw in block.items():
        value = _resolve_value(raw, table)
        if value is not None:
            out[key] = value
    return out


def _folder_params(html: str, password: Optional[str]) -> tuple:
    """从文件夹分享页提取 filemoreajax 的 endpoint 与参数模板"""
    table = _var_table(html)
    for block in _data_blocks(html):
        if "fid" not in block and "lx" not in block:
            continue
        params = _data_params(block, table)
        if "fid" not in params:
            continue
        m = re.search(r"url\s*:\s*['\"]([^'\"]*filemoreajax\.php[^'\"]*)['\"]", html, re.I)
        endpoint = m.group(1) if m else _API_FOLDER
        params.setdefault("lx", "2")
        params.setdefault("pg", "1")
        params.setdefault("rep", "0")
        params.setdefault("up", "1")
        params.setdefault("ls", "1")
        params["pwd"] = password or ""
        return endpoint, params
    raise ExtractError(
        "未能从文件夹分享页解析出 filemoreajax 参数（fid/t/k）。"
        "可能是页面结构更新、分享已失效，或命中了挑战页；"
        "也可先用浏览器打开一次再用 cookies= 复用会话。"
    )


def _list_folder(session: requests.Session, ref: _ShareRef, html: str, *,
                 timeout: int, retries: int, delay: float,
                 max_pages: int) -> list:
    """翻页取回文件夹内全部文件条目"""
    endpoint, params = _folder_params(html, ref.password)
    url = urljoin(ref.base + "/", endpoint)
    share_url = urljoin(ref.base + "/", "b" + ref.share_id)
    hdr = {"Referer": share_url, "X-Requested-With": "XMLHttpRequest",
           "Accept": "application/json, text/javascript, */*"}
    root = ref.base + "/"
    entries, pg = [], 1
    while pg <= max_pages:
        data = dict(params)
        data["pg"] = str(pg)
        r = _request(session, "POST", url, timeout=timeout, retries=retries,
                     delay=delay, data=data, headers=hdr)
        j = _check(_json(r), f"获取文件夹第 {pg} 页")
        text = _first(j, "text", "list", "filelist", default=[])
        if isinstance(text, dict):
            text = _first(text, "text", "list", "files", default=[])
        if not isinstance(text, list) or not text:
            break
        for it in text:
            if not isinstance(it, dict):
                continue
            fid = _first(it, "id", "file_id", "fid", "duan", "name")
            if fid is None:
                continue
            name = str(_first(it, "name_all", "name", "filename", default=str(fid)))
            entries.append({
                "name": name,
                "size": str(_first(it, "size", "size_all", default="")),
                "detail_url": urljoin(root, str(fid)),
            })
        if len(text) < _PAGE_SIZE:
            break
        pg += 1
    if not entries:
        raise ExtractError(
            "文件夹里没有解析到文件条目。若分享需要提取码，请传 password= 或 "
            "在链接里带 ?pwd=；也可检查提取码是否正确、分享是否失效。"
        )
    return entries


# ---------------------------------------------------------------------------
# 单文件详情页 -> ajaxm.php / ajaxfiles.php -> 临时直链
# ---------------------------------------------------------------------------

_SIGN_PATTERNS = (
    re.compile(r"action=downprocess&sign=([A-Za-z0-9_-]+?)&p=", re.I),
    re.compile(r"['\"]sign['\"]\s*:\s*['\"]([A-Za-z0-9_-]+)['\"]", re.I),
    re.compile(r"var\s+skdklds\s*=\s*['\"]([A-Za-z0-9_-]+)['\"]", re.I),
    re.compile(r"var\s+ajaxdata\s*=\s*['\"]([A-Za-z0-9_-]+)['\"]", re.I),
)
_SIGN_VAR_RE = re.compile(r"['\"]sign['\"]\s*:\s*([A-Za-z_$][\w$]*)", re.I)
_AJAX_URL_RE = re.compile(
    r"url\s*:\s*['\"]([^'\"]*ajax[a-z]*\.php[^'\"]*)['\"]", re.I
)
_AJAX_FILE_RE = re.compile(
    r"(['\"])([^'\"]*ajax[a-z]*\.php\?file=\d+[^'\"]*)\1", re.I
)
_FILE_ID_RE = re.compile(r"(ajax[a-z]*\.php\?file=\d+)", re.I)
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_IFRAME_FN_RE = re.compile(
    r"<iframe[^>]+src=['\"]([^'\"]*/fn\?[^'\"]+)['\"]", re.I
)


def _sign_candidates(html: str, table: dict) -> list:
    """按页面脚本的各种写法收集 sign 候选；新版 vkjxld+hyggid 拼接兜底"""
    out: list = []

    def add(v: Optional[str]) -> None:
        if v and v not in out:
            out.append(v)

    # 优先用 action=downprocess 的 data 块里的 sign 字段（可能引用变量）
    for block in _data_blocks(html):
        if "action" in block and "downprocess" in str(block.get("action")):
            add(_resolve_value(block.get("sign", ""), table))
    for pat in _SIGN_PATTERNS:
        for v in pat.findall(html):
            add(v)
    for name in _SIGN_VAR_RE.findall(html):
        add(table.get(name))
    if "vkjxld" in table and "hyggid" in table:
        add(table["vkjxld"] + table["hyggid"])
    return out


def _ajax_endpoint(html: str) -> Optional[str]:
    m = _AJAX_URL_RE.search(html)
    if m:
        return m.group(1)
    m = _AJAX_FILE_RE.search(html)
    if m:
        return m.group(2)
    m = _FILE_ID_RE.search(html)
    if m:
        path = m.group(1)
        return path if path.startswith("/") else "/" + path
    return None


def _ajax_payload(html: str, table: dict, sign: str,
                  password: Optional[str]) -> dict:
    """action/sign/ves/p + 页面里出现的 signs/websign/kd 等可选字段"""
    data: dict = {"action": "downprocess", "sign": sign, "ves": "1"}
    for block in _data_blocks(html):
        if "action" not in block or "downprocess" not in str(block.get("action")):
            continue
        for key in ("signs", "websign", "websignkey", "kd", "ves", "p", "webpage"):
            if key not in data and key in block:
                v = _resolve_value(block[key], table)
                if v is not None:
                    data[key] = v
    if password:
        data["p"] = password
    return data


def _direct_from_payload(j: dict, base: str) -> str:
    dom = _first(j, "dom", "domain", "host", "url_prefix")
    tail = _first(j, "url", "link", "downurl", "downUrl", "path")
    if not dom or not tail:
        raise ExtractError(f"直链响应缺少 dom/url 字段：{str(j)[:300]}")
    link = str(dom).rstrip("/") + "/file/" + str(tail).lstrip("/")
    if not link.startswith(("http://", "https://")):
        link = urljoin(base + "/", link)
    return link


def _resolve_redirect(session: requests.Session, url: str, *,
                      timeout: int, delay: float) -> str:
    """可选：取 302 Location 得到最终 CDN 地址；不读取响应体、不下载文件"""
    hdr = {"Referer": url, "Accept": "*/*"}
    try:
        r = _request(session, "HEAD", url, timeout=timeout, retries=1,
                     delay=delay, allow_redirects=False, headers=hdr)
        r.close()
        loc = r.headers.get("Location")
    except ExtractError:
        return url
    if not loc:
        return url
    real = urljoin(url, loc)
    # 去掉可能泄露服务端信息的 pid 参数
    p = urlparse(real)
    if "pid=" in (p.query or ""):
        qs = "&".join(x for x in p.query.split("&") if not x.startswith("pid="))
        real = p._replace(query=qs).geturl()
    return real


def _file_direct(session: requests.Session, detail_url: str, *,
                 ref: _ShareRef, timeout: int, retries: int, delay: float,
                 resolve: bool) -> tuple:
    r = _request(session, "GET", detail_url, timeout=timeout, retries=retries,
                 delay=delay)
    html = _html(r)
    page_title = _page_title(html)
    referer = r.url

    # 老版结构：正文塞在 <iframe src="/fn?..."> 里，sign 在第二页
    m = _IFRAME_FN_RE.search(html)
    if m:
        fn = urljoin(referer, m.group(1))
        r2 = _request(session, "GET", fn, timeout=timeout, retries=retries,
                      delay=delay, headers={"Referer": referer})
        html = _html(r2)
        referer = r2.url

    table = _var_table(html)
    endpoint = _ajax_endpoint(html)
    signs = _sign_candidates(html, table)
    if not endpoint or not signs:
        raise ExtractError(
            f"未能从详情页解析出 ajax*.php 路径或 sign：{detail_url}。"
            "可能是页面结构更新、文件取消分享，或命中挑战页；"
            "可先用浏览器打开一次再用 cookies= 复用会话。"
        )
    url = urljoin(referer, endpoint)
    hdr = {"Referer": referer, "X-Requested-With": "XMLHttpRequest",
           "Accept": "application/json, text/javascript, */*"}

    last: Optional[Exception] = None
    for sign in signs:
        payload = _ajax_payload(html, table, sign, ref.password)
        try:
            r3 = _request(session, "POST", url, timeout=timeout, retries=1,
                          delay=delay, data=payload, headers=hdr)
            j = _check(_json(r3), "创建下载会话")
            link = _direct_from_payload(j, ref.base)
            inf = _first(j, "inf", "name", "filename", "name_all", default="")
            name = str(inf).strip() if inf not in (None, 0, "") else ""
            if not name or name == "0":
                name = page_title
            return ((_resolve_redirect(session, link, timeout=timeout, delay=delay)
                     if resolve else link), name)
        except ChallengeRequiredError:
            raise
        except ExtractError as e:
            last = e
            continue
    raise ExtractError(
        f"所有 sign 候选均未换出直链：{detail_url}；最后一次错误：{last}。"
        "若分享有提取码，请确认 password= 正确。"
    )


# ---------------------------------------------------------------------------
# 分卷识别、排序与连续性校验
# ---------------------------------------------------------------------------

def _volume_index(name: str, pattern: Optional[str]) -> Optional[int]:
    if pattern:
        m = re.search(pattern, name, re.I)
        if not m:
            return None
        groups = [g for g in m.groups() if g and g.isdigit()]
        return int(groups[0]) if groups else 0
    for pat in _VOL_INDEX_PATTERNS:
        m = pat.search(name)
        if m:
            try:
                return int(m.group(1))
            except (TypeError, ValueError):
                return None
    return None


def _sort_volumes(entries: list, *, pattern: Optional[str],
                  strict: bool, include_all: bool) -> list:
    picked = []
    for e in entries:
        idx = _volume_index(e["name"], pattern)
        if idx is None:
            if include_all:
                idx = 0
            else:
                continue
        picked.append({**e, "index": idx})
    if not picked and not include_all:
        raise ExtractError(
            "没有识别到分卷文件（.001 / _1.zip / part1.rar 等）。"
            "可传 pattern= 自定义文件名正则，或 include_all=True 取回全部文件。"
        )
    # 分卷按卷号升序；无卷号的说明文件排最后，同号按名称稳定排序
    picked.sort(key=lambda e: (e["index"] == 0, e["index"], e["name"]))
    indices = [e["index"] for e in picked if e["index"] > 0]
    if strict and indices:
        dedup = sorted(set(indices))
        missing = [n for n in range(dedup[0], dedup[-1] + 1) if n not in dedup]
        dup = [n for n in dedup if indices.count(n) > 1]
        if missing or dup:
            raise VolumeOrderError(
                f"分卷编号异常：缺失 {missing or '无'}，重复 {dup or '无'}；"
                f"已识别 {len(indices)} 卷（{dedup[0]}~{dedup[-1]}）。"
                "分卷是缺一卷全废的结构，请核对文件夹内容或放宽 strict=False。"
            )
    return picked


# ---------------------------------------------------------------------------
# 对外接口
# ---------------------------------------------------------------------------

def get_volumes(share_url: str, password: Optional[str] = None, *,
                base: Optional[str] = None, timeout: int = 20,
                retries: int = 3, cookies: Any = None,
                headers: Optional[dict] = None, pattern: Optional[str] = None,
                strict: bool = True, resolve: bool = False,
                delay: float = 1.0, max_pages: int = 100,
                include_all: bool = False) -> list:
    """列全分卷并返回 list[Volume]（含卷号、文件名、体积、详情页、直链）。

    参数：
        share_url    蓝奏云分享链接，文件夹 /b<id> 或单文件 /<id>
        password     提取码；也可写在链接 ?pwd= 里
        base         可选，覆盖站点域名（默认从链接推断）
        timeout      单次请求超时秒数
        retries      失败重试次数（带指数退避）
        cookies      可选，额外 Cookie；一般无需传入（acw_sc__v2 挑战会自动
                     求解），dict 或原始 Cookie 字符串
        headers      可选，额外请求头 dict，可覆盖默认头
        pattern      可选，自定义分卷文件名正则；第一个数字捕获组作为卷号
        strict       True 时校验分卷编号连续且无重复（缺卷抛 VolumeOrderError）
        resolve      True 时额外取一次 302 Location，返回最终 CDN 直链
        delay        相邻请求最小间隔秒数（默认 1.0，降低触发风控概率）
        max_pages    文件夹最多翻页数
        include_all  True 时不做分卷筛选，返回文件夹内全部文件

    抛出 ExtractError / ChallengeRequiredError / VolumeOrderError。
    """
    ref = _parse_share(share_url, password)
    if base:
        ref = _ShareRef(base=base.rstrip("/"), share_id=ref.share_id,
                        password=ref.password, kind=ref.kind)
    session = _build_session(ref, cookies=cookies, headers=headers)

    if ref.kind == "folder":
        page = urljoin(ref.base + "/", "b" + ref.share_id)
        r = _request(session, "GET", page, timeout=timeout, retries=retries,
                     delay=delay)
        entries = _list_folder(session, ref, _html(r), timeout=timeout,
                               retries=retries, delay=delay,
                               max_pages=max_pages)
    else:
        entries = [{
            "name": "", "size": "",
            "detail_url": urljoin(ref.base + "/", ref.share_id),
        }]

    picked = _sort_volumes(entries, pattern=pattern, strict=strict,
                           include_all=include_all or ref.kind == "file")
    out = []
    for e in picked:
        link, inf = _file_direct(session, e["detail_url"], ref=ref,
                                 timeout=timeout, retries=retries,
                                 delay=delay, resolve=resolve)
        out.append(Volume(index=e["index"], name=e["name"] or inf, size=e["size"],
                          detail_url=e["detail_url"], direct_url=link))
    return out


def _solve_download_verify(session: requests.Session, page_url: str,
                           text: str, *, timeout: int) -> str:
    """处理蓝奏 CDN 的“系统发现您的网络异常”验证页，返回验证后的地址"""
    m_file = re.search(r"['\"]file['\"]\s*:\s*['\"]([^'\"]+)['\"]", text)
    m_sign = re.search(r"['\"]sign['\"]\s*:\s*['\"]([^'\"]+)['\"]", text)
    if not (m_file and m_sign):
        raise ExtractError("蓝奏云下载验证页缺少 file/sign 参数")
    ajax_url = urljoin(page_url, "ajax.php")
    headers = {"Referer": page_url, "X-Requested-With": "XMLHttpRequest"}
    last: Optional[Exception] = None
    for el in (2, 1, 3):
        try:
            rr = session.post(ajax_url, data={"file": m_file.group(1),
                                              "sign": m_sign.group(1),
                                              "el": el},
                              headers=headers, timeout=timeout)
            j = _json(rr)
        except ExtractError as e:
            last = e
            continue
        link = str(j.get("url") or "")
        if str(j.get("zt")) == "1" and link and "SignError" not in link:
            return urljoin(page_url, link)
        last = ExtractError(f"el={el} 返回：{str(j)[:120]}")
    raise ExtractError(
        "蓝奏云网络异常验证未能自动通过，请在浏览器打开下载链接完成验证后重试"
        + (f"（{last}）" if last else "")
    )


def prepare_download(url: str, *, timeout: int = 20,
                     user_agent: Optional[str] = None,
                     cookies: Any = None,
                     headers: Optional[dict] = None) -> tuple:
    """探测文件直链：自动通过 acw_sc__v2 挑战与 302 跳转。

    只读取响应头和少量 HTML 判断页面类型，不下载文件内容；返回
    (最终直链, cookies_dict)，后续请求该直链时应携带返回的 cookies。
    """
    url = (url or "").strip()
    if not url.startswith(("http://", "https://")):
        raise ExtractError(f"无效的下载直链：{url[:120]}")
    session = requests.Session()
    session.headers.update({
        "User-Agent": user_agent or _UA,
        "Accept": "*/*",
        "Accept-Language": "zh-CN,zh;q=0.9",
    })
    if cookies:
        if isinstance(cookies, str):
            session.headers["Cookie"] = cookies
        elif isinstance(cookies, dict):
            session.cookies.update(cookies)
        else:
            raise ExtractError("cookies 需为 dict 或原始 Cookie 字符串")
    if headers:
        session.headers.update(headers)

    current = url
    for _ in range(8):
        try:
            r = session.get(current, timeout=timeout, stream=True,
                            allow_redirects=False)
        except requests.RequestException as e:
            raise ExtractError(f"探测下载直链失败：{e}") from e
        try:
            loc = r.headers.get("Location")
            if r.status_code in (301, 302, 303, 307, 308) and loc:
                current = urljoin(current, loc)
                continue
            ctype = (r.headers.get("Content-Type") or "").lower()
            text = ""
            if "html" in ctype:
                raw = bytearray()
                for chunk in r.iter_content(8192):
                    raw.extend(chunk)
                    if len(raw) >= 32768:
                        break
                text = raw.decode("utf-8", "ignore")
            if _CHALLENGE_MARK in text[:20000] and _ARG1_RE.search(text):
                value = solve_acw_sc_v2(text)
                if not (value and _set_acw_cookie(session, value,
                                                  r.url or current)):
                    raise ChallengeRequiredError(
                        "下载直链命中 acw_sc__v2 挑战页且自动求解失败，"
                        "可通过 cookies= 传入浏览器中已通过的 Cookie"
                    )
                continue
            if "down_r" in text and "ajax.php" in text:
                current = _solve_download_verify(session, r.url or current,
                                                 text, timeout=timeout)
                continue
            if r.status_code >= 400:
                raise ExtractError(f"下载直链返回 HTTP {r.status_code}")
            return current, {c.name: c.value for c in session.cookies}
        finally:
            r.close()
    raise ExtractError("探测下载直链失败：挑战或跳转次数过多")


def get_volume_links(share_url: str, password: Optional[str] = None, **kw) -> list:
    """解析分享链接，返回按卷号升序排列的所有分卷直链 list[str]。

    kw 全部传给 get_volumes（见其参数说明）。直链带签名、会过期，拿到后
    尽快使用；本库不下载文件、不落盘。
    """
    return [v.direct_url for v in get_volumes(share_url, password, **kw)]
