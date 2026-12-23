#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""LANChat 下载层：后台解析分享链接、下载并解压内置 CS1.6。

链接优先级：config.toml 的 [cs] archive_url 为 http/https 直链时直接使用；
否则调用 lanzou_extract.get_volumes() 解析蓝奏云分享，按解析顺序把多分卷
本地重编号为 <archive_name>.001/.002/... 后依次下载、连续解压。
所有操作在工作线程中执行，状态通过 get_status() 供 UI 轮询。
"""
import locale
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request

_CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0
DEFAULT_THREADS = 8
MIN_PARALLEL_SIZE = 1 << 20
_READ_CHUNK = 1 << 16
_CONTENT_RANGE_RE = re.compile(r"bytes\s+0-0/(\d+)", re.I)
_SIZE_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*([KMGTP]?)i?B?\s*$", re.I)
_SIZE_UNITS = {"": 1, "K": 1 << 10, "M": 1 << 20, "G": 1 << 30,
               "T": 1 << 40, "P": 1 << 50}
_VOLUME_TAIL_RE = re.compile(r"\.[0-9]{3}$")


class _RangeUnsupported(Exception):
    pass


class DownloadCancelled(Exception):
    """用户取消了 CS1.6 的下载或解压"""


def _remove_path(path):
    """删除文件或目录，忽略不存在和权限错误"""
    if os.path.isdir(path):
        shutil.rmtree(path, ignore_errors=True)
        return
    try:
        os.chmod(path, 0o666)          # 清掉只读，保证能删掉
    except OSError:
        pass
    try:
        os.remove(path)
    except OSError:
        pass


def _parse_size(text):
    """把蓝奏云返回的体积字符串（如 "90.0 M"）换算成字节，无法识别时返回 0"""
    if text is None:
        return 0
    s = str(text).strip().replace(",", "")
    m = _SIZE_RE.match(s)
    if not m:
        return 0
    try:
        value = float(m.group(1))
    except ValueError:
        return 0
    unit = _SIZE_UNITS.get(m.group(2).upper(), 1)
    return max(0, int(value * unit))


def _extract_command(archive, stage, multi_volume=False):
    """优先用 7z，单文件没有 7z 时退回 Windows 自带的 tar（bsdtar）。

    多分卷压缩包必须由 7-Zip 连续解压，找不到 7z 时返回 None 由调用方报错，
    不能退到 bsdtar，避免静默解坏。
    """
    for name in ("7z.exe", "7za.exe", "7zr.exe", "7zz.exe",
                 "7z", "7za", "7zr", "7zz"):
        exe = shutil.which(name)
        if exe:
            return [exe, "x", archive, "-o" + stage, "-y", "-bso0", "-bsp0"]
    if multi_volume:
        return None
    tar = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                       "System32", "tar.exe")
    if not os.path.isfile(tar):
        tar = shutil.which("tar")
    if tar:
        return [tar, "-xf", archive, "-C", stage]
    return None


def _run_extractor(cmd, cancel=None):
    """执行解压命令；取消时结束子进程并抛 DownloadCancelled"""
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            creationflags=_CREATE_NO_WINDOW)
    err = b""
    while True:
        try:
            _out, err = proc.communicate(timeout=0.2)
            break
        except subprocess.TimeoutExpired:
            if cancel is not None and cancel.is_set():
                proc.kill()
                proc.communicate()
                raise DownloadCancelled()
    if proc.returncode != 0:
        msg = err.decode(locale.getpreferredencoding(False), "replace").strip()
        raise OSError("解压失败" + (f"：{msg[:300]}" if msg else "（解压工具返回错误）"))


def _merge_tree(src, dst):
    """把 src 下的内容移到 dst（同一磁盘），返回文件数"""
    count = 0
    os.makedirs(dst, exist_ok=True)
    for name in os.listdir(src):
        s = os.path.join(src, name)
        d = os.path.join(dst, name)
        if os.path.isdir(s):
            count += _merge_tree(s, d)
        else:
            if os.path.exists(d):
                try:
                    os.chmod(d, 0o666)
                except OSError:
                    pass
            os.replace(s, d)
            count += 1
    return count


def _cookie_header(cookies):
    """把 dict / 原始字符串形式的 Cookie 规范成请求头值"""
    if not cookies:
        return None
    if isinstance(cookies, str):
        return cookies.strip() or None
    if isinstance(cookies, dict):
        text = "; ".join(f"{k}={v}" for k, v in cookies.items() if k)
        return text or None
    return None


def _request_headers(user_agent, cookies=None, extra=None):
    headers = {"User-Agent": user_agent}
    cookie = _cookie_header(cookies)
    if cookie:
        headers["Cookie"] = cookie
    if extra:
        headers.update(extra)
    return headers


def _prepare_download(url, user_agent="LANCHAT-V5"):
    """探测直链：自动通过蓝奏云 acw_sc__v2 挑战与跳转，返回 (直链, cookies)"""
    try:
        from lanzou_extract import prepare_download
    except ImportError:
        return url, None
    return prepare_download(url, user_agent=user_agent)


def _download_single(url, dest, progress=None, cancel=None,
                     user_agent="LANCHAT-V5", cookies=None):
    if cancel is not None and cancel.is_set():
        raise DownloadCancelled()
    req = urllib.request.Request(
        url, headers=_request_headers(user_agent, cookies))
    done = 0
    with urllib.request.urlopen(req, timeout=30) as resp, open(dest, "wb") as f:
        total = int(resp.headers.get("Content-Length") or 0)
        # read1 有多少读多少，取消后能立刻响应，不必等满一个缓冲区
        read = getattr(resp, "read1", resp.read)
        while True:
            if cancel is not None and cancel.is_set():
                raise DownloadCancelled()
            chunk = read(_READ_CHUNK)
            if not chunk:
                break
            f.write(chunk)
            done += len(chunk)
            if progress is not None:
                progress(done, total)
    if total and done < total:
        raise OSError(f"下载不完整：只收到 {done}/{total} 字节")
    return done


def _probe_total_size(url, user_agent, cookies=None):
    """用 Range: bytes=0-0 探测服务器是否支持分段下载，返回文件总大小。"""
    req = urllib.request.Request(
        url, headers=_request_headers(user_agent, cookies,
                                      {"Range": "bytes=0-0"}))
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            status = getattr(resp, "status", None) or resp.getcode()
            if status != 206:
                return None
            header = (resp.headers.get("Content-Range") or "").strip()
            m = _CONTENT_RANGE_RE.match(header)
            if m:
                total = int(m.group(1))
                return total if total > 0 else None
    except Exception:
        return None
    return None


def _download_parallel(url, dest, total, progress=None, cancel=None,
                       user_agent="LANCHAT-V5", threads=DEFAULT_THREADS,
                       cookies=None):
    if cancel is not None and cancel.is_set():
        raise DownloadCancelled()
    threads = max(2, min(int(threads), 16))
    chunk_size = max(1 << 20, (total + threads * 4 - 1) // (threads * 4))
    segments = queue.Queue()
    start = 0
    while start < total:
        end = min(total, start + chunk_size) - 1
        segments.put((start, end))
        start = end + 1

    with open(dest, "wb") as f:
        f.truncate(total)

    done = 0
    done_lock = threading.Lock()
    file_lock = threading.Lock()
    stop = threading.Event()
    errors = []
    errors_lock = threading.Lock()

    def report_error(exc):
        with errors_lock:
            errors.append(exc)
        stop.set()

    def worker(file_obj):
        nonlocal done
        retries = 0
        while not stop.is_set():
            if cancel is not None and cancel.is_set():
                report_error(DownloadCancelled())
                return
            try:
                seg_start, seg_end = segments.get_nowait()
            except queue.Empty:
                return
            pos = seg_start
            while pos <= seg_end:
                if stop.is_set():
                    return
                if cancel is not None and cancel.is_set():
                    report_error(DownloadCancelled())
                    return
                try:
                    req = urllib.request.Request(
                        url, headers=_request_headers(
                            user_agent, cookies,
                            {"Range": f"bytes={pos}-{seg_end}"}))
                    with urllib.request.urlopen(req, timeout=30) as resp:
                        status = getattr(resp, "status", None) or resp.getcode()
                        if status != 206:
                            raise _RangeUnsupported()
                        read = getattr(resp, "read1", resp.read)
                        remaining = seg_end - pos + 1
                        while remaining > 0:
                            if stop.is_set():
                                return
                            if cancel is not None and cancel.is_set():
                                report_error(DownloadCancelled())
                                return
                            chunk = read(min(_READ_CHUNK, remaining))
                            if not chunk:
                                raise OSError("下载连接提前中断")
                            with file_lock:
                                file_obj.seek(pos)
                                file_obj.write(chunk)
                            n = len(chunk)
                            pos += n
                            remaining -= n
                            retries = 0
                            with done_lock:
                                done += n
                                current = done
                                if progress is not None:
                                    progress(current, total)
                except _RangeUnsupported:
                    report_error(_RangeUnsupported())
                    return
                except Exception as e:
                    if stop.is_set():
                        return
                    retries += 1
                    if retries >= 4:
                        report_error(e)
                        return
                    time.sleep(min(1.0, 0.25 * retries))

    workers = []
    with open(dest, "r+b") as file_obj:
        for i in range(threads):
            t = threading.Thread(target=worker, args=(file_obj,), daemon=True,
                                 name=f"cs-download-{i + 1}")
            workers.append(t)
        for t in workers:
            t.start()
        try:
            for t in workers:
                t.join()
        finally:
            stop.set()
            for t in workers:
                if t.is_alive():
                    t.join(timeout=1.0)

    if cancel is not None and cancel.is_set():
        raise DownloadCancelled()
    with errors_lock:
        errs = list(errors)
    for e in errs:
        if isinstance(e, DownloadCancelled):
            raise e
    for e in errs:
        if isinstance(e, _RangeUnsupported):
            raise e
    if errs:
        raise errs[0]
    with done_lock:
        final_done = done
    if final_done < total:
        raise OSError(f"下载不完整：只收到 {final_done}/{total} 字节")
    return final_done


def download_archive(url, dest, progress=None, cancel=None,
                     user_agent="LANCHAT-V5", threads=DEFAULT_THREADS,
                     cookies=None):
    """下载单个文件到 dest；progress(已下载字节数, 总字节数)，取消时抛 DownloadCancelled。

    服务器支持 Range 时使用多线程分段下载；否则自动回退到单线程下载。
    并行失败回退单线程时用峰值保护，避免进度条回退。
    cookies 为可选 Cookie dict/字符串，随每次请求一起发送。
    """
    if cancel is not None and cancel.is_set():
        raise DownloadCancelled()
    peak = [0]

    def emit(done, total):
        if progress is None:
            return
        if done < peak[0]:
            done = peak[0]
        else:
            peak[0] = done
        progress(done, total)

    if threads and threads > 1:
        total = _probe_total_size(url, user_agent, cookies)
        if cancel is not None and cancel.is_set():
            raise DownloadCancelled()
        if total and total >= MIN_PARALLEL_SIZE:
            try:
                return _download_parallel(url, dest, total, emit, cancel,
                                          user_agent, threads, cookies)
            except DownloadCancelled:
                raise
            except Exception:
                _remove_path(dest)
                if cancel is not None and cancel.is_set():
                    raise DownloadCancelled()
    return _download_single(url, dest, emit, cancel, user_agent, cookies)


def _entry_parts(entry):
    """从 (直链, 卷号, 文件名, 体积提示) / Volume / dict 中取出字段"""
    if isinstance(entry, dict):
        url = entry.get("direct_url") or entry.get("url") or ""
        index = entry.get("index") or 0
        name = entry.get("name") or ""
        size = entry.get("size") or ""
    elif isinstance(entry, (tuple, list)):
        url = entry[0] if len(entry) > 0 else ""
        index = entry[1] if len(entry) > 1 else 0
        name = entry[2] if len(entry) > 2 else ""
        size = entry[3] if len(entry) > 3 else ""
    else:
        url = getattr(entry, "direct_url", "") or ""
        index = getattr(entry, "index", 0) or 0
        name = getattr(entry, "name", "") or ""
        size = getattr(entry, "size", "") or ""
    return str(url).strip(), index, str(name), str(size)


def download_archives(entries, dest_paths, progress=None, cancel=None,
                      user_agent="LANCHAT-V5", threads=DEFAULT_THREADS):
    """按解析顺序逐卷下载，并把各卷进度合并为一条累计进度。

    entries     [(直链, 卷号, 文件名, 体积提示), ...]（也接受 Volume）
    dest_paths  与 entries 等长的本地路径列表；也可传单个基准路径，多卷时
                自动展开为 <base>.001/.002/...
    progress    回调 progress(累计已下载字节数, 累计总字节数)
    返回累计下载的总字节数。
    """
    entries = list(entries or [])
    if not entries:
        raise OSError("没有可下载的分卷")
    if isinstance(dest_paths, (str, bytes, os.PathLike)):
        base = os.fsdecode(dest_paths)
        if len(entries) == 1:
            paths = [base]
        else:
            paths = [f"{base}.{i:03d}" for i in range(1, len(entries) + 1)]
    else:
        paths = [os.fsdecode(p) for p in dest_paths]
    if len(paths) != len(entries):
        raise ValueError("分卷数量与目标路径数量不一致")
    if cancel is not None and cancel.is_set():
        raise DownloadCancelled()

    parts = [_entry_parts(e) for e in entries]
    for url, _index, _name, _size in parts:
        if not url:
            raise OSError("分卷下载直链为空")

    prepared = []
    for url, index, name, hint in parts:
        final_url, cookies = _prepare_download(url, user_agent)
        if cancel is not None and cancel.is_set():
            raise DownloadCancelled()
        prepared.append((final_url, cookies, index, name, hint))

    total_sizes = []
    for url, cookies, _index, _name, hint in prepared:
        probed = _probe_total_size(url, user_agent, cookies)
        if cancel is not None and cancel.is_set():
            raise DownloadCancelled()
        total_sizes.append(int(probed) if probed else _parse_size(hint))

    supplied_total = sum(total_sizes)
    if progress is not None:
        progress(0, supplied_total)

    completed = 0
    peak_done = 0
    peak_total = supplied_total

    for i, ((url, cookies, _index, _name, _hint), dest) in enumerate(
            zip(prepared, paths)):
        base_done = completed

        def on_piece(done, total, i=i, base_done=base_done):
            nonlocal peak_done, peak_total
            if total and total > 0:
                total_sizes[i] = int(total)
            cur = base_done + int(done or 0)
            total_now = sum(total_sizes)
            if cur > total_now:
                total_now = cur
            if cur < peak_done:
                cur = peak_done
            else:
                peak_done = cur
            if total_now < peak_total:
                total_now = peak_total
            else:
                peak_total = total_now
            if progress is not None:
                progress(cur, total_now)

        downloaded = download_archive(url, dest, on_piece, cancel,
                                      user_agent, threads, cookies)
        completed += int(downloaded or 0)

    if progress is not None:
        final_total = max(peak_total, completed)
        progress(max(peak_done, completed), final_total)
    return completed


class CSDownloader:
    """内置 CS1.6 后台下载/解压管理器。"""

    ACTIVE_STATES = ("resolving", "downloading", "extracting")

    def __init__(self, base_dir, *, archive_url="", archive_name="CS1_6.7z",
                 dir_name="CS1_6",
                 exe_names=("!!启动游戏.exe", "cs1.6.exe", "hl.exe"),
                 stamp_name=".extracted", magic="LANCHAT-V5",
                 share_url="", share_password="", resolve_kw=None):
        self.base_dir = base_dir
        self.archive_url = (archive_url or "").strip()
        self.archive_name = archive_name
        self.dir_name = dir_name
        self.exe_names = tuple(exe_names)
        self.stamp_name = stamp_name
        self.magic = magic
        self.share_url = (share_url or "").strip()
        self.share_password = str(share_password or "")
        self.resolve_kw = dict(resolve_kw or {})

        self.cs_dir = os.path.join(base_dir, dir_name)
        self.archive_path = os.path.join(base_dir, archive_name)
        self.stage_dir = self.cs_dir + ".part"
        self._volume_paths = []

        self._cancel = threading.Event()
        self._state_lock = threading.Lock()
        self._start_lock = threading.Lock()
        self._thread = None
        self._running = False
        self._status = {
            "state": "idle",
            "done": 0,
            "total": 0,
            "percent": None,
            "path": None,
            "error": None,
            "volumes": 0,
            "updated": time.time(),
        }
        path = self.exe_path()
        if path:
            self._status.update(state="done", path=path, percent=100)

    # ------------------------- 状态与路径查询 -------------------------
    def exe_path(self):
        """返回内置 CS1.6 启动程序的完整路径；未下载或缺失时返回 None"""
        for name in self.exe_names:
            p = os.path.join(self.cs_dir, name)
            if os.path.isfile(p):
                return p
        return None

    def is_ready(self):
        return os.path.isfile(os.path.join(self.cs_dir, self.stamp_name)) and \
            self.exe_path() is not None

    def is_active(self):
        with self._start_lock:
            return self._running

    def get_status(self):
        with self._state_lock:
            snap = dict(self._status)
        snap["active"] = self.is_active()
        return snap

    def _update(self, **fields):
        with self._state_lock:
            self._status.update(fields)
            self._status["updated"] = time.time()

    def _update_progress(self, done, total):
        percent = min(100.0, done * 100.0 / total) if total else None
        self._update(done=done, total=total, percent=percent)

    # ------------------------- 启停控制 -------------------------
    def start(self):
        """确保后台下载已启动；已有启动程序或正在运行时不重复启动。"""
        with self._start_lock:
            if self._running:
                return False
            path = self.exe_path()
            if path:
                self._update(state="done", path=path, percent=100)
                return False
            self._cancel.clear()
            self._running = True
            self._update(
                state="downloading" if self._is_http_url(self.archive_url)
                else "resolving",
                done=0, total=0, percent=None, error=None, path=None,
                volumes=0,
            )
            self._thread = threading.Thread(target=self._run, daemon=True,
                                            name="cs-downloader")
            self._thread.start()
            return True

    def cancel(self):
        self._cancel.set()

    def wait(self, timeout=None):
        with self._start_lock:
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)

    def cleanup_residue(self):
        """删除下载的压缩包（含分卷）和解压中转目录等残留"""
        for path in list(self._volume_paths):
            _remove_path(path)
        self._volume_paths = []
        _remove_path(self.archive_path)
        _remove_path(self.stage_dir)
        archive_dir = os.path.dirname(self.archive_path) or self.base_dir
        archive_base = os.path.basename(self.archive_path)
        pattern = re.compile(re.escape(archive_base) + r"\.[0-9][0-9][0-9]$")
        try:
            names = os.listdir(archive_dir)
        except OSError:
            return
        for name in names:
            if pattern.match(name):
                _remove_path(os.path.join(archive_dir, name))

    # ------------------------- 后台工作线程 -------------------------
    @staticmethod
    def _is_http_url(url):
        return isinstance(url, str) and url.strip().lower().startswith(
            ("http://", "https://"))

    def _check_cancel(self):
        if self._cancel.is_set():
            raise DownloadCancelled()

    @staticmethod
    def _volume_tuple(volume):
        if isinstance(volume, dict):
            url = volume.get("direct_url") or volume.get("url") or ""
            index = volume.get("index") or 0
            name = volume.get("name") or ""
            size = volume.get("size") or ""
        elif isinstance(volume, (tuple, list)):
            url = volume[0] if len(volume) > 0 else ""
            index = volume[1] if len(volume) > 1 else 0
            name = volume[2] if len(volume) > 2 else ""
            size = volume[3] if len(volume) > 3 else ""
        else:
            url = getattr(volume, "direct_url", "") or ""
            index = getattr(volume, "index", 0) or 0
            name = getattr(volume, "name", "") or ""
            size = getattr(volume, "size", "") or ""
        return str(url).strip(), index, str(name), str(size)

    def _resolve_volumes(self):
        """返回 [(直链, 卷号, 文件名, 体积提示), ...]。

        archive_url 为 http/https 直链时走原单文件优先级，不碰解析层；
        否则调用 lanzou_extract.get_volumes() 解析蓝奏云分享，解析层的
        ExtractError 等异常不包装直接冒泡，便于 UI 展示具体原因。
        """
        if self._is_http_url(self.archive_url):
            return [(self.archive_url, 0, self.archive_name, "")]
        self._update(state="resolving")
        if not self.share_url:
            raise OSError(
                "未配置 CS1.6 下载链接：请在 config.toml 的 [cs] 段填写 "
                "archive_url（http/https 直链）或 share_url（蓝奏云分享链接）"
            )
        from lanzou_extract import get_volumes
        volumes = get_volumes(self.share_url, self.share_password or None,
                              **self.resolve_kw)
        if not volumes:
            raise OSError("未从蓝奏云分享链接解析到任何文件")
        entries = []
        for volume in volumes:
            url, index, name, size = self._volume_tuple(volume)
            if not self._is_http_url(url):
                raise OSError("未从蓝奏云解析到有效的文件下载直链")
            entries.append((url, index, name, size))
        return entries

    def _local_volume_paths(self, entries):
        """不看远端文件名，按解析顺序重编号：多卷生成 <archive_name>.001/.002/..."""
        if len(entries) == 1:
            return [self.archive_path]
        return [f"{self.archive_path}.{i:03d}"
                for i in range(1, len(entries) + 1)]

    def extract_archive(self, archive, cancel=None):
        """把下载好的压缩包解压到 cs_dir，返回启动程序路径；取消或失败时清掉残留并抛异常

        多分卷时 archive 传首卷（.001），7-Zip 会自动接上同目录的后续分卷。
        """
        multi_volume = bool(_VOLUME_TAIL_RE.search(archive or "")) or \
            len(self._volume_paths) > 1
        cmd = _extract_command(archive, self.stage_dir, multi_volume)
        if cmd is None:
            if multi_volume:
                raise OSError("多分卷压缩包需要 7z 解压（未找到 7z/7za/7zr/7zz）")
            raise OSError("未找到可用的解压工具（需要 7z，或 Windows 自带的 tar）")

        _remove_path(self.stage_dir)
        os.makedirs(self.stage_dir, exist_ok=True)
        created_dir = not os.path.isdir(self.cs_dir)
        try:
            _run_extractor(cmd, cancel)
            root_dir = self.stage_dir
            # 压缩包里可能套了一层 CS1_6 目录，也可能直接是 cstrike/valve 等
            for name in os.listdir(root_dir):
                candidate = os.path.join(root_dir, name)
                if os.path.isdir(candidate) and (
                        name.lower() == self.dir_name.lower()
                        or os.path.isdir(os.path.join(candidate, "cstrike"))):
                    root_dir = candidate
                    break
            count = _merge_tree(root_dir, self.cs_dir)
            if self.exe_path() is None:
                raise OSError("压缩包里没有找到 CS 启动程序（" +
                              " / ".join(self.exe_names) + "）")
            # 全部解压成功后才写标记，之后启动不再重复下载
            with open(os.path.join(self.cs_dir, self.stamp_name), "w",
                      encoding="utf-8") as f:
                f.write(f"{self.magic}\n{count}\n")
        except BaseException:
            self.cleanup_residue()
            if created_dir:
                _remove_path(self.cs_dir)
            raise
        _remove_path(self.stage_dir)
        return self.exe_path()

    def _run(self):
        try:
            self.cleanup_residue()
            path = self.exe_path()
            if path:
                self._update(state="done", path=path, percent=100)
                return
            self._check_cancel()
            entries = self._resolve_volumes()
            self._check_cancel()
            paths = self._local_volume_paths(entries)
            self._volume_paths = paths
            self._update(state="downloading", done=0, total=0, percent=None,
                         error=None, volumes=len(paths))
            last_update = [0.0]
            last_total = [0]

            def on_progress(done, total):
                last_total[0] = total
                now = time.monotonic()
                if now - last_update[0] < 0.1 and (not total or done < total):
                    return
                last_update[0] = now
                self._update_progress(done, total)

            downloaded = download_archives(
                entries, paths, on_progress, self._cancel, self.magic)
            self._check_cancel()
            total_for_status = last_total[0] or downloaded
            self._update_progress(downloaded, total_for_status)
            self._update(state="extracting", percent=100)
            path = self.extract_archive(paths[0], self._cancel)
            self.cleanup_residue()
            self._update(state="done", path=path, percent=100)
        except DownloadCancelled:
            self.cleanup_residue()
            self._update(state="cancelled")
        except Exception as e:
            self.cleanup_residue()
            self._update(state="failed", error=str(e))
        finally:
            with self._start_lock:
                self._running = False
