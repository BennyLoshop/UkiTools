# UkiTools

中育云笔记离线工具集 — 数据抓取、资源下载、本地 API 模拟。

---

## 工具概览

| 工具 | 用途 | 输入 | 输出 |
|---|---|---|---|
| `fetch_notes_offline.py` | 从服务器拉取全部笔记元数据 | 用户名/密码 | `oda/*.db` |
| `download_notes_files.py` | 根据 db 下载截图和原图 | `oda/*.db` | `downloads/` 文件夹 |
| `local_api_server.py` | 用本地 db 模拟云笔记 API | `oda/*.db` | HTTP 服务 (端口 8880) |
| `uki_tools/` (Flutter) | Android 三合一工具 | 用户名/密码 | `oda/*.db` + `downloads/` + 服务

---

## 环境准备

```bash
pip install -r requirements.txt
```

依赖：`requests`、`pycryptodome`、`flask`

---

## 完整流程

三步从零获取全部离线笔记：

```
① 抓取元数据          ② 下载文件              ③（可选）启动本地 API
┌──────────────┐    ┌──────────────┐    ┌──────────────┐
│ python       │    │ python       │    │ python       │
│ fetch_notes_ │ -> │ download_    │    │ local_api_   │
│ offline.py   │    │ notes_files. │    │ server.py    │
│              │    │ py           │    │              │
│ → oda/*.db   │    │ → downloads/ │    │ → :8880      │
└──────────────┘    └──────────────┘    └──────────────┘
```

---

## 使用指南

### 步骤 1：抓取笔记元数据

连接服务器，登录后下载全部笔记索引和资源信息。

```bash
python fetch_notes_offline.py
```

运行后交互：

```
请输入账号: 20250101:123456
```

程序自动完成：
1. 登录获取 3 个 Token（分摊请求，绕过单账号限流）
2. 调用 `GetAll` 获取全部笔记/文件夹列表 → `NOTE_INDEX` 表
3. 3 线程并发遍历每条笔记，获取资源 URL → `NOTE_RES` 表
4. 失败的条目自动串行重试，最终失败记录到 `_FAILED` 表

**产物：** `oda/用户名_日期_offlinedata.db`

```
oda/
└── 20250101_20260628_offlinedata.db    ← SQLite，含 NOTE_INDEX + NOTE_RES
```

> **断点续抓：** 如果中途中断，重新运行后程序会自动跳过已成功的条目，仅重试 `_FAILED` 表中的记录。

---

### 步骤 2：下载图片文件

从 db 中的 URL 批量下载截图和原图，按文件夹结构保存。

```bash
python download_notes_files.py
```

**特性：**
- 自动扫描 `oda/` 下所有 `.db` 文件，合并处理
- 10 线程并行下载，带 MD5 校验和自动重试
- 断点续传（`task.db`），中断后重新运行不会重复下载
- URL 末尾自带扩展名，无需魔数检测
- Windows 非法字符自动过滤

**产物结构：**

```
downloads/
├── 数学/
│   └── 函数与极限/
│       └──  重要公式/
│           ├── page_0.png
│           ├── page_1.png
│           └── 原图/
│               ├── page_0_1.webp
│               └── page_1_1.jpg
├── 英语/
└── ...
```

| 文件类型 | 命名规则 | 路径 |
|---|---|---|
| 截图 | `page_{序号}.png` | `笔记名/` |
| 原图 | `page_{序号}_{编号}.{ext}` | `笔记名/原图/` |

---

### 步骤 3：启动本地 API 服务

用本地 db 模拟云笔记服务器，AES 加密格式与原 API 完全兼容。

```bash
python local_api_server.py
```

#### 3a. 无参数：交互选择 db

```
============================================================
  找到 2 个数据库文件:
============================================================
  [1] userA_20260628_offlinedata.db
      用户: userA (张三)  |  笔记: 1486  |  资源: 11254  |  2026-06-28 21:00  |  15820 KB
  [2] userB_20260628_offlinedata.db
      用户: userB (李四)  |  笔记: 3835  |  资源: 28540  |  2026-06-28 20:30  |  38450 KB

  [0] 退出
============================================================
请选择 (1-2):
```

#### 3b. 直接指定文件

