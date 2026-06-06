/**
 * Workflowy GLIMPSE Cache - Options page logic
 *
 * Pairs with options.html. Renders a table of customizable actions, lets the
 * user rebind each one by clicking "Rebind" and pressing a key combination,
 * and persists changes to chrome.storage.sync.
 *
 * Storage key: 'hotkey_config' (single object: { action_name: binding, ... }).
 *
 * Capture flow (Option Y per the design discussion):
 *   - User clicks "Rebind" on a row.
 *   - The binding cell flashes amber and the button text changes to "Cancel".
 *   - The next non-modifier KeyboardEvent is captured by a one-shot keydown
 *     listener (capture phase, preventDefault, stopPropagation).
 *   - If the captured combo is reserved by Chrome (e.g., bare F12), we show
 *     an inline error and refuse — the user picks again.
 *   - Otherwise, the new binding is stored immediately and synced.
 *   - Escape during capture cancels without changing.
 */

'use strict';

const STORAGE_KEY = 'hotkey_config';
const SETTINGS_STORAGE_KEY = 'extension_settings';
const SAVED_TOAST_DURATION_MS = 1800;

let currentConfig = {}; // merged defaults + user overrides
let currentSettings = {}; // merged extension settings + user overrides
let captureTeardown = null; // function to call to exit capture mode

const tbody = document.getElementById('hotkeys-tbody');
const resetBtn = document.getElementById('reset-btn');
const savedToast = document.getElementById('saved-toast');
const payloadLimitInput = document.getElementById('payload-limit-kb');
const mdPreviewWidthInput = document.getElementById('md-preview-width-px');
const mdPreviewMaxCharsInput = document.getElementById('md-preview-max-chars');
const expandTagPrefixesInput = document.getElementById('expand-tag-prefixes');
const markerTagsInput = document.getElementById('marker-tags');

/**
 * Load the current config (defaults merged with storage overrides) and
 * render the table.
 */
function loadAndRender() {
  chrome.storage.sync.get([STORAGE_KEY, SETTINGS_STORAGE_KEY], (raw) => {
    const userConfig = (raw && raw[STORAGE_KEY]) || {};
    const userSettings = (raw && raw[SETTINGS_STORAGE_KEY]) || {};
    currentConfig = GlimpseHotkeys.mergeHotkeyConfig(userConfig);
    currentSettings = GlimpseHotkeys.mergeExtensionSettings(userSettings);
    renderTable();
    renderSettings();
  });
}

function renderSettings() {
  if (payloadLimitInput) {
    payloadLimitInput.value = String(currentSettings.max_glimpse_payload_kb || 500);
  }
  if (mdPreviewWidthInput) {
    mdPreviewWidthInput.value = String(currentSettings.md_preview_width_px || 720);
  }
  if (mdPreviewMaxCharsInput) {
    mdPreviewMaxCharsInput.value = String(currentSettings.md_preview_max_chars || 2000000);
  }
  if (expandTagPrefixesInput) {
    const prefixes = Array.isArray(currentSettings.expand_tag_prefixes)
      ? currentSettings.expand_tag_prefixes
      : ['wfy-'];
    expandTagPrefixesInput.value = GlimpseHotkeys.formatExpandTagPrefixes(prefixes);
  }
  if (markerTagsInput) {
    const markers = Array.isArray(currentSettings.marker_tags)
      ? currentSettings.marker_tags
      : ['wfy-\uD83C\uDFF7\uFE0F'];
    markerTagsInput.value = GlimpseHotkeys.formatMarkerTags(markers);
  }
}

function renderTable() {
  tbody.innerHTML = '';
  for (const [actionName, meta] of Object.entries(GlimpseHotkeys.HOTKEY_ACTIONS)) {
    const row = document.createElement('tr');
    row.dataset.action = actionName;

    const labelCell = document.createElement('td');
    labelCell.className = 'action-label';
    labelCell.textContent = meta.label;
    row.appendChild(labelCell);

    const bindingCell = document.createElement('td');
    bindingCell.className = 'binding-cell';
    const bindingDisplay = document.createElement('span');
    bindingDisplay.className = 'binding-display';
    bindingDisplay.textContent = currentConfig[actionName] || meta.default;
    bindingCell.appendChild(bindingDisplay);

    const messageEl = document.createElement('div');
    messageEl.className = 'inline-message';
    messageEl.style.display = 'none';
    bindingCell.appendChild(messageEl);

    row.appendChild(bindingCell);

    const buttonCell = document.createElement('td');
    buttonCell.className = 'button-cell';
    const rebindBtn = document.createElement('button');
    rebindBtn.className = 'rebind';
    rebindBtn.textContent = 'Rebind';
    rebindBtn.addEventListener('click', () =>
      enterCaptureMode(actionName, row, bindingDisplay, messageEl, rebindBtn)
    );
    buttonCell.appendChild(rebindBtn);
    row.appendChild(buttonCell);

    tbody.appendChild(row);
  }
}

