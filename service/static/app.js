/* ── Audio player ────────────────────────────────────────────────────────── */
const audio    = document.getElementById("audio-el");
const playerBar= document.getElementById("player-bar");
const playerTitle = document.getElementById("player-title");
const playerPlayBtn = document.getElementById("player-play");
const playerProgress = document.getElementById("player-progress");
const playerArt    = document.getElementById("player-art");
const playerArtImg = document.getElementById("player-art-img");
const playerPrev   = document.getElementById("player-prev");
const playerNext   = document.getElementById("player-next");
const playerMute   = document.getElementById("player-mute");
const playerSub    = document.getElementById("player-sub");

let currentId = null;

/* ── Play queue (derived from the DOM, never stored) ─────────────────────────
 * A "context" is the nearest [data-play-scope] ancestor of the play button that
 * matches the currently-playing id; the queue is every .play-btn[data-id] inside
 * it, in DOM order. Buttons are re-resolved fresh on every skip, so HTMX poll
 * swaps can't leave stale element references — if the current button vanished
 * (list re-rendered without it), there is simply no queue and playback just
 * stops at the end of the track, same as before queues existed.
 */
function _btnFor(id) {
  return Array.from(document.querySelectorAll(".play-btn[data-id]"))
    .find((b) => b.dataset.id === id) || null;
}

function _queueState() {
  const cur = currentId !== null ? _btnFor(currentId) : null;
  const scope = cur ? cur.closest("[data-play-scope]") : null;
  if (!scope) return { btns: [], idx: -1 };
  const btns = Array.from(scope.querySelectorAll(".play-btn[data-id]"))
    .filter((b) => !b.disabled);
  return { btns, idx: btns.indexOf(cur) };
}

function _updateSkipBtns() {
  if (!playerPrev || !playerNext) return;
  const { btns, idx } = _queueState();
  const inQueue = idx >= 0 && btns.length > 1;
  playerPrev.classList.toggle("hidden", !inQueue);
  playerNext.classList.toggle("hidden", !inQueue);
  if (inQueue) {
    playerPrev.disabled = idx === 0;
    playerNext.disabled = idx === btns.length - 1;
  }
}

/* Clicking the neighbour button re-enters the exact same inline handler the
 * user would have clicked, so per-kind behaviour (track/staged/preview) and
 * template escaping are reused rather than re-implemented here. */
function playerSkip(dir) {
  const { btns, idx } = _queueState();
  if (idx < 0) return false;
  const next = btns[idx + dir];
  if (!next) return false;
  next.click();
  return true;
}

function _setPlayerArt(url) {
  if (!playerArt || !playerArtImg) return;
  if (url) {
    playerArt.classList.remove("hidden");
    playerArtImg.src = url;   // onerror re-hides the container if it 404s
  } else {
    playerArt.classList.add("hidden");
    playerArtImg.removeAttribute("src");
  }
}

function _setMediaSession(title, artist, artUrl) {
  if (!("mediaSession" in navigator)) return;
  try {
    navigator.mediaSession.metadata = new MediaMetadata({
      title: title,
      artist: artist,
      artwork: artUrl ? [{ src: artUrl }] : [],
    });
    navigator.mediaSession.setActionHandler("previoustrack", () => playerSkip(-1));
    navigator.mediaSession.setActionHandler("nexttrack", () => playerSkip(1));
  } catch (e) { /* metadata is best-effort */ }
}

/* Who it is by is on the button that was pressed. */
function _startPlayback(key, src, title, artUrl, artist) {
  if (currentId === key) {
    togglePlay();
    return;
  }
  const btn = _btnFor(key);
  currentId = key;
  playerArtist = artist || (btn && btn.dataset.artist) || "";
  playerState = "loading";
  audio.src = src;
  playerTitle.textContent = title;
  _setPlayerArt(artUrl);
  syncScrubber();
  audio.play().catch(() => {});
  updatePlayBtns();
  _updateSkipBtns();
  _setMediaSession(title, playerArtist, artUrl);
}

window.playTrack = function(internalId, title, artist) {
  _startPlayback(internalId, "/api/stream/" + internalId, title,
    "/library/tracks/" + internalId + "/cover-art?size=144", artist);
};

/* What the player is doing besides playing or not: "loading" while it waits for sound (a
 * preview from YouTube takes seconds), "error" when there will be none. */
let playerState = "";
let playerArtist = "";

function _setPlayerState(state) {
  if (playerState === state) return;
  playerState = state;
  syncScrubber();
  updatePlayBtns();
}

function _closePlayer() {
  currentId = null;
  playerState = "";
  audio.pause();
  audio.removeAttribute("src");   // or it goes on downloading
  audio.load();
  updatePlayBtns();
  syncScrubber();
}

/* ── A track's own player ─────────────────────────────────────────────────────
 * A [data-scrubber="<id>"] on the page (the review has one) controls the same audio
 * for that id: while it is there the player bar would only say it twice. */
const _clock = (s) => Math.floor(s / 60) + ":" + String(Math.floor(s % 60)).padStart(2, "0");

function _scrubber() {
  return currentId === null ? null
    : Array.from(document.querySelectorAll("[data-scrubber]")).find((el) => el.dataset.scrubber === currentId) || null;
}

