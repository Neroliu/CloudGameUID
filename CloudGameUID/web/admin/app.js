(function () {
  'use strict';

  // 该页面运行在 gsuid_core WebConsole 的插件页容器中，由 GsHubPlugin SDK 提供
  // i18n（locales/<locale>.json）、接口代理（sdk.api）与就绪信号（sdk.ready）。
  const API_BASE = '/api/cloudgameuid/admin';
  const sdk = window.GsHubPlugin || null;

  function showSdkMissingNotice() {
    const tip = document.createElement('p');
    tip.style.padding = '24px';
    tip.style.fontSize = '16px';
    tip.textContent = '未检测到 GsHubPlugin SDK，请从 GsCore WebConsole 的「云游戏管理控制台」插件页打开本页面。';
    if (document.body && typeof document.body.replaceChildren === 'function') {
      document.body.replaceChildren(tip);
    } else if (document.body) {
      document.body.appendChild(tip);
    }
  }

  if (!sdk) {
    showSdkMissingNotice();
    return;
  }

  function resolveLocale() {
    let raw = '';
    try {
      raw = sdk.locale;
      if (!raw && typeof sdk.getLocale === 'function') raw = sdk.getLocale();
    } catch (_) {
      raw = '';
    }
    const value = String(raw || '').trim();
    return value || 'zh-CN';
  }

  let LOCALE = resolveLocale();

  function t(key, vars) {
    if (typeof sdk.t === 'function') {
      try {
        const out = sdk.t(key, vars);
        if (out !== undefined && out !== null && out !== key) return String(out);
      } catch (_) {
        // SDK 翻译失败时回落到 key 本身，保证页面仍可渲染
      }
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

  function isEnglishLocale() {
    return String(LOCALE || '').toLowerCase().startsWith('en');
  }

  function gameDisplay(spec) {
    const names = gameNames(spec);
    return isEnglishLocale() ? names.en : names.zh;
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
  let mgrSettingsLoaded = false;
  let mgrSettingsSaving = false;
  let queueData = null;
  let queueElapsedTimer = null;
  let pageAutoTimer = null;
  let pageAutoBusy = false;
  let overviewRenderSignature = '';
  let queueRenderSignature = '';
  let browserRenderSignature = '';
  let accountsRenderSignature = '';
  let browserStatusData = null;
  let browserProfilesData = [];
  let browserLoadError = '';
  let shotPool = 'task';
  let autoShotTimer = null;
  let autoShotEnabled = false;
  let autoShotIntervalSec = 3;
  let selectedLogChannel = 'all';
  let logChannelsList = ['manager', 'browser', 'native', 'queue'];
  let logJobsMeta = {};
  let logsAutoTimer = null;
  let gameAdvConfigSaving = false;
  let selectedGameId = '';
  let connDirty = false;
  let activeTransportGameId = '';
  let activeAdvGameId = '';
  let advConfigDirty = false;
  let schedFormDisabled = false;
  let accSearchTimer = null;
  let accountsSeq = 0;
  let overviewSeq = 0;
  let queueSeq = 0;
  let browserSeq = 0;
  let logsSeq = 0;
  let queueElapsedCache = [];
  const MAX_JOB_PANELS = 10;
  const MAX_FINISHED_JOB_IDS = 100;
  const MAX_GAME_UPDATE_CHECKS = 30;
  const BASE_LOG_CHANNELS = ['manager', 'browser', 'native', 'queue'];
  // C8：「全部」日志参与拉取的通道上限。每通道各发一次 /logs/recent 请求，
  // 通道数过多时请求数线性增长、刷新开销过大，故设上限 24（基础 4 个 + 最多 20 个 game:*/job:*）。
  const MAX_ALL_LOG_CHANNELS = 24;

  function isPageHidden() {
    return typeof document !== 'undefined' && Boolean(document.hidden);
  }

  function applyI18n() {
    document.title = t('title');
    if (document.documentElement) document.documentElement.lang = LOCALE;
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
    const options = Object.assign({}, opts || {});
    const method = String(options.method || 'GET').toUpperCase();
    if (method !== 'GET') {
      const headers = Object.assign({}, options.headers || {});
      const hasContentType = Object.keys(headers).some((name) => name.toLowerCase() === 'content-type');
      if (!hasContentType) headers['Content-Type'] = 'application/json';
      options.headers = headers;
    }
    return sdk.api(API_BASE + String(path || ''), options);
  }

  // 插件页可能运行在受限 iframe 里（window.confirm 易被静默拦截），这里统一用页内对话框代替。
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
          if (isPageHidden()) return;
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
    const rollbackBtn = $('rollbackMgrUpdateBtn');
    const restartBtn = $('restartMgrBtn');
    if (checkBtn) {
      checkBtn.disabled = !connected || mgrUpdateChecking || isUpdating || mgrReconnecting;
      checkBtn.textContent = mgrUpdateChecking ? t('mgrUpdate.checking') : t('mgrUpdate.check');
    }
    if (applyBtn) {
      applyBtn.disabled = !connected || mgrUpdateChecking || isUpdating || mgrReconnecting;
      applyBtn.textContent = (isUpdating || mgrReconnecting) ? t('mgrUpdate.applying') : t('mgrUpdate.apply');
      applyBtn.classList.toggle('is-dirty', Boolean(info.update_available && !isUpdating && !mgrReconnecting));
    }
    if (rollbackBtn) {
      const canRollback = Boolean(info.rollback_available || info.running_from_overlay);
      rollbackBtn.classList.toggle('hidden', !canRollback);
      rollbackBtn.disabled = !connected || mgrUpdateChecking || isUpdating || mgrReconnecting;
    }
    if (restartBtn) {
      restartBtn.disabled = !connected || isUpdating || mgrReconnecting;
    }

  }

  // O12：状态变化 → 启动轮询收敛到数据刷新入口，render 函数不再有副作用
  function syncManagerUpdatePolling() {
    if (mgrActiveJobId || mgrReconnecting) return;
    const st = overview && overview.manager_update && typeof overview.manager_update === 'object'
      ? overview.manager_update
      : null;
    const activeJob = st && st.active_job && ['pending', 'running'].includes(st.active_job.status)
      ? st.active_job
      : null;
    if (activeJob && activeJob.job_id) {
      startMgrUpdateJobPolling(activeJob.job_id, String(st.current_sha || ''));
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

  function isConnFormFocused() {
    if (typeof document === 'undefined') return false;
    const ae = document.activeElement;
    return Boolean(ae && ['serverUrlInput', 'publicUrlInput', 'accessTokenInput'].includes(ae.id));
  }

  function renderConnection() {
    const conn = (overview && overview.connection) || {};
    // C1：刷新只更新展示区；连接表单有未保存修改或正在编辑时不回填，避免覆盖用户输入
    if (!connDirty && !isConnFormFocused()) {
      const serverEl = $('serverUrlInput');
      const publicEl = $('publicUrlInput');
      if (serverEl && serverEl.value !== (conn.server_url || '')) serverEl.value = conn.server_url || '';
      if (publicEl && publicEl.value !== (conn.public_url || '')) publicEl.value = conn.public_url || '';
    }
    // 访问令牌只在初始化 / 保存成功时由调用方清空，刷新路径不得触碰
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
    if ($('migrateLegacyBtn')) {
      $('migrateLegacyBtn').classList.toggle('hidden', !(overview && overview.has_legacy_okww_bindings));
    }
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
    const dirtyBadge = $('storeTransportDirtyHint');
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
      // GsCore 版保留「浏览器模式 / 原生协议」常驻徽标（与既有测试与运维习惯一致）
      pillEl.classList.toggle('hidden', !installed);
      if (installed) {
        pillEl.className = 'hero-transport';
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
    const prev = selectedGameId || activeSchedGameId || sel.value;
    sel.replaceChildren();
    const entries = getSwitcherEntries();

    if (!entries.length) {
      const opt = document.createElement('option');
      opt.value = '';
      opt.textContent = overview && overview.connected ? t('store.empty') : t('store.needConnect');
      sel.appendChild(opt);
      selectedGameId = '';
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
    // 刷新路径不强制回填表单（C1）
    onStoreGameSelected(false);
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

  // 复用的下拉框填充器：与商店下拉保持一致的游戏列表与顺序（页面内多个 <select> 共用）
  function syncGameSelectOptions(selectId) {
    const sel = $(selectId);
    if (!sel) return;
    const prev = sel.value;
    const entries = getSwitcherEntries().filter((entry) => entry && entry.spec && entry.spec.id);
    sel.replaceChildren();
    entries.forEach((entry) => {
      const opt = document.createElement('option');
      opt.value = entry.spec.id;
      opt.textContent = `${gameDisplay(entry.spec)} (${entry.spec.id})`;
      sel.appendChild(opt);
    });
    if (prev && entries.some((entry) => entry.spec.id === prev)) sel.value = prev;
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
      card.className = 'game-card art-' + gid + (gid === selectedGameId ? ' is-active' : '');
      card.tabIndex = 0;
      setAttr(card, 'role', 'tab');
      setAttr(card, 'aria-selected', gid === selectedGameId ? 'true' : 'false');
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
      setAttr(power, 'aria-label', `${running ? t('store.stop') : t('store.start')} ${gameDisplay(spec)}`);
      power.onclick = (ev) => toggleGamePower(gid, running, ev);
      const track = createEl('span', 'game-switch-track');
      track.appendChild(createEl('span', 'game-switch-thumb'));
      power.appendChild(track);

      const text = createEl('div', 'game-card-text');
      text.appendChild(createEl('strong', 'game-card-name', gameDisplay(spec)));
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
    if (!gid || gid === selectedGameId) return;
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
    if (gid !== selectedGameId) selectGame(gid);
  }

  async function toggleGamePower(gid, running, ev) {
    if (ev && typeof ev.stopPropagation === 'function') ev.stopPropagation();
    if (!gid) return;
    if (gid !== selectedGameId) {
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
    const reinstallBtn = $('reinstallGameBtn');
    if (reinstallBtn) {
      reinstallBtn.classList.toggle('hidden', !installed);
      reinstallBtn.disabled = !installed || busy;
    }
    const keepWrap = $('uninstallKeepDataWrap');
    if (keepWrap) {
      keepWrap.classList.toggle('hidden', !installed);
    }
    $('restartGameBtn').disabled = !installed || busy;
    $('uninstallGameBtn').disabled = !installed || busy;
  }

  function isAdvConfigFocused() {
    if (typeof document === 'undefined') return false;
    const ae = document.activeElement;
    return Boolean(
      ae &&
        [
          'gameCfgPortInput',
          'gameCfgBrowserModeSelect',
          'gameCfgRepoInput',
          'gameCfgBranchInput',
          'gameCfgAutoStartCheck',
          'gameCfgAutoRestartCheck',
          'gameCfgAutoWakeCheck',
          'gameCfgExtraEnvInput',
        ].includes(ae.id)
    );
  }

  function populateGameAdvConfig(cat, forceFill) {
    const box = $('storeAdvConfigBox');
    if (!box) return;
    const inst = cat && cat.installed && cat.instance ? cat.instance : null;
    if (!inst) {
      // C1：catalog 暂缺（如连接闪断）时只隐藏表单，不清 activeAdvGameId / advConfigDirty，
      // 否则重连后会用服务端值覆盖尚未保存的草稿
      box.classList.add('hidden');
      return;
    }
    box.classList.remove('hidden');
    if ($('storeAdvConfigMeta')) {
      const sha = shortSha(inst.commit_sha || '');
      $('storeAdvConfigMeta').textContent = `:${inst.port || '-'} · ${inst.branch || 'main'}${sha ? ' · ' + sha : ''}`;
    }
    const gid = String((cat.spec && cat.spec.id) || '');
    const sameGame = activeAdvGameId === gid;
    // C1：同一游戏刷新时，有未保存修改或正在编辑则跳过回填
    if (!forceFill && sameGame && (advConfigDirty || isAdvConfigFocused())) return;
    if ($('gameCfgPortInput')) $('gameCfgPortInput').value = String(inst.port || '');
    if ($('gameCfgBrowserModeSelect')) $('gameCfgBrowserModeSelect').value = inst.browser_mode || 'cdp';
    if ($('gameCfgRepoInput')) $('gameCfgRepoInput').value = inst.repo_url || (cat.spec && cat.spec.default_repo_url) || '';
    if ($('gameCfgBranchInput')) $('gameCfgBranchInput').value = inst.branch || (cat.spec && cat.spec.default_branch) || 'main';
    if ($('gameCfgAutoStartCheck')) $('gameCfgAutoStartCheck').checked = Boolean(inst.auto_start);
    if ($('gameCfgAutoRestartCheck')) $('gameCfgAutoRestartCheck').checked = Boolean(inst.auto_restart);
    if ($('gameCfgAutoWakeCheck')) $('gameCfgAutoWakeCheck').checked = inst.auto_wake !== false;
    if ($('gameCfgExtraEnvInput')) {
      const envObj = inst.extra_env && typeof inst.extra_env === 'object' ? inst.extra_env : {};
      $('gameCfgExtraEnvInput').value = Object.entries(envObj).map(([k, v]) => `${k}=${v}`).join('\n');
    }
    activeAdvGameId = gid;
    advConfigDirty = false;
    if ($('gameAdvConfigMsg')) $('gameAdvConfigMsg').textContent = '';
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
    if (gid !== selectedGameId) return;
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
    // C20：只保留最近 MAX_GAME_UPDATE_CHECKS 项，避免 Map 无限增长
    if (gameUpdateChecks.size >= MAX_GAME_UPDATE_CHECKS) {
      const oldest = gameUpdateChecks.keys().next().value;
      if (oldest !== undefined) gameUpdateChecks.delete(oldest);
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
        if (selectedGameId === gid) applyGameUpdateCheck(gid, key);
      });
  }

  function onStoreGameSelected(forceReload) {
    const gid = $('storeGameSelect').value;
    const cat = getCatalogItem(gid);
    const entry = getSwitcherEntries().find((item) => item.spec && item.spec.id === gid) || null;
    const gameChanged = gid !== selectedGameId;
    if (gid && entry) selectedGameId = gid;
    syncActiveJobsFromOverview();
    updateStoreButtons(cat);
    renderGameSwitcher();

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
      activeSchedGameId = '';
      clearScheduleForm();
      setSchedFormDisabled(true);
      setSchedMsg('', '');
      return;
    }
    const spec = entry.spec;
    const st = statusLabelForGame(cat);
    const names = gameNames(spec);
    const schedule = getScheduleItem(gid);
    const hasLogo = Boolean(GAME_LOGOS_PRESENT[gid]);

    $('storeGameMeta').classList.remove('hidden');
    if ($('storeEmptyHint')) $('storeEmptyHint').classList.add('hidden');
    $('storeGameName').textContent = gameDisplay(spec);
    if ($('storeGameNameEn')) $('storeGameNameEn').textContent = names.en;
    const cover = $('storeGameCover');
    if (cover) {
      cover.className = 'hero-cover art-' + gid + (hasLogo ? ' has-logo' : '');
      cover.replaceChildren();
      if (!hasLogo) cover.appendChild(createEl('span', 'hero-cover-glyph', gameGlyph(spec)));
    }
    if ($('storeGameTriggerPill')) {
      $('storeGameTriggerPill').className = 'hero-trigger mono-sub';
      $('storeGameTriggerPill').textContent = String((schedule && schedule.trigger) || gid);
    }
    const statePill = $('storeGameStatePill');
    if (statePill) {
      statePill.classList.remove('hidden');
      statePill.className = 'hero-state ' + st.cls;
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
      const savedMode = cat && cat.installed ? getGameTransportMode(cat) : 'browser';
      const curSel = transportSel.value === 'native' ? 'native' : 'browser';
      const sameTransportGame = activeTransportGameId === gid;
      // C1：同一游戏刷新且用户改过传输模式（未保存）时保留选择，不覆盖
      if (!sameTransportGame || curSel === savedMode) transportSel.value = savedMode;
      activeTransportGameId = gid;
    }
    if (gameChanged) setStoreTransportMsg('', '');
    updateTransportControls(cat);
    populateGameAdvConfig(cat, forceReload === true || gameChanged);
    ensureGameUpdateCheck(gid, cat, spec);

    const tagsEl = $('storeGameTags');
    tagsEl.replaceChildren();
    (spec.tags || []).forEach((tag) => {
      const span = document.createElement('span');
      span.className = 'tag';
      span.textContent = tag;
      tagsEl.appendChild(span);
    });

    loadScheduleForGame(gid, forceReload === true || gameChanged);
  }

  const SCHED_FIELD_IDS = [
    'schedEnabledCheck',
    'schedTimeInput',
    'schedTimeoutInput',
    'schedQueueTimeoutInput',
    'schedTriggerInput',
    'schedDefaultTasksInput',
  ];

  function setSchedDirty(dirty) {
    schedDirty = Boolean(dirty);
    const hint = $('schedDirtyHint');
    if (hint) hint.classList.toggle('hidden', !schedDirty);
    const btn = $('saveSchedBtn');
    if (btn) btn.classList.toggle('is-dirty', schedDirty);
  }

  function setSchedMsg(msg, kind) {
    const el = $('schedMsg');
    if (!el) return;
    el.textContent = msg || '';
    el.className = 'muted inline-msg' + (kind ? ' ' + kind : '');
  }

  function setSchedFormDisabled(disabled) {
    schedFormDisabled = Boolean(disabled);
    SCHED_FIELD_IDS.forEach((id) => {
      const el = $(id);
      if (el) el.disabled = schedFormDisabled;
    });
    const btn = $('saveSchedBtn');
    if (btn) btn.disabled = schedFormDisabled || schedSaving;
  }

  function setSchedSaving(saving) {
    schedSaving = Boolean(saving);
    const label = saving ? t('sched.saving') : t('sched.save');
    const btn = $('saveSchedBtn');
    if (!btn) return;
    btn.disabled = schedSaving || schedFormDisabled;
    btn.textContent = label;
  }

  function clearScheduleForm() {
    if ($('schedEnabledCheck')) $('schedEnabledCheck').checked = false;
    if ($('schedTimeInput')) $('schedTimeInput').value = '05:00';
    if ($('schedTimeoutInput')) $('schedTimeoutInput').value = '30';
    if ($('schedQueueTimeoutInput')) $('schedQueueTimeoutInput').value = '0';
    if ($('schedTriggerInput')) $('schedTriggerInput').value = '';
    if ($('schedDefaultTasksInput')) $('schedDefaultTasksInput').value = '';
  }

  function isScheduleFormFocused() {
    if (typeof document === 'undefined') return false;
    const ae = document.activeElement;
    return Boolean(ae && SCHED_FIELD_IDS.includes(ae.id));
  }

  function fillScheduleForm(sched, nextGid) {
    $('schedEnabledCheck').checked = Boolean(sched.auto_daily_enabled);
    $('schedTimeInput').value = sched.auto_daily_time || '05:00';
    $('schedTimeoutInput').value = String(sched.task_timeout_minutes || 30);
    if ($('schedQueueTimeoutInput')) {
      $('schedQueueTimeoutInput').value = String(sched.queue_timeout_minutes || 0);
    }
    $('schedTriggerInput').value = sched.trigger || nextGid;
    $('schedDefaultTasksInput').value = Array.isArray(sched.default_tasks) ? sched.default_tasks.join(', ') : '';
  }

  function loadScheduleForGame(nextGid, forceReload) {
    if (!nextGid) return;
    const sched = getScheduleItem(nextGid);
    const sameGame = nextGid === activeSchedGameId;
    // C1：刷新同一游戏时，有未保存修改或正在编辑则跳过回填
    if (sameGame && !forceReload && (schedDirty || isScheduleFormFocused())) return;
    if (!forceReload && schedDirty && !sameGame) return;
    // C2：目标游戏没有调度项时先清空并禁用，绝不保留上一个游戏的值
    if (!sched) {
      activeSchedGameId = '';
      clearScheduleForm();
      setSchedFormDisabled(true);
      if (forceReload) setSchedDirty(false);
      setSchedMsg(t('sched.missing'), 'warn');
      return;
    }
    activeSchedGameId = nextGid;
    setSchedFormDisabled(false);
    fillScheduleForm(sched, nextGid);
    // setSchedDirty(false) 只由切换游戏 / 保存成功触发（C1）
    if (forceReload) setSchedDirty(false);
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
      setAttr(item, 'aria-label', gameDisplay(spec));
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
      nameBox.appendChild(createEl('strong', '', gameDisplay(spec)));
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
            aliasLine.appendChild(createEl('span', 'cell-note ok', t('accounts.defaultBadge')));
          }
          if (item.session_valid === false) {
            aliasLine.appendChild(createEl('span', 'cell-note warn', t('accounts.sessionInvalid')));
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
          const dailyState = createEl('span', 'cell-note ' + (item.auto_daily ? 'ok' : 'muted'), item.auto_daily ? t('accounts.autoDailyOn') : t('accounts.autoDailyOff'));
          dailyStack.appendChild(dailyState);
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

  async function refreshAccounts(options) {
    const opts = options && typeof options === 'object' ? options : {};
    const seq = ++accountsSeq;
    try {
      const qs = new URLSearchParams();
      if (accFilterGameId) qs.set('game_id', accFilterGameId);
      if (accOnlyAutoDaily) qs.set('only_auto_daily', 'true');
      const suffix = qs.toString() ? `?${qs.toString()}` : '';
      const data = await api(`/accounts${suffix}`);
      if (seq !== accountsSeq) return;
      const sig = JSON.stringify(data);
      if (opts.onlyIfChanged && sig === accountsRenderSignature) return;
      accountsData = data;
      accountsRenderSignature = sig;
      renderAccountGameFilterOptions();
      updateAccountFilterButtons();
      renderAccountsSection();
    } catch (err) {
      if (seq !== accountsSeq) return;
      if (!opts.silent) showToast((err && err.message) || t('errors.loadAccounts'), true);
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
      accountsSeq += 1;
      await Promise.all([refreshAccounts(), refreshOverviewOnly()]);
    } catch (err) {
      showToast((err && err.message) || t('errors.updateAutoDaily'), true);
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
        body: JSON.stringify({
          game_id: item.game_id,
          user_id: item.user_id,
          alias: item.alias,
        }),
      });
      showToast(`${item.game_label || item.game_id} · ${item.alias}: ${t('accounts.btnRemoveAccount')}`, false);
      accountsSeq += 1;
      await Promise.all([refreshAccounts(), refreshOverviewOnly()]);
    } catch (err) {
      showToast((err && err.message) || t('errors.removeAccount'), true);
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
        body: JSON.stringify({
          game_id: sub.game_id,
          user_id: sub.user_id,
        }),
      });
      showToast(`${sub.game_label || sub.game_id} · ${sub.user_id}: ${t('accounts.btnRemoveSub')}`, false);
      accountsSeq += 1;
      await Promise.all([refreshAccounts(), refreshOverviewOnly()]);
    } catch (err) {
      showToast((err && err.message) || t('errors.removeSubscription'), true);
    } finally {
      accActionBusy = false;
      renderAccountsSection();
    }
  }

  // C6：只对渲染真正依赖的稳定字段签名，排除 CPU/RAM、时间戳、任务进度等动态字段
  function overviewSignature(data) {
    if (!data || typeof data !== 'object') return '';
    const catalog = Array.isArray(data.catalog) ? data.catalog.map((item) => ({
      id: (item.spec && item.spec.id) || '',
      installed: Boolean(item.installed),
      running: Boolean(item.process && item.process.running),
      active: item.active_job ? `${item.active_job.job_id || ''}:${item.active_job.status || ''}:${item.active_job.action || ''}` : '',
      transport: (item.instance && item.instance.transport_mode) || '',
      port: (item.instance && item.instance.port) || '',
      branch: (item.instance && item.instance.branch) || '',
      commit: (item.instance && item.instance.commit_sha) || '',
    })) : [];
    const queue = queueParts(data.queue || {});
    const mu = data.manager_update && typeof data.manager_update === 'object' ? data.manager_update : null;
    const ns = data.native_status && typeof data.native_status === 'object' ? data.native_status : null;
    const sys = data.system_info && typeof data.system_info === 'object' ? data.system_info : null;
    return JSON.stringify({
      connected: Boolean(data.connected),
      error: data.error || '',
      manager_version: data.manager_version || '',
      connection: {
        server_url: (data.connection && data.connection.server_url) || '',
        public_url: (data.connection && data.connection.public_url) || '',
        has_access_token: Boolean(data.connection && data.connection.has_access_token),
      },
      catalog,
      schedules: Array.isArray(data.schedules) ? data.schedules : [],
      binding_stats: data.binding_stats || {},
      queue: {
        current: queue.current ? `${queue.current.task_id}:${queue.current.status}` : '',
        waiting: queue.waiting.length,
        loginCurrent: queue.loginCurrent ? `${queue.loginCurrent.task_id}:${queue.loginCurrent.status}` : '',
        loginWaiting: queue.loginWaiting.length,
      },
      manager_update: mu ? {
        update_available: Boolean(mu.update_available),
        remote_sha: mu.remote_sha || '',
        current_sha: mu.current_sha || '',
        current_version: mu.current_version || '',
        active: mu.active_job ? `${mu.active_job.job_id}:${mu.active_job.status}` : '',
        rollback_available: Boolean(mu.rollback_available),
        last_error: mu.last_error || '',
      } : null,
      native_status: ns ? {
        available: Boolean(ns.available),
        running: Boolean(ns.running),
        active_lease_count: Number(ns.active_lease_count || 0),
      } : null,
      system_info: sys ? {
        running_in_docker: Boolean(sys.running_in_docker),
        data_dir: sys.data_dir || '',
        tools: sys.tools || {},
      } : null,
    });
  }

  function renderOverviewDynamic() {
    const data = overview || {};
    const connected = Boolean(data.connected);
    const sys = data.system_info && typeof data.system_info === 'object' ? data.system_info : null;
    const strip = $('ovToolsStrip');
    if (!strip || strip.classList.contains('hidden') || !connected || !sys) return;
    const res = sys.resources || {};
    const envText = `${sys.running_in_docker ? 'Docker' : 'Host'} · CPU ${res.cpu_percent ?? 0}% · RAM ${res.memory_percent ?? 0}%`;
    if ($('ovEnvSummary')) $('ovEnvSummary').textContent = envText;
  }

  async function refreshOverviewOnly(options) {
    const opts = options && typeof options === 'object' ? options : {};
    const seq = ++overviewSeq;
    try {
      const data = await api('/overview');
      if (seq !== overviewSeq) return;
      const sig = overviewSignature(data);
      overview = data;
      if (opts.onlyIfChanged && sig === overviewRenderSignature) {
        renderOverviewDynamic();
        void maybeAutoCheckManagerUpdate();
        return;
      }
      overviewRenderSignature = sig;
      renderConnection();
      renderStoreDropdown();
      renderOverviewTable();
      renderAccountGameFilterOptions();
      renderOverviewPage();
      renderManagerUpdateBanner();
      syncManagerUpdatePolling();
      void maybeAutoCheckManagerUpdate();
    } catch (err) {
      if (seq !== overviewSeq) return;
      if (!opts.silent) showToast((err && err.message) || t('errors.loadOverview'), true);
    }
  }

  async function refreshOverview() {
    await Promise.all([refreshOverviewOnly(), refreshAccounts()]);
    if (activePage === 'queue') await loadQueue();
    if (activePage === 'browser') await loadBrowserPage();
    if (activePage === 'logs') await loadLogsPage();
    if (activePage === 'system') {
      renderProbeGameOptions();
      await loadManagerSettings();
    }
  }

  const PAGE_NAMES = ['home', 'console', 'accounts', 'queue', 'browser', 'logs', 'system'];

  function stopAuxTimers() {
    if (autoShotTimer) {
      clearTimeout(autoShotTimer);
      autoShotTimer = null;
    }
    if (logsAutoTimer) {
      clearInterval(logsAutoTimer);
      logsAutoTimer = null;
    }
    if (queueElapsedTimer) {
      clearInterval(queueElapsedTimer);
      queueElapsedTimer = null;
    }
  }

  async function autoRefreshActivePage() {
    if (pageAutoBusy) return;
    if (isPageHidden()) return;
    const ae = typeof document !== 'undefined' ? document.activeElement : null;
    if (ae && ae.tagName && ['INPUT', 'TEXTAREA', 'SELECT'].includes(ae.tagName)) return;
    pageAutoBusy = true;
    const opts = { onlyIfChanged: true, silent: true };
    try {
      if (activePage === 'home') {
        await refreshOverviewOnly(opts);
      } else if (activePage === 'queue') {
        await loadQueue(opts);
      } else if (activePage === 'browser') {
        await loadBrowserPage(opts);
      } else if (activePage === 'accounts' && !accActionBusy) {
        await refreshAccounts(opts);
      }
    } catch (_) {
      // 自动刷新失败不打断页面
    } finally {
      pageAutoBusy = false;
    }
  }

  function startPageAutoTimer() {
    if (pageAutoTimer) clearInterval(pageAutoTimer);
    pageAutoTimer = setInterval(() => {
      void autoRefreshActivePage();
    }, 5000);
  }

  function setActivePage(page) {
    const next = PAGE_NAMES.includes(page) ? page : 'home';
    if (activePage !== next) stopAuxTimers();
    activePage = next;
    if (document.body) document.body.classList.toggle('logs-page-active', next === 'logs');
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
    if (next === 'system') {
      if (!settingsLoaded) loadSettings();
      if (!mgrSettingsLoaded) loadManagerSettings();
      renderProbeGameOptions();
    }
    if (next === 'accounts') {
      refreshAccounts();
    }
    if (next === 'queue') {
      syncGameSelectOptions('qSubmitGameSelect');
      loadQueue();
    }
    if (next === 'browser') {
      loadBrowserPage();
      if (autoShotEnabled) startAutoShotTimer();
    }
    if (next === 'logs') {
      loadLogsPage();
      if ($('logsAutoRefreshCheck') && $('logsAutoRefreshCheck').checked) startLogsAutoTimer();
    }
    if (typeof window.scrollTo === 'function') window.scrollTo(0, 0);
  }

  function setSubnav(containerSelector, attr, panelAttr, tab, values) {
    const next = values.includes(tab) ? tab : values[0];
    document.querySelectorAll(`${containerSelector} .subnav-item`).forEach((btn) => {
      const on = btn.getAttribute(attr) === next;
      btn.classList.toggle('is-active', on);
      if (typeof btn.setAttribute === 'function') btn.setAttribute('aria-selected', on ? 'true' : 'false');
    });
    document.querySelectorAll(`[${panelAttr}]`).forEach((panel) => {
      panel.classList.toggle('hidden', panel.getAttribute(panelAttr) !== next);
    });
  }

  function setSystemTab(tab) {
    const next = ['connection', 'manager', 'plugin', 'tools'].includes(tab) ? tab : 'connection';
    setSubnav('#systemSubnav', 'data-system-tab', 'data-system-panel', next, ['connection', 'manager', 'plugin', 'tools']);
    if (next === 'tools') {
      renderProbeGameOptions();
      if (!probeAutoRan) {
        probeAutoRan = true;
        runGatewayProbes();
      }
    }
  }

  function setSettingsMsg(msg, kind) {
    const el = $('settingsMsg');
    if (!el) return;
    el.textContent = msg || '';
    el.className = 'muted inline-msg' + (kind ? ' ' + kind : '');
  }

  function applySettingsData(data) {
    if (!data || typeof data !== 'object') return;
    const has = (key) => Object.prototype.hasOwnProperty.call(data, key);
    const setValue = (id, value) => {
      const el = $(id);
      if (el) el.value = value === undefined || value === null ? '' : String(value);
    };
    const setChecked = (id, value) => {
      const el = $(id);
      if (el) el.checked = Boolean(value);
    };
    if (has('CGTrigger')) setValue('setCgTrigger', data.CGTrigger);
    if (has('CGMLoginTTL')) setValue('setLoginTtl', data.CGMLoginTTL);
    if (has('CGMLoginQR')) setChecked('setLoginQr', data.CGMLoginQR);
    if (has('CGMGroupLoginRequireConfirm')) setChecked('setGroupConfirm', data.CGMGroupLoginRequireConfirm);
    if (has('CGMConfigTTL')) setValue('setConfigTtl', data.CGMConfigTTL);
    if (has('CGHelpTheme')) setValue('setHelpTheme', data.CGHelpTheme || '红黑');
    if (has('CGMPollInterval')) setValue('setPollInterval', data.CGMPollInterval);
    if (has('CGMRequestTimeout')) setValue('setRequestTimeout', data.CGMRequestTimeout);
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
    const head = createEl('div', 'meta-title-row job-head');
    head.setAttribute('role', 'button');
    head.setAttribute('tabindex', '0');
    head.setAttribute('aria-expanded', 'true');
    const chevron = createEl('span', 'job-chevron', '▾');
    const titleEl = createEl('strong', 'job-title', t('job.running'));
    const headMain = createEl('div', 'job-head-main');
    headMain.append(chevron, titleEl);
    const progressTextEl = createEl('span', 'muted job-progress-text', '0%');
    head.appendChild(headMain);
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

    const refs = {
      panel,
      head,
      titleEl,
      progressTextEl,
      progressBarEl,
      logEl,
      inFlight: false,
      manualToggled: false,
    };
    const togglePanel = () => {
      refs.manualToggled = true;
      const collapsed = panel.classList.toggle('is-collapsed');
      head.setAttribute('aria-expanded', collapsed ? 'false' : 'true');
    };
    head.onclick = togglePanel;
    head.onkeydown = (ev) => {
      if (ev.key === 'Enter' || ev.key === ' ') {
        ev.preventDefault();
        togglePanel();
      }
    };
    jobPanels.set(jobId, refs);
    // C20：限制保留的 job panel 数量，超出时移除最旧的已完成面板
    while (jobPanels.size > MAX_JOB_PANELS) {
      let evictKey = '';
      for (const [key, value] of jobPanels) {
        if (key !== jobId && !pollingJobs.has(key)) {
          evictKey = key;
          break;
        }
      }
      if (!evictKey) break;
      const evict = jobPanels.get(evictKey);
      if (evict && evict.panel && typeof evict.panel.remove === 'function') evict.panel.remove();
      jobPanels.delete(evictKey);
    }
    while (finishedJobIds.size > MAX_FINISHED_JOB_IDS) {
      const oldest = finishedJobIds.values().next().value;
      if (oldest === undefined) break;
      finishedJobIds.delete(oldest);
    }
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
        if (!refs.manualToggled) {
          refs.panel.classList.add('is-collapsed');
          refs.head.setAttribute('aria-expanded', 'false');
        }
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
    mgrUpdateJobTimer = setInterval(() => {
      if (isPageHidden()) return;
      void pollMgrUpdateJobOnce(jobId, preUpdateSha);
    }, 2000);
  }

  async function runGameAction(action, gidOverride) {
    const gid = gidOverride || $('storeGameSelect').value;
    if (!gid) return;
    const keepData = $('uninstallKeepDataCheck') ? Boolean($('uninstallKeepDataCheck').checked) : true;
    if (action === 'uninstall' && !(await confirmDialog(t('store.confirmUninstall', { game: gid })))) return;
    if (action === 'reinstall' && !(await confirmDialog(t('store.confirmReinstall', { game: gid })))) return;
    try {
      let data;
      if (action === 'uninstall') {
        data = await api(`/games/${encodeURIComponent(gid)}?keep_data=${keepData ? 'true' : 'false'}`, { method: 'DELETE' });
      } else {
        const body = {};
        if (action === 'install' || action === 'reinstall') {
          const branch = $('storeBranchInput').value.trim();
          if (branch) body.branch = branch;
          const transportSel = $('storeTransportSelect');
          if (transportSel && transportSel.value) {
            body.transport_mode = transportSel.value;
          }
        }
        data = await api(`/games/${encodeURIComponent(gid)}/${action}`, {
          method: 'POST',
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
      showToast((err && err.message) || t('errors.actionFailed'), true);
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

    const toolsStrip = $('ovToolsStrip');
    const sys = data.system_info && typeof data.system_info === 'object' ? data.system_info : null;
    if (toolsStrip) {
      if (!connected || !sys) {
        toolsStrip.classList.add('hidden');
      } else {
        toolsStrip.classList.remove('hidden');
        const res = sys.resources || {};
        const envText = `${sys.running_in_docker ? 'Docker' : 'Host'} · CPU ${res.cpu_percent ?? 0}% · RAM ${res.memory_percent ?? 0}%`;
        if ($('ovEnvSummary')) $('ovEnvSummary').textContent = envText;
        if ($('ovDataDir')) $('ovDataDir').textContent = sys.data_dir ? `data: ${sys.data_dir}` : '';
        const badges = $('ovToolsBadges');
        if (badges) {
          badges.replaceChildren();
          const tools = sys.tools || {};
          [
            ['Git', Boolean(tools.git)],
            ['git-lfs', Boolean(tools.git_lfs)],
            ['uv', Boolean(tools.uv)],
            ['Chromium', Boolean(tools.browser)],
            ['chromedriver', Boolean(tools.chromedriver)],
            ['dotnet', Boolean(tools.dotnet)],
          ].forEach(([label, ok]) => {
            badges.appendChild(createEl('span', `tool-chip ${ok ? 'ok' : 'missing'}`, `${label} ${ok ? '✓' : '×'}`));
          });
        }
      }
    }

  }

  function queueStatusLabel(status) {
    const s = String(status || '').toLowerCase();
    const map = {
      queued: 'queue.statusQueued',
      waiting: 'queue.statusQueued',
      running: 'queue.statusRunning',
      preparing: 'queue.statusPreparing',
      waiting_scan: 'queue.statusWaitingScan',
      completed: 'queue.statusCompleted',
      failed: 'queue.statusFailed',
      timeout: 'queue.statusTimeout',
      cancelled: 'queue.statusCancelled',
      canceled: 'queue.statusCancelled',
    };
    return map[s] ? t(map[s]) : (status || '-');
  }

  function queueGameLabel(gid, row) {
    const key = String(gid || '').toLowerCase();
    const item = getCatalogItem(key);
    if (item && item.spec) return gameDisplay(item.spec);
    const sched = ((overview && overview.schedules) || []).find((s) => s && s.game_id === key);
    if (sched && sched.display_name) return String(sched.display_name).split(' (')[0];
    return String((row && (row.game_label || row.game_id)) || key || '-');
  }

  function formatElapsedClock(startedAt) {
    const start = Date.parse(String(startedAt || ''));
    if (!Number.isFinite(start)) return '';
    const total = Math.max(0, Math.floor((Date.now() - start) / 1000));
    const pad = (n) => String(n).padStart(2, '0');
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    const s = total % 60;
    return `${pad(h)}:${pad(m)}:${pad(s)}`;
  }

  function updateQueueElapsedTexts() {
    if (isPageHidden()) return;
    if (!queueElapsedCache.length) {
      queueElapsedCache = Array.from(document.querySelectorAll('[data-queue-started-at]'));
    }
    queueElapsedCache = queueElapsedCache.filter((el) => el && el.isConnected !== false);
    queueElapsedCache.forEach((el) => {
      const text = formatElapsedClock(el.getAttribute('data-queue-started-at'));
      if (text) el.textContent = text;
    });
  }

  function syncQueueElapsedTimer(active) {
    if (active && !queueElapsedTimer) {
      queueElapsedTimer = setInterval(updateQueueElapsedTexts, 1000);
    } else if (!active && queueElapsedTimer) {
      clearInterval(queueElapsedTimer);
      queueElapsedTimer = null;
    }
  }

  function buildQueueTaskCard(item, opts) {
    const row = item && typeof item === 'object' ? item : {};
    const gid = String(row.game_id || '').toLowerCase();
    const gameName = queueGameLabel(gid, row);
    const requester = row.requester && typeof row.requester === 'object' ? row.requester : {};
    const alias = String(requester.alias || row.account_tag || '');
    const uid = String(requester.user_id || '');
    const card = createEl('div', 'queue-task-card' + (opts && opts.current ? ' is-current' : ''));
    const top = createEl('div', 'queue-task-top');
    const main = createEl('div', 'queue-task-main');
    const hasLogo = Boolean(GAME_LOGOS_PRESENT[gid]);
    const logo = createEl('span', `queue-game-logo art-${gid}${hasLogo ? ' has-logo' : ''}`);
    if (!hasLogo) {
      logo.appendChild(createEl('span', 'profile-game-logo-glyph', gameName.slice(0, 1)));
    }
    const info = createEl('div', 'queue-task-info');
    const title = createEl('div', 'queue-task-title');
    title.append(
      createEl('span', 'queue-task-game', gameName),
      createEl('span', 'queue-kind-text', queueKindLabel(row.kind))
    );
    info.appendChild(title);
    const sub = createEl('div', 'queue-task-sub');
    if (row.task_id !== undefined && row.task_id !== null) {
      sub.appendChild(createEl('span', 'queue-task-id', `#${row.task_id}`));
    }
    if (alias) sub.appendChild(createEl('span', '', alias));
    if (uid) sub.appendChild(createEl('span', 'mono-sub', `QQ ${uid}`));
    info.appendChild(sub);
    main.append(logo, info);

    const side = createEl('div', 'queue-task-side');
    const status = String(row.status || '').toLowerCase();
    if (status) {
      const cls = status === 'running'
        ? 'ok'
        : riskStatusClass(status);
      side.appendChild(createEl('span', `queue-status-text ${cls}`, queueStatusLabel(status)));
    }
    if (opts && typeof opts.onCancel === 'function') {
      const btn = createEl('button', 'btn btn-sm danger queue-cancel-btn', t('queue.cancel'));
      btn.type = 'button';
      btn.onclick = opts.onCancel;
      side.appendChild(btn);
    }
    top.append(main, side);
    card.appendChild(top);

    return card;
  }

  function riskStatusClass(status) {
    if (status === 'completed') return 'ok';
    if (status === 'failed' || status === 'timeout') return 'err';
    return 'muted-pill';
  }

  function renderQueueElapsed(elId, item) {
    const el = $(elId);
    if (!el) return;
    el.replaceChildren();
    if (!item || !item.started_at) return;
    const startedAt = String(item.started_at);
    const value = createEl('span', 'queue-elapsed-value', formatElapsedClock(startedAt));
    value.setAttribute('data-queue-started-at', startedAt);
    el.append(createEl('span', 'queue-elapsed-label', t('queue.elapsedLabel')), value);
  }

  function renderQueueCurrent(elId, item, emptyKey) {
    const el = $(elId);
    if (!el) return;
    el.replaceChildren();
    if (!item) {
      el.appendChild(createEl('div', 'queue-empty muted', t(emptyKey)));
      return;
    }
    el.appendChild(
      buildQueueTaskCard(item, {
        current: true,
        onCancel: () => queueAction('cancel_task', { task_id: item && item.task_id }),
      })
    );
  }

  function renderQueueWaiting(hostId, items, countId) {
    const host = $(hostId);
    if (!host) return;
    host.replaceChildren();
    const countEl = countId ? $(countId) : null;
    if (countEl) {
      countEl.textContent = items && items.length ? t('queue.waitingCount', { count: items.length }) : '';
    }
    if (!items || !items.length) {
      host.appendChild(createEl('div', 'queue-empty muted', t('queue.emptyWaiting')));
      return;
    }
    items.forEach((item) => {
      const card = buildQueueTaskCard(item, {
        current: false,
        onCancel: () => queueAction('cancel_task', { task_id: item && item.task_id }),
      });
      host.appendChild(card);
    });
  }

  function renderQueuePage() {
    queueElapsedCache = [];
    const snap = queueData || (overview && overview.queue) || {};
    const parts = queueParts(snap);
    const completeLoginBtn = $('queueCompleteLoginBtn');
    if (completeLoginBtn) completeLoginBtn.classList.toggle('hidden', !parts.loginCurrent);
    syncGameSelectOptions('qSubmitGameSelect');
    renderQueueElapsed('queueTaskElapsed', parts.current);
    renderQueueElapsed('queueLoginElapsed', parts.loginCurrent);
    renderQueueCurrent('queueTaskCurrent', parts.current, 'queue.emptyCurrent');
    renderQueueWaiting('queueTaskWaiting', parts.waiting, 'queueTaskWaitingCount');
    renderQueueCurrent('queueLoginCurrent', parts.loginCurrent, 'queue.emptyLogin');
    renderQueueWaiting('queueLoginWaiting', parts.loginWaiting, 'queueLoginWaitingCount');
    syncQueueElapsedTimer(Boolean(parts.current || parts.loginCurrent));

    const histBody = $('queueHistoryBody');
    if (histBody) {
      histBody.replaceChildren();
      const history = Array.isArray(snap.history) ? snap.history : [];
      if (!history.length) {
        const tr = document.createElement('tr');
        const td = createEl('td', 'empty-cell', t('queue.historyEmpty'));
        td.colSpan = 4;
        tr.appendChild(td);
        histBody.appendChild(tr);
      } else {
        history.forEach((h) => {
          const tr = document.createElement('tr');
          const gid = String(h.game_id || '').toLowerCase();
          const td1 = document.createElement('td');
          const main = createEl('div', 'queue-history-game');
          const hasLogo = Boolean(GAME_LOGOS_PRESENT[gid]);
          const logo = createEl('span', `queue-game-logo art-${gid}${hasLogo ? ' has-logo' : ''}`);
          if (!hasLogo) logo.appendChild(createEl('span', 'profile-game-logo-glyph', queueGameLabel(gid, h).slice(0, 1)));
          const names = createEl('div');
          names.append(
            createEl('div', '', queueGameLabel(gid, h)),
            createEl('div', 'mono-sub', h.task_id !== undefined ? `#${h.task_id}` : '-')
          );
          main.append(logo, names);
          td1.appendChild(main);
          const td2 = document.createElement('td');
          td2.append(
            createEl('div', '', queueKindLabel(h.kind)),
            createEl('div', 'mono-sub', h.account_tag || 'default')
          );
          const td3 = document.createElement('td');
          const st = String(h.status || '-');
          td3.appendChild(createEl('span', `queue-status-text ${riskStatusClass(st.toLowerCase())}`, queueStatusLabel(st)));
          const td4 = document.createElement('td');
          td4.append(
            createEl('div', 'mono-sub', formatIsoTime(h.finished_at || h.created_at) || '-'),
            h.error ? createEl('div', 'mono-sub', String(h.error)) : createEl('span', '', '')
          );
          tr.append(td1, td2, td3, td4);
          histBody.appendChild(tr);
        });
      }
    }
  }

  function formatBytes(bytes) {
    const n = Number(bytes || 0);
    if (n < 1024) return `${n} B`;
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
    return `${(n / (1024 * 1024)).toFixed(2)} MB`;
  }

  // ── BrowserHub & NativeStreamHub Page ──

  const RESOURCE_ICON_SHAPES = {
    task: [
      { tag: 'rect', attrs: { x: '3', y: '5', width: '18', height: '12', rx: '3' } },
      { tag: 'path', attrs: { d: 'M8 21h8M12 17v4' } },
    ],
    login: [
      { tag: 'circle', attrs: { cx: '12', cy: '8', r: '3.2' } },
      { tag: 'path', attrs: { d: 'M5 20a7 7 0 0 1 14 0' } },
    ],
  };

  const RESOURCE_ICON_ATTRS = {
    viewBox: '0 0 24 24',
    fill: 'none',
    stroke: 'currentColor',
    'stroke-width': '1.8',
    'stroke-linecap': 'round',
    'stroke-linejoin': 'round',
  };

  function createSvgElement(tag) {
    if (typeof document.createElementNS === 'function') {
      return document.createElementNS('http://www.w3.org/2000/svg', tag);
    }
    return document.createElement(tag);
  }

  function resourceIcon(kind) {
    const wrap = document.createElement('span');
    wrap.className = 'resource-icon';
    setAttr(wrap, 'aria-hidden', 'true');
    const shapes = RESOURCE_ICON_SHAPES[kind] || [];
    if (!shapes.length) return wrap;
    const svg = createSvgElement('svg');
    Object.keys(RESOURCE_ICON_ATTRS).forEach((name) => setAttr(svg, name, RESOURCE_ICON_ATTRS[name]));
    shapes.forEach((shape) => {
      const el = createSvgElement(shape.tag);
      Object.keys(shape.attrs).forEach((name) => setAttr(el, name, shape.attrs[name]));
      svg.appendChild(el);
    });
    wrap.appendChild(svg);
    return wrap;
  }

  function createResourceState(on, label) {
    const state = createEl('span', `resource-state${on ? ' is-on' : ''}`);
    state.append(createEl('span', 'resource-state-dot', ''), createEl('span', '', label));
    return state;
  }

  function gameDisplayName(gameId) {
    const item = getCatalogItem(gameId);
    if (item && item.spec) return gameDisplay(item.spec);
    return String(gameId || '-');
  }

  function resolveProfileAlias(gameId, accountTag) {
    const gid = String(gameId || '').toLowerCase();
    const tag = String(accountTag || '').trim();
    if (!gid || !tag) return '';
    if (Array.isArray(browserProfilesData)) {
      const hit = browserProfilesData.find(
        (pf) => String(pf.game_id || '').toLowerCase() === gid && String(pf.account_tag || '') === tag
      );
      if (hit && hit.alias) return String(hit.alias);
    }
    return '';
  }

  function formatPoolUsage(d) {
    const lease = d.lease && typeof d.lease === 'object' ? d.lease : null;
    if (lease) {
      const gid = String(lease.game_id || '');
      const tag = String(lease.account_tag || '');
      const alias = resolveProfileAlias(gid, tag) || tag;
      const name = `${gameDisplayName(gid)} · ${alias}`;
      const purposeKey = String(lease.purpose || '').toLowerCase();
      const purpose = purposeKey === 'task'
        ? t('browser.purposeTask')
        : (purposeKey === 'login' ? t('browser.purposeLogin') : purposeKey);
      return t('browser.inUseBy', { name: purpose ? `${name}（${purpose}）` : name });
    }
    if (d.active_game_id) {
      const gid = String(d.active_game_id || '');
      const tag = String(d.active_account_tag || '');
      const alias = resolveProfileAlias(gid, tag) || tag;
      return t('browser.inUseBy', { name: `${gameDisplayName(gid)} · ${alias}` });
    }
    return t('browser.leaseIdle');
  }

  function renderBrowserPage() {
    const errBanner = $('browserErrorBanner');
    if (errBanner) {
      const msg = browserLoadError || '';
      errBanner.textContent = msg;
      errBanner.classList.toggle('hidden', !msg);
    }
    const st = browserStatusData || (overview && overview.browser_status) || {};
    const hasCachedBrowser = Boolean(browserStatusData || (overview && overview.browser_status));
    const poolMap = (st.pools && typeof st.pools === 'object') ? st.pools : {};
    const ns = (overview && overview.native_status) || {};
    const runningText = (on) => (on ? t('status.running') : t('status.stopped'));
    const nativeOn = Boolean(ns.running);
    const nativeIndicator = $('nativeStatusIndicator');
    if (nativeIndicator) nativeIndicator.className = `resource-state${nativeOn ? ' is-on' : ''}`;
    const nativeStatusText = $('nativeStatusText');
    if (nativeStatusText) {
      nativeStatusText.textContent = nativeOn
        ? t('status.running')
        : (ns.available ? t('status.stopped') : t('browser.unavailable'));
    }

    const poolsGrid = $('browserPoolsGrid');
    if (poolsGrid) {
      poolsGrid.replaceChildren();
      if (!hasCachedBrowser && browserLoadError) {
        poolsGrid.appendChild(createEl('p', 'profile-empty muted', browserLoadError));
      } else {
      const pools = [
        { key: 'task', title: t('browser.taskPoolTitle'), desc: t('browser.taskPoolDesc'), data: poolMap.task || st || {} },
        { key: 'login', title: t('browser.loginPoolTitle'), desc: t('browser.loginPoolDesc'), data: poolMap.login || {} },
      ];
      pools.forEach((p) => {
        const d = p.data || {};
        const running = Boolean(d.running);
        const card = createEl('article', 'resource-compact');
        const head = createEl('div', 'resource-compact-head');
        const titleLine = createEl('div', 'resource-title-line');
        titleLine.append(
          resourceIcon(p.key),
          createEl('h3', '', p.title),
          createResourceState(running, runningText(running))
        );
        const headActions = createEl('div', 'resource-head-actions');
        const btns = createEl('div', 'head-actions resource-actions');
        if (!running) {
          const bStart = createEl('button', 'btn btn-sm primary', t('store.start'));
          bStart.type = 'button';
          bStart.onclick = () => runBrowserAction('start', p.key, false);
          btns.appendChild(bStart);
        } else {
          const bRestart = createEl('button', 'btn btn-sm secondary', t('store.restart'));
          bRestart.type = 'button';
          bRestart.onclick = () => runBrowserAction('restart', p.key, false);
          const bStop = createEl('button', 'btn btn-sm danger', t('store.stop'));
          bStop.type = 'button';
          bStop.onclick = () => runBrowserAction('stop', p.key, false);
          btns.append(bRestart, bStop);
          if (d.lease) {
            const bForce = createEl('button', 'btn btn-sm danger', t('browser.forceStop'));
            bForce.type = 'button';
            bForce.onclick = () => runBrowserAction('stop', p.key, true);
            btns.appendChild(bForce);
          }
        }
        headActions.appendChild(btns);
        head.append(titleLine, headActions);

        const metrics = createEl('div', 'compact-info-list');
        const addMetric = (labelKey, value, mono) => {
          const box = createEl('div', 'compact-info-row');
          const val = createEl('span', mono ? 'compact-info-value mono-val' : 'compact-info-value', value);
          box.append(createEl('span', 'compact-info-label', t(labelKey)), val);
          metrics.appendChild(box);
        };
        addMetric('browser.usageStatus', formatPoolUsage(d), false);
        addMetric('browser.processMemory', `${d.pid ?? '-'} / ${d.process_count ?? 0} / ${(d.memory_mb ?? 0)} MB`, true);
        addMetric('browser.endpoint', d.cdp_url || '-', true);
        addMetric('browser.componentVersion', d.browser_version || '-', true);
        card.append(head, metrics);
        poolsGrid.appendChild(card);
      });
      }
    }

    // NativeStreamHub card
    const nativeGrid = $('nativeStatusGrid');
    const nativeBtns = $('nativeControlBtns');
    if (nativeBtns) {
      nativeBtns.replaceChildren();
      if (!ns.running) {
        const bStart = createEl('button', 'btn btn-sm primary', t('store.start'));
        bStart.type = 'button';
        bStart.disabled = !ns.available;
        bStart.onclick = () => runNativeAction('start', false);
        nativeBtns.appendChild(bStart);
      } else {
        const bRestart = createEl('button', 'btn btn-sm secondary', t('store.restart'));
        bRestart.type = 'button';
        bRestart.onclick = () => runNativeAction('restart', false);
        const bStop = createEl('button', 'btn btn-sm danger', t('store.stop'));
        bStop.type = 'button';
        bStop.onclick = () => runNativeAction('stop', false);
        nativeBtns.append(bRestart, bStop);
        if (Number(ns.active_lease_count || 0) > 0) {
          const bForce = createEl('button', 'btn btn-sm danger', t('browser.forceStop'));
          bForce.type = 'button';
          bForce.onclick = () => runNativeAction('stop', true);
          nativeBtns.appendChild(bForce);
        }
      }
    }
    if (nativeGrid) {
      nativeGrid.replaceChildren();
      const info = createEl('div', 'compact-info-list');
      const addNkv = (label, val) => {
        const box = createEl('div', 'compact-info-row');
        box.append(createEl('span', 'compact-info-label', label), createEl('span', 'compact-info-value mono-val', val));
        info.appendChild(box);
      };
      const leaseCount = Number(ns.active_lease_count || 0);
      addNkv(
        t('browser.usageStatus'),
        leaseCount > 0 ? t('browser.sessionCount', { count: leaseCount }) : t('browser.leaseIdle')
      );
      addNkv(t('browser.pidMemory'), `${ns.pid ?? '-'} / ${ns.memory_mb ?? 0} MB`);
      addNkv(t('browser.endpoint'), ns.url || '-');
      addNkv(t('browser.componentVersion'), 'cgm-webrtc');
      nativeGrid.append(info);
    }

    // Profiles list
    const pBody = $('browserProfilesBody');
    const prevProfileScroll = pBody ? pBody.scrollTop : 0;
    const profilesCount = $('browserProfilesCount');
    if (profilesCount) {
      profilesCount.textContent = t('browser.profilesCount', { count: browserProfilesData.length });
    }
    if (pBody) {
      pBody.replaceChildren();
      if (!browserProfilesData.length) {
        pBody.appendChild(createEl('p', 'profile-empty muted', t('browser.profilesEmpty')));
      } else {
        browserProfilesData.forEach((pf) => {
          const row = createEl('div', 'profile-card');
          const main = createEl('div', 'profile-main');
          const gid = String(pf.game_id || '').toLowerCase();
          const cat = getCatalogItem(gid);
          const gameLabel = cat && cat.spec ? gameDisplay(cat.spec) : String(pf.game_id || '-');
          const hasLogo = Boolean(GAME_LOGOS_PRESENT[gid]);
          const logo = createEl('span', `profile-game-logo art-${gid}${hasLogo ? ' has-logo' : ''}`);
          if (!hasLogo) {
            logo.appendChild(createEl('span', 'profile-game-logo-glyph', cat && cat.spec ? gameGlyph(cat.spec) : gid.slice(0, 1).toUpperCase()));
          }
          const info = createEl('div', 'profile-info');
          const alias = String(pf.alias || '').trim();
          const userId = String(pf.user_id || '').trim();
          const titleRow = createEl('div', 'profile-title-row');
          titleRow.append(
            createEl('span', `profile-alias${alias ? '' : ' is-missing'}`, alias || t('browser.profileAliasMissing')),
            createEl('span', 'profile-game', gameLabel)
          );
          info.append(titleRow);
          const idRow = createEl('div', 'profile-id-row');
          if (userId) idRow.append(createEl('span', 'profile-user', t('browser.profileUser', { id: userId })));
          const tagEl = createEl('span', 'profile-tag mono-sub', pf.display_tag || pf.account_tag || '-');
          if (typeof tagEl.setAttribute === 'function') tagEl.setAttribute('title', t('browser.accountTagHint'));
          idRow.appendChild(tagEl);
          info.appendChild(idRow);
          const meta = createEl('div', 'profile-meta');
          const sizeText = pf.size_bytes != null
            ? formatBytes(pf.size_bytes || 0)
            : (pf.size_mb != null ? `${Number(pf.size_mb).toFixed(2)} MB` : '-');
          meta.append(createEl('span', '', sizeText));
          const usedText = formatIsoTime(pf.last_used_at || '');
          if (usedText) {
            meta.appendChild(createEl('span', '', `${t('browser.profileLastUsed')} ${usedText}`));
          }
          if (pf.active) meta.appendChild(createEl('span', 'profile-active-tag', t('browser.profileActive')));
          info.appendChild(meta);
          main.append(logo, info);
          const delBtn = createEl('button', 'profile-delete-btn', t('browser.deleteProfile'));
          delBtn.type = 'button';
          delBtn.onclick = () => onDeleteBrowserProfile(pf.game_id, pf.account_tag);
          row.append(main, delBtn);
          pBody.appendChild(row);
        });
      }
      if (pBody) pBody.scrollTop = Math.min(prevProfileScroll, pBody.scrollHeight);
    }
  }

  async function loadBrowserPage(options) {
    const opts = options && typeof options === 'object' ? options : {};
    const seq = ++browserSeq;
    try {
      const results = await Promise.allSettled([
        api('/browser/status'),
        api('/native/status'),
        api('/browser/profiles'),
      ]);
      if (seq !== browserSeq) return;
      const [rBst, rNst, rProfs] = results;
      const bst = rBst.status === 'fulfilled' ? rBst.value : null;
      const nst = rNst.status === 'fulfilled' ? rNst.value : null;
      const profs = rProfs.status === 'fulfilled' ? rProfs.value : null;
      const failures = results.filter((r) => r.status === 'rejected');
      if (failures.length) {
        const reason = failures[0].reason;
        browserLoadError = `${t('errors.loadBrowser')}: ${(reason && reason.message) || reason}`;
        if (!opts.silent) showToast(browserLoadError, true);
      } else {
        browserLoadError = '';
      }
      const nextBst = bst || browserStatusData;
      const nextNst = nst || (overview && overview.native_status) || null;
      const nextProfs = Array.isArray(profs) ? profs : browserProfilesData;
      const sig = JSON.stringify([nextBst, nextNst, nextProfs]);
      if (opts.onlyIfChanged && sig === browserRenderSignature) return;
      if (bst) browserStatusData = bst;
      if (nst && overview) overview.native_status = nst;
      if (Array.isArray(profs)) browserProfilesData = profs;
      browserRenderSignature = sig;
      renderBrowserPage();
    } catch (err) {
      if (seq !== browserSeq) return;
      browserLoadError = `${t('errors.loadBrowser')}: ${(err && err.message) || err}`;
      if (!opts.silent) showToast(browserLoadError, true);
      renderBrowserPage();
    }
  }

  async function runBrowserAction(action, pool, force) {
    try {
      await api('/browser/action', {
        method: 'POST',
        body: JSON.stringify({ action, pool, force: Boolean(force) }),
      });
      const poolName = pool === 'login' ? t('browser.poolLogin') : t('browser.poolTask');
      const actionName = { start: t('store.start'), stop: t('store.stop'), restart: t('store.restart') }[action] || action;
      showToast(t('browser.actionDone', { pool: poolName, action: actionName }), false);
      await loadBrowserPage();
    } catch (err) {
      showToast((err && err.message) || t('errors.browserAction'), true);
    }
  }

  async function runNativeAction(action, force) {
    try {
      await api('/native/action', {
        method: 'POST',
        body: JSON.stringify({ action, force: Boolean(force) }),
      });
      showToast(t('browser.nativeActionDone', { action }), false);
      await loadBrowserPage();
    } catch (err) {
      showToast((err && err.message) || t('errors.nativeAction'), true);
    }
  }

  async function captureBrowserShot() {
    const img = $('browserShotImg');
    const ph = $('browserShotPlaceholder');
    const box = $('browserShotBox');
    const showShotPlaceholder = (text) => {
      if (img) {
        img.classList.add('hidden');
        if (typeof img.removeAttribute === 'function') img.removeAttribute('src');
      }
      if (box) box.classList.remove('has-image');
      if (ph) {
        ph.textContent = text || t('browser.shotFailed');
        ph.classList.remove('hidden');
      }
    };
    try {
      const res = await api(`/browser/screenshot?pool=${encodeURIComponent(shotPool)}`);
      const src = res && res.data_url ? String(res.data_url) : '';
      if (!src) {
        showShotPlaceholder(t('browser.shotFailed'));
        return;
      }
      if (img) {
        img.onload = () => {
          img.classList.remove('hidden');
          if (ph) ph.classList.add('hidden');
          if (box) box.classList.add('has-image');
        };
        img.onerror = () => showShotPlaceholder(t('browser.shotLoadFailed'));
        img.src = src;
      }
      const viewerImg = $('shotViewerImg');
      const viewerOverlay = $('shotViewerOverlay');
      if (viewerImg && viewerOverlay && !viewerOverlay.classList.contains('hidden')) {
        viewerImg.src = src;
      }
    } catch (err) {
      showShotPlaceholder((err && err.message) || t('browser.shotFailed'));
    }
  }

  let autoShotRun = 0;

  function scheduleNextShot(runId) {
    if (!autoShotEnabled || runId !== autoShotRun || activePage !== 'browser') return;
    autoShotTimer = setTimeout(async () => {
      autoShotTimer = null;
      if (!autoShotEnabled || runId !== autoShotRun || activePage !== 'browser') return;
      if (isPageHidden()) {
        scheduleNextShot(runId);
        return;
      }
      await captureBrowserShot();
      scheduleNextShot(runId);
    }, Math.max(1000, autoShotIntervalSec * 1000));
  }

  function startAutoShotTimer() {
    if (autoShotTimer) clearTimeout(autoShotTimer);
    autoShotTimer = null;
    const runId = ++autoShotRun;
    (async () => {
      await captureBrowserShot();
      if (!autoShotEnabled || runId !== autoShotRun) return;
      scheduleNextShot(runId);
    })();
  }

  function openShotViewer() {
    const img = $('browserShotImg');
    const overlay = $('shotViewerOverlay');
    const viewerImg = $('shotViewerImg');
    if (!overlay || !viewerImg) return;
    const src = img && typeof img.getAttribute === 'function' ? img.getAttribute('src') : '';
    if (!src) return;
    viewerImg.src = src;
    const label = $('shotViewerLabel');
    if (label) {
      const poolName = shotPool === 'login' ? t('browser.poolLogin') : t('browser.poolTask');
      label.textContent = `${t('browser.shotTitle')} · ${poolName}`;
    }
    overlay.classList.remove('hidden');
    if (typeof document !== 'undefined' && document.body) {
      document.body.classList.add('shot-viewer-open');
    }
    if (
      typeof overlay.requestFullscreen === 'function' &&
      typeof document !== 'undefined' &&
      !document.fullscreenElement
    ) {
      try {
        const req = overlay.requestFullscreen();
        if (req && typeof req.catch === 'function') req.catch(() => {});
      } catch (err) {
        // 浏览器或宿主 iframe 不允许全屏时退回铺满视口的查看器
      }
    }
  }

  function closeShotViewer() {
    const overlay = $('shotViewerOverlay');
    if (!overlay || overlay.classList.contains('hidden')) return;
    overlay.classList.add('hidden');
    if (typeof document !== 'undefined' && document.body) {
      document.body.classList.remove('shot-viewer-open');
    }
    if (
      typeof document !== 'undefined' &&
      document.fullscreenElement &&
      typeof document.exitFullscreen === 'function'
    ) {
      try {
        const exit = document.exitFullscreen();
        if (exit && typeof exit.catch === 'function') exit.catch(() => {});
      } catch (err) {
        // ignore
      }
    }
  }

  async function openShotFullscreen() {
    const img = $('browserShotImg');
    const hasSrc = img && typeof img.getAttribute === 'function' && img.getAttribute('src');
    if (!hasSrc) await captureBrowserShot();
    const loaded = img && !img.classList.contains('hidden') && img.getAttribute('src');
    if (loaded) openShotViewer();
  }

  function setAutoShotEnabled(enabled) {
    autoShotEnabled = Boolean(enabled);
    const control = $('autoShotControl');
    if (control) control.classList.toggle('is-active', autoShotEnabled);
    const btn = $('autoShotToggleBtn');
    if (btn && typeof btn.setAttribute === 'function') {
      btn.setAttribute('aria-pressed', autoShotEnabled ? 'true' : 'false');
    }
    if (autoShotEnabled) {
      startAutoShotTimer();
    } else if (autoShotTimer) {
      clearTimeout(autoShotTimer);
      autoShotTimer = null;
    }
  }

  async function onDeleteBrowserProfile(gameId, accountTag) {
    if (!(await confirmDialog(t('browser.confirmDeleteProfile', { game: gameId, account: accountTag })))) return;
    try {
      await api(`/browser/profiles/${encodeURIComponent(gameId)}/${encodeURIComponent(accountTag)}`, {
        method: 'DELETE',
      });
      showToast(t('browser.profileDeleted', { game: gameId, account: accountTag }), false);
      await loadBrowserPage();
    } catch (err) {
      showToast((err && err.message) || t('errors.deleteProfile'), true);
    }
  }

  // ── Logs Center Page ──

  async function loadLogJobsMeta() {
    try {
      const jobs = await api('/jobs?limit=100');
      const map = {};
      (Array.isArray(jobs) ? jobs : []).forEach((job) => {
        if (job && job.job_id) {
          map[String(job.job_id)] = {
            game_id: String(job.game_id || ''),
            action: String(job.action || ''),
          };
        }
      });
      logJobsMeta = map;
    } catch (_) {
      logJobsMeta = {};
    }
  }

  function logJobLabel(ch) {
    const key = String(ch || '');
    const jobId = key.startsWith('job:') ? key.slice(4) : '';
    const meta = logJobsMeta[jobId] || {};
    const actionMap = {
      install: t('logs.jobInstall'),
      reinstall: t('logs.jobReinstall'),
      update: t('logs.jobUpdate'),
      self_update: t('logs.jobUpdate'),
      uninstall: t('logs.jobUninstall'),
    };
    const actionLabel = actionMap[meta.action] || meta.action || t('logs.channelJobs');
    const gid = String(meta.game_id || '').toLowerCase();
    let gameLabel = '';
    if (gid === 'cloudgame-manager') {
      gameLabel = 'CloudGameManager';
    } else if (gid) {
      const item = getCatalogItem(gid);
      gameLabel = item && item.spec ? gameDisplay(item.spec) : gid;
    }
    return gameLabel ? `${actionLabel} · ${gameLabel}` : actionLabel;
  }

  function logChannelLabel(ch) {
    const key = String(ch || '');
    if (key === 'all') return t('logs.channelAll');
    if (key === 'jobs') return t('logs.channelJobs');
    if (key.startsWith('game:')) {
      const gid = key.slice(5).toLowerCase();
      const item = getCatalogItem(gid);
      const name = item && item.spec ? gameDisplay(item.spec) : gid;
      return t('logs.channelGame', { game: name });
    }
    const labelKeyMap = { manager: 'logs.channelManager', browser: 'logs.channelBrowser', native: 'logs.channelNative', queue: 'logs.channelQueue' };
    return labelKeyMap[key] ? t(labelKeyMap[key]) : key;
  }

  // C8：「全部」= 所有通道（基础 4 个 + 全部 game:* / job:*）；
  // 通道数超过 MAX_ALL_LOG_CHANNELS 时按「基础通道优先 + 其余补足」截断，避免请求过多。
  // logChannelsList 为空或只有默认基础通道时回落 BASE_LOG_CHANNELS。
  function getAllLogChannels() {
    const list = Array.isArray(logChannelsList)
      ? logChannelsList.filter((ch) => typeof ch === 'string' && ch)
      : [];
    const hasExtra = list.some((ch) => !BASE_LOG_CHANNELS.includes(ch));
    if (!list.length || !hasExtra) return BASE_LOG_CHANNELS.slice();
    const base = BASE_LOG_CHANNELS.filter((ch) => list.includes(ch));
    const extra = list.filter((ch) => !BASE_LOG_CHANNELS.includes(ch));
    return [...base, ...extra].slice(0, MAX_ALL_LOG_CHANNELS);
  }

  function getLogChannelTabs() {
    const fixed = ['manager', 'browser', 'native', 'queue'].filter((ch) => logChannelsList.includes(ch));
    const games = logChannelsList.filter((ch) => String(ch).startsWith('game:'));
    const hasJobs = logChannelsList.some((ch) => String(ch).startsWith('job:'));
    const jobs = hasJobs ? ['jobs'] : [];
    return ['all', ...(fixed.length ? fixed : ['manager', 'browser', 'native', 'queue']), ...games, ...jobs];
  }

  function renderLogChannelTabs() {
    const host = $('logChannelTabs');
    if (!host) return;
    host.replaceChildren();
    const channels = getLogChannelTabs();
    channels.forEach((ch) => {
      const label = logChannelLabel(ch);
      const btn = createEl('button', 'channel-tab' + (ch === selectedLogChannel ? ' is-active' : ''), label);
      btn.type = 'button';
      btn.onclick = () => {
        selectedLogChannel = ch;
        renderLogChannelTabs();
        loadRecentLogs({ forceBottom: true });
      };
      host.appendChild(btn);
    });
  }

  function formatLogTime(ts) {
    if (!ts) return '';
    const date = new Date(String(ts));
    if (Number.isNaN(date.getTime())) return String(ts);
    const pad = (n) => String(n).padStart(2, '0');
    return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
  }

  function formatLogLine(entry, channelKey) {
    const timeText = formatLogTime(entry.ts);
    const ts = timeText ? `[${timeText}] ` : '';
    const level = `[${entry.level || 'INFO'}] `;
    const key = String(channelKey || '');
    let categoryKey = key;
    if (key.startsWith('game:')) categoryKey = key.slice(5);
    else if (key.startsWith('job:')) categoryKey = logJobLabel(key);
    const category = categoryKey ? `[${categoryKey}] ` : '';
    return `${ts}${level}${category}${entry.message || ''}`;
  }

  async function loadRecentLogs(options) {
    const opts = options && typeof options === 'object' ? options : {};
    const forceBottom = Boolean(opts.forceBottom);
    const box = $('logsTerminalBox');
    if (!box) return;
    const seq = ++logsSeq;
    const wasAtBottom = box.scrollHeight - box.scrollTop - box.clientHeight <= 8;
    const prevScrollTop = box.scrollTop;
    const autoScroll = !($('logsAutoScrollCheck') && !$('logsAutoScrollCheck').checked);
    const level = ($('logsLevelSelect') && $('logsLevelSelect').value) || '';
    const keyword = ($('logsKeywordInput') && $('logsKeywordInput').value.trim()) || '';
    const rawLimit = ($('logsLimitInput') && Number($('logsLimitInput').value)) || 500;
    const limit = Math.max(1, Math.min(2000, Math.floor(rawLimit)));
    try {
      let channels = null;
      if (selectedLogChannel === 'all') {
        // C8：全部包含所有通道（基础 4 个 + game:* + job:*，超出 MAX_ALL_LOG_CHANNELS 时截断），
        // 每通道只拉 limit/channels.length 条，避免对每个通道各拉 limit 条。
        channels = getAllLogChannels();
      } else if (selectedLogChannel === 'jobs') {
        channels = logChannelsList.filter((ch) => String(ch).startsWith('job:'));
        if (!channels.length) {
          box.textContent = t('logs.emptyChannel');
          return;
        }
      }
      let lines = '';
      if (channels) {
        const perChannelLimit = Math.max(1, Math.ceil(limit / channels.length));
        const settled = await Promise.allSettled(
          channels.map(async (ch) => {
            const qs = new URLSearchParams({ channel: ch, limit: String(perChannelLimit) });
            if (level) qs.set('level', level);
            if (keyword) qs.set('keyword', keyword);
            const entries = await api(`/logs/recent?${qs.toString()}`);
            return (Array.isArray(entries) ? entries : []).map((entry) => ({ entry, ch }));
          })
        );
        if (seq !== logsSeq) return;
        const rows = [];
        let firstErr = null;
        for (const result of settled) {
          if (result.status === 'fulfilled') rows.push(...result.value);
          else if (!firstErr) firstErr = result.reason;
        }
        if (!rows.length && firstErr) throw firstErr;
        rows.sort((a, b) => String(a.entry.ts || '').localeCompare(String(b.entry.ts || '')));
        // 合并后截断到 limit（C8）
        const list = rows.slice(-limit);
        lines = list.length
          ? list.map(({ entry, ch }) => formatLogLine(entry, ch)).join('\n')
          : t('logs.empty');
      } else {
        const qs = new URLSearchParams({ channel: selectedLogChannel, limit: String(limit) });
        if (level) qs.set('level', level);
        if (keyword) qs.set('keyword', keyword);
        const entries = await api(`/logs/recent?${qs.toString()}`);
        if (seq !== logsSeq) return;
        const list = (Array.isArray(entries) ? entries : []).slice(-limit);
        lines = list.length
          ? list.map((entry) => formatLogLine(entry, selectedLogChannel)).join('\n')
          : t('logs.emptyChannel');
      }
      if (seq !== logsSeq) return;
      box.textContent = lines;
      if (forceBottom || (autoScroll && wasAtBottom)) {
        box.scrollTop = box.scrollHeight;
      } else {
        box.scrollTop = Math.min(prevScrollTop, box.scrollHeight);
      }
    } catch (err) {
      if (seq !== logsSeq) return;
      box.textContent = `${t('logs.loadFailed')}: ${(err && err.message) || err}`;
    }
  }

  async function loadLogsPage() {
    const [chs] = await Promise.all([
      api('/logs/channels').catch(() => null),
      loadLogJobsMeta(),
    ]);
    try {
      if (Array.isArray(chs) && chs.length) {
        logChannelsList = chs;
        const available = getLogChannelTabs();
        if (!available.includes(selectedLogChannel)) selectedLogChannel = 'all';
      }
    } catch (_) {}
    renderLogChannelTabs();
    await Promise.all([loadRecentLogs(), loadLogFiles()]);
  }

  async function loadLogFiles() {
    const tbody = $('logFilesTableBody');
    if (!tbody) return;
    try {
      const files = await api('/logs/files');
      const list = Array.isArray(files) ? files : [];
      tbody.replaceChildren();
      if (!list.length) {
        const tr = document.createElement('tr');
        const td = createEl('td', 'empty-cell', t('logs.filesEmpty'));
        td.colSpan = 4;
        tr.appendChild(td);
        tbody.appendChild(tr);
        return;
      }
      list.forEach((f) => {
        const tr = document.createElement('tr');
        const td1 = createEl('td', 'mono-sub', f.path || '-');
        const td2 = createEl('td', 'mono-sub', formatBytes(f.size || 0));
        const td3 = createEl('td', 'mono-sub', formatIsoTime(f.modified_at || '') || '-');
        const td4 = document.createElement('td');
        const dlBtn = createEl('button', 'btn btn-sm secondary', t('logs.download'));
        dlBtn.type = 'button';
        dlBtn.onclick = () => downloadLogFile(f.path);
        td4.appendChild(dlBtn);
        tr.append(td1, td2, td3, td4);
        tbody.appendChild(tr);
      });
    } catch (err) {
      showToast((err && err.message) || t('logs.loadFailed'), true);
    }
  }

  async function downloadLogFile(relPath) {
    try {
      const res = await api(`/logs/files/download?path=${encodeURIComponent(relPath)}`);
      const content = String((res && res.content) || '');
      const filename = String((res && res.filename) || 'log.txt');
      const blob = new Blob([content], { type: 'text/plain;charset=utf-8' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (err) {
      showToast((err && err.message) || t('logs.loadFailed'), true);
    }
  }

  function getLogsAutoInterval() {
    const el = $('logsAutoIntervalInput');
    let sec = el ? Number(el.value) : 5;
    if (!Number.isFinite(sec) || sec < 2) sec = 5;
    sec = Math.max(2, Math.min(3600, Math.floor(sec)));
    if (el && String(el.value) !== String(sec)) el.value = String(sec);
    return sec;
  }

  function startLogsAutoTimer() {
    if (logsAutoTimer) clearInterval(logsAutoTimer);
    logsAutoTimer = setInterval(() => {
      if (isPageHidden() || activePage !== 'logs') return;
      void loadRecentLogs();
    }, getLogsAutoInterval() * 1000);
  }

  // ── CloudGameManager Global Settings ──

  function applyMgrSettingsData(s) {
    if (!s || typeof s !== 'object') return;
    const setV = (id, v) => { const el = $(id); if (el) el.value = v === undefined || v === null ? '' : String(v); };
    const setC = (id, v) => { const el = $(id); if (el) el.checked = Boolean(v); };
    setV('msPypiInput', s.pypi_index_url);
    setV('msGitMirrorInput', s.git_mirror_prefix);
    setV('msHttpProxyInput', s.http_proxy);
    setV('msHttpsProxyInput', s.https_proxy);
    setV('msBrowserPathInput', s.browser_path);
    setV('msTaskCdpPortInput', s.browser_cdp_port);
    setV('msLoginCdpPortInput', s.login_browser_cdp_port);
    setV('msBrowserIdleInput', s.browser_idle_timeout_sec);
    setV('msTaskTimeoutInput', s.default_task_timeout_sec);
    setV('msLoginTtlInput', s.default_login_ttl_sec);
    setV('msLogRetentionInput', s.log_retention_days);
    setV('msNativePortInput', s.native_sidecar_port);
    setV('msNativeIdleInput', s.native_sidecar_idle_timeout_minutes);
    setV('msGameIdleInput', s.game_idle_timeout_minutes);
    setC('msBrowserHeadlessCheck', s.browser_headless);
    setC('msBrowserMuteCheck', s.browser_mute_audio);
    setC('msAutoWakeProxyCheck', s.auto_wake_on_proxy);
    setC('msAutoCheckUpdateCheck', s.self_update_auto_check);
    setC('msAutoApplyUpdateCheck', s.self_update_auto_apply);
    setV('msCheckTimeInput', s.self_update_check_time || '04:00');
    setV('msUpdateBranchInput', s.self_update_branch || 'main');
    setV('msUpdateRepoInput', s.self_update_repo_url);
    setV('msUpdateWebuiInput', s.self_update_webui_url);
  }

  async function loadManagerSettings() {
    if (!overview || !overview.connected) return;
    try {
      const data = await api('/manager/settings');
      applyMgrSettingsData(data || {});
      mgrSettingsLoaded = true;
    } catch (_) {}
  }

  async function saveManagerSettings() {
    if (mgrSettingsSaving) return;
    const strV = (id) => ($('' + id) ? String($(id).value || '').trim() : '');
    const intV = (id, def) => {
      const el = $(id);
      const n = el ? parseInt(String(el.value || ''), 10) : NaN;
      return Number.isFinite(n) ? n : def;
    };
    const boolV = (id) => Boolean($(id) && $(id).checked);
    const body = {
      pypi_index_url: strV('msPypiInput'),
      git_mirror_prefix: strV('msGitMirrorInput'),
      http_proxy: strV('msHttpProxyInput'),
      https_proxy: strV('msHttpsProxyInput'),
      browser_path: strV('msBrowserPathInput'),
      browser_cdp_port: intV('msTaskCdpPortInput', 9222),
      login_browser_cdp_port: intV('msLoginCdpPortInput', 9223),
      browser_idle_timeout_sec: intV('msBrowserIdleInput', 300),
      default_task_timeout_sec: intV('msTaskTimeoutInput', 1800),
      default_login_ttl_sec: intV('msLoginTtlInput', 300),
      log_retention_days: intV('msLogRetentionInput', 7),
      native_sidecar_port: intV('msNativePortInput', 9225),
      native_sidecar_idle_timeout_minutes: intV('msNativeIdleInput', 10),
      game_idle_timeout_minutes: intV('msGameIdleInput', 15),
      browser_headless: boolV('msBrowserHeadlessCheck'),
      browser_mute_audio: boolV('msBrowserMuteCheck'),
      auto_wake_on_proxy: boolV('msAutoWakeProxyCheck'),
      self_update_auto_check: boolV('msAutoCheckUpdateCheck'),
      self_update_auto_apply: boolV('msAutoApplyUpdateCheck'),
      self_update_check_time: strV('msCheckTimeInput') || '04:00',
      self_update_branch: strV('msUpdateBranchInput') || 'main',
      self_update_repo_url: strV('msUpdateRepoInput'),
      self_update_webui_url: strV('msUpdateWebuiInput'),
    };
    mgrSettingsSaving = true;
    try {
      const saved = await api('/manager/settings', {
        method: 'PUT',
        body: JSON.stringify(body),
      });
      if (saved && typeof saved === 'object') applyMgrSettingsData(saved);
      const okMsg = t('mgrSettings.saved');
      if ($('mgrSettingsMsg')) $('mgrSettingsMsg').textContent = okMsg;
      showToast(okMsg, false);
    } catch (err) {
      const errMsg = (err && err.message) || t('errors.saveMgrSettings');
      if ($('mgrSettingsMsg')) $('mgrSettingsMsg').textContent = errMsg;
      showToast(errMsg, true);
    } finally {
      mgrSettingsSaving = false;
    }
  }

  async function loadQueue(options) {
    const opts = options && typeof options === 'object' ? options : {};
    const seq = ++queueSeq;
    try {
      const snap = await api('/queue');
      if (seq !== queueSeq) return;
      const data = snap && typeof snap === 'object' ? snap : {};
      const sig = JSON.stringify(data);
      if (opts.onlyIfChanged && sig === queueRenderSignature) return;
      queueData = data;
      queueRenderSignature = sig;
      renderQueuePage();
    } catch (err) {
      if (seq !== queueSeq) return;
      if (!opts.silent) showToast((err && err.message) || t('queue.loadFailed'), true);
    }
  }

  async function queueAction(action, payload) {
    try {
      const data = await api('/queue/action', {
        method: 'POST',
        body: JSON.stringify(Object.assign({ action }, payload || {})),
      });
      queueSeq += 1;
      if (data && typeof data === 'object') {
        queueData = data;
        queueRenderSignature = JSON.stringify(data);
      }
      renderQueuePage();
      showToast(t('queue.actionDone'), false);
      await refreshOverviewOnly();
    } catch (err) {
      showToast((err && err.message) || t('queue.actionFailed'), true);
    }
  }

  // ── Gateway batch probe ──

  let probeRows = new Map();
  let probeGameIds = [];
  let probeAutoRan = false;

  function probeGameLabel(gid) {
    const item = getCatalogItem(gid);
    if (item && item.spec) return gameDisplay(item.spec);
    return gid;
  }

  function renderProbeGameOptions() {
    const list = $('probeResultsList');
    if (!list) return;
    const entries = getSwitcherEntries().filter((entry) => entry && entry.spec && entry.spec.id);
    const ids = entries.map((entry) => entry.spec.id);
    if (!ids.length) {
      probeRows = new Map();
      probeGameIds = [];
      list.replaceChildren(createEl('div', 'probe-empty muted', t('probe.noGames')));
      return;
    }
    const same = ids.length === probeGameIds.length && ids.every((gid, i) => gid === probeGameIds[i]);
    if (same && probeRows.size) return;
    probeGameIds = ids;
    probeRows = new Map();
    list.replaceChildren();
    ids.forEach((gid) => {
      const entry = createProbeRow(gid);
      setProbeState(entry, 'idle', t('probe.statusUntested'));
      entry.detail.textContent = t('probe.detailClickTest');
      entry.row.onclick = (ev) => {
        if (ev && ev.target && typeof ev.target.closest === 'function' && ev.target.closest('details')) return;
        runGatewayProbes([gid]);
      };
      entry.main.onkeydown = (ev) => {
        if (ev && (ev.key === 'Enter' || ev.key === ' ')) {
          ev.preventDefault();
          runGatewayProbes([gid]);
        }
      };
      probeRows.set(gid, entry);
      list.appendChild(entry.row);
    });
    const summary = $('probeSummary');
    if (summary) summary.classList.add('hidden');
  }

  function createProbeRow(gid) {
    const row = createEl('article', 'probe-result-row is-idle');
    const main = createEl('div', 'probe-result-main');
    main.setAttribute('role', 'button');
    main.setAttribute('tabindex', '0');
    const title = createEl('span', 'probe-result-title', probeGameLabel(gid));
    const trigger = createEl('span', 'probe-result-trigger mono-sub', gid);
    const state = createEl('span', 'probe-state is-idle');
    const stateText = createEl('span', '', t('probe.statusUntested'));
    state.append(createEl('span', 'probe-state-dot', ''), stateText);
    const meta = createEl('span', 'probe-result-meta', '');
    main.append(title, trigger, state, meta);
    const detail = createEl('div', 'probe-result-detail', '');
    row.append(main, detail);
    return { row, main, state, stateText, meta, detail, resultKind: 'idle', running: false };
  }

  function setProbeState(entry, kind, label) {
    entry.row.className = `probe-result-row is-${kind}`;
    entry.state.className = `probe-state is-${kind}`;
    entry.stateText.textContent = label;
    entry.resultKind = kind;
  }

  function updateProbeSummary(path) {
    const summary = $('probeSummary');
    if (!summary) return;
    if (!probeRows.size) {
      summary.classList.add('hidden');
      return;
    }
    const counts = { ok: 0, notRunning: 0, notInstalled: 0, err: 0, idle: 0, testing: 0 };
    probeRows.forEach((entry) => {
      const kind = entry.resultKind || 'idle';
      if (counts[kind] !== undefined) counts[kind] += 1;
      else counts.err += 1;
    });
    if (!counts.ok && !counts.notRunning && !counts.notInstalled && !counts.err && !counts.testing) {
      summary.classList.add('hidden');
      return;
    }
    summary.classList.remove('hidden');
    const parts = [t('probe.summaryPassed', { ok: counts.ok, total: probeRows.size })];
    if (counts.testing) parts.push(t('probe.summaryTesting', { count: counts.testing }));
    if (counts.notRunning) parts.push(t('probe.summaryNotRunning', { count: counts.notRunning }));
    if (counts.notInstalled) parts.push(t('probe.summaryNotInstalled', { count: counts.notInstalled }));
    if (counts.err) parts.push(t('probe.summaryFailed', { count: counts.err }));
    if (counts.idle) parts.push(t('probe.summaryUntested', { count: counts.idle }));
    const pathInput = $('probePathInput');
    const currentPath = path || ((pathInput && pathInput.value) || '/api/health').trim() || '/api/health';
    parts.push(t('probe.summaryPath', { path: currentPath }));
    summary.textContent = parts.join(' · ');
  }

  function updateProbeButton() {
    const btn = $('runProbeBtn');
    if (!btn) return;
    let running = false;
    probeRows.forEach((entry) => {
      if (entry.running) running = true;
    });
    btn.disabled = running;
  }

  async function runGatewayProbes(gids) {
    const pathInput = $('probePathInput');
    const path = ((pathInput && pathInput.value) || '/api/health').trim() || '/api/health';
    const requested = Array.isArray(gids) && gids.length ? gids : probeGameIds;
    const targets = requested.filter((gid) => probeRows.has(gid) && !probeRows.get(gid).running);
    if (!targets.length) return;
    targets.forEach((gid) => {
      const entry = probeRows.get(gid);
      entry.running = true;
      entry.meta.textContent = '';
      entry.detail.textContent = t('probe.waiting');
      setProbeState(entry, 'testing', t('probe.statusTesting'));
    });
    updateProbeButton();
    updateProbeSummary(path);
    await Promise.all(
      targets.map(async (gid) => {
        const started = Date.now();
        const entry = probeRows.get(gid);
        try {
          const res = await api('/gateway/probe', {
            method: 'POST',
            body: JSON.stringify({ game_id: gid, path }),
          });
          const elapsed = Date.now() - started;
          entry.meta.textContent = `${t('probe.duration')} ${elapsed} ms`;
          if (!res || res.ok !== false) {
            setProbeState(entry, 'ok', t('probe.statusOk'));
            const details = createEl('details', 'probe-response');
            details.appendChild(createEl('summary', '', t('probe.viewResponse')));
            details.appendChild(
              createEl(
                'pre',
                '',
                JSON.stringify(res && res.response !== undefined ? res.response : res, null, 2)
              )
            );
            entry.detail.replaceChildren(details);
          } else {
            const code = String(res.code || '');
            if (code === 'GAME_NOT_RUNNING') {
              setProbeState(entry, 'warn', t('probe.statusNotRunning'));
              entry.detail.textContent = t('probe.detailNotRunning');
            } else if (code === 'GAME_NOT_INSTALLED') {
              setProbeState(entry, 'muted', t('probe.statusNotInstalled'));
              entry.detail.textContent = t('probe.detailNotInstalled');
            } else if (code === 'GAME_NOT_SUPPORTED') {
              setProbeState(entry, 'err', t('probe.statusNotSupported'));
              entry.detail.textContent = t('probe.detailNotSupported');
            } else {
              setProbeState(entry, 'err', t('probe.statusErr'));
              entry.detail.textContent = res.error || t('probe.statusErr');
            }
          }
        } catch (err) {
          const elapsed = Date.now() - started;
          entry.meta.textContent = `${t('probe.duration')} ${elapsed} ms`;
          setProbeState(entry, 'err', t('probe.statusErr'));
          entry.detail.textContent = (err && err.message) || String(err);
        } finally {
          entry.running = false;
        }
      })
    );
    updateProbeButton();
    updateProbeSummary(path);
  }

  function bindEvents() {
    $('reloadAllBtn').onclick = refreshOverview;
    document.querySelectorAll('.nav-item').forEach((btn) => {
      btn.onclick = () => setActivePage(btn.getAttribute('data-page'));
    });
    document.querySelectorAll('#systemSubnav .subnav-item').forEach((btn) => {
      btn.onclick = () => setSystemTab(btn.getAttribute('data-system-tab'));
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
    if ($('queueCompleteLoginBtn')) {
      $('queueCompleteLoginBtn').onclick = () => {
        const snap = queueData || (overview && overview.queue) || {};
        const loginCur = queueParts(snap).loginCurrent;
        if (loginCur && loginCur.task_id) queueAction('complete_session', { task_id: loginCur.task_id });
      };
    }
    if ($('qSubmitBtn')) {
      $('qSubmitBtn').onclick = () => {
        const gid = ($('qSubmitGameSelect') && $('qSubmitGameSelect').value) || '';
        if (!gid) {
          showToast(t('store.needConnect'), true);
          return;
        }
        const kind = ($('qSubmitKindSelect') && $('qSubmitKindSelect').value) || 'run_tasks';
        const accountTag = (($('qSubmitAccountInput') && $('qSubmitAccountInput').value) || 'default').trim() || 'default';
        const tasksText = (($('qSubmitTasksInput') && $('qSubmitTasksInput').value) || '').trim();
        const priority = parseInt(($('qSubmitPriorityInput') && $('qSubmitPriorityInput').value) || '0', 10) || 0;
        const timeoutSec = parseInt(($('qSubmitTimeoutInput') && $('qSubmitTimeoutInput').value) || '1800', 10) || 1800;
        const payload = {};
        if (kind === 'run_tasks') payload.tasks = tasksText.split(/[,，]/).map((x) => x.trim()).filter(Boolean);
        else if (kind === 'single_task') payload.task = tasksText || 'DailyTask';
        queueAction('submit_task', { game_id: gid, kind, account_tag: accountTag, payload, priority, timeout_sec: timeoutSec });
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
          body: JSON.stringify(body),
        });
        // C1：只有保存成功才清空令牌并清 dirty
        if ($('accessTokenInput')) $('accessTokenInput').value = '';
        connDirty = false;
        showToast(t('conn.saved'), false);
        await refreshOverview();
      } catch (err) {
        showToast((err && err.message) || t('errors.saveConn'), true);
      }
    };

    ['serverUrlInput', 'publicUrlInput', 'accessTokenInput'].forEach((id) => {
      const el = $(id);
      if (!el) return;
      const markConnDirty = () => { connDirty = true; };
      el.addEventListener('input', markConnDirty);
      el.addEventListener('change', markConnDirty);
    });

    [
      'gameCfgPortInput',
      'gameCfgBrowserModeSelect',
      'gameCfgRepoInput',
      'gameCfgBranchInput',
      'gameCfgAutoStartCheck',
      'gameCfgAutoRestartCheck',
      'gameCfgAutoWakeCheck',
      'gameCfgExtraEnvInput',
    ].forEach((id) => {
      const el = $(id);
      if (!el) return;
      const markAdvDirty = () => { advConfigDirty = true; };
      el.addEventListener('input', markAdvDirty);
      el.addEventListener('change', markAdvDirty);
    });

    $('testConnBtn').onclick = async () => {
      try {
        const res = await api('/connection/test', { method: 'POST' });
        showToast(`${t('conn.testOk')} (v${(res.health && res.health.version) || ''})`, false);
        await refreshOverview();
      } catch (err) {
        showToast(err.message || t('conn.testFail'), true);
      }
    };

    if ($('migrateLegacyBtn')) {
      $('migrateLegacyBtn').onclick = async () => {
        try {
          const res = await api('/migrate-legacy-okww', { method: 'POST' });
          const ok = res && typeof res === 'object' ? res : {};
          showToast(t('conn.migrated', { imported: ok.imported || 0, skipped: ok.skipped || 0 }), false);
          await refreshOverview();
        } catch (err) {
          showToast((err && err.message) || t('conn.testFail'), true);
        }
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
          syncManagerUpdatePolling();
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
        setSystemTab('connection');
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
    if ($('reinstallGameBtn')) $('reinstallGameBtn').onclick = () => runGameAction('reinstall');
    $('restartGameBtn').onclick = () => runGameAction('restart');
    $('uninstallGameBtn').onclick = () => runGameAction('uninstall');

    if ($('saveGameAdvConfigBtn')) {
      $('saveGameAdvConfigBtn').onclick = async () => {
        if (gameAdvConfigSaving) return;
        const gid = $('storeGameSelect').value;
        if (!gid) return;
        const extra_env = {};
        const rawEnv = ($('gameCfgExtraEnvInput') && $('gameCfgExtraEnvInput').value) || '';
        rawEnv.split('\n').forEach((line) => {
          const trimmed = line.trim();
          if (!trimmed || trimmed.startsWith('#')) return;
          const eq = trimmed.indexOf('=');
          if (eq > 0) extra_env[trimmed.slice(0, eq).trim()] = trimmed.slice(eq + 1).trim();
        });
        const body = {
          port: parseInt(($('gameCfgPortInput') && $('gameCfgPortInput').value) || '0', 10) || undefined,
          browser_mode: ($('gameCfgBrowserModeSelect') && $('gameCfgBrowserModeSelect').value) || 'cdp',
          repo_url: ($('gameCfgRepoInput') && $('gameCfgRepoInput').value.trim()) || '',
          branch: ($('gameCfgBranchInput') && $('gameCfgBranchInput').value.trim()) || '',
          auto_start: Boolean($('gameCfgAutoStartCheck') && $('gameCfgAutoStartCheck').checked),
          auto_restart: Boolean($('gameCfgAutoRestartCheck') && $('gameCfgAutoRestartCheck').checked),
          auto_wake: Boolean($('gameCfgAutoWakeCheck') && $('gameCfgAutoWakeCheck').checked),
          extra_env,
        };
        gameAdvConfigSaving = true;
        try {
          await api(`/games/${encodeURIComponent(gid)}/config`, {
            method: 'PUT',
            body: JSON.stringify(body),
          });
          advConfigDirty = false;
          const msg = t('store.advConfigSaved', { game: gid });
          if ($('gameAdvConfigMsg')) $('gameAdvConfigMsg').textContent = msg;
          showToast(msg, false);
          await refreshOverviewOnly();
        } catch (err) {
          const msg = (err && err.message) || t('errors.saveAdvConfig');
          if ($('gameAdvConfigMsg')) $('gameAdvConfigMsg').textContent = msg;
          showToast(msg, true);
        } finally {
          gameAdvConfigSaving = false;
        }
      };
    }

    if ($('stopAllBrowserBtn')) {
      $('stopAllBrowserBtn').onclick = () => runBrowserAction('stop', 'all', false);
    }
    if ($('shotPoolTaskBtn')) {
      $('shotPoolTaskBtn').onclick = () => {
        shotPool = 'task';
        $('shotPoolTaskBtn').classList.add('is-active');
        if ($('shotPoolLoginBtn')) $('shotPoolLoginBtn').classList.remove('is-active');
        if (autoShotEnabled) captureBrowserShot();
      };
    }
    if ($('shotPoolLoginBtn')) {
      $('shotPoolLoginBtn').onclick = () => {
        shotPool = 'login';
        $('shotPoolLoginBtn').classList.add('is-active');
        if ($('shotPoolTaskBtn')) $('shotPoolTaskBtn').classList.remove('is-active');
        if (autoShotEnabled) captureBrowserShot();
      };
    }
    if ($('captureShotBtn')) $('captureShotBtn').onclick = () => captureBrowserShot();
    if ($('autoShotToggleBtn')) {
      $('autoShotToggleBtn').onclick = () => setAutoShotEnabled(!autoShotEnabled);
    }
    if ($('autoShotIntervalInput')) {
      const intervalInput = $('autoShotIntervalInput');
      intervalInput.onfocus = () => {
        if (typeof intervalInput.select === 'function') intervalInput.select();
      };
      intervalInput.onchange = () => {
        const parsed = parseFloat(String(intervalInput.value || ''));
        const clamped = Number.isFinite(parsed) ? Math.max(1, Math.min(3600, parsed)) : 3;
        autoShotIntervalSec = Math.round(clamped * 10) / 10;
        intervalInput.value = String(autoShotIntervalSec);
        if (autoShotEnabled) startAutoShotTimer();
      };
      intervalInput.onkeydown = (ev) => {
        if (ev && ev.key === 'Enter') {
          if (typeof ev.preventDefault === 'function') ev.preventDefault();
          if (typeof intervalInput.blur === 'function') intervalInput.blur();
        }
      };
    }
    if ($('browserShotBox')) {
      $('browserShotBox').onclick = () => captureBrowserShot();
      $('browserShotBox').onkeydown = (ev) => {
        if (ev && (ev.key === 'Enter' || ev.key === ' ')) {
          if (typeof ev.preventDefault === 'function') ev.preventDefault();
          captureBrowserShot();
        }
      };
    }
    if ($('shotFullscreenBtn')) {
      $('shotFullscreenBtn').onclick = (ev) => {
        if (ev && typeof ev.stopPropagation === 'function') ev.stopPropagation();
        openShotFullscreen();
      };
    }
    if ($('shotViewerCloseBtn')) $('shotViewerCloseBtn').onclick = closeShotViewer;
    if ($('shotViewerImg')) {
      $('shotViewerImg').onclick = (ev) => {
        if (ev && typeof ev.stopPropagation === 'function') ev.stopPropagation();
        captureBrowserShot();
      };
    }
    if ($('shotViewerOverlay')) {
      $('shotViewerOverlay').onclick = (ev) => {
        if (ev && ev.target === $('shotViewerOverlay')) closeShotViewer();
      };
    }
    if (typeof document.addEventListener === 'function') {
      document.addEventListener('keydown', (ev) => {
        if (ev && ev.key === 'Escape') closeShotViewer();
      });
      document.addEventListener('fullscreenchange', () => {
        if (!document.fullscreenElement) closeShotViewer();
      });
    }

    if ($('logsRefreshBtn')) $('logsRefreshBtn').onclick = () => loadRecentLogs();
    if ($('logsFilesRefreshBtn')) $('logsFilesRefreshBtn').onclick = loadLogFiles;
    if ($('logsCleanupBtn')) {
      $('logsCleanupBtn').onclick = async () => {
        if (!(await confirmDialog(t('logs.confirmCleanup')))) return;
        try {
          const res = await api('/logs/cleanup', { method: 'POST', body: '{}' });
          showToast(t('logs.cleanupDone', { count: (res && res.deleted_count) || 0 }), false);
          await loadLogFiles();
        } catch (err) {
          showToast((err && err.message) || t('logs.loadFailed'), true);
        }
      };
    }
    if ($('logsAutoScrollCheck')) {
      $('logsAutoScrollCheck').onchange = () => {
        if (!$('logsAutoScrollCheck').checked) return;
        const box = $('logsTerminalBox');
        if (box) box.scrollTop = box.scrollHeight;
      };
    }
    if ($('logsAutoIntervalInput')) {
      $('logsAutoIntervalInput').onchange = () => {
        getLogsAutoInterval();
        if ($('logsAutoRefreshCheck') && $('logsAutoRefreshCheck').checked) startLogsAutoTimer();
      };
    }
    if ($('logsLevelSelect')) $('logsLevelSelect').onchange = () => loadRecentLogs({ forceBottom: true });
    if ($('logsKeywordInput')) $('logsKeywordInput').onchange = () => loadRecentLogs({ forceBottom: true });
    if ($('logsLimitInput')) $('logsLimitInput').onchange = () => loadRecentLogs({ forceBottom: true });
    if ($('logsAutoRefreshCheck')) {
      $('logsAutoRefreshCheck').onchange = () => {
        if ($('logsAutoRefreshCheck').checked) startLogsAutoTimer();
        else if (logsAutoTimer) { clearInterval(logsAutoTimer); logsAutoTimer = null; }
      };
    }

    if ($('rollbackMgrUpdateBtn')) {
      $('rollbackMgrUpdateBtn').onclick = async () => {
        if (!(await confirmDialog(t('mgrUpdate.confirmRollback')))) return;
        const preSha = String((overview && overview.manager_update && overview.manager_update.current_sha) || '').trim();
        try {
          await api('/manager/update/rollback', {
            method: 'POST',
            body: JSON.stringify({ restart: true, force: false }),
          });
          showToast(t('mgrUpdate.rollbackStarted'), false);
          startMgrReconnectPolling(preSha, false);
        } catch (err) {
          showToast((err && err.message) || t('errors.rollback'), true);
        }
      };
    }
    if ($('restartMgrBtn')) {
      $('restartMgrBtn').onclick = async () => {
        if (!(await confirmDialog(t('mgrUpdate.confirmRestart')))) return;
        const preSha = String((overview && overview.manager_update && overview.manager_update.current_sha) || '').trim();
        try {
          await api('/manager/restart', {
            method: 'POST',
            body: JSON.stringify({ force: false }),
          });
          showToast(t('mgrUpdate.restartStarted'), false);
          startMgrReconnectPolling(preSha, false);
        } catch (err) {
          showToast((err && err.message) || t('errors.restart'), true);
        }
      };
    }
    if ($('reloadMgrSettingsBtn')) $('reloadMgrSettingsBtn').onclick = loadManagerSettings;
    if ($('saveMgrSettingsBtn')) $('saveMgrSettingsBtn').onclick = saveManagerSettings;
    if ($('runProbeBtn')) $('runProbeBtn').onclick = runGatewayProbes;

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
      const gid = activeSchedGameId || selectedGameId || $('storeGameSelect').value;
      if (!gid) return;
      // C2：提交前校验目标游戏确实有调度项，避免把旧表单值写到新游戏
      if (schedFormDisabled || !getScheduleItem(gid)) {
        const errText = t('sched.missing');
        setSchedMsg(errText, 'err');
        showToast(errText, true);
        return;
      }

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
        const errText = (err && err.message) || t('errors.saveSchedule');
        setSchedMsg(errText, 'err');
        showToast(errText, true);
      } finally {
        setSchedSaving(false);
      }
    }

    $('saveSchedBtn').onclick = saveSchedule;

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
        // C25：账号搜索防抖，避免每敲一个字符全表重渲染
        if (accSearchTimer) clearTimeout(accSearchTimer);
        accSearchTimer = setTimeout(() => {
          accSearchTimer = null;
          accSearchText = ($('accSearchInput') && $('accSearchInput').value) || '';
          renderAccountsSection();
        }, 180);
      });
    }
  }

  const readyPromise = sdk && sdk.ready ? Promise.resolve(sdk.ready) : Promise.resolve();
  readyPromise.then(() => {
    LOCALE = resolveLocale();
    applyI18n();
    bindEvents();
    setActivePage('home');
    startPageAutoTimer();
    if (typeof document !== 'undefined' && typeof document.addEventListener === 'function') {
      document.addEventListener('visibilitychange', () => {
        if (isPageHidden()) return;
        if (activePage === 'logs' && $('logsAutoRefreshCheck') && $('logsAutoRefreshCheck').checked) {
          void loadRecentLogs();
        }
        if (activePage === 'browser' && autoShotEnabled && !autoShotTimer) startAutoShotTimer();
        if (activePage === 'home') void refreshOverviewOnly({ onlyIfChanged: true, silent: true });
        else void autoRefreshActivePage();
      });
    }
    if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
      window.addEventListener('beforeunload', () => {
        stopJobPolling();
        stopMgrUpdateJobPolling();
        stopMgrReconnectPolling();
        stopAuxTimers();
        if (pageAutoTimer) { clearInterval(pageAutoTimer); pageAutoTimer = null; }
        if (toastTimer) { clearTimeout(toastTimer); toastTimer = null; }
        if (accSearchTimer) { clearTimeout(accSearchTimer); accSearchTimer = null; }
      });
    }
    refreshOverview();
  }).catch((err) => {
    if (typeof document !== 'undefined' && document.body) {
      const p = document.createElement('p');
      p.style.padding = '24px';
      p.style.fontSize = '16px';
      p.textContent = '视图初始化失败：' + String((err && err.message) || err);
      document.body.replaceChildren(p);
    }
  });
})();
