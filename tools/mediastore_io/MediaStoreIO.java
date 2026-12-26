import java.io.BufferedReader;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.lang.reflect.Method;
import java.security.MessageDigest;

/**
 * Minimal Android 10+ shell helper fixing AOSP Content.java's openFile(null, ...) bug
 * by passing callingPackage="com.android.shell" to IContentProvider.openFile(),
 * plus single-JVM batch operations to eliminate per-file ART startup overhead.
 *
 * Usage (via app_process):
 *   MediaStoreIO display <0|2>
 *   MediaStoreIO write <uid> <uri> <src_path>
 *   MediaStoreIO sha256 <uid> <uri>
 *   MediaStoreIO batch-sha256 <uid>
 *       stdin TSV: <name>\t<uri>
 *       stdout TSV: OK\t<name>\t<64-hex-sha256>  or  ERR\t<name>\t<reason>
 *   MediaStoreIO batch-write <uid>
 *       stdin TSV: <name>\t<collection_uri>\t<rel_path>\t<mime>\t<size>\t<mtime_sec>\t<mtime_ms>\t<tmp_path>\t<replace:0|1>
 *       stdout TSV: OK\t<name>\t<size>\t<item_uri>  or  ERR\t<name>\t<reason>
 *   MediaStoreIO batch-fix-dates <uid>
 *       stdin TSV: <name>\t<item_uri>\t<mtime_sec>\t<mtime_ms>
 *       stdout TSV: OK\t<name>  or  ERR\t<name>\t<reason>
 */
public final class MediaStoreIO {
    private static final String CALLING_PKG = "com.android.shell";

    private static void setDisplayPowerMode(int mode) throws Exception {
        Class<?> scCls = Class.forName("android.view.SurfaceControl");
        Class<?> iBinderCls = Class.forName("android.os.IBinder");
        Object token;
        try {
            token = scCls.getMethod("getInternalDisplayToken").invoke(null);
        } catch (NoSuchMethodException ignored) {
            token = scCls.getMethod("getBuiltInDisplay", int.class).invoke(null, 0);
        }
        if (token == null) {
            throw new IllegalStateException("Could not obtain internal display token");
        }
        scCls.getMethod("setDisplayPowerMode", iBinderCls, int.class).invoke(null, token, mode);
    }

    private static Object getActivityManager() throws Exception {
        Class<?> amCls = Class.forName("android.app.ActivityManager");
        Method getSvc = amCls.getMethod("getService");
        return getSvc.invoke(null);
    }

    private static Object acquireMediaProvider(Object am, int userId, Object token) throws Exception {
        Class<?> iBinderCls = Class.forName("android.os.IBinder");
        try {
            Method m = am.getClass().getMethod("getContentProviderExternal", String.class, int.class, iBinderCls, String.class);
            return m.invoke(am, "media", userId, token, "*cmd*");
        } catch (NoSuchMethodException ignored) {
            Method m = am.getClass().getMethod("getContentProviderExternal", String.class, int.class, iBinderCls);
            return m.invoke(am, "media", userId, token);
        }
    }

    private static void releaseMediaProvider(Object am, Object token) {
        try {
            Class<?> iBinderCls = Class.forName("android.os.IBinder");
            Method m = am.getClass().getMethod("removeContentProviderExternal", String.class, iBinderCls);
            m.invoke(am, "media", token);
        } catch (Throwable ignored) {
        }
    }

    private static Object parseUri(String uriStr) throws Exception {
        Class<?> uriCls = Class.forName("android.net.Uri");
        return uriCls.getMethod("parse", String.class).invoke(null, uriStr);
    }

    private static Object openFilePfd(Object provider, Object uri, String mode) throws Exception {
        for (Method m : provider.getClass().getMethods()) {
            if (!m.getName().equals("openFile")) {
                continue;
            }
            Class<?>[] pt = m.getParameterTypes();
            if (pt.length == 5 && pt[0] == String.class && pt[2] == String.class) {
                return m.invoke(provider, CALLING_PKG, uri, mode, null, null);
            }
            if (pt.length == 4 && pt[0] == String.class && pt[2] == String.class) {
                return m.invoke(provider, CALLING_PKG, uri, mode, null);
            }
        }
        throw new NoSuchMethodException("No compatible IContentProvider.openFile method found");
    }

    private static Object providerInsert(Object provider, Object uri, Object cv) throws Exception {
        for (Method m : provider.getClass().getMethods()) {
            if (!m.getName().equals("insert")) {
                continue;
            }
            Class<?>[] pt = m.getParameterTypes();
            if (pt.length == 3 && pt[0] == String.class) {
                return m.invoke(provider, CALLING_PKG, uri, cv);
            }
        }
        throw new NoSuchMethodException("No compatible IContentProvider.insert method found");
    }

