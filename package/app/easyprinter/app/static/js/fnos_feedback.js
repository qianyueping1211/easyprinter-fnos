(function () {
    'use strict';

    var nav = document.getElementById('fnosFeedbackNav');
    if (!nav) return;

    var overlay = null;
    var form = null;
    var submitButton = null;
    var messageBox = null;
    var fileInput = null;
    var fileList = null;
    var contentInput = null;
    var countBox = null;
    var selectedFiles = [];
    var submitting = false;
    var MAX_IMAGES = 3;
    var MAX_IMAGE_BYTES = 6 * 1024 * 1024;
    var MAX_TOTAL_BYTES = 15 * 1024 * 1024;
    var ALLOWED_TYPES = ['image/jpeg', 'image/png', 'image/gif'];

    function escapeHtml(value) {
        return String(value || '').replace(/[&<>'"]/g, function (ch) {
            return {'&':'&amp;','<':'&lt;','>':'&gt;',"'":'&#39;','"':'&quot;'}[ch];
        });
    }

    function ensureDialog() {
        if (overlay) return;
        var wrapper = document.createElement('div');
        wrapper.className = 'feedback-overlay';
        wrapper.id = 'fnosFeedbackOverlay';
        wrapper.setAttribute('aria-hidden', 'true');
        wrapper.innerHTML = '' +
            '<div class="feedback-dialog" role="dialog" aria-modal="true" aria-labelledby="fnosFeedbackTitle">' +
                '<div class="feedback-head">' +
                    '<div><div class="feedback-title" id="fnosFeedbackTitle">问题反馈</div>' +
                    '<div class="feedback-subtitle">反馈会提交到 EasyPrinter 服务器，便于定位 fnOS 打印、账号和更新问题。</div></div>' +
                    '<button type="button" class="feedback-close" id="fnosFeedbackClose" aria-label="关闭">×</button>' +
                '</div>' +
                '<form id="fnosFeedbackForm">' +
                    '<div class="feedback-field"><label for="fnosFeedbackCategory">问题类型</label>' +
                        '<select id="fnosFeedbackCategory" name="category">' +
                            '<option value="PRINT">打印问题</option>' +
                            '<option value="CLOUD">云打印 / 小程序</option>' +
                            '<option value="ACCOUNT">账号与会员</option>' +
                            '<option value="UPDATE">更新问题</option>' +
                            '<option value="SUGGESTION">功能建议</option>' +
                            '<option value="OTHER">其他</option>' +
                        '</select></div>' +
                    '<div class="feedback-field"><div class="feedback-label-row"><label for="fnosFeedbackContent">问题描述</label><span id="fnosFeedbackCount">0 / 1900</span></div>' +
                        '<textarea id="fnosFeedbackContent" name="content" maxlength="1900" required placeholder="请描述出现问题的操作步骤、现象和预期结果。请勿粘贴密码、验证码或其他敏感信息。"></textarea></div>' +
                    '<div class="feedback-field"><label for="fnosFeedbackContact">联系方式 <span>（选填）</span></label>' +
                        '<input id="fnosFeedbackContact" name="contact" maxlength="255" placeholder="手机号 / 微信 / 邮箱，便于需要时联系您"></div>' +
                    '<div class="feedback-field"><label for="fnosFeedbackImages">截图 <span>（选填，最多 3 张）</span></label>' +
                        '<input id="fnosFeedbackImages" type="file" accept="image/jpeg,image/png,image/gif" multiple>' +
                        '<div class="feedback-file-list" id="fnosFeedbackFileList"></div></div>' +
                    '<div class="feedback-privacy">将自动附带本机 EasyPrinter 设备标识、设备名称和版本号用于定位问题；<strong>不会自动上传运行日志、打印文件或文档内容</strong>。</div>' +
                    '<div class="feedback-message" id="fnosFeedbackMessage" aria-live="polite"></div>' +
                    '<div class="feedback-actions"><button type="button" class="btn btn-default" id="fnosFeedbackCancel">取消</button>' +
                        '<button type="submit" class="btn btn-primary" id="fnosFeedbackSubmit">提交反馈</button></div>' +
                '</form>' +
            '</div>';
        document.body.appendChild(wrapper);
        overlay = wrapper;
        form = document.getElementById('fnosFeedbackForm');
        submitButton = document.getElementById('fnosFeedbackSubmit');
        messageBox = document.getElementById('fnosFeedbackMessage');
        fileInput = document.getElementById('fnosFeedbackImages');
        fileList = document.getElementById('fnosFeedbackFileList');
        contentInput = document.getElementById('fnosFeedbackContent');
        countBox = document.getElementById('fnosFeedbackCount');

        document.getElementById('fnosFeedbackClose').addEventListener('click', closeDialog);
        document.getElementById('fnosFeedbackCancel').addEventListener('click', closeDialog);
        form.addEventListener('submit', submitFeedback);
        fileInput.addEventListener('change', onFilesSelected);
        contentInput.addEventListener('input', updateCount);
        overlay.addEventListener('click', function (event) {
            if (event.target === overlay && !submitting) closeDialog();
        });
        document.addEventListener('keydown', function (event) {
            if (event.key === 'Escape' && overlay.classList.contains('show') && !submitting) closeDialog();
        });
    }

    function showMessage(text, type) {
        if (!messageBox) return;
        messageBox.textContent = text || '';
        messageBox.className = 'feedback-message' + (type ? ' ' + type : '');
    }

    function updateCount() {
        if (countBox && contentInput) countBox.textContent = String(contentInput.value.length) + ' / 1900';
    }

    function renderFiles() {
        if (!fileList) return;
        if (!selectedFiles.length) {
            fileList.innerHTML = '';
            return;
        }
        fileList.innerHTML = selectedFiles.map(function (file, index) {
            return '<div class="feedback-file"><span>' + escapeHtml(file.name || ('截图 ' + (index + 1))) + '</span>' +
                '<button type="button" data-remove-feedback-file="' + index + '" aria-label="移除截图">移除</button></div>';
        }).join('');
        Array.prototype.forEach.call(fileList.querySelectorAll('[data-remove-feedback-file]'), function (button) {
            button.addEventListener('click', function () {
                selectedFiles.splice(Number(button.getAttribute('data-remove-feedback-file')), 1);
                fileInput.value = '';
                renderFiles();
            });
        });
    }

    function validateFiles(files) {
        if (files.length > MAX_IMAGES) throw new Error('最多只能上传 3 张截图');
        var total = 0;
        files.forEach(function (file) {
            if (ALLOWED_TYPES.indexOf(String(file.type || '').toLowerCase()) < 0) {
                throw new Error('截图仅支持 JPG、PNG 或 GIF');
            }
            if (file.size > MAX_IMAGE_BYTES) throw new Error('单张截图不能超过 6MB');
            total += Number(file.size || 0);
        });
        if (total > MAX_TOTAL_BYTES) throw new Error('截图总大小不能超过 15MB');
    }

    function onFilesSelected() {
        try {
            var incoming = Array.prototype.slice.call(fileInput.files || []);
            validateFiles(incoming);
            selectedFiles = incoming;
            showMessage('', '');
            renderFiles();
        } catch (error) {
            selectedFiles = [];
            fileInput.value = '';
            renderFiles();
            showMessage(error.message || String(error), 'error');
        }
    }

    function openDialog() {
        ensureDialog();
        showMessage('', '');
        overlay.classList.add('show');
        overlay.setAttribute('aria-hidden', 'false');
        document.body.classList.add('feedback-dialog-open');
        setTimeout(function () { contentInput.focus(); }, 0);
    }

    function closeDialog() {
        if (!overlay || submitting) return;
        overlay.classList.remove('show');
        overlay.setAttribute('aria-hidden', 'true');
        document.body.classList.remove('feedback-dialog-open');
    }

    async function submitFeedback(event) {
        event.preventDefault();
        if (submitting) return;
        var content = contentInput.value.trim();
        if (!content) {
            showMessage('请填写问题描述', 'error');
            contentInput.focus();
            return;
        }
        if (content.length > 1900) {
            showMessage('问题描述不能超过 1900 字', 'error');
            return;
        }
        try {
            validateFiles(selectedFiles);
        } catch (error) {
            showMessage(error.message || String(error), 'error');
            return;
        }

        var data = new FormData();
        data.append('category', document.getElementById('fnosFeedbackCategory').value);
        data.append('content', content);
        data.append('contact', document.getElementById('fnosFeedbackContact').value.trim());
        selectedFiles.forEach(function (file) { data.append('images', file, file.name); });

        submitting = true;
        submitButton.disabled = true;
        submitButton.textContent = '正在提交…';
        showMessage('正在安全提交到 EasyPrinter 服务器…', 'info');
        try {
            var response = await fetch('/api/cloud/feedback', {
                method: 'POST', credentials: 'same-origin', body: data,
                headers: {'X-Requested-With': 'XMLHttpRequest'}
            });
            var result = {};
            try { result = await response.json(); } catch (ignore) {}
            if (!response.ok || result.success === false) {
                throw new Error(result.message || result.error_code || ('HTTP ' + response.status));
            }
            var payload = result.data || {};
            var feedbackNo = payload.feedback_no || payload.feedbackNo || '';
            showMessage('反馈已提交' + (feedbackNo ? '，编号：' + feedbackNo : '') + '。感谢你的反馈。', 'success');
            contentInput.value = '';
            document.getElementById('fnosFeedbackContact').value = '';
            selectedFiles = [];
            fileInput.value = '';
            renderFiles();
            updateCount();
        } catch (error) {
            showMessage('提交失败：' + (error && error.message ? error.message : String(error)), 'error');
        } finally {
            submitting = false;
            submitButton.disabled = false;
            submitButton.textContent = '提交反馈';
        }
    }

    nav.addEventListener('click', function (event) {
        event.preventDefault();
        openDialog();
    });
    window.openFnosFeedback = openDialog;
})();

(function () {
    'use strict';
    if (window.__easyprinterFnosReleaseParityLoader) return;
    window.__easyprinterFnosReleaseParityLoader = true;
    var script = document.createElement('script');
    script.src = '/static/js/fnos_release_parity.js?v=20260831-parity1';
    script.defer = true;
    document.head.appendChild(script);
})();
