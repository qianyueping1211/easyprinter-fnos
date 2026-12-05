(function () {
    'use strict';
    if (window.__easyprinterFnosReleaseParityLoaded) return;
    window.__easyprinterFnosReleaseParityLoaded = true;

    var AJAX = {'X-Requested-With': 'XMLHttpRequest'};

    function escapeHtml(value) {
        return String(value == null ? '' : value).replace(/[&<>"']/g, function (ch) {
            return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch];
        });
    }

    async function api(url, options) {
        options = options || {};
        options.credentials = 'same-origin';
        options.cache = options.cache || 'no-store';
        var response = await fetch(url, options);
        var result = {};
        try { result = await response.json(); } catch (ignore) {}
        if (!response.ok || result.success === false) {
            var error = new Error(result.message || result.error_code || ('HTTP ' + response.status));
            error.code = result.error_code || '';
            error.status = response.status;
            error.data = result.data || {};
            throw error;
        }
        return result.data !== undefined ? result.data : result;
    }

    function addStylesheet() {
        if (document.getElementById('fnosReleaseParityCss')) return;
        var current = document.currentScript && document.currentScript.src ? document.currentScript.src : '';
        var href = current ? current.replace(/\/js\/fnos_release_parity\.js(?:\?.*)?$/, '/css/fnos_release_parity.css') : '/static/css/fnos_release_parity.css';
        var link = document.createElement('link');
        link.id = 'fnosReleaseParityCss';
        link.rel = 'stylesheet';
        link.href = href;
        document.head.appendChild(link);
    }

    addStylesheet();

    // ---------------- Online support ----------------
    var supportOverlay = null;
    var supportConversationId = '';
    var supportLastId = 0;
    var supportPoll = null;
    var supportStatusPoll = null;
    var supportOpening = false;
    var supportSending = false;
    var pendingLogRequest = null;

    function supportMessage(text, type) {
        var box = document.getElementById('epSupportMessageBox');
        if (!box) return;
        box.textContent = text || '';
        box.className = 'ep-support-messagebox' + (type ? ' ' + type : '');
    }

    function setSupportAgent(online) {
        var dot = document.getElementById('epSupportDot');
        var text = document.getElementById('epSupportAgentState');
        if (!dot || !text) return;
        dot.className = 'ep-support-dot ' + (online ? 'online' : 'offline');
        text.textContent = online ? '客服在线' : '客服当前离线，可留言，回复后会显示未读提醒';
    }

    function updateSupportBadge(unread) {
        var badge = document.getElementById('epSupportBadge');
        if (!badge) return;
        unread = Math.max(0, Number(unread || 0));
        badge.textContent = unread > 99 ? '99+' : String(unread);
        badge.classList.toggle('show', unread > 0);
    }

    function ensureSupportNav() {
        if (document.getElementById('fnosSupportNav')) return;
        var feedback = document.getElementById('fnosFeedbackNav');
        if (!feedback || !feedback.parentNode) return;
        var nav = document.createElement('a');
        nav.href = '#';
        nav.className = 'nav-item';
        nav.id = 'fnosSupportNav';
        nav.innerHTML = '<span class="nav-icon">●</span><span>在线客服</span><span class="ep-nav-badge" id="epSupportBadge">0</span>';
        feedback.parentNode.insertBefore(nav, feedback.nextSibling);
        nav.addEventListener('click', function (event) {
            event.preventDefault();
            openSupport();
        });
    }

    function ensureSupportDialog() {
        if (supportOverlay) return;
        var wrap = document.createElement('div');
        wrap.className = 'ep-support-overlay';
        wrap.id = 'epSupportOverlay';
        wrap.setAttribute('aria-hidden', 'true');
        wrap.innerHTML = '' +
            '<div class="ep-support-dialog" role="dialog" aria-modal="true" aria-labelledby="epSupportTitle">' +
              '<div class="ep-support-head"><div><div class="ep-support-title" id="epSupportTitle">在线客服</div>' +
              '<div class="ep-support-subtitle">专业版 / 企业版专属。可发送文字和图片；诊断信息、Debug 日志只有在你明确同意后才会上传。</div></div>' +
              '<button type="button" class="ep-dialog-close" id="epSupportClose" aria-label="关闭">×</button></div>' +
              '<div class="ep-support-state"><span class="ep-support-dot" id="epSupportDot"></span><span id="epSupportAgentState">正在连接客服服务…</span></div>' +
              '<div class="ep-support-log-request" id="epSupportLogRequest"></div>' +
              '<div class="ep-support-messages" id="epSupportMessages"><div class="ep-support-empty">正在连接 EasyPrinter 客服服务…</div></div>' +
              '<div class="ep-support-composer">' +
                '<textarea id="epSupportText" maxlength="4000" placeholder="请输入问题描述。请勿发送密码、验证码、访问令牌或无关敏感信息。"></textarea>' +
                '<input type="file" id="epSupportImage" accept="image/jpeg,image/png,image/webp" style="display:none">' +
                '<div class="ep-support-consent" id="epSupportConsent"><strong>发送诊断信息？</strong><div style="margin-top:5px">将发送 fnOS/EasyPrinter 版本、设备 ID、云连接状态、打印机数量和默认打印机状态等基础诊断信息。不会发送打印文件、文件名、密码、访问令牌或完整日志。</div><div class="ep-support-consent-actions"><button class="btn btn-default btn-sm" type="button" id="epSupportConsentCancel">取消</button><button class="btn btn-primary btn-sm" type="button" id="epSupportConsentAllow">允许本次发送</button></div></div>' +
                '<div class="ep-support-actions"><button type="button" class="btn btn-default btn-sm" id="epSupportImageButton">发送图片</button><button type="button" class="btn btn-default btn-sm" id="epSupportDiagnostics">发送诊断信息</button><span class="spacer"></span><button type="button" class="btn btn-primary" id="epSupportSend">发送</button></div>' +
                '<div class="ep-support-messagebox" id="epSupportMessageBox" aria-live="polite"></div>' +
              '</div>' +
            '</div>';
        document.body.appendChild(wrap);
        supportOverlay = wrap;
        document.getElementById('epSupportClose').addEventListener('click', closeSupport);
        document.getElementById('epSupportSend').addEventListener('click', sendSupportText);
        document.getElementById('epSupportImageButton').addEventListener('click', function () {
            if (!supportConversationId) return supportMessage('请先连接客服会话', 'error');
            document.getElementById('epSupportImage').click();
        });
        document.getElementById('epSupportImage').addEventListener('change', sendSupportImage);
        document.getElementById('epSupportDiagnostics').addEventListener('click', function () {
            if (!supportConversationId) return supportMessage('请先连接客服会话', 'error');
            document.getElementById('epSupportConsent').classList.add('show');
        });
        document.getElementById('epSupportConsentCancel').addEventListener('click', function () {
            document.getElementById('epSupportConsent').classList.remove('show');
        });
        document.getElementById('epSupportConsentAllow').addEventListener('click', sendSupportDiagnostics);
        document.getElementById('epSupportText').addEventListener('keydown', function (event) {
            if ((event.ctrlKey || event.metaKey) && event.key === 'Enter') sendSupportText();
        });
        wrap.addEventListener('click', function (event) {
            if (event.target === wrap && !supportSending) closeSupport();
        });
    }

    function showSupportFallback(message) {
        var box = document.getElementById('epSupportMessages');
        if (!box) return;
        box.innerHTML = '<div class="ep-support-empty">' + escapeHtml(message || '在线客服暂时不可用') + '<div style="margin-top:12px;display:flex;gap:8px;justify-content:center;flex-wrap:wrap"><button class="btn btn-primary btn-sm" type="button" id="epSupportFeedbackFallback">提交问题反馈</button><a class="btn btn-default btn-sm" href="/cloud-print">前往账号权益</a></div></div>';
        var button = document.getElementById('epSupportFeedbackFallback');
        if (button) button.addEventListener('click', function () {
            closeSupport();
            if (window.openFnosFeedback) window.openFnosFeedback();
        });
    }

    function appendSupportMessages(data, reset) {
        var box = document.getElementById('epSupportMessages');
        if (!box) return;
        if (reset) {
            box.innerHTML = '';
            supportLastId = 0;
        }
        var messages = Array.isArray(data && data.messages) ? data.messages : [];
        messages.forEach(function (message) {
            if (!message || typeof message !== 'object') return;
            var id = Number(message.id || 0);
            if (!reset && id && id <= supportLastId) return;
            var sender = String(message.sender || '').toUpperCase();
            var cls = sender === 'USER' || sender === 'CLIENT' ? 'user' : (sender === 'SYSTEM' ? 'system' : 'agent');
            var type = String(message.type || 'TEXT').toUpperCase();
            var content = escapeHtml(message.content || '');
            var html = content ? '<div>' + content.replace(/\n/g, '<br>') + '</div>' : '';
            if (type === 'IMAGE' && message.attachment_id) {
                var src = '/api/cloud/support/attachments/' + encodeURIComponent(String(message.attachment_id));
                html += '<img class="ep-support-attachment" src="' + src + '" alt="客服图片" loading="lazy">';
            }
            if (!html) html = '<div>消息</div>';
            html += '<div class="ep-support-message-time">' + escapeHtml(message.created_at || '') + '</div>';
            var row = document.createElement('div');
            row.className = 'ep-support-message ' + cls;
            row.innerHTML = html;
            box.appendChild(row);
            if (id) supportLastId = Math.max(supportLastId, id);
        });
        if (data && data.last_id) supportLastId = Math.max(supportLastId, Number(data.last_id || 0));
        if (!box.children.length) box.innerHTML = '<div class="ep-support-empty">客服会话已建立。请描述你遇到的问题，我们会尽快处理。</div>';
        box.scrollTop = box.scrollHeight;
        if (data && Object.prototype.hasOwnProperty.call(data, 'agent_online')) setSupportAgent(!!data.agent_online);
        if (data && data.pending_log_request) renderLogRequest(data.pending_log_request);
    }

    async function openSupport() {
        ensureSupportDialog();
        supportOverlay.classList.add('show');
        supportOverlay.setAttribute('aria-hidden', 'false');
        if (supportConversationId) {
            startSupportPolling();
            return;
        }
        if (supportOpening) return;
        supportOpening = true;
        supportMessage('正在验证在线客服权益…', '');
        showSupportFallback('正在连接 EasyPrinter 客服服务…');
        try {
            await api('/api/cloud/support/access');
            var data = await api('/api/cloud/support/open', {method:'POST', headers:AJAX});
            supportConversationId = String(data.conversation_id || '');
            if (!supportConversationId) throw new Error('客服会话创建失败');
            localStorage.setItem('easyprinter_support_used', '1');
            updateSupportBadge(0);
            appendSupportMessages(data, true);
            setSupportAgent(!!data.agent_online);
            renderLogRequest(data.pending_log_request || null);
            supportMessage('', '');
            startSupportPolling();
            startBackgroundSupportStatus();
            setTimeout(function () { document.getElementById('epSupportText').focus(); }, 0);
        } catch (error) {
            setSupportAgent(false);
            showSupportFallback(error.message || '在线客服暂时不可用。免费版可使用问题反馈。');
            supportMessage(error.message || '在线客服暂时不可用', 'error');
        } finally {
            supportOpening = false;
        }
    }

    function closeSupport() {
        if (!supportOverlay || supportSending) return;
        supportOverlay.classList.remove('show');
        supportOverlay.setAttribute('aria-hidden', 'true');
        stopSupportPolling();
    }

    function startSupportPolling() {
        stopSupportPolling();
        supportPoll = setInterval(function () { if (!document.hidden) fetchSupportMessages(); }, 4000);
        fetchSupportMessages();
    }

    function stopSupportPolling() {
        if (supportPoll) clearInterval(supportPoll);
        supportPoll = null;
    }

    async function fetchSupportMessages() {
        if (!supportConversationId || !supportOverlay || !supportOverlay.classList.contains('show')) return;
        try {
            var data = await api('/api/cloud/support/messages?conversation_id=' + encodeURIComponent(supportConversationId) + '&after_id=' + supportLastId);
            appendSupportMessages(data, false);
        } catch (error) {
            supportMessage('消息刷新失败：' + error.message, 'error');
        }
    }

    async function sendSupportText() {
        if (supportSending || !supportConversationId) return supportMessage('请先连接客服会话', 'error');
        var input = document.getElementById('epSupportText');
        var text = input.value.trim();
        if (!text) return supportMessage('请输入要发送的内容', 'error');
        supportSending = true;
        document.getElementById('epSupportSend').disabled = true;
        try {
            var data = await api('/api/cloud/support/messages/send', {
                method:'POST', headers:{'Content-Type':'application/json','X-Requested-With':'XMLHttpRequest'},
                body:JSON.stringify({conversation_id:supportConversationId,text:text})
            });
            input.value = '';
            appendSupportMessages({messages:[data.message]}, false);
            supportMessage('', '');
        } catch (error) {
            supportMessage('发送失败：' + error.message, 'error');
        } finally {
            supportSending = false;
            document.getElementById('epSupportSend').disabled = false;
        }
    }

    async function sendSupportImage() {
        var input = document.getElementById('epSupportImage');
        var file = input.files && input.files[0];
        input.value = '';
        if (!file) return;
        if (['image/jpeg','image/png','image/webp'].indexOf(String(file.type || '').toLowerCase()) < 0) return supportMessage('仅支持 JPG、PNG、WebP 图片', 'error');
        if (file.size <= 0 || file.size > 5 * 1024 * 1024) return supportMessage('图片必须小于 5MB', 'error');
        var form = new FormData();
        form.append('conversation_id', supportConversationId);
        form.append('image', file, file.name || 'support-image');
        supportSending = true;
        try {
            var data = await api('/api/cloud/support/images', {method:'POST', headers:AJAX, body:form});
            appendSupportMessages({messages:[data.message]}, false);
            supportMessage('图片已发送', 'success');
        } catch (error) {
            supportMessage('图片发送失败：' + error.message, 'error');
        } finally {
            supportSending = false;
        }
    }

    async function sendSupportDiagnostics() {
        document.getElementById('epSupportConsent').classList.remove('show');
        if (!supportConversationId) return;
        try {
            await api('/api/cloud/support/diagnostics', {
                method:'POST', headers:{'Content-Type':'application/json','X-Requested-With':'XMLHttpRequest'},
                body:JSON.stringify({conversation_id:supportConversationId})
            });
            supportMessage('诊断信息已按本次授权发送；未上传打印文件、文件名或完整日志。', 'success');
        } catch (error) {
            supportMessage('诊断信息发送失败：' + error.message, 'error');
        }
    }

    function renderLogRequest(value) {
        pendingLogRequest = value && typeof value === 'object' ? value : null;
        var box = document.getElementById('epSupportLogRequest');
        if (!box) return;
        if (!pendingLogRequest || !pendingLogRequest.id) {
            box.className = 'ep-support-log-request';
            box.innerHTML = '';
            return;
        }
        var status = String(pendingLogRequest.status || 'PENDING').toUpperCase();
        var description = '客服希望获取最近 30 分钟的 EasyPrinter fnOS 调试日志。上传前会隐藏访问令牌、密码、Cookie、手机号、邮箱、本地路径和打印文件名；不会上传打印文件内容。';
        var actions = '';
        if (status === 'PENDING') {
            actions = '<div class="ep-support-log-actions"><button class="btn btn-default btn-sm" type="button" id="epLogDeny">拒绝</button><button class="btn btn-primary btn-sm" type="button" id="epLogAllow">允许本次上传</button></div>';
        } else if (status === 'APPROVED') {
            actions = '<div class="ep-support-log-actions"><button class="btn btn-primary btn-sm" type="button" id="epLogUpload">上传已授权日志</button></div>';
        } else {
            description = 'Debug 日志请求状态：' + status;
        }
        box.innerHTML = '<strong>客服请求 Debug 日志</strong><div style="margin-top:4px">' + escapeHtml(description) + '</div>' + actions;
        box.className = 'ep-support-log-request show';
        var allow = document.getElementById('epLogAllow');
        var deny = document.getElementById('epLogDeny');
        var upload = document.getElementById('epLogUpload');
        if (allow) allow.addEventListener('click', function () { respondLogRequest(true); });
        if (deny) deny.addEventListener('click', function () { respondLogRequest(false); });
        if (upload) upload.addEventListener('click', uploadApprovedLog);
    }

    async function respondLogRequest(approved) {
        if (!pendingLogRequest || !pendingLogRequest.id) return;
        var id = String(pendingLogRequest.id);
        try {
            await api('/api/cloud/support/log-requests/' + encodeURIComponent(id) + '/respond', {
                method:'POST', headers:{'Content-Type':'application/json','X-Requested-With':'XMLHttpRequest'},
                body:JSON.stringify({approved:approved === true})
            });
            if (!approved) {
                supportMessage('已拒绝本次 Debug 日志请求', 'success');
                renderLogRequest(null);
                return;
            }
            pendingLogRequest.status = 'APPROVED';
            renderLogRequest(pendingLogRequest);
            await uploadApprovedLog();
        } catch (error) {
            supportMessage('日志授权处理失败：' + error.message, 'error');
        }
    }

    async function uploadApprovedLog() {
        if (!pendingLogRequest || !pendingLogRequest.id) return;
        var id = String(pendingLogRequest.id);
        supportMessage('正在上传本次已授权的脱敏 Debug 日志…', '');
        try {
            await api('/api/cloud/support/log-requests/' + encodeURIComponent(id) + '/upload', {method:'POST', headers:AJAX});
            supportMessage('已上传本次授权的脱敏 Debug 日志', 'success');
            renderLogRequest(null);
        } catch (error) {
            supportMessage('日志上传失败：' + error.message + '。本次授权已记录，可点击“上传已授权日志”重试。', 'error');
        }
    }

    async function readSupportStatus() {
        if (document.hidden) return;
        try {
            var data = await api('/api/cloud/support/status');
            updateSupportBadge(data.unread || 0);
            if (data.conversation_id) supportConversationId = String(data.conversation_id);
            if (Object.prototype.hasOwnProperty.call(data, 'agent_online')) setSupportAgent(!!data.agent_online);
            if (data.pending_log_request) renderLogRequest(data.pending_log_request);
        } catch (error) {
            if (error.status === 401 || error.status === 403) {
                localStorage.removeItem('easyprinter_support_used');
                if (supportStatusPoll) clearInterval(supportStatusPoll);
                supportStatusPoll = null;
            }
        }
    }

    function startBackgroundSupportStatus() {
        if (!localStorage.getItem('easyprinter_support_used')) return;
        if (supportStatusPoll) clearInterval(supportStatusPoll);
        supportStatusPoll = setInterval(readSupportStatus, 60000);
        setTimeout(readSupportStatus, 1200);
    }

    // ---------------- Legal notices ----------------
    var legalData = {
        agreement: {
            title: '用户协议', subtitle: 'EasyPrinter fnOS 本地、局域网与云端打印服务使用规则', sections: [
                ['一、服务范围','EasyPrinter fnOS 用于管理飞牛 NAS 上的 USB / 网络打印机，提供本地 Web、IPP、AirPrint/CUPS、云打印、微信小程序、虚拟客户端、打印任务、耗材信息、账号权益及相关维护能力。实际可用功能以当前 fnOS 版本、硬件环境、已启用模块和账号权益为准。'],
                ['二、账号、设备与权限','您应妥善保管 EasyPrinter 账号、本机管理员密码、二维码、设备绑定和虚拟客户端授权信息，并及时解绑不再使用的设备。若启用企业管理功能，企业管理员还应按照最小权限原则管理成员、角色、打印机和策略。'],
                ['三、打印内容与操作责任','请仅连接和使用您有权管理的打印机，并确保待打印文件的来源、内容、版权和个人信息处理符合法律法规及组织制度。提交任务前应核对打印机、纸张、页数、份数、单双面和彩色设置。远程打印会在目标设备实际输出纸张，请注意现场敏感文件管理。'],
                ['四、禁止行为','不得利用本软件进行未授权访问、网络攻击、恶意扫描或高频任务轰炸；不得绕过身份验证、设备授权、账号权益或企业安全控制；不得伪造设备身份或传播他人的访问码、二维码和授权信息。'],
                ['五、运行条件、更新与维护','打印结果会受到 NAS、CUPS、驱动、网络、文件格式、LibreOffice、打印机硬件及第三方服务状态影响。建议保持正式版本并在热更新或 Docker 更新后完成连接与打印验证。EasyPrinter 会在必要范围内保存运行状态和诊断日志用于故障定位。'],
                ['六、风险提示与责任边界','请为重要文件保留原件或备份，并对批量打印、远程打印和耗材设置进行复核。因断电、断网、驱动或打印机故障、第三方服务异常或未经授权操作造成任务中断时，应先停止任务并检查现场和队列状态。'],
                ['七、协议生效与支持','继续安装、登录或使用 EasyPrinter fnOS 即表示您理解并同意上述规则。如不同意，请停止使用相关功能。遇到问题可使用“在线客服”或“问题反馈”；提交截图、诊断或日志前请确认其中不含无关敏感信息。适用版本：EasyPrinter fnOS 当前正式版及后续兼容版本；更新日期：2026-08-31。']
            ]
        },
        privacy: {
            title: '隐私说明', subtitle: '了解 fnOS 端的数据处理范围、使用目的与可用控制', sections: [
                ['一、可能处理的数据','根据您启用的功能，EasyPrinter 可能处理账号标识、设备标识和名称、在线及绑定状态、打印机名称/驱动/状态/耗材信息、任务文件名/类型/页数/份数/状态/时间/来源等元数据，以及您主动提交的问题反馈、截图、客服消息和经明确授权的诊断或脱敏日志。'],
                ['二、本地数据','打印机配置、程序设置、待处理文件、预览缓存、任务数据库和运行日志会保存在当前飞牛 NAS 的 EasyPrinter 数据目录，用于完成打印、恢复状态和排查故障。更新与卸载前请按实际需要备份配置。'],
                ['三、云端与远程打印','仅当您使用账号同步、云打印、微信小程序、在线客服或其他云端能力时，服务器才接收完成服务所必需的设备、任务和账户信息。远程打印文件会按现有打印链路传输至目标设备；Office 文件在 fnOS 端由 LibreOffice 转换。'],
                ['四、处理目的','数据用于建立设备连接、投递打印任务、同步状态、展示账号权益和耗材信息、处理订单、提供更新、反馈和在线客服，以及经您授权后定位故障。不会为了与打印服务无关的公开展示而使用您的打印文件内容。'],
                ['五、保存与用户控制','您可以解绑账号设备、修改本机管理员密码、清理本地任务数据，并通过问题反馈或在线客服申请处理可识别的账号数据。设备解绑不会自动删除依法或为安全审计仍需保留的历史记录。'],
                ['六、反馈、客服与诊断','问题反馈只在您主动提交时上传文字和所选截图。在线客服仅在打开后建立会话；“发送诊断信息”需要您本次明确确认。客服请求 Debug 日志时，必须由您选择允许或拒绝，允许后才生成最近日志的脱敏副本并上传；不会上传打印文件内容。'],
                ['七、安全与共享','我们通过本机管理员认证、云账号认证、设备凭据、HTTPS、访问控制和日志脱敏等措施降低风险。提供基础设施、消息、支付或依法履行义务所必需时，相关服务提供方或主管机关可能接触必要范围的数据。任何网络和终端环境均无法保证绝对安全。'],
                ['八、生效与反馈','提交反馈、截图或日志前，请遮挡身份证号、地址、合同内容、二维码、访问码等无关敏感信息。本说明适用于 EasyPrinter fnOS 当前正式版及后续兼容版本，更新日期：2026-08-31。']
            ]
        },
        opensource: {
            title: '开源许可', subtitle: 'fnOS Docker 镜像使用的主要开源软件与第三方组件说明', sections: [
                ['一、声明','EasyPrinter 的品牌、产品界面、业务代码和文档受其各自权利保护；Docker 镜像中包含的开源软件和第三方组件，其著作权及许可权利仍归对应项目作者和贡献者所有。具体许可义务以镜像中实际安装版本及各项目随附 LICENSE / NOTICE / 包元数据为准。'],
                ['二、基础运行环境','当前 Dockerfile 基于 Debian Bookworm Slim，并使用 Python 3 运行 EasyPrinter Web 服务；Web 层使用 Flask、Waitress 和 Requests 等 Python 组件。上述组件按各自开源许可证提供。'],
                ['三、打印与网络组件','镜像包含 CUPS、cups-filters、IPP 工具、ipp-usb、OpenPrinting PPD/驱动、Avahi/mDNS、SNMP 及相关打印驱动，用于打印队列、USB/网络打印机、IPP/AirPrint 和局域网发现。各组件的许可证与第三方声明以 Debian/OpenPrinting 对应发行包为准。'],
                ['四、文档与图像处理','镜像包含 LibreOffice（无 GUI）、Ghostscript、Poppler 工具、libgxps、Pillow、NumPy、qrcode、pypdf，以及固定版本 opencv-python-headless 4.10.0.84，用于 Office 转 PDF、PDF/图像处理、二维码及相关本地处理能力。'],
                ['五、字体与驱动包','镜像还包含 Noto CJK、文泉驿、Liberation、Carlito、Caladea、AR PL、DejaVu、URW 等字体，以及 HPLIP/HP、Gutenprint、brlaser、Epson ESC/P-R、SPLIX 等打印驱动。字体与驱动可能分别适用不同许可，不应把本页概述视为其许可证原文。'],
                ['六、核对与再分发','如需重新分发 Docker 镜像、替换组件、加入专有字体或制作衍生版本，应按实际镜像逐项核对许可证、版权声明、NOTICE、源代码提供和再分发义务。本页只说明当前仓库 Dockerfile 明确安装的主要组件；若与组件许可证原文不一致，以许可证原文为准。清单更新日期：2026-08-31。']
            ]
        }
    };
    var legalOverlay = null;

    function ensureLegalCard() {
        var path = location.pathname.replace(/\/+$/, '') || '/';
        if (path !== '/about' || document.getElementById('epLegalCard')) return;
        var footer = document.querySelector('.copyright-footer');
        if (!footer || !footer.parentNode) return;
        var card = document.createElement('div');
        card.className = 'card ep-legal-card';
        card.id = 'epLegalCard';
        card.innerHTML = '<div class="card-header"><div><div class="card-title">协议、隐私与开源许可</div><div style="font-size:12px;color:var(--text-secondary);margin-top:4px">与 Windows 客户端保持同一套产品规则，并按 fnOS Docker 实际组件说明开源依赖。</div></div></div><div class="ep-legal-grid"><button class="ep-legal-entry" data-legal="agreement"><strong>用户协议</strong><span>使用规则与责任边界</span></button><button class="ep-legal-entry" data-legal="privacy"><strong>隐私说明</strong><span>数据处理与用户控制</span></button><button class="ep-legal-entry" data-legal="opensource"><strong>开源许可</strong><span>Docker 第三方组件声明</span></button></div>';
        footer.parentNode.insertBefore(card, footer);
        Array.prototype.forEach.call(card.querySelectorAll('[data-legal]'), function (button) {
            button.addEventListener('click', function () { openLegal(button.getAttribute('data-legal')); });
        });
    }

    function ensureLegalDialog() {
        if (legalOverlay) return;
        var wrap = document.createElement('div');
        wrap.className = 'ep-legal-overlay';
        wrap.setAttribute('aria-hidden', 'true');
        wrap.innerHTML = '<div class="ep-legal-dialog" role="dialog" aria-modal="true" aria-labelledby="epLegalTitle"><div class="ep-legal-head"><div><div class="ep-legal-title" id="epLegalTitle"></div><div class="ep-legal-subtitle" id="epLegalSubtitle"></div></div><button class="ep-dialog-close" type="button" id="epLegalClose" aria-label="关闭">×</button></div><div class="ep-legal-body" id="epLegalBody"></div></div>';
        document.body.appendChild(wrap);
        legalOverlay = wrap;
        document.getElementById('epLegalClose').addEventListener('click', closeLegal);
        wrap.addEventListener('click', function (event) { if (event.target === wrap) closeLegal(); });
    }

    function openLegal(key) {
        var item = legalData[key];
        if (!item) return;
        ensureLegalDialog();
        document.getElementById('epLegalTitle').textContent = item.title;
        document.getElementById('epLegalSubtitle').textContent = item.subtitle;
        document.getElementById('epLegalBody').innerHTML = item.sections.map(function (section) {
            return '<div class="ep-legal-section"><strong>' + escapeHtml(section[0]) + '</strong><div>' + escapeHtml(section[1]) + '</div></div>';
        }).join('');
        legalOverlay.classList.add('show');
        legalOverlay.setAttribute('aria-hidden', 'false');
    }

    function closeLegal() {
        if (!legalOverlay) return;
        legalOverlay.classList.remove('show');
        legalOverlay.setAttribute('aria-hidden', 'true');
    }

    // ---------------- Full account device management ----------------
    var deviceDialog = null;
    var deviceAction = null;
    var devicesLoaded = false;

    function deviceTypeLabel(device) {
        var type = String(device.device_type || '').toUpperCase();
        if (type === 'FNOS_NAS') return '飞牛 NAS';
        if (type.indexOf('WINDOWS') >= 0 || String(device.platform || '').toLowerCase().indexOf('windows') >= 0) return 'Windows';
        return device.platform || device.device_type || 'EasyPrinter 设备';
    }

    function ensureDeviceCard() {
        var path = location.pathname.replace(/\/+$/, '') || '/';
        if (path !== '/cloud-print' || document.getElementById('epDeviceCard')) return;
        var product = document.querySelector('.product-section');
        var target = product || document.querySelector('.copyright-footer');
        if (!target || !target.parentNode) return;
        var card = document.createElement('div');
        card.className = 'card ep-device-card';
        card.id = 'epDeviceCard';
        card.innerHTML = '<div class="card-header"><div><div class="card-title">我的设备</div><div class="muted" id="epDeviceSummary">登录后可管理账号下绑定的 EasyPrinter 设备。</div></div><button class="btn btn-default btn-sm" type="button" id="epDeviceRefresh">刷新设备</button></div><div id="epDeviceList" class="ep-device-list"><div class="ep-device-empty">正在读取设备…</div></div>';
        target.parentNode.insertBefore(card, target);
        document.getElementById('epDeviceRefresh').addEventListener('click', function () { loadDevices(true); });
    }

    async function loadDevices(force) {
        ensureDeviceCard();
        var list = document.getElementById('epDeviceList');
        var summary = document.getElementById('epDeviceSummary');
        if (!list || !summary) return;
        if (devicesLoaded && !force) return;
        try {
            var data = await api('/api/cloud/account/devices');
            devicesLoaded = true;
            var devices = Array.isArray(data.devices) ? data.devices : [];
            var count = Number(data.device_count || devices.length || 0);
            var max = Number(data.max_devices || 0);
            summary.textContent = '已绑定 ' + count + ' 台' + (max > 0 ? ' / 上限 ' + max + ' 台' : '') + ' · 可修改名称、设为默认或解绑';
            if (!devices.length) {
                list.innerHTML = '<div class="ep-device-empty">当前账号暂无已绑定设备。</div>';
                return;
            }
            var current = String(data.current_device_id || '');
            list.innerHTML = devices.map(function (device, index) {
                var id = String(device.id || '');
                var binding = String(device.binding_id || '');
                var online = device.online === true;
                var isCurrent = id && id === current;
                var tags = '<span class="pill ' + (online ? 'pill-success' : 'pill-default') + '">' + (online ? '在线' : '离线') + '</span>' + (device.is_default ? '<span class="pill pill-info">默认</span>' : '') + (isCurrent ? '<span class="pill pill-info">当前 NAS</span>' : '');
                var seen = device.last_seen_at || device.last_heartbeat || device.updated_at || '';
                return '<div class="ep-device-item" data-device-index="' + index + '"><div class="ep-device-top"><div><div class="ep-device-name">' + escapeHtml(device.name || id || 'EasyPrinter 设备') + '</div><div class="ep-device-meta">' + escapeHtml(deviceTypeLabel(device)) + (seen ? ' · 最近在线 ' + escapeHtml(seen) : '') + '</div></div><div class="ep-device-tags">' + tags + '</div></div><div class="ep-device-actions"><button class="btn btn-default btn-sm" type="button" data-device-rename="' + index + '">修改名称</button>' + (device.is_default ? '' : '<button class="btn btn-default btn-sm" type="button" data-device-default="' + index + '">设为默认</button>') + (binding ? '<button class="btn btn-default btn-sm" type="button" data-device-unbind="' + index + '">解绑</button>' : '') + '</div></div>';
            }).join('');
            Array.prototype.forEach.call(list.querySelectorAll('[data-device-rename]'), function (button) { button.addEventListener('click', function () { openDeviceDialog('rename', devices[Number(button.getAttribute('data-device-rename'))], current); }); });
            Array.prototype.forEach.call(list.querySelectorAll('[data-device-default]'), function (button) { button.addEventListener('click', function () { setDefaultDevice(devices[Number(button.getAttribute('data-device-default'))]); }); });
            Array.prototype.forEach.call(list.querySelectorAll('[data-device-unbind]'), function (button) { button.addEventListener('click', function () { openDeviceDialog('unbind', devices[Number(button.getAttribute('data-device-unbind'))], current); }); });
        } catch (error) {
            devicesLoaded = false;
            if (error.status === 401) {
                summary.textContent = '登录 EasyPrinter 账号后可管理绑定设备。';
                list.innerHTML = '<div class="ep-device-empty">尚未登录云账号。</div>';
            } else {
                summary.textContent = '设备列表暂时无法读取';
                list.innerHTML = '<div class="ep-device-empty">读取失败：' + escapeHtml(error.message) + '</div>';
            }
        }
    }

    function ensureDeviceDialog() {
        if (deviceDialog) return;
        var wrap = document.createElement('div');
        wrap.className = 'ep-device-overlay';
        wrap.setAttribute('aria-hidden', 'true');
        wrap.innerHTML = '<div class="ep-device-dialog" role="dialog" aria-modal="true" aria-labelledby="epDeviceDialogTitle"><div class="ep-device-head"><div><div class="ep-device-title" id="epDeviceDialogTitle">设备管理</div><div class="ep-device-subtitle" id="epDeviceDialogSubtitle"></div></div><button class="ep-dialog-close" type="button" id="epDeviceDialogClose" aria-label="关闭">×</button></div><div class="ep-device-body" id="epDeviceDialogBody"></div><div class="ep-device-dialog-actions"><button class="btn btn-default" type="button" id="epDeviceDialogCancel">取消</button><button class="btn btn-primary" type="button" id="epDeviceDialogConfirm">确认</button></div></div>';
        document.body.appendChild(wrap);
        deviceDialog = wrap;
        document.getElementById('epDeviceDialogClose').addEventListener('click', closeDeviceDialog);
        document.getElementById('epDeviceDialogCancel').addEventListener('click', closeDeviceDialog);
        document.getElementById('epDeviceDialogConfirm').addEventListener('click', confirmDeviceAction);
    }

    function openDeviceDialog(mode, device, currentId) {
        ensureDeviceDialog();
        deviceAction = {mode:mode, device:device || {}, currentId:currentId || ''};
        var name = String(deviceAction.device.name || deviceAction.device.id || '设备');
        document.getElementById('epDeviceDialogSubtitle').textContent = name;
        var body = document.getElementById('epDeviceDialogBody');
        var confirm = document.getElementById('epDeviceDialogConfirm');
        if (mode === 'rename') {
            document.getElementById('epDeviceDialogTitle').textContent = '修改设备名称';
            body.innerHTML = '<label style="display:block;font-size:12px;font-weight:650;margin-bottom:7px" for="epDeviceAlias">设备名称</label><input id="epDeviceAlias" maxlength="100" value="' + escapeHtml(name) + '" autocomplete="off"><div style="font-size:11px;color:var(--text-secondary);margin-top:7px;line-height:1.6">名称会同步到 EasyPrinter 云账号下的设备列表。修改当前 NAS 名称后，本机会持久保存该名称。</div>';
            confirm.textContent = '保存名称';
            confirm.className = 'btn btn-primary';
            setTimeout(function () { var input=document.getElementById('epDeviceAlias'); if(input){input.focus();input.select();} },0);
        } else {
            document.getElementById('epDeviceDialogTitle').textContent = '解绑设备';
            var current = String(deviceAction.device.id || '') === deviceAction.currentId;
            body.innerHTML = '<div class="ep-device-warning">确定解绑“' + escapeHtml(name) + '”吗？解绑不会删除历史数据。' + (current ? '<br><strong>这是当前飞牛 NAS。解绑后，Web 云打印和微信小程序将无法向本设备下发任务，直到重新绑定。</strong>' : '') + '</div>';
            confirm.textContent = '确认解绑';
            confirm.className = 'btn btn-danger';
        }
        deviceDialog.classList.add('show');
        deviceDialog.setAttribute('aria-hidden', 'false');
    }

    function closeDeviceDialog() {
        if (!deviceDialog) return;
        deviceDialog.classList.remove('show');
        deviceDialog.setAttribute('aria-hidden', 'true');
        deviceAction = null;
    }

    async function confirmDeviceAction() {
        if (!deviceAction || !deviceAction.device) return;
        var action = deviceAction;
        var button = document.getElementById('epDeviceDialogConfirm');
        button.disabled = true;
        try {
            if (action.mode === 'rename') {
                var alias = (document.getElementById('epDeviceAlias').value || '').trim();
                if (!alias) throw new Error('设备名称不能为空');
                await api('/api/cloud/account/devices/' + encodeURIComponent(String(action.device.id || '')) + '/settings', {
                    method:'POST', headers:{'Content-Type':'application/json','X-Requested-With':'XMLHttpRequest'},
                    body:JSON.stringify({alias:alias,set_default:action.device.is_default === true})
                });
            } else {
                await api('/api/cloud/account/devices/' + encodeURIComponent(String(action.device.binding_id || '')) + '/unbind', {method:'POST', headers:AJAX});
            }
            closeDeviceDialog();
            devicesLoaded = false;
            await loadDevices(true);
            if (typeof window.loadAccount === 'function') await window.loadAccount(true);
        } catch (error) {
            alertDeviceDialog(error.message || '设备操作失败');
        } finally {
            button.disabled = false;
        }
    }

    function alertDeviceDialog(message) {
        var body = document.getElementById('epDeviceDialogBody');
        if (!body) return;
        var old = body.querySelector('[data-device-error]');
        if (old) old.remove();
        var div = document.createElement('div');
        div.setAttribute('data-device-error','1');
        div.style.cssText = 'margin-top:10px;color:#b42318;font-size:12px;line-height:1.6';
        div.textContent = message;
        body.appendChild(div);
    }

    async function setDefaultDevice(device) {
        if (!device || !device.id) return;
        try {
            await api('/api/cloud/account/devices/' + encodeURIComponent(String(device.id)) + '/settings', {
                method:'POST', headers:{'Content-Type':'application/json','X-Requested-With':'XMLHttpRequest'},
                body:JSON.stringify({alias:String(device.name || device.id),set_default:true})
            });
            devicesLoaded = false;
            await loadDevices(true);
        } catch (error) {
            var summary = document.getElementById('epDeviceSummary');
            if (summary) summary.textContent = '设为默认失败：' + error.message;
        }
    }

    function hookAccountRefresh() {
        if (location.pathname.replace(/\/+$/, '') !== '/cloud-print') return;
        var tries = 0;
        var timer = setInterval(function () {
            tries++;
            if (typeof window.loadAccount === 'function' && !window.loadAccount.__epDeviceWrapped) {
                var original = window.loadAccount;
                var wrapped = async function () {
                    var result = await original.apply(this, arguments);
                    devicesLoaded = false;
                    loadDevices(true);
                    return result;
                };
                wrapped.__epDeviceWrapped = true;
                window.loadAccount = wrapped;
                clearInterval(timer);
            } else if (tries > 20) clearInterval(timer);
        }, 150);
    }

    function init() {
        ensureSupportNav();
        ensureLegalCard();
        ensureDeviceCard();
        hookAccountRefresh();
        if (location.pathname.replace(/\/+$/, '') === '/cloud-print') setTimeout(function(){ loadDevices(false); }, 300);
        startBackgroundSupportStatus();
        document.addEventListener('keydown', function (event) {
            if (event.key !== 'Escape') return;
            if (supportOverlay && supportOverlay.classList.contains('show') && !supportSending) closeSupport();
            if (legalOverlay && legalOverlay.classList.contains('show')) closeLegal();
            if (deviceDialog && deviceDialog.classList.contains('show')) closeDeviceDialog();
        });
    }

    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
    else init();
})();