    private static int providerUpdate(Object provider, Object uri, Object cv, String where, String[] args) throws Exception {
        for (Method m : provider.getClass().getMethods()) {
            if (!m.getName().equals("update")) {
                continue;
            }
            Class<?>[] pt = m.getParameterTypes();
            if (pt.length == 5 && pt[0] == String.class && pt[3] == String.class) {
                Object r = m.invoke(provider, CALLING_PKG, uri, cv, where, args);
                return r instanceof Number ? ((Number) r).intValue() : 0;
            }
        }
        throw new NoSuchMethodException("No compatible IContentProvider.update method found");
    }

    private static int providerDelete(Object provider, Object uri, String where, String[] args) throws Exception {
        for (Method m : provider.getClass().getMethods()) {
            if (!m.getName().equals("delete")) {
                continue;
            }
            Class<?>[] pt = m.getParameterTypes();
            if (pt.length == 4 && pt[0] == String.class && pt[2] == String.class) {
                Object r = m.invoke(provider, CALLING_PKG, uri, where, args);
                return r instanceof Number ? ((Number) r).intValue() : 0;
            }
        }
        throw new NoSuchMethodException("No compatible IContentProvider.delete method found");
    }

    private static Object providerQuery(Object provider, Object uri, String[] projection, String where) throws Exception {
        Class<?> bundleCls = Class.forName("android.os.Bundle");
        for (Method m : provider.getClass().getMethods()) {
            if (!m.getName().equals("query")) {
                continue;
            }
            Class<?>[] pt = m.getParameterTypes();
            if (pt.length == 5 && pt[0] == String.class && pt[3] == bundleCls) {
                Object qArgs = bundleCls.getDeclaredConstructor().newInstance();
                if (where != null && !where.isEmpty()) {
                    bundleCls.getMethod("putString", String.class, String.class)
                            .invoke(qArgs, "android:query-arg-sql-selection", where);
                }
                return m.invoke(provider, CALLING_PKG, uri, projection, qArgs, null);
            }
        }
        for (Method m : provider.getClass().getMethods()) {
            if (!m.getName().equals("query")) {
                continue;
            }
            Class<?>[] pt = m.getParameterTypes();
            if (pt.length == 7 && pt[0] == String.class && pt[3] == String.class) {
                return m.invoke(provider, CALLING_PKG, uri, projection, where, null, null, null);
            }
        }
        throw new NoSuchMethodException("No compatible IContentProvider.query method found");
    }

    private static Object newContentValues() throws Exception {
        return Class.forName("android.content.ContentValues").getDeclaredConstructor().newInstance();
    }

    private static void cvPutString(Object cv, String key, String val) throws Exception {
        cv.getClass().getMethod("put", String.class, String.class).invoke(cv, key, val);
    }

    private static void cvPutLong(Object cv, String key, long val) throws Exception {
        cv.getClass().getMethod("put", String.class, Long.class).invoke(cv, key, Long.valueOf(val));
    }

    private static void cvPutInt(Object cv, String key, int val) throws Exception {
        cv.getClass().getMethod("put", String.class, Integer.class).invoke(cv, key, Integer.valueOf(val));
    }

    private static long copyFileToUri(Object provider, Object uri, String srcPath) throws Exception {
        Object pfd = openFilePfd(provider, uri, "w");
        if (pfd == null) {
            throw new IllegalStateException("openFile(w) returned null for " + uri);
        }
        long total = 0;
        try {
            java.io.FileDescriptor fd = (java.io.FileDescriptor) pfd.getClass().getMethod("getFileDescriptor").invoke(pfd);
            try (FileInputStream in = new FileInputStream(srcPath);
                 FileOutputStream out = new FileOutputStream(fd)) {
                byte[] buf = new byte[262144];
                int n;
                while ((n = in.read(buf)) > 0) {
                    out.write(buf, 0, n);
                    total += n;
                }
                out.flush();
            }
        } finally {
            pfd.getClass().getMethod("close").invoke(pfd);
        }
        return total;
    }