/**
 * Put a single row into capture mode. Returns a teardown function via the
 * module-level captureTeardown variable so a second click elsewhere can
 * cancel the in-progress capture cleanly.
 */
function enterCaptureMode(actionName, row, bindingDisplay, messageEl, rebindBtn) {
  // Cancel any previous in-flight capture before starting a new one.
  if (captureTeardown) {
    captureTeardown('superseded');
  }

  const originalText = bindingDisplay.textContent;
  bindingDisplay.classList.add('capturing');
  bindingDisplay.classList.remove('reserved');
  bindingDisplay.textContent = 'Press any key…';
  rebindBtn.textContent = 'Cancel';
  rebindBtn.classList.add('cancel');
  messageEl.style.display = 'none';
  messageEl.classList.remove('error');

  function teardown(reason) {
    document.removeEventListener('keydown', onKeydown, true);
    rebindBtn.removeEventListener('click', onCancelClick);
    bindingDisplay.classList.remove('capturing');
    rebindBtn.textContent = 'Rebind';
    rebindBtn.classList.remove('cancel');
    if (reason === 'cancelled' || reason === 'superseded') {
      bindingDisplay.textContent = originalText;
      messageEl.style.display = 'none';
    }
    if (captureTeardown === teardown) {
      captureTeardown = null;
    }
  }
  captureTeardown = teardown;

  function onKeydown(event) {
    // Bare modifier presses don't count as a capture — let the user keep
    // holding modifiers while they reach for the final key.
    const k = event.key;
    if (k === 'Control' || k === 'Alt' || k === 'Shift' || k === 'Meta') {
      return;
    }

    // Always preventDefault during capture so the captured key doesn't
    // accidentally trigger other browser shortcuts.
    event.preventDefault();
    event.stopPropagation();

    if (k === 'Escape') {
      teardown('cancelled');
      return;
    }

    const binding = GlimpseHotkeys.formatHotkey(event);
    if (!binding) {
      messageEl.textContent = 'Could not capture that combination — try again.';
      messageEl.classList.add('error');
      messageEl.style.display = 'block';
      return;
    }

    if (GlimpseHotkeys.isHotkeyReserved(binding)) {
      bindingDisplay.classList.remove('capturing');
      bindingDisplay.classList.add('reserved');
      bindingDisplay.textContent = binding;
      messageEl.textContent =
        binding +
        ' is reserved by Chrome and will not reach the extension. Add a modifier (e.g., Ctrl+' +
        binding +
        ') or pick a different key.';
      messageEl.classList.add('error');
      messageEl.style.display = 'block';
      // Stay in capture mode so the user can try again immediately.
      bindingDisplay.classList.add('capturing');
      return;
    }

    // Commit.
    bindingDisplay.classList.remove('capturing', 'reserved');
    bindingDisplay.textContent = binding;
    messageEl.style.display = 'none';
    currentConfig[actionName] = binding;
    persistConfig({ [actionName]: binding });
    teardown('committed');
  }

  function onCancelClick(ev) {
    ev.preventDefault();
    teardown('cancelled');
  }

  document.addEventListener('keydown', onKeydown, true);
  rebindBtn.addEventListener('click', onCancelClick);
}

/**
 * Persist a partial config patch into chrome.storage.sync. We merge the
 * patch onto whatever is already there so other actions are not clobbered.
 */
function persistConfig(patch) {
  chrome.storage.sync.get([STORAGE_KEY], (raw) => {
    const existing = (raw && raw[STORAGE_KEY]) || {};
    const updated = Object.assign({}, existing, patch);
    chrome.storage.sync.set({ [STORAGE_KEY]: updated }, () => {
      if (chrome.runtime.lastError) {
        console.error(
          '[GLIMPSE Options] storage.sync.set failed:',
          chrome.runtime.lastError
        );
        return;
      }
      flashSavedToast();
    });
  });
}

