/* ── Settings ─────────────────────────────────────────────────────────────────
 *
 * Every setting saves itself (htmx); a dialog when Save is pressed, a switch at once. What
 * is here is what the server can't know: what this device is set to and which app it runs,
 * and putting a switch back when saving failed.
 */
(function () {
  'use strict';
  const on = window.audioreapPage();   // for what outlives the page, see pages.js
  const one = (selector) => document.querySelector(selector);

  /* ── Saving ────────────────────────────────────────────────────────────── */
  const KEY = /^\/settings\/values\/(\w+)$/;
  document.querySelectorAll('.pref input[role=switch]').forEach((input) => { input.dataset.saved = String(input.checked); });

  on(document.body, 'htmx:afterRequest', (event) => {
    const { elt, successful, requestConfig } = event.detail;
    if (!KEY.test(requestConfig.path) || !elt.matches('[role=switch]')) return;
    if (successful) elt.dataset.saved = String(requestConfig.formData.has('value'));
    else elt.checked = elt.dataset.saved === 'true';
  });
  // The dialog goes away with its row: messages shown in it have to move out first, and
  // the focus belongs on the new row.
  on(document.body, 'htmx:beforeSwap', (event) => {
    const dialog = event.detail.shouldSwap && event.detail.elt.closest && event.detail.elt.closest('dialog.pick');
    if (!dialog) return;
    const stack = document.getElementById('feedback-stack');
    if (dialog.contains(stack)) document.body.appendChild(stack);
    dialog.close();
  });
  on(document.body, 'htmx:afterSettle', (event) => {
    const key = event.detail.requestConfig && KEY.exec(event.detail.requestConfig.path);
    const row = key && document.getElementById('set-' + key[1]);
    if (row && document.activeElement === document.body) row.focus({ preventScroll: true });
  });

  /* ── Dialogs ───────────────────────────────────────────────────────────── */
  on(document, 'change', (event) => {
    const form = event.target.closest('.pick__form');
    const number = form && event.target.type === 'radio' && form.querySelector('[name=custom]');
    if (!number) return;
    number.disabled = !form.querySelector('[data-custom]').checked;
    if (!number.disabled) number.focus();
  });
  // Cancelled: next time it opens with what is set, not with what was looked at.
  on(document, 'close', (event) => {
    if (!event.target.matches('dialog.pick')) return;
    const form = event.target.querySelector('form');
    form.reset();
    const number = form.querySelector('[name=custom]');
    if (number) number.disabled = !form.querySelector('[data-custom]').checked;
  }, true);

  /* ── Search ────────────────────────────────────────────────────────────── */
  const query = document.getElementById('settings-q');
  one('[data-settings-clear]').addEventListener('click', () => {
    query.value = '';
    query.dispatchEvent(new Event('input', { bubbles: true }));
    query.focus();
  });
  if (new URLSearchParams(location.search).has('find')) {
    history.replaceState(history.state, '', location.pathname);
    query.focus();
  }

  /* ── Arriving at one setting ───────────────────────────────────────────── */
  function arrive() {
    const target = /^#(set|task)-[\w-]+$/.test(location.hash) && document.getElementById(location.hash.slice(1));
    const row = target && target.closest('.pref');
    if (!row) return;
    row.scrollIntoView({ block: 'center' });
    row.classList.remove('is-found');
    void row.offsetWidth;   // so that arriving twice shows it twice
    row.classList.add('is-found');
    const control = target.matches('a, button, input') ? target : row.querySelector('button, input');
    if (control) control.focus({ preventScroll: true });
  }
  on(window, 'hashchange', arrive);

  /* ── Theme ─────────────────────────────────────────────────────────────── */
  const theme = one('[data-theme-form]');
  function paintTheme() {
    const pref = window.audioreapTheme.get();
    theme.querySelectorAll('input').forEach((input) => { input.checked = input.defaultChecked = input.value === pref; });
    one('[data-theme-value]').textContent = theme.querySelector('input:checked').closest('label').textContent.trim();
  }
  if (theme) {
    paintTheme();
    theme.addEventListener('submit', (event) => {
      event.preventDefault();
      window.audioreapTheme.set(new FormData(theme).get('value'));
      paintTheme();
      theme.closest('dialog').close();
    });
  }

  /* ── Download notifications ────────────────────────────────────────────────
   * Every path asks the app again instead of trusting the switch: Android's permission can
   * be declined now and taken away later, and the switch shows what the device does. */
  const notify = document.getElementById('set-notifications');
  if (notify) {
    const note = document.getElementById('sub-notifications');
    const paint = (push, asked) => {
      notify.checked = push.enabled;
      notify.disabled = false;
      note.classList.toggle('text-warn', Boolean(asked && !push.enabled));
      note.textContent = !asked || push.enabled ? 'When downloads are ready to review'
        : push.granted ? 'Could not be turned on. Try again.'
        : 'Blocked by Android. Allow notifications for Audioreap in the phone’s settings.';
    };
    window.audioreapPushState().then((push) => {
      if (!push.supported) {
        const native = window.audioreapIsNative();
        if (native) note.textContent = 'Update the app to use this';
        document.getElementById('notifications-app').hidden = false;
        if (native) one('#notifications-app .pref__title').textContent = 'App updates';
        return;
      }
      paint(push, false);
      notify.addEventListener('change', () => {
        notify.disabled = true;
        if (notify.checked) window.audioreapEnablePush().then((result) => paint(result, true));
        else window.audioreapDisablePush().then(() => window.audioreapPushState()).then((now) => paint(now, false));
      });
    });
  }

  /* ── App version and updates ───────────────────────────────────────────────
   * Two facts that don't depend on each other: what this device runs (nothing, in a
   * browser) and what the server offers. There is one button, for what comes next. */
  const about = document.getElementById('about-app');
  if (about) {
    const part = (name) => about.querySelector('[data-app="' + name + '"]');
    const megabytes = (bytes) => Math.round(bytes / 1024 / 1024 * 10) / 10 + ' MB';
    let next = null;
    part('action').addEventListener('click', () => { if (next) next(); });

    const say = (text) => {
      part('status').textContent = text;
      part('action-row').hidden = false;
    };
    // Filled when there is something to install, tonal when it is only a question.
    const offer = (label, run, filled) => {
      next = run;
      part('action').hidden = !label;
      part('action').textContent = label || '';
      part('action').disabled = Boolean(label && !run);
      part('action').classList.toggle('btn-tonal', !filled);
    };
    const available = (release) => {
      part('available-row').hidden = !release;
      if (release) part('available').textContent = release.versionName;
    };

    const paintUpdate = (updater) => (state) => {
      const check = () => updater.check(true);
      const install = () => updater.install();
      const release = window.AppUpdaterLib.releaseOf(state);
      if (state.phase !== 'checking') available(release);
      part('progress').hidden = state.phase !== 'downloading';
      if (state.phase === 'downloading') part('progress').value = state.percent;
      switch (state.phase) {
        case 'checking': say('Checking…'); offer('Check for updates', null); break;
        case 'upToDate': say('Up to date'); offer('Check for updates', check); break;
        case 'checkFailed': say('Couldn’t check for updates'); offer('Try again', check); break;
        case 'available': say(megabytes(release.bytes)); offer('Update', install, true); break;
        case 'needsPermission': say('Android has to allow Audioreap to install apps'); offer('Allow', () => updater.openInstallSettings(), true); break;
        case 'downloading': say('Downloading… ' + state.percent + '%'); offer(null); break;
        case 'installing': say('Confirm in Android’s dialog'); offer(null); break;
        case 'failed': say(window.AppUpdaterLib.describeUpdate(state, 'Audioreap')); offer('Try again', install, true); break;
        case 'handedOff': say('Open the finished download to install it'); offer(null); break;
      }
    };

    window.audioreapAppRelease().then(function show({ installed, release, native, updateAvailable, downloadUrl }) {
      if (!native && !release) return;   // no app here, and none to get
      about.hidden = false;
      if (release) {
        part('technical').hidden = false;
        part('package').textContent = 'Version ' + release.versionName + ' · ' + megabytes(release.bytes) + ' · SHA-256 ' + release.sha256;
      }
      if (!native) {
        part('title').textContent = 'Latest version';
        part('installed').textContent = release.versionName;
        say(megabytes(release.bytes));
        offer('Download', () => window.audioreapOpenExternal(downloadUrl));
        return;
      }
      part('installed').textContent = installed ? installed.versionName : 'Unknown';
      const updater = window.audioreapAppUpdater();
      if (updater && updater.installsInApp) {
        updater.subscribe(paintUpdate(updater));
        updater.check(true);
        return;
      }
      // An app from before it could update itself: Android downloads the file.
      available(updateAvailable ? release : null);
      if (updateAvailable) {
        say(megabytes(release.bytes));
        offer('Download update', () => window.audioreapOpenExternal(downloadUrl), true);
      } else {
        say(release ? 'Up to date' : 'This server offers no updates');
        offer('Check for updates', () => { say('Checking…'); window.audioreapAppRelease().then(show); });
      }
    });
  }

  setTimeout(arrive);
})();
