(function () {
  'use strict';

  const API_BASE = '/api/cloudgameuid/admin';
  const $ = (id) => document.getElementById(id);

  let overview = null;
  let accountsData = null;
  let activeJobTimer = null;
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

  function t(key, vars) {
    if (window.GsHubPlugin && typeof window.GsHubPlugin.t === 'function') {
      return window.GsHubPlugin.t(key, vars);
    }
    return key;
  }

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
  }

  function showToast(msg, isError) {
    const el = $('toast');
    el.textContent = msg;
    el.className = 'toast ' + (isError ? 'err' : 'ok');
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.add('hidden'), 4500);
  }

  async function api(path, opts) {
    return window.GsHubPlugin.api(API_BASE + path, opts);
  }

  function stopJobPolling() {
    if (activeJobTimer) {
      clearInterval(activeJobTimer);
      activeJobTimer = null;
    }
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
    const shaLabel = shortSha(st.remote_sha) || 'latest';
    const msg = t('mgrUpdate.autoCheckFound', { sha: shaLabel });
    setMgrUpdateMsg(t('mgrUpdate.checkFound', { sha: shaLabel }), 'ok');
    showToast(msg, false);
  }

  async function maybeAutoCheckManagerUpdate() {
    if (mgrAutoUpdateChecked || mgrUpdateChecking || mgrUpdateApplying || mgrReconnecting || mgrActiveJobId) {
      return;
    }
    if (!overview || !overview.connected || !overview.manager_update || typeof overview.manager_update !== 'object') {
      return;
    }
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
      if (overview && data && typeof data === 'object') {
        overview.manager_update = data;
      }
      notifyMgrUpdateIfAvailable(data);
    } catch (_) {
      // Silent on initial background check failure; still surface cached update notice if present
      notifyMgrUpdateIfAvailable(overview && overview.manager_update);
    } finally {
      mgrUpdateChecking = false;
      renderManagerUpdate();
    }
  }

  function renderManagerUpdate() {
    const box = $('mgrUpdateBox');
    if (!box) {
      renderManagerUpdateBanner();
      return;
    }
    const connected = Boolean(overview && overview.connected);
    const st = overview && overview.manager_update && typeof overview.manager_update === 'object'
      ? overview.manager_update
      : null;

    if (!connected && !mgrReconnecting && !mgrActiveJobId) {
      box.classList.add('hidden');
      renderManagerUpdateBanner();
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
    renderManagerUpdateBanner();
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

  function renderConnection() {
    const conn = (overview && overview.connection) || {};
    $('serverUrlInput').value = conn.server_url || '';
    $('publicUrlInput').value = conn.public_url || '';
    $('accessTokenInput').value = '';
    $('accessTokenInput').placeholder = conn.has_access_token
      ? t('conn.tokenSetPlaceholder')
      : t('conn.tokenEmptyPlaceholder');

    const badge = $('connBadge');
    if (overview && overview.connected) {
      badge.className = 'pill ok';
      badge.textContent = `CloudGameManager v${overview.manager_version || ''}`;
      $('connMsg').textContent = '';
    } else if (conn.server_url) {
      badge.className = 'pill err';
      badge.textContent = t('conn.disconnected');
      $('connMsg').textContent = (overview && overview.error) || '';
    } else {
      badge.className = 'pill muted-pill';
      badge.textContent = t('conn.unconfigured');
      $('connMsg').textContent = '';
    }

    $('migrateLegacyBtn').classList.toggle('hidden', !(overview && overview.has_legacy_okww_bindings));
    renderManagerUpdate();
  }

  function getGameTransportMode(cat) {
    const raw = (cat && cat.instance && cat.instance.transport_mode)
      || (cat && cat.spec && cat.spec.default_transport_mode);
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
      if (installed) {
        pillEl.classList.remove('hidden');
        pillEl.className = 'pill ' + (savedMode === 'native' ? 'info' : 'muted-pill');
        pillEl.textContent = savedMode === 'native'
          ? t('store.transportNativeShort')
          : t('store.transportBrowserShort');
      } else {
        pillEl.classList.add('hidden');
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
    const prev = sel.value;
    sel.replaceChildren();
    const catalog = (overview && overview.catalog) || [];

    if (!catalog.length) {
      const opt = document.createElement('option');
      opt.value = '';
      opt.textContent = overview && overview.connected ? t('store.empty') : t('store.needConnect');
      sel.appendChild(opt);
      $('storeStatusBadge').className = 'pill muted-pill';
      $('storeStatusBadge').textContent = '-';
      $('storeGameMeta').classList.add('hidden');
      updateStoreButtons(null);
      updateTransportControls(null);
      return;
    }

    catalog.forEach((item) => {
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

    if (prev && catalog.some((c) => c.spec && c.spec.id === prev)) {
      sel.value = prev;
    }
    onStoreGameSelected();
  }

  function updateStoreButtons(cat) {
    const hasCat = Boolean(cat && overview && overview.connected);
    const installed = Boolean(hasCat && cat.installed);
    const running = Boolean(installed && cat.process && cat.process.running);
    const busy = Boolean(hasCat && cat.active_job && ['pending', 'running'].includes(cat.active_job.status));

    $('installGameBtn').disabled = !hasCat || installed || busy;
    $('updateGameBtn').disabled = !installed || busy;
    $('startGameBtn').disabled = !installed || running || busy;
    $('stopGameBtn').disabled = !installed || !running || busy;
    $('restartGameBtn').disabled = !installed || busy;
    $('uninstallGameBtn').disabled = !installed || busy;
  }

  function onStoreGameSelected() {
    const gid = $('storeGameSelect').value;
    const cat = getCatalogItem(gid);
    updateStoreButtons(cat);

    if (!cat || !cat.spec) {
      $('storeGameMeta').classList.add('hidden');
      $('storeStatusBadge').className = 'pill muted-pill';
      $('storeStatusBadge').textContent = '-';
      setStoreTransportMsg('', '');
      updateTransportControls(null);
      return;
    }
    const spec = cat.spec;
    const st = statusLabelForGame(cat);
    $('storeStatusBadge').className = 'pill ' + st.cls;
    $('storeStatusBadge').textContent = st.text;

    $('storeGameMeta').classList.remove('hidden');
    $('storeGameName').textContent = `${spec.name} · ${spec.game_name}`;
    $('storeGameStatePill').className = 'pill ' + st.cls;
    $('storeGameStatePill').textContent = st.text;
    $('storeGameDesc').textContent = spec.description || '';
    $('storeBranchInput').placeholder = spec.default_branch || 'main';

    const transportSel = $('storeTransportSelect');
    if (transportSel) {
      transportSel.value = cat.installed ? getGameTransportMode(cat) : 'browser';
    }
    setStoreTransportMsg('', '');
    updateTransportControls(cat);

    const tagsEl = $('storeGameTags');
    tagsEl.replaceChildren();
    (spec.tags || []).forEach((tag) => {
      const span = document.createElement('span');
      span.className = 'tag';
      span.textContent = tag;
      tagsEl.appendChild(span);
    });

    if (cat.active_job && ['pending', 'running'].includes(cat.active_job.status)) {
      startJobPolling(cat.active_job.job_id);
    }
  }

  function setSchedDirty(dirty) {
    schedDirty = Boolean(dirty);
    const badge = $('schedDirtyBadge');
    if (badge) badge.classList.toggle('hidden', !schedDirty);
    [$('saveSchedBtn'), $('saveSchedBtnTop')].forEach((btn) => {
      if (btn) btn.classList.toggle('is-dirty', schedDirty);
    });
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
    [$('saveSchedBtn'), $('saveSchedBtnTop')].forEach((btn) => {
      if (!btn) return;
      btn.disabled = schedSaving;
      btn.textContent = label;
    });
  }

  function renderScheduleDropdown() {
    const sel = $('schedGameSelect');
    const prev = activeSchedGameId || sel.value;
    sel.replaceChildren();
    const schedules = (overview && overview.schedules) || [];
    schedules.forEach((s) => {
      const cat = getCatalogItem(s.game_id);
      const instTag = cat ? (cat.installed ? '✓' : '○') : '';
      const opt = document.createElement('option');
      opt.value = s.game_id;
      opt.textContent = `${instTag ? instTag + ' ' : ''}${s.display_name} (${s.game_id})`;
      sel.appendChild(opt);
    });
    if (prev && schedules.some((s) => s.game_id === prev)) {
      sel.value = prev;
    }
    onSchedGameSelected(true);
  }

  function onSchedGameSelected(forceReload) {
    const sel = $('schedGameSelect');
    const nextGid = sel.value;
    if (!forceReload && schedDirty && activeSchedGameId && nextGid !== activeSchedGameId) {
      if (!confirm(t('sched.confirmDiscard'))) {
        sel.value = activeSchedGameId;
        return;
      }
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
    renderOverviewTable();
  }

  function renderOverviewTable() {
    const tbody = $('overviewTableBody');
    tbody.replaceChildren();
    const schedules = (overview && overview.schedules) || [];
    const stats = (overview && overview.binding_stats) || {};
    schedules.forEach((s) => {
      const cat = getCatalogItem(s.game_id);
      const st = statusLabelForGame(cat);
      const b = stats[s.game_id] || { users: 0, accounts: 0, auto_daily: 0 };
      const tr = document.createElement('tr');
      tr.className = 'clickable-row' + (s.game_id === activeSchedGameId ? ' active-row' : '');
      tr.onclick = () => {
        if ($('schedGameSelect').value !== s.game_id) {
          $('schedGameSelect').value = s.game_id;
          onSchedGameSelected(false);
        }
      };

      const tdGame = document.createElement('td');
      tdGame.textContent = `${s.display_name} (${s.game_id})`;
      const tdSt = document.createElement('td');
      const pill = document.createElement('span');
      pill.className = 'pill ' + st.cls;
      pill.textContent = st.text;
      tdSt.appendChild(pill);

      const tdTransport = document.createElement('td');
      if (cat && cat.installed) {
        const mode = getGameTransportMode(cat);
        const modePill = document.createElement('span');
        modePill.className = 'pill ' + (mode === 'native' ? 'info' : 'muted-pill');
        modePill.textContent = mode === 'native'
          ? t('store.transportNativeShort')
          : t('store.transportBrowserShort');
        tdTransport.appendChild(modePill);
      } else {
        tdTransport.textContent = '-';
      }

      const tdTime = document.createElement('td');
      tdTime.textContent = s.auto_daily_enabled ? s.auto_daily_time : `${s.auto_daily_time} (${t('sched.disabledShort')})`;
      const tdTimeout = document.createElement('td');
      tdTimeout.textContent = `${s.task_timeout_minutes} min`;
      const tdTrig = document.createElement('td');
      tdTrig.textContent = s.trigger;
      const tdAcc = document.createElement('td');
      tdAcc.textContent = `${b.accounts} / ${b.auto_daily}`;

      tr.append(tdGame, tdSt, tdTransport, tdTime, tdTimeout, tdTrig, tdAcc);
      tbody.appendChild(tr);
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
      if (!confirm(msg)) return;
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
    if (!confirm(msg)) return;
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
    if (!confirm(msg)) return;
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
      renderScheduleDropdown();
      renderOverviewTable();
      renderAccountGameFilterOptions();
      if (!mgrAutoUpdateChecked) {
        void maybeAutoCheckManagerUpdate();
      }
    } catch (err) {
      showToast(err.message || 'Load failed', true);
    }
  }

  async function refreshOverview() {
    await Promise.all([refreshOverviewOnly(), refreshAccounts()]);
  }

  async function pollJobOnce(jobId) {
    try {
      const data = await api(`/jobs/${encodeURIComponent(jobId)}`);
      const job = data.job || {};
      const logs = data.logs || [];
      $('jobPanel').classList.remove('hidden');
      $('jobTitle').textContent = `[${job.game_id}] ${job.action} · ${job.stage || job.status}`;
      const pct = Math.max(0, Math.min(100, Number(job.progress || 0)));
      $('jobProgressText').textContent = `${pct}% (${job.status})`;
      $('jobProgressBar').style.width = `${pct}%`;
      const logEl = $('jobLogs');
      logEl.textContent = logs.map((e) => `[${e.level || 'INFO'}] ${e.message || ''}`).join('\n');
      logEl.scrollTop = logEl.scrollHeight;

      if (!['pending', 'running'].includes(job.status)) {
        stopJobPolling();
        showToast(
          job.status === 'succeeded'
            ? `${job.game_id} ${job.action} ${t('job.succeeded')}`
            : `${job.game_id} ${job.action} ${t('job.failed')}: ${job.error || ''}`,
          job.status !== 'succeeded'
        );
        await refreshOverview();
      }
    } catch (err) {
      stopJobPolling();
    }
  }

  function startJobPolling(jobId) {
    stopJobPolling();
    pollJobOnce(jobId);
    activeJobTimer = setInterval(() => pollJobOnce(jobId), 2000);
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

  async function runGameAction(action) {
    const gid = $('storeGameSelect').value;
    if (!gid) return;
    if (action === 'uninstall' && !confirm(t('store.confirmUninstall', { game: gid }))) return;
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

  function bindEvents() {
    $('reloadAllBtn').onclick = refreshOverview;
    $('storeGameSelect').onchange = onStoreGameSelected;
    $('schedGameSelect').onchange = () => onSchedGameSelected(false);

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

    if ($('mgrUpdateBannerGoBtn')) {
      $('mgrUpdateBannerGoBtn').onclick = () => {
        const box = $('mgrUpdateBox');
        if (box && typeof box.scrollIntoView === 'function') {
          box.scrollIntoView({ behavior: 'smooth', block: 'center' });
        }
        const applyBtn = $('applyMgrUpdateBtn');
        if (applyBtn && typeof applyBtn.focus === 'function' && !applyBtn.disabled) {
          applyBtn.focus();
        }
      };
    }

    if ($('mgrUpdateBannerDismissBtn')) {
      $('mgrUpdateBannerDismissBtn').onclick = () => {
        const st = overview && overview.manager_update;
        mgrBannerDismissedSha = String((st && st.remote_sha) || '').trim() || 'latest';
        renderManagerUpdateBanner();
      };
    }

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

    if ($('applyMgrUpdateBtn')) {
      $('applyMgrUpdateBtn').onclick = async () => {
        if (mgrUpdateChecking || mgrUpdateApplying || mgrReconnecting || mgrActiveJobId) return;
        if (!confirm(t('mgrUpdate.confirmApply'))) return;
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
    $('startGameBtn').onclick = () => runGameAction('start');
    $('stopGameBtn').onclick = () => runGameAction('stop');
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
      const gid = $('schedGameSelect').value;
      if (!gid) return;

      const rawTime = $('schedTimeInput').value.trim();
      const rawTimeout = $('schedTimeoutInput').value.trim();
      const timeoutVal = Number(rawTimeout);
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
      const rawQueueTimeout = $('schedQueueTimeoutInput') ? $('schedQueueTimeoutInput').value.trim() : '0';
      const queueTimeoutVal = rawQueueTimeout === '' ? 0 : Number(rawQueueTimeout);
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
    if ($('saveSchedBtnTop')) $('saveSchedBtnTop').onclick = saveSchedule;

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

  window.GsHubPlugin.ready.then(() => {
    applyI18n();
    bindEvents();
    refreshOverview();
  });
})();
