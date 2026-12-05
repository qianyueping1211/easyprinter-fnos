import os
import sys
import uuid
import time
import logging
from logging.handlers import RotatingFileHandler
import socket
import json
import re
import subprocess
import threading
import shutil
from functools import wraps
from flask import (Flask, render_template, request, redirect, url_for,
                   flash, jsonify, send_file, abort, session, Response)
from werkzeug.utils import secure_filename

import config
import models
from cups_manager import cups_mgr
from print_engine import print_engine
from cloud_client import cloud_client, CloudApiError
from airprint import airprint_mgr
from doc_converter import doc_converter
import qr_service
import supplies
from supplies import supplies_monitor
from notifications import notification_mgr
import driver_installer
from driver_packages import driver_pkg_mgr
from ai_driver_adapter import diagnose as diagnose_driver
from consumable_catalog import consumable_catalog
from driver_strategy import package_for_brand
import font_manager

os.makedirs(config.LOG_DIR, exist_ok=True)
_app_log_handler = RotatingFileHandler(
    os.path.join(config.LOG_DIR, 'easyprinter.log'),
    maxBytes=4 * 1024 * 1024, backupCount=5, encoding='utf-8'
)
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(name)s: %(message)s',
    handlers=[logging.StreamHandler(sys.stdout), _app_log_handler],
    force=True,
)
logger = logging.getLogger('easyprinter')

app = Flask(__name__)
app.secret_key = config.SECRET_KEY
app.config['MAX_CONTENT_LENGTH'] = config.MAX_UPLOAD_SIZE
app.jinja_env.globals['APP_VERSION'] = '1.6.9'


def get_app_config():
    return config.load_config()


def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in config.ALLOWED_EXTENSIONS


def format_size(size_bytes):
    if size_bytes < 1024:
        return f"{size_bytes} B"
    elif size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    else:
        return f"{size_bytes / (1024 * 1024):.1f} MB"


def format_time(ts):
    if not ts:
        return '-'
    import datetime
    try:
        return datetime.datetime.fromtimestamp(ts).strftime('%Y-%m-%d %H:%M:%S')
    except Exception:
        return '-'


app.jinja_env.filters['filesizeformat'] = format_size
app.jinja_env.filters['datetimeformat'] = format_time


def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        cfg = get_app_config()
        if not cfg.get('auth_enabled', True):
            return f(*args, **kwargs)
        if session.get('authenticated'):
            return f(*args, **kwargs)
        if request.path.startswith('/api/'):
            return jsonify({'error': 'Authentication required', 'redirect': '/login'}), 401
        return redirect(url_for('login', next=request.path))
    return decorated_function


@app.context_processor
def inject_globals():
    cfg = get_app_config()
    printers = cups_mgr.get_printers()
    default_printer = cups_mgr.get_default_printer()
    is_authenticated = session.get('authenticated', False) or not cfg.get('auth_enabled', True)
    return {
        'site_name': 'EasyPrinter 易打印',
        'printers': printers,
        'default_printer': default_printer,
        'app_config': cfg,
        'current_year': time.strftime('%Y'),
        'is_authenticated': is_authenticated,
    }


PUBLIC_PATHS = {'/login', '/upload', '/api/health', '/api/devices',
                '/api/print', '/api/drivers', '/api/qr.png', '/api/preview'}


@app.before_request
def check_auth():
    if request.path.startswith('/static/'):
        return None
    if request.method == 'OPTIONS':
        return None
    if request.path in PUBLIC_PATHS or any(request.path.startswith(p) for p in ['/static/', '/mobile/', '/dl/', '/preview/']):
        return None
    cfg = get_app_config()
    if not cfg.get('auth_enabled', True):
        return None
    if session.get('authenticated'):
        return None
    if request.path.startswith('/api/'):
        return jsonify({'error': 'Authentication required'}), 401
    return redirect(url_for('login', next=request.path))


@app.route('/login', methods=['GET', 'POST'])
def login():
    cfg = get_app_config()
    if not cfg.get('auth_enabled', True):
        return redirect(url_for('dashboard'))
    if session.get('authenticated'):
        return redirect(url_for('dashboard'))
    if request.method == 'POST':
        username = request.form.get('username', '').strip()
        password = request.form.get('password', '')
        expected_user = cfg.get('username', 'admin')
        expected_hash = cfg.get('password_hash', '')
        if username == expected_user and config.verify_password(password, expected_hash):
            session['authenticated'] = True
            session['username'] = username
            next_url = request.args.get('next', url_for('dashboard'))
            if not next_url or next_url.startswith('/login'):
                next_url = url_for('dashboard')
            return redirect(next_url)
        flash('用户名或密码错误', 'error')
    return render_template('login.html')


@app.route('/logout')
def logout():
    session.pop('authenticated', None)
    session.pop('username', None)
    return redirect(url_for('login'))


@app.route('/')
@login_required
def dashboard():
    stats = print_engine.get_queue_stats()
    recent_jobs = models.get_jobs(limit=10)
    printers = cups_mgr.get_printers()
    default_printer = cups_mgr.get_default_printer()
    return render_template('dashboard.html',
                         stats=stats, recent_jobs=recent_jobs,
                         printers=printers, default_printer=default_printer,
                         active_page='dashboard')


@app.route('/printers')
@login_required
def printers_page():
    printers = cups_mgr.get_printers()
    drivers = cups_mgr.get_ppd_drivers()
    configs = models.get_all_printer_configs()
    printer_names = [p['name'] for p in printers]
    supplies_data = supplies.get_cached_all_supplies(printer_names)
    for p in printers:
        for c in configs:
            if c['printer_name'] == p['name']:
                p['config'] = c
                break
        sup = supplies_data.get(p['name'])
        if sup:
            p['supplies'] = sup
    ip_addr = qr_service.get_local_ip()
    return render_template('printers.html', printers=printers, drivers=drivers,
                         active_page='printers', ip=ip_addr)


@app.route('/drivers')
@login_required
def drivers_page():
    packages = driver_pkg_mgr.get_package_status()
    installed = driver_installer.list_installed_drivers()
    summary = {
        'cups_ready': cups_mgr.is_cups_ready(),
        'ppd_count': len(cups_mgr.get_ppd_drivers()),
        'custom_count': sum(1 for item in installed if item.get('source') == 'custom'),
    }
    return render_template('drivers.html', packages=packages, driver_summary=summary,
                           active_page='drivers')


@app.route('/supplies')
@login_required
def supplies_page():
    printers = cups_mgr.get_printers()
    data = supplies.get_all_supplies([p['name'] for p in printers], cups_mgr)
    for printer in printers:
        real_info = data.get(printer['name'], {
            'supplies': [], 'source': 'none', 'has_data': False
        })
        catalog_query = (printer.get('make_model') or printer.get('detected_model') or
                         printer.get('device_uri') or printer.get('display_name') or printer['name'])
        catalog = {'brand': '', 'model': '', 'items': []}
        try:
            catalog = consumable_catalog.lookup_printer(catalog_query) or catalog
        except Exception as exc:
            logger.warning('Supplies catalogue lookup failed for %s: %s', printer.get('name'), exc)
        usage = models.get_printer_usage(printer['name'])
        printer['supplies'] = real_info
        printer['usage'] = usage
        printer['consumable_catalog'] = catalog
        printer['consumable_items'] = supplies.build_consumable_view(
            catalog.get('items') or [], real_info, usage)
    return render_template('supplies.html', printers=printers, active_page='supplies')


