package com.unityimg.tool;

import android.app.Activity;
import android.content.ClipData;
import android.content.ClipboardManager;
import android.content.Context;
import android.content.ContentValues;
import android.content.ActivityNotFoundException;
import android.content.Intent;
import android.database.Cursor;
import android.provider.MediaStore;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Environment;
import android.os.VibrationEffect;
import android.os.Vibrator;
import android.os.VibratorManager;
import android.provider.DocumentsContract;
import android.view.KeyEvent;
import android.webkit.JavascriptInterface;
import android.webkit.MimeTypeMap;
import android.webkit.WebChromeClient;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Toast;

import java.io.File;
import java.io.FileInputStream;
import java.io.InputStream;
import java.io.OutputStream;
import java.util.ArrayList;

/**
 * 素材导出 / 替换 / RPG 解密 / 转视频 —— 界面壳
 *
 * 界面内置在 assets/www/index.html, 启动即渲染, 不等待后端。
 * 解析内核运行在手机 Termux 的 Python 后端 (127.0.0.1:8080);
 * 后端是否在线由前端轮询 /api/status 判断, 离线时界面照常显示并给出提示。
 *
 * 文件选择: AppBridge.pickImages() 多选图片 / pickAudio() 单选音频,
 * 经系统文件管理器 (ACTION_OPEN_DOCUMENT) 选取, 解析为公共存储绝对路径后
 * 回传网页; 后端 Python 直接读该绝对路径, 不在壳内拷贝落盘。
 */
public class MainActivity extends Activity {

    private static final String INDEX_URL = "file:///android_asset/www/index.html";

    private static final String TERMUX_PKG = "com.termux";
    private static final String PY3 = "/data/data/com.termux/files/usr/bin/python3";
    private static final String SCRIPT = "/data/data/com.termux/files/home/unity_img_tool.py";
    private static final String BASH = "/data/data/com.termux/files/usr/bin/bash";
    private static final String TERMUX_HOME = "/data/data/com.termux/files/home";
    private static final String RUN_CMD_SERVICE = "com.termux.app.RunCommandService";
    // 后台起后端并写日志; 不 pkill, 避免误杀发起命令的自身
    private static final String BG_CMD =
        "cd $HOME; command -v termux-wake-lock >/dev/null 2>&1 && termux-wake-lock; "
        + "nohup " + PY3 + " -u ./unity_img_tool.py >> ./unity_backend.log 2>&1 &";

    private static final int REQ_IMG = 1001;
    private static final int REQ_AUDIO = 1002;
    private static final int REQ_APK = 1003;
    private static final int REQ_TERMUX_PERM = 2001;
    private static final String TERMUX_PERM = "com.termux.permission.RUN_COMMAND";

    private WebView web;
    private long lastBack = 0L;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        web = new WebView(this);
        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setDatabaseEnabled(true);
        s.setAllowFileAccess(true);
        s.setAllowContentAccess(true);
        s.setMediaPlaybackRequiresUserGesture(false);
        s.setCacheMode(WebSettings.LOAD_NO_CACHE);
        s.setMixedContentMode(WebSettings.MIXED_CONTENT_ALWAYS_ALLOW);
        s.setLoadWithOverviewMode(true);
        s.setUseWideViewPort(true);
        s.setSupportZoom(false);
        s.setBuiltInZoomControls(false);
        s.setDisplayZoomControls(false);
        web.setBackgroundColor(0xFF121417);
        web.setWebChromeClient(new WebChromeClient());
        web.setWebViewClient(new WebViewClient());
        web.addJavascriptInterface(new AppBridge(), "AppBridge");
        setContentView(web);

