#!/usr/bin/env python3
"""
中育ToolBox 云笔记离线文件下载工具
========================================
用法: python download_notes_files.py

  1. 自动扫描 oda/ 目录下的 .db 文件
  2. 读取 NOTE_INDEX 构建文件夹树，读取 NOTE_RES 获取资源 URL
  3. 使用 10 线程下载页面截图 + 原图，按文件夹结构保存
  4. 断点续传：task.db 记录未完成任务，下载完成即删除

输出: ./downloads/<文件夹结构>/<笔记名>/page_<N>.png  (截图)
      ./downloads/<文件夹结构>/<笔记名>/原图/page_<N>_<M>.<ext>  (原图, ext=webp/jpg/png/bmp)
"""

import os
import sys
import json
import hashlib
import sqlite3
import threading
import time
import re
import urllib.parse
from collections import defaultdict
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

# ======================== 配置 ========================
OUTPUT_ROOT = "downloads"
TASK_DB_NAME = "task.db"
MAX_WORKERS = 50
REQUEST_TIMEOUT = 60
MAX_RETRIES = 3
RETRY_DELAY = 2.0
CHUNK_SIZE = 128 * 1024      # 128KB 下载块
SERIAL_RETRY_MAX = 3        # 线程池完成后，串行重试的轮数
SERIAL_RETRY_WAIT = 5.0     # 串行重试前的等待时间（秒）

def sanitize_filename(name):
    """清理文件名中的非法字符"""
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)
    name = name.strip(" .")
    return name if name else "_"


# ======================== 文件夹树构建 ========================
def build_folder_tree(source_db_path):
    """
    从 NOTE_INDEX 构建完整文件夹树。
    返回:
        items:  {fileId: {fileName, type, parentId}}
        paths:  {fileId: "relative/folder/path"}
    """
    conn = sqlite3.connect(source_db_path)
    rows = conn.execute("SELECT full_json FROM NOTE_INDEX").fetchall()
    conn.close()

    items = {}
    for (j_str,) in rows:
        d = json.loads(j_str)
        fid = d["fileId"]
        items[fid] = {
            "fileName": d.get("fileName", ""),
            "type": d.get("type", 0),
            "parentId": d.get("parentId") or "",
        }

    # parentId -> [childId]
    children = {}
    for fid, item in items.items():
        pid = item["parentId"]
        children.setdefault(pid, []).append(fid)

    # 根节点: parentId 为空 或 不在 items 中
    root_ids = list(set(
        children.get("", []) +
        [fid for fid in items if items[fid]["parentId"] not in items]
    ))

    # DFS 分配路径（带环路检测防止循环引用导致死循环）
    paths = {}
    visited = set()

    def dfs(fid, parent_path):
        if fid in visited:
            return  # 检测到环路，跳过
        visited.add(fid)
        item = items[fid]
        name = sanitize_filename(item["fileName"])
        current = os.path.join(parent_path, name) if parent_path else name

        if item["type"] == 0:   # 文件夹
            paths[fid] = current
            for child_id in children.get(fid, []):
                if child_id in items:
                    dfs(child_id, current)
        elif item["type"] == 12:  # 笔记
            paths[fid] = current
            # 笔记的子项（如果有）也继续递归
            for child_id in children.get(fid, []):
                if child_id in items:
                    dfs(child_id, current)

    for rid in root_ids:
        if rid in items:
            dfs(rid, "")

    # 处理因循环引用而未访问的孤立节点：当作根节点
    for fid in items:
        if fid not in visited:
            dfs(fid, "")

    return items, paths


# ======================== 收集下载任务 ========================

# .bin 中被排除的元数据文件名
_META_BIN_FILES = {"header.bin", "router.bin"}

# 所有图片资源后缀（screenshot.png 单独处理）
_IMG_RES_SUFFIXES = (".webp", ".jpg", ".jpeg", ".png", ".bmp", ".gif")


def _extract_ext_from_url(url):
    """从 URL 路径末尾提取扩展名（如 .webp .jpg .png .bin），不含参数"""
    path = urllib.parse.urlparse(url).path
    name = os.path.basename(path)
    _, ext = os.path.splitext(name)
    return ext.lower() if ext else ""


