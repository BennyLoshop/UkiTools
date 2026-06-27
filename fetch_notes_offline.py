#!/usr/bin/env python3
"""
中育ToolBox 云笔记离线数据下载工具
========================================
用法: python fetch_notes_offline.py

  1. 输入用户名密码
  2. 自动登录 http://sxz.api.zykj.org
  3. 调用 GetAll 接口，保存到 NOTE_INDEX 表
  4. 使用 3 线程依次获取每个笔记/文件夹的资源，保存到 NOTE_RES 表

API 路径使用 CloudNotes 直连路径（非 special），与 szx.api.zykj.org 对应。
输出: ./oda/{用户名}_{日期}_{序号}_offlinedata.db
"""

import os
import sys
import json
import time
import base64
import sqlite3
import threading
from datetime import datetime, date
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
from Crypto.Cipher import AES
from Crypto.Util.Padding import pad, unpad

# ======================== 配置 ========================
API_HOST = "http://sxz.api.zykj.org"
OUTPUT_DIR = "oda"
MAX_WORKERS = 3                 # 并发线程数
RATE_DELAY = 0.1                # 每个请求的最短间隔（秒）
REQUEST_TIMEOUT = 30            # 请求超时（秒）
MAX_RETRIES = 3                 # HTTP 请求重试次数
RETRY_DELAY = 2.0               # HTTP 请求重试等待（秒）
WORKER_MAX_RETRIES = 3          # 每个 item 处理失败后的重试次数
WORKER_RETRY_BACKOFF = 3.0      # 工作线程重试退避基数（秒）

# AES 种子字符串（与 index.js 完全一致）
AES_SEED = ":F0wKU!Qg3}UkbW+w[:9|D3-5h=:T;7t#_GZ4#G;~ZNSq{8;}QIP>'{q.lje"

# ======================== 全局速率限制（按账号分组） ========================
_rate_lock = threading.Lock()
_rate_timers = {}  # token -> last_request_time


def _rate_wait(token=None):
    """
    按账号分组的速率限制：同一个 Token 的请求间隔不小于 RATE_DELAY，
    不同 Token 互不影响，从而让多账号真正"绕过"服务器端的单账号限流。
    """
    global _rate_timers
    key = token or "__default__"
    with _rate_lock:
        now = time.time()
        last = _rate_timers.get(key, 0.0)
        wait = last + RATE_DELAY - now
        if wait > 0:
            time.sleep(wait)
        _rate_timers[key] = time.time()


# ======================== AES 加解密 ========================
def generate_aes_key():
    """
    生成日期相关的 AES-128 密钥（16 字节），
    与 index.js 中 aeskey() 的逻辑完全一致。
    """
    e = AES_SEED
    t = datetime.now()
    n = t.year        # 2026
    r = t.month       # 1-12
    o = t.day         # 1-31

    i = 33 + o * r * 33
    a = chr(i % 94 + 33)          # 第1个字符

    # o + r 范围 2~43，种子长度 71，永远不越界
    s = e[o + r]                  # 第16个字符

    c = (n * r * o) % len(e)
    u = e[:c]
    l = e[c:]
    f = (l + u)[:14]              # 第2-15个字符

    key_str = a + f + s           # 共 16 字符
    return key_str


def _get_cipher():
    """获取当前日期的 AES-ECB 密码对象"""
    key_str = generate_aes_key()
    key = key_str.encode("utf-8")
    assert len(key) == 16, f"AES key length is {len(key)}, expected 16"
    return AES.new(key, AES.MODE_ECB)


def aes_decrypt(encrypted_b64):
    """AES-ECB 解密，与 index.js 中 aesDecrypt 完全一致"""
    if not encrypted_b64:
        return ""
    try:
        cipher = _get_cipher()
        encrypted_data = base64.b64decode(encrypted_b64)
        decrypted = cipher.decrypt(encrypted_data)
        return unpad(decrypted, AES.block_size).decode("utf-8")
    except Exception as e:
        print(f"  [!] AES 解密失败: {e}")
        return ""


def aes_encrypt(plain_text):
    """AES-ECB 加密，与 index.js 中 aesEncrypt 完全一致"""
    cipher = _get_cipher()
    encrypted = cipher.encrypt(pad(plain_text.encode("utf-8"), AES.block_size))
    return base64.b64encode(encrypted).decode("utf-8")


