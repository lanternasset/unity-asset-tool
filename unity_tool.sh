#!/data/data/com.termux/files/usr/bin/bash
# ============================================================
#  素材导出后端 管理脚本  (配套 v0.9.18-test)
#  用法:  bash unity_tool.sh <命令>
#    start          启动后端(后台常驻)
#    stop           停止
#    restart        重启(改了代码后用这个)
#    status         看版本 / 原生库状态 / 正在跑的任务
#    log            跟踪日志(Ctrl+C 退出)
#    update         下载/更新后端到最新版(自动备份旧版)
#    native         编译原生解码库(需 clang, 手机约 40~90 秒)
#    check          体检: python / clang / vgmstream / 存储权限
#    diag           端口和进程排障
# ============================================================
set -u

APP="$HOME/unity_img_tool.py"
PORT=8080
PIDF="$HOME/.unity_tool.pid"
LOG="$HOME/unity_tool.log"
BASE="http://127.0.0.1:$PORT"

# ---- 版本与下载地址(换版本只改这两行) ----
VER="0.9.24"
URL_PY="https://aka.doubaocdn.com/s/Nm0jgb8bzc"
URL_APK="https://aka.doubaocdn.com/s/ScnRcsQ5xL"

g(){ printf '\033[32m%s\033[0m\n' "$*"; }
y(){ printf '\033[33m%s\033[0m\n' "$*"; }
r(){ printf '\033[31m%s\033[0m\n' "$*"; }

PYBIN=""
for c in python python3; do
  command -v "$c" >/dev/null 2>&1 && { PYBIN="$c"; break; }
done

api(){          # GET
  curl -s --max-time 6 "$BASE$1" 2>/dev/null
}
api_post(){     # POST, 第二个参数是超时秒数
  curl -s --max-time "${2:-60}" -X POST "$BASE$1" 2>/dev/null
}

alive(){        # 端口上有没有活着的后端(不依赖 pid 文件，且校验返回体)
  local b; b=$(api /api/status 2>/dev/null)
  case "$b" in *'"ver"'*) return 0 ;; esac
  return 1
}

pid_of(){       # 找到真正的后端进程号(pid 文件优先)
  if [ -f "$PIDF" ]; then
    local p; p=$(cat "$PIDF" 2>/dev/null)
    [ -n "${p:-}" ] && kill -0 "$p" 2>/dev/null && { echo "$p"; return 0; }
  fi
  pgrep -f "python.*unity_img_tool\.py" 2>/dev/null | head -1
}

do_start(){
  if alive; then
    y "后端已在运行 (PID $(pid_of)) → $BASE"; return 0
  fi
  [ -f "$APP" ] || { r "找不到 $APP"; y "先执行: bash $0 update"; return 1; }
  [ -n "$PYBIN" ] || { r "没有 python，执行: pkg install python"; return 1; }
  # 清掉可能残留的半死进程
  local old; old=$(pid_of); [ -n "${old:-}" ] && kill "$old" 2>/dev/null
  command -v termux-wake-lock >/dev/null 2>&1 && termux-wake-lock 2>/dev/null
  nohup "$PYBIN" "$APP" >>"$LOG" 2>&1 &
  echo $! > "$PIDF"
  for i in 1 2 3 4 5 6 7 8 9 10; do
    sleep 0.6
    alive && break
  done
  if alive; then
    g "已启动 PID $(pid_of) → $BASE"
    echo "$(date '+%H:%M:%S') 启动 · v$VER" >> "$LOG"
    do_status
  else
    r "启动失败。最近日志:"
    tail -25 "$LOG" 2>/dev/null
    return 1
  fi
}