@app.route('/api/consumables/recommend')
@login_required
def api_consumable_recommend():
    printer_name = request.args.get('printer', '').strip()
    consumable_model = request.args.get('model', '').strip()
    if not printer_name or not consumable_model:
        return jsonify({'success': False, 'message': '缺少打印机或耗材型号'}), 400
    printer = cups_mgr.get_printer(printer_name)
    if not printer:
        return jsonify({'success': False, 'message': '打印机不存在'}), 404
    query = (printer.get('make_model') or printer.get('device_uri') or
             printer.get('display_name') or printer_name)
    catalog = consumable_catalog.lookup_printer(query) or {'items': []}
    target = None
    wanted = consumable_catalog._norm(consumable_model)
    for item in catalog.get('items') or []:
        if consumable_catalog._norm(item.get('model')) == wanted:
            target = item
            break
    if not target:
        return jsonify({'success': False, 'message': '未找到该耗材型号'}), 404
    recommend_printer = (printer.get('make_model') or printer.get('detected_model') or
                         printer.get('display_name') or catalog.get('model') or query)
    target_for_search = dict(target)
    target_for_search['brand'] = catalog.get('brand', '')
    goods = consumable_catalog.recommend_goods(
        recommend_printer, [target_for_search],
        force=request.args.get('force') in ('1', 'true', 'yes'))
    recommend_status = consumable_catalog.goods_status(recommend_printer, [target_for_search])
    status_messages = {
        'disabled': '云管理后台已关闭商品推荐',
        'pdd_not_configured': '云服务器尚未配置拼多多联盟',
        'pdd_disabled': '云服务器拼多多联盟当前未启用',
        'credentials_missing': '云服务器联盟 AppKey/AppSecret 配置不完整',
        'no_product': '联盟暂未搜索到该耗材的真实商品',
    }
    return jsonify({
        'success': True,
        'printer': printer_name,
        'catalog_model': catalog.get('model', ''),
        'consumable': target,
        'goods': goods,
        'recommend_status': recommend_status,
        'message': '' if goods else status_messages.get(recommend_status, '云端联盟暂未返回该耗材的真实购买地址'),
    })


@app.route('/printers/add', methods=['POST'])
@login_required
def add_printer():
    name = request.form.get('name', '').strip()
    device_uri = request.form.get('device_uri', '').strip()
    location = request.form.get('location', '').strip()
    description = request.form.get('description', '').strip()
    ppd_file = request.form.get('ppd_file', '').strip()
    auto_name = request.form.get('auto_name', '').strip()
    if auto_name:
        if not name:
            name = auto_name
    if not name:
        if description:
            name = description
        elif device_uri:
            name = device_uri.split('/')[-1].split('?')[0].replace('%20', '_')[:30]
    if not name:
        flash('打印机名称不能为空', 'error')
        return redirect(url_for('printers_page'))
    if not cups_mgr.validate_device_uri(device_uri):
        flash('连接 URI 无效，仅支持 USB / IPP / IPPS / DNS-SD / Socket / LPD / HTTP(S)', 'error')
        return redirect(url_for('printers_page'))
    existing_names = {p.get('name') for p in cups_mgr.get_printers()}
    safe_name = cups_mgr.make_queue_name(name, existing_names)
    selected_driver = ppd_file.strip() if ppd_file and ppd_file.strip() else None
    success, msg = cups_mgr.add_printer(safe_name, device_uri, driver_name=selected_driver,
                                        location=location, description=description or name)
    if success:
        flash(f'打印机 {description or name} 添加成功', 'success')
        cfg = get_app_config()
        if cfg.get('airprint_enabled', True):
            def _publish_async():
                time.sleep(1)
                try:
                    airprint_mgr.publish_printer(safe_name, description or name, location)
                except Exception as e:
                    logging.error(f"async airprint publish error: {e}")
            threading.Thread(target=_publish_async, daemon=True).start()
    else:
        flash(f'添加失败: {msg}', 'error')
    return redirect(url_for('printers_page'))


@app.route('/printers/<name>/delete', methods=['POST'])
@login_required
def delete_printer(name):
    from urllib.parse import unquote
    name = unquote(name).strip()
    airprint_mgr.unpublish_printer(name)
    deleted = cups_mgr.delete_printer(name)
    if deleted:
        models.delete_printer_config(name)
        flash(f'打印机 {name} 已删除', 'success')
    else:
        flash('删除失败', 'error')
    return redirect(url_for('printers_page'))


@app.route('/api/printers/<path:name>/delete', methods=['POST'])
@login_required
def api_delete_printer(name):
    from urllib.parse import unquote
    name = unquote(name)
    logger.info(f"API delete printer request: {name!r}")
    airprint_mgr.unpublish_printer(name)
    ok = cups_mgr.delete_printer(name)
    if ok:
        try:
            models.delete_printer_config(name)
        except Exception as e:
            logger.warning(f"delete_printer_config error: {e}")
    import subprocess
    try:
        r = subprocess.run(['lpstat', '-v'], capture_output=True, text=True, timeout=10)
        remaining = [l for l in r.stdout.splitlines() if name.replace(' ', '_') in l or name.replace('_', ' ') in l or name in l]
    except Exception:
        remaining = []
    if ok and not remaining:
        return jsonify({'success': True, 'message': f'打印机 {name} 已删除'})
    if remaining:
        return jsonify({'success': False, 'message': f'删除命令已执行，但打印机仍在列表中，请刷新重试'})
    return jsonify({'success': ok, 'message': '删除失败，请查看日志了解详情'})


@app.route('/printers/<name>/default', methods=['POST'])
@login_required
def set_default_printer(name):
    if cups_mgr.set_default_printer(name):
        flash(f'已将 {name} 设为默认打印机', 'success')
    else:
        flash('设置失败', 'error')
    return redirect(url_for('printers_page'))


@app.route('/printers/<name>/test', methods=['POST'])
@login_required
def test_page(name):
    if cups_mgr.print_test_page(name):
        flash('测试页已发送', 'success')
    else:
        flash('测试页发送失败', 'error')
    return redirect(url_for('printers_page'))


@app.route('/queue')
@login_required
def queue_page():
    jobs = models.get_jobs(limit=200)
    cups_jobs = cups_mgr.get_jobs(which='all')
    jobs_by_cups_id = {str(cj['job_id']): cj for cj in cups_jobs}
    for j in jobs:
        cj = jobs_by_cups_id.get(str(j.get('job_id_cups', 0)))
        if cj:
            j['cups_state'] = cj.get('state', '')
        source = str(j.get('submitted_by') or '')
        status = str(j.get('status') or '')
        source_exists = bool(j.get('file_path') and os.path.exists(j['file_path']))
        j['source_file_exists'] = source_exists
        j['can_cancel'] = status in ('pending', 'processing', 'printing')
        j['can_retry'] = status == 'failed' and source not in ('cloud', 'external') and source_exists
        j['can_reprint'] = status == 'completed' and source not in ('cloud', 'external') and source_exists
        j['can_delete'] = status in ('completed', 'failed', 'cancelled')
    return render_template('queue.html', jobs=jobs, active_page='queue')


