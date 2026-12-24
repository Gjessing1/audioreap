package io.gjessing.audioreap;

import android.Manifest;
import android.content.ClipData;
import android.content.ClipboardManager;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageInfo;
import android.content.res.Configuration;
import android.graphics.Color;
import android.net.Uri;
import android.os.Build;
import android.view.Window;
import androidx.core.content.pm.PackageInfoCompat;
import com.getcapacitor.JSObject;
import com.getcapacitor.Plugin;
import com.getcapacitor.PluginCall;
import com.getcapacitor.PluginMethod;
import com.getcapacitor.PermissionState;
import com.getcapacitor.annotation.CapacitorPlugin;
import com.getcapacitor.annotation.Permission;
import com.getcapacitor.annotation.PermissionCallback;
import android.webkit.CookieManager;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicBoolean;

/**
 * The whole native surface of the audioreap app.
 *
 * It is deliberately small. audioreap's UI is served by the server, so almost every
 * change ships as a page load and never as a new APK; the only things that must live in
 * the shell are the ones a WebView cannot do for itself — remember which server to load,
 * report the installed version so the app can offer its own update, hand a link to a real
 * browser, paint what shows behind the system bars, and keep asking about finished
 * downloads while the app is closed.
 */
@CapacitorPlugin(
    name = "AudioreapNative",
    permissions = {
        @Permission(alias = AudioreapNativePlugin.NOTIFICATIONS, strings = { Manifest.permission.POST_NOTIFICATIONS })
    }
)
public class AudioreapNativePlugin extends Plugin {
    private final ExecutorService updateThread = Executors.newSingleThreadExecutor();
    private final AtomicBoolean updating = new AtomicBoolean(false);
    private AppUpdater updater;
    static final String NOTIFICATIONS = "notifications";
    private AudioreapNavigation navigation;
    private Integer systemBarsColor;

    @Override
    public void load() {
        updater = new AppUpdater(getContext());
        String serverUrl = AudioreapPreferences.getServerUrl(getContext());
        if (serverUrl != null) navigation = new AudioreapNavigation(serverUrl);
        // Opening audioreap is the reliable moment to re-arm the download check: the
        // receiver covers reboots and updates, but nothing covers an alarm the system
        // dropped — force-stopping the app cancels every alarm it had set, and only
        // launching it again can restore them. A no-op unless this device holds a
        // credential.
        AudioreapPushAlarm.enable(getContext());
    }

    @Override
    public Boolean shouldOverrideLoad(Uri url) {
        return navigation != null && navigation.shouldAllow(url) ? false : null;
    }

    /** What this device is running, so the web app can compare it with what the server publishes. */
    @PluginMethod
    public void getInfo(PluginCall call) {
        try {
            PackageInfo info = getContext().getPackageManager().getPackageInfo(getContext().getPackageName(), 0);
            JSObject result = new JSObject();
            result.put("serverUrl", AudioreapPreferences.getServerUrl(getContext()));
            result.put("versionName", info.versionName == null ? "" : info.versionName);
            result.put("versionCode", PackageInfoCompat.getLongVersionCode(info));
            call.resolve(result);
        } catch (Exception error) {
            call.reject("Could not read app information", error);
        }
    }

    /** Point the shell at a different audioreap and reload into it. */
    @PluginMethod
    public void configureServer(PluginCall call) {
        String normalized = AudioreapPreferences.normalizeServerUrl(call.getString("serverUrl"));
        if (normalized == null) {
            call.reject("Enter a root HTTPS URL, for example https://audioreap.example.com");
            return;
        }
        AudioreapPreferences.setServerUrl(getContext(), normalized);
        call.resolve();
        getActivity().runOnUiThread(() -> getActivity().recreate());
    }

    /**
     * Whether the device is in dark mode right now.
     *
     * The web app's "auto" theme resolves through {@code prefers-color-scheme}, which is
     * not reliable inside this WebView (see AudioreapTheme). The shell pushes every
     * *change* to the page, but a page that has only just loaded has missed all of them —
     * this is how it gets the current answer without waiting for the next flip.
     */
    @PluginMethod
    public void getSystemTheme(PluginCall call) {
        int uiMode = getContext().getResources().getConfiguration().uiMode;
        JSObject result = new JSObject();
        result.put("dark", "dark".equals(AudioreapTheme.themeName(uiMode)));
        call.resolve(result);
    }

