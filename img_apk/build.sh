#!/usr/bin/env bash
# Unity素材导出 —— 壳 APK 构建脚本
# 不依赖 Gradle / NDK，只用 Android SDK 的 build-tools 手工链：
#   ECJ 编译 Java  ->  d8 转 dex  ->  aapt2 编译链接资源  ->  注入 assets  ->  zipalign + apksigner
#
# 用法：
#   ./build.sh                 直接构建（自动下载 ECJ）
#   cp build.env.example build.env && ./build.sh   自定义路径/签名
set -euo pipefail
cd "$(dirname "$0")"

# ---------- 配置：build.env > 环境变量 > 默认值 ----------
for f in build.env ../build.env; do [ -f "$f" ] && . "./$f"; done

SDK="${ANDROID_SDK_ROOT:-${ANDROID_HOME:-$HOME/android-sdk}}"
BT="${BT:-$SDK/build-tools/33.0.3}"
AJ="${AJ:-$SDK/platforms/android-33/android.jar}"
KS="${KS:-keystore/debug.keystore}"
KS_ALIAS="${KS_ALIAS:-androiddebugkey}"
KS_PASS="${KS_PASS:-android}"
KEY_PASS="${KEY_PASS:-android}"
APP_VER="${APP_VER:-0.9.30}"
OUT="${OUT:-Unity素材导出_v${APP_VER}-test.apk}"
ECJ_JAR="${ECJ_JAR:-}"
ECJ_URL="${ECJ_URL:-https://repo1.maven.org/maven2/org/eclipse/jdt/ecj/3.33.0/ecj-3.33.0.jar}"

# ---------- 环境检查 ----------
command -v java >/dev/null || { echo "缺少 java，请先安装 JDK 17+"; exit 1; }
[ -d "$SDK" ] || { echo "找不到 Android SDK：$SDK"; echo "设置 ANDROID_SDK_ROOT，或复制 build.env.example 为 build.env 后修改"; exit 1; }
[ -d "$BT" ] || { echo "找不到 build-tools：$BT"; exit 1; }
[ -f "$AJ" ] || { echo "找不到 android.jar：$AJ"; exit 1; }
[ -f "$KS" ] || { echo "找不到签名文件：$KS"; exit 1; }

mkdir -p build
if [ -z "$ECJ_JAR" ] || [ ! -f "$ECJ_JAR" ]; then
  ECJ_JAR="build/ecj.jar"
  if [ ! -f "$ECJ_JAR" ]; then
    echo "[0/7] 下载 Eclipse 编译器"
    curl -fL --retry 3 -o "$ECJ_JAR" "$ECJ_URL" || {
      echo "ECJ 下载失败。可手动下载后放到 build/ecj.jar，或设 ECJ_JAR=/路径/ecj.jar"
      exit 1
    }
  fi
fi

rm -rf build/classes build/dex && mkdir -p build/classes build/dex

echo "[1/7] 编译 Java (ECJ)"
java -jar "$ECJ_JAR" -1.8 -nowarn -cp "$AJ" -d build/classes \
  $(find src -name '*.java')

echo "[2/7] d8 生成 dex"
"$BT/d8" --min-api 24 --lib "$AJ" --output build/dex \
  $(find build/classes -name '*.class')

echo "[3/7] 编译资源"
"$BT/aapt2" compile --dir res -o build/res.zip

echo "[4/7] 链接 APK"
"$BT/aapt2" link -o build/base.apk -I "$AJ" \
  --manifest AndroidManifest.xml \
  --min-sdk-version 24 --target-sdk-version 33 \
  build/res.zip

echo "[5/7] 注入 classes.dex 与 assets"
python3 - <<'PY'
import zipfile, shutil, os
shutil.copy('build/base.apk', 'build/withdex.apk')
with zipfile.ZipFile('build/withdex.apk', 'a', zipfile.ZIP_DEFLATED) as z:
    z.write('build/dex/classes.dex', 'classes.dex')
    for root, _, files in os.walk('assets'):
        for f in files:
            full = os.path.join(root, f)
            z.write(full, os.path.relpath(full, '.'))
PY

echo "[6/7] 对齐"
"$BT/zipalign" -f -p 4 build/withdex.apk build/aligned.apk

echo "[7/7] 签名"
"$BT/apksigner" sign --ks "$KS" --ks-key-alias "$KS_ALIAS" \
  --ks-pass "pass:$KS_PASS" --key-pass "pass:$KEY_PASS" \
  --out "$OUT" build/aligned.apk

echo "=== 校验 ==="
"$BT/aapt2" dump badging "$OUT" | head -6
"$BT/apksigner" verify --print-certs "$OUT" | head -3
ls -la "$OUT"