@app.route('/queue/<int:job_id>/cancel', methods=['POST'])
@login_required
def cancel_job(job_id):
    if print_engine.cancel_job(job_id):
        flash('任务已取消', 'success')
    else:
        flash('取消失败', 'error')
    return redirect(url_for('queue_page'))


@app.route('/queue/<int:job_id>/retry', methods=['POST'])
@login_required
def retry_job(job_id):
    if print_engine.retry_job(job_id):
        flash('任务已重新提交', 'success')
    else:
        flash('重试失败', 'error')
    return redirect(url_for('queue_page'))


@app.route('/queue/<int:job_id>/reprint', methods=['POST'])
@login_required
def reprint_job(job_id):
    """Create a fresh job from a previous upload without making the user find it again."""
    job = models.get_job(job_id)
    if not job or job.get('status') != 'completed' or job.get('submitted_by') in ('cloud', 'external'):
        flash('该任务不能在 NAS 本地直接再次打印，请从原入口重新提交', 'error')
        return redirect(url_for('queue_page'))
    if not job.get('file_path') or not os.path.exists(job['file_path']):
        flash('原文件已不存在，请重新上传后打印', 'error')
        return redirect(url_for('queue_page'))
    printer_name = request.form.get('printer_name', '').strip() or job['printer_name']
    if not cups_mgr.get_printer(printer_name):
        printer_name = cups_mgr.get_default_printer() or job['printer_name']
    # Each job owns its upload so deleting either history row cannot break the other.
    replay_path = os.path.join(config.UPLOAD_DIR, f"{uuid.uuid4().hex[:12]}_reprint_{secure_filename(job['file_name']) or 'file'}")
    shutil.copy2(job['file_path'], replay_path)
    copies = max(1, min(99, int(request.form.get('copies', job.get('copies', 1)) or 1)))
    new_id = print_engine.submit_job(
        printer_name=printer_name,
        file_name=job['file_name'],
        file_path=replay_path,
        copies=copies,
        page_range=job.get('page_range', ''),
        paper_size=job.get('paper_size', 'A4'),
        orientation=job.get('orientation', 'portrait'),
        duplex=job.get('duplex', 'none'),
        color_mode=job.get('color_mode', 'color'),
        scale_mode=job.get('scale_mode', 'actual'),
        scale=job.get('scale', 100),
        margin=job.get('margin', 'normal'),
        submitted_by='reprint',
        original_file_path=job.get('original_file_path', ''),
    )
    flash(f'已再次提交打印（任务 #{new_id}）', 'success')
    return redirect(url_for('queue_page'))


@app.route('/queue/<int:job_id>/delete', methods=['POST'])
@login_required
def delete_job(job_id):
    if print_engine.delete_job(job_id):
        flash('任务已删除', 'success')
    else:
        flash('删除失败', 'error')
    return redirect(url_for('queue_page'))




def _cleanup_preview_cache(max_age=3600):
    """Delete abandoned preview workspaces. Printed jobs own their own PDF copy."""
    try:
        now = time.time()
        os.makedirs(config.PREVIEW_DIR, exist_ok=True)
        for name in os.listdir(config.PREVIEW_DIR):
            path = os.path.join(config.PREVIEW_DIR, name)
            if not os.path.isdir(path):
                continue
            try:
                if now - os.path.getmtime(path) > max_age:
                    shutil.rmtree(path, ignore_errors=True)
            except OSError:
                pass
    except Exception as exc:
        logger.debug('preview cleanup failed: %s', exc)


def _preview_workspace(token):
    if not re.match(r'^[a-f0-9]{32}$', str(token or '')):
        return None
    path = os.path.join(config.PREVIEW_DIR, token)
    return path if os.path.isdir(path) else None


def _read_preview_meta(token):
    path = _preview_workspace(token)
    if not path:
        return None
    meta_path = os.path.join(path, 'meta.json')
    try:
        with open(meta_path, 'r', encoding='utf-8') as handle:
            meta = json.load(handle)
        pdf_path = os.path.join(path, 'preview.pdf')
        if not os.path.isfile(pdf_path):
            return None
        meta['pdf_path'] = pdf_path
        meta['workspace'] = path
        return meta
    except Exception:
        return None


def _pdf_page_geometry(pdf_path, page=1):
    """Return first-page width/height in points and a normalized orientation."""
    try:
        result = subprocess.run(
            ['pdfinfo', '-f', str(max(1, int(page))), '-l', str(max(1, int(page))), pdf_path],
            capture_output=True, text=True, timeout=15)
        if result.returncode == 0:
            match = re.search(r'^Page\s+(?:%d\s+)?size:\s*([0-9.]+)\s+x\s+([0-9.]+)\s+pts' % max(1, int(page)), result.stdout, re.M | re.I)
            if not match:
                match = re.search(r'^Page size:\s*([0-9.]+)\s+x\s+([0-9.]+)\s+pts', result.stdout, re.M | re.I)
            if match:
                width = float(match.group(1)); height = float(match.group(2))
                return width, height, ('landscape' if width > height else 'portrait')
    except Exception as exc:
        logger.debug('pdf geometry probe failed: %s', exc)
    return 0.0, 0.0, 'portrait'


@app.route('/api/preview', methods=['POST'])
def api_preview():
    """Upload once, convert once, preview and later print the exact same PDF."""
    _cleanup_preview_cache()
    if 'file' not in request.files:
        return jsonify({'success': False, 'message': '请选择文件'}), 400
    uploaded = request.files['file']
    if not uploaded or not uploaded.filename or not allowed_file(uploaded.filename):
        return jsonify({'success': False, 'message': '文件格式不支持'}), 400
    token = uuid.uuid4().hex
    work = os.path.join(config.PREVIEW_DIR, token)
    os.makedirs(work, exist_ok=False)
    original_name = uploaded.filename
    ext = os.path.splitext(original_name)[1].lower()
    safe = secure_filename(original_name) or ('document' + ext)
    if ext and not safe.lower().endswith(ext):
        safe += ext
    source_path = os.path.join(work, 'source_' + safe)
    preview_path = os.path.join(work, 'preview.pdf')

    # The currently selected printer determines which physical paper choices are
    # valid. A4 is the default when available; otherwise use the queue's first
    # advertised size. This is especially important for image previews because
    # the preview PDF is composed directly onto that paper.
    printer_name = request.form.get('printer', '').strip() or cups_mgr.get_default_printer()
    capabilities = cups_mgr.get_printer_capabilities(printer_name) if printer_name else {}
    supported_papers = capabilities.get('paper_sizes') or ['A4']
    requested_paper = request.form.get('paper_size', 'A4').strip() or 'A4'
    paper_size = requested_paper if requested_paper in supported_papers else ('A4' if 'A4' in supported_papers else supported_papers[0])
    orientation = request.form.get('orientation', 'auto').strip().lower()
    if orientation not in ('auto', 'portrait', 'landscape'):
        orientation = 'auto'

    try:
        uploaded.save(source_path)
        image_details = {}
        if ext == '.pdf':
            shutil.copy2(source_path, preview_path)
        elif doc_converter.is_image(source_path):
            result = doc_converter.image_to_print_pdf(
                source_path, preview_path, paper_size=paper_size, orientation=orientation)
            if not result.success or not result.output_path or not os.path.isfile(result.output_path):
                raise RuntimeError(result.error_message or result.error_code or '图片打印预览生成失败')
            image_details = result.details or {}
        else:
            converted, error = doc_converter.convert_to_pdf(source_path, output_dir=work)
            if error or not converted or not os.path.isfile(converted):
                raise RuntimeError(error or '文档转换失败')
            if os.path.abspath(converted) != os.path.abspath(preview_path):
                shutil.move(converted, preview_path)
        pages = print_engine._pdf_page_count(preview_path)
        page_w, page_h, detected_orientation = _pdf_page_geometry(preview_path, 1)
        if image_details.get('orientation'):
            detected_orientation = image_details['orientation']
        meta = {
            'token': token, 'source_name': original_name, 'source_ext': ext,
            'created_at': time.time(), 'page_count': pages,
            'paper_size': paper_size, 'requested_orientation': orientation,
            'detected_orientation': detected_orientation,
            'page_width_pt': page_w, 'page_height_pt': page_h,
            'image_paper_preview': bool(doc_converter.is_image(source_path)),
        }
        with open(os.path.join(work, 'meta.json'), 'w', encoding='utf-8') as handle:
            json.dump(meta, handle, ensure_ascii=False)
        # Warm the first raster page.  This is what the browser displays; it avoids
        # direct navigation to application/pdf, which some download managers intercept.
        meta['pdf_path'] = preview_path
        meta['workspace'] = work
        _preview_page_image(meta, 1)
        return jsonify({
            'success': True, 'preview_token': token, 'file_name': original_name,
            'page_count': pages, 'paper_size': paper_size,
            'detected_orientation': detected_orientation,
            'image_paper_preview': bool(doc_converter.is_image(source_path)),
            'preview_url': url_for('preview_pdf', token=token),
            'preview_page_url': url_for('preview_page_png', token=token, page=1),
            'preview_page_template': url_for('preview_page_png', token=token, page=999999).replace('999999', '{page}'),
            'message': '预览已生成'
        })
    except Exception as exc:
        logger.exception('Preview generation failed')
        shutil.rmtree(work, ignore_errors=True)
        return jsonify({'success': False, 'message': '生成打印预览失败: ' + str(exc)[:240]}), 500


