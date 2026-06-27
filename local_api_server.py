#!/usr/bin/env python3
"""
本地 API 服务 — 从 .db 文件提供 GetAll / GetByFileId / GetByParentId
======================================================================
用法: python local_api_server.py [db文件路径]

  不带参数: 列出 oda/ 下所有 .db 文件供用户选择
  带参数:   python local_api_server.py oda/xxx_offlinedata.db

API (与原服务器加密格式完全兼容):
  POST /api/TokenAuth/Login
  GET  /api/services/app/User/GetInfoAsync
  GET  /CloudNotes/api/Notes/GetAll
  GET  /CloudNotes/api/Notes/GetByParentId?<encrypted>
  GET  /CloudNotes/api/Resources/GetByFileId?<encrypted>
"""

import os
import sys
import json
import base64
import sqlite3
from datetime import datetime

from flask import Flask, request, jsonify
from Crypto.Cipher import AES
from Crypto.Util.Padding import pad, unpad

PORT = 8880
ODA_DIR = "oda"

# AES 种子（与 index.js 完全一致）
AES_SEED = ":F0wKU!Qg3}UkbW+w[:9|D3-5h=:T;7t#_GZ4#G;~ZNSq{8;}QIP>'{q.lje"

app = Flask(__name__)


# ======================== AES 加解密 ========================
def _get_aes_key():
    t = datetime.now()
    n, r, o = t.year, t.month, t.day
    i = 33 + o * r * 33
    a = chr(i % 94 + 33)
    s = AES_SEED[o + r]
    c = (n * r * o) % len(AES_SEED)
    u, l = AES_SEED[:c], AES_SEED[c:]
    f = (l + u)[:14]
    return (a + f + s).encode("utf-8")


def aes_encrypt(plain_text):
    key = _get_aes_key()
    cipher = AES.new(key, AES.MODE_ECB)
    encrypted = cipher.encrypt(pad(plain_text.encode("utf-8"), AES.block_size))
    return base64.b64encode(encrypted).decode("utf-8")


def aes_decrypt(encrypted_b64):
    if not encrypted_b64:
        return ""
    try:
        key = _get_aes_key()
        cipher = AES.new(key, AES.MODE_ECB)
        decrypted = cipher.decrypt(base64.b64decode(encrypted_b64))
        return unpad(decrypted, AES.block_size).decode("utf-8")
    except Exception as e:
        print(f"  [!] AES 解密失败: {e}")
        return ""


def encrypt_response(data_dict):
    plain = json.dumps(data_dict, ensure_ascii=False)
    return {"data": aes_encrypt(plain), "code": 0, "msg": "ok", "success": True}


# ======================== DB ========================
class LocalDB:
    def __init__(self, db_path):
        self.db_path = db_path
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row

    def get_all(self):
        rows = self.conn.execute("SELECT full_json FROM NOTE_INDEX").fetchall()
        return [json.loads(r["full_json"]) for r in rows]

    def get_by_parent_id(self, parent_id):
        rows = self.conn.execute("SELECT full_json FROM NOTE_INDEX").fetchall()
        return [
            json.loads(r["full_json"]) for r in rows
            if json.loads(r["full_json"]).get("parentId") == parent_id
        ]

    def get_resources_by_file_id(self, file_id):
        rows = self.conn.execute(
            "SELECT full_json FROM NOTE_RES WHERE parent_fileId = ?", (file_id,)
        ).fetchall()
        return [json.loads(r["full_json"]) for r in rows]

    def get_meta(self, key, default=""):
        row = self.conn.execute(
            "SELECT value FROM _META WHERE key = ?", (key,)
        ).fetchone()
        return row["value"] if row else default

    def stats(self):
        notes = self.conn.execute("SELECT COUNT(*) FROM NOTE_INDEX").fetchone()[0]
        res = self.conn.execute("SELECT COUNT(*) FROM NOTE_RES").fetchone()[0]
        username = self.get_meta("username", "?")
        real_name = self.get_meta("real_name", "")
        return notes, res, username, real_name

    def close(self):
        self.conn.close()


db = None


# ======================== API 路由 ========================

def _cors(*args, **kw):
    resp = jsonify(*args, **kw)
    resp.headers["Access-Control-Allow-Origin"] = "*"
    return resp


# --- Login ---
@app.route("/api/TokenAuth/Login", methods=["POST"])
def login():
    body = request.get_json(silent=True) or {}
    username = body.get("userName", "local_user")
    real_name = db.get_meta("real_name", "") or username
    print(f"[+] 登录: {username}")
    return _cors({
        "success": True,
        "result": {
            "accessToken": "local_mock_token_uki",
            "encryptedAccessToken": "local_mock_token_uki",
            "expireInSeconds": 86400,
            "userId": 1,
        },
    })