function persistSettings(patch) {
  chrome.storage.sync.get([SETTINGS_STORAGE_KEY], (raw) => {
    const existing = (raw && raw[SETTINGS_STORAGE_KEY]) || {};
    const updated = GlimpseHotkeys.mergeExtensionSettings(Object.assign({}, existing, patch));
    chrome.storage.sync.set({ [SETTINGS_STORAGE_KEY]: updated }, () => {
      if (chrome.runtime.lastError) {
        console.error(
          '[GLIMPSE Options] storage.sync.set settings failed:',
          chrome.runtime.lastError
        );
        return;
      }
      currentSettings = updated;
      renderSettings();
      flashSavedToast();
    });
  });
}

if (payloadLimitInput) {
  payloadLimitInput.addEventListener('change', () => {
    const n = Number(payloadLimitInput.value);
    if (!Number.isFinite(n)) {
      renderSettings();
      return;
    }
    persistSettings({ max_glimpse_payload_kb: n });
  });
  payloadLimitInput.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      payloadLimitInput.blur();
    }
  });
}

if (mdPreviewWidthInput) {
  mdPreviewWidthInput.addEventListener('change', () => {
    const n = Number(mdPreviewWidthInput.value);
    if (!Number.isFinite(n)) {
      renderSettings();
      return;
    }
    persistSettings({ md_preview_width_px: n });
  });
  mdPreviewWidthInput.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      mdPreviewWidthInput.blur();
    }
  });
}

if (mdPreviewMaxCharsInput) {
  mdPreviewMaxCharsInput.addEventListener('change', () => {
    const n = Number(mdPreviewMaxCharsInput.value);
    if (!Number.isFinite(n)) {
      renderSettings();
      return;
    }
    persistSettings({ md_preview_max_chars: n });
  });
  mdPreviewMaxCharsInput.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      mdPreviewMaxCharsInput.blur();
    }
  });
}

if (expandTagPrefixesInput) {
  expandTagPrefixesInput.addEventListener('change', () => {
    // Sanitize the comma-separated input into the canonical prefix array.
    // If the user clears the field or types only invalid tokens, fall back
    // to the shipped default so F8 is never left with an empty prefix list.
    const prefixes = GlimpseHotkeys.parseExpandTagPrefixes(expandTagPrefixesInput.value);
    const finalPrefixes = prefixes.length ? prefixes : ['wfy-'];
    persistSettings({ expand_tag_prefixes: finalPrefixes });
    // Re-render so the field shows the cleaned, canonical form (e.g. '#'
    // stripped, whitespace normalized, dupes removed, invalid tokens gone).
    expandTagPrefixesInput.value = GlimpseHotkeys.formatExpandTagPrefixes(finalPrefixes);
  });
  expandTagPrefixesInput.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      expandTagPrefixesInput.blur();
    }
  });
}

if (markerTagsInput) {
  markerTagsInput.addEventListener('change', () => {
    // Sanitize the comma-separated input into the canonical marker-tag array.
    // If the user clears the field or types only invalid tokens, fall back to
    // the shipped default so F10 always has at least one marker tag to toggle.
    const markers = GlimpseHotkeys.parseMarkerTags(markerTagsInput.value);
    const finalMarkers = markers.length ? markers : ['wfy-\uD83C\uDFF7\uFE0F'];
    persistSettings({ marker_tags: finalMarkers });
    // Re-render so the field shows the cleaned, canonical form.
    markerTagsInput.value = GlimpseHotkeys.formatMarkerTags(finalMarkers);
  });
  markerTagsInput.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      markerTagsInput.blur();
    }
  });
}

function flashSavedToast() {
  savedToast.classList.add('visible');
  clearTimeout(flashSavedToast._t);
  flashSavedToast._t = setTimeout(() => {
    savedToast.classList.remove('visible');
  }, SAVED_TOAST_DURATION_MS);
}

resetBtn.addEventListener('click', () => {
  if (captureTeardown) captureTeardown('cancelled');
  chrome.storage.sync.remove([STORAGE_KEY, SETTINGS_STORAGE_KEY], () => {
    if (chrome.runtime.lastError) {
      console.error(
        '[GLIMPSE Options] storage.sync.remove failed:',
        chrome.runtime.lastError
      );
      return;
    }
    currentConfig = GlimpseHotkeys.defaultHotkeyConfig();
    currentSettings = GlimpseHotkeys.mergeExtensionSettings({});
    renderTable();
    renderSettings();
    flashSavedToast();
  });
});

// React to changes made elsewhere (e.g., on a different device's sync push,
// or the user editing storage via DevTools).
chrome.storage.onChanged.addListener((changes, areaName) => {
  if (areaName !== 'sync') return;
  if (!changes[STORAGE_KEY] && !changes[SETTINGS_STORAGE_KEY]) return;
  loadAndRender();
});

loadAndRender();