@app.route('/preview/<token>.pdf')
def preview_pdf(token):
    # Kept for diagnostics/direct opening.  The Web preview UI uses raster page
    # images so browser download managers cannot intercept the PDF as a download.
    meta = _read_preview_meta(token)
    if not meta:
        abort(404)
    response = send_file(meta['pdf_path'], mimetype='application/pdf', conditional=True, as_attachment=False)
    response.headers['Cache-Control'] = 'private, max-age=300'
    response.headers['Content-Disposition'] = 'inline; filename="preview.pdf"'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response


def _preview_page_image(meta, page):
    """Render one PDF page to PNG on demand and cache it inside the preview workspace."""
    total = max(1, int(meta.get('page_count') or 1))
    page = max(1, min(int(page), total))
    page_dir = os.path.join(meta['workspace'], 'pages')
    os.makedirs(page_dir, exist_ok=True)
    image_path = os.path.join(page_dir, f'page-{page:04d}.png')
    if os.path.isfile(image_path) and os.path.getsize(image_path) > 0:
        return image_path
    prefix = os.path.join(page_dir, f'.render-{page:04d}-{uuid.uuid4().hex[:8]}')
    cmd = [
        'pdftocairo', '-png', '-singlefile', '-f', str(page), '-l', str(page),
        '-r', '120', meta['pdf_path'], prefix
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    generated = prefix + '.png'
    if result.returncode != 0 or not os.path.isfile(generated):
        raise RuntimeError((result.stderr or result.stdout or 'PDF 页面渲染失败').strip()[:240])
    os.replace(generated, image_path)
    return image_path


@app.route('/preview/<token>/page/<int:page>.png')
def preview_page_png(token, page):
    meta = _read_preview_meta(token)
    if not meta:
        abort(404)
    try:
        image_path = _preview_page_image(meta, page)
    except Exception as exc:
        logger.warning('Preview page render failed token=%s page=%s: %s', token[:8], page, exc)
        abort(500)
    response = send_file(image_path, mimetype='image/png', conditional=True, as_attachment=False)
    response.headers['Cache-Control'] = 'private, max-age=300'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response


@app.route('/upload', methods=['GET', 'POST'])
def upload_page():
    user_agent = request.headers.get('User-Agent', '').lower()
    is_mobile = 'mobile' in request.args or any(kw in user_agent for kw in ['mobile', 'android', 'iphone', 'ipad', 'phone'])
    standalone = 'standalone' in request.args or is_mobile
    if request.method == 'POST':
        return handle_file_upload(is_mobile=is_mobile)
    printers = cups_mgr.get_printers()
    for printer in printers:
        printer['capabilities'] = cups_mgr.get_printer_capabilities(printer['name'])
    default_p = cups_mgr.get_default_printer()
    cfg = get_app_config()
    local_upload_url = qr_service.get_mobile_upload_url(config.WEB_PORT)
    return render_template('upload.html', printers=printers, default_printer=default_p,
                         is_mobile=is_mobile, standalone=standalone, app_config=cfg,
                         local_upload_url=local_upload_url, current_year=time.strftime('%Y'))


def handle_file_upload(is_mobile=False):
    is_ajax = request.headers.get('X-Requested-With', '').lower() == 'xmlhttprequest'

    def fail(message, status=400):
        if is_ajax:
            return jsonify({'success': False, 'message': message}), status
        flash(message, 'error')
        return redirect(url_for('upload_page', mobile=1 if is_mobile else None))

    preview_token = request.form.get('preview_token', '').strip().lower()
    preview_meta = _read_preview_meta(preview_token) if preview_token else None
    file = None
    if preview_token and not preview_meta:
        return fail('打印预览已失效，请重新选择文件并生成预览')
    if not preview_meta:
        if 'file' not in request.files:
            return fail('请选择文件')
        file = request.files['file']
        if not file or not file.filename:
            return fail('请选择文件')
        if not allowed_file(file.filename):
            return fail('不支持的文件格式')
    printer_name = request.form.get('printer', '') or cups_mgr.get_default_printer()
    if not printer_name:
        printers = cups_mgr.get_printers()
        if not printers:
            return fail('没有可用的打印机')
        printer_name = printers[0]['name']
    printer = cups_mgr.get_printer(printer_name)
    if not printer:
        return fail('所选打印机不存在或已离线')
    try:
        copies = max(1, min(99, int(request.form.get('copies', 1) or 1)))
    except Exception:
        return fail('打印份数无效')
    paper_size = request.form.get('paper_size', 'A4').strip() or 'A4'
    orientation = request.form.get('orientation', 'auto').strip().lower()
    duplex = request.form.get('duplex', 'none').strip().lower()
    color_mode = request.form.get('color_mode', 'color').strip().lower()
    page_range = request.form.get('page_range', '').strip()
    scale_mode = request.form.get('scale_mode', 'actual').strip().lower()
    margin = request.form.get('margin', 'normal').strip().lower()
    if page_range and not re.match(r'^\d+(?:-\d+)?(?:\s*,\s*\d+(?:-\d+)?)*$', page_range):
        return fail('页码格式无效，请使用 1-5,8,10-12 这样的格式')

    capabilities = cups_mgr.get_printer_capabilities(printer_name)
    if capabilities.get('known'):
        if (color_mode == 'color' and capabilities.get('color_known')
                and not capabilities.get('color')):
            color_mode = 'mono'
        if duplex != 'none' and not capabilities.get('duplex'):
            return fail('该打印机不支持双面打印')
        supported_papers = capabilities.get('paper_sizes') or []
        if paper_size and supported_papers and paper_size not in supported_papers:
            return fail(f'该打印机不支持纸张 {paper_size}')

    if preview_meta:
        original_filename = preview_meta.get('source_name') or 'document.pdf'
        safe_name = secure_filename(os.path.splitext(original_filename)[0]) or 'document'
        unique_name = f"{uuid.uuid4().hex[:12]}_{safe_name}_preview.pdf"
        save_dir = config.UPLOAD_DIR
        os.makedirs(save_dir, exist_ok=True)
        save_path = os.path.join(save_dir, unique_name)
        try:
            # This exact PDF is what the user saw in the browser. Never reconvert it.
            shutil.copy2(preview_meta['pdf_path'], save_path)
        except Exception as exc:
            logger.exception('Preview PDF copy failed')
            return fail(f'预览文件准备失败: {exc}', 500)
    else:
        original_filename = file.filename
        _, orig_ext = os.path.splitext(original_filename)
        orig_ext = orig_ext.lower()
        safe_name = secure_filename(original_filename).replace(' ', '_').replace('-', '_')
        if not safe_name or safe_name.startswith('.'):
            safe_name = 'file'
        if orig_ext and not safe_name.lower().endswith(orig_ext):
            safe_name = safe_name.rstrip('._') + orig_ext if safe_name != 'file' else 'file' + orig_ext
        unique_name = f"{uuid.uuid4().hex[:12]}_{safe_name}"
        save_dir = config.UPLOAD_DIR
        os.makedirs(save_dir, exist_ok=True)
        save_path = os.path.join(save_dir, unique_name)
        try:
            file.save(save_path)
        except Exception as exc:
            logger.exception('Upload save failed')
            return fail(f'文件保存失败: {exc}', 500)

    submitted_by = 'mobile' if is_mobile else 'web'
    job_id = print_engine.submit_job(
        printer_name=printer_name, file_name=original_filename, file_path=save_path,
        copies=copies, paper_size=paper_size, orientation=orientation, duplex=duplex,
        color_mode=color_mode, page_range=page_range, scale_mode=scale_mode, margin=margin,
        submitted_by=submitted_by)
    if preview_meta:
        # The managed print job now owns a copy of the exact preview PDF.
        # Make preview tokens one-shot and avoid accumulating large Office sources.
        shutil.rmtree(preview_meta.get('workspace', ''), ignore_errors=True)
    if is_ajax:
        return jsonify({
            'success': True, 'job_id': job_id, 'file_name': original_filename,
            'printer': printer_name, 'message': '打印任务已提交', 'preview_reused': bool(preview_meta), 'queue_url': url_for('queue_page')
        })
    flash(f'打印任务已提交 (ID: {job_id})，文件: {original_filename}', 'success')
    return redirect(url_for('upload_page', mobile=1 if is_mobile else None, submitted=job_id))


@app.route('/clients')
@login_required
def clients_page():
    # Legacy entry retained for bookmarks; Windows download now lives on About.
    return redirect(url_for('about_page'))


@app.route('/dl/<filename>')
def download_client(filename):
    safe_name = secure_filename(filename)
    filepath = os.path.join(config.DOWNLOAD_DIR, safe_name)
    if os.path.exists(filepath):
        return send_file(filepath, as_attachment=True)
    return 'File not found', 404


@app.route('/qr')
@login_required
def qr_page():
    # QR printing duplicated the local upload feature. Keep old bookmarks valid.
    return redirect(url_for('upload_page'))


@app.route('/api/qr.png')
def qr_png():
    port = config.WEB_PORT
    url = request.args.get('url', qr_service.get_mobile_upload_url(port))
    size = int(request.args.get('size', 8))
    img_data = qr_service.generate_qr_image(url, size=size)
    return Response(img_data, mimetype='image/png')


@app.route('/cloud-print')
@login_required
def cloud_print_page():
    status = cloud_client.status()
    printers = cloud_client.published_printers()
    return render_template('cloud_print.html', cloud_status=status, printers=printers,
                           active_page='cloud_print')


@app.route('/api/cloud/printers')
@login_required
def api_cloud_printers():
    return jsonify({'printers': cloud_client.published_printers(), 'status': cloud_client.status()})


@app.route('/fonts')
@login_required
def fonts_page():
    return render_template('fonts.html', fonts=font_manager.list_fonts(), converter=doc_converter.status(), common_fonts=doc_converter.fonts(), active_page='fonts')


@app.route('/fonts/upload', methods=['POST'])
@login_required
def fonts_upload():
    files = request.files.getlist('font_files') or request.files.getlist('font_file')
    imported = []
    errors = []
    for storage in files:
        if not storage or not storage.filename:
            continue
        try:
            imported.append(font_manager.import_font(storage, refresh=False))
        except Exception as exc:
            errors.append(f'{storage.filename}: {exc}')
    if imported:
        ok, message = font_manager.refresh_cache()
        if not ok:
            errors.append('字体缓存刷新失败：' + (message or 'fc-cache failed'))
    if imported:
        flash(f'已导入 {len(imported)} 个字体' + (f'，{len(errors)} 个失败' if errors else ''),
              'success' if not errors else 'warning')
    elif errors:
        flash('字体导入失败：' + '；'.join(errors[:3]), 'error')
    return redirect(url_for('fonts_page'))


@app.route('/api/system/fonts/upload', methods=['POST'])
@login_required
def api_font_upload():
    try:
        item = font_manager.import_font(request.files.get('font_file'), refresh=False)
        return jsonify({'success': True, 'font': item})
    except Exception as exc:
        return jsonify({'success': False, 'message': str(exc)}), 400


@app.route('/fonts/<path:filename>/delete', methods=['POST'])
@login_required
def fonts_delete(filename):
    if font_manager.delete_font(filename):
        flash('字体已删除并刷新字体缓存', 'success')
    else:
        flash('字体删除失败或文件不存在', 'error')
    return redirect(url_for('fonts_page'))


@app.route('/api/system/fonts/refresh', methods=['POST'])
@login_required
def api_fonts_refresh():
    ok, message = font_manager.refresh_cache()
    return jsonify({'success': ok, 'message': message, 'fonts': font_manager.list_fonts()})


@app.route('/settings', methods=['GET', 'POST'])
@login_required
def settings_page():
    cfg = get_app_config()
    if request.method == 'POST':
        cfg['airprint_enabled'] = request.form.get('airprint_enabled') == 'on'
        cfg['default_paper_size'] = request.form.get('default_paper_size', 'A4')
        cfg['default_orientation'] = request.form.get('default_orientation', 'portrait')
        cfg['default_color_mode'] = request.form.get('default_color_mode', 'color')
        cfg['default_duplex'] = request.form.get('default_duplex', 'none')
        cfg['default_copies'] = int(request.form.get('default_copies', 1))
        cfg['qr_code_enabled'] = request.form.get('qr_code_enabled') == 'on'
        cfg['auth_enabled'] = request.form.get('auth_enabled') == 'on'
        new_username = request.form.get('new_username', '').strip()
        if new_username:
            cfg['username'] = new_username
        new_pwd = request.form.get('new_password', '')
        confirm_pwd = request.form.get('confirm_password', '')
        if new_pwd:
            if new_pwd != confirm_pwd:
                flash('两次输入的密码不一致', 'error')
                return redirect(url_for('settings_page'))
            if len(new_pwd) < 6:
                flash('密码长度至少6位', 'error')
                return redirect(url_for('settings_page'))
            cfg['password_hash'] = config.hash_password(new_pwd)
        cfg['auto_delete_jobs_hours'] = int(request.form.get('auto_delete_hours', 24))
        cfg['supplies_monitor_enabled'] = request.form.get('supplies_monitor_enabled') == 'on'
        cfg['supplies_alert_threshold'] = int(request.form.get('supplies_alert_threshold', 10))
        cfg['supplies_check_interval'] = int(request.form.get('supplies_check_interval', 600))
        cfg['supplies_alert_cooldown'] = int(request.form.get('supplies_alert_cooldown', 3600))
        cfg['supplies_page_yield'] = max(100, min(100000, int(request.form.get('supplies_page_yield', 1200))))
        cfg['snmp_community'] = request.form.get('snmp_community', 'public').strip() or 'public'
        cfg['bark_enabled'] = request.form.get('bark_enabled') == 'on'
        cfg['bark_server'] = request.form.get('bark_server', 'https://api.day.app').strip() or 'https://api.day.app'
        cfg['bark_key'] = request.form.get('bark_key', '').strip()
        cfg['bark_sound'] = request.form.get('bark_sound', 'alarm').strip() or 'alarm'
        cfg['pushdeer_enabled'] = request.form.get('pushdeer_enabled') == 'on'
        cfg['pushdeer_server'] = request.form.get('pushdeer_server', 'https://api2.pushdeer.com').strip() or 'https://api2.pushdeer.com'
        cfg['pushdeer_key'] = request.form.get('pushdeer_key', '').strip()
        cfg['serverchan_enabled'] = request.form.get('serverchan_enabled') == 'on'
        cfg['serverchan_key'] = request.form.get('serverchan_key', '').strip()
        config.save_config(cfg)
        airprint_mgr.set_enabled(cfg['airprint_enabled'])
        mon = supplies.supplies_monitor
        if cfg['supplies_monitor_enabled'] and mon:
            mon.check_interval = cfg['supplies_check_interval']
            mon.start()
        elif mon:
            mon.stop()
        if cfg['airprint_enabled']:
            printers = cups_mgr.get_printers()
            def _sync_settings():
                time.sleep(1)
                airprint_mgr.sync_printers(printers)
            threading.Thread(target=_sync_settings, daemon=True).start()
        flash('设置已保存', 'success')
        return redirect(url_for('settings_page'))
    return render_template('settings.html', config=cfg, cloud_status=cloud_client.status(), active_page='settings')


@app.route('/api/cloud/status')
@login_required
def api_cloud_status():
    return jsonify(cloud_client.status())


@app.route('/api/cloud/bind-code', methods=['POST'])
@login_required
def api_cloud_bind_code():
    try:
        return jsonify({'success': True, 'data': cloud_client.create_bind_code()})
    except CloudApiError as exc:
        return jsonify({'success': False, 'error_code': exc.code, 'message': str(exc)}), (exc.status or 500)
    except Exception as exc:
        logger.exception('Cloud bind code request failed')
        return jsonify({'success': False, 'error_code': 'CLOUD_ERROR', 'message': str(exc)}), 500


def _package_version(package_name):
    try:
        result = subprocess.run(
            ['dpkg-query', '-W', '-f=${Version}', package_name],
            capture_output=True, text=True, timeout=5, env={**os.environ, 'LC_ALL': 'C'}
        )
        return result.stdout.strip() if result.returncode == 0 else ''
    except Exception:
        return ''


def _tail_log_file(path, max_lines=900, max_bytes=768 * 1024):
    try:
        if not os.path.isfile(path):
            return []
        size = os.path.getsize(path)
        with open(path, 'rb') as handle:
            if size > max_bytes:
                handle.seek(-max_bytes, os.SEEK_END)
                handle.readline()
            raw = handle.read()
        return raw.decode('utf-8', errors='replace').splitlines()[-max_lines:]
    except Exception as exc:
        return [f'[ERROR] 无法读取日志 {path}: {exc}']


@app.route('/about')
@login_required
def about_page():
    cloud_status = cloud_client.status()
    # Windows client entry is the public EasyPrinter website.  The website owns
    # the current download/version routing, so fnOS never hard-codes an installer API.
    windows_installer_url = 'https://www.ccwl.net.cn/'
    cups_info = {
        'ready': cups_mgr.is_cups_ready(),
        'version': _package_version('cups') or '已安装',
        'printers': len(cups_mgr.get_printers()),
    }
    return render_template('about.html', cloud_status=cloud_status, cups_info=cups_info,
                           windows_installer_url=windows_installer_url, active_page='about')


@app.route('/logs')
@login_required
def logs_page():
    source = request.args.get('source', 'app').strip().lower()
    source_paths = {
        'app': (os.path.join(config.LOG_DIR, 'easyprinter.log'), 'EasyPrinter 运行日志'),
        'cups': ('/var/log/cups/error_log', 'CUPS 错误日志'),
        'cups_access': ('/var/log/cups/access_log', 'CUPS 访问日志'),
    }
    if source not in source_paths:
        source = 'app'
    path, source_label = source_paths[source]
    lines = _tail_log_file(path)
    keyword = request.args.get('q', '').strip()[:100]
    level = request.args.get('level', '').strip().upper()[:16]
    if keyword:
        low = keyword.lower()
        lines = [line for line in lines if low in line.lower()]
    if level and source == 'app':
        lines = [line for line in lines if f'[{level}]' in line.upper()]
    return render_template('logs.html', lines=lines[-700:], active_page='logs',
                           log_source=source, source_label=source_label, keyword=keyword, level=level)


@app.route('/logs/download')
@login_required
def download_logs():
    source = request.args.get('source', 'app').strip().lower()
    paths = {
        'app': os.path.join(config.LOG_DIR, 'easyprinter.log'),
        'cups': '/var/log/cups/error_log',
        'cups_access': '/var/log/cups/access_log',
    }
    path = paths.get(source, paths['app'])
    if not os.path.isfile(path):
        abort(404)
    return send_file(path, as_attachment=True, download_name=f'easyprinter-{source}.log', mimetype='text/plain')


@app.route('/api/health')
def api_health():
    printers = cups_mgr.get_printers()
    return jsonify({
        'status': 'ok',
        'version': str(os.environ.get('EASYPRINTER_VERSION') or '1.6.9').strip(),
        'printers_count': len(printers),
        'cups_ok': cups_mgr.is_cups_ready(),
        'libreoffice_available': doc_converter.is_available(),
        'converter': doc_converter.status(),
        'airprint_enabled': airprint_mgr.is_enabled(),
        'avahi_running': airprint_mgr.check_avahi(),
        'ip': qr_service.get_local_ip(),
    })


@app.route('/api/system/fonts')
@login_required
def api_system_fonts():
    return jsonify(doc_converter.fonts())


@app.route('/api/system/converter/status')
@login_required
def api_converter_status():
    return jsonify(doc_converter.status())


@app.route('/api/devices')
@login_required
def api_devices():
    try:
        devices = cups_mgr.discover_devices()
        for d in devices:
            plan = cups_mgr.get_driver_plan(d.get('make_model', ''), d.get('uri', ''))
            first = (plan.get('candidates') or [{}])[0]
            d['recommended_driver'] = first.get('driver', 'everywhere')
            d['recommended_reason'] = first.get('reason', 'safe default')
            d['recommended_confidence'] = first.get('confidence', 0.2)
            d['brand'] = plan.get('brand', '')
            d['driver_strategy'] = 'driverless-first'
            d['driver_candidates'] = plan.get('candidates', [])
            d['auto_add_safe'] = bool(plan.get('safe_auto_add'))
            d['driver_warning'] = plan.get('warning', '')
            d['recommended_package'] = plan.get('recommended_package', package_for_brand(plan.get('brand')))
        return jsonify(devices)
    except Exception as e:
        logger.exception(f"api_devices error: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/debug/usb')
@login_required
def api_debug_usb():
    try:
        info = cups_mgr.get_debug_info()
        info['server_ip'] = qr_service.get_local_ip()
        return jsonify(info)
    except Exception as e:
        logger.exception(f"api_debug_usb error: {e}")
        import traceback
        return jsonify({'error': str(e), 'traceback': traceback.format_exc()}), 500


@app.route('/api/drivers/recommend')
def api_recommend_driver():
    make_model = request.args.get('model', '')
    driver, brand = cups_mgr.recommend_driver(make_model)
    return jsonify({'driver': driver, 'brand': brand})


@app.route('/api/drivers/ai-diagnose', methods=['POST'])
@login_required
def api_ai_diagnose_driver():
    data = request.get_json(silent=True) or {}
    printer = data.get('printer') or {}
    if not printer and data.get('model'):
        printer = {'make_model': data.get('model'), 'device_uri': data.get('device_uri', '')}
    if not printer:
        return jsonify({'success': False, 'message': 'Printer information is required'}), 400
    return jsonify({'success': True, 'result': diagnose_driver(printer, cups_mgr)})


@app.route('/api/drivers/plan')
@login_required
def api_driver_plan():
    model = request.args.get('model', '').strip()
    uri = request.args.get('uri', '').strip()
    if not model and not uri:
        return jsonify({'success': False, 'message': 'model or uri is required'}), 400
    return jsonify({'success': True, 'plan': cups_mgr.get_driver_plan(model, uri)})


@app.route('/api/drivers/install', methods=['POST'])
@login_required
def api_install_driver():
    data = request.get_json(silent=True) or {}
    brand = data.get('brand', '').strip()
    if not brand:
        return jsonify({'success': False, 'message': 'Brand required'}), 400
    package_id = package_for_brand(brand)
    ok, msg = driver_pkg_mgr.install_package(package_id)
    return jsonify({'success': ok, 'message': msg})


@app.route('/api/driver-packages')
@login_required
def api_driver_packages():
    packages = driver_pkg_mgr.get_package_status()
    return jsonify(packages)


@app.route('/api/driver-packages/install-log')
@login_required
def api_driver_install_log():
    return jsonify(driver_pkg_mgr.get_install_log())


@app.route('/api/driver-packages/install', methods=['POST'])
@login_required
def api_install_driver_package():
    data = request.get_json(silent=True) or {}
    package_id = data.get('package_id', '').strip()
    if not package_id:
        return jsonify({'success': False, 'message': 'Package ID required'}), 400
    ok, msg = driver_pkg_mgr.install_package(package_id)
    return jsonify({'success': ok, 'message': msg})


@app.route('/api/driver-packages/install-recommended', methods=['POST'])
@login_required
def api_install_recommended_packages():
    ok, msg = driver_pkg_mgr.install_recommended()
    return jsonify({'success': ok, 'message': msg})


@app.route('/api/driver-packages/reset', methods=['POST'])
@login_required
def api_reset_driver_install():
    ok, msg = driver_pkg_mgr.force_reset()
    return jsonify({'success': ok, 'message': msg})


@app.route('/api/printers')
@login_required
def api_printers():
    printers = cups_mgr.get_printers()
    return jsonify(printers)


@app.route('/api/printers/quick-add', methods=['POST'])
@login_required
def api_quick_add_printer():
    data = request.get_json(silent=True) or {}
    device_uri = data.get('device_uri', '').strip()
    display_name = data.get('display_name', '').strip() or '打印机'
    driver = data.get('driver', '').strip()

    if not cups_mgr.validate_device_uri(device_uri):
        return jsonify({'success': False, 'message': '设备 URI 无效或协议不受支持'}), 400

    existing = cups_mgr.get_printers()
    existing_names = {p.get('name') for p in existing}
    safe_name = cups_mgr.make_queue_name(display_name, existing_names)
    plan = cups_mgr.get_driver_plan(display_name, device_uri)
    candidates = plan.get('candidates') or []

    if not driver:
        if not plan.get('safe_auto_add'):
            return jsonify({
                'success': False, 'needs_driver': True,
                'message': plan.get('warning') or '未找到可靠型号驱动，请先安装或导入驱动',
                'brand': plan.get('brand', ''),
                'package_id': plan.get('recommended_package', package_for_brand(plan.get('brand'))),
                'driver_candidates': candidates,
            }), 409
        driver = (candidates[0].get('driver') if candidates else '') or ''

    success, msg = cups_mgr.add_printer(
        safe_name, device_uri, driver_name=driver or None, description=display_name)

    if not success:
        return jsonify({
            'success': False, 'needs_driver': True, 'message': f'添加失败: {msg}',
            'brand': plan.get('brand', ''),
            'package_id': plan.get('recommended_package', package_for_brand(plan.get('brand'))),
            'driver_candidates': candidates,
        }), 409

    cfg = get_app_config()
    if cfg.get('airprint_enabled', True):
        def _publish_async():
            time.sleep(1)
            try:
                airprint_mgr.publish_printer(safe_name, display_name, '')
            except Exception as exc:
                logger.error('async airprint publish error: %s', exc)
        threading.Thread(target=_publish_async, daemon=True).start()

    return jsonify({
        'success': True, 'message': '打印机添加成功',
        'printer_name': safe_name, 'display_name': display_name,
        'driver_used': driver or '自动匹配', 'verified': True,
    })


@app.route('/api/jobs')
@login_required
def api_jobs():
    status = request.args.get('status')
    jobs = models.get_jobs(status=status, limit=200)
    return jsonify(jobs)


@app.route('/api/print', methods=['POST'])
def api_print():
    if 'file' not in request.files:
        return jsonify({'error': 'No file provided'}), 400
    file = request.files['file']
    if not file or not file.filename:
        return jsonify({'error': 'No file selected'}), 400
    if not allowed_file(file.filename):
        return jsonify({'error': 'Unsupported file format'}), 400
    printer_name = request.form.get('printer', '') or cups_mgr.get_default_printer()
    if not printer_name:
        return jsonify({'error': 'No printer available'}), 400
    copies = max(1, int(request.form.get('copies', 1) or 1))
    original_filename_api = file.filename
    _, orig_ext_api = os.path.splitext(original_filename_api)
    orig_ext_api = orig_ext_api.lower()
    safe_name = secure_filename(original_filename_api).replace(' ', '_').replace('-', '_')
    if not safe_name or safe_name.startswith('.'):
        safe_name = 'file'
    if orig_ext_api and not safe_name.lower().endswith(orig_ext_api):
        safe_name = safe_name.rstrip('._') + orig_ext_api if safe_name != 'file' else 'file' + orig_ext_api
    unique_name = f"{uuid.uuid4().hex[:12]}_{safe_name}"
    save_path = os.path.join(config.UPLOAD_DIR, unique_name)
    os.makedirs(config.UPLOAD_DIR, exist_ok=True)
    file.save(save_path)
    job_id = print_engine.submit_job(
        printer_name=printer_name,
        file_name=original_filename_api,
        file_path=save_path,
        copies=copies,
        paper_size=request.form.get('paper_size', 'A4'),
        orientation=request.form.get('orientation', 'portrait'),
        duplex=request.form.get('duplex', 'none'),
        color_mode=request.form.get('color_mode', 'color'),
        page_range=request.form.get('page_range', ''),
        submitted_by='api',
    )
    return jsonify({'success': True, 'job_id': job_id, 'message': 'Print job submitted'})


@app.route('/api/printers/<name>/supplies')
@login_required
def api_printer_supplies(name):
    force = request.args.get('force', '0') == '1'
    data = supplies.get_supplies(name, cups_mgr, force=force)
    if not data:
        return jsonify({'error': 'Printer not found'}), 404
    printer = cups_mgr.get_printer(name) or {}
    catalog_query = printer.get('device_uri') or printer.get('display_name') or name
    catalog = consumable_catalog.lookup_printer(catalog_query, force=force)
    data['compatible_consumables'] = catalog
    data['recommend_goods'] = consumable_catalog.recommend_goods(
        catalog.get('model') or printer.get('display_name') or name, catalog.get('items') or [], force=force)
    return jsonify(data)


@app.route('/api/printers/supplies')
@login_required
def api_all_supplies():
    printers = cups_mgr.get_printers()
    names = [p['name'] for p in printers]
    force = request.args.get('force', '0') == '1'
    data = supplies.get_all_supplies(names, cups_mgr, force=force)
    return jsonify(data)


@app.route('/api/notifications/test', methods=['POST'])
@login_required
def api_test_notification():
    data = request.get_json(silent=True) or {}
    channel = data.get('channel', '').strip()
    if not channel:
        return jsonify({'success': False, 'message': 'Channel required'}), 400
    result = notification_mgr.test_channel(channel)
    return jsonify(result)


@app.route('/api/drivers/upload', methods=['POST'])
@login_required
def api_upload_driver():
    if 'driver_file' not in request.files:
        return jsonify({'success': False, 'message': '请选择要上传的驱动文件'})
    f = request.files['driver_file']
    if not f or f.filename == '':
        return jsonify({'success': False, 'message': '未选择文件'})
    filename = secure_filename(f.filename or '')
    allowed_suffixes = ('.ppd', '.ppd.gz', '.deb', '.rpm', '.tar', '.tar.gz', '.tgz',
                        '.tar.bz2', '.tbz2', '.tar.xz', '.txz', '.zip', '.sh')
    if not filename.lower().endswith(allowed_suffixes):
        return jsonify({'success': False, 'message': '不支持的驱动文件格式'}), 400
    if request.content_length and request.content_length > 50 * 1024 * 1024:
        return jsonify({'success': False, 'message': '驱动文件不能超过 50MB'}), 413
    import tempfile
    tmp_dir = tempfile.mkdtemp(prefix='drv_up_')
    try:
        orig_name = filename
        save_path = os.path.join(tmp_dir, orig_name)
        f.save(save_path)
        result = driver_installer.install_driver_file(save_path, original_filename=f.filename)
        if result.get('success'):
            cups_mgr._refresh_ppd_cache()
        return jsonify(result)
    except Exception as e:
        logger.exception("Driver upload error")
        return jsonify({'success': False, 'message': f'上传失败: {e}', 'log': [str(e)]})
    finally:
        import shutil as _shutil
        _shutil.rmtree(tmp_dir, ignore_errors=True)


@app.route('/api/drivers/installed')
@login_required
def api_list_drivers():
    drivers = driver_installer.list_installed_drivers()
    return jsonify({'success': True, 'drivers': drivers, 'count': len(drivers)})


@app.route('/api/jobs/<int:job_id>/cancel', methods=['POST'])
@login_required
def api_cancel_job(job_id):
    if print_engine.cancel_job(job_id):
        return jsonify({'success': True})
    return jsonify({'error': 'Failed to cancel job'}), 400


@app.errorhandler(404)
def page_not_found(e):
    return render_template('base.html'), 404


@app.errorhandler(413)
def too_large(e):
    if request.headers.get('X-Requested-With', '').lower() == 'xmlhttprequest':
        return jsonify({'success': False, 'message': '文件太大，最大支持 100MB'}), 413
    flash('文件太大，最大支持100MB', 'error')
    return redirect(url_for('upload_page'))


def _start_background_services(initial_printers, cfg):
    global supplies_monitor
    try:
        print_engine.start()
        logger.info('Print engine started')
    except Exception:
        logger.exception('Print engine start failed')
    try:
        cloud_client.start()
        logger.info('Cloud client start requested')
    except Exception:
        logger.exception('Cloud client start failed')
    try:
        supplies_monitor = supplies._create_monitor(cups_mgr)
        if cfg.get('supplies_monitor_enabled', True):
            supplies_monitor.check_interval = int(cfg.get('supplies_check_interval', 600))
            supplies_monitor.start()
            logger.info('Supplies monitor started')
    except Exception:
        logger.exception('Supplies monitor start failed')
    if cfg.get('airprint_enabled', True) and initial_printers:
        try:
            time.sleep(2)
            airprint_mgr.sync_printers(initial_printers)
            logger.info('AirPrint sync completed for %s printer(s)', len(initial_printers))
        except Exception:
            logger.exception('AirPrint initial sync failed')


def initialize():
    logger.info('Initializing EasyPrinter fnOS...')
    if not cups_mgr._ensure_cups_running():
        raise RuntimeError('CUPS readiness check failed; entrypoint must start CUPS first')
    logger.info('CUPS startup check complete')
    models.init_db()
    logger.info('Database initialized')
    restored = driver_installer.restore_persistent_drivers()
    if restored.get('ppd', 0) > 0:
        logger.info("Restored %s custom PPD(s) from persistent storage", restored['ppd'])
    cfg = get_app_config()
    logger.info('Admin username: %s', cfg.get('username', 'admin'))
    initial_printers = cups_mgr.get_printers()
    logger.info('Initial CUPS queue snapshot: %s printer(s)', len(initial_printers))
    airprint_mgr.set_enabled(bool(cfg.get('airprint_enabled', True)))
    # Waitress starts immediately after initialize(). Background services are
    # delayed so the initial CUPS snapshot is complete before cloud/monitor
    # threads begin polling the same subsystem. All CUPS calls are CLI-isolated.
    starter = threading.Timer(1.5, _start_background_services, args=(initial_printers, cfg))
    starter.daemon = True
    starter.start()
    logger.info('EasyPrinter ready on http://0.0.0.0:%s', config.WEB_PORT)


if __name__ == '__main__':
    initialize()
    from waitress import serve
    serve(app, host=config.HOST, port=config.WEB_PORT, threads=8)