function syncScrubber() {
  const el = _scrubber();
  playerBar.classList.toggle("hidden", currentId === null || Boolean(el));
  if (currentId === null) return;
  const known = Number.isFinite(audio.duration) && audio.duration > 0;
  const now = _clock(audio.currentTime || 0);
  const range = el ? el.querySelector("input") : playerProgress;
  const held = range.matches(":active");
  if (!held) range.value = known ? (audio.currentTime / audio.duration) * range.max : 0;
  _fillSlider(range);
  range.setAttribute("aria-valuetext", known ? now + " of " + _clock(audio.duration) : now);
  const failed = playerState === "error";
  if (el) {
    if (failed || !held) el.querySelector("[data-scrubber-now]").textContent = failed ? "Can’t play this" : now;
    return;
  }
  const said = failed ? "Can’t play this. Press play to try again."
    : playerState === "loading" ? "Loading…"
    : [known ? now + " / " + _clock(audio.duration) : now, playerArtist].filter(Boolean).join(" · ");
  if (playerSub.textContent !== said) playerSub.textContent = said;
  playerBar.dataset.state = playerState;
}

/* How much of the track is behind the handle, for a slider that is drawn in app.css. */
function _fillSlider(range) {
  range.style.setProperty("--fill", (range.value / range.max) * 100 + "%");
}

/* While the handle is held, the time follows it instead of the music. */
document.addEventListener("input", (event) => {
  const el = event.target.closest("[data-scrubber]");
  if (!el) return;
  _fillSlider(event.target);
  const playing = el.dataset.scrubber === currentId && Number.isFinite(audio.duration);
  const length = playing ? audio.duration : Number(el.dataset.length);
  if (length) el.querySelector("[data-scrubber-now]").textContent = _clock(length * event.target.value / event.target.max);
});

/* Moving the handle of a track that isn't playing starts it there. */
document.addEventListener("change", (event) => {
  const el = event.target.closest("[data-scrubber]");
  if (!el) return;
  const share = event.target.value / event.target.max;
  const seek = () => { if (Number.isFinite(audio.duration)) audio.currentTime = share * audio.duration; };
  if (el.dataset.scrubber !== currentId) {
    el.querySelector(".play-btn").click();
    audio.addEventListener("loadedmetadata", seek, { once: true });
  } else {
    seek();
  }
});

/* The preview of a track that has been left, or saved, is over. */
window.audioreapStopPreview = function(id) {
  if (currentId === id) _closePlayer();
};

function togglePlay() {
  if (playerState === "error") {
    _setPlayerState("loading");
    audio.load();
    audio.play().catch(() => {});
  } else if (audio.paused) audio.play().catch(() => {});
  else audio.pause();
}

if (playerPlayBtn) {
  playerPlayBtn.addEventListener("click", togglePlay);
}
if (playerPrev) playerPrev.addEventListener("click", () => playerSkip(-1));
if (playerNext) playerNext.addEventListener("click", () => playerSkip(1));
document.getElementById("player-close").addEventListener("click", _closePlayer);
playerMute.addEventListener("click", () => { audio.muted = !audio.muted; });
audio.addEventListener("volumechange", () => {
  playerMute.setAttribute("aria-pressed", String(audio.muted));
});
if (playerArtImg) {
  playerArtImg.addEventListener("error", () => playerArt.classList.add("hidden"));
}
if (audio) {
  audio.addEventListener("play", () => {
    _showPlaying(true);
    updatePlayBtns();
  });
  audio.addEventListener("pause", () => {
    if (playerState === "loading") _setPlayerState("");
    _showPlaying(false);
    updatePlayBtns();
  });
  audio.addEventListener("timeupdate", syncScrubber);
  audio.addEventListener("loadedmetadata", syncScrubber);
  audio.addEventListener("waiting", () => _setPlayerState("loading"));
  audio.addEventListener("playing", () => _setPlayerState(""));
  audio.addEventListener("error", () => { if (currentId !== null) _setPlayerState("error"); });
  audio.addEventListener("ended", () => {
    // Under review it is this one track that is listened to, not the list.
    if (_scrubber()) { audio.currentTime = 0; syncScrubber(); return; }
    playerSkip(1);   // on to the next in the list; after the last, play starts it again
  });
}

if (playerProgress) {
  playerProgress.addEventListener("input", () => {
    if (Number.isFinite(audio.duration)) audio.currentTime = (playerProgress.value / playerProgress.max) * audio.duration;
  });
}

function _showPlaying(playing) {
  if (!playerPlayBtn) return;
  playerBar.classList.toggle("is-playing", playing);
  playerPlayBtn.setAttribute("aria-label", playing ? "Pause" : "Play");
}

const ICON_PLAY = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M8.5 5.5v13L18.5 12Z"/></svg>';
const ICON_PAUSE = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M8.5 6v12M15.5 6v12" stroke-width="3"/></svg>';
function updatePlayBtns() {
  document.querySelectorAll(".play-btn[data-id]").forEach((btn) => {
    btn.classList.toggle("playing", btn.dataset.id === currentId);
    btn.classList.toggle("loading", btn.dataset.id === currentId && playerState === "loading");
    const playing = btn.dataset.id === currentId && !audio.paused;
    // Drawn, because phones have their own idea of what these two characters look like.
    btn.innerHTML = playing ? ICON_PAUSE : ICON_PLAY;
    if (btn.dataset.playLabel) btn.append(playing ? 'Pause' : btn.dataset.playLabel);
    btn.setAttribute('aria-pressed', String(playing));
  });
}