```bash
python local_api_server.py oda/userA_20260628_offlinedata.db
```

#### 3c. API 端点

启动后在 `http://localhost:8880` 提供：

| 方法 | 路径 | 说明 | 加密 |
|---|---|---|---|
| POST | `/api/TokenAuth/Login` | 登录（返回 mock token） | 无 |
| GET | `/api/services/app/User/GetInfoAsync` | 用户信息 | 无 |
| GET | `/CloudNotes/api/Notes/GetAll` | 全部笔记 | AES-ECB |
| GET | `/CloudNotes/api/Notes/GetByParentId?<enc>` | 文件夹子内容 | AES-ECB |
| GET | `/CloudNotes/api/Resources/GetByFileId?<enc>` | 笔记资源 | AES-ECB |
| GET | `/health` | 健康检查 | 无 |

> **兼容性：** 请求参数和响应均使用与 `index.js` 一致的 AES-ECB 日期密钥加密。将 `fetch_notes_offline.py` 的 `API_HOST` 改为 `http://localhost:8880` 即可对接本地服务。

#### 3d. 用途场景

- **离线使用：** 本地已有 db，无需网络即可访问笔记
- **多账号切换：** 启动时选择不同 db，模拟不同用户
- **调试开发：** 用本地 API 替代远程服务器进行开发测试

---

## 编译为单文件 exe

安装 Nuitka 后，双击 `.bat` 即可生成独立可执行文件：

```bash
pip install nuitka
```

| 编译脚本 | 产物 | 文件大小参考 |
|---|---|---|
| `build_fetch.bat` | `build/fetch_notes_offline.exe` | ~15 MB |
| `build_download.bat` | `build/download_notes_files.exe` | ~12 MB |
| `build_api.bat` | `build/local_api_server.exe` | ~20 MB |

编译产物不依赖 Python 环境，可直接分发给用户使用。

---

## 数据库结构

### NOTE_INDEX — 笔记/文件夹树

| 字段 | 类型 | 说明 |
|---|---|---|
| `fileId` | TEXT | 唯一标识 |
| `fileName` | TEXT | 名称 |
| `type` | INTEGER | 0=文件夹, 非0=笔记 |
| `createTime` | TEXT | 创建时间 |
| `updateTime` | TEXT | 更新时间 |
| `full_json` | TEXT | 完整原始 JSON |

### NOTE_RES — 笔记资源

| 字段 | 类型 | 说明 |
|---|---|---|
| `parent_fileId` | TEXT | 所属笔记 fileId |
| `api_type` | TEXT | `folder` 或 `note` |
| `fileId` | TEXT | 资源标识 |
| `fileName` | TEXT | 资源名 |
| `full_json` | TEXT | 完整原始 JSON（含 `ossImageUrl`, `md5`） |

---

## Android 三合一工具 (Flutter)

`uki_tools/` 目录包含一个 Flutter Android App，将三个功能整合到一个应用中：

| 标签 | 功能 |
|---|---|
| **抓取** | 登录 API → 下载全部笔记元数据到 SQLite |
| **下载** | 批量下载截图和原图到设备存储 |
| **服务** | 启动本地 HTTP 服务器模拟云端 API |

### 开发运行

```bash
cd uki_tools
flutter pub get
flutter run
```

### 编译 APK

```bash
cd uki_tools
flutter build apk --release
```

产物：`build/app/outputs/flutter-apk/app-release.apk`

### 权限

- `INTERNET` — 访问 API 和下载文件
- `STORAGE` — 保存下载文件

---

## 常见问题

**Q: 抓取中途断了怎么办？**
重新运行 `fetch_notes_offline.py`，已成功的条目会自动跳过，仅重试失败的。

**Q: 下载中断怎么恢复？**
重新运行 `download_notes_files.py`，`task.db` 记录已完成下载，自动断点续传。

**Q: 本地 API 能和原客户端配合吗？**
原生客户端使用 AES-ECB 加密通信，本地 API 实现了完全一致的加解密算法，可直接替换服务器地址使用。

**Q: 如何同时管理多个账号的数据？**
每个账号抓取后生成独立的 db。`download_notes_files.py` 会自动合并 `oda/` 下所有 db，按文件夹结构输出。`local_api_server.py` 启动时选择不同 db 即可切换账号。