do_stop(){
  local p; p=$(pid_of)
  if [ -z "${p:-}" ]; then
    y "没在跑"; rm -f "$PIDF"; return 0
  fi
  kill "$p" 2>/dev/null
  for i in 1 2 3 4 5; do
    sleep 0.5; kill -0 "$p" 2>/dev/null || break
  done
  kill -0 "$p" 2>/dev/null && { r "还在，强杀"; kill -9 "$p" 2>/dev/null; }
  rm -f "$PIDF"
  command -v termux-wake-unlock >/dev/null 2>&1 && termux-wake-unlock 2>/dev/null
  g "已停止"
}

do_status(){
  if ! alive; then
    r "后端离线（$BASE 无响应）"
    [ -n "${PYBIN:-}" ] && y "启动: bash $0 start"
    return 1
  fi
  api /api/status | "$PYBIN" -c '
import sys, json
try: d = json.load(sys.stdin)
except Exception: print("解析失败"); sys.exit(0)
n = d.get("native") or {}
print("版本      :", d.get("ver"))
print("原生库    :", ("已启用 (%s)" % (n.get("cc") or "?")) if n.get("on") else ("未启用 · " + (n.get("err") or "未编译")))
print("能力      :", ",".join(d.get("caps") or []))
print("阶段      :", d.get("phase") or "-", "  进度", "%s/%s" % (d.get("processed", 0), d.get("total", 0)))
o, f, s = d.get("ok", 0), d.get("fail", 0), d.get("skip", 0)
if o or f or s: print("结果      : 成功 %d / 失败 %d / 空引用 %d / 已归档 %d" % (o, f, s, d.get("unsup", 0)))
if d.get("task"): print("任务      :", d.get("task"), "→", d.get("out_dir") or "")
'
}

do_log(){
  [ -f "$LOG" ] || { y "还没有日志"; return 1; }
  y "日志: $LOG   (Ctrl+C 退出)"; tail -n 40 -f "$LOG"
}

do_update(){
  command -v curl >/dev/null || { r "没有 curl，pkg install curl"; return 1; }
  y "下载后端 v$VER …"
  local tmp="$APP.new"
  if curl -fL --progress-bar -o "$tmp" "$URL_PY"; then
    if [ -s "$tmp" ] && grep -q '^VERSION = ' "$tmp" && grep -q '^def main' "$tmp"; then
      if [ -f "$APP" ]; then
        cp "$APP" "$APP.bak"
        y "旧版备份: $APP.bak"
      fi
      mv "$tmp" "$APP"
      "$PYBIN" -m py_compile "$APP" 2>/dev/null || y "语法检查有异常，但文件已替换"
      g "已更新 $APP ($(wc -c < "$APP") 字节)"
      alive && { y "重启后端生效…"; do_stop; do_start; }
    else
      r "下载内容不像后端脚本，放弃"; rm -f "$tmp"
    fi
  else
    r "下载失败，检查网络/VPN"; rm -f "$tmp"; return 1
  fi
}

do_native(){
  alive || { r "后端没起，先 bash $0 start"; return 1; }
  command -v clang++ >/dev/null 2>&1 || command -v g++ >/dev/null 2>&1 || {
    r "没有 C++ 编译器"; y "执行: pkg install clang"; return 1; }
  y "开始编译 libtexdec.so（25 个源文件，手机约 40~90 秒，别退出）…"
  local out
  out=$(api_post /api/native/build 900) || { r "请求失败"; return 1; }
  echo "$out" | "$PYBIN" -c '
import sys, json
try: d = json.load(sys.stdin)
except Exception: print("返回解析失败"); sys.exit(1)
print("结果:", "成功" if d.get("ok") else ("失败 · " + str(d.get("err"))))
if d.get("log"): print(d["log"][-1500:])
'
  do_status
}