/* The buttons on a new page, or in what htmx put on it, say what is playing. */
function _showOnPage() {
  updatePlayBtns();
  _updateSkipBtns();
  if (currentId !== null) syncScrubber();
}
window.audioreapEachPage(_showOnPage);
document.body.addEventListener("htmx:afterSwap", _showOnPage);

window.playPreview = function(ref, title) {
  const key = "preview:" + ref;
  const btn = _btnFor(key);   // preview art (YT thumbnail) rides on the button
  _startPlayback(key, "/api/preview?ref=" + encodeURIComponent(ref),
    title + " (preview)", (btn && btn.dataset.art) || null);
};


/* ── Play staged (review) files ─────────────────────────────────────────── */
window.playJobStaged = function(jobId, title) {
  _startPlayback("staged:" + jobId, "/jobs/" + jobId + "/stream",
    title + " (staged)", "/jobs/" + jobId + "/cover-art");
};

/* ── Sheets: dialogs over the page, opened and closed by what is in it ──────── */
document.addEventListener('click', function (event) {
  const opener = event.target.closest('[data-sheet-open]');
  if (opener) {
    const sheet = document.getElementById(opener.dataset.sheetOpen);
    if (sheet && !sheet.open) sheet.showModal();
    return;
  }
  const closer = event.target.closest('[data-sheet-close]');
  if (closer) audioreapCloseSheet(closer.closest('dialog'));
  else if (event.target.matches('dialog.sheet, dialog.pick')) audioreapCloseSheet(event.target);   // the backdrop
});

/* Every way out of a sheet asks it first, as Escape does by itself: one with unsaved
 * changes can say no (static/editor.js). */
window.audioreapCloseSheet = function (sheet) {
  if (sheet.dispatchEvent(new Event('cancel', { cancelable: true }))) sheet.close('cancel');
};

/* ── Confirmation dialog, shared by HTMX requests and the swipe gesture ─────── */
(function () {
  const dialog = document.getElementById('confirm-dialog');
  if (!dialog) return;
  const title = document.getElementById('confirm-dialog-title');
  const message = document.getElementById('confirm-dialog-message');
  const consequence = document.getElementById('confirm-dialog-consequence');
  const recovery = document.getElementById('confirm-dialog-recovery');
  const accept = document.getElementById('confirm-dialog-accept');
  const requireWrap = document.getElementById('confirm-dialog-require-wrap');
  const requireValue = document.getElementById('confirm-dialog-require-value');
  const requireInput = document.getElementById('confirm-dialog-require');
  let resolvePending = null;
  let returnFocus = null;
  let requiredText = '';

  function fill(el, value) {
    el.textContent = value || '';
    el.classList.toggle('hidden', !value);
  }

  function withCount(value, count) {
    return String(value || '').replaceAll('{count}', String(count))
      .replaceAll('{tracks}', count + (Number(count) === 1 ? ' track' : ' tracks'));
  }

  window.requestConfirmation = function (options) {
    options = options || {};
    const count = options.count || document.querySelectorAll('.job-check:checked').length;
    if (dialog.open) dialog.close('cancel');
    title.textContent = withCount(options.title || 'Confirm action', count);
    fill(message, withCount(options.message || 'Continue with this action?', count));
    fill(consequence, withCount(options.consequence || '', count));
    fill(recovery, withCount(options.recovery || '', count));
    accept.textContent = withCount(options.actionLabel || 'Confirm', count);
    accept.classList.toggle('confirm-dialog__accept--danger', options.variant === 'danger');
    requiredText = String(options.requireText || '');
    requireValue.textContent = requiredText;
    requireInput.value = '';
    requireWrap.classList.toggle('hidden', !requiredText);
    accept.disabled = Boolean(requiredText);
    returnFocus = options.opener || document.activeElement;
    dialog.returnValue = 'cancel';
    return new Promise(function (resolve) {
      resolvePending = resolve;
      dialog.showModal();
      (requiredText ? requireInput : accept).focus();
    });
  };

  dialog.addEventListener('close', function () {
    if (resolvePending) {
      const resolve = resolvePending;
      resolvePending = null;
      resolve(dialog.returnValue === 'confirm');
    }
    if (returnFocus && returnFocus.isConnected) returnFocus.focus({ preventScroll: true });
    returnFocus = null;
    requiredText = '';
    requireInput.value = '';
    accept.disabled = false;
  });

  requireInput.addEventListener('input', function () {
    accept.disabled = Boolean(requiredText) && requireInput.value !== requiredText;
  });

  dialog.addEventListener('click', function (event) {
    if (event.target === dialog) dialog.close('cancel');
  });

  document.body.addEventListener('htmx:confirm', function (event) {
    const detail = event.detail || {};
    if (!detail.question) return;
    event.preventDefault();
    const elt = detail.elt || event.target;
    const data = elt.dataset || {};
    const count = data.confirmCount === 'selected'
      ? document.querySelectorAll('.job-check:checked').length
      : (data.confirmCount || '');
    window.requestConfirmation({
      opener: elt,
      count: count,
      title: data.confirmTitle,
      message: data.confirmMessage || detail.question,
      consequence: data.confirmConsequence,
      recovery: data.confirmRecovery,
      actionLabel: data.confirmActionLabel,
      variant: data.confirmVariant,
      requireText: data.confirmRequire
    }).then(function (confirmed) {
      if (confirmed) detail.issueRequest(true);
    });
  });
})();

