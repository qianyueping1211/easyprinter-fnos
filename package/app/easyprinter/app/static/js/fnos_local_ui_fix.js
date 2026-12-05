(function () {
  'use strict';

  var MODE_INFO = {
    STANDARD: {label: '普通文件打印', min: 1, max: 1},
    INVOICE_2UP: {label: '发票上下拼接', min: 2, max: 2},
    ID_CARD: {label: '身份证正反面', min: 2, max: 2},
    DRIVER_LICENSE: {label: '驾驶证 / 行驶证正反面', min: 2, max: 2},
    HOUSEHOLD_REGISTER: {label: '户口簿正反面', min: 2, max: 2},
    COLLAGE: {label: '多图拼接', min: 2, max: 9}
  };
  var STANDARD_ACCEPT = '.pdf,.doc,.docx,.xls,.xlsx,.ppt,.pptx,.odt,.ods,.odp,.txt,.rtf,.jpg,.jpeg,.png,.gif,.bmp,.tif,.tiff,.webp';
  var SPECIALTY_ACCEPT = '.pdf,.jpg,.jpeg,.png,.bmp,.tif,.tiff,.webp';

  function $(id) { return document.getElementById(id); }
  function isSpecial(mode) { return mode && mode !== 'STANDARD' && !!MODE_INFO[mode]; }
  function currentMode(select) { return String((select && select.value) || 'STANDARD').toUpperCase(); }
  function humanSize(n) {
    n = Number(n || 0);
    if (n < 1024) return n + ' B';
    if (n < 1048576) return (n / 1024).toFixed(1) + ' KB';
    return (n / 1048576).toFixed(1) + ' MB';
  }

  var style = document.createElement('style');
  style.id = 'ep-local-ui-fix-style';
  style.textContent = [
    '.ep-password-row{max-width:660px;align-items:center}',
    '.ep-password-row input#epCloudPasswordInput{flex:0 1 360px;width:360px;max-width:100%;min-width:220px}',
    '@media(max-width:720px){.ep-password-row{max-width:none}.ep-password-row input#epCloudPasswordInput{flex:1 1 100%;width:100%;min-width:0}}',
    '.ep-specialty-mode-hint{margin-top:6px;font-size:12px;line-height:1.55;color:var(--text-secondary,#667085)}',
    '.ep-specialty-mode-hint.warning{color:#b54708}',
    '.selected-file-main span.ep-multi-file-names{white-space:normal;word-break:break-all;line-height:1.55}',
    '.goods-image.placeholder.ep-image-fallback{display:flex;align-items:center;justify-content:center;text-align:center;color:var(--text-secondary,#667085);font-size:12px}'
  ].join('');
  document.head.appendChild(style);

  function ensureModeSelect(settings) {
    var select = $('epPrintMode');
    if (select) return select;
    var firstGroup = settings.querySelector('.form-group');
    var group = document.createElement('div');
    group.className = 'form-group';
    var label = document.createElement('label');
    label.className = 'form-label'; label.textContent = '打印模式';
    select = document.createElement('select');
    select.className = 'form-select'; select.id = 'epPrintMode';
    [
      ['STANDARD', '普通文件打印'],
      ['INVOICE_2UP', '发票上下拼接（2 个文件）'],
      ['ID_CARD', '身份证正反面（2 个文件）'],
      ['DRIVER_LICENSE', '驾驶证 / 行驶证正反面（2 个文件）'],
      ['HOUSEHOLD_REGISTER', '户口簿正反面（2 个文件）'],
      ['COLLAGE', '多图拼接（2–9 个文件）']
    ].forEach(function (item) {
      var option = document.createElement('option');
      option.value = item[0]; option.textContent = item[1]; select.appendChild(option);
    });
    group.appendChild(label); group.appendChild(select);
    settings.insertBefore(group, firstGroup || null);
    return select;
  }

  function ensureModeHint(select) {
    var group = select.closest('.form-group');
    if (!group) return null;
    var hint = $('epPrintModeHint');
    if (!hint) {
      hint = document.createElement('div');
      hint.id = 'epPrintModeHint'; hint.className = 'ep-specialty-mode-hint';
      group.appendChild(hint);
    }
    return hint;
  }

  function applyPrintDefaults() {
    var defaults = window.EP_PRINT_DEFAULTS || {};
    var copies = $('copies'), paper = $('paperSize'), orientation = $('orientationSelect');
    var color = $('colorMode'), duplex = $('duplexSelect');
    if (copies && defaults.copies) copies.value = Math.max(1, Math.min(99, Number(defaults.copies) || 1));
    if (paper && defaults.paper_size && Array.prototype.some.call(paper.options, function (o) { return o.value === defaults.paper_size; })) {
      paper.value = defaults.paper_size;
    }
    if (orientation && ['auto', 'portrait', 'landscape'].indexOf(String(defaults.orientation || '')) >= 0) {
      orientation.value = defaults.orientation;
    }
    if (color && ['color', 'mono'].indexOf(String(defaults.color_mode || '')) >= 0) {
      var colorOption = color.querySelector('option[value="' + defaults.color_mode + '"]');
      if (colorOption && !colorOption.disabled) color.value = defaults.color_mode;
    }
    if (duplex) {
      var normalized = String(defaults.duplex || 'none').toLowerCase();
      if (normalized === 'long_edge') normalized = 'long';
      if (normalized === 'short_edge') normalized = 'short';
      var duplexOption = duplex.querySelector('option[value="' + normalized + '"]');
      if (duplexOption && !duplexOption.disabled) duplex.value = normalized;
    }
  }

  function installLocalPrintFix() {
    var form = $('uploadForm'), input = $('fileInput'), zone = $('uploadZone');
    var settings = document.querySelector('.local-settings-card');
    if (!form || !input || !zone || !settings || form.dataset.epUnifiedSpecialty === '1') return;
    form.dataset.epUnifiedSpecialty = '1';

    // Remove a duplicate specialty uploader left by an older cached script.
    var oldPanel = $('epSpecialtyPanel');
    if (oldPanel) oldPanel.remove();
    zone.hidden = false;

    var select = ensureModeSelect(settings);
    var hint = ensureModeHint(select);
    var hiddenMode = $('epPrintModeValue');
    if (!hiddenMode) {
      hiddenMode = document.createElement('input');
      hiddenMode.type = 'hidden'; hiddenMode.name = 'print_mode'; hiddenMode.id = 'epPrintModeValue'; hiddenMode.value = 'STANDARD';
      form.appendChild(hiddenMode);
    }
    select.removeAttribute('name');

    var uploadText = zone.querySelector('.upload-text');
    var uploadSubtext = zone.querySelector('.upload-subtext');
    var uploadHint = zone.querySelector('.upload-hint');
    var selectButton = $('selectFileBtn');
    var selected = $('selectedFile'), fileName = $('fileName'), fileMeta = $('fileMeta');
    var submit = $('submitBtn'), printer = $('printerSelect');
    var paper = $('paperSize'), orientation = $('orientationSelect'), scale = $('scaleMode');
    var rangeMode = $('rangeMode'), pageRange = $('pageRange');

    function resetPreviewOnly() {
      if (typeof previewRequest !== 'undefined' && previewRequest) {
        try { previewRequest.abort(); } catch (_) {}
      }
      if (typeof previewToken !== 'undefined') previewToken = '';
      if (typeof previewPageTemplate !== 'undefined') previewPageTemplate = '';
      if (typeof previewPageCount !== 'undefined') previewPageCount = 0;
      if (typeof previewCurrentPage !== 'undefined') previewCurrentPage = 1;
      var token = $('previewToken'), card = $('previewCard'), pager = $('previewPager'), image = $('previewImage'), progress = $('progressWrap');
      if (token) token.value = '';
      if (card) card.hidden = true;
      if (pager) pager.hidden = true;
      if (image) { image.hidden = true; image.removeAttribute('src'); }
      if (progress) progress.hidden = true;
      if (submit) { submit.disabled = true; submit.textContent = '生成预览后确认打印'; }
    }

    function hasA4() {
      return !paper || Array.prototype.some.call(paper.options || [], function (o) { return String(o.value).toUpperCase() === 'A4'; });
    }

    function updateModeUi(clearSelection) {
      var mode = currentMode(select), special = isSpecial(mode), info = MODE_INFO[mode] || MODE_INFO.STANDARD;
      hiddenMode.value = mode;
      zone.hidden = false;
      input.multiple = special;
      input.accept = special ? SPECIALTY_ACCEPT : STANDARD_ACCEPT;
      input.required = true;
      if (fileMeta && !special) fileMeta.classList.remove('ep-multi-file-names');
      if (clearSelection) {
        try { input.value = ''; } catch (_) {}
        if (typeof selectedFileObject !== 'undefined') selectedFileObject = null;
        if (typeof selectedExt !== 'undefined') selectedExt = '';
        if (selected) selected.hidden = true;
        resetPreviewOnly();
      }

      if (special) {
        var expected = info.min === info.max ? String(info.min) : (info.min + '–' + info.max);
        if (uploadText) uploadText.textContent = '点击选择 ' + expected + ' 个文件';
        if (uploadSubtext) uploadSubtext.textContent = '仍使用这里上传；上传后先生成最终版式预览';
        if (uploadHint) uploadHint.textContent = '支持 PDF、JPG、PNG、BMP、TIFF、WEBP · 专项版式固定 A4 / 纵向 / 实际大小';
        if (selectButton) selectButton.textContent = '选择文件';
        if (paper) { if (hasA4()) paper.value = 'A4'; paper.disabled = true; }
        if (orientation) { orientation.value = 'portrait'; orientation.disabled = true; }
        if (scale) { scale.value = 'actual'; scale.disabled = true; }
        if (rangeMode) { rangeMode.value = 'all'; rangeMode.disabled = true; }
        if (pageRange) { pageRange.value = ''; pageRange.style.display = 'none'; }
        if (hint) {
          hint.textContent = hasA4()
            ? '专项打印共用左侧原上传区；NAS 先生成最终 A4 PDF，页面显示的预览 PDF 就是随后提交给 CUPS 的同一份文件。'
            : '当前打印机未提供 A4 纸张能力，专项打印无法生成固定 A4 版式。';
          hint.className = 'ep-specialty-mode-hint' + (hasA4() ? '' : ' warning');
        }
        if (submit && !input.files.length) submit.textContent = '请选择 ' + expected + ' 个文件';
      } else {
        if (uploadText) uploadText.textContent = '点击选择文件';
        if (uploadSubtext) uploadSubtext.textContent = '或将文件拖拽到此处';
        if (uploadHint) uploadHint.textContent = '支持 PDF、Word、Excel、PowerPoint、TXT、JPG/PNG 等格式 · 最大 100 MB';
        if (selectButton) selectButton.textContent = '选择文件';
        if (paper) paper.disabled = false;
        if (orientation) orientation.disabled = false;
        if (scale) scale.disabled = false;
        if (rangeMode) rangeMode.disabled = false;
        if (hint) { hint.textContent = '普通模式继续使用原有上传、预览和高保真打印流程。'; hint.className = 'ep-specialty-mode-hint'; }
        applyPrintDefaults();
      }
    }

    function showSelectedFiles(files, mode) {
      var info = MODE_INFO[mode] || MODE_INFO.STANDARD;
      if (!selected || !fileName || !fileMeta) return;
      fileName.textContent = info.label + ' · 已选择 ' + files.length + ' 个文件';
      fileMeta.textContent = files.map(function (file) { return file.name + ' (' + humanSize(file.size) + ')'; }).join(' · ');
      fileMeta.classList.add('ep-multi-file-names');
      selected.hidden = false;
    }

    function failSpecialty(message) {
      resetPreviewOnly();
      if (typeof setPreviewState === 'function') setPreviewState(message, 0);
      if (submit) { submit.disabled = true; submit.textContent = message; }
    }

    function generateSpecialtyPreview(files) {
      var mode = currentMode(select), info = MODE_INFO[mode];
      if (!info || !isSpecial(mode)) return;
      files = Array.prototype.slice.call(files || []);
      if (files.length < info.min || files.length > info.max) {
        var expected = info.min === info.max ? String(info.min) : (info.min + '–' + info.max);
        failSpecialty('请选择 ' + expected + ' 个文件');
        return;
      }
      var total = files.reduce(function (sum, file) { return sum + Number(file.size || 0); }, 0);
      if (total > 100 * 1024 * 1024) {
        failSpecialty('文件总大小不能超过 100 MB');
        return;
      }
      if (!hasA4()) {
        failSpecialty('当前打印机不支持 A4，无法使用专项打印');
        return;
      }
      showSelectedFiles(files, mode);
      if (typeof selectedFileObject !== 'undefined') selectedFileObject = null;
      if (typeof selectedExt !== 'undefined') selectedExt = '';
      resetPreviewOnly();
      if (submit) { submit.disabled = true; submit.textContent = '正在生成最终版式预览…'; }
      if (typeof setPreviewState === 'function') setPreviewState('正在上传并生成专项版式…', 1);

      var fd = new FormData();
      fd.append('print_mode', mode);
      fd.append('printer', printer ? printer.value : '');
      files.forEach(function (file) { fd.append('files', file, file.name); });
      var xhr = new XMLHttpRequest();
      if (typeof previewRequest !== 'undefined') previewRequest = xhr;
      xhr.open('POST', '/api/preview');
      xhr.upload.onprogress = function (event) {
        if (event.lengthComputable && typeof setPreviewState === 'function') {
          var value = Math.min(70, Math.round(event.loaded * 70 / event.total));
          setPreviewState(value < 70 ? '正在上传文件…' : '上传完成，正在生成最终 A4 PDF…', value);
        }
      };
      xhr.onload = function () {
        if (typeof previewRequest !== 'undefined' && previewRequest !== xhr) return;
        var data = {};
        try { data = JSON.parse(xhr.responseText); } catch (_) { data = {success:false, message:'预览服务返回异常'}; }
        if (xhr.status < 200 || xhr.status >= 300 || !data.success) {
          failSpecialty(data.message || '专项打印预览生成失败');
          return;
        }
        if (typeof previewToken !== 'undefined') previewToken = data.preview_token || '';
        if (typeof previewPageCount !== 'undefined') previewPageCount = Math.max(1, Number(data.page_count) || 1);
        if (typeof previewCurrentPage !== 'undefined') previewCurrentPage = 1;
        if (typeof previewPageTemplate !== 'undefined') previewPageTemplate = data.preview_page_template || '';
        if (typeof previewUrl !== 'undefined') previewUrl = data.preview_url || '';
        if (typeof previewOrientation !== 'undefined') previewOrientation = data.detected_orientation || 'portrait';
        var token = $('previewToken'), card = $('previewCard'), image = $('previewImage'), previewHint = $('previewHint');
        if (token) token.value = data.preview_token || '';
        if (card) card.hidden = false;
        if (image) image.hidden = false;
        if (typeof updateOrientationLabel === 'function') updateOrientationLabel();
        if (typeof loadPreviewPage === 'function') loadPreviewPage(1);
        else if (image && data.preview_page_url) image.src = data.preview_page_url + '?t=' + Date.now();
        if (previewHint) previewHint.textContent = '最终打印预览 · ' + Math.max(1, Number(data.page_count) || 1) + ' 页 · 与实际打印使用同一 PDF';
        if (typeof setPreviewState === 'function') setPreviewState('专项预览已生成，请确认版式后打印', 100);
        if (submit) { submit.disabled = false; submit.textContent = '确认打印此预览'; }
      };
      xhr.onerror = function () { failSpecialty('连接预览服务失败'); };
      xhr.send(fd);
    }

    input.onchange = function () {
      var mode = currentMode(select);
      if (!isSpecial(mode)) {
        if (typeof setFile === 'function') setFile(input.files[0]);
        return;
      }
      generateSpecialtyPreview(input.files);
    };

    zone.addEventListener('drop', function (event) {
      if (!isSpecial(currentMode(select))) return;
      event.preventDefault(); event.stopImmediatePropagation();
      zone.classList.remove('dragover');
      var incoming = Array.prototype.slice.call((event.dataTransfer && event.dataTransfer.files) || []);
      var dt = new DataTransfer(); incoming.forEach(function (file) { dt.items.add(file); });
      input.files = dt.files;
      generateSpecialtyPreview(input.files);
    }, true);

    select.onchange = function () { updateModeUi(true); };
    if (printer) {
      printer.addEventListener('change', function () {
        if (!isSpecial(currentMode(select))) return;
        setTimeout(function () {
          updateModeUi(false);
          if (input.files && input.files.length) generateSpecialtyPreview(input.files);
        }, 0);
      });
    }

    var baseClear = typeof window.clearFile === 'function' ? window.clearFile : null;
    if (baseClear) {
      window.clearFile = function () {
        baseClear();
        updateModeUi(false);
      };
    }
    var clearButton = $('clearFileBtn');
    if (clearButton && baseClear) clearButton.onclick = window.clearFile;

    applyPrintDefaults();
    updateModeUi(false);
  }

  function proxiedImageUrl(remote) {
    return '/api/consumables/image?url=' + encodeURIComponent(remote || '');
  }

  function rewriteGoodsImage(img) {
    if (!img || !img.matches || !img.matches('img.goods-image') || img.dataset.epImageProxy === '1') return;
    var src = String(img.getAttribute('src') || '');
    if (!/^https?:\/\//i.test(src)) return;
    img.dataset.epImageProxy = '1';
    img.dataset.epOriginalImage = src;
    img.onerror = function () {
      img.onerror = null;
      img.style.display = 'none';
      var fallback = document.createElement('div');
      fallback.className = 'goods-image placeholder ep-image-fallback';
      fallback.textContent = '暂无图片';
      if (img.parentNode) img.parentNode.insertBefore(fallback, img.nextSibling);
    };
    img.src = proxiedImageUrl(src);
  }

  function installConsumableImageProxy() {
    function scan(root) {
      if (!root || !root.querySelectorAll) return;
      if (root.matches && root.matches('img.goods-image')) rewriteGoodsImage(root);
      root.querySelectorAll('img.goods-image').forEach(rewriteGoodsImage);
    }
    scan(document);
    if (!window.MutationObserver) return;
    var observer = new MutationObserver(function (records) {
      records.forEach(function (record) {
        if (record.type === 'attributes' && record.target) rewriteGoodsImage(record.target);
        Array.prototype.forEach.call(record.addedNodes || [], function (node) { if (node.nodeType === 1) scan(node); });
      });
    });
    observer.observe(document.documentElement, {subtree:true, childList:true, attributes:true, attributeFilter:['src']});
  }

  function annotateSettingsDefaults() {
    if (location.pathname !== '/settings') return;
    Array.prototype.forEach.call(document.querySelectorAll('.card-title'), function (title) {
      if (String(title.textContent || '').indexOf('打印默认设置') < 0) return;
      var card = title.closest('.card');
      if (!card || card.querySelector('.ep-default-settings-hint')) return;
      var hint = document.createElement('div');
      hint.className = 'page-subtitle ep-default-settings-hint';
      hint.style.margin = '-4px 0 14px';
      hint.textContent = '这些选项用于“本地打印”页面的初始值；打印前仍可针对当前任务单独调整。';
      var header = card.querySelector('.card-header');
      if (header) header.insertAdjacentElement('afterend', hint);
    });
  }

  function init() {
    installConsumableImageProxy();
    annotateSettingsDefaults();
    // Production polish creates the mode selector on DOMContentLoaded. Delay one
    // task so this script can wire that selector to the original upload area.
    setTimeout(installLocalPrintFix, 0);
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
})();
