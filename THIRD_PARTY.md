# 第三方组件与许可证

本项目自身以 AGPL-3.0 发布。以下是运行时依赖的第三方组件，各自遵循其原始许可证。

## 核心依赖

| 组件 | 用途 | 许可证 | 链接 |
|---|---|---|---|
| UnityPy | Unity 资源解析 | MIT | https://github.com/K0lb3/UnityPy |
| vgmstream | FSB5 → WAV 解码 | 见仓库 | https://github.com/vgmstream/vgmstream |
| FFmpeg | 序列帧合成视频 | LGPL-2.1+（Termux 版可能启用 GPL 组件） | https://ffmpeg.org/ |
| Pillow | PNG 编码与图像处理 | MIT-CMU | https://python-pillow.org/ |

## 纹理与音频辅助

| 组件 | 用途 | 链接 |
|---|---|---|
| texture2ddecoder | BCn / ETC / ASTC 解码 | https://github.com/K0lb3/texture2ddecoder |
| astc-encoder-py | ASTC 解码绑定 | https://github.com/K0lb3/astc-encoder-py |
| etcpak | ETC1/ETC2 编解码 | https://github.com/wolfpld/etcpak |
| fmod_toolkit | FMOD 音频容器 | https://github.com/K0lb3/fmod_toolkit |
| pyfmodex | FMOD 绑定 | https://github.com/tympanix/pyfmodex |
| tpk_ar | KTX / PKM / PVR 容器 | https://github.com/K0lb3/tpk_ar |
| brotli | Crunch 解压 | https://github.com/google/brotli |
| lz4 | LZ4 压缩 | https://github.com/lz4/lz4 |

## 关于 AGPL 与这些依赖的兼容性

上述依赖均为宽松许可证（MIT / BSD / Apache / LGPL），与 AGPL-3.0 兼容：可以把它们与本项目一起分发，不会改变本项目自身的许可证。

FFmpeg 是以**独立进程**方式调用的（`subprocess`），不进行链接，因此不构成衍生作品，其许可证不会传染到本项目。

## 原生解码内核

`img_apk` 的 `libtexdec.so` 由本项目自带 C 源码在设备上编译，不包含上述第三方库的代码。

---

如发现遗漏或需要补充的组件声明，欢迎提 Issue。