/* ── The way back from Jobs ───────────────────────────────────────────────
 * A receipt links away to Jobs. What was on the page is saved just before, so Back (or
 * the button on Jobs) finds the same search, tab, open album and scroll position.
 * An artist's page keeps its own type, sorting and layout: static/discography.js.
 */
(function () {
  const KEY = 'ar-acquire-return-state';
  const FIELDS = ['#q', '#disco-genre-q', '#playlist-url', '[data-disco-filter]'];

  function snapshot(link) {
    const tab = document.querySelector('#acq-tabs .acq-tab.active');
    const sheet = link.closest('#album-sheet');
    const values = {};
    FIELDS.forEach(function (selector) {
      const el = document.querySelector(selector);
      if (el) values[selector] = el.value;
    });
    let path = location.pathname + location.search;
    if (tab && tab.dataset.tab === 'search') {
      path = '/acquire' + (values['#q'] ? '?q=' + encodeURIComponent(values['#q']) : '');
    } else if (tab && tab.dataset.tab === 'playlists') {
      path = '/playlists' + (values['#playlist-url'] ? '?url=' + encodeURIComponent(values['#playlist-url']) : '');
    }
    return {
      version: 2, savedAt: Date.now(), path: path, values: values, scrollY: window.scrollY,
      album: sheet ? sheet.dataset.album || '' : ''
    };
  }

  function readSnapshot() {
    try {
      const state = JSON.parse(sessionStorage.getItem(KEY) || 'null');
      if (!state || state.version !== 2 || Date.now() - state.savedAt > 2 * 60 * 60 * 1000) return null;
      return state;
    } catch (e) {
      return null;
    }
  }

  document.body.addEventListener('click', function (e) {
    const link = e.target.closest('[data-acquire-jobs-link]');
    if (!link || !document.querySelector('#acq-tabs, [data-releases]')) return;
    try { sessionStorage.setItem(KEY, JSON.stringify(snapshot(link))); } catch (err) {}
  });

  window.audioreapEachPage(function () {
    const on = window.audioreapPage();
    const state = readSnapshot();
    const back = document.getElementById('jobs-back-to-acquire');
    if (back && state) {
      back.href = state.path || '/acquire';
      back.classList.remove('hidden');
    }

    if (!state || !document.querySelector('#acq-tabs, [data-releases]')) return;
    const saved = new URL(state.path || '/acquire', location.origin);
    if (location.pathname !== saved.pathname ||
        new URLSearchParams(location.search).toString() !== saved.searchParams.toString()) return;
    // Once: the next visit to this address starts at the top, like any other page.
    if (!back) { try { sessionStorage.removeItem(KEY); } catch (e) {} }

    let album = state.album;
    let touched = false;
    function restore() {
      if (touched) return;
      Object.keys(state.values).forEach(function (selector) {
        const el = document.querySelector(selector);
        if (!el || el.value === state.values[selector]) return;
        el.value = state.values[selector];
        if (selector === '[data-disco-filter]') el.dispatchEvent(new Event('input', { bubbles: true }));
      });
      if (window.scrollY !== state.scrollY) window.scrollTo(0, state.scrollY || 0);
      const opener = album && document.querySelector('[data-album="' + CSS.escape(album) + '"]');
      if (opener) { album = ''; opener.click(); }
    }
    // Results arrive one by one; stop following them once the page is being used.
    ['touchstart', 'wheel', 'keydown', 'pointerdown'].forEach(function (name) {
      on(window, name, function () { touched = true; }, { once: true, passive: true });
    });
    on(document.body, 'htmx:afterSettle', restore);
    requestAnimationFrame(restore);
    setTimeout(function () { document.body.removeEventListener('htmx:afterSettle', restore); }, 5000);
  });
})();

/* ── Back in the app bar ──────────────────────────────────────────────────────
 * Goes to where you came from, as Back does everywhere else; the address in the link is
 * for a page that was opened directly. */
document.addEventListener('click', function (event) {
  const back = event.target.closest('[data-back]');
  if (!back || event.ctrlKey || event.metaKey || event.shiftKey) return;
  if (!window.audioreapCanGoBack()) return;
  event.preventDefault();
  history.back();
});

/* ── Menus behind three dots ──────────────────────────────────────────────── */
document.addEventListener('click', function (event) {
  document.querySelectorAll('details.menu[open]').forEach(function (menu) {
    // Choosing something closes it too, unless the answer is shown in the menu itself.
    const chosen = event.target.closest('.menu__items > *');
    if (!menu.contains(event.target) || (chosen && !chosen.hasAttribute('hx-get'))) menu.open = false;
  });
});
document.addEventListener('keydown', function (event) {
  const menu = event.key === 'Escape' && document.querySelector('details.menu[open]');
  if (menu) { menu.open = false; menu.querySelector('summary').focus(); }
});