# ======================== API 客户端 ========================
class ZhongYuAPI:
    """中育平台 API 客户端（所有路径使用 CloudNotes 直连，非 special）"""

    def __init__(self, api_host):
        self.api_host = api_host.rstrip("/")
        self.token = None
        self.session = requests.Session()
        self.session.headers.update({
            "Content-Type": "application/json",
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            ),
        })

    def _request(self, method, path, **kwargs):
        """发送带重试、速率限制和认证的 HTTP 请求"""
        url = f"{self.api_host}{path}"
        headers = kwargs.pop("headers", {})
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"

        last_error = None
        for attempt in range(1, MAX_RETRIES + 1):
            try:
                _rate_wait(self.token)
                resp = self.session.request(
                    method, url, headers=headers,
                    timeout=REQUEST_TIMEOUT, **kwargs
                )
                return resp
            except requests.RequestException as e:
                last_error = e
                if attempt < MAX_RETRIES:
                    print(f"  [!] 请求失败 (第{attempt}次重试): {url} - {e}")
                    time.sleep(RETRY_DELAY)
        raise last_error  # type: ignore

    # ---- 登录 ----
    def login(self, username, password):
        """登录并获取 JWT Token"""
        print(f"[*] 正在登录 {self.api_host} ...")
        resp = self._request("POST", "/api/TokenAuth/Login", json={
            "userName": username,
            "password": password,
            "clientType": 1,
        })
        data = resp.json()

        if not data.get("result"):
            msg = data.get("error", {}).get("message", "未知错误")
            raise Exception(f"登录失败: {msg}")

        result = data["result"]
        self.token = result["accessToken"]
        print(f"[+] 登录成功! 用户: {username}")

        # 获取用户信息
        user_info = self._request(
            "GET", "/api/services/app/User/GetInfoAsync"
        ).json()
        real_name = user_info.get("result", {}).get("realName", username)
        print(f"[+] 真实姓名: {real_name}")

        return result, user_info.get("result", {})

    # ---- 云笔记 API（直连路径，非 special）----

    def note_get_all(self):
        """
        获取全部笔记列表（直连路径: /CloudNotes/api/Notes/GetAll）
        """
        print("[*] 正在调用 GetAll 接口 ...")
        resp = self._request("GET", "/CloudNotes/api/Notes/GetAll")

        if resp.status_code == 401:
            raise Exception("Token 已失效，请重新登录")

        raw = resp.json()
        encrypted = raw.get("data", "")
        if not encrypted:
            raise Exception(f"API 返回 data 为空: {json.dumps(raw, ensure_ascii=False)[:300]}")

        decrypted = aes_decrypt(encrypted)
        parsed = json.loads(decrypted)
        note_list = parsed.get("noteList", [])
        print(f"[+] 共获取到 {len(note_list)} 条笔记/文件夹")
        return note_list

    def note_get_by_parent_id(self, parent_id):
        """
        获取文件夹子内容（直连路径: /CloudNotes/api/Notes/GetByParentId）
        返回: noteList 列表
        """
        params = f"parentid={parent_id}&isNoteNode=true"
        encrypted = aes_encrypt(params)
        resp = self._request("GET", f"/CloudNotes/api/Notes/GetByParentId?{encrypted}")

        raw = resp.json()
        if raw.get("code") != 0:
            print(f"    [!] GetByParentId 错误: {raw.get('msg')}")
            return []

        decrypted = aes_decrypt(raw.get("data", ""))
        if not decrypted:
            return []
        return json.loads(decrypted).get("noteList", [])

    def note_get_by_file_id(self, file_id):
        """
        获取笔记资源列表（直连路径: /CloudNotes/api/Resources/GetByFileId）
        返回: resourceList 列表
        """
        encrypted = aes_encrypt(f"fileId={file_id}")
        resp = self._request("GET", f"/CloudNotes/api/Resources/GetByFileId?{encrypted}")

        raw = resp.json()
        decrypted = aes_decrypt(raw.get("data", ""))
        if not decrypted:
            return []
        return json.loads(decrypted).get("resourceList", [])


