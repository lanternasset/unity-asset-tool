# 架构

## 三块拼图

```
┌─────────────────────────────────────────────┐
│  壳 APK  com.unityimg.tool                  │
│  ┌───────────────────────────────────────┐  │
│  │  WebView  →  assets/www/index.html    │  │
│  │  （纯 HTML/CSS/JS，无框架）            │  │
│  └──────────────┬────────────────────────┘  │
│                 │  AppBridge（Java 注入）    │
│                 │  · 文件选择 / 多选          │
│                 │  · 分享、存相册             │
│                 │  · 触感反馈                 │
└─────────────────┼───────────────────────────┘
                  │  HTTP  127.0.0.1:8080
┌─────────────────▼───────────────────────────┐
│  Python 后端  ~/unity_img_tool.py           │
│  ThreadingHTTPServer + 后台 worker          │
│                                             │
│  /api/apk      APK 直解                     │
│  /api/run      导出素材                     │
│  /api/scan     /api/replace  贴图替换        │
│  /api/rpg      RPG Maker 解密               │
│  /api/sprite   序列帧转视频                  │
│  /api/projects /api/media /api/file 素材库   │
└─────────────────┬───────────────────────────┘
                  │
      ┌───────────┼───────────┬──────────────┐
      ▼           ▼           ▼              ▼
   UnityPy    vgmstream   libtexdec.so    FFmpeg
  资源解析    FSB5→WAV    纹理解码 C 内核  视频合成
```

## 为什么是 WebView + 本地 HTTP

App 本身完全不懂资源解析——它只负责「选文件」和「显示界面」。所有脏活都在 Python 后端，而 Python 生态里 UnityPy 已经足够成熟。

这样拆的好处：

- **开发极快**：改界面只动 `index.html`，不用重新编译 APK
- **逻辑可复用**：同一个后端在 Termux 里可以纯命令行跑，不依赖 App
- **便于调试**：`curl 127.0.0.1:8080/api/status` 就能看状态

代价是要处理进程保活——见 README 的「已知限制」。

## 数据流：APK 直解

```
选中 APK
   ↓
识别引擎（扫 assets/bin/Data、assets/www、lib/x86 等特征）
   ↓
只解必要文件到 .apk_stage_<hash>/（不整包解压）
   ↓
UnityPy 遍历对象（6 万个左右，绝大多数是空对象，跳过）
   ↓
for 每个对象：
    ├─ Texture2D → 读像素 → 解码（原生 C）→ PNG
    ├─ Sprite    → 取图集区域 → PNG
    ├─ AudioClip → FSB 容器 → vgmstream → WAV
    └─ 其他       → 忽略
   ↓
产物命名 <名字>_<path_id>.png → 同名已存在则跳过
   ↓
登记进素材库（~/.unity_projects.json）
```

关键设计：

- **`peek_name()` 快速跳过**：拼出目标文件名后先查文件是否存在，存在就不解码。重跑 6 万个对象从 15 分钟压到几十秒。
- **进度用遍历下标**：`STATE["processed"] = idx + 1`，永远不会超过总数。
- **进度落盘时间驱动**：1.5 秒写一次 `.progress.json`，3 秒打一条日志，而不是每 N 个对象写一次。
- **内存上限**：每 64 个对象检查 RSS，超过 1400MB 就清空 UnityPy 的整图缓存（只删 int key 的缓存项，保留对象解析缓存）。

## 纹理解码内核

`libtexdec.so` 是一个极小的 C 库，只做一件事：把压缩纹理块解码成 RGBA。

用 `ctypes` 从 Python 调用。设备上用 clang 现场编译，不预置二进制——这样能保证跟设备的 CPU 特性和 ABI 完全匹配。

纯 Python 解码也能跑，但慢 90~150 倍，所以内核是强烈推荐的。

## 目录结构

```
unity-asset-tool/
├── img_tool/unity_img_tool.py   后端（单文件）
├── img_apk/
│   ├── assets/www/index.html    前端（单文件，6 个 Tab）
│   ├── src/.../MainActivity.java  壳 Activity + 桥
│   ├── src/.../ShareProvider.java 分享用的 FileProvider
│   ├── res/                    图标
│   ├── build.sh                手工构建链（不依赖 Gradle）
│   └── build.env.example       路径与签名配置模板
├── tools/texselftest.py        终端自检（依赖体检、运行时探测）
├── unity_tool.sh               后端管理脚本
└── docs/                       截图与文档
```