    private static String computeUriSha256(Object provider, Object uri) throws Exception {
        Object pfd = openFilePfd(provider, uri, "r");
        if (pfd == null) {
            throw new IllegalStateException("openFile(r) returned null for " + uri);
        }
        MessageDigest md = MessageDigest.getInstance("SHA-256");
        try {
            java.io.FileDescriptor fd = (java.io.FileDescriptor) pfd.getClass().getMethod("getFileDescriptor").invoke(pfd);
            try (InputStream in = new FileInputStream(fd)) {
                byte[] buf = new byte[262144];
                int n;
                while ((n = in.read(buf)) > 0) {
                    md.update(buf, 0, n);
                }
            }
        } finally {
            pfd.getClass().getMethod("close").invoke(pfd);
        }
        byte[] digest = md.digest();
        StringBuilder sb = new StringBuilder(64);
        for (byte b : digest) {
            sb.append(String.format("%02x", b & 0xff));
        }
        return sb.toString();
    }

    private static String cleanErr(Throwable t) {
        Throwable cause = t.getCause() != null ? t.getCause() : t;
        String msg = cause.getClass().getSimpleName() + ": " + String.valueOf(cause.getMessage());
        return msg.replace('\n', ' ').replace('\r', ' ').replace('\t', ' ');
    }

    private static String sqlQuote(String s) {
        return s.replace("'", "''");
    }

    private static void handleBatchSha256(Object provider) throws Exception {
        BufferedReader br = new BufferedReader(new InputStreamReader(System.in, "UTF-8"));
        String line;
        while ((line = br.readLine()) != null) {
            line = line.trim();
            if (line.isEmpty()) continue;
            String[] parts = line.split("\t", 2);
            if (parts.length < 2) continue;
            String name = parts[0];
            String uriStr = parts[1];
            try {
                String digest = computeUriSha256(provider, parseUri(uriStr));
                System.out.println("OK\t" + name + "\t" + digest);
            } catch (Throwable t) {
                System.out.println("ERR\t" + name + "\t" + cleanErr(t));
            }
        }
        System.out.flush();
    }

    private static void handleBatchWrite(Object provider) throws Exception {
        BufferedReader br = new BufferedReader(new InputStreamReader(System.in, "UTF-8"));
        String line;
        while ((line = br.readLine()) != null) {
            line = line.trim();
            if (line.isEmpty()) continue;
            String[] p = line.split("\t", -1);
            if (p.length < 9) {
                System.out.println("ERR\t" + (p.length > 0 ? p[0] : "?") + "\tmalformed_manifest");
                continue;
            }
            String name = p[0];
            String colUriStr = p[1];
            String relPath = p[2];
            String mimeType = p[3];
            long expectedSize = Long.parseLong(p[4]);
            long mtimeSec = Long.parseLong(p[5]);
            long mtimeMs = Long.parseLong(p[6]);
            String tmpPath = p[7];
            boolean replaceExisting = "1".equals(p[8]);

            Object insertedUri = null;
            try {
                File srcFile = new File(tmpPath);
                if (!srcFile.isFile() || srcFile.length() != expectedSize) {
                    throw new IllegalStateException("Temp size mismatch: expected=" + expectedSize + " got=" + (srcFile.isFile() ? srcFile.length() : -1));
                }
                Object colUri = parseUri(colUriStr);
                Object pendingUri = parseUri(colUriStr + "?includePending=1");
                String safeRel = sqlQuote(relPath);
                String safeName = sqlQuote(name);

                providerDelete(provider, pendingUri, "relative_path='" + safeRel + "' AND _display_name='" + safeName + "' AND is_pending=1", null);
                if (replaceExisting) {
                    providerDelete(provider, colUri, "relative_path='" + safeRel + "' AND _display_name='" + safeName + "' AND is_pending=0", null);
                }

                Object insertCv = newContentValues();
                cvPutString(insertCv, "_display_name", name);
                cvPutString(insertCv, "mime_type", mimeType);
                cvPutString(insertCv, "relative_path", relPath);
                cvPutLong(insertCv, "date_modified", mtimeSec);
                cvPutLong(insertCv, "datetaken", mtimeMs);
                cvPutInt(insertCv, "is_pending", 1);

                insertedUri = providerInsert(provider, colUri, insertCv);
                if (insertedUri == null) {
                    throw new IllegalStateException("MediaStore insert returned null");
                }

                long written = copyFileToUri(provider, insertedUri, tmpPath);
                if (written != expectedSize) {
                    throw new IllegalStateException("Written byte mismatch: expected=" + expectedSize + " got=" + written);
                }

                Object pubCv = newContentValues();
                cvPutInt(pubCv, "is_pending", 0);
                cvPutLong(pubCv, "_size", expectedSize);
                cvPutLong(pubCv, "date_modified", mtimeSec);
                cvPutLong(pubCv, "datetaken", mtimeMs);
                providerUpdate(provider, insertedUri, pubCv, null, null);
                String finalUriStr = insertedUri.toString();
                insertedUri = null; // Published cleanly

                srcFile.delete();
                System.out.println("OK\t" + name + "\t" + written + "\t" + finalUriStr);
            } catch (Throwable t) {
                if (insertedUri != null) {
                    try {
                        providerDelete(provider, insertedUri, null, null);
                    } catch (Throwable ignored) {
                    }
                }
                try {
                    new File(tmpPath).delete();
                } catch (Throwable ignored) {
                }
                System.out.println("ERR\t" + name + "\t" + cleanErr(t));
            }
        }
        System.out.flush();
    }

