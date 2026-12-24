import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.InputStream;
import java.lang.reflect.Method;
import java.security.MessageDigest;

/**
 * Minimal Android 10+ shell helper fixing AOSP Content.java's openFile(null, ...) bug
 * by passing callingPackage="com.android.shell" to IContentProvider.openFile().
 *
 * Usage (via app_process):
 *   CLASSPATH=/data/local/tmp/mediastore_io.jar app_process /system/bin MediaStoreIO write <uid> <uri> <src_path>
 *   CLASSPATH=/data/local/tmp/mediastore_io.jar app_process /system/bin MediaStoreIO sha256 <uid> <uri>
 *   CLASSPATH=/data/local/tmp/mediastore_io.jar app_process /system/bin MediaStoreIO display <0|2>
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
        // Android 10 signature: getContentProviderExternal(String name, int userId, IBinder token, String tag)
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

    public static void main(String[] args) throws Exception {
        if (args.length >= 2 && "display".equals(args[0])) {
            int mode = Integer.parseInt(args[1]);
            setDisplayPowerMode(mode);
            System.out.println("DISPLAY_MODE " + mode);
            return;
        }
        if (args.length < 3) {
            System.err.println("Usage: MediaStoreIO <write|sha256|display> ...");
            System.exit(2);
        }
        String op = args[0];
        int userId = Integer.parseInt(args[1]);
        String uriStr = args[2];

        Class<?> uriCls = Class.forName("android.net.Uri");
        Object uri = uriCls.getMethod("parse", String.class).invoke(null, uriStr);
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

            if ("write".equals(op)) {
                if (args.length < 4) {
                    System.err.println("Missing srcFile for write");
                    System.exit(2);
                }
                Object pfd = openFilePfd(provider, uri, "w");
                if (pfd == null) {
                    throw new IllegalStateException("openFile(w) returned null for " + uriStr);
                }
                long total = 0;
                try {
                    java.io.FileDescriptor fd = (java.io.FileDescriptor) pfd.getClass().getMethod("getFileDescriptor").invoke(pfd);
                    try (FileInputStream in = new FileInputStream(args[3]);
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
                System.out.println("OK " + total);
            } else if ("sha256".equals(op)) {
                Object pfd = openFilePfd(provider, uri, "r");
                if (pfd == null) {
                    throw new IllegalStateException("openFile(r) returned null for " + uriStr);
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
                System.out.println(sb.toString());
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
