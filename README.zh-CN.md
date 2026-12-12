# Unity Asset Tool（安卓 Unity 素材导出工具）

[English](README.md) | **简体中文**

**在手机上直接解包 Unity / Godot / RPG Maker 游戏，导出贴图、精灵、音频——免 root、免电脑。**

[![License: AGPL v3](https://img.shields.io/badge/License-AGPL_v3-blue.svg)](LICENSE) ![Status: beta](https://img.shields.io/badge/status-beta-orange)

![总览](docs/screenshots/00-overview.png)

---

## 这是干什么的

PC 上解包游戏素材有 AssetStudio、UABE 这些成熟工具，但它们都要求你把游戏包拷到电脑上，动辄 2GB 起步。手机上想直接看素材，过去只有两条路：root 后挂 Magisk 模块，或者用一堆零散脚本自己拼。

这个项目把整条链路搬到了手机上：

```
APK 壳（WebView + Java 桥）
      ↓ HTTP 127.0.0.1:8080
Python 后端（Termux 内运行）
      ↓
UnityPy / vgmstream / libtexdec.so
```

选包 → 自动识别引擎 → 只解出必要的数据到临时目录 → 走标准导出管线 → 产物落到 `/storage/emulated/0/<任务名>/` 并自动登记进素材库。不整包解压，省空间也省时间。

## 功能

| 功能 | 说明 |
|---|---|
| **APK 直解** | 自动判断 Unity / Godot / RPG Maker / 通用包，从已安装应用或存储里的 APK 直接读 |
| **贴图解码** | ETC / ETC2 / ASTC / PVRTC / BC / ATC / Crunch 全覆盖，自编译原生 C 内核，比纯 Python 快 90~150 倍 |
| **容器格式** | PKM / PVR / KTX2（Basis UASTC） |
| **音频** | AudioClip 原始落盘 + FSB5 容器经 vgmstream 转 WAV |
| **贴图替换** | 扫描贴图清单 → 填新 PNG 路径 → 重新打包，不覆盖原始包 |
| **RPG Maker 解密** | 自动从 `System.json` 找 encryptionKey，支持三级反推 |
| **序列帧转视频** | ffmpeg 合成，可附音频 |
| **素材库** | 图片灯箱缩放、音频播放器、按类型筛选和文件名搜索 |
| **断点续跑** | 中途停了重跑，已存在的产物按名字跳过，不解码不写盘 |

## 截图

| 主界面 | 素材库 |
|---|---|
| ![](docs/screenshots/01-home.png) | ![](docs/screenshots/02-gallery.png) |

| 选包 | 导出结果 |
|---|---|
| ![](docs/screenshots/03-apk-select.png) | ![](docs/screenshots/04-apk-result.png) |

图片墙那张是《少年的人间奇遇》的实际导出结果：2086 张贴图 + 2081 个精灵 + 563 段音频，一次跑完。

## 文档

- [详细安装](docs/install.md) —— Termux 依赖、编译解码内核、开机自启、常见报错排查
- [使用教程](docs/usage.md) —— 六个功能逐个讲
- [架构说明](docs/architecture.md) —— 壳、后端、原生内核怎么协作

## 安装

### 1. Termux 与系统依赖

从 [F-Droid](https://f-droid.org/packages/com.termux/) 安装 Termux（**不要用 Google Play 版**，那个版本已经停止更新且路径不兼容）。

```bash
pkg update && pkg upgrade -y
pkg install -y python clang lld llvm ffmpeg git unzip
```

### 2. Python 依赖

```bash
pip install unitypy pillow astc-encoder-py texture2ddecoder \
            brotli etcpak lz4 fmod_toolkit tpk_ar pyfmodex
```

### 3. vgmstream（音频解码，可选）

FSB5 转 WAV 需要 `vgmstream-cli`。Termux 仓库没有官方包，从 [vgmstream releases](https://github.com/vgmstream/vgmstream/releases) 下载 aarch64 构建，解压后把二进制放进 `$PREFIX/bin`：

```bash
chmod +x vgmstream-cli
mv vgmstream-cli $PREFIX/bin/
```

不装也不影响贴图导出，音频会以原始 FSB 文件落盘。

### 4. 部署后端

```bash
git clone https://github.com/lanternasset/unity-asset-tool.git
cd unity-asset-tool
cp img_tool/unity_img_tool.py ~/unity_img_tool.py
cp unity_tool.sh ~/
chmod +x ~/unity_tool.sh
```

启动：

```bash
bash ~/unity_tool.sh start
```

管理命令：

```bash
bash ~/unity_tool.sh status    # 查看状态
bash ~/unity_tool.sh log       # 跟随日志
bash ~/unity_tool.sh restart   # 重启
bash ~/unity_tool.sh stop      # 停止
```

### 5. 安装壳 APK

两种方式：

- 从 [Releases](https://github.com/lanternasset/unity-asset-tool/releases) 直接下载已签名的 APK
- 自己编译（需要 JDK 17+ 和 Android SDK build-tools 33）：

```bash
cd img_apk
cp build.env.example build.env   # 修改 ANDROID_SDK_ROOT
./build.sh
```

### 6. 可选：编译原生解码内核

纯 Python 也能解 ETC/ASTC 等格式，但速度差 90~150 倍。App 内「APK直解」页有「编译解码内核」按钮，点击后会在 `~/.unity_native/` 编译出 `libtexdec.so`。也可以用命令行：

```bash
bash ~/unity_tool.sh native
```

## 使用

1. 先在 Termux 里 `bash ~/unity_tool.sh start` 把后端拉起来，保持 Termux 在后台（下拉通知栏能看到常驻通知，说明没被系统冻结）
2. 打开 App，顶部出现绿点「后端 v0.9.x」即连接成功
3. 「APK直解」页：选包 → 填任务名 → 勾选需要的内容 → 开始直解
4. 跑完去「素材库」翻产物，图片可放大、音频可播放

## 已知限制

- **Android 12+ 的后台冻结**：Termux 在后台约 10 秒后可能被 Cached App Freezer `SIGSTOP`，表现为「界面还在但点了没反应」。把 Termux 和本 App 的电池优化都设为「不限制」可解决。真机实测（iQOO Neo11 / OriginOS）设定后能长时间保活。
- **纹理解码是单线程**：大约 150~225 ms/个素材，6 万个对象里真正需要解码的约 8600 个，首跑通常十几分钟。已存在的产物会跳过，重跑很快。
- **压缩纹理不可回写**：ASTC/ETC/DXT 这类压缩纹理在手机端无法重新编码，贴图替换只支持未压缩贴图和 PNG 回写。
- **APK 直解不做断点续跑**：每次都会重新解包到临时目录。「导出素材」页是有断点续跑的。

## 合规声明

这个工具只做格式解析，不附带任何游戏资源。使用时请遵守：

- 仅限导出**你自己拥有或购买**的应用的素材，用于个人备份、学习、mod 制作
- 不得用于盗版、二次分发、商业用途
- 仓库和 Releases **不包含任何游戏素材**

## 许可证

[AGPL-3.0](LICENSE)

你可以自由使用、修改、分发本项目，但任何衍生作品（包括以网络服务形式提供给他人）必须同样以 AGPL-3.0 开源。

**如需闭源商业使用，必须获得作者书面授权。**

## 第三方组件

见 [THIRD_PARTY.md](THIRD_PARTY.md)。核心依赖为 [UnityPy](https://github.com/K0lb3/UnityPy)（MIT）、[vgmstream](https://github.com/vgmstream/vgmstream)、[FFmpeg](https://ffmpeg.org/)（LGPL）。