def collect_download_tasks(source_db_path, items, paths):
    """
    从 NOTE_RES 收集所有需要下载的资源文件。
    - 截图 (screenshot.png):  保存到 note_folder/page_N.png
    - 原图: 保存到 note_folder/原图/page_N_M.<ext>（扩展名取自 URL）
    返回: [{url, save_path, md5}]
    """
    conn = sqlite3.connect(source_db_path)

    rows = conn.execute("""
        SELECT parent_fileId, full_json
        FROM NOTE_RES
        WHERE api_type = 'note'
    """).fetchall()
    conn.close()

    # ---- 第一遍: 分类资源 ----
    screenshots = []     # (parent_id, page_idx, url, md5)
    other_images = []    # (parent_id, page_idx, url, md5)

    for parent_id, j_str in rows:
        d = json.loads(j_str)
        url = d.get("ossImageUrl", "")
        if not url or not url.startswith("http"):
            continue

        resource_id = d.get("id", "")
        page_idx = d.get("pageIndex", 0)
        md5_val = d.get("md5", "")

        if resource_id.endswith("screenshot.png"):
            screenshots.append((parent_id, page_idx, url, md5_val))
            continue

        # 匹配所有图片后缀
        for suffix in _IMG_RES_SUFFIXES:
            if resource_id.endswith(suffix):
                if suffix == ".bin":
                    base = resource_id.rsplit("/", 1)[-1]
                    if base in _META_BIN_FILES:
                        break
                other_images.append((parent_id, page_idx, url, md5_val))
                break

    # ---- 为其他图片按 (parent_id, page_idx) 分组编号 ----
    groups = defaultdict(list)
    for item in other_images:
        groups[(item[0], item[1])].append(item)

    tasks = []
    seen = set()

    def get_note_folder(pid):
        if pid in paths:
            return paths[pid]
        return sanitize_filename(pid[:12])

    # 添加截图任务
    for parent_id, page_idx, url, md5_val in screenshots:
        if url in seen:
            continue
        seen.add(url)
        note_folder = get_note_folder(parent_id)
        save_path = os.path.join(OUTPUT_ROOT, note_folder, f"page_{page_idx}.png")
        tasks.append({"url": url, "save_path": save_path, "md5": md5_val})

    # 添加原图任务（扩展名直接从 URL 提取）
    for (pid, page_idx), grp_items in sorted(groups.items()):
        note_folder = get_note_folder(pid)
        grp_items.sort(key=lambda x: x[2])
        for m, (_, _, url, md5_val) in enumerate(grp_items, 1):
            if url in seen:
                continue
            seen.add(url)
            ext = _extract_ext_from_url(url) or ".bin"
            save_path = os.path.join(
                OUTPUT_ROOT, note_folder, "原图", f"page_{page_idx}_{m}{ext}"
            )
            tasks.append({"url": url, "save_path": save_path, "md5": md5_val})

    tasks.sort(key=lambda t: t["save_path"])
    return tasks


