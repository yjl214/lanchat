#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""LANChat 网络与数据层：P2P 通信节点、聊天记录异步存储。"""
import json
import os
import queue
import socket
import threading
import time
import uuid


# ============================== 网络层 ==============================
class ChatNode:
    def __init__(self, nick, event_queue, *, discovery_port=37020,
                 heartbeat_interval=2.5, peer_timeout=15.0,
                 magic="LANCHAT-V5"):
        self.magic = magic
        self.discovery_port = int(discovery_port)
        self.heartbeat_interval = float(heartbeat_interval)
        self.peer_timeout = float(peer_timeout)
        self.uid = uuid.uuid4().hex[:10]
        self.base_nick = nick
        self.nick = nick
        self.nick_fixed = False
        self.q = event_queue
        self.running = True

        self.peers = {}
        self.peers_lock = threading.Lock()

        self.out_conns = {}
        self.in_conns = {}
        self.conns_lock = threading.Lock()
        self.tcp_port = 0
        self.udp_sock = None
        self.tcp_sock = None
        self.broadcast_targets = []
        self.local_ip = "127.0.0.1"
        self._last_sig = None

        self._seen_group = {}
        self._seen_group_lock = threading.Lock()
        self._seen_group_ttl = 120.0
        self._seen_group_max = 2000

        self._compute_broadcast_targets()

    def start(self):
        if not self._start_tcp():
            self.q.put(("notice", "TCP 监听启动失败，将无法接收私聊"))
        self._start_udp()
        threading.Thread(target=self._heartbeat_loop, daemon=True).start()
        threading.Thread(target=self._cleanup_loop, daemon=True).start()

    def stop(self):
        if not self.running:
            return
        self.running = False
        try:
            self._broadcast_udp({"magic": self.magic, "type": "bye",
                                 "uid": self.uid, "timestamp": time.time()})
        except Exception:
            pass
        for s in (self.udp_sock, self.tcp_sock):
            try:
                if s:
                    s.close()
            except OSError:
                pass
        with self.conns_lock:
            for s in list(self.out_conns.values()) + list(self.in_conns.values()):
                try:
                    s.close()
                except OSError:
                    pass
            self.out_conns.clear()
            self.in_conns.clear()

    def _compute_broadcast_targets(self):
        ips = set()
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(0.5)
            s.connect(("8.8.8.8", 80))
            ips.add(s.getsockname()[0])
            s.close()
        except OSError:
            pass
        try:
            for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
                ips.add(ip)
        except OSError:
            pass
        ips = {ip for ip in ips if not ip.startswith("127.")}
        if ips:
            self.local_ip = sorted(ips)[0]
        targets = {"255.255.255.255"}
        for ip in ips:
            p = ip.split(".")
            if len(p) == 4:
                targets.add(".".join(p[:3]) + ".255")
                targets.add(".".join(p[:2]) + ".255.255")
        self.broadcast_targets = sorted(targets)

    def _start_tcp(self):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("", 0))
            s.listen(64)
            self.tcp_sock = s
            self.tcp_port = s.getsockname()[1]
            threading.Thread(target=self._accept_loop, args=(s,), daemon=True).start()
            return True
        except OSError:
            return False

    def _accept_loop(self, srv):
        while self.running:
            try:
                conn, addr = srv.accept()
            except OSError:
                break
            threading.Thread(target=self._conn_reader,
                             args=(conn, addr), daemon=True).start()

    def _conn_reader(self, conn, addr):
        buf = b""
        try:
            while self.running:
                try:
                    chunk = conn.recv(8192)
                except OSError:
                    break
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        msg = json.loads(line.decode("utf-8"))
                    except Exception:
                        continue
                    try:
                        self._handle_tcp_message(msg, conn, addr)
                    except Exception:
                        pass
        finally:
            self._drop_conn(conn)

    def _drop_conn(self, conn):
        with self.conns_lock:
            for d in (self.out_conns, self.in_conns):
                for k in [k for k, v in d.items() if v is conn]:
                    del d[k]
        try:
            conn.close()
        except OSError:
            pass

    def _send_line(self, sock, obj):
        data = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        sock.sendall(data)

    def _handle_tcp_message(self, msg, conn, addr):
        mtype = msg.get("type")
        sender = msg.get("from")
        if sender and sender != self.uid:
            with self.conns_lock:
                self.in_conns[sender] = conn
            need_pub = False
            with self.peers_lock:
                now = time.time()
                if sender in self.peers:
                    p = self.peers[sender]
                    was_online = p.get("online", False)
                    p["last_seen"] = now
                    p["online"] = True
                    if isinstance(msg.get("from_port"), int):
                        p["tcp_port"] = msg["from_port"]
                        p["ip"] = msg.get("from_ip") or addr[0]
                        if msg.get("from_nick"):
                            p["nick"] = str(msg["from_nick"])[:32]
                    need_pub = not was_online
                elif isinstance(msg.get("from_port"), int):
                    self.peers[sender] = {
                        "nick": str(msg.get("from_nick") or "未知")[:32],
                        "ip": msg.get("from_ip") or addr[0],
                        "tcp_port": msg["from_port"],
                        "last_seen": now,
                        "online": True,
                    }
                    need_pub = True
            if need_pub:
                self._publish_peers()

        if mtype == "private_msg":
            self.q.put(("private", msg))
            ack = {"type": "ack", "from": self.uid, "to": sender,
                   "messageId": msg.get("messageId"), "timestamp": time.time()}
            try:
                self._send_line(conn, ack)
            except OSError:
                pass
        elif mtype == "ack":
            self.q.put(("ack", msg))

    def _connect_to(self, uid, ip, port):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(3.0)
        try:
            s.connect((ip, port))
        except OSError:
            s.close()
            raise
        s.settimeout(None)
        with self.conns_lock:
            old = self.out_conns.get(uid)
            self.out_conns[uid] = s
        if old and old is not s:
            try:
                old.close()
            except OSError:
                pass
        threading.Thread(target=self._conn_reader, args=(s, (ip, port)), daemon=True).start()
        return s

    def _get_send_socket(self, uid, peer=None):
        with self.conns_lock:
            s = self.out_conns.get(uid)
            if s:
                return s
            s = self.in_conns.get(uid)
            if s:
                return s
        if peer is None:
            with self.peers_lock:
                peer = self.peers.get(uid)
        if not peer:
            return None
        try:
            return self._connect_to(uid, peer["ip"], peer["tcp_port"])
        except OSError:
            return None

    def _start_udp(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        try:
            s.bind(("", self.discovery_port))
        except OSError:
            try:
                s.bind(("", 0))
            except OSError:
                s.close()
                self.q.put(("notice", "UDP 端口绑定失败，无法进行局域网发现"))
                return
        s.settimeout(1.0)
        self.udp_sock = s
        threading.Thread(target=self._udp_loop, daemon=True).start()

    def _udp_loop(self):
        while self.running:
            sock = self.udp_sock
            if sock is None:
                break
            try:
                data, addr = sock.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                msg = json.loads(data.decode("utf-8"))
            except Exception:
                continue
            if msg.get("magic") != self.magic:
                continue
            self._handle_udp(msg, addr)

    def _handle_udp(self, msg, addr):
        mtype = msg.get("type")
        if mtype == "hello":
            self._handle_hello(msg, addr)
        elif mtype == "bye":
            uid = msg.get("uid")
            if uid and uid != self.uid:
                changed = False
                with self.peers_lock:
                    if uid in self.peers and self.peers[uid]["online"]:
                        self.peers[uid]["online"] = False
                        changed = True
                if changed:
                    self._publish_peers()
        elif mtype == "group_msg":
            if msg.get("from") == self.uid:
                return
            mid = msg.get("messageId")
            if mid:
                now = time.time()
                with self._seen_group_lock:
                    if len(self._seen_group) > self._seen_group_max // 2:
                        expired = [k for k, v in self._seen_group.items()
                                   if now - v > self._seen_group_ttl]
                        for k in expired:
                            del self._seen_group[k]
                    if mid in self._seen_group:
                        return
                    self._seen_group[mid] = now
                    if len(self._seen_group) > self._seen_group_max:
                        oldest = min(self._seen_group.items(), key=lambda x: x[1])[0]
                        del self._seen_group[oldest]
            self.q.put(("group", msg))

    def _handle_hello(self, msg, addr):
        uid = msg.get("uid")
        port = msg.get("tcp_port")
        if not uid or uid == self.uid or not isinstance(port, int) or port <= 0:
            return
        nick = str(msg.get("nick") or "未知")[:32]

        with self.peers_lock:
            now = time.time()
            if uid in self.peers:
                self.peers[uid].update({
                    "nick": nick, "ip": addr[0], "tcp_port": port,
                    "last_seen": now, "online": True,
                })
            else:
                old_uid = None
                for ouid, p in self.peers.items():
                    if p["nick"] == nick and not p["online"]:
                        old_uid = ouid
                        break
                if old_uid:
                    self.peers.pop(old_uid, None)
                self.peers[uid] = {
                    "nick": nick, "ip": addr[0], "tcp_port": port,
                    "last_seen": now, "online": True,
                }

        self._check_nick_conflict(uid, nick)
        self._publish_peers()

    def _check_nick_conflict(self, peer_uid, peer_nick):
        if self.nick_fixed or peer_nick != self.nick:
            return
        if self.uid < peer_uid:
            return
        self.nick = f"{self.base_nick}({self.uid[:4]})"
        self.nick_fixed = True
        self.q.put(("self_nick", self.nick))
        self.q.put(("notice", f"检测到重名，你的昵称已自动改为「{self.nick}」"))
        self._send_hello()

    def _publish_peers(self):
        with self.peers_lock:
            snap = {u: dict(p) for u, p in self.peers.items()}
        sig = tuple(sorted(
            (u, p["nick"], p["ip"], p["tcp_port"], p.get("online", False))
            for u, p in snap.items()))
        if sig != self._last_sig:
            self._last_sig = sig
            self.q.put(("peers", snap))

    def _send_hello(self):
        self._broadcast_udp({
            "magic": self.magic, "type": "hello",
            "uid": self.uid, "nick": self.nick,
            "tcp_port": self.tcp_port, "timestamp": time.time(),
        })

    def _broadcast_udp(self, obj):
        if not self.udp_sock:
            return
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        for tgt in self.broadcast_targets:
            try:
                self.udp_sock.sendto(data, (tgt, self.discovery_port))
            except OSError:
                pass

    def _heartbeat_loop(self):
        for _ in range(3):
            if not self.running:
                return
            self._send_hello()
            time.sleep(0.4)
        last = time.time()
        while self.running:
            time.sleep(0.5)
            if time.time() - last >= self.heartbeat_interval:
                self._send_hello()
                last = time.time()

    def _cleanup_loop(self):
        while self.running:
            time.sleep(1.0)
            now = time.time()
            changed = False
            with self.peers_lock:
                for p in self.peers.values():
                    if p["online"] and now - p["last_seen"] > self.peer_timeout:
                        p["online"] = False
                        changed = True
            if changed:
                self._publish_peers()

    def send_private(self, peer_uid, content, message_id):
        with self.peers_lock:
            peer = self.peers.get(peer_uid)
            if not peer:
                return False, "对方不在线"
            if not peer.get("online"):
                return False, "对方已离线"
            peer_snap = dict(peer)
        msg = {
            "type": "private_msg",
            "from": self.uid, "from_nick": self.nick,
            "from_ip": self.local_ip, "from_port": self.tcp_port,
            "to": peer_uid, "content": content,
            "timestamp": time.time(), "messageId": message_id,
        }
        for attempt in (1, 2):
            sock = self._get_send_socket(peer_uid, peer_snap)
            if sock is None:
                return False, "无法连接到对方（可能被防火墙拦截）"
            try:
                self._send_line(sock, msg)
                return True, None
            except OSError:
                self._drop_conn(sock)
                if attempt == 2:
                    return False, "消息发送失败"
        return False, "消息发送失败"


    def send_private_async(self, peer_uid, content, message_id):
        """在后台线程发送私聊，结果通过事件队列 ("send_result", {...}) 返回。"""
        threading.Thread(target=self._send_private_worker,
                         args=(peer_uid, content, message_id,),
                         daemon=True).start()

    def _send_private_worker(self, peer_uid, content, message_id):
        ok, err = self.send_private(peer_uid, content, message_id)
        self.q.put(("send_result", {"messageId": message_id,
                                    "ok": ok, "error": err}))

    def send_group(self, content):
        if len(content.encode("utf-8")) > 3000:
            content = content[:1000] + "…（消息过长已截断）"
        self._broadcast_udp({
            "magic": self.magic, "type": "group_msg",
            "from": self.uid, "from_nick": self.nick,
            "content": content, "timestamp": time.time(),
            "messageId": uuid.uuid4().hex,
        })


# ============================== 数据层 ==============================
class HistoryStore:
    """聊天记录异步加载与落盘：文件 I/O 全部在后台线程执行，不阻塞 UI。"""

    def __init__(self, history_dir, max_history, event_queue):
        self.history_dir = history_dir
        self.max_history = max(1, int(max_history))
        self.q = event_queue
        self._lock = threading.Lock()
        self._histories = {}
        self._loaded = set()
        self._dirty = set()
        self._jobs = queue.Queue()
        self._worker = threading.Thread(target=self._worker_loop,
                                        daemon=True, name="history-store")
        self._worker.start()

    def _conv_file(self, conv_id):
        safe = "".join(c if (c.isalnum() or c in "-_") else "_" for c in conv_id)
        return os.path.join(self.history_dir, safe + ".json")

    def is_loaded(self, conv_id):
        with self._lock:
            return conv_id in self._loaded

    def records(self, conv_id):
        with self._lock:
            return list(self._histories.get(conv_id, []))

    def load_async(self, conv_id):
        if not self.is_loaded(conv_id):
            self._jobs.put(("load", conv_id))

    def append(self, conv_id, rec):
        """追加一条消息；返回调用时该会话是否已加载。"""
        with self._lock:
            loaded = conv_id in self._loaded
        self._jobs.put(("append", conv_id, dict(rec), not loaded))
        return loaded

    def update_status(self, conv_id, mid, status_text):
        self._jobs.put(("status", conv_id, mid, status_text))

    def close(self, timeout=2.0):
        self._jobs.put(("stop",))
        if self._worker.is_alive():
            self._worker.join(timeout)

    def _load_from_disk(self, conv_id):
        data = []
        try:
            with open(self._conv_file(conv_id), "r", encoding="utf-8") as f:
                obj = json.load(f)
            if isinstance(obj, list):
                data = [r for r in obj if isinstance(r, dict)]
        except (OSError, ValueError):
            data = []
        if len(data) > self.max_history:
            data = data[-self.max_history:]
        return data

    def _ensure_loaded(self, conv_id):
        with self._lock:
            if conv_id in self._loaded:
                return False
        data = self._load_from_disk(conv_id)
        with self._lock:
            if conv_id in self._loaded:
                return False
            self._histories[conv_id] = data
            self._loaded.add(conv_id)
        return True

    def _process(self, job):
        kind = job[0]
        if kind == "load":
            conv_id = job[1]
            self._ensure_loaded(conv_id)
            self.q.put(("history", conv_id))
        elif kind == "append":
            _, conv_id, rec, notify = job
            newly_loaded = self._ensure_loaded(conv_id)
            with self._lock:
                hist = self._histories.setdefault(conv_id, [])
                hist.append(rec)
                if len(hist) > self.max_history:
                    del hist[:len(hist) - self.max_history]
                self._dirty.add(conv_id)
            if newly_loaded or notify:
                self.q.put(("history", conv_id))
        elif kind == "status":
            _, conv_id, mid, status_text = job
            self._ensure_loaded(conv_id)
            with self._lock:
                hist = self._histories.setdefault(conv_id, [])
                changed = False
                for rec in hist:
                    if rec.get("mid") == mid:
                        rec["status"] = status_text
                        changed = True
                if changed:
                    self._dirty.add(conv_id)

    def _flush_dirty(self):
        with self._lock:
            if not self._dirty:
                return
            dirty = list(self._dirty)
            self._dirty.clear()
        for conv_id in dirty:
            with self._lock:
                data = list(self._histories.get(conv_id, []))
            try:
                with open(self._conv_file(conv_id), "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False)
            except OSError:
                pass

    def _worker_loop(self):
        while True:
            try:
                job = self._jobs.get(timeout=0.2)
            except queue.Empty:
                self._flush_dirty()
                continue
            stop = False
            while True:
                if job[0] == "stop":
                    stop = True
                    break
                self._process(job)
                try:
                    job = self._jobs.get_nowait()
                except queue.Empty:
                    break
            self._flush_dirty()
            if stop:
                return