/* Keep partial-failure retry scoped to the rows the user leaves selected. */
document.body.addEventListener('change', function (e) {
  if (!e.target.classList.contains('acquisition-failed-check')) return;
  const form = e.target.closest('.acquisition-batch-receipt__retry');
  if (!form) return;
  const button = form.querySelector('button[type="submit"]');
  if (button) button.disabled = !form.querySelector('.acquisition-failed-check:checked');
});

/* ── Unified search palette (Ctrl/Cmd+K or "/" outside inputs) ────────────────
 * The overlay lives in base.html. The initial GET /nav/jump returns local
 * matches immediately and fans out to provider fragments. This block owns
 * open/close and arrow-key/Enter activation across links and inline forms.
 */
window.openJumpPalette = function () {
  var pal = document.getElementById('jump-palette');
  var inp = document.getElementById('jump-input');
  if (!pal || !inp) return;
  pal._returnFocus = document.activeElement;
  pal.classList.remove('hidden');
  inp.value = '';
  document.getElementById('jump-results').innerHTML = '';
  setTimeout(function () { inp.focus(); }, 0);
};

window.closeJumpPalette = function () {
  var pal = document.getElementById('jump-palette');
  if (pal) {
    pal.classList.add('hidden');
    if (pal._returnFocus && pal._returnFocus.isConnected) pal._returnFocus.focus({ preventScroll: true });
  }
};

(function () {
  function items() {
    return Array.from(document.querySelectorAll('#jump-results .jump-item:not(.jump-item-disabled)'))
      .filter(function (el) { return el.getClientRects().length > 0; });
  }
  function moveActive(dir) {
    var list = items();
    if (!list.length) return;
    var cur = list.findIndex(function (el) { return el.classList.contains('jump-active'); });
    var next = Math.max(0, Math.min(list.length - 1, cur + dir));
    if (cur === -1) next = dir > 0 ? 0 : list.length - 1;
    list.forEach(function (el, i) { el.classList.toggle('jump-active', i === next); });
    list[next].scrollIntoView({ block: 'nearest' });
  }

  document.addEventListener('keydown', function (e) {
    var pal = document.getElementById('jump-palette');
    if (!pal) return;
    var open = !pal.classList.contains('hidden');
    var typing = /^(INPUT|TEXTAREA|SELECT)$/.test(e.target.tagName) && e.target.id !== 'jump-input';
    if ((e.key === 'k' && (e.metaKey || e.ctrlKey)) || (e.key === '/' && !open && !typing)) {
      e.preventDefault();
      open ? closeJumpPalette() : openJumpPalette();
      return;
    }
    if (!open) return;
    if (e.key === 'Tab') {
      var focusable = Array.from(pal.querySelectorAll('input, button, a[href], summary'))
        .filter(function (el) { return !el.disabled && el.getClientRects().length > 0; });
      var first = focusable[0], last = focusable[focusable.length - 1];
      if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
      else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
    } else if (e.key === 'Escape') {
      e.preventDefault();
      closeJumpPalette();
    } else if (e.key === 'ArrowDown') {
      e.preventDefault();
      moveActive(1);
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      moveActive(-1);
    } else if (e.key === 'Enter' && e.target.id === 'jump-input') {
      var target = document.querySelector('#jump-results .jump-active') ||
                   document.querySelector('#jump-results .jump-item:not(.jump-item-disabled)');
      if (target) {
        e.preventDefault();
        if (target.tagName === 'FORM') target.requestSubmit();
        else {
          var primary = target.querySelector('[data-jump-primary]');
          (primary || target).click();
        }
      }
    }
  });

  // Click on the backdrop (not the panel) closes
  document.addEventListener('click', function (e) {
    if (e.target && e.target.id === 'jump-palette') closeJumpPalette();
  });
})();

/* ── HTMX global error handler ───────────────────────────────────────────── */
/* Shared async feedback and recovery. Every HTMX mutation gets a stable-width,
 * action-specific busy button, then a success/warning or persistent retryable
 * error. GET searches and polling remain quiet, and so does what shows its own result
 * (data-feedback-quiet): only a failure is said about that. */
