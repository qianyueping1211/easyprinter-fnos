import re

_CONTROL_RE = re.compile(r'[\x00-\x1f\x7f]')

_MESSAGES = {
    'PRINTER_OFFLINE': '打印机当前离线，请检查电源和连接后重试。',
    'PRINTER_PAPER_OUT': '打印机缺纸，请添加纸张后重试。',
    'PRINTER_JAMMED': '打印机卡纸，请取出卡纸后重试。',
    'PRINTER_DOOR_OPEN': '打印机机盖或舱门未关闭，请关闭后重试。',
    'PRINTER_TONER_LOW': '打印机墨粉不足或耗材状态异常，请检查耗材。',
    'PRINTER_TONER_EMPTY': '打印机墨粉已用尽，请更换耗材后重试。',
    'PRINTER_PAUSED': '打印机当前已暂停，请恢复打印机后重试。',
    'PRINTER_ERROR': '打印机报告异常，请查看打印机面板并排除故障后重试。',
    'PRINT_TIMEOUT': '打印任务等待超时，请先检查打印机状态，再决定是否重新打印。',
    'DOWNLOAD_FAILED': '打印文件下载或读取失败，请重新提交文件后重试。',
    'FILE_EXPIRED': '打印文件已过期，请重新选择文件后打印。',
    'CONVERT_FAILED': '文件转换失败，请检查文件是否完整或更换格式后重试。',
    'PRINT_FAILED': '打印任务执行失败，请检查打印机状态和文件后重试。',
}


def canonical_code(raw='', explicit=''):
    code = str(explicit or '').strip().upper()
    if code in _MESSAGES:
        return code

    text = _CONTROL_RE.sub('', str(raw or '')).lower()
    if any(token in text for token in (
            'media-empty', 'out-of-paper', 'paper-out', 'paper out',
            'media-needed', 'input-tray-missing', '缺纸', '无纸')):
        return 'PRINTER_PAPER_OUT'
    if any(token in text for token in (
            'media-jam', 'paper-jam', 'paper jam', 'jammed', '卡纸')):
        return 'PRINTER_JAMMED'
    if any(token in text for token in (
            'door-open', 'cover-open', 'door open', 'cover open', '机盖', '门已打开')):
        return 'PRINTER_DOOR_OPEN'
    if any(token in text for token in (
            'marker-supply-empty', 'toner-empty', 'no-toner', 'no toner',
            '墨粉已用尽', '碳粉已用尽')):
        return 'PRINTER_TONER_EMPTY'
    if any(token in text for token in (
            'marker-supply-low', 'toner-low', 'toner low',
            '墨粉不足', '碳粉不足', '墨粉异常')):
        return 'PRINTER_TONER_LOW'
    if any(token in text for token in (
            'printer-paused', ' paused', '已暂停', '打印机暂停')):
        return 'PRINTER_PAUSED'
    if any(token in text for token in (
            'printer-offline', 'offline', 'not-connected', 'not connected',
            'connecting-to-device', 'printer not found', '打印机离线')):
        return 'PRINTER_OFFLINE'

    # File-transfer and conversion context must win before timeout wording.
    # Example: "Conversion failed: process timed out" is a conversion failure,
    # not evidence that the printer/CUPS path timed out.
    if any(token in text for token in (
            'download', 'file not found', '文件不存在', '下载失败')):
        return 'DOWNLOAD_FAILED'
    if any(token in text for token in ('convert', 'conversion', '转换失败')):
        return 'CONVERT_FAILED'

    # Do not classify an arbitrary "timeout" as a printer timeout. Require
    # explicit printing/CUPS context so converter/network timeouts stay accurate.
    if any(token in text for token in (
            'print timeout', 'printing timeout', 'printer timeout',
            'print timed out', 'printing timed out', 'printer timed out',
            'cups timeout', 'cups timed out', 'print-worker timeout',
            '打印超时', '打印任务超时')):
        return 'PRINT_TIMEOUT'
    if any(token in text for token in ('printer error', '打印机错误', '打印机异常')):
        return 'PRINTER_ERROR'
    return 'PRINT_FAILED'


def user_message(raw='', explicit=''):
    return _MESSAGES.get(canonical_code(raw, explicit), _MESSAGES['PRINT_FAILED'])


def decorate_job(source):
    job = dict(source or {})
    if str(job.get('status') or '').lower() == 'failed':
        raw = job.get('error_message') or ''
        explicit = job.get('error_code') or ''
        display_code = canonical_code(raw, explicit)
        # TONER_LOW remains useful for printer/supply health, but a warning-only
        # condition must never become the reason a terminal print job is shown
        # as FAILED. Keep the local queue/dashboard contract aligned with cloud.
        if display_code == 'PRINTER_TONER_LOW':
            display_code = 'PRINT_FAILED'
        job['error_display_code'] = display_code
        job['error_display'] = _MESSAGES.get(display_code, _MESSAGES['PRINT_FAILED'])
    else:
        job['error_display_code'] = ''
        job['error_display'] = ''
    return job


def decorate_jobs(jobs):
    return [decorate_job(job) for job in (jobs or [])]