# ======================== 断点续传数据库 ========================
class TaskDB:
    """断点续传: 记录 (url, save_path, md5)，下载完成即删除"""

    def __init__(self, db_path):
        self.db_path = db_path
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self._lock = threading.Lock()
        self._create_table()

    def _create_table(self):
        with self._lock:
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS tasks (
                    url       TEXT PRIMARY KEY,
                    save_path TEXT NOT NULL,
                    md5       TEXT,
                    created_at TEXT
                )
            """)
            self.conn.commit()

    def insert_batch(self, task_list):
        """批量插入任务（忽略已存在的）"""
        now = datetime.now().isoformat()
        with self._lock:
            self.conn.executemany(
                "INSERT OR IGNORE INTO tasks (url, save_path, md5, created_at) "
                "VALUES (?, ?, ?, ?)",
                [(t["url"], t["save_path"], t["md5"], now) for t in task_list],
            )
            self.conn.commit()

    def get_pending(self):
        """获取所有未完成的任务"""
        with self._lock:
            rows = self.conn.execute(
                "SELECT url, save_path, md5 FROM tasks"
            ).fetchall()
        return [{"url": r[0], "save_path": r[1], "md5": r[2]} for r in rows]

    def mark_done(self, url):
        """删除已下载完成的任务"""
        with self._lock:
            self.conn.execute("DELETE FROM tasks WHERE url = ?", (url,))
            self.conn.commit()

    def count(self):
        with self._lock:
            return self.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]

    def close(self):
        self.conn.close()


# ======================== MD5 校验 ========================
def calc_md5(file_path):
    """计算文件 MD5"""
    hasher = hashlib.md5()
    try:
        with open(file_path, "rb") as f:
            for chunk in iter(lambda: f.read(CHUNK_SIZE), b""):
                hasher.update(chunk)
        return hasher.hexdigest().upper()
    except Exception:
        return ""


def verify_file(file_path, expected_md5):
    """校验文件是否存在且 MD5 正确"""
    if not expected_md5:
        return os.path.exists(file_path)
    if not os.path.exists(file_path):
        return False
    return calc_md5(file_path) == expected_md5.upper()


# ======================== 文件下载 ========================
def download_one(task, task_db):
    """
    下载单个文件，带重试和 MD5 校验。
    返回: (success: bool, status: str)
    """
    url = task["url"]
    save_path = task["save_path"]
    expected_md5 = task["md5"]

    os.makedirs(os.path.dirname(save_path), exist_ok=True)

    # 文件已存在且校验通过 → 跳过
    if verify_file(save_path, expected_md5):
        task_db.mark_done(url)
        return True, "skip"

    last_error = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = requests.get(url, timeout=REQUEST_TIMEOUT, stream=True)
            resp.raise_for_status()

            # 先写入临时文件
            tmp_path = save_path + ".tmp"
            with open(tmp_path, "wb") as f:
                for chunk in resp.iter_content(chunk_size=CHUNK_SIZE):
                    if chunk:
                        f.write(chunk)

            # MD5 校验
            if expected_md5:
                file_md5 = calc_md5(tmp_path)
                if file_md5 != expected_md5.upper():
                    os.remove(tmp_path)
                    raise Exception(f"MD5 不匹配: 期望 {expected_md5}, 实际 {file_md5}")

            # 原子替换
            os.replace(tmp_path, save_path)
            task_db.mark_done(url)
            return True, f"ok (attempt={attempt})" if attempt > 1 else "ok"

        except Exception as e:
            last_error = str(e)
            # 清理临时文件
            tmp = save_path + ".tmp"
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except Exception:
                    pass

            if attempt < MAX_RETRIES:
                delay = RETRY_DELAY * attempt
                time.sleep(delay)

    return False, last_error[:80]


# ======================== 下载进度报告 ========================
class Progress:
    def __init__(self, total):
        self.total = total
        self.done = 0
        self.failed = 0
        self.skipped = 0
        self.bytes_downloaded = 0
        self._lock = threading.Lock()
        self._start = time.time()

    def update(self, success, status):
        with self._lock:
            self.done += 1
            if status == "skip":
                self.skipped += 1
            elif not success:
                self.failed += 1
            pct = self.done * 100 / self.total
            elapsed = time.time() - self._start
            rate = self.done / elapsed if elapsed > 0 else 0
            eta = (self.total - self.done) / rate if rate > 0 else 0
            print(
                f"\r  [进度] {self.done}/{self.total} ({pct:.1f}%)  "
                f"失败:{self.failed}  跳过:{self.skipped}  "
                f"速度:{rate:.1f}/s  ETA:{eta:.0f}s   ",
                end="",
                flush=True,
            )

    def summary(self):
        elapsed = time.time() - self._start
        print(f"\n  [完成] {self.done}/{self.total}  耗时:{elapsed:.1f}s  "
              f"失败:{self.failed}  跳过:{self.skipped}")


# ======================== 主流程 ========================
def main():
    print("=" * 60)
    print("  中育ToolBox 云笔记文件下载工具")
    print("=" * 60)
    print()

    # ---- 1. 扫描源数据库 ----
    oda_dir = "oda"
    if not os.path.isdir(oda_dir):
        print(f"[!] 找不到 oda/ 目录，请先运行 fetch_notes_offline.py")
        sys.exit(1)

    db_files = sorted(
        [f for f in os.listdir(oda_dir) if f.endswith(".db")],
        reverse=True,
    )
    if not db_files:
        print(f"[!] oda/ 目录下没有 .db 文件")
        sys.exit(1)

    print("[*] 可用的离线数据库:")
    for i, f in enumerate(db_files):
        size_mb = os.path.getsize(os.path.join(oda_dir, f)) / (1024 * 1024)
        print(f"    [{i}] {f}  ({size_mb:.1f} MB)")
    print()

    choice = input(f"请选择 (0-{len(db_files)-1}, 默认 0): ").strip()
    try:
        idx = int(choice) if choice else 0
    except ValueError:
        idx = 0
    if idx < 0 or idx >= len(db_files):
        print(f"[!] 无效选择: {idx}")
        sys.exit(1)

    source_db = os.path.join(oda_dir, db_files[idx])
    print(f"[*] 使用: {source_db}\n")

    # ---- 2. 构建文件夹树 ----
    print("[*] 正在构建文件夹树 ...")
    items, paths = build_folder_tree(source_db)
    print(f"[+] 共 {len(items)} 个条目, {len(paths)} 个路径映射")
    print(f"[+] 其中笔记/文件夹: type=0(文件夹):{sum(1 for v in items.values() if v['type']==0)}, "
          f"type=12(笔记):{sum(1 for v in items.values() if v['type']==12)}")

    # ---- 3. 收集下载任务 ----
    print("[*] 正在收集下载任务 ...")
    all_tasks = collect_download_tasks(source_db, items, paths)
    print(f"[+] 共发现 {len(all_tasks)} 个图片 (截图 + 原图)")
    if not all_tasks:
        print("[!] 没有可下载的资源")
        sys.exit(0)

    # ---- 4. 初始化断点续传 ----
    task_db_path = os.path.join(OUTPUT_ROOT, TASK_DB_NAME)
    os.makedirs(OUTPUT_ROOT, exist_ok=True)
    task_db = TaskDB(task_db_path)

    print("[*] 正在更新断点续传任务列表 ...")
    task_db.insert_batch(all_tasks)
    pending = task_db.get_pending()
    skip_count = len(all_tasks) - len(pending)
    print(f"[+] 共 {len(all_tasks)} 个任务, "
          f"已完成跳过 {skip_count} 个, 待下载 {len(pending)} 个")
    print()

    if not pending:
        print("[+] 所有文件已下载完毕!")
        task_db.close()
        return

    # ---- 5. 多线程下载 ----
    print(f"[*] 启动 {MAX_WORKERS} 个线程下载 ...")
    print(f"[*] 输出目录: {OUTPUT_ROOT}/")
    print(f"[*] 断点续传: {task_db_path}")
    print()

    progress = Progress(len(pending))

    def worker(task, tdb_path):
        """工作线程：下载单个文件"""
        local_db = TaskDB(tdb_path)
        ok, status = download_one(task, local_db)
        local_db.close()
        progress.update(ok, status)
        return ok

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        futures = [
            executor.submit(worker, t, task_db_path) for t in pending
        ]
        for future in as_completed(futures):
            try:
                future.result()
            except Exception as e:
                progress.update(False, str(e)[:50])

    progress.summary()

    # ---- 6. 串行重试失败的任务 ----
    for retry_round in range(1, SERIAL_RETRY_MAX + 1):
        remaining = task_db.get_pending()
        if not remaining:
            break

        left = len(remaining)
        print(f"\n[串行重试] 第 {retry_round}/{SERIAL_RETRY_MAX} 轮, 剩余 {left} 个失败任务")
        time.sleep(SERIAL_RETRY_WAIT)

        progress2 = Progress(left)
        for task in remaining:
            ok, status = download_one(task, task_db)
            progress2.update(ok, status)
        progress2.summary()

    # ---- 7. 收尾 ----
    final_pending = task_db.count()
    task_db.close()

    print()
    if final_pending > 0:
        print(f"⚠️  仍有 {final_pending} 个文件下载失败，保存在 {task_db_path}")
        print(f"   重新运行本脚本即可断点续传")
    else:
        print("✅  全部下载完成!")
        # 删除 task.db
        try:
            os.remove(task_db_path)
            print(f"   已清理: {task_db_path}")
        except Exception:
            pass

    # ---- 统计输出目录 ----
    total_files = 0
    total_size = 0
    for root, dirs, files in os.walk(OUTPUT_ROOT):
        for f in files:
            if f == TASK_DB_NAME:
                continue
            fp = os.path.join(root, f)
            total_files += 1
            total_size += os.path.getsize(fp)

    print(f"\n{'=' * 60}")
    print(f"  📦 输出目录: {OUTPUT_ROOT}/")
    print(f"  📁 文件总数: {total_files}")
    print(f"  💾 总大小:   {total_size / (1024*1024):.1f} MB")
    print(f"{'=' * 60}")


if __name__ == "__main__":
    main()
