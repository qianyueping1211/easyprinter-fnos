(function () {
  'use strict';

  var URLS = {
    overview: '/api/system/update/overview',
    status: '/api/system/update/status',
    check: '/api/system/update/check',
    hotfix: '/api/system/update/hotfix/apply',
    docker: '/api/system/update/docker/request'
  };
  var CACHE_KEY = 'easyprinterFnosUpdateCandidate';
  var SEEN_KEY = 'easyprinterFnosUpdateSeen';
  var latest = null;
  var lastStatus = {};
  var progressActive = false;
  var refreshBusy = false;
  var autoStartConsumed = false;

  function byId(id) { return document.getElementById(id); }
  function wait(ms) { return new Promise(function (resolve) { setTimeout(resolve, ms); }); }
  function jsonFetch(url, options) {
    options = options || {};
    options.credentials = 'same-origin';
    options.cache = 'no-store';
    if (options.method && options.method !== 'GET') {
      options.headers = Object.assign({'Content-Type': 'application/json'}, options.headers || {});
      if (options.body === undefined) options.body = '{}';
    }
    return fetch(url, options).then(async function (response) {
      var data = {};
      try { data = await response.json(); } catch (_) {}
      if (!response.ok || data.success === false) {
        throw new Error(data.message || data.error_code || ('HTTP ' + response.status));
      }
      return data.data !== undefined ? data.data : data;
    });
  }

  function hasUpdate(candidate) {
    return !!(candidate && (candidate.docker_update_available || candidate.hotfix_update_available));
  }
  function candidateKey(candidate) {
    if (!candidate) return '';
    return String(candidate.version || '') + '|' + String((candidate.hotfix || {}).version || '') + '|' +
      (candidate.docker_update_available ? 'D' : '') + (candidate.hotfix_update_available ? 'H' : '');
  }
  function cacheCandidate(candidate) {
    try {
      if (hasUpdate(candidate)) sessionStorage.setItem(CACHE_KEY, JSON.stringify(candidate));
      else sessionStorage.removeItem(CACHE_KEY);
    } catch (_) {}
  }
  function readCachedCandidate() {
    try {
      var value = JSON.parse(sessionStorage.getItem(CACHE_KEY) || 'null');
      return value && typeof value === 'object' ? value : null;
    } catch (_) { return null; }
  }

  function ensureLayer() {
    if (byId('epUpdateLayer')) return;
    var style = document.createElement('style');
    style.id = 'ep-update-progress-style';
    style.textContent =
      '.ep-update-layer{position:fixed;inset:0;z-index:2147483000;background:rgba(15,23,42,.54);display:none;align-items:center;justify-content:center;padding:20px;backdrop-filter:blur(2px)}' +
      '.ep-update-layer.show{display:flex}.ep-update-dialog{width:min(540px,100%);background:var(--bg-card,#fff);color:var(--text-primary,#111827);border:1px solid var(--border-color,#e5e7eb);border-radius:16px;box-shadow:0 24px 80px rgba(0,0,0,.25);padding:22px}' +
      '.ep-update-title{font-size:19px;font-weight:750;margin-bottom:8px}.ep-update-copy{font-size:13px;line-height:1.75;color:var(--text-secondary,#667085);white-space:pre-wrap;word-break:break-word}' +
      '.ep-update-progress{height:9px;border-radius:999px;background:var(--bg-secondary,#eef2f7);overflow:hidden;margin:18px 0 10px}.ep-update-progress>span{display:block;height:100%;width:38%;border-radius:inherit;background:var(--primary,#1677ff);animation:epUpdateSlide 1.25s ease-in-out infinite}' +
      '.ep-update-progress.done>span{animation:none;width:100%}.ep-update-actions{display:flex;justify-content:flex-end;gap:9px;flex-wrap:wrap;margin-top:18px}.ep-update-error{color:#d93025}.ep-update-success{color:#169b62}' +
      '@keyframes epUpdateSlide{0%{transform:translateX(-110%)}50%{transform:translateX(105%)}100%{transform:translateX(260%)}}';
    document.head.appendChild(style);
    var layer = document.createElement('div');
    layer.id = 'epUpdateLayer';
    layer.className = 'ep-update-layer';
    layer.setAttribute('aria-hidden', 'true');
    layer.innerHTML = '<div class="ep-update-dialog" role="dialog" aria-modal="true" aria-labelledby="epUpdateTitle">' +
      '<div id="epUpdateTitle" class="ep-update-title">EasyPrinter 更新</div>' +
      '<div id="epUpdateCopy" class="ep-update-copy">正在读取更新状态…</div>' +
      '<div id="epUpdateProgress" class="ep-update-progress" style="display:none"><span></span></div>' +
      '<div id="epUpdateActions" class="ep-update-actions"></div></div>';
    document.body.appendChild(layer);
  }
  function setActions(items) {
    var box = byId('epUpdateActions');
    if (!box) return;
    box.innerHTML = '';
    (items || []).forEach(function (item) {
      var node = document.createElement(item.href ? 'a' : 'button');
      node.className = 'btn ' + (item.primary ? 'btn-primary' : 'btn-default');
      node.textContent = item.label;
      if (item.href) node.href = item.href;
      else node.type = 'button';
      if (item.disabled) node.disabled = true;
      if (item.click) node.addEventListener('click', item.click);
      box.appendChild(node);
    });
  }
  function showLayer(title, copy, options) {
    ensureLayer();
    options = options || {};
    var layer = byId('epUpdateLayer');
    byId('epUpdateTitle').textContent = title;
    var copyEl = byId('epUpdateCopy');
    copyEl.textContent = copy || '';
    copyEl.className = 'ep-update-copy' + (options.error ? ' ep-update-error' : '') + (options.success ? ' ep-update-success' : '');
    var progress = byId('epUpdateProgress');
    progress.style.display = options.progress ? 'block' : 'none';
    progress.className = 'ep-update-progress' + (options.done ? ' done' : '');
    setActions(options.actions || []);
    layer.classList.add('show');
    layer.setAttribute('aria-hidden', 'false');
  }
  function hideLayer() {
    if (progressActive) return;
    var layer = byId('epUpdateLayer');
    if (layer) {
      layer.classList.remove('show');
      layer.setAttribute('aria-hidden', 'true');
    }
  }

  function normalizeTopBadge() {
    var badge = byId('epUpdateBadge');
    if (!badge) return;
    badge.href = '/about?update=1';
    badge.title = '点击进入“关于 EasyPrinter”直接安装更新';
  }
  function updateButtons(candidate, status) {
    latest = candidate || latest || {};
    lastStatus = status || lastStatus || {};
    var hotfixButton = byId('applyHotfixBtn');
    var dockerButton = byId('dockerUpdateBtn');
    var rollbackButton = byId('rollbackHotfixBtn');
    if (hotfixButton) {
      hotfixButton.disabled = !latest.hotfix_update_available;
      hotfixButton.title = hotfixButton.disabled ? '当前没有可安装的程序热更新' : '安装已检测到的程序热更新';
    }
    if (dockerButton) {
      dockerButton.disabled = !latest.docker_update_available;
      dockerButton.title = dockerButton.disabled ? '当前没有可用的 Docker 更新' : '安装已检测到的 Docker 更新';
    }
    if (rollbackButton) rollbackButton.disabled = !lastStatus.rollback_available;
    var hotfixStatus = byId('hotfixStatus');
    var dockerStatus = byId('dockerUpdateStatus');
    if (hotfixStatus) {
      if (latest.hotfix_update_available) {
        hotfixStatus.textContent = '发现程序热更新：' + String((latest.hotfix || {}).version || latest.version || '新版本');
      } else {
        hotfixStatus.textContent = lastStatus.active_hotfix ?
          ('已安装热补丁 ' + lastStatus.active_hotfix + ' · 当前没有新的热更新') :
          '当前没有可安装的程序热更新';
      }
    }
    if (dockerStatus) {
      if (latest.docker_update_available) {
        dockerStatus.textContent = '发现 Docker ' + String(latest.version || '新版本') + ' · 可直接点击更新';
      } else {
        var result = lastStatus.docker_result || {};
        dockerStatus.textContent = result.status ?
          ('最近状态：' + result.status + (result.version ? ' · ' + result.version : '') + (result.message ? ' · ' + result.message : '')) :
          ('Docker 基础版本已是最新：' + String(lastStatus.base_version || ((latest.local || {}).base_version) || ''));
      }
    }
  }

  async function readOverview(force) {
    var data;
    if (force) {
      var checked = await jsonFetch(URLS.check, {method: 'POST'});
      var status = await jsonFetch(URLS.status);
      data = {latest: checked, status: status, error: ''};
    } else {
      data = await jsonFetch(URLS.overview);
    }
    latest = data.latest || {};
    lastStatus = data.status || {};
    cacheCandidate(latest);
    updateButtons(latest, lastStatus);
    normalizeTopBadge();
    return data;
  }

  function announce(candidate) {
    if (progressActive || !hasUpdate(candidate)) return;
    var key = candidateKey(candidate);
    try {
      if (sessionStorage.getItem(SEEN_KEY) === key) return;
      sessionStorage.setItem(SEEN_KEY, key);
    } catch (_) {}
    var parts = [];
    if (candidate.docker_update_available) parts.push('Docker ' + (candidate.version || '新版本'));
    if (candidate.hotfix_update_available) parts.push('程序热更新 ' + ((candidate.hotfix || {}).version || candidate.version || ''));
    var changelog = String(candidate.changelog || '').trim();
    var copy = '发现可用更新：' + parts.join(' / ') + (changelog ? '\n\n更新说明：' + changelog : '');
    if (location.pathname === '/about') {
      showLayer('发现 EasyPrinter 更新', copy, {actions: [
        {label: '稍后', click: hideLayer},
        {label: '立即更新', primary: true, click: function () { hideLayer(); startPreferred(); }}
      ]});
    } else {
      showLayer('发现 EasyPrinter 更新', copy, {actions: [
        {label: '稍后', click: hideLayer},
        {label: '立即更新', primary: true, href: '/about?update=1&start=1'}
      ]});
    }
  }

  function isSuccessStatus(value) {
    return ['success', 'succeeded', 'completed', 'complete', 'done', 'healthy', 'updated'].indexOf(String(value || '').toLowerCase()) >= 0;
  }
  function isFailureStatus(value) {
    return ['failed', 'failure', 'error', 'rolled_back', 'rollback', 'cancelled', 'canceled'].indexOf(String(value || '').toLowerCase()) >= 0;
  }
  function finishSuccess(text) {
    progressActive = false;
    showLayer('更新完成', text + '\n页面即将自动重新打开。', {progress: true, done: true, success: true, actions: []});
    try { sessionStorage.removeItem(CACHE_KEY); sessionStorage.removeItem(SEEN_KEY); } catch (_) {}
    setTimeout(function () { location.replace('/about?updated=1&_=' + Date.now()); }, 1200);
  }
  function finishError(text) {
    progressActive = false;
    showLayer('更新未完成', text, {error: true, actions: [
      {label: '关闭', click: hideLayer},
      {label: '重新读取状态', primary: true, click: function () { hideLayer(); readOverview(true).catch(function () {}); }}
    ]});
  }

  async function pollDocker(target, startedAt) {
    var deadline = startedAt + 10 * 60 * 1000;
    while (Date.now() < deadline) {
      await wait(2000);
      try {
        var status = await jsonFetch(URLS.status);
        var result = status.docker_result || {};
        if (target && String(result.version || '') === target && isSuccessStatus(result.status)) {
          finishSuccess(String(result.message || ('Docker ' + target + ' 已完成宿主机更新、健康检查和更新收尾。')));
          return;
        }
        if (target && String(result.version || '') === target && isFailureStatus(result.status)) {
          finishError('Docker 更新失败：' + String(result.message || result.status || '宿主机更新器返回失败'));
          return;
        }
        byId('epUpdateCopy').textContent = '正在更新 Docker ' + target + '…\n宿主机正在拉取镜像、重建容器并进行健康检查。服务重启期间页面可能短暂断开，请勿重复点击。';
      } catch (_) {
        byId('epUpdateCopy').textContent = 'Docker ' + target + ' 正在更新并重启服务…\n暂时无法连接 EasyPrinter 属于正常过程，完成后本页会自动恢复。';
      }
    }
    finishError('等待 Docker 更新超过 10 分钟。更新请求不会重复提交，请先确认 fnOS 宿主机更新器状态。');
  }

  async function pollHotfix(target, startedAt) {
    var deadline = startedAt + 4 * 60 * 1000;
    while (Date.now() < deadline) {
      await wait(1500);
      try {
        var status = await jsonFetch(URLS.status);
        if (target && String(status.active_hotfix || '') === target) {
          finishSuccess('程序热更新 ' + target + ' 已安装并重新加载服务。');
          return;
        }
        byId('epUpdateCopy').textContent = '正在安装程序热更新 ' + target + '…\n正在校验文件并重新加载 EasyPrinter 服务，请勿重复点击。';
      } catch (_) {
        byId('epUpdateCopy').textContent = '程序热更新 ' + target + ' 正在重新加载服务…\n连接短暂中断属于正常过程，完成后将自动刷新。';
      }
    }
    finishError('等待热更新重新加载超过 4 分钟，请重新读取更新状态。');
  }

  async function startDocker() {
    if (progressActive) return;
    var candidate = latest || readCachedCandidate() || {};
    if (!candidate.docker_update_available) { updateButtons(candidate, lastStatus); return; }
    var target = String(candidate.version || '');
    progressActive = true;
    showLayer('正在更新 EasyPrinter', '正在提交 Docker ' + target + ' 更新请求…\n完成后将自动刷新，请不要关闭或重复点击。', {progress: true, actions: []});
    var startedAt = Date.now();
    try {
      await jsonFetch(URLS.docker, {method: 'POST'});
      byId('epUpdateCopy').textContent = 'Docker ' + target + ' 更新请求已提交。\n宿主机正在拉取新镜像并准备重建容器…';
      pollDocker(target, startedAt);
    } catch (error) {
      progressActive = false;
      finishError('Docker 更新请求失败：' + error.message);
    }
  }

  async function startHotfix() {
    if (progressActive) return;
    var candidate = latest || readCachedCandidate() || {};
    if (!candidate.hotfix_update_available) { updateButtons(candidate, lastStatus); return; }
    var target = String((candidate.hotfix || {}).version || candidate.version || '');
    progressActive = true;
    showLayer('正在更新 EasyPrinter', '正在下载、校验并安装程序热更新 ' + target + '…\n完成后将自动刷新。', {progress: true, actions: []});
    var startedAt = Date.now();
    try {
      await jsonFetch(URLS.hotfix, {method: 'POST'});
      pollHotfix(target, startedAt);
    } catch (error) {
      progressActive = false;
      finishError('程序热更新失败：' + error.message);
    }
  }

  function startPreferred() {
    var candidate = latest || readCachedCandidate() || {};
    if (candidate.docker_update_available) startDocker();
    else if (candidate.hotfix_update_available) startHotfix();
  }

  window.checkFnosUpdate = async function () {
    var button = byId('checkUpdateBtn');
    var message = byId('updateMessage');
    if (button) button.disabled = true;
    if (message) message.textContent = '正在连接官方更新服务器…';
    try {
      var data = await readOverview(true);
      if (message) message.textContent = hasUpdate(data.latest) ?
        ('检查完成：发现 ' + String(data.latest.version || '新版本')) : '检查完成：当前已是最新版本';
      announce(data.latest);
    } catch (error) {
      if (message) message.textContent = '检查更新失败：' + error.message;
    } finally {
      if (button) button.disabled = false;
    }
  };
  window.applyHotfix = startHotfix;
  window.requestDockerUpdate = startDocker;

  async function refreshAndAnnounce() {
    if (refreshBusy || progressActive) return;
    refreshBusy = true;
    try {
      var data = await readOverview(false);
      announce(data.latest);
    } catch (_) {}
    refreshBusy = false;
  }

  async function boot() {
    ensureLayer();
    var cached = readCachedCandidate();
    if (cached) { latest = cached; updateButtons(cached, {}); }
    try {
      var data = await readOverview(false);
      var query = new URLSearchParams(location.search);
      if (location.pathname === '/about' && query.get('updated') === '1') {
        var message = byId('updateMessage');
        if (message) message.textContent = '更新完成，已重新打开当前页面。';
      }
      if (location.pathname === '/about' && query.get('start') === '1' && hasUpdate(data.latest) && !autoStartConsumed) {
        autoStartConsumed = true;
        try { sessionStorage.setItem(SEEN_KEY, candidateKey(data.latest)); } catch (_) {}
        startPreferred();
      } else {
        announce(data.latest);
      }
    } catch (error) {
      var message = byId('updateMessage');
      if (message) message.textContent = '更新状态读取失败：' + error.message;
    }
    normalizeTopBadge();
    setInterval(refreshAndAnnounce, 10 * 60 * 1000);
    if (window.MutationObserver) {
      var right = document.querySelector('.topbar-right');
      if (right) {
        new MutationObserver(function () {
          if (byId('epUpdateBadge')) {
            normalizeTopBadge();
            refreshAndAnnounce();
          }
        }).observe(right, {childList: true, subtree: true});
      }
    }
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
  else boot();
})();