# --- UserInfo ---
@app.route("/api/services/app/User/GetInfoAsync")
def user_info():
    username = db.get_meta("username", "local_user")
    real_name = db.get_meta("real_name", "") or username
    return _cors({
        "success": True,
        "result": {"userName": username, "realName": real_name, "name": username},
    })


# --- GetAll ---
@app.route("/CloudNotes/api/Notes/GetAll")
def note_get_all():
    notes = db.get_all()
    return _cors(encrypt_response({"noteList": notes, "total": len(notes)}))


# --- GetByParentId ---
@app.route("/CloudNotes/api/Notes/GetByParentId")
def note_get_by_parent_id():
    encrypted_query = request.query_string.decode("utf-8")
    if not encrypted_query:
        return _cors({"code": -1, "msg": "missing encrypted query", "success": False})
    decrypted = aes_decrypt(encrypted_query)
    pid = ""
    for pair in decrypted.split("&"):
        if pair.startswith("parentid="):
            pid = pair.split("=", 1)[1]
    if not pid:
        return _cors({"code": -1, "msg": "missing parentid", "success": False})
    children = db.get_by_parent_id(pid)
    return _cors(encrypt_response({"noteList": children}))


# --- GetByFileId ---
@app.route("/CloudNotes/api/Resources/GetByFileId")
def resource_get_by_file_id():
    encrypted_query = request.query_string.decode("utf-8")
    if not encrypted_query:
        return _cors({"code": -1, "msg": "missing encrypted query", "success": False})
    decrypted = aes_decrypt(encrypted_query)
    fid = ""
    for pair in decrypted.split("&"):
        if pair.startswith("fileId="):
            fid = pair.split("=", 1)[1]
    if not fid:
        return _cors({"code": -1, "msg": "missing fileId", "success": False})
    resources = db.get_resources_by_file_id(fid)
    return _cors(encrypt_response({"resourceList": resources}))


# --- Health ---
@app.route("/health")
def health():
    return _cors({"status": "ok"})


# ======================== 启动 ========================
def list_and_pick_db():
    """列出 oda/ 下所有 .db 文件并让用户选择"""
    if not os.path.isdir(ODA_DIR):
        return None

    files = sorted(
        [f for f in os.listdir(ODA_DIR) if f.endswith(".db")],
        key=lambda f: os.path.getmtime(os.path.join(ODA_DIR, f)),
        reverse=True,
    )
    if not files:
        return None
    if len(files) == 1:
        return os.path.join(ODA_DIR, files[0])

    print(f"\n{'='*60}")
    print(f"  找到 {len(files)} 个数据库文件:")
    print(f"{'='*60}")
    for i, f in enumerate(files, 1):
        fp = os.path.join(ODA_DIR, f)
        mtime = datetime.fromtimestamp(os.path.getmtime(fp)).strftime("%Y-%m-%d %H:%M")
        size_kb = os.path.getsize(fp) / 1024
        # Preview stats
        try:
            tmp = LocalDB(fp)
            n, r, uname, rname = tmp.stats()
            label = f"{uname} ({rname})" if rname else uname
            print(f"  [{i}] {f}")
            print(f"      用户: {label}  |  笔记: {n}  |  资源: {r}  |  {mtime}  |  {size_kb:.0f} KB")
            tmp.close()
        except Exception:
            print(f"  [{i}] {f}  ({size_kb:.0f} KB, {mtime})")

    print(f"\n  [0] 退出")
    print(f"{'='*60}")

    while True:
        try:
            choice = input(f"请选择 (1-{len(files)}): ").strip()
            if choice == "0":
                sys.exit(0)
            idx = int(choice) - 1
            if 0 <= idx < len(files):
                return os.path.join(ODA_DIR, files[idx])
            print(f"  无效输入，请输入 1-{len(files)} 或 0 退出")
        except (ValueError, EOFError, KeyboardInterrupt):
            print()
            sys.exit(1)


def main():
    global db

    if len(sys.argv) > 1:
        db_path = sys.argv[1]
    else:
        db_path = list_and_pick_db()
        if db_path is None:
            print("[!] oda/ 目录下未找到 .db 文件")
            print("    python local_api_server.py oda/xxx.db")
            sys.exit(1)

    if not os.path.exists(db_path):
        print(f"[!] 文件不存在: {db_path}")
        sys.exit(1)

    db = LocalDB(db_path)
    notes, res, username, real_name = db.stats()

    print(f"\n  数据库:   {db_path}")
    print(f"  用户:     {username} ({real_name})" if real_name else f"  用户:     {username}")
    print(f"  笔记数:   {notes}")
    print(f"  资源数:   {res}")
    print(f"  加密模式: AES-ECB (日期密钥)")
    print(f"  服务地址: http://localhost:{PORT}")
    print(f"  按 Ctrl+C 停止服务\n")

    app.run(host="0.0.0.0", port=PORT, debug=False)


if __name__ == "__main__":
    main()
