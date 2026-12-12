package com.unityimg.tool;

import android.content.ContentProvider;
import android.content.ContentValues;
import android.database.Cursor;
import android.net.Uri;
import android.os.ParcelFileDescriptor;
import android.webkit.MimeTypeMap;

import java.io.File;
import java.io.FileNotFoundException;

/**
 * 自写最小文件分享 Provider（不依赖 androidx/support FileProvider）。
 *
 * Uri 形式: content://com.unityimg.tool.fileprovider/file?path=<公共存储绝对路径>
 * 仅开放 /storage/emulated/0/ 下存在的只读文件；越界路径一律拒绝。
 */
public class ShareProvider extends ContentProvider {

    public static final String AUTHORITY = "com.unityimg.tool.fileprovider";
    private static final String SAFE_ROOT = "/storage/emulated/0/";

    @Override
    public boolean onCreate() {
        return true;
    }

    private File resolveFile(Uri uri) {
        String p = uri.getQueryParameter("path");
        if (p == null) return null;
        File f = new File(p);
        String abs;
        try {
            abs = f.getCanonicalPath();
        } catch (Exception e) {
            abs = f.getAbsolutePath();
        }
        if (!abs.startsWith(SAFE_ROOT)) return null;
        if (!f.isFile()) return null;
        return f;
    }

    @Override
    public ParcelFileDescriptor openFile(Uri uri, String mode) throws FileNotFoundException {
        File f = resolveFile(uri);
        if (f == null) throw new FileNotFoundException("invalid: " + uri);
        return ParcelFileDescriptor.open(f, ParcelFileDescriptor.MODE_READ_ONLY);
    }

    @Override
    public String getType(Uri uri) {
        File f = resolveFile(uri);
        if (f == null) return "*/*";
        String ext = MimeTypeMap.getFileExtensionFromUrl(f.getName());
        String mime = MimeTypeMap.getSingleton().getMimeTypeFromExtension(ext.toLowerCase());
        return mime != null ? mime : "*/*";
    }

    @Override
    public Cursor query(Uri uri, String[] cols, String where, String[] wv, String sort) {
        return null;
    }

    @Override
    public Uri insert(Uri uri, ContentValues v) {
        return null;
    }

    @Override
    public int delete(Uri uri, String where, String[] wv) {
        return 0;
    }

    @Override
    public int update(Uri uri, ContentValues v, String where, String[] wv) {
        return 0;
    }
}