(function () {
  const statusRegion = document.getElementById('feedback-status');
  const errorRegion = document.getElementById('feedback-errors');
  if (!statusRegion || !errorRegion) return;
  const stack = document.getElementById('feedback-stack');
  document.addEventListener('close', function (event) {
    if (event.target.contains(stack)) document.body.appendChild(stack);
  }, true);

  const requests = new WeakMap();
  let toastSequence = 0;

  function make(tag, className, textValue) {
    const el = document.createElement(tag);
    if (className) el.className = className;
    if (textValue !== undefined) el.textContent = textValue;
    return el;
  }

  function dismiss(toast) {
    if (toast && toast.parentElement) toast.remove();
  }

  function renderStatus(options, existing) {
    options = options || {};
    const state = options.state || 'info';
    const toast = existing || make('article');
    toast.id = toast.id || 'feedback-' + (++toastSequence);
    toast.className = 'status-toast status-toast--' + state;
    toast.dataset.feedbackState = state;
    toast.setAttribute('role', state === 'error' ? 'alert' : 'status');
    toast.replaceChildren();

    const icon = make('span', 'status-toast__icon');
    icon.setAttribute('aria-hidden', 'true');
    toast.appendChild(icon);
    const body = make('div', 'status-toast__body');
    body.appendChild(make('p', 'status-toast__message', options.message || 'Done.'));
    if (options.actionUrl && options.actionLabel) {
      const action = make('a', 'status-toast__action', options.actionLabel);
      action.href = options.actionUrl;
      body.appendChild(action);
    }
    if (typeof options.retry === 'function') {
      const retry = make('button', 'status-toast__retry', 'Retry');
      retry.type = 'button';
      retry.addEventListener('click', function () {
        dismiss(toast);
        options.retry();
      });
      body.appendChild(retry);
    }
    if (options.undoUrl) {
      const undo = make('button', 'status-toast__retry', 'Undo');
      undo.type = 'button';
      undo.addEventListener('click', function () {
        dismiss(toast);
        // The row it came from is gone, and so is this button: the page itself asks,
        // so that it also hears that the list changed.
        htmx.ajax('POST', options.undoUrl, { source: document.body, target: document.body, swap: 'none' });
      });
      body.appendChild(undo);
    }
    if (options.requestId) {
      const details = make('details', 'status-toast__details');
      details.appendChild(make('summary', '', 'Details'));
      details.appendChild(make('code', '', 'Request ID: ' + options.requestId));
      body.appendChild(details);
    }
    toast.appendChild(body);
    const close = make('button', 'status-toast__close', '×');
    close.type = 'button';
    close.dataset.feedbackDismiss = '';
    close.setAttribute('aria-label', 'Dismiss message');
    toast.appendChild(close);

    // An open sheet covers the page, messages included, so they are shown in it instead.
    const sheets = document.querySelectorAll('dialog:is(.sheet, .pick)[open]');
    const host = sheets[sheets.length - 1] || document.body;
    if (stack.parentElement !== host) host.appendChild(stack);
    (state === 'error' ? errorRegion : statusRegion).appendChild(toast);
    if (state === 'success' || state === 'info') {
      window.setTimeout(function () { dismiss(toast); }, options.duration || 5500);
    }
    return toast;
  }

  window.showStatus = function (options) { return renderStatus(options); };

  document.addEventListener('click', function (event) {
    const close = event.target.closest && event.target.closest('[data-feedback-dismiss]');
    if (close) dismiss(close.closest('.status-toast'));
  });
  document.body.addEventListener('showStatus', function (event) {
    renderStatus(event.detail || {});
  });

  function valueFrom(elements, name) {
    for (const el of elements) {
      if (el && el.dataset && el.dataset[name]) return el.dataset[name];
    }
    return '';
  }

  function buttonFor(detail) {
    const source = detail.elt;
    const submitter = detail.requestConfig && detail.requestConfig.triggeringEvent
      ? detail.requestConfig.triggeringEvent.submitter : null;
    if (submitter) return submitter;
    if (source && source.matches && source.matches('button, input[type="submit"]')) return source;
    if (source && source.matches && source.matches('form')) {
      return source.querySelector('button[type="submit"]:focus, input[type="submit"]:focus') ||
        source.querySelector('button[type="submit"], input[type="submit"]');
    }
    return null;
  }

  function busyVerb(label) {
    const textValue = String(label || '').replace(/\s+/g, ' ').trim().toLowerCase();
    if (/scan/.test(textValue)) return 'Scanning…';
    if (/queue|get|acquire|enrich|retry|requeue|download|import/.test(textValue)) return 'Queuing…';
    if (/approve/.test(textValue)) return 'Approving…';
    if (/save|apply|update|rename|edit|upload|link|fix/.test(textValue)) return 'Saving…';
    if (/fetch/.test(textValue)) return 'Fetching…';
    if (/restore/.test(textValue)) return 'Restoring…';
    if (/cancel/.test(textValue)) return 'Cancelling…';
    if (/delete|dismiss|clear|remove|reject/.test(textValue)) return 'Removing…';
    return 'Working…';
  }

  function successCopy(record, xhr) {
    const header = xhr && xhr.getResponseHeader('X-Feedback-Message');
    if (header) return header;
    const authored = valueFrom(record.elements, 'feedbackSuccess');
    if (authored) return authored;
    if (record.working === 'Queuing…') return 'Request queued. Track progress in Jobs.';
    const copies = {
      'Scanning…': 'Scan finished.',
      'Approving…': 'Approved.',
      'Saving…': 'Saved.',
      'Fetching…': 'Fetch finished.',
      'Restoring…': 'Restored.',
      'Cancelling…': 'Cancelled.',
      'Removing…': 'Removed.'
    };
    return copies[record.working] || 'Action completed.';
  }

  function responseError(xhr) {
    const status = xhr && xhr.status;
    let message = '';
    const raw = xhr && xhr.responseText ? xhr.responseText : '';
    if (raw) {
      try {
        const parsed = JSON.parse(raw);
        message = typeof parsed.detail === 'string' ? parsed.detail : '';
      } catch (ignore) {
        const holder = document.createElement('div');
        holder.innerHTML = raw;
        message = (holder.textContent || '').replace(/\s+/g, ' ').trim();
      }
    }
    if (message.length > 240) message = message.slice(0, 237) + '…';
    if (!message) message = status ? 'Request failed (error ' + status + ').' : 'Could not reach the server.';
    return message;
  }

  function restore(record) {
    if (record.source && record.source.isConnected) record.source.removeAttribute('aria-busy');
    if (!record.button || !record.button.isConnected) return;
    record.button.innerHTML = record.originalHtml;
    if (record.button.matches('input')) record.button.value = record.originalValue;
    record.button.disabled = record.wasDisabled;
    record.button.removeAttribute('aria-busy');
    record.button.style.minWidth = record.originalMinWidth;
  }

  function retryFor(record) {
    if (!record.source || !record.source.isConnected) return null;
    return function () {
      if (record.source.matches && record.source.matches('form')) {
        record.source.requestSubmit(record.button && record.button.isConnected ? record.button : undefined);
      } else if (record.source.click) {
        record.source.click();
      }
    };
  }

  function finish(detail, forcedFailure) {
    const xhr = detail.xhr;
    const record = xhr && requests.get(xhr);
    if (!record || record.finished) return;
    record.finished = true;
    requests.delete(xhr);
    restore(record);
    const levelHeader = xhr.getResponseHeader('X-Feedback-Level');
    const failed = forcedFailure || detail.failed || detail.successful === false || xhr.status >= 400;
    const level = failed ? 'error' : (levelHeader || 'success');
    if (level === 'error') {
      console.error('HTMX mutation failed:', xhr.status, record.path);
      renderStatus({
        state: 'error',
        message: xhr.getResponseHeader('X-Feedback-Message') || responseError(xhr),
        requestId: xhr.getResponseHeader('X-Request-ID'),
        retry: retryFor(record)
      }, record.toast);
      return;
    }
    if (record.quiet && level === 'success') return;
    const responseMessage = level === 'warning' ? responseError(xhr) : successCopy(record, xhr);
    const nextUrl = valueFrom(record.elements, 'feedbackNextUrl') ||
      (record.working === 'Queuing…' ? '/jobs' : '');
    renderStatus({
      state: level === 'warning' ? 'warning' : 'success',
      message: responseMessage,
      undoUrl: xhr.getResponseHeader('X-Feedback-Undo'),
      duration: xhr.getResponseHeader('X-Feedback-Undo') ? 10000 : undefined,
      actionUrl: nextUrl,
      actionLabel: valueFrom(record.elements, 'feedbackNextLabel') || (nextUrl ? 'View Jobs' : '')
    }, record.toast);
  }

  document.body.addEventListener('htmx:beforeRequest', function (event) {
    const detail = event.detail || {};
    const config = detail.requestConfig || {};
    const method = String(config.verb || '').toUpperCase();
    if (!['POST', 'PUT', 'PATCH', 'DELETE'].includes(method) || !detail.xhr) return;
    const source = detail.elt;
    const button = buttonFor(detail);
    const elements = [button, source, source && source.closest ? source.closest('form') : null];
    const originalLabel = button ? (button.textContent || button.value || '') : '';
    const working = valueFrom(elements, 'feedbackWorking') ||
      // A swipe and Undo have no button to read it from, but their address says it.
      busyVerb(originalLabel || String((detail.requestConfig || {}).path || '').split('?')[0].split('/').pop());
    const record = {
      source: source,
      button: button,
      elements: elements,
      working: working,
      path: config.path || '',
      wasDisabled: button ? button.disabled : false,
      originalHtml: button ? button.innerHTML : '',
      originalValue: button ? button.value : '',
      originalMinWidth: button ? button.style.minWidth : '',
      quiet: elements.some(function (el) { return el && el.hasAttribute && el.hasAttribute('data-feedback-quiet'); }),
      finished: false
    };
    if (source) source.setAttribute('aria-busy', 'true');
    if (button) {
      const width = button.getBoundingClientRect().width;
      if (width) button.style.minWidth = Math.ceil(width) + 'px';
      button.setAttribute('aria-busy', 'true');
      button.disabled = true;
      if (button.matches('input')) button.value = working;
      else button.innerHTML = '<span class="feedback-busy-label"><span class="spinner" aria-hidden="true"></span>' + working + '</span>';
    }
    if (!record.quiet) record.toast = renderStatus({ state: 'working', message: working });
    requests.set(detail.xhr, record);
  });
  document.body.addEventListener('htmx:afterRequest', function (event) {
    finish(event.detail || {}, false);
  });
  ['htmx:responseError', 'htmx:sendError', 'htmx:timeout', 'htmx:abort'].forEach(function (name) {
    document.body.addEventListener(name, function (event) { finish(event.detail || {}, true); });
  });
})();

