(function () {
  'use strict';

  function $(id) { return document.getElementById(id); }
  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  }
  async function jsonFetch(url, options) {
    var response = await fetch(url, options || {});
    var data = {};
    try { data = await response.json(); } catch (_) {}
    if (!response.ok || data.success === false) {
      throw new Error(data.message || data.error || ('HTTP ' + response.status));
    }
    return data.data !== undefined ? data.data : data;
  }

  var style = document.createElement('style');
  style.textContent = [
    '.ep-top-action{position:relative;display:inline-flex;align-items:center;gap:5px;white-space:nowrap}',
    '.ep-unread{min-width:17px;height:17px;padding:0 5px;border-radius:999px;background:#d93025;color:#fff;font-size:10px;display:inline-flex;align-items:center;justify-content:center}',
    '.ep-update-badge{border:1px solid #91caff;background:#e6f4ff;color:#0958d9;border-radius:8px;padding:5px 9px;font-size:12px;text-decoration:none}',
    '.ep-modal-mask{position:fixed;inset:0;z-index:12000;background:rgba(0,0,0,.42);display:flex;align-items:center;justify-content:center;padding:18px}',
    '.ep-modal{width:min(620px,100%);max-height:82vh;overflow:auto;background:var(--bg-card,#fff);border:1px solid var(--border-color,#e5e7eb);border-radius:16px;box-shadow:0 18px 60px rgba(0,0,0,.24);padding:20px}',
    '.ep-modal-head{display:flex;justify-content:space-between;gap:12px;align-items:center;margin-bottom:12px}',
    '.ep-modal-title{font-size:18px;font-weight:700}',
    '.ep-modal-actions{display:flex;justify-content:flex-end;gap:8px;flex-wrap:wrap;margin-top:18px}',
    '.ep-notice{padding:12px 0;border-bottom:1px solid var(--border-color,#e5e7eb)}',
    '.ep-notice:last-child{border-bottom:0}.ep-notice-title{font-weight:700}.ep-notice-time{font-size:12px;color:var(--text-secondary,#667085);margin-top:3px}.ep-notice-body{white-space:pre-wrap;line-height:1.65;margin-top:8px}',
    '.ep-password-panel{margin-top:12px;padding:12px;border:1px solid var(--border-color,#e5e7eb);border-radius:10px;background:var(--bg-secondary,#f8fafc)}',
    '.ep-password-row{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:9px}.ep-password-row input{flex:1;min-width:190px}'
  ].join('');
  document.head.appendChild(style);

  function showModal(title, buildBody, actions) {
    var mask = el('div', 'ep-modal-mask');
    var box = el('div', 'ep-modal');
    var head = el('div', 'ep-modal-head');
    head.appendChild(el('div', 'ep-modal-title', title));
    var close = el('button', 'btn btn-default btn-sm', '关闭');
    close.type = 'button';
    close.onclick = function () { mask.remove(); };
    head.appendChild(close);
    box.appendChild(head);
    var body = el('div');
    buildBody(body, mask);
    box.appendChild(body);
    if (actions && actions.length) {
      var row = el('div', 'ep-modal-actions');
      actions.forEach(function (action) {
        var button = el('button', action.primary ? 'btn btn-primary' : 'btn btn-default', action.text);
        button.type = 'button';
        button.onclick = function () { action.click(mask, button); };
        row.appendChild(button);
      });
      box.appendChild(row);
    }
    mask.appendChild(box);
    mask.onclick = function (event) { if (event.target === mask) mask.remove(); };
    document.body.appendChild(mask);
    return mask;
  }

  async function installCloudPasswordPanel() {
    var binding = $('bindingBanner');
    if (!binding || $('epCloudPasswordPanel')) return;
    var panel = el('div', 'ep-password-panel');
    panel.id = 'epCloudPasswordPanel';
    var title = el('div', '', 'Web 云打印密码');
    title.style.fontWeight = '700';
    var status = el('div', 'status-line', '正在读取密码状态…');
    status.id = 'epCloudPasswordStatus';
    var row = el('div', 'ep-password-row');
    var input = document.createElement('input');
    input.id = 'epCloudPasswordInput';
    input.type = 'password';
    input.autocomplete = 'new-password';
    input.className = 'form-control';
    input.placeholder = '留空表示不使用密码；设置时至少 4 个字符';
    var save = el('button', 'btn btn-primary btn-sm', '保存密码');
    save.type = 'button';
    var clear = el('button', 'btn btn-default btn-sm', '不使用密码');
    clear.type = 'button';
    row.appendChild(input); row.appendChild(save); row.appendChild(clear);
    panel.appendChild(title); panel.appendChild(status); panel.appendChild(row);
    binding.parentNode.insertBefore(panel, binding.nextSibling);

    async function refresh() {
      try {
        var data = await jsonFetch('/api/cloud/device-settings');
        status.textContent = data.web_password_enabled
          ? '已启用：访问 Web 云打印分享时需要输入密码。'
          : '未启用：获得分享链接的人可直接进入打印页面。';
        status.className = 'status-line ' + (data.web_password_enabled ? 'success-text' : '');
      } catch (error) {
        status.textContent = '读取失败：' + error.message;
        status.className = 'status-line error-text';
      }
    }
    async function savePassword(value) {
      save.disabled = true; clear.disabled = true;
      try {
        await jsonFetch('/api/cloud/device-settings', {
          method: 'POST', headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({access_password: value})
        });
        input.value = '';
        await refresh();
      } catch (error) {
        status.textContent = '保存失败：' + error.message;
        status.className = 'status-line error-text';
      } finally {
        save.disabled = false; clear.disabled = false;
      }
    }
    save.onclick = function () {
      var value = input.value || '';
      if (value.length < 4) { status.textContent = '密码至少 4 个字符；如不需要密码请点击“不使用密码”。'; status.className = 'status-line error-text'; return; }
      savePassword(value);
    };
    clear.onclick = function () { savePassword(''); };
    refresh();
  }

  function showFontReminder() {
    if ($('epFontReminderShown')) return;
    var sentinel = el('span'); sentinel.id = 'epFontReminderShown'; sentinel.hidden = true; document.body.appendChild(sentinel);
    async function ack() {
      try { await jsonFetch('/api/system/font-reminder/ack', {method:'POST', headers:{'Content-Type':'application/json'}, body:'{}'}); } catch (_) {}
    }
    showModal('首次使用：请检查 Windows 常用字体', function (body) {
      var p1 = el('p');
      p1.textContent = '如果 Word、Excel、PowerPoint 等文档打印后出现字体替换、分页变化、表格错位或版式变化，请进入【字体管理】导入您合法拥有的 Windows 常用字体。';
      var p2 = el('p');
      p2.textContent = '常见字体包括：微软雅黑、宋体、等线、黑体、仿宋、楷体等。导入字体后再重新生成预览，可明显提高 LibreOffice 文档还原一致性。';
      p2.style.color = 'var(--text-secondary,#667085)';
      body.appendChild(p1); body.appendChild(p2);
    }, [
      {text:'我已知晓', click: async function(mask){ await ack(); mask.remove(); }},
      {text:'前往字体管理', primary:true, click: async function(){ await ack(); location.href='/fonts'; }}
    ]);
  }

  function showNotifications(snapshot) {
    var notices = snapshot && Array.isArray(snapshot.notifications) ? snapshot.notifications : [];
    showModal('EasyPrinter 通知', function (body) {
      if (!notices.length) { body.appendChild(el('div', 'muted', '暂无通知')); return; }
      notices.forEach(function (notice) {
        var item = el('div', 'ep-notice');
        item.appendChild(el('div', 'ep-notice-title', notice.title || 'EasyPrinter 通知'));
        if (notice.created_at) item.appendChild(el('div', 'ep-notice-time', notice.created_at));
        item.appendChild(el('div', 'ep-notice-body', notice.content || ''));
        body.appendChild(item);
      });
    });
    var newest = notices.reduce(function(max, n){ return Math.max(max, Number(n.id || 0)); }, 0);
    if (newest > 0) jsonFetch('/api/system/notifications/read', {
      method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({id:newest})
    }).catch(function(){});
    var badge = $('epNoticeBadge'); if (badge) badge.remove();
  }

  function installTopbarStatus(data) {
    var right = document.querySelector('.topbar-right');
    if (!right) return;
    var notices = data.notifications || {};
    var noticeBtn = $('epNoticeButton');
    if (!noticeBtn) {
      noticeBtn = el('button', 'btn btn-default btn-sm ep-top-action', '🔔 通知');
      noticeBtn.type = 'button'; noticeBtn.id = 'epNoticeButton';
      right.insertBefore(noticeBtn, right.firstChild);
    }
    var unread = Number(notices.unread_count || 0);
    var old = $('epNoticeBadge'); if (old) old.remove();
    if (unread > 0) {
      var badge = el('span', 'ep-unread', unread > 99 ? '99+' : String(unread));
      badge.id = 'epNoticeBadge'; noticeBtn.appendChild(badge);
    }
    noticeBtn.onclick = function () { showNotifications(notices); };

    var update = data.update || {};
    if (data.update_available) {
      var updateLink = $('epUpdateBadge');
      if (!updateLink) {
        updateLink = el('a', 'ep-update-badge'); updateLink.id = 'epUpdateBadge'; updateLink.href = '/about';
        right.insertBefore(updateLink, right.firstChild);
      }
      var version = update.version || (update.hotfix && update.hotfix.version) || '新版本';
      updateLink.textContent = '↑ 发现新版本 ' + version;
      updateLink.title = '点击进入“关于 EasyPrinter”检查并安装更新';
    }
  }

  async function loadAdminPolishStatus() {
    if (!document.querySelector('.layout')) return;
    try {
      var data = await jsonFetch('/api/system/polish/status');
      installTopbarStatus(data || {});
      if (data && data.font_reminder_required && location.pathname !== '/fonts') showFontReminder();
    } catch (_) {}
  }

  function setupPrintModeSelector() {
    var form = $('uploadForm'), settings = document.querySelector('.local-settings-card');
    if (!form || !settings || $('epPrintMode')) return;
    var firstGroup = settings.querySelector('.form-group');
    var group = el('div', 'form-group');
    var label = el('label', 'form-label', '打印模式');
    var select = document.createElement('select');
    select.className = 'form-select'; select.id = 'epPrintMode';
    [
      ['STANDARD','普通文件打印'],
      ['INVOICE_2UP','发票上下拼接（2 个文件）'],
      ['ID_CARD','身份证正反面（2 个文件）'],
      ['DRIVER_LICENSE','驾驶证 / 行驶证正反面（2 个文件）'],
      ['HOUSEHOLD_REGISTER','户口簿正反面（2 个文件）'],
      ['COLLAGE','多图拼接（2–9 个文件）']
    ].forEach(function (item) {
      var option = document.createElement('option');
      option.value = item[0]; option.textContent = item[1]; select.appendChild(option);
    });
    group.appendChild(label); group.appendChild(select);
    settings.insertBefore(group, firstGroup || null);
  }

  document.addEventListener('DOMContentLoaded', function () {
    installCloudPasswordPanel();
    setupPrintModeSelector();
    loadAdminPolishStatus();
    if (document.querySelector('.layout')) setInterval(loadAdminPolishStatus, 10 * 60 * 1000);
  });
})();