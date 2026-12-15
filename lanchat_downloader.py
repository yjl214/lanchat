#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""LANChat 下载层：后台解析默认链接、下载并解压内置 CS1.6。

链接优先级：config.toml 的 [cs] archive_url 为 http/https 直链时直接使用；
否则调用 huang1111_extract.get_default_direct_link() 获取默认分享的解析直链。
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


def _extract_command(archive, stage):
    """优先用 7z，没有则退回 Windows 自带的 tar（bsdtar 支持 7z 格式）"""
    for name in ("7z.exe", "7za.exe", "7zr.exe", "7zz.exe"):
        exe = shutil.which(name)
        if exe:
            return [exe, "x", archive, "-o" + stage, "-y", "-bso0", "-bsp0"]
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
    while proc.poll() is None:
        if cancel is not None and cancel.is_set():
            proc.kill()
            proc.communicate()
            raise DownloadCancelled()
        time.sleep(0.1)
    _out, err = proc.communicate()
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


def _download_single(url, dest, progress=None, cancel=None,
                     user_agent="LANCHAT-V5"):
    if cancel is not None and cancel.is_set():
        raise DownloadCancelled()
    req = urllib.request.Request(url, headers={"User-Agent": user_agent})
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


def _probe_total_size(url, user_agent):
    """用 Range: bytes=0-0 探测服务器是否支持分段下载，返回文件总大小。"""
    req = urllib.request.Request(
        url, headers={"User-Agent": user_agent, "Range": "bytes=0-0"})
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
                       user_agent="LANCHAT-V5", threads=DEFAULT_THREADS):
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
                        url, headers={"User-Agent": user_agent,
                                      "Range": f"bytes={pos}-{seg_end}"})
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
                     user_agent="LANCHAT-V5", threads=DEFAULT_THREADS):
    """下载 7z 到 dest；progress(已下载字节数, 总字节数)，取消时抛 DownloadCancelled。

    服务器支持 Range 时使用多线程分段下载；否则自动回退到单线程下载。
    """
    if cancel is not None and cancel.is_set():
        raise DownloadCancelled()
    if threads and threads > 1:
        total = _probe_total_size(url, user_agent)
        if cancel is not None and cancel.is_set():
            raise DownloadCancelled()
        if total and total >= MIN_PARALLEL_SIZE:
            try:
                return _download_parallel(url, dest, total, progress, cancel,
                                          user_agent, threads)
            except DownloadCancelled:
                raise
            except Exception:
                _remove_path(dest)
                if cancel is not None and cancel.is_set():
                    raise DownloadCancelled()
    return _download_single(url, dest, progress, cancel, user_agent)


class CSDownloader:
    """内置 CS1.6 后台下载/解压管理器。"""

    ACTIVE_STATES = ("resolving", "downloading", "extracting")

    def __init__(self, base_dir, *, archive_url="", archive_name="CS1_6.7z",
                 dir_name="CS1_6", exe_names=("cs1.6.exe", "hl.exe"),
                 stamp_name=".extracted", magic="LANCHAT-V5"):
        self.base_dir = base_dir
        self.archive_url = (archive_url or "").strip()
        self.archive_name = archive_name
        self.dir_name = dir_name
        self.exe_names = tuple(exe_names)
        self.stamp_name = stamp_name
        self.magic = magic

        self.cs_dir = os.path.join(base_dir, dir_name)
        self.archive_path = os.path.join(base_dir, archive_name)
        self.stage_dir = self.cs_dir + ".part"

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
        """删除下载的 7z 和解压中转目录等残留"""
        _remove_path(self.archive_path)
        _remove_path(self.stage_dir)

    # ------------------------- 后台工作线程 -------------------------
    @staticmethod
    def _is_http_url(url):
        return isinstance(url, str) and url.strip().lower().startswith(
            ("http://", "https://"))

    def _check_cancel(self):
        if self._cancel.is_set():
            raise DownloadCancelled()

    def _resolve_url(self):
        if self._is_http_url(self.archive_url):
            return self.archive_url
        self._update(state="resolving")
        from huang1111_extract import get_default_direct_link
        url = get_default_direct_link()
        if not self._is_http_url(url):
            raise OSError("未获取到有效的 CS1.6 下载链接")
        return url.strip()

    def extract_archive(self, archive, cancel=None):
        """把下载好的压缩包解压到 cs_dir，返回启动程序路径；取消或失败时清掉残留并抛异常"""
        cmd = _extract_command(archive, self.stage_dir)
        if cmd is None:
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
            url = self._resolve_url()
            self._check_cancel()
            self._update(state="downloading", done=0, total=0, percent=None,
                         error=None)
            last_update = [0.0]

            def on_progress(done, total):
                now = time.monotonic()
                if now - last_update[0] < 0.1 and (not total or done < total):
                    return
                last_update[0] = now
                self._update_progress(done, total)

            download_archive(url, self.archive_path, on_progress, self._cancel,
                             self.magic)
            self._check_cancel()
            self._update(state="extracting", percent=100)
            path = self.extract_archive(self.archive_path, self._cancel)
            _remove_path(self.archive_path)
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
