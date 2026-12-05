(function () {
  'use strict';

  var customerDevices = [];
  var INSTALL_POLL_MS = 5000;
  var INSTALL_TIMEOUT_MS = 5 * 60 * 1000;

  function esc(value) {
    return String(value == null ? '' : value).replace(/[&<>"']/g, function (c) {
      return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c];
    });
  }

  function requestJson(url, options) {
    return fetch(url, options).then(function (response) {
      return response.json().catch(function () { return {}; }).then(function (data) {
        if (!response.ok || data.success === false) {
          var error = new Error(data.message || data.error || ('HTTP ' + response.status));
          error.status = response.status;
          error.data = data;
          throw error;
        }
        return data;
      });
    });
  }

  function isValidatedVendorCandidate(candidate) {
    if (!candidate) return false;
    var driver = String(candidate.driver || '').toLowerCase();
    var reason = String(candidate.reason || '').toLowerCase();
    return driver.indexOf('vendor-custom/') >= 0 || reason.indexOf('validated vendor custom') >= 0;
  }

  function validatedVendorDriver(device) {
    var candidates = (device && device.driver_candidates) || [];
    for (var i = 0; i < candidates.length; i += 1) {
      if (isValidatedVendorCandidate(candidates[i])) return candidates[i].driver || '';
    }
    return '';
  }

  function friendlyType(device) {
    var type = String((device && device.type) || '').toLowerCase();
    if (type === 'usb') return 'USB';
    if (type === 'airprint' || type === 'ipp') return '网络 / IPP';
    if (type === 'network' || type === 'lpd') return '网络';
    return '打印机';
  }

  function friendlyName(device) {
    var name = String((device && (device.make_model || device.display_name)) || '').trim();
    if (!name || /^usb\s*打印机$/i.test(name) || /^usb printer$/i.test(name)) return friendlyType(device) + '打印机';
    return name.replace(/\s*\(USB\)\s*$/i, '').trim();
  }

  function physicalKey(device) {
    return String((device && device.physical_id) || (device && device.uri) || '');
  }

  function dedupeClientSide(devices) {
    var seen = Object.create(null), result = [];
    (devices || []).forEach(function (device) {
      var key = physicalKey(device);
      if (key && seen[key]) return;
      if (key) seen[key] = true;
      result.push(device);
    });
    return result;
  }

  function statusCopy(device) {
    if (device.auto_add_safe) return {klass:'found', text:'✓ 已找到适配驱动，可以直接添加。'};
    if (validatedVendorDriver(device)) return {klass:'found', text:'✓ 已找到已验证的厂商驱动，可以直接添加。'};
    if (device.brand) return {klass:'notfound', text:'需要安装适配驱动，可在当前页面一键完成。'};
    return {klass:'notfound', text:'暂未找到适配驱动，请导入打印机厂商提供的 Linux 驱动。'};
  }

  function actionHtml(device, idx) {
    if (device.auto_add_safe || validatedVendorDriver(device)) {
      return '<button class="btn btn-primary btn-sm" onclick="customerQuickAdd(' + idx + ')">一键添加打印机</button>';
    }
    if (device.brand) {
      return '<button class="btn btn-primary btn-sm" onclick="customerInstallAndAdd(' + idx + ')">安装驱动并添加</button>' +
             '<button class="btn btn-default btn-sm" onclick="customerOpenDriverUpload(' + idx + ')">导入厂商驱动</button>';
    }
    return '<button class="btn btn-primary btn-sm" onclick="customerOpenDriverUpload(' + idx + ')">导入厂商驱动</button>';
  }

  function detailHtml(device, idx) {
    var details = [];
    if (device.uri) details.push('<div><b>连接：</b><code>' + esc(device.uri) + '</code></div>');
    if (device.auto_add_safe) details.push('<div><b>驱动：</b>系统已自动匹配</div>');
    else if (validatedVendorDriver(device)) details.push('<div><b>驱动：</b>已验证的厂商驱动</div>');
    return '<button type="button" class="btn btn-default btn-sm" style="margin-top:8px" onclick="customerToggleDetails(' + idx + ')">查看连接详情</button>' +
           '<div id="customerDetails_' + idx + '" style="display:none;margin-top:8px;font-size:12px;color:var(--text-secondary);line-height:1.8;word-break:break-all">' +
           details.join('') + '</div>';
  }

  function renderDevices(devices) {
    var list = document.getElementById('deviceList');
    if (!list) return;
    customerDevices = dedupeClientSide(devices);
    if (!customerDevices.length) {
      list.innerHTML = '<div style="text-align:center;padding:24px;color:var(--text-secondary);line-height:1.8">' +
        '未发现打印机。请确认 USB 已连接，或打印机与飞牛 NAS 处于同一网络。' +
        '<div style="margin-top:12px"><button class="btn btn-default btn-sm" onclick="toggleAdvanced();document.getElementById(\'addForm\').scrollIntoView({behavior:\'smooth\'});">手动添加</button></div></div>';
      return;
    }
    list.innerHTML = customerDevices.map(function (device, idx) {
      var status = statusCopy(device);
      return '<div class="device-item ' + (device.type === 'usb' ? 'usb' : 'network') + '" id="customerDevice_' + idx + '">' +
        '<div class="device-info">' +
          '<div class="device-name"><strong>' + esc(friendlyName(device)) + '</strong>' +
          '<span class="device-badge' + (device.type === 'usb' ? '' : ' network') + '">' + esc(friendlyType(device)) + '</span></div>' +
          '<div class="driver-status ' + status.klass + '">' + status.text + '</div>' +
          detailHtml(device, idx) +
          '<div class="quickadd-result" id="customerResult_' + idx + '" style="display:none;margin-top:10px"></div>' +
          '<div id="customerUpload_' + idx + '" style="display:none;margin-top:10px;padding:12px;border:1px dashed var(--border-color);border-radius:9px">' +
            '<div style="font-size:13px;line-height:1.7;margin-bottom:8px">请选择打印机厂商提供的 Linux 驱动文件。支持 PPD、DEB、ZIP/TAR 驱动包。</div>' +
            '<input type="file" id="customerDriverFile_' + idx + '" accept=".ppd,.ppd.gz,.deb,.tar,.tar.gz,.tgz,.tar.bz2,.tbz2,.tar.xz,.txz,.zip" style="max-width:100%">' +
            '<button class="btn btn-primary btn-sm" style="margin-left:8px" onclick="customerUploadDriver(' + idx + ')">导入并继续添加</button>' +
          '</div>' +
        '</div>' +
        '<div class="quickadd-btn-area" id="customerActions_' + idx + '" style="display:flex;gap:8px;flex-wrap:wrap">' + actionHtml(device, idx) + '</div>' +
      '</div>';
    }).join('');
  }

  function setResult(idx, kind, html) {
    var box = document.getElementById('customerResult_' + idx);
    if (!box) return;
    box.style.display = 'block';
    var styles = {ok:'background:#dcfce7;color:#15803d', info:'background:#eff6ff;color:#1d4ed8', error:'background:#fee2e2;color:#b91c1c'};
    box.innerHTML = '<div style="padding:9px 12px;border-radius:7px;font-size:13px;line-height:1.7;' + (styles[kind] || styles.info) + '">' + html + '</div>';
  }

  function setActionsBusy(idx, label) {
    var area = document.getElementById('customerActions_' + idx);
    if (area) area.innerHTML = '<button class="btn btn-default btn-sm" disabled>' + esc(label) + '</button>';
  }

  function restoreActions(idx) {
    var area = document.getElementById('customerActions_' + idx), device = customerDevices[idx];
    if (area && device) area.innerHTML = actionHtml(device, idx);
  }

  function findAfterRescan(original, devices) {
    var wanted = physicalKey(original), i;
    for (i = 0; i < devices.length; i += 1) if (physicalKey(devices[i]) === wanted) return devices[i];
    var uri = String((original && original.uri) || '');
    for (i = 0; i < devices.length; i += 1) if (String(devices[i].uri || '') === uri) return devices[i];
    return null;
  }

  function fetchDevices() {
    return requestJson('/api/devices').then(function (devices) { return dedupeClientSide(Array.isArray(devices) ? devices : []); });
  }

  window.customerToggleDetails = function (idx) {
    var el = document.getElementById('customerDetails_' + idx);
    if (el) el.style.display = el.style.display === 'none' ? 'block' : 'none';
  };

  window.customerQuickAdd = function (idx, forcedDriver) {
    var device = customerDevices[idx];
    if (!device) return Promise.resolve(false);
    var manual = forcedDriver || validatedVendorDriver(device);
    var driver = manual || (device.auto_add_safe ? String(device.recommended_driver || '') : '');
    setActionsBusy(idx, '正在添加…');
    setResult(idx, 'info', '正在创建打印机，请稍候…');
    return requestJson('/api/printers/quick-add', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body:JSON.stringify({device_uri:String(device.uri || ''), display_name:friendlyName(device), driver:driver})
    }).then(function (data) {
      var name = String(data.printer_name || friendlyName(device));
      var safeName = name.replace(/\\/g, '\\\\').replace(/'/g, "\\'");
      var area = document.getElementById('customerActions_' + idx);
      if (area) area.innerHTML = '<span style="color:#16a34a;font-size:13px;font-weight:600">✓ 已添加</span>';
      setResult(idx, 'ok', '<strong>打印机已添加。</strong>建议立即打印 1 页测试页，确认实体打印机正常出纸。' +
        '<div style="margin-top:8px;display:flex;gap:8px;flex-wrap:wrap"><button class="btn btn-primary btn-sm" onclick="printTestAfterAdd(\'' + safeName + '\')">打印测试页</button>' +
        '<button class="btn btn-default btn-sm" onclick="location.reload()">完成</button></div>');
      return true;
    }).catch(function (error) {
      var data = error.data || {};
      if (data.needs_driver) {
        customerDevices[idx].brand = data.brand || customerDevices[idx].brand || '';
        setResult(idx, 'info', '当前驱动还不能可靠支持该打印机，请安装或导入匹配驱动后继续。');
      } else setResult(idx, 'error', '添加失败：' + esc(error.message));
      restoreActions(idx);
      return false;
    });
  };

  function installOutcome(state) {
    var logs = Array.isArray(state && state.logs) ? state.logs : [];
    var joined = logs.slice(-30).join('\n');
    if (/✗\s*软件包安装失败|安装出错|安装锁等待失败|失败或已安全取消/.test(joined)) {
      return {ok:false, reason:'package_failed'};
    }
    if (/✓\s*软件包安装完成/.test(joined)) return {ok:true, reason:'installed'};
    return {ok:false, reason:'unknown'};
  }

  function waitForDriverInstall(idx, startedAt) {
    if (Date.now() - startedAt > INSTALL_TIMEOUT_MS) {
      setResult(idx, 'error', '驱动安装等待超时，未确认安装成功。请稍后重新扫描，或改为导入厂商驱动。');
      restoreActions(idx);
      return Promise.resolve({ok:false, reason:'timeout'});
    }
    return requestJson('/api/driver-packages/install-log').then(function (state) {
      if (state.installing) {
        var tail = (state.logs || []).slice(-1)[0] || '正在安装适配驱动…';
        setResult(idx, 'info', esc(tail.replace(/^\[[^\]]+\]\s*/, '')));
        return new Promise(function (resolve) {
          setTimeout(function () { resolve(waitForDriverInstall(idx, startedAt)); }, INSTALL_POLL_MS);
        });
      }
      return installOutcome(state);
    }).catch(function (error) {
      setResult(idx, 'error', '读取驱动安装状态失败：' + esc(error.message));
      restoreActions(idx);
      return {ok:false, reason:'status_failed'};
    });
  }

  function continueAfterDriverChange(idx, original) {
    setResult(idx, 'info', '驱动安装成功，正在重新识别打印机…');
    return fetchDevices().then(function (devices) {
      var match = findAfterRescan(original, devices);
      if (!match) {
        setResult(idx, 'error', '驱动已安装，但重新扫描后未找到这台打印机。请检查连接后再试。');
        restoreActions(idx);
        return false;
      }
      customerDevices[idx] = match;
      var manual = validatedVendorDriver(match);
      if (match.auto_add_safe || manual) {
        setResult(idx, 'info', '驱动安装成功并已识别当前型号，正在继续添加打印机…');
        return window.customerQuickAdd(idx, manual);
      }
      setResult(idx, 'info', '已安装通用驱动，但仍未找到适用于这台打印机的安全匹配。请导入厂家提供的 Linux 驱动。');
      restoreActions(idx);
      window.customerOpenDriverUpload(idx);
      return false;
    }).catch(function (error) {
      setResult(idx, 'error', '驱动已安装，但重新识别失败：' + esc(error.message));
      restoreActions(idx);
      return false;
    });
  }

  window.customerInstallAndAdd = function (idx) {
    var device = customerDevices[idx];
    if (!device || !device.brand) { window.customerOpenDriverUpload(idx); return; }
    setActionsBusy(idx, '正在安装驱动…');
    setResult(idx, 'info', '正在安装适配驱动。安装期间现有打印任务不受影响。');
    requestJson('/api/drivers/install', {
      method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({brand:String(device.brand || '')})
    }).then(function () { return waitForDriverInstall(idx, Date.now()); })
      .then(function (outcome) {
        if (outcome && outcome.ok) return continueAfterDriverChange(idx, device);
        if (outcome && outcome.reason === 'package_failed') {
          setResult(idx, 'error', '驱动包安装失败，未修改现有打印机。可以稍后重试，或导入厂家提供的 Linux 驱动。');
          restoreActions(idx); window.customerOpenDriverUpload(idx);
        } else if (outcome && outcome.reason === 'unknown') {
          setResult(idx, 'error', '驱动安装流程已结束，但未能确认安装成功。请先重新扫描；仍无法识别时再导入厂商驱动。');
          restoreActions(idx);
        }
        return false;
      })
      .catch(function (error) {
        setResult(idx, 'error', '驱动安装失败：' + esc(error.message) + '。可以改为导入厂商驱动。');
        restoreActions(idx); window.customerOpenDriverUpload(idx);
      });
  };

  window.customerOpenDriverUpload = function (idx) {
    var box = document.getElementById('customerUpload_' + idx);
    if (box) { box.style.display = 'block'; box.scrollIntoView({behavior:'smooth', block:'nearest'}); }
  };

  window.customerUploadDriver = function (idx) {
    var device = customerDevices[idx], input = document.getElementById('customerDriverFile_' + idx);
    var file = input && input.files && input.files[0];
    if (!device || !file) { setResult(idx, 'error', '请先选择驱动文件。'); return; }
    var name = String(file.name || '').toLowerCase();
    var allowed = ['.ppd','.ppd.gz','.deb','.tar','.tar.gz','.tgz','.tar.bz2','.tbz2','.tar.xz','.txz','.zip'];
    if (!allowed.some(function (ext) { return name.endsWith(ext); })) {
      setResult(idx, 'error', '仅支持 PPD、DEB、ZIP/TAR 驱动包；不会执行 RPM 或普通 SH 安装脚本。'); return;
    }
    if (file.size > 50 * 1024 * 1024) { setResult(idx, 'error', '驱动文件不能超过 50MB。'); return; }
    setActionsBusy(idx, '正在导入驱动…');
    setResult(idx, 'info', '正在校验并安装驱动，请稍候…');
    var form = new FormData(); form.append('driver_file', file, file.name);
    requestJson('/api/drivers/upload', {method:'POST', body:form})
      .then(function () { return continueAfterDriverChange(idx, device); })
      .catch(function (error) { setResult(idx, 'error', '驱动导入失败：' + esc(error.message)); restoreActions(idx); });
  };

  window.scanDevices = function () {
    var btn = document.getElementById('scanBtn'), card = document.getElementById('devicesCard'), list = document.getElementById('deviceList');
    if (!btn || !card || !list) return;
    btn.disabled = true; btn.textContent = '正在扫描…'; card.style.display = 'block';
    list.innerHTML = '<div style="text-align:center;padding:24px;color:var(--text-secondary)">正在查找打印机…</div>';
    fetchDevices().then(renderDevices).catch(function (error) {
      list.innerHTML = '<div style="text-align:center;padding:24px;color:var(--error)">扫描失败：' + esc(error.message) + '</div>';
    }).finally(function () { btn.disabled = false; btn.textContent = '扫描并添加打印机'; });
  };

  function simplifyExistingPrinterPage() {
    var pairing = document.getElementById('virtualPairingCard'); if (pairing) pairing.style.display = 'none';
    document.querySelectorAll('.card').forEach(function (card) {
      var title = card.querySelector('.card-title'), text = title ? title.textContent.trim() : '';
      if (text.indexOf('厂商驱动导入') >= 0 || text.indexOf('Windows/Mac 客户端') >= 0) card.style.display = 'none';
    });
    document.querySelectorAll('.printer-card .printer-meta').forEach(function (meta) {
      var parts = meta.textContent.split('·').map(function (part) { return part.trim(); }).filter(Boolean);
      if (parts.length > 2) meta.textContent = parts.slice(0, 2).join(' · ');
    });
    document.querySelectorAll('.supplies-bar span').forEach(function (span) { if (span.textContent.indexOf('(来源:') >= 0) span.style.display = 'none'; });
    var scan = document.getElementById('scanBtn'); if (scan) scan.textContent = '扫描并添加打印机';
    document.querySelectorAll('button').forEach(function (button) {
      if (button.textContent.indexOf('高级选项') >= 0) button.textContent = '高级添加';
      if (button.getAttribute('title') === '查看USB诊断信息') button.style.display = 'none';
    });
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', simplifyExistingPrinterPage);
  else simplifyExistingPrinterPage();
})();