# ======================== 数据库 ========================
class NoteDB:
    """SQLite 数据库管理器（WAL 模式，支持多线程写入）"""

    def __init__(self, db_path):
        self.db_path = db_path
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self._lock = threading.Lock()
        self._create_tables()

    def _create_tables(self):
        with self._lock:
            self.conn.executescript("""
                CREATE TABLE IF NOT EXISTS NOTE_INDEX (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    fileId      TEXT UNIQUE,
                    fileName    TEXT,
                    type        INTEGER,
                    createTime  TEXT,
                    updateTime  TEXT,
                    full_json   TEXT
                );

                CREATE TABLE IF NOT EXISTS NOTE_RES (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    parent_fileId   TEXT,
                    api_type        TEXT,
                    fileId          TEXT,
                    fileName        TEXT,
                    type            INTEGER,
                    full_json       TEXT
                );

                CREATE TABLE IF NOT EXISTS _FAILED (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    fileId      TEXT,
                    fileName    TEXT,
                    type        INTEGER,
                    fail_reason TEXT,
                    fail_time   TEXT,
                    full_json   TEXT
                );

                CREATE TABLE IF NOT EXISTS _META (
                    key   TEXT PRIMARY KEY,
                    value TEXT
                );
            """)
            self.conn.commit()

    def insert_note_index(self, note):
        with self._lock:
            self.conn.execute("""
                INSERT OR REPLACE INTO NOTE_INDEX
                    (fileId, fileName, type, createTime, updateTime, full_json)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (
                note.get("fileId"),
                note.get("fileName"),
                note.get("type"),
                note.get("createTime"),
                note.get("updateTime"),
                json.dumps(note, ensure_ascii=False),
            ))

    def insert_note_res(self, parent_id, api_type, item):
        with self._lock:
            self.conn.execute("""
                INSERT INTO NOTE_RES
                    (parent_fileId, api_type, fileId, fileName, type, full_json)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (
                parent_id,
                api_type,
                item.get("fileId") or "",
                item.get("fileName") or "",
                item.get("type") or item.get("resourceType") or 0,
                json.dumps(item, ensure_ascii=False),
            ))

    def insert_failed(self, note_item, reason):
        """记录处理失败的条目"""
        with self._lock:
            self.conn.execute("""
                INSERT INTO _FAILED
                    (fileId, fileName, type, fail_reason, fail_time, full_json)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (
                note_item.get("fileId"),
                note_item.get("fileName"),
                note_item.get("type"),
                reason,
                datetime.now().isoformat(),
                json.dumps(note_item, ensure_ascii=False),
            ))

    def count_failed(self):
        return self.conn.execute("SELECT COUNT(*) FROM _FAILED").fetchone()[0]

    def commit(self):
        with self._lock:
            self.conn.commit()

    def set_meta(self, key, value):
        with self._lock:
            self.conn.execute(
                "INSERT OR REPLACE INTO _META (key, value) VALUES (?, ?)",
                (key, value),
            )
            self.conn.commit()

    def get_meta(self, key):
        row = self.conn.execute(
            "SELECT value FROM _META WHERE key = ?", (key,)
        ).fetchone()
        return row[0] if row else None

    def count_note_res(self):
        return self.conn.execute("SELECT COUNT(*) FROM NOTE_RES").fetchone()[0]

    def close(self):
        self.conn.commit()
        self.conn.close()


# ======================== 递归获取资源 ========================
def fetch_resources(api, db, item, visited, depth=0):
    """
    递归获取某个 item 的资源：
      - 文件夹 (type=0): 调用 GetByParentId 获取子内容，递归进入子文件夹
      - 笔记   (type≠0): 调用 GetByFileId 获取页面资源
    """
    file_id = item.get("fileId")
    item_type = item.get("type")
    item_name = item.get("fileName", "?")

    if file_id in visited:
        return
    visited.add(file_id)

    indent = "  " * (depth + 1)

    if item_type == 0:
        # ---------- 文件夹 ----------
        print(f"{indent}📁 {item_name}")
        children = api.note_get_by_parent_id(file_id)
        for child in children:
            db.insert_note_res(file_id, "folder", child)
        db.commit()

        # 递归处理子文件夹
        for child in children:
            if child.get("type") == 0:
                fetch_resources(api, db, child, visited, depth + 1)
    else:
        # ---------- 笔记 ----------
        print(f"{indent}📄 {item_name}")
        resources = api.note_get_by_file_id(file_id)
        for res in resources:
            db.insert_note_res(file_id, "note", res)
        db.commit()


# ======================== 线程序号 ========================
_thread_counter = [0]
_thread_lock = threading.Lock()


def _print_thread(prefix, *args):
    """打印带线程编号的日志"""
    t = threading.current_thread()
    idx = getattr(t, "worker_id", "?")
    print(f"  [T{idx}] {prefix}", *args)


# ======================== 工作线程 ========================
def worker(item, tokens, db_path, total, counter, counter_lock, failed_list, failed_lock):
    """
    单个工作线程：处理一个 item 的资源获取（失败自动重试）
    从 tokens 列表中按 worker_id 取模选一个 Token，实现多账号负载分摊
    """
    t = threading.current_thread()
    with _thread_lock:
        _thread_counter[0] += 1
        t.worker_id = _thread_counter[0]

    # 每个线程固定用一个 Token（按 worker_id 轮转）
    token = tokens[getattr(t, "worker_id", 0) % len(tokens)]
    name = item.get("fileName", "?")
    last_error = None

    for attempt in range(1, WORKER_MAX_RETRIES + 1):
        try:
            api = ZhongYuAPI(API_HOST)
            api.token = token
            db = NoteDB(db_path)

            if attempt == 1:
                _print_thread(f"开始处理: {name}")
            else:
                _print_thread(f"重试 ({attempt}/{WORKER_MAX_RETRIES}): {name}")

            fetch_resources(api, db, item, set())
            db.close()

            with counter_lock:
                counter[0] += 1
                print(f"  [进度] {counter[0]}/{total} 完成 ✓")
            return  # 成功，退出

        except Exception as e:
            last_error = str(e)
            if attempt < WORKER_MAX_RETRIES:
                backoff = WORKER_RETRY_BACKOFF * attempt
                _print_thread(f"失败 (第{attempt}次): {name} - {e}，{backoff:.0f}s 后重试...")
                time.sleep(backoff)

    # 全部重试失败，记录到失败列表
    _print_thread(f"❌ 彻底失败: {name} - {last_error}")
    with counter_lock:
        counter[0] += 1
    with failed_lock:
        failed_list.append((item, last_error))


def _process_serial_retry(item, reason, tokens, db_path, total, counter, counter_lock):
    """串行重试用第一个 token"""
    name = item.get("fileName", "?")
    try:
        api = ZhongYuAPI(API_HOST)
        api.token = tokens[0]
        db = NoteDB(db_path)

        print(f"  [串行重试] {name}  (上次失败: {reason[:50]})")
        fetch_resources(api, db, item, set())
        db.close()

        with counter_lock:
            counter[0] += 1
            print(f"  [进度] {counter[0]}/{total} 恢复成功 ✓")
        return True
    except Exception as e:
        print(f"  [串行重试] {name} 仍然失败: {e}")
        with counter_lock:
            counter[0] += 1
        try:
            db2 = NoteDB(db_path)
            db2.insert_failed(item, f"最终重试失败: {e}")
            db2.close()
        except Exception:
            pass
        return False


# ======================== 主流程 ========================
def main():
    print("=" * 60)
    print("  中育ToolBox 云笔记离线数据下载工具")
    print(f"  API 地址: {API_HOST}")
    print(f"  API 路径: CloudNotes 直连（非 special）")
    print(f"  并发线程: {MAX_WORKERS}")
    print(f"  输出目录: {OUTPUT_DIR}")
    print("=" * 60)
    print()
    print("  提示：同一个账号将登录 3 次，获取 3 个 Token 来分摊请求")
    print("  格式: 用户名:密码，例: 20250101:123456")
    print()

    # ---- 1. 获取账号 ----
    accounts_input = input("请输入账号: ").strip()
    if not accounts_input:
        print("[!] 账号不能为空")
        sys.exit(1)

    if ":" in accounts_input:
        username, password = accounts_input.split(":", 1)
        username, password = username.strip(), password.strip()
    else:
        print(f"[!] 无法解析: '{accounts_input}'，请用 用户名:密码 格式")
        sys.exit(1)

    if not username or not password:
        print("[!] 用户名或密码为空")
        sys.exit(1)

    LOGIN_COUNT = 3  # 同一账号登录次数
    print(f"\n[*] 账号: {username}，将登录 {LOGIN_COUNT} 次获取多个 Token")

    # 创建输出目录
    os.makedirs(OUTPUT_DIR, exist_ok=True)

    # ---- 2. 同一账号登录多次 ----
    tokens = []
    user_info = {}
    for i in range(LOGIN_COUNT):
        try:
            api_tmp = ZhongYuAPI(API_HOST)
            login_result, ui = api_tmp.login(username, password)
            tokens.append(login_result["accessToken"])
            user_info = ui  # 保留最后一次的用户信息
            print(f"    [{i+1}/{LOGIN_COUNT}] 登录成功，Token 已获取")
        except Exception as e:
            if i == 0:
                print(f"[!] 首次登录失败: {e}")
                sys.exit(1)
            else:
                print(f"    [!] 第 {i+1} 次登录失败: {e}，跳过")

    print(f"[+] 共获得 {len(tokens)} 个有效 Token")
    if len(tokens) > 1:
        print(f"[*] 速率限制已按 Token 隔离，每个 Token 独立限速 (RATE_DELAY={RATE_DELAY}s)")

    # ---- 3. 确定数据库文件名 ----
    today = date.today().strftime("%Y%m%d")
    safe_name = username.replace("/", "_").replace("\\", "_").replace(":", "_")

    seq = 0
    while True:
        if seq == 0:
            db_name = f"{safe_name}_{today}_offlinedata.db"
        else:
            db_name = f"{safe_name}_{today}_{seq}_offlinedata.db"
        db_path = os.path.join(OUTPUT_DIR, db_name)
        if not os.path.exists(db_path):
            break
        seq += 1

    print(f"\n[*] 数据库文件: {db_path}")

    # ---- 4. 初始化数据库 ----
    db = NoteDB(db_path)
    db.set_meta("username", username)
    db.set_meta("real_name", user_info.get("realName", ""))
    db.set_meta("api_host", API_HOST)
    db.set_meta("created_at", datetime.now().isoformat())
    db.set_meta("date", today)
    db.set_meta("token_count", str(len(tokens)))

    # ---- 5. 用主 Token 调用 GetAll 并保存到 NOTE_INDEX ----
    api_main = ZhongYuAPI(API_HOST)
    api_main.token = tokens[0]

    try:
        note_list = api_main.note_get_all()
    except Exception as e:
        print(f"[!] GetAll 失败: {e}")
        db.close()
        sys.exit(1)

    if not note_list:
        print("[!] 笔记列表为空，无需下载")
        db.close()
        sys.exit(0)

    print("[*] 正在写入 NOTE_INDEX 表 ...")
    for note in note_list:
        db.insert_note_index(note)
    db.commit()

    total = len(note_list)
    db.set_meta("total_notes", str(total))
    print(f"[+] NOTE_INDEX 已写入 {total} 条记录\n")

    # ---- 6. 多线程获取每个 item 的资源 ----
    print(f"[*] 启动 {MAX_WORKERS} 个线程获取资源 ...")
    print(f"[*] 每个条目最多重试 {WORKER_MAX_RETRIES} 次")
    print(f"[*] {len(tokens)} 个 Token 轮转使用，各有限速隔离")
    print(f"[*] 共 {total} 个条目待处理\n")

    counter = [0]
    counter_lock = threading.Lock()
    failed_list = []
    failed_lock = threading.Lock()

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        futures = [
            executor.submit(
                worker, item, tokens, db_path,
                total, counter, counter_lock, failed_list, failed_lock
            )
            for item in note_list
        ]
        for future in as_completed(futures):
            try:
                future.result()
            except Exception as e:
                print(f"  [!] 线程异常: {e}")

    # ---- 6.5 串行重试失败的条目 ----
    if failed_list:
        print(f"\n[!] 有 {len(failed_list)} 个条目处理失败，开始串行重试...")
        print(f"[*] 等待 5 秒让 API 恢复...")
        time.sleep(5)

        still_failed = 0
        for item, reason in failed_list:
            ok = _process_serial_retry(
                item, reason, tokens, db_path,
                total, counter, counter_lock
            )
            if not ok:
                still_failed += 1

        if still_failed > 0:
            print(f"\n[!] {still_failed} 个条目最终失败，已记录到 _FAILED 表")
            print(f"    重新运行脚本可跳过已成功的条目，对 _FAILED 条目录重试")

    # ---- 7. 完成统计 ----
    res_count = NoteDB(db_path).count_note_res()
    failed_count = NoteDB(db_path).count_failed()
    db.set_meta("total_resources", str(res_count))
    db.set_meta("total_failed", str(failed_count))
    db.set_meta("completed_at", datetime.now().isoformat())
    db.close()

    print(f"\n{'=' * 60}")
    print(f"  ✅ 全部完成!")
    print(f"  📦 数据库: {db_path}")
    print(f"  📋 NOTE_INDEX: {total} 条")
    print(f"  📋 NOTE_RES:   {res_count} 条")
    if failed_count:
        print(f"  ⚠️  _FAILED:     {failed_count} 条 (可重新运行脚本重试)")
    print(f"{'=' * 60}")


if __name__ == "__main__":
    main()
