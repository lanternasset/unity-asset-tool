#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Unity 素材导出工具后端 v0.6-test
- 图片: Texture2D / Sprite 导出 PNG
- 音频: AudioClip 按原始字节落盘 (ogg/wav/m4a/fsb/bin), FSB5 可解码 WAV
- 断点续跑: 任务目录 .progress.json 记录进度/计数/配置, 进程被杀后重启可从原处接着
- 历史记录: ~/.unity_history.json 记录任务名, 供前端回填, 同任务不重复重写
- 去重: 已存在的产物跳过, 不重复解码 / 写盘
- 免 root, 依赖 Termux 已装的 UnityPy / Pillow
- 输出目录: /storage/emulated/0/<任务名>/{贴图, Sprite, 音频}
- 启动: python3 unity_img_tool.py  (壳 APK / 浏览器访问 http://localhost:8080)
"""
import os, sys, types, re, io, gc, json, time, shutil, subprocess, threading, traceback, tempfile, zipfile
import struct, math
from concurrent.futures import ThreadPoolExecutor, as_completed
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
try:
    from http.server import ThreadingHTTPServer as HTTPServer   # 多线程: 单个挂住的连接不会堵死整条队列
except ImportError:
    from http.server import HTTPServer
from urllib.parse import urlparse, parse_qs
from PIL import Image

# ===================== 配置区(后续更新改这里) =====================
VERSION = "0.9.30-test"
ROOT_OUT = "/storage/emulated/0"          # 任务输出根目录, 任务名作为子目录
DEFAULT_SRC = "/storage/emulated/0/解析"    # 默认资源目录(界面可改)
PORT = 8080
EXPORT_TEX = True    # 默认导出 Texture2D
EXPORT_SPRITE = True # 默认导出 Sprite
EXPORT_AUDIO = False # 默认导出音频
AUDIO_DECODE = False # FSB5 解码为 WAV(需 Termux 装 vgmstream); 关则存原始 .fsb
KEEP_FSB = False     # 解码成功后是否保留中间 .fsb
KEEP_FAIL_FSB = False # 解码失败后是否保留 .fsb; 删掉则只在日志留 path_id/文件名

PROGRESS_NAME = ".progress.json"           # 任务目录下的断点进度文件
HISTORY_FILE = os.path.join(os.path.expanduser("~"), ".unity_history.json")
HISTORY_MAX = 20                           # 保留最近任务条数
FLUSH_EVERY = 10                           # 已废弃: 进度改为时间驱动(1.5s 落盘 / 3s 日志)
PNG_COMPRESS = 3                           # PNG 压缩级别: 1 最快体积大, 9 最慢体积小
AUDIO_JOBS = 3                             # 音频解码并行度(线程池跑 vgmstream 子进程); 1=串行, 图片始终串行
VIDEO_FPS = 12                             # 序列帧转视频默认帧率
VIDEO_LOOP = 1                             # 序列帧默认循环次数
VIDEO_CRF = 18                             # x264 质量: 越小越清晰(18 近无损, 23 默认, 28 偏糊)
VIDEO_PRESET = "slow"                      # x264 编码档: slow/medium/fast, 越慢同画质越清晰
VIDEO_IMG_EXTS = (".png", ".jpg", ".jpeg", ".webp")

# ---- 素材库(管理器)配置 ----
PROJECTS_FILE = os.path.join(os.path.expanduser("~"), ".unity_projects.json")
SAFE_ROOT = "/storage/emulated/0/"
LIB_IMG_EXT = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp")
LIB_AUD_EXT = (".ogg", ".wav", ".mp3", ".m4a", ".aac", ".flac", ".opus", ".fsb", ".bin")
LIB_VID_EXT = (".mp4", ".webm", ".m4v", ".mov")
LIB_MIME = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".webp": "image/webp", ".gif": "image/gif", ".bmp": "image/bmp",
    ".ogg": "audio/ogg", ".wav": "audio/wav", ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4", ".aac": "audio/aac", ".flac": "audio/flac",
    ".opus": "audio/ogg", ".mp4": "video/mp4", ".webm": "video/webm",
    ".m4v": "video/mp4", ".mov": "video/quicktime",
}

# ---- APK 直解配置 ----
APK_ACCEPT_EXT = (".apk", ".zip", ".xapk", ".apks", ".aab")
APK_SERIAL_EXT = (".assets", ".unity3d", ".bundle", ".ab")   # Unity 序列化 / 资源包
APK_RES_EXT = (".ress", ".resource")                          # .resS / .resource 外部数据
APK_GENERIC_SKIP = ("meta-inf", "res", "lib", "kotlin", "assets/bin/data/managed")
GODOT_IMG_EXT = (".stex", ".ctex")
GODOT_AUD_EXT = (".oggstr", ".sample", ".wav", ".ogg", ".mp3", ".m4a")
GODOT_RAW_EXT = (".png", ".jpg", ".jpeg", ".webp")
APK_SCAN_ROOTS = ("/storage/emulated/0",)
APK_SCAN_DEPTH = 3
APK_SCAN_MAX = 300
# =================================================================

VGM_CLI = shutil.which("vgmstream-cli")
FFMPEG_CLI = shutil.which("ffmpeg")

# ---- fmod 空壳补丁: 必须在 import UnityPy 之前 ----
def _patch_fmod():
    if "fmod_toolkit" not in sys.modules:
        m = types.ModuleType("fmod_toolkit")
        m.raw_to_wav = lambda *a, **k: {}
        sys.modules["fmod_toolkit"] = m
_patch_fmod()

try:
    import UnityPy  # noqa: E402
    from UnityPy.helpers.ResourceReader import get_resource_data  # noqa: E402
    from UnityPy.enums import TextureFormat  # noqa: E402
    UNITYPY_OK = True
    UNITYPY_ERR = ""
except BaseException as _upy_err:  # 软依赖: 缺库也要能起服务, 只是 Unity 相关流程不可用
    UnityPy = None
    get_resource_data = None
    TextureFormat = None
    UNITYPY_OK = False
    UNITYPY_ERR = "%s: %s" % (type(_upy_err).__name__, _upy_err)


def _need_unitypy():
    """Unity 流程统一前置检查: 缺 UnityPy 时抛可执行提示, 而不是 import 阶段让整个进程起不来。"""
    if not UNITYPY_OK:
        raise RuntimeError("缺 UnityPy, 先 pip install UnityPy 再试 (" + UNITYPY_ERR + ")")

STATE = {
    "running": False, "done": False, "error": "", "phase": "idle",
    "paused": False, "resume": False,
    "processed": 0, "total": 0, "ok": 0, "fail": 0, "skip": 0,
    "aok": 0, "afail": 0, "unsup": 0, "etcdec": 0,
    "cur": "", "logs": [], "task": "", "out_dir": "", "cfg": {},
    "mode": "export", "scan_items": [], "stage": "",
}
LOCK = threading.Lock()
PAUSE_EVT = threading.Event()   # set=运行, clear=暂停; 初始放行
PAUSE_EVT.set()


def _log(msg):
    with LOCK:
        STATE["logs"].append("[%s] %s" % (time.strftime("%H:%M:%S"), msg))
        STATE["logs"] = STATE["logs"][-400:]


def _load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _save_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def _safe_name(n):
    return re.sub(r'[\\/:*?"<>|]', "_", str(n or "")).strip() or "unnamed"


def _progress_path(out):
    return os.path.join(out, PROGRESS_NAME)


def _record_history(name, src, finished):
    hist = _load_json(HISTORY_FILE, [])
    if not isinstance(hist, list):
        hist = []
    hist = [h for h in hist if isinstance(h, dict) and h.get("name") != name]
    hist.append({"name": name, "src": src, "finished": bool(finished),
                  "updated": int(time.time())})
    hist = hist[-HISTORY_MAX:]
    try:
        _save_json(HISTORY_FILE, hist)
    except Exception:
        pass
    return hist


# ===================== 素材库: 项目登记 / 分类扫描 =====================
def _load_projects():
    lst = _load_json(PROJECTS_FILE, [])
    return lst if isinstance(lst, list) else []


def _save_projects(lst):
    try:
        _save_json(PROJECTS_FILE, lst)
    except Exception:
        pass


def _register_project(path, name="", added="auto"):
    """登记产物目录到素材库; 目录不存在或已登记则跳过。不删除任何文件。"""
    path = os.path.abspath((path or "").strip())
    if not path or not os.path.isdir(path):
        return
    lst = _load_projects()
    for p in lst:
        if os.path.abspath(p.get("path", "")) == path:
            return
    pid = format(abs(hash(path)) % (10 ** 12), "x")
    lst.append({"id": pid, "name": name or os.path.basename(path.rstrip("/")),
                "path": path, "added": added, "updated": int(time.time())})
    _save_projects(lst)


def _lib_classify(rel_dir, fname):
    """按一级子目录名优先归类, 扩展名兜底。返回 image/sprite/audio/video/None。"""
    low_dir = rel_dir.lower()
    if "sprite" in low_dir or "精灵" in rel_dir:
        return "sprite"
    if "音频" in rel_dir or "audio" in low_dir:
        return "audio"
    if "视频" in rel_dir or "video" in low_dir:
        return "video"
    ext = os.path.splitext(fname)[1].lower()
    if ext in LIB_AUD_EXT:
        return "audio"
    if ext in LIB_VID_EXT:
        return "video"
    if ext in LIB_IMG_EXT:
        return "image"
    return None


def _scan_project_files(path):
    """遍历项目目录, 返回 [{name,path,size,cat,rel}], 跳过隐藏文件与隐藏目录。"""
    items = []
    for root, dirs, names in os.walk(path):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        rel = os.path.relpath(root, path)
        for n in sorted(names):
            if n.startswith("."):
                continue
            cat = _lib_classify(rel, n)
            if not cat:
                continue
            full = os.path.join(root, n)
            try:
                size = os.path.getsize(full)
            except OSError:
                size = 0
            relp = n if rel == "." else os.path.join(rel, n)
            items.append({"name": n, "path": full, "size": size,
                          "cat": cat, "rel": relp})
    return items


def _safe_lib_path(p):
    """限制文件接口只能读公共存储根下, 防路径穿越。"""
    p = os.path.abspath((p or "").strip())
    return p if p.startswith(SAFE_ROOT) and os.path.isfile(p) else None


def _safe_lib_dir(p):
    p = os.path.abspath((p or "").strip())
    return p if p.startswith(SAFE_ROOT) and os.path.isdir(p) else None


def _apk_should_skip(low):
    """按路径段判断是否属于无需直读的目录(避免子串误伤, 如 pictures/ 含 res/)。"""
    for p in APK_GENERIC_SKIP:
        if low == p or low.startswith(p + "/"):
            return True
    return False


def _apk_scan_zip(apks):
    """扫 APK(可含分包): 分出 Unity 序列化 / 外部资源 / 直读媒体, 并判定引擎。
    每个条目存 (zip路径, ZipInfo), 便于从对应分包取数据。"""
    serials, ress, media, names, unreadable = [], [], [], [], []
    impl = ""
    for zp in apks:
        try:
            zf = zipfile.ZipFile(zp)
        except Exception:
            unreadable.append(zp)
            continue
        with zf:
            for info in zf.infolist():
                if info.is_dir() or info.file_size <= 0:
                    continue
                low = info.filename.lower()
                names.append(low)
                if low.endswith(APK_RES_EXT):
                    ress.append((zp, info))
                    continue
                base = low.rsplit("/", 1)[-1]
                in_data = "assets/bin/data/" in low
                if low.endswith(APK_SERIAL_EXT) or (
                        in_data and (base.startswith("sharedassets")
                                     or base.startswith("level")
                                     or base.startswith("globalgamemanagers"))):
                    serials.append((zp, info))
                    continue
                if _apk_should_skip(low):
                    continue
                if low.endswith(LIB_IMG_EXT + LIB_AUD_EXT + LIB_VID_EXT):
                    media.append((zp, info))
    if any(n.endswith("assets/bin/data/managed/metadata/global-metadata.dat") for n in names):
        impl = "IL2CPP"
    elif any(n.endswith("assets/bin/data/managed/assembly-csharp.dll") for n in names):
        impl = "Mono"
    is_godot = any(n.endswith(".stex") or n.endswith(".ctex")
                   or n.endswith(".gd.remap") or n.endswith(".gdc")
                   or "/.import/" in n for n in names)
    is_rpgmv = any(n in ("assets/www/js/rpg_core.js",
                         "assets/www/js/rmmz_core.js",
                         "assets/www/game.rpgproject") for n in names) \
        or any(n.startswith(RPGMV_IMG_PRE) for n in names)
    is_rpgmv_enc = any(n.endswith(".rpgmvp") or n.endswith(".rpgmvo")
                       or n.endswith(".png_") or n.endswith(".ogg_") for n in names)
    engines = []
    if is_godot:
        engines.append("Godot 4" if any(n.endswith(".ctex") for n in names) else "Godot 3")
    if serials:
        engines.append("Unity" + (("/" + impl) if impl else ""))
    if is_rpgmv:
        engines.append("RPG Maker MV/MZ")
    elif is_rpgmv_enc:
        engines.append("RPG Maker(加密)")
    if not engines:
        engines.append("通用(按扩展名直扫)")
    if is_rpgmv:
        media = [(z, i) for (z, i) in media
                 if not i.filename.lower().startswith("assets/www/")]
    return {"serials": serials, "ress": ress, "media": media,
            "engine": " + ".join(engines), "godot": is_godot,
            "rpgmv": is_rpgmv, "rpgmv_enc": is_rpgmv_enc,
            "unreadable": unreadable}


def _apk_extract(pairs, dest):
    """把 (zip, entry) 平铺写到 dest(只取文件名), 边写边报进度。"""
    os.makedirs(dest, exist_ok=True)
    used, done, total, cache = set(), 0, len(pairs), {}
    try:
        for zp, info in pairs:
            base = _safe_name(os.path.basename(info.filename))
            if not base:
                continue
            if base in used:
                stem, ext = os.path.splitext(base)
                k = 2
                while "%s_%d%s" % (stem, k, ext) in used:
                    k += 1
                base = "%s_%d%s" % (stem, k, ext)
            used.add(base)
            try:
                if zp not in cache:
                    cache[zp] = zipfile.ZipFile(zp)
                with cache[zp].open(info) as src, open(os.path.join(dest, base), "wb") as dst:
                    shutil.copyfileobj(src, dst, 1024 * 1024)
            except Exception:
                pass
            done += 1
            if done % 8 == 0 or done == total:
                with LOCK:
                    STATE["processed"] = done
                    STATE["cur"] = base
    finally:
        for zf in cache.values():
            try: zf.close()
            except Exception: pass
    return dest


def _apk_generic(pairs, out, do_decode):
    """直读包里现成的图片/音频/视频(非 Unity 序列化), 平铺落到分类目录。"""
    dirs = {"image": os.path.join(out, "贴图"), "sprite": os.path.join(out, "贴图"),
            "audio": os.path.join(out, "音频"), "video": os.path.join(out, "视频")}
    for d in set(dirs.values()):
        os.makedirs(d, exist_ok=True)
    cnt = {"image": 0, "audio": 0, "video": 0, "fail": 0}
    used, fsb_tasks, cache = set(), [], {}
    try:
        for i, (zp, info) in enumerate(pairs):
            rel = info.filename.replace("/", "__")
            nm = re.sub(r'[\\/:*?"<>|]+', "_", rel)
            if not nm:
                continue
            if nm in used:
                stem, ext = os.path.splitext(nm)
                k = 2
                while "%s_%d%s" % (stem, k, ext) in used:
                    k += 1
                nm = "%s_%d%s" % (stem, k, ext)
            used.add(nm)
            low = nm.lower()
            if low.endswith(LIB_AUD_EXT):
                cat = "audio"
            elif low.endswith(LIB_VID_EXT):
                cat = "video"
            else:
                cat = "image"
            dst = os.path.join(dirs[cat], nm)
            try:
                if zp not in cache:
                    cache[zp] = zipfile.ZipFile(zp)
                with cache[zp].open(info) as src, open(dst, "wb") as f:
                    shutil.copyfileobj(src, f, 1024 * 1024)
                cnt[cat] += 1
                if do_decode and low.endswith(".fsb") and VGM_CLI:
                    fsb_tasks.append((dst, os.path.splitext(dst)[0] + ".wav"))
            except Exception:
                cnt["fail"] += 1
            if i % 50 == 0:
                with LOCK:
                    STATE["cur"] = "直读媒体 " + nm
    finally:
        for zf in cache.values():
            try: zf.close()
            except Exception: pass
    if fsb_tasks:
        with ThreadPoolExecutor(max_workers=max(1, AUDIO_JOBS)) as ex:
            for fp, wp in fsb_tasks:
                if ex.submit(_decode_one, fp, wp).result() == "ok":
                    if not KEEP_FSB:
                        try: os.remove(fp)
                        except OSError: pass
                elif not KEEP_FAIL_FSB:
                    try: os.remove(fp)
                    except OSError: pass
    return cnt


def _beat(fn, label, every=3.0):
    """跑阻塞操作并每 N 秒打一次心跳日志, 避免界面长时间无输出像卡死。"""
    box = {}
    def _run():
        try:
            box["v"] = fn()
        except BaseException as e:
            box["e"] = e
    t0 = time.time()
    th = threading.Thread(target=_run, daemon=True)
    th.start()
    while th.is_alive():
        th.join(every)
        if th.is_alive():
            _log("%s… 已 %.0f 秒" % (label, time.time() - t0))
    if "e" in box:
        raise box["e"]
    _log("%s 完成, 耗时 %.1f 秒" % (label, time.time() - t0))
    return box.get("v")


def _godot_payload(data):
    """Godot 的 .stex/.ctex/.oggstr 外壳不解析, 直接按魔数定位有效载荷:
    PNG / WebP / JPEG / Ogg。返回 (kind, payload) 或 None。"""
    i = data.find(b"\x89PNG\r\n\x1a\n")
    if i >= 0:
        return "png", data[i:]
    i = data.find(b"RIFF")
    while i >= 0:
        if data[i + 8:i + 12] == b"WEBP":
            return "webp", data[i:]
        i = data.find(b"RIFF", i + 4)
    i = data.find(b"OggS")
    if i >= 0:
        return "ogg", data[i:]
    i = data.find(b"\xff\xd8\xff")
    if i >= 0:
        return "jpg", data[i:]
    return None


# ---- 内置 ETC1 / ETC2 / EAC 解码器(L3): 手机端不用外部工具也能解压缩纹理 ----
# 移植自 texture2ddecoder 的 etc.cpp, 已与参考实现逐像素比对(ETC1/ETC2/ETC2A8 全等)
WRITE_ORDER = (0, 4, 8, 12, 1, 5, 9, 13, 2, 6, 10, 14, 3, 7, 11, 15)
WRITE_ORDER_REV = (15, 11, 7, 3, 14, 10, 6, 2, 13, 9, 5, 1, 12, 8, 4, 0)
WROW = tuple(i >> 2 for i in WRITE_ORDER)
WCOL4 = tuple((i & 3) * 4 for i in WRITE_ORDER)
RROW = tuple(i >> 2 for i in WRITE_ORDER_REV)
RCOL4 = tuple((i & 3) * 4 for i in WRITE_ORDER_REV)
WRITE_ORDER_REV = (15, 11, 7, 3, 14, 10, 6, 2, 13, 9, 5, 1, 12, 8, 4, 0)

_T = ((2, 8), (5, 17), (9, 29), (13, 42), (18, 60), (24, 80), (33, 106), (47, 183))
_MODS = []
for _t in _T:
    _MODS.extend([_t[0], _t[1], -_t[0], -_t[1]])
# _MODS[table*4+sel], sel in 0..3
_CL = []
for _m in _MODS:
    _CL.append([0 if (c + _m) < 0 else (255 if (c + _m) > 255 else (c + _m))
                for c in range(-256, 512)])

DIST = (3, 6, 11, 16, 23, 32, 41, 64)

AMOD = (
    (-3, -6, -9, -15, 2, 5, 8, 14), (-3, -7, -10, -13, 2, 6, 9, 12),
    (-2, -5, -8, -13, 1, 4, 7, 12), (-2, -4, -6, -13, 1, 3, 5, 12),
    (-3, -6, -8, -12, 2, 5, 7, 11), (-3, -7, -9, -11, 2, 6, 8, 10),
    (-4, -7, -8, -11, 3, 6, 7, 10), (-3, -5, -8, -11, 2, 4, 7, 10),
    (-2, -6, -8, -10, 1, 5, 7, 9), (-2, -5, -8, -10, 1, 4, 7, 9),
    (-2, -4, -8, -10, 1, 3, 7, 9), (-2, -5, -7, -10, 1, 4, 6, 9),
    (-3, -4, -7, -10, 2, 3, 6, 9), (-1, -2, -3, -10, 0, 1, 2, 9),
    (-4, -6, -8, -9, 3, 5, 7, 8), (-3, -5, -7, -9, 2, 4, 6, 8),
)
# alpha clamp table: index = 1024 + value  (value range roughly -183*15..255+183*15)
_ACL = [0 if v < 0 else (255 if v > 255 else v) for v in range(-4096, 4096)]

SUB0 = (0, 0, 0, 0, 0, 0, 0, 0, 1, 1, 1, 1, 1, 1, 1, 1)
SUB1 = (0, 0, 1, 1, 0, 0, 1, 1, 0, 0, 1, 1, 0, 0, 1, 1)

_OFF = 256  # offset used by _CL indexing (c + 256 in 0..767)


def _delta(b):
    return (b << 3 & 0x18) - (b << 3 & 0x20)


def _block_etc(d, out, o, row, transparent=False, obaq=1, force_diff=False):
    """Decode one 8-byte ETC block into `out` (RGBA bytearray) at top-left."""
    d3 = d[3]
    code0 = d3 >> 5
    code1 = (d3 >> 2) & 7
    table = SUB1 if (d3 & 1) else SUB0

    if force_diff or (d3 & 2):
        r = d[0] & 0xF8
        dr = _delta(d[0])
        g = d[1] & 0xF8
        dg = _delta(d[1])
        b = d[2] & 0xF8
        db = _delta(d[2])
        rp, gp, bp = r + dr, g + dg, b + db
        if rp < 0 or rp > 255:
            # T mode
            c0 = ((d[0] << 3 & 0xC0) | (d[0] << 4 & 0x30) | (d[0] >> 1 & 0xC) | (d[0] & 3),
                  (d[1] & 0xF0) | (d[1] >> 4),
                  (d[1] & 0x0F) | ((d[1] << 4) & 0xFF))
            c1 = ((d[2] & 0xF0) | (d[2] >> 4),
                  (d[2] & 0x0F) | ((d[2] << 4) & 0xFF),
                  (d[3] & 0xF0) | (d[3] >> 4))
            dist = DIST[((d[3] >> 1) & 6) | (d[3] & 1)]
            A = _ACL
            cs = (c0 + (255,),
                  (A[c1[0] + dist + 4096], A[c1[1] + dist + 4096], A[c1[2] + dist + 4096], 255),
                  c1 + (255,),
                  (A[c1[0] - dist + 4096], A[c1[1] - dist + 4096], A[c1[2] - dist + 4096], 255))
            j = (d[6] << 8) | d[7]
            k = ((d[4] << 8) | d[5]) << 1
            for i in range(16):
                px = cs[(k & 2) | (j & 1)]
                if transparent and not obaq and px[3] == 0:
                    pass
                p = o + WROW[i] * row + WCOL4[i]
                out[p] = px[0]; out[p + 1] = px[1]; out[p + 2] = px[2]; out[p + 3] = px[3]
                j >>= 1; k >>= 1
            return
        if gp < 0 or gp > 255:
            # H mode
            h0 = (d[0] << 1 & 0xF0) | (d[0] >> 3 & 0xF)
            t_ = ((d[0] << 5 & 0xE0) | (d[1] & 0x10))
            h1 = t_ | (t_ >> 4)
            t_ = (d[1] & 8) | (d[1] << 1 & 6) | (d[2] >> 7)
            h2 = t_ | ((t_ << 4) & 0xFF)
            h3 = (d[2] << 1 & 0xF0) | (d[2] >> 3 & 0xF)
            t_ = (d[2] << 5 & 0xE0) | (d[3] >> 3 & 0x10)
            h4 = t_ | (t_ >> 4)
            h5 = (d[3] << 1 & 0xF0) | (d[3] >> 3 & 0xF)
            dd = (d[3] & 4) | (d[3] << 1 & 2)
            if (h0 > h3 or (h0 == h3 and (h1 > h4 or (h1 == h4 and h2 >= h5)))):
                dd += 1
            dist = DIST[dd]
            A = _ACL
            cs = ((A[h0 + dist + 4096], A[h1 + dist + 4096], A[h2 + dist + 4096], 255),
                  (A[h0 - dist + 4096], A[h1 - dist + 4096], A[h2 - dist + 4096], 255),
                  (A[h3 + dist + 4096], A[h4 + dist + 4096], A[h5 + dist + 4096], 255),
                  (A[h3 - dist + 4096], A[h4 - dist + 4096], A[h5 - dist + 4096], 255))
            j = (d[6] << 8) | d[7]
            k = ((d[4] << 8) | d[5]) << 1
            for i in range(16):
                px = cs[(k & 2) | (j & 1)]
                p = o + WROW[i] * row + WCOL4[i]
                out[p] = px[0]; out[p + 1] = px[1]; out[p + 2] = px[2]; out[p + 3] = px[3]
                j >>= 1; k >>= 1
            return
        if bp < 0 or bp > 255:
            # planar
            p0r = (d[0] << 1 & 0xFC) | (d[0] >> 5 & 3)
            p0g = (d[0] << 7 & 0x80) | (d[1] & 0x7E) | (d[0] & 1)
            t_ = (d[1] << 7 & 0x80) | (d[2] << 2 & 0x60) | (d[2] << 3 & 0x18) | (d[3] >> 5 & 4)
            p0b = t_ | (t_ >> 6)
            p1r = (d[3] << 1 & 0xF8) | (d[3] << 2 & 4) | (d[3] >> 5 & 3)
            p1g = (d[4] & 0xFE) | (d[4] >> 7)
            t_ = (d[4] << 7 & 0x80) | (d[5] >> 1 & 0x7C)
            p1b = t_ | (t_ >> 6)
            p2r = (d[5] << 5 & 0xE0) | (d[6] >> 3 & 0x1C) | (d[5] >> 1 & 3)
            p2g = (d[6] << 3 & 0xF8) | (d[7] >> 5 & 0x6) | (d[6] >> 4 & 1)
            p2b = (d[7] << 2 & 0xFF) | (d[7] >> 4 & 3)
            dr1, dg1, db1 = p1r - p0r, p1g - p0g, p1b - p0b
            dr2, dg2, db2 = p2r - p0r, p2g - p0g, p2b - p0b
            cl = _ACL
            for y in range(4):
                rb = o + y * row
                rr_ = 4 * p0r + 2 + y * dr2
                gg_ = 4 * p0g + 2 + y * dg2
                bb_ = 4 * p0b + 2 + y * db2
                for x in range(4):
                    p = rb + x * 4
                    out[p] = cl[((rr_ + x * dr1) >> 2) + 4096]
                    out[p + 1] = cl[((gg_ + x * dg1) >> 2) + 4096]
                    out[p + 2] = cl[((bb_ + x * db1) >> 2) + 4096]
                    out[p + 3] = 255
            return
        # differential
        c0r = r | (r >> 5)
        c0g = g | (g >> 5)
        c0b = b | (b >> 5)
        v = rp & 0xFF
        c1r = v | (v >> 5)
        v = gp & 0xFF
        c1g = v | (v >> 5)
        v = bp & 0xFF
        c1b = v | (v >> 5)
        ca = (c0r, c0g, c0b)
        cb = (c1r, c1g, c1b)
        base = (code0 * 4, code1 * 4)
    else:
        c0r = (d[0] & 0xF0) | (d[0] >> 4)
        c1r = (d[0] & 0x0F) | ((d[0] << 4) & 0xFF)
        c0g = (d[1] & 0xF0) | (d[1] >> 4)
        c1g = (d[1] & 0x0F) | ((d[1] << 4) & 0xFF)
        c0b = (d[2] & 0xF0) | (d[2] >> 4)
        c1b = (d[2] & 0x0F) | ((d[2] << 4) & 0xFF)
        ca = (c0r, c0g, c0b)
        cb = (c1r, c1g, c1b)
        base = (code0 * 4, code1 * 4)

    j = (d[6] << 8) | d[7]
    k = (d[4] << 8) | d[5]
    cl = _CL
    for i in range(16):
        s = table[i]
        if s:
            m = base[1] + (j & 1)
            c = cb
        else:
            m = base[0] + (j & 1)
            c = ca
        if k & 1:
            m += 2
        t = cl[m]
        p = o + WROW[i] * row + WCOL4[i]
        out[p] = t[c[0] + _OFF]
        out[p + 1] = t[c[1] + _OFF]
        out[p + 2] = t[c[2] + _OFF]
        out[p + 3] = 255
        j >>= 1
        k >>= 1


def _etc1_block(d, out, o, row):
    d3 = d[3]
    code0 = d3 >> 5
    code1 = (d3 >> 2) & 7
    table = SUB1 if (d3 & 1) else SUB0
    if d3 & 2:
        r = d[0] & 0xF8; g = d[1] & 0xF8; b = d[2] & 0xF8
        c0 = (r | (r >> 5), g | (g >> 5), b | (b >> 5))
        r = (r + _delta(d[0])) & 0xFF
        g = (g + _delta(d[1])) & 0xFF
        b = (b + _delta(d[2])) & 0xFF
        c1 = (r | (r >> 5), g | (g >> 5), b | (b >> 5))
    else:
        c0 = ((d[0] & 0xF0) | (d[0] >> 4), (d[1] & 0xF0) | (d[1] >> 4),
              (d[2] & 0xF0) | (d[2] >> 4))
        c1 = ((d[0] & 0x0F) | ((d[0] << 4) & 0xFF), (d[1] & 0x0F) | ((d[1] << 4) & 0xFF),
              (d[2] & 0x0F) | ((d[2] << 4) & 0xFF))
    j = (d[6] << 8) | d[7]
    k = (d[4] << 8) | d[5]
    cl = _CL
    b0 = code0 * 4
    b1 = code1 * 4
    for i in range(16):
        s = table[i]
        if s:
            m = b1 + (j & 1)
            c = c1
        else:
            m = b0 + (j & 1)
            c = c0
        if k & 1:
            m += 2
        t = cl[m]
        p = o + WROW[i] * row + WCOL4[i]
        out[p] = t[c[0] + _OFF]
        out[p + 1] = t[c[1] + _OFF]
        out[p + 2] = t[c[2] + _OFF]
        out[p + 3] = 255
        j >>= 1
        k >>= 1


def _decode(data, w, h, alpha=False, etc1=False):
    out = bytearray(w * h * 4)
    bw = (w + 3) // 4
    bh = (h + 3) // 4
    bpp = 16 if alpha else 8
    off = 0
    for by in range(bh):
        y0 = by * 4
        for bx in range(bw):
            x0 = bx * 4
            if x0 + 4 <= w and y0 + 4 <= h:
                # fast path: block fully inside, rows are contiguous within image
                blk = data[off:off + bpp]
                off += bpp
                if alpha:
                    _etc2a8_into(blk, out, (y0 * w + x0) * 4, w * 4)
                elif etc1:
                    _etc1_block(blk, out, (y0 * w + x0) * 4, w * 4)
                else:
                    _block_etc(blk, out, (y0 * w + x0) * 4, w * 4)
            else:
                # edge block: decode into temp 4x4 then copy pixel by pixel
                blk = data[off:off + bpp]
                off += bpp
                tmp = bytearray(64)
                if alpha:
                    _etc2a8_into(blk, tmp, 0, 16)
                elif etc1:
                    _etc1_block(blk, tmp, 0, 16)
                else:
                    _block_etc(blk, tmp, 0, 16)
                for y in range(4):
                    gy = y0 + y
                    if gy >= h:
                        break
                    for x in range(4):
                        gx = x0 + x
                        if gx >= w:
                            break
                        s = (y * 4 + x) * 4
                        p = (gy * w + gx) * 4
                        out[p:p + 4] = tmp[s:s + 4]
    return bytes(out)


def _etc2a8_into(d, out, o, row):
    _block_etc(d[8:16], out, o, row)
    a = d[0:8]
    if a[1] & 0xF0:
        mult = a[1] >> 4
        tb = AMOD[a[1] & 0x0F]
        l = int.from_bytes(a, "big")
        for i in range(16):
            al = _ACL[a[0] + mult * tb[(l >> (3 * i)) & 7] + 4096]
            p = o + RROW[i] * row + RCOL4[i] + 3
            out[p] = al
    else:
        for i in range(16):
            out[o + (i >> 2) * row + (i & 3) * 4 + 3] = a[0]


def decode_rgba(data, w, h, kind="etc2"):
    if kind == "etc1":
        return _decode(data, w, h, False, True)
    if kind == "etc2a8":
        return _decode(data, w, h, True, False)
    return _decode(data, w, h, False, False)


# Unity TextureFormat -> 本解码器支持的 kind
UNITY_ETC_FMT = {34: "etc1", 45: "etc2", 46: "etc2a1", 47: "etc2a8"}   # ETC_RGB4 / ETC2_RGB / ETC2_RGBA8
# Unity TextureFormat -> ASTC 块尺寸(RGB/RGBA 两套枚举, 块布局相同)
UNITY_ASTC_BLK = {48: (4, 4), 49: (5, 5), 50: (6, 6), 51: (8, 8), 52: (10, 10), 53: (12, 12),
                  54: (4, 4), 55: (5, 5), 56: (6, 6), 57: (8, 8), 58: (10, 10), 59: (12, 12)}
# Unity TextureFormat -> PVRTC 变体(2bpp/4bpp, 带 a 的是 RGBA)
UNITY_PVRTC_FMT = {30: "pvrtc2", 31: "pvrtc2a", 32: "pvrtc4", 33: "pvrtc4a"}
# BC / DXT 系列(字节数: bc1/bc4 8, bc3/bc5/bc6/bc7 16)
UNITY_BC_FMT = {10: "bc1", 12: "bc3", 24: "bc6", 25: "bc7", 26: "bc4", 27: "bc5"}
UNITY_BC_BYTES = {"bc1": 8, "bc4": 8, "bc3": 16, "bc5": 16, "bc6": 16, "bc7": 16}
# Crunch 容器(Unity 专有): 解出来是 DXT 块
UNITY_CRUNCH_FMT = {28: "bc1", 29: "bc3", 41: "etc1"}


ETC_OTHER_MAGIC = (b"Basi", b"\xabKTX", b"PKM ", b"\x13\xab", b"PVR\x03", b"\x89PNG",
                    b"RIFF", b"OggS")


def _etc_guess(raw, w, h):
    """按长度推断 ETC 变体; 有 mipmap 链时取第一级。返回 (kind, payload) 或 (None, None)。"""
    if not raw:
        return None, None
    head = raw[:8]
    for mg in ETC_OTHER_MAGIC:
        if head[:len(mg)] == mg:
            return None, None          # Basis/KTX2/PKM/ASTC/PVR/PNG 等, 别硬解
    blocks = ((w + 3) // 4) * ((h + 3) // 4)
    n8 = blocks * 8
    n16 = blocks * 16
    L = len(raw)
    if L == n16:
        return "etc2a8", raw
    if L == n8:
        return "etc2", raw
    if n16 < L <= n16 + n16 // 3 + 32:
        return "etc2a8", raw[:n16]
    if n8 < L <= n8 + n8 // 3 + 32:
        return "etc2", raw[:n8]
    return None, None


def _etc_decode_blob(blob, w, h):
    """把纹理数据段解成 PIL 图。返回 (image, kind) 或 (None, None)。"""
    if w <= 0 or h <= 0 or w > 8192 or h > 8192 or not blob:
        return None, None
    kind, payload = _etc_guess(blob, w, h)
    if not kind:
        return None, None
    try:
        px = None
        need = ((w + 3) // 4) * ((h + 3) // 4) * (16 if kind == "etc2a8" else 8)
        if NATIVE["lib"] is not None and len(payload) >= need:
            px = native_etc(payload[:need], w, h, kind)
        if px is None:
            px = decode_rgba(payload, w, h, kind)
        return Image.frombytes("RGBA", (w, h), px), kind
    except Exception:
        return None, None


def _pkm_parse(data):
    """ETC1/ETC2 的 PKM 容器: 返回 (kind, w, h, 数据起点) 或 None。"""
    if len(data) < 16 or data[:6] not in (b"PKM 20", b"PKM 10"):
        return None
    fmt = (data[6] << 8) | data[7]
    ew = (data[8] << 8) | data[9]
    eh = (data[10] << 8) | data[11]
    w = (data[12] << 8) | data[13]
    h = (data[14] << 8) | data[15]
    if w <= 0 or h <= 0 or w > 8192 or h > 8192:
        w, h = ew, eh
    kinds = {0: "etc1", 1: "etc2a8", 2: "etc2", 3: "etc2a1"}
    kind = kinds.get(fmt)
    if not kind or w <= 0 or h <= 0:
        return None
    return (kind, w, h, 16)


def _pvr_parse(data):
    """PVR3 容器: 返回 (kind, w, h, 数据起点, two_bpp) 或 None。"""
    if len(data) < 52 or data[:4] != b"PVR\x03":
        return None
    pf = int.from_bytes(data[8:16], "little")
    h = int.from_bytes(data[24:28], "little")
    w = int.from_bytes(data[28:32], "little")
    meta = int.from_bytes(data[48:52], "little")
    if w <= 0 or h <= 0 or w > 8192 or h > 8192:
        return None
    off = 52 + meta
    pv = {0: ("pvrtc", 2), 1: ("pvrtc", 2), 2: ("pvrtc", 4), 3: ("pvrtc", 4),
          6: ("etc1", 0), 7: ("etc1", 0), 22: ("etc2", 0), 23: ("etc2a8", 0)}
    got = pv.get(pf)
    if not got:
        return None
    return (got[0], w, h, off, got[1])


_KTX2_ID = b"\xabKTX 20\xbb\r\n\x1a\n"
# KTX2 里的 vkFormat -> 我们的解码器。None 表示不支持
_KTX2_ASTC = {157: (4, 4), 158: (5, 4), 159: (5, 5), 160: (6, 5), 161: (6, 6),
              162: (8, 5), 163: (8, 6), 164: (8, 8), 165: (10, 5), 166: (10, 6),
              167: (10, 8), 168: (10, 10), 169: (12, 10), 170: (12, 12)}
for _k in list(_KTX2_ASTC):                     # sRGB 版本: 同尺寸, 像素值一样
    _KTX2_ASTC[_k + 14] = _KTX2_ASTC[_k]
_KTX2_BLK = {131: "bc1", 133: "bc1", 135: "bc3", 137: "bc3",
             139: "bc4", 141: "bc5", 143: "bc6", 145: "bc7",
             147: "etc2", 148: "etc2", 149: "etc2a1", 150: "etc2a1",
             151: "etc2a8", 152: "etc2a8"}


def _ktx2_parse(data):
    """KTX2 容器(未超压缩): 返回 (kind, w, h, 数据起点, 数据长度, bw, bh) 或 None。
    kind 为 'astc' 或 bc/etc 的名字。"""
    p = data[:128].find(_KTX2_ID)
    if p < 0:
        return None
    d = data[p:]
    if len(d) < 80:
        return None
    vk = int.from_bytes(d[12:16], "little")
    w = int.from_bytes(d[20:24], "little")
    h = int.from_bytes(d[24:28], "little")
    levels = int.from_bytes(d[40:44], "little")
    scheme = int.from_bytes(d[44:48], "little")
    if scheme != 0 or w <= 0 or h <= 0 or w > 8192 or h > 8192:
        return None
    if levels < 1:
        return None
    # level index 紧跟在 48 字节定长头 + 3×(offset,length) = 72 之后
    li = 72
    if len(d) < li + 24:
        return None
    off = int.from_bytes(d[li:li + 8], "little")
    ln = int.from_bytes(d[li + 8:li + 16], "little")
    if off <= 0 or ln <= 0 or off + ln > len(d):
        return None
    # vkFormat=0 + 无超压缩 + 长度正好是 4x4 块数×16 → Basis Universal 的 UASTC,
    # 它本身就是 ASTC 4x4 的子集, 可以直接用 ASTC 解码器吃(ETC1S 是码本+索引, 长度对不上, 会被挡在下面)
    if vk == 0:
        need = ((w + 3) // 4) * ((h + 3) // 4) * 16
        if ln == need:
            return ("uastc", w, h, p + off, need, 4, 4)
        return None
    if vk in _KTX2_ASTC:
        bw, bh = _KTX2_ASTC[vk]
        need = ((w + bw - 1) // bw) * ((h + bh - 1) // bh) * 16
        if ln < need:
            return None
        return ("astc", w, h, p + off, need, bw, bh)
    kind = _KTX2_BLK.get(vk)
    if kind:
        bpb = 16 if kind in ("bc3", "bc5", "bc6", "bc7", "etc2a8", "etc2a1") else 8
        nbx, nby = (w + 3) // 4, (h + 3) // 4
        need = nbx * nby * bpb
        if ln < need:
            return None
        return (kind, w, h, p + off, need, 0, 0)
    return None


def _godot_container(data, w, h):
    """Godot 包里内嵌的 PKM / PVR 容器: 解析头 + 长度校验, 拿现有解码器解。
    返回 (PIL 图, 描述, 头长) 或 (None, None, 0)。校验不过一律放弃, 交给归档。"""
    try:
        kx = _ktx2_parse(data)
        if kx:
            kind, cw, ch, off, need, bw, bh = kx
            blob = data[off:off + need]
            nat = NATIVE["lib"] is not None
            if kind in ("astc", "uastc"):
                px = native_astc(blob, cw, ch, bw, bh) if nat else None
                tag = " ·原生"
                if px is None:
                    px = decode_astc(blob, cw, ch, bw, bh)
                    tag = ""
                lbl = ("KTX2 UASTC" if kind == "uastc" else "KTX2 ASTC %dx%d" % (bw, bh)) + tag
            elif kind in ("etc1", "etc2", "etc2a1", "etc2a8"):
                px = native_etc(blob, cw, ch, kind) if nat else None
                tag = " ·原生"
                if px is None:
                    if kind == "etc2a1":
                        return (None, None, 0)
                    px = decode_rgba(blob, cw, ch, kind)
                    tag = ""
                lbl = "KTX2 " + kind.upper() + tag
            else:
                px = native_bc(blob, cw, ch, kind) if nat else None
                tag = " ·原生"
                lbl = "KTX2 " + kind.upper() + tag
            if px is None:
                return (None, None, 0)
            return (Image.frombytes("RGBA", (cw, ch), px), lbl, off)
        pk = _pkm_parse(data)
        if pk:
            kind, cw, ch, off = pk
            bpb = 16 if kind in ("etc2a8", "etc2a1") else 8
            nbx, nby = (cw + 3) // 4, (ch + 3) // 4
            need = nbx * nby * bpb
            if len(data) - off < need:
                return (None, None, 0)
            px = native_etc(data[off:off + need], cw, ch, kind) \
                if NATIVE["lib"] is not None else None
            tag = " ·原生"
            if px is None:
                if kind == "etc2a1":
                    return (None, None, 0)
                px = decode_rgba(data[off:off + need], cw, ch, kind)
                tag = ""
            if px is None:
                return (None, None, 0)
            return (Image.frombytes("RGBA", (cw, ch), px),
                    "PKM " + kind.upper() + tag, off)
        pv = _pvr_parse(data)
        if pv:
            kind, cw, ch, off, bpp = pv
            if kind == "pvrtc":
                nbx, nby = (cw + 3) // 4, (ch + 3) // 4
                if (nbx & (nbx - 1)) or (nby & (nby - 1)):
                    return (None, None, 0)
                need = nbx * nby * 8
                if len(data) - off < need:
                    return (None, None, 0)
                two = (bpp == 2)
                px = native_pvrtc(data[off:off + need], cw, ch, two) \
                    if NATIVE["lib"] is not None else None
                tag = " ·原生"
                if px is None:
                    px = decode_pvrtc(data[off:off + need], cw, ch, two)
                    tag = ""
                if px is None:
                    return (None, None, 0)
                return (Image.frombytes("RGBA", (cw, ch), px),
                        "PVR PVRTC%d%s" % (bpp, tag), off)
            bpb = 16 if kind == "etc2a8" else 8
            nbx, nby = (cw + 3) // 4, (ch + 3) // 4
            need = nbx * nby * bpb
            if len(data) - off < need:
                return (None, None, 0)
            px = native_etc(data[off:off + need], cw, ch, kind) \
                if NATIVE["lib"] is not None else None
            tag = " ·原生"
            if px is None:
                px = decode_rgba(data[off:off + need], cw, ch, kind)
                tag = ""
            if px is None:
                return (None, None, 0)
            return (Image.frombytes("RGBA", (cw, ch), px),
                    "PVR " + kind.upper() + tag, off)
    except Exception:
        return (None, None, 0)
    return (None, None, 0)


def _godot_etc(data, w, h):
    """Godot .stex 里的压缩纹理: 跳过头再按长度解。返回 (image, kind, 头长) 或 (None,None,0)。"""
    # 0) PKM(ETC1/ETC2) / PVR(PVRTC/ETC) 容器: 有解码器了就直接开
    cimg, clbl, coff = _godot_container(data, w, h)
    if cimg is not None:
        return cimg, clbl, coff
    head = data[:96]
    for mg in (b"Basis", b"\xabKTX", b"PKM ", b"\x13\xab", b"PVR\x03"):
        if head.find(mg) >= 0:
            return None, None, 0          # 是 Basis/KTX2/PKM/ASTC/PVR, 交给归档
    blocks = ((w + 3) // 4) * ((h + 3) // 4)
    n8 = blocks * 8
    for off in (24, 28, 20, 16):
        if len(data) - off >= n8:
            img, kind = _etc_decode_blob(data[off:], w, h)
            if img is not None:
                return img, kind, off
    if len(data) >= n8:
        img, kind = _etc_decode_blob(data[-n8:], w, h)
        if img is not None:
            return img, kind, -1
    return None, None, 0


def _unity_tex_fallback(t):
    """UnityPy 的 .image 解不出时, 用自带解码器兜底(ETC/ETC2/EAC、ASTC、PVRTC)。
    返回 (PIL 图, 描述) ;解不了返回 (None, None)。"""
    try:
        fmt = int(getattr(t, "m_TextureFormat", -1))
        w = int(getattr(t, "m_Width", 0))
        h = int(getattr(t, "m_Height", 0))
        if w <= 0 or h <= 0 or w > 8192 or h > 8192:
            return (None, None)
        raw = t.image_data
        if not raw:
            return (None, None)
        nat = NATIVE["lib"] is not None
        kind = UNITY_ETC_FMT.get(fmt)
        if kind:
            need = ((w + 3) // 4) * ((h + 3) // 4) * (16 if kind == "etc2a8" else 8)
            if len(raw) < need:
                return (None, None)
            px = native_etc(raw[:need], w, h, kind) if nat else None
            tag = " ·原生"
            if px is None:
                if kind == "etc2a1":
                    return (None, None)   # 纯 Python 版 ETC2A1 已知不可靠, 宁可归档也不出花图
                px = decode_rgba(raw[:need], w, h, kind)
                tag = ""
            if px is None:
                return (None, None)
            return (Image.frombytes("RGBA", (w, h), px), kind.upper() + tag)
        blk = UNITY_ASTC_BLK.get(fmt)
        if blk:
            bw, bh = blk
            need = ((w + bw - 1) // bw) * ((h + bh - 1) // bh) * 16
            if len(raw) < need:
                return (None, None)
            px = native_astc(raw[:need], w, h, bw, bh) if nat else None
            tag = " ·原生"
            if px is None:
                px = decode_astc(raw[:need], w, h, bw, bh)
                tag = ""
            if px is None:
                return (None, None)
            return (Image.frombytes("RGBA", (w, h), px), "ASTC %dx%d" % (bw, bh) + tag)
        bk = UNITY_BC_FMT.get(fmt)
        if bk:
            if not nat:
                return (None, None)          # BC 只有原生实现
            bpb = UNITY_BC_BYTES[bk]
            need = ((w + 3) // 4) * ((h + 3) // 4) * bpb
            if len(raw) < need:
                return (None, None)
            px = native_bc(raw[:need], w, h, bk)
            if px is None:
                return (None, None)
            return (Image.frombytes("RGBA", (w, h), px), bk.upper() + " ·原生")
        ck = UNITY_CRUNCH_FMT.get(fmt)
        if ck:
            if not nat:
                return (None, None)
            px = native_crunch(raw, w, h)
            if px is None:
                return (None, None)
            return (Image.frombytes("RGBA", (w, h), px), "CRUNCH->" + ck.upper() + " ·原生")
        pk = UNITY_PVRTC_FMT.get(fmt)
        if pk:
            two = pk.startswith("pvrtc2")
            nbx, nby = (w + 3) // 4, (h + 3) // 4
            if (nbx & (nbx - 1)) or (nby & (nby - 1)):
                return (None, None)          # PVRTC 要求块数为 2 的幂
            need = nbx * nby * 8
            if len(raw) < need:
                return (None, None)
            px = native_pvrtc(raw[:need], w, h, two) if nat else None
            tag = " ·原生"
            if px is None:
                px = decode_pvrtc(raw[:need], w, h, two)
                tag = ""
            if px is None:
                return (None, None)
            if not pk.endswith("a"):          # RGB 变体: alpha 强制不透明
                px = bytearray(px)
                px[3::4] = b"\xff" * (w * h)
            return (Image.frombytes("RGBA", (w, h), bytes(px)), pk.upper() + tag)
        return (None, None)
    except Exception:
        return (None, None)



# ============================================================================
# ASTC / PVRTC 解码器
#   移植自 K0lb3/texture2ddecoder 的 C++ 实现(astc.cpp / pvrtc.cpp), 已逐像素比对:
#     ASTC 4x4 / 6x6 / 8x8 真图(astcenc 编码) 全等
#     PVRTC 2bpp / 4bpp 随机数据 8192 字节全等
#   纯 Python, 手机端零依赖; 只做 LDR, 不做 HDR / 3D。
# ============================================================================


ASTC_TRITS = [[0, 1, 2, 0, 0, 1, 2, 1, 0, 1, 2, 2, 0, 1, 2, 2, 0, 1, 2, 0, 0, 1, 2, 1, 0, 1, 2, 2, 0, 1, 2, 0, 0, 1, 2, 0,
  0, 1, 2, 1, 0, 1, 2, 2, 0, 1, 2, 2, 0, 1, 2, 0, 0, 1, 2, 1, 0, 1, 2, 2, 0, 1, 2, 1, 0, 1, 2, 0, 0, 1, 2, 1,
  0, 1, 2, 2, 0, 1, 2, 2, 0, 1, 2, 0, 0, 1, 2, 1, 0, 1, 2, 2, 0, 1, 2, 2, 0, 1, 2, 0, 0, 1, 2, 1, 0, 1, 2, 2,
  0, 1, 2, 2, 0, 1, 2, 0, 0, 1, 2, 1, 0, 1, 2, 2, 0, 1, 2, 2, 0, 1, 2, 0, 0, 1, 2, 1, 0, 1, 2, 2, 0, 1, 2, 2,
  0, 1, 2, 0, 0, 1, 2, 1, 0, 1, 2, 2, 0, 1, 2, 0, 0, 1, 2, 0, 0, 1, 2, 1, 0, 1, 2, 2, 0, 1, 2, 2, 0, 1, 2, 0,
  0, 1, 2, 1, 0, 1, 2, 2, 0, 1, 2, 1, 0, 1, 2, 0, 0, 1, 2, 1, 0, 1, 2, 2, 0, 1, 2, 2, 0, 1, 2, 0, 0, 1, 2, 1,
  0, 1, 2, 2, 0, 1, 2, 2, 0, 1, 2, 0, 0, 1, 2, 1, 0, 1, 2, 2, 0, 1, 2, 2, 0, 1, 2, 0, 0, 1, 2, 1, 0, 1, 2, 2,
  0, 1, 2, 2],
 [0, 0, 0, 0, 1, 1, 1, 0, 2, 2, 2, 0, 2, 2, 2, 0, 0, 0, 0, 1, 1, 1, 1, 1, 2, 2, 2, 1, 0, 0, 0, 0, 0, 0, 0, 0,
  1, 1, 1, 0, 2, 2, 2, 0, 2, 2, 2, 0, 0, 0, 0, 1, 1, 1, 1, 1, 2, 2, 2, 1, 1, 1, 1, 0, 0, 0, 0, 0, 1, 1, 1, 0,
  2, 2, 2, 0, 2, 2, 2, 0, 0, 0, 0, 1, 1, 1, 1, 1, 2, 2, 2, 1, 2, 2, 2, 0, 0, 0, 0, 0, 1, 1, 1, 0, 2, 2, 2, 0,
  2, 2, 2, 0, 0, 0, 0, 1, 1, 1, 1, 1, 2, 2, 2, 1, 2, 2, 2, 0, 0, 0, 0, 0, 1, 1, 1, 0, 2, 2, 2, 0, 2, 2, 2, 0,
  0, 0, 0, 1, 1, 1, 1, 1, 2, 2, 2, 1, 0, 0, 0, 1, 0, 0, 0, 0, 1, 1, 1, 0, 2, 2, 2, 0, 2, 2, 2, 0, 0, 0, 0, 1,
  1, 1, 1, 1, 2, 2, 2, 1, 1, 1, 1, 1, 0, 0, 0, 0, 1, 1, 1, 0, 2, 2, 2, 0, 2, 2, 2, 0, 0, 0, 0, 1, 1, 1, 1, 1,
  2, 2, 2, 1, 2, 2, 2, 1, 0, 0, 0, 0, 1, 1, 1, 0, 2, 2, 2, 0, 2, 2, 2, 0, 0, 0, 0, 1, 1, 1, 1, 1, 2, 2, 2, 1,
  2, 2, 2, 1],
 [0, 0, 0, 2, 0, 0, 0, 2, 0, 0, 0, 2, 2, 2, 2, 2, 1, 1, 1, 2, 1, 1, 1, 2, 1, 1, 1, 2, 0, 0, 0, 2, 0, 0, 0, 2,
  0, 0, 0, 2, 0, 0, 0, 2, 2, 2, 2, 2, 1, 1, 1, 2, 1, 1, 1, 2, 1, 1, 1, 2, 0, 0, 0, 2, 0, 0, 0, 2, 0, 0, 0, 2,
  0, 0, 0, 2, 2, 2, 2, 2, 1, 1, 1, 2, 1, 1, 1, 2, 1, 1, 1, 2, 0, 0, 0, 2, 0, 0, 0, 2, 0, 0, 0, 2, 0, 0, 0, 2,
  2, 2, 2, 2, 1, 1, 1, 2, 1, 1, 1, 2, 1, 1, 1, 2, 2, 2, 2, 2, 0, 0, 0, 2, 0, 0, 0, 2, 0, 0, 0, 2, 2, 2, 2, 2,
  1, 1, 1, 2, 1, 1, 1, 2, 1, 1, 1, 2, 1, 1, 1, 2, 0, 0, 0, 2, 0, 0, 0, 2, 0, 0, 0, 2, 2, 2, 2, 2, 1, 1, 1, 2,
  1, 1, 1, 2, 1, 1, 1, 2, 1, 1, 1, 2, 0, 0, 0, 2, 0, 0, 0, 2, 0, 0, 0, 2, 2, 2, 2, 2, 1, 1, 1, 2, 1, 1, 1, 2,
  1, 1, 1, 2, 1, 1, 1, 2, 0, 0, 0, 2, 0, 0, 0, 2, 0, 0, 0, 2, 2, 2, 2, 2, 1, 1, 1, 2, 1, 1, 1, 2, 1, 1, 1, 2,
  2, 2, 2, 2],
 [0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 2, 2, 2, 2, 1, 1, 1, 1,
  1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2,
  2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
  0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 2, 2, 2, 2, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
  0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 2, 2, 2, 2, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1,
  1, 1, 1, 1, 1, 1, 1, 1, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2,
  2, 2, 2, 2, 2, 2, 2, 2, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1,
  2, 2, 2, 2],
 [0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 2, 2, 2, 2, 0, 0, 0, 0,
  0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 2, 2, 2, 2, 0, 0, 0, 0, 0, 0, 0, 0,
  0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2,
  2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1,
  1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 2, 2, 2, 2, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1,
  1, 1, 1, 1, 1, 1, 1, 1, 2, 2, 2, 2, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1,
  1, 1, 1, 1, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2,
  2, 2, 2, 2]]

ASTC_QUINTS = [[0, 1, 2, 3, 4, 0, 4, 4, 0, 1, 2, 3, 4, 1, 4, 4, 0, 1, 2, 3, 4, 2, 4, 4, 0, 1, 2, 3, 4, 3, 4, 4, 0, 1, 2, 3,
  4, 0, 4, 0, 0, 1, 2, 3, 4, 1, 4, 1, 0, 1, 2, 3, 4, 2, 4, 2, 0, 1, 2, 3, 4, 3, 4, 3, 0, 1, 2, 3, 4, 0, 2, 3,
  0, 1, 2, 3, 4, 1, 2, 3, 0, 1, 2, 3, 4, 2, 2, 3, 0, 1, 2, 3, 4, 3, 2, 3, 0, 1, 2, 3, 4, 0, 0, 1, 0, 1, 2, 3,
  4, 1, 0, 1, 0, 1, 2, 3, 4, 2, 0, 1, 0, 1, 2, 3, 4, 3, 0, 1],
 [0, 0, 0, 0, 0, 4, 4, 4, 1, 1, 1, 1, 1, 4, 4, 4, 2, 2, 2, 2, 2, 4, 4, 4, 3, 3, 3, 3, 3, 4, 4, 4, 0, 0, 0, 0,
  0, 4, 0, 4, 1, 1, 1, 1, 1, 4, 1, 4, 2, 2, 2, 2, 2, 4, 2, 4, 3, 3, 3, 3, 3, 4, 3, 4, 0, 0, 0, 0, 0, 4, 0, 0,
  1, 1, 1, 1, 1, 4, 1, 1, 2, 2, 2, 2, 2, 4, 2, 2, 3, 3, 3, 3, 3, 4, 3, 3, 0, 0, 0, 0, 0, 4, 0, 0, 1, 1, 1, 1,
  1, 4, 1, 1, 2, 2, 2, 2, 2, 4, 2, 2, 3, 3, 3, 3, 3, 4, 3, 3],
 [0, 0, 0, 0, 0, 0, 0, 4, 0, 0, 0, 0, 0, 0, 1, 4, 0, 0, 0, 0, 0, 0, 2, 4, 0, 0, 0, 0, 0, 0, 3, 4, 1, 1, 1, 1,
  1, 1, 4, 4, 1, 1, 1, 1, 1, 1, 4, 4, 1, 1, 1, 1, 1, 1, 4, 4, 1, 1, 1, 1, 1, 1, 4, 4, 2, 2, 2, 2, 2, 2, 4, 4,
  2, 2, 2, 2, 2, 2, 4, 4, 2, 2, 2, 2, 2, 2, 4, 4, 2, 2, 2, 2, 2, 2, 4, 4, 3, 3, 3, 3, 3, 3, 4, 4, 3, 3, 3, 3,
  3, 3, 4, 4, 3, 3, 3, 3, 3, 3, 4, 4, 3, 3, 3, 3, 3, 3, 4, 4]]

ASTC_BITREV = [int("{:08b}".format(i)[::-1], 2) for i in range(256)]
ASTC_WPA = [0, 0, 0, 3, 0, 5, 3, 0, 0, 0, 5, 3, 0, 5, 3, 0]
ASTC_WPB = [0, 0, 1, 0, 2, 0, 1, 3, 0, 0, 1, 2, 4, 2, 3, 5]
ASTC_CEMA = [0, 3, 5, 0, 3, 5, 0, 3, 5, 0, 3, 5, 0, 3, 5, 0, 3, 0, 0]
ASTC_CEMB = [8, 6, 5, 7, 5, 4, 6, 4, 3, 5, 3, 2, 4, 2, 1, 3, 1, 2, 1]


_ASTC_M32 = 0xffffffff


def _astc_gb(buf, bit, ln):
    """等价 C 的 getbits(): 从 buf 第 bit 位起取 ln 位(<=32)。"""
    if ln <= 0:
        return 0
    i = bit >> 3
    if i < 0:
        return 0
    v = int.from_bytes(buf[i:i + 8].ljust(8, b"\0"), "little")
    return (v >> (bit & 7)) & ((1 << ln) - 1)


def _astc_gb64(buf, bit, ln):
    if ln < 1:
        return 0
    mask = _ASTC_M32 if ln == 32 else ((1 << ln) - 1 if ln < 64 else 0xffffffffffffffff)
    if ln == 64:
        mask = 0xffffffffffffffff
    if bit >= 64:
        v = int.from_bytes(buf[8:16].ljust(8, b"\0"), "little")
        return (v >> (bit - 64)) & mask
    if bit <= 0:
        v = int.from_bytes(buf[0:8].ljust(8, b"\0"), "little")
        return (v << -bit) & mask
    if bit + ln <= 64:
        v = int.from_bytes(buf[0:8].ljust(8, b"\0"), "little")
        return (v >> bit) & mask
    v0 = int.from_bytes(buf[0:8].ljust(8, b"\0"), "little")
    v1 = int.from_bytes(buf[8:16].ljust(8, b"\0"), "little")
    return ((v0 >> bit) | (v1 << (64 - bit))) & mask


def _astc_brev64(d, bits):
    r = 0
    for i in range(8):
        r |= ASTC_BITREV[(d >> (i * 8)) & 0xff] << ((7 - i) * 8)
    return r >> (64 - bits)


def _astc_brev8(c, bits):
    return ASTC_BITREV[c] >> (8 - bits)


def _astc_clamp(n):
    return 0 if n < 0 else (255 if n > 255 else n)


def _astc_clamp_hdr(n):
    return 0 if n < 0 else (0xfff if n > 0xfff else n)


def _astc_f16(u):
    return struct.unpack("<e", struct.pack("<H", u & 0xffff))[0]


def _astc_sc(v0, v1, weight):
    return ((((((v0 << 8) | v0) * (64 - weight)) + (((v1 << 8) | v1) * weight) + 32) >> 6) * 255 + 32768) // 65536


def _astc_sch(v0, v1, weight):
    c = (((v0 << 4) * (64 - weight)) + ((v1 << 4) * weight) + 32) >> 6
    m = c & 0x7ff
    if m < 512:
        m *= 3
    elif m < 1536:
        m = 4 * m - 512
    else:
        m = 5 * m - 2048
    f = _astc_f16(((c >> 1) & 0x7c00) | (m >> 3))
    if f != f or f in (float("inf"), float("-inf")):
        return 255
    # C 里 f 是 float32, f*255 也在 float32 里算, 必须复现这个舍入
    g = struct.unpack("<f", struct.pack("<f", f))[0] * 255.0
    g = struct.unpack("<f", struct.pack("<f", g))[0]
    return _astc_clamp(int(math.floor(g + 0.5)))


# ---- 端点写入 -------------------------------------------------------------
def _astc_setep(r1, g1, b1, a1, r2, g2, b2, a2):
    return [r1, g1, b1, a1, r2, g2, b2, a2]


def _astc_setep_clamp(r1, g1, b1, a1, r2, g2, b2, a2):
    return [_astc_clamp(r1), _astc_clamp(g1), _astc_clamp(b1), _astc_clamp(a1),
            _astc_clamp(r2), _astc_clamp(g2), _astc_clamp(b2), _astc_clamp(a2)]


def _astc_setep_blue(r1, g1, b1, a1, r2, g2, b2, a2):
    return [(r1 + b1) >> 1, (g1 + b1) >> 1, b1, a1,
            (r2 + b2) >> 1, (g2 + b2) >> 1, b2, a2]


def _astc_setep_blue_clamp(r1, g1, b1, a1, r2, g2, b2, a2):
    return [_astc_clamp((r1 + b1) >> 1), _astc_clamp((g1 + b1) >> 1), _astc_clamp(b1), _astc_clamp(a1),
            _astc_clamp((r2 + b2) >> 1), _astc_clamp((g2 + b2) >> 1), _astc_clamp(b2), _astc_clamp(a2)]


def _astc_setep_hdr(r1, g1, b1, a1, r2, g2, b2, a2):
    return [r1, g1, b1, a1, r2, g2, b2, a2]


def _astc_setep_hdr_clamp(r1, g1, b1, a1, r2, g2, b2, a2):
    return [_astc_clamp_hdr(r1), _astc_clamp_hdr(g1), _astc_clamp_hdr(b1), _astc_clamp_hdr(a1),
            _astc_clamp_hdr(r2), _astc_clamp_hdr(g2), _astc_clamp_hdr(b2), _astc_clamp_hdr(a2)]


def _astc_bts(a, b):
    """C 版就地改两个值, 返回 (a, b)。"""
    out_b = (b >> 1) | (a & 0x80)
    out_a = (a >> 1) & 0x3f
    if out_a & 0x20:
        out_a -= 0x40
    return out_a, out_b


# ---- intseq ---------------------------------------------------------------
def _astc_intseq(buf, offset, a, b, count, reverse):
    """返回 [(bits, nonbits), ...] 长度 count。"""
    out = [(0, 0)] * count
    if count <= 0:
        return out
    mt = (0, 2, 4, 5, 7)
    mq = (0, 3, 5)
    n = 0
    if a == 3:
        mask = (1 << b) - 1
        block_count = (count + 4) // 5
        last_block_count = (count + 4) % 5 + 1
        block_size = 8 + 5 * b
        last_block_size = (block_size * last_block_count + 4) // 5
        p = offset
        for i in range(block_count):
            now = block_size if i < block_count - 1 else last_block_size
            if reverse:
                raw = _astc_gb64(buf, p - now, now)
                d = _astc_brev64(raw, now)
                p -= block_size
            else:
                d = _astc_gb64(buf, p, now)
                p += block_size
            x = ((d >> b) & 3) | ((d >> (b * 2)) & 0xc) | ((d >> (b * 3)) & 0x10) \
                | ((d >> (b * 4)) & 0x60) | ((d >> (b * 5)) & 0x80)
            for j in range(5):
                if n >= count:
                    break
                out[n] = ((d >> (mt[j] + b * j)) & mask, ASTC_TRITS[j][x])
                n += 1
    elif a == 5:
        mask = (1 << b) - 1
        block_count = (count + 2) // 3
        last_block_count = (count + 2) % 3 + 1
        block_size = 7 + 3 * b
        last_block_size = (block_size * last_block_count + 2) // 3
        p = offset
        for i in range(block_count):
            now = block_size if i < block_count - 1 else last_block_size
            if reverse:
                raw = _astc_gb64(buf, p - now, now)
                d = _astc_brev64(raw, now)
                p -= block_size
            else:
                d = _astc_gb64(buf, p, now)
                p += block_size
            x = ((d >> b) & 7) | ((d >> (b * 2)) & 0x18) | ((d >> (b * 3)) & 0x60)
            for j in range(3):
                if n >= count:
                    break
                out[n] = ((d >> (mq[j] + b * j)) & mask, ASTC_QUINTS[j][x])
                n += 1
    else:
        if reverse:
            p = offset - b
            while n < count:
                out[n] = (_astc_brev8(_astc_gb(buf, p, b), b), 0)
                n += 1
                p -= b
        else:
            p = offset
            while n < count:
                out[n] = (_astc_gb(buf, p, b), 0)
                n += 1
                p += b
    return out


# ---- block 参数 -----------------------------------------------------------
class _AstcBlock(object):
    __slots__ = ("bw", "bh", "width", "height", "part_num", "dual_plane", "plane_selector",
                 "weight_range", "weight_num", "cem", "cem_range", "endpoint_value_num",
                 "endpoints", "weights", "partition")

    def __init__(self):
        self.bw = self.bh = 4
        self.width = self.height = 0
        self.part_num = 0
        self.dual_plane = 0
        self.plane_selector = 0
        self.weight_range = 0
        self.weight_num = 0
        self.cem = [0, 0, 0, 0]
        self.endpoints = [[0] * 8 for _ in range(4)]
        self.weights = [[0, 0] for _ in range(144)]
        self.partition = [0] * 144


def _astc_u16(buf, i):
    return buf[i] | (buf[i + 1] << 8) if i + 1 < len(buf) else 0


def _astc_params(buf, d):
    d.dual_plane = 1 if (buf[1] & 4) else 0
    d.weight_range = ((buf[0] >> 4) & 1) | ((buf[1] << 2) & 8)

    if buf[0] & 3:
        d.weight_range |= (buf[0] << 1) & 6
        sw = buf[0] & 0xc
        if sw == 0:
            d.width = ((_astc_u16(buf, 0) >> 7) & 3) + 4
            d.height = ((buf[0] >> 5) & 3) + 2
        elif sw == 4:
            d.width = ((_astc_u16(buf, 0) >> 7) & 3) + 8
            d.height = ((buf[0] >> 5) & 3) + 2
        elif sw == 8:
            d.width = ((buf[0] >> 5) & 3) + 2
            d.height = ((_astc_u16(buf, 0) >> 7) & 3) + 8
        else:
            if buf[1] & 1:
                d.width = ((buf[0] >> 7) & 1) + 2
                d.height = ((buf[0] >> 5) & 3) + 2
            else:
                d.width = ((buf[0] >> 5) & 3) + 2
                d.height = ((buf[0] >> 7) & 1) + 6
    else:
        d.weight_range |= (buf[0] >> 1) & 6
        sel = _astc_u16(buf, 0) & 0x180
        if sel == 0:
            d.width = 12
            d.height = ((buf[0] >> 5) & 3) + 2
        elif sel == 0x80:
            d.width = ((buf[0] >> 5) & 3) + 2
            d.height = 12
        elif sel == 0x100:
            d.width = ((buf[0] >> 5) & 3) + 6
            d.height = ((buf[1] >> 1) & 3) + 6
            d.dual_plane = 0
            d.weight_range &= 7
        else:
            d.width = 10 if (buf[0] & 0x20) else 6
            d.height = 6 if (buf[0] & 0x20) else 10

    d.part_num = ((buf[1] >> 3) & 3) + 1
    d.weight_num = d.width * d.height
    if d.dual_plane:
        d.weight_num *= 2

    wr = d.weight_range
    wa = ASTC_WPA[wr]
    wb = ASTC_WPB[wr]
    if wa == 3:
        weight_bits = d.weight_num * wb + (d.weight_num * 8 + 4) // 5
    elif wa == 5:
        weight_bits = d.weight_num * wb + (d.weight_num * 7 + 2) // 3
    else:
        weight_bits = d.weight_num * wb

    cem_base = 0
    if d.part_num == 1:
        d.cem[0] = (_astc_u16(buf, 1) >> 5) & 0xf
        config_bits = 17
    else:
        cem_base = (_astc_u16(buf, 2) >> 7) & 3
        if cem_base == 0:
            cem = (buf[3] >> 1) & 0xf
            for i in range(d.part_num):
                d.cem[i] = cem
            config_bits = 29
        else:
            for i in range(d.part_num):
                d.cem[i] = (((buf[3] >> (i + 1)) & 1) + cem_base - 1) << 2
            if d.part_num == 2:
                d.cem[0] |= (buf[3] >> 3) & 3
                d.cem[1] |= _astc_gb(buf, 126 - weight_bits, 2)
            elif d.part_num == 3:
                d.cem[0] |= (buf[3] >> 4) & 1
                d.cem[0] |= _astc_gb(buf, 122 - weight_bits, 2) & 2
                d.cem[1] |= _astc_gb(buf, 124 - weight_bits, 2)
                d.cem[2] |= _astc_gb(buf, 126 - weight_bits, 2)
            else:
                for i in range(4):
                    d.cem[i] |= _astc_gb(buf, 120 + i * 2 - weight_bits, 2)
            config_bits = 25 + d.part_num * 3

    if d.dual_plane:
        config_bits += 2
        d.plane_selector = _astc_gb(
            buf, (130 - weight_bits - d.part_num * 3) if cem_base else (126 - weight_bits), 2)

    remain = 128 - config_bits - weight_bits
    d.endpoint_value_num = 0
    for i in range(d.part_num):
        d.endpoint_value_num += ((d.cem[i] >> 1) & 6) + 2

    d.cem_range = 0          # 与 C 版 BlockData 零初始化一致(无效块时靠这里兜住)
    for i in range(len(ASTC_CEMA)):
        ca, cb = ASTC_CEMA[i], ASTC_CEMB[i]
        if ca == 3:
            eb = d.endpoint_value_num * cb + (d.endpoint_value_num * 8 + 4) // 5
        elif ca == 5:
            eb = d.endpoint_value_num * cb + (d.endpoint_value_num * 7 + 2) // 3
        else:
            eb = d.endpoint_value_num * cb
        if eb <= remain:
            d.cem_range = i
            break



# ---- 端点解码 -------------------------------------------------------------
def _astc_ep7(ep, v):
    modeval = ((v[2] >> 4) & 0x8) | ((v[1] >> 5) & 0x4) | (v[0] >> 6)
    if (modeval & 0xc) != 0xc:
        major = modeval >> 2
        mode = modeval & 3
    elif modeval != 0xf:
        major = modeval & 3
        mode = 4
    else:
        major = 0
        mode = 5

    c = [v[0] & 0x3f, v[1] & 0x1f, v[2] & 0x1f, v[3] & 0x1f]
    if mode == 0:
        c[3] |= v[3] & 0x60
        c[0] |= (v[3] >> 1) & 0x40
        c[0] |= (v[2] << 1) & 0x80
        c[0] |= (v[1] << 3) & 0x300
        c[0] |= (v[2] << 5) & 0x400
        c = [x << 1 for x in c]
    elif mode == 1:
        c[1] |= v[1] & 0x20
        c[2] |= v[2] & 0x20
        c[0] |= (v[3] >> 1) & 0x40
        c[0] |= (v[2] << 1) & 0x80
        c[0] |= (v[1] << 2) & 0x100
        c[0] |= (v[3] << 4) & 0x600
        c = [x << 1 for x in c]
    elif mode == 2:
        c[3] |= v[3] & 0xe0
        c[0] |= (v[2] << 1) & 0xc0
        c[0] |= (v[1] << 3) & 0x300
        c = [x << 2 for x in c]
    elif mode == 3:
        c[1] |= v[1] & 0x20
        c[2] |= v[2] & 0x20
        c[3] |= v[3] & 0x60
        c[0] |= (v[3] >> 1) & 0x40
        c[0] |= (v[2] << 1) & 0x80
        c[0] |= (v[1] << 2) & 0x100
        c = [x << 3 for x in c]
    elif mode == 4:
        c[1] |= v[1] & 0x60
        c[2] |= v[2] & 0x60
        c[3] |= v[3] & 0x20
        c[0] |= (v[3] >> 1) & 0x40
        c[0] |= (v[3] << 1) & 0x80
        c = [x << 4 for x in c]
    else:
        c[1] |= v[1] & 0x60
        c[2] |= v[2] & 0x60
        c[3] |= v[3] & 0x60
        c[0] |= (v[3] >> 1) & 0x40
        c = [x << 5 for x in c]

    if mode != 5:
        c[1] = c[0] - c[1]
        c[2] = c[0] - c[2]

    if major == 1:
        ep[:] = _astc_setep_hdr_clamp(c[1] - c[3], c[0] - c[3], c[2] - c[3], 0x780, c[1], c[0], c[2], 0x780)
    elif major == 2:
        ep[:] = _astc_setep_hdr_clamp(c[2] - c[3], c[1] - c[3], c[0] - c[3], 0x780, c[2], c[1], c[0], 0x780)
    else:
        ep[:] = _astc_setep_hdr_clamp(c[0] - c[3], c[1] - c[3], c[2] - c[3], 0x780, c[0], c[1], c[2], 0x780)


def _astc_ep11(ep, v, alpha1, alpha2):
    major = (v[4] >> 7) | ((v[5] >> 6) & 2)
    if major == 3:
        ep[:] = _astc_setep_hdr(v[0] << 4, v[2] << 4, (v[4] << 5) & 0xfe0, alpha1,
                            v[1] << 4, v[3] << 4, (v[5] << 5) & 0xfe0, alpha2)
        return
    mode = (v[1] >> 7) | ((v[2] >> 6) & 2) | ((v[3] >> 5) & 4)
    va = v[0] | ((v[1] << 2) & 0x100)
    vb0 = v[2] & 0x3f
    vb1 = v[3] & 0x3f
    vc = v[1] & 0x3f

    if mode in (0, 2):
        vd0 = v[4] & 0x7f
        if vd0 & 0x40:
            vd0 -= 0x80
        vd1 = v[5] & 0x7f
        if vd1 & 0x40:
            vd1 -= 0x80
    elif mode in (1, 3, 5, 7):
        vd0 = v[4] & 0x3f
        if vd0 & 0x20:
            vd0 -= 0x40
        vd1 = v[5] & 0x3f
        if vd1 & 0x20:
            vd1 -= 0x40
    else:
        vd0 = v[4] & 0x1f
        if vd0 & 0x10:
            vd0 -= 0x20
        vd1 = v[5] & 0x1f
        if vd1 & 0x10:
            vd1 -= 0x20

    if mode == 0:
        vb0 |= v[2] & 0x40
        vb1 |= v[3] & 0x40
    elif mode == 1:
        vb0 |= v[2] & 0x40
        vb1 |= v[3] & 0x40
        vb0 |= (v[4] << 1) & 0x80
        vb1 |= (v[5] << 1) & 0x80
    elif mode == 2:
        va |= (v[2] << 3) & 0x200
        vc |= v[3] & 0x40
    elif mode == 3:
        va |= (v[4] << 3) & 0x200
        vc |= v[5] & 0x40
        vb0 |= v[2] & 0x40
        vb1 |= v[3] & 0x40
    elif mode == 4:
        va |= (v[4] << 4) & 0x200
        va |= (v[5] << 5) & 0x400
        vb0 |= v[2] & 0x40
        vb1 |= v[3] & 0x40
        vb0 |= (v[4] << 1) & 0x80
        vb1 |= (v[5] << 1) & 0x80
    elif mode == 5:
        va |= (v[2] << 3) & 0x200
        va |= (v[3] << 4) & 0x400
        vc |= v[5] & 0x40
        vc |= (v[4] << 1) & 0x80
    elif mode == 6:
        va |= (v[4] << 4) & 0x200
        va |= (v[5] << 5) & 0x400
        va |= (v[4] << 5) & 0x800
        vc |= v[5] & 0x40
        vb0 |= v[2] & 0x40
        vb1 |= v[3] & 0x40
    else:
        va |= (v[2] << 3) & 0x200
        va |= (v[3] << 4) & 0x400
        va |= (v[4] << 5) & 0x800
        vc |= v[5] & 0x40

    shamt = (mode >> 1) ^ 3
    va <<= shamt
    vb0 <<= shamt
    vb1 <<= shamt
    vc <<= shamt
    mult = 1 << shamt
    vd0 *= mult
    vd1 *= mult

    if major == 1:
        ep[:] = _astc_setep_hdr_clamp(va - vb0 - vc - vd0, va - vc, va - vb1 - vc - vd1, alpha1,
                                  va - vb0, va, va - vb1, alpha2)
    elif major == 2:
        ep[:] = _astc_setep_hdr_clamp(va - vb1 - vc - vd1, va - vb0 - vc - vd0, va - vc, alpha1,
                                  va - vb1, va - vb0, va, alpha2)
    else:
        ep[:] = _astc_setep_hdr_clamp(va - vc, va - vb0 - vc - vd0, va - vb1 - vc - vd1, alpha1,
                                  va, va - vb0, va - vb1, alpha2)


_ASTC_TRITS_C = (0, 204, 93, 44, 22, 11, 5)
_ASTC_QUINTS_C = (0, 113, 54, 26, 13, 6)


def _astc_endpoints(buf, d):
    ca = ASTC_CEMA[d.cem_range]
    cb = ASTC_CEMB[d.cem_range]
    seq = _astc_intseq(buf, 17 if d.part_num == 1 else 29, ca, cb, d.endpoint_value_num, 0)
    n = d.endpoint_value_num
    ev = [0] * n

    if ca == 3:
        c = _ASTC_TRITS_C[cb]
        for i in range(n):
            a = (seq[i][0] & 1) * 0x1ff
            x = seq[i][0] >> 1
            if cb == 1:
                b = 0
            elif cb == 2:
                b = 0b100010110 * x
            elif cb == 3:
                b = (x << 7) | (x << 2) | x
            elif cb == 4:
                b = (x << 6) | x
            elif cb == 5:
                b = (x << 5) | (x >> 2)
            else:                      # cb == 6
                b = (x << 4) | (x >> 4)
            ev[i] = (a & 0x80) | (((seq[i][1] * c + b) ^ a) >> 2)
    elif ca == 5:
        c = _ASTC_QUINTS_C[cb]
        for i in range(n):
            a = (seq[i][0] & 1) * 0x1ff
            x = seq[i][0] >> 1
            if cb == 1:
                b = 0
            elif cb == 2:
                b = 0b100001100 * x
            elif cb == 3:
                b = (x << 7) | (x << 1) | (x >> 1)
            elif cb == 4:
                b = (x << 6) | (x >> 1)
            else:
                b = (x << 5) | (x >> 3)
            ev[i] = (a & 0x80) | (((seq[i][1] * c + b) ^ a) >> 2)
    else:
        for i in range(n):
            s = seq[i][0]
            if cb == 1:
                ev[i] = s * 0xff
            elif cb == 2:
                ev[i] = s * 0x55
            elif cb == 3:
                ev[i] = (s << 5) | (s << 2) | (s >> 1)
            elif cb == 4:
                ev[i] = (s << 4) | s
            elif cb == 5:
                ev[i] = (s << 3) | (s >> 2)
            elif cb == 6:
                ev[i] = (s << 2) | (s >> 4)
            elif cb == 7:
                ev[i] = (s << 1) | (s >> 6)
            else:
                ev[i] = s

    vi = 0
    for cem in range(d.part_num):
        c = d.cem[cem]
        ep = [0] * 8
        v = ev[vi:vi + 8]
        while len(v) < 8:
            v.append(0)
        if c == 0:
            ep = _astc_setep(v[0], v[0], v[0], 255, v[1], v[1], v[1], 255)
        elif c == 1:
            l0 = (v[0] >> 2) | (v[1] & 0xc0)
            l1 = _astc_clamp(l0 + (v[1] & 0x3f))
            ep = _astc_setep(l0, l0, l0, 255, l1, l1, l1, 255)
        elif c == 2:
            if v[0] <= v[1]:
                y0, y1 = v[0] << 4, v[1] << 4
            else:
                y0, y1 = (v[1] << 4) + 8, (v[0] << 4) - 8
            ep = _astc_setep_hdr(y0, y0, y0, 0x780, y1, y1, y1, 0x780)
        elif c == 3:
            if v[0] & 0x80:
                y0 = ((v[1] & 0xe0) << 4) | ((v[0] & 0x7f) << 2)
                dd = (v[1] & 0x1f) << 2
            else:
                y0 = ((v[1] & 0xf0) << 4) | ((v[0] & 0x7f) << 1)
                dd = (v[1] & 0x0f) << 1
            y1 = _astc_clamp_hdr(y0 + dd)
            ep = _astc_setep_hdr(y0, y0, y0, 0x780, y1, y1, y1, 0x780)
        elif c == 4:
            ep = _astc_setep(v[0], v[0], v[0], v[2], v[1], v[1], v[1], v[3])
        elif c == 5:
            a1, b1 = _astc_bts(v[1], v[0])
            a2, b2 = _astc_bts(v[3], v[2])
            v0, v1, v2, v3 = b1, a1, b2, a2
            v1 += v0
            ep = _astc_setep_clamp(v0, v0, v0, v2, v1, v1, v1, v2 + v3)
        elif c == 6:
            ep = _astc_setep((v[0] * v[3]) >> 8, (v[1] * v[3]) >> 8, (v[2] * v[3]) >> 8, 255,
                         v[0], v[1], v[2], 255)
        elif c == 7:
            _astc_ep7(ep, v)
        elif c == 8:
            if v[0] + v[2] + v[4] <= v[1] + v[3] + v[5]:
                ep = _astc_setep(v[0], v[2], v[4], 255, v[1], v[3], v[5], 255)
            else:
                ep = _astc_setep_blue(v[1], v[3], v[5], 255, v[0], v[2], v[4], 255)
        elif c == 9:
            a1, b1 = _astc_bts(v[1], v[0])
            a2, b2 = _astc_bts(v[3], v[2])
            a3, b3 = _astc_bts(v[5], v[4])
            v0, v1, v2, v3, v4, v5 = b1, a1, b2, a2, b3, a3
            if v1 + v3 + v5 >= 0:
                ep = _astc_setep_clamp(v0, v2, v4, 255, v0 + v1, v2 + v3, v4 + v5, 255)
            else:
                ep = _astc_setep_blue_clamp(v0 + v1, v2 + v3, v4 + v5, 255, v0, v2, v4, 255)
        elif c == 10:
            ep = _astc_setep((v[0] * v[3]) >> 8, (v[1] * v[3]) >> 8, (v[2] * v[3]) >> 8, v[4],
                         v[0], v[1], v[2], v[5])
        elif c == 11:
            _astc_ep11(ep, v, 0x780, 0x780)
        elif c == 12:
            if v[0] + v[2] + v[4] <= v[1] + v[3] + v[5]:
                ep = _astc_setep(v[0], v[2], v[4], v[6], v[1], v[3], v[5], v[7])
            else:
                ep = _astc_setep_blue(v[1], v[3], v[5], v[7], v[0], v[2], v[4], v[6])
        elif c == 13:
            a1, b1 = _astc_bts(v[1], v[0])
            a2, b2 = _astc_bts(v[3], v[2])
            a3, b3 = _astc_bts(v[5], v[4])
            a4, b4 = _astc_bts(v[7], v[6])
            v0, v1, v2, v3, v4, v5, v6, v7 = b1, a1, b2, a2, b3, a3, b4, a4
            if v1 + v3 + v5 >= 0:
                ep = _astc_setep_clamp(v0, v2, v4, v6, v0 + v1, v2 + v3, v4 + v5, v6 + v7)
            else:
                ep = _astc_setep_blue_clamp(v0 + v1, v2 + v3, v4 + v5, v6 + v7, v0, v2, v4, v6)
        elif c == 14:
            _astc_ep11(ep, v, v[6], v[7])
        else:  # 15
            mode = ((v[6] >> 7) & 1) | ((v[7] >> 6) & 2)
            v[6] &= 0x7f
            v[7] &= 0x7f
            if mode == 3:
                _astc_ep11(ep, v, v[6] << 5, v[7] << 5)
            else:
                v[6] |= (v[7] << (mode + 1)) & 0x780
                v[7] = ((v[7] & (0x3f >> mode)) ^ (0x20 >> mode)) - (0x20 >> mode)
                v[6] <<= 4 - mode
                v[7] <<= 4 - mode
                _astc_ep11(ep, v, v[6], _astc_clamp_hdr(v[6] + v[7]))

        d.endpoints[cem] = ep
        vi += (c // 4 + 1) * 2


def _astc_weights(buf, d):
    wa = ASTC_WPA[d.weight_range]
    wb = ASTC_WPB[d.weight_range]
    seq = _astc_intseq(buf, 128, wa, wb, d.weight_num, 1)
    n = d.weight_num
    wv = [0] * 512

    if wa == 0:
        for i in range(n):
            s = seq[i][0]
            if wb == 1:
                wv[i] = 63 if s else 0
            elif wb == 2:
                wv[i] = (s << 4) | (s << 2) | s
            elif wb == 3:
                wv[i] = (s << 3) | s
            elif wb == 4:
                wv[i] = (s << 2) | (s >> 2)
            elif wb == 5:
                wv[i] = (s << 1) | (s >> 4)
        for i in range(n):
            if wv[i] > 32:
                wv[i] += 1
    elif wb == 0:
        s0 = 32 if wa == 3 else 16
        for i in range(n):
            wv[i] = seq[i][1] * s0
    else:
        for i in range(n):
            nb, bt = seq[i][1], seq[i][0]
            if wa == 3:
                if wb == 1:
                    wv[i] = nb * 50
                elif wb == 2:
                    wv[i] = nb * 23
                    if bt & 2:
                        wv[i] += 0b1000101
                elif wb == 3:
                    wv[i] = nb * 11 + (((bt << 4) | (bt >> 1)) & 0b1100011)
            elif wa == 5:
                if wb == 1:
                    wv[i] = nb * 28
                elif wb == 2:
                    wv[i] = nb * 13
                    if bt & 2:
                        wv[i] += 0b1000010
        for i in range(n):
            a = (seq[i][0] & 1) * 0x7f
            wv[i] = (a & 0x20) | ((wv[i] ^ a) >> 2)
            if wv[i] > 32:
                wv[i] += 1

    ds = (1024 + d.bw // 2) // (d.bw - 1)
    dt = (1024 + d.bh // 2) // (d.bh - 1)
    pn = 2 if d.dual_plane else 1
    W = d.width
    for t in range(d.bh):
        for s in range(d.bw):
            i = t * d.bw + s
            gs = (ds * s * (d.width - 1) + 32) >> 6
            gt = (dt * t * (d.height - 1) + 32) >> 6
            fs = gs & 0xf
            ft = gt & 0xf
            v = (gs >> 4) + (gt >> 4) * W
            w11 = (fs * ft + 8) >> 4
            w10 = ft - w11
            w01 = fs - w11
            w00 = 16 - fs - ft + w11
            for p in range(pn):
                p00 = wv[v * pn + p] if 0 <= v * pn + p < 512 else 0
                p01 = wv[(v + 1) * pn + p] if 0 <= (v + 1) * pn + p < 512 else 0
                p10 = wv[(v + W) * pn + p] if 0 <= (v + W) * pn + p < 512 else 0
                p11 = wv[(v + W + 1) * pn + p] if 0 <= (v + W + 1) * pn + p < 512 else 0
                d.weights[i][p] = (p00 * w00 + p01 * w01 + p10 * w10 + p11 * w11 + 8) >> 4


def _astc_partition(buf, d):
    small = d.bw * d.bh < 31
    seed = ((_astc_gb(buf, 0, 32) >> 13) & 0x3ff) | ((d.part_num - 1) << 10)
    rnum = seed & _ASTC_M32
    rnum ^= rnum >> 15
    rnum = (rnum - ((rnum << 17) & _ASTC_M32)) & _ASTC_M32
    rnum = (rnum + ((rnum << 7) & _ASTC_M32)) & _ASTC_M32
    rnum = (rnum + ((rnum << 4) & _ASTC_M32)) & _ASTC_M32
    rnum ^= rnum >> 5
    rnum = (rnum + ((rnum << 16) & _ASTC_M32)) & _ASTC_M32
    rnum ^= rnum >> 7
    rnum ^= rnum >> 3
    rnum ^= (rnum << 6) & _ASTC_M32
    rnum ^= rnum >> 17
    rnum &= _ASTC_M32

    seeds = []
    for i in range(8):
        s = (rnum >> (i * 4)) & 0xF
        seeds.append(s * s)

    sh = (4 if (seed & 2) else 5, 6 if d.part_num == 3 else 5)
    if seed & 1:
        for i in range(8):
            seeds[i] >>= sh[i % 2]
    else:
        for i in range(8):
            seeds[i] >>= sh[1 - i % 2]

    pn = d.part_num
    for t in range(d.bh):
        for s in range(d.bw):
            i = t * d.bw + s
            if small:
                x, y = s << 1, t << 1
            else:
                x, y = s, t
            a = (seeds[0] * x + seeds[1] * y + (rnum >> 14)) & 0x3f
            b = (seeds[2] * x + seeds[3] * y + (rnum >> 10)) & 0x3f
            c = 0 if pn < 3 else (seeds[4] * x + seeds[5] * y + (rnum >> 6)) & 0x3f
            dd = 0 if pn < 4 else (seeds[6] * x + seeds[7] * y + (rnum >> 2)) & 0x3f
            if a >= b and a >= c and a >= dd:
                d.partition[i] = 0
            elif b >= c and b >= dd:
                d.partition[i] = 1
            elif c >= dd:
                d.partition[i] = 2
            else:
                d.partition[i] = 3


# cem -> 是否走 hdr 曲线 (FuncTableC / FuncTableA)
_ASTC_FC_HDR = (0, 0, 1, 1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 1, 1)
_ASTC_FA_HDR = (0, 0, 1, 1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1)


def _astc_apply(d):
    out = []
    npx = d.bw * d.bh
    if d.dual_plane:
        ps = [0, 0, 0, 0]
        ps[d.plane_selector] = 1
        if d.part_num > 1:
            for i in range(npx):
                p = d.partition[i]
                cem = d.cem[p]
                ep = d.endpoints[p]
                w = d.weights[i]
                fc = _astc_sch if _ASTC_FC_HDR[cem] else _astc_sc
                fa = _astc_sch if _ASTC_FA_HDR[cem] else _astc_sc
                out.append((fc(ep[0], ep[4], w[ps[0]]), fc(ep[1], ep[5], w[ps[1]]),
                            fc(ep[2], ep[6], w[ps[2]]), fa(ep[3], ep[7], w[ps[3]])))
        else:
            cem = d.cem[0]
            ep = d.endpoints[0]
            fc = _astc_sch if _ASTC_FC_HDR[cem] else _astc_sc
            fa = _astc_sch if _ASTC_FA_HDR[cem] else _astc_sc
            for i in range(npx):
                w = d.weights[i]
                out.append((fc(ep[0], ep[4], w[ps[0]]), fc(ep[1], ep[5], w[ps[1]]),
                            fc(ep[2], ep[6], w[ps[2]]), fa(ep[3], ep[7], w[ps[3]])))
    elif d.part_num > 1:
        for i in range(npx):
            p = d.partition[i]
            cem = d.cem[p]
            ep = d.endpoints[p]
            w = d.weights[i][0]
            fc = _astc_sch if _ASTC_FC_HDR[cem] else _astc_sc
            fa = _astc_sch if _ASTC_FA_HDR[cem] else _astc_sc
            out.append((fc(ep[0], ep[4], w), fc(ep[1], ep[5], w),
                        fc(ep[2], ep[6], w), fa(ep[3], ep[7], w)))
    else:
        cem = d.cem[0]
        ep = d.endpoints[0]
        fc = _astc_sch if _ASTC_FC_HDR[cem] else _astc_sc
        fa = _astc_sch if _ASTC_FA_HDR[cem] else _astc_sc
        for i in range(npx):
            w = d.weights[i][0]
            out.append((fc(ep[0], ep[4], w), fc(ep[1], ep[5], w),
                        fc(ep[2], ep[6], w), fa(ep[3], ep[7], w)))
    return out


def _astc_block(buf, bw, bh):
    if buf[0] == 0xfc and (buf[1] & 1) == 1:
        if buf[1] & 2:
            c = (_astc_f16(_astc_u16(buf, 8)), _astc_f16(_astc_u16(buf, 10)), _astc_f16(_astc_u16(buf, 12)), _astc_f16(_astc_u16(buf, 14)))
            c = tuple(_astc_clamp(int(math.floor(x * 255 + 0.5))) if (x == x and abs(x) != float("inf")) else 255 for x in c)
        else:
            c = (buf[9], buf[11], buf[13], buf[15])
        return [c] * (bw * bh)
    if ((buf[0] & 0xc3) == 0xc0 and (buf[1] & 1) == 1) or (buf[0] & 0xf) == 0:
        return [(255, 0, 255, 255)] * (bw * bh)

    bd = _AstcBlock()
    bd.bw, bd.bh = bw, bh
    _astc_params(buf, bd)
    _astc_endpoints(buf, bd)
    _astc_weights(buf, bd)
    if bd.part_num > 1:
        _astc_partition(buf, bd)
    return _astc_apply(bd)


def _astc_at(data, off, bw, bh):
    return _astc_block(data[off:off + 16], bw, bh)


def decode_astc(data, w, h, bw=4, bh=4):
    """返回 RGBA bytes (len = w*h*4)。"""
    nx = (w + bw - 1) // bw
    ny = (h + bh - 1) // bh
    out = bytearray(w * h * 4)
    off = 0
    for by in range(ny):
        y0 = by * bh
        for bx in range(nx):
            px = _astc_block(data[off:off + 24].ljust(24, b"\0"), bw, bh)
            off += 16
            x0 = bx * bw
            cols = min(bw, w - x0)
            rows = min(bh, h - y0)
            for r in range(rows):
                base = (x0 + (y0 + r) * w) * 4
                for c in range(cols):
                    rr, gg, bb, aa = px[r * bw + c]
                    o = base + c * 4
                    out[o] = rr & 0xff
                    out[o + 1] = gg & 0xff
                    out[o + 2] = bb & 0xff
                    out[o + 3] = aa & 0xff
    return bytes(out)


PVR_W_STD = (0, 3, 5, 8)
PVR_W_PT = (0, 4, 4, 8)

PVR_IW4 = ((2, 2, 0), (1, 3, 0), (0, 4, 0), (0, 3, 1))
PVR_IWX8 = ((4, 4, 0), (3, 5, 0), (2, 6, 0), (1, 7, 0),
              (0, 8, 0), (0, 7, 1), (0, 6, 2), (0, 5, 3))
PVR_IWY4 = ((2, 2, 0), (1, 3, 0), (0, 4, 0), (0, 3, 1))

PVR_POSYA = ((1, 24), (4, -8), (4, -8), (4, -8))
PVR_POSYB = ((4, 8), (4, 8), (4, 8), (7, -24))
PVR_POSXL = ((3, 7), (4, -1), (4, -1), (4, -1), (4, -1), (4, -1), (4, -1), (4, -1))
PVR_POSXR = ((4, 1), (4, 1), (4, 1), (4, 1), (4, 1), (4, 1), (4, 1), (5, -7))


class _PvrTex(object):
    __slots__ = ("a", "b", "w", "pt")

    def __init__(self):
        self.a = [0, 0, 0, 0]      # r,g,b,a
        self.b = [0, 0, 0, 0]
        self.w = [0] * 32          # int8 weights
        self.pt = 0


def _pvr_morton(x, y, min_dim):
    offset = 0
    shift = 0
    mask = 1
    while mask < min_dim:
        offset |= (((y & mask) | ((x & mask) << 1))) << shift
        mask <<= 1
        shift += 1
    offset |= ((x | y) >> shift) << (shift * 2)
    return offset


def _pvr_u16(d, i):
    return d[i] | (d[i + 1] << 8)


def _pvr_u32(d, i):
    return d[i] | (d[i + 1] << 8) | (d[i + 2] << 16) | (d[i + 3] << 24)


def _pvr_colors(d, t):
    ca = _pvr_u16(d, 4)
    cb = _pvr_u16(d, 6)
    if ca & 0x8000:
        t.a = [(ca >> 10) & 0x1f, (ca >> 5) & 0x1f, ((ca & 0x1e) | ((ca >> 4) & 1)), 0xf]
    else:
        t.a = [((ca >> 7) & 0x1e) | ((ca >> 11) & 1),
               ((ca >> 3) & 0x1e) | ((ca >> 7) & 1),
               ((ca << 1) & 0x1c) | ((ca >> 2) & 3),
               (ca >> 11) & 0xe]
    if cb & 0x8000:
        t.b = [(cb >> 10) & 0x1f, (cb >> 5) & 0x1f, cb & 0x1f, 0xf]
    else:
        t.b = [((cb >> 7) & 0x1e) | ((cb >> 11) & 1),
               ((cb >> 3) & 0x1e) | ((cb >> 7) & 1),
               ((cb << 1) & 0x1e) | ((cb >> 3) & 1),
               (cb >> 11) & 0xe]


def _pvr_w4(d, t):
    t.pt = 0
    mod_mode = d[4] & 1
    mb = _pvr_u32(d, 0)
    if mod_mode:
        for i in range(16):
            t.w[i] = PVR_W_PT[mb & 3]
            if (mb & 3) == 2:
                t.pt |= 1 << i
            mb >>= 2
    else:
        for i in range(16):
            t.w[i] = PVR_W_STD[mb & 3]
            mb >>= 2


PVR_FILL_POS = (1, 3, 5, 7, 8, 10, 12, 14, 17, 19, 21, 23, 24, 26, 28, 30)
PVR_MOD_POS = (0, 2, 4, 6, 9, 11, 13, 15, 16, 18, 20, 22, 25, 27, 29, 31)


def _pvr_w2(d, t):
    t.pt = 0
    mod_mode = d[4] & 1
    mb = _pvr_u32(d, 0)
    if mod_mode:
        if d[0] & 1:
            fillflag = -1 if (d[2] & 0x10) else -2
        else:
            fillflag = -3
        for p in PVR_FILL_POS:
            t.w[p] = fillflag
        for p in PVR_MOD_POS:
            t.w[p] = PVR_W_STD[mb & 3]
            mb >>= 2
        t.w[0] = (t.w[0] + 3) & 8
        if d[0] & 1:
            t.w[20] = (t.w[20] + 3) & 8
    else:
        for i in range(32):
            t.w[i] = 8 if (mb & 1) else 0
            mb >>= 1


def _pvr_c4(infos, buf):
    clr_a = [[0, 0, 0, 0] for _ in range(16)]
    clr_b = [[0, 0, 0, 0] for _ in range(16)]
    for y in range(4):
        for x in range(4):
            i = y * 4 + x
            ac = 0
            for acy in range(3):
                for acx in range(3):
                    iw = PVR_IW4[x][acx] * PVR_IW4[y][acy]
                    ii = infos[ac]
                    for k in range(4):
                        clr_a[i][k] += ii.a[k] * iw
                        clr_b[i][k] += ii.b[k] * iw
                    ac += 1
            for k in range(3):
                clr_a[i][k] = (clr_a[i][k] >> 1) + (clr_a[i][k] >> 6)
                clr_b[i][k] = (clr_b[i][k] >> 1) + (clr_b[i][k] >> 6)
            clr_a[i][3] = clr_a[i][3] + (clr_a[i][3] >> 4)
            clr_b[i][3] = clr_b[i][3] + (clr_b[i][3] >> 4)

    self_info = infos[4]
    pt = self_info.pt
    for i in range(16):
        w = self_info.w[i]
        a = clr_a[i]
        b = clr_b[i]
        buf[i] = [((a[0] * (8 - w) + b[0] * w) // 8),
                  ((a[1] * (8 - w) + b[1] * w) // 8),
                  ((a[2] * (8 - w) + b[2] * w) // 8),
                  0 if (pt & 1) else ((a[3] * (8 - w) + b[3] * w) // 8)]
        pt >>= 1


def _pvr_c2(infos, buf):
    clr_a = [[0, 0, 0, 0] for _ in range(32)]
    clr_b = [[0, 0, 0, 0] for _ in range(32)]
    for y in range(4):
        for x in range(8):
            i = y * 8 + x
            ac = 0
            for acy in range(3):
                for acx in range(3):
                    iw = PVR_IWX8[x][acx] * PVR_IWY4[y][acy]
                    ii = infos[ac]
                    for k in range(4):
                        clr_a[i][k] += ii.a[k] * iw
                        clr_b[i][k] += ii.b[k] * iw
                    ac += 1
            for k in range(3):
                clr_a[i][k] = (clr_a[i][k] >> 2) + (clr_a[i][k] >> 7)
                clr_b[i][k] = (clr_b[i][k] >> 2) + (clr_b[i][k] >> 7)
            clr_a[i][3] = (clr_a[i][3] >> 1) + (clr_a[i][3] >> 5)
            clr_b[i][3] = (clr_b[i][3] >> 1) + (clr_b[i][3] >> 5)

    self_info = infos[4]
    pt = self_info.pt
    for y in range(4):
        for x in range(8):
            i = y * 8 + x
            w = self_info.w[i]
            if w == -1:
                w = (infos[PVR_POSYA[y][0]].w[i + PVR_POSYA[y][1]] + infos[PVR_POSYB[y][0]].w[i + PVR_POSYB[y][1]] + 1) // 2
                self_info.w[i] = w
            elif w == -2:
                w = (infos[PVR_POSXL[x][0]].w[i + PVR_POSXL[x][1]] + infos[PVR_POSXR[x][0]].w[i + PVR_POSXR[x][1]] + 1) // 2
                self_info.w[i] = w
            elif w == -3:
                w = (infos[PVR_POSYA[y][0]].w[i + PVR_POSYA[y][1]] + infos[PVR_POSYB[y][0]].w[i + PVR_POSYB[y][1]]
                     + infos[PVR_POSXL[x][0]].w[i + PVR_POSXL[x][1]] + infos[PVR_POSXR[x][0]].w[i + PVR_POSXR[x][1]] + 2) // 4
                self_info.w[i] = w
            a = clr_a[i]
            b = clr_b[i]
            buf[i] = [((a[0] * (8 - w) + b[0] * w) // 8),
                      ((a[1] * (8 - w) + b[1] * w) // 8),
                      ((a[2] * (8 - w) + b[2] * w) // 8),
                      0 if (pt & 1) else ((a[3] * (8 - w) + b[3] * w) // 8)]
            pt >>= 1


def decode_pvrtc(data, w, h, two_bpp=False):
    """返回 RGBA bytes (len=w*h*4), 块数非 2 的幂时返回 None。"""
    bw = 8 if two_bpp else 4
    nbx = (w + 7) // 8 if two_bpp else (w + 3) // 4
    nby = (h + 3) // 4
    n = nbx * nby
    if (nbx & (nbx - 1)) or (nby & (nby - 1)):
        return None
    min_nb = min(nbx, nby)

    infos = []
    for i in range(n):
        d = data[i * 8:i * 8 + 8]
        if len(d) < 8:
            return None
        t = _PvrTex()
        _pvr_colors(d, t)
        if two_bpp:
            _pvr_w2(d, t)
        else:
            _pvr_w4(d, t)
        infos.append(t)

    out = bytearray(w * h * 4)
    colorf = _pvr_c2 if two_bpp else _pvr_c4
    for by in range(nby):
        py = [nby - 1 if by == 0 else by - 1, by, 0 if by == nby - 1 else by + 1]
        for bx in range(nbx):
            px = [nbx - 1 if bx == 0 else bx - 1, bx, 0 if bx == nbx - 1 else bx + 1]
            local = []
            for cy in range(3):
                for cx in range(3):
                    local.append(infos[_pvr_morton(px[cx], py[cy], min_nb)])
            buf = [None] * (bw * 4)
            colorf(local, buf)
            x0 = bx * bw
            y0 = by * 4
            cols = min(bw, w - x0)
            rows = min(4, h - y0)
            for r in range(rows):
                base = (x0 + (y0 + r) * w) * 4
                for c in range(cols):
                    p = buf[r * bw + c]
                    o = base + c * 4
                    out[o] = p[0] & 0xff
                    out[o + 1] = p[1] & 0xff
                    out[o + 2] = p[2] & 0xff
                    out[o + 3] = p[3] & 0xff
    return bytes(out)


# ---- 原生解码库: Termux 里就地编译(texture2ddecoder 的 C++ 源码内嵌) ----
# 纯 Python 解码器保底可用, 但慢; 这里把同一套 C++ 源码打进后端,
# 在手机上用 clang++ 现场编译成 libtexdec.so, 之后走 ctypes 调用。
# x86 实测: ASTC 1024x1024 7.0s -> 0.077s (90x), PVRTC 4bpp 7.1s -> 0.047s (150x)
NATIVE_DIR = os.path.join(os.path.expanduser("~"), ".unity_native")
NATIVE_LIB = os.path.join(NATIVE_DIR, "libtexdec.so")
NATIVE_SRC = os.path.join(NATIVE_DIR, "src")
NATIVE_SRCS = ["astc.cpp", "pvrtc.cpp", "etc.cpp", "bcn.cpp", "atc.cpp",
               "crunch.cpp", "unitycrunch.cpp", "wrapper.cpp"]
NATIVE_ZIP_SHA = "TEXDEC-1.0.6"   # + bcn/atc/crunch
NATIVE = {"lib": None, "err": "尚未编译", "log": "", "building": False, "built_at": 0}

# 源码 zip 的 base64(源码树 Texture2DDecoder: astc/pvrtc/etc + color/fp16/endianness + wrapper)
NATIVE_ZIP_B64 = (
    "UEsDBBQAAAAIANu+jF3fyBhzXB0AAIu2AAAIAAAAYXN0Yy5jcHDtXVlz4ziSfvevYPfEVEiy3UXwklwqV4fPiH3b3ZmNfXBoFDoo"
    "Wz2ypJZk2d4u//dFfuABgABFHXb37nSFKk2CQGYikUhcCeAv4+lg8jSMnR97y9Xgp4cfj/6Shnx97K0efnr4JoUsV8PxdFUIm4z7"
    "ethiPL1Xwn4czCazhULgx9GcRRRy9PmzM16OxtPxKnZG4xcJ04CY+Hb0tOT4HE7qy5c0YptSHR0tV73VeOAMZtPlyuHMOZfj1X/G"
    "63ixjP/e60/iu45z7vx25Djui+uecNgCDACvAD3AC8AI8AaQAZ4BhoDXgD7gJWAT8BbQbQE/YNA6Ac0rvHmAF4AR4A0gAzwDDAGv"
    "AX3AS8Am4C2gG4ACYAB4BegBXgSCZoS3G0AGeAYYAl4D+oCXgE3AW0D3ChQAA8ArQA/wAjACvAFkV4LmGd5CwGtAH/ASsAl4C+h6"
    "oAAYAF4BeoAXgBHgDSADPAMMAa89QdPH2yVgE/AW0L0ABcAA8ArQA7wAjABvABngGWAIeA3oA14CNi8EzVu8uREoAAaAV4Ae4AVg"
    "BHgDyADPAEPAa0Af8BKwCXgL6N4A/42gGeDtCtADvACMAG8AGeAZYAh4DegDXgI2AW8BXQYKgAHgFaDHBM0LvEWAN4AM8AwwBLwG"
    "9AEvAZuAt4DuGSgABoBXgB7gBWAEeHMmaDK8nQGGgNeAPuAlYBPwFtANQQEwALwC9AAvACPAG0AGeAYYhoLmNd58wEvAJuAtoHsN"
    "CoAB4BWgB3gBGAHeADLAM8AQ8BrQB7y8FjSbeLsFdH1QAAwArwA9wAvACPAGkAGeAYaA14A+4CVgE/AW0L0UNFuXoAB4BegBXgBG"
    "gDeADPAMMAS8BvQBLwGbgLeAbhM5AAwAr5qCpoe3C8AI8AaQAZ4BhoDXgD7gJWAT8BbQvQUFwADwCtADvACMbgXNG7wxwDPAEPAa"
    "0Ae8BGwC3t6+tQ2NyH/H4/uH1b8v4gEakQvRipCVx88HDNMHV31NHjjiTXgvZbwM0EufM9QMgQEgDwyNDF/FjxqnPhip/uBaWE4x"
    "J7zydihCqiZggNcgReVLvIo8CO6ZxPR4OhlPY+eJI++OeK+j1V05/fGquxCtdvepVRPUlRiDE4knHn1ZR6vuOIt49bSYFpr9Qcf5"
    "9s2ptZxTEbt99GblIAp0FqJA5wFxhjYm1GicJS6qmhJY1xkcOp+4/o1GHefrVyeMnO9A5GxOxrPVktMGLed7pVQsUpK5W5H0Ajmx"
    "7yk0fc+WjEeUknEkRZr2xJxFKTFnX6bJImsyRTytjKQxcpgJpS2rExUh6U8UlCgQacF9vKLPkrqQtjb6TyNNV+TXSTzV1LfWqNGH"
    "Rr3GUzrHlMD57LTqYIJe/spf6pzVWo1RroDh1GGb9TphUNHo7VhU8T32lv/k2s2/O+fnDpfPzxCf+s/54tTY02QisyrkOx45NUrL"
    "y7OelEsmBFdEiSfLGPEo39+IRiEmF5fKVSY4klIqs1NKymVGLBtQfz133CqYOeI6ZeSUElmxHUMkX6uyC6ScURPOQvIN6b87JeIg"
    "zjM1rufiMKoNVSrnqTVfLbqrWfeJRbrS8C+a5k5WsymPJzhA+kadYpUpJgz6pPc4r+UKp9cIUhGXlIvr0tThBigM+RtB/m5Avp6N"
    "hzDiq0VvuhzFi+5yfD+Nh6Je9U5ApNFPqTT6ZKI5JMNYJ8vS6MEStNy6KAn+fo5QEYO++aNciZPonqRCPOj0HINLG3/LeNWNp8P5"
    "jDMDxtKXu1ZHcLhg4u998ref/O0lfxde8j3520/+9rw0ZxlKlxrsRVLvslBGofd6qEehfT3Up9CeHhoAr6eFhsCrh0bAq4c2gder"
    "IqWu0JMPkZUgtWB1k8jEx/vCRy//2C989POPvcLHQKLp1U3iTGgWPkYSzcLHpkTTq1eScX/yFH+MiLl0qXVjsF1G1eQitsfYWk25"
    "ZAmbZ8QWCnolMfZXXxLtgXU4szcV/m1Wd7VESlRfLZh3qQZqaZVUCbXQDls9lB6miNl9GC62aKrQH0r7RWXNlaIpROPPJqGipH6/"
    "KrWxRqEgyxoRRChrSBChrBYhQllNEjyUNCqCh5KGRfBQUnsED0kNWr3O42E8Unt4tcaqu4wn8YAH0eR/d/Q0HXSpb0jlBtkD1PO5"
    "ASV9khYLByjptSsKbJ0U5DNmU/SRFP+3dpORH09SdxpJ/zeNfuzU1iyLwCiC+MS/+MKkRBRIfU0KaUa8F/3ZicLQj2T9tDKbVeVy"
    "hrMO84CaoYTpoITfwMhqW0X2SAWErmlzJHVXH7mNCpmXd1Yfnca542sDGYrFeDblaOdOwMk+coZ4esMghWKESQzPDVoiymgy662c"
    "Ef9GqzzdcRzHNKQYzflwf92j/kZtAOMtWB24LnXCHzFnUFeG4umCT40PeH5O+0uzp+lwVBuJUuKjmi/012LMqXhGNMswy+eWEvbS"
    "ohCvVA4a5lyAAzLyG4esAzFSKcQDd7bx3aCMcRalo7HW5sFYnk2b1G3DtbpakZerxdNglSCHkXxu588P+fPzeLiSXh+gnfn7vLdY"
    "dadPj3nI8Kk36c4nvWksxaLXxFbMFhJyYOvyAd19XAhVsA7iR27+lHc9WdZ8QBBq8vTbkiPh7YhOa3nHAv7B66gZG6/Gsyk+cdk5"
    "l5PZ4J/XvVWvXSbG8WqZI5nOpiLgzfm36epv8a9JcjR5w3gwG8Zd4ir+1Th5QyhmoxFvG+WZm54yqyO/DLhuK1GT+U5j85cz5DRm"
    "T5nRyrSUW5pVNtksJn1pVvitXYj2qzInXYzw9wWXgZiSC7mQwyhdsqV/v2Uz4PJsOJOePctzlfiu/pxK4rBk2Ib4KdU9yWwZX6L6"
    "rkJW46dUty+bfdhSy3Wbstkn95ZyfRchv51INcaVEjFpaSlLJD8XIzOJQkbT+GOyZPcnI7Nbmg1Vd7clY4xfQVqS7r4nmVIJl5QN"
    "24uMhl/VXWYvnkOpmF6u70lGrEkWa4yMRnv2TJpa8mzHqWrRu5HRniWq70lGw6+W50Yynqk8ty+UQo3ZM2fVpKVSfTcy2rPasr0H"
    "mfxnbmMO9fMsbYHZAu7886r+VAu4z28bMZjamIpC20P4m6jay2afn6mevv+vtGU7sIp9XI3ZS4sOpGP7UT1MeW71O6TulpiZD6ox"
    "76bKh7OEm39vxQmC/6Bpj2SGwO/cMa9lniHwMQvhAgbS2EiEM0u4Zwn3k/DCgFUm41rIMAsZz0LGLyHjpf55GhljuGcJ95NnOxnX"
    "xDWzhHuW8ISw1ewF6U9TsyxcU4cs3Fd/QbFwNDKuhQyzkPEsZPyNZFwLGWYh41nI+B9EZkObFJjH+eZwzxKuSI1ZivtA4XbrZFSp"
    "XcNTMr5FGQ8TTuYvX3OgCVujn1oaiSaRuS10pUQ98svz65l9FLEStz3hPdiXHPKymWmavu4Kiucp6WNac/rshGrUSW9Jjg22+H91"
    "aN3MiH45/p+Yx27x77Rk1LfiTSLWpLdGkW7OXo6HSyCZ1pZFgEWe2cLBstyYJHbizPkfMX3e5kFfZQnwgONjinF6LnGuI8yn8Z8z"
    "hjVE8NF0fpaz/0XPZ7uAVPM6pvVyzTs59+rESgBnNOPiJHuqS49tI+cvzrlh7r8Gz9i+84nU6Hv22nCEM+9ADfQRyFw1VLgLR1po"
    "qLrYGUvnF+gz//OVon+Cd0VSKL9QoUyPj+vG9frZ0+puip5B0nnoDrgIv3Kc3wQHtcfV3S8dchzhrPySukJyKUkrEL907l46byp7"
    "b9nbm1jp21+vjjfpVVEF9CI/2UnZ/lSEwyjCkaQOmdUND2V1PTJrfnWr65HV9TdY3SY5DRzE6qbs/Wl1d7W6UtVqmqoWa5nqVlS1"
    "vviHri+/muuLPDL717Wc/3qFeWQsUtkKmMs5L2Daj9CWczXNq34xY3mmtJ1i6fabtGD7dfHflXhXXG4s7JhYOd7Aiol2SveNnGlk"
    "Nw6hR/Peovdo3iyUuY/wd8Qd8udUv/OQ02+5Aw1n4ocfiDw5F37ifeF2IbLsQQPLziO72BpH7bLY+JAgoP1ZPKxVl8YSSfRP6njC"
    "SuA7l5hIQfu1eLIoL4Xl83g1eJBQov+QI+VaGjvuF0XeCiFyNMK2Onl7SroNpil45AOCthWD8E1SpRCm6Twt3SLu/bOtMhfszVzr"
    "/ZhrVWCuAmYjR9tlysAc81TuUtWC2jKTEd/Af1OkK/C/j1SNLdQesqzCS5aPyGZqDSK1WN8KtTLxtzTUymIRi4bL3aWKMu/99JwG"
    "De+n6qwSB8zdkYWoqlxYVlab0imtgWuPp2jEJz4YqJTRbWSd7IbjvShGGyGiLXQgTxrxlMxtV1D/o0Jbl/qaqkL0UyGy9pGteRSJ"
    "iplrGNjOPYLNxVAvq5BEqHFOqqh7s1JPAq6Zo/F9+hI/dvtUEPn8XlpdC+cT2Iq6k9ZflKifl6ZEVhn625guHl1gJUkO61Y0LcOc"
    "olTAYDP8/dlsGgbhEpvDeNR7mqwsfB6Cu7as5bq25Zp+rjafciRyicauFN22U12op3bJfRlJ1T5XPzKGiY0otDSSYhpwe3n3oK0M"
    "DfJkNKGtNbSJ07Yj2iq/k+8NGLVLxozyOFGVDQaM9dIWmSQ0xoaW+FElogrCO2tvM449DE+1Wi4IPlw9FnuQ0VnIBIlRK/XbVe6z"
    "rraBBV3uqHBa98yiSd/lsvHV8rUlY0imjJSYF2WbWxJL5xlGwprVN9mwqrxiqNOumEzj1SvyyrF5O+Y8qJRzDZN3cBkGX+wTD5IK"
    "BxZ9tehskUmXK+sY0yC7MftWVilpkcloFBuyYr6V2VGp1ZbNm0Tn+Fwua4WcsmdFaZwUKWSVlfeLfFcVBE2CWHJA/SB7Ib/l/YdF"
    "/NgbTzOb7dGJN3IOFAyGLlBxW0zekdzRrm1Af3yulkKiPungJOmrH5kmCPNt1ZQZ8EOf6zWaoJuNatkxSNR0J2H0vS44lAo5tZH5"
    "wUnjTmGso9kahXphwWRDrhvSSUrjQufDmMDUV7J11sPfl1VTf8nAaqHfZOB1O+7kmq70NlSsX8/liqI3gpo2ZtNl40oDEW2mL9tL"
    "RttAm+L4kSwsOYZkXZf2hD3yVDx71OavydgnLRYf6WJ6bp0MZERvLUjCxMgyquebyR57v8wW3cHscT6bxrTPi/Dmo5VaSiaZefvh"
    "XJ+B0xBwftIkdP5Tnm8KlT5m/QBpNSz9BiKjakSU/kRCI7D0QItY3ELaMDWVWfdS7ENbpyNOn1vntZiD4kNdvHjyi5++vGmjLyKg"
    "jKukUfKAkvGWMEseSZwNkj7GWungBsYYXjaJSlMephhizlYsJvhuCZJEcwpRvvJaweQwZgjzDGF+IUwfwrEvKtqUYTHS1/CnrBY/"
    "Hl5cyYqMayND26yTcvtAcXklChRvzO9gB/UghjxDZjxDZjxDZjx7ZvzDlP0H1yObYlBmfYOgfIOgfIOgfLugghJBRWWCisoEtWsN"
    "8ssERTkJDFIIDFIIDFIIKs32HFAKO6gL8Rka8hga8hga8mie0XrLj2CgdukHzUtkkBwMQgyc4k2jJn3zOgWUejt4Lh+rZzk0ReqM"
    "gPopsnCS0xEvXv5Cp1C7IraIJr4nH+r6IRJFprztmPJkPmwcZkx5HZU1namtSLtW0iZ5uBJpWR5lXULGLH3C5JSayfwhPakGz57S"
    "Vyx0fHhfMBBrSUnPMBQ9Q5qlkI6vMBSKsqZbOIpIYm+drOgGJ5k9xWMg9S5GMRdIyntqU4OTvFEtOWMHPBswybMEqdur2qVLunpZ"
    "HzmVgSfJQIT4WR86kPrMazrjD9lLO9pySyBH7LuOZHrQdewzRzI42dmAFHvgSEZM+oIDN9ZDnsH1kFXsVeodBJ4c2INOcsqLOstK"
    "n4V5UyduKPw7uuMj2bpzPoAttGFjFmzMhM3SDZS7BbLNx3PTmjXfkjXPnrWBPWu+JWuePWsDt9rsv8Y3s/DN7HzHdr6ZhW9m5zt2"
    "LU1R5WEM6bvc1sqNJSm+3NQGbqVxwK4os3SBpYOSJQ4tEUp629wASL1EP1EIGfmgcl79ItpgE9qwJL97ij6wsRMY2OnJEjSMF/84"
    "hRduU3i94rguqFoMg3LGdb6ig4pbwZA6S3+s/jQPKug9MlS0YNTGLh96j+j/oA8gzuj9Rzra4uSoR444SUjfLQaxQtBAD0Evgxt7"
    "mlsn1uXI3Hw3zvE1DWB5wMH66Dwvp2D/lNg7TboPCBxkX1n+lUn9sCQpPW084zDFpHW+DtatN3JanjktH3KONufGkI+tuR2UcmiV"
    "+lZ8FqRuGzxschuVHUYL1zhIOxuyQ7voOiG6SoSuEqLrd+iKF+18rhyB7B2cYmB0HQldK0QX39BzlKSWDg9bxr/e+fLJafE6f1fP"
    "OEOGDB4OtHTWpCP+zk6kiy606frOibQuUPhmKAbbAgP2L3J26lr/3E7Z5mOjr17RYWz8SSoKO8cdsbplY7KwnpUdTUomkWQ+7vyE"
    "lQ/4DDTQj9Q8KVLvdTl2fgaybaHs0pp91eXTsExf9FArW6T2LBj6fGTmMpcxbn2dl/0cBzi+F7LqTT7+exFjv+/b4AxKcEbboQpL"
    "UIVgT12F2YQvKsEXpPiCHZbhef0VDirZefk0eE51LjnSkBfNgNbnqU3u1TXW36p07iyVRzZDf9aeHWsPVZ73qD0s1St2wCq0Jb5K"
    "9cj/4+h9YTJhO5UxqYvJbaO8KhSkkWZW1u4G5hY2uyJ4H8ZNWMExwv8QbhLl0oI8LaioyRX2mbwfx4HK3tZOJu/HmV8UXAXP/Oij"
    "2DOUa7CZveZHsceK7EVb7yB6H/aqe/aLNRGeOl5rzmjCTZizRA9fHd0VbQ0Hs9y1jP/vOJ+5sh+LttyDT57ZG0xNtWnvi3Kbjyqb"
    "JRCIpRMVemEoFkhUmB82XrqR6ouh0zJxxRKIcAnycqch4RtQL/ZbJiy7A2Pi4nz5fK2irsWvkMmJm/9H9iYs/69m7M3SYhiy9cqx"
    "vWrmEvPfWI0S6yumrWOvbrqmQyau2NC/Midf9Q8q7gF7dbNlJnEQf2HfW4a6ltGm/f6tsi5FYdHNLF9IIvmfLD2+svy/vN5pl7Fv"
    "k/HQIuK0k1MqDOGgUk9bkzxlc2TyTEeHR0nMjPGqlAPWCktIs02kXWO8t6KQmHLnxSvVmGFJLXnvkgwOYIXWWK4umiGawq1v3REw"
    "Xbv2SSD8RPR0jObovoju6dFRYMeiTpdIXdiz/QXgkcdrRTlEOxUFb4TSBelWsliuhXhaSNJouCmbZWvpXuXWROuQmP1XLdmob92h"
    "yAzLcS7kILPkiczxJ+wU+xJbaLko2EBva33A0CidwhEBBe3CFWk2ugYCFnYqiO3sI+uWJXooogd6dFGGemnRJZ1ueZFVqp2FgkuU"
    "RauXieuJoF3p6qZdC3wj15vZK+hC5aumttEZ5n6QIRJMbWGJUJsrZIBttkWM2bKSNaZ6A7rNgQQfbJvWd5HRdqzvmp33tU5EwcZR"
    "Fdn5f2ADZYneFNGj38uepYV9KING+BB/R105hGGTeEiyvIVp217rgv0MRFoCzUrEQtNgKXU2rCHnwtswPUOnRpiTm+M+FbY3IsGn"
    "c82/TnxpWr5kHsO6p+Y+EsA8pRADHusVh11I+x2DJ5FSsEYzKuKkkGbLsDaxFtcFJsL55NRofoGEBM8zmiKvkR+JFHKqhbTNnMCj"
    "nEfOdzgVyJZH2U178jGgXP/q9iPPNN36/Lkw2f/5M5xb+91Fb7yMa/wh/tuqNx32FsObxWK2OHF+/K/p8mk+ny1W8dC5+Nvfr2gi"
    "7LG3+rG+cSdacnnZNn4D2sI9HbUtXYa2zs7efrOu3/MYJ07hfArDCQcnxdMQTLGsK/f5wQo4ClhasaeqU4WDwkEEluM1jIztvggj"
    "3V9nnjd9Nkzr/uxEtCfYPeDyy058FJcNDBPiB1yV2ZVJf1uOgvfmyNtpTSN8b7bYtmsZb0d7MkPVUzDzjS4xLTB6fIyvhU2lVWpl"
    "oUrDVZCzV9Ue+Lym+R7tvpeWTHbMqCbxfIl42bYfoFiZUb1PsKvxKnM62EPdSgUQ7ufJUJ0tQ1+mlDHP4BmQlozqF+LVrd1dgf1Y"
    "8lUqIn3bx/PivYqF0Q3vtdoGey98bT9R7pA9tu1hHvY6bdX28P+ytnutP6i2s3fQdpe5O2r7215NzFbeXPpg61n17fES3x4RnHny"
    "GCYPKrdjxvXt4RKHg7seLU6LbPWfnc/iJI1aFkDHPEkXKK+KiR70RA9aojndElE4MfBnBy2dftjKSnjcJSJfZSLvP/A3VdRZmqWI"
    "vMwjP/M3OkjXUjj3yPsQzSFdeS6fu3cqzrlSbzhXEkMGXBINZ5UnTs4V3Jh6RKTvl6bTxfCZkHMKls/kk1C7Fx0lXM7Oo4rnhiNl"
    "opjwmWF5eETZHdEx6q26obclYtIy54iywhMZvruEabS0f6f0jI4PQiRQQ0z7Oci88Oa88OZT/tdsShATmLler3kmuFIdO/NO2xKT"
    "iZi1dep5UR6fuVJ8SZAVUjJzyo10ZUuy5FX1bg4jMIdzJAnxGNloQODHYLGBwjkG0QaK1FKOb9bRuTgzqpvdIL7N+BxV7bE3mYgD"
    "pbNKza1EIzcGfPjD8rq/jGMsfDfEvuM6HdNHbXhyNMRoJE4nV/3u06PlWHr0JLFHt8s7C3FEFGEVNBDwj3PxlxCHUvhpEk6omlL4"
    "cR5uCQ7M2ENz7LS7rkdvmoN9QzA5nFpy1JQO7KSML7NL4k0NVKt42hTSiCYmRVqjk9GCZP7stl2M2zjPng27n8TZAL+hcHn7zG15"
    "wG15aNpA4ScHq4by3UJJQmkrUklWtMWlhMFv32ir1N3Y+auTbuhQpp93RUjbalKkOb+51hsboC0ard0bLsXx2+JkApcR/n1V8j3p"
    "mVC2sQr3wq2IeMUS3Cs1K5nypTrij8zI+jkyT0XmF5G5G5ANMpOSadBXKBCd6ZtQCVQqYYFKtIHI0EQkUIlEKpFmgYhXQiRHDgub"
    "de64fvXpNgU8DbKnYT2l3c8+9LMPjD4MslfqMvlb3oyQaduroqWvipa+lmjpi0jwomjpywYt/VPL/n9rWdaj6M3nk/Ggt4q7g9lk"
    "tkg6FFoX4iRvwhuzpxUOeTdsFlwlZ1p2R4SqO3qaDrrz1cK55Q8YYl/dybdvJpFB90R707/T0snJhhDtbSMVE4Ziigo4DpYf0wbK"
    "jUK9+FOopTl8y0+yKTu6FcOBZbY/NflJd8Hwj6bjWykBU4/Z0CzHt+I9Ffa5CaU33i4z0XPFRqVmpORuKhohLIyXtUkVNHdjn3c6"
    "hVXNeQf+CYbgIAuWx0TUenTqG3i635snZuYptPDENvPU35snz8xTZOHJ28xTr5yni808+WaemhaefCNPogFITj9Hm8Er3j12Wfbq"
    "e9zhtX0t2FWzXYN0XLNmux+l2RaemJmnj9FsC0+emaeP0WwLT76Zp4/QbH2tsdz676PzVa3+hnrxXta+4K+3oS68l4Uv56O/Fx/b"
    "WPVyPnp2Pg5syQt8VNTzTQPSHTR4F808gLU+iGYewEIfRDMPYJUPopkHsMR7aqbxokTjlHh+Fk3/WXl7sA9tpUsMz3E2HkbdyuVz"
    "+h06mRiBb6COCrKE2nrfIMvriEXplTit5EacVv3EMQQz1xLuWcID2dew4Oibs0BMnvGiArMsffDTB8Uh33jFA5mAtPLbi7bgoFNT"
    "Lnf060LkA9ci8u/flQvARvWC845WFFkGsaci3Wyq7pA4VH5yJvJplPyaANOVID9xMueclvkb3ZTWf5BvQiheCwot/yTd/lmInp8F"
    "tTlu6v1ZElO9D+UnpbujzdBrS1YlSPXJKCnWSSLwunRJKmbqBMe8oAd6zRfJROBkNr13npW3h6pmYfzYu89Pu8wR8OyKQlh2cZPv"
    "M53eIZbcnc9ZaZoT0GRujVYZk+V2SpAUcUaY53YUL+5YEHRkVHn+kq6gtJoEMv1Xob99miOWaVKQYQ1eJEqmifsvaqIXCqLJ4iEt"
    "mbFIb9EV0zs8gSBJfIL5un431vw10VvxvdZ/4VFfT6hoHvTEJ46QfNHuY6ENp/rS1Mvb0f8CUEsDBBQAAAAIANu+jF0UX6fxfwAA"
    "ALsAAAAGAAAAYXN0Yy5obY6xCgIxEET7fMVAGg3igTaiciA29tqHI7s5A8cGTPL/7qFXCFbzZthhx6YoxBGX++Pqb8YqJ+HFGpsk"
    "TI0Y51IpSd0+e2NUQRwysR9KDauQpVQ0jQ++wm3wCaYs4z/Wux+ci/vd3Fyf9CMLpYjOQQE5YlkwtuFFx+8yuM68AVBLAwQUAAAA"
    "CAB0v4xdbk1Lz9kCAACoCwAABwAAAGF0Yy5jcHDtVm2PmkAQ/gy/YnKXXODAdhfQcqfeHzGG8KaSKlhYLba9/97ZBQQWJWm/tGn6"
    "RWF2nplnZh9nfEzScH+KYngIwvTD7kF9vBp8FvYNYbbP8p5p4e+3WZ6w3eFNVQvmsySEU5Iy12MQl0c/jbwvJz9lybc40pqDswn4"
    "BEHCCh2+q8oZlnCGxQI0FyaVea4qecxOeYoHP0A7w9tbc/CuqucsiSCKwyyKPSTpBfss/KyFWVqwJvszeEUemuLVtsR7VDBdxXQN"
    "DVFNsXLgGZz1XK0OuC+EBBlx/IqseXrxSNecosuptY60cbRaR/vqqCrJBjQMtgQNYz4BKV1CiK6rCvJQagKYYzlsFgdg0UQXMLox"
    "YcpTNyA6BpreAVljICql6uS6h6OjDO0xVE3RRtSsh3LGUJTe4yhg2hTvsu2qAXb7jkXo8BHcTq6pjKEyxh5gZjLGkjFOg2lBrgDZ"
    "ErnpKLkXGUNlzJAcJTLIkkFXdsq7qsT7Ih5KkcgyI7KEyKC4X5Xvy+/Il5J/XL8Fi15fD36pERPa7k46KsG7c3RZwjdgL12YPYDN"
    "7sB4hycdrTQ4nLnKJstBu06+hMvAhDQuGT65fIbO0bgAOuPfxhJofYqPVj3wruCo5DqtxqVwwt4gS/zUxOsTfNJ5p2xdBEYon96r"
    "hNMW7LSaI49kgLW+VlAZqGwgaLCm06oWrIbvn84CybeBI++PyGd+uz/g4H1NIrbrWXZxst2x7pJJDv42Fkut4ybWUwVH/s78xmEV"
    "6c5p4Yl21Qywmn7ICVD+m+4Zb0a5VFHqXIacXIpTWbuBgtNmE+crOsNtKckhuIixwL8XnYTcYBiiHzKgrAFlF1Byg2GYovlcOW6F"
    "VQbLvrqdipFQNkr7eKmpV2YtKNHjYrZX195Yr1mmVHMT16yvk4d/FwOz/k9C57c15Lv/RfQXiojOxlSENbh9JdVuQWh7/v6483ti"
    "M3Eo/Qm9/QRQSwMEFAAAAAgAdL+MXUYBMoxxAAAA4gAAAAUAAABhdGMuaFMuKEpMz01UyM9LTuVSzsxLzilNSVWwKS5Jycwr0cuw"
    "4+IC0gopqcn5KanxiSXJ8UXpSSYayfl5xSUKpUApi/gSLYWUxJJEHTDX2Ci+RCE3vjwzpSQDRSQjNTM9owQhpKWQmZuYnqppjcX8"
    "RAtqWgAAUEsDBBQAAAAIAHS/jF3qi442axYAAACMAAAHAAAAYmNuLmNwcO09a2/buJafk1/BmQsEduNORb0sx00H9YcN5sMsipnd"
    "xQJB1pBtOTFuYmdsp3Vum/++5/AlkiIlOY/bdlBPNY7I8+Y5h5R5TP9jsZxe380K8vNkuvzl6ufDf8iGt5vtbLHc/nL1TmvLN5ti"
    "bbddX67Wi+3Vjdb483R1vVob9H6e39IUWw4323y7mJLF8nqxLMjH1WJGZsV0NSvGkykdT65X0392pqvlZkvuQIBsvH1FZvk277Hb"
    "KMT71d12cjfvks+HBwKGrIMeuYRrAteawt9wTejw8AD6yV8BOSWvOghLUyDQ7SDFruylrl5yTEKEWF9OkjQZXxedv4D0EfI5QkZH"
    "k8DqptiN/0PeRxOK3Uh0PM83THAyPY8vgNdnwuzT0WUOk6Tbk+1Kft5OHlDSOQEJyDsQlyl+MD0PkRhHAVrkFQlB6DV0vyFRj3Qu"
    "ZdOlaprIpolsQvpDRi0yqSElBNaoISW9aRIwSlqToPZweFBcbwq3mFLEsCQqbwVBcesUDUzF/5WsTBvPAPR6u1pGYYePKXMZNaZx"
    "F7HmqzXp4NgvADoYwttbQlN4Pz7uAYV3705BJWDNHe18wfifz8gRiS6Ghw+Hh4hbeq3bX3nj9Wp5ST4Zd1e6Ly9u8suCjSjrW97d"
    "8BjYjHfAtPMJZI7QIPGwCnGPEFc6hKRLQOx5sT6nKch7YIsHaCiiNAQjO7nnpoD3twYPbDo+5j6nge8E+M4E32ETt+LxKck42kEl"
    "wGc9ISEbYRDw9p73jHlzZ7IDiPseWg7MFbN/vKsnTIaID8wB1sX2br0klI2MmVCicX59e5W3SyhAGYZ1epUvl8W1yi7MtTDF5OcZ"
    "j17EPg8uevwPeqHiE1shQrGNK55z5+cdr0gKQ8U735D+kPVHen8i+mVECZhYh4lLmEiDSXSYqISJNZhUhwlLmESD6Zcwqj+V/Xpc"
    "W6rFmmqJQ7XIUi1xqBZaqiUV1Uy1Ek2tQBMfUgMTVs0OMOAw+kBE3nf5gOsJOo215JHGInlg66sumy0gK2COaJU8IkwewPN8IUwj"
    "nAqly1ke6fM8UjcZRntPhtUw40kv60mooQYkY4MTlCEQdasJLvqR4DwJjqZ2hotePMPV+Uz8eJ9xu0PocIe4njy5GX9azLZXRstV"
    "sbi82rr9QgPjFmLoYH5jwGUnp+TpFU4lJADHMUm+JmxxYTQ6qdxzKoLXsc3cosNbvd7JnEp1VbMGJguBwFYawW4+D9irgmw4cY0L"
    "lwi6GzucmCUIx0QdaxmkrSercS+H27B0zzLYM/h78hL+7obR82iPUEdcJD/i4u8WF9X8nnxLgbG+m27JaLH9o8hnxfoQJFU3ti+O"
    "S2fEp1wyniy2H1YbtALa+QREQIgO+z+2MKEYTEe8Q+vncl3FqKyBl1xVkTFMk8BfwGmTMgO9ZcwkTfCSbFgF2lwt5lsd7IgvTNW4"
    "sYERy72b4mZ6e9854podcQXOgQ8szTfb2cnJzWLZgVmVpuCY0Mwe/Q4UaRheKTG2C9NKUTo86GHRx2TqgiSdDiVv35ZqMnfvDi2T"
    "3BbFPzulmVfz+aYQAd5sJDUopZSSRI21qrbSLG7a+xkNqRks299elntynkPNjtIC4OpDNQnYBhhPbrfTD+E5pIfDz+TNG0KikAYE"
    "X4F6wQ1VL7gJ1QtuIvU6PAh2U3j1kA7/kIGyf61uEDuDl4Yd6DD1N4hdwEtiU51D4w3Dnk69vD2Sa9jTLAtM7KCF5BJ7XhRuq3kk"
    "pwbvedFGch82ILeT3KN3UIcdNOg9b9Sb1undRnKv3vtLTg3J3TZvJ/m8kXct9tyBTdvyDtrrHVSx+9TN24FQxQ6CzB2hjigxBUFs"
    "YN3Cai5BGO9s6uVdL4iQ3JvXWkgetbSaU/LoUXpL3tm0pd7UlVODrL3eVatFtI3ePslTeJmSB3qM1dww3mlal1sq2CZv2m8f36Ya"
    "zGp7Rqjt541RUuPn0WDg0Js6sWlF7xxeGm9D7/obnlsa9a7JLUmeOHirvwKbd9nD9I4aVx6OGFOeOo3cVqNWwFGX1ZKk0WqGGqbk"
    "g3Tg8HPqdDyzh41Y0mg1jwl5ZmrMDjWZiUaNKw8bW88OYVw3YoawjhGbzLx+bvOujlg6aLS5ZwDYqidq9BaP67DxHjTmNY8gLLek"
    "qXs28GdFPTOF/dD0lsqUHVQlV9hxEZt6B451auDhDcjeeayeFGKD4F6969VgIzaI3OPtcM7qOhWQm+YSDymekafu8fanZ91Tozb5"
    "nDo8gUveRm+f5INpo+QeqdjKAybRam7xTJvVpzmYBqu5xb/StJ5Lpi1nIudzaDBvOZe45+9+7I6SoLosrubUoggdERo4h9h6LnE+"
    "52fqMf+9eMw/PKAJgPuvlgBYY4Af6bJ3+XcmAHyd4r5kQVKtI9NYVCiEpQyABACp6EgNzCoL/dIoNdnrP/LpdrXenEcX+Hkrt9xn"
    "ZvAQzB1HPZLGfADaX+ShJ4mQAUgBYof9HongikGNJGlDVCcSC0IgDe1zyUIgFEFfBH1RxiWNoS+hgkGATJAINwD/EHSaXv2+mhW/"
    "LeerQ60uaLvOl5v5an1TzIZl622+3i62i9VSfPgn24vl7HYFf1vNs+J6m2PbOSv/sM2u80bba7faB1PHr/0vXcxDwsC/1GCU8uOn"
    "e5sSw4ukNKsifGGfltl4XGcODWOFpocRAsvDuKEbsos8wCiwWGcfuYWvTXDSZ+CpcPG0BKcaTapooi/EGs2ABiRRNEUCYiJQ8RcA"
    "6OC0hCNcVM3nBNzrtjCGeLFQWRcPHg4FXKDgBj1xmWq8qFyxNRSBIVfI4GT2yl5aLtTe4yKmXKkhf/zicmXKFz1yPRe/vWWSk8i3"
    "JlNixuzXkCnoSeu480hrmbScrTYP7pZ/3eXL7eJfhbZd8zG/voNV32S1uibjzeJyWcy0vRt9fujiNGPtR9zku/9BAuSUsK2PjoHB"
    "9j9AEFYrJoiLbSDWYsC+Y5uP0MW2H8VeCxePbweq7SAmK1IDrj/91OEw5IjAChYMxLZqZBvuofbn8zkKcaAbgjWgEAE5PRVsFHPo"
    "lztFD3CxEjAmMKcKkiq9UUMLTTAscc3+jiQD5qJJlxwDRoxy41aS035CeWESpviv5DVSO+GqsH63RRNhb9ueEsNUX4MMdLJc4NNS"
    "bxP2v3/7z/8Cw/7+/n8FkmjfX9WHqtfOF8vF5mrc1nmZl1b9zd5H495juY7Xc2x9XpGIMiVAqS+MmKW4DZc6VUPEcbHbgiGqSlX3"
    "T13ht/lnGXoCUHqNBbsuNnfXrChQCPd/DB03KfF9WErPIR2lKFKkOW6orsZ3mdhzn1+vcvg/qxzgf0+Bz3p1t5zNO3MsdOS1yzgs"
    "U/KWb8BrfqYCbEreMdiym5c2iigSbVPbmCjTVX49F0Ipla+YRAKrFBor88eLoijwfn4L7cwgnauu4YFm4U3qLrwZb9ZTvZhlPNts"
    "HQ6pqhRwgdlBJJYXpfA3wAMsJneWAeYXVmgQdhUYU6i4/UNW1L95RdafemS9g+sern+RV29YXa4GfKYBXwLwJQBfAvClC3ikAU8A"
    "WNZyTCQwHz8m6hGrFse4gsmGrViZCrizjt1f2CY8VyHqonOGZr61nhkQ6eIXc64ROfOmuNkUYDFmVraMYsWww3KOUPlx82mxnV5x"
    "CSX+NAfPCk8QGm0XXBiy0YAJx+L+AM1V3z9q6P8DS3X1/sTqttFZNy3Zh2Z/bElH67vrqY+wPLnaX6JHddRH9cxHj2NOVXet5n/Y"
    "3YnF3Ek8VNjRI7Aj1j2BFpYZuSNFX8uRKvRpA/26fkup9GspFe8ZHc5xih8ZPMlewfNdRUfcxr8fGzy2WcO6Qdkntvpfyw0He7ph"
    "LXpzFq5Fr/cUy2I0+D4id1TvJN/VtJfsGdgvELn0WSJ3VJ9O94lcSr+WH2at/JA+NrSzVp5GHxv6WStfoo9KDbFvSOx80xCaQX2y"
    "a8j+DbxrPfCPphn7BZcDL5w0/hZrYZp827NP0tAfN/RHDf3hS2WddvNb0tAfN/RHDf3hS2W9dkvjpKE/buiPGvrDF8m6mS8ksn1y"
    "175JOdsnA+ybs7P2CWL/lJ7WTyd/25ydWt2Rv9tysTBs52KNT31PcTGPDyXP4mKe4Ei+xVVD+mNZUHHQ9EkOSp8pB76gg46+Iwd9"
    "0RSZ1tv8W/0M1/upSbrfJP2Yj9Ue697pPvl31NT9rAuE9Bmyd/QyofW05UX6FYPjUQuEWTHP7663J1qr/BY13z/9XLdJJsOicfwf"
    "84mv/2Hr37oD9+NDg6/9ocFJyxVkwzjVpomKk/WfYUPksZm7v8/C5JlTc/8Znt1+5N4n5l5Zh2PUTN/g2R+uIgh3sZzw6VOjYIg3"
    "9oCWWTkxPFSOaCOc1SCMXAgjH0LlQAM8MerPu8mm2G5YVR7gGDXn5BhDSDvFBHEWaAbaQ1z4Q6PwCnwee9lBVENyfLxY6HWD3Dho"
    "6y9fUDqtmFwVjqB5FguX0aCV6VQWuQcXXeVqLpwzBw5VOCMnzsiBE16U1XyslsYturvIi58tYY8FFnsxD9QUllqCzbmT4NkUvMbL"
    "UFJqxuDOqnCjEm6k4EYGHAKa/ip0aGH/ihO2GQAnUtMIVJEeyvCsemSwl0eWimolikpPVVLrC1MH6lkr1JELddSMWg1dFah/Ftvf"
    "ZjutEK0Sxb8aq4ATEnTtw+jIYjkrdgz4lDjwI8CKqyfYzfl3d3ha1L7LU1J7TcKLSga5F8cg3eMxSDGOy/29GBcDbidOP9rtJNxu"
    "54g3Jj+zABDkBxnudtzL1VeNmEP8hmLJGuEDQ/X3y+kVsGZ9MjwC8lPVGFqwmEQ76pQXa2QusJQU5MP44wuSA5OlTufX8ltkFTIn"
    "QnCWiSz9c0mMGeJUV2pYheaBoo9S7gNdSPVEQ1e5EhDpDh2izLGMdK57wsXQBYXn+qQx8J5Pnf0TJDPlHHQTvToVa6uySBYVr1Yc"
    "s3jWMPFETmTLE6xOEqY53jnBQxxDXvyrArJrcru89HE783E7ezy3ycTHbeTjNtqPG7Ibs1NA0cnkCcZaZe563e3plbqXl+b9ZNIt"
    "j0Fm+dk+ci79ceTcE46c+/edGpc6To3rQSxfb4qve6pi6T5MQZFqI+17i/00iY1DtcRxWuIgLXGEFrzF8IK3BF7whqefwFsfXvxg"
    "jjRLgkT/UrP57WPtTn7Flb+Ju5B9mTxP8iQwvoZvfuNdUhF41KaiDuqIw8CmEnAQjaaTijruI06CPMjVl7zDEqQkFrr0oxoVplDg"
    "lMV88yrGqIAkba0bOOXkx4AkCVLSqTg1Mr5Drr9J67aSpda6eZ7sZRfq9BekgnQcVLw6uKhwaRqphIYXWFQGAf/PsovpIbV3jErM"
    "/9O+Yq9BtrljGsX8P51KaEA23TEqgzwZxL6R1rhXhli3SwguF4dOKs5oNF0xlAf/MElaZAavZOzgBCZJYlvX6btuyWRM57X+4nV9"
    "IxoxFltEozc2mSxZnkGm8mhEXXk3NO943k3zuNa6QSXTVvMuelxSG9OmZG6voznFZFdj3YpBrDt+IBpk75YRUCWtHTeVtIppb4Jg"
    "GsXpIB1Qe4wCI1Zo5U6D5EcCIQ2fddvQ5DNJlmSJ0+tMRzHvrJkkz7OQxk6NzLsyjhx24SNUl1+aRkyuGYKm2T5oWjNgrsua5qPG"
    "XJeAr+y5ZnBoBDENdBpmWCdNI+/G/D8rAsxgrr3jcfSoudGKozAesH8OWag9xO5GTiUeDEInldCOxtDIYDoV8Dr2zz0fhb5cbo1R"
    "IgzjoNJkEGMVlOe4rNY1cr7VrjxwKd5qLVWmbetNzGpBXpsZ6uYjLaYx89bManUrVRXTgzDDy4qjwJUj3X3sQK+Y29dhXa89TctL"
    "66J93fmFtnjjIx3HrUbaKyd/JsHZ3pdf6mZ7fc0wgEyHl6WRuboIfZlPrVRxQqq1S93kplaqbPXSTiO3fuwoL9CnlUZe/fgY4ZzW"
    "YlarzHHGcwCzSvto9Ngl59K0mWH9mYE/NbaPxmpsiqfPpFVm8OYJbhd+WnejXbxWYjEdZAFejpH2rVutPjHbZ3g5vI761snV2T7P"
    "H5VfQvv5KM6T0LmCDz0TEbWej5oOVovOw4vzNJZnhB0eHOCPueGljh3LjHuEkEcKpdqVcCi4NBrybDN1n7LDmxAi0Q5Wk+eoJTYX"
    "hZso3PKctgPZSxMDV6eh9apLclJyKKpSy1DThR1YJpllFXNINQWE7yohdLWM+8wQWCiraAQGjahslcKzo9S4SqlFOdKGqUrDabiK"
    "/JGli30EW991Alu5a9jiALb1Ct200sw2O/4sroupo5N9rG61sZ9t8Rzu9sFq31zl62L2wcVSbFM7z3zr60e+3fb3PPHtNdsq4tsJ"
    "mxZHvj3izLfXyprOQ99cSGJTaiMt7UR04fJB8IFXMPj41ICbGOXpdR9e1+JoaGJYW2B8EcffkXAn9JdHzkXsR7n43BBr51+yHu3o"
    "OYSFdJFK2FQ78tOCpYKuAkm0Az4ZlRI2tOn2DRkM2Kg8Wo3PiImGx2AjBRsbsJxuZsCGCjYpYZUM/VKGWJchteVN+FF1Lnn79pFc"
    "LEJ3t/lyNpZ7ceUvy3zkP804YSUekFs+klPykZ3yk5HXvHmo9jc+woh2PuJunOjwnWHTb3+GzR6n1qgfJxrylrckI0dHhB30opWL"
    "4aa7qDr9XB4txWng73HxCafmvBd13IteVKXS0JEqqtJSk6ipsjaEsfWDqFCQO/NGrgRmv7oaT7BRy57QNNyjmkIZo1IJUK2ikJns"
    "d8/JQEBCnzq6njoMNYXU0KnONV1jmHGLm+0llg1ndsPIbnjPGpzVNaKOBjhrM2W1okb8PiarSnOJrWZBVpCnxlRUx2gU6CMoPDxa"
    "9LMni372tUQfPVn00dNFF3Vxaj3jquZpoZEsAnzfQqeSV1UnkwR9DAm7BF+kOCDcY7/wBvNH1ziRDzOSovAU9a3ENMud0itW3aEL"
    "aaIhsZxu5kC9JKwkRU6QXVevTCxH4cspdg4rXVR0TbQ6RQ/WmR9r5Mca+bHe+7Hee7AeXLV0yrt59Vt5e1yO6fPlxcr6wQLplfJ4"
    "8mI9BeqgcNYsw1m9DGfNMpzVyzBqlmFUL8OoWYZRjQw1mcqqppO93B/KW8sfni3BORR5b5qiFNiT4OpJ0AoJIxDY0YdX+eY3+ThJ"
    "tVVW+YxJL4aHviJQ9kQpKiMPDsx6UIMIKIxVofjobnL8ldRgUY4FKUryC5DEg3HSIv8JQvaT31wU9iGD+q1EY0zAMB22Tq0KR7td"
    "Sfp7qls90L4opmtalqxqBys+W/Uq85J9S1i1L2Hoh/R5hIqcQnVCMBpKhqJF+4kWGSWSMOIX7WTVvzFSfmXkeSpyhdvK6mKtmtty"
    "T04ZXVQDs0OpGjxCICz/ZqgPruJdhmNJgi+j/Jf9dqiINcxNKHxwIQSyBfFiUoFJL3DhwRmzmFaiKRZYrciZDLV2qtp5XmouRDYe"
    "rC54m6vHWbCca9R+8pP7yU3vKRXQDllK1NzZz1DzhuLpTNZOSydSmfJpldNdgwOrl3ZweEq1tMlhMnFzeEqFtMkhz90c3lc45JzD"
    "eyeH3OKgp2z9swMrY9MT/vu2m0/5bQd/A2297g5JmX5EWreALi+rQJENNJkYQDK/kcpLS3a+kvH1GpkiTVhr5P5q8P6PavDvohq8"
    "/638hvj/A1BLAwQUAAAACAB0v4xd0iJH0toAAAD1AgAABQAAAGJjbi5otY7BasMwEETP3a9YyKUtprRx3RYc+ititVIlEVkKspQc"
    "Qv+9dhKwDaW9JLCH2dmdx6x2iUxHGANrWLnAviiNmz4rF/KT/QTocyqckaOPSUiTCI5wV4brh8go20mbmU4zTS18twAcQz/HoBHS"
    "E2/FyTric3WZddPgGBjiqDRHpYXkl/tz/gJ9REWZKjybPgaDh8Vmq9NrvR5/XUdGP7Swj05NyFqQ31n6HTyFY8myfFU41mFLIWg/"
    "oBbl6muUWxBf/26FnTg4le3CsdoZm/9FN7dDv90O/X5N9A9QSwMEFAAAAAgA276MXf0R66t4AgAAUgoAAAcAAABjb2xvci5o7VZt"
    "j5pAEP7Or5iciQG0d6CntXfWxl5Na2q9xvP7hpcFySEYwCpp+987u4gsd56U5D7eJsaZ4ZmZZ57ZBBqeE9jUgbv72f2CfJMa6HgB"
    "PfpSwwssf2tTGMaJ7QXJ5WpUikVe4JZiFzSwPSMIaBxfri5YAYc1IGQ2XS5nEzKZf5mO54RIcWIkngVWGMQJbLE0cYw46XZIAsvF"
    "eP7wc7yYzJfkx/jhO3wEba9pDj+3UoP6Ma2dn2VrGstHio6UV/ACn41cLmGFfhjJLDZAL2pDbrqFaRamocDvl0cFPBFNtlEAJvwB"
    "F4ZDGKARMUPvo2Uwq3OdzyYkGDlukGfyBLNI4MP8PT+O4W9WBlkb8aNcm/IzNc/RPQV+meSv0LMhcs1ev0d8Khe71PvI0C70VYUN"
    "qMIKVLNyCjXC9cs2jEYoYZNdhIGCrLKI3lVuM5R7RHUzlFWgPmDkCDQzIArQLRAdRLxXRD3ytk879g5IsSnW6nEg1QRqOg/pAg/9"
    "BI9DySdjaTyUMaqW3nwF6T9Pv77pXlN3n27OCW9V323ZarWU/9K5jKzQWgBX6i1gz2perllf9/IAr3Dna2j//HK/CV9beCvcpMT0"
    "Q+uRmFvHodFBfz8MXDD3bRDdtOTuSt6qDN21Oc/KI+YcS7CF8zekmnFqCxFvbbiU3QOWzfP2KIO5AxXp3gpRn6nD47K5hxboCoxg"
    "B5/w9y7Hww1aCprXWebp9gQFZD24g5Wy5FWW4oQRyLxjyjBp9igHD0Eo0WwiZgjF0xYj3oYUV3lUa03X1iaV+ZjYi9Xb4T9uItdi"
    "7+NScZvZXuFKBVY8dCD/2nO3RmTf5J+LoF5J/wBQSwMEFAAAAAgABQCNXd47BnjkAQAAngUAAAoAAABjcnVuY2guY3BwnVTBbpww"
    "ED0vX+EmUgUu2qrJpdqke+k39FRVFmubxQrYyAyBtMq/d2wwy0KE0l6QxzPvzRvPDLdK87IVktxw22pe7Iub6DbcPTYglIZ9cZzd"
    "ZeXZWAVFNbscwZ+51UxIbqra8UQnY0oyuFir64w/sVI+yzLmRjdAWuT+yoASkUGWevP+joE3WaN+y9mdxzGlhexT8myUoJRYCZcI"
    "b3pUQv5EO1QiDgenB2QPrZWIzQ1Bwx8eop3KSfxhChPsjPB5bDyomon5GNBJEu0wxw4ztlaTPCsbiYyv0SyvCBVjrY6W1N/Hwzey"
    "DjrJs9LLjElQGaAbaf2DunKH9yCdElBgKuzg4VBlffzlRzpVv6/Y4D8e5w/r8q2ICqnOBWwwjQHvoDqVhj81rF+SxYOYT+Q+cTR3"
    "W+CXFXjMv422pmO1Au6eZJJByaL9pxeQDaulZaJHy8XFs0pzY6sM3uQHA1nJ8oxL3znMcslIJ+2IpNg89GrZhfH/ucD+GqMC0cL9"
    "xuRerVaYlXRYjwU6vehKr/o1jtaaVWoxcbrS19P3DtCIAdsi5PXqv+BX7Z//B5R0cwOLwTMleQWb26/+c+9VkpBF3Y6mSwjtXItU"
    "2KjRUaCjCI5hQEePV0jxi94YNSc+ZJis9UP9BVBLAwQUAAAACAAFAI1d/Bn0L4oAAAD6AAAACAAAAGNydW5jaC5olY3BDsIgEETv"
    "fMUmvVhCPOjFpMZfIRS2QqRLA0s1fr0NF+vR27zJm0y3ZHOfDSSyKEQXyMbqEK6FXSA++psQY0oRbK5kva60GPvQEVeMB5uoMNTN"
    "u2iW4Awb1fB80txQl/DGXdd2OpDDl4I1BSclZOSv0bCt+uHnONCU/j+U8NyDV7BlCdPM/fABUEsDBBQAAAAIAHS/jF0GzEgIt2kA"
    "AKdJAgATAAAAY3J1bmNoL2Nybl9kZWNvbXAuaO19a1sbR7Lwd35FO/scIoHAkriYIOA8tsFZzmvjHBt2vcfL0TOSBphYt8yMDCRx"
    "fvtbVX2Zvo5GgB3vHhMHpJnu6urq6urq6uqqx4/Zi2QY77J+Ou4O4v5kNF2/YmvsRZTl7Pmbk7WDw3enfZbHN/ksjVmeRuOsPxnE"
    "KbuKI/xzAbXZMOmlUXq79Pgxez6Z3qbJ5VXOav06azdbzTX4tc3eJP2rKB2wH+PhII3hS4P9V7rOng6HjIpnLI2zOP0YD9YRzNs4"
    "1kCdTPKkH7NoPICm+vE4g885y69iFsOjyQV8TDJCBStj/VN8kCXjS8BOx7Q/GedRMs7YSjQcrvCq+HQQs3Hcj7MMusHyCZuNp1H/"
    "A1sHElDFDB+m0TUDcoxZL8kzQvM4Z4MJvDx5fcoG8ZSwGXOQ6ZghNaFXWQLPBIkkftAjIDphCf8iiSo21WBZDj1di4aTMRBhdVXW"
    "ZddXQDcsj71IJ8NhPGC9W2puBiTBzlxP2Cjqp5NsF1th7PgCR/Gwe3zy/OXZ4VGXvvwVYXCUL5JxPGgQCEEmxGjcH84GYiQKGH89"
    "enp49Kb74vjlUff1yct/eKEko+kwHsVA5Ry7bUEjmo2mkxR6mO8iZKRRMoTes+skv2KX/X6D9WKWIbdleZr0cxYNkwjpg8AGSRb1"
    "oN+7bO1iPFnjJdZkiaW/JBdjQMfX56W/cDy97wgvjieOHBAcZkFtMh4SM/RSan3MsskoZj1oqk9zI42HUQ5jkN9O46y+Dq0LEN9J"
    "GN8tmc2+PH7W/dvRm7fHr09Yq7lpvhQvum9P3xyf/Mi+a7bWm5sIIbnAPnUPj56d/WhWeXZ2/PJQvoiHWex7/ebo5dHTt0dQYDxI"
    "LqCvKyweJDm7mKTsVdRny+xlMp7dsJXHSIdRPOpPb4ETb4r+7PWR0OPLg6UZDcQ4GsUZTBAcokGHEflGMKEm/S4wIg5QN0t+jQWQ"
    "C8khtW736U8/Afd06xpsXvEx/7N+daC6oCAWAMUj/Cz7a8EhAIJgfz8+2WiXgeuOBCQijPiD5IF5jCTiFEFaMi4b5Wx++tPxUkEE"
    "GO3B0m9LMFWQE7Dp2ThLLqHHDIUeo59ZMs53OnohpwhjThkFKLuCSaMAtbZ9kIoyBMkqpEDBK1bgtNE2S9Ejpv/4Svlh+ZAqShBS"
    "ApAcou6PJ2fPu90l/t4BDyLwkv8SLWxvdqyyRhG9JVGUs0kAfrdLBYseuPB9JU34fFbBR1p3ODsomR1l2Qz4BITYkBEDcrnYg08f"
    "MnYVfaSlbBiL9faw++r4pPv05cvXz+H38Y8nr45OTlECXo5RqK5jMyD9obAYqGCdfYa8Pbmo8YJ1tsLaZx2JZxoTMqwPf3qw0u2K"
    "52cZyrOJRBUWI2B5gNNgICwuUliVQT5MoF+8A+uiGgjyKS0HZy9f8nVANnAxG/epx1Gex6NpnunQYeEjOLh0KSrQzOzd5nG2zt7E"
    "oHaMOVxcWSezHMtyHGTjK9On/XwWDYWImAEMXEHiHJtCXCJ6zQGLFV9iMOAINMTaKitfAvo5LIb5VTTGnse/IAABLoVvcYZ1EaJN"
    "gvEkF2RAdYXahKfNAFWQpBm9yqZxP7lICoywejS8jm5RNSrIsG71Fyb9bDjQetyshtF4Ml77NU4nFYaLs4APS8k2XEsYTT6ibEXo"
    "FxHMugqgsytYVz4QiW+miB7W4DyRjNemQxCv63z0E0kGlCkXWrl+NMYe9mKBJ4ocRjWJaXnZAs8ZKAjp8BaXMdB4prbCgurc+Hvg"
    "wtkU1RSFBQcOtdbZa4CXXieyf9MJTDDkFc4dE1BZkzFwi+hFgfZ6iFh5OgNYsCLD52mcjhJYZPAVQIRScdHX77nqB8hm2C+oEe78"
    "fcgmBiLVyCb4KB5PZpdXUggQb4iprCDr3RyT3OtHWZw1HmqexogZ9v06AhV/1ket/WI2BFVNdgRGHXBd1xejj5NksMJYbQWFc1ew"
    "ZBdZsl7j76YNarjLBZD8As81pEE1nUyGcugaAuoUhGbaHUR5VFfylRSLQroqQUZzSOufLk1xAEjuEd825XBJ/oJniqWS8UdYEwbr"
    "5npL2IsuEgJ2B8P4Uh0Yii5HqCsxz2p12A1CBRwj4MU0TQax3OCoVQ74UnREW+LkfNcXiWh8C7hPQYpPoxT0J+gXLI2g6hcLhwAk"
    "ESjAUDncJCp+gV5Hs2HutnTqe0kghRZYqzdI9OJfoQXixy4XQvgxzvsEDUlWQh2Hndj0Df/WYNY4sOmrt8RDgVEAFXsGux3ciOM2"
    "EPSNiwk+/21JqhxDVGON9zA6u2zU5VWJRWti1TeK1evsN/ZpaUnX58xqHfsdn4uEn78A3y763+WTHOpOo2EMoj5QBGdQ5n83jD+C"
    "0uZ/3JVqeDygyu/7oAG9im5eUp1zp1J/MpykXdDRaBopnECEpkmcBYpn8TDu5/BhXvFoOL2KqkPnxUuhf3KYQdheyvhBL1LOEnpJ"
    "L1fQTxlriALXySC/8r+6itFo43/nHVrx7gLWnsArEotdWBu7JAL9hWDrmSK/Nstft+RrmiKTdASaJ7ZOnwJjwFmvZASKAuX0L8r9"
    "GdQvozDp892b0re3C43OPPqCoNaXxRevz948f85EDTLJ9ScpTPXpBHZYoK4JqV+ooGSco+IkqgVSJHaLtkEYwadZ2u/XNIQuRnnd"
    "iwVI6kFE6uCQ/fjTmUTnMvkYgzIDizFqX0mE6kZ2nfz6K9rgDt+dbmm95Zu0oi1C6BJWDw12d3CTi/eV0NJ1Bq18wm2Rj2Fax0NW"
    "ixPSjTZRV9ipO0RBHDTCYE0aNapdCY3xbNRDVeSCKyqorQqLKGkmtR1subXtb7pgE+w81Qg2+jdUb6Jc7I2Q5Cm3jqLBs38V9z8Q"
    "RxRmS1RZcXYDUzz/XlMEuIEVVVc03uVXWO12MgPlcUx6BGiggwk+HM36V4/MXXyxgK4bcxIQiWHLpWuwvRh6wRU+jhjugYTmQciQ"
    "4kik+Ci6RtBrfDMvVIJD6EBD0k0tvQ0TFyj3Qi3s+ijBGvIRCSZs9fgeCcu3mZMRUUvas9etnurrwkN2FsfdWJ0q91evBUVP9YXL"
    "0+tRMh3Bbo7kqxQR/cVoUMjmh6aAtjpU6r94IqsN4puGhSFUflksJYoep/J85rE4wKDt4k3OrmB+iB6bWyLCkRfuisLmpkC868Ww"
    "q6XNwKGyhIrZKUYKNgFoJMXJyJU7mpNSN3ostR4mtB41R1+PYXeNU5L0c4OUDXo+ivh2wMCHSAH4FGc1eFoC4Ec4MMANnHqqlcMJ"
    "7uqLJibYKoovVZTVZmPAOqM2o142Gc7yGMQ8jnv9kS5QCkuG2J1m7r74ajIc7LK/zi4uRtHYsh5z8qhtdgmNWI0UUiz5GP+g/liX"
    "Xfr7JM1y2lzr2y48TppO08nNOms3m2hHQgskcin2XQEWB2Fsp/VDmwkFVAImvuT8TniRyY71oC947gcdk9DU8ZlUyYsDM2JnQwyL"
    "+moaERVg8PLEHNkYN2B0yhXhCde6tQxxq8aFaQqUlh7cXwqkvNtMfd/s4XwPx1eYr+5SGdlGIZtCtFLBwEz6CRk36Owr8qFkd58M"
    "a4t21ZRG2HjN1/vpc/6hwbReQ7eNfgsyWD33Tc21QhzZJk5DWhN3QZk8GQvjOOcU4M5+BGs9GXSu0yQnOvbwJMmyAEvEocnnaiRj"
    "bja6RbrStJ/4BJoCMT3MsP5Tfehg5kZpGhGhW4jFtg9PUSFbZ89nvRj6lZGJGDUWHcC2Kthg7UMpNf1lW7KsRG+Q8bUI5D3XowDV"
    "11PEQjOYxUAtD4LrIGJBjs2Q+/DMbxD3ZpeXOIcBxv8jKyy3qZwdn5xutLuvnr6TzaaT6+40yftXeru4XtJDZbDiaysKYKiAmIBO"
    "KI84xAwYIy+zV2Lyo3QZ5sl0SHhvyua0BQ/aMZhErILXaJVE2xjnqGGUXkJ/H18kKAqp5F0mDIkPa56CAhBHo4Yzl5xFgBwAUMEs"
    "TjWgJY1Bi9lnTJBilxSeiKJMMRGzvJA/NkuoN+6oNcx9m0bnkinczeJL3K3EA24EpFelM5nYIGLfqYrfOcoWOnZI82GXT9KiHa4S"
    "1/F4FbhkOLkuaokSwhkDSX0tHR9oqgqXCMEg1lgKJEnqol8ILLHxoGRstJ4vMErGUvE27avxyNK+NVJ/1rjytXWNvVDHToVmomtt"
    "vDhQTukL9mJlcoGpbQanIB8WTj11WshX7kToGpmQu2LK2SDNqcdPz8isK8zPHix1CM5wI0HKxlZTrdE4MEG+Q8kJHPq9lw2Jo70z"
    "ANaHpywzGLlwR1LicJqgG5I8V1tjz1C9Q8YFZZLvdFeZq0uq4rQpEOWPx4PkYzLAIxV9lmY6KakH5u5JSHOFkeECBbI7R/sSrCeC"
    "Q/LJpTiRGeNKUvgxgTo5Ty2i9uhQS03VAakayIMTsbzRwU5hggjUEeeaFzDz1AEnP/bUzsy1LU+xLePq0F23ZUopeuvVBO1FRTPj"
    "FNsmzYThDi2r9WCtGk/E4PhNK6YE5VbHhTTX58S3mUd4S3OCkO1j3E8P9TfrNDXG8bUqep3AjOzFSgeLYD4hH3eLwS2KSOOQfM+R"
    "rwvFAh075Nw3i6iNxMF+GIq+xe/JmcQblxsgaREoHYQGE4OgrSSWQPGvZZX4SrzWSIRlrP7iWH3Cvlh+R+ig9HJyvcZXYLX9Et3p"
    "pxGZytb97krxaIoubHuGP8/JgWX95jO9i0gFzN9aiZph1w6UMdoDQY91Vmhfvo9fO3MBcLpaT5fZBCWRDowezAUHFadxGoFasM9C"
    "oNOrrC6ASAIgvAtWo6Ye7bNlrYgwjZMvXW3UBUW8gRDWxUdxIkDf6vVOUYlLOo6+fLwI8g5hXZQfPyafoadv3x69Oa3VTtj+Pts8"
    "q7Pff2c1qMH2WK11xvbgzwlbYTtn9XpdyAmhtGCZPWhr5wze1zbPYNk5MYvgLsNEJYGxaHbgzx47gT+rqxqhfjNphjR5n5yjAxP6"
    "ZPS7/SjL9wyPugNC9OCAtQHxjlFdYrdzpj3/tLQYhSVBDT83YGxiDZei2TXthmon/k6Rhaa1q5oWXWyed6wy7aJMTZbBgcBBYL/L"
    "ei2n3kagXmub6tVkPQ2WeNY+18knjsx3vcDamy4ws4E2PTPgbxjwP9nkNt0keZWTc3VG9JdpGl2OItI0atNZdlU3H7XqjqAibVUX"
    "UtZk2ds4gHYmF1mn7L1+8GYXaGOB8Wykn2TF8J0KikPxi2F0melYcO8H2GY3AluTodLbpOoi/V6iC+6IxpUq0BaKdWyNvGDESprF"
    "uJ/lFstoHF0avuGonWU5ILcuewUygOuTLwDXYnu1z1r+E1DeM71P1OnfCNLb5PJv0XAWQ/Xa93/9ntgAueD7m+8lKD8l+WlnctmZ"
    "U8TjbDCnaD/to/9roPCmKOy4N4SgUsFymLKocTYbxpKf0gaKtQ58x+WhUuJYd16p4gC2BDFi3bl0k3c1OnPKOUfy8wq2rKZpPhur"
    "g+nQYdEmVFwa1rO54E2PjrngTY+ObC5zeNxePBJIL0qyqhAj0g0GHr8/J2M/OerArNfth5OLCxA22a5RXLLT+ZyxKGq0znUpJ/yO"
    "9WW9ECOvkjFtvPbZNrkZm7J7Mq0HtFfuPs24l33gXgYIQDRzSpfqDE/z5WY848c5uGyvL5n3P+z7KkvaZYEsH9AFjQPzWTLx3B8o"
    "bhhwmx6WEDcG9LpRemnCgy3RAXU5jgfC9Er+lShqcb/UEJ5nyu/Muizy5ghvgjw/ZV2cb3TTpbgM8urtc7wwojWX4CHOmFAQtOdP"
    "sqRf6/4dzefPgD8S0I99Bd7AKFqFdFz+/ub49Kj77OmbN8dHb5gBrgZLvFH2BWy6i6I2YCruXlUxGgjDU5dYHDqILl1H6Rj2OzVx"
    "UWh3s9V+UsdREC/Yc3yyi8w8SIT9HKgvt3v8chVewMrtpgiXw6O/Hb1UbMY5BH+fnCqc9YesebPVbBbswqvxAi+Pnp50n6L3PnxQ"
    "tb3vjOqq6MnrV8cnr56+c7jxu+tkPICpsX71HfacrjEh9x1nh2T6j9OfUICjSttg9OgZbF4/4Dfc/r6e5dNZTs/f0rWfp7V6cXlI"
    "uzA46NLNp/Ur7+ay2EfR1RfWx+OFHbyrwGgzUFbm6Tsqc/PixVnHvPLQ2uaFWtsEyQRkFwAwHIoLB60n8rzDC0cvoMERsIqyhDfr"
    "631ba7V3OoESvGfAgmYBxFrv1dpG+8n2TrAMIYRFLDCItN6p2lq7tflkc2dje/MJqIuterA4QSwKa3pt/HwYg3aOmh59MFcDCWWc"
    "P0vyjLAS5FHGBWQSZBB2eiA1SnSWzNMIa/ymFElYQhi35ezuFr1owIvoxnnx9B28eMtXon3yoAfEJG6qaU+DKCd3Dkqa3Qm0ulPS"
    "aIU2W9tljfKB97TKR/vuzW60D748iWd+Gjfths58ZOWnBdU6OAsQ1tuSS8pFm/IR09uUSz69KW1rhRdhbkmMotWsxMSnCV3EEZV5"
    "n9yVy+K7Z6/fFbOUWym7VHuY5PkQfY4HSTRWsCSGHX+lXnLpqYEsYa39z45/7B6dHB7D8vXTy6enL16/eQU7SnUHbwF0OPAFsBH4"
    "a/fxCuNsknUHYunrTuXa1zH9+6lAt8dXQuvdhJZEUYTfhZV2wqsoXWHTwpKu9HF0X8C6Eezz03y9P52aMPlzE8zRzVQ6X4gnL+hG"
    "eHEhEihtI3cRJcO7ganCbQJ9/xr/ML2RXHviueEszJQ3dVajeyz1JugiM1Kj9AJvgeuePnt5dOjTLQUM1LIBDEGpsdqjR/wJt3yK"
    "yat15S/4FnRzvoHo4qeXxyd4ebnBmnVW97Who6HYsCASiJJ+bNLoxShvsI8RzAN4BluIzB7dUJ319fWKI3gVD6fonuIfwuKZKKfb"
    "eMrW8BQ3idPMNYdegJoPaiTNPmlJfaQM66fL7EZyBXy+RWu9tDc+qt2gNfq2Xu8oY2EAIOxVKwC8ZXvsZj6wvYrYcXAVkKvc2z2z"
    "s4WxTFKe6aQ3rdSnKxwwjkbtFIWQOxaiLTydq+nmdDpyOqgh9586VnBf2w2mPp/Nw0N2+GwZiiT5HdGqUd1KyB1o/hQFLl0yhwiM"
    "hKI69iADBX6B9WPKVtm4Yx1isA48B+b9pcNWV6fm6c7nIWqFPsyn72fp0h0GRHAI9Qkd08pYdaohOl07+OO0VrEtbyufe/C9GH5i"
    "pjSWEnXJfuET01zPDEhpnyDW1MisHw2jlPRIn4kebfyaDire8nE2qGfJE6grugBLo3o11QTWXBia8CP2CYBs8LfVAPvH1gtZFIVy"
    "43LgJnfqsNSbaTUI87GzSurIfZq/d9bGeu905aBkvMWWrdpQiW6P4lEW04A01TH16Uq9+pBTt6HzcrRXpoAJfllwbB3yBTBjKwsM"
    "rejkdLGBdFDBEdMGzFAED49eoJaIoXdOu8cn3dN//HRUe1dn//TvMPXRfIe7y38uBQeSvyul/7uSYXxHo1gRiJy374p5K7wZ4NUy"
    "PloYrqDnu0oj+04NbBCwGtd32rDOLR3EQgyqnILhwURVr15eBBX1OUWMs+85ZSmwT1V4VQpDt6uCm18UfbSqQqtQlkLrzINXpdDF"
    "cBLNw30wmfWGcYUOMllS7j6DxZcKT+dddpXn093Hj/Fwc5ysT9LLx1MAk/C7Otnj/uzntXazubnW3F6fDi6WKiz1vSTH2CNdGT/k"
    "t9Aqr12zPST5lJG2yf6bRZmEIkNZrPtl2PHp34/fHnVfvf4bbmpr/133CDALn73/PnBRsmyHqPegN+FtlA0TpffsFq6IGJ3scsI9"
    "Tp9NJhk/tUbjyjCbgG4GI8Ck697qKjsVSGW4C/uAbg9/i2CMPk4m6YBHDfyvSTbL8yRb0i/AkdNJbfk2zrp5XZ51Wi/HE3zXPjeX"
    "ZbbXH0ZZBko7o9qMvnYBgxzZl53t7q7UO4EaCFKvIDbynsKavTzr0iPPYv9ROl7IW+YK8t7pQa0Jivu+CgXFu1oXOsEnu1WfoT7r"
    "Cp/dkqZ1vXIxoAEFRgLWFBhnnT1+2/3p9WHttI6huRDgAD5XsofAclNizlpR7v4iVMjcqDCAKPoZF4abAoSIDLJAiBkBzIw0I0ih"
    "mYZUCxTFRIDn70UTTIs/ohUokzDafh6rwmawVtdHB1Vayy0Pxq9mEwv1snrh1Yguko/03ZPY/GM3lblDPPPvNpbUBmsBzM1tx5/f"
    "DbnDuUtnhM4itZXZyOgPYYYP8Q0eLnb0qBI7fINr+FLSY7PHwThyq0rXJo0MmjFJ8ssckghqpzFN+GmKMQgkyX8B6KGG6xpRrarC"
    "5x7NEu/XWugpKv3x5pZuY+k/qLgoX7pnhN52zKGdVh9A/WhhGOdxYfjQR85nCvHuPTWnTzXxp5oB4q5oafvVSsgZB7+c4+aNUCdc"
    "u0vBHObCaOswVDXtmW7oR6SWlxn93efDzcubXspl+3EaeB/FvWjuEJZ4+zTMzOYwVVmmovxqrs0eCxnurkRe0nxZ/ySO0uHt8fgC"
    "JQ8uIq31Zry68eSicFPTix/Gl6eTNxGeVjbXm60nm1sb7R/aW+2Ljq80FDydQBUovfVkvf3D1pMnP2y1CtDxDbptyZG+xGgjoyj7"
    "kL3fkNoUV+n+AWrbMfsw5hepMhXQcJpOerD23aJv6xS1oR7eA7pokHMsKAi7BQihZF9fX69neTyNxpOP04iOPPqT0WMoH2ekXasK"
    "/4VXRwYUEQADJ0O7eHuVQiJmFA8QeIeuzybDfC2B3SH5uTwqOxSRQpuNgNij2ah2yqIGfO2Frd+1iO3Be/afLGK7rBc0dlZrB3/1"
    "w43J4vIvVOrVYZNfX7TZ6KZ69w7u0T2rnXndE8Xl37t2D7Tn0RQaJQ0U2xxOrvHPVXJ5VdJVrrDuYWnsMN4K3MUDS3p8wGvDc/wL"
    "L+jxophlv8yiNJaohXHhba7wv6ELDqRcktZ8HafdyUW3LZWLmzDkGxKqNfjDang/u3XGNxfNM7cvcov33V/RwTTNYAs6RI/n70w8"
    "EvKEvMkREYWC/9oKPF1b65jXUH6n20J4EUTEOva92gm+2Qy+aYcb6vgoDnpMy0cD/RogBcXTIyih95PwDYV9bjymkFcf100KCZrw"
    "iHpYRVHJQyN5QVG5s/Gf6yu8EVb7CJwIYxW6eAOvD/aN/sHPcHXVc4Gj6PswxGF0gw2WiknaHU4u2wmhHUS6DOXWF0W5HyfDyhjr"
    "/fuoa2ioO9WGeHYkPePqNHmwP+J21RD2FiV4u8jSr0+2ljDLk+H8o30qNfdgX1cQMTRwd9L7OUa7+TKDTx5CCMPtMrzVbbdYeDHx"
    "VjSJ3tyki74uaxHf6i2uUPG7n01m19EUuzmML/IGbhop74TvuJBA1rCcPt74HXVYPfQeDiJlr9inOiGuo/aT8cc4zfH+k9yqP8Nr"
    "gjJ+AF7/9LPhjruXVQopgDCVWF31voqGF9LgQH8s2cav8PGy2uU9Vc2+xEfX4ICI0/fJeYNN3xNMXCPwltK5OzKmhV447iKE1nZN"
    "fLvRnCXsDra2D3AlkheN4CNK+vAxlaQkNLChrXWaNwaH1t4kcAr0MmveNJsvXjThh79hoinxir8scAAA9Y4T1xEvfM1gqwXqSXeU"
    "TJUQp7tCapz5pSAxZp+YdWbM53CVncNHuowSEArS8VAEvR6K0rpw4Cw46k6dAKbecK39CJpI8tvCd0WLMMZqK1yKoIE4TlUwYop4"
    "4YmVYey8uJoyxqvVWazakcQDVZaMI/K5sJldYpiMKyiiYIq+itvWOjoYrZdftKsXVsY5NwvMi4jB+wb3uHBQsofnhmE+ZKBJ8sOE"
    "YicrfLL2RIk9kLCFfZUX3rUG6XSFmZkTcu7DZOdBEPa0FUOadEOlT02gXBulU06n5LJZEvZ4cQrKUBxAYNlEIFjc7pewOFfrlips"
    "yWqiKkZ41Vak7rRG5t+G/oysrk3zmeJf67kIHh3BBB7UyJZuC/tPfjxEcAH6ou6+f2HU4Me8a1+Osr6i/Qmo8gjxNRFPwY/pH3KU"
    "PaYvvABR8+52joU9YZh8iOlK2jrmeMLQF4DYOns2A5F7048ppgmPN/UzGiEQXxQS2az/gV1P0ixe9+zUMLSF0T9xFb1Yvsz+F6ug"
    "YfND7G04v1lVlSO1f88I0ie5HHs5ryQ4AmwSl41Cho7LPb3NasU4Y2Wqu875wQYheERTXbSEL86OQY2g8ZQM2e46ozfb4GSxdPai"
    "E4X3vBtyAMEbXjsHu7t0NBqIFjFtqB5rH0mjWims8VW7fMpXWxhYbUXXNcJTvgSzgs5WMVsX1DFCtfCAtMO1NYc2vnMQQGV1FZNB"
    "QJOgQQZINpK6qdGWG8ZB3RIIihxPbI95fCuYnL9eNDgHtUBUlyFTxSNtrmr+R1o5OXpWuSB8HszLA52tSlVNb4YX9zRiFPfMebqj"
    "4oqcR3YblqrNw/g4cqqsjpp5nnpKywyQ5LQY6PfnBbtqBNKPCHAvI+RJRyMFbF4c3AQBQ+AVQauDD6B/kU6KKCM2RB+0ZgmyEpgX"
    "vTCwAGqY7GIRzMT0hf1fCYoCaGUMLaChFa4WWIkARNCQZEtn60SI5LBEyZSg6mAIwXesSDZTcZpvPxeyrWk/L9Y8450pGL2rdZmd"
    "VwRrUMfH2pYpQCrPWmhutHxrobkQLiSpJZooMjQsA3YPPphEw0f7TkFnbLG4LFRMS3upms8B6CEuwEhmAF5UzZtjaS7IDk42Wgfa"
    "4DuoOVXLR4kjqECD+iSptcpadVeBKVVjXAb0k8s+PNeXFQ2ZNf8ssuCrCSLrlYdymstZuGPvkrQplgqvdVGXQI+wC3gzDK2bxDfT"
    "evH9gKha9NGKkaWx6MG+f2x/q6KBFgPX4B5Ad1E/g2NljRLSpGOrYGiUXkzrQkE8nUw5wecQeaSHIbRJVxIiDF8bp0ElM7i2XCwe"
    "5eGoTIssXQKU67yIwa/05dI7JYYmQMGM9/Y9jM/9dnxCNGi1xeRycnKM7KkhBKjimbHH+lvo+nzsC4Brhvm32DRwg4hy2cHadX5Z"
    "psSpI5+QfQ31d60BooUbJ84xMmsQymPFGYHsRABvmqd7jFycvcJmBQuurUFztAcx2EifNoJOxrUktY8CClTuzefqw+oq9cF73OXl"
    "aVBfM7XAZnmU5pXZuEbFiakMZr4XN5ucopZUrS29qrGPRbc0LOWyLN4Mx2HDoqsGK82bC6pZvVVxEEngHu2rFurB4aBtbadE/Nre"
    "RgJiw+quJMd+cS9t/qDy0M/uUPJCQoq16hUABi7pmdzKF7cpP9ucIsc6a6KFwlRwd+l6rTbszo4dI2yGojCaaiEPtukzGHnXy1hE"
    "qJ639FQ05WiOKfGoP5ryHQTHadowPCpFg+RIsagO6eHjTrgMnzwCCaecLb2Uecdv2pEzviY4HvEX02BxFfPT/fQ7dY17EXYxJBEe"
    "JcllNcqvdneVu5TQjTR2mrOohsSMkEtigoj2vIWtcXJkEa3BMNkkVD79VjgKYhTqQQ6WAsp4RuNWYr20W/RNqRVRiNr3KI0juQMr"
    "aOmManEYP89GR6ehu7tU1rSY6kLHLCXUXN2YHCxb7HVleaXDm1hP0+RjlMe7haFNNwD4E+aFE/sVZ6naCah3698J+1X8t37TQpwV"
    "ll4TWgCQOlqEd/Nv+hTn8DSy+tGrdhDcxY/6abB4YPm7Oxe3xaSzHfkVhLqpHfAZps1Fqr+qO48baoYDV6Ja9ykICOvRvm+KmPPP"
    "tYnjPR1+Hk5TyFL1SEc17povNI/L/P/uerAesho5vtG2kwEQEW3n9bUDt21zh+dgoJ3qq9WzYdSpBRZm2rQX/Gu9sK+vma/Nm0bo"
    "wknpp3YNTq6XbFQtY52+lM3Zv5evglV9FTDwpuZWIJyyaTJyevA7aBUjyQhZNzfgH4/Bq2Va4A9qxbtlEaC+wSqmKZiDHXr3Z7PQ"
    "vS7KgtJvbWNeMUyfLsNxZnj5RWRJwsxGMvk7OoVjONV+Hzg45bmUcn5P0ok1eDxO8udvnsNHqcDJN9Si0T3dqWsYjxtaUbavgeId"
    "nj8eFNy2csQIdEKajNERBh8p0c4j5P4yiwZdrQRdyrSv5nm0KDPAmTYjYRLhPQHPCxGEToWDNN7xSGoqMFwRF8cTHKFKF0TovUV6"
    "gjNtkY4U4fvcjqiwc/fvyGzxntxpTIJ9OXvAzvBgep95VER0Q++o8Ah9DzMqC/bkTqMS7MvZA3aGrvY8TF/s4fqyo8Iv63+FPbmn"
    "c2G72bKdC+HRLt5cQhfCQZQOaI0fk28hZfzbpTWEEptywj2ejeHll3dgNJcfLfSVysPH16XCzbEY4RJXx6LQnt2CBZgZ/CD2JWYZ"
    "cf/HevgxoPDabEeao4w54dwSqeiug4A/wi7ZAxw4L2Rm8pd27UkC/IG3QnSzCPjopjOvn+b2w+9/ag6a/tV21bRGRfvqOnWGRYOt"
    "BdkFiguMYmd7Mhs9hzLo4bip7Wv5LHJzwdAcC7qfmZ1NO2VvL0vf9krfRvoomBYrk9zvVf/UDdtPHccNRJKzNs8zVSvK40YbXp4p"
    "Om2yS/rdo98R/K4OUuww1AOf02sq3PZSaol/vqT2+Ocetco/Rwu0bXHfrS1eeHJmOjArm1k6q8R5DcDwpM6dhTFI44GDw2Ua47bC"
    "etqju4wPgS61KRrhUAPYu+KfKN4NLgL8tWcpqMQIe37oXqB+puGCX7IO8Y7+6LJOLKQ/6tWJk/RHUX2u53apm1JqOf5cWt971vdI"
    "/x7mHF96M2cO+bERBLFwEjSxMBNksfATlKnqRvl5GUejxIPwkJ9oJi9ZtDO5yiKhyV8WJU1OW9gvtaAB3aB7cHF2q1C8NZCzLKnW"
    "+msWvlykcG+RwtGcwqYcexiifmkJPY/UfHQAq/oiNOe1CO/6IuTn9bBn9UUGglfjw3HP8eiOJwStm172os8xOHcYA6T+AsTnZF+A"
    "6j09tMAX4nudzvcj878AQUvpY146tbsNlMKDDWyhpl09DezdAjdZfUCjm0pAYccWAKpuGWG1rBulmEMYDSNzQHLric9x3NhllDnm"
    "u47zakdSuH/3fY75ZiMh//yF4JezuWpQgXeY+GKeO6DZvr4xc3Oe+kXjhelquuh85UBcLXCoUjVoD30xTwJubqpXnpvhFfrG3S4I"
    "uT1L2ar16U75kH5fwe97rQteC8/QGcivqufQ7ep91sKOPH9+/IZtN1tsOBtFXPVPshzTz10n+ZUgi/B7ePPjs+7ppPuPunUB0SNv"
    "EFo4G67nxr7drVrrh60ftjB9MKaz39jZfNLEL5fw5cnmkxZ+7uELzIFV5+Fd/DFmZEffHD1nT5o/UD+r4d9N4z7UuGc3Nn7Y2JHd"
    "2Nze2f5BdmPzSfsHoxtn4X5Y96Yozs+gO0jQplqk/tBZWBzISwWRPMPn9INzmQgilLI11oetCXoi6c8v6fml87xHz3v4nCsM7D/N"
    "AhEViGBPzZrlvn2gInRjqDTMPB0r89eScRpS9HFCF6KU+z1dyu+X/HtPfu8t6mT4GTGh75H8HtUXc2eritii8sk1PJO44h5a+DFk"
    "DnbdGJRt+RGHIXpKQKrfWSgtUcW+sbqQgSNAr827yXGxsGLBVWH16N93sZL9Wvs6+rX20P1agX5VOGz5bB1ageYeoh+P/5R+YJHH"
    "7OPdO0CrYXad/PorBgOQUXGUi8qt+vSr+nQdlD6Ga/gN+53dwv+/wv/XeJdh04OlbtB9fwOKTv/9Lf3+lX5fnwflpEi6pPVESQDf"
    "RBleZT7tFmWpzzFYAU3jbDbMa1DdxB6fslUScW6v+OvFMV/7YpivPTDmK0HMK8yJqkiDqPhYGWWBq8vwasJ+CZQfPyjKK66IuQ9r"
    "pPensqm46uYNLqbovkmtuqqqX2KxTjqk01wyStAnQyqhxeHsLgyo+rKm3XHxiN0WF7sEzCN6NUUI/iAyriIkcUxcYol7YfNpJaw2"
    "/x60Onh4WtFZGVKK3JI2eT4P7p19v7UVIfDltVajlbLOlZuAywWssdR0zW9TC1es1rGNu3Vs42vqmGlN1ITNKPoQd3vDwFVgVw9o"
    "UlRHzKnrP/RYsOXrqySPq7XsbzCEyKLPrQDgHXJJtpycFnfn9jhZaSejvwQyxO3ph55Q4RfLM+ruWcRsuCIv06c71nWXN/5qfkoq"
    "u0Z9scxyXlwCCcBYeW6qAEkWykC2CDrSXdLxhOJxQTELRX5g6wTd2U4nUIucjgO1EhF1OdCYUU9vLFyN+hRqbaNd1hrWkzm6rfbC"
    "FUn8NbgUtKtdhCpx59KGyAh1YFQaVLtIMbgJZVSmyQevu5jVOsqN2P6H706Pxx+jYYL+qmuthmYIxXetx62nbIRR5aLpNI5SdpGk"
    "Wf5Iq91q6F+eKgD4dUN/t2V8MQqedN/9oyFa5WFrY9QpQQwlHzHINVOOqE9Pj2FMNrab32cM6ukg/vFOIm6U1hhY0UE6l2Y2KZ4N"
    "J/0Pb68SirzbPms4r/h9Th5t2axgdLz17DaPs5/ilN5DjR0D1taJ/b61fWYCeBsP6S4Nxnl2cFFv/4YhMDMDI6Omt9KrKMMmfYAw"
    "uK6Bx5aFx4bZjxI8tkJ4bHnw2PLgoQ2cmVIC0IbV7yVItoiXR7zWmxcdb1Hgbqd0C0o/5lV8dbacCk9C4LeC4J8o8Jh/bEJcjTx7"
    "2mJpdM3nN8tEt4U+C5weUQJzmGgU3XRdu2BVXBHaYZc421sYhYCXfu8ZzHNv61vUOtff79X6ltX6VpXWWxJ+uPuIHs83UCNRkMUY"
    "2N7ucH0OZS7SyegOtBHYhclTgt1WVey2HOz8tPPWz5KbLqHXFfG96Q5ZAEoICMWErg5GU/mIuD0UWrro5HChS5Nrfn/sfZFbR77D"
    "PBXaS9chWskLFI3SMdqEIUcke+9UOO8s5BUpDiiL8PC0s/EdB55SAplRnF9NBhmGcZyNKLsLtLMGquIkxRQyU7yykIzZyyPWA2wY"
    "JglM14PbdEWnuUeFOk2b5xgRXH/SOqeQ4nPP/+i6pKJ/hUa1wZKtao/mNsuv3BsdlbcSffH3zT56Is8f1PoUGv3FCzOYlEEJbz2o"
    "WERW16oHMdbIVIqySaEFcDbpeC+ktdGVM8NjcK9qXN9jm2f8UPGWf/ZY12v6HLw9RzSh5oqreNQReUfrmEv9km6oT/5ULvM6w1Nl"
    "REPVNSMqjt6n5X1W+6PmakzA8qG+WiHOdGi/74tmw7VD9gfBf9IOE/U/CMa0d7Cw1VrmX8UhPm7M4yLYQS+JSDdrPymm7Lw2RNVU"
    "AbkswFVpxWzGwJXNxlZDgAE+icXtYz98acJsb2053VD5K8U1Gqcjy0VPlouuLGNf5iHgdEaPrsFo9tGCyKtmGzWjszItgRQm+K5p"
    "fm35BiXcwOY9GoD1jAJR0I6OAtKTWjNmZBTAyOKwYGa5d2+AGYvXF0H0TnhW4Jt4PCDUJY/K71mDmaH1FuUisztGWyq7xnBSpNZI"
    "6vpt0rIsx4XaVLfVqQ1XndKUoqeIrtSIdlyNiLrz3ixZqEJKrlKxOUIVHZJNtjdM/5elYPSKfL1ZgDQbAdJshTVNNS4Vlcntr0CZ"
    "9OuBnKbzVbKix83zqure4rBb55V0OoMRkvn+qXr4BXOx1Lvl14aSikrb58CpVR0njfaqfjfKutewF/DFHjc6Thq20SylCup4wSvG"
    "VeCNSH22dzIPFso29MDXBe/z1yusLZDwvMFQsS5CX0wHdQ4hZTtdeQgIhVfYJnoS3rhHlr0kVwWtmiuuocrTHG7oFIQCGqi+G/7W"
    "JheZUXKZPfGA/cjj4SlyF82cW/FcNQT2+CmrKd3wtLVu5bD7fd8cTA2GNppLnqyT2DHRizpH/WvQ2Xe+scIXY4WPYgv0BF9JVtAl"
    "5Ed9VyMLhHZUWmf8stRJcrh4J8u652+Tb7D97t/ol5Kx6zTJ83hM+jHpjP2raDyOh6UqsK4Ek0qVbYe1YNQmC2WyXBl1Ae98LsAL"
    "wF2UFCL99gPSoDLERXY+W4vufDxErIBYOcTAZodvU82dzjyyPfBOZqtQ16sdS3av+uiVNJqMy/MH9q9m4w9dUKbj7iDO+rrerwyx"
    "nLwwamiAZdPkJh7Cvi8aD2CWXke38AaGeJgnmHB7csH6dMD2Exb7O+ZFfKw9+CuZwdft1IM3KM6chIS33qeUa9F5ynMuOo+H0e1k"
    "JlYCndxG7yllbzK+dCigwFD4aaCRwsYiGxOv32+ed5wzNJkU5znWKciCm8tOWSlOq7JiRFcJrF1aSgFrB1F7Fd2cYifwHMBXyBpW"
    "dWTbKSvK29XKzoXLm58LMoQlOsRhb47EoGaKgPJYxh1zdtk1n/L9qQnnvKw1JNxL4jVs7wcP/i/wEH/zZtMqDqW3XOwKxpKY0RPO"
    "zRpyWrPnVUM/xhcJOixin0A0SFeld89ev1v6C3xEPZOE0U9vQBq96z5/fXh88mP3DOQRfD067J6iTOq+Pf6fI9Za+guFQFq0XlM5"
    "P5WnOzaQNfwGDNIC4x7dTGH1iAfPJ4NYOgyoVOJO6bez6XSCDg9vb0fEH60f2sHCp3hKJ47iWy21hHCvr0GM2b5TfpSXWeq2GSip"
    "UOPNSmYaSh49eIbZqCcfZlOVOpFOXvCJSK8oSmXUjW52O+pNhl06AtOreF7z+t7LQ0a0aC+qnDjmQ18clj+zFyyQydLqoNMJO7SK"
    "v5dlt67KciQ6dzoqpDMUXnFYviGAFpmyyd7lS4Ao41xzQtfLI8/LYugTguIBg/WSdiYDItaccax3fCmQ/O0Z/ZBFilDc8rvok3zw"
    "vnnOI+qXt/wp3HcPx8wlhKeOnyqYs7qcb0MkmouWRS9PeS3uue+loqTnrUHWiqhbNPZdS/ILDo/11jtnKvIpV2thiwAbTZmZSlTs"
    "lPB00/PSYiq3lIev7sJRPpR9UDpVWdHNQKf6ExpNX+fKRu0Pe2lafOjmDdbS3abFHaip908ESk/Ung41eqiobmWRkQK2jqhAIOWK"
    "gy0iRbeHx8Y69qBWHb5mJ69PRZTpW/IYH8Y3XDMANRqmKWVLwqj7TMQnh0LTJB6suwYpVwp0JY6dKoXzCcZnx1ChC9RRXVugeIa6"
    "/ALl+f2YQVypCue/LqXw6fKPVsJYfpTkq8svLakqVWoI1LyN+BGUVUAJ96mdaP7STWt+MAAH9tTdaZ6WgqmCjyXNHCKveOrw8tXh"
    "h6SL1Vhr29eYp3LHFTzakcZsTBwGdSSta0WodfNQg5Ul4WI1KI+ZjVrcqI3f8ADKQ+86s6SwaPADGYmLIUcQa+YIy5wJH4IhV0Fw"
    "7e5q4Z290VZrH8jESs49rW34PDSjG30yY3paGz1zn1RlGyiGA7vVD6UBoA2OMORezS4uRtG4S7H8R1BrqLZj5i4nWL5mWcx8Rbgo"
    "Dr6XOrgE9EdpY/Na86j8JWX5NculwGrChW9oPemaC4qSOF26jae6o6tMHW+ij6xLtwZ8R5vTQy45+cKNGUxIXSg7OyyQ9gEs3pYC"
    "UZ1R+ehuR76sz4oM76FAMEWxoJoB2Itd8XZdprVWOT2WjeaKfMgmo4ZEnrOk6qspn8wiAwk/13AEpmpaVjJmJ+aN01WsFZ5fyBi9"
    "ji8hEc+AmsZTDOplq2m63ZP0kFluFaJVvqb8RMzLymKqazLBsGI6b0NzXytSs2YLX9EJJbwBZ04SPZ9Gb3ZhbkSoutAL0rgfJx9J"
    "P8CJqk34kqlLfwp0ZFYSDpHIoumEQs/zFJ0vIzwNbW9Chcm06Lh4bRLOoIaWdUpwBZCkU7kkbFZv8gWKw/h3yqaE0snkwBQJq8SV"
    "Ku3sFcvg447lHfQsyWGMhWFuo31WeAbptbQ2xWNNDOa+GYrF+pPZOPdOGXU/Fwe1S/La52EVZoFPIZuqYfD869mLF93Do+evD4+6"
    "z45+PD6p3dTDJY5ODsve12j2NDgvNcSUqou/FEQUV2zBkYrhfOs3X05wscftSJpLF9arKIUpByqQupbJn6B2ALNwzAMG0rWMumFz"
    "hWI4O99vtcj/6y+g9/BODGrdvx+fbLRJz1KPxOVXqRdlMDjjHFio1sPZLgwV8LneYN/9R1b7j1l9lz0lTDEdAaZamqWgrvwTXv7z"
    "u3+Ov2tIFBGzBvUAuv4XLQa/aII3cC+Y6mau3HlOZjnIVJgKvdklSJ8UpzLirhgU3mbmE7pSj3Vh2aZ6lxh/GJO4j4EPNXVRbG0R"
    "ci+Now+CSfmiVYxinkZFFDExZKO8wT5GoEfgZcH0MjMGrBoCenAJc4QXHGBEtmyQObaEpTlsWkVezSqpD8b88bAya1Ui4fr6ukE5"
    "naSd4hmtYTV8yHGs62qBAG7grmpCH2rFs0/V82D1p1N6mk5GdAFGZM8YTEZRgkHteutXIgPXulcI3CmHlTntKafVH/CnOPowFm/M"
    "cWknjNNLHNSwLUUNkWcP9zdlyTwBk19EWmT2v8jH/H7Gmb4pwod7e3jR097LQm20mNV+wUro1fS/7Ber4v/uG2kbUoK0dVal1BN/"
    "qeIZdK5IR600XU8kQmlORvKqWe9lDWv/xlVQYg/fsJPOZGft2929c6ZAxSkCZpFpXmXPY9NXlERP5x03RTxPOu2k4DQKWrigQ1Lz"
    "5smLFy+a8HPGHhtI1E2BW8CmnMYWqHogG5+pExiNu0A6WnO1Ipci2Rge8WiKIHCnk2uQtpOLbrtmYKALfrshqovqG9a26ikkdVIZ"
    "ALB948GBTum6Z/aSapslGKVSGIt1yrIV5us2bVxBNPbzGW6ONDMQ2UE0LjCnNhc7CFEdNgEvYlpFnvdVx6TBljX4DR5Bp2PnKEdQ"
    "lZJCj6hJKm+sD2YGn3JcRxzVMJaL41e8qq0IstEATvHMk355k7OPbKiE30UaxzWeNXdOx7XR0tAHbtH7VteBaDxqCy88IdShWJOz"
    "s+RLlGRANHlsyR+f8lMloxbdCQjKxOIZlfP4+ciNMxr8RslUbQrI46hw3CL3k0AqqRqVZb/LUpQO3MsETY/9FXcf2DDFa/IkjObA"
    "D1jrjCc95Y3wB8GjGlEJDaFnHSuFLa/ueSUxCWaTFr2Q5Uz2ssaK03tx75T5Ixl0ENGMBtJKgsvfPc9/guG75NGD35xvexSDbBCt"
    "82EsWsDwW7rLSb2a/CiOinBCqVMjL39VP7zQr9jwlb6mABhiJhDZSiFSGq5Wzj3M46yIj2Hc3fhkjold6895kFOlXZKfQ0wnGSW/"
    "W+zgBU9BsCF+nuq8ts7e/HHcjMOmQBH9BMtMCjk3tJv/ZKOc9oYqMBa8wwmanHuOah+5eev045GEDkeoa48fI+rucYe5EHgdMSwa"
    "cK0Iniaj2ahmvG2wxHN6bpFZ1I9ueH39La8fQkDrjxx+T2Ff9xW3rDI6L+pUqtXCqNw1zyu8xkxnQkm9jheGai3zEfnm+1BTZ4yq"
    "DeeQ2K7kzJKkUrWix8BDTnft6eEWslwuFDjcbbUC89o58i5HlBy0rAoH85xhwgnB53hdlFOM5pJvq2BVq9cXdvcwpotS0YrVzt5k"
    "OC1+AQ+NpS/leMXpXAn7YCzzpZCHgf+Wi1HEvOJoSyZfbb3IV7DGOtLZ2H1qq69H/jjrLnbZWYRp3S5rRau/Z08rr9Tzeb4VQHyX"
    "k5Cvkno1P6kLQ10ja4Y55AYUrai54Ou+NyguNEecUGPzRld45wjnZ1wivO49Blyx83M9Lec5S7pOdAVAd1DmOYhWdxir5LJaoOJ3"
    "xHxUhktAELiL1CgeYa64wosV48Y0+CSt+z1aa62zl+bAOPJWn+d9MVW5jqe+7Rn8op7bQWR/83Zdm7Si3rl3RCbjPBnPPGNp6IwX"
    "yXBojD/x85rCqTO3Nh4QCnaVwOa0KaebMM2ZnfG45zj1hYyF+gF3IwmsXg5IqFfkI1S4c5mI2ADs4dU6wUeSRIr0mKMn9rj6htZG"
    "DYSfujPrl4gK+1Xe7FpBV5d+tmeVtoiolihXiOq9Z95avf+ZL2I/sz3JB/DF09dAd+0e40WanxllDSC9UXGTHxOrRzkamXkcxZK5"
    "6a2qpnjOKVBs2YLVjSraWP3OasUk3zOSDAWWJt+DwMoVSipTYdNobSbOMfGAtks6N00Rptens+75PTzZvuvAedeFMOm4EjUxF1no"
    "+gHfOK+tVZCa+ra40mT0UMHd2PnGlg6AO5UHWODHezN30Q6SXpPdq57tqj1treI4h/fNfbd/KvsoZZL35/MF5n9Jh37u+Kv4yXvn"
    "OYVxb2NcKONhtlTZSfg8aNmZ4xZMphVQMuDHN+UycckSRmkt5NztSfz0aY5HaTWHUoxfjqGOy48kw+4I3HgrbiOKy9B/O3ppngcc"
    "Z4ei4k+yHno6Nk1/AlODE/4DHocKw+WivH1q9pl0zgiD9LklGO4GxvHotBNs8DUBombfEpintandcoVRAR01OCDG8gl82P3p9du3"
    "x3hH89nL18//H7+piQynjl7l1WkV/m1FEvIimg1zdZ4nPAwa8qyQ29r4F3j+VD/aI7YYTT5GFIpb1DzLgDXQs84kl3psBNuC8rgH"
    "MI6BH009tnoqBj1CayDh6T1e09EzVhp5U5Y8Yczrhnod3GNTQ/8JDXVH5BpLDyipnuP5UlKdYwm7XbWdsQBJXrBcxLUzN04MvSsa"
    "PXZ36dDQuEElacTvGlWijKcHzUWOWafdi2QMdXsiLHcxK2xSFwPYjW+m0XhQEzzmOhSZ/XB8iKg7REsz74aNCmcsw3rNN7OcYYOa"
    "SIGpnBMFps7q7UGkAi6fHp5vNX7V2q5X4Vk5pyxutcGEONaU3EVXP+kSR0gTQ+RwfJXAqSw/fESRrcPUk3TwzFmtlK/LzuQ0uqC7"
    "PXQvZuO+imXSnb7hj6VZwxKqHRsKYWjAICiv6BiL2VBGajduiG/3B0BYYrZY3TDyFA+/3O0DUr2o/yGruV2SPWk4iHLs5gwTPyGV"
    "QPgJ6SNe0+e0WI1yFn2C1HGJYF28LJdoBjLyox8B/iHcqD4Muk+jzk7GXVux3nfjNC3i1XKtAzp4aTn1FW7B9LbBut0Xx7D2d/HT"
    "S4xC07XdUFcMT5i5a7vRoBATVAs2DcI8xpUPOsHCyGPsj5rvheFfZIk3aUo3qhmqgDBxBhQcnw+iScjvtE7v8vbyyYT1ksvvPMGa"
    "TVYJukwJlI3wmCtq1XAOBlYOarWVgrfqFP2gwUKuUg2DlywPucA6YQt0w7/LnJlcB8Fpqfdoj69vixIUQ6BMLhgXK5UpakSxU9zi"
    "uKHiC9hNdfMDqTktsxrVfXV80n36EtgAfh//ePLq6OSUn6Nyh53OnBVJmw73VXpd2Se6U9qbCj2pOBAC/13WiwYMwFceg3+VyaXt"
    "EVACGfNo6p9Eaj9izKOHmkZfA/NqToOCPg4fPpo67rKmJPiyfIq4ljGpwxjOSDcbjMtNj4zUtU1NzTTUyyoU0tyD/gQaEbqlM7kZ"
    "8konanElC2nlJU4Vg0OUX1Xw28NiHgfMSzRXjaLsQ/Z+o33O9t1ucxs9a5417Ect7ZF81i6eiSdFLqXi2aYLbMsDbNsB9sQDbMcF"
    "9oMLrNW0gbVaLrBW2wHW2vAA23SAbXmAbbvAnniA7TjAfnCBtd0BaHsGoO0MQNszAG13ANqeAWg7A9D2DEDbHYC2ZwA2nAHY4Nmv"
    "gnfsiWUrzIBkfDHxzwDjyt+L12dvnj+vRQ1MhwBbpUEdpEXE/bt6dZHrhb716/IwiL4O6oJmIBWWNN8ObBt+iXxzmBfpYjJL+/1a"
    "8ZBdjHJTK79O8v4Vq8nnloiJMF4JYPtilGNugl1Lluj9+P7w+wb7/h3+OsVfre+NizompI1FIG2UQdpaBNJWCSTMhrcbhvQU67cV"
    "uH+UQvrHu3mQCJ1jDrOsd093WWVIpRTf6j5/fkMd9EF6jvXp18283gGkmx9v3oQgUf0fFaQ38yA9qwDpWQVIT0sgPa0K6ej0eTmP"
    "HymKP3cpLmwJu+YZ0yePzkcHE6qqsTDzVVmbsTStKcXwbDyIxHWuIq3kg01uwSDzhn3eYM4bIp83u1aoMjnlEc8o18imS0KKIFFI"
    "Q7oAPsWrAPENxhl5MJFYNndLuMxHh80ygVkiAUtFWqmU+hq5YefzTCmbNzBiOecInExkoC7jCqkkV+AtrIor9Ga9iFH/SWY+PH19"
    "+HqX5aNpl1/aZUk2/j7HCGKDx6cYPRLNpHRXPcGoylfxEABTMlYesZRNhgNx3zdbLw7xEBv+dKXoIn9QK94taw3Lay9ia3MIar66"
    "8EIhLRwLXlHXtgdhZW4PUjWFNQgzOKvmjauPxo7euJio43uBQW8FpfbZim4XczoOG6lDtVkRyGn1MWBicomnxUWd3V1kybfJJcUc"
    "n4MdddYEyD+UdNghilm/IPSctsWzZa26xlfFyTpFB4ryuIsFaxVGuMHXGgSLequIAkGfnd2u9cq9+1YUWDsYdUXma+r4o32dOqq5"
    "qrebuKPlchj+KmvR9t7bCOygxfMgAE8+uFLeRrb5Kw3Dq2T81j+AZjcKrjAmkp/xYRj+Kpnens76FBaDWrCReROXw5iLme4GIDia"
    "3/nnQQOWBRwkmcY30rJR017r82ENdy7azbq6Fw4WM0pJpOtGXzS0gJXcFgnThTpKGOjdtNBAygJb+TvXYIG++IsbXVENmx2Rj+d3"
    "gxhTq3kBO0yK9yXC3PlebYf50w+U3xndQ5jI+86bA5oCmIQ5/hgP38TZZDjDZWvRdsQNVF9D6m7rw7Q0xOqZtyXx6kBeeHSuAdvd"
    "bzAHz3olfGroGq4PENc29nSVkqMXKHmwL4ue4k2IehVmKZXbpkgU1uqCpfe9nN4J1dcFwH5gNgQr87sd02gY53nsgcFTpKiUGusj"
    "KfudMioxjbcMT8FcDoeXseGEUacLxh6ctRf6imbWFvxnVOTPKlwAcutUuQlE9794oiT/ABuVQHHlOZgzikEj8MV0IDwzCiiosEJd"
    "xZhc/JcZOkRGw+Gt4+dSS3ChrvuQdm/2ehGkwvj4feLc1PWTFXOgoI9hJuIa8PuMCvpaAPp5wNHGbMHkSMW6QIA0ibN53Ise7+WQ"
    "Vb6sCpB1XkXIQdAm+5eDdqdKBdDVsHZnmA76U0kgCEPjpTiWMJqzlKNRXenVa0HRY5/Ku8jmRvipHFt6bVgsH89VlHUU/4U1TNXT"
    "a5HexV5PO3bBK5nhxVlnnaJlwtMqytUhoyQ9cgvyxdZ0xCh2/AfqWM9ZoOsOrMLQIB35TO1NNLXvqgBzSm09rWPM0x22q2U6Uc3O"
    "sjjFUWua/VWPgxVa/gqtziIzkkvS6vNRhSHj1SiRMNK7gAOVX6ov1eepu1ET01QDVmmyFuXLp+ywOtyvd8JiWW0sUOssW7G9MPTQ"
    "OXYUBnVRE48M3b3Fgc4IdsBOJRoqQVQRbiyQkvvNYZXImkLJLKPat+SRWWquqDGLk2jIupRMkyOxyjbIftgur4EBlGQUoLlVvqwk"
    "sghyH5FaKnl0AWMJIJwFdxdAKpvgW9sUShLhre3481b5vj+UCcm0jn5F4sIxjC4uLQwQWpQdpYSHNH+tqXNTRr/1X3PQtzw6dN92"
    "loZM74zYsLjmAst26UCfh7uzf1EMZIFaM8lSJaqkFX2TM+CqB47/bCSLL/GgEXZMZEQlF6hFTwv+z5hP5YXrcpOH6QVthiRyLIru"
    "VhH5YHW+LaTeuUM7+hYs0I5tB1mwHXcX6bTjt8ncqZ3S/vjtOgu2I4w6DnDN2OMsWkrO2OoyBmRFc5cx56otWjKQLwZ0HagyrCe/"
    "/x+elbQeaJrEMLrM2LLWxRfw5K2kefWTA+nPa9JY75FPeJZ2yQK1529iHooiZZzODKJVPzjPGC5TKM7AaatxzqoaUR0paq5Lau/7"
    "Hv4eGgIvIJ3A3m6oXrjV6CwldLqjOoAR2vSqxiFPAJe1YJW6Hx/9kKo4VvNDbwSB41GZPHOzTtaCiAbL1f3xhD2HyFqlAC9xr+p6"
    "/e7BW41kRCHn4WDejd3dkjRAbHdJz+OCCUWX7HQrIpfob0uA6J1aqZi2aCFcmJPFtBy7slxIHJyIHWw0V19yAjC5ZcqbXi4bGZVh"
    "qVqCpQJRlUqVHht8peVP1cmJYeivcEW3svboGXlUGStJj4gcXuQUQkkubjRGwKIDkS5BXZ+TSZp8iKlFHqHy5jxE/80IWu4fFeQB"
    "J7MTSGYf0FCkZae2jJm1V5qW6KDmbUVeBdAa+q0aCwXxUZd6ONFMWsIzuq1SwmIyx+hvHoZoOhywrg9dkPYP2Cfogcx/FOrBgyUS"
    "4zQwrhdp5Cgy4WkP9/bt9FROfmxex2qLQ6vLlOjmOztoq/W+4WvSScnXUXPokTGAKcVH0vpQry+FFKOKYXXDAXqXwgeven40eeJq"
    "XWfJZLzFrh1w0chQlpz7g0FqLLZITFyt2iKhcLO6JbrMAoXnhPn4gOHlNXpuIHngcGd4mGgeWlAd3i6r/CgkQe8h/+ol4NcOaM7q"
    "0qbhpJ1rlCZiKyGHoT9VkB+hpHBFBhhDsFAsKm1C0XQSvX1w2VH3LtT6Ev0FxjCQJPEhRpEGiHaGZUvU3IR8SxSmg5P/pzdHL47f"
    "dZ+/Pjw++bF79vaoC1+PDrunT/F2Ld6r1frkGQAVPF6LW2Eksku7nrCkfC3Uh5wVvmjeet7wtbpcwoDW/Ek/Tobd4eSynRht1Bul"
    "+AsfQNFTFwcVZQPVU20LAaq6kYiQoaO5kfSOa9mNJV/qvNA7TOGkvbKS4pEyryWuM75Thjp4wrcYsO3BNQGTBF3mVywe886LXVC2"
    "iwWaaxTdm++3eIBGXjxbMtwYkV4IjL+kqIx8xPZZG49szcJv8aL1/8Tp5M1sTCgwWbj1pGOVfRmll7G/7E7HB/dNPI2jXC+KZX/w"
    "wvWWbTcdhNEQpeEsQptg4Y2OS4hA0Vaz44LVu6eXbXnghspu7PgpDOBPJmOjggdhXjS6cYtue2nmheofNi/UJ81Sfji6ydMIZ52f"
    "vDoNzKJPvB0r2i9K7+PRpAesvyxQYUnGuykUYXYJQjXLu9N00iNB0FfcLyLu4bVhHt/MZveGy9WNomDBkw3msGmD1pFmg+1QjScN"
    "9gN92G4Ae9GnLfjUok+b8KlNnzbg0wZ9asOnTfrUgk9b/NP20iebHiez0Svo3k+id/bUVq4G86hQZ4+rFsXQxB2pZBhS9P45Vz2B"
    "5tyY/XoiVr5c8DL0oKqCQRqEHR1cV8kJoXX/xt06UebaCJUP7zzcGP2uIicvLriwSLEoLix4C2DAaH+8czNthwieqY8p3v7NMLGv"
    "Sd2tYttbK62mdP3SUge+5aeEHEF2YYORQuzRYOSl+mJNlUTLD3XH8Ju1kHg/dxIl54FNnE7/DYNboY2Q5j53R8vPmLnmJpJD4SM3"
    "QL5hzbDZJo0xiyTqHk7CClA+6JDYTpBFoWxF9tnByDjIkNGrjSsMHs4GuKurAWphMSNpWAEZXU5siR4+7YfBsZjfv9rRubhHzbB8"
    "AhDcgUmzSpnn6IxwH7HphKIzqs7Za9NCnfOuz7JztgLz5TpnDV2xoHLxYvZde1vadwv9YBNGH0IM4VE+iGx+Tc6KBTmvhZB6Qy34"
    "tTo76GbtEZCZU8s3TpUGypj4IHM+ognAOzHtuNT8zBVqLN4OX374Ibk5aIbAgmJWpPHFJAYhVy04n27caHpi4xjd+WTqA4jso32v"
    "eC2z4fDOhMS8Zt0xt68Uz1qljDftwHreXrn71A5OHhXPgmqJvq9FE+UzkV/e3Qybb609L7wscsIzz35Z1AYGMHPHOynZfVYvbvc3"
    "6GLVkyZ/seXW7P1q082fCRMNz4vgKrje/O8aRYtnvkhPMoC5SN8nVj/LEhyJZBPUlCq9hqUt/9aeXpJeW1fQIx4NBoPB9NzTmKKg"
    "01w9TAhV1k8FO+mPTH2z0T4T+IkprVN+j9EdNoN4KjsjH7FufjuNKStRs+M9DlNs+Gjf5S49gzqeirnVtNRCOmawZu14Ew/r2MN6"
    "ApIauPetcbBfcNvv+7D0UCI2rSAFXldQ6nXXyw7U2dkwD2RSLaAfHNhwFSGVSVWWxSRp8q0zAdb0d9o843jMmxvzj23djV6pTRYE"
    "2Km04kpJbx9kFuZInZvam55zU71AoXe6WkMf70HAfqvfsvJROKnMXS6ylsMpNOXyIm8Bs5VXLN5yi/vFr1HAYOLC2dpM8VUDXDB+"
    "FIqIfsupbzKvSBZg8+zcxVRvz4O4t9P/6Z+kPGJyqJc79+uAMfk+cGy1SYaCVKa8KOZBg2sskhE/0FHHqTg0sHN7+OQ9jVxRQaR7"
    "Mac3Ie5ApSl+7vXOITFo5pcRbou3mEMpRwc3fNva1tNKcLU05531wvVoXACRstlA5ZIjfw5a64I/H4dqlHblrAP/BSJI2IQu8mhg"
    "U6ibmrqinc4DShUzqgjlAIxU5GrSwKtkGxI65g/yDBJSwYz+qa4rSLgHhTjznEz/ZqQM6U/SdDbNY3RrgA4AtwFdItCRLqvrqm4c"
    "R84EWu98WZ8EuufaumSuI1JTt5YQNR2kO+vtiJYOwfHbm44GO5kWCmyRXIM1zXmS6NrOpq0LfdDfbhTGhgb74Fu/MckPSMUtflD5"
    "Ab+QxcWM/i/wHXuW4O3NA58sWzNlmaOSjReIj4nRhq76eCt5NBmHU3NczcYfuvJkCAiZ9dll13yavUdr8XN8diQfiZCZkt1+Q2vz"
    "b/Bfs8Ft1/ivyT7hf40lVahtFUIDNhTgjzblo7as563Gi23wapvao02nuY05zfF/TxQo9W/HxqCApGPZ0JGCf1sWUvBvuxwpf2d4"
    "vapIWTQIIGX12EJq00Iq2JnqxFsq4ltydsrRS9lgMHoyjG4ns1zjsVN4+pI/tLgMGLx901ZIW7ymukPFWm4xMfz6C2M0tfotp5li"
    "pHSiGYQ36rfc+oKobn1BWguxgsB6DZ3MksTVpEGF9Dx46AUlW2ipxnj/Ufq+j5fz3oprDBS9CkaFH0v+RsFxMUws3oVsnyEufnAX"
    "6WQ0B6AE11YgFffY8LYs9LbK0Hui0ONwMQIshnzdDqK75aC7NR/dAqxs0o9+BvsVfjUkGX+MQXchXczfyj4Xq8ANWzTiMN9BEm4T"
    "T3hQp7uZdwD+hGAWTUjEeb5aRgNI9zh3dzEIB7+pI7M+0K2dX2bRoDvbWeZfRdD5rB8N40FhQEqizKe/0iUNrLaeWmvypXpz6bFc"
    "8Dc9MwEDNelRhbCRWspWMPQu2ogQFwZSYmvrTE+LgaUuodT2RkkpbLzWK4VV3JhzPOiAOhtaoolLp8BlA5tXBXpOgZ6EEL6VJzMN"
    "9zCM7yXuXbZ4SN9UxH92zAXhcZbDpAbyshjSiiMtHYh05tHYBmlyScGJm/WGAkZQjMu3WhUD2dnYQhc6w6PFdEv4keaJjyGR4np1"
    "2OsAvT28WTNKgQq/RZlFYPQ6Los7hVs8DwmBrsLCgu0wfDQfyx7dwDbydgoGxqDNvMwlltk0yoipUMBJLTj2dc/AWHH62bH+S8dl"
    "o71c8NFywUjLCG/ewFnnizoz9GtGUyYIOezNYrdOIqcQNyRnChlDwmW959rT9L7RXgE/8mayDZOl8SpdlqtO0bum+bVV1qGm2SNZ"
    "Hy3WRTesOi1PnVZRR16WB7zeNykvZBGZA5+16FnLeNY+X0evAjTzrFP63tZ6Shf/cUHFh5f84aXxsMcf9tRDFI11A/AGB8w1I/zn"
    "iLONxei/+e9Df02JbD9ubT5u/gDbQvJEySj+FUthqzxgUR829+TNB48O37HBpJ/BhJnljC60wPJ8MUz6ecauk/yKgmm9nsbjH1+y"
    "txunz1k2jfvr7D+Ltk6B6BmlyMkmo5j9+NPZ95lsCf6nh4PJ+Pt8nf2I90jXVVUPp6yAEsG5hd9qf4x6BecX9erSetUrXvW0Vwbv"
    "iMY2VGOtorGm1ViraKxpNdYqGmv6GgtPgaJjgU4FOuTrTGlXAt0IdMGLvhHrufJEuuc84qfkWIoc69V797zImLy8FQle1PPfMwrA"
    "2CiBUVGBkHfCa8WxMr8jrnQGEa6jmjqh24t4HAZYlm1/MENkeHW4mkKDrIQc0golaUD9gSfpPdMUJ8KE1cuH3eiwOowbTlR/rpJg"
    "Z2rDCRpPZctkArtK9Ed2L6HC77yMlmrc1Bo2JGZZLPYwEikVH4Xdqk8fcRMTVg8MbJHuuAN6hvB5YCbE+NZ5XK+miOnACQ/Zc13L"
    "4i9A0+IfVjBPCgqaNqbasDcLVT0J9NZcdc3w18Lu7VGqu1UGFKCF2LZ59ukMimiNfg/FSUCfLe+zP2rQCh17QP1lAsX1ymL9o6MR"
    "gZS3nDrJLBoJOGP52XVDl1JhptDZQFxyeEBm0FlOo5iXwuf64TKRo27zxMHBfhF/nz9aphEt4T6XoTDqO6nv9NWW+eKhh6Jbrtyn"
    "wtl2WPCjYCjkgpnnlGsz65F/WId1S8UJFbyq23pnoGBtCHNpE0h+hYVxKm05C2pZ1Q2qCiunp+pmedW2qLrhqbpVVhV/eNVNT9Vt"
    "XtVUBp/whyAmLEm6vdio7vwLjeq2PqpPFhrVLX1Unyw0qpv6qD5ZYFQLXtr0VN2uxktbnqpPqvHStlnVyGlRmT/uxB7kyAnq3VWZ"
    "Zif5j0MEUFdV9Tkpj+yaC4gyFU9tAW4Hkg/dDdmVxcEogV0RZPGqLGQKG4srZSFTrFj8xwvZAsTiNI/0eBjZ8fnJaM75ABnN2R0g"
    "ozmPvWS0Z6xLRs/cdAnrmYWLTcLAdoObrcy9xuIbCmH9or3CDiDIwcidQjliD7QpsHcEpduBnbMFZ/diXPnnyaoqZ3J00E/HckbC"
    "vudvjp6eHnWf/QN+vT2FL6/esuaSJ8ufvMfrqWDlX2fXaZLH3ShNo1tK2FeE/hKJuxEvbEGl66HTIrH0LKNbrUFYzOAtasGcuJhM"
    "43FNg/Hdda/ICXpBjdeWAQbdRoK/4ip4A4+gqFpRuD+cZHFNe/hJd6vg8XBFQDPzWNk6KT69irOYq8I8gnwyZjyWqZ4KG/T5Gz3Y"
    "oXx463toRGuVD7XorJ86ARwN/wrPmQOFJKeeqDbtM3PxGkSeakp5ucjLi4EG8bzdfbW4V0dbc83w+2a0dQeLlvxe4szRUn4ULe17"
    "mceE3URLfW9p30PeGy0LQNMC0DQB+FHwIF0VhZYFwEah6QDwD4Uf6SpUEcwTmFKKb3IebX+Q9OPMZtgdHzNabOgF5GdEAasCN8re"
    "N4VvkUYdkzA65SVJmuqNr1LbrsQ5JdQSh+erxFk0VKlNLiSGc4ygmjzF9xFICQc/kRS2bTrAV/82lQvCMMoyir/HdY84VXSdznrD"
    "pL+r/BfR68EoKYIaKLfYUXSZ9PGOJPzhycwapl8xRkJW0QvUcxXDTYQrKCrwEH0iGplp/9L8KgmvP0zEXGuZQE/XiG0YZCxKMh57"
    "TgbFAAqqyB0Cwj7T+tgpwPD6eCukaqBaG8VwcEoY5SrhKbUwJk6MyrLkZnxw7MjYngi+He/ImYGMLVyQIs6l0nJ8+NVU7uwoEnhU"
    "rmtfp9YHmkZIKNkUhLimmdFwtCzdcZDx+PogpXjkcvUmnVx3p5iks3jluSVYRHsP+65b4abVyFUIOF0SV9qfKCkYWdptdW5s6fmI"
    "OtGljSs8JrwDkxB1z4ga4yY51goo3ZgTuLohxtczsJ4R9aYAqMRMhgB4m/YV32Rp32r4z+NABzZXHGG/wUfq2dnxy8Pu4dGzsx/9"
    "GaD4bTf4s2dyA88ywC6MFFDqIiduly/OnWRL5nw23aXta53ehA4mE/vSODT0ow4366Avp4MJ1JvJoRSqN6nCGU+RcDankpVXoVIt"
    "KY5rJuIleRXmlrMyKzhMRt5n0bCrGBKvZBa4rCga2IuUy8GWhHfe4+jYrVm3obmM81Tdc6tyAnjKLqPPfpXLxpRM0Z5G0JQHpqLD"
    "bbV1zIzJgoqdYCPFUiS88XSpU17rVqt1q9eaaybQAlDmKUzq2nfHJNj5lZFd9h8zRp375/i7hiva6p5prIVS7K9bV4y9mXUHu7tK"
    "AwFBWve1U42gKoLdDPnIHkmZctszHfx57EqycAvVndoRCwSesPP7OjsrmNlzgUVIjrf6dNtQ/KA+3eoSyHMpqXLC7kpptxdKqz0v"
    "bbefWltfE7Wezkc3+nrwXSTnurc34z+zLzLfehXx+8kSLLwrVfc8UggZt8Q61XYScjus6Xm4W6NkP56dIymrHYWvqC09hkVFvgn2"
    "1C5UeYHANE0+RnksaRSPZyMor+1KUTG7aR29+OH502eH4kpAsWIbkS74rtaTZmBnxdwdlgJxdhtaWoaiVJUEDYUq2dFuFaprfebo"
    "FUWCYZ1Gjt1TZbwsq6RyU8JXeDwYvW+fV6mnEk8a9bRQzru7mv18o33AnEQqnSqlVfqQMPDW9gFzspp0qpR2gSvbRhHY1Xt5NrS2"
    "F/s1Y4Etspg0vC/svPTzbAay9blR4zxcsUA7moElmFaVn3WZBb2pTBdot0KroZy7i5LH5f/mOewDAoL4Dg24E6WsgU9llPCT9fNR"
    "ovW5KdGqSIngGraAOcwxs/kn9n1ZTzRj1azNJ6RRUQmm2pdjFYGAVbM65pZIrYh51XFzCOoOnydSo1HHNuYFskR7RK1ZTgRJ9LRw"
    "FxFebQHxpilrzCuzwLJSFi9SUwnC4R7bdi70hSUENJSc1+cYzByzTMSDzfREzBkr5Iw0L/K3Mf9zYWSOVKVWuI3gzdHb0zfHz0/J"
    "QAkllx3KggR3zL1/PXvxont49Pz14VH32dGPxycixwn69Va0Pxj+BmRw6HIDhMe+UBpz09SyqqSoH+ApSw/+78P/A/g/hv8vzLlu"
    "d1N2sMFoTcNjmnqHhqOG7Avf6HLfAkBaCKQHQMRNv1X8RvcJF8UEqC6i8yCQvsRkQSgDgIKcUxsglMHd+hMDELJUxggkvlt/Luod"
    "4toaxneDb7I/1RgLRWnBTevTWXbV7cEWuDaI7E2qv1ivWrF+tWKDasXiasUufOY3eQ+HnyUPkzwfxjglEhBt02GUo8HLETQrOOFX"
    "V/FUkt8uLW4NR/LWMH65kJc48As5orfFmwF9eXJmYe5ErzQau1BgtjQosrG+3lhPbyzyNPapTCwdnRzqQqmCdlWNvXyOVS+/IzFU"
    "LEa9BG2n2hgaRwma5ZVfD1YV0fhKZleSdvUqC56HHxbTMjQdZo6WQSGy9bACGM49eHKBpc/GyS+zWNY5RE2Ykmw4gFYwnMQq0y5H"
    "h1UchbBfxdFTcIZUnEVVESvzZ2NemQdSRTpLd1YuqipnInkHDEzzfXDEVoKDaUR0LWC1HgbWEEZ4rcbDYTk8A4NQ9nq+Dle7A471"
    "cgVDEDIx3KK1Vy3+atRxpffqKvqthnpjjuZvtnwdVqSEEIFGbEDT4vppyefM8L61rY/OLE+G2e7ur3E66U56P0NTNShUD+4miqnh"
    "7CbUq4oMW015VVAt5dWMyfiiCPuC4cCc0DVfvdpbWPRKuVKH8zOH8zPA2YE/9h7G4SwVuNDhojI9roE16ouobEGVhwPy6Tw4nsCa"
    "P6+0V+keQk3MPoowuKq9IwWyE6rbKuq27LotX91P91K9fgvqRvYL+KnpPPoesWqycx7viJFa5Lxv4XtQlfD2hO99W77f9L/fkO8x"
    "DHAljDZljR0/xC3xvtX0v9+W7wMYP5HvN6titCNrbPsh/iDfBzBuNfn7dgDjVku8b1fFqNUWNQJUb22I9wGMW5vifQjjLf5+o1kP"
    "Snafan5PZtyZw4w/zGFGSegQM0pCV2dGSegQM0pCh5hREjrEjJLQ1ZmxOYcZW3OYUU7YEDPKCVudGeWEDTGjnLAhZpQTNsSMcsKW"
    "MePXtnUrNJQFt26q4vytm7NBuMfWzbFbVzAQW3Xs3ZPXiH7P3ZML0909uWX+dXZPHKzdA03JtV4toOS2tsNKrgWVlNwyS/FiimwV"
    "/dM+f55rdmVZ1JmnMtr2OV6vN7der27tp8gsmyE3kllWuxqrxVbL0OTaU++X/PYqEWCuXouUSWqn/hmNUHeUBPcz4jz5kkYcC2G/"
    "GHpYI44LMySGvhlxvhlxvhlxvOub14hjT+aVOT7Wi65xdzbkbN3dkFN9/fv67S93tpc8uYe9xK37+LHZMlp1/qO1VV97UqHhonJL"
    "VX5sV/a2/GnJyAwg5rAKNsB6ww+d4Ejd8pHCUFGb8MceKav0DS99w0vfeErjuj38gOH/FN/UbhoYz8rZQd2s3q7ARrQe1EoQ0KUG"
    "KOtGWfd6kg5q9p6rSp3WHeq061oO8DK96R4mrI05JqztOSasHzw74vB2OLTlV/arrXp9vpoYqI9XM+bspss301uV+iItXztzDF+t"
    "cntMa/NuXaX6eJ2p3JwTal3YbjYrdVVacp7MMeQ05xhy9Dwef6pSL+6Fm17keAt8ANrqBYqNNnya5bGK0V3ER3w6TC7H8eDveBdN"
    "PXw5uXw2nYYvqb6K+ulEPkO5ektBrTE5cE0HyJ9SmL8ahwly90nd3XK+ShyAyzhJOXfDb17bQxCOyqox6rUah7fM/sDEK5xvrCKy"
    "BBawa2PjOxxrjAMkqEHh++hdq86Z7W4DkYzHxUD4Qlby9tTXZ1EWv6ba8wZkX4QX3KpM8X0ee/CJQWO7KG8cx6VABaAKygeobVDY"
    "M261mgAE1bZanKIbnMTqxebmjmQBeK4eb2/4h6zFGeaJ+7amxpSLGBmHcYPCHW1Qte15w0nBcYbJKOFxmJbl2LGxz0UW0zsBxW4w"
    "SZ65sWGjjFJ+fSQMjBX0Rg4IFCHh8xHJg19KbxvTZTJxQ+ce14XtO6r2g4JDi0s81s3CireKnS2G6XtPqRz3WauCR4dpk7QdXfgF"
    "ms6CfiG2zVVCcdDGNK9Wm+Kmu9e5UiuuXLy14iVY0gVq29zBb1WHqhnjO0DFCwF47qGKO8Q2GDEwz7DMT3FK4U4ZJb773CfbFAZG"
    "8YI84g4U1umOcWPmldcJb5QvPULXLrar4bDvs7uGyx1ni/pmco0pI/iNd0tNCmwg5Mzy7CNCOz4ybNk8qJeArtJ7OY0DxQZJSsVa"
    "gff8Ujdt5xCYwSorbaeSnySSsZA27q4TzQi3VnDcQOe5vBY9V/ej1zzY0w05ToE171vZcf9bs9trc/uN9/N4L1fR0VbDDPUla4at"
    "MBfAJ3czTlOUX2D+kEy7vUmeg5KaEnsBwfaLhm6pIX75SN35RoK6xCYOLPakgpq4M320zymGn6ETRJ9KIyLlu+UXvnnuti79IXxL"
    "wb6HAQItlpo3PLe8Gr7FB/X6BdxP+I9PbmneKL6OLZuq2QLQvOBIo/kMQLclUHuzY/Ckp+7v+2yr5Z0Rn3zj7wYrKODJhTJARl8b"
    "/t7so1POvMZVGC0yCs4JtOVB1M/fJVZBHtDPvRlSyugzzeTeWXwu+K70NTi0O02AwFps+KoL2CV8FFaqUPKUdJWr5sHqDZ/WGJoo"
    "tsDiZnvnfkuwsfM78Dyao0/1EHj75UHwfGy3rkJDBpsqVo2UssAB+kYUEdre4mpxQ8uIPFXQl626F3zIv1IafuBdnS+EQeFfe2Qt"
    "Z+LSrIlufYEp8vixHmSKyUAG9eXp4XsMBOxRk88xAzKoaHWMSusGc/F3nuL+imw9NpPogwpFzsum6t/fHONce/rmzfHRm/mzvnmH"
    "ae+7aCumffNO8z6gU9vzvll94lvbIznxm1Vnvlm/4dvphWY+jGLr3LcNfB+Ev8CABttsz+ec1oNyTuthOaf1OTmndW/OaX0Zztn4"
    "EzinGZJi8/ip/aD81H5Yfmp/Tn5q35uf2l9IEoXH9kvLp7ty2caDctnGw3LZxufkso17c9nGF5JaX5rLfKqxZzvhuQ0aVvT0vVVP"
    "2M96t/y+fe/Wv60KQyPC6IqrUhylKScQ0u82RGcbRXHq37sRKN6srmIwUhz7dj0IIoxute3gvWbLnSbLQlNmzoypOm9KO3/HyVMG"
    "kpydajUYS9itWHsVCikJjCjfaHuber0MaOlQV95u9DAsJDS/wsLL/cIS+XMoy3dE4tPSgm8+Vd2YFzZbzeDr8gEl77hxHpOpf3Xf"
    "LyXaFhiCcas9owcXC3gS3OcWg2EUlLcYfJZCXbT5QdkWIAEsYBiaD88WGwJeQJrc6VaEHmHy2xHq5z5CXeyKiX07oiqUu3uIf5aD"
    "XW9xs28Vi3+WY+PHj7/EwbEZKvqOrrTfzmG/ncN+O4d92HPYYGH7qti/wKHtt4PJux1MfjuE+hIntAsexra0fXd4I+zVI6qflPqq"
    "N3wKWQgJW0qIk1L7cbCx6ielX9PYNCuNzf+dU2z/BHsYK10Vg1+JNW1zYcufecC6oLWspZ+llpqwvCr9vKNO3+z1GbCsnU6ZAcs8"
    "FbzPAeDdLXatSt19EHvdwxvrSi11xuotMxySwhA21HWqAcQ7kNOnzo7XcwMyzG8rbOPcTvN0/COal46fnnR/evn09MXrN6+WKtgh"
    "a7bILzqrRTGx8TUDENzXGijtkTWnmVYZDu0HxsF7mK+R42Fb23hQC6yn+b8ETmIcFijjgN89g9KUg/IZWMDHAT4c2p8Hh387Fig9"
    "lQna2pcWOlo7xPR8zj7ce9ZW7/xb2vHvYLce/58zW399pmIq3FzQmttc0FjcWhB+65u5+Ju5+Ju5+Ju5+M7mYkusVbEXt74ZjL8Z"
    "jL8ZjL92g3Hznhbj5r1Nxs1FbMbNfwuj8QLj07rn+LTuPT6tRcan9c1w/KUNx80HsBw3/1TTcauy6di/nVnMduyFsXCH/x2Nx83q"
    "1uOm33y8YIOt6g22Pre9ulnNYN38QhbrZqnJuvm5bdY1R/SX0KT1GWmyodGkVUqT1r1osphpuznPtt38osbtZsC63fxC5u1SZvnd"
    "N3yfiSYbBU1aAZq0HoIm36zgX60VPN+KvtnB/53s4A8UDethwlh9sy5/sy5/sy5/CevyN3vxN3vxN3vxN3vxn2Uv/ortke172SPv"
    "bJ27nzXyCxojv9nmQqayb3aybzahb/aPfxf7B/7ihUhtEiYQkB55fJMbz3rxZTKucbmC0cvRNBLlUWEbwYxRlKtqSZN2PBAfleRy"
    "UxXDnSfgzjfdr5LxWyvNlUD35OzlS9ULwEegE6fQPuqxiOE4vt7TXx0URgqS49M5YHmhtYNkjIsI71XRHV8mM2wVRj3O49pU5xsD"
    "usVB4h2Pic+fkmJJwDC7CTZZ8w3D9Dn/0GAa+aH/xgCI8fAPwSMJwqWEmRHJovCZ+Mg3a5gYrB9luUHslYOaAm5RVNYGymbdj9Ew"
    "GdTq8xDAmrxjWskV/gQFUwFTkcxs1qKCBKCe+oF0rbjs9mSxx0uM0DD+GA9rSxpXhIZOlJFDd2er4pKhjVH7fJXwTTs5LjTzHvE4"
    "lDQJnUCUe2znjL/TQDLY5eEcfRXdvMSnWf2rZx85yYq6xkhxunsI7rPf6sSdywSwJF6OYujHYBF2MMTp27SvRj5L+xaKXwMDAYbf"
    "eEnxEo2XO1DsszAZaEula8O/sMg3VlMJoFQUkxI0jkZxBoVjArAkFEp8w1Wio6eHR2+6L45fHnVfn7z8B4J7/HjtQX8IJP0CHGbj"
    "/tVjQGWY9Ngsg3kQsdEEMEriAfufl8fPYJPaj8dZvM7eTuM+PO9Hw+FtgyX59xnLr2KWQYdYlLFfEUJ804+nOTyPcsZbmM56AAEa"
    "igdogsOd/ixLxpdUF6qkUXrLojRmK2n8yyyBYivrvCb//XwyvaVNLKvBLG43W801+LXN3iT9qygdsB/j4SCN4UuD/Ve6zp4Oh4yK"
    "ZzACWZx+jAfrWn9Pr5KMZZOL/BqbhM/TdPIxGUBfv4+ytST7vsGuk/xqMstZNL6F7sDmMssYIJ2MpkOgCQdzjVGaxvntOmPHYzae"
    "MJgO4xyqQuvYr2gGMGC/2ovZFeAH/Yx6w5g6j2AH0Si6jDMOK0oTogdmXKTKMApscgEfNVQNksCeYJRkWTIZYw8uERPoQD5B2JNx"
    "jJ8QhgFAtT2dpdNJFjc4qGTcH87QrAgyfTSK034SDVk0ha72YRKBmG9AJQ57mMPsSnL6joOZ5WnSm+VAxZzDukjjGDkjm1E+TKyE"
    "3bmYDIeTa2wCSAl1+gR3V+9Qax0GBjoNA5eMnb6z0QxWm/EkR3JCx9MYB4UWrQ67nczUe8HSwygZcQ7El9fpJI8JEQ4e+qeIynQk"
    "2uvs+IKquMQDrCJklcGsDzKS3sF0H0+uh/GA1k8sgW2IMgLkYNKf4VsiJTKRnAUJcifndoMQ3z2n+cheinmxGPN/p4PawLkAQwac"
    "kU1mKcibj3GKPJNxegEtp0Cp8fCWjaL0AxSDOZzNEBSOsEZzDs8kPBbuxXIau5TVMdlc59MOoIEogdZu5WCm8WgCExQpEwlcaRYg"
    "nwqkFZ8B5tpEfmCBuPT/AVBLAwQUAAAACAB0v4xdVigOS8QdAAA+ZgAADwAAAGNydW5jaC9jcm5saWIuaM09aXMbN7Lf9SsQpcom"
    "tRR1OXqOFblKlmxHGx2OJGftTblYwyEozmauHczocJL3218fAAaYg5LzXG+fPkgk0AAaQF9oNFobG+JNFMsXIizSOJqOF2JdHMxu"
    "gjSUM3H04SoVpbwrq0KKMEvyQioVZakAyCIo7scrGxviMMvvi+h6UYpBOBTbm1ub6/BrV1xE4SIoZuKtjGeFhC8j8fdiLA7iWBC4"
    "EtCbLG7kjLq5lDiE6SrNyiiUIkhnMFYoUwWfS1EupJBQlM3hY6TEHDDHxtj+CgsWMpjJgsqhs7QMolRRq7yaQj96kmImwzgoghKm"
    "Ap1kBU10hL2EcaVKWei5jwiBw4szd/Ib0Lr+ZoY/y0pYREJCL46YZVKJs/MrkUror8zEVEJd+ht8iVL4ep9VhbgOEpjTnQyrMpgC"
    "1tEcewtgkaBa3AZpiS1nmYCOyyJIVZjNpBgjTjhLhbVFcMtbNY1gVWGdiipdL6OE1gZwkjjvCaMNG+wuksHVLhaOjAtGw6QyhFli"
    "PSwS9tU59eMkz4oSMH0hjue0UhFM81rcRuVCXIfhCCeukIRUWURhCWNEgUIImNMsUjjv2QuxPk+zdYZYNxAr30bzdCbnuAcnx68m"
    "P658C9+iVNYFCIIQk9PLw8kvry9Wvs2L4DoJYO2KFAcZ6CFeiGdb2/81FIAxTncW4fYHMSy+JWvAB2oUzmXlWyA02IzmgDDC5fH5"
    "mdjafNaqu3z/7t35xdXk4Op4cnh++u7i9eWl2OyDuvz5/fHlj1C/Ut7nEqdQpSq6ToE8kHGEoF2rgFSe77VB1ALWvAbZ2u2AgXLh"
    "dLOzXcP4AzGMP5I/joVwB/KHsSDuOF24TLMs3lshbmN2DIPUMhjSM9Af8DvRJ/ajxisyrRJqi4UTLFz5fQW6gz6QFfBjCH9Rkl1B"
    "JXLHvtgcrRiYo6NLURHJFfK6At5HfhHA+B6/N7uBVtyFW/gmK0J59I/ziyMc4u6N/ln5k6d0WeXIDbi2ekbwMY/uZIw8lASlIqZ8"
    "BeQdAq/dW4ZDqpuhvDz68L0BHTEPqQxkhLqNPn+OGdHvDAB2NUgyVbJIlAnwmRl/ei+AEJ8qENCMCFB7mRVDEGpxZtiTugawjQ87"
    "u5vi7bv3QuUyjOYgKy269eJTCa88LUlSHqc3wKszWIr1LWetkhKw3Kr3QBe+iQpV/qIbOIB2o+qyHWRG0AIirIpCpiWsVD2124VM"
    "xW0BHAzzAILB/V4XWQpAsGdjH42dJl7f2eF+CYooqxQvKcjE6AZ0wo1UDfjJ4eHdx5HgNidVEqyHiyJLgibY3du7CwN2abZrex0J"
    "IUthDm34V234nX74gy74Zw68nhbsp9g5OiTlRft69OHM6+ts8uHjqFHy8YNdFlqOIM4XgZjGWfiboqVtYHPgLevrq0N//6+yMoj9"
    "zV/OOGYvtEbaIPZnioOyJPIokQusDDgN7sYiifIkyEUsb4DXgN6zuEIJD7jDQgCf3UXKUgY0OEG4ixoMf/bFs83vd2usT6P0XRDL"
    "spSX0WcpzM++eD5yeuoB2fp+2+kpuHsTgDIV/s++2B01cVJNkK1dr58fZZzL4mpRgBpX3UBR+nMFXFbeU4d1T5vuYN0g2999Z3YE"
    "wDZQcLqG3zwOrpW111BuJRMqE4lMpmBVRCmbD7BJ2G6Sg52VKNT8VViiJRBnt85GEgx1YDfzdYraWgmYZCjzErAEDOKsUDksINoL"
    "JRqnMB6aCgoMJqFkOdaNHVvklTY60HxiC4CNRhIedk4gQNIsXVcXb1+5w0RJcC1B/sbRb2AGIRXGAqhLfWNYRM6DKoZRLqVlU5Sz"
    "b2Aq72rEYV8sV5l5DaoccBqK53fPocuwyIjHQD3BiGY2aEgZy2jEgu3Z3TPDjQHMCtRGdoumM3d+6OwRGbYg3kGxoMUJYAVPuu5x"
    "WpUwNph98HeW3RKTUOfAJ0UZzYMQDMmpDINK8S7nRYamIGDJpuxMgtZMwKrR40P/gBQoVphDPSlFqh2QoGaocDIYsB4hUunTEjd6"
    "LkO7he7Sjptr+2MkQTqEC1SeSK2e5jBAP1cRLKieLdAeUHgB4DB2DsOTYMlysI+jz/oIsI7mCdh7gCSeBoBM0mvFe/9v7AsWEFb3"
    "JpK3qoUlGP6WANtIgERxxerWC3H+E64friupSE/M4uBTlCUFjEvcKfhwsnXAxj9wk0zD+7EjqN0epxmodJLeTFPaetIkYhUp0RNv"
    "SUORkqFE5wqwEhQfMwCQFYAIgKGmMFdtbIg8A4JDvuLDR3vIpVv5XslXgO8rbIaGlWK5qpv6y+ROv4TNmkUhH31gNfCgMo0DGHsQ"
    "KFUlKDrI3lILOueA/ZkBa4i5LMMFzJlWfPhXV4WWJEWK4oVx9+/RtAFTv6rnc8zTAf34iqZRC3Psy1AxkGeeoRUdBiHS54ioJYGp"
    "WWYE0Qh2G5P5X5vfo2eg0XqtkTpknAD1nZolQYbJVAscI0e4DxCzpqWjPEcCdmgstMYAvPBQWmRsHuOy5wwL547PgKo41xOaV3F7"
    "SvaA/OgpnQYp8JyDDxLk7rPO6TBNeryLQtlIR02VqF2AO+BU3s29Dy4yjgJkceU0RurYft6JFC4TyRSj3LLiqWKl1lSbwnAKsbHL"
    "LUZtwNoDjfNyAoxhHlST0DWgTTsUgzEsBh9xz0gqfDycHhaWt8gbEqUhWCrIKkaktRTwdRHcKxDotdp1VU89G9ImKkfDh2podFkU"
    "UBMkWQU98WGqQFfSIkhTNKYG0ViORVRS42uZgioopd40o7zsSYjtehT2igQNaOEMMVRan8K8AcVSAuHFhEWm9WuNip09kSdvDqrX"
    "epIqqwprYjyaGN6a9pdBksfMbNvf7XZSwkxOq2tYeTaf0SYw26p14KwqsAfPmfNYosS+r3n8zbvnm/xTG58G7gFz/5B5W7HuMKRx"
    "A2wNB1A6PTPvrzfllks4WnY59uTsrpzozupzKgyhjV04ncviTaDKUbuup/iMjL+OilekqDsq3k+xuF3eOBI5Iy9fqn+AtbPgdXJ4"
    "QWvHrjXJ4wDM8AHatda/Mexaqbo7x6eicbNegwK+j/h4AMiA6tJuG5AteOrTFkqo9b+D4WDGtDQSi+h6IVVptnlEUCDmiTWsyVMC"
    "ywogV4sW1ikwwNSCHbH+uCBbAuA+MOgCnOKtZmMw6+IoqA0oWI/XBZ4UsvSpGvZN8M2oc4Kr2Pdq9/w6u7r4+NZfKyh4qvoWCGRH"
    "vSZok4PIvaf5DMmvucyx2Dk8AIxqz2W7A/Y5dja95IW2rTUMEa0HqDwSrssfoOJ3RXZNm4purynaOfMqDUvtR8bqUFMwySpVZjnK"
    "YZBfcIgDCTBACpgHUTxEsUyKwXRUSIBBT34QK/Z5g15WcgJ2orwDvYhTmFARmvpIjNpLkGucsAmYth2tTCk2NNBEaMBg2jPFg1mP"
    "p/FwisEafjSNJgbbCU57OKidsj6yTrmLt1fRRLXVxmI9EjdZNFsTOZBiMZkFZTDJy2LYf74n4wvNSXNkH6/w3+aJnmVFBHyStk77"
    "g6H4XYSgIIvBcE/8aTTUIZbobvkMSeLBGXPs9ImIm06wmMaDn2SC5t8km0+y6b+A0vBbNh+s4dkeJmaArKPYeBpr17ADRC4ZsKjq"
    "ottoBlIECLguWki6kvLKYvbUeE21s8rzbDq15CXZ7/MU/NF/zP1j+bFpb0WPgecBl67mhDL8+cFzQUHJ3/42XLEOpmazmJvFdTN2"
    "S0GR145mlR+TFfPr/NOv8SdoePb+5MQilExKdAiUE7CAyeqCjseb83pNtOzj1dRr0/BM1cCgsLaCCdncE7Tx1CKLZ2wOe0CmV92f"
    "r5d9yIb+q1t4uqFuw4Nbfysed5zJ4hoGsyBHF/KkRPoj23uSqxR4D+1ObbV5a9BuxaM83Ip7N+fCiT4dEXv4xFoDKxnLsESclgIz"
    "Bo/smYGX9GyhwfQAZkLvJW0gui+93sCeKVBGbXYXb/nFudEoJFEt7XVXk+xzYVgqaVlD8jrLcbGzYn8f2AFvAZti7YkoFmrIN4Qs"
    "kRo3e6iaB3dDvK39HZXUAL98A91Bu/HdcKgVFespEIxgvMF+DzYNU7ndeGLOyjUfwsq4vnpk9546knM9dSzweipZ8vWNSCKwrxIl"
    "YE+dLyh6gDxx0QPTKSX6YU2fSyAaQqIHsiEaeqAeJSIe3bZDUCxpu0RcPNiqk7uX4dkvQB5s9SVjtSVKD6AVLQ/Ub/XU+9LkUUAk"
    "cob/Qe3cQM7V1IjWt5UbWYFQurWWUmCnSUdUggF3oe1srDFGeJSiP8ExG9EPhg6fjJwR46aUDRcy/G3gSVEeFeWlcIWaeNm8jB+K"
    "P/6oZzgYDGBJhk0r4gdBxR33YNhcdDd66TTy7Y9hY9A+O+Ql3pw1ETQWJuiAraF48kS4JbvDNjhbnz8gNOJqCl72XFp29KCNVacL"
    "XfIFfWjj1ulDl/h9qI6m2gb+wbWBTSe67uW+d0fc0clD0opW8mE4wyLeJa5B5qG2Lztud4dLce2WW21cuy2lx+Ha3fZLcF0mmV1c"
    "l5mAD+G6rO2X4/rwui6zQB+H6/9iXdungpdipwXTYfq+7LzQ7xI39kTzsuNE09mgebDRPNfhzBkKozR+r3vx7FRd/OdD2oGngQd7"
    "JcsNsOY4WEDMiyxpRAm0tALafggw8GMCqAetK8Ck1kMbU1I80fXfkEr8s+k8UEs6HfG4NyB/oGPb4b74b/y0R9qIKk3VH/uCa3i+"
    "jkZu/niW+56FrvVaA9pW7DU6wjsE58oaQV60wtzwVsTXkuOHEZyzpdH+gSG3xGD7CGMdhtj3Lhgf1VTi1wd7JV3V0+uvW6Nu9fNp"
    "RPEXOd2iZHOxLc5/4iIFVA+2xPlPDw7MGm7v/37gWJteX31gSzSsMjt2kCq6R9ZE4wYdPoYmkMx7dk9J2YjWEXiPYOPNiiK4x6mQ"
    "vEcjEITAzvY0z7V56Fx11SdrxmSty5vkGsSffvVsjk97ZtQrOjIK41taR57FVfwsi2zUvDnk2zuMIk8p1qPIs5hi/WBu6GhDjOEo"
    "T/eKuv/GpYV2GZcL2I8IjKN9GqL0kKC4nagkN7WyXQYWR3I9yzSrrhcjgHsax3qsEsPF6UodnT3mlKdvDOi6G/iwzz/IQhDd44Wc"
    "ZRxMSpMa8w2sid3RsTiwJCVMR1EgFp4w4qyDxDodeHbtj6SKMGjWW5tWyMGIbu0RMXQze7B8TqD4TrwKKimMhC5wZBAuMphDwYoD"
    "9wuJwjanOFkitPGDNO0Z+XsN/uw4IYy6PJCfnPidtMdZ/jAqnaeGPdPMVfLNZqbCA24q+D6Xpt2xA4pV0LfiFBagzZWxufJlrn14"
    "Jg1zZ68ZTAt0tc68grtvw4kbi7WU6h7lJtn7C910eEz2HhaND5wV9jx6cgNa2ubjpy8YrNMo/bLBHjXaEnP9609tib395VPDdzcV"
    "hZ2C8llo+1Ob1xg/BJ9A6nYEO4jN/TTToFD3MNG37XdL9zpGTnuuUdrVDms2dzGOn+7wUeZhkFJJwZgFLEF8rx88mFc5OrTOiVV8"
    "GDk7+t6jQbcs+ngziCriJsLwx7x5S2tH777IbDnaCQW+dOzhyg4v2Z65JD7lGG4dpkPxS0k2k07YQhLlEyyqYxWgzSkUwDwuKbDm"
    "vHiro3ygRo2Edx2vY2/0mzbsnkakMGJQ3ItAYbD4SJAGuo2ghQ0ZSuWtge4b2h3QUzZ/bWiHELAWKLZ7/K75+uMfxLfBvXrMXM6y"
    "nl6a5qV5FtjArNFdI+YFi5bFCWjrcBEUa7TbaHuYHQeJrcKBSwMiGe4tb5KCymk36aE0YDYMQ/lNFikaMx7JcZ1HdG+o6FV2N2oV"
    "XoFebJeeBGn4OVPP2jWnEUbXxXG75qcACKEY9W4G1++bq3T9BkJj28arsRum/K9sCY/hr7BewXn/GnMEXIOnqbDB1ZenRyZavS46"
    "mNIhSjpFF5LteKfoBE9W77LbbafsDAxiMOZbpXe6qC5rrNHl6ZcuTj2bmmLrMqH6KNCzkJygC97TvrALr7Yr8OLrhFMQ6vuPkLde"
    "BAYSw34XQddQ10GSBBqWL7qtZ6mup+vvbXv9XYcpitVpDKcNmKBSqwIfFWSkQsffC/hc0QM7BbuTS/0OWIvTQIBFXWrdSuPU/cBg"
    "4++dq3Y4y1AIIN9nez6xhKzKWbs4Ce7qEBH/nqaGiZhp9EX5lnNR7pDLfoMb9hpAd9jUCw3g8ntb7oS2pLPsFvCaN4JZdAVGXHWV"
    "F+3wF10zzcoSzmj+LX8YB0nOWLQXhis7gmy4ohFq076k966Papcg0cyj7/Q9nvl/d6uP295/4Q9s0lPZ4KRlUD11NQ/0ADis0HeP"
    "j/zQNzHLFH0ADkf0gNScsRTgbmntfW9MhGWQ5RDAKcsBiiUBFB7v9N2G1zy0FGJZFIfLURbE89533wD/2XGI6PFpW6vKqIg9t0Yr"
    "AEO2dTNizR4F0HWq10DcQauuptrOo7xLd3vd9Q7Z9SDpEP5eJwDRfd3YEeAuzXZPTpPsssr7nqk5FLu3DAAIdmk90etSCCbXnuVx"
    "yLW7E4dalwFoR745Da7rH/EjFGufkj7lm9hhQbI6qjN5HB61glrHK800EqfHZ5ODk5PzQ/h9/Pbs9PXZVVPqd4AY24hYoRyKNbFt"
    "o6UB2zcGJb4BQ88lvjKkHBOVd8hOZJIV9PI/C+l5xkYhnS8JWQQFmCpI1Zwu4F7YYHqdNOFfFWgzeoKWUNvBcCTmhZT4l95R4Wrg"
    "e5i6Z+jLRCnrEzrHKOvRdWSyjhgeCZ4n/TFfoPyA7KoJlxIVJNkNmibtWOOhmyqC+uLxaILN0Toas82K7IRnDlo0631QgybmIr/g"
    "bxwQXQ8i8lN+XtYxBG0crJoym2Jec/GicRoFc/WB9ITLW2dTYYcIfC2zyWxGlXgh59dDBdbzJchgOK7nhfs1oRFpHcRaTmG9Jj7b"
    "JJDAhw472+vTqNzgSx1z9sanZhG6C14ARJ3Z4nthHvSNoHzVvgFZFQPADj5UmNxH4gOb/H7YaIBUI8zrOXzOzQtDZHjcCPZ5scLJ"
    "VOp33pHybl46Q8pHzLT4FHOa3XDAvpMtgw1i82AJOUl7yKhc+8dYj9W8ZN5WUBYb82jNc6LhIFduS26SIBvBOLgVvNmw9eQu9Pdn"
    "yD2sGfr344c6sOXzR+P2yDwQrLOdLPRDsLE4De6xC4xQbYxlro86RnGmCKdrOceH1HRzxE1G5o3uvSiD3yjlDmYeCsIwq9JSnPzz"
    "9MD3izaR4JAvvCev5Au7hk5qE6ISZCaiHGyHj93wAgwI9OtsbQWzKsYmyZImugOxqgl+1RIv5++xqFX6dT893m9d3uh0Uvp+gvOq"
    "NO+z9EAOAy0dyk8e5Y1mObXj1lBkRQMVvKG8dh6B88G2pmH3JTs9g+pIHuOwtLzDVwbNK1HzBJTyTJlkAQFabDHQTAxA8b3/sgzf"
    "l0Kn7uiVrSFaCuLrrIB5JmbtjKTCTE+G6dHPKQJzZ7zFYQarFJMAEmpX0Kd9E3Yw0rkF8F6QoVbpsBapUmH7qSxvpUyb9+3qk5cQ"
    "hNWo8bk4V5AqSnKYB4tXsX2k76r5LjIQOXrmcBiyXda0BcCmC2bSgVmk17RjtAiVQp4v6EEazAsd+gM8VoNpxKfSOWbAGdY7yXeb"
    "JNUVZWSATahfig4+fvz4AYQSUH0tiWFYC7HBT5AR7sCD2H5G8xlcvH31wauAxdZzxbqDoU56IQa8yqsfVvdnGWZlCGF1NKI2NwYx"
    "Ou4lO60ofRFRkUlvppehkU2DrsXTrKwTgaEIpNdACL3a/SRmdXkukW9Yja55yrkzbl88cb54r6WeNESTV9kj6vkNwUhb6i0ZzdVa"
    "g59gBglSBqjorNHqcCQmsTN2I97PB7GibG9uCgrrtdc+9pG+62ehieYGUFgdi2tYbirnmZ+2z6aD07qJvSNkOmMODhAbyJ6FNI9v"
    "Y9aIZg88t4l5x6VvuNhKrXeXZDvubeuAt2oyxWTzjl4xZgL9KH54sSNFMGQAyWv8l7e/2w0knuAR8D9AI1cmqR+JRTDKokLW9hes"
    "R527rHxMJj/OFujkBEOoG1Bp0bykq05NA1qKGy3xVBm9gexdwTqADrJ8naVWPZNq07nBXA7VrdGpP7b5GEk54XvWmtb8x/00UTuu"
    "vMvjKIzwVhTWgxPHMQJg2UAFJ7IwaRA5pU9GGNGQb0xCDPN4PMM0HV7OwhHFMlHyALwl6D5U0rzchTb3t7CwSH8zmWMWyqCk81WW"
    "mtyZDkl2Hw+Y9rSpD1Pn2D+2nlySo2LtBVshb3fonAUsldTGCKe4qhOk6SXFN+KpY6Z4hwhSPQM19LI58UxevCAQd09xjCgNN/Aw"
    "A5pcAfXRARPoqqa0GgFCzcl39xGMDH4ZoHJU3lNO7kVmN5I2aXdWhmRvj4y51GWRw3d7mkIBmFDmjrjfdsc9ckbQYWreLYsWMXRl"
    "o2+h6g0xEZOt4k6Phg1IbJV3e6Gg96SEta6KMNyj3G6YExTMpK7NQN8Ie8KXHTI9QoO96CE0bGRpzRdsa7kOxhu1lkc8gW/0yTtA"
    "Iy9o46l1en78adjZ2z50rAD3kXIQso4jRzAVeFEIGDGv12oX6HPFfdsCZPzm/P3F4aFhIvnvKoLzj0zr04o11Ov+xysOuuYqkKv0"
    "1g4cZGDDNaruuDUASGPK5UoBLfIOzyL93SPkhCJTEPILh0lt/AybmTgicU3niARDY2GsGXPXg+NRaKtOVwjSHzNfshYB6UyHIyM9"
    "OpfVUSWUiIZHokNLVsUzkjmY93HnCEXBOUjmtyeMuwa1q1XBESmBbQRNjNhzdTf6loAuS7qV1EQzNqlLMDUOqjY/sBtP1pTjFtVs"
    "19WwBZ0A5Q78xu5jzq5RrER/YAimCQbpnlyjZzf28MHuHWB3DLePfzfX8MQGBNKu20R27mH04N2xkxH2qU4LY3Ne6XRtQJv1tS7r"
    "GgqacahYR9noExUn/6FA0i3m3qxSYD2rESly8qFu7Q4p9TPm30CVRCdCtELu2T4H1DgHjR0RZ0C8ZvN+uW5VNgCoxo3GRJsEdn1S"
    "6k3g2LTAzZ1WQ9dkb08HPgrICsRJG8BdNjXsqkPjq0b/vqCkUJSzaod+f8e/D/APZgLlCF1KAUrjHrBE1rqU1iDBxEd4Tsas0hSx"
    "hAzISfPIAHLcBAluCC9MbetFpVUKilMtGbfi8sViY57WqgXVZ+7z3y4nKi8zOh12DYVokQ7KA6xjzpVU7wjnEjlSWtRhMmQUOWCP"
    "PhcDnTd8a4MWkwwR6Jal6MBk9aVgLm1j5e94yLoXzw+y6+jfp2osXqPB4poJ2lNZjK5H0xEc+gsyrzmyi/0KrrvWqlWreWtxvWS9"
    "80P+OGpF6oMlwRMYWcPCLIxvB/SRdIfb29vNxyGmx3qf5gE56l03nE5BmPGe8Q7z0l8W4dfZQ9vxF22jXkHjZnvkFrI8ROvQGcw5"
    "in0ddsfD4I2O3e5MMi0GqsLgVdWRvBhvmoZ2XhVtCvv4+AB/r713nJIKG45d88A765u5UtI4Sis97jR1NR27Jq7d3sbpvCaDkWiY"
    "BFof8gWejuPVGeU3Nta/6o/Okx8WIMsXG/r+jrNHYigc2zz/hMHN/zoYi0sdNo+qjp6KsMhX+mTwGXuwTiSYEdGm+R8Hcoa2I9J2"
    "7Tcw7gE8hK0VaNMC2Bptxtf7Jw5Wa6lsXt4G7LGx155PA7UeqaejOhEsKAqdfR85j/SunGEnt+RYLe/HQhynGF4K5gOYAURn5E+r"
    "oIcCU9SiaYb/IyIwJ0rsFJgCzwr0nxSKiNaAbAB20Ur7/yMMmnYZ3mEeTfu/AK7JCUIuCOgVGU8nXfMa21HzqsgzJcmYgKNyXM10"
    "2HkiizAKYhHkaFiwx42deNgzBUmgfuQHPBGaVWCLoM7EnlBYIg2oavovGdozyDzDBMCc0Z7/aQL2+sJMZGvMTh7YpChtzZd1CVpA"
    "U/QqqkLqjIdytkea3dTzv8QIooSpjKzuIit1aDJ1DvOyyyjM8Nvk8kXw9nKhswKJYkZXgVQHQiPNbkHuXCec39XkHEYY6nCWhRUJ"
    "OraFCkvlEVIgU7Od/OohcZo40TT/ZcS9arrZQTrn+xxtVeoDi7K6mMQa2GVJUGixh6KS99ZZY+zNX2YEnUp7UdlaSYPDM/2GS/8/"
    "FLwh0NtWgJIAtqP7Wo2lfjB1b9C1tFT/s46vLNj+B1BLAwQUAAAACADbvoxdt+mzoiAKAAC3IwAADAAAAGVuZGlhbm5lc3MuaMVa"
    "WW/bSBJ+96+oOEBWCmTLsRStd5IYoCXaJqILkhwniwUEHi2TE4ok2E0fs5n/vlXNQ7wk28rDEjZkVld9dXb1YbXfHwD9wNAxmccZ"
    "aN7KD9e6cHwvGWGe5eiexzg/tsHhYLHQuWcWrEJ/DbYQAf+j3b5zuDi+c4QdGcemv27/KYyw/U+922G907MPrGeaeudjx+h0GPt4"
    "8qF7+uGsd2IS+sJmsHJcRshubIMFkYdKQODQSFtkpnHbf/DAYK7/cBzblgLkuRr40kzGpixcO5yjLwRvs5AZT3AX6p5gVgsdYAz8"
    "FZi2Ht6xFggfdO8JAhZyFPANoTue492BDqYfPBGnsBGG+yvxoIcMmS3QOfdNR0c80mf5ZrRmnpDhk25xaJAbh/NE6LAp9VhMd8Hx"
    "pIvpEDxg+PxIQMi4CB2TMFrIZLqRRWakw66zdhINKE5qQ+fOFpxwI45+kLUtWPuWs6JPJp0LIsN1uN0CyyF0IxJI5ESUYWuRN20/"
    "BM5clxAcNF16vDFQ8qAWUhlQZEUSK6n6wcZyKPiDsVpFoYdamSWd9jF2UumfzBREIfaV72JCyUHTx0ojv/gfudzqhn/PpE/STfB8"
    "gSbHplA6gk2OkyFu6+iDwZLYoXKMtJ5zKyQbuMAycDANgR9KpYm7pDd14Ti141qF+eRycavMVNDmMJ1NvmkDdQCHyhzfD1twqy2u"
    "JzcLQI6ZMl78gMklKOMf8FUbD1qgfp/O1PkcJjPQRtOhpiJNG/eHNwNtfAUXKDeeYAVrWLoIupiQQtKboGnqnPBG6qx/ja/KhTbU"
    "Fj9acKktxgR7ibgKTJXZQuvfDJUZTG9m08lcRQsGiDzWxpczVKSO1PHiGBUjDdRv+ALza2U4lO4pN+jAjEwkxf3J9MdMu7pewPVk"
    "OFCRfqGifcrFUI21oWv9oaKNWjBQRsqVKn2bINBMsiUG3l6rkoQqFfzpL7TJmDzpT8aLGb620NfZItEppW+1udoCZabNKTKXswlq"
    "oLii0ETioOhYjYEo5sXUIAu938zVjTkDVRki1pyE88xJbtsHB2+dFfabFSzV8UBTxhTS5fXBWyQ5HitRkTkuKvjMheU6xrF9XqQ5"
    "niDaQfs9DJigQg9cXVBTzXVS0AVW4zqgxiecNZN2tNvQD33OjzIBm+nUCHHKmjgJwiec3zRRlktb58tEKZkvrS8SAZwSrfE51o/W"
    "NWkcIDM7G4DsQWOuhtpFHxpDx4sesW1dzAec5JhbReZPvL0VvTCYoU8C5iFkCzz2gD6udXMy3waPgzbmYruKCkOswrVSZGk+3Osh"
    "DoudbgR6qK+3eJGObWI0cryrW+xpPubwuQA5HLO54luwN6Mp9tx30d4YEv1aHbyNP2ShYPGEzMbWjWtxvrAsWXO0emNdwJu4iK3G"
    "cokzcjFUk2peLpvw7l1++EK72ozJ6r1w7kCVwEkhU4vFOiXcRk7wx0JdTmbYJBLQIgm+fEFK/FLQAb9+wX8OyNVasApUDLSBkAD5"
    "pwxWxipB7UCqgpWwilC7kWosW/LIkzgbyvzbrFsk5VALsDHYRlKZjdSLJJ4b6uL6ZnSR0bc+FTAFl5he93nBl4CNtOm8xrSYXCTm"
    "aFvAptN+BQlpve5LLC2DcZzIZgVOUvcA6/zrpIqFxMcXmFYGs4NAr4BdT6fKHm6OKEBFKEpvRn2dm5XJ+xuVsejP9ymwWjBF+16u"
    "/cmcqC/SULZs3Tv7Wa3Yfu/s6x7J1PrDJuz7bDYghdDL1jx0hMCdQ213lqvPfv25skRkLfp1TbqAs6VPv6JT74arQ9zZrp+Fq7Xx"
    "RT27CF3TtsuNe7ilcQ9fXG113Xu45+SqIsq+PKxv4cOaFj4s6a0iOp2zXgXvEWkv6+R1iHommpt6ygvxahBHS+37Wa/k3fJ7r1sm"
    "kZJd9ZhjxWSXpZFUL/4ir3U3sPX9m2gNIm41zfu98eoQ6/rJ7yHqa6sm2ZK6X66X7PTnb0Sxfs70Z5OLofJvdT/guk7R33tO1yLe"
    "auPOaTGISKIYvn5xKiVZrk83Hp5KQq67cKm7rqGbP5OlicuT6YMeyou1wz4eWnyRnFlyp5g3oHAerYnHlUvdUXKwOyTxbarjA5nP"
    "Bd19sdADPFYJtsbDdsiKONlJKv4kub1PSsnx2+APevChd/A28gqvycktx9Q5LTDRa5Wp1y0w0Wt6+KN7BRkA40mwIxqFVeTJDQBv"
    "JTcEKx2jEIS+icH0wyNPF3RMNCLHFUeOx+GB7kIh8Dl3DFfePmAIPMYseZVn0JVsiAgGM/WIM1jzexMsn3HvH4KuYUNxZDqhGTkC"
    "9JXAM/ZKd1zSm9vI4ulX6nO8pjwybjrfvL/8hitzVkNJrBqPTViST/S6jKSaBhJLjJ3TEqPre3c1fL1uic/xBNJixniTtFxejW/w"
    "WAHnELePDQX3Cd14cyMJI208oc3S+Rc4qzc8dXaZErdaXuRE4lbbi5xF4+sjHZucozQqIE2qoJUfgunq3t0nuDNN+CgTyEFeKTtc"
    "Xq4ikkxBmmjJ8QnWkayLJO9X/T6YNkvm9/87LNhd0Dd2z7z4bh09MfX4RlxetYV0xytw1A+Es3b+oimUTJhkhuDcEGEUzyVyidNF"
    "u4lkl4ygEvrQW4rMw4yAZv1XNtmQiQg7TwNtgvNzLBZ4ByePq1WE9QVEzF4/f8bR5qeDv2uUdE5TJRiHjFCrJMY7kQ+ios7Tbl7X"
    "yUk8Go+dFYfiwdQY+HWQ7/F5NmKM2RB9i9G4MIssTxnhWaPTJ3JdaeLHXp35Za7uyS5z8zKpRDksRb6U65kobESkQBK2ClMW9IRJ"
    "6t4Jm+UikZD+1XLJVCRcGCuZjHRt2CwOHLu5ePDDn3AENi2J1AeBkoOzm8tWzyxsIgFJYv1HAc79uovqZGnwUVrYushg/ZDuVnGG"
    "Gc5dwh8vhjv2f9ls9oRvxw2iti3Ywvd2DJN03DRqWwVJ7xgm6biRFNtHTnrHsJuZhr8FaqyyTI2hytRVHdEqE43dYTB2+2nsdsRI"
    "zbDlH5UxKx2z6led4i6omti8I3Zt0DZpLPNWqZuklXmrVKNWm1GLa2xFWNURrbq87UiRuztF7vO1ti1Fbn2KaH+d7a5vxl/Hk9sx"
    "TNNp3c5N7E/ZTG5XGkS8J5eZph131lzab6Dve7izF9A5PTJoU+D62BPibwIQCG4eU1iJJ7tEaa2IZWKfEnlaI7J/Y5mBG3H6lQ0z"
    "ll3qnKPaBsdF20/EmrRJSwjpGtlsodseewzwPEFfUYjh5RcaDrFTEmC2nN7j8eRLWm/vGyHDARYGuE4tcdcgPpu4BxAb9vfnjXer"
    "ZjNBSVazGrFYJ3GjAmKP07JLdVlTU2oqKUpiRYMZsEzM34VZUi6YQtZ6XZk1y49o1/+6tCVCcb2lCK9NXCxXzhxtFEqZSxVUUic3"
    "FZv44ZzZmTrJ/tLUJUq35q5Od1lVfe5S5GeSV57R6fkUD6jFf0P/D1BLAwQUAAAACADbvoxdIbz1RCQLAADETwAABwAAAGV0Yy5j"
    "cHDtXG1v2zgS/p5fwXaBwE7srUjJL7nEORTYBQ447N6hLXAfAsOQZdlRK9s5W2mcS/Lfb4akJFKiLMl2km6RIC8SOZwZzhtHT63+"
    "Eiy88Hbik/d+5P16/f7ol3jgYh1NgkX06/WlNrYKFjNt7L23DJcrXHrkLRfriNzCqtHUXUf9UUT+swoi/1+rib/64o5D/4p2h2RA"
    "HqwWcVqk3yKUwU+LdFrkDC7sFoH7LlwBAQUKGOjBFVDQztN5BQGf/O+xDNoRK3ucDXJDrl0uAiWdcbFU6NDnCllmGb9HHv1jOQmm"
    "QbyN/vCKcSEPuPapRQh5QGY9vHwAzuxMDKIghz21jkitrwcKCnUt4PHA0FD8ysZtWF28dNAqffupUF/m6gqzYaoz6PKAHkC98S/X"
    "Gi+40tw3TF4IFaxYAytRwJLyW5yZNEJigsQCyf6r76jYBZ9vx+Nw6X1LdiQdjcoYv6nxu7YzyIPKrvx6i1d+C9aRu/D8OIpQfVtE"
    "PK7E4IRbG+zpwH3XSThlGX0Mb67RxUlWSWbojjawaAOrNnihjVnAeKRjtjloaj7fwzkLfyVJhxnIXdWG+zasaPflPOXZ0RPzXARS"
    "OFKMpLBFPrFERDfmwGIVeC7zFEl04DrSWAXU0ZIiHEnRlxTCTj1BITl0lHmWKGkJEUzVwYrrDBCcKZvo6AROTKBuUpm303mFQU9j"
    "0E0l2JJDTMDibUgJsIAzseW84MFSCY6yh7PYxj2ebomATmpKFivQxyA8gmCLAg+CJwwWvh6NXujObxpJcJFFkwcPISs/ul0tyIJc"
    "EIv8HX7+BteXhHU6cIe/4f786MnE3GbA2L25CQPPjfwRPxgautQre9hKgpl2YWieESxWSfWurCE5BZJWrO8VzQ6weAB0a9ZQbORi"
    "CpWrx+9JtHIX6xt35S+iQ+mrsJR2rruDlXuX19+sHigGKoA2+JsN89b6vgwmZOJ7y4k/glaAjnipbaR1DPmfTNzIbaUKnSxvo/Ht"
    "NBZpKHrITx47QtDIg5kLleaygVxBc3J5STpgmEqEjByTXvPpnJAPHwivglzW3XI1WRcpcxJxuoHhNIk5HxM6POfrM4aF48aWM8GU"
    "NFJ6Fu8ev0AXOHWnZBxEZDAgNJlAB2BwDAhfaeFKazPtn+sUNKGgBRQsoWAmCiqlxPJOpapweXFBbL6C9pukbRhnVjPDiiasaMqK"
    "FrCiW1mxhBVLWbECVqyYldjWY7pDDJq8FR9TvQ0ELCVgeQKaiqBGETQVQY0iaCqCZkQ8ET9c+8UhYxlCpqHFjNUkj0kUAWPH5H9t"
    "iTVVl4BlHVPYNbS4S6VQo5T8EkUKNUph6RKWk8KMUvJLFClMlQKVTMtaXry/xrnS5aT9eGVvKOpG6K/XZB3MFtApey7U4Ztg44dQ"
    "dyf+Bh2yNvD8FvN0dJ4dyXO+XPnlPKfLFWngwRIAO+sc/lxA+wd/T09boPbl5QAbgW/iQq0wWllaw2Je066C4bmZZC7Lnf44wMvy"
    "eji8+qpUPPwSBf0q+9gWDNER2aPdAxaoJLCAE6w9hyNs3ozdUXi0sF2Olnp+pR3SvpSplKzkbMu8Z1NcSbumI8DGIwBPMmytdj0I"
    "NJ6rLeeBtuHJSs3pepVckzjbcr7oEmdqftcr+JrE8ZbzSpc4VnO93rmAnljBsQJ2wrb18ZHIO964qo6RzvmiDRhKbSLH4zVKHXf4"
    "uK2PQ/Gigl4bPia2ouaOBddUQSsUXdOJUKHwmkp8SfEtqtl2TpptlJZv1SaibGUemNUGEK3dTW0terfmUOesJ7/omtd+hNkPeWzq"
    "p9HO0IPmSx22zpNmHezAzJ4Ws29PoKHVBHwDI0P10AfrnR05hbeW+NREjW+ipoGBv2ZNK5sYzLoZ5tkszjp5V5R1/6iQdVQJGTW7"
    "RDZOS7JJ8OhwWl/hIdOFWgXr9X6xSu71NeZS8W4mrXpmRkrzWSlljWZhW82Sy1+jWWyFh8E2pka3POWN2tpbtM1lvpLSjsZCsmYZ"
    "BhiIyfNA2sE/5mI/oRqk3f3xsRymyWLc9GM6OkgNAMTJY0PS3jfhKyfq9HSiK2kuaZN9KpZ8rp8YK4olKsqz1LK/cMEaY4kaxwVL"
    "3hUVrJvQXbir6lXLy1atToUOQHDocQ79fM3q+ZmOgjZLy5ORnygCjI93c+Npt6WnbIcnYWkdA8ru9jqmVYZ+Nq1ZLtcLraeXNkf2"
    "GH5Seh1z6dXrlFNgpI7SyvW8ppmJ/mSf2zfT9t0pqL1dtfZ6Jg3yW2fa1ruK41SL9hLjgaOzAh1jBDEVWepJj+j8HINGSWbfY2a3"
    "4gS/J3iqkfvT02xOaYs2gnojqDdYDQLzkrgyxg9NAkxtbMgJacRx1o5Tswk5fS9mWH7GgZkUHYN6gWBiZltZkTOTSJowphmR2ZlE"
    "JK0ucmwSyRLGLCMyO5OIZOUiZX0NknLaWLXIrEXGMUqcXfB0ZL7LYVvKk7CPOHfghmWN/7MDxmUK1AKJ84fCiuCzpw4I6kV/RrBP"
    "LqDgOx8TPJhMFDSRgk+3RYVRdOFF9U8ceWbOhaBnJeCzFPzcrSEw1IMKKNgh0LBDo2KGlCkEhYPFJPgeTG7dEKqwChCnDdKrps8h"
    "UucN4q4Dce+dORWzZt+MOWS2PJWiyS79efBk8Oty7P435pkCXVRSGGHlSpDyQeDkSlDyQWDkShDyQeDj6tCxBhu/FGS8U/GqDRXv"
    "ABPvABHvAA8/DzR8eFh4C9h7dDiEJYeu7HUc8HX8nyXBIVnwpEZJT+3HuQ3z2Nw7XtWOj2NxAxBVp8k6HpAvnz7++fnfHz/9/ueX"
    "0R8fP//z3NxCVYekNTh6Xyh6Hxi6FII+CPxcCj3vCzvvDTmXws37Qs17wcyVIOYXgpc1aLkcVv4BIeW3YneoYlcNzs5D2fvB2IeE"
    "sF8Wvi6Frp8Btt4Bst4bri6Fqp8Hpn4WiHoneLo2NL0DLP3CkPQLw9EvDEXXgqGrIGhG2PknwsxMUPN2mHk7xFwMLxdDy8Ww8jN/"
    "jvY1wbDsy1V44A8Ph4nJNxNMyFiLJN0Fb2JgV3D5TrYx9XCz/i64WfKRRwWH0JJufhtGAWzHX5F32qeZ86GvkA6KoIzcy09qvmTe"
    "gtL0MvW/XQcYhBir0XLRdRon/O0JHD1p4uJmxdAKeUTZelfXaCQmbDaE0SAjDK8nBtDQC+BPFNW4KzpVDXIiwzHEEjJsFn92XDUi"
    "aEoabnjn3q/J2p37xF2TsbtO34xoVtuf0B6OvMINyqAQ25AbKPngr+ttizdUhQd/Bch2W+zITqifYnsZA6V70ljIx4y9461urFWK"
    "M8XjGuT53Q0VtPeE9LfFEJ7EaXzXi1buGXQ1SkzfC8M7UJBZTh9HNtNpPAgNY3k44Ifk/cmeURH3KBjmA25KuG1qIfkWOObA4TYr"
    "jxpqMfuVAgf3p7yTZg4SMRguFzNyp91dq1ETzN2ZHxuETy9u5yL21iMOCtzBPsBkH+I0yRLhc0TjOkOUCAA7QLOJb+Iq/uEsxvfC"
    "Q2N89FD54ZD+XKEskg8h442+aIND6GLcOzkdIA6o9zX5d/iEmYSC2Q/+LG/uBdVIzDfGGyC9b6Epr/nLpE68FNKR2zDfZCivG9Lz"
    "vN/Ym99q+Y39KH5z3zKupufcHybn3P6b7/K+o91qaQd69wvcZ3qEel1vu97qr+TrdAL6j5ExEsx9TdqBqSsVvCj5jz9SvOjVisLc"
    "n3s3943YsYrGLbIO/ucvp3KuWRBfyfOS8CV71fiSvfpbmP2MYaY9h/0I0TZ7i7NXjrP8OflS9cxILo5j+rpB+VYDf+bYrFEEt616"
    "jUj9P1BLAwQUAAAACADbvoxd6rk2gpkAAACgAgAABQAAAGV0Yy5orZKxCgIxEET7fMVCGg3i4dkcetiI4AfYh5DdxMCxgUvy/+Y4"
    "LbQ11c4Ow2OKkcExkoPb46rvQlYZmN6fkIHtVJBgTBkD5/3zIkS9gGQjkqZsDxsbOWUo1R50BrWD1Zgi+2+9RI79ktmefyh9G4pp"
    "1MYMDTjGzm0oOgXPhG1gvhHmv1JCEmNw0CmoAqKDz9J8MTOe1gGC6sQLUEsDBBQAAAAIANu+jF2Sj5W+PAMAAMAFAAAGAAAAZnAx"
    "Ni5odVPNjuI4EL7zFCX60t2KyPYeZrVzS4MBa0MSJWF6+jRyEifxboiRbQYxT79VJmzTh5UQYLvq+yv74WhEdxCgx1rOHlQ7NrKF"
    "dfby5cd29oD/1ShvSzwe6+HUSJi3x5cvIX0t+jnuy7FRLYTPUyU8h7NZ+DwD+kCsajlaCXxstTkIp/Q4nVA1DKoywlxAWWikUT9l"
    "A63RB+idO9qvYdgp15+qRa0P4U4Y4S72V/1LhNS7IJCyl/cYw5WtgRM6MeDwdMfL/0TYXp9HqOSgz4urihvGfdUjLp6ms6U+Xozq"
    "egeP9RP8/tvLH7AWtay0/gct1Yv/qdlIbTolsMQ65U5Ogm6hlHU/6kF3l89d2PEnbLTuBglxvJyYM2kOylrMi4z10sjqAp0Ro5NN"
    "gCFJj1n3wnQyAKdBjBc4SmOxQVdOqFGNHQiokYcqXY8wVrfuLIzE4gaEtbpWAvGIr9H16SBH50cErRqkhUcKcF5MTfMnz9NIMYAa"
    "fbi3IzjjnPTJgZHWGVUTRgDXC0MybseDOqiJAduJ1kdgCfdk0QepDeCg8UbRr/TmjqdqULYPoFGEXmGeAVja9AMLyE2oDVg5DISg"
    "ULp3/CHQ1yALUR4pWTdl5anPPV65T34wq/ZkRmSVjTetMTtP+resHe1QeasHvEpksNb4CMiX/Xp3q0Slf0rv6TrpUTuUfJVC4zh+"
    "zHg6sr1AD5WcskNyTFrc2TKkwTq8BgrHcNTGk052ifdmYXHTsWVQpOvyLcoZ8AKyPP3GV2wF86jA9TyAN15u030JWJFHSfkO6Rqi"
    "5B3+4skqAPY9y1lRQJoD32UxZ7jHk2W8X/FkA6/Yl6T4djg+GgQtUyIk3gmNs4LwdixfbnEZvfKYl+8BrHmZEOwacSPIorzky30c"
    "5ZDt8ywtGCpYIXLCk3WORGzHknKBxLgH7BsuoNhGceztRXs0kJNE/7DS7D3nm20J2zReMdx/Zagveo3ZlQ2tLeOI7wJYRbtow7y3"
    "FIFyXzYJfNsyv4WUEX6WJU8TcrJMkzLHZYBe83Li9N1vvGABRDkvKJl1niID5YpNqcfB1oRdgSjzz6PBElrvC/YhZ8WiGLEKar4v"
    "nmYbzv4FUEsDBBQAAAAIAN2+jF1D5Cxl2gEAABoGAAAPAAAAZnAxNi9iaXRjYXN0cy5onZRfb6pAEMWf3U8xNyQN9KGtf8KLbRMv"
    "15uaWDVq+zqhwHo3oYuR3etD43fvLAhSpE3pAwQGzpmZHydY252/efUhkUHELMFlGHH4u+i6+Huy9kar9QofmEVFIaOzuhFA/iy0"
    "EYNtrFNzOHBxAdUC3N9B76bbvelPHdaxhAxiHUZwG6QqFFLdMyuKyerXyWu+GM+8KT6Pl6vJfIb4QZarrv4ZnQwFZ4ylylciACFj"
    "MyiPE18B3/Z7yHfJK74IldqaNFRQsHfgrTZ6Q7tdpPROgp9i5mbvneFxzJPMe/ozwtHSe6gqEE0nLIW2lqnYkICmUw40+Uxm6/EU"
    "vfnjYjIdLytWgZ8qbbbo94oB0oh1tBSJpCU6nXIpame2HFIt354K//1YR1Q5ZCjgDt5gD4dhaW+qV6f3jjAPdZpljwyoSnKcR8Yt"
    "WRovm38XZfnNHKKaNcSvPL7ESAiRUBbCjxjPkDWBrWDkTRjz1z6jGCb6JaZobt1BLZRUaB/K3K5NKuNEbsyBJ7Vt7sGcfpJLs4g7"
    "+DyX2V6VXB4J1ILpDpqC6Q6+GcysSQa1CGYBum0yDYaW0TRdTTTzlgZsAfkH+SQzQtqcz3N0TYQrOHkTznpA8yu4vqz/2eHymr0D"
    "UEsDBBQAAAAIAN2+jF3TxYWjwA4AAO1VAAALAAAAZnAxNi9mcDE2LmjtHGtz28bxs/QrLvGMC1gEDVDWw8/UVaRGM5GcsZx2ph/K"
    "OQIHEQ0IMDjAlFK1v727e4fDAQRp2U7TSQ3OSBaBu929fe/eJg+WBb9ecJZnodh9kMRZJGJ29kNwOKVf3+0+gAdJJlrPcCFTzyNn"
    "Og2XaSXxx2UPHzL7AXv1kk38IPD3v3d3dx4kWZhWkWAvQllGSVa+aj1b8HL+aveBSAH4Vw30Nz+cXp58P/3L6dur8zeX02kLkIIz"
    "nrcgIaAxgcqiJCZq8VTTi6sTBGMvhc1FkrUX63dfx8vg8PEsKUMuSzmef727u/v40S57xE7y7L0oSsZZcOjBAhanOS+T7Npb5gCQ"
    "ZdViJgqWZOz89PSUzXkae8tChIlM8ozFeQEEjvA17i0EvJIiKwFCno1YmSMKzvYn9wAt4U0q7gt8DJAR+B+zvBTs3VywZLFMxaJ+"
    "z6JcyOwPJaukYDy77SLPl6KghRIhPd6VuC0EXCkqSAVL9idTIBn4Nk2EENMyn8ZLeAakSAffw4uSzV32z90dYOUO0HJ6UwLjWQnE"
    "dPnUe/IyB87g2SRQGDE5T+ISHyKAagkEsiUH0eQxPdFMXOVF9IzQ0WfP8zz8qX/rT+tL/azZdceu2N0pfu4uLtjFhf5158OHtX/d"
    "fQauP+HR2H7A2OTQ2/cRBmjZ5IBZH98LDnAxbbhiHujBNQl8xE7hG3FHc2CWcCkiJm6WeQZyHrGLzoIFz8pESj5iPrz5RRQ5vR4j"
    "7Me7OyFIu2xku2IvmVN/c9mcvXgB5D23xVnwsCTIRJTGkmTLytJeLbB5cj0nPd0grj42bv10xeWrD/M3/nH3iTgaMXU+vrcf9POO"
    "+PESWPiQ/Xh++Q6enTj+zbEmxF1nYi0a0vSOILczlgTso/p8BGc/zhj839AYwAomR55mdnDkTQ471nDYz/EMvvYy/ehMfSymvxUZ"
    "+E7tUBJJXNNsBR4SQ4G56rURTCqU91nwn0SfD9MAEDJPk19ERGbFzmvZJWXCUyM9aS0cMZkvBKJGzGQoh4oKRx3pJUgA9eKABFur"
    "hcvEzxVPwbozoXFlgAtAQxQTEA8Qw1SdAkGMa1oaGiJhqBi1N7zC9ZcYO8o5BybFbCUURwiTtTEyrJ/dtmCMlKOGg9d2b3i5StK0"
    "Zj/qceOyyqrIIBDgVkLUNQVaHoyIHSAJXGqgWiQ5yViMAU05z8FkUsEjXBm42tWtZQkVnQA2pjms0weazmQBSjMFzbwKefZWQCYg"
    "hfPQej0CD2lvdeu9qG1GN9uisJ2qBYr9HVzMc8yJpNi8dzqdVUkKsXIapr84DTKd0ux0lndkesC+aT/y4NEz5jemcR7HGxR7zmXL"
    "IwUHSsA8ihLKKHJgDwTylQQ1VnJCse8HIwLMdeSX1UyC3iIQHdBB4rIJEU+V5is5jyFzqaR2KkkWTzOeTRdc/gQK3biatk8Gg1d+"
    "FpV2s53OedQ5Tq00cM5Lfsly9LEx2u2tuxGXiTE5YCpWiRQt71QLsU06cxyjALUI2R5Ce6LjA3v1ih1Dhs1sN3bcjR0oq3o7GLM/"
    "QsZbUkAW+jfa/Z01tqXEYlj8piZ9VL8pxIInIBRfuZV3OsCLOgcrQFAlmjusnRU5jyhtbsHlYOB26oHJBh2/JVLzdIM8G+q3CxNl"
    "RumMs+eP/TnKzsM/3H6g95SaRR3rkZgH/gQFhVZbiwTYeUUsqhdR1Og4RowixlehzJzEDvB4mNq/qgNMulAbAUDooK1GlZ0DzXdY"
    "k2QghluXzUQIAQazaHasKo1EpBGZZODTg9qH1vwiOmWTZAS+SeCMSCf7ra34uL9QUUJSurQ/Zq+jCK3Ur1P5hnQoMgosAxhXIWOy"
    "7+IiIH4pMslLFXfBz8WiUMGg2YyBoqaezAXro020gFikRO2iRb06pUIFewKsr2YqR2vJMC7yxf3I52GYV/AeURUmbqoqjb2WLbD1"
    "CcCciUQIvhkxa1RHdgizAjkyw5KZIhyTpVgCY2nvwRgSqYwXt+zNW/W25XuQ5eAF2oQbR8HW9LDjCBWOQ4Pj9eW3l2/eKTyNtdhI"
    "WnltGyMZ7BpGfKrQHI2h+qZzKgTb6oy6hCkEYaZld+BnHWOtULy0gyEYrgte13FIF73WWxeXg/hcAGLzD13yv81BwRX/63fTJ/hg"
    "Q6AQaSIwmSQwXppAmgvcY1zKarGkJXyG2VQB2kzp1CKPBMkVVjX9AoRQuy/pIsqNrQVd7JQ6fIhyJUSGyiGu4UD4srP1PS8SPgPL"
    "6GtK0NqejsR7nlZiaEkMLYmhJfEbtSTWUoXtnL2HcrZ522cG7MOG8BF4FH9NI+Ij+hDlKp+uiM97bPV813D1qt1NWA+HxC/IqSbH"
    "tVuULICvE53i3eo0rh8G4QBu8x7/3+fJOmJgV3enNTV3zTEvOmkh8vG+LsUWmI+mcB+x3X06JiUyoB54SFK7a8lrMjEnvhQ3qjlR"
    "QPiCH+q+8OgflSwxHMpuYqp8t0dB08gsEyKilZSOFcDtEuwDUnI7RQ3FWo5qwtyanFCc7SCkmaECuNRprUd560vKCl1N2XkW03ZM"
    "1yjcYereGKiEQJVXkPFrDepZzuMSLDikLIao0TzYmswzZEkhgD6oHZNej197gE50bfI9/yY4Y86C37BlLmUCwV2R5I76wGm0Guga"
    "cZCeINwFSBLlQjltH+wx+ysIKdc5tZKeIgvtlxJqWUdsj50lhQSFWdVK0s6eQeQOIfLoLC6J5tSHckDQqmkex1IgPVCVuwxSnzkm"
    "EpjYw1ZKPmV1fS0AaWS0v1eP2mhRlwgHZGXvhTs25IJMMiR2UaVlskxv+1kFCSa8R04akI0JIP7Jo0eOFwQTqmEK1ftSJABNIe40"
    "1G6AQGzQZYwAgwnhT6waNi4HVkSVQHxbDGhs0KI9dpybPnMSqpx2zotohSa+IvWHIrIqhOK9bQPqLdQOXHE5KZSeYCrLqX0oTWVG"
    "CV6CdTXlyUcHTzysT9OEoyNvpdSKVOVyTCeVWmYoMTsPjrAhAKkpEAQ6WmfPtfE6K3JVXcvCni5o8nf5CoUzUjECcu5cg1MhgZAI"
    "OynXYFUPVWNeFnlUhRZqpR6b8jBLrV/a2cSpryun551r46t3355Y17r67rj9FC+Qg6dPn/rB91B33Vm7/3z544ne9ZUN8+35ybvp"
    "68urc7opVjSqKgAJlCEHZqI1BmN/iaocm/bqprVUMGBpr+4x7WsE3X6zeq02kKb3rOqNdViOygyg7nyCdWfDQhfEZGiwMoa6pGz1"
    "2vv8qO7TbDBx0B+ervitfeOgvcXfqAJXINBKSHmUEgIm0LlGgc/BEjpdf10R9fj8RJXxdZdepyvYQM4zr53jW861c9/SJEW+97Qn"
    "kRx3Mhjrgyik9R0ygUVPJrMlyd6YyKwnmfWvdmLzyXh0GtN8At9bz/OBJZZvWeHlzUJoefDtKqPkpgRuGg2wjJuIR/MfoMBGFI9U"
    "MJg8cZuGcFkk4U90eYYNOjCEogqx/WEh3tR8a7o5vJvOwtM+DTc3CLSVWxFhNU/CuXbgyogRMIV0CUui1gVRfbPXPs3rrTRvaLbI"
    "zbzbn2CVGoCNrzEQO0rqb3MAjwWTI7dma51MrTCGbzCtYHIIlqUu1kKw1muTHNit2KY626IMhFYfKeSVxESwhqlhGNlWmwVaZwvA"
    "UsgD8RLFSJcvFtj8bIwVdSeFeKq6lkp/rLSK0pou6s26BIlczSl12F5lJ8TGKd0TNPkrXKtTgbgj4UBLEsShhQgPVdJEOeD4YE2o"
    "gqoGuluue8qwrGkl34cq2HwtyvoeV4AVQrQWP1cJkKnybUL7AY5siOsLfp2E9ZWHCX5wQhPWW0FPLSeR0YHjzntb8z4cFoMjbLc2"
    "JLjA1gaDFRg9djLPc8hGRUK5dB3nQG2sAgav04kBXLbdkuLACPva9Konqo3g4VIo75Fn5jKaaYi1NY5Jm+umpC79gYSSbs/aa3Vv"
    "V6qmgi4/US+wcMLnEkhI68oA9GhyNFpDDDqsz9yQbZ+naZ57pneOmtAk+20GNZm4Hajv3W3vaE9L3GFVQnrTUiOlREfP1zZq8l7q"
    "vv3uzo7Wihe9ML9ROlTmSoPWtcxlz9pL1hZgu0vfFXT0UdHS39r/nP47+bkPXQ4guo++H/j/7+yb3n3T3CeBWe193fzH3v7/tvKg"
    "JAQVL8liU3zsqeKjfyElxFaZ4veXKR3AWyoVq1TZinEzCP94vdpRMGY4WgTpTcxnMnZiTGdswlrfEQ267Z4mfss6Y3fdJch5Gth9"
    "1I/vZpulOj5piK31Z2fNetAah5a+aE2PBXoF3RrtaFh9CwAEuIwdzaBulKONGOSw9rM5bYQFz3Hv+lEpanRYhit7uIZlpF7u0L+I"
    "cd9tHxrRHZ0oitfivwoBNRD6Z22zr6fpNk7gGTL22hAbp6sG25C6Qwz6jhbOq17hgMPHx2D6xPBTfPTMGrT6hEvY128voNotRZHB"
    "+/fiy5zbBgYMY9vDHelwRzqMbQ9j28PY9jC2/fse2x5GgYdR4GEUeBgFXh8F/q+O6R7+GmO6nzml+/lTuf/7gvCLGtC1S89hPneo"
    "PYfac5jPHeZzh/nc9nxua+xBDQmAjmPy9GsP2W4ZscUqBdCboMgyLCit4grIuRYZjdlheyDz6L+V0nMDOGanOhUpL3DIk9B1Ypl9"
    "TJqHRSrVRK76L2zNmKTO+3BkT9yEOEwALuKMvUCCT5mjcawdm5AaLMjANTrd/mHF1smx9/y7GFRsBvv6phSP/P5xhs+Z4Rvm9oa5"
    "vWFub5jbG+b2hrm9YW5vmNsb5va+tLm9z+kgfmkjfNj+2zLB92kTYx/sn3xgxKx/wYLfTIlmJKBdRxyfnZ2dbIGtR8HMbFMPvG/6"
    "Hj7TW+y7SAXQmmQj4BuH2XrmwqxyGeLdPsY+fxPhgGe6SDLKhyZHuBR+2kCUU3iiB+ca8l60QaixuXXq9Ws9NGcHH72sG24aEPUU"
    "neN0jrXHJuZKoBPRNkzlNZw0QCfmUmGP1fGrh5tx70SemrfbPObmqK3943iEvgdm//ydq1ydukBmjx/Z/9NWNL//AFBLAwQUAAAA"
    "CADbvoxdlrWy3toIAACzKwAACQAAAHB2cnRjLmNwcO1aa2+bSBT9nl8xSqUI/GgMdmNvnWTVdlfbSlW3yqb7kGUhBg82qg0WkA3e"
    "1v997zyAGRiI3W27D62V2DDcc2fuY+YeBh4Fobe+WxB0uv09Tr3Hq9OTR3nTZZIugjB9vLpW2uIgXCptp160jmIFekrCReCGIUkS"
    "2n6SpG4aeMiLwiRFoBO9/fnm9oXl/HT77M13z26+c375/tUPL29nc3SFPgx6aNhDT3posp82It++e/Pi5e3Lmx/f/fCyih6xP4rO"
    "4UG4DkKC1lG4RJsoTqPQCcIFyQyul7VnPSSd7ZSzTRA6i2Bjog8nCD6sLfL9hKTQJfSYrAKfHU7ZdT+KkcGBbvIe2q0pP7rMNeXn"
    "l3BNwLtdk4HpR+j+eIUMw9ihMyZtoo9wmhVnl5fIMk32yxTwvmVoBoidia6vuQATNfhYO8g2OSAm6V0cCtz0ZF847fcoWKAlSZ2U"
    "ZGTtsCgnwmN3EIqJA2oWbur2eFBuqdir0I9QJ4Dv3FlU1LoAWc8FT6zB99aF0TGK5o5pUCWoi0amGFIJwQ9ALnJI4CMDOjhDg2wy"
    "GAzyztklGEz/2n0cgy4QAW9YAyZo+dOa0LIQetIoQweVd2YRFhYOGUGTZdYB1PBBJjTtEVknpGF8QtG4rtuyGpQvS9iwDhs3oHIb"
    "aBJxlCehbGgaNhgiDWeQEWFTGQPcEgPMY4BbY4B5DHBbDDAbv+hLd/kQj2PhcVz3OG7xOBYex3WP42aPY+FxLHlcRg0bUG7psIrH"
    "GyfqPQmWqzRxRni7PX668o63d6G3ctJVHN0tV46/dpd8dRMiKayiCwf+CTRTnbPRnBpQTt+h7XAhHKSJmMRDW0xidrFjUqCZ64Tc"
    "yXXKicOWUtphwAYAP+C+C/jtdnul/uvrK1jPJFhpCffGLKDFoaV2FKog8edTVQ8MzZCvm+iKdqcItboOFmOLxj0oFe/1mXmMuYcZ"
    "Wy2xGkMPyCX7v5BLtC8/WK/FEFhfA9YX+haxijKz53xqDqClb6GnqA9pBd/DaT1EO177A17fdxCp0RR1uzuhsN8PANntBmqgCnjG"
    "I5xxXEYDHKBuS2LJwc3NaB/WQDMsGBA1qH/0sNrz76/mYA0/oHij2tSls+8MTSSQL0LHI9kyK2yNSrum86ApObR1U9J6aEpKdtNQ"
    "TCAQg4Yp6G6368BzU8J51xGLeU6V/Wj2zbxXTiB858+G9jyfEDVi/erN7fc3b/MQjeazIePTHyDw8DfY99AHizFzdshpdn4IrdZ+"
    "z00px/OCjvwVqPbWsePOrAumECD0HBfnYta2J/AO6LEuKLp0VUUVcdcT2l2PA2kDxJMd1HEVbJZjshzDOnQ9PTJfc+CfxFuxloIK"
    "1dPZfAZ65sDI1fYdbd9ValH+4R4N5kBhYG6yYLvenLPIjtrhAwqWVQXLIxXgqgJ8pAK3qsA9XAHW+AAf4wOs8QE+xgdY4wN8jA+w"
    "xgf4EB/sT5rPpPygrLM8o0TShCWv0nZhTk8a0kPGLzX4ZSseK3isweNWvKvgXRXKb7o0UKyYjjWm41bTsWI61piOW03HiulYYzpu"
    "NR0rpmPVdKw1XRBKvpbyVb1aGRKy9h2aZEjk2mheIVlaqlbAdFRuevIgbdUo5dVSWjJpcWIlklU7Q87ODjImqC+Poiip1CVSMDsN"
    "Qudo0tNOP/jIeXxoT8u/2BM+uCf8ST1pHA6Eo0kaARMZNF98qsy3Qwfutg3cPJDz2F+X8zi/ziYF6xmV/IZvRrJDIEIXJRcas8Nm"
    "12k/lC5NSuY0psyJH4JmWxxCf8OcTz0w6N++BFUDnylULT//XFRt8q+kapAgDWQNovA/Xfufrn0RumZr6Nr4CLpma+ja+Ai6Zmvo"
    "2vhAuqahe3xv/QjOZms42/gIzmZrONv4CM5mazjb+EDOpuF8NfsV4lZ/3PXjT789o0s8X4Hpum6P6FIOS3p/ojloqhpU0XNJEXtC"
    "xlHKLxSkPvTQoubX17ROCjVQTsZ559YnHrT1dSP1NRK18thfqKb98T4vXn8DK/4MZfIwGs3ceB+k3goZevqlynpuQiACT2uLlQ6M"
    "rjSLIttOm/EshRI4mM9LBOR9ccGa0422Qvh5k/DzUtiiZNGuL6Q4Ju77qcYO+3PYAdmdaYfGL6h2QHo2CN+UwkfbMfxHxuNES5m+"
    "lNNg1T3X9Dg6yI1qcf3b7i2/7v3l173H/JT7zAfvNb/s/aZcbKHc0rV2QbxoQRz27ov+TlN6CeReOVtJt5mdYOMuSU8qXUFCb16V"
    "90XwPS0wrF3s/YtkZlfDu42D15H3PnEyWc64BzPHzAzqmnv+tOK8CUsrjbFqFwIRpbeOokCC0HdVmmGXV2rH36qXn1a0Fk/mDEXs"
    "DKnnffpOC/r4UWneVcR2XEyuZufnJAP6HYoYeCs37iASx1HsbBLpMRnI5Y1g0Gm6InScmMQo8pEwFI6ICyU0CRYEbe5AHSbIRdvo"
    "novZp6U+8fZM8RhHSzH4s1TBMYzqVXPjrqFjIwn+IJFfuWwq4ZFedpF1XqE3716//gzu2JBNFO8QGw+QsShEvhusyeIhg9n2jdGp"
    "Pzf2YYkwqzOrvn9jFrWsSHz9M2hIK/2LDlN5HNWNpANHwQSUDSS+eVQbm26jCkame2Y3lTdky7VFPH6uvi4mbZ+WQRfbqAt6zzmR"
    "g1x7N2vRQ2dlXtDlb6oRlmPTCBGBlXfSfBJTf0y1KU4TRuj4Zi6tIdsIZvVsCD6lR7sZfd5bMRrvuNV4p5gNiwY0qSSZ62DPcSkK"
    "YOqywxYGiARmB9MKzuK4arNdqqupgnLF1XVlddLYM07tBWnHmWpCRpto8DIavFGVfnPncHMyjTlZbk6mmlNiuUmZ7pJdqq2pFGZl"
    "qlmqafn2m9h9yzff2N6bfueNw4Qr8o03vu/m6UA8SYq88eiA5WRU3tTkRnlZkUneDg7VEmVWtt9060D+5qCiHGc9CHJNHay9k540"
    "xJ6YBtW7/2i74xCHXy/0AWUAnoDv2Q4svwZ3c5QsNG0A+DEh0tquvqNp0dcz/wRQSwMEFAAAAAgA276MXS1AgQflAAAA8wEAAAcA"
    "AABwdnJ0Yy5odVHLasMwELzrKxZ8SU1pILmUpuSSS3MLJfRSinD0BiEZedUHpf/eFcE2Kq5OM/uYGUmN00EqDaeX5/OBP7GGiAtq"
    "4qxxQfgsFTwOKF3AO7tnDL96VbYGTFkgfDOgk6l7zxHSrqKmppeadjv2czU7q0/lD9FH2l82oJVRvEAzw8sMlwSPAf/T/DNZ1pfK"
    "s0EJ/aGcsfi63bzNl9luqNHnICxHm2I2lmvfmTrNMehISUpOqUSUivfvCcVKxDDg9CbtLVwLPgZT48lpmqHCDUk2KkinYd0CAYga"
    "xm8zuUvyYfxPaNfsF1BLAwQUAAAACAAFAI1dSpHuR/ABAADmBQAADwAAAHVuaXR5Y3J1bmNoLmNwcKVU226cMBB9Xr7CTaQKHLRV"
    "k5dq2+xLviFPVWWxtlmsgI3MENhW+feODd5l2UtS9QUxnjlnzlzsW6V52QpJblqtYMdtq3mxLG6i2+D40YBQGpbFenKWlVtjFRTV"
    "5HDK8IVbzYTkpqodWbQxpiTez4YA1uo64y+slK+yjLnRDZAW03xjQInIIEu9+XDPwJusUb/l5MzjmNJC9il5NUpQSqyEQ4Q3PSoh"
    "f6LFqE2L1cpJA9lDayUS5Iag4X++RwuVk/jTcaxgWySaAuJB30TW50CRJNECsy0wd2s1ybOykUj7Fs0ViNAALN1xk/pp/HkkFyI3"
    "cqv0PHcSRAf8ZQFDk131Q49IpwQUmA8HvFpVWR9/fU73zVhWbPCv19Nmu3wnRIVU2wKuMI0BH6DalIa/NKyfk8WDmDvykDia+2vg"
    "3Ql4zH8dbU3HagXctWQvg5Jz27DZgWxYLS0TPVouOJ6UmxtbZXA2CRjISpZnXPrxYapDWrovAJEUJ4heLbtwL37OsL/GqEA0c1/a"
    "5qOLF7YmHS7PjCI9iEuPJjcu2QVqqcWe2DXhdBk/ihyBYFvEvZ15Rfx1/OfXg5JuamBx+E9JXsH7b4X6n1dCJQmZNcNxdQmhnZug"
    "CrdudBToKIJjWOLR47VS/KI3RvWJDxkW77RxfwFQSwMEFAAAAAgABQCNXeqZPIqPAAAABgEAAA0AAAB1bml0eWNydW5jaC5olY07"
    "DsIwEER7n2KlNMSKKKBBCuIqK2NvyApnHSXr8Dk9kRtS0NDNG73RVOPkboODJJ6MqVh8zIHgPGtg0X1/MeaaUoQsrC/0UxbfY5bR"
    "+TtGWijufJJZIa/2CdVCcOqagscDakGc+U2bruyQJdCzgSVxsBYm0q9RsKzq9sc9S5f+v7Xw2ELfwJotdIPW7QdQSwMEFAAAAAgA"
    "dL+MXRxAbgQqUwAAoL4BABgAAAB1bml0eWNydW5jaC9jcm5fZGVjb21wLmjtfWl3Gzey6Hf9CjhznsKWKJmk1oiScuQto/u8ZCxp"
    "rud6dHmaZIvqmFu6SS0zUX77qyrsaPRCSbaTN86da7GBQqFQKAAFoFD19Cl7FQ+jPdZLxp1+1JuMpuuXbI29CtMZe/7+7drhiw+n"
    "PTaLbmbzJGKzJBynvUk/SthlFOKfCyjNhnE3CZPbpadP2fPJ9DaJB5czVusFrNVoNtbgn232Pu5dhkmf/RQN+0kEH3X2X8k6C8d9"
    "9iweT0ZxOGSvXz9HFCdRZKB5O5nFvYgAh/BjnMLvGZtdRiyCpMkF/IxTImMdCmP5U0xI4/EAKDOp7E3GszAep2wlHA5XeFFM7Uds"
    "HPWiNIUmsNmEzcfTsPeJrUPzqWCKiUl4zYAVY9aNZynWxI5nrD+BzLfvTlk/mhI1Y44yGTPkZAI4Y0gT7JH0QYuA4UQl/C+UpGJV"
    "dZbOoKVr4XAyBiasrsqy7PoSeIbw2IpkMhxGfda9permwBLRmAvImFwDPjYKe8lkD6tj7PgCu/JF5/jt89dnL1526OOviIzTfhGP"
    "o36dEAh+IWnj3nDej/qS6uPRdJIAcbM9xIfNi4dY0XU8u2SDXq/OuhFLUUjSWRL3ZiwcxiE2DZH14zTsAsl7bO1iPFnjEGsSYukv"
    "8cUYyPBRufQXTp83j+jidAoBvkhBfGuT8ZB6sptQ/WOWTkYR60JlPRLqJBqGM2Dg7HYKHYiiBRTNeyjiabAO5Aic32mk3y3p5P10"
    "1od+Wb88tNPiCU+6wLZ0/vv47UbLABhFowkIAUKArMQXdtkwGdj4xtH1IWPQwHEUQTdA1yZsOgx70SgazyDxus46ozT+F8hMJ7qZ"
    "QiOAHSss6sczgn0T9tgyex2P5zds5SmyCgjoTW9Bzm6ManrYF+PB4dKc+mocjqIUxB97sd9mxOERDJdJrwNihn3YwToFkgspPLVO"
    "5+jnn1+/7HQCs8VU8Cn/Q60TfakwaoQiCX8Df4ZplMHj4W0+Os4axWn+B9kDfY0sQo5YkvX+5cnp++Pnp6zTASEg+VxS1b05ed75"
    "+8v3S3+ZJuFgFLLrMBkDt2pCrNke22y2dgLqLpHHnmPSHg5XqA5mAZjfoJvklMAHMg72maRO1kbkvHj595ev1bjg7cV/354qss1E"
    "1rjZajS0YPFiHOD1y6O3nSPA+QZ+qNLePKu4An377s3x2zdHHzJy+x3MNP3JNY4OajoNO5S94/RF1J0PBlHyMzQY5LUW1BklPUui"
    "8BN+4aB7N59N5zNKPyEpPKoFihtPjZWp36GRun65pOVzPo5nt5jH/r1ErKQZYB6PZ7usd3b89nS3A2SzA9Zo5+YffcD8m1evziQM"
    "5sNqRQDNbReDm6vKOxg2WhwGOOzBYOYaGAQWAcjpNJqx1mzttj2ZhAFEzchDEk361zZaO9u7fgAqjvkmAqTQJL+21mpu7mzubmxv"
    "7oBy0Az8sIRLQ0JbovF8xKLnwyhM2L9Zj/+4U42U3Dgez57BskqUIAtm0WiKMzTbx37HPmenh0t8jsY6O6CHIPy/lxijKgD3G5jm"
    "D7RU7O3pFtQBTPzXexPe+MGOPphgJ/EApjWAhDojpPjOIstDzD52ymE5SbuVKNqtQlApPc3tCgRxMSmliAvLg0naaB3+sbptntdv"
    "jeL6zwp76SKEJawST+a5/VSBgIJOWYwCf7dUoKCgD0wKZLVAyOyWZnP2b0y+4ypOdlZ3FwCkH5aWUe4asNSdTIYcNk5BaePrT2cq"
    "F6D20tUk7nMAyu10+VpkZkxoRRL5XDOqicUDdi8rbArQSFgIuiIoHbeoW1LBME2jZLbem04NbDzRRvDyZlpnVsor0vvn45TzDZTq"
    "yKLpIoyH98NRnbuC/DzePk6TpILz9sXLZ2c/2erX0cnJy/entZuA1WpYW9AATWCuNwU8/6Tz8u3Rs9cvX0gV0YMClWHAQkhqtSdP"
    "eELAfvuN1UzhNVrzFwQBNbrz6hhVWPz1+vgtKrN11ggCXzUmJVxf0TyCYdWLbBa9Gs3q7CrsDGNIA1U/tXo4r8D6+vpCvXgZDadR"
    "kq8m6VQBCWmFSy3skzqTKV9nL5IYlWcaZRMoHM4myZMDQfXpMruRMgC/bwOYQ5II9lNjVntSg3njANKCNrvLQXRYAc8t22c3BTj2"
    "qxHD0RTRUrVR+7JNd7kqSzxG2WenKxwNMrV2itMIsVQgg70cq8FWYBb3Or0wne2jZKwc1lBqT2H29COvM/X7LL8iSf/ZMkxV8ax6"
    "vTUCz639UIivrKwTJkl4K6oUat2Y1wZpv8JqMGWrbNxGnsMGodaG7ycH7Nc2W12dBrR6PAYbKhDl5cij0FjKMtFJRGQ/yojDdO3w"
    "99PaoggegfNmxe5kI2aKBWYhrlXkTkKFE07aC4dhIvQDQx15NQwHpkbBGO8EZnIkM8Qk8TDbq6ypGPml5Y2RL+TEi67Oc8uR5vWT"
    "B6sABbhxPmJXgDQelTMtL11OlQOpiLor26cZfbl/unLo60+ppZd2h2jiKBqlETG9UWd4wDO5gMygWpdSE6GhsjdXpkABfizQdxk2"
    "5VDEVip2HYD+u2oXrciqqQzy31JMXrx8hUrLs7Pj16ed47ed03/8/LL2IWD3+O+fQJGxZ2CP998/qa0Z+fgA4vEImPME7DEwF0rX"
    "hwIB/UDy+RDMcir6oKcifpaLFS1jUqaycsxCrD5UEukPSqLzMSup/kBC/Yh8dkbCB2sgVMWM4yV/nKAGGBTko1pelK/2OmWA6eUk"
    "mVXCVAoJLKiEqARuOBkPKuEpA4R6tjcLMZVCXAwnYSGx/cm8O4zKmsMkmLWH9IEviQvHPXY5m033nj6Nkn44jtcnyeDpFHDEvRAP"
    "79Onvfkva61GY3Otsb0+7V+UrH3deHYdp1FnNLmiC4IiXeaOHym8oKk8JXWW/Y2FqUTCBJJ1/3R/fPrfxycvO2/e/R33o7W/BdVn"
    "b2Mydgje/5s1IVeeW+VAQ40wmYzYbZgOY6UR0nXk84SuqAYTfq/6bDJJZ206UxmmE1BRocPwVAUvI/H+81Q0JMVN2ie88vx7CF16"
    "NZkkfX4r/F+TdD6bxaCiIuuwt3EMstrybZR2ZsHH5nnbzRlPMKN1bqkwvWGYpriJoHKMPjtQ8QwFm53t7a0EbR84IjOhxa7dhTQO"
    "sNMOTzKk4iocAjcPYHPBJ1yNb//0sNaA7QVsoUUeb1eQPd70HZannekE6I8SX22WDFbE4+pyEpd54mrf2Z50fn73onYasE6H0PTh"
    "9wL7CViPCg+mVgQYXQIS/6A/+MUo/4AV7ojO6/jV4AF7e/b6tTiAEYWTiJfmSVNZshxNnZ8dyHHO2WAf3yVRJPFChkDMScYPI6/8"
    "EAFLwR60pvZ3qMOa+1HonJrLDlRJA9ALoER8wWpPxK5PnAJgK6Bq9e3fM5XuSU3q3I3TlyRV7scWIVjoFVIJmo84zUQBfvGtP0j7"
    "AWtS/XRnwDfXZot4st0qGgJvYLU5ev363XP49/int29evj2FPblqMOpWUI1u9q/+ZgsmJhENxClka07+Cgjz6goE05xivL10evFx"
    "rXkOmIGKdilkCyF/J1CALdy9QqPaurumFU82xBH9MJpFxukIMkb8ZP69LuXoMcdT7hau09gSe2q2Li65TJQxlhNmnlFjueVlRn9h"
    "Xv+9jOEB70FWuCsnZjs88CLeJbxsrUheBOOqT9Lh7LLCuTOCqft6UvZY720UJsPb4/EFDlycQpvrjWh1Y+dCXRMLwBfR4HTyPsSr"
    "pcZ6o7mzubXR+qG11bpo23AAcjoBYIDb2llv/bC1s/PDVhPRRTfAjLHsvUEHtJ5RmH5KP26QLgBN+gcoGsfs03hyjRoILI6ghc+H"
    "fTZNJl2Y4W/RyGmKazcoIkl0AWyfzHAJJNVGqJDX19fr6SyahuPJ1TSkE/neZPQUIKOUdEcA/a95iuZj4+9nZL4FdY3Qemw8Ga+l"
    "MQhrBMIB3915PJytxbAvIwOIJyVTGhsBD0fzUe2UhXX47FrnvbWQ7WPSjyxke6xbYYrM4MN/ehZSCSH/Alw3gA1rUAl9eFNI7uGi"
    "5Dr4POQKCPl3IXJBKRtNATmpPIh7OLnGP5fx4NImnStF+wiADYA/0ISaSD4UBX6kv5BByZUoSH+dh0kkSbDq5LhX+F/CJUqRgkKK"
    "13WUdCYXnZZc6W4sBDc0JdXgD4N/1ljzjGudjTNOmtTpv/tr2PuEl0cvoiFaaH4nK4rJLu1mhjWpOoAcXgv8WFtr8x/stwP6c3jI"
    "mtvZtN1s0mY2qeVB1rb4AUtiU5L+nlJT2lfMJjPIhAmzC2rx5IJMOqWZHWxJojHZhF6ty4aJplAxnDNS1TjeNPE15IY+DG01cQBf"
    "QU8D88TCAV+HB5xCxoarq3yOVeQOzS5DhDibTZLOcDJoxVSfWZu3rub96+pF8bCoKpOWK6Wn1IZ4kyCtdwKSHySk1jxj+yD8oMmZ"
    "FJi130mJ0kvIfBYPq9xdElzuRYK5qP8rSiadSfeXCI9alxn84s0SJ1zLkGAecmF+1dsXQo2Wx6QnvHMwY4KJeYUgquJOr8Mp0juM"
    "LmZ1VKPJEFro0bSzr2EWdQP+QBUEIYjHZDN9QFBmLxPieHwVJbNOd34hNx3P5hfq8A9p1d2+m1XYle4ApbiqYSlDl+HwQm6N6I8c"
    "kHTtJIBiklv4s6/h4XN1lUsKNX36MT6vs+lHQoLzEPwTn3Pu2aeDwh4PSzW3a+LLntXcBjS3D3GOA/HcDdhvONPhhMP7Josc2QLI"
    "N3KmTIGptUmoFNpl1rhpNF69asB/ModqETk8T1cP5XnrpD3cZDSdgyIKi1RnFE/VdHMd92eXqr8uIxILn4EAjpAFlLcrGCCTJHfo"
    "SdOdIZkewxTI4fmsTnI06kzbeh4c8V41E3ohYAWMJDXyMIZksrbCByiePEVJIAXzRYoGE/z3SdKrGxo3Fz2+qo17sHNPI4Vfcgq0"
    "EdrYyXSxTR8kk+vOJYAofKJRHb7RN0lh0/cRbOBgpAbiUKPEGHg6Ty+DSibCD7AR9s8e/DhJdMse4weXerMgzDj2OcD+6SGjExwO"
    "tmf0CN6OzbgVRNtIFvt5YVvQ8YEIjYRuc6z0ZVSTowTW1MiDclmg9MLgzMrPnAqIURC4Jom5jppZC4RN2h6KZ43OfLSZGpfRWsNK"
    "UlJkJ3PrcjTDivo1OjLjk8Bdtk5OHP+ABQeUjeSzk8HYCj2BOeD1tf2UmZP856cIRBixUG0uQb/L/pE7ajQKrmkwfNMhtkbD+FNE"
    "73vW8dEMvvuBKtfZsznMRje9aEpH8zBsE/YL7qeQEhxW6bz3iV1PkjRa19XyCQD2wRbVgZAnZdljt4pf4VoHBUiti+PfTjF5tNq2"
    "Gk4UwECNB2OvoAh+oGbFO/SALVsiJEjEI0ax00dY3T1Yggqs817U5USfcoUQTedEXQb3xTedP2XnVRNtnTcuCJQoCMJ4myn1TtNn"
    "2QEc7u3R/YEsK+4xQRDrinTjJ6kAK/qkzNeCU75cAM/FMqSPaU756sE0WxSAq5SYNaJ+ckhqytqabqTvtBHqXV2tsxWsBXQYq+0j"
    "qQxZqJeWMj3pG6/LyhztoEhWhDTxtLaJmuYEF7fiSjcaxGOf8E+5xBsgbqYHG6xNXlyw/5IMFUg5ZC6MM1bIWDiL+YmJ1FHWUM49"
    "pOTBK/n2lFE6i6/Run8+nisxUkgyB36o74oxafUSMACUXbk9k9v8HOT3Q+sh/SKZoEV0LrV5KBseSiWuxbF4COuGvU/3oEuMNNgq"
    "eAgUOB+AzbcC1MzZGkoFajpypzvnpJamN6tq87wWMclUHBwH4vDfXJvlzt9emnWqmn68K5LTIhpnaCKfXEXqAsRQnM1mepYFW8e2"
    "lwV7USib9iQhOIANOvSmVLKaWPDkIJPL82WqHhhq/i7vGLSTFOVlH4EYqIok063Vx6n20OiSwAAq5CCvUOGAVVy2c5U1A2Od9a+1"
    "Rqf72ulezJiTrlHrmiuVCqUSOwlryVlZn+K2qEODUE+d8rjEHpBPkDI008eDGerAaaC/D4krmvRAXYoYcnF44OV/Du81k+v83raC"
    "RpPLXYev2Ma2oQfgEVjp0o/Ty3Qy7ZTPWU7DdVP5Nz9pLZL62rKe686V4uKhJx7TGwm5DI37kTaK99gcOwsUgrP9A1u2+MWqPU/I"
    "qyvzRGmSxAMpeyND8sQ0obpvHFiltdbHu0SjWZNnolpn5LtIdY2KBQNuL+297uvMJnQ8gGqdgZbaKYrkHHcZhfmBl+oyk2GkUtJY"
    "BNnfZ2Tj5YzLFQRZWwPMpHbKrhbyKVou9FytGEObqhD5CKStrhJp/Mw3R6hAu0nVPJ/OwmRWLEc1gqGutqRpIXGyu0/N7wZuUcra"
    "UeBFPQJYgtPBVyMHHGrV6toCOVT1iGrE0T0heXKg8AYeZtL2ou2fgdyrYIGmrtsjm3rAnwEU9wZJiewDniMGfTMoKK2vy12p4ZPy"
    "lF8PTFFyMtO4rmoqBMy7lKgtkbsnSi5TW2u0VQXIzuyI3emdFnXfhFq6hdXKI+xlR1Ou4fEqp3XLyEOiPjA0OEeZ8EhO25PJpVNU"
    "ogHcUa22s85WVoyZmhAsJEhIWwVl426R1V89zirrMWuk4vGtnPfD2eXenrplFqur0aP5U79nLIpxKwRQ1OLCOcw1xyqtDyDCEhcX"
    "6hVep2BioGVHjlvxRRzOnI+4KG0RXRHZhNpWIUZS09XcUH2gL5K85wZ0Q7C3RwD22YsYjTaAUGnMoyUfmN4JSFCliknCpkl8Fc6i"
    "PX4csMC9gTjxd47nlixTV3Uk/rdDbdkap+Z9RdGTIvqnKjZ5mP43cZjOCh633BGd4naJesa8aDCuPDr407z3EAmuZRozBN01qVPF"
    "ArVicdE25J+KrkpzL3PBy2CTVAXOooUYnhwYA0HKfPaYDC1Y+YUOCbPSFkh7ES/PyseLZ3K59/WPtavN2Ei5F13ABjxMC9YOsxVa"
    "s2W2WuPCSS0EdatMLWdxoY2PljYnwzXXtrNts1s0NMFTBLZniV1g7hmcowI5nefthLwzf6U7sslUe3gR1lg0IHgzuQH1Qm+exYRS"
    "wTUMd20lrD7xIoAnyIVJDMJwFqrx1ocPtchUougy6n1K5/n2ygDZS3rNbdjcodCNpWOnFK1FWXd+cYGGNWvkWEzahoVjFvZ6IJQJ"
    "PUVgM/4YwPZIcwyVPH//HH6SbiGTqS6rgeaN/zAa15kGZQcGnoU6oTcZFtwfe6ZUvOGejPHiFZOUlTnh6fw6DxGlgnB9vSx53Ezw"
    "QQVDAC0A7TTuykK7BJLJ5M5Cu/Hg83SOv5ACwrJ+VpayrkjKyXMcsUjylI+Pe5M3L6NvAf75KDx7OIkZ/yP35aDpN8bgIPdR8iAO"
    "FtK3AAd9FJ49nESyfF2QQoOrn5uD/DnWF6TvwbYarUYzY6sBaXtooUsuGtGXJS5gYzLVgHm6D8VwbhtGaSq0xacwC07GX8EkxJ5e"
    "DRcJ0zCBP7DsinmXG47oriswHtFA+y56B6tQiIW+a2cKG1on8cpUyFzpIc2GngVaCsmV5yoYi1/BhsiDAkQos2H3g1k7c47x0Asa"
    "3lTCGN60vZRLlTZrhmPz1/w0DWEcHhqftrlM/rB0VuEM9aTyy13N2/noOeSjncmm2NGQeAvmc4mnn8q0wG5G0vanD3LSuznpoWCf"
    "2vjbzPqoKD3Xey910SiZUcua8BiZ3GOdtpNJ0PCFDejfLv0bwr9FGITaqRIyxkCJMKlICDH/PSD0/HeXKuG/w8KqHDm4dccjC4fT"
    "y5COur0yLDswmtWgLAEH7crVJeg51kkbJBFqlk5ql4zm700bVSQwc1QOqZ55kNjXyZ0NebY7J1bpzn0/Zi9CT9fzSVAKAEmAmTQI"
    "SBDMpG5A8mAmhYHHDC17QZ3om+GB/tnVP0P509/hWUuUrFQbVYlG6QpFk3S1okG6ctGcAvOVz9i1Rc27Ty8brLB7WXPE7mrNGLu/"
    "NX/sTq9i5aMbR9bojzNB3CpSbiURzoGRs54ouEFFuG5FuLAETk8MD2LUF5naynjIOQ6kBBWZyQsQnUFFvvIi2IigIod5Cc7nxRnd"
    "GU8IQScZdMPPwfWqzEW2VuMq52c1dnb5a67PKKkmAx/Gvz8Mp7yttx9kuI0CPuCJKyI1jQpztHqPMyYfwvCmEkJQ6j0IlY0xFkk7"
    "YYLeyHGLW4KO74NdQ0NLr13Y3FCpwTaDe1l7Q7umhYwPSyvJF2FVq6okI6AXVarlmwCosNKUdaGshqoON14uq/kMlc9TI/FSUpxj"
    "X6EIN948VaKeX4MSLfuO5lHr0XupIf17Cf8uOiN7t+TDTG98zbZBwwpbZTzwfP78+D3bbjTZcD4KGXVcnM4wZgJFquANF/eW7396"
    "1jmddP4RGO8EPJMCYnLMUj2vy1zSa80ftn7YOmMrMLmuso3dzZ0GfgzgY2dzp4m/u5iBvtkD/hT2LPC16P3L52yn8QM1qJzQThL1"
    "APo+9G78sLEr6d3c3t3+QdK7udP6waL3LEuwY4hND5X7nX6Mh1Xau60pduJWTupJZIHnI5rLh3j6nLA11gN1Gu/vzfQBpQ8y6V1K"
    "72I6X23ZjzZASACgMuyxht/sBBbZTgTAw9TTiowhg3wamKBBAN7MJ9xIYCC/B/y7K7+7FY1dHrtW+g7ldxhUst8oJKLaxGCd1tH0"
    "wC0Y8GfmQM28iVQHck94MUE5lSu23PSll+12V0u3uznN3Vx0/hMrDAKuis1w7x7TuCR87WsQvvYIhK8c5J4LfwaKVwD7PQl9+gUI"
    "RZCn7GohCmkNSK/jf/0Ln6XJF8vquvdW/fqX+nWdr0TWbthvsOn/jf0L/v8aTT43HS3POB/7eAPLdO/jLf37L/r3+jwzpQh32wbF"
    "arT5NKzL1Kdj0bQjjcYUoiRK58NZDcooIjGBrdIkYdHNc6rTtva5aFt7OG0rebTlCWgFslYO5BWFnyhBTVb81Pj4DEQ9fShRK5kx"
    "u3AHJotyytaJzA0rH+tkWFsr0YJMu1x9aitNOOJRjJelUrXR1zR7sLiqjzVhvJudoJp8giI81iRlrM7wBys3VmdJTGy1XhiY5zde"
    "bK7/RI0/fFjj6Twem04X9Jvcvyk3tltoxcACfNGo1WgRCPiim3PRCSsH1VTzH13kFyymf2MB+je+Lv32uYwxlEfhp6jTHZoPbLLL"
    "WYOctzTqeWe3Fau5voxnUUE1fux5tS6aLr24tWkz6d70L2ir5zMyMK5bfvV6fTdNBuoAwx7iBN5Fxt8b3N2jWHbe51nl3rXdEkF1"
    "v/9eOky32+jCr9xjvJ8LbFrV0X9lMsjKJ2NDwH0AoY/N2aFpWjDfbfugyfQsCx2j068c5D74eQ48ke1Bv9HKRY/w0p7LrCGnCM1C"
    "dSbMq4wCF15wbudUZ9LeySjQX8Sesn+TH4uJRg8AdDAaVsjXyd6LD6fH46twGPcpUmBdnCBhevNp84iN0D1GOJ1i+L2LOElnT0Sp"
    "Zl3+OKJC+HNDpm2pHyrzbefDP+qEmzuTilA5gokhvkK3akyZRh2dHgOnN7Yb36cMSsnC//jAqLAFR7KmmiXtm1LVsmfDSe/TyWVM"
    "nq5aZ3Urmb8S4Q7HbGDVnuaz21mU/hwllAfQuwrH1ls3r7l9pgueREOySxbBCXXdKufv6PUmtSiwSmUKvAlTrMaHBF1dqbq3nLo3"
    "NM0FdW/56t7y1L3lqXvpLuNxE4iEleQ1zCYhh0RK1huux02EA/nLgDYBFNZyXiJTZCsDv+NFvVWAmpfggadJIFHcTpsUrplGH0tF"
    "Q4XaBkIaUkAyGAnksmhd2qFrg+pdNsAh2MRHfRz0o6e/zrP1blG9XB29f71bTr1bpfU2Jeb8JiNh3EVkjUYujxnttjMo4sZFMhkt"
    "yg9BVz5LCujaqkTXVoYuD7+8hdP4pkOEdYRjPLKsz0HhxUAe2KrjkDoScbNLE45yt8egCZNrbklPnul1OnoJNTJsmzw14HEek7Z5"
    "uqxkefoxA3zeLjYcEnck2tMh6e3mBcUpeciFLfXlpJ+iL5r5iFzZAtI1Hu0aFocpDybOXr9kXaiWod/+ZN27P1QM8F9emBxqnKP3"
    "PDOleU7e93JvJOjFh+JkXg0Gr2UVRlJuHfy5ndUE+a5CstOh3uNa8bDWIweBr14pzwFW87xFoIx2LShKeikz2p4lzW52NdpsvtyL"
    "OKNrpKB6ji0Ljyhhp3zGrzJu+W/7jLJmDoHbcyQHCq1kF+oAicys1LncLCBX/VKub8uJ5q5Tw6Fqgny3bdK+DLvn32tZbQJEMq9N"
    "2gWFiei3A1FZfkF3hytEBrTRT0KI3D0U7AGW+ae418OdYKQfL3bjMOWRqvnwyUUs4BNVcqBxVEGtcVvEgRLtVCKqjcT7JT9ueTTV"
    "2tqy6CZJyKDcaC1rwpc15ctIelmdFu3G0KCVgsOnGzWrUdJTphzRmNewP5sutz1YN++JFdYAejdK2wvyxEiL+pjRZhP99cGKks68"
    "2i7G6VkvpexehJVIQDTuE61S0uR3Wme2l5NF5EFkWxUox63DifbaGgt3okVBfLSCEFhaw4ahNRg6wBHSJBWAXVsBIHo/2lB85Vdz"
    "GYGUTGRoaWeLKjO7LB+FWYjP45Wav+Fr/pZHaVK8rqAbbX8p3civ2nAm5Sgeuh1Z/2iuBlMRUY7/stQip8TCy3whqRYTk1b/wh+X"
    "6CGPUXezvG6DcapcJ0w716CE+lz+WQ0j5c+qjrw7tzOolRwp1D5XKh63SGzD9T6nRZKDrLCWIMSTg46rJFFfRrEyL18k3o68DgG4"
    "FbaJhjY31i1NN54pGKfQSvbQwq4EdwyqsEYEWtxGpo7JRWoBLbMdG9kV94iiGKmRn2u/VEaN+/wSyZ5F8DJJ3mpckSblR2l1jqWR"
    "onN+SXDAqfziSubut+58aHdeCX18B1Nld4rxfGWq2DLPo9QbJPvnsqvgfk0paoS/Ir5Rs80P8S47ZddJPJtFY9LsSPnpXYbjcTQs"
    "Ut5IY0i387U3VIq0TlSoonJcu4+IawFUFdooYjU9rHGVkCyibm8tqG4LzlSgI4MkR63m+xxbp/6cGvOWVhkX8B4SXcRolNCPgT2X"
    "6k70w7N3H+wohj+/h4o/dJ6/e3H89qfOGVQNny9fdE6x+s7J8f+8ZM2lv6CJ4sLlGuqWtSz0iUWucm4ifRm/CW9e3kyh06P+80k/"
    "klcj2+0s3Ml8Op3g7c3J7Yg2Dc0fWh6wUzzMFBcQTQx9x2+R+xEGyEn4WWdqhxIQa5gNYvni780xkszk03yqXM3TSRemCG/0Aiol"
    "Ejvp7ag7GXbo4NAs4snm5TPPIh1qeDvtRI+3/i9EaJ7//gx9zjtFP/1VncgLU8KlrA94cfmN+XVRVgeyoX2O6XhRevribDF9CvEU"
    "vG+ywixKdxq1DIOVGyjuhk9g1PEGpKt4nqGdjMlvQaNMAB2eO93zV3OXbYOnnyzHqtlsf+swxkyxYDhN9VWcbbcHynDK5stUHPHk"
    "WuwpofOu/MlMrmtsVzCykRYVTDsrO6ana7sbMw6v81lZWLevQLukz22n3EUMNKl0wmC4U6SPa1V4tlRJjhZp+p0RYCeeGXFREVTZ"
    "vcooUbjWYFP18Rm1iAKlcfIwuvU79vbdqfBndUsWS0NQSGk9gSUEZJjc6KKDPRX3ujeZxlF/fcl0CCiJsLwE8sBs6IPFk6do8SSn"
    "aCfgSeeGin3bFyHvrw55ce3wnzKggzxR4tadKsfIEAjtIoRWZqUfvQv4qnBDL8FBT+tMZ0khtOVB0R41ukUraphlC+RJsyzd3F7x"
    "j422/wxiPiZOR33V2pp2QVZwCgG56D22ybeu+IWHQp6Gy42XwPqJtoaas1hS+vMXXv8+OeuhUrj29gyHTPZd0ifaY9EdUnMbfg+j"
    "caB937lKp6WsLaCTCn4i5b18t3akiImN3OX84mIUjjvkr24E5Ya2TpYLVjP0cV8275jcfKlzIJLfCyspqiWr2RSAchNs3/TEJ4G8"
    "Capjz1BqLHbI9pdaYK5g7YyrybRD5lXeOCcv+Mwg1OEnYn3IO5DThPqQ6dxcBIp45UD7duSLX6Ka/REAzn1hTASHLKReqnTuugzK"
    "opxKLltVNURFWvqcaVrN0HrACR+X/CjCqg0BrXGE7q7NZXMlw/+27WWWxyBIoik+xnaXXDmfqYh7FgAP9aluLfQjAzH4jHHKN6jZ"
    "dGccGjk1Q4z5kkJ1o+GtLb2mw8bu/EKrZVRULEpJ1IviK1qccOQYg69gLNGfwJz9BTYzxCkuuGIld8DKB6tTwfYmAE+muqGUpdlj"
    "tVt3KzS6XZjbwaCzJSDQbb7FXDLUiktoHEJivgxpJy+WYD8MfSJ21xutM36pZEIzYhknnC/dIqU3mY9njoAqE3vkcodmNPd2Lac/"
    "7opPOvwLh452jppXMpP3+JdhAsIG66qyjuYpuDCB/I25HwOy5+KaKuajQH7catLN219gWeUHH/1a57+P3260aNVWScLMHJfdFJo/"
    "ngHna10UbrFLgd+wW/7u/6S1/zMP9tgRkYcOxtAt7TyB5fGfkPnP7/45/q4u6UJy6kQ28IOfvij0HPmD8PFTGaE8T+YzmCNAcrrz"
    "AQy0BCW4KyOhQk6qv+j5CJaBZYPgB+gwCMPsYKykYMlQyBFZN4nCTzUeAlT3zywJ9btp0RkjjIoZwqKF5rzJINUB6guqk++Z7A5b"
    "oL9ASIu6jJNF5OhO0GV4CQdIcraUt1K7KufL+vq6jDStGcRjRHOlvYYJnBJCbGCzqKMSGKlMfN8t6v23N52qaNloDidcKvYnozDG"
    "N/jd9UvGnQ+v54zSe/nvFeOSHPn+Dn+cEL0iom/G3bUJoYL7KkffpKC7Lvqhvl9FkA/2vyh73M7rTGjh+L2/j3bWxo0NlMGtc+1X"
    "Cud9FkDBXzX4/x5I/4AJFd06y8/byeTxKNPRmMdCIT2nIPwv8oYPtkUj5GLH+juMx6tzHIfv7X3eALVvyI839U42SBCPk2I54LeA"
    "HALwTqlxs/OKRy0+Y0+tmgM9rxkhxzCwh4MmWPIFqvQEFmPZsiqsuOGnHfd9T7i/BjuEvVWpmFJd/FRMR6S3ihBdJkOswlitlWDF"
    "9fIEv8YjEPR3Ic58TN6xFea2knYeMEH1ZnPUiMXOmvalZqfK8MpYXB2kgjyhs3YetsGsts6WDYQiopUZcAmx5AdA4eHmCIgGkelZ"
    "1UPGiFORT0DFqimxtiKaTUynAHlmlDwr0F5OzDxvG6TMGmRBT5o0B0uZMHrulIFn1SYCZ2SQaijXPAuR3etLzrBYZPohc6OC2ccJ"
    "/S0WkEUjiStdokbZ7DeVgQFrrJHdsIb1fETI6UHtkl46BJpD1jzjUQs4Op4gJVzA4CmPmNYllJEka+DRIMz5Xeb4+blgHHT7NrAK"
    "u90LOWNPJneZuAg88BBVGbyJhSP/uPBczaFPZE2c9RobPmk2r/aCYMk7KvVZK4qyOna1u73CwaVpKseXr5oqycdtQcA0fg5ieI2R"
    "co1BTBTPhLcxoQjLGcKg79wQHHlmwg8vp5OU3GxXPE/Fw1HEyY/1dbpzAi1P/WWfmae/bp55ZGx7g28v5b1Y9x+CWoyyI5+JLuTs"
    "iM+9gdPMA9OYjkt5X8DgQZr0cajlctul34nXZObWWaxvVhyWiGLhDS9m5vJiTnUGibJPNIyvIarnVtlYxwHMAW6it6iaJwst5uno"
    "N4YJDIZVrWknkQ2OQYg6rVeoM3cVMk6jK49xEbRujYjphv+5QqjzxA2ZKoVadFONiMwFSk7FdKfsQB6WXSCqJyYlt2T+lpKE+tQ/"
    "B9wwfCqpx5JPtb7radlVGjMVPf6F29Lnul7m3Csi0usUy7nH8huMWSBUn3PLlVPMBPk80783eKW5GOgBmlkLkOjMwnCuQi/aOI1i"
    "+678mpOA7/Jdl/UZ5GEPx5mgrBfWMk7bO7sXCN4AESuNeQmKI824Ec2gdRgtrkmFJRHOdfZ9qllcxz927C0ME4rsHb4uqzjmN/8o"
    "vwOvYnSiq7NMMJ5k68uNADyKRugsWtud4NO2OhfhwG+DUmuevbaZp+YRU/p7QqL5Oq++9q0+U+muK70nhowLEMNpDegDs3g811y2"
    "FISLeDi0OoRkZU3V1c4rhGfiQjIkDn8NUlLFvt+m07icdYuJ+QKK5VwkSxyBt7xYgOk+WF+d29UuZYNnOpRyptOQk5YBlGJ2gVMx"
    "jHZl6eyfAiRpqxz5mqrtXAf0NKcbY8JTyMkJosEBbyTQX/ikiiG1RZfBh026Qzw6WvgFdSChLai+NauwqZvhARJ3ROCR8iy8GiEz"
    "3gat9tplLDiDq7+xmh4g+8oVqRmiVIcqlT7CcvxT5urSS64Wd44+2wwd9FxslWyzET3x+m1G2EHWVqRsJo4ND1axPYtDIw75zmBt"
    "zZ4STJ3f7G4PwVllV7OT7ifaGZ7yOmJhoaEn+dxGG1PLqtbAXVF1oFBuD+z9QkZ87bb+cm6LdgFFv7QNOKuZuUKE3ksinEthG7TE"
    "Sg14zrN7uhIjHtp2wZIC/1nSlQoPKMCmtYxhU9nRknFQsYgtCvp8Qj8zZSff+bdPACGMqoX59t9fvtb0HqcvRImfVYEnNHrkPZK9"
    "DIuLI+uezLpDy6mOankmr9l8WHw3UNYdE5cpCtYaTNveWt4RDqrrhDAc1aZWdZX5DjpGAcutuRqEqvPzu5OTY7Qnf/b63fP/y63K"
    "UYjUcT49o1Tvllck4y7C+XCmTpTFDVNdHk/zzTf/gPQj83CZB+Pl0UdFwFpx+caRoOqlJrUnyvyT0oE03OpTne4Jr1mL0Zn8glIF"
    "RjeAcCdASH8EpJ0RmcVQAjl0Nu8j8wtyWkB5V8qhg4L6T80ChiNiU7/d26PjaGnGKpvKbUX9Dcyhq5FzAD/tXMRjAOsKX0VaDA3+"
    "aBZ3optpOO7XRI9al7M2deZ9LBFJrZe++9xaed/aQdO5JBiRrxUVUro0FcYCZVVUWNXdw2TEkA2jiqBYPqSUOpLhIrClwzicFuTf"
    "qcEnBpY1+jhZauyJH2cpTKJoS8NZqr+zXS4rA0GWbXRk34DwNcgWc02ted3UuZiPe2zQmb7n33KH5cwhbassUaNKvhEmM9nWt+3J"
    "CWCN5hpzNL6J5H5lYKs8HHbD3qe0lqVS0ljPUMFpyGMyPzeXpfm5+RNeRF1XVOCAACtqrgBR9Rsm5dawt2qTPzM18B9erCYjyZJC"
    "da5lti+WnE6UJNqzB1/2gOSBNCzQRkOUXGedzqtjWHU6+Os1PsvqaCOWFeuesHRJ4XWIgUfgoP2J3TRf6eh0FV+xst9rvgx1haqn"
    "VnkOZUGrZUkcWOQsoOog3WbOd0ar9ngFs8mEdePBd/ZjbtWhS94LX0GWMhJfUVNm5tRs5bBWW9GiENDboTrLu/OtW0Jg3Nxnlx53"
    "wrMupPWI4GshDgezAft8Pq/EJ9Cu0K0XH7xFjLLMv1X/ZmxWMAMU6M7sUK7Uy6xGZd8cv+0cvYZehH+Pf3r75uXbU34qzy8x297p"
    "2ZDXhypDxlRSifoqlBcwWJC7x7phnwHOIt7+kWTeUBNxvFviPfXLttI2LfF+gHR/PVkzrBcEI7TYPJmaF7J6GH4JaUKKckRJdWum"
    "rxp1xickz+TDlR9D67G0nbxGi7vVL9ZsIipvCDVckwNiANcKsPnZ9lbf5YWzy0pmBgiojToGuOsfhemn9ONG65wdWEF3mfAG2jir"
    "i19N9aulfnFvoib8psrbUr+21a+dDPyuyvtB12RU2syUaOrqmxv6p664uZUto0lo7uifuvLmD5kyLU1Fy2i7rr2VbX1LU9HS7W/p"
    "2ltZDrQ0FS3Ngw1d+0bzzGc6ip1ZXUbi8cWkQEast+av3p29f/68FtbR2xiov/0ABlDIL6q7gXBdSF+9QB6a0mc/EEwIgiVlOoS1"
    "wz/CzzD64ryYzJNer6YT2cVImA2l1/Gsd8lqKgGGWohv+ICwV6MZ+v/as+8cTYq/f/F9nX3/Af85xX+a30tLUhvHxgI4NnJwbC2A"
    "Y8uPA50gF2E5wrItheofeVj+8aEUC5FxzPHltOdoASR5jN3qPH9+U9im51ic/rkpaBMguvnp5n0RIir+k0L0vgDRs4qInhUjOipB"
    "dFQB0cvT54UC/FLx+XkunwFHawEcrTwcR9WQkAAe5TXmpBqSJv5zkktJORZBhYlFbIZlUXXsfufoZHTmGxin2w1aXo3ph+YoCk8x"
    "H/dDYXutfaPfc6YyB0OBeBcIbBURNLLL2SJPwUczYoE5RdPjPT1N0yuiKVofRjf4gvMhc3XOTOMfF35JLxO7zaJ53j9z583FebPr"
    "l+zdnKFaOm52H2VkuGKBnp+4MOCYoANLr0BIxbaCPFEZVBcD4bXrjhSW03cv3u2x2Wja4e9aWJyOv5/hc//+01N0Q4LHb/T4Cn6H"
    "7DIaAkoKGMAd0bDJsC+exKTr4n4DieBJK7pJPMF+EvMCNG9lNkvvD/WBkjjBeEGHfHiCofLF+QVG9VAVBbYxrDq6dwlaxgvxSLb1"
    "gK3Yodwc6mGD8oJvDjg9Rll03BEP8MpLw+/toaScxAPy3OQniJpl4+E/CpqWab5dXjPOX6X4XjZKUe/r+z96IB3Oog6CVOkiOqAl"
    "aFJzxWtD+q17z01zU9cORx0R4oTa9eTAbLxCHhQ8PxAWPcv5SFdZkza6XsywwRTpuQgMh8qFEok9/1fi7Zt4fJLpDE10dohM/yql"
    "0R0sgvu6g/VjE16msA71RoDEi78u4+/SlkVxbKvRp3LLXjOyTeFcw/2HYfweePEgmAUlaQ0U+QZJ0OnZ2ojKKm2jSs2WOTUj/0AE"
    "/O2psxzy/eCKelWpTbtMzqWc5McocAFbQnI6ILxk+LK2vWKUxcUfY+wjKpTMTM4hCSjG4oiuouH7KJ0M5zirV0QvXnb48KunIQ+q"
    "YIilUm8FIutQvkfIvIxxG1tnGfKCIjJqaP5nMp8vsvumWsWpyoE8PJCgp2hLGhT0f3ZOtGcecdKppfHAK6RtT1FzpB7kyLCvHLd/"
    "nYbDaDaLPMW5y0Xl5299JCfWDIzyXOmF4cE2ivFwGBePl2p6ouMh18gQi4RdUIiTVYaneew6DVuzLLgdE1m9lLyRHlD9HSfAQfXi"
    "YTdSemgsqAqTSHhfBBULFoLLCGPC/DpHs6VwOLw1LuBrMa5tgY8yfS3vp4agMPljrN/J5HCKwj4mUZqKZ3f8dYPCu5aD99y6+7fx"
    "2gKlJA/amMRRWiZ8aASZi1S5ta2A1JQyhdSH2hbcYtRZIa+AuhrV2bFhob7zvVPUKh75r4Femye89upanlkKQI8tHW8RDV1cyx9r"
    "nc4/RR6X6oYmSV9Tz1Kk8kXW6i5KaptAYqU8yC5PFljRBGWAcRXBgqIkG4gvUE7EarVHPFS3NJlFLbDw6P2oMvDJrIIHB+aCiZ1d"
    "ArN1VAaE5w4VYFpV8JywH9ku2yOvqkbLYKObYL837DapZC9w0w/cbJePQT5HVh+BymEEL0bRLbADNR4o/Fp9VBiZ2Z2KGJgGlqLh"
    "qcGKB+mwFN2XGKIIYjAPdbWc9TJT1Hxx7T50VM9S8J4qq20fmh1mOgVSc0AlbOpBtYMOZdLuBkmknnXsfFWvMeHYEIXziQ1Kc0Da"
    "IV/zvOJVtkHHSq18aHxXL9+RF4Jnphp70+SbbDJ7Bv90EwT2HOAw4CFzpWfcm8PbGf4oxfcf/srT94l1WMY/hf3EibJHfeDBRe5J"
    "2uMNVutsbKGxqkoaj7yVEpqn8xo1nOtZ7cSwBzZVeROds/0itpr0Cn08u3lVR1gZlGUUmvq56lUHy5rd7iJHOo7HIC4Rq255z4F0"
    "Gg3wkgY2AXR6RrYgj3OU+4c6OJNPwIr30Nrc0X78njlUyu5esL9Wy3fXQXvBOsxtQU4d7q56gTqyu5pMHf7d/cJ1FLbDfzqwQB3i"
    "bCCD2DgzsOZy3t2WDodeofCYxBoP1eZy6QcMvUr1FQzryu8/5YihydNYEIfhIMV4jIpGjBV/IrlVeqYrTf1sppj0+maiXOIdNPt+"
    "9Hl+VEQseaPDREV+LG3hcFBdNeEj5pybJuuOSVVAdOtS65KfB77E3/KYnEFi8tFLOlGeLUKH2XlH64po9MthFrVO2HPoWMstEmRp"
    "MS8F9BWGH3M9FzFeS8j7DecWI5fIXLgg64XMc5FmFMiRGW6AGQT3djJluZzONzbLdfW6t1fg/XlJxtMwHB83grp6Lmq771WBMdRT"
    "hQXrq+iz+p5UZYJ1FJNZ5BVbTdFuZZZ/UPR3kIUorneZFZC0oLNtRaWKJoKpS95IIiYz0dPkJS6uttdn07mzArH9PQsng9rjNA8w"
    "Sc97QhDXvuHSVHrrzo9OAch4JQ4HrWgLPv5DT2dce8P860OmH8PliI/hj2K/0J31Yc1bQZB5GVQiHTlEWPb5Nr+kZXqB5JjRPZyu"
    "brh9u250jZfHj9QOqVUVkP1oTuIzjjZrBg90mAIjcf/A9V6eCb7EyzhVcWzSzaSd5brYcvLrvhoz4RL001yr0xLyp2C0ICje4ZQ4"
    "L8t3f5bvjMH0f591/JNKxz8d2/OP5YI+zolxpwRqEZdlqtAiDstSx9zDLqyup+3kQ4bvHCjdIvAwI4gFSrSL0i2aX/KJfxp8wFQW"
    "5ONeO6RRac4i9UwggXqhW/48LngPzgumh7zYAKbTRWuus0YMjZesGvcoM0PgW1TN5fQz91xOgIvH6Dt1OlS43pQGZeCPv6sG2jNe"
    "Y2VZr/xh6mfTVrSDpJN1rMUXNrOrmTTb8Rby+kMz5x70O8hTelE87Awng1Zs1RDUC2kPTJvQLAnWG29D5Qd12opMoXRjI4KCCHiX"
    "UXBk/IWifPSl7mQ78Rcs1VvETsikUfQESOWbA9i84EKAbr8Hs0sWjYUTVt6UdA8BGmvkmZFvmribJQ6eZmMdIjKeSX6WMMQ7RTy0"
    "4E7wEeT/RMnk/Xz8nDvOae64gRNfh8kgcoB22z5M76NpFM4kzA9eRBZMq5EhCU9vDKpkXApf0McsWLPRzqIz6ZdwTQ8+H9zGrp9n"
    "gPbtZFxCI4cMbzKQ217O+HD6O8OHc6dR2Lsvb2ZJKEJfbhT1sAm4422RrtqEbXmR+mG3tf8WQ2tlA5gp01lnmky6NMZ7SoSFQ6Ls"
    "48CMBNez8lp3oLUE1jMyWde+uhp1tquL7tTZD/pruw6ipj+34LOpPzfhs6U/N+BzQ3+24HPTeHwHn1vG5/ady8i389Eb4MvPgi3Z"
    "gS2ul8vYF7CnVUHRz19b6hrWzPrwAD3c+YLlni3jrtUM3MMXEA5DCRUVDVIlXDeW0n0rUrLu225zPctQdp9w2Px9heu01XdiSubY"
    "WUSkWGgzbC8A+lv0OuO0PSILb2FmJ+ITxxTjO9n83FKb2FphKaXWF0Id+habPE7kx3frj9TJen/kZfYC1RR4YM1rh+Efz6n/Y+lY"
    "ic9zNmgm1zdMqYQq8tT04g0qvx5tGPFMMCXrrdXrNBuan0QYsgXVioyHYtAr6JrT8kvLV2kRH6s/MvzwSgeSUkGUY8piHSBcXc1h"
    "DoIFjtslXt9BdlbPGJRiBERbrP2rHd3jelQK01kqRWW02VPkNpVRL6weIA3CntPTAncRqtIC7zIsW+BqJ5+rBU4n6KWRTwZ2A41c"
    "XwNNGnPRKkLz+tSjQxBT/IqYrNM4vmS5zM5D7dfHLFdftSfARM4TH/uL+W8NTJgKrnAf7h0/lutKfvMI4Atg5wsAv9w1usSaPgDG"
    "iM+82Dgmciwp8vmrbihvpj4/xMZyiwQ9yUxOxWcjnOL8oIh3Xk1m8SiF2r2HSsqLNWFsF/GI7xmP+ZfdZlqZziYS8nQ8P88eVJSF"
    "frXC/mVi73kOkfjRuMUOp5g4FRd7V30krjauPEkbxXjVRG+kP81GleR3liKz+TmEfXIaCg/KVIMCXENAK3Ru14SjTCsEbsj9RqDb"
    "iK6+lDBBMpUE+a3ODW6YOWpXFO9TzMXAjDNjMnmf0esaG5ETnbGng3LbVxNKyJ4cZKVH+fXHW6BsGeUj3qQGlgzxstd2fWzQe2AG"
    "lAwsHChHvx3ASkAxJsy4k2tmLcbbQsFG0ADnw1lOKCONG+MY21gV2+TRowTFgBEy05XrNTNLjx1ORJnEVw0iamyCSuLBTk/laaec"
    "mLPxYUW/m2LT2rSvBM08PZi0poeW3rAT6TXNIPWZYHv+OKXqESvgzpUzxuvAGHuLlGk6ZfxTaDt7sIbCyi1anUALNaADXcfgmO81"
    "2+4xnSGiwjOxI5mZdc7E7SHP1z72o3/Mcc+V3rbs3otSZyR94jQaIwZlQTiv1mJd55qCEKxPdLp/Kg7LXV/bboQFZsEKZ+f2ICVq"
    "MwhpoEqrTtsV+xPXoTo5Q7xFV/0zNKvCvOa2jujD1b0Zb58Ho0fFwZDSqJ6qGOhmH3N8BsV+B9zmU7l223Zd7jIxG8w98Psnh2wp"
    "/dJnLAiEjgNg4FRuuCVKdHnvYT220XRSrGy4JdZDPdmYd6eqQU+fwtSQJPPpLMIbdiAXRAZaHYImMqii/TWsBvGeNBpSEF7g3Ajr"
    "Ys7mQrV1JnIpxtJy8XakJnCM3uzog1YsZ9OThLvubG8e+kb6mj3SF/Se1r+ZVfKRjeekANvEowv0eRomH3to7n8iLEDJzQKFYfk3"
    "+u7irsnqrHVmHSwqLBfJZFQFT0vhyuCJZr1qeDYEnobEkyVoy2nWVg45O6pZnCx0eIaezra9zdzKkLdV0kyNT9aVJTeFZZtb38bj"
    "qwhmAprIctFzlwtbdTwf3qjjOfA24M5yEx+DLI53h9Bp7EiuiFNL/UzvRvb28B0tN32WfnHJDPrXedjvzHeX+adwAZr2wmHU1/ug"
    "OLRj95HFLMKvJ2aEb5U6MFK7KrWrHdYSfjmtUDTdhK2gnznc01BtT1lrS8bORcS1AQBsb/gBsI5aNxcDtxLKGEhAazeEu91BJnNQ"
    "x9p4fPpMZleWLI7P20WfdAPuipD80yXCo6Bxb5zfS5LXqhsGukPK+kleD5t9bvQ2Nn1AzvUaQV1hoeLirY4BbNE3HzsUAv38hXan"
    "QIBIpi0JQp6a5WAx3+BBMg1hqlkQsIptkddk6Je2LYsZwCb3r0wovTInJIY8SFLXdOkBloy9IiSOXE0GvBd5sOe2KbG6dGKUNm3S"
    "crjO+aE35IUc3mgtayFY1lKwjJjKukDuN8z+7NWsOuyysuca4goeRy8f5TS8+dCmMY3jWe+JzCbQbhh/cqTphi19+CYgnemA35jX"
    "sD+bXrobNuGyIMUH5oHQbfimB76p4fHNGxDysUGhTfjTVvzmYRab6rt1vo7XOLB9WKcgR831hJ7r4SqEiQOeOLASuzyxqxJxMgoU"
    "zg2Os0EzOP7Pmkw2qnJ280/KWR5+ptl62tx82vgB9Ce6x0vJzwNLQInrs7AHmiYZQkDSiw+sP+mlINrzGSMDXljDLoZxb5ay63h2"
    "SU4j3k2j8U+v2cnG6XOWTqPeOvuR13MKPE3JdXc6GUXsp5/Pvk9lLfD/lNifjL+frbOf8D3LOhUz+57xzl9hLSEA/HHbU1xwuQio"
    "rIGT1dVZXSNLiYOoaENV1NQVNZyKmrqihlNRU1fU8FXkFWbdnpy25LTDbYPZArcBOcTnEJ4hWrvXqzYi7jsg+E0FZpOxIWVkTgOt"
    "kccxS5SiiBVEO6foRl7RKiuvfFJW06f8/ImZWmzFs9iSddjcpfGnlbDWmVZX1gD3aTc1VTVtMDmSFfLFi2svj/x0ZugXxqrn6Uir"
    "deogdTjRwb1jj+HycILba1kXGSdexmaS2SQA/o3nyzhrxgK8IQlJI6GESxrUG2N2WzfC8c0jz0prEYc8Rd39GSLmL2qRwNtMcpCj"
    "pZjYqEbZMqGH8DTQRfiPFfQ8jUO/he6RDf3XPNLIw5k5fOVXzkjtPoWrWGXQIFrMzBf8PTocJH7hbRE/xumx5QP2ew2w0iEVlFsm"
    "FFyf4gsKHWIJArwwtKnXiHMuk1152jAnhvxutDpOmmA+rPtMyTCY4mWgCm9OrQ6MzsRo8eRLlH8uU9+44uHrfHJ9jsoofZpzp0iw"
    "2LSVnT8JLN3On0BxOOrRKOL58GV+PfR3zzAw1v48oMvAVLVygGpDEO9N4OElSvaWtewUFdnAIrjAOMU2i4u1RLENp9hWUTFeZNMp"
    "ss2LaC1ohyfA6DTmpu2qHbT7R+6gbdlBO5U7aMvsoJ3KHbRpdtBOxQ7S4rDpFNuuJg5bTrGdcnHY1kW0j9xqXb1YT5M9CCgvlzl6"
    "ixQfjgWKX5ZoK3JCsApUnUWUV44q0gksHNqbhEtD4nCOs0e/IVsy0x7nhhRJAHtEG/LCAcyxa0iFM3AfMmw/A0f0cPNwxB5YHo7Y"
    "QyjDEXew2FzxDAubT84AqCL/OSouP6Cw9duKSqw43CAFdRdo4WWleppHx0NVUVcPzVVCd88qj6iK4vPFJoHqtxt0LUIXHDk3HEu9"
    "YZim5CqAS0CUYFum8y5s8NGFuAjxZgLU5KXZHgWuHcQ9tBOFP9zXdN2IEExOCuxnG2RzIx+dG88zCJy7EDAeSnMTJU7D7zYR0qqY"
    "k6AiXhoFSNGMU/4UXj/30W+SRMkDZtDf5ih4WbTKqexbxmhBVa8W+u2V6dnC71+aM9N1CuXxoiNfM5q+Flyvn1QtNs+xgfVWzc1n"
    "+RWb8AtZXMBn1k0MFbMMOfipifLEWWds9VPux60Tj7kXLpWTTK47Uww9oLNcC0jtnsy+JXddMimulzhlyvfClHGDm+uHKVtXgSem"
    "csJMX0yWhZON6tBus2OHZXWGFC/HA1O9xMNTXfSbp8M8PZVxRVcsGdbIO0l6SgjSpOfU9kVkyYrX/Ozs+DVGbX529lPGVy833YM/"
    "+3Zfci927EJavUvjUly4L87z7EvNwLqWlanXHaAtaj4ngHV5jJDxzu5zCGjj87oBzEPodc53xt3tneXDO+75ygqox9SdKo5AS6G4"
    "K9BiMOkMtBSqVQ2X6RDUnHDozjMcdpSgonWqbvOK4rCxlmSFWk3UmRzkmluF8zqg5im1ny3FbbI9sMug4ga5Vsjkw94dn4Dfg0g1"
    "9rZspRoJHzSOrbFn2ZSKEKi/cgWFaQaPTd0Jpmi1U4/D58hQo3UyRo5HALRZT16Es9ygN0zXJSZNPMrl5kS7KxhpACc/3+wrpaWu"
    "Wdn22z/lhTsrjPhVGHyrMJpRYfyv/Lg3Xk5sfV5OHBVXHn7O2s2Qcflh4HyEjT8fWWZQs2zVaKX0Wetufc26jworbz2yMDiBnfJe"
    "dcgA1kRQ4YZCTpOWCV7Bw0yxFTS0MtzfkAdZz+aK9Mk2kSRKSvMSUYjvAD0ltVJNFU+T+CqcRdjuaDwfAaSxXUNN66b58tUPz4+e"
    "vWB3pscYvr1znm3urijSTFBLj886K1QzOH9RaZgwSjaWPLXEV0oXURKNe+hSn/O6w99fFhVSnv7hE5L7o4+t87IyyoW/VQYbq5e7"
    "K4KQ5vws4/uzXQlcub8sQN/cPmQZl5ztSuAGesao0ejfWyhAXWh6BBQPI/Q0aGz0mtvqXlbzvG1mO0EfSIW1AKj6RilE0wNx52+a"
    "j2ZsqJneto4dbBcyxZqN3rtZmoZ2MVr3ZhhxusqVqdIn6DkSXlaBcfiRG2SDn+nZgN7oFmWVVanKtB9fpPXZodo4L3mQuGgV2ZFd"
    "UsVdTtP9zHvEpjc/f9OblZqeu8gVn1NlDrtsT3+LCZFA5oDWqnDIKqrmw9pn63RRnwNaidRa+Wb4CPe5VhWqSagvIZv3Kuypjwqx"
    "EBJ/tvL3Vci4MqHI9GPeu38H0D2iKIgnxFFRpZchtUpAcxWx9LDjkc8nWkdVjzGqYTvxtjKdd79W89wFz+4Y4QvD06XBPY8ichZs"
    "r4/2ehlM2TJe5P9DqJO53jtqXvH7kTVhjLUCw3/HojM6VB3nT+Dum+NGncye0V5Pv5SUx7s8I+J/LpRrSKaCU9Bx7fuXJ6fvj5+f"
    "0tkwAC1nWAmLaXHYNY8AOIHXKKCkh2OB4TyJkHc51i5g3WjhX3xrqLnBoNWrB8zmZo2v93h32dU7xJCbKTVf8f/TGSvY0NVVvL22"
    "BtePUGQP32DjPWxjp0H/EdYtvBz1pMMowqQWTzKAGrxOAtqQNTvvNBl1YI3Luqc5/KmAsePljwN80E0Ovb2hofnT0qq4UVRq/arQ"
    "ZN8VVaUEBa92URW37pwefwCh36mE8p0KflxIc0n8IDuzlsjp08fOmTosuHs8tSejblgr3Ldl6cstS3ZfVl9DnNgV9TIY40K6zF0U"
    "YwtM8oEuYVcp1tQSsvC0Z1+sQuYMhstPQz63NmfrlK8CxqRdXoMzh5vofuF4fhHT9C84KW/qaTpl/+uZpGk6/KW96JIgWyCIw+nk"
    "95Tm2SPxH43732tQKyOz7ya3pdkS/wV1ege+W2eXnGwMwrsJf1ZXMWftgDW3zFrteq95mWte5pqXoeZaRXSDVH+4APpNO7oeUO1B"
    "M6BrWimgGZc0rxkHndICxOmhj9xe/JwMlmuAEJtNZrvIC/imn8KbCEoKvkxvbjmI75Z81DVd6i4lddc+6rK0uVLJaYXyKJ6xpLnp"
    "0NysQrOm+C5vWfXwiky/hHxQC7Lik0pqDLlxV5B7HQ6b60dm+5i3Q3IA3Rk2J4LpfdVrb+igehnMQ9Tr9tJ9NOMKuwqXTGOL4mQV"
    "IeOHmfkKsoOKFOQczbxcc3aPgO1ZN19JJN1JGH4WK4gupFayxGvZAGqQ2tau9tbxCBpT5qBBGYQtLqDFa3dB4KnPtXa7VfrWbm9E"
    "YLJv1SKzyzJOAbY3i/ef25vWHjNTnqY8j7OBGCRhB2Zgfx5MgRvnxqbFWn8bAo4Ld9q0Pi3Fwm2zcOOecfOTNiQu081Pjp7RghZD"
    "AVg7MoRr0qABv9AcvvGK2vFLnesm24ZuooDLdZQiUpp+UpqLkNKsTkqGqx9j4QSvUQGE+56BbgeycYyXF6HVebf9uCufex75bS6g"
    "uWDbmgtSKUu75E/jzshbIXNVOW/vrgRZnN1oEI9r7g6g0viEXJRPbopLDqtaHu0f6Bskk/mUD90pxzslP17w11y6mAE6RVUOVEGZ"
    "gjMNKIOqrZQC6qx3IGgFUHAIBVQgWuZW/FoF507szCMjcjLO1ljq4ulTxgq6/Vq11FqejXYIIFwXaYTLPtnrb2Rg4pkJYlGDbPxo"
    "ICHFlxTQ2i6Qo4sGdgsMnPt2S1yM3K0SYQXidDnzZAf68QdsY21KJmcYMY2Y3QpMc4rCpi7SSODk9mdo6CrbKmro3Wecp74pLTlK"
    "y+eeqGp5M5XYhYr56j9qjoJ/ykfzI05fMXouevQpzMFaNo09aHSLyA62pdUMI92JWjot+DWfRcq5kX5QfzSMB+Oo/99ooq0SX08G"
    "z6ZT5wnFm7CXTOiU4ZZ8AqGf/JpZnKfycw2OAXiwY3uHfRNrJMuMH4K06F9ewt5z8SpXzbOYWo2jWGa/45EWP+qwISQA5jtlsdJd"
    "TiE+shPtpCfilMcPZzaDxVgbj8eatT6vBbwe9YkxS99xmcph8Y3gcCVW4lv2HYuHBtQ7Kfq6UkAlGJvDTYuFjv/emsABJbaanF0b"
    "nH8qY3NzV/YrpKvk7Q1vd4iTsJ1MZk11Fw1+9Yx/g9+oUKntvJ4i7xIUsYz6ZVl2Cxsrcw506gh8uUG3tW2VNErJZecV1SQVphvJ"
    "Zsilo7QrbD9+eB+ykE22sP6036PAIJzOZxk7UDv32hqLIpG/iVjI3sC9LpahxnLfkpj141RMYlH0WMSizVtCRsBCwx3V6v71JOmT"
    "kwsvP0R/r8mHI+JA1vSta5jOqQWTNyPQTltNIKECcBA35kLWJNC+ad5l2rxNLbqeU68KT3+c8wHxqlBqEZAQiAdBvv35LcePjjA4"
    "y+E3HtYL3ezAz2dTEyApvYrTuDvEK07EZPVh23svwdnBbiSP4adVbcu+BtD45a/lZSpsypd54s1tiMT8C7BPhHuOwDqEz/aBo6Lk"
    "WSGaVXkNSJf5N2E0AT7enJtluSjkGZjqpoiG2Dcj2WLc2zwKZzHKzOl/LjqXQ8umNuRjITo9adkguSQ9Cv47t9ez9biM8w7PVU/n"
    "e40w25n7Ky++wwPfLBo4V1Teomveol6m5sw0+TbJlgAg8b5uOcgK26PUV6EbDopqyut3a9pVtp0SYaZbvYav7pATE43LB5qhuFeH"
    "rMmPj+bztqd80yyvjxF9DTgvucgztPyyd9L0nMmrRPheknxlDSLvQs+9q/oDqiCe54ZZ/aP1VfUP6UGu8U1LeYCWsvlNS/mmpXzT"
    "Uj6XlsJy5qhqTGj6mOBHKLjg2jo4XPCXXfOW9bIhb8YteCD2ddS1R6P4MRU+lrtiFRH7pVRGe1G9D8JmZR1Uqy1objM9sutMTWsb"
    "rVv6KVthG14FVSi4rsmOl8VoGFHLUIEouFVargKcLdPMwdUqwtV6oDK+8ZWU8fGX1MW/qdL3U6UraMkSqvlNl/6mS3/Tpf+IuvQ3"
    "PdKsu/nYjGg+gBHNhzKimcOI5udQqB/A+kei+d+PqhKz3KWriNwSpfrxlGB7ef0Ta9U+5M1KyJv/H6vsXlqb+bQ2q9K6oWlt5tDa"
    "LKP14Wft4TcF/3EU/ObXVfC/qe7fLuu/qe7fVPc/5RHw4x7hfoYj2G9Hpl9O/3qYTkMeML8ZIX4VI0QOXa7dWFhLzAHqrB+Hg8k4"
    "HHa+WSx+bSVoQc2EOzKoop4IT7Cqcz9untdZ1OB/mh83z7+G/vIoylwOVTWPnsJD+2bUE9bCtraC6jpQHpLcGjazNWS0IN+STp7O"
    "v5kE5KtBeUz7fOaLZbVuPLxWfFBUNCd/QaNKT0Mz+vyKmrGXo8b9bmEdRzUPtNr8TzCrMTupbAH3LhvoU+a8VBYWLFphGJnS0ryf"
    "tBSo+FL/GMa4nHilF+j/X9ZEtecC1ZSm3Zv6ISR3C8jBYNnu4XO8NutpzxGa/YQIVtPeOQYXwY6HNRU+oBj/sQorwKEE+ZGX2NN+"
    "G3Kqzq/SWcx75zRlANIfRR3C6xDMVFT/Gk8O+IuuPRgiGopipzVw5eKwyCFntrZro3NVQMD9XWzxgvwD3foRHUJMsB9yt0mGJNg1"
    "LGAs7cwYRrXnj7rlaYV/pj3Pn/gouOqmqfVH3zTV8w+VjdLfDp6/us3Itz3Xtz3Xf8Ke6/+vM/SvbdT8hTefX4zuL7x9vV+7zBr+"
    "/FboX3aP/cc2dv9P27o/wm74M+7+S9XUAtylQ+DxjxYWpabKtPntrOHPe9bwqPe92+gohvr6R/Jt1Qge5QI4//530evf/NvfXOO7"
    "hU5gFngh82jnMHewz6Wg5+IkBnp0Ft3MmJnGvaFVjqjOA4TxqOYUYFaHNN8nT/l85/wmHp9oL82CMowhz2P/GVHjV8hLGlE0jq73"
    "zaxDfrjCAzL7MfG8tUMKC5+J566OhxA7rGPRLKpNbY9dHJM4tRJpMA7gk7bbKmQ8hVT08XL6nP+om1EYoVEWFwVTHT4+kWWttml3"
    "0A6bzsRPN968CXVYUzgN/siSwKe0cxUO434tyKkTC3DaOcDKVB5yGFh0jEldRrdPlHthxLr3lO3I07MlR3It1mdjkBf2wdLjRRzP"
    "i10vBoDkMo0BChcuhoMndPLuGc8zo8Uf8rgSb8Kb12bo+T+EDMhhoItY3fCA8PK5fQsz4ABPjqJ+1V5eNBL915AKjFz9nygg1B3Z"
    "fmCPLDmw3BZOyX/smdZalGQ5/3x4x9jTp2wcjqIUwCIdzXRp6S/ABKga8ylmwPHb56/PXrzs0Mdfl5aePl171P8AIfyPGIZbxdF0"
    "/ZLNU5Di2WXE/uf18TM2jHvROI32EOxyNpvuPX06mULKZJ70ovVJMngqINKn/zOMuwLh88n0NqFbjxqMmVaj2ViDf7bZ+7h3GSZ9"
    "9lM07CcRfNTZfyXrLBz32bN4PBnF4ZC9fv1cYDm9jFOWTi5m12ESMfg9TSZXcT/qs+/DdC1Ov6+z63h2OZnPAMMti26mSZSmDLT5"
    "eDQdxlEfkUDZJBzPbtcZOx6z8YSBIIKmfx0Ph9TKcA4YQP/tRuwSqIIGY/BW2hMg0n44CgdRipjCBLY+4wFDP+1UFDjFJhfw0yBz"
    "XdD+c5SM4jSNJ2MkfIAkAN2zCSKdjCP8hcWtsqrS6TyZTtKojojicW84x3NnmCNHoyjpIY/CKbSvB7IM02ad2IeYhzMQ8nhG30nU"
    "j9NZEnfnM2DdDDFdJFE0vIWhPO/+AvopFsFWXEyGw8k1VgDcgxI9wron2tFch26AZkJvxuNMa9loDtP2eDJD9kF7kwi7gGb+Nrud"
    "zFU+SdkwjJFx4YyyrpPJLCIKOHJolmIiO74gmAyLOEdYiKLQn/dm2HgGY208uR5GfVp0MB+xCgjWn/TmmE7cYteTOXRylxABF5MI"
    "+Ik9A3zCjsKmJNGv8xj4J7uytc6OkLUAxcWeXUUJ9mzKmwdNn0LTxsNbNgqTTwAWAsFzFG7sCYNFiM3mEoJ2I2S+nxGChI11PhgA"
    "DYw2qOZWMj2JRpMrwIOSI4gk+UQxEtQqQQCSBcJHnkX+H1BLAwQUAAAACAB0v4xdpzyPLu0NAADvLAAAFgAAAHVuaXR5Y3J1bmNo"
    "L2Nybl9kZWZzLmi9Gv1P20j2d/6K2VZanG4IhHKIK6USBdpFB+kKyN5KK2RNnEli1fZ4PTaB7vZ/v/fezNgzjpOyd9UhtUk87715"
    "3x8zfhnPsqmYsbOb0Xl4OTq7Gp9fhPAjPL/4cBv+vPUSFuNMrF3f2t1ll1mUVFPBoiJL4slgwQKZJU+slGxSxNmcxRlTMhVswlUc"
    "IaWdQiS8FFNWPuVC9QZbL2ND4oWl8WLL3/rq8n3468XN7eWnERvuHfiLZiG8vbu5HH1kL/aGg70DpBDPUDbg9f34o4/yfnx5dW4X"
    "RKJE1/LNxdXF6e0FAGTTeEaywiqbikimeSGUimXGTn+53Mp4KlTOI8GqLC6fQIgp+3MLpcP9q0zF8wzEjRa8YFWclUfH9aK75K/U"
    "aGohi5LwhocriHqxtVajwnNCfL3vLNLv1cdtnJWtcMEgWc2GH0fjszBcJZJIMDz9h6QODxpizYpZ0OpfoRCGtL6C31quidQmuluQ"
    "KwIP8aTgxRPjSlVgH8aTBP/JiJdouAl8+6zYgj8IxkuWCK5Kbf3ry1F4enX16Qz+v/w4ur4Y3QEi7JuKrBxsRTJTVq3rEU6A0y9C"
    "zgIN2GOv2P74mDgsBLHBIviY8OjzG3w4VhgQ0nIo+gCGFPpMFmxWCMFSkUoQR/M9oMibsZzFio3GV1d9VoLglvSsyiKSkpelSPNS"
    "uaQZ10SYnDWS415s8lQKNWA3oqyKTNNlQERWJcJqBmjnV/lpVFY8CQktrYDARDAlStwHGeG0rKkCKj0y20/17n22XMTRokaeA++l"
    "KACUZyiz+AMJGHIF/BIKcZGiJ3wmS6MAnullfLq3Rh+oSUVLKhdRPIsbdhCdJ0v+pACtUcCgJSxEXJVMHXH3nsFOJrOdL6KQz7CS"
    "NnsXi+Qn8AdbpfKBTxIiPeMQP8+gqxaQjT+TZh9z5A0xtB/E2U6eQPoaaIvHVgEY9DMHLuIZijcRhknMCYwwyUs1rGGygrpSJE9Y"
    "ABaCg2rSPBEYQDr6plKobBvcrspzncE0C5oyYA3YJyBWLGMrXC4hkNA/tEfIIp7HGXiIEaHhedCpprKogFBc4vdcFGkM6RuXgBxA"
    "iUbKbcUgwkvgVKFEgLFe7P9FYcYEhVWY8R2RyWq+sMFO/mCitiZbC5hRTou4Eqr/vUJSIE8o9ZIrsE4UQZ2bVQkUdCsCWBoYHdQZ"
    "+UHG01cseIVJNzQuGKIL9gK9lPdp01AnGfsDnjsM99lEysQarG+I5pAVi3DKS97TqTMl7uvEWWcqihZHMDdXos4psZGT7lkLWX+C"
    "Z7ULxdkDJPrpwKk2xLcRjnZvi7aGU0IA7YealdDyrIIe28Fsj2YBxyuKeKpt6xYtcEIjglOxbFjXyZ9nT8ByDtk55wX0ICAOlLlC"
    "OAXBULG7NzQIDkza+AfIy6ukbG1z17VC9FhKvAW9PmVV/GRaRfg11FkGv4oyGmyhmjYoZcV5WH6jf/VZS/csv74lj+nSvII4j0pE"
    "CWdxIqBLmEnoxSC8oLHMhL8Q9LYY/b1haagxyRkDU7o94F6P/fl1CxBM5fcwjt3nOtCIpdVFSIaQGFefl7IEnJwnAnJ2xzKGhVp9"
    "nogH6J9WH4W2RxVTQvo9gk7lmj9eEfy9hxDJRBYhdFAUEjUPkAGLWKgOUCUSEZXwZRMoT/IFfx5VDbqe6lffsKV4hKjvtq279hzz"
    "uvDPt/AynpaLllnj+aL8lmlmkPn9J5SYQihIISUhb60Cx0Yn2ut8OsSn5KGySKGNS82XFXVpf+hSVrPyHFU10N9ZUR1aoR43fOx6"
    "+PQt/a3VCWQzt158+DS+OTtjBjSSOMLKAmImlzBMQN9i8mLTheH0p8EHW4YDyk3NjhDG8K0qoihw2JilZW91f8hlU04dUcI+/jK2"
    "jMzjBwGFHeoT9iAxx9KrlvGXLwlwcP7b3T8cAWEYaXYhVuaQXB3C4fSxNOvfZsgtoA4wls+4VLsQKiJhgYipQzjAwnnU8xWBuzvK"
    "QDSyDaF+m4GsSidYkWe6XmOfhhKbWY0FR7jn8LBj08YNUGAC797uV6zvvDQzACoYyiDmeNgSpnARfSbLw5pO1NSmYbiB8c+2bUnE"
    "VkG3a3iyUS4Q50lW0DNlVE6h8ZpKfJhW0eIHZyptysnACxpgQcBQ4XZtEwHM615Hs4S9vinAgy3qlkj8ByMRkQ70cGoq4znw3bex"
    "Upejvs8IwH2oa1xtE0i8D6gknR4ZLqIm9QglU9IQhQOgDlwB3YT63WREE3uZ/dliulgAeuem+7awaZynMKlQnrNRH/0N0ZsE+V0F"
    "d7L0s8Q2TyzaVDz2W+wB8lWTzLUa7gqeKUyCu1WWY6dIQ9BjyWAcn6KgfrtP3GnI0EA6fa9ZmAgY0ajfPa/PzEzkGbtAn4vHaRho"
    "usOheLNNw65tCZhpCXT8fcpgTsRwoy7U012fnqdcd7weMyQ+MAPhaSSUGY6RMHOAJcD2WmN6i3OJw2lDX+KWmI5qOBZUGfCraEM+"
    "UTKpSgGpGq3c+6FOE80obkYttTrhLWQyfcN+rmazlGet40WtlXpa3KAaFlBzhpC7+IE9VY+E+bcsVEljojtNAHM8zwv5OGD7e3t4"
    "/oHnZOiNKHVNFY3LoQQcDf+5z0xHRlTJ/7RTE0d0wsQmIAWoCUWypGxFqRtSNrDhQ27b5FSDXAcKCQ/WKmPflALnChQADWQGfu/M"
    "CkY878zKHk/gwGTY6Zyb6vmvw707PPsZ4diqcrx9jNHWCpUasISMYprLl1BtAauDH09qOgT6WxL6OQa3DbqEzs/0lz5zhAVpPXGN"
    "9K7AXZG30ySZ9hGcl3rJkQCmjDNzVKv9Arww4lCj6QhiWcQlqW8S47GLczZpWYb9zmrTCX3K8YS6pKiWXZlK4+fnCpFPXVtBYPKi"
    "4KTcIe5/2MWhQVADdlZNBEik6OQSewyXwGEN2Gf75zYXdsMOLSzxNlW6pEDm1j0P8PkpRxackx0BSurgbgCJExJUhb4G1QcgJtV8"
    "jlEKNP5FR4T6MGB8Obp7vR9en/5GexZyGeZxGS3cTbHm0cP6dEUXR8ypgIBsQOdmD9mNs2fotuzahDcmj6SM84SYPqC9nKIFm3he"
    "YSrZEo/M8BRHu1DCizlIujuLMccR5N8ODMoOrWCE8i142vdjZiWp4ykmtYHN0TpsY32xCTEvEGjS2hhrBNFEmiqbvNK2f72yaiVN"
    "ZrUbWBehMIDPcWoQU31ERUsbA5UsztmLGvGF3xjdiuZkK9Qx2Gyi+9UeXqCBNyRyaVDMMlGhSxvwJiSCcy+FLSipAMVqR2iZzbBH"
    "WRQMpaBAiuk6SzgCP9MmXsK/LaJa+6qIWnb5v9tQF8Ud9qG+4Wg6Cbe50uCgq7rEt8uNb3G/HewOLm0FrbH6PkqX3Ni0B8pkURNM"
    "Hj0/qPQVDR0wmiPQDv5q9BXToh42WdL2uziBS/QuzIDghNudzkZO2+nhkORPmfLc1TZLqslseSwioejmZoe9xxYMfRO6PT1d/sRW"
    "mz0NSw26Ab7MpvFDPMXTezf+VK07YtwfYEw+rhmp2TbzaYnHMFAOjDOUcm5O/jMsBKCTRBgxNzcwtBndmdRBOKXWAH1NmtJEtwfN"
    "nL8Gx9yWzSC06mszfZlmL12d2aOZjHTv8t9ORnUHc7varbVrgnM+0swvzjnBqi1ZMIFSk0ljk46TCz8f6kO35/eVZ+SfqiMJ28nd"
    "5OgMZ9jEXRlQCGRiWYMuY4i5iai7JQ5Bgy4bNgZtQOzBi13XnPdML4AX/BTa/nrd2r87WU+inqknNlz0tnYSsfP3RsX3mVG8UxHc"
    "ZNFdjZ7lRWbZ0QzCtCRF+3xlDCTpeDmETHcllzu6jNbTkJEoKjgdQw3WvVgi0hxfoGFvvZc2Ru/cU18d1yGx1jr2dZYCe5K7Ztnb"
    "ABI3gLNXNBGf4M9jtglZa7P19EcmMc+4hOjBRlKABMM3h2p+so5qsVA9EpRhBgmI9A8n7Ed8bs62oZxE+VOQhtAP9xFhYL6aQ276"
    "1esdE7jOV5pHfPJM7joURuR2d+lNkdPb24ubuyAYsZMTdjDusb/+YgGAsbcsGI7ZW/gYsVfsaNzrISO6icDltycsOBrDUnAwhuow"
    "qlexk/d3jUGle8fw8ZaN4OOnnywPjJGEv8f3+HYKXsRHYcRV+dZ7Q+kd8fPuHdsH/o4NouXhaKyffN36ppKsTrw3i8DftP00R2pJ"
    "I0QwalikY4rhG/Or3kJzvnd/7ILtr4AFFg5VeYT6NZhDH/P1ZszhIaEGFrehZh7t39eqMZejmwnuH6wS9DfZX93ktd3kq1Wt/yqZ"
    "hhrd69uNl3nB5ymngh7klVr0/EfDnp8eqPkjtbfc+e3rd0BaztTxujV7zdNe3MfFrEo1QwK+EYi58pwlfK5oQ317DdNmf03/ntTN"
    "j+0C7HsKfKbfEdLNCZTfpkjs0FsLpkApgfOdPpHjGZ/r4b9u7aBHK4GrAQoBgam7sQ/AYDN/nLBh+ybN5GcUgYT7k5Bv4/mvPKkE"
    "YATbP2+TGdGK24/b7CtFaaeewJJrddi6JN4EExURvvrXAXWAUN4ldCcdglhPhWDqa7w1nOgrvY714TvvIrRz2Vz/rV02N3hrNiev"
    "Wi8/vuFQPIjp8ToA75J1I8TQ2UUHT/vq3JHRB7CHtaqDhH9P3kHCvx1X663UekegM3QNDEW3jkT7wgA8+v2eToXp9QUIHPcYSs5m"
    "EK/qjQduTXu/TnUN6NBkKfPypFuvmgC8jjPq/E/YIb0r6ac0mfc29lT6HVBaX/e68n8AUEsDBBQAAAAIAHS/jF0bu7/fVx0AAKBh"
    "AAAUAAAAdW5pdHljcnVuY2gvY3JubGliLmjVPWtzGzeS3/UrEKUqJr0UJUq2zpEiV8mS7Wijh1eSd+3NuljDIShOPDOYHcxIlDe5"
    "3379ADCYByk5Sd3V6YNJ4tlo9AvdDXhzU7yJYrknwjyNo8lwLjbE4fQ2SEM5FccfrlNRyEVR5lKEKslyqXWkUgEt8yC/H65tbooj"
    "ld3n0c28EL2wL7a3Rlsb8M+uuIzCeZBPxVsZT3MJPwbir/lQBOlUvIpSlURBLE5Pj3CIK4nD22FSVUShpIYxfEk1fC9EMZdCQpGa"
    "wddIixlAjfNj/2ssmMtgKnMqh8HSIohSTb2ycgLjmAWKqQzjIA8KWAYMonJa5ABHCeNSFzI36x4QAEeX5/7CN6F39ctOf64KQCAB"
    "YRAjpkpqcX5xLVIJ4xVKTCTUpZ/hR5TCz3tV5uImSGBNCxmWRTABqKMZjhbEMVaLuyAtsOdUCRi4yINUh2oqxRBhwlVqrM2DO96m"
    "SVRoxFNephtFlBBuACaJ6x4z2LC5PpIsrA5ZODMijKZJZQirxHpAEo7VufSTJFN5AZDuiZMZYSqCZd6Iu6iYi5swHODCNZKPLvIo"
    "LGCOKNDYAtY0jTSue7onNmap2uAWG7bF2rfRLJ3KGe7B6cmr8Y9r38KvKJVVATbBFuOzq6Px319frn2b5cFNEgDu8hSG6JkZxJ54"
    "Ntr+r74QADKudxrh/gMByoWjaQAIajQuZu1boDTYjeaMMMXVycW5GG09a9VdvX/37uLyenx4fTI+ujh7d/n66kpsLWt19bf3J1c/"
    "Qv1acZ9JXEOZ6ugmBfpArqFNK4FSXuy3G+g5oNy1GO12NIFy12Bnu2rQnKI+Q2v8xvCNwRtjtyafKBXvrxFnMeuFQeqYCWkXaA14"
    "m2gRB9HDNZmWCfXFwjEWiv+s0a4h1cO3ED5QXl1DFfLBgdgarJkWx8dXoiTayuVNCUyOjCGAw2uM3RgEOtEAftkblYfy+B8Xl8c4"
    "/uKN+Vv7jVdzVWZI9IhHsxj4mkULGSOrJEGhifdeARWHwFL3jq+QtqYoEo8/fG+bDphVtAJRoO+iL19iBvO5bYBD9RKlC5Z8MgF2"
    "svNP7gWQ2xMNMpgBAZouVN4H2RUry4U0NDTb/LCzuyXevnsvdCbDaAYi0YFb4Z1KCOmEkaQ4SW+BI6eAiY1RhamkABhHDv2m7E2U"
    "6+LvprnXzm5RVbSD7AaCXoRlnsu0ACxVy7qby1Tc5cCjsAagE9zoDaFSaATbNazBsNOA6bmd6+9BHqlSMy5B5kW3IPNvpa63Hh8d"
    "LT4OqMNpmQQb4TxXSdBos3i7uOQ2V3aHtjdw71UKoLcav2o23lna+LDd+JnXmFcCeyd2jo9IH9EeHn8498c5H3/4OKgXfPxg0UDL"
    "D+JsHohJrMLPmvBYB+PQx+Hr66PRoPZzu/HzsP57dNWsv/LHu1ZFENeIZDV32X0z2mmTxIMhyzhKohq5coGVEWfBYiiSKEuCTMTy"
    "FvgReELFJcp6WDYgEHhxEWlLQdD+FJtdVq0OxLOt73cduGdR+i6IZVHIq+iLhNoXg6pvo2b0/XbVL1i8CUB/QvnuoDEbFo52/aY/"
    "yjiT+fU8B+VMtc99AP5WAkMV99SXGc51bFRtP39usQj1mygPfaNtFgc3LJrQ3kKBlIypTCQymYBVEKWs/gGx2G+cgZ2UaNTcZVig"
    "Jo/VnYd8asMDmA14naK21QJWE8qsAOgAgFjlOgNkoLov0K6E6VDTa7B3hJbFkPt6lsQrYzKg8WMUOJl8JBfcikA2pCrd0JdvX/mz"
    "RElwI0GsxtFnMGKQbmIBBKG/MfwgZ0EZwyRX0jIjCs83sIx3FdSwB5aB7Jp6ZQYA9cWLxQsYL8wVsRMoHJjOrgRtIGvUDFhgPVs8"
    "s4wXwJJAFag7OTVrPvJ2h0xSkNigK9BWhFY5L7gacFIWMDUYbPA5VXdE0zQ2kHVeRLMgBF6YyDAoNe9vlis04gBINkKnEtRgAuYI"
    "Tw/DA0igKGEF1ZI06WmAgXqhClEwXzVBpNMnBW7xTIZ283ysDhto/TGSwMjhHJUhEqmvDGybv5UR4NKsFCgOCDqH1jBxBnOTCFAZ"
    "WLXRF2O4b6CVAUYaQIg2PJBHeqN5z/+NYwHyALO3kbzTTRDBWrdk1wYB+N+TnKM9cfETIg4RSgqvJklx5gmKgBwmJU4UfJ4YHbK9"
    "Dgwk0/B+WIlif8CJAu1M8plJydhATBlOLRIV8VY01CIZPHQQAH2v+VwADVnCiwB4aALrNGaDyBTQGbISnxZaM67awvdavgJgX2En"
    "NJA0S0LuWMeQv/ICNmkahXxQAUTgsWISBzBxL9C6TFBSkNmk53QqAfNRATuImSzCOSyYkN3/nRghdKRISIwUf+ceSRKw7OtqMSe8"
    "FlBfr2gNTorjSJZygSQzRQZwECJNDohIEliWYz6QgmB6MWn/rrU9EnoD02sD0REDBGDvOBYEcSVTI1yszOAhQJzajp6aGwjYmaEw"
    "egGAwqNjrti6RXxn3BZOCl8ATnFhVjMr4/Z63DH2kes5C1JgMg8a0q7PutbChFjjVRS+VgwaUkQVAvwAB+dObn0IvTgHEMO11xVp"
    "YvtFF0SIIBIgVn2p/IlmtdXUi8LyBnGtzx9WOQDWgawZkdDGsgsqQhgagKa9icGeFb2PuFskBD4eTY5yy03krIjSEEwOZA4rvloa"
    "9iYP7jUI7kqv+vqlWgzpDJ2hBUM1NLnMc6gJElXCSHwIytHTMw/SFO2gXjSUQxEV1PlGpiDzC2k2zGgod4BhwxyFuibBAopWIYDa"
    "6ExYNUBYSCC4mIBQRodWkNi1E1XyzqAGrZaoVZk7C+KRZPDW9r4KkixmBtt+vttFA1M5KW8A6WzMos63G2r03LTMcYCam+VxtIgj"
    "3/DkW4sXW/znjEjb7AHL+4iZWbOGsCRxC3wMB0Y67TKzbzSllE8wRlJ5ZuJ0UYztYPZcCTMY2xUO0zJ/E+hi0KrqLj0nk65d/ooU"
    "cbv8/QRLW8X1Y4k36Woc/QPMmDkjyCN+o/+6kJHFAZjVPbRUnRui34WiarjK72FAc6f7HH7DcRFJAnSTcauAHMFTmDE9QqPaPeh6"
    "UyafgZhHN3OpC7u3A2oFwpw4wdkyBfCnAAJ1IGGdBrNKz9kpWp8XBEkAvAZmWoDLuzNMC8ZaHAWVZQS4eJ2j2a/SJ7q/ZHFvBu3F"
    "reO4691r6xrm8uNbD0fw64lehhiQEBUu0LoGsXpP6+iTb3GVb69raqgfVL7Ddn/2+nX1vGL0us7chIi01k77JFsVP0C173J1QxuJ"
    "/qgJGi+zMg0L48fF6tBQLEkkXagMJS1IKTiGAav3cNdnQRT3UfCS5LcD5RLaoCc9iDX7nEHpajkGy08uQO/hCsZUhEY7EqA5mmcG"
    "JuwClmpHL1uKHW1rIi5gKOM24smcC9J6HUXvKX61ncYW2jEuu9+rPKN1YL1yH+5aRRPUVh8H9UDcqmj6VGRAhvl4GhTBOCvy/vLz"
    "OZlVaCTaI/dwjT9bJ3KUDRGwR9o6rPf64j8iBA2Y9/r74jejhY6wwAzK50ASCN6Mw2pEhNoOQTMJkYzRoBur2VhNfgEKw19q1nuK"
    "p3JYEDepXLYHTTeta2J8IiNbcBdNQVYAydqCuaQQkFcSO5+JG4WdQTUPo6sjd8TBsnP9r8tPpr+uPvHsr9EMaM379DMjUOHjh5rf"
    "B0r+8pc+9Wj3iblPXPVhvxAUVZ1wMdkJWSI/zz79HH+CTufvT08NHMm4wGN7MQbrlawmGHK4NbNoMEKNkWfQ0fAX2aage0bBmGzl"
    "Mdpneq7iKRuyXhOnwQ861KvfrqnGDjrlvO3B0zqHJx5O3AIRY8E0yNBrOy6QuMhcHmc6BXZCW9FYW9662314hof68Mj28DY2xxii"
    "ep8Wq6ZaxjIsEJoVTXnuR43KTVeMatqCxQA8gu5C2iz2F7qRwAjJUdBsdRWO/MLMqgQSiY62uipJdHktSKgYWUHCVmWIWJUfHPQo"
    "gNaUSd+JfK77HFwDgdKIiKE+7S36QvwLhp0qEF+tv38RXKB5etjwmwPRgwGHi37f1AijhVgJ7bs+v4FFhq6j3hZzlT9jTaQZGVav"
    "d/KsuxbZvLOGZFpnDQu3ziqWct0zkbjrrkJp11lTlw6dTWoyorNFp2hY1tKOt7S+IRk62zXkQWebR8mFR/bskA5Le66QEQ/06WTr"
    "5RAulxoP9Hn8PG0x0tnMyZOVtaPO2roQeUQTkjP9/30924DJ17kIzbeln4SArdY8iQMmlXRCESytS2MOY7m1laMUD/eedYe+KHS8"
    "KPIMDBviNJzL8HOvkpdO9vkm1stmELsvfv3VLanX6wEK+k074AdBxR1xJewtuju99DrVLYh+fc5lpsRLjEs1wLOmIMjyUV98953w"
    "S3b7rdZsJ/6AjRFQW/BySRivPYCxK70RTMnjhzCGqDeEKakPods9jcH6g2+w2jFM3cuDWry0PcZDEoiQ+HA7ywu1uKaF5aG+Lzsi"
    "n/1VoHYLpDao3XbP40Dt7vsVoK6Stz6oq6y5h0Bd1ferQX0Yq6usyceB+vux2jbqX4qdZpMOM/ZlZzS8Q8S4o8jLjqNIV/vmkcTw"
    "WodzpW8PvA2Lksp+WyX3GWg8W2tZbILpxdF2MctV0gizN+U92mlY32vE1PFfpwXsvNboE9+Z+m9Ix/3WOL7rFWMOeNpbkDLueG/G"
    "PBD/jd/2nc7BRmv2OMqNfj0Qtg0t3lO4NZt631ZWSstTYPvsiffiu1i618rvwshCXdENW5PO2BKgEUeit32M8f4+dt0Fe6CcSPzZ"
    "7EQKxHT6eTToVgKfBpRikFEgQc3Etrj4iYs0ECFo8YufmuOyWtn/08eNjenyh8e1u8J6xyqg2n74uWwd6EYy4PZaymYmCPq0bd5S"
    "ngf3CAYJPTR8gD12tidZZkyiKtBSnRt5mqee98O39z79XFO1n/bNVNd03BHWGbKBxIvL/iJzNWiGqjhehFnFKWUR5JmKKTcM1oPu"
    "IAQTTqgUyOLhG35z48Es5oDACCyCA5qhqMFAuSBRQV5T7UYMHIjkCZWpKm/mA2j3JI55qgKThylyi54Ke1oxvmsKqwJNL/NhsUhA"
    "Z20up4pzDmlJQw742XwQk+ABCClgNZrSesB+jhVRRP3saFF8LHWEKZQ1HDTj1wOKAiMA6NysNWWzl1L+MOhQUC4ChQpkEM4VwJqz"
    "tMRdwZ133Sltkmho2KTFmqlqmKPDvB10OcA+VXke6RI/bGu+Tgt337TydVNNU/kNmsqoU0VZnB9SBNvESylebHTq0IYEmadacDZU"
    "8H4jJxI2fINpGLfLpYPWF27J4VHn7f2VHTqO2fstufKA9VnfXT8poW2TfFo+dqdh83Vjdw2+wsD7w4CvsMi+GnC8rVBSsh/I5bkx"
    "WowFhvkc8A2EU0cgWmwdpMo0hboWxbUtOkt0Ji3JOCZRNlQeSbaIMAma4qooITBFpKC0txzWG9+bRHF7c8FkM3mZYS1Q3GT7y2pG"
    "FjYMzaBUvI0wkyxrhsns0N2BpJanFOfjmE+nb2PfhuPOOEXVZDxQJkiiptILCCdRNsYiFwWGLmfwG+C9oiSFi/ytyZeAGl1FTU0K"
    "g7mzgwPTXJRrCdpoHmjMgh0Ikrd3EfRweRepvLOtl0xqpqr+fvek3hZiLVBW58yNNdZnPozvgnv9CPjPVbu/G8WYPPaSUwOa+kD1"
    "nAEsWRV3NTbNPMif0p6iTrX7CmJQh73aTif9/dVdUpDN7S5L6AkYA0P5n2WeopauEZap80jrDZW8UotBs+watEer8DRIwy9KP2tV"
    "nEWYiRTHrYqfAtj1nMmUvx/YGKTJ12ag1lrz11Fui38P3nmGOhoNKmbLEcmZQQ32pMI6g16dHds8XVdyOCHDXFYll5ItzarkFG31"
    "d+puuyo6B5MNrM1m4cKUuKI6bq7OvhYp1SoqcvRWppeRV81O8CLUvJNLYtS1yo4o9R8MPhPEB48QlV60Gnf+oItObZubIEkC05Lj"
    "hvbY72oplrhtYolVppZYn8RgE8OKtF4XmDetSHUNvxfwvaRbQRo2I5PmjqIRhoEAe7FgnYZzVKPARMPvXcwSrG1Kg+LwoOekSMjg"
    "mjYLk2BRBdLrznDbImKOMBHHkYs4ehRx0KD0/VqTBXbz4qpceu9KXcg/nao7gGZWC/ObYsw8aZfmzaQAUz5RRQEnBj9AGsYBnEWZ"
    "axtI4KpWygEX1xMPWjHOhlO+5gZ6ZES0xgH/T2OiSAbLgqXAJJ1VDS5a3qazpuKAzmqPEbrjoMgN3UtxLNFd7fFDZ4OKL1ZUL1bU"
    "3S+JHjv2WFUPfLKqOl8aaK5xTnc8seKgFfXLo9w+P5kGNadpZ0Dtt8d4EivDhz72vWIjzi0hui7Eji0a9E+rVEXtbUlFcu1DakU1"
    "rcOFTzHN+T0y3a/XEIG65p6w9SnMh9cQVrvovg2tR0z7S+qAkJZVEREtq2QCaq7To51WR49ultQZ36k9Jm2YP/EjFBt/hTmy2vRF"
    "QXIzqi7zHx238uqGa82b5Gcn5+PD09OLI/j35O352evz66YE7mhiDQ+izKIvnoptl64J0L6xIHEMAN1YeGWJbpmXtWMmHHpVTreC"
    "VUh54JtwXq5+JKSCc7AIkAb5KvG9cDm85i71LyUoDrrYklDfXn8gZrmU+EmXNBAbmHNfjQxj2URJPqVylqSZ3ORGmpzFgeBl0of9"
    "AeWHZL2MuZQ3Xd2iMdDOduz7F8dpLJ6P1tecraMzm4LIFGjAE87c+Vv3mpCL7JJ/cUpmNYnIzvjqSscUtG+ANG33xF4WYZzxDWvr"
    "4EZyQuxW7ymwSwB+Fmo8nVKlypv1UIH17Ovu9YfVunC7xjSjxQOlG9oMUXu3HNOrd7Y3JlGxyY55e1bFmywRHqn3oEV15f17YW8K"
    "DaB83WWdr4seQAdfSnzaQ2Iuf3bfb3RAohH2Zg5eCGXEEBWeNPIY9tb4NYUqLzXSNV97Z1LrgHkWr3dN1C2nDHsX6dkAtRcjkJGM"
    "/4fKjfeH9UnFSjazm96xsNdiai4inOTa78ldEuQimAe3gjcbtp5cX/X96fMITy3911MkOqBlK78RMLD3j6o3EObmtslQnAX3OAQm"
    "2TXmshGDjlm8JcJRVc7wRiZFC7jLwF76uxdF8Jke3cC3R4IwVGVaiNN/nh3WfXxNIDibBUOFpdxzOPRePSAqQWYiysF+eKMGYx5A"
    "oH/O1pawqnxon1kxRHco1g3Brzvi5Qc8HGiluSFMF4BbPn7zoIxxffOTC83QhpnIY6CVU9Wfj6nN5ji1I1AkVN4ABWNSN96dUj4+"
    "VjTs34qlyxcd70p4LC0XmP3cDILZS2b00oy9dBygDRUDzcTQKL6v32XBG2wwqD976WqIloL4RuWwzsTizkoqfOvFMj36AkVgQ4Mj"
    "DtOuUwwXJNSuoG8HNmw7MJeUMUbErdbp0BTpQmP/iSzupEybIVH9qfYOAGtR68jwwlE6SjJYB4tXsX1sQpIclwpEhv4snIaslqfG"
    "AGCrBR/ZgFWkN7RjhIRSI8/ndA0G1oXu6h4eaMEe4sPhDN/H6Fc7yXEukuqabnbDJlTX0XofP378AEIJqL6SxDCta7HJNxyx3WGt"
    "xfYzWk/v8u2rD7UKQLZZK9Yd9s3FedFjLK9/WD+YKrzeHQJ2DKDufj0xOu4le4LoZROiIvvAkUFD40Y+RUJTVVRPAaEIpBsJ2Hq9"
    "O1V/ffVrBN+sscqsKecl2cfeD/++xndN0TSoBaC7RT2nQQ/Y9K4aVVn4WG00+CneRidlgIrO2aweR+IzVtZsxJgsHNXpvSf/Orvz"
    "bxuf9MDEd1loorkBFFalGVqWm8iZqj/a5R6EMrqJnRRkOeNlfhAbyJ65tPf8YtaIdg/q3j3j9jPxGzZSq90l2Y572zp5rdu3JtSs"
    "Y1QMk6O7op456UkRDB8jeQ1/9/Yvc8fgye3/gEau7bNeJBbBKItyWdlfgI/qUaPiMW958Xth3nNB2OoWVFo0KyhsZ2jASHGrJZ5o"
    "qzeQvUvAA+ggx9cqdeqZVJt5NsjnUNMbPeRD9yIbKSe8TVfRWv3+MC3UzSsXWRyFEcb8AB/8lhQDAJYNVPANefsQGj8LoggimvKN"
    "vWhv76kqvPtfe7VsQBkrdD8Z3e7dZ0pal49oG50ExCL9TWWG79AFBR2vVGpfzvNIsvt4wLRnTH1YOmdDsfXkkxwVG7/TGvmUQ+8s"
    "4KikMkb4ZZvq/SSDUryVmnpmSu0QQaqnp/u192B4JXt71MTfU5wjSsNNPMyAJtdAfXS+BLqqKK0CgEDznsL6CEYGJz3rDJX3hJ/0"
    "IbMbSZu0OytDsrcH1lzqssjhtztNoQBM6F2AeLntjnvkzWCykWqhCyNiKA7CIZ12gll3BtmS/K8l6VutkZMC0FzmYciR/Ct8ERBM"
    "pK6NQLcI+6JXHTBrRAb70E1kAjs5OqsJNehmMq8GLdR8h7KYvtUOz8gHxnBqnZwffxL29nUZOE5414HyAHI+I08o5Rh0A4iYzyuV"
    "C7S55qfsAwm/uXh/eXRkGUj+u4zg7CPT6qTijPRq/OGah1cbW+Mqs7c9DxjYcQOqP2/VACQxveRIiRlygeeQ5cNjyzGlXGDLr5wm"
    "dXkgbGLijMQxnTNSG5oL85WYsx6cjzIPzcNmIPnxQTzWICCZ6WBkJUcnWj01Qs9c8Ex0YFFlPCV5g0/C7RyjGLgAqfz2lGE3TR22"
    "SjgeJbCNoIUReq7uBt8R0FVBMT9DNEP7QgI+vIFqrZ7ZiqdqeuESVWxXrNU1HQPl9uqd/YtmXbM4af7AFEwT3KR7cY2R/YS1B4f3"
    "Gvtz+GP8u4nDU5dnRrvu3sLyD6KH7068NyKfmNcn3Ds65tknoM0qcMp6hpJKPCo2WSjmNMVvi1BC4Yi5V5UaLGc9ICVO7tPRbp8e"
    "fsWb/6iO6DSIFsg92+YAGj914WbEFRCvuYeE6h5VcoVjjZ/Rh/YI7Pq4MJvAOVaB/xBT1boie3cyqIOArECctAnc5V6MXPdofN3q"
    "3j16coaew9mhf5/zv4f4ga8GcqYmvRdI8x6yRDZ6lHCQ4MMqeEbGN2UpowcZkB/fIuPHcxEkuCGMmMrOiwqnFDQ/5WJdiquRxYY8"
    "4arVapmpz59dDlRGMzocdi2FGJEOygMsY36PpdoRfsngWBtRh2+iosgBW/SF6JlXg0ebhEwyQmBYlqI9+9gnJTsZ+yp7x1NWo9R8"
    "ILue/n2ih+I1Giu+nWC8lPngZjAZwIE/J9Oa85/Yp+C7ap1adZq3Etcr8J0d8ddBRza2WYBzojvE1O2AZSTd4fKu7ebjADNzvU+z"
    "gJz0vgvOvGemGDTeYUb9VR7+OXvoBv6qbTRbaF1sj9xClodoHnqTecewP4fd8SB4a1KCO9+eFT1dYlqm7njhFINMfbeukjaF/Xt8"
    "eL83njt+AAc7Dn3zoHbOt2ulN6noudlhp6lr6Ng3cd32Nk7mFRkMRMMkMPqQY3c2RdU8KL25ufGn/plnsk3QjuJ1uOB/wnT2cXPy"
    "aM+LItvb3FSYEER6bKjym03TQm/+E3qbof74c+tOw2g1K+4C9qy46OSTQG9E+smgevkRhLp5Jhu5hHSknOIgd+QALe6HQpykmDYJ"
    "qh5UNtEE+b1KGCHHJynRjMLX3AN78sNBgYDRrqc3z/OINAjpa3alSvfSuwXTvjn+Dp/Rc29235CvgjwFMCjyiHmNqdbXTZqVeaa0"
    "JL0PJ9q4nJpM50TmIeIoyNAGYMcY+9pwZMouQFXGdysitIDAbED1hiOhXMPbD7qc/CJDd1yYKXzuk1+k5tfNcdQ9s47RkF0xsJtR"
    "2lotS320VSbo+9O5NG+fyek+6WBbz0/XB1HCF1LIPs5VYZJsaXBYlkMiemOxTQtFjBH0eudqSoE6lG7h51TdgVy4Sfg9R/uuKLYQ"
    "UxWWJIT4NTMjqGhDM4AW8EknwbKwvrscj1Q5vn/KKNgeisOYgybGfDMnA+2UHskPMICSIDfyBWUS74yHIhytjiVsOpEuGthChAFh"
    "x9yNMf/rAHrhDdJzEMa3MA4F0hlIc0Hl3kLrCKF6Ev9Plh//A1BLAwQUAAAACAAFAI1dcvUQZWgDAACcDAAACwAAAHdyYXBwZXIu"
    "Y3BwrVZZb9NAEH7Pr5gGqYojq4mTXmoIEgTEOyoSEkJR7Gwaq65dOU7D0UpcLRGiLQ/laMtR1CIqEG2F+gC0wI+hTsK/YHbtOLYx"
    "TQ/7wV7P7nzfzOzMziYSkIPGwntzcd18Mttanx2Bxsrun1dfwCA3japOUsUikbQi0aG58rD1Yb25ds989KPxbIeHg5+rIBm3JkkF"
    "WjsPmkubkTOyKinVIoGzFaMoq0Zf+ZxXpsiiRxYtVAyprxx1SYhfMDml+0WipHoFBf8KSa+qUtkrq6qycaszEUEHia5CNBeFO5EI"
    "mkt9Rm/z1KiYpKkVA6ooHs4bEC/yoGjqGNTsb5kHqiHW7C/+07XpFF2sVQ0OMQEfnWAUVbCCaCEjFGqhAlWminR5JjLjNgGjIBzB"
    "BD+lj46hOHSMBvw0qVBoUl1pCuH4Q3G6Ug2HRDV8KBVLzOMyWeli1LTgBLEw3aw8W0zTw80tBqaHw1Rzjbv7KnbJElFKh0mW7kLW"
    "HyZZfxeygTDJBrqQDYZJNtiFbChMsqFDyfD4zetjYogb5yAegTaw3E/HG1T5kUQCrtIWAjnWQyBhD0bAnK1jazS3vpnLm2Z9By5e"
    "G01cGs2B+foFD+bcPE426k/hyuUL53/fvU+BWr+WzNU3IADKzcdvM1CaMPLIBCg1332yoeZmsekiSGNt39xfjCWzCCzwINBvmocU"
    "/Q7wkM4imcC5Q2O1ucPiUpFvk/+GiZ1M3ifgFIvbRlt/rL22T7UpTS5CXFTGIQvJTMQDgNI8Ze9MiZqmgEbXlgpKhVhCiokEAQBS"
    "jQp5wD1wJuUSxDwWtIU9TGoHJC+rJY1ureV9r1SjL9zkXmTiuHYy2Jj0YVZ5IKrqZEEazytkiigdKDSnFx2z3sw9zgKZAYIu+Y06"
    "lTknNMSJk71tnLOBNPATRieQPUgzPQ09iOA3gu6KLnnjznYpCymqY48FzlrlOvT9ycgxK101xvBYsFygST+QcEKgtBeIXY2CkWK0"
    "cXO19sCDWiQKMcj1G5hsbqWMu5XrEuvWWOXNvWVza6V9XuCluTG/hQfC4sfW9p5d4hu7sYOv9IDA6zfHA96iD74vmPWNxvPPjZfb"
    "OIVvG+Df+rby5+hFHtdqnr+yt47bpePUUnDVUBCq2tZyUkTopMTxFFOe+CVZ+GYifwFQSwECFAMUAAAACADbvoxd38gYc1wdAACL"
    "tgAACAAAAAAAAAAAAAAApIEAAAAAYXN0Yy5jcHBQSwECFAMUAAAACADbvoxdFF+n8X8AAAC7AAAABgAAAAAAAAAAAAAApIGCHQAA"
    "YXN0Yy5oUEsBAhQDFAAAAAgAdL+MXW5NS8/ZAgAAqAsAAAcAAAAAAAAAAAAAAKSBJR4AAGF0Yy5jcHBQSwECFAMUAAAACAB0v4xd"
    "RgEyjHEAAADiAAAABQAAAAAAAAAAAAAApIEjIQAAYXRjLmhQSwECFAMUAAAACAB0v4xd6ouONmsWAAAAjAAABwAAAAAAAAAAAAAA"
    "pIG3IQAAYmNuLmNwcFBLAQIUAxQAAAAIAHS/jF3SIkfS2gAAAPUCAAAFAAAAAAAAAAAAAACkgUc4AABiY24uaFBLAQIUAxQAAAAI"
    "ANu+jF39EeureAIAAFIKAAAHAAAAAAAAAAAAAACkgUQ5AABjb2xvci5oUEsBAhQDFAAAAAgABQCNXd47BnjkAQAAngUAAAoAAAAA"
    "AAAAAAAAAKSB4TsAAGNydW5jaC5jcHBQSwECFAMUAAAACAAFAI1d/Bn0L4oAAAD6AAAACAAAAAAAAAAAAAAApIHtPQAAY3J1bmNo"
    "LmhQSwECFAMUAAAACAB0v4xdBsxICLdpAACnSQIAEwAAAAAAAAAAAAAApIGdPgAAY3J1bmNoL2Nybl9kZWNvbXAuaFBLAQIUAxQA"
    "AAAIAHS/jF1WKA5LxB0AAD5mAAAPAAAAAAAAAAAAAACkgYWoAABjcnVuY2gvY3JubGliLmhQSwECFAMUAAAACADbvoxdt+mzoiAK"
    "AAC3IwAADAAAAAAAAAAAAAAApIF2xgAAZW5kaWFubmVzcy5oUEsBAhQDFAAAAAgA276MXSG89UQkCwAAxE8AAAcAAAAAAAAAAAAA"
    "AKSBwNAAAGV0Yy5jcHBQSwECFAMUAAAACADbvoxd6rk2gpkAAACgAgAABQAAAAAAAAAAAAAApIEJ3AAAZXRjLmhQSwECFAMUAAAA"
    "CADbvoxdko+VvjwDAADABQAABgAAAAAAAAAAAAAApIHF3AAAZnAxNi5oUEsBAhQDFAAAAAgA3b6MXUPkLGXaAQAAGgYAAA8AAAAA"
    "AAAAAAAAAKSBJeAAAGZwMTYvYml0Y2FzdHMuaFBLAQIUAxQAAAAIAN2+jF3TxYWjwA4AAO1VAAALAAAAAAAAAAAAAACkgSziAABm"
    "cDE2L2ZwMTYuaFBLAQIUAxQAAAAIANu+jF2WtbLe2ggAALMrAAAJAAAAAAAAAAAAAACkgRXxAABwdnJ0Yy5jcHBQSwECFAMUAAAA"
    "CADbvoxdLUCBB+UAAADzAQAABwAAAAAAAAAAAAAApIEW+gAAcHZydGMuaFBLAQIUAxQAAAAIAAUAjV1Kke5H8AEAAOYFAAAPAAAA"
    "AAAAAAAAAACkgSD7AAB1bml0eWNydW5jaC5jcHBQSwECFAMUAAAACAAFAI1d6pk8io8AAAAGAQAADQAAAAAAAAAAAAAApIE9/QAA"
    "dW5pdHljcnVuY2guaFBLAQIUAxQAAAAIAHS/jF0cQG4EKlMAAKC+AQAYAAAAAAAAAAAAAACkgff9AAB1bml0eWNydW5jaC9jcm5f"
    "ZGVjb21wLmhQSwECFAMUAAAACAB0v4xdpzyPLu0NAADvLAAAFgAAAAAAAAAAAAAApIFXUQEAdW5pdHljcnVuY2gvY3JuX2RlZnMu"
    "aFBLAQIUAxQAAAAIAHS/jF0bu7/fVx0AAKBhAAAUAAAAAAAAAAAAAACkgXhfAQB1bml0eWNydW5jaC9jcm5saWIuaFBLAQIUAxQA"
    "AAAIAAUAjV1y9RBlaAMAAJwMAAALAAAAAAAAAAAAAACkgQF9AQB3cmFwcGVyLmNwcFBLBQYAAAAAGQAZAJAFAACSgAEAAAA="
)


def _native_cc():
    for c in ("clang++", "g++", "c++", "clang"):
        w = shutil.which(c)
        if w:
            return w
    return ""


def _native_unpack(force=False):
    """把内嵌源码解到 ~/.unity_native/src。"""
    try:
        if (not force) and os.path.exists(os.path.join(NATIVE_SRC, "wrapper.cpp")) \
                and os.path.exists(os.path.join(NATIVE_SRC, "astc.cpp")):
            return True
        import base64 as _b64, zipfile as _zip
        os.makedirs(NATIVE_SRC, exist_ok=True)
        raw = _b64.b64decode(NATIVE_ZIP_B64)
        with _zip.ZipFile(io.BytesIO(raw)) as z:
            z.extractall(NATIVE_SRC)
        return True
    except Exception as e:
        NATIVE["err"] = "源码解包失败: %s" % e
        return False


def _native_load():
    """尝试加载已编译好的 .so。成功返回 True。"""
    if NATIVE["lib"] is not None:
        return True
    if not os.path.exists(NATIVE_LIB):
        NATIVE["err"] = "尚未编译"
        return False
    try:
        import ctypes as C
        lib = C.CDLL(NATIVE_LIB)
        P, L, I = C.c_void_p, C.c_long, C.c_int
        lib.texdec_astc.argtypes = [P, L, L, I, I, P]
        lib.texdec_astc.restype = I
        lib.texdec_pvrtc.argtypes = [P, L, L, P, I]
        lib.texdec_pvrtc.restype = I
        for fn in ("texdec_etc1", "texdec_etc2", "texdec_etc2a1", "texdec_etc2a8"):
            f = getattr(lib, fn)
            f.argtypes = [P, L, L, P]
            f.restype = I
        U = C.c_uint32
        for fn in ("texdec_bc1", "texdec_bc3", "texdec_bc4", "texdec_bc5",
                   "texdec_bc6", "texdec_bc7", "texdec_atc_rgb4", "texdec_atc_rgba8"):
            f = getattr(lib, fn)
            f.argtypes = [P, U, U, P]
            f.restype = I
        lib.texdec_crunch.argtypes = [P, U, U, U, P, C.POINTER(I), I]
        lib.texdec_crunch.restype = I
        NATIVE["lib"] = lib
        NATIVE["err"] = ""
        NATIVE["built_at"] = int(os.path.getmtime(NATIVE_LIB))
        return True
    except Exception as e:
        NATIVE["err"] = "加载失败: %s" % e
        return False


def _native_build():
    """解包源码并编译 libtexdec.so。返回 (ok, log)。"""
    if NATIVE["building"]:
        return (False, "正在编译中")
    NATIVE["building"] = True
    try:
        if not _native_unpack():
            return (False, NATIVE["err"])
        cc = _native_cc()
        if not cc:
            NATIVE["err"] = "没有 C++ 编译器, 先在 Termux 执行: pkg install clang"
            return (False, NATIVE["err"])
        tmp = NATIVE_LIB + ".tmp"
        if os.path.exists(tmp):
            os.remove(tmp)
        cmd = [cc, "-std=c++11", "-O3", "-fno-strict-aliasing", "-shared", "-fPIC", "-I."] \
            + NATIVE_SRCS + ["-o", tmp]
        t0 = time.time()
        pr = subprocess.run(cmd, cwd=NATIVE_SRC, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, timeout=900)
        log = (pr.stdout or b"").decode("utf-8", "replace")
        NATIVE["log"] = log[-4000:]
        if pr.returncode != 0 or not os.path.exists(tmp):
            NATIVE["err"] = "编译失败(返回码 %d)" % pr.returncode
            return (False, NATIVE["log"] or NATIVE["err"])
        os.replace(tmp, NATIVE_LIB)
        NATIVE["lib"] = None
        ok = _native_load()
        NATIVE["log"] = (NATIVE["log"] + "\n[编译耗时 %.1fs] %s" % (time.time() - t0, cc)).strip()
        if not ok:
            return (False, NATIVE["err"])
        _log("原生解码库就绪 · %s · %.1fs" % (os.path.basename(cc), time.time() - t0))
        return (True, NATIVE["log"])
    except subprocess.TimeoutExpired:
        NATIVE["err"] = "编译超时(>15min)"
        return (False, NATIVE["err"])
    except Exception as e:
        NATIVE["err"] = "编译异常: %s" % e
        return (False, str(e))
    finally:
        NATIVE["building"] = False


def _native_call(name, data, w, h, *args):
    """调 .so 里的解码函数, 返回 RGBA bytes 或 None。C 侧输出是 BGRA, 这里换回来。"""
    lib = NATIVE["lib"]
    if lib is None or not data:
        return None
    try:
        import ctypes as C
        n = len(data)
        buf = C.create_string_buffer(bytes(data) + b"\0" * 64, n + 64)  # 尾部留白: 参考实现会越界读
        out = C.create_string_buffer(w * h * 4)
        fn = getattr(lib, name)
        cp = C.cast(buf, C.c_void_p)
        op = C.cast(out, C.c_void_p)
        if name == "texdec_astc":                       # (d, w, h, bw, bh, out)
            rc = fn(cp, w, h, args[0], args[1], op)
        elif name == "texdec_pvrtc":                    # (d, w, h, out, two) —— out 在 two 前面
            rc = fn(cp, w, h, op, args[0])
        else:                                           # (d, w, h, out)
            rc = fn(cp, w, h, op)
        if rc != 1:
            return None
        b = out.raw
        px = bytearray(b)
        px[0::4] = b[2::4]
        px[2::4] = b[0::4]
        return bytes(px)
    except Exception:
        return None


def native_etc(data, w, h, kind):
    m = {"etc1": "texdec_etc1", "etc2": "texdec_etc2",
         "etc2a1": "texdec_etc2a1", "etc2a8": "texdec_etc2a8"}
    fn = m.get(kind)
    return _native_call(fn, data, w, h) if fn else None


def native_astc(data, w, h, bw, bh):
    return _native_call("texdec_astc", data, w, h, bw, bh)


def native_pvrtc(data, w, h, two):
    return _native_call("texdec_pvrtc", data, w, h, 1 if two else 0)


_NATIVE_BC = {"bc1": "texdec_bc1", "bc3": "texdec_bc3", "bc4": "texdec_bc4",
              "bc5": "texdec_bc5", "bc6": "texdec_bc6", "bc7": "texdec_bc7",
              "atc_rgb4": "texdec_atc_rgb4", "atc_rgba8": "texdec_atc_rgba8"}


def native_bc(data, w, h, kind):
    """BC1/BC3/BC4/BC5/BC6H/BC7 与 ATC。BC 系列只有原生实现(纯 Python 没做)。"""
    fn = _NATIVE_BC.get(kind)
    return _native_call(fn, data, w, h) if fn else None


def native_crunch(data, w, h):
    """CRN(Unity Crunch / Crunch) 解包: 先在 C 里解容器到 DXT/ETC 块再解成 RGBA。"""
    lib = NATIVE["lib"]
    if lib is None or not data:
        return None
    try:
        import ctypes as C
        n = len(data)
        buf = C.create_string_buffer(bytes(data), n)
        out = C.create_string_buffer(w * h * 4)
        fmt = C.c_int(0)
        for unity in (1, 0):
            rc = lib.texdec_crunch(C.cast(buf, C.c_void_p), C.c_uint32(n),
                                   C.c_uint32(w), C.c_uint32(h),
                                   C.cast(out, C.c_void_p), C.byref(fmt), C.c_int(unity))
            if rc == 1:
                b = out.raw
                px = bytearray(b)
                px[0::4] = b[2::4]
                px[2::4] = b[0::4]
                return bytes(px)
        return None
    except Exception:
        return None


_native_load()


# ---- 未转换素材归档(分级支持 L2): 解不了的原样留下 + 给出转译命令 ----
UNSUP_ROOT = "未转换"
UNSUP_MAX_BYTES = 800 * 1024 * 1024
UNSUP_TOOLS = {
    "VRAM压缩(ETC2)": ("ETC2 / EAC（Android 上 Godot 的 VRAM Compressed 就是它）",
                       "etcpak -d <文件> out.png\n"
                       "PVRTexToolCLI -i <文件> -d out.png\n"
                       "没有文件头时要先指定 <宽>x<高>，尺寸在本目录 README 的尺寸分布里"),
    "VRAM未压缩": ("未压缩原始像素", "按尺寸用 Pillow 直接还原: Image.frombytes(..., raw)"),
    "Basis Universal": ("Basis Universal (UASTC)", "basisu -unpack <文件>"),
    "Basis": ("Basis Universal (ETC1S / UASTC)",
              "basisu -unpack <文件>\n"
              "basisu -ktx2 <文件> -unpack      # 若是 KTX2 容器"),
    "Basis 通用": ("Basis Universal (UASTC)", "basisu -unpack <文件>"),
    "ETC2": ("ETC2 / EAC",
             "etcpak -d <文件> out.png\n"
             "PVRTexToolCLI -i <文件> -d out.png"),
    "ASTC": ("ASTC", "astcenc -d <文件> out.png <宽>x<高>"),
    "PVRTC": ("PVRTC", "PVRTexToolCLI -i <文件> -d out.png"),
    "BASIS": ("Basis Universal (ETC1S / UASTC)",
              "basisu -unpack <文件>"),
    "KTX2": ("Basis Universal in KTX2", "basisu -ktx2 <文件> -unpack"),
    "PKM": ("ETC1 / ETC2 / EAC (PKM 容器)",
            "etcpak -d <文件> out.png\nPVRTexToolCLI -i <文件> -d out.png"),
    "ASTC": ("ASTC", "astcenc -d <文件> out.png <宽>x<高>"),
    "PVR": ("PVRTC (PVR 容器)", "PVRTexToolCLI -i <文件> -d out.png"),
}


CARVE_MAGIC = (
    (b"\xabKTX 20\xbb\r\n\x1a\n", "ktx2"),      # Basis 的 KTX2 容器
    (b"Basis", "basis"),                             # ETC1S / UASTC 裸流
    (b"PKM ", "pkm"),                                # ETC1/ETC2
    (b"\x13\xab\xa1\x5c", "astc"),                   # ASTC
    (b"\x50\x56\x52\x03", "pvr"),                     # PVRTC
)


def _unsup_carve(data):
    """在封装数据里找压缩纹理魔数, 从魔数处截到尾部, 返回 (扩展名, 载荷)。"""
    best, best_ext = None, None
    for magic, ext in CARVE_MAGIC:
        k = data.find(magic)
        if k >= 0 and (best is None or k < best):
            best, best_ext = k, ext
    if best is None:
        return "", data
    return "." + best_ext, data[best:]


def _unsup_put(out, fmt, fname, data):
    """无法解码的压缩纹理原样归档; 返回路径, 超限返回 None。"""
    d = os.path.join(out, UNSUP_ROOT, _safe_name(fmt) or "未知")
    os.makedirs(d, exist_ok=True)
    base = os.path.splitext(_safe_name(fname))[0] or "tex"
    ext = os.path.splitext(fname)[1] or ".bin"
    p = os.path.join(d, base + ext)
    k = 2
    while os.path.exists(p):
        p = os.path.join(d, "%s_%d%s" % (base, k, ext))
        k += 1
    try:
        if _unsup_put.used + len(data) > UNSUP_MAX_BYTES:
            return None
        with open(p, "wb") as f:
            f.write(data)
        _unsup_put.used += len(data)
        return p
    except Exception:
        return None


_unsup_put.used = 0


def _unsup_readme(out, stats):
    """生成未转换/README.txt: 每种格式的数量、体积、尺寸分布和转换命令。"""
    if not stats:
        return
    L = ["未转换素材清单", "=" * 28, "",
         "这些是手机端没有解码器的压缩纹理, 已按格式分类保留原始文件。",
         "整包拷到电脑后, 按下面的命令逐个转成 PNG。", ""]
    for fmt, v in sorted(stats.items(), key=lambda x: -x[1]["n"]):
        name, cmd = UNSUP_TOOLS.get(fmt, (fmt, "(暂无对应工具, PC 上用同类解包器处理)"))
        L.append("[%s]" % fmt)
        L.append("  格式: %s" % name)
        L.append("  数量: %d 个, 共 %.1f MB" % (v["n"], v["w"] / 1048576.0))
        if v.get("skipped"):
            L.append("  另有 %d 个超过 %dMB 归档上限未落盘"
                     % (v["skipped"], UNSUP_MAX_BYTES // 1048576))
        dims = v.get("dims")
        if dims:
            L.append("  尺寸分布: " + ", ".join(
                "%s x%d" % (k, c) for k, c in dims.most_common(4)))
        L.append("  转换命令:")
        for ln in cmd.split("\n"):
            L.append("    " + ln)
        L.append("")
    try:
        with open(os.path.join(out, UNSUP_ROOT, "README.txt"), "w",
                  encoding="utf-8") as f:
            f.write("\n".join(L))
    except Exception:
        pass


GODOT_STEX_FMT = {0: "无损 PNG", 1: "有损 WebP",
                  2: "VRAM压缩(ETC2)", 3: "VRAM未压缩", 4: "Basis Universal"}


def _godot_head(data):
    """读 GDST/GTS2 头做诊断: 返回 (ver, w, h, fmt名) 或 None。"""
    try:
        if len(data) < 20:
            return None
        if data[:4] == b"GDST":
            ver = int.from_bytes(data[4:8], "little")
            w = int.from_bytes(data[8:10], "little")
            h = int.from_bytes(data[10:12], "little")
            fmt = int.from_bytes(data[16:20], "little")
            return ver, w, h, GODOT_STEX_FMT.get(fmt, "格式%d" % fmt)
        if data[:4] == b"GTS2":
            w = int.from_bytes(data[8:12], "little")
            h = int.from_bytes(data[12:16], "little")
            fmt = int.from_bytes(data[16:20], "little")
            return 4, w, h, GODOT_STEX_FMT.get(fmt, "格式%d" % fmt)
    except Exception:
        pass
    return None


def _godot_import_map(zf, infos):
    """解析 *.import 里的 dest_files, 反查源资源路径, 让产物名可读。"""
    m = {}
    for info in infos:
        if not info.filename.lower().endswith(".import"):
            continue
        try:
            raw = zf.read(info)
            txt = raw.decode("utf-8", "ignore")
        except Exception:
            continue
        src = info.filename[:-len(".import")]
        for line in txt.splitlines():
            line = line.strip()
            if not line.startswith("dest_files"):
                continue
            for part in line.split('"'):
                part = part.strip()
                if part.startswith("res://") and part.lower().endswith(
                        (".stex", ".ctex")):
                    m[part.rsplit("/", 1)[-1].lower()] = src
    return m


def _godot_worker(apks, out, do_tex, do_audio, do_generic):
    """Godot 3/4 直解: 纹理/音频按魔数取载荷, 产物落 贴图 / 音频。"""
    t0 = time.time()
    try:
        img_dir = os.path.join(out, "贴图")
        aud_dir = os.path.join(out, "音频")
        os.makedirs(img_dir, exist_ok=True)
        os.makedirs(aud_dir, exist_ok=True)

        with LOCK:
            STATE["phase"] = "godot_scan"
            STATE["cur"] = ""
        _log("正在扫描包内条目(数万个文件时要几秒)…")
        jobs = []       # (zip路径, ZipInfo, 类型)
        imports = []
        for zp in apks:
            with zipfile.ZipFile(zp) as zf:
                for info in zf.infolist():
                    if info.is_dir() or info.file_size <= 0:
                        continue
                    low = info.filename.lower()
                    if low.endswith(".import"):
                        imports.append((zp, info))
                    if low.endswith(GODOT_IMG_EXT):
                        if do_tex:
                            jobs.append((zp, info, "img"))
                    elif low.endswith(GODOT_AUD_EXT):
                        if do_audio:
                            jobs.append((zp, info, "aud"))
                    elif low.endswith(GODOT_RAW_EXT):
                        if do_generic:
                            jobs.append((zp, info, "raw"))

        dmap = {}
        by_zip = {}
        for zp, info in imports:
            by_zip.setdefault(zp, []).append(info)
        for zp, group in by_zip.items():
            try:
                with zipfile.ZipFile(zp) as zf:
                    dmap.update(_godot_import_map(zf, group))
            except Exception:
                pass

        with LOCK:
            STATE["phase"] = "godot"
            STATE["processed"] = 0
            STATE["total"] = len(jobs)
        _log("Godot 素材 %d 个(纹理 %d / 音频 %d / 原图 %d), 开始提取…"
             % (len(jobs),
                sum(1 for j in jobs if j[2] == "img"),
                sum(1 for j in jobs if j[2] == "audio" or j[2] == "aud"),
                sum(1 for j in jobs if j[2] == "raw")))
        if not jobs:
            _log("包里没有可直取的纹理/音频(可能整包加密或用了自定义导出模板)")

        use_pil = True
        try:
            from PIL import Image as _Img
        except Exception:
            use_pil = False
            _log("没装 Pillow, WebP/JPEG 无法转 PNG, 只保留 PNG 原字节")

        zcache = {}
        bad_kinds = {}
        unsup_stats = {}
        _unsup_put.used = 0
        for idx, (zp, info, kind) in enumerate(jobs):
            PAUSE_EVT.wait()
            name = info.filename.rsplit("/", 1)[-1]
            low = info.filename.lower()
            with LOCK:
                STATE["cur"] = name
            try:
                zf = zcache.get(zp)
                if zf is None:
                    zf = zcache[zp] = zipfile.ZipFile(zp)
                data = zf.read(info)
                is_aud = low.endswith(GODOT_AUD_EXT)
                got = _godot_payload(data)
                if not got:
                    hdr = _godot_head(data)
                    # L3: 内置 ETC 解码器先试一把(VRAM 压缩纹理)
                    if hdr and hdr[1] and hdr[2] and not is_aud:
                        eimg, ekind, eoff = _godot_etc(data, hdr[1], hdr[2])
                        if eimg is not None:
                            srcp = dmap.get(name.lower(), "")
                            if not srcp:
                                srcp = re.sub(r"-[0-9a-f]{8,}\.[A-Za-z0-9]+$", "",
                                              info.filename)
                                srcp = re.sub(r"\.stex$|\.ctex$", "", srcp, flags=re.I)
                            eflat = (srcp.replace("/", "__").lstrip(".") or name)
                            epng = os.path.join(img_dir, eflat + ".png")
                            if not os.path.exists(epng):
                                eimg.save(epng, compress_level=PNG_COMPRESS)
                            with LOCK:
                                STATE["ok"] += 1
                                STATE["processed"] += 1
                                STATE["etcdec"] = STATE.get("etcdec", 0) + 1
                                n_etc = STATE["etcdec"]
                            if n_etc <= 8:
                                _log("压缩纹理解出 %s · %s · %dx%d (数据偏移 %s)"
                                     % (name, ekind.upper(), hdr[1], hdr[2],
                                        ("%d" % eoff) if eoff >= 0 else "文件尾"))
                            continue
                    key = (hdr[3] if hdr else "无头/未知")
                    bad_kinds[key] = bad_kinds.get(key, 0) + 1
                    if not is_aud:
                        # L2: 剥壳后原样归档, 不丢数据
                        srcp = dmap.get(name.lower(), "")
                        if not srcp:
                            srcp = re.sub(r"-[0-9a-f]{8,}\.[A-Za-z0-9]+$", "",
                                          info.filename)
                            srcp = re.sub(r"\.stex$|\.ctex$", "", srcp, flags=re.I)
                        flatname = (srcp.replace("/", "__").lstrip(".") or name)
                        cext, payload = _unsup_carve(data)
                        key2 = cext[1:].upper() if cext else key
                        saved = _unsup_put(out, key2, flatname + cext, payload)
                        st = unsup_stats.setdefault(
                            key2, {"n": 0, "w": 0, "skipped": 0,
                                  "dims": __import__("collections").Counter()})
                        if saved:
                            st["n"] += 1
                            st["w"] += len(payload)
                            with LOCK:
                                STATE["unsup"] += 1
                        else:
                            st["skipped"] += 1
                        if hdr and hdr[1] and hdr[2]:
                            st["dims"]["%dx%d" % (hdr[1], hdr[2])] += 1
                    with LOCK:
                        STATE["processed"] += 1
                        nbad = STATE["fail"] + STATE["unsup"]
                    if nbad <= 6:
                        _log("未解出, 原样归档 %s · %s" % (
                            name,
                            ("头 GDST v%d %dx%d 数据格式=%s" % hdr) if hdr
                            else "既无纹理解析头也搜不到 PNG/WebP/Ogg 魔数"))
                    continue
                gkind, payload = got
                src_path = dmap.get(name.lower(), "")
                if not src_path:
                    src_path = re.sub(r"-[0-9a-f]{8,}\.[A-Za-z0-9]+$", "",
                                      info.filename)
                    src_path = re.sub(r"\.stex$|\.ctex$", "", src_path,
                                      flags=re.I)
                flat = src_path.replace("/", "__").lstrip(".")

                exist_hit = None
                if is_aud:
                    for e in (".ogg", ".wav", ".mp3", ".m4a", ".bin"):
                        cand = os.path.join(aud_dir, os.path.splitext(flat)[0] + e)
                        if os.path.exists(cand) and os.path.getsize(cand) > 0:
                            exist_hit = cand
                            break
                else:
                    cand = os.path.join(img_dir, os.path.splitext(flat)[0] + ".png")
                    if os.path.exists(cand) and os.path.getsize(cand) > 0:
                        exist_hit = cand
                if exist_hit:
                    with LOCK:
                        STATE["skip"] += 1; STATE["processed"] += 1
                        done_n = STATE["processed"]; tot_n = STATE["total"]
                    if done_n % 200 == 0:
                        _log("已处理 %d/%d（含跳过 %d）…"
                             % (done_n, tot_n, STATE["skip"]))
                    continue

                if is_aud:
                    ext = {"ogg": ".ogg", "png": ".png", "jpg": ".jpg",
                           "webp": ".webp"}.get(gkind, "")
                    if not ext:
                        ext = os.path.splitext(low)[1] or ".bin"
                    outp = os.path.join(aud_dir, os.path.splitext(flat)[0] + ext)
                    with open(outp, "wb") as f:
                        f.write(payload)
                elif gkind == "png":
                    outp = os.path.join(img_dir, flat if flat.lower().endswith(".png")
                                        else flat + ".png")
                    with open(outp, "wb") as f:
                        f.write(payload)
                else:
                    if not use_pil:
                        with LOCK:
                            STATE["fail"] += 1; STATE["processed"] += 1
                        continue
                    from io import BytesIO
                    im = _Img.open(BytesIO(payload))
                    im.load()
                    outp = os.path.join(img_dir, os.path.splitext(flat)[0] + ".png")
                    if im.mode not in ("RGB", "RGBA", "L"):
                        im = im.convert("RGBA")
                    im.save(outp, "PNG")
                with LOCK:
                    STATE["ok"] += 1; STATE["processed"] += 1
                    done_n = STATE["processed"]
                    tot_n = STATE["total"]
                if done_n % 100 == 0:
                    _log("已提取 %d/%d …" % (done_n, tot_n))
            except Exception as e:
                with LOCK:
                    STATE["fail"] += 1; STATE["processed"] += 1
                _log("失败 %s: %s" % (name, repr(e)[:120]))
        for zp in list(zcache):
            try: zcache[zp].close()
            except Exception: pass

        _record_history(STATE["task"], apks[0], True)
        _register_project(out, STATE["task"])
        if bad_kinds:
            _log("未出图的按格式汇总: " + ", ".join(
                "%s x%d" % (k, v) for k, v in
                sorted(bad_kinds.items(), key=lambda x: -x[1])))
            _unsup_readme(out, unsup_stats)
            if unsup_stats:
                tot = sum(v["n"] for v in unsup_stats.values())
                mb = sum(v["w"] for v in unsup_stats.values()) / 1048576.0
                _log("已归档 %d 个(%.1fMB)到「%s/」, 不计入失败; "
                     "目录里有 README.txt 写明每种格式的转译命令"
                     % (tot, mb, UNSUP_ROOT))
        _log("产物目录: 贴图 %s" % img_dir)
        _log("完成: 成功 %d, 失败 %d, 跳过(已存在) %d, 总耗时 %.1fs"
             % (STATE["ok"], STATE["fail"], STATE["skip"], time.time() - t0))
    except BaseException as e:
        with LOCK:
            STATE["error"] = str(e)
        _log("Godot 提取异常: " + str(e))
        traceback.print_exc()
    finally:
        with LOCK:
            STATE["running"] = False
            STATE["phase"] = "idle"
            STATE["done"] = True


def _apk_worker(apks, out, do_tex, do_sprite, do_audio, do_decode, do_generic):
    """APK 直解: 解必要文件到临时舞台 → 复用导出管线; 再直读包内现成媒体。"""
    t0 = time.time()
    stage = None
    try:
        with LOCK:
            STATE["phase"] = "unpack"
        _log("目标: " + " + ".join(apks))
        info = _apk_scan_zip(apks)
        if info["unreadable"]:
            _log("读不了(权限/损坏, 已跳过): " + ", ".join(info["unreadable"]))
        serials, ress, media = info["serials"], info["ress"], info["media"]
        _log("引擎判定: %s · 序列化文件 %d · 外部资源 %d · 直读媒体 %d"
             % (info["engine"], len(serials), len(ress), len(media)))
        use_rpg = info.get("rpgmv") or info.get("rpgmv_enc")
        if not (serials or media) and not info.get("godot") and not use_rpg:
            _log("包里没找到可提取的图片/音频, 可能被加密、分包未拷全, 或引擎不吃这套结构")
        os.makedirs(out, exist_ok=True)

        if use_rpg and not (do_tex or do_audio or do_generic):
            _log("没勾任何提取项")
        if use_rpg and (do_tex or do_audio or do_generic):
            _rpgmv_worker(apks, out, do_tex, do_audio)

        if info.get("godot"):
            if not do_tex and not do_audio and not do_generic:
                _log("没勾任何提取项")
            _godot_worker(apks, out, do_tex, do_audio, do_generic)
            _log("APK 直解结束, 总耗时 %.1fs" % (time.time() - t0))
            return
        if use_rpg and not serials:
            _log("APK 直解结束, 总耗时 %.1fs" % (time.time() - t0))
            return

        cnt = {"image": 0, "audio": 0, "video": 0, "fail": 0}
        if do_generic and media:
            with LOCK:
                STATE["phase"] = "generic"
            _log("直读包内媒体 %d 个…" % len(media))
            cnt = _apk_generic(media, out, do_decode)
            _log("直读完成: 图片 %d, 音频 %d, 视频 %d, 失败 %d"
                 % (cnt["image"], cnt["audio"], cnt["video"], cnt["fail"]))

        env = None
        if not UNITYPY_OK:
            _log("缺 UnityPy, 跳过引擎内导出 (pip install UnityPy 后可恢复)")
        else:
            env = UnityPy.Environment()
        if UNITYPY_OK and serials:
            stage = os.path.join(ROOT_OUT, ".apk_stage_%d" % int(time.time()))
            with LOCK:
                STATE["phase"] = "unpack"
                STATE["processed"] = 0
                STATE["total"] = len(serials) + len(ress)
                STATE["stage"] = stage
            _log("解出 Unity 数据到临时目录(%d 个文件)…" % (len(serials) + len(ress)))
            _beat(lambda: _apk_extract(serials + ress, stage), "解包中")
            _log("开始加载序列化文件…")
            try:
                env = _beat(lambda: UnityPy.load(stage), "Unity 正在解析数据")
            except BaseException as e:
                _log("Unity 数据解析失败(可能不是 Unity 包或数据损坏): " + str(e))
                env = UnityPy.Environment()
        elif UNITYPY_OK and (do_tex or do_sprite or do_audio):
            _log("未发现 Unity 序列化文件, 跳过引擎内导出")

        if UNITYPY_OK:
            _worker(apks[0], out, do_tex, do_sprite, do_audio, do_decode, False, env=env)
        if cnt["image"] or cnt["audio"] or cnt["video"]:
            _log("汇总: 直读媒体 图 %d / 音 %d / 视频 %d, 另有引擎内导出见上" %
                 (cnt["image"], cnt["audio"], cnt["video"]))
        _log("APK 直解结束, 总耗时 %.1fs" % (time.time() - t0))
    except BaseException as e:
        with LOCK:
            STATE["error"] = str(e)
            STATE["done"] = True
        _log("APK 直解异常: " + str(e))
        traceback.print_exc()
    finally:
        with LOCK:
            STATE["running"] = False
            STATE["phase"] = "idle"
            STATE["done"] = True
            STATE["stage"] = ""
        if stage:
            shutil.rmtree(stage, ignore_errors=True)


STAGE_PRE = ".apk_stage_"


def _stage_paths():
    """列出公共存储根下 .apk_stage_* 残留目录(含体积)。"""
    out = []
    try:
        entries = list(os.scandir(ROOT_OUT))
    except OSError:
        return out
    for e in entries:
        if not e.name.startswith(STAGE_PRE):
            continue
        try:
            if not e.is_dir(follow_symlinks=False):
                continue
        except OSError:
            continue
        total = 0
        files = 0
        for r, _ds, fs in os.walk(e.path):
            for f in fs:
                try:
                    total += os.path.getsize(os.path.join(r, f))
                    files += 1
                except OSError:
                    pass
        try:
            mt = int(e.stat(follow_symlinks=False).st_mtime)
        except OSError:
            mt = 0
        out.append({"path": e.path, "name": e.name, "bytes": total,
                    "files": files, "mtime": mt})
    out.sort(key=lambda x: -x["bytes"])
    return out


def _stage_safe(p):
    """只放行 ROOT_OUT 下、目录名以 .apk_stage_ 开头的目录, 防误删。"""
    try:
        rp = os.path.realpath(p)
        root = os.path.realpath(ROOT_OUT)
    except OSError:
        return None
    if os.path.dirname(rp) != root:
        return None
    if not os.path.basename(rp).startswith(STAGE_PRE):
        return None
    if not os.path.isdir(rp):
        return None
    return rp


def _apk_find():
    """扫公共存储常见位置下的 .apk, 供前端列表选择。"""
    out, seen = [], set()
    for root in APK_SCAN_ROOTS:
        if not os.path.isdir(root):
            continue
        base_depth = root.rstrip("/").count("/")
        for dp, dns, fns in os.walk(root, onerror=lambda e: None):
            if dp.count("/") - base_depth >= APK_SCAN_DEPTH:
                dns[:] = []
            if "/Android/data" in dp or "/Android/obb" in dp or "/.apk_stage" in dp:
                dns[:] = []
                continue
            dns[:] = [d for d in dns if not d.startswith(".")]
            for fn in fns:
                if not fn.lower().endswith(APK_ACCEPT_EXT):
                    continue
                p = os.path.join(dp, fn)
                if p in seen:
                    continue
                seen.add(p)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                if st.st_size <= 0:
                    continue
                out.append({"path": p, "name": fn, "size": st.st_size,
                            "mtime": int(st.st_mtime)})
                if len(out) >= APK_SCAN_MAX:
                    break
            if len(out) >= APK_SCAN_MAX:
                break
    out.sort(key=lambda x: -x["mtime"])
    return out


def _snapshot(src, out, total, finished):
    with LOCK:
        # processed 不能超过 total: 个别分支(音频并发/续跑)会重复计数, 显示上直接夹住
        proc = STATE["processed"]
        if total and proc > total:
            proc = total
        return {
            "task": STATE["task"], "src": src, "cfg": STATE["cfg"],
            "total": total, "processed": proc,
            "ok": STATE["ok"], "fail": STATE["fail"], "skip": STATE["skip"],
            "aok": STATE["aok"], "afail": STATE["afail"],
            "finished": bool(finished), "updated": int(time.time()),
        }


def _audio_bytes(data, o):
    """取 AudioClip 原始字节, 不走 fmod 解码。返回 bytes。"""
    if getattr(data, "m_AudioData", None):
        return bytes(data.m_AudioData)
    res = getattr(data, "m_Resource", None)
    if res:
        return get_resource_data(
            res.m_Source, o.assets_file, res.m_Offset, res.m_Size)
    raise ValueError("AudioClip 无 m_AudioData / m_Resource")


def _audio_ext(raw):
    m = memoryview(raw)[:8]
    if m[:4] == b"OggS":
        return ".ogg"
    if m[:4] == b"RIFF":
        return ".wav"
    if m[4:8] == b"ftyp":
        return ".m4a"
    if m[:4] == b"FSB5":
        return ".fsb"
    return ".bin"


def _decode_one(fsb_path, wav_path):
    """单个 FSB5 → WAV, 供线程池并发调用。返回 ok / fail。

    用 Popen + 独立进程组: 某些损坏的 FSB5 会让 vgmstream 卡死,
    一旦写 /storage 时进入 D 状态, subprocess.run(timeout=) 只管主进程,
    兜不住; 这里超时后 kill 整个进程组, 保证线程能出来。
    """
    p = None
    try:
        p = subprocess.Popen(
            [VGM_CLI, "-i", "-o", wav_path, fsb_path],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)
        try:
            rc = p.wait(timeout=45)
        except subprocess.TimeoutExpired:
            _kill_group(p)
            return "fail"
        if rc == 0 and os.path.exists(wav_path) and os.path.getsize(wav_path) > 44:
            return "ok"
        return "fail"
    except BaseException:
        if p is not None:
            _kill_group(p)
        return "fail"


def _kill_group(p):
    """先 SIGKILL 整个进程组, 再兜底 kill 主进程, 不抛异常。"""
    try:
        os.killpg(os.getpgid(p.pid), 9)
    except BaseException:
        pass
    try:
        p.kill()
    except BaseException:
        pass
    try:
        p.wait(timeout=5)
    except BaseException:
        pass


RSS_LIMIT_MB = 1400     # 进程占用超过这个就清一次纹理解码缓存


def _rss_mb():
    """从 /proc 读当前进程常驻内存(MB), 读不到返回 0。"""
    try:
        with open("/proc/self/statm", "r") as f:
            return int(f.read().split()[1]) * 4096 // (1024 * 1024)
    except BaseException:
        return 0


def _drop_tex_cache(env):
    """只清 UnityPy 缓存的"解码后整图", 保留对象解析缓存。

    SpriteHelper.get_image 会把每张 texture 的完整 RGBA 图永久塞进
    serialized_file._cache(key 是 int 的 path_id)。几千张 1024² 的图就是
    几 GB, 手机内存见底时系统直接杀进程, 表现是"跑着跑着后端突然离线"。
    """
    n = 0
    try:
        for af in (getattr(env, "files", None) or {}).values():
            c = getattr(af, "_cache", None)
            if not isinstance(c, dict):
                continue
            for k in [k for k in list(c.keys()) if isinstance(k, int)]:
                del c[k]
                n += 1
    except BaseException:
        pass
    try:
        gc.collect()
    except BaseException:
        pass
    if n:
        _log("内存 %dMB, 已清理纹理解码缓存 %d 项" % (_rss_mb(), n))
    return n


def _save_png_job(im, png, gate, failbox):
    """线程池任务: 把一张已解码的图写成 PNG。纯 Pillow, 不碰 UnityPy。"""
    try:
        im.save(png, compress_level=PNG_COMPRESS)
    except BaseException:
        try:
            failbox[0] += 1
        except BaseException:
            pass
    finally:
        try:
            gate.release()
        except BaseException:
            pass



def _worker(src, out, do_tex, do_sprite, do_audio, do_decode, resume_flag, env=None):
    _need_unitypy()
    t0 = time.time()
    prog = _load_json(_progress_path(out), None) if resume_flag else None
    start = 0
    try:
        dirs = {}
        if do_tex:
            dirs["Texture2D"] = os.path.join(out, "贴图")
        if do_sprite:
            dirs["Sprite"] = os.path.join(out, "Sprite")
        if do_audio:
            dirs["AudioClip"] = os.path.join(out, "音频")
        for d in dirs.values():
            os.makedirs(d, exist_ok=True)
        decode_tasks = []

        with LOCK:
            STATE["phase"] = "loading"
        _log("输出目录: " + out)
        _log("正在扫描加载资源目录(此阶段无逐张进度, 请等待)…")
        if env is None:
            env = _beat(lambda: UnityPy.load(src), "Unity 正在扫描加载资源")
        objs = _beat(lambda: list(env.objects), "统计对象列表")
        total = len(objs)

        # —— 校验并恢复上次进度 ——
        if isinstance(prog, dict) and not prog.get("finished") \
                and prog.get("src") == src and prog.get("total") == total:
            start = int(prog.get("processed", 0))
            start = max(0, min(start, total))
            with LOCK:
                STATE["processed"] = start
                STATE["ok"] = int(prog.get("ok", 0))
                STATE["fail"] = int(prog.get("fail", 0))
                STATE["skip"] = int(prog.get("skip", 0))
                STATE["aok"] = int(prog.get("aok", 0))
                STATE["afail"] = int(prog.get("afail", 0))
                STATE["resume"] = True
            _log("检测到上次进度 %d/%d, 从该处续跑" % (start, total))
        else:
            if prog:
                _log("进度与当前目录不一致, 按新任务导出(已存在文件将自动跳过)")
            prog = None
            start = 0
            with LOCK:
                # 新任务必须清零: 直解模式的前置阶段(直读媒体/解包)已累加过 processed,
                # 不清零会让进度显示超过 100%(如 69906/64728)
                STATE["processed"] = 0

        with LOCK:
            STATE["total"] = total
            STATE["phase"] = "processing"
        _log("对象总数: %d, 加载耗时 %.1fs" % (total, time.time() - t0))

        # 进度落盘/日志改为时间驱动: 原来每 10 个对象就写一次 progress.json 并刷一条日志,
        # 六万多个对象要写六千多次盘, 手机上大部分时间耗在 IO 和刷界面上
        _flush_at = [0.0, 0.0]   # [_last_flush, _last_log]

        def _tick(done, total_, force=False):
            now = time.time()
            if force or now - _flush_at[0] >= 1.5:
                _flush_at[0] = now
                _save_json(_progress_path(out), _snapshot(src, out, total_, False))
            if force or now - _flush_at[1] >= 3.0:
                _flush_at[1] = now
                _log("进度 %d/%d …" % (done, total_))

        T_STAT = {"read": 0.0, "decode": 0.0, "save": 0.0}
        # PNG 编码 + 写盘放到线程池: Pillow 在 C 层会释放 GIL, 4 线程能实打实省时间
        _SAVE_JOBS = int(os.environ.get("SAVE_JOBS", "4") or 4)
        _save_pool = ThreadPoolExecutor(max_workers=max(1, _SAVE_JOBS)) if _SAVE_JOBS > 1 else None
        _save_gate = threading.Semaphore(96)      # 在途任务上限, 防止几千张图同时堆在内存
        _save_fail = [0]

        for idx, o in enumerate(objs):
            PAUSE_EVT.wait()
            if idx < start:
                continue
            if (idx & 63) == 0 and env is not None and _rss_mb() > RSS_LIMIT_MB:
                _drop_tex_cache(env)
            if (idx & 2047) == 0:
                _log("内存 %dMB · 进度 %d/%d" % (_rss_mb(), idx + 1, total))
            t = o.type.name
            with LOCK:
                STATE["processed"] = idx + 1      # 用遍历位置, 绝不超总数
                STATE["cur"] = t
                done = idx + 1
            if t not in dirs:
                _tick(done, total)
                continue
            try:
                # 快速跳过: 只读名字(peek_name)就能判断产物是否已存在,
                # 避免为重跑时已经导出的素材再解一次纹理
                if t in ("Texture2D", "Sprite"):
                    try:
                        _nm0 = _safe_name(o.peek_name())
                    except BaseException:
                        _nm0 = ""
                    if _nm0 and os.path.exists(
                            os.path.join(dirs[t], "%s_%s.png" % (_nm0, o.path_id))):
                        with LOCK:
                            STATE["ok"] += 1
                        continue
                _tr = time.time()
                data = o.read()
                T_STAT["read"] += time.time() - _tr
                if t == "AudioClip":
                    raw = _audio_bytes(data, o)
                    if not raw:
                        with LOCK:
                            STATE["skip"] += 1
                        continue
                    ext = _audio_ext(raw)
                    nm = _safe_name(getattr(data, "m_Name", ""))
                    base = "%s_%s" % (nm, o.path_id)
                    fsb_path = os.path.join(dirs[t], base + ext)
                    wav_path = os.path.join(dirs[t], base + ".wav")

                    # 去重: 最终产物已存在 → 直接跳过, 不重复解码
                    if do_decode and os.path.exists(wav_path):
                        with LOCK:
                            STATE["aok"] += 1; STATE["ok"] += 1
                    elif (not do_decode) and os.path.exists(fsb_path):
                        with LOCK:
                            STATE["aok"] += 1; STATE["ok"] += 1
                    else:
                        if not os.path.exists(fsb_path):
                            with open(fsb_path, "wb") as f:
                                f.write(raw)
                        if do_decode and ext == ".fsb":
                            if VGM_CLI:
                                decode_tasks.append((fsb_path, wav_path))
                            else:
                                _log("未找到 vgmstream-cli, 该音频保留为 .fsb (pkg install vgmstream)")
                                with LOCK:
                                    STATE["aok"] += 1; STATE["ok"] += 1
                        else:
                            with LOCK:
                                STATE["aok"] += 1; STATE["ok"] += 1
                else:
                    im = None
                    _td = time.time()
                    try:
                        im = data.image
                    except Exception:
                        im = None
                    T_STAT["decode"] += time.time() - _td
                    if im is None:
                        # L3: UnityPy 解不出的压缩纹理(ETC/ETC2/EAC、ASTC、PVRTC)走自带解码器
                        _t0 = time.time()
                        im, dlbl = _unity_tex_fallback(data)
                        if im is not None:
                            with LOCK:
                                STATE["etcdec"] = STATE.get("etcdec", 0) + 1
                                n_etc = STATE["etcdec"]
                            if n_etc <= 8:
                                _log("压缩纹理解出 %s · %s · %dx%d fmt=%s · %.2fs"
                                     % (getattr(data, "m_Name", ""), dlbl,
                                        getattr(data, "m_Width", 0),
                                        getattr(data, "m_Height", 0),
                                        getattr(data, "m_TextureFormat", "?"),
                                        time.time() - _t0))
                    if im is None:
                        # L2: 解不出的压缩纹理原样归档, 不丢数据(与 Godot 分支一致)
                        _fmt = -1
                        try:
                            _fmt = int(getattr(data, "m_TextureFormat", -1))
                        except Exception:
                            pass
                        _raw = None
                        try:
                            _raw = data.image_data
                        except Exception:
                            pass
                        _nmx = _safe_name(getattr(data, "m_Name", "")) or "tex"
                        if _raw:
                            _saved = _unsup_put(os.path.dirname(dirs[t]),
                                                "Unity_fmt%d" % _fmt,
                                                "%s_%s.bin" % (_nmx, o.path_id),
                                                bytes(_raw))
                            with LOCK:
                                if _saved:
                                    STATE["unsup"] = STATE.get("unsup", 0) + 1
                                else:
                                    STATE["skip"] += 1
                        else:
                            with LOCK:
                                STATE["skip"] += 1
                        continue
                    nm = _safe_name(getattr(data, "m_Name", ""))
                    png = os.path.join(dirs[t], "%s_%s.png" % (nm, o.path_id))
                    if not os.path.exists(png):
                        if _save_pool is not None:
                            _save_gate.acquire()
                            _save_pool.submit(_save_png_job, im, png, _save_gate, _save_fail)
                        else:
                            _ts = time.time()
                            im.save(png, compress_level=PNG_COMPRESS)
                            T_STAT["save"] += time.time() - _ts
                    with LOCK:
                        STATE["ok"] += 1
            except BaseException:
                with LOCK:
                    if t == "AudioClip":
                        STATE["afail"] += 1
                    STATE["fail"] += 1
                _log("跳过失败对象: %s path_id=%s" % (t, getattr(o, "path_id", "?")))

            _tick(done, total)

        _tick(total, total, force=True)

        if _save_pool is not None:
            _save_pool.shutdown(wait=True)
        _log("耗时分布: 读对象 %.1fs · 纹理解码 %.1fs · 存PNG %.1fs · 存失败 %d"
             % (T_STAT["read"], T_STAT["decode"], T_STAT["save"], _save_fail[0]))

        # —— 并发解码待处理的 FSB5 音频(图片始终串行) ——
        if decode_tasks:
            jobs = max(1, AUDIO_JOBS)
            n_all = len(decode_tasks)
            _log("开始并发解码 %d 个音频 (并行度 %d)…" % (n_all, jobs))
            ex = ThreadPoolExecutor(max_workers=jobs)
            futs = {ex.submit(_decode_one, fp, wp): (fp, wp)
                    for fp, wp in decode_tasks}
            # as_completed: 谁先完成先记账。原来按提交顺序 result(),
            # 只要有一个文件卡住, 后面全部完成也不会计数, 表现为"死机"
            n_done = 0
            try:
                for fut in as_completed(futs, timeout=max(600, 60 * n_all)):
                    fp, wp = futs[fut]
                    try:
                        res = fut.result()
                    except BaseException:
                        res = "fail"
                    n_done += 1
                    with LOCK:
                        if res == "ok":
                            STATE["aok"] += 1; STATE["ok"] += 1
                            if not KEEP_FSB:
                                try: os.remove(fp)
                                except OSError: pass
                        else:
                            STATE["afail"] += 1; STATE["fail"] += 1
                            if not KEEP_FAIL_FSB:
                                try:
                                    os.remove(fp)
                                except OSError: pass
                    if n_done % 50 == 0:
                        _log("音频解码 %d/%d (失败 %d)…"
                             % (n_done, n_all, STATE["afail"]))
            except BaseException as e:
                _log("音频解码中断: %r" % (e,))
            finally:
                ex.shutdown(wait=False)

        _save_json(_progress_path(out), _snapshot(src, out, total, True))
        _record_history(STATE["task"], src, True)
        _register_project(out, STATE["task"])
        _log("完成: 成功 %d(音频 %d), 失败 %d(音频 %d), 空引用 %d, 总耗时 %.1fs" % (
            STATE["ok"], STATE["aok"], STATE["fail"], STATE["afail"],
            STATE["skip"], time.time() - t0))
    except BaseException as e:
        with LOCK:
            STATE["error"] = traceback.format_exc()[-1500:]
        _log("致命错误: " + repr(e))
        try:
            _save_json(_progress_path(out), _snapshot(src, out, STATE["total"], False))
        except Exception:
            pass
    finally:
        with LOCK:
            STATE["running"] = False
            STATE["paused"] = False
            PAUSE_EVT.set()
            STATE["done"] = True
            STATE["phase"] = "done"


def _scan_worker(src):
    """扫描源目录/文件, 列举所有 Texture2D 的元数据(不解码像素), 供替换界面选择。"""
    _need_unitypy()
    t0 = time.time()
    try:
        with LOCK:
            STATE.update({"mode": "scan", "phase": "scanning", "running": True, "done": False,
                          "processed": 0, "total": 0, "ok": 0, "fail": 0, "scan_items": [], "cur": ""})
        _log("正在扫描资源: " + src)
        env = UnityPy.load(src)
        objs = list(env.objects)
        total = len(objs)
        items = []
        for idx, o in enumerate(objs):
            PAUSE_EVT.wait()
            if o.type.name == "Texture2D":
                try:
                    d = o.read()
                    fmt = getattr(d.m_TextureFormat, "name", str(d.m_TextureFormat))
                    items.append({"path_id": o.path_id, "name": getattr(d, "m_Name", "") or "",
                                  "w": d.m_Width, "h": d.m_Height, "fmt": fmt})
                except BaseException:
                    pass
            with LOCK:
                STATE["processed"] = idx + 1
                STATE["total"] = total
        with LOCK:
            STATE["scan_items"] = items
        _log("扫描完成: 贴图 %d 张 / 共 %d 对象, 耗时 %.1fs" % (len(items), total, time.time() - t0))
    except BaseException as e:
        with LOCK:
            STATE["error"] = traceback.format_exc()[-1500:]
        _log("扫描失败: " + repr(e))
    finally:
        with LOCK:
            STATE["running"] = False
            STATE["phase"] = "done"
            STATE["done"] = True


def _replace_worker(src, out, mappings, force_rgba):
    """按 path_id 把新 PNG 写回对应 Texture2D, 重新打包另存到 out。不覆盖原始包。"""
    _need_unitypy()
    t0 = time.time()
    # mappings: [{"path_id": int, "png": str}]
    try:
        os.makedirs(out, exist_ok=True)
        with LOCK:
            STATE.update({"mode": "replace", "phase": "loading", "running": True, "done": False,
                          "processed": 0, "total": len(mappings), "ok": 0, "fail": 0,
                          "cur": "", "scan_items": [], "out_dir": out})
        _log("资源目录: " + src)
        _log("待替换 %d 张, 输出: %s" % (len(mappings), out))

        env = UnityPy.load(src)
        by_pid = {int(m["path_id"]): m for m in mappings}
        done = set()

        for o in env.objects:
            if o.type.name != "Texture2D" or o.path_id not in by_pid:
                continue
            m = by_pid[o.path_id]
            try:
                png = (m.get("png") or "").strip()
                if not png or not os.path.exists(png):
                    raise ValueError("PNG 不存在: %s" % png)
                d = o.read()
                pil = Image.open(png).convert("RGBA")
                # 第一版默认退 RGBA32, 避开 Alpha8/RGB24 通道错配; 压缩纹理编码在手机端不可用
                tf = TextureFormat.RGBA32 if force_rgba else None
                d.set_image(pil, target_format=tf, mipmap_count=1)
                d.save()
                done.add(o.path_id)
                with LOCK:
                    STATE["ok"] += 1
                _log("已替换: %s (%dx%d) <- %s" % (
                    d.m_Name, d.m_Width, d.m_Height, os.path.basename(png)))
            except BaseException as e:
                with LOCK:
                    STATE["fail"] += 1
                _log("替换失败 path_id=%s: %r" % (o.path_id, e))
            with LOCK:
                STATE["processed"] += 1

        missing = sorted(set(by_pid) - done)
        if missing:
            _log("未匹配到 path_id: " + ", ".join(str(x) for x in missing))

        _log("正在重新打包写出…")
        try:
            env.save(pack="original", out_path=out)
        except BaseException:
            env.save(pack="none", out_path=out)
        _register_project(out, STATE.get("task", ""))
        _log("完成: 成功 %d, 失败 %d, 耗时 %.1fs" % (
            STATE["ok"], STATE["fail"], time.time() - t0))
    except BaseException as e:
        with LOCK:
            STATE["error"] = traceback.format_exc()[-1500:]
        _log("致命错误: " + repr(e))
    finally:
        with LOCK:
            STATE["running"] = False
            STATE["paused"] = False
            PAUSE_EVT.set()
            STATE["done"] = True
            STATE["phase"] = "done"


# ===================== RPG Maker MV/MZ 解密 =====================
RPG_MAGIC = bytes.fromhex("5250474d560000000003010000000000")
RPG_PNG_HEADER = bytes.fromhex("89504e470d0a1a0a0000000d49484452")
RPG_ENC_EXTS = (".rpgmvp", ".rpgmvo", ".png_", ".ogg_")
# RPG Maker MV/MZ 在 APK 里的固定布局
RPGMV_IMG_PRE = "assets/www/img/"
RPGMV_AUD_PRE = "assets/www/audio/"
RPGMV_ENC_IMG = (".rpgmvp", ".png_")
RPGMV_ENC_AUD = (".rpgmvo", ".ogg_")


def _rpg_xor(data: bytes, key: bytes) -> bytes:
    return bytes(b ^ key[i % len(key)] for i, b in enumerate(data))


def _rpg_detect_ext(data: bytes) -> str:
    if _rpg_is_png(data):
        return ".png"
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:4] == b"OggS":
        return ".ogg"
    if data[:3] == b"ID3":
        return ".mp3"
    if data[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"):
        return ".mp3"
    if len(data) >= 8 and data[4:8] == b"ftyp":
        return ".m4a"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data[:4] == b"RIFF":
        return ".wav"
    return ".bin"


import re as _re

_RPG_KEY_RE = _re.compile(r'encryptionKey["\']?\s*[:=]\s*["\']([0-9a-fA-F]{32})')


def _rpg_json_find_key(obj):
    """递归遍历 JSON, 找任意层级的 encryptionKey(32 hex)。"""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == "encryptionKey" and isinstance(v, str) and len(v) == 32:
                return v
            r = _rpg_json_find_key(v)
            if r:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _rpg_json_find_key(v)
            if r:
                return r
    return None


def _rpg_is_png(data: bytes) -> bool:
    """真 PNG: 8 字节签名 + 偏移 12~15 为 IHDR 类型。"""
    return len(data) >= 16 and data[:8] == RPG_PNG_HEADER[:8] and data[12:16] == b"IHDR"


def _rpg_scan_key(src: str, manual: str):
    """三级找 key: 手动传入 > 所有 JSON 递归 > JS 文件正则。返回 (key_bytes|None, 来源)。"""
    manual = (manual or "").strip()
    if manual:
        if len(manual) != 32:
            raise ValueError("key 需为 32 位 hex")
        return bytes.fromhex(manual), "手动传入"
    for root, _, files in os.walk(src):
        for n in files:
            low = n.lower()
            full = os.path.join(root, n)
            try:
                if low.endswith(".json"):
                    obj = _load_json(full, {})
                    k = _rpg_json_find_key(obj)
                    if k:
                        return bytes.fromhex(k), "JSON:" + n
                elif low.endswith(".js"):
                    txt = open(full, "r", encoding="utf-8", errors="ignore").read()
                    m = _RPG_KEY_RE.search(txt)
                    if m:
                        return bytes.fromhex(m.group(1)), "JS:" + n
            except Exception:
                continue
    return None, ""


def _rpg_infer_key_from_images(files):
    """无内置密钥时, 从加密图片按 PNG 头反推, 取校验通过的众数作为项目级 key。"""
    from collections import Counter
    c = Counter()
    for p in files:
        ext = os.path.splitext(p)[1].lower()
        if ext in (".rpgmvo", ".ogg_"):
            continue
        try:
            with open(p, "rb") as f:
                raw = f.read()
            if len(raw) < 32 or raw[:16] != RPG_MAGIC:
                continue
            k = _rpg_guess_png_key(raw)
            if k is None:
                continue
            payload = raw[16:]
            dec = _rpg_xor(payload[:16], k) + payload[16:]
            if _rpg_is_png(dec):
                c[k.hex()] += 1
        except BaseException:
            continue
    if not c:
        return None
    return bytes.fromhex(c.most_common(1)[0][0])


def _rpg_guess_png_key(raw: bytes):
    """无 key 时按 PNG 固定头反推 16 字节 key(仅对 PNG 图成立)。"""
    if len(raw) < 32 or raw[:16] != RPG_MAGIC:
        return None
    enc = raw[16:32]
    return bytes(a ^ b for a, b in zip(enc, RPG_PNG_HEADER))


def _rpg_worker(src: str, out: str, key_hex: str):
    """批量解密 RPG Maker 加密素材: 去 16 字节魔数头, 前 16 字节 XOR key, 其余原样。"""
    t0 = time.time()
    try:
        files = []
        for root, _, names in os.walk(src):
            for n in names:
                if n.lower().endswith(RPG_ENC_EXTS):
                    files.append(os.path.join(root, n))
        try:
            key, ksrc = _rpg_scan_key(src, key_hex)
        except Exception as e:
            key, ksrc = None, ""
            _log("密钥扫描失败: %r" % e)
        if key is None:
            inferred = _rpg_infer_key_from_images(files)
            if inferred is not None:
                key, ksrc = inferred, "图片反推(项目级)"

        os.makedirs(out, exist_ok=True)
        with LOCK:
            STATE.update({"mode": "rpg", "phase": "processing", "running": True, "done": False,
                          "processed": 0, "total": len(files), "ok": 0, "fail": 0, "skip": 0,
                          "cur": "", "out_dir": out})
        if not files:
            _log("未找到加密文件 (%s)" % "/".join(RPG_ENC_EXTS))
        if key is None:
            _log("未找到密钥: 无 System.json/JS 密钥且无可用加密图片, 音频将跳过")
        else:
            _log("密钥来源[%s]: %s…  共 %d 个待解文件" % (ksrc, key.hex()[:8], len(files)))

        for idx, p in enumerate(files):
            PAUSE_EVT.wait()
            try:
                with open(p, "rb") as f:
                    raw = f.read()
                if key is None:
                    with LOCK:
                        STATE["skip"] += 1
                    _log("跳过(无密钥): " + os.path.basename(p))
                    continue
                if len(raw) < 32 or raw[:16] != RPG_MAGIC:
                    with LOCK:
                        STATE["fail"] += 1
                    _log("非 RPG 加密头: " + os.path.basename(p))
                    continue
                payload = raw[16:]
                dec = _rpg_xor(payload[:16], key) + payload[16:]
                ext = _rpg_detect_ext(dec)
                if ext == ".bin":
                    with LOCK:
                        STATE["fail"] += 1
                    _log("未能识别格式(密钥可能不对): " + os.path.basename(p))
                    continue
                rel = os.path.relpath(p, src)
                base = os.path.splitext(rel)[0]
                op = os.path.join(out, base + ext)
                os.makedirs(os.path.dirname(op), exist_ok=True)
                with open(op, "wb") as f:
                    f.write(dec)
                with LOCK:
                    STATE["ok"] += 1
                _log("OK %s -> %s" % (os.path.basename(p), ext))
            except BaseException as e:
                with LOCK:
                    STATE["fail"] += 1
                _log("失败 %s: %r" % (os.path.basename(p), e))
            with LOCK:
                STATE["processed"] = idx + 1
                STATE["cur"] = os.path.basename(p)

        _register_project(out, STATE.get("task", ""))
        _log("RPG 解密完成: 成功 %d, 失败 %d, 跳过 %d, 耗时 %.1fs" % (
            STATE["ok"], STATE["fail"], STATE["skip"], time.time() - t0))
    except BaseException as e:
        with LOCK:
            STATE["error"] = traceback.format_exc()[-1500:]
        _log("致命错误: " + repr(e))
    finally:
        with LOCK:
            STATE["running"] = False
            STATE["paused"] = False
            PAUSE_EVT.set()
            STATE["done"] = True
            STATE["phase"] = "done"


def _rpgmv_zip_key(zf):
    """从 APK 内的 js/rpg_core.js、data/System.json 找 encryptionKey。"""
    want = ("assets/www/js/rpg_core.js", "assets/www/js/rmmz_core.js",
            "assets/www/data/system.json")
    try:
        names = {n.lower(): n for n in zf.namelist()}
    except Exception:
        return None
    for key_path in want:
        real = names.get(key_path)
        if not real:
            continue
        try:
            txt = zf.read(real).decode("utf-8", "ignore")
        except Exception:
            continue
        if key_path.endswith(".json"):
            try:
                k = _rpg_json_find_key(json.loads(txt))
            except Exception:
                k = None
            if k:
                return bytes.fromhex(k)
            continue
        m = _RPG_KEY_RE.search(txt)
        if m:
            return bytes.fromhex(m.group(1))
    return None


def _rpgmv_worker(apks, out, do_img, do_audio):
    """RPG Maker MV/MZ: 直接搬 APK 里 assets/www 的图与音频, 加密件就地解密。
    产物: <out>/贴图/<子目录>__<文件名>, <out>/音频/<子目录>__<文件名>"""
    t0 = time.time()
    zips, jobs = {}, []
    tag_img, tag_aud = "贴图", "音频"
    try:
        for zp in apks:
            try:
                zips[zp] = zipfile.ZipFile(zp)
            except Exception as e:
                _log("打不开 %s: %r" % (os.path.basename(zp), e))
        for zp, zf in zips.items():
            for inf in zf.infolist():
                if inf.is_dir() or inf.file_size <= 0:
                    continue
                low = inf.filename.lower()
                if do_img and low.startswith(RPGMV_IMG_PRE) and (
                        low.endswith(LIB_IMG_EXT) or low.endswith(RPGMV_ENC_IMG)):
                    jobs.append((zp, inf, tag_img))
                elif do_audio and low.startswith(RPGMV_AUD_PRE) and (
                        low.endswith(LIB_AUD_EXT) or low.endswith(RPGMV_ENC_AUD)):
                    jobs.append((zp, inf, tag_aud))

        with LOCK:
            STATE["phase"] = "rpgmv_scan"
            STATE["processed"] = 0
            STATE["total"] = len(jobs)
            STATE["ok"] = STATE["fail"] = STATE["skip"] = 0
        _log("RPG Maker MV/MZ · 图%s 音%s, 待搬 %d 个"
             % ("开" if do_img else "关", "开" if do_audio else "关", len(jobs)))
        if not jobs:
            _log("www/img 与 www/audio 下没有可搬的文件")
            return

        need_key = any(str(i.filename).lower().endswith(RPGMV_ENC_IMG + RPGMV_ENC_AUD)
                       for _, i, _ in jobs)
        key = _rpgmv_zip_key(list(zips.values())[0]) if (need_key and zips) else None
        if key:
            _log("加密密钥: %s… (来自项目内)" % key.hex()[:8])
        elif need_key:
            _log("有加密文件但未找到密钥, 加密件跳过, 明文照搬")

        with LOCK:
            STATE["phase"] = "rpgmv"
        os.makedirs(out, exist_ok=True)
        _log("开始搬运 -> " + out)
        last = 0.0
        for idx, (zp, inf, cat) in enumerate(jobs):
            PAUSE_EVT.wait()
            zf = zips[zp]
            name = inf.filename
            pre = RPGMV_IMG_PRE if cat == tag_img else RPGMV_AUD_PRE
            rel = name[len(pre):].replace("\\", "/")
            low = rel.lower()
            stem = os.path.splitext(os.path.basename(rel))[0]
            sub = os.path.dirname(rel).replace("/", "__")
            base = (sub + "__" if sub else "") + stem
            try:
                if low.endswith(RPGMV_ENC_IMG + RPGMV_ENC_AUD):
                    if key is None:
                        with LOCK:
                            STATE["skip"] += 1
                        continue
                    raw = zf.read(inf)
                    if len(raw) < 32 or raw[:16] != RPG_MAGIC:
                        with LOCK:
                            STATE["fail"] += 1
                        _log("非 RPG 加密头: " + rel)
                        continue
                    payload = raw[16:]
                    dec = _rpg_xor(payload[:16], key) + payload[16:]
                    ext = _rpg_detect_ext(dec)
                    if ext == ".bin":
                        with LOCK:
                            STATE["fail"] += 1
                        _log("格式未识别(密钥可能不对): " + rel)
                        continue
                    data, ext = dec, ext
                else:
                    data = zf.read(inf)
                    ext = os.path.splitext(rel)[1]
                dst = os.path.join(out, cat, base + ext)
                if os.path.exists(dst) and os.path.getsize(dst) > 0:
                    with LOCK:
                        STATE["skip"] += 1
                else:
                    d = os.path.dirname(dst)
                    if d:
                        os.makedirs(d, exist_ok=True)
                    with open(dst, "wb") as f:
                        f.write(data)
                    with LOCK:
                        STATE["ok"] += 1
            except BaseException as e:
                with LOCK:
                    STATE["fail"] += 1
                _log("失败 %s: %r" % (rel, e))
            with LOCK:
                STATE["processed"] = idx + 1
                STATE["cur"] = rel
            now = time.time()
            if now - last > 1.2 and idx + 1 < len(jobs):
                last = now
                _log("搬运中 %d/%d …" % (idx + 1, len(jobs)))

        _register_project(out, STATE.get("task", ""))
        _log("RPG Maker 搬运完成: 成功 %d, 跳过(已存在) %d, 失败 %d, 耗时 %.1fs"
             % (STATE["ok"], STATE["skip"], STATE["fail"], time.time() - t0))
    except BaseException as e:
        with LOCK:
            STATE["error"] = str(e)
        _log("RPG Maker 搬运异常: %r" % e)
        traceback.print_exc()
    finally:
        for zf in zips.values():
            try:
                zf.close()
            except Exception:
                pass


# ===================== 序列帧表 -> 视频 =====================
def _sprite_collect_images(src, images):
    if images:
        return [p for p in images if p and os.path.exists(p)]
    out = []
    for root, _, names in os.walk(src):
        for n in sorted(names):
            if n.lower().endswith(VIDEO_IMG_EXTS):
                out.append(os.path.join(root, n))
    return sorted(out)


def _corner_bg(im):
    """取四角像素平均色作为背景, 用于把透明区域铺实, 避免转 yuv420p 后透明处发黑边。"""
    W, H = im.size
    pts = [im.getpixel((0, 0)), im.getpixel((W - 1, 0)),
           im.getpixel((0, H - 1)), im.getpixel((W - 1, H - 1))]
    r = sum(p[0] for p in pts) // 4
    g = sum(p[1] for p in pts) // 4
    b = sum(p[2] for p in pts) // 4
    return (r, g, b, 255)


def _flatten(im, bg):
    base = Image.new("RGBA", im.size, bg)
    base.paste(im, mask=im.split()[3])
    return base


def _sprite_split_sheet(img, cols, rows, fw_in=0, fh_in=0):
    W, H = img.size
    fw = fw_in if fw_in > 0 else W // cols
    fh = fh_in if fh_in > 0 else H // rows
    frames = []
    for r in range(rows):
        for c in range(cols):
            frames.append(img.crop((c * fw, r * fh, (c + 1) * fw, (r + 1) * fh)))
    return frames, fw, fh


def _sprite_worker(src, images, cols, rows, fps, audio, loop, out, name, fw_in=0, fh_in=0):
    """多张序列帧表按列/行切帧拼接, ffmpeg 编码 mp4, 可选挂音频。"""
    t0 = time.time()
    tmp = None
    try:
        if not FFMPEG_CLI:
            raise RuntimeError("未检测到 ffmpeg, 请先在 Termux 执行: pkg install ffmpeg")
        paths = _sprite_collect_images(src, images)
        if not paths:
            raise ValueError("未找到图片素材")
        cols = max(1, int(cols)); rows = max(1, int(rows))
        fps = max(1, int(fps)); loop = max(1, int(loop))

        with LOCK:
            STATE.update({"mode": "sprite", "phase": "splitting", "running": True, "done": False,
                          "processed": 0, "total": 0, "ok": 0, "fail": 0, "cur": "", "out_dir": out})
        all_frames = []
        fw = fh = None
        for pi, p in enumerate(paths):
            PAUSE_EVT.wait()
            try:
                im = Image.open(p).convert("RGBA")
                bg = _corner_bg(im)
                im = _flatten(im, bg)
                fr, w, h = _sprite_split_sheet(im, cols, rows, fw_in, fh_in)
                if fw is None:
                    fw, fh = w, h
                for f in fr:
                    if f.size != (fw, fh):
                        canvas = Image.new("RGBA", (fw, fh), bg)
                        canvas.paste(f, (0, 0)); f = canvas
                    all_frames.append(f)
                _log("图 %s 原始 %dx%d, 帧格 %dx%d, 切出 %d 帧" % (
                    os.path.basename(p), im.size[0], im.size[1], w, h, len(fr)))
            except BaseException as e:
                with LOCK:
                    STATE["fail"] += 1
                _log("切帧失败 %s: %r" % (os.path.basename(p), e))
            with LOCK:
                STATE["processed"] = pi + 1
        if loop > 1:
            all_frames = all_frames * loop
        if not all_frames:
            raise ValueError("切出的帧为空")
        with LOCK:
            STATE["total"] = len(all_frames)
            STATE["phase"] = "encoding"
        _log("共 %d 帧, 帧率 %d, 开始编码…" % (len(all_frames), fps))

        tmp = tempfile.mkdtemp(prefix="sprite_")
        for i, f in enumerate(all_frames):
            f.save(os.path.join(tmp, "frame_%04d.png" % i), compress_level=PNG_COMPRESS)
            with LOCK:
                STATE["processed"] = i + 1

        os.makedirs(out, exist_ok=True)
        outmp4 = os.path.join(out, _safe_name(name) + ".mp4")
        cmd = [FFMPEG_CLI, "-y", "-framerate", str(fps),
               "-i", os.path.join(tmp, "frame_%04d.png")]
        has_audio = bool(audio and os.path.exists(audio))
        if has_audio:
            cmd += ["-i", audio, "-c:a", "aac"]
        cmd += ["-pix_fmt", "yuv420p",
                "-vf", "pad=ceil(iw/2)*2:ceil(ih/2)*2:0:0",
                "-c:v", "libx264", "-crf", str(VIDEO_CRF), "-preset", VIDEO_PRESET,
                "-profile:v", "high", "-r", str(fps)]
        if has_audio:
            cmd += ["-shortest"]
        cmd += [outmp4]
        r = subprocess.run(cmd, capture_output=True, check=False)
        if r.returncode != 0:
            err = (r.stderr or b"").decode("utf-8", "ignore")[-800:]
            raise RuntimeError("ffmpeg 编码失败: " + err)
        with LOCK:
            STATE["ok"] = len(all_frames)
        _register_project(out, STATE.get("task", ""))
        _log("视频完成: %s  帧格 %dx%d, 共 %d 帧, 耗时 %.1fs" % (
            outmp4, fw, fh, len(all_frames), time.time() - t0))
    except BaseException as e:
        with LOCK:
            STATE["error"] = traceback.format_exc()[-1500:]
        _log("致命错误: " + repr(e))
    finally:
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)
        with LOCK:
            STATE["running"] = False
            STATE["paused"] = False
            PAUSE_EVT.set()
            STATE["done"] = True
            STATE["phase"] = "done"


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body.encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionError, OSError):
            # 前端轮询断开/页面切换, 管道已关, 静默忽略
            pass

    def do_OPTIONS(self):
        self._send(200, "{}")

    def log_message(self, *a):
        pass

    def do_GET(self):
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)
        def _q(k): return qs.get(k, [""])[0]

        if parsed.path == "/api/status":
            with LOCK:
                d = dict(STATE)
            d["ver"] = VERSION
            d["caps"] = ["apk", "apps", "etc", "astc", "pvrtc", "bc", "atc",
                         "crunch", "ktx2", "pkm", "pvr"]
            d["unitypy"] = {"ok": UNITYPY_OK, "err": UNITYPY_ERR}
            d["native"] = {"on": NATIVE["lib"] is not None, "err": NATIVE["err"],
                           "cc": os.path.basename(_native_cc() or ""),
                           "building": bool(NATIVE["building"]),
                           "built_at": NATIVE["built_at"]}
            self._send(200, json.dumps(d, ensure_ascii=False))
        elif parsed.path == "/api/native":
            cc = _native_cc()
            self._send(200, json.dumps(
                {"ok": True,
                 "on": NATIVE["lib"] is not None,
                 "err": NATIVE["err"],
                 "log": NATIVE["log"],
                 "building": bool(NATIVE["building"]),
                 "built_at": NATIVE["built_at"],
                 "compiler": cc,
                 "src_dir": NATIVE_SRC,
                 "lib": NATIVE_LIB,
                 "lib_exists": os.path.exists(NATIVE_LIB)},
                ensure_ascii=False))
        elif parsed.path == "/api/history":
            self._send(200, json.dumps(
                {"ok": True, "history": _load_json(HISTORY_FILE, [])},
                ensure_ascii=False))
        elif parsed.path == "/api/stage/scan":
            items = _stage_paths()
            with LOCK:
                busy = STATE.get("stage") or ""
            self._send(200, json.dumps(
                {"ok": True, "items": items,
                 "total": sum(i["bytes"] for i in items),
                 "busy": busy, "ver": VERSION},
                ensure_ascii=False))
        elif parsed.path == "/api/projects":
            projects = []
            for p in _load_projects():
                counts = {"image": 0, "sprite": 0, "audio": 0, "video": 0}
                try:
                    for it in _scan_project_files(p.get("path", "")):
                        counts[it["cat"]] += 1
                except OSError:
                    pass
                projects.append({**p, "counts": counts})
            self._send(200, json.dumps({"ok": True, "projects": projects},
                                        ensure_ascii=False))
        elif parsed.path == "/api/media":
            d = _safe_lib_dir(_q("path"))
            if not d:
                self._send(200, json.dumps({"ok": False, "msg": "目录不存在或越界", "items": []}))
                return
            cat = _q("cat"); kw = _q("q").lower()
            items = _scan_project_files(d)
            if cat:
                items = [i for i in items if i["cat"] == cat]
            if kw:
                items = [i for i in items if kw in i["name"].lower()]
            self._send(200, json.dumps({"ok": True, "items": items},
                                        ensure_ascii=False))
        elif parsed.path == "/api/apk/scan":
            try:
                items = _apk_find()
            except Exception:
                items = []
            self._send(200, json.dumps({"ok": True, "items": items},
                                        ensure_ascii=False))
        elif parsed.path == "/api/file":
            fp = _safe_lib_path(_q("path"))
            if not fp:
                self._send(404, json.dumps({"ok": False, "msg": "文件不存在"}))
                return
            self._send_lib_file(fp)
        else:
            self._send(200, json.dumps({"ok": True, "msg": "backend alive", "version": VERSION}),
                       "application/json; charset=utf-8")

    def _send_lib_file(self, path):
        """静态文件流, 支持 HTTP Range(音频/视频拖动进度条、大图分段加载)。"""
        try:
            size = os.path.getsize(path)
        except OSError:
            self._send(404, json.dumps({"ok": False, "msg": "文件不存在"}))
            return
        ext = os.path.splitext(path)[1].lower()
        mime = LIB_MIME.get(ext, "application/octet-stream")
        start, end, partial = 0, size - 1, False
        rng = self.headers.get("Range")
        if rng:
            m = re.match(r"bytes=(\d*)-(\d*)", rng)
            if m:
                s, e = m.group(1), m.group(2)
                if s:
                    start = int(s)
                if e:
                    end = int(e)
                partial = True
        if start > end or start >= size:
            try:
                self.send_response(416)
                self.send_header("Content-Range", "bytes */%d" % size)
                self.end_headers()
            except OSError:
                pass
            return
        end = min(end, size - 1)
        length = end - start + 1
        try:
            self.send_response(206 if partial else 200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(length))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Access-Control-Allow-Origin", "*")
            if partial:
                self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
            self.end_headers()
            with open(path, "rb") as f:
                f.seek(start)
                remain = length
                while remain > 0:
                    chunk = f.read(min(65536, remain))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remain -= len(chunk)
        except (BrokenPipeError, ConnectionError, OSError):
            pass

    def _read_cfg(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8") if length else "{}"
        try:
            return json.loads(raw)
        except Exception:
            return {}

    def do_POST(self):
        if self.path.startswith("/api/logs/clear"):
            with LOCK:
                STATE["logs"] = []
            self._send(200, json.dumps({"ok": True}))
            return
        if self.path.startswith("/api/native/build"):
            ok, log = _native_build()
            self._send(200 if ok else 500, json.dumps(
                {"ok": ok, "err": NATIVE["err"], "log": log,
                 "on": NATIVE["lib"] is not None,
                 "compiler": os.path.basename(_native_cc() or "")},
                ensure_ascii=False))
            return
        if self.path.startswith("/api/stage/clean"):
            cfg = self._read_cfg()
            want = set(p for p in (cfg.get("paths") or []) if isinstance(p, str))
            with LOCK:
                busy = STATE.get("stage") or ""
            items = _stage_paths()
            sel = [i for i in items if (not want) or i["path"] in want]
            removed, freed, skipped = 0, 0, []
            for it in sel:
                rp = _stage_safe(it["path"])
                if not rp:
                    skipped.append(it["name"] + "(路径不合法)")
                    continue
                if busy and os.path.realpath(busy) == rp:
                    skipped.append(it["name"] + "(正在使用)")
                    continue
                shutil.rmtree(rp, ignore_errors=True)
                if os.path.exists(rp):
                    skipped.append(it["name"] + "(删不掉, 可能被占用)")
                else:
                    removed += 1
                    freed += it["bytes"]
            if removed:
                _log("清理临时残留: 删除 %d 个目录, 释放 %.1fMB"
                     % (removed, freed / 1048576.0))
            else:
                _log("清理临时残留: 没有可删的目录" +
                     ("(跳过 %d 个)" % len(skipped) if skipped else ""))
            self._send(200, json.dumps(
                {"ok": True, "removed": removed, "freed": freed,
                 "skipped": skipped}, ensure_ascii=False))
            return
        if self.path.startswith("/api/projects/add"):
            cfg = self._read_cfg()
            path = str(cfg.get("path") or "").strip()
            name = str(cfg.get("name") or "").strip()
            d = _safe_lib_dir(path)
            if not d:
                self._send(200, json.dumps({"ok": False, "msg": "目录不存在或不在公共存储下"})); return
            _register_project(d, name, added="manual")
            self._send(200, json.dumps({"ok": True, "path": d})); return

        if self.path.startswith("/api/projects/remove"):
            cfg = self._read_cfg()
            pid = str(cfg.get("id") or "").strip()
            lst = [p for p in _load_projects() if p.get("id") != pid]
            _save_projects(lst)
            self._send(200, json.dumps({"ok": True})); return

        if self.path.startswith("/api/pause"):
            with LOCK:
                if STATE["running"] and not STATE["paused"]:
                    STATE["paused"] = True
                    PAUSE_EVT.clear()
                    _log("已暂停, 已处理进度保留, 可随时继续")
            self._send(200, json.dumps({"ok": True, "paused": True})); return

        if self.path.startswith("/api/resume"):
            with LOCK:
                if STATE["running"] and STATE["paused"]:
                    STATE["paused"] = False
                    PAUSE_EVT.set()
                    _log("继续导出…")
            self._send(200, json.dumps({"ok": True, "paused": False})); return

        if self.path.startswith("/api/scan"):
            with LOCK:
                if STATE["running"]:
                    self._send(200, json.dumps({"ok": False, "msg": "已在运行"})); return
            cfg = self._read_cfg()
            src = (cfg.get("src") or DEFAULT_SRC).strip()
            threading.Thread(target=_scan_worker, args=(src,), daemon=True).start()
            self._send(200, json.dumps({"ok": True})); return

        if self.path.startswith("/api/replace"):
            with LOCK:
                if STATE["running"]:
                    self._send(200, json.dumps({"ok": False, "msg": "已在运行"})); return
            cfg = self._read_cfg()
            name = str(cfg.get("name") or "").strip()
            if not name:
                self._send(200, json.dumps({"ok": False, "msg": "请填写任务名"})); return
            mappings = [m for m in (cfg.get("mappings") or []) if str(m.get("png") or "").strip()]
            if not mappings:
                self._send(200, json.dumps({"ok": False, "msg": "请至少为一张贴图填写新 PNG 路径"})); return
            src = (cfg.get("src") or DEFAULT_SRC).strip()
            force_rgba = bool(cfg.get("force_rgba", True))
            tname = _safe_name(name)
            out = os.path.join(ROOT_OUT, tname + "_替换")
            _record_history(tname, src, False)
            with LOCK:
                STATE.update({"running": True, "done": False, "error": "", "phase": "loading",
                    "paused": False, "processed": 0, "total": len(mappings), "ok": 0, "fail": 0,
                    "cur": "", "logs": [], "task": tname, "out_dir": out, "cfg": cfg,
                    "mode": "replace", "scan_items": []})
            PAUSE_EVT.set()
            threading.Thread(target=_replace_worker,
                             args=(src, out, mappings, force_rgba), daemon=True).start()
            self._send(200, json.dumps({"ok": True, "out_dir": out})); return

        if self.path.startswith("/api/rpg"):
            with LOCK:
                if STATE["running"]:
                    self._send(200, json.dumps({"ok": False, "msg": "已在运行"})); return
            cfg = self._read_cfg()
            src = (cfg.get("src") or DEFAULT_SRC).strip()
            name = str(cfg.get("name") or "").strip()
            out = str(cfg.get("out") or "").strip()
            if not out:
                if not name:
                    self._send(200, json.dumps({"ok": False, "msg": "请填写任务名"})); return
                out = os.path.join(ROOT_OUT, _safe_name(name) + "_rpg")
            key = str(cfg.get("key") or "").strip()
            if key and len(key) != 32:
                self._send(200, json.dumps({"ok": False, "msg": "key 需为 32 位 hex"})); return
            with LOCK:
                STATE.update({"running": True, "done": False, "error": "", "phase": "loading",
                    "paused": False, "processed": 0, "total": 0, "ok": 0, "fail": 0, "skip": 0,
                    "cur": "", "logs": [], "task": _safe_name(name) or "rpg", "out_dir": out,
                    "cfg": cfg, "mode": "rpg"})
            PAUSE_EVT.set()
            threading.Thread(target=_rpg_worker, args=(src, out, key), daemon=True).start()
            self._send(200, json.dumps({"ok": True, "out_dir": out})); return

        if self.path.startswith("/api/sprite"):
            with LOCK:
                if STATE["running"]:
                    self._send(200, json.dumps({"ok": False, "msg": "已在运行"})); return
            cfg = self._read_cfg()
            name = str(cfg.get("name") or "").strip()
            if not name:
                self._send(200, json.dumps({"ok": False, "msg": "请填写任务名"})); return
            src = (cfg.get("src") or DEFAULT_SRC).strip()
            images = [str(x).strip() for x in (cfg.get("images") or []) if str(x).strip()]

            def _iv(v, d):
                try:
                    return int(v)
                except Exception:
                    return d
            cols = _iv(cfg.get("cols"), 4)
            rows = _iv(cfg.get("rows"), 1)
            fps = _iv(cfg.get("fps"), VIDEO_FPS)
            loop = _iv(cfg.get("loop"), VIDEO_LOOP)
            fw_in = _iv(cfg.get("fw"), 0)
            fh_in = _iv(cfg.get("fh"), 0)
            audio = str(cfg.get("audio") or "").strip()
            if audio and not os.path.exists(audio):
                self._send(200, json.dumps({"ok": False, "msg": "音频文件不存在: " + audio})); return
            out = os.path.join(ROOT_OUT, _safe_name(name) + "_视频")
            with LOCK:
                STATE.update({"running": True, "done": False, "error": "", "phase": "loading",
                    "paused": False, "processed": 0, "total": 0, "ok": 0, "fail": 0, "skip": 0,
                    "cur": "", "logs": [], "task": _safe_name(name), "out_dir": out, "cfg": cfg,
                    "mode": "sprite"})
            PAUSE_EVT.set()
            threading.Thread(target=_sprite_worker,
                             args=(src, images, cols, rows, fps, audio, loop, out, name, fw_in, fh_in),
                             daemon=True).start()
            self._send(200, json.dumps({"ok": True, "out_dir": out})); return

        if self.path.startswith("/api/apk"):
            with LOCK:
                if STATE["running"]:
                    self._send(200, json.dumps({"ok": False, "msg": "已在运行"})); return
            cfg = self._read_cfg()
            apks = []
            for x in (cfg.get("apks") or []):
                x = str(x or "").strip()
                if x and x not in apks:
                    apks.append(x)
            one = str(cfg.get("apk") or "").strip()
            if one and one not in apks:
                apks.insert(0, one)
            if not apks:
                self._send(200, json.dumps({"ok": False, "msg": "请先选择 APK 或填写路径"})); return
            for a in apks:
                if not os.path.isabs(a) or not os.path.isfile(a):
                    self._send(200, json.dumps({"ok": False, "msg": "文件不存在: " + a})); return
                if not a.lower().endswith(APK_ACCEPT_EXT):
                    self._send(200, json.dumps({"ok": False, "msg": "只接受 apk/zip/xapk/apks/aab: " + os.path.basename(a)})); return
            apk = apks[0]
            name = str(cfg.get("name") or "").strip() or os.path.splitext(os.path.basename(apk))[0]
            tname = _safe_name(name) or "apk"
            out = os.path.join(ROOT_OUT, tname)
            do_tex = bool(cfg.get("tex", True))
            do_sprite = bool(cfg.get("sprite", True))
            do_audio = bool(cfg.get("audio", True))
            do_decode = bool(cfg.get("decode", True))
            do_generic = bool(cfg.get("generic", True))
            if not (do_tex or do_sprite or do_audio or do_generic):
                self._send(200, json.dumps({"ok": False, "msg": "至少勾选一项要提取的内容"})); return
            _record_history(tname, apk, False)
            with LOCK:
                STATE.update({"running": True, "done": False, "error": "", "phase": "loading",
                    "paused": False, "processed": 0, "total": 0, "ok": 0, "fail": 0, "skip": 0,
                    "aok": 0, "afail": 0, "cur": "", "logs": [], "task": tname,
                    "out_dir": out, "cfg": cfg, "mode": "apk", "scan_items": []})
            PAUSE_EVT.set()
            threading.Thread(target=_apk_worker,
                             args=(apks, out, do_tex, do_sprite, do_audio, do_decode, do_generic),
                             daemon=True).start()
            self._send(200, json.dumps({"ok": True, "out_dir": out}, ensure_ascii=False)); return

        if not self.path.startswith("/api/run"):
            self._send(404, json.dumps({"ok": False})); return

        with LOCK:
            if STATE["running"]:
                self._send(200, json.dumps({"ok": False, "msg": "已在运行"})); return
        cfg = self._read_cfg()

        name = str(cfg.get("name") or "").strip()
        if not name:
            self._send(200, json.dumps({"ok": False, "msg": "请填写任务名"})); return

        src = cfg.get("src") or DEFAULT_SRC
        tname = _safe_name(name)
        out = os.path.join(ROOT_OUT, tname)
        do_tex = bool(cfg.get("tex", EXPORT_TEX))
        do_sprite = bool(cfg.get("sprite", EXPORT_SPRITE))
        do_audio = bool(cfg.get("audio", EXPORT_AUDIO))
        do_decode = bool(cfg.get("adecode", AUDIO_DECODE))
        resume_flag = bool(cfg.get("resume", True))

        _record_history(tname, src, False)
        with LOCK:
            STATE.update({"running": True, "done": False, "error": "", "phase": "loading",
                "paused": False, "resume": False,
                "processed": 0, "total": 0, "ok": 0, "fail": 0, "skip": 0,
                "aok": 0, "afail": 0, "unsup": 0, "etcdec": 0,
                "cur": "", "logs": [], "task": tname, "out_dir": out, "cfg": cfg})
        PAUSE_EVT.set()
        threading.Thread(target=_worker,
                         args=(src, out, do_tex, do_sprite, do_audio, do_decode, resume_flag),
                         daemon=True).start()
        self._send(200, json.dumps({"ok": True, "out_dir": out}))


def main():
    os.makedirs(ROOT_OUT, exist_ok=True)
    # 段错误(原生解码库踩到畸形纹理)会让进程瞬间消失、日志戛然而止。
    # 打开 faulthandler 后崩溃时会把 C/Python 调用栈打进 stderr(即 unity_tool.log), 便于定位。
    try:
        import faulthandler
        faulthandler.enable()
        _fh = open(os.path.join(os.path.expanduser("~"), ".unity_crash.log"), "a")
        faulthandler.enable(file=_fh, all_threads=True)
    except BaseException:
        pass
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    try:
        server.daemon_threads = True
        server.allow_reuse_address = True
    except Exception:
        pass
    print("Unity 素材导出后端 v" + VERSION)
    print("浏览器打开: http://localhost:%d" % PORT)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已退出")


if __name__ == "__main__":
    main()
