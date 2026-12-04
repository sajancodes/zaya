package android.util;

/** Mirrors the logging calls used by app unit tests on the host JVM. */
public final class Log {
    private Log() {}

    public static int d(String tag, String message) { return 0; }
    public static int i(String tag, String message) { return 0; }
    public static int w(String tag, String message) { return 0; }
    public static int e(String tag, String message) { return 0; }
}
