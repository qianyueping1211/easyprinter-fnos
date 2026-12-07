#!/usr/bin/env python3
"""fnOS same-origin gateway for the existing EasyPrinter HTTP service."""
import argparse
import fcntl
import json
import http.client
import http.server
import os
from pathlib import Path
import re
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit

PREFIX = '/app/easyprinter'
ROOT = Path(__file__).resolve().parent
SOCKET = ROOT / 'easyprinter.sock'
STATE = Path('/var/apps/easyprinter/var')
HOP = {'connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization',
       'te', 'trailer', 'transfer-encoding', 'upgrade'}
LEGACY_UNIT = Path('/etc/systemd/system/easyprinter-embedded-gateway.service')
MINIAPP_TOKEN_PATH = '/api/miniapp/token'
MINIAPP_TOKEN_SCRIPT = '/static/js/miniapp-token-admin.js'
MINIAPP_PORT = 36310


def _miniapp_api():
    """Token helpers live in the 36310 service module next to this file."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        'easyprinter_miniapp_api', str(ROOT / 'easyprinter_miniapp_api.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MINIAPP_TOKEN_JS = r'''(function(){
var base='/app/easyprinter';
function esc(s){return String(s||'').replace(/[&<>"']/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c];});}
function req(method){return fetch(base+'/api/miniapp/token',{method:method,credentials:'same-origin',headers:{'X-Requested-With':'XMLHttpRequest'}}).then(function(r){return r.json().then(function(d){if(!r.ok||!d.success)throw new Error(d.message||('HTTP '+r.status));return d;});});}
function install(){
  if(document.getElementById('epMiniappToken'))return;
  var form=document.querySelector('form[action$="/settings"]');if(!form)return;
  var card=document.createElement('div');card.className='card';card.id='epMiniappToken';
  card.innerHTML='<div class="card-header"><div class="card-title">🔑 小程序打印令牌</div></div>'+
   '<div style="font-size:12px;color:var(--text-secondary);line-height:1.7;margin-bottom:10px">微信小程序通过 <b>http://&lt;NAS内网IP&gt;:36310</b> 调用打印接口，每个请求都要在请求头带上 <code>Authorization: Bearer 令牌</code>。重新生成后旧令牌立即失效，需要在小程序里更新。</div>'+
   '<div class="form-group"><label class="form-label">接口地址</label><input class="form-input" id="epMiniappUrl" readonly></div>'+
   '<div class="form-group"><label class="form-label">访问令牌</label><input class="form-input" id="epMiniappTokenValue" readonly value="加载中…" style="font-family:monospace"></div>'+
   '<div style="display:flex;gap:8px;flex-wrap:wrap"><button type="button" class="btn btn-default" id="epMiniappCopy">复制令牌</button><button type="button" class="btn btn-default" id="epMiniappShow">显示</button><button type="button" class="btn btn-danger" id="epMiniappRotate">重新生成</button></div>'+
   '<div id="epMiniappMsg" style="font-size:12px;margin-top:8px"></div>';
  form.parentNode.insertBefore(card,form.nextSibling);
  var input=document.getElementById('epMiniappTokenValue'),msg=document.getElementById('epMiniappMsg'),token='',shown=false;
  function render(){input.value=token?(shown?token:token.slice(0,4)+'••••••••••••'+token.slice(-4)):'（未生成）';document.getElementById('epMiniappShow').textContent=shown?'隐藏':'显示';}
  function fail(e){msg.style.color='var(--danger,#dc2626)';msg.textContent='失败：'+esc(e.message);}
  function load(d){token=d.token||'';document.getElementById('epMiniappUrl').value='http://'+(d.lan_ip||location.hostname)+':'+d.port;render();}
  req('GET').then(load).catch(fail);
  document.getElementById('epMiniappShow').onclick=function(){shown=!shown;render();};
  document.getElementById('epMiniappCopy').onclick=function(){if(!token)return;var done=function(){msg.style.color='var(--success,#16a34a)';msg.textContent='已复制';};if(navigator.clipboard&&window.isSecureContext){navigator.clipboard.writeText(token).then(done,function(){shown=true;render();input.select();document.execCommand('copy');done();});}else{shown=true;render();input.select();document.execCommand('copy');done();}};
  document.getElementById('epMiniappRotate').onclick=function(){if(!window.confirm('重新生成后，旧令牌立即失效，小程序需要更新令牌。确定继续？'))return;req('POST').then(function(d){load(d);shown=true;render();msg.style.color='var(--success,#16a34a)';msg.textContent='已生成新令牌';}).catch(fail);};
}
if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',install);else install();
})();'''


# Sidebar clicks load the page into an iframe that replaces the right-hand
# column, so the sidebar itself never reloads. Each page still loads whole
# inside the frame, which keeps every page script and the injected fnOS fixes
# working as they do today. A page without the sidebar (login) leaves the shell.
SHELL_NAV_SCRIPT = '/static/js/ep-shell-nav.js'
SHELL_NAV_JS = r'''(function(){
'use strict';
var FRAME_ID='epShellFrame';
function addStyle(css){var s=document.createElement('style');s.textContent=css;(document.head||document.documentElement).appendChild(s);}
var host=null;
try{if(window.frameElement&&window.frameElement.id===FRAME_ID)host=window.parent;}catch(e){}
if(host){
  // Inside the frame: show only the right-hand column.
  document.documentElement.classList.add('ep-in-shell');
  addStyle('.ep-in-shell .sidebar{display:none!important}.ep-in-shell .main-content{margin-left:0!important}.ep-in-shell .vc-join-overlay{display:none!important}');
  document.addEventListener('click',function(e){
    var api=host.__epShellNav;if(!api)return;
    var t=e.target&&e.target.closest?e.target.closest('.menu-toggle'):null;
    if(t){e.preventDefault();e.stopPropagation();api.toggleSidebar();return;}
    api.closeSidebar();
  },true);
  return;
}
var sidebar=document.getElementById('sidebar');
var main=document.querySelector('.layout > .main-content');
if(!sidebar||!main||!window.history||!history.pushState)return;
var frame=null;
function norm(p){return p.replace(/\/+$/,'')||'/';}
function eligible(a,e){
  if(!a||e.defaultPrevented||e.button!==0||e.metaKey||e.ctrlKey||e.shiftKey||e.altKey)return false;
  if(a.target&&a.target!=='_self')return false;
  if(a.hasAttribute('download'))return false;
  var raw=a.getAttribute('href')||'';if(!raw||raw.charAt(0)==='#')return false;
  var u;try{u=new URL(a.href,location.href);}catch(x){return false;}
  if(u.origin!==location.origin)return false;
  if(/\/logout$/.test(norm(u.pathname)))return false;
  return true;
}
function setActive(url){
  var p;try{p=norm(new URL(url,location.href).pathname);}catch(x){return;}
  sidebar.querySelectorAll('a.nav-item').forEach(function(a){
    var q;try{q=norm(new URL(a.href,location.href).pathname);}catch(x){q='';}
    a.classList.toggle('active',!!q&&q===p&&a.getAttribute('href').charAt(0)!=='#');
  });
}
function closeSidebar(){
  sidebar.classList.remove('open');
  var t=document.querySelector('.menu-toggle');if(t)t.setAttribute('aria-expanded','false');
}
function toggleSidebar(){
  var open=sidebar.classList.toggle('open');
  var t=document.querySelector('.menu-toggle');if(t)t.setAttribute('aria-expanded',open?'true':'false');
}
window.__epShellNav={closeSidebar:closeSidebar,toggleSidebar:toggleSidebar};
function onFrameLoad(){
  var w,href,d;
  try{w=frame.contentWindow;href=w.location.href;d=w.document;}catch(x){return;}
  if(!href||href==='about:blank')return;
  if(!d.getElementById('sidebar')){location.replace(href);return;}
  if(d.title)document.title=d.title;
  // Links, form posts and redirects inside the frame: keep the address bar in step.
  if(href!==location.href)history.replaceState({epShell:href},'',href);
  setActive(href);
  frame.classList.remove('ep-loading');
}
function ensureFrame(){
  if(frame)return frame;
  addStyle('.ep-shell-on{overflow:hidden}.main-content.ep-shell-active>:not(#'+FRAME_ID+'){display:none!important}'+
    '#'+FRAME_ID+'{display:block;width:100%;height:100vh;height:100dvh;border:0;background:var(--bg,transparent);transition:opacity .12s}'+
    '#'+FRAME_ID+'.ep-loading{opacity:.55}');
  frame=document.createElement('iframe');
  frame.id=FRAME_ID;frame.name=FRAME_ID;frame.title='EasyPrinter';
  frame.addEventListener('load',onFrameLoad);
  main.appendChild(frame);
  main.classList.add('ep-shell-active');
  document.documentElement.classList.add('ep-shell-on');
  document.body.classList.add('ep-shell-on');
  window.scrollTo(0,0);
  return frame;
}
function go(url,push){
  ensureFrame();
  frame.classList.add('ep-loading');
  try{frame.contentWindow.location.replace(url);}catch(x){frame.src=url;}
  if(push)history.pushState({epShell:url},'',url);
  setActive(url);
  closeSidebar();
}
sidebar.addEventListener('click',function(e){
  var a=e.target&&e.target.closest?e.target.closest('a'):null;
  if(!eligible(a,e))return;
  e.preventDefault();
  var url=new URL(a.href,location.href).href;
  if(frame&&url===location.href){go(url,false);return;}
  go(url,true);
});
window.addEventListener('popstate',function(e){
  var url=(e.state&&e.state.epShell)||location.href;
  if(!frame&&url===location.href)return;
  go(url,false);
});
})();'''


def retire_legacy_service():
    if LEGACY_UNIT.exists():
        subprocess.run(['systemctl', 'disable', '--now', LEGACY_UNIT.name], check=True)
        LEGACY_UNIT.unlink()
        subprocess.run(['systemctl', 'daemon-reload'], check=True)


def native_pid():
    try:
        pid = int((STATE / 'embedded-gateway.pid').read_text())
        cmdline = Path('/proc/%d/cmdline' % pid).read_bytes().split(b'\0')
        if (pid > 1 and str(Path(__file__).resolve()).encode() in cmdline
                and b'--serve' in cmdline and os.getpgid(pid) == pid):
            return pid
    except (OSError, ValueError):
        pass
    return None


def gateway_ready():
    if native_pid() is None:
        return False
    class UnixHTTP(http.client.HTTPConnection):
        def connect(self):
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.sock.settimeout(3)
            self.sock.connect(str(SOCKET))
    connection = UnixHTTP('localhost', timeout=3)
    try:
        connection.request('GET', PREFIX + '/api/health')
        response = connection.getresponse()
        body = response.read(16384)
        return response.status == 200 and json.loads(body).get('status') == 'ok'
    except (OSError, ValueError, http.client.HTTPException):
        return False
    finally:
        connection.close()


def start_native():
    retire_legacy_service()
    if gateway_ready():
        return
    if native_pid() is not None:
        stop()
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / 'embedded-gateway.log').open('ab') as log:
        process = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), '--serve'],
            stdin=subprocess.DEVNULL, stdout=log, stderr=log,
            start_new_session=True, close_fds=True)
    for _ in range(40):
        if gateway_ready():
            return
        if process.poll() is not None:
            raise RuntimeError('Embedded gateway exited; check embedded-gateway.log')
        time.sleep(0.5)
    stop()
    raise RuntimeError('Embedded gateway did not become ready within startup budget')


def gateway_host(host, origin):
    """Restore a stripped port only for this device's configured fnOS origin.

    The fnOS Unix-socket proxy uses a hostname-only Host. Do not trust arbitrary
    Origin/forwarding headers: require the same hostname and a scheme/port pair
    read from the root-managed fnOS gateway configuration. Keep Origin intact.
    """
    try:
        source = urlsplit(str(origin or ''))
        target = urlsplit('//' + str(host or ''))
        if (source.scheme not in ('http', 'https')
                or source.username is not None or source.password is not None
                or source.path not in ('', '/') or source.query or source.fragment
                or not source.hostname or not target.hostname
                or source.hostname.lower() != target.hostname.lower()
                or target.port is not None or source.port is None):
            return host
        configuration = json.loads(
            Path('/usr/trim/etc/network_gateway_setting.conf').read_text())
        configured = configuration['schema'][source.scheme]['port']
        if type(configured) is int and 1 <= configured <= 65535 and source.port == configured:
            return source.netloc
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return host


def prefixed(value):
    if value.startswith('/') and not value.startswith('//') and not (
            value == PREFIX or value.startswith(PREFIX + '/')):
        return PREFIX + value
    return value


def rewrite_preview_json(data):
    """Keep dynamically assigned preview image/PDF URLs inside this gateway."""
    try:
        payload = json.loads(data)
        if not isinstance(payload, dict):
            return data
        changed = False
        for key in ('preview_url', 'preview_page_url', 'preview_page_template'):
            value = payload.get(key)
            if isinstance(value, str):
                rewritten = prefixed(value)
                if rewritten != value:
                    payload[key] = rewritten
                    changed = True
        if changed:
            return json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    except (ValueError, TypeError):
        pass
    return data


BOOTSTRAP = r'''<script>(function(){
const p='/app/easyprinter';
function fix(u){return typeof u==='string'&&u[0]==='/'&&u[1]!=='/'&&u!==p&&!u.startsWith(p+'/')?p+u:u;}
const fetch0=window.fetch;
window.fetch=function(u,o){if(typeof u==='string')u=fix(u);else if(u instanceof Request){let v=new URL(u.url);if(v.origin===location.origin&&!v.pathname.startsWith(p+'/'))u=new Request(v.origin+fix(v.pathname)+v.search,u);}return fetch0.call(this,u,o);};
const open0=XMLHttpRequest.prototype.open;
XMLHttpRequest.prototype.open=function(m,u){let a=Array.from(arguments);a[1]=fix(u);return open0.apply(this,a);};
function attrs(root){root.querySelectorAll('[href],[src],form[action]').forEach(el=>{for(let k of ['href','src','action'])if(el.hasAttribute(k))el.setAttribute(k,fix(el.getAttribute(k)));});}
document.addEventListener('DOMContentLoaded',()=>{attrs(document);new MutationObserver(ms=>ms.forEach(m=>m.addedNodes.forEach(n=>{if(n.nodeType===1){attrs(n);for(let k of ['href','src','action'])if(n.hasAttribute(k))n.setAttribute(k,fix(n.getAttribute(k)));}}))).observe(document.body,{childList:true,subtree:true});});
})();</script>'''


# Runs in <head>: a page loading inside the shell frame hides its own sidebar
# before the first paint, so the nested sidebar never flashes.
SHELL_FRAME_HEAD = (
    '<script>(function(){try{var f=window.frameElement;'
    'if(f&&f.id==="epShellFrame")document.documentElement.classList.add("ep-in-shell");'
    '}catch(e){}})();</script>'
    '<style>.ep-in-shell .sidebar{display:none!important}'
    '.ep-in-shell .main-content{margin-left:0!important}'
    '.ep-in-shell .vc-join-overlay{display:none!important}</style>')


def rewrite(data, content_type):
    if not any(x in content_type for x in ('text/html', 'javascript', 'text/css')):
        return data
    text = data.decode('utf-8')
    # Root-relative HTML attributes and CSS resources must stay on the gateway.
    text = re.sub(r'''(\b(?:href|src|action)\s*=\s*["'])(/(?!/)[^"']*)''',
                  lambda m: m[1] + prefixed(m[2]), text)
    text = re.sub(r'''(url\(\s*["']?)(/(?!/)[^\s)'";]+)''',
                  lambda m: m[1] + prefixed(m[2]), text)
    # Hard-coded first-party URLs in the application JavaScript.
    routes = r'api|preview|static|login|logout|upload|printers|scanner|queue|settings|about|logs|drivers|fonts|cloud-print|virtual-clients|connection-guide|supplies|change-password'
    text = re.sub(r'''(["'])(/(?:''' + routes + r''')(?:[/?#][^"'\n]*)?)(\1)''',
                  lambda m: m[1] + prefixed(m[2]) + m[3], text)
    text = re.sub(r'''((?:location\.href|location)\s*=\s*)(["'])(/[^"'\n]*)(\2)''',
                  lambda m: m[1] + m[2] + prefixed(m[3]) + m[4], text)
    if 'text/html' in content_type:
        if re.search(r'<head\b[^>]*>', text, re.I):
            text = re.sub(r'(<head\b[^>]*>)', lambda m: m[0] + BOOTSTRAP + SHELL_FRAME_HEAD,
                          text, count=1, flags=re.I)
        else:
            text = BOOTSTRAP + SHELL_FRAME_HEAD + text
    return text.encode('utf-8')


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, fmt, *args):
        print(fmt % args, file=sys.stderr, flush=True)

    def _json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Connection', 'close')
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def _is_admin(self):
        """Ask EasyPrinter itself whether this browser session is a logged-in admin.

        Uses the settings page: it is the page the token card lives on, needs an
        admin session, stays reachable during the forced first password change,
        and does not depend on cloud/CUPS state. Returns True, False, or None
        when EasyPrinter could not answer.
        """
        cookie = self.headers.get('Cookie', '')
        if not cookie:
            return False
        connection = http.client.HTTPConnection('127.0.0.1', 6310, timeout=30)
        try:
            connection.request('GET', '/settings', headers={
                'Cookie': cookie, 'Accept': 'text/html',
                'Host': gateway_host(self.headers.get('Host', 'localhost'),
                                     self.headers.get('Origin', ''))})
            response = connection.getresponse()
            response.read()
            if response.status == 200:
                return True
            if response.status in (301, 302, 303, 307, 308, 401, 403):
                return False
            self.log_error('Admin check got HTTP %s', response.status)
            return None
        except (OSError, http.client.HTTPException) as exc:
            self.log_error('Admin check failed: %s', exc)
            return None
        finally:
            connection.close()

    def miniapp_token(self):
        if self.command not in ('GET', 'POST'):
            self._json(405, {'success': False, 'message': '不支持的请求方法'})
            return
        if self.headers.get('X-Requested-With', '').lower() != 'xmlhttprequest':
            self._json(400, {'success': False, 'message': '请求无效'})
            return
        if self.command == 'POST':
            fetch_site = self.headers.get('Sec-Fetch-Site', '').lower()
            if fetch_site and fetch_site not in ('same-origin', 'same-site'):
                self._json(403, {'success': False, 'message': '跨站请求已被拒绝'})
                return
        admin = self._is_admin()
        if admin is None:
            self._json(503, {'success': False, 'message': '暂时无法校验登录状态，请稍后刷新重试'})
            return
        if not admin:
            self._json(401, {'success': False, 'message': '登录已过期，请刷新页面重新登录'})
            return
        try:
            api = _miniapp_api()
            token = api.rotate_token() if self.command == 'POST' else api.load_token(create=True)
        except Exception as exc:
            self.log_error('Mini program token error: %s', exc)
            self._json(500, {'success': False, 'message': '令牌读写失败'})
            return
        lan_ip = ''
        try:
            probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            probe.connect(('10.255.255.255', 1))
            lan_ip = probe.getsockname()[0]
            probe.close()
        except OSError:
            pass
        self._json(200, {'success': True, 'token': token, 'port': MINIAPP_PORT, 'lan_ip': lan_ip})

    def static_script(self, source):
        body = source.encode('utf-8')
        self.send_response(200)
        self.send_header('Content-Type', 'application/javascript; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-cache')
        self.send_header('Connection', 'close')
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)
        self.close_connection = True

    def proxy(self):
        path = self.path
        if path == PREFIX or path.startswith(PREFIX + '/') or path.startswith(PREFIX + '?'):
            path = path[len(PREFIX):] or '/'
        if path.startswith('?'):
            path = '/' + path
        if not path.startswith('/') or path.startswith('//'):
            self.send_error(400)
            return
        bare = path.split('?', 1)[0]
        if bare == MINIAPP_TOKEN_PATH:
            self.miniapp_token()
            return
        if bare == MINIAPP_TOKEN_SCRIPT and self.command in ('GET', 'HEAD'):
            self.static_script(MINIAPP_TOKEN_JS)
            return
        if bare == SHELL_NAV_SCRIPT and self.command in ('GET', 'HEAD'):
            self.static_script(SHELL_NAV_JS)
            return
        if self.headers.get('Transfer-Encoding'):
            self.send_error(411, 'Content-Length required')
            return
        connection = http.client.HTTPConnection('127.0.0.1', 6310, timeout=300)
        response_started = False
        try:
            headers = {k: v for k, v in self.headers.items()
                       if k.lower() not in HOP | {'accept-encoding', 'expect'}}
            # Preserve Origin and repair only a verified fnOS hostname-only Host.
            headers['Host'] = gateway_host(self.headers.get('Host', 'localhost'),
                                           self.headers.get('Origin', ''))
            headers['Accept-Encoding'] = 'identity'
            headers['Connection'] = 'close'
            connection.putrequest(self.command, path, skip_host=True,
                                  skip_accept_encoding=True)
            for k, v in headers.items():
                connection.putheader(k, v)
            connection.endheaders()
            remaining = int(self.headers.get('Content-Length', '0'))
            while remaining:
                chunk = self.rfile.read(min(65536, remaining))
                if not chunk:
                    raise ConnectionError('Truncated request body')
                connection.send(chunk)
                remaining -= len(chunk)
            response = connection.getresponse()
            content_type = response.getheader('Content-Type', '')
            transformed = self.command != 'HEAD' and any(
                x in content_type for x in ('text/html', 'javascript', 'text/css'))
            preview_json = (self.command == 'POST' and response.status == 200
                            and path.split('?', 1)[0] == '/api/preview'
                            and 'application/json' in content_type)
            if preview_json:
                body = rewrite_preview_json(response.read())
                transformed = True
            else:
                body = rewrite(response.read(), content_type) if transformed else None
                if (body is not None and 'text/html' in content_type
                        and path.split('?', 1)[0] == '/settings' and response.status == 200):
                    tag = ('<script src="' + PREFIX + MINIAPP_TOKEN_SCRIPT + '"></script>').encode()
                    lowered = body.lower()
                    at = lowered.rfind(b'</body>')
                    body = body[:at] + tag + body[at:] if at >= 0 else body + tag
                if (body is not None and 'text/html' in content_type
                        and response.status == 200 and b'id="sidebar"' in body):
                    tag = ('<script src="' + PREFIX + SHELL_NAV_SCRIPT + '"></script>').encode()
                    at = body.lower().rfind(b'</body>')
                    body = body[:at] + tag + body[at:] if at >= 0 else body + tag
            self.send_response(response.status)
            for k, v in response.getheaders():
                if k.lower() in HOP or (transformed and k.lower() in {
                        'content-length', 'etag', 'content-md5'}):
                    continue
                if k.lower() == 'location':
                    parsed = urlsplit(v)
                    if parsed.netloc == headers['Host']:
                        v = prefixed(parsed.path or '/') + (
                            '?' + parsed.query if parsed.query else '')
                    else:
                        v = prefixed(v)
                if k.lower() == 'set-cookie':
                    v = re.sub(r'(?i)(;\s*Path=)/(?=;|$)',
                               lambda m: m[1] + PREFIX + '/', v)
                self.send_header(k, v)
            if transformed:
                self.send_header('Content-Length', str(len(body)))
            self.send_header('Connection', 'close')
            self.end_headers()
            response_started = True
            if self.command != 'HEAD':
                if body is not None:
                    self.wfile.write(body)
                else:
                    while True:
                        chunk = response.read(65536)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        self.wfile.flush()
        except (ConnectionError, OSError, http.client.HTTPException, ValueError) as exc:
            self.log_error('Upstream request failed: %s', exc)
            if not response_started:
                self.send_error(502, 'EasyPrinter service is not ready')
            self.close_connection = True
        finally:
            connection.close()
            self.close_connection = True

    do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = proxy


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def stop():
    pidfile = STATE / 'embedded-gateway.pid'
    try:
        pid = int(pidfile.read_text())
        cmdline = Path('/proc/%d/cmdline' % pid).read_bytes().split(b'\0')
        if str(Path(__file__).resolve()).encode() in cmdline and b'--serve' in cmdline:
            if os.getpgid(pid) != pid:
                raise RuntimeError('Gateway PID is not the expected process-group leader')
            os.killpg(pid, signal.SIGTERM)
            # Lifecycle callbacks may call start again immediately after stop.
            # Wait until the old process releases its lock before launching it.
            for _ in range(60):
                try:
                    current = Path('/proc/%d/cmdline' % pid).read_bytes().split(b'\0')
                    if str(Path(__file__).resolve()).encode() not in current:
                        break
                except OSError:
                    break
                time.sleep(0.1)
            else:
                raise RuntimeError('Gateway did not finish stopping')
    except (OSError, ValueError):
        pass


def serve():
    STATE.mkdir(parents=True, exist_ok=True)
    lock = (STATE / 'embedded-gateway.lock').open('w')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return
    SOCKET.unlink(missing_ok=True)
    server = Server(str(SOCKET), Handler)
    # The socket is used by the fnOS gateway; upstream authentication remains on.
    os.chmod(SOCKET, 0o666)
    (STATE / 'embedded-gateway.pid').write_text(str(os.getpid()))
    def shutdown(*_):
        threading.Thread(target=server.shutdown, daemon=True).start()
    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    try:
        server.serve_forever()
    finally:
        server.server_close()
        SOCKET.unlink(missing_ok=True)
        (STATE / 'embedded-gateway.pid').unlink(missing_ok=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--serve', action='store_true')
    parser.add_argument('--stop', action='store_true')
    parser.add_argument('--status', action='store_true')
    args = parser.parse_args()
    if args.stop:
        retire_legacy_service()
        stop()
    elif args.status:
        sys.exit(0 if gateway_ready() else 3)
    elif args.serve:
        serve()
    else:
        start_native()
