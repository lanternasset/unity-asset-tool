# Unity Asset Tool

**Extract textures, sprites and audio from Unity / Godot / RPG Maker games — directly on your Android phone. No root, no PC.**

**English** | [简体中文](README.zh-CN.md)

[![License: AGPL v3](https://img.shields.io/badge/License-AGPL_v3-blue.svg)](LICENSE) ![Status: beta](https://img.shields.io/badge/status-beta-orange)

![Overview](docs/screenshots/00-overview.png)

---

## Why this exists

On desktop you have AssetStudio and UABE, both excellent. But they expect you to pull the game package onto a computer first — usually 2 GB and up. On a phone, the only options used to be rooting and hanging a Magisk module, or gluing together a pile of ad-hoc scripts.

This project moves the whole pipeline onto the phone:

```
APK shell (WebView + Java bridge)
      ↓ HTTP 127.0.0.1:8080
Python backend (running inside Termux)
      ↓
UnityPy / vgmstream / libtexdec.so
```

Pick a package → the engine is detected automatically → only the necessary data is unpacked into a temp directory → the standard export pipeline runs → output lands in `/storage/emulated/0/<task>/` and is registered in the asset browser. No full unpack, so it stays fast and doesn't eat your storage.

## Features

| Feature | Notes |
|---|---|
| **APK direct extraction** | Detects Unity / Godot / RPG Maker / generic packages. Reads from an installed app or an on-disk APK |
| **Texture decoding** | ETC / ETC2 / ASTC / PVRTC / BC / ATC / Crunch, powered by a self-compiled native C core — 90–150× faster than pure Python |
| **Container formats** | PKM / PVR / KTX2 (Basis UASTC) |
| **Audio** | AudioClips dumped as-is; FSB5 containers converted to WAV via vgmstream |
| **Texture replacement** | Scan the texture list, point at a new PNG, repackage — the original APK is never touched |
| **RPG Maker decryption** | Finds `encryptionKey` in `System.json` automatically, with three fallback strategies |
| **Sprite-sheet to video** | FFmpeg compositing, optional audio track |
| **Asset browser** | Image lightbox with pinch-zoom, audio player, type filters and filename search |
| **Resumable runs** | If a run is interrupted, existing outputs are skipped by name without decoding — a re-run takes seconds |

## Screenshots

| Home | Asset browser |
|---|---|
| ![](docs/screenshots/01-home.png) | ![](docs/screenshots/02-gallery.png) |

| Package selection | Extraction result |
|---|---|
| ![](docs/screenshots/03-apk-select.png) | ![](docs/screenshots/04-apk-result.png) |

The gallery shot is a real run: 2086 textures + 2081 sprites + 563 audio clips, extracted in one pass.

## Documentation

- [Detailed installation](docs/install.md) — Termux setup, Python dependencies, native decoder, boot autostart, error troubleshooting
- [Usage guide](docs/usage.md) — every feature, step by step
- [Architecture](docs/architecture.md) — how the shell, backend and native core fit together

## Installation

### 1. Termux and system packages

Install Termux from [F-Droid](https://f-droid.org/packages/com.termux/) — **not** the Google Play build, which is deprecated and has incompatible paths.

```bash
pkg update && pkg upgrade -y
pkg install -y python clang lld llvm ffmpeg git unzip
```

### 2. Python dependencies

```bash
pip install unitypy pillow astc-encoder-py texture2ddecoder \
            brotli etcpak lz4 fmod_toolkit tpk_ar pyfmodex
```

### 3. vgmstream (optional, for audio)

FSB5 → WAV conversion needs `vgmstream-cli`. There is no official Termux package; grab an aarch64 build from [vgmstream releases](https://github.com/vgmstream/vgmstream/releases) and drop the binary into `$PREFIX/bin`:

```bash
chmod +x vgmstream-cli
mv vgmstream-cli $PREFIX/bin/
```

Without it, textures still export fine — audio stays in its original FSB container.

### 4. Backend setup

```bash
git clone https://github.com/lanternasset/unity-asset-tool.git
cd unity-asset-tool
cp img_tool/unity_img_tool.py ~/unity_img_tool.py
cp unity_tool.sh ~/
chmod +x ~/unity_tool.sh
```

Start it:

```bash
bash ~/unity_tool.sh start
```

Management commands:

```bash
bash ~/unity_tool.sh status    # check state
bash ~/unity_tool.sh log       # follow the log
bash ~/unity_tool.sh restart   # restart
bash ~/unity_tool.sh stop      # stop
```

### 5. Install the APK

Either:

- Download a signed build from [Releases](https://github.com/lanternasset/unity-asset-tool/releases), or
- Build it yourself (requires JDK 17+ and Android SDK build-tools 33):

```bash
cd img_apk
cp build.env.example build.env   # set ANDROID_SDK_ROOT
./build.sh
```

### 6. Optional: compile the native decoder

Pure Python can decode ETC/ASTC too, just 90–150× slower. The app's **APK 直解** tab has a "compile decoder core" button that builds `libtexdec.so` into `~/.unity_native/`. Or from the shell:

```bash
bash ~/unity_tool.sh native
```

## Usage

1. Start the backend in Termux with `bash ~/unity_tool.sh start`, then leave Termux in the background. You should see a persistent notification — that means the system hasn't frozen it.
2. Open the app. A green dot reading `backend v0.9.x` at the top means it's connected.
3. **APK 直解** tab: pick a package → enter a task name → tick what you want → start.
4. Browse the results in **素材库 (asset browser)** — images zoom, audio plays.

## Known limitations

- **Android 12+ app freezer.** In the background, Termux may be `SIGSTOP`ped by the Cached App Freezer after ~10 seconds, which looks like "the UI is there but nothing responds". Setting battery optimisation to "Unrestricted" for both Termux and this app fixes it. Verified on a real device (iQOO Neo11 / OriginOS).
- **Texture decoding is single-threaded.** Roughly 150–225 ms per asset; of ~60k objects about 8.6k actually need decoding, so a first run takes 10+ minutes. Re-runs skip existing outputs and finish in seconds.
- **Compressed textures can't be written back.** ASTC/ETC/DXT can't be re-encoded on-device, so texture replacement only supports uncompressed textures and PNG write-back.
- **APK direct extraction does not resume.** Each run re-unpacks into a temp directory. The **导出素材** tab does support resuming.

## Legal

This tool only parses file formats; it ships with no game assets. Use it only for:

- Assets of apps **you own or have purchased**, for personal backup, learning, or modding
- No piracy, no redistribution, no commercial use
- The repository and its releases **contain no game assets**

## License

[AGPL-3.0](LICENSE)

You are free to use, modify and distribute this project. Any derivative work — including one offered to others as a network service — must also be released under AGPL-3.0.

**For closed-source commercial use, written permission from the author is required.**

## Third-party components

See [THIRD_PARTY.md](THIRD_PARTY.md). Key dependencies: [UnityPy](https://github.com/K0lb3/UnityPy) (MIT), [vgmstream](https://github.com/vgmstream/vgmstream), [FFmpeg](https://ffmpeg.org/) (LGPL).
