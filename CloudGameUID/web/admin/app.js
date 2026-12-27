(function () {
  'use strict';

  const API_BASE = '/api/cloudgameuid/admin';
  const sdk = window.GsHubPlugin;

  function t(key, vars) {
    if (sdk && typeof sdk.t === 'function') {
      const out = sdk.t(key, vars);
      if (out !== key) return out;
    }
    return key;
  }
  const $ = (id) => document.getElementById(id);

  const GAME_THEMES = {
    okww: { glyph: '鸣' },
    m7a: { glyph: '穹' },
    okef: { glyph: '终' },
    oknte: { glyph: '环' },
    bgi: { glyph: '原' },
    zzz: { glyph: '绝' },
  };

  const GAME_NAMES = {
    okww: { zh: '鸣潮', en: 'Wuthering Waves' },
    m7a: { zh: '崩坏：星穹铁道', en: 'Honkai: Star Rail' },
    okef: { zh: '明日方舟：终末地', en: 'Arknights: Endfield' },
    oknte: { zh: '异环', en: 'Neverness to Everness' },
    bgi: { zh: '原神', en: 'Genshin Impact' },
    zzz: { zh: '绝区零', en: 'Zenless Zone Zero' },
  };

  const GAME_LOGOS_PRESENT = { okww: 1, m7a: 1, okef: 1, oknte: 1, bgi: 1, zzz: 1 };

  function setAttr(el, name, value) {
    if (el && typeof el.setAttribute === 'function') el.setAttribute(name, value);
  }

  function gameNames(spec) {
    const gid = String((spec && spec.id) || '').toLowerCase();
    if (GAME_NAMES[gid]) return GAME_NAMES[gid];
    const raw = String((spec && spec.game_name) || '').trim();
    const matched = raw.match(/^(.*?)[（(]\s*([^（）()]+?)\s*[）)]$/);
    if (matched) return { zh: matched[1].trim(), en: matched[2].trim() };
    return { zh: raw || String((spec && spec.name) || gid), en: String((spec && spec.name) || gid) };
  }

  let overview = null;
  let accountsData = null;
  let activeJobTimer = null;
  const jobPanels = new Map();
  const pollingJobs = new Set();
  const finishedJobIds = new Set();
  const gameUpdateChecks = new Map();
  let mgrUpdateJobTimer = null;
  let mgrReconnectTimer = null;
  let mgrActiveJobId = '';
  let mgrUpdateChecking = false;
  let mgrUpdateApplying = false;
  let mgrReconnecting = false;
  let mgrAutoUpdateChecked = false;
  let mgrBannerDismissedSha = '';
  let mgrLastAutoNotifiedSha = '';
  let toastTimer = null;
  let activeSchedGameId = '';
  let schedDirty = false;
  let schedSaving = false;
  let transportSaving = false;
  let accFilterGameId = '';
  let accOnlyAutoDaily = false;
  let accSearchText = '';
  let accActionBusy = false;
  let activePage = 'console';
  let settingsLoaded = false;
  let settingsSaving = false;
  let queueData = null;

  function applyI18n() {
    document.title = t('title');
    document.querySelectorAll('[data-i18n]').forEach((el) => {
      const k = el.getAttribute('data-i18n');
      const translated = t(k);
      if (translated && translated !== k) {
        el.textContent = translated;
      }
    });
    document.querySelectorAll('[data-i18n-placeholder]').forEach((el) => {
      const k = el.getAttribute('data-i18n-placeholder');
      const translated = t(k);
      if (translated && translated !== k) {
        el.placeholder = translated;
      }
    });
    document.querySelectorAll('[data-i18n-title]').forEach((el) => {
      const k = el.getAttribute('data-i18n-title');
      const translated = t(k);
      if (translated && translated !== k) {
        el.title = translated;
      }
    });
    document.querySelectorAll('[data-i18n-aria-label]').forEach((el) => {
      const k = el.getAttribute('data-i18n-aria-label');
      const translated = t(k);
      if (translated && translated !== k) {
        setAttr(el, 'aria-label', translated);
      }
    });
  }

  function showToast(msg, isError) {
    const el = $('toast');
    el.textContent = msg;
    el.className = 'toast ' + (isError ? 'err' : 'ok');
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.add('hidden'), 4500);
  }

  async function api(path, opts) {
    if (!sdk || typeof sdk.api !== 'function') {
      throw new Error('GsHubPlugin SDK unavailable');
    }
    return sdk.api(API_BASE + String(path || ''), opts);
  }

  // AstrBot 的沙箱 iframe 没有 allow-modals，window.confirm 会被静默拦截，这里用页内对话框代替。
  function confirmDialog(message) {
    return new Promise((resolve) => {
      const overlay = document.createElement('div');
      overlay.className = 'cg-confirm-overlay';
      const box = document.createElement('div');
      box.className = 'cg-confirm-box';
      const text = document.createElement('p');
      text.className = 'cg-confirm-text';
      text.textContent = String(message || '');
      const actions = document.createElement('div');
      actions.className = 'cg-confirm-actions';
      const cancelBtn = document.createElement('button');
      cancelBtn.type = 'button';
      cancelBtn.className = 'btn secondary';
      cancelBtn.textContent = t('common.cancel');
      const okBtn = document.createElement('button');
      okBtn.type = 'button';
      okBtn.className = 'btn primary';
      okBtn.textContent = t('common.confirm');
      actions.appendChild(cancelBtn);
      actions.appendChild(okBtn);
      box.appendChild(text);
      box.appendChild(actions);
      overlay.appendChild(box);
      document.body.appendChild(overlay);
      const close = (result) => {
        overlay.remove();
        resolve(result);
      };
      cancelBtn.onclick = () => close(false);
      okBtn.onclick = () => close(true);
      overlay.onclick = (ev) => {
        if (ev.target === overlay) close(false);
      };
    });
  }

  function stopJobPolling() {
    if (activeJobTimer) {
      clearInterval(activeJobTimer);
      activeJobTimer = null;
    }
  }

  function syncJobTimer() {
    if (pollingJobs.size > 0) {
      if (!activeJobTimer) {
        activeJobTimer = setInterval(() => {
          pollingJobs.forEach((jobId) => {
            void pollJobOnce(jobId);
          });
        }, 2000);
      }
      return;
    }
    stopJobPolling();
  }

  function stopMgrUpdateJobPolling() {
    if (mgrUpdateJobTimer) {
      clearInterval(mgrUpdateJobTimer);
      mgrUpdateJobTimer = null;
    }
    mgrActiveJobId = '';
  }

  function stopMgrReconnectPolling() {
    if (mgrReconnectTimer) {
      clearTimeout(mgrReconnectTimer);
      mgrReconnectTimer = null;
    }
    mgrReconnecting = false;
  }

  function shortSha(sha) {
    const clean = String(sha || '').trim();
    return clean ? clean.slice(0, 12) : '';
  }

  function formatIsoTime(isoStr) {
    const raw = String(isoStr || '').trim();
    if (!raw) return '';
    try {
      const dt = new Date(raw);
      if (Number.isNaN(dt.getTime())) return raw;
      return dt.toLocaleString();
    } catch (_) {
      return raw;
    }
  }

  function setMgrUpdateMsg(msg, kind) {
    const el = $('mgrUpdateMsg');
    if (!el) return;
    el.textContent = msg || '';
    el.className = 'muted inline-msg' + (kind ? ' ' + kind : '');
  }

  function renderManagerUpdateBanner() {
    const banner = $('mgrUpdateBanner');
    if (!banner) return;
    const connected = Boolean(overview && overview.connected);
    const st = overview && overview.manager_update && typeof overview.manager_update === 'object'
      ? overview.manager_update
      : null;
    const activeJob = st && st.active_job && ['pending', 'running'].includes(st.active_job.status)
      ? st.active_job
      : null;
    const isUpdating = Boolean(mgrUpdateApplying || mgrActiveJobId || activeJob);
    const remKey = String((st && st.remote_sha) || '').trim() || 'latest';

    if (!connected || !st || !st.update_available || isUpdating || mgrReconnecting || mgrBannerDismissedSha === remKey) {
      banner.classList.add('hidden');
      return;
    }

    banner.classList.remove('hidden');
    const detailEl = $('mgrUpdateBannerDetail');
    if (detailEl) {
      const curShort = shortSha(st.current_sha) || (st.current_version ? `v${st.current_version}` : '?');
      const remShort = shortSha(st.remote_sha) || 'latest';
      const commits = Array.isArray(st.commits) ? st.commits : [];
      const firstMsg = commits.length && commits[0] && commits[0].message ? String(commits[0].message).trim() : '';
      const baseText = t('mgrUpdate.bannerDetail', { current: curShort, remote: remShort });
      detailEl.textContent = firstMsg ? `${baseText} · ${firstMsg}` : baseText;
    }
  }

  function notifyMgrUpdateIfAvailable(st) {
    if (!st || !st.update_available) return;
    const remKey = String(st.remote_sha || '').trim() || 'latest';
    if (mgrLastAutoNotifiedSha === remKey) return;
    mgrLastAutoNotifiedSha = remKey;
    showToast(t('mgrUpdate.autoCheckFound', { sha: shortSha(st.remote_sha) || 'latest' }), false);
  }

  async function maybeAutoCheckManagerUpdate() {
    if (mgrAutoUpdateChecked || mgrUpdateChecking || mgrUpdateApplying || mgrReconnecting || mgrActiveJobId) return;
    if (!overview || !overview.connected || !overview.manager_update || typeof overview.manager_update !== 'object') return;
    const st = overview.manager_update;
    const activeJob = st.active_job && ['pending', 'running'].includes(st.active_job.status) ? st.active_job : null;
    if (activeJob) {
      mgrAutoUpdateChecked = true;
      return;
    }
    mgrAutoUpdateChecked = true;
    mgrUpdateChecking = true;
    renderManagerUpdate();
    try {
      const data = await api('/manager/update/check', { method: 'POST' });
      if (overview && data && typeof data === 'object') overview.manager_update = data;
      notifyMgrUpdateIfAvailable(data);
    } catch (_) {
      notifyMgrUpdateIfAvailable(overview && overview.manager_update);
    } finally {
      mgrUpdateChecking = false;
      renderManagerUpdate();
    }
  }

  function renderManagerUpdate() {
    renderManagerUpdateBanner();
    const box = $('mgrUpdateBox');
    if (!box) return;
    const connected = Boolean(overview && overview.connected);
    const st = overview && overview.manager_update && typeof overview.manager_update === 'object'
      ? overview.manager_update
      : null;

    if (!connected && !mgrReconnecting && !mgrActiveJobId) {
      box.classList.add('hidden');
      return;
    }
    box.classList.remove('hidden');

    const unsupportedEl = $('mgrUpdateUnsupportedHint');
    const detailsEl = $('mgrUpdateDetails');
    const badge = $('mgrUpdateBadge');

    if (!st && !mgrReconnecting && !mgrActiveJobId) {
      if (unsupportedEl) unsupportedEl.classList.remove('hidden');
      if (detailsEl) detailsEl.classList.add('hidden');
      if (badge) {
        badge.className = 'pill muted-pill';
        badge.textContent = t('mgrUpdate.badgeUnsupported');
      }
      return;
    }

    if (unsupportedEl) unsupportedEl.classList.add('hidden');
    if (detailsEl) detailsEl.classList.remove('hidden');

    const info = st || {};
    const activeJob = info.active_job && ['pending', 'running'].includes(info.active_job.status)
      ? info.active_job
      : null;
    const isUpdating = Boolean(mgrUpdateApplying || mgrActiveJobId || activeJob);

    const ver = info.current_version || (overview && overview.manager_version) || '';
    const curSha = shortSha(info.current_sha);
    const remSha = shortSha(info.remote_sha);
    const modeLabel = info.mode === 'docker_overlay'
      ? t('mgrUpdate.modeOverlay')
      : (info.mode === 'host_git' ? t('mgrUpdate.modeHostGit') : (info.mode || '-'));
    const branch = info.branch || 'main';

    $('mgrCurrentVersionText').textContent = ver
      ? (curSha ? `v${ver} (${curSha})` : `v${ver}`)
      : (curSha || '-');
    $('mgrRemoteShaText').textContent = remSha || t('mgrUpdate.notCheckedYet');
    $('mgrModeBranchText').textContent = `${modeLabel} · ${branch}`;
    $('mgrLastCheckedText').textContent = formatIsoTime(info.last_checked_at) || t('mgrUpdate.notCheckedYet');

    const errEl = $('mgrUpdateErrorText');
    if (errEl) {
      const lastErr = String(info.last_error || '').trim();
      errEl.textContent = lastErr;
      errEl.classList.toggle('hidden', !lastErr);
    }

    const commitsWrap = $('mgrUpdateCommitsWrap');
    const commitsList = $('mgrUpdateCommitsList');
    const commits = Array.isArray(info.commits) ? info.commits.slice(0, 5) : [];
    if (commitsWrap && commitsList) {
      commitsList.replaceChildren();
      if (commits.length && info.update_available) {
        commitsWrap.classList.remove('hidden');
        commits.forEach((c) => {
          const li = document.createElement('li');
          li.className = 'mgr-commit-item';
          const shaSpan = document.createElement('span');
          shaSpan.className = 'mgr-commit-sha';
          shaSpan.textContent = shortSha(c.sha || '') || 'commit';
          const msgSpan = document.createElement('span');
          msgSpan.textContent = String(c.message || '');
          li.append(shaSpan, msgSpan);
          commitsList.appendChild(li);
        });
      } else {
        commitsWrap.classList.add('hidden');
      }
    }

    if (badge) {
      if (mgrReconnecting) {
        badge.className = 'pill warn';
        badge.textContent = t('mgrUpdate.badgeRestarting');
      } else if (isUpdating) {
        badge.className = 'pill warn';
        const pct = activeJob ? Number(activeJob.progress || 0) : 0;
        badge.textContent = pct > 0 ? `${t('mgrUpdate.badgeUpdating')} (${pct}%)` : t('mgrUpdate.badgeUpdating');
      } else if (info.update_available) {
        badge.className = 'pill warn';
        badge.textContent = t('mgrUpdate.badgeAvailable');
      } else if (remSha) {
        badge.className = 'pill ok';
        badge.textContent = t('mgrUpdate.badgeUpToDate');
      } else {
        badge.className = 'pill muted-pill';
        badge.textContent = t('mgrUpdate.badgeUnchecked');
      }
    }

    const checkBtn = $('checkMgrUpdateBtn');
    const applyBtn = $('applyMgrUpdateBtn');
    if (checkBtn) {
      checkBtn.disabled = !connected || mgrUpdateChecking || isUpdating || mgrReconnecting;
      checkBtn.textContent = mgrUpdateChecking ? t('mgrUpdate.checking') : t('mgrUpdate.check');
    }
    if (applyBtn) {
      applyBtn.disabled = !connected || mgrUpdateChecking || isUpdating || mgrReconnecting;
      applyBtn.textContent = (isUpdating || mgrReconnecting) ? t('mgrUpdate.applying') : t('mgrUpdate.apply');
      applyBtn.classList.toggle('is-dirty', Boolean(info.update_available && !isUpdating && !mgrReconnecting));
    }

    if (activeJob && activeJob.job_id && !mgrActiveJobId && !mgrReconnecting) {
      startMgrUpdateJobPolling(activeJob.job_id, String(info.current_sha || ''));
    }
  }

  function getCatalogItem(gameId) {
    return ((overview && overview.catalog) || []).find((c) => c.spec && c.spec.id === gameId) || null;
  }

  function getScheduleItem(gameId) {
    return ((overview && overview.schedules) || []).find((s) => s.game_id === gameId) || null;
  }

  function statusLabelForGame(cat) {
    if (!cat) return { text: t('status.unknown'), cls: 'muted-pill' };
    if (cat.active_job && ['pending', 'running'].includes(cat.active_job.status)) {
      return { text: `${cat.active_job.action} (${cat.active_job.progress || 0}%)`, cls: 'warn' };
    }
    if (!cat.installed) return { text: t('status.notInstalled'), cls: 'muted-pill' };
    if (cat.process && cat.process.running) return { text: t('status.running'), cls: 'ok' };
    return { text: t('status.stopped'), cls: 'warn' };
  }

  function statusDotClass(cls) {
    if (cls === 'ok') return 'ok';
    if (cls === 'warn') return 'warn';
    if (cls === 'err') return 'err';
    return 'idle';
  }

  function renderConnection() {
    const conn = (overview && overview.connection) || {};
    $('serverUrlInput').value = conn.server_url || '';
    $('publicUrlInput').value = conn.public_url || '';
    $('accessTokenInput').value = '';
    $('accessTokenInput').placeholder = conn.has_access_token
      ? t('conn.tokenSetPlaceholder')
      : t('conn.tokenEmptyPlaceholder');

    if (overview && overview.connected) {
      $('connMsg').textContent = '';
    } else if (conn.server_url) {
      $('connMsg').textContent = (overview && overview.error) || '';
    } else {
      $('connMsg').textContent = '';
    }

    $('migrateLegacyBtn').classList.toggle('hidden', !(overview && overview.has_legacy_okww_bindings));
    renderManagerUpdate();
  }

  function getGameTransportMode(cat) {
    const raw = cat && cat.instance && cat.instance.transport_mode;
    const mode = String(raw || 'browser').trim().toLowerCase();
    return mode === 'native' ? 'native' : 'browser';
  }

  function renderNativeSidecarBadge() {
    const badge = $('nativeSidecarBadge');
    if (!badge) return;
    const connected = Boolean(overview && overview.connected);
    const nativeSt = overview && overview.native_status && typeof overview.native_status === 'object'
      ? overview.native_status
      : null;
    if (!connected || !nativeSt) {
      badge.classList.add('hidden');
      return;
    }
    badge.classList.remove('hidden');
    if (nativeSt.available === false) {
      badge.className = 'pill warn';
      badge.textContent = t('store.sidecarUnavailable');
    } else if (nativeSt.running) {
      badge.className = 'pill ok';
      badge.textContent = t('store.sidecarRunning');
    } else {
      badge.className = 'pill info';
      badge.textContent = t('store.sidecarReady');
    }
  }

  function setStoreTransportMsg(msg, kind) {
    const el = $('storeTransportMsg');
    if (!el) return;
    const text = String(msg || '').trim();
    el.textContent = text;
    el.className = 'muted inline-msg' + (kind ? ' ' + kind : '') + (text ? '' : ' hidden');
  }

  function updateTransportControls(cat) {
    const box = $('storeTransportBox');
    const sel = $('storeTransportSelect');
    const saveBtn = $('saveTransportBtn');
    const dirtyBadge = $('storeTransportDirtyBadge');
    const warnEl = $('storeTransportWarn');
    const pillEl = $('storeGameTransportPill');
    if (!box || !sel) return;

    const connected = Boolean(overview && overview.connected);
    if (!cat || !cat.spec || !connected) {
      box.classList.add('hidden');
      if (pillEl) pillEl.classList.add('hidden');
      return;
    }

    box.classList.remove('hidden');
    const installed = Boolean(cat.installed);
    const busy = Boolean(cat.active_job && ['pending', 'running'].includes(cat.active_job.status));
    const savedMode = getGameTransportMode(cat);
    const selectedMode = sel.value === 'native' ? 'native' : 'browser';

    if (pillEl) {
      pillEl.classList.toggle('hidden', !installed);
      if (installed) {
        pillEl.className = savedMode === 'native' ? 'pill info' : 'pill muted-pill';
        pillEl.textContent = savedMode === 'native'
          ? t('store.transportNativeShort')
          : t('store.transportBrowserShort');
      }
    }

    sel.disabled = busy || transportSaving;

    if (saveBtn) {
      if (installed) {
        saveBtn.classList.remove('hidden');
        const dirty = selectedMode !== savedMode;
        saveBtn.disabled = busy || transportSaving || !dirty;
        saveBtn.textContent = transportSaving ? t('store.savingTransport') : t('store.saveTransport');
        saveBtn.classList.toggle('is-dirty', dirty && !busy && !transportSaving);
        if (dirtyBadge) {
          dirtyBadge.classList.toggle('hidden', !dirty || transportSaving);
        }
      } else {
        saveBtn.classList.add('hidden');
        if (dirtyBadge) dirtyBadge.classList.add('hidden');
      }
    }

    if (warnEl) {
      const nativeSt = overview && overview.native_status && typeof overview.native_status === 'object'
        ? overview.native_status
        : null;
      const sidecarUnavailable = Boolean(selectedMode === 'native' && nativeSt && nativeSt.available === false);
      warnEl.textContent = sidecarUnavailable ? t('store.sidecarUnavailableWarn') : '';
      warnEl.classList.toggle('hidden', !sidecarUnavailable);
    }
  }

  function renderStoreDropdown() {
    renderNativeSidecarBadge();
    const sel = $('storeGameSelect');
    const prev = activeSchedGameId || sel.value;
    sel.replaceChildren();
    const entries = getSwitcherEntries();

    if (!entries.length) {
      const opt = document.createElement('option');
      opt.value = '';
      opt.textContent = overview && overview.connected ? t('store.empty') : t('store.needConnect');
      sel.appendChild(opt);
      activeSchedGameId = '';
      $('storeGameMeta').classList.add('hidden');
      if ($('storeEmptyHint')) {
        $('storeEmptyHint').textContent = overview && overview.connected ? t('store.empty') : t('store.needConnect');
        $('storeEmptyHint').classList.remove('hidden');
      }
      updateStoreButtons(null);
      updateTransportControls(null);
      renderGameSwitcher();
      return;
    }

    entries.forEach((item) => {
      const spec = item.spec || {};
      const st = statusLabelForGame(item);
      const modeSuffix = item.installed && getGameTransportMode(item) === 'native'
        ? ` · ${t('store.transportNativeShort')}`
        : '';
      const opt = document.createElement('option');
      opt.value = spec.id;
      opt.textContent = `${spec.game_name || spec.name} (${spec.id}) — [${st.text}${modeSuffix}]`;
      sel.appendChild(opt);
    });

    if (prev && entries.some((c) => c.spec && c.spec.id === prev)) {
      sel.value = prev;
    } else if (entries[0].spec && entries[0].spec.id) {
      sel.value = entries[0].spec.id;
    }
    onStoreGameSelected(true);
  }

  function getSwitcherEntries() {
    const catalog = ((overview && overview.catalog) || []).filter((item) => item && item.spec && item.spec.id);
    const entries = catalog.slice();
    const seen = new Set(entries.map((item) => String(item.spec.id)));
    ((overview && overview.schedules) || []).forEach((s) => {
      if (!s || !s.game_id || seen.has(s.game_id)) return;
      seen.add(s.game_id);
      entries.push({
        spec: {
          id: s.game_id,
          name: String(s.game_id).toUpperCase(),
          game_name: s.display_name || s.game_id,
          description: '',
          tags: [],
        },
      });
    });
    return entries;
  }

  function gameGlyph(spec) {
    const gid = String((spec && spec.id) || '');
    if (GAME_THEMES[gid]) return GAME_THEMES[gid].glyph;
    const label = String((spec && (spec.game_name || spec.name)) || gid || '?');
    return label.slice(0, 1);
  }

  function renderGameSwitcher() {
    const host = $('gameSwitcher');
    if (!host) return;
    host.replaceChildren();
    const entries = getSwitcherEntries();
    if (!entries.length) {
      host.appendChild(createEl('p', 'muted switcher-empty', overview && overview.connected ? t('store.empty') : t('store.needConnect')));
      return;
    }
    entries.forEach((item) => {
      const spec = item.spec || {};
      const gid = String(spec.id || '');
      const st = statusLabelForGame(item);
      const names = gameNames(spec);
      const schedule = getScheduleItem(gid);
      const trigger = String((schedule && schedule.trigger) || gid);
      const installed = Boolean(item && item.installed);
      const running = Boolean(installed && item.process && item.process.running);
      const busy = Boolean(item && item.active_job && ['pending', 'running'].includes(item.active_job.status));
      const canToggle = Boolean(overview && overview.connected && installed && !busy);
      const hasLogo = Boolean(GAME_LOGOS_PRESENT[gid]);

      const card = document.createElement('div');
      card.className = 'game-card art-' + gid + (gid === activeSchedGameId ? ' is-active' : '');
      card.tabIndex = 0;
      setAttr(card, 'role', 'tab');
      setAttr(card, 'aria-selected', gid === activeSchedGameId ? 'true' : 'false');
      card.onclick = () => selectGame(gid);
      card.onkeydown = (ev) => {
        if (ev && (ev.key === 'Enter' || ev.key === ' ') && typeof ev.preventDefault === 'function') {
          ev.preventDefault();
          selectGame(gid);
        }
      };

      const art = createEl('span', 'game-card-art art-' + gid + (hasLogo ? ' has-logo' : ''));
      if (!hasLogo) art.appendChild(createEl('span', 'game-card-glyph', gameGlyph(spec)));
      const power = document.createElement('button');
      power.type = 'button';
      power.className = 'game-switch' + (running ? ' is-on' : '') + (canToggle ? '' : ' is-disabled');
      power.disabled = !canToggle;
      power.title = running ? t('store.stop') : t('store.start');
      setAttr(power, 'role', 'switch');
      setAttr(power, 'aria-checked', running ? 'true' : 'false');
      setAttr(power, 'aria-label', `${running ? t('store.stop') : t('store.start')} ${names.zh}`);
      power.onclick = (ev) => toggleGamePower(gid, running, ev);
      const track = createEl('span', 'game-switch-track');
      track.appendChild(createEl('span', 'game-switch-thumb'));
      power.appendChild(track);

      const text = createEl('div', 'game-card-text');
      text.appendChild(createEl('strong', 'game-card-name', names.zh));
      text.appendChild(createEl('span', 'game-card-en', names.en));
      const meta = createEl('div', 'game-card-meta');
      meta.appendChild(createEl('span', 'game-card-code', trigger));
      const status = createEl('span', 'game-card-status');
      status.appendChild(createEl('span', 'status-dot ' + statusDotClass(st.cls)));
      status.appendChild(createEl('span', '', st.text));
      meta.appendChild(status);
      text.appendChild(meta);
      card.append(art, text, power);
      host.appendChild(card);
    });
  }

  async function selectGame(gid) {
    if (!gid || gid === activeSchedGameId) return;
    if (schedDirty && activeSchedGameId) {
      if (!(await confirmDialog(t('sched.confirmDiscard')))) return;
    }
    const sel = $('storeGameSelect');
    if (sel) sel.value = gid;
    onStoreGameSelected(true);
  }

  // 首页的「全部游戏调度概览」点游戏 → 切到「游戏控制台」并选中它
  function openGameInConsole(gid) {
    if (!gid) return;
    if (activePage !== 'console') setActivePage('console');
    if (gid !== activeSchedGameId) selectGame(gid);
  }

  async function toggleGamePower(gid, running, ev) {
    if (ev && typeof ev.stopPropagation === 'function') ev.stopPropagation();
    if (!gid) return;
    if (gid !== activeSchedGameId) {
      if (schedDirty && activeSchedGameId) {
        if (!(await confirmDialog(t('sched.confirmDiscard')))) return;
      }
      const sel = $('storeGameSelect');
      if (sel) sel.value = gid;
      onStoreGameSelected(true);
    }
    await runGameAction(running ? 'stop' : 'start', gid);
  }

  function updateStoreButtons(cat) {
    const hasCat = Boolean(cat && overview && overview.connected);
    const installed = Boolean(hasCat && cat.installed);
    const busy = Boolean(hasCat && cat.active_job && ['pending', 'running'].includes(cat.active_job.status));

    // 没安装只给「安装游戏」，安装了只给「更新游戏」——两个按钮不同时出现
    const installBtn = $('installGameBtn');
    if (installBtn) {
      installBtn.classList.toggle('hidden', installed);
      installBtn.disabled = !hasCat || busy;
    }
    const updateBtn = $('updateGameBtn');
    if (updateBtn) {
      updateBtn.classList.toggle('hidden', !installed);
      updateBtn.disabled = busy;
    }
    $('restartGameBtn').disabled = !installed || busy;
    $('uninstallGameBtn').disabled = !installed || busy;
  }

  function gameUpdateCacheKey(gid, cat, spec) {
    const inst = (cat && cat.instance) || {};
    const repo = String(inst.repo_url || (spec && spec.default_repo_url) || '').trim();
    const branch = String(inst.branch || (spec && spec.default_branch) || 'main').trim();
    const commit = String(inst.commit_sha || '').trim();
    return `${gid}|${repo}|${branch}|${commit}`;
  }

  function setGameUpdateStatus(text, highlight) {
    const statusEl = $('gameUpdateStatus');
    if (statusEl) {
      statusEl.textContent = text || '';
      statusEl.className = 'muted inline-msg game-update-status' + (highlight ? ' is-update' : '');
    }
    const updateBtn = $('updateGameBtn');
    if (updateBtn) updateBtn.className = 'btn ' + (highlight ? 'primary' : 'secondary');
  }

  function applyGameUpdateCheck(gid, key) {
    if (gid !== activeSchedGameId) return;
    const entry = gameUpdateChecks.get(key);
    if (!entry || entry.status === 'loading') {
      setGameUpdateStatus(t('store.updateCheckLoading'), false);
      return;
    }
    if (entry.status === 'available') {
      setGameUpdateStatus(
        t('store.updateAvailable', {
          current: shortSha(entry.currentSha) || '-',
          remote: shortSha(entry.remoteSha) || '-',
        }),
        true
      );
      return;
    }
    if (entry.status === 'latest') {
      setGameUpdateStatus(t('store.updateLatest'), false);
      return;
    }
    setGameUpdateStatus(t('store.updateUnknown'), false);
  }

  function ensureGameUpdateCheck(gid, cat, spec) {
    if (!cat || !cat.installed) {
      setGameUpdateStatus('', false);
      return;
    }
    const key = gameUpdateCacheKey(gid, cat, spec);
    if (gameUpdateChecks.has(key)) {
      applyGameUpdateCheck(gid, key);
      return;
    }
    gameUpdateChecks.set(key, { status: 'loading' });
    applyGameUpdateCheck(gid, key);
    api(`/games/${encodeURIComponent(gid)}/update/check`)
      .then((data) => {
        const result = data && typeof data === 'object' ? data : {};
        const entry = { status: 'unknown', currentSha: '', remoteSha: '' };
        if (result.checkable === false || typeof result.update_available !== 'boolean') {
          entry.status = 'unknown';
        } else if (result.update_available) {
          entry.status = 'available';
          entry.currentSha = String(result.current_sha || '');
          entry.remoteSha = String(result.remote_sha || '');
        } else {
          entry.status = 'latest';
        }
        gameUpdateChecks.set(key, entry);
      })
      .catch(() => {
        gameUpdateChecks.set(key, { status: 'unknown' });
      })
      .finally(() => {
        if (activeSchedGameId === gid) applyGameUpdateCheck(gid, key);
      });
  }

  function onStoreGameSelected(forceReload) {
    const gid = $('storeGameSelect').value;
    const cat = getCatalogItem(gid);
    const entry = getSwitcherEntries().find((item) => item.spec && item.spec.id === gid) || null;
    if (gid && entry) activeSchedGameId = gid;
    syncActiveJobsFromOverview();
    updateStoreButtons(cat);
    renderGameSwitcher();
    renderOverviewTable();

    const heroCard = $('gameHeroCard');
    if (heroCard) {
      Object.keys(GAME_NAMES).forEach((g) => heroCard.classList.remove('art-' + g));
      if (gid) heroCard.classList.add('art-' + gid);
    }

    if (!entry || !entry.spec) {
      $('storeGameMeta').classList.add('hidden');
      if ($('storeGameNameEn')) $('storeGameNameEn').textContent = '-';
      if ($('storeGameTriggerPill')) $('storeGameTriggerPill').classList.add('hidden');
      if ($('storeGameStatePill')) $('storeGameStatePill').classList.add('hidden');
      if ($('storeEmptyHint')) {
        $('storeEmptyHint').textContent = overview && overview.connected ? t('store.empty') : t('store.needConnect');
        $('storeEmptyHint').classList.remove('hidden');
      }
      setStoreTransportMsg('', '');
      updateTransportControls(null);
      setGameUpdateStatus('', false);
      return;
    }
    const spec = entry.spec;
    const st = statusLabelForGame(cat);
    const names = gameNames(spec);
    const schedule = getScheduleItem(gid);
    const hasLogo = Boolean(GAME_LOGOS_PRESENT[gid]);

    $('storeGameMeta').classList.remove('hidden');
    if ($('storeEmptyHint')) $('storeEmptyHint').classList.add('hidden');
    $('storeGameName').textContent = names.zh;
    if ($('storeGameNameEn')) $('storeGameNameEn').textContent = names.en;
    const cover = $('storeGameCover');
    if (cover) {
      cover.className = 'hero-cover art-' + gid + (hasLogo ? ' has-logo' : '');
      cover.replaceChildren();
      if (!hasLogo) cover.appendChild(createEl('span', 'hero-cover-glyph', gameGlyph(spec)));
    }
    if ($('storeGameTriggerPill')) {
      $('storeGameTriggerPill').className = 'pill muted-pill';
      $('storeGameTriggerPill').textContent = String((schedule && schedule.trigger) || gid);
    }
    const statePill = $('storeGameStatePill');
    if (statePill) {
      statePill.classList.remove('hidden');
      statePill.className = 'pill ' + st.cls;
      statePill.textContent = st.text;
    }
    const descEl = $('storeGameDesc');
    if (descEl) {
      const desc = String(spec.description || '').replace(/\s+/g, ' ').trim();
      descEl.textContent = desc;
      descEl.title = '';
    }
    $('storeBranchInput').placeholder = spec.default_branch || 'main';

    const transportSel = $('storeTransportSelect');
    if (transportSel) {
      transportSel.value = cat && cat.installed ? getGameTransportMode(cat) : 'browser';
    }
    setStoreTransportMsg('', '');
    updateTransportControls(cat);
    ensureGameUpdateCheck(gid, cat, spec);

    const tagsEl = $('storeGameTags');
    tagsEl.replaceChildren();
    (spec.tags || []).forEach((tag) => {
      const span = document.createElement('span');
      span.className = 'tag';
      span.textContent = tag;
      tagsEl.appendChild(span);
    });

    loadScheduleForGame(gid, forceReload !== false);
  }

  function setSchedDirty(dirty) {
    schedDirty = Boolean(dirty);
    const badge = $('schedDirtyBadge');
    if (badge) badge.classList.toggle('hidden', !schedDirty);
    const btn = $('saveSchedBtn');
    if (btn) btn.classList.toggle('is-dirty', schedDirty);
  }

  function setSchedMsg(msg, kind) {
    const el = $('schedMsg');
    if (!el) return;
    el.textContent = msg || '';
    el.className = 'muted inline-msg' + (kind ? ' ' + kind : '');
  }

  function setSchedSaving(saving) {
    schedSaving = Boolean(saving);
    const label = saving ? t('sched.saving') : t('sched.save');
    const btn = $('saveSchedBtn');
    if (!btn) return;
    btn.disabled = schedSaving;
    btn.textContent = label;
  }

  function loadScheduleForGame(nextGid, forceReload) {
    if (!nextGid) return;
    if (!forceReload && schedDirty && activeSchedGameId && nextGid !== activeSchedGameId) {
      return;
    }
    activeSchedGameId = nextGid;
    const sched = getScheduleItem(nextGid);
    if (!sched) return;
    $('schedEnabledCheck').checked = Boolean(sched.auto_daily_enabled);
    $('schedTimeInput').value = sched.auto_daily_time || '05:00';
    $('schedTimeoutInput').value = String(sched.task_timeout_minutes || 30);
    if ($('schedQueueTimeoutInput')) {
      $('schedQueueTimeoutInput').value = String(sched.queue_timeout_minutes || 0);
    }
    $('schedTriggerInput').value = sched.trigger || nextGid;
    $('schedDefaultTasksInput').value = Array.isArray(sched.default_tasks) ? sched.default_tasks.join(', ') : '';
    setSchedDirty(false);
    setSchedMsg('', '');
  }

  function renderOverviewTable() {
    const grid = $('fleetGrid');
    if (!grid) return;
    grid.replaceChildren();
    const schedules = (overview && overview.schedules) || [];
    const stats = (overview && overview.binding_stats) || {};
    if (!schedules.length) {
      grid.appendChild(createEl('p', 'muted', t('overview.noGames')));
      return;
    }

    schedules.forEach((s) => {
      const gid = String(s.game_id || '');
      const cat = getCatalogItem(gid);
      const st = statusLabelForGame(cat);
      const b = stats[gid] || { users: 0, accounts: 0, auto_daily: 0 };
      const spec = (cat && cat.spec) || { id: gid, game_name: s.display_name || gid };
      const names = gameNames(spec);
      const hasLogo = Boolean(GAME_LOGOS_PRESENT[gid]);

      const item = createEl('div', 'fleet-item art-' + gid);
      item.tabIndex = 0;
      setAttr(item, 'role', 'button');
      setAttr(item, 'aria-label', names.zh);
      item.onclick = () => {
        openGameInConsole(gid);
      };
      item.onkeydown = (ev) => {
        if (ev && (ev.key === 'Enter' || ev.key === ' ') && typeof ev.preventDefault === 'function') {
          ev.preventDefault();
          openGameInConsole(gid);
        }
      };

      const top = createEl('div', 'fleet-top');
      const art = createEl('span', 'fleet-art art-' + gid + (hasLogo ? ' has-logo' : ''));
      if (!hasLogo) art.appendChild(createEl('span', 'fleet-art-glyph', gameGlyph(spec)));
      const nameBox = createEl('div', 'fleet-name');
      nameBox.appendChild(createEl('strong', '', names.zh));
      nameBox.appendChild(createEl('span', 'fleet-id', gid));
      const status = createEl('span', 'fleet-status');
      status.appendChild(createEl('span', 'status-dot ' + statusDotClass(st.cls)));
      status.appendChild(createEl('span', '', st.text));
      top.append(art, nameBox, status);

      let transportText = '-';
      if (cat && cat.installed) {
        const mode = getGameTransportMode(cat);
        transportText = mode === 'native'
          ? t('store.transportNativeShort')
          : t('store.transportBrowserShort');
      }

      const metrics = createEl('div', 'fleet-metrics');
      const addMetric = (labelKey, value, extraClass) => {
        const box = createEl('div', 'fleet-metric' + (extraClass ? ' ' + extraClass : ''));
        box.appendChild(createEl('span', 'fleet-metric-label', t(labelKey)));
        box.appendChild(createEl('span', 'fleet-metric-value', value));
        metrics.appendChild(box);
      };
      const timeText = s.auto_daily_enabled
        ? s.auto_daily_time
        : `${s.auto_daily_time} (${t('sched.disabledShort')})`;
      addMetric('table.dailyTime', timeText || '-');
      addMetric('table.timeout', `${s.task_timeout_minutes} min`);
      addMetric('table.trigger', s.trigger || '-');
      addMetric('table.transport', transportText);
      addMetric('table.accounts', `${b.accounts} / ${b.auto_daily}`, 'fleet-metric-wide');

      item.append(top, metrics);
      grid.appendChild(item);
    });
  }

  function renderAccountGameFilterOptions() {
    const sel = $('accGameFilter');
    if (!sel) return;
    const prev = accFilterGameId || sel.value || '';
    sel.replaceChildren();

    const optAll = document.createElement('option');
    optAll.value = '';
    optAll.textContent = t('accounts.allGames');
    sel.appendChild(optAll);

    const seen = new Set();
    const schedules = (overview && overview.schedules) || [];
    schedules.forEach((s) => {
      if (!s || !s.game_id || seen.has(s.game_id)) return;
      seen.add(s.game_id);
      const opt = document.createElement('option');
      opt.value = s.game_id;
      opt.textContent = `${s.display_name || s.game_id} (${s.game_id})`;
      sel.appendChild(opt);
    });

    const accList = (accountsData && accountsData.accounts) || [];
    accList.forEach((a) => {
      if (!a || !a.game_id || seen.has(a.game_id)) return;
      seen.add(a.game_id);
      const opt = document.createElement('option');
      opt.value = a.game_id;
      opt.textContent = `${a.game_label || a.game_id} (${a.game_id})`;
      sel.appendChild(opt);
    });

    if (prev && seen.has(prev)) {
      sel.value = prev;
    } else {
      sel.value = '';
      accFilterGameId = '';
    }
  }

  function updateAccountFilterButtons() {
    const allBtn = $('accFilterAllBtn');
    const autoBtn = $('accFilterAutoBtn');
    if (allBtn) allBtn.classList.toggle('is-active', !accOnlyAutoDaily);
    if (autoBtn) autoBtn.classList.toggle('is-active', accOnlyAutoDaily);
  }

  function renderAccountsSection() {
    const data = accountsData || {
      accounts: [],
      orphan_subscriptions: [],
      total_accounts: 0,
      auto_daily_accounts: 0,
      total_subscriptions: 0,
    };

    const totalPill = $('accTotalPill');
    const autoPill = $('accAutoDailyPill');
    const subPill = $('accSubPill');
    if (totalPill) totalPill.textContent = t('accounts.summaryTotal', { count: data.total_accounts || 0 });
    if (autoPill) autoPill.textContent = t('accounts.summaryAutoDaily', { count: data.auto_daily_accounts || 0 });
    if (subPill) subPill.textContent = t('accounts.summarySubs', { count: data.total_subscriptions || 0 });

    const tbody = $('accountsTableBody');
    if (tbody) {
      tbody.replaceChildren();
      const q = accSearchText.trim().toLowerCase();
      const rows = (data.accounts || []).filter((item) => {
        if (!q) return true;
        const hay = [
          item.user_id || '',
          item.alias || '',
          item.account_tag || '',
          item.game_id || '',
          item.game_label || '',
        ]
          .join(' ')
          .toLowerCase();
        return hay.includes(q);
      });

      if (!rows.length) {
        const tr = document.createElement('tr');
        const td = document.createElement('td');
        td.colSpan = 6;
        td.className = 'empty-cell';
        td.textContent = t('accounts.empty');
        tr.appendChild(td);
        tbody.appendChild(tr);
      } else {
        rows.forEach((item) => {
          const tr = document.createElement('tr');

          // Game
          const tdGame = document.createElement('td');
          const gameStack = document.createElement('div');
          gameStack.className = 'cell-stack';
          const gameLabel = document.createElement('strong');
          gameLabel.textContent = item.game_label || item.game_id;
          const gameIdSub = document.createElement('span');
          gameIdSub.className = 'mono-sub';
          gameIdSub.textContent = item.game_id;
          gameStack.append(gameLabel, gameIdSub);
          tdGame.appendChild(gameStack);

          // User QQ
          const tdUser = document.createElement('td');
          tdUser.textContent = item.user_id || '-';

          // Alias (+ Default / Session Invalid badges + account_tag)
          const tdAlias = document.createElement('td');
          const aliasStack = document.createElement('div');
          aliasStack.className = 'cell-stack';
          const aliasLine = document.createElement('div');
          aliasLine.className = 'cell-inline';
          const aliasText = document.createElement('strong');
          aliasText.textContent = item.alias || '-';
          aliasLine.appendChild(aliasText);
          if (item.is_active) {
            const defPill = document.createElement('span');
            defPill.className = 'pill ok';
            defPill.textContent = t('accounts.defaultBadge');
            aliasLine.appendChild(defPill);
          }
          if (item.session_valid === false) {
            const invPill = document.createElement('span');
            invPill.className = 'pill warn';
            invPill.textContent = t('accounts.sessionInvalid');
            aliasLine.appendChild(invPill);
          }
          const tagSub = document.createElement('span');
          tagSub.className = 'mono-sub';
          tagSub.textContent = item.account_tag || '';
          aliasStack.append(aliasLine, tagSub);
          tdAlias.appendChild(aliasStack);

          // Auto-Daily status pill
          const tdDaily = document.createElement('td');
          const dailyStack = document.createElement('div');
          dailyStack.className = 'cell-stack';
          const dailyPill = document.createElement('span');
          dailyPill.className = 'pill ' + (item.auto_daily ? 'ok' : 'muted-pill');
          dailyPill.textContent = item.auto_daily ? t('accounts.autoDailyOn') : t('accounts.autoDailyOff');
          dailyStack.appendChild(dailyPill);
          if (item.auto_daily) {
            const subHint = document.createElement('span');
            subHint.className = 'muted';
            subHint.style.fontSize = '11px';
            subHint.textContent = item.subscribe_active ? t('accounts.subActive') : t('accounts.subMissing');
            dailyStack.appendChild(subHint);
          }
          tdDaily.appendChild(dailyStack);

          // Configured tasks
          const tdTasks = document.createElement('td');
          if (Array.isArray(item.tasks) && item.tasks.length) {
            const wrap = document.createElement('div');
            wrap.className = 'tags';
            item.tasks.forEach((taskName) => {
              const tagEl = document.createElement('span');
              tagEl.className = 'tag';
              tagEl.textContent = taskName;
              wrap.appendChild(tagEl);
            });
            tdTasks.appendChild(wrap);
          } else {
            const mutedTask = document.createElement('span');
            mutedTask.className = 'muted';
            mutedTask.textContent = t('accounts.tasksDefault');
            tdTasks.appendChild(mutedTask);
          }

          // Actions
          const tdActions = document.createElement('td');
          const actWrap = document.createElement('div');
          actWrap.className = 'cell-actions';

          const toggleBtn = document.createElement('button');
          toggleBtn.type = 'button';
          toggleBtn.className = 'btn btn-sm ' + (item.auto_daily ? 'secondary' : 'primary');
          toggleBtn.textContent = item.auto_daily ? t('accounts.btnDisableAuto') : t('accounts.btnEnableAuto');
          toggleBtn.disabled = accActionBusy || (!item.auto_daily && item.session_valid === false);
          toggleBtn.onclick = () => onToggleAccountAutoDaily(item, !item.auto_daily);

          const removeBtn = document.createElement('button');
          removeBtn.type = 'button';
          removeBtn.className = 'btn btn-sm danger';
          removeBtn.textContent = t('accounts.btnRemoveAccount');
          removeBtn.disabled = accActionBusy;
          removeBtn.onclick = () => onRemoveAccount(item);

          actWrap.append(toggleBtn, removeBtn);
          tdActions.appendChild(actWrap);

          tr.append(tdGame, tdUser, tdAlias, tdDaily, tdTasks, tdActions);
          tbody.appendChild(tr);
        });
      }
    }

    // Orphan subscriptions sub-table
    const orphanBox = $('orphanSubsBox');
    const orphanBody = $('orphanSubsTableBody');
    const orphanCountPill = $('orphanCountPill');
    const orphans = Array.isArray(data.orphan_subscriptions) ? data.orphan_subscriptions : [];

    if (orphanBox && orphanBody) {
      orphanBox.classList.toggle('hidden', orphans.length === 0);
      if (orphanCountPill) orphanCountPill.textContent = String(orphans.length);
      orphanBody.replaceChildren();
      orphans.forEach((sub) => {
        const tr = document.createElement('tr');

        const tdGame = document.createElement('td');
        tdGame.textContent = `${sub.game_label || sub.game_id} (${sub.game_id})`;

        const tdUser = document.createElement('td');
        tdUser.textContent = sub.user_id || '-';

        const tdTarget = document.createElement('td');
        const targetSpan = document.createElement('span');
        targetSpan.className = 'mono-sub';
        targetSpan.textContent = sub.account_tag || sub.task_name || '-';
        tdTarget.appendChild(targetSpan);

        const tdAct = document.createElement('td');
        const rmSubBtn = document.createElement('button');
        rmSubBtn.type = 'button';
        rmSubBtn.className = 'btn btn-sm danger';
        rmSubBtn.textContent = t('accounts.btnRemoveSub');
        rmSubBtn.disabled = accActionBusy;
        rmSubBtn.onclick = () => onRemoveSubscription(sub);
        tdAct.appendChild(rmSubBtn);

        tr.append(tdGame, tdUser, tdTarget, tdAct);
        orphanBody.appendChild(tr);
      });
    }
  }

  async function refreshAccounts() {
    try {
      const qs = new URLSearchParams();
      if (accFilterGameId) qs.set('game_id', accFilterGameId);
      if (accOnlyAutoDaily) qs.set('only_auto_daily', 'true');
      const suffix = qs.toString() ? `?${qs.toString()}` : '';
      accountsData = await api(`/accounts${suffix}`);
      renderAccountGameFilterOptions();
      updateAccountFilterButtons();
      renderAccountsSection();
    } catch (err) {
      showToast(err.message || 'Load accounts failed', true);
    }
  }

  async function onToggleAccountAutoDaily(item, nextEnabled) {
    if (accActionBusy) return;
    if (!nextEnabled) {
      const msg = t('accounts.confirmDisableAuto', {
        game: item.game_label || item.game_id,
        user: item.user_id,
        alias: item.alias,
      });
      if (!(await confirmDialog(msg))) return;
    }
    accActionBusy = true;
    renderAccountsSection();
    try {
      await api('/accounts/auto-daily', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          game_id: item.game_id,
          user_id: item.user_id,
          alias: item.alias,
          enabled: Boolean(nextEnabled),
        }),
      });
      showToast(
        `${item.game_label || item.game_id} · ${item.alias}: ${nextEnabled ? t('accounts.autoDailyOn') : t('accounts.autoDailyOff')}`,
        false
      );
      await Promise.all([refreshAccounts(), refreshOverviewOnly()]);
    } catch (err) {
      showToast(err.message || 'Update auto-daily failed', true);
    } finally {
      accActionBusy = false;
      renderAccountsSection();
    }
  }

  async function onRemoveAccount(item) {
    if (accActionBusy) return;
    const msg = t('accounts.confirmRemoveAccount', {
      game: item.game_label || item.game_id,
      user: item.user_id,
      alias: item.alias,
    });
    if (!(await confirmDialog(msg))) return;
    accActionBusy = true;
    renderAccountsSection();
    try {
      await api('/accounts/remove', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          game_id: item.game_id,
          user_id: item.user_id,
          alias: item.alias,
        }),
      });
      showToast(`${item.game_label || item.game_id} · ${item.alias}: ${t('accounts.btnRemoveAccount')}`, false);
      await Promise.all([refreshAccounts(), refreshOverviewOnly()]);
    } catch (err) {
      showToast(err.message || 'Remove account failed', true);
    } finally {
      accActionBusy = false;
      renderAccountsSection();
    }
  }

  async function onRemoveSubscription(sub) {
    if (accActionBusy) return;
    const msg = t('accounts.confirmRemoveSub', {
      game: sub.game_label || sub.game_id,
      user: sub.user_id,
    });
    if (!(await confirmDialog(msg))) return;
    accActionBusy = true;
    renderAccountsSection();
    try {
      await api('/subscriptions/remove', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          game_id: sub.game_id,
          user_id: sub.user_id,
        }),
      });
      showToast(`${sub.game_label || sub.game_id} · ${sub.user_id}: ${t('accounts.btnRemoveSub')}`, false);
      await Promise.all([refreshAccounts(), refreshOverviewOnly()]);
    } catch (err) {
      showToast(err.message || 'Remove subscription failed', true);
    } finally {
      accActionBusy = false;
      renderAccountsSection();
    }
  }

  async function refreshOverviewOnly() {
    try {
      overview = await api('/overview');
      renderConnection();
      renderStoreDropdown();
      renderOverviewTable();
      renderAccountGameFilterOptions();
      renderOverviewPage();
      renderManagerUpdateBanner();
      void maybeAutoCheckManagerUpdate();
    } catch (err) {
      showToast(err.message || 'Load failed', true);
    }
  }

  async function refreshOverview() {
    await Promise.all([refreshOverviewOnly(), refreshAccounts()]);
    if (activePage === 'queue') await loadQueue();
  }

  const PAGE_NAMES = ['home', 'console', 'accounts', 'queue', 'system'];

  function setActivePage(page) {
    const next = PAGE_NAMES.includes(page) ? page : 'home';
    activePage = next;
    const titleEl = $('pageTitle');
    const descEl = $('pageDesc');
    if (titleEl) {
      setAttr(titleEl, 'data-i18n', `page.${next}.title`);
      titleEl.textContent = t(`page.${next}.title`);
    }
    if (descEl) {
      setAttr(descEl, 'data-i18n', `page.${next}.desc`);
      descEl.textContent = t(`page.${next}.desc`);
    }
    document.querySelectorAll('.page-section').forEach((section) => {
      section.classList.toggle('hidden', section.getAttribute('data-page') !== next);
    });
    document.querySelectorAll('.nav-item').forEach((btn) => {
      const on = btn.getAttribute('data-page') === next;
      btn.classList.toggle('is-active', on);
      if (typeof btn.setAttribute === 'function') btn.setAttribute('aria-selected', on ? 'true' : 'false');
    });
    if (next === 'system' && !settingsLoaded) loadSettings();
    if (next === 'queue') loadQueue();
    if (typeof window.scrollTo === 'function') window.scrollTo(0, 0);
  }

  function setSettingsMsg(msg, kind) {
    const el = $('settingsMsg');
    if (!el) return;
    el.textContent = msg || '';
    el.className = 'muted inline-msg' + (kind ? ' ' + kind : '');
  }

  function applySettingsData(data) {
    if (!data || typeof data !== 'object') return;
    const setValue = (id, value) => {
      const el = $(id);
      if (el) el.value = value === undefined || value === null ? '' : String(value);
    };
    const setChecked = (id, value) => {
      const el = $(id);
      if (el) el.checked = Boolean(value);
    };
    setValue('setCgTrigger', data.CGTrigger);
    setValue('setLoginTtl', data.CGMLoginTTL);
    setChecked('setLoginQr', data.CGMLoginQR);
    setChecked('setGroupConfirm', data.CGMGroupLoginRequireConfirm);
    setValue('setConfigTtl', data.CGMConfigTTL);
    setValue('setHelpTheme', data.CGHelpTheme || '红黑');
    setValue('setPollInterval', data.CGMPollInterval);
    setValue('setRequestTimeout', data.CGMRequestTimeout);
  }

  async function loadSettings() {
    setSettingsMsg(t('settings.loading'), '');
    try {
      const data = await api('/settings');
      applySettingsData(data || {});
      settingsLoaded = true;
      setSettingsMsg('', '');
    } catch (err) {
      const msg = (err && err.message) || t('settings.loadFailed');
      setSettingsMsg(msg, 'err');
      showToast(msg, true);
    }
  }

  async function saveSettings() {
    if (settingsSaving) return;
    const numVal = (id) => {
      const el = $(id);
      const raw = el ? String(el.value || '').trim() : '';
      return raw === '' ? NaN : Number(raw);
    };
    const payload = {
      CGTrigger: String($('setCgTrigger').value || '').trim(),
      CGMLoginTTL: numVal('setLoginTtl'),
      CGMLoginQR: Boolean($('setLoginQr').checked),
      CGMGroupLoginRequireConfirm: Boolean($('setGroupConfirm').checked),
      CGMConfigTTL: numVal('setConfigTtl'),
      CGHelpTheme: String($('setHelpTheme').value || '红黑'),
      CGMPollInterval: numVal('setPollInterval'),
      CGMRequestTimeout: numVal('setRequestTimeout'),
    };
    const numericKeys = ['CGMLoginTTL', 'CGMConfigTTL', 'CGMPollInterval', 'CGMRequestTimeout'];
    if (numericKeys.some((key) => !Number.isFinite(payload[key]))) {
      const msg = t('settings.invalidNumber');
      setSettingsMsg(msg, 'err');
      showToast(msg, true);
      return;
    }
    settingsSaving = true;
    setSettingsMsg(t('settings.saving'), '');
    try {
      const data = await api('/settings', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      if (data && typeof data === 'object') applySettingsData(data);
      settingsLoaded = true;
      const okText = t('settings.saved');
      setSettingsMsg(okText, 'ok');
      showToast(okText, false);
    } catch (err) {
      const msg = (err && err.message) || t('settings.saveFailed');
      setSettingsMsg(msg, 'err');
      showToast(msg, true);
    } finally {
      settingsSaving = false;
    }
  }

  function createJobPanel(jobId) {
    const existing = jobPanels.get(jobId);
    if (existing) return existing;

    const panel = createEl('div', 'job-panel');
    const head = createEl('div', 'meta-title-row');
    const titleEl = createEl('strong', 'job-title', '任务执行中...');
    const progressTextEl = createEl('span', 'muted job-progress-text', '0%');
    head.appendChild(titleEl);
    head.appendChild(progressTextEl);
    const track = createEl('div', 'progress-track');
    const progressBarEl = createEl('div', 'progress-bar');
    progressBarEl.style.width = '0%';
    track.appendChild(progressBarEl);
    const logEl = createEl('pre', 'log-box', '');
    panel.appendChild(head);
    panel.appendChild(track);
    panel.appendChild(logEl);

    const list = $('jobList');
    if (list) {
      if (list.firstChild && typeof list.insertBefore === 'function') {
        list.insertBefore(panel, list.firstChild);
      } else {
        list.appendChild(panel);
      }
      list.classList.remove('hidden');
    }

    const refs = { panel, titleEl, progressTextEl, progressBarEl, logEl, inFlight: false };
    jobPanels.set(jobId, refs);
    return refs;
  }

  function syncActiveJobsFromOverview() {
    ((overview && overview.catalog) || []).forEach((item) => {
      const activeJob = item && item.active_job;
      if (activeJob && activeJob.job_id && ['pending', 'running'].includes(activeJob.status)) {
        startJobPolling(activeJob.job_id);
      }
    });
  }

  async function pollJobOnce(jobId) {
    const refs = jobPanels.get(jobId);
    if (!refs || refs.inFlight) return;
    refs.inFlight = true;
    try {
      const data = await api(`/jobs/${encodeURIComponent(jobId)}`);
      const job = data.job || {};
      const logs = data.logs || [];
      refs.titleEl.textContent = `[${job.game_id}] ${job.action} · ${job.stage || job.status}`;
      const pct = Math.max(0, Math.min(100, Number(job.progress || 0)));
      refs.progressTextEl.textContent = `${pct}% (${job.status})`;
      refs.progressBarEl.style.width = `${pct}%`;
      refs.logEl.textContent = logs.map((e) => `[${e.level || 'INFO'}] ${e.message || ''}`).join('\n');
      if (typeof refs.logEl.scrollHeight === 'number') refs.logEl.scrollTop = refs.logEl.scrollHeight;

      if (!['pending', 'running'].includes(job.status)) {
        finishedJobIds.add(jobId);
        pollingJobs.delete(jobId);
        syncJobTimer();
        showToast(
          job.status === 'succeeded'
            ? `${job.game_id} ${job.action} ${t('job.succeeded')}`
            : `${job.game_id} ${job.action} ${t('job.failed')}: ${job.error || ''}`,
          job.status !== 'succeeded'
        );
        await refreshOverview();
      }
    } catch (err) {
      finishedJobIds.add(jobId);
      pollingJobs.delete(jobId);
      syncJobTimer();
      refs.progressTextEl.textContent = (err && err.message) || t('job.failed');
    } finally {
      refs.inFlight = false;
    }
  }

  function startJobPolling(jobId) {
    if (!jobId || finishedJobIds.has(jobId) || pollingJobs.has(jobId)) return;
    createJobPanel(jobId);
    pollingJobs.add(jobId);
    void pollJobOnce(jobId);
    syncJobTimer();
  }

  function startMgrReconnectPolling(preUpdateSha, initialSawDisconnect) {
    stopMgrUpdateJobPolling();
    stopMgrReconnectPolling();
    mgrUpdateApplying = false;
    mgrReconnecting = true;
    renderManagerUpdate();

    const panel = $('mgrUpdateJobPanel');
    if (panel) panel.classList.remove('hidden');
    if ($('mgrUpdateJobTitle')) $('mgrUpdateJobTitle').textContent = t('mgrUpdate.restarting');
    if ($('mgrUpdateJobProgressText')) $('mgrUpdateJobProgressText').textContent = t('mgrUpdate.badgeRestarting');
    if ($('mgrUpdateJobProgressBar')) $('mgrUpdateJobProgressBar').style.width = '100%';
    setMgrUpdateMsg(t('mgrUpdate.restarting'), '');

    const maxAttempts = 45;
    let attempts = 0;
    let sawDisconnect = Boolean(initialSawDisconnect);

    async function probe() {
      if (!mgrReconnecting) return;
      attempts += 1;
      try {
        const st = await api('/manager/update');
        const newSha = String((st && st.current_sha) || '').trim();
        const shaChanged = Boolean(preUpdateSha && newSha && newSha !== preUpdateSha);
        if (sawDisconnect || shaChanged || attempts >= 3) {
          stopMgrReconnectPolling();
          const verLabel = (st && st.current_version ? `v${st.current_version}` : '')
            + (shortSha(newSha) ? ` (${shortSha(newSha)})` : '');
          const okMsg = t('mgrUpdate.reconnected', { version: verLabel.trim() || 'OK' });
          if ($('mgrUpdateJobTitle')) $('mgrUpdateJobTitle').textContent = okMsg;
          if ($('mgrUpdateJobProgressText')) $('mgrUpdateJobProgressText').textContent = `100% (${t('job.succeeded')})`;
          setMgrUpdateMsg(okMsg, 'ok');
          showToast(okMsg, false);
          await refreshOverview();
          return;
        }
      } catch (_) {
        sawDisconnect = true;
      }

      if (attempts >= maxAttempts) {
        stopMgrReconnectPolling();
        const timeoutMsg = t('mgrUpdate.reconnectTimeout');
        setMgrUpdateMsg(timeoutMsg, 'err');
        showToast(timeoutMsg, true);
        renderManagerUpdate();
        return;
      }

      const waitMsg = t('mgrUpdate.reconnecting', { attempt: attempts });
      if ($('mgrUpdateJobTitle')) $('mgrUpdateJobTitle').textContent = waitMsg;
      setMgrUpdateMsg(waitMsg, '');
      mgrReconnectTimer = setTimeout(probe, 2000);
    }

    mgrReconnectTimer = setTimeout(probe, sawDisconnect ? 1500 : 2500);
  }

  async function pollMgrUpdateJobOnce(jobId, preUpdateSha) {
    try {
      const data = await api(`/jobs/${encodeURIComponent(jobId)}`);
      const job = data.job || {};
      const logs = data.logs || [];
      $('mgrUpdateJobPanel').classList.remove('hidden');
      $('mgrUpdateJobTitle').textContent = `[CloudGameManager] ${job.stage || job.status || 'updating'}`;
      const pct = Math.max(0, Math.min(100, Number(job.progress || 0)));
      $('mgrUpdateJobProgressText').textContent = `${pct}% (${job.status || 'running'})`;
      $('mgrUpdateJobProgressBar').style.width = `${pct}%`;
      const logEl = $('mgrUpdateJobLogs');
      logEl.textContent = logs.map((e) => `[${e.level || 'INFO'}] ${e.message || ''}`).join('\n');
      logEl.scrollTop = logEl.scrollHeight;

      if (job.status === 'succeeded') {
        startMgrReconnectPolling(preUpdateSha, false);
        return;
      }
      if (job.status && !['pending', 'running'].includes(job.status)) {
        stopMgrUpdateJobPolling();
        mgrUpdateApplying = false;
        const failText = `CloudGameManager ${t('job.failed')}: ${job.error || job.status}`;
        setMgrUpdateMsg(failText, 'err');
        showToast(failText, true);
        await refreshOverview();
      }
    } catch (_) {
      // Connection dropped during/after self-update -> CloudGameManager is likely restarting
      startMgrReconnectPolling(preUpdateSha, true);
    }
  }

  function startMgrUpdateJobPolling(jobId, preUpdateSha) {
    stopMgrUpdateJobPolling();
    mgrActiveJobId = String(jobId || '');
    renderManagerUpdate();
    pollMgrUpdateJobOnce(jobId, preUpdateSha);
    mgrUpdateJobTimer = setInterval(() => pollMgrUpdateJobOnce(jobId, preUpdateSha), 2000);
  }

  async function runGameAction(action, gidOverride) {
    const gid = gidOverride || $('storeGameSelect').value;
    if (!gid) return;
    if (action === 'uninstall' && !(await confirmDialog(t('store.confirmUninstall', { game: gid })))) return;
    try {
      let data;
      if (action === 'uninstall') {
        data = await api(`/games/${encodeURIComponent(gid)}?keep_data=true`, { method: 'DELETE' });
      } else {
        const body = {};
        if (action === 'install') {
          const branch = $('storeBranchInput').value.trim();
          if (branch) body.branch = branch;
          const transportSel = $('storeTransportSelect');
          if (transportSel && transportSel.value) {
            body.transport_mode = transportSel.value;
          }
        }
        data = await api(`/games/${encodeURIComponent(gid)}/${action}`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body),
        });
      }
      if (data && data.job_id) {
        showToast(`${gid}: ${action} (${data.job_id})`, false);
        startJobPolling(data.job_id);
      } else {
        showToast(`${gid}: ${action} OK`, false);
        await refreshOverview();
      }
    } catch (err) {
      showToast(err.message || 'Action failed', true);
    }
  }


  function createEl(tag, className, text) {
    const el = document.createElement(tag);
    if (className) el.className = className;
    if (text !== undefined && text !== null) el.textContent = String(text);
    return el;
  }

  function queueParts(snap) {
    const s = snap && typeof snap === 'object' ? snap : {};
    let loginCurrent = s.login_current || null;
    let loginWaiting = Array.isArray(s.login_waiting) ? s.login_waiting : [];
    if (s.queues && typeof s.queues === 'object' && s.queues.login) {
      const lq = s.queues.login;
      if (!loginCurrent) loginCurrent = lq.current || null;
      if (!loginWaiting.length && Array.isArray(lq.waiting)) loginWaiting = lq.waiting;
    }
    return {
      current: s.current || null,
      waiting: Array.isArray(s.waiting) ? s.waiting : [],
      loginCurrent: loginCurrent || null,
      loginWaiting: loginWaiting,
    };
  }

  function queueKindLabel(kind) {
    const k = String(kind || '');
    if (k === 'login_session') return t('queue.kindLogin');
    if (k === 'single_task') return t('queue.kindSingle');
    if (k === 'run_tasks') return t('queue.kindRunTasks');
    return k || '-';
  }

  function queueItemText(item) {
    const row = item && typeof item === 'object' ? item : {};
    const requester = row.requester && typeof row.requester === 'object' ? row.requester : {};
    const gid = String(row.game_id || '');
    const sched = ((overview && overview.schedules) || []).find((s) => s && s.game_id === gid);
    const game = (sched && sched.display_name) || row.game_label || gid || '-';
    const alias = String(requester.alias || row.account_tag || '');
    const uid = String(requester.user_id || '');
    const parts = [`#${row.task_id !== undefined ? row.task_id : '-'}`, `[${game}]`, queueKindLabel(row.kind)];
    if (alias) parts.push(alias);
    if (uid) parts.push(`QQ ${uid}`);
    if (row.status) parts.push(`(${row.status})`);
    return parts.join(' ');
  }

  function renderOverviewPage() {
    const data = overview || {};
    const conn = data.connection || {};
    const catalog = Array.isArray(data.catalog) ? data.catalog : [];
    const stats = data.binding_stats || {};
    const connected = Boolean(data.connected);

    const connEl = $('ovConnState');
    if (connEl) {
      if (connected) {
        connEl.textContent = t('overview.connected');
        connEl.className = 'stat-value ok';
      } else if (conn.server_url) {
        connEl.textContent = t('overview.connectionError');
        connEl.className = 'stat-value err';
      } else {
        connEl.textContent = t('overview.unconfigured');
        connEl.className = 'stat-value';
      }
    }
    const mgrEl = $('ovManagerVersion');
    if (mgrEl) mgrEl.textContent = data.manager_version || '-';
    const installed = catalog.filter((item) => item && item.installed).length;
    const running = catalog.filter((item) => item && item.process && item.process.running).length;
    let accounts = 0;
    let autoDaily = 0;
    Object.values(stats).forEach((value) => {
      if (value && typeof value === 'object') {
        accounts += Number(value.accounts || 0);
        autoDaily += Number(value.auto_daily || 0);
      }
    });
    const setText = (id, text) => { const el = $(id); if (el) el.textContent = text; };
    setText('ovGamesInstalled', `${installed} / ${catalog.length}`);
    setText('ovRunningCount', String(running));
    setText('ovBoundAccounts', String(accounts));
    setText('ovAutoDailyAccounts', String(autoDaily));

    const parts = queueParts(data.queue || {});
    const summaryBits = [];
    if (parts.current) summaryBits.push(`${t('queue.current')}: ${queueItemText(parts.current)}`);
    else summaryBits.push(t('overview.queueEmpty'));
    if (parts.waiting.length) summaryBits.push(t('overview.queueWaiting', { count: parts.waiting.length }));
    if (parts.loginCurrent) summaryBits.push(`${t('queue.loginCurrent')}: ${queueItemText(parts.loginCurrent)}`);
    if (parts.loginWaiting.length) summaryBits.push(t('overview.loginWaiting', { count: parts.loginWaiting.length }));
    const summaryEl = $('ovQueueSummary');
    if (summaryEl) summaryEl.textContent = summaryBits.join(' · ');
  }

  function renderQueueCurrent(elId, item, emptyKey) {
    const el = $(elId);
    if (!el) return;
    el.replaceChildren();
    if (!item) {
      el.appendChild(createEl('span', 'muted', t(emptyKey)));
      return;
    }
    el.appendChild(createEl('span', 'queue-item-text', queueItemText(item)));
  }

  function renderQueueWaiting(hostId, items) {
    const host = $(hostId);
    if (!host) return;
    host.replaceChildren();
    if (!items || !items.length) {
      host.appendChild(createEl('p', 'muted', t('queue.emptyWaiting')));
      return;
    }
    const list = createEl('ul', 'queue-list');
    items.forEach((item) => {
      const li = createEl('li', 'queue-list-item');
      li.appendChild(createEl('span', 'queue-item-text', queueItemText(item)));
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'btn btn-sm danger';
      btn.textContent = t('queue.cancel');
      btn.onclick = () => queueAction('cancel_task', { task_id: item && item.task_id });
      li.appendChild(btn);
      list.appendChild(li);
    });
    host.appendChild(list);
  }

  function renderQueuePage() {
    const snap = queueData || (overview && overview.queue) || {};
    const parts = queueParts(snap);
    renderQueueCurrent('queueTaskCurrent', parts.current, 'queue.empty');
    renderQueueWaiting('queueTaskWaiting', parts.waiting);
    renderQueueCurrent('queueLoginCurrent', parts.loginCurrent, 'queue.empty');
    renderQueueWaiting('queueLoginWaiting', parts.loginWaiting);
  }

  async function loadQueue() {
    try {
      const snap = await api('/queue');
      queueData = snap && typeof snap === 'object' ? snap : {};
      renderQueuePage();
    } catch (err) {
      showToast((err && err.message) || t('queue.loadFailed'), true);
    }
  }

  async function queueAction(action, payload) {
    try {
      const data = await api('/queue/action', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(Object.assign({ action }, payload || {})),
      });
      if (data && typeof data === 'object') queueData = data;
      renderQueuePage();
      showToast(t('queue.actionDone'), false);
      await refreshOverviewOnly();
    } catch (err) {
      showToast((err && err.message) || t('queue.actionFailed'), true);
    }
  }

  function bindEvents() {
    $('reloadAllBtn').onclick = refreshOverview;
    document.querySelectorAll('.nav-item').forEach((btn) => {
      btn.onclick = () => setActivePage(btn.getAttribute('data-page'));
    });
    if ($('ovGoQueueBtn')) $('ovGoQueueBtn').onclick = () => setActivePage('queue');
    if ($('refreshQueueBtn')) $('refreshQueueBtn').onclick = loadQueue;
    if ($('queueStopTaskBtn')) $('queueStopTaskBtn').onclick = () => queueAction('stop_current', { pool: 'task' });
    if ($('queueClearTaskBtn')) {
      $('queueClearTaskBtn').onclick = async () => {
        if (await confirmDialog(t('queue.confirmClear'))) queueAction('clear_waiting', { pool: 'task' });
      };
    }
    if ($('queueStopLoginBtn')) $('queueStopLoginBtn').onclick = () => queueAction('stop_current', { pool: 'login' });
    if ($('queueClearLoginBtn')) {
      $('queueClearLoginBtn').onclick = async () => {
        if (await confirmDialog(t('queue.confirmClear'))) queueAction('clear_waiting', { pool: 'login' });
      };
    }
    if ($('saveSettingsBtn')) $('saveSettingsBtn').onclick = saveSettings;
    if ($('storeGameSelect')) $('storeGameSelect').onchange = () => onStoreGameSelected(true);

    ['schedEnabledCheck', 'schedTimeInput', 'schedTimeoutInput', 'schedQueueTimeoutInput', 'schedTriggerInput', 'schedDefaultTasksInput'].forEach(
      (id) => {
        const el = $(id);
        if (!el) return;
        const markDirty = () => {
          setSchedDirty(true);
          setSchedMsg('', '');
        };
        el.addEventListener('input', markDirty);
        el.addEventListener('change', markDirty);
      }
    );

    $('saveConnBtn').onclick = async () => {
      try {
        const body = {
          server_url: $('serverUrlInput').value.trim(),
          public_url: $('publicUrlInput').value.trim(),
        };
        const tok = $('accessTokenInput').value.trim();
        if (tok) body.access_token = tok;
        await api('/connection', {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body),
        });
        showToast(t('conn.saved'), false);
        await refreshOverview();
      } catch (err) {
        showToast(err.message || 'Save failed', true);
      }
    };

    $('testConnBtn').onclick = async () => {
      try {
        const res = await api('/connection/test', { method: 'POST' });
        showToast(`${t('conn.testOk')} (v${(res.health && res.health.version) || ''})`, false);
        await refreshOverview();
      } catch (err) {
        showToast(err.message || t('conn.testFail'), true);
      }
    };

    $('migrateLegacyBtn').onclick = async () => {
      try {
        const res = await api('/migrate-legacy-okww', { method: 'POST' });
        showToast(t('conn.migrated', { imported: res.imported || 0, skipped: res.skipped || 0 }), false);
        await refreshOverview();
      } catch (err) {
        showToast(err.message || 'Migrate failed', true);
      }
    };

    if ($('checkMgrUpdateBtn')) {
      $('checkMgrUpdateBtn').onclick = async () => {
        if (mgrUpdateChecking || mgrUpdateApplying || mgrReconnecting) return;
        mgrUpdateChecking = true;
        setMgrUpdateMsg(t('mgrUpdate.checking'), '');
        renderManagerUpdate();
        try {
          const data = await api('/manager/update/check', { method: 'POST' });
          if (overview) overview.manager_update = data;
          const msg = data && data.update_available
            ? t('mgrUpdate.checkFound', { sha: shortSha(data.remote_sha) || 'latest' })
            : t('mgrUpdate.checkLatest');
          setMgrUpdateMsg(msg, 'ok');
          showToast(msg, false);
        } catch (err) {
          const msg = (err && err.message) || t('mgrUpdate.checkFailed');
          setMgrUpdateMsg(msg, 'err');
          showToast(msg, true);
        } finally {
          mgrUpdateChecking = false;
          renderManagerUpdate();
        }
      };
    }

    if ($('mgrUpdateBannerGoBtn')) {
      $('mgrUpdateBannerGoBtn').onclick = () => {
        setActivePage('system');
        const box = $('mgrUpdateBox');
        if (box && typeof box.scrollIntoView === 'function') box.scrollIntoView({ behavior: 'smooth', block: 'start' });
        const applyBtn = $('applyMgrUpdateBtn');
        if (applyBtn && typeof applyBtn.focus === 'function') applyBtn.focus();
      };
    }

    if ($('mgrUpdateBannerDismissBtn')) {
      $('mgrUpdateBannerDismissBtn').onclick = () => {
        const st = overview && overview.manager_update;
        mgrBannerDismissedSha = String((st && st.remote_sha) || '').trim() || 'latest';
        renderManagerUpdateBanner();
      };
    }

    if ($('applyMgrUpdateBtn')) {
      $('applyMgrUpdateBtn').onclick = async () => {
        if (mgrUpdateChecking || mgrUpdateApplying || mgrReconnecting || mgrActiveJobId) return;
        if (!(await confirmDialog(t('mgrUpdate.confirmApply')))) return;
        const preSha = String((overview && overview.manager_update && overview.manager_update.current_sha) || '').trim();
        mgrUpdateApplying = true;
        setMgrUpdateMsg(t('mgrUpdate.applying'), '');
        renderManagerUpdate();
        try {
          const data = await api('/manager/update/apply', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ restart: true, force: false, update_webui: true }),
          });
          if (data && data.job_id) {
            const msg = t('mgrUpdate.applyStarted', { job: data.job_id });
            setMgrUpdateMsg(msg, '');
            showToast(msg, false);
            startMgrUpdateJobPolling(data.job_id, preSha);
          } else {
            startMgrReconnectPolling(preSha, false);
          }
        } catch (err) {
          mgrUpdateApplying = false;
          const msg = (err && err.message) || t('mgrUpdate.applyFailed');
          setMgrUpdateMsg(msg, 'err');
          showToast(msg, true);
          renderManagerUpdate();
        }
      };
    }

    $('installGameBtn').onclick = () => runGameAction('install');
    $('updateGameBtn').onclick = () => runGameAction('update');
    $('restartGameBtn').onclick = () => runGameAction('restart');
    $('uninstallGameBtn').onclick = () => runGameAction('uninstall');

    if ($('storeTransportSelect')) {
      $('storeTransportSelect').onchange = () => {
        const gid = $('storeGameSelect').value;
        setStoreTransportMsg('', '');
        updateTransportControls(getCatalogItem(gid));
      };
    }

    if ($('saveTransportBtn')) {
      $('saveTransportBtn').onclick = async () => {
        if (transportSaving) return;
        const gid = $('storeGameSelect').value;
        const cat = getCatalogItem(gid);
        if (!gid || !cat || !cat.installed) return;
        const nextMode = ($('storeTransportSelect') && $('storeTransportSelect').value === 'native')
          ? 'native'
          : 'browser';
        transportSaving = true;
        setStoreTransportMsg(t('store.savingTransport'), '');
        updateTransportControls(cat);
        try {
          const data = await api(`/games/${encodeURIComponent(gid)}/config`, {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ transport_mode: nextMode }),
          });
          const baseMsg = (data && data.manager_message)
            || t('store.transportSaved', { game: gid, mode: nextMode });
          const warnMsg = data && data.native_warning ? String(data.native_warning) : '';
          const fullMsg = warnMsg ? `${baseMsg} (${warnMsg})` : baseMsg;
          const msgKind = warnMsg ? 'warn' : 'ok';
          showToast(fullMsg, false);
          await refreshOverviewOnly();
          setStoreTransportMsg(fullMsg, msgKind);
        } catch (err) {
          const errText = (err && err.message) || t('store.transportSaveFailed');
          setStoreTransportMsg(errText, 'err');
          showToast(errText, true);
        } finally {
          transportSaving = false;
          updateTransportControls(getCatalogItem($('storeGameSelect').value));
        }
      };
    }

    async function saveSchedule() {
      if (schedSaving) return;
      const gid = activeSchedGameId || $('storeGameSelect').value;
      if (!gid) return;

      const rawTime = $('schedTimeInput').value.trim();
      const rawTimeout = $('schedTimeoutInput').value.trim();
      const timeoutVal = Number(rawTimeout);
      const rawQueueTimeout = $('schedQueueTimeoutInput') ? $('schedQueueTimeoutInput').value.trim() : '0';
      const queueTimeoutVal = rawQueueTimeout === '' ? 0 : Number(rawQueueTimeout);
      const triggerVal = $('schedTriggerInput').value.trim();
      const tasks = $('schedDefaultTasksInput').value
        .split(/[,，]/)
        .map((s) => s.trim())
        .filter(Boolean);

      if (!/^\d{1,2}:\d{2}$/.test(rawTime)) {
        const errText = t('sched.invalidTime');
        setSchedMsg(errText, 'err');
        showToast(errText, true);
        return;
      }
      if (!rawTimeout || !Number.isInteger(timeoutVal) || timeoutVal < 1 || timeoutVal > 180) {
        const errText = t('sched.invalidTimeout');
        setSchedMsg(errText, 'err');
        showToast(errText, true);
        return;
      }
      if (!Number.isInteger(queueTimeoutVal) || queueTimeoutVal < 0 || queueTimeoutVal > 180) {
        const errText = t('sched.invalidQueueTimeout');
        setSchedMsg(errText, 'err');
        showToast(errText, true);
        return;
      }
      if (!triggerVal) {
        const errText = t('sched.invalidTrigger');
        setSchedMsg(errText, 'err');
        showToast(errText, true);
        return;
      }
      if (!tasks.length) {
        const errText = t('sched.invalidTasks');
        setSchedMsg(errText, 'err');
        showToast(errText, true);
        return;
      }

      setSchedSaving(true);
      setSchedMsg(t('sched.saving'), '');
      try {
        await api(`/schedules/${encodeURIComponent(gid)}`, {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            auto_daily_enabled: $('schedEnabledCheck').checked,
            auto_daily_time: rawTime,
            task_timeout_minutes: timeoutVal,
            queue_timeout_minutes: queueTimeoutVal,
            trigger: triggerVal,
            default_tasks: tasks,
          }),
        });
        setSchedDirty(false);
        const okText = t('sched.saved', { game: gid });
        showToast(okText, false);
        await refreshOverview();
        setSchedMsg(okText, 'ok');
      } catch (err) {
        const errText = err.message || 'Save schedule failed';
        setSchedMsg(errText, 'err');
        showToast(errText, true);
      } finally {
        setSchedSaving(false);
      }
    }

    $('saveSchedBtn').onclick = saveSchedule;

    if ($('refreshAccountsBtn')) {
      $('refreshAccountsBtn').onclick = refreshAccounts;
    }
    if ($('accGameFilter')) {
      $('accGameFilter').onchange = () => {
        accFilterGameId = $('accGameFilter').value || '';
        refreshAccounts();
      };
    }
    if ($('accFilterAllBtn')) {
      $('accFilterAllBtn').onclick = () => {
        if (!accOnlyAutoDaily) return;
        accOnlyAutoDaily = false;
        updateAccountFilterButtons();
        refreshAccounts();
      };
    }
    if ($('accFilterAutoBtn')) {
      $('accFilterAutoBtn').onclick = () => {
        if (accOnlyAutoDaily) return;
        accOnlyAutoDaily = true;
        updateAccountFilterButtons();
        refreshAccounts();
      };
    }
    if ($('accSearchInput')) {
      $('accSearchInput').addEventListener('input', () => {
        accSearchText = $('accSearchInput').value || '';
        renderAccountsSection();
      });
    }
  }

  const readyPromise = sdk && sdk.ready ? sdk.ready : Promise.resolve();
  readyPromise.then(() => {
    applyI18n();
    bindEvents();
    setActivePage('home');
    refreshOverview();
  }).catch((err) => {
    const notice = document.createElement('p');
    notice.style.padding = '24px';
    notice.style.fontSize = '16px';
    notice.textContent = '视图初始化失败：' + String((err && err.message) || err);
    document.body.replaceChildren(notice);
  });
})();