do_check(){
  echo "—— 依赖 ——"
  [ -n "$PYBIN" ] && g "python  : $($PYBIN -V 2>&1)" || r "python  : 缺 (pkg install python)"
  command -v clang++ >/dev/null 2>&1 && g "clang++ : $(command -v clang++)" || y "clang++ : 缺 (pkg install clang) · 没有就只能走纯 Python"
  command -v g++     >/dev/null 2>&1 && g "g++     : $(command -v g++)"     || true
  command -v vgmstream-cli >/dev/null 2>&1 && g "vgmstream: $(command -v vgmstream-cli)" || y "vgmstream: 缺 (pkg install vgmstream) · FSB 音频只能存原始 .fsb"
  command -v ffmpeg  >/dev/null 2>&1 && g "ffmpeg  : $(command -v ffmpeg)" || y "ffmpeg  : 缺 (pkg install ffmpeg) · 序列帧转视频不可用"
  command -v curl    >/dev/null 2>&1 && g "curl    : $(command -v curl)" || y "curl    : 缺 (pkg install curl)"
  echo "—— 文件 ——"
  if [ -f "$APP" ]; then g "后端    : $APP ($(wc -c < "$APP") 字节)"; else r "后端    : 缺 $APP"; fi
  [ -f "$HOME/.unity_native/libtexdec.so" ] && g "原生库  : $(ls -l "$HOME/.unity_native/libtexdec.so" | awk '{print $5}') 字节" || y "原生库  : 还没编译"
  echo "—— 存储 ——"
  if [ -w /storage/emulated/0 ]; then g "/storage/emulated/0 可写"; else r "/storage/emulated/0 不可写 · 执行 termux-setup-storage"; fi
  df -h "$HOME" 2>/dev/null | tail -1
  echo "—— 服务 ——"
  alive && g "后端在线 $BASE" || y "后端离线"
}

do_diag(){
  echo "pid 文件: $PIDF → $(cat "$PIDF" 2>/dev/null || echo '(无)')"
  echo "进程    : $(pid_of || echo '(无)')"
  echo "匹配进程:"; pgrep -af "unity_img_tool" 2>/dev/null | grep -v "pgrep" || echo "  (无)"
  echo "$PORT 占用:"; (command -v ss >/dev/null && ss -ltnp 2>/dev/null | grep -w "$PORT") || echo "  (ss 不可用)"
  echo "状态接口: $(api /api/status | head -c 120)"
  echo "最近日志:"; tail -n 12 "$LOG" 2>/dev/null || echo "  (无日志)"
  return 0
}

do_boot(){
  local d="$HOME/.termux/boot"
  mkdir -p "$d" || { r "建不了 $d"; return 1; }
  cat > "$d/unity-backend.sh" <<'EOS'
#!/data/data/com.termux/files/usr/bin/sh
termux-wake-lock 2>/dev/null
bash "$HOME/unity_tool.sh" start >/dev/null 2>&1
EOS
  chmod +x "$d/unity-backend.sh"
  g "已写入 $d/unity-backend.sh"
  y "还要装 Termux:Boot(F-Droid)并打开一次授权；之后开机自动起后端，不用再点按钮"
  y "不想自启就删掉这个文件"
}

case "${1:-help}" in
  start)   do_start ;;
  stop)    do_stop ;;
  restart) do_stop; sleep 1; do_start ;;
  status)  do_status ;;
  log)     do_log ;;
  update)  do_update ;;
  native)  do_native ;;
  check)   do_check ;;
  diag)    do_diag ;;
  boot)    do_boot ;;
  apk)     echo "$URL_APK" ;;
  *)
    cat <<EOF
素材导出后端 管理脚本 · v$VER

  bash $0 start        启动后端(后台常驻)
  bash $0 stop         停止
  bash $0 restart      重启
  bash $0 status       版本/原生库/进度
  bash $0 log          实时日志(Ctrl+C 退出)
  bash $0 update       更新后端到 v$VER(自动备份)
  bash $0 native       编译原生解码库(需 pkg install clang)
  bash $0 check        体检依赖与权限
  bash $0 diag         端口/进程排障
  bash $0 boot        装 Termux:Boot 开机自启后端
  bash $0 apk          打印最新 APK 下载地址

后端: $APP
日志: $LOG
EOF
    ;;
esac