/* ── Persisted <details> (open state survives HTMX poll swaps) ───────────────
 * Any <details data-persist-key="..."> remembers its open/closed state in
 * localStorage and re-applies it after the element is re-rendered (e.g. the
 * library stats poll every 30s). Default (no stored value) stays as authored.
 */
function applyPersistedDetails(root) {
  const scope = root && root.querySelectorAll ? root : document;
  scope.querySelectorAll('details[data-persist-key]').forEach(function(d) {
    const key = 'details:' + d.getAttribute('data-persist-key');
    const stored = localStorage.getItem(key);
    if (stored !== null) d.open = (stored === '1');
    const chevron = d.querySelector('.persist-chevron');
    if (chevron) chevron.textContent = d.open ? '▼' : '▶';
    if (!d._persistBound) {
      d._persistBound = true;
      d.addEventListener('toggle', function() {
        localStorage.setItem(key, d.open ? '1' : '0');
        const ch = d.querySelector('.persist-chevron');
        if (ch) ch.textContent = d.open ? '▼' : '▶';
      });
    }
  });
}
window.audioreapEachPage(function() { applyPersistedDetails(document); });
document.body.addEventListener('htmx:afterSettle', function(e) { applyPersistedDetails(e.target); });

/* ── Service worker registration ─────────────────────────────────────────── */
if ("serviceWorker" in navigator) {
  navigator.serviceWorker.register("/static/sw.js").catch(() => {});
}

