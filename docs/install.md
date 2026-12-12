# 详细安装

[English](install.md) 版本暂未提供，可参考 [README](../README.md)。

从一台干净的安卓手机开始，到 App 里出现绿点为止。全程约 20 分钟，其中 pip 安装占大头。

## 0. 前置条件

- Android 7.0 及以上（`minSdk 24`）
- 至少 2 GB 空闲存储（一个中等规模的游戏包解出来通常在 1~3 GB）
- 不需要 root，不需要电脑

## 1. 装 Termux

**必须从 [F-Droid](https://f-droid.org/packages/com.termux/) 下载**。

Google Play 上那个 Termux 已经停止维护三年多，包名和文件路径都跟现行版本不兼容，装上之后后面所有命令都会有问题。

装完先做两件事：

```bash
# 允许访问公共存储（会弹系统授权框，点允许）
termux-setup-storage

# 更新软件源
pkg update && pkg upgrade -y
```

`termux-setup-storage` 这一步不能跳过。没有它，后端写不进 `/storage/emulated/0/`，导出时会直接报 `PermissionError`。

## 2. 系统依赖

```bash
pkg install -y python clang lld llvm ffmpeg git unzip
```

逐个说下为什么要：

| 包 | 用途 | 不装会怎样 |
|---|---|---|
| `python` | 后端运行时 | 什么都跑不了 |
| `clang` / `lld` / `llvm` | 编译纹理解码内核 `libtexdec.so` | 只能用纯 Python 解码，慢 90~150 倍 |
| `ffmpeg` | 序列帧转视频 | 「转视频」功能不可用 |
| `git` / `unzip` | 拉代码、解包 | 装不了 |

## 3. Python 依赖

```bash
pip install unitypy pillow astc-encoder-py texture2ddecoder \
            brotli etcpak lz4 fmod_toolkit tpk_ar pyfmodex
```

| 包 | 用途 |
|---|---|
| `unitypy` | Unity 资源解析，整个工具的地基 |
| `pillow` | PNG 编码与图像处理 |
| `texture2ddecoder` | BCn / ETC / ASTC 纯 Python 解码（内核不可用时的兜底） |
| `astc-encoder-py` | ASTC 解码绑定 |
| `etcpak` | ETC1/ETC2 编解码 |
| `brotli` | Crunch 压缩纹理解压 |
| `lz4` | 部分包的 LZ4 压缩块 |
| `fmod_toolkit` / `pyfmodex` | FMOD 音频容器 |
| `tpk_ar` | KTX / PKM / PVR 容器解析 |

装完验证一下：

```bash
python -c "import UnityPy, PIL, texture2ddecoder; print('ok')"
```

打印 `ok` 就说明核心链路通了。

## 4. vgmstream（音频可选）

FSB5 容器转 WAV 依赖 `vgmstream-cli`。Termux 官方仓库没有这个包。

去 [vgmstream releases](https://github.com/vgmstream/vgmstream/releases) 找形如 `vgmstream-linux-cli-aarch64` 的压缩包，下载后：

```bash
cd ~/Download
unzip vgmstream-linux-cli-aarch64.zip   # 文件名按实际改
chmod +x vgmstream-cli
mv vgmstream-cli $PREFIX/bin/
```

验证：

```bash
vgmstream-cli --version
```

不装也能用，只是音频会以原始 `.fsb` 落盘，播放不了。

## 5. 部署后端

```bash
git clone https://github.com/lanternasset/unity-asset-tool.git
cd unity-asset-tool

# 后端运行名是固定的，必须叫 unity_img_tool.py
cp img_tool/unity_img_tool.py ~/unity_img_tool.py
cp unity_tool.sh ~/
chmod +x ~/unity_tool.sh
```

启动：

```bash
bash ~/unity_tool.sh start
```

看到类似 `已启动 (PID 12345)` 就成功了。验证端口通不通：

```bash
curl -s http://127.0.0.1:8080/api/status
```

应该返回一段 JSON，里面有 `"running": false`、`"phase": "idle"` 之类的字段。

## 6. 编译解码内核（强烈建议）

不编译也能用，但慢 90~150 倍。

在 App 里进「APK直解」页，滑到「编译解码内核」按钮点一下，等它跑完（首次约 1~2 分钟），下面会显示 `解码内核：原生 libtexdec.so 已启用`。

或者命令行：

```bash
bash ~/unity_tool.sh native
```

产物在 `~/.unity_native/libtexdec.so`。

## 7. 开机自启（可选）

装 Termux:Boot（同一来源 F-Droid），首次打开一次，然后：

```bash
mkdir -p ~/.termux/boot
cat > ~/.termux/boot/unity-backend.sh <<'EOF'
#!/data/data/com.termux/files/usr/bin/sh
termux-wake-lock
bash "$HOME/unity_tool.sh" start
EOF
chmod +x ~/.termux/boot/unity-backend.sh
```

重启手机后后端会自动起来。

## 8. 防冻结（关键）

Android 12 之后，后台 App 会被 Cached App Freezer 在 10 秒左右 `SIGSTOP`，表现是「界面还在、点了没反应、curl 超时」。

必须把两个 App 的电池策略都改成「不限制」：

- 设置 → 应用 → Termux → 电池 → **不限制**
- 设置 → 应用 → Unity素材导出 → 电池 → **不限制**

改完还不行，检查 Termux 的常驻通知是否还在——下拉通知栏能看到 `unity_img_tool.py` 那条就说明活着。手动划掉 Termux 会直接杀进程。

## 常见报错

| 现象 | 原因 | 解决 |
|---|---|---|
| `PermissionError: '/storage'` | 没做 `termux-setup-storage` | 执行它并授权 |
| App 顶部一直灰点 | 后端没起或端口被占 | `bash ~/unity_tool.sh status`，看日志 |
| 跑一会儿卡住不动 | 被系统冻结 | 电池策略改「不限制」 |
| `vgmstream-cli: command not found` | 没装或没放进 `$PREFIX/bin` | 见第 4 节 |
| `ModuleNotFoundError: UnityPy` | pip 装到了别的 Python | 用 `python -m pip install` 重装 |
| 编译内核失败 | 缺 clang/lld | `pkg install clang lld llvm` |
| `ECJ 下载失败` | 访问 Maven 超时 | 手动下载 ecj jar，设 `ECJ_JAR=/path/ecj.jar` |
