# `MediaStoreIO` Reproducible DEX Build

`app/assets/mediastore_io.jar` (~3.7 KB) is a zero-dependency Android DEX helper compiled exclusively from [`MediaStoreIO.java`](MediaStoreIO.java) in this directory.

## Why It Exists

1. **Android 10 Multi-User MediaStore Writes (Rootless)**: AOSP `content write` on Android 10 passes `callingPackage = null` into `IContentProvider.openFile()`, causing `SecurityException` when pushing media to secondary users (`uid != 0`). `MediaStoreIO` invokes `IContentProvider.openFile("com.android.shell", ...)` through `app_process` so secondary Android profiles can receive full-metadata media without root.
2. **In-Device SHA-256 Verification**: Computes exact SHA-256 directly from the MediaStore content URI before publishing.
3. **Physical OLED Panel Off**: Calls `SurfaceControl.setDisplayPowerMode(token, 0)` (the same technique used by `scrcpy --turn-screen-off`) to keep the display off and cool while `uiautomator` runs normally.

## Rebuilding From Source

Requires JDK 11+ and Android SDK build-tools (`d8`) + `android.jar` (API 29+):

```bash
mkdir -p tools/mediastore_io/build
javac --release 8 \
  -cp "$ANDROID_HOME/platforms/android-29/android.jar" \
  -d tools/mediastore_io/build \
  tools/mediastore_io/MediaStoreIO.java

"$ANDROID_HOME/build-tools/34.0.0/d8" \
  --min-api 29 \
  --output app/assets/mediastore_io.jar \
  tools/mediastore_io/build/MediaStoreIO.class
```
