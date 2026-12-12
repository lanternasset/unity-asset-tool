#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
纹理解码自检 —— 原生 C(.so) 与纯 Python 两条路径逐像素比对

用法:
    python texselftest.py                 # 默认读 ~/unity_img_tool.py
    python texselftest.py /path/to/unity_img_tool.py
    python texselftest.py --full          # ASTC 六种块尺寸全测(慢一倍)

不用准备任何游戏或 APK。ASTC 用内置的 48×48 真实编码数据(astcenc 产出),
ETC/PVRTC 用固定种子随机块。两条解码路径各解一遍,逐像素比对。
"""

import os
import sys
import time
import codecs
import random
import shutil
import importlib.util
import unicodedata

SEED = 20261213
PORT = int(os.environ.get("TEXSELF_PORT", "8080"))
C_OK, C_BAD, C_WARN, C_DIM, C_END = "\033[32m", "\033[31m", "\033[33m", "\033[2m", "\033[0m"

ASTC_W = ASTC_H = 48
# 48×48 真图(渐变+圆形 alpha)经 astcenc LDR 编码, 六种块尺寸, 全部合法块
ASTC_DATA = {
    "4x4": (
    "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"
    ),
    "5x5": (
    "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"
    "Pt9G305fhpsCQqTP/rSvZz7/Tf9Nd4UzAQ=="
    ),
    "6x6": (
    "XSh8VIzyrB1hEGuzfVXpCr2HVQFATKqKohWqv4apLAC9h0UOQMWrCmJXjH7LYTwDvYdJD2BhqopiEaovz2koA66H7QPItjX/ftCf"
    "7qDPjgC9h58KYH6qimIVrC7PqSoAvYebDUD7qgpiEaivzqEqAL2HpwzgX6qKYhWoL84pKAMfQiN0uOhoafHbSs1F5aiCXSh81JyG"
    "rTVlXWvrT1HpBL2HZY5k6qoKYleo/86hOjJhqeRrAhKr3Xm96QL+uRcAYQkR9KH/lNLPNjFYAc8zBL2H/4rlW6qKYhWqr86pCjK9"
    "h/uN5beqCmIVqC/PoSogvYfnDMW+qopiFYwuy2koAx+CQZKt0v5c/tuOzSXpqAIfQmeuMFdpafHrjt0m6amCbWiN7fgTcr5ZAccu"
    "/b8xAb0HrbhO6m4MYhWoL8+hKgC9B313TspcG2IVqC/PoSoABAmesSLsrT0xjlf1/88QAF3ILhQr7r3NaXNrM3+fKQRhqZKr/IPV"
    "/ScCoRv+/wEA7oNBkur1llz+21tRYa6sDF0oVbQ0u601zWr7c/+fwQC9B13pFv7rEmIVqC/PoSoAvQetuBa+2RliFagvz6EqAL0H"
    "fXcW3vYQYhWoL8+hKgDxqDALizN1s83BkXq/rQUAYYmoo0x3iEIXSyEaHs/zfGGpnavc0qDdbQ6hG/7/AQAfgkGS11vLXP7bjs1F"
    "5agCYUkI1dE9T0o/dcxm/v8DAAKRE/JGvvPGQfEmfBOfcikEyS5Du8ZR8DWQ5wnA/ncEYelVEnwjAchYRH74/P+APH0Hy7UjAwZE"
    "JHKOjmIBVgBtaIhnF1HmEfGlxBCdUwgAvYen7C/Fq4piFaivzqkKMG2oEhRe45xTaUEhTf1/CwAEgVtSVDkT5mlpAQAAuP//BImg"
    "w8gewnAm7lHA4zAI8r0HrbjbaSELYhWoL89hKANPB72+5xJFTKHRRscnJJYYbSisjQc5rlv/IjQa/N8EAAIptsVaeZG7WFbUrAX/"
    "pwC9h6f8am6rimIRqC/PKSgDYamdCyI/qP2BDqEb/v8TAL2HVVF3LKuKohGqv4apLADfhQnrKazHPK/qLIPI1AUKbYiQbwUxxdBs"
    "l+gVnDM8BASJkHW3lLs9M0zD8T/DAwACybqL2CexaZ9a5r+Ff/UPvYebXTf3qgpiFaivzqEKMr2Hp1xX36uKYhWoL8+pCjC9h1Ew"
    "M8WrCmIVqC/PoSoAvYdVMVPtqoqiFay+gmkuAH2HJd3ItjVFrFa+nmtFFgO9h0k/M/OrimIVqi/OKSgDfYft2+inNUQkFo4OYwFW"
    "AL2HnzrTX6uKYhWsLstpKAO9h5s9s1eqCmIRqC/PISgDrodX3tirNf9xMF8RoM+BAA=="
    ),
    "8x8": (
    "FYj3gwxABLJWEEOsZX84AN+FFQMNtDW/j30qstjQZQLfhZkFoa41u49tLrPY1GQC34XtAcG3Nb+PfS5y2+BlAN+FzwRhpzW7z20u"
    "s8TQZBAzhGcEbaU1f++hTyPDV2kCFYiIg4yS0rM2pCatZX84AAZolUNKZfZaM36vg/9VAAA1KAK0JYr7bwZua3OvrbEBFih8tcVS"
    "2o31ZhmG//6eFBUojqPekqi2VtrS5Ee/BQAzhGcU1qk1f+9hTyPDV2kCFYgIFOFYt20FLm3bVn84AASLCJVxZdGumrXg/99bAgC9"
    "B6W5Mv9rGWp3jG3LYTwD3wW9c+LcHr+PfS7y2NBlAmkou3XN/Xf3DL4bABARxhhEhauSazLMEwAAAACA8Pz/FYgI9DBzuW0F05bb"
    "Vn84AGmIpWMIsVufKBMc5JxzzntEBeXhan+GBAAAwPD+////JOvVKRA0JjFvHv7/dwDC/UWwh2GrSfU4csvImf97AwEzhGe2I6Y1"
    "f++hTyPDV2kARIUlIW8izBMAAADA8Pz//0SFTTrvMs4SAAAAAAAAgOBpyJijTHfo105XCP/vGQIA3YiHRe8P883EMnA/Rr2oDAbo"
    "s6O3nnxb1z+LLH9VAAAzhGf+Sac1f+ehTyPDV2kC34Wx3gC0NX+OfSnyxNAVAjOENd+krjV7rmNvQsNjKADfhZmfyLc1u49tLjPb"
    "5GQQ34X9n2inNb+PfS7y2NBlAt+Fz97srTW7z20us8TQZBIzhGee+Ks1f+9hTyPDV2kC"
    ),
    "10x10": (
    "vYcRAAEOqgpiV6jvzqE6Mt+FpQGptjW/h74OfFvgaQC9h40LVHmrCmJXqO/OoToyvYffCSReqwpiV6jvzqE6MrKEVwTtszXx+b5z"
    "q5QQIgAVqacDYzF8W2s6p5t/fwAA5SisUdjHO2MbL/z//9sBABlRSWXK9If1mVdaq/eU9pRFaaJDd2p7V6v7n///MwAAaYEbJ9zi"
    "gIfyEsT8/////waR2iF029BtQbet//8lAABFya2jBi32u9D7n/z/ACDwhIkHdbV9/UEAADDOf88xBGkJ8ONLlOJ/S0IIIYQQc/+u"
    "h1e0h7R1/7+fXhHBKIAAaSm7VZ75hU/lDgAAQGRGAOXoVdjZk+LmltIBDh8+cPwGKYqDcHfM1TI3DP9VpaoAFQmJZzWXblczd+wd"
    "f38AAL2H13hHdqqqolbffP/NJDC9h2G5U+yqKiIa1+s2yUYA34Ul36y3df/7fO/t2iYMAb2H/b9zXqsqInLf67bJBjDfhX/fYKV1"
    "/3f/7+3aJgwC7oOr8z3o61z+V7/VaWEsBA=="
    ),
    "12x12": (
    "F4EFJGAD2Vz+/9vWSiQJAN+FhQMuvy1/p761fVXiWRgzhG0DybUVf65jbyLDYykAF4GPFWDz6lz+/9vaSiQJADNEk8791N4/zrEq"
    "QtMUSRAEsCHNeUfVc/eVrXws/w8AhGm3odxgyn7J+///P0cwDISBaxePE+ZMCgAgzPv///8EL7A1fdukxFvAuHeuFREAhJAozW4l"
    "tflWdFFliFWvV/Lo1aWu6F+lgAIABnQQDngEKCi4F+voQ621TW03/w8ALoSBrIimNe/0RWd4iSswwS6Ememot8XMxERESIiKsAHf"
    "hX3vrH0Xv499LvI48G0CF4HvVTrljlz+/9vWSiQJAA=="
    ),
}


def _w(s):
    s = s.replace(C_OK, "").replace(C_BAD, "").replace(C_WARN, "").replace(C_DIM, "").replace(C_END, "")
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in s)


def pad(s, n):
    return s + " " * max(0, n - _w(s))


def short(p):
    parts = [x for x in str(p).split("/") if x]
    return ".../" + "/".join(parts[-2:]) if len(parts) > 2 else str(p)


def line(ch="─", n=46):
    print(C_DIM + ch * n + C_END)


def load_backend(path):
    if not os.path.exists(path):
        print(C_BAD + "找不到后端: %s" % path + C_END)
        sys.exit(1)
    spec = importlib.util.spec_from_file_location("uimg", path)
    m = importlib.util.module_from_spec(spec)
    t0 = time.time()
    spec.loader.exec_module(m)          # 模块级会执行 _native_load()
    return m, time.time() - t0


def diff(a, b):
    """逐像素(4 字节)比对, 返回不同像素数"""
    if a == b:
        return 0
    n = min(len(a), len(b))
    d = 0
    for i in range(0, n, 4):
        if a[i] != b[i] or a[i + 1] != b[i + 1] or a[i + 2] != b[i + 2] or a[i + 3] != b[i + 3]:
            d += 1
    return d


def py_astc(M, data, w, h, bw, bh):
    """纯 Python 整图 ASTC(后端只暴露单块入口, 这里循环拼图)"""
    px = bytearray(w * h * 4)
    nbx = (w + bw - 1) // bw
    nby = (h + bh - 1) // bh
    getblk = M._astc_at
    for by in range(nby):
        for bx in range(nbx):
            c = getblk(data, (by * nbx + bx) * 16, bw, bh)
            for y in range(bh):
                yy = by * bh + y
                if yy >= h:
                    break
                row = y * bw
                for x in range(bw):
                    xx = bx * bw + x
                    if xx >= w:
                        break
                    r, g, b, a = c[row + x]
                    o = (yy * w + xx) * 4
                    px[o] = r
                    px[o + 1] = g
                    px[o + 2] = b
                    px[o + 3] = a
    return bytes(px)


def pair(pyfn, natfn):
    """跑一组, 返回 (状态, 差异像素, py耗时, nat耗时)"""
    t0 = time.perf_counter()
    try:
        py = pyfn()
    except Exception as e:
        return ("pyerr", "纯Python异常: %s" % e, 0.0, 0.0)
    t1 = time.perf_counter()
    try:
        nat = natfn()
    except Exception as e:
        return ("naterr", "原生异常: %s" % e, t1 - t0, 0.0)
    t2 = time.perf_counter()
    if nat is None:
        return ("nonative", "原生未返回(库未加载/解码被拒)", t1 - t0, 0.0)
    return ("ok" if diff(py, nat) == 0 else "diff", diff(py, nat), t1 - t0, t2 - t1)


def main():
    full = "--full" in sys.argv
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    back = os.path.expanduser(args[0] if args else "~/unity_img_tool.py")

    print()
    print("  纹理解码自检 · 原生C vs 纯Python")
    line("═")
    M, tload = load_backend(back)
    nat = M.NATIVE
    on = nat.get("lib") is not None
    print("  后端   : v%s (载入 %.2fs)" % (getattr(M, "VERSION", "?"), tload))
    if on:
        print("  原生库 : %s" % (C_OK + "已加载 · 可调用" + C_END))
    else:
        print("  原生库 : %s" % (C_WARN + "未加载 · " + str(nat.get("err"))[:22] + C_END))
        print("           " + C_DIM + "先跑 bash ~/unity_tool.sh native" + C_END)
    print()

    # ---------- 运行时(HTTP 探测, 可选) ----------
    def probe():
        import json
        import urllib.request
        try:
            with urllib.request.urlopen("http://127.0.0.1:%d/api/status" % PORT, timeout=3) as r:
                return json.loads(r.read().decode("utf-8", "replace"))
        except Exception:
            return None

    st = probe()
    if st is not None:
        caps = st.get("caps") or []
        n = (st.get("native") or {})
        print("  服务端 : %s在线%s · v%s · %d 项能力" % (
            C_OK, C_END, st.get("ver", "?"), len(caps)))
        print("  进程态 : 原生%s · 输出 %s" % (
            (C_OK + "启用" + C_END) if n.get("on") else (C_WARN + "未启用" + C_END),
            short(st.get("out_dir") or getattr(M, "ROOT_OUT", "?"))))
        want = {"apk", "apps", "etc", "astc", "pvrtc", "bc", "atc", "crunch", "ktx2", "pkm", "pvr"}
        miss = want - set(caps)
        if miss:
            print("  %s缺能力: %s%s" % (C_WARN, ",".join(sorted(miss)), C_END))
        if getattr(M, "VERSION", "") != st.get("ver"):
            print("  %s版本不一致%s: 文件 %s / 进程 %s" % (
                C_WARN, C_END, getattr(M, "VERSION", ""), st.get("ver")))
            print("  %s→ 进程没重启, 跑 bash ~/unity_tool.sh restart%s" % (C_DIM, C_END))
    else:
        print("  服务端 : %s未运行(127.0.0.1:%d 无响应)%s" % (C_DIM, PORT, C_END))
        print("  %s直读文件测试, 不受影响%s" % (C_DIM, C_END))

    # ---------- 依赖 ----------
    print()
    print("  依赖与路径")
    line()
    for cmd, use in (("ffmpeg", "序列帧转视频"), ("vgmstream-cli", "FSB5 转 WAV"), ("clang++", "编译原生库")):
        hit = shutil.which(cmd)
        if not hit and cmd == "vgmstream-cli":
            hit = shutil.which("vgmstream")
        if hit:
            print("    %s %s %s" % (C_OK + "✓" + C_END, pad(cmd, 13), C_DIM + use + C_END))
        else:
            print("    %s %s %s" % (C_WARN + "·" + C_END, pad(cmd, 13),
                                       C_DIM + use + " → 缺" + C_END))
    try:
        import PIL
        print("    %s %s %s" % (C_OK + "✓" + C_END, pad("Pillow", 13),
                                   C_DIM + "图片编解码 " + getattr(PIL, "__version__", "") + C_END))
    except Exception:
        print("    %s %s %s" % (C_BAD + "✗" + C_END, pad("Pillow", 13), "没装, 出不了 PNG"))
    root = getattr(M, "ROOT_OUT", "")
    if root and os.path.isdir(root) and os.access(root, os.W_OK):
        print("    %s %s %s" % (C_OK + "✓" + C_END, pad("输出根", 13), C_DIM + short(root) + " 可写" + C_END))
    else:
        print("    %s %s %s" % (C_BAD + "✗" + C_END, pad("输出根", 13),
                                   "%s 不可写" % short(root)))
        print("      %s先执行 termux-setup-storage%s" % (C_DIM, C_END))
    print()

    rnd = random.Random(SEED)
    rows = []          # (名称, 尺寸, 状态元组)
    speeds = []
    bad = 0
    skip = 0

    # ---------- ETC 系列(随机块, 无"非法块"概念) ----------
    for label, kind, bpb in (("ETC1", "etc1", 8), ("ETC2", "etc2", 8), ("ETC2A8", "etc2a8", 16)):
        w = h = 64
        data = bytes(rnd.getrandbits(8) for _ in range((w // 4) * (h // 4) * bpb))
        st = pair(lambda: M.decode_rgba(data, w, h, kind),
                  lambda: M.native_etc(data, w, h, kind))
        rows.append((label, "64×64", st))

    # ---------- PVRTC ----------
    for label, two in (("PVRTC 2bpp", True), ("PVRTC 4bpp", False)):
        w = h = 64
        n = w * h // (4 if two else 2)
        data = bytes(rnd.getrandbits(8) for _ in range(n))
        st = pair(lambda: M.decode_pvrtc(data, w, h, two),
                  lambda: M.native_pvrtc(data, w, h, two))
        rows.append((label, "64×64", st))

    # ---------- ASTC(真实编码数据) ----------
    sizes = ("4x4", "6x6", "8x8") if not full else ("4x4", "5x5", "6x6", "8x8", "10x10", "12x12")
    for key in sizes:
        bw, bh = (int(x) for x in key.split("x"))
        data = codecs.decode(ASTC_DATA[key].encode(), "base64")
        w = h = ASTC_W
        st = pair(lambda: py_astc(M, data, w, h, bw, bh),
                  lambda: M.native_astc(data, w, h, bw, bh))
        rows.append(("ASTC " + key, "%d×%d" % (w, h), st))

    # ---------- BC / ATC: 只有原生实现 ----------
    for label, kind, bpb in (("BC1", "bc1", 8), ("BC3", "bc3", 16), ("BC4", "bc4", 8),
                             ("BC5", "bc5", 16), ("BC6H", "bc6", 16), ("BC7", "bc7", 16),
                             ("ATC RGB4", "atc_rgb4", 8), ("ATC RGBA8", "atc_rgba8", 16)):
        w = h = 64
        data = bytes(rnd.getrandbits(8) for _ in range((w // 4) * (h // 4) * bpb))
        t0 = time.perf_counter()
        try:
            out = M.native_bc(data, w, h, kind)
            dt = time.perf_counter() - t0
            if out is not None and len(out) == w * h * 4:
                rows.append((label, "64×64", ("only", "输出 %d 字节" % len(out), 0.0, dt)))
            else:
                rows.append((label, "64×64", ("nonative", "没有返回数据", 0.0, dt)))
        except Exception as e:
            rows.append((label, "64×64", ("naterr", str(e), 0.0, 0.0)))

    # ---------- 打印表格(窄屏优先) ----------
    verbose = ("-v" in sys.argv) or ("--verbose" in sys.argv)

    def title(label, size):
        a, _, b = size.partition("×")
        sz = ("%d²" % int(a)) if (b and a == b) else size
        return "%s %s" % (label, sz)

    if verbose:
        print("  %s %s %s %s %s" % (pad("格式", 16), pad("结果", 10), pad("纯Py", 7), pad("原生C", 7), "加速"))
    else:
        print("  %s %s %s" % (pad("格式", 17), pad("结果", 11), "加速"))
    line()
    for label, size, st in rows:
        nm = title(label, size)
        k = st[0]
        if k == "ok":
            pyd, natd = st[2], st[3]
            sp = "-"
            if natd > 0 and pyd > 0:
                speeds.append(pyd / natd)
                sp = "%.0f×" % (pyd / natd)
            if verbose:
                print("  " + pad(nm, 16) + pad(C_OK + "一致" + C_END, 10)
                      + pad("%.2fs" % pyd, 7) + pad("%.3fs" % natd, 7) + sp)
            else:
                print("  " + pad(nm, 17) + pad(C_OK + "✓ 一致" + C_END, 11) + sp)
        elif k == "diff":
            bad += 1
            print("  " + pad(nm, 17) + C_BAD + "✗ 差 %d 像素" % st[1] + C_END)
        elif k == "only":
            print("  " + pad(nm, 17) + C_WARN + "· 仅原生" + C_END)
        elif k == "nonative":
            bad += 1
            print("  " + pad(nm, 17) + C_BAD + "✗ 原生无输出" + C_END)
        else:
            bad += 1
            print("  " + pad(nm, 17) + C_BAD + "✗ " + str(k) + C_END)

    if rows:
        print("  %s仅原生=无Py对照, 只验不崩; -v 看耗时%s" % (C_DIM, C_END))

    # ---------- 容器 / 元数据 ----------
    print()
    print("  容器 / 格式表")
    line()
    cbad = 0

    def chk(name, cond, detail=""):
        nonlocal cbad
        if cond:
            print("    %s %s" % (C_OK + "✓" + C_END, name))
        else:
            cbad += 1
            print("    %s %s" % (C_BAD + "✗" + C_END, name))
            if detail:
                print("        %s%s%s" % (C_DIM, str(detail)[:44], C_END))

    pkm = (b"PKM 20" + bytes([0, 0]) + bytes([0, 64]) + bytes([0, 64])
           + bytes([0, 64]) + bytes([0, 64]) + b"\x00" * 8 + b"\xaa" * (16 * 16 * 8))
    r = M._pkm_parse(pkm)
    chk("PKM → ETC1 64²", r is not None and r[0] == "etc1" and r[1] == 64, str(r[:4]) if r else "None")

    pv = bytearray(52)
    pv[0:4] = b"PVR\x03"
    pv[8:16] = (2).to_bytes(8, "little")
    pv[24:28] = (64).to_bytes(4, "little")
    pv[28:32] = (64).to_bytes(4, "little")
    r = M._pvr_parse(bytes(pv) + b"\xbb" * (64 * 64 // 2))
    chk("PVR3 → PVRTC4 64×64", r is not None and r[0] == "pvrtc" and r[4] == 4, str(r) if r else "None")

    kt = bytearray(128)
    kt[0:12] = M._KTX2_ID
    kt[12:16] = (157).to_bytes(4, "little")
    kt[20:24] = (64).to_bytes(4, "little")
    kt[24:28] = (64).to_bytes(4, "little")
    kt[40:44] = (1).to_bytes(4, "little")
    kt[44:48] = (0).to_bytes(4, "little")
    need = (64 // 4) * (64 // 4) * 16
    kt[72:80] = (128).to_bytes(8, "little")
    kt[80:88] = (need).to_bytes(8, "little")
    r = M._ktx2_parse(bytes(kt) + b"\xcc" * need)
    chk("KTX2 → ASTC 4×4", r is not None and r[0] == "astc" and r[4] == need, str(r[:6]) if r else "None")

    kt2 = bytearray(kt)
    kt2[12:16] = (0).to_bytes(4, "little")
    r = M._ktx2_parse(bytes(kt2) + b"\xdd" * need)
    chk("KTX2 vkFormat=0 → UASTC", r is not None and r[0] == "uastc", str(r[:3]) if r else "None")

    chk("fmt47 → etc2a8", M.UNITY_ETC_FMT.get(47) == "etc2a8")
    chk("fmt48 → ASTC 4×4", M.UNITY_ASTC_BLK.get(48) == (4, 4))
    chk("fmt33 → pvrtc4a", M.UNITY_PVRTC_FMT.get(33) == "pvrtc4a")
    chk("fmt25 → bc7", M.UNITY_BC_FMT.get(25) == "bc7")
    chk("fmt28 → crunch(bc1)", M.UNITY_CRUNCH_FMT.get(28) == "bc1")

    for magic in (b"Basi", b"\xabKTX", b"PKM ", b"PVR\x03"):
        g = M._etc_guess(magic + b"\x00" * 64, 64, 64)
        chk("拦截 %r" % magic, g[0] is None, "→ %s" % (g[0],))

    # ---------- 结论 ----------
    print()
    line("═")
    if bad == 0 and cbad == 0:
        print("  %s结论: 全部通过%s" % (C_OK, C_END))
        print("  原生与纯 Python 逐像素一致")
        print("  容器解析与格式表核对无误")
        if speeds:
            print("  原生平均加速 %s%.0f×%s" % (C_OK, sum(speeds) / len(speeds), C_END))
        print()
        print("  %s未覆盖: Crunch(.crn 无样本)%s" % (C_DIM, C_END))
        print("  %s        Basis ETC1S(不支持)%s" % (C_DIM, C_END))
        print("  %s依赖缺失只影响对应功能%s" % (C_DIM, C_END))
    else:
        print("  %s结论: 不一致 %d 项 / 解析失败 %d 项%s" % (C_BAD, bad, cbad, C_END))
        print("  把这一屏发我, 我按行定位。")
    print()


if __name__ == "__main__":
    main()
