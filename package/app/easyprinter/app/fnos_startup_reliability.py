import json
import logging
import os
import subprocess
import threading
import time
import types
from pathlib import Path

from flask import jsonify, request

logger = logging.getLogger('easyprinter.fnos.startup')
_applied = False
RUNTIME_DIR = Path(os.environ.get('EASYPRINTER_RUNTIME_DIR', '/data/runtime'))
STATUS_PATH = RUNTIME_DIR / 'startup-status.json'
PORT_PATH = RUNTIME_DIR / 'cups-port'
REPAIR_REQUEST = RUNTIME_DIR / 'cups-repair.request'
CUPS_SOCKET = '/var/run/cups/cups.sock'


def _cups_port():
    """Return the port currently owned by EasyPrinter, or 0 when none exists.

    The parent fast-entrypoint process can reselect the port during repair after
    this Web process has already started, so the shared port file is the source
    of truth. Environment variables are only a startup fallback.
    """
    try:
        value = int(PORT_PATH.read_text(encoding='utf-8').strip())
        if 1 <= value <= 65535:
            return value
    except Exception:
        pass
    try:
        value = int(os.environ.get('CUPS_PORT', '0') or 0)
        return value if 1 <= value <= 65535 else 0
    except Exception:
        return 0


def _read_status():
    try:
        with STATUS_PATH.open('r', encoding='utf-8') as handle:
            data = json.load(handle)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _process_running(name):
    try:
        return subprocess.run(
            ['pgrep', '-x', name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2,
            check=False,
        ).returncode == 0
    except Exception:
        return False


def _http_ready(port):
    if not port:
        return False
    try:
        result = subprocess.run(
            [
                'curl', '-fsS', '--max-time', '2',
                f'http://127.0.0.1:{int(port)}/',
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3,
            check=False,
        )
        return result.returncode == 0
    except Exception:
        return False


def _strict_cups_ready():
    port = _cups_port()
    return bool(
        port
        and _process_running('cupsd')
        and os.path.exists(CUPS_SOCKET)
        and _http_ready(port)
    )


def _patch_cups_health(base_app):
    def dynamic_is_cups_ready(self):
        return _strict_cups_ready()

    base_app.cups_mgr.is_cups_ready = types.MethodType(
        dynamic_is_cups_ready, base_app.cups_mgr
    )


def _patch_airprint_port(base_app):
    mgr = base_app.airprint_mgr
    original_build = mgr._build_service_record
    retry_pending = set()

    def dynamic_build(self, printer_name, display_name, location=''):
        records = original_build(printer_name, display_name, location)
        port = _cups_port()
        if not port:
            return records
        return [
            (
                key,
                f'http://easyprinter.local:{port}/'
                if key == 'adminurl' else value,
            )
            for key, value in records
        ]

    def printer_still_publishable(printer_name):
        if not mgr._enabled or not base_app.cups_mgr.is_cups_ready():
            return False
        try:
            printers = base_app.cups_mgr.get_printers()
        except Exception:
            logger.exception(
                'AirPrint retry printer snapshot failed for %s', printer_name
            )
            return False
        return any(
            item.get('name') == printer_name
            and item.get('state_code', 3) != 5
            for item in printers
        )

    def schedule_retry(
        printer_name, display_name=None, location='',
        is_color=True, is_duplex=True,
    ):
        with mgr._lock:
            if printer_name in retry_pending:
                return
            retry_pending.add(printer_name)

        def _retry():
            try:
                while True:
                    time.sleep(5.0)
                    with mgr._lock:
                        current = mgr._processes.get(printer_name)
                    if current is not None:
                        try:
                            if current.poll() is None:
                                return
                        except Exception:
                            return
                    if not mgr._enabled:
                        return
                    # Driver restore/reload can make CUPS briefly fail the
                    # strict health gate even after the first ready signal.
                    # Keep one deduplicated retry worker waiting instead of
                    # losing AirPrint until a manual container restart.
                    if not base_app.cups_mgr.is_cups_ready():
                        continue
                    if not printer_still_publishable(printer_name):
                        return
                    # Release the dedupe token before starting the next attempt.
                    # If that attempt also exits early, it must be able to schedule
                    # another retry instead of being suppressed by this worker.
                    with mgr._lock:
                        retry_pending.discard(printer_name)
                    logger.info(
                        "Retrying AirPrint publisher for '%s'", printer_name
                    )
                    mgr.publish_printer(
                        printer_name,
                        display_name,
                        location,
                        is_color=is_color,
                        is_duplex=is_duplex,
                    )
                    return
            finally:
                with mgr._lock:
                    retry_pending.discard(printer_name)

        threading.Thread(
            target=_retry,
            name=f'airprint-retry-{printer_name}',
            daemon=True,
        ).start()

    def dynamic_publish(
        self, printer_name, display_name=None, location='',
        is_color=True, is_duplex=True,
    ):
        if not self._enabled:
            return False

        def _do_publish():
            try:
                port = _cups_port()
                if not port or not base_app.cups_mgr.is_cups_ready():
                    logger.warning(
                        "Defer AirPrint publish for '%s': EasyPrinter CUPS is not ready; retry scheduled",
                        printer_name,
                    )
                    schedule_retry(
                        printer_name, display_name, location,
                        is_color=is_color, is_duplex=is_duplex,
                    )
                    return
                self._ensure_printer_ready(printer_name)
                self.unpublish_printer(printer_name)
                name = display_name or printer_name
                txt_records = self._build_service_record(
                    printer_name, name, location
                )
                ip = self._get_local_ip()
                logger.info(
                    "Publishing AirPrint for '%s' at %s:%s/printers/%s",
                    name, ip, port, printer_name,
                )
                cmd = [
                    'avahi-publish-service', '-s', name, '_ipp._tcp',
                    str(port), '_universal._sub._ipp._tcp',
                ]
                cmd.extend(f'{key}={value}' for key, value in txt_records)
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                try:
                    rc = proc.wait(timeout=3)
                    logger.warning(
                        "avahi-publish for '%s' exited early rc=%s; retry scheduled",
                        name, rc,
                    )
                    schedule_retry(
                        printer_name, display_name, location,
                        is_color=is_color, is_duplex=is_duplex,
                    )
                    return
                except subprocess.TimeoutExpired:
                    pass

                with self._lock:
                    old = self._processes.pop(printer_name, None)
                    self._processes[printer_name] = proc
                if old:
                    try:
                        old.terminate()
                    except Exception:
                        pass

                def _monitor_publisher():
                    try:
                        rc = proc.wait()
                    except Exception:
                        logger.exception(
                            "AirPrint publisher monitor failed for '%s'",
                            printer_name,
                        )
                        return
                    with self._lock:
                        if self._processes.get(printer_name) is not proc:
                            return
                        self._processes.pop(printer_name, None)
                    logger.warning(
                        "AirPrint publisher for '%s' exited rc=%s; retry scheduled",
                        printer_name, rc,
                    )
                    schedule_retry(
                        printer_name, display_name, location,
                        is_color=is_color, is_duplex=is_duplex,
                    )

                threading.Thread(
                    target=_monitor_publisher,
                    name=f'airprint-monitor-{printer_name}',
                    daemon=True,
                ).start()
            except Exception:
                logger.exception(
                    'dynamic AirPrint publish failed for %s', printer_name
                )
                schedule_retry(
                    printer_name, display_name, location,
                    is_color=is_color, is_duplex=is_duplex,
                )

        threading.Thread(target=_do_publish, daemon=True).start()
        return True

    mgr._build_service_record = types.MethodType(dynamic_build, mgr)
    mgr.publish_printer = types.MethodType(dynamic_publish, mgr)


def _sync_airprint_for_port_change(base_app, last_port):
    """Synchronize AirPrint with the current EasyPrinter CUPS port.

    Runtime manager state is authoritative.  Do not retain the startup config
    snapshot here because administrators can enable or disable AirPrint after
    boot.  A transition to no valid CUPS port must also withdraw stale mDNS
    advertisements so phones do not keep seeing a dead printer endpoint.
    """
    last_port = int(last_port or 0)
    port = _cups_port()

    if port == last_port:
        return last_port

    if not port:
        if last_port:
            try:
                base_app.airprint_mgr.unpublish_all()
                logger.info(
                    'CUPS port became unavailable from %s; AirPrint advertisements withdrawn',
                    last_port,
                )
            except Exception:
                logger.exception(
                    'Failed to withdraw AirPrint advertisements after CUPS port loss'
                )
                return last_port
        return 0

    if not base_app.cups_mgr.is_cups_ready():
        return last_port

    try:
        printers = base_app.cups_mgr.get_printers()
        if base_app.airprint_mgr.is_enabled():
            base_app.airprint_mgr.sync_printers(
                printers,
                force_republish=True,
            )
            logger.info(
                'CUPS port changed %s -> %s; AirPrint force-republished for %s printer(s)',
                last_port, port, len(printers),
            )
        else:
            logger.info(
                'CUPS port changed %s -> %s while AirPrint is disabled; no advertisements published',
                last_port, port,
            )
        return port
    except Exception:
        logger.exception(
            'Failed to synchronize AirPrint after CUPS port change to %s',
            port,
        )
        return last_port


def _watch_cups_port(base_app, initial_port):
    """Keep AirPrint advertisements aligned with the live EasyPrinter CUPS port."""
    last_port = int(initial_port or 0)
    while True:
        time.sleep(1.0)
        last_port = _sync_airprint_for_port_change(base_app, last_port)


def _start_fast_application_services(base_app):
    logger.info('Fast startup: initializing database before opening Web UI')
    base_app.models.init_db()
    cfg = base_app.get_app_config()
    base_app.airprint_mgr.set_enabled(bool(cfg.get('airprint_enabled', True)))

    def finish_after_cups():
        delay = 0.5
        while True:
            if base_app.cups_mgr.is_cups_ready():
                break
            time.sleep(delay)
            delay = min(5.0, delay + 0.5)

        try:
            restored = base_app.driver_installer.restore_persistent_drivers()
            if restored.get('ppd', 0) > 0:
                logger.info(
                    'Fast startup restored %s custom PPD(s)', restored['ppd'],
                )
        except Exception:
            logger.exception(
                'Fast startup persistent-driver restore failed'
            )

        try:
            printers = base_app.cups_mgr.get_printers()
        except Exception:
            logger.exception('Fast startup CUPS queue snapshot failed')
            printers = []

        # The application config was captured before CUPS became ready.  If an
        # administrator changed AirPrint while the print stack was degraded,
        # preserve every other startup setting but feed the live AirPrint state
        # into the first background-service initialization.  This lets the
        # existing initial sync publish the recovered CUPS queues exactly once.
        runtime_cfg = dict(cfg)
        runtime_cfg['airprint_enabled'] = base_app.airprint_mgr.is_enabled()

        try:
            base_app._start_background_services(printers, runtime_cfg)
            logger.info(
                'Fast startup background services started after CUPS readiness: %s printer(s)',
                len(printers),
            )
        except Exception:
            logger.exception(
                'Fast startup background service start failed'
            )

        threading.Thread(
            target=_watch_cups_port,
            args=(base_app, _cups_port()),
            name='fnos-cups-port-watch',
            daemon=True,
        ).start()

    threading.Thread(
        target=finish_after_cups,
        name='fnos-cups-post-ready',
        daemon=True,
    ).start()
    logger.info('Fast startup minimum application initialization complete')


def _status_payload(base_app):
    status = _read_status()
    cups_ready = bool(base_app.cups_mgr.is_cups_ready())
    port = _cups_port()
    try:
        preferred = int(status.get('preferred_cups_port') or 631)
    except Exception:
        preferred = 631

    stored_phase = str(status.get('phase') or '')
    stored_message = str(status.get('message') or '')
    error = str(status.get('error') or '')[:500]

    if cups_ready:
        phase = 'ready' if stored_phase in ('', 'ready', 'degraded') else stored_phase
        message = (
            stored_message
            if stored_phase not in ('', 'degraded')
            else '打印服务已就绪'
        )
    else:
        if stored_phase == 'ready':
            phase = 'degraded'
            message = '打印服务已停止或健康检查失败，可执行一键修复'
            if not error:
                error = '实时 CUPS 健康检查失败'
        else:
            phase = stored_phase or 'starting'
            message = stored_message or '打印服务正在初始化'

    avahi_ready = _process_running('avahi-daemon')
    ipp_usb_ready = _process_running('ipp-usb')

    return {
        'web_ready': True,
        'phase': phase,
        'cups_ready': cups_ready,
        'cups_port': port,
        'preferred_cups_port': preferred,
        'port_conflict': bool(
            status.get('port_conflict')
            or (port > 0 and port != preferred)
        ),
        'using_fallback_port': bool(port > 0 and port != preferred),
        'avahi_ready': avahi_ready,
        'ipp_usb_ready': ipp_usb_ready,
        'message': message,
        'error': error,
        'updated_at': int(status.get('updated_at') or time.time()),
        'repair_supported': True,
        'repair_scope': 'easyprinter_only',
        'cups_cli_server': CUPS_SOCKET,
    }


def health_gate_status(base_app, response_status):
    """Preserve historical /api/health semantics during fast Web startup."""
    status = int(response_status)
    if status < 400 and not base_app.cups_mgr.is_cups_ready():
        return 503
    return status


def _register_routes(flask_app, base_app):
    @flask_app.route('/api/system/startup', methods=['GET'])
    def fnos_startup_status():
        return jsonify(_status_payload(base_app))

    @flask_app.route('/api/system/cups/repair', methods=['POST'])
    @base_app.login_required
    def fnos_cups_repair():
        RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        payload = {
            'requested_at': int(time.time()),
            'requested_by': 'web-admin',
        }
        tmp = REPAIR_REQUEST.with_suffix('.request.tmp')
        with tmp.open('w', encoding='utf-8') as handle:
            json.dump(payload, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, REPAIR_REQUEST)
        status = _status_payload(base_app)
        return jsonify({
            'success': True,
            'message': '已提交打印服务修复请求，将重新选择安全端口；不会停止 NAS 上其他应用或系统 CUPS',
            'status': status,
        })


def _ui_script():
    return r'''
<script id="easyprinter-startup-reliability">
(function(){
  if (window.__easyPrinterStartupReliability) return;
  window.__easyPrinterStartupReliability = true;
  var panel = null;
  function esc(v){ return String(v == null ? '' : v).replace(/[&<>"']/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]); }); }
  function ensurePanel(){
    if(panel) return panel;
    panel=document.createElement('div'); panel.id='ep-startup-panel';
    panel.style.cssText='display:none;margin:0 0 16px;padding:13px 16px;border:1px solid var(--border-color,#e5e7eb);border-radius:12px;background:var(--bg-secondary,#fff);font-size:13px;line-height:1.65';
    var target=document.querySelector('.content')||document.querySelector('.main-content')||document.querySelector('main');
    if(target) target.insertBefore(panel,target.firstChild); else document.body.appendChild(panel);
    return panel;
  }
  function render(s){
    var p=ensurePanel();
    var show=!s.cups_ready || s.using_fallback_port || s.phase==='repairing';
    if(!show){ p.style.display='none'; return; }
    var state=s.cups_ready?'打印服务正常':'打印服务启动中/异常';
    var portText=s.cups_port ? ('IPP 端口 '+esc(s.cups_port)) : 'IPP 端口未分配';
    var note=s.using_fallback_port ? '检测到 631 被其他服务占用，已自动避让到备用端口，不会强制停止原有服务。' : esc(s.message||'');
    var button=s.cups_ready?'':' <button type="button" id="ep-cups-repair" class="btn btn-default btn-sm" style="margin-left:10px">一键修复</button>';
    p.innerHTML='<b>'+esc(state)+'</b> · '+portText+button+'<div style="color:var(--text-secondary,#64748b);margin-top:3px">'+note+'</div>';
    p.style.display='block';
    var btn=document.getElementById('ep-cups-repair');
    if(btn) btn.onclick=function(){
      btn.disabled=true; btn.textContent='修复中…';
      fetch('/api/system/cups/repair',{method:'POST',headers:{'Content-Type':'application/json'}})
        .then(function(r){return r.json();}).then(function(){setTimeout(refresh,800);})
        .catch(function(){btn.disabled=false;btn.textContent='一键修复';});
    };
    var fixed=document.getElementById('ep-cups-live-status');
    if(fixed){
      fixed.textContent=s.cups_ready ? ('运行中 · '+s.cups_port) : '异常/启动中';
      fixed.className='pill '+(s.cups_ready?'pill-success':'pill-warning');
    }
  }
  function refresh(){ fetch('/api/system/startup',{cache:'no-store'}).then(function(r){return r.json();}).then(render).catch(function(){}); }
  refresh(); setInterval(refresh,3000);
})();
</script>
'''


def _inject_ui(flask_app):
    @flask_app.after_request
    def inject_startup_status(response):
        try:
            if (
                response.status_code != 200
                or not response.content_type
                or 'text/html' not in response.content_type
            ):
                return response
            if request.path in ('/login', '/upload') or request.path.startswith('/mobile/'):
                return response
            text = response.get_data(as_text=True)
            if not text or 'easyprinter-startup-reliability' in text:
                return response
            marker = '<span class="pill pill-success">运行中</span>'
            cups_row_hint = 'CUPS状态'
            if cups_row_hint in text and marker in text:
                pos = text.find(cups_row_hint)
                badge = text.find(marker, pos)
                if badge >= 0:
                    text = (
                        text[:badge]
                        + '<span id="ep-cups-live-status" class="pill pill-default">检测中</span>'
                        + text[badge + len(marker):]
                    )
            script = _ui_script()
            text = (
                text.replace('</body>', script + '\n</body>')
                if '</body>' in text
                else text + script
            )
            response.set_data(text)
            response.headers['Content-Length'] = str(
                len(response.get_data())
            )
        except Exception:
            logger.exception('Startup status UI injection failed')
        return response


def apply_startup_reliability(flask_app, base_app):
    global _applied
    if _applied:
        return
    _applied = True
    _patch_cups_health(base_app)
    _patch_airprint_port(base_app)
    _register_routes(flask_app, base_app)
    _inject_ui(flask_app)


def fast_initialize(base_app):
    _start_fast_application_services(base_app)