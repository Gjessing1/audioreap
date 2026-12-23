// Generated from ~/projects/tooling/shell/apps/web/src/app-updater.ts (the same file every shell
// app carries) by TypeScript transpileModule. Edit the TypeScript there and regenerate; don't edit this.
// Classic-script build: the page reads it as window.AppUpdaterLib.
(function () {
// In-app Android updates, the way Termnook does them: check the server's release manifest, and on
// "Update" let the shell download the APK, verify its size and SHA-256 and hand it to Android's
// installer. This file has no framework or app imports, so every shell app can carry the same copy.
const SHA256_HEX = /^[0-9a-f]{64}$/;
/** Reads the /api/app/version answer; anything malformed counts as no release. */
function parseRelease(value, origin) {
    if (typeof value !== 'object' || value === null) {
        return null;
    }
    const { versionCode, versionName, sha256, bytes, apkUrl } = value;
    if (typeof versionCode !== 'number' || !Number.isSafeInteger(versionCode) || versionCode < 1) {
        return null;
    }
    if (typeof versionName !== 'string' || typeof apkUrl !== 'string') {
        return null;
    }
    if (typeof sha256 !== 'string' || !SHA256_HEX.test(sha256)) {
        return null;
    }
    if (typeof bytes !== 'number' || !Number.isSafeInteger(bytes) || bytes <= 0) {
        return null;
    }
    return { versionCode, versionName, sha256, bytes, apkUrl: new URL(apkUrl, origin).href };
}
/** The status line under "Check for updates", worded like Termnook's. */
function describeUpdate(state, appName) {
    switch (state.phase) {
        case 'idle':
            return '';
        case 'checking':
            return 'Checking for updates…';
        case 'upToDate':
            return `${appName} is up to date.`;
        case 'checkFailed':
            return "Couldn't reach the update server. Try again later.";
        case 'available':
            return `${appName} ${state.release.versionName} is available.`;
        case 'needsPermission':
            return `To update itself, ${appName} needs permission to install apps. Allow it, then come back.`;
        case 'downloading':
            return `Downloading ${appName} ${state.release.versionName}… ${state.percent}%`;
        case 'installing':
            return 'Installing… Confirm in the system dialog.';
        case 'handedOff':
            return 'Downloading. Open the finished download to install it.';
        case 'failed':
            return describeFailure(state.reason);
    }
}
function describeFailure(reason) {
    switch (reason) {
        case 'download':
            return 'The download failed. Try again.';
        case 'verification':
            return "The download didn't match the release, so it wasn't installed. Try again.";
        case 'installer':
            return "Android couldn't install the update.";
        case 'cancelled':
            return 'The update was cancelled.';
    }
}
/** True while a check or an install runs, so a second one doesn't start beside it. */
function isBusy(state) {
    return (state.phase === 'checking' || state.phase === 'downloading' || state.phase === 'installing');
}
/** The release the state is about, if any. */
function releaseOf(state) {
    return 'release' in state ? state.release : null;
}
function failureFromCode(code) {
    if (code === 'verification' || code === 'installer' || code === 'download') {
        return code;
    }
    return 'installer';
}
class AppUpdater {
    options;
    state = { phase: 'idle' };
    subscribers = new Set();
    poller = null;
    constructor(options) {
        this.options = options;
        // Coming back from Android's "install unknown apps" screen is how the user grants it.
        if (typeof document !== 'undefined') {
            document.addEventListener('visibilitychange', () => {
                if (!document.hidden) {
                    void this.refreshPermission();
                }
            });
        }
    }
    /** Whether this APK installs updates itself, rather than handing them to Downloads. */
    get installsInApp() {
        return typeof this.options.shell.installUpdate === 'function';
    }
    getState() {
        return this.state;
    }
    subscribe(subscriber) {
        this.subscribers.add(subscriber);
        return () => {
            this.subscribers.delete(subscriber);
        };
    }
    /**
     * A manual check reports every outcome. An automatic one (on open) is silent unless it finds an
     * update, and never replaces an update the user is already looking at.
     */
    async check(manual) {
        if (isBusy(this.state)) {
            return;
        }
        if (!manual && this.state.phase !== 'idle') {
            return;
        }
        const before = this.state;
        if (manual) {
            this.set({ phase: 'checking' });
        }
        try {
            const [installed, release] = await Promise.all([
                this.options.installedVersionCode(),
                this.options.fetchRelease(),
            ]);
            if (release !== null && release.versionCode > installed) {
                this.set({ phase: 'available', release });
            }
            else if (manual) {
                this.set({ phase: 'upToDate' });
            }
        }
        catch {
            this.set(manual ? { phase: 'checkFailed' } : before);
        }
    }
    async install() {
        const release = releaseOf(this.state);
        if (release === null || isBusy(this.state)) {
            return;
        }
        const { shell, legacyDownload } = this.options;
        if (typeof shell.installUpdate !== 'function') {
            if (legacyDownload) {
                try {
                    await legacyDownload(release);
                    this.set({ phase: 'handedOff', release });
                }
                catch {
                    this.set({ phase: 'failed', release, reason: 'download' });
                }
            }
            return;
        }
        if (typeof shell.updatePermission === 'function') {
            const { canInstall } = await shell.updatePermission();
            if (!canInstall) {
                this.set({ phase: 'needsPermission', release });
                return;
            }
        }
        this.set({ phase: 'downloading', release, percent: 0 });
        this.startPolling();
        try {
            await shell.installUpdate({
                url: release.apkUrl,
                sha256: release.sha256,
                bytes: release.bytes,
            });
            // The installer has the APK; polling picks up its answer to the system's confirmation.
            if (this.state.phase === 'downloading') {
                this.set({ phase: 'installing', release });
            }
        }
        catch (error) {
            this.stopPolling();
            const code = error.code;
            if (code === 'permission') {
                this.set({ phase: 'needsPermission', release });
            }
            else if (code !== 'busy') {
                this.set({ phase: 'failed', release, reason: failureFromCode(code) });
            }
        }
    }
    async openInstallSettings() {
        await this.options.shell.openInstallSettings?.();
    }
    async refreshPermission() {
        const { shell } = this.options;
        if (this.state.phase !== 'needsPermission' || typeof shell.updatePermission !== 'function') {
            return;
        }
        const release = this.state.release;
        const { canInstall } = await shell.updatePermission();
        if (canInstall && this.state.phase === 'needsPermission') {
            this.set({ phase: 'available', release });
        }
    }
    /** One round of asking the shell how the update is doing. Public so tests can drive it. */
    async poll() {
        const { shell } = this.options;
        if (typeof shell.updateStatus !== 'function') {
            return;
        }
        const status = await shell.updateStatus();
        const current = this.state;
        if (current.phase === 'downloading' && status.total > 0) {
            const percent = Math.min(100, Math.floor((status.copied * 100) / status.total));
            if (percent !== current.percent) {
                this.set({ ...current, percent });
            }
        }
        if (current.phase !== 'downloading' && current.phase !== 'installing') {
            this.stopPolling();
            return;
        }
        if (status.result === 'cancelled') {
            this.stopPolling();
            this.set({ phase: 'failed', release: current.release, reason: 'cancelled' });
        }
        else if (status.result === 'failed') {
            this.stopPolling();
            this.set({ phase: 'failed', release: current.release, reason: 'installer' });
        }
        // "success" ends this process; nothing to show.
    }
    startPolling() {
        this.stopPolling();
        const every = this.options.pollMillis ?? 500;
        if (every <= 0) {
            return;
        }
        this.poller = setInterval(() => {
            this.poll().catch(() => { });
        }, every);
    }
    stopPolling() {
        if (this.poller !== null) {
            clearInterval(this.poller);
            this.poller = null;
        }
    }
    set(state) {
        this.state = state;
        for (const subscriber of this.subscribers) {
            subscriber(state);
        }
    }
}
  window.AppUpdaterLib = { AppUpdater, describeUpdate, isBusy, parseRelease, releaseOf };
})();