        web.loadUrl(INDEX_URL);
        ensureTermuxPerm();
        tryStartBackend();
    }

    /** 通过 Termux RUN_COMMAND 后台拉起后端; 返回 ok / no-termux / no-run-command / <异常>。 */
    private String tryStartBackend() {
        if (!termuxInstalled()) { toast("没装 Termux"); return "no-termux"; }
        Intent i = new Intent();
        i.setClassName(TERMUX_PKG, RUN_CMD_SERVICE);
        i.setAction("com.termux.RUN_COMMAND");
        i.putExtra("com.termux.RUN_COMMAND_PATH", BASH);
        i.putExtra("com.termux.RUN_COMMAND_ARGUMENTS", new String[]{"-c", BG_CMD});
        i.putExtra("com.termux.RUN_COMMAND_WORKDIR", TERMUX_HOME);
        i.putExtra("com.termux.RUN_COMMAND_BACKGROUND", true);
        try {
            startService(i);                       // 正确入口: RUN_COMMAND 是 Service
            toast("已通知 Termux 启动后端");
            return "ok";
        } catch (SecurityException se) {
            ensureTermuxPerm();
            toast("缺 Termux 命令权限，请在弹出的系统对话框里允许");
            return "need-perm";
        } catch (Exception e1) {
            try {
                Intent i2 = new Intent(i);
                i2.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
                startActivity(i2);                 // 老版本兜底
                toast("已通知 Termux（兼容模式）");
                return "ok-compat";
            } catch (Exception e2) {
                toast("Termux 拒绝启动请求: " + e1.getClass().getSimpleName());
                return "err:" + e1.getClass().getSimpleName();
            }
        }
    }

    /** Termux 的外部命令权限是自定义危险权限, 不主动请求就拿不到。 */    private void ensureTermuxPerm() {
        if (Build.VERSION.SDK_INT < 23) return;
        try {
            if (checkSelfPermission(TERMUX_PERM) != android.content.pm.PackageManager.PERMISSION_GRANTED) {
                requestPermissions(new String[]{TERMUX_PERM}, REQ_TERMUX_PERM);
            }
        } catch (Exception ignored) {}
    }

    @Override
    public void onRequestPermissionsResult(int code, String[] perms, int[] res) {
        super.onRequestPermissionsResult(code, perms, res);
        if (code == REQ_TERMUX_PERM && res.length > 0
                && res[0] == android.content.pm.PackageManager.PERMISSION_GRANTED) {
            toast("已获得 Termux 命令权限，点「启动后端」试试");
        }
    }

    private boolean termuxInstalled() {
        try {
            getPackageManager().getPackageInfo(TERMUX_PKG, 0);
            return true;
        } catch (Exception e) {
            return false;
        }
    }

    private void openTermux() {
        try {
            Intent i = new Intent(Intent.ACTION_MAIN);
            i.setPackage(TERMUX_PKG);
            i.addCategory(Intent.CATEGORY_LAUNCHER);
            i.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
            startActivity(i);
        } catch (Exception e) {
            Toast.makeText(this, "未找到 Termux, 请先安装 Termux", Toast.LENGTH_LONG).show();
        }
    }

    /** 把本 App 的 task 提回前台(Termux 是 singleTask, 本页也是 singleTask)。 */
    private void backToSelf() {
        try {
            Intent self = new Intent(this, MainActivity.class);
            self.addFlags(Intent.FLAG_ACTIVITY_REORDER_TO_FRONT
                    | Intent.FLAG_ACTIVITY_NEW_TASK
                    | Intent.FLAG_ACTIVITY_SINGLE_TOP);
            startActivity(self);
        } catch (Exception ignored) {}
    }

    private void startPick(boolean multi) {
        Intent i = new Intent(Intent.ACTION_OPEN_DOCUMENT);
        i.addCategory(Intent.CATEGORY_OPENABLE);
        i.setType(multi ? "image/*" : "audio/*");
        if (multi) i.putExtra(Intent.EXTRA_ALLOW_MULTIPLE, true);
        try {
            startActivityForResult(i, multi ? REQ_IMG : REQ_AUDIO);
        } catch (Exception e) {
            Toast.makeText(this, "无可用文件管理器", Toast.LENGTH_LONG).show();
        }
    }

    /** 选 APK: 用通配 mime 放开类型, 各家文件管理器对 apk 的判定不一致。 */
    private void startPickApk() {
        Intent i = new Intent(Intent.ACTION_OPEN_DOCUMENT);
        i.addCategory(Intent.CATEGORY_OPENABLE);
        i.setType("*/*");
        i.putExtra(Intent.EXTRA_MIME_TYPES, new String[]{
                "application/vnd.android.package-archive",
                "application/zip", "application/octet-stream", "*/*"});
        try {
            startActivityForResult(i, REQ_APK);
        } catch (Exception e) {
            Toast.makeText(this, "无可用文件管理器", Toast.LENGTH_LONG).show();
        }
    }

    @Override
    protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        super.onActivityResult(requestCode, resultCode, data);
        if (resultCode != RESULT_OK || data == null) return;

        if (requestCode == REQ_IMG) {
            ArrayList<String> paths = new ArrayList<>();
            ClipData cd = data.getClipData();
            if (cd != null) {
                for (int i = 0; i < cd.getItemCount(); i++) {
                    String p = resolvePath(cd.getItemAt(i).getUri());
                    if (p != null) paths.add(p);
                }
            } else if (data.getData() != null) {
                String p = resolvePath(data.getData());
                if (p != null) paths.add(p);
            }
            callback("onPickedImages", pathsToJson(paths));
        } else if (requestCode == REQ_AUDIO) {
            if (data.getData() != null) {
                String p = resolvePath(data.getData());
                callback("onPickedAudio", p == null ? "null" : jsonStr(p));
            }
        } else if (requestCode == REQ_APK) {
            if (data.getData() != null) {
                String p = resolvePath(data.getData());
                if (p == null) {
                    toast("取不到该 APK 的真实路径，请手动填写或改用「扫描手机里的 APK」");
                } else {
                    callback("onPickedApk", jsonStr(p));
                }
            }
        }
    }

    /** 把选择器返回的 content/file URI 解析为后端可读的公共存储绝对路径。 */
    private String resolvePath(Uri uri) {
        if (uri == null) return null;
        try {
            if ("file".equals(uri.getScheme())) return uri.getPath();
            if ("content".equals(uri.getScheme())) {
                if (DocumentsContract.isDocumentUri(this, uri)) {
                    String docId = DocumentsContract.getDocumentId(uri);
                    if (docId != null && docId.startsWith("primary:")) {
                        return Environment.getExternalStorageDirectory().getAbsolutePath()
                                + "/" + docId.substring("primary:".length());
                    }
                }
                Cursor c = getContentResolver().query(uri, new String[]{"_data"}, null, null, null);
                if (c != null) {
                    try {
                        if (c.moveToFirst()) {
                            int idx = c.getColumnIndex("_data");
                            if (idx >= 0) {
                                String p = c.getString(idx);
                                if (p != null && new File(p).exists()) return p;
                            }
                        }
                    } finally { c.close(); }
                }
            }
        } catch (Exception ignored) {
        }
        return null;
    }

    private void toast(final String msg) {
        runOnUiThread(new Runnable() {
            @Override public void run() {
                Toast.makeText(MainActivity.this, msg, Toast.LENGTH_LONG).show();
            }
        });
    }

    /** 汉字转无声调拼音与首字母; Android 10+ 用 ICU 音译, 低版本留空。 */
    private static final String ACC = "\u0101\u00e1\u01ce\u00e0\u0113\u00e9\u011b\u00e8\u012b\u00ed\u01d0\u00ec\u014d\u00f3\u01d2\u00f2\u016b\u00fa\u01d4\u00f9\u01d6\u01d8\u01da\u01dc\u00fc\u0144\u0148\u01f9";
    private static final String BAS = "aaaaeeeeiiiioooouuuuuuuuunnn";

    private void toPy(String label, String[] out) {
        out[0] = "";
        out[1] = "";
        if (Build.VERSION.SDK_INT < 29) return;
        try {
            android.icu.text.Transliterator t =
                    android.icu.text.Transliterator.getInstance("Han-Latin");
            String r = t.transliterate(label).toLowerCase();
            StringBuilder norm = new StringBuilder();
            for (int i = 0; i < r.length(); i++) {
                char c = r.charAt(i);
                int k = ACC.indexOf(c);
                norm.append(k >= 0 ? BAS.charAt(k) : c);
            }
            StringBuilder py = new StringBuilder(), ini = new StringBuilder(), cur = new StringBuilder();
            for (int i = 0; i < norm.length(); i++) {
                char c = norm.charAt(i);
                if (c >= 'a' && c <= 'z') {
                    cur.append(c);
                } else if (cur.length() > 0) {
                    py.append(cur); ini.append(cur.charAt(0)); cur.setLength(0);
                }
            }
            if (cur.length() > 0) { py.append(cur); ini.append(cur.charAt(0)); }
            out[0] = py.toString();
            out[1] = ini.toString();
        } catch (Throwable ignored) {}
    }

    /** 已安装第三方应用: 应用名/包名/APK 路径/分包/拼音/首字母。 */
    private void listApps() {
        new Thread(new Runnable() {
            @Override public void run() {
                StringBuilder sb = new StringBuilder("[");
                try {
                    final android.content.pm.PackageManager pm = getPackageManager();
                    java.util.List<android.content.pm.ApplicationInfo> keep = new ArrayList<>();
                    for (android.content.pm.ApplicationInfo ai : pm.getInstalledApplications(0)) {
                        if ((ai.flags & android.content.pm.ApplicationInfo.FLAG_SYSTEM) != 0) continue;
                        if (ai.sourceDir == null || !ai.sourceDir.startsWith("/data/app")) continue;
                        keep.add(ai);
                    }
                    java.util.Collections.sort(keep, new java.util.Comparator<android.content.pm.ApplicationInfo>() {
                        @Override public int compare(android.content.pm.ApplicationInfo a,
                                                     android.content.pm.ApplicationInfo b) {
                            return a.loadLabel(pm).toString().compareToIgnoreCase(b.loadLabel(pm).toString());
                        }
                    });
                    boolean first = true;
                    for (android.content.pm.ApplicationInfo ai : keep) {
                        String label = ai.loadLabel(pm).toString();
                        String[] pyi = new String[2];
                        toPy(label, pyi);
                        long size = 0;
                        try { size = new File(ai.sourceDir).length(); } catch (Exception ignored) {}
                        StringBuilder splits = new StringBuilder("[");
                        int splitN = 0;
                        try {
                            String[] ss = ai.splitSourceDirs;
                            if (ss != null) {
                                for (String sp : ss) {
                                    if (sp == null) continue;
                                    if (splitN > 0) splits.append(",");
                                    splits.append(jsonStr(sp));
                                    splitN++;
                                    try { size += new File(sp).length(); } catch (Exception ignored) {}
                                }
                            }
                        } catch (Throwable ignored) {}
                        splits.append("]");
                        if (!first) sb.append(",");
                        first = false;
                        sb.append("{\"n\":").append(jsonStr(label))
                          .append(",\"p\":").append(jsonStr(ai.packageName))
                          .append(",\"a\":").append(jsonStr(ai.sourceDir))
                          .append(",\"sp\":").append(splits)
                          .append(",\"sz\":").append(size)
                          .append(",\"py\":").append(jsonStr(pyi[0]))
                          .append(",\"ini\":").append(jsonStr(pyi[1]))
                          .append("}");
                    }
                } catch (Throwable e) {
                    sb.setLength(0);
                    sb.append("[]");
                }
                sb.append("]");
                callback("onApps", sb.toString());
            }
        }).start();
    }

    private String mimeOf(String path) {
        String ext = MimeTypeMap.getFileExtensionFromUrl(path);
        String mime = MimeTypeMap.getSingleton().getMimeTypeFromExtension(ext.toLowerCase());
        return mime != null ? mime : "*/*";
    }

    /** 把公共存储里的文件经 ShareProvider 暴露给系统分享面板。 */
    private void shareFile(String path) {
        try {
            File f = new File(path);
            if (!f.exists()) { toast("文件不存在"); return; }
            Uri uri = new Uri.Builder()
                    .scheme("content")
                    .authority(ShareProvider.AUTHORITY)
                    .path("file")
                    .appendQueryParameter("path", f.getAbsolutePath())
                    .build();
            Intent i = new Intent(Intent.ACTION_SEND);
            i.setType(mimeOf(path));
            i.putExtra(Intent.EXTRA_STREAM, uri);
            i.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION);
            startActivity(Intent.createChooser(i, "分享素材"));
        } catch (Exception e) {
            toast("分享失败: " + e.getMessage());
        }
    }

    /** 把文件写入系统公共相册 / 音乐 / 视频目录（MediaStore）。 */
    private void saveToGallery(String path) {
        try {
            File src = new File(path);
            if (!src.exists()) { toast("文件不存在"); return; }
            String mime = mimeOf(path);
            Uri base;
            String dir;
            if (mime.startsWith("image/")) {
                base = MediaStore.Images.Media.EXTERNAL_CONTENT_URI;
                dir = Environment.DIRECTORY_PICTURES;
            } else if (mime.startsWith("video/")) {
                base = MediaStore.Video.Media.EXTERNAL_CONTENT_URI;
                dir = Environment.DIRECTORY_MOVIES;
            } else {
                base = MediaStore.Audio.Media.EXTERNAL_CONTENT_URI;
                dir = Environment.DIRECTORY_MUSIC;
            }
            ContentValues v = new ContentValues();
            v.put(MediaStore.MediaColumns.DISPLAY_NAME, src.getName());
            v.put(MediaStore.MediaColumns.MIME_TYPE, mime);
            if (Build.VERSION.SDK_INT >= 29) {
                v.put(MediaStore.MediaColumns.RELATIVE_PATH, dir);
            }
            Uri out = getContentResolver().insert(base, v);
            if (out == null) { toast("保存失败: 无法创建条目"); return; }
            InputStream in = new FileInputStream(src);
            OutputStream o = getContentResolver().openOutputStream(out);
            byte[] buf = new byte[65536];
            int n;
            try {
                while ((n = in.read(buf)) > 0) o.write(buf, 0, n);
            } finally {
                in.close();
                o.close();
            }
            toast("已保存到相册");
        } catch (Exception e) {
            toast("保存失败: " + e.getMessage());
        }
    }

    private void callback(String fn, String argJs) {
        web.post(new Runnable() {
            @Override public void run() {
                web.evaluateJavascript(fn + "(" + argJs + ")", null);
            }
        });
    }

    private String pathsToJson(ArrayList<String> list) {
        StringBuilder sb = new StringBuilder("[");
        for (int i = 0; i < list.size(); i++) {
            if (i > 0) sb.append(",");
            sb.append(jsonStr(list.get(i)));
        }
        return sb.append("]").toString();
    }

    private String jsonStr(String s) {
        StringBuilder sb = new StringBuilder("\"");
        for (char ch : s.toCharArray()) {
            switch (ch) {
                case '"': sb.append("\\\""); break;
                case '\\': sb.append("\\\\"); break;
                case '\n': sb.append("\\n"); break;
                case '\r': sb.append("\\r"); break;
                case '\t': sb.append("\\t"); break;
                default:
                    if (ch < 0x20) sb.append(String.format("\\u%04x", (int) ch));
                    else sb.append(ch);
            }
        }
        return sb.append("\"").toString();
    }

    /** 暴露给前端 JS 的桥。 */
    private class AppBridge {
        /** 触觉反馈。kind: "light"(默认) / "medium" / "heavy" / "double" */
        @JavascriptInterface
        public void haptic(String kind) {
            try {
                Vibrator v = null;
                if (Build.VERSION.SDK_INT >= 31) {
                    VibratorManager vm = (VibratorManager) getSystemService(Context.VIBRATOR_MANAGER_SERVICE);
                    if (vm != null) v = vm.getDefaultVibrator();
                }
                if (v == null) v = (Vibrator) getSystemService(Context.VIBRATOR_SERVICE);
                if (v == null || !v.hasVibrator()) return;

                String k = kind == null ? "light" : kind;
                if (Build.VERSION.SDK_INT >= 30) {
                    if ("heavy".equals(k) || "double".equals(k)) {
                        v.vibrate(VibrationEffect.createPredefined(VibrationEffect.EFFECT_HEAVY_CLICK));
                    } else if ("medium".equals(k)) {
                        v.vibrate(VibrationEffect.createPredefined(VibrationEffect.EFFECT_CLICK));
                    } else {
                        v.vibrate(VibrationEffect.createPredefined(VibrationEffect.EFFECT_TICK));
                    }
                } else if (Build.VERSION.SDK_INT >= 26) {
                    int ms = "heavy".equals(k) ? 32 : ("medium".equals(k) ? 18 : 10);
                    v.vibrate(VibrationEffect.createOneShot(ms, VibrationEffect.DEFAULT_AMPLITUDE));
                } else {
                    v.vibrate("heavy".equals(k) ? 32 : ("medium".equals(k) ? 18 : 10));
                }
            } catch (Throwable ignored) {
            }
        }

        @JavascriptInterface
        public void copyText(final String txt) {
            runOnUiThread(new Runnable() {
                @Override public void run() {
                    try {
                        ClipboardManager cm = (ClipboardManager) getSystemService(Context.CLIPBOARD_SERVICE);
                        cm.setPrimaryClip(ClipData.newPlainText("cmd", txt));
                        Toast.makeText(MainActivity.this, "已复制，去 Termux 长按粘贴", Toast.LENGTH_SHORT).show();
                    } catch (Exception e) {
                        Toast.makeText(MainActivity.this, "复制失败，请手动输入", Toast.LENGTH_SHORT).show();
                    }
                }
            });
        }

        @JavascriptInterface
        public String startBackend() {
            final String[] ret = {"pending"};
            runOnUiThread(new Runnable() {
                @Override public void run() { ret[0] = tryStartBackend(); }
            });
            try { Thread.sleep(350); } catch (InterruptedException ignored) {}
            return ret[0];
        }

        @JavascriptInterface
        public String backendEnv() {
            return termuxInstalled() ? "termux" : "none";
        }

        /**
         * 一键唤醒: 把 Termux 拉到前台(让系统恢复它的进程) -> 等它就绪 -> 发启动命令 -> 切回本 App。
         * 立刻返回 "fired", 由前端轮询 /api/status 判断是否真的起来了。
         */
        @JavascriptInterface
        public String wakeAndStart() {
            if (!termuxInstalled()) return "no-termux";
            new Thread(new Runnable() {
                @Override public void run() {
                    try {
                        runOnUiThread(new Runnable() {
                            @Override public void run() { openTermux(); }
                        });
                        Thread.sleep(1600);          // 等 Termux 回到前台、RunCommandService 就绪
                        runOnUiThread(new Runnable() {
                            @Override public void run() {
                                try { tryStartBackend(); } catch (Throwable ignored) {}
                            }
                        });
                        Thread.sleep(900);           // 让命令真正被 Termux 收下
                        runOnUiThread(new Runnable() {
                            @Override public void run() { backToSelf(); }
                        });
                    } catch (InterruptedException ignored) {
                    }
                }
            }).start();
            return "fired";
        }

        @JavascriptInterface
        public void openTermux() {
            runOnUiThread(new Runnable() {
                @Override public void run() { openTermux(); }
            });
        }

        @JavascriptInterface
        public void pickImages() {
            runOnUiThread(new Runnable() {
                @Override public void run() { startPick(true); }
            });
        }

        @JavascriptInterface
        public void pickAudio() {
            runOnUiThread(new Runnable() {
                @Override public void run() { startPick(false); }
            });
        }

        @JavascriptInterface
        public void listApps() {
            runOnUiThread(new Runnable() {
                @Override public void run() { MainActivity.this.listApps(); }
            });
        }

        @JavascriptInterface
        public void pickApk() {
            runOnUiThread(new Runnable() {
                @Override public void run() { startPickApk(); }
            });
        }

        @JavascriptInterface
        public void shareFile(final String path) {
            runOnUiThread(new Runnable() {
                @Override public void run() { shareFile(path); }
            });
        }

        @JavascriptInterface
        public void saveToGallery(final String path) {
            runOnUiThread(new Runnable() {
                @Override public void run() { saveToGallery(path); }
            });
        }
    }

    @Override
    public boolean onKeyDown(int keyCode, KeyEvent event) {
        if (keyCode == KeyEvent.KEYCODE_BACK) {
            if (web != null && web.canGoBack()) {
                web.goBack();
                return true;
            }
            long now = System.currentTimeMillis();
            if (now - lastBack < 2000) { finish(); return true; }
            lastBack = now;
            Toast.makeText(this, "再按一次退出", Toast.LENGTH_SHORT).show();
            return true;
        }
        return super.onKeyDown(keyCode, event);
    }

    @Override
    protected void onPause() { super.onPause(); if (web != null) web.onPause(); }

    @Override
    protected void onResume() { super.onResume(); if (web != null) web.onResume(); }

    @Override
    protected void onDestroy() {
        if (web != null) {
            web.removeAllViews();
            web.destroy();
            web = null;
        }
        super.onDestroy();
    }
}