/* ── Pull-to-refresh (opt-in per page) ───────────────────────────────────────
 * Pages opt in with either:
 *   data-ptr-url + data-ptr-target  — htmx GET into a target (Jobs list)
 *   data-ptr-reload                 — full page reload (Library overview), unless
 *                                     window.audioreapRefresh() says it did it itself
 * Touch-only; activates when the page is scrolled to the top and the user
 * drags down past a threshold. Native browser pull-to-refresh is suppressed
 * (overscroll-behavior) only on opted-in pages so the two never fight.
 */
(function () {
  if (!('ontouchstart' in window)) return;
  var target = null, reloadEl = null;
  window.audioreapEachPage(function () {
    target = document.querySelector('[data-ptr-url]');
    reloadEl = document.querySelector('[data-ptr-reload]');
    var ours = target || reloadEl ? 'contain' : '';
    document.documentElement.style.overscrollBehaviorY = ours;
    document.body.style.overscrollBehaviorY = ours;
  });

  var THRESH = 70;
  var startY = null, pulling = false, dist = 0, busy = false;

  var chip = document.createElement('div');
  chip.id = 'ptr-chip';
  chip.innerHTML = '<span class="ptr-arrow">↓</span><span class="ptr-text">Pull to refresh</span>';
  document.body.appendChild(chip);
  var arrow = chip.querySelector('.ptr-arrow');
  var text = chip.querySelector('.ptr-text');

  function setDist(d) {
    dist = d;
    chip.classList.toggle('ptr-visible', d > 12 || busy);
    var ready = d >= THRESH;
    chip.classList.toggle('ptr-ready', ready);
    text.textContent = ready ? 'Release to refresh' : 'Pull to refresh';
  }

  function doRefresh() {
    busy = true;
    chip.classList.add('ptr-busy', 'ptr-visible');
    arrow.textContent = '↻';
    text.textContent = 'Refreshing…';
    function done() {
      busy = false;
      arrow.textContent = '↓';
      chip.classList.remove('ptr-busy', 'ptr-visible', 'ptr-ready');
    }
    if (target) {
      var p = htmx.ajax('GET', target.getAttribute('data-ptr-url'), {
        target: target.getAttribute('data-ptr-target') || ('#' + target.id),
        swap: 'innerHTML'
      });
      if (p && typeof p.then === 'function') p.then(done, done);
      else setTimeout(done, 1500);
    } else if (window.audioreapRefresh && window.audioreapRefresh()) {
      setTimeout(done, 1500);
    } else {
      window.audioreapReload();
      setTimeout(done, 1500);
    }
  }

  window.addEventListener('touchstart', function (e) {
    if (busy || !(target || reloadEl) || document.body.classList.contains('review-open') || document.querySelector('dialog[open]')) {
      startY = null;
      return;
    }
    startY = window.scrollY > 0 ? null : e.touches[0].clientY;
  }, { passive: true });

  window.addEventListener('touchmove', function (e) {
    if (startY === null || busy) return;
    var d = e.touches[0].clientY - startY;
    if (d > 0 && window.scrollY <= 0) { pulling = true; setDist(d); }
    else if (pulling) { pulling = false; setDist(0); }
  }, { passive: true });

  window.addEventListener('touchend', function () {
    if (pulling && dist >= THRESH) doRefresh();
    else if (!busy) chip.classList.remove('ptr-visible', 'ptr-ready');
    startY = null; pulling = false; dist = 0;
  });
})();

/* ── Back to a page of numbers or values ──────────────────────────────────────
 * What such a page says can have been changed since, often by the page we come back from.
 * The server has them not stored, so Back asks for them again; a browser that kept the
 * whole page alive regardless is asked to here. */
window.addEventListener('pageshow', (event) => {
  if (event.persisted && document.querySelector('[data-fresh]')) location.reload();
});
// And the parts such a page fetches: on the way Back the browser would answer from its cache.
document.addEventListener('htmx:configRequest', (event) => { event.detail.headers['Cache-Control'] = 'no-cache'; });

/* A moment the server knows in its own time, said in this device's: "Today, 02:00". What
   was in it stays for as long as this hasn't run. */
function localMoments(root) {
  root.querySelectorAll('time[data-when]').forEach(function (el) {
    const at = new Date(el.dateTime);
    if (isNaN(at)) return;
    const midnight = new Date(); midnight.setHours(0, 0, 0, 0);
    const days = Math.ceil((midnight - at) / 86400000);
    const day = days <= 0 ? 'Today' : days === 1 ? 'Yesterday' : at.toLocaleDateString('en-GB', { day: 'numeric', month: 'short' });
    el.textContent = day + ', ' + at.toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' });
  });
}
window.audioreapEachPage(function () { localMoments(document); });
document.body.addEventListener('htmx:afterSettle', function () { localMoments(document); });