    /**
     * Paint whatever sits behind the system bars in the web app's own background colour,
     * so the status bar reads as part of audioreap rather than a leftover strip of the
     * launch theme. What that "whatever" is depends on the release:
     *
     * - Android 15+ with WebView 140 or newer: the WebView itself draws under the bars,
     *   so nothing here is visible — but the call still costs nothing.
     * - Android 15+ with an older WebView, or any page without `viewport-fit=cover`
     *   (the SSO login): Capacitor insets the WebView instead, and the strip that leaves
     *   behind shows the *decor* background.
     * - Below Android 15: the bars are opaque and keep whatever colour is set on them.
     *
     * The icon appearance — what actually keeps the clock, wifi and battery legible — is
     * set by the web app through Capacitor's own SystemBars plugin just before this. That
     * plugin repaints the decor background from the Android theme on every style change,
     * so this must run after it, and again whenever it re-applies itself.
     */
    @PluginMethod
    public void setSystemBarsColor(PluginCall call) {
        String raw = call.getString("color");
        final int color;
        try {
            color = Color.parseColor(raw == null ? "" : raw.trim());
        } catch (IllegalArgumentException error) {
            call.reject("Expected an #rrggbb colour, got: " + raw);
            return;
        }
        systemBarsColor = color;
        getActivity().runOnUiThread(this::paintSystemBars);
        call.resolve();
    }

    @Override
    protected void handleOnConfigurationChanged(Configuration newConfig) {
        super.handleOnConfigurationChanged(newConfig);
        // SystemBars re-applies its style here, which resets the decor background to the
        // Android theme's. Restore the colour the web app asked for — a device night-mode
        // flip does not change an explicitly chosen in-app theme, so nothing else would.
        paintSystemBars();
    }