    private static void handleBatchFixDates(Object provider) throws Exception {
        BufferedReader br = new BufferedReader(new InputStreamReader(System.in, "UTF-8"));
        String line;
        while ((line = br.readLine()) != null) {
            line = line.trim();
            if (line.isEmpty()) continue;
            String[] p = line.split("\t", -1);
            if (p.length < 4) continue;
            String name = p[0];
            String itemUriStr = p[1];
            long mtimeSec = Long.parseLong(p[2]);
            long mtimeMs = Long.parseLong(p[3]);
            try {
                Object itemUri = parseUri(itemUriStr);
                boolean hasDt = false;
                Object cursor = null;
                try {
                    cursor = providerQuery(provider, itemUri, new String[]{"datetaken"}, null);
                    if (cursor != null) {
                        Boolean moved = (Boolean) cursor.getClass().getMethod("moveToFirst").invoke(cursor);
                        if (Boolean.TRUE.equals(moved)) {
                            Boolean isNull = (Boolean) cursor.getClass().getMethod("isNull", int.class).invoke(cursor, 0);
                            if (!Boolean.TRUE.equals(isNull)) {
                                long dt = ((Number) cursor.getClass().getMethod("getLong", int.class).invoke(cursor, 0)).longValue();
                                hasDt = dt > 0;
                            }
                        }
                    }
                } finally {
                    if (cursor != null) {
                        try {
                            cursor.getClass().getMethod("close").invoke(cursor);
                        } catch (Throwable ignored) {
                        }
                    }
                }
                Object cv = newContentValues();
                cvPutLong(cv, "date_modified", mtimeSec);
                if (!hasDt) {
                    cvPutLong(cv, "datetaken", mtimeMs);
                }
                providerUpdate(provider, itemUri, cv, null, null);
                System.out.println("OK\t" + name);
            } catch (Throwable t) {
                System.out.println("ERR\t" + name + "\t" + cleanErr(t));
            }
        }
        System.out.flush();
    }

    public static void main(String[] args) throws Exception {
        if (args.length >= 2 && "display".equals(args[0])) {
            int mode = Integer.parseInt(args[1]);
            setDisplayPowerMode(mode);
            System.out.println("DISPLAY_MODE " + mode);
            return;
        }
        if (args.length < 2) {
            System.err.println("Usage: MediaStoreIO <write|sha256|batch-write|batch-sha256|batch-fix-dates|display> ...");
            System.exit(2);
        }
        String op = args[0];
        int userId = Integer.parseInt(args[1]);

        Object token = Class.forName("android.os.Binder").getDeclaredConstructor().newInstance();
        Object am = getActivityManager();
        Object holder = null;

        try {
            holder = acquireMediaProvider(am, userId, token);
            if (holder == null) {
                throw new IllegalStateException("Could not find provider: media (user=" + userId + ")");
            }
            Object provider = holder.getClass().getField("provider").get(holder);
            if (provider == null) {
                throw new IllegalStateException("Provider holder had null provider (user=" + userId + ")");
            }

            if ("batch-sha256".equals(op)) {
                handleBatchSha256(provider);
                return;
            }
            if ("batch-write".equals(op)) {
                handleBatchWrite(provider);
                return;
            }
            if ("batch-fix-dates".equals(op)) {
                handleBatchFixDates(provider);
                return;
            }

            if (args.length < 3) {
                System.err.println("Missing uri for op: " + op);
                System.exit(2);
            }
            Object uri = parseUri(args[2]);

            if ("write".equals(op)) {
                if (args.length < 4) {
                    System.err.println("Missing srcFile for write");
                    System.exit(2);
                }
                long total = copyFileToUri(provider, uri, args[3]);
                System.out.println("OK " + total);
            } else if ("sha256".equals(op)) {
                System.out.println(computeUriSha256(provider, uri));
            } else {
                System.err.println("Unknown op: " + op);
                System.exit(2);
            }
        } finally {
            if (holder != null) {
                releaseMediaProvider(am, token);
            }
        }
    }
}