    @SuppressWarnings("deprecation")
    private void paintSystemBars() {
        if (systemBarsColor == null || getActivity() == null) return;
        int color = systemBarsColor;
        Window window = getActivity().getWindow();
        window.getDecorView().setBackgroundColor(color);
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.VANILLA_ICE_CREAM) {
            window.setStatusBarColor(color);
            // Before Android 8.1 the gesture/button icons are always white, so a light
            // navigation bar would swallow them; leave it at the system dark.
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O_MR1) {
                window.setNavigationBarColor(color);
            }
        }
    }

    /**
     * Turn background notifications on: store the credential the web app minted and arm
     * the alarm that asks audioreap what has finished (AudioreapPushAlarm).
     *
     * A resolved *method call*, deliberately — not a Capacitor listener. audioreap is
     * served from a remote origin, where plugin listener registration never takes hold
     * (the same trap that once broke Android Back), so anything delivered as an event
     * would never arrive. Asking and answering in one promise depends on nothing but the
     * bridge call that is already working.
     *
     * Resolves the same {@link #pushStatus} shape, so the page can act on the outcome
     * without a second round trip: `granted=false` when the user declined the Android 13+
     * runtime permission, `enabled=false` when nothing was stored to run with. Never
     * rejects for either — those are states the page explains, not errors.
     */
    @PluginMethod
    public void enablePush(PluginCall call) {
        String token = call.getString("token");
        if (token == null || token.isBlank()) {
            call.reject("A device credential is required");
            return;
        }
        if (AudioreapPreferences.getServerUrl(getContext()) == null) {
            call.reject("No audioreap server is configured on this device");
            return;
        }
        AudioreapPreferences.setPushToken(getContext(), token);
        if (getPermissionState(NOTIFICATIONS) == PermissionState.GRANTED) {
            startPush(call);
            return;
        }
        // Below Android 13 notifications need no runtime grant, so the state above is
        // already GRANTED there and this only runs on 13+.
        requestPermissionForAlias(NOTIFICATIONS, call, "pushPermissionCallback");
    }

    @PermissionCallback
    private void pushPermissionCallback(PluginCall call) {
        if (getPermissionState(NOTIFICATIONS) != PermissionState.GRANTED) {
            // Keep nothing a declined permission would leave stranded: a stored
            // credential here would make pushStatus claim notifications are on, and the
            // phone would poll a server it can never tell the user about.
            AudioreapPreferences.setPushToken(getContext(), null);
            call.resolve(status());
            return;
        }
        startPush(call);
    }

    private void startPush(PluginCall call) {
        AudioreapPushNotifier.ensureChannels(getContext());
        AudioreapPushAlarm.enable(getContext());
        call.resolve(status());
    }

    /** Turn them off, resolving with the credential dropped so the server can revoke it. */
    @PluginMethod
    public void disablePush(PluginCall call) {
        String token = AudioreapPreferences.getPushToken(getContext());
        AudioreapPreferences.setPushToken(getContext(), null);
        AudioreapPushAlarm.disable(getContext());
        JSObject result = new JSObject();
        result.put("token", token);
        call.resolve(result);
    }

    @PluginMethod
    public void pushStatus(PluginCall call) {
        call.resolve(status());
    }

    /**
     * `enabled` is "this device holds a credential and is asking" — there is no live
     * connection whose state could be reported, and the gap between two checks is not an
     * off state.
     */
    private JSObject status() {
        JSObject result = new JSObject();
        result.put("enabled", AudioreapPreferences.getPushToken(getContext()) != null);
        result.put("granted", getPermissionState(NOTIFICATIONS) == PermissionState.GRANTED);
        return result;
    }

    /**
     * Hand a link to a real browser.
     *
     * APK updates install in-app (installUpdate). The page only sends an APK here when the
     * installed shell predates that, and the browser then downloads it without the
     * WebView's cookies, which is why /api/app/download is served without authentication.
     */
    @PluginMethod
    public void openExternal(PluginCall call) {
        String raw = call.getString("url");
        Uri uri = raw == null ? null : Uri.parse(raw);
        if (uri == null || (!"https".equals(uri.getScheme()) && !"http".equals(uri.getScheme()))) {
            call.reject("Only HTTP(S) links can be opened");
            return;
        }
        try {
            getContext().startActivity(new Intent(Intent.ACTION_VIEW, uri).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK));
            call.resolve();
        } catch (Exception error) {
            call.reject("No app can open this link", error);
        }
    }

    /**
     * The clipboard's text, for the web app's Paste button: a WebView denies
     * {@code navigator.clipboard.readText()}. Only the server's own pages may ask, not the
     * login pages in front of it, and Android itself tells the user that audioreap read it.
     */
    @PluginMethod
    public void readClipboard(PluginCall call) {
        getActivity().runOnUiThread(() -> {
            if (!isOwnServer(getBridge().getWebView().getUrl())) {
                call.reject("Only audioreap can read the clipboard");
                return;
            }
            try {
                ClipboardManager clipboard = (ClipboardManager) getContext().getSystemService(Context.CLIPBOARD_SERVICE);
                ClipData clip = clipboard.getPrimaryClip();
                CharSequence text = clip == null || clip.getItemCount() == 0 ? null : clip.getItemAt(0).getText();
                JSObject result = new JSObject();
                result.put("text", text == null ? "" : text.toString());
                call.resolve(result);
            } catch (RuntimeException error) {
                call.reject("Could not read the clipboard", error);
            }
        });
    }

    // In-app updates: check permission, download + verify + install, and the polled status.

    @PluginMethod
    public void updatePermission(PluginCall call) {
        JSObject result = new JSObject();
        result.put("canInstall", updater.canInstall());
        call.resolve(result);
    }

    @PluginMethod
    public void openInstallSettings(PluginCall call) {
        getActivity().startActivity(updater.installPermissionSettings());
        call.resolve();
    }

    /** Polled by the page while an update downloads and installs. */
    @PluginMethod
    public void updateStatus(PluginCall call) {
        JSObject result = new JSObject();
        result.put("copied", AppUpdater.copiedBytes());
        result.put("total", AppUpdater.totalBytes());
        result.put("result", AppUpdater.installResult());
        call.resolve(result);
    }

    /**
     * Downloads the published APK with the WebView's session cookie (so it works behind SSO),
     * verifies its size and SHA-256 and hands it to the package installer. Resolves once Android
     * has it; the page then polls updateStatus for the system installer's answer. Rejects with
     * code permission, download, verification, installer or busy.
     */
    @PluginMethod
    public void installUpdate(PluginCall call) {
        String raw = call.getString("url");
        String sha256 = call.getString("sha256");
        long bytes = call.getData().optLong("bytes", -1);
        if (!isOwnServer(raw)) {
            call.reject("Updates download only from the app's own server", "download");
            return;
        }
        if (!AppUpdater.isValidSha256(sha256) || bytes <= 0 || bytes > AppUpdater.MAX_APK_BYTES) {
            call.reject("The release manifest is invalid", "verification");
            return;
        }
        if (!updater.canInstall()) {
            call.reject("Installing apps isn't allowed yet", "permission");
            return;
        }
        if (!updating.compareAndSet(false, true)) {
            call.reject("An update is already running", "busy");
            return;
        }
        String cookie = CookieManager.getInstance().getCookie(raw);
        updateThread.execute(() -> {
            try {
                updater.downloadAndInstall(raw, sha256, bytes, cookie);
                call.resolve();
            } catch (AppUpdater.UpdateException error) {
                call.reject(error.getMessage(), error.code);
            } finally {
                updating.set(false);
            }
        });
    }

    /** Same scheme, host and port as the server this shell loads. */
    private boolean isOwnServer(String raw) {
        String serverUrl = AudioreapPreferences.getServerUrl(getContext());
        if (raw == null || serverUrl == null) return false;
        Uri url = Uri.parse(raw);
        Uri server = Uri.parse(serverUrl);
        return server.getScheme() != null && server.getScheme().equalsIgnoreCase(url.getScheme()) &&
            server.getHost() != null && server.getHost().equalsIgnoreCase(url.getHost()) &&
            server.getPort() == url.getPort();
    }
}
