"""Low-overhead customer UX fixes for EasyPrinter fnOS.

No print-engine/CUPS job changes, no background workers, and no extra hardware
probes. Existing admin polling is reduced, while printer discovery is normalized
only after the existing scan has completed.
"""
import hashlib
import logging
import re
import types
from urllib.parse import unquote

logger = logging.getLogger("easyprinter.fnos.customer-ux")
_APPLIED = False
_HTML_PATHS = {
    "/", "/printers", "/drivers", "/fonts", "/settings", "/virtual-clients",
    "/queue", "/supplies", "/cloud-print", "/about",
}
_GENERIC_MODELS = frozenset(("", "usb打印机", "usb printer", "printer", "usbprinter"))
_SERIAL_PLACEHOLDERS = frozenset((
    "unknown", "none", "null", "na", "notavailable", "notapplicable",
    "default", "serial", "serialnumber", "unspecified", "ffffffff",
))


def _s(v):
    return str(v or "").strip()


def _serial(uri):
    m = re.search(r"[?&]serial=([^&#]+)", _s(uri), re.I)
    return unquote(m.group(1)).strip() if m else ""


def _canonical_vendor(value):
    normalized = re.sub(r"[^a-z0-9]+", "", _s(value).lower())
    if normalized == "hp" or normalized.startswith("hewlettpackard"):
        return "hp"
    return normalized[:48]


def _vendor(uri, model=""):
    uri = _s(uri)
    if uri.lower().startswith("hp:/usb/"):
        return "hp"
    m = re.match(r"usb://([^/]+)/", uri, re.I)
    if m:
        return _canonical_vendor(unquote(m.group(1)))
    model_text = _s(model)
    compact = re.sub(r"[^a-z0-9]+", "", model_text.lower())
    if compact.startswith("hewlettpackard") or re.match(r"^hp(?:\W|$)", model_text, re.I):
        return "hp"
    words = re.sub(r"[^a-z0-9]+", " ", model_text.lower()).split()
    return _canonical_vendor(words[0]) if words else ""


def _is_trustworthy_usb_serial(value):
    """Accept only serials strong enough to identify one physical USB device.

    USB firmware frequently exposes placeholders such as 00000000, UNKNOWN or
    repeated characters. False negatives are intentional: duplicate cards are
    safer than collapsing two real printers into one.
    """
    serial = re.sub(r"[^a-z0-9]+", "", _s(value).lower())
    if len(serial) < 6 or serial in _SERIAL_PLACEHOLDERS:
        return False
    if len(set(serial)) <= 2:
        return False
    ascending = "0123456789abcdefghijklmnopqrstuvwxyz"
    descending = ascending[::-1]
    if serial in ascending or serial in descending:
        return False
    if re.fullmatch(r"0+", serial) or re.fullmatch(r"f+", serial):
        return False
    return True


def _model_identity(device):
    if not isinstance(device, dict):
        return ""
    text = _s(device.get("make_model") or device.get("display_name"))
    if text.lower() in _GENERIC_MODELS:
        return ""
    normalized = re.sub(r"[^a-z0-9]+", "", text.lower())
    for prefix in ("hewlettpackard", "hp"):
        if normalized.startswith(prefix) and len(normalized) > len(prefix):
            normalized = normalized[len(prefix):]
            break
    normalized = re.sub(r"^(usb)?printer", "", normalized)
    return normalized[:120]


def _models_compatible(left, right):
    a, b = _model_identity(left), _model_identity(right)
    if not a or not b:
        return True
    if a == b:
        return True
    # Backends sometimes append a transport suffix. Permit containment only for
    # reasonably specific identities; clearly different model numbers never merge.
    return min(len(a), len(b)) >= 8 and (a in b or b in a)


def physical_device_key(device):
    """Return a conservative USB merge bucket based on canonical vendor + serial."""
    if not isinstance(device, dict):
        return ""
    uri = _s(device.get("uri"))
    if _s(device.get("type")).lower() != "usb" and "usb" not in uri.lower():
        return ""
    raw_serial = _serial(uri)
    if not _is_trustworthy_usb_serial(raw_serial):
        return ""
    serial = re.sub(r"[^a-z0-9]+", "", raw_serial.lower())
    vendor = _vendor(uri, device.get("make_model") or device.get("display_name"))
    if not vendor:
        return ""
    return "usb:{}:{}".format(vendor, serial)


def _physical_id(seed):
    return hashlib.sha256(_s(seed).lower().encode("utf-8", "ignore")).hexdigest()[:20]


def _quality(d):
    uri = _s(d.get("uri")).lower()
    score = 60 if uri.startswith("hp:/usb/") else (20 if uri.startswith("usb://") else 0)
    if _s(d.get("make_model")).lower() not in _GENERIC_MODELS:
        score += 8
    if _s(d.get("display_name")).lower() not in _GENERIC_MODELS:
        score += 4
    return score


def _merge_device(out, buckets, key, slot, d):
    index, old = slot
    primary, alt = old, d
    if _quality(d) > _quality(old):
        primary, alt = d, old
        out[index] = primary
        bucket = buckets.get(key) or []
        for pos, current in enumerate(bucket):
            if current[0] == index and current[1] is old:
                bucket[pos] = (index, primary)
                break
    primary["physical_id"] = _physical_id(key)
    primary_uri = _s(primary.get("uri"))
    alts = list(primary.get("alternate_uris") or [])
    for uri in [_s(alt.get("uri"))] + list(alt.get("alternate_uris") or []):
        if uri and uri != primary_uri and uri not in alts:
            alts.append(uri)
    primary["alternate_uris"] = alts
    for field in ("make_model", "display_name"):
        cur, other = _s(primary.get(field)), _s(alt.get(field))
        if cur.lower() in _GENERIC_MODELS and other:
            primary[field] = other
    return primary


def dedupe_discovered_devices(devices):
    """Conservative bounded O(n) post-processing; never re-runs lpinfo/lsusb."""
    out, buckets = [], {}
    for raw in list(devices or []):
        if not isinstance(raw, dict):
            continue
        d = dict(raw)
        d.setdefault("alternate_uris", [])
        key = physical_device_key(d)
        if not key:
            d["physical_id"] = _physical_id(_s(d.get("uri")) or repr(d))
            out.append(d)
            continue

        # A trusted serial may still be duplicated by broken firmware. Search at
        # most eight model variants in the bucket; beyond that, prefer duplicates
        # over any chance of collapsing independent physical printers.
        candidates = buckets.setdefault(key, [])
        compatible = None
        for slot in candidates[:8]:
            if _models_compatible(slot[1], d):
                compatible = slot
                break
        if compatible is not None:
            _merge_device(out, buckets, key, compatible, d)
            continue

        model_id = _model_identity(d)
        seed = key + (":" + model_id if model_id else ":" + _s(d.get("uri")))
        d["physical_id"] = _physical_id(seed)
        candidates.append((len(out), d))
        out.append(d)
    return out


def printer_availability(cups, name):
    """Pure availability helper used by regression tests; no runtime caller polls it."""
    printer = cups.get_printer(name) if name else None
    if not printer:
        return {"reachable": False, "accepting": False, "available": False, "reason": "missing"}
    state = _s(printer.get("state")).lower()
    reachable = state != "stopped"
    accepting = bool(printer.get("accepting", True))
    return {
        "reachable": reachable,
        "accepting": accepting,
        "available": bool(reachable and accepting),
        "reason": "available" if reachable and accepting else ("not_accepting" if reachable else "stopped"),
    }


def build_customer_printer_payload(cups):
    """Advertise reachability separately while keeping task availability explicit."""
    rows = []
    for p in cups.get_printers():
        name = _s(p.get("name"))
        if not name:
            continue
        state = _s(p.get("state")).lower()
        reachable = state != "stopped"
        accepting = bool(p.get("accepting", True))
        available = bool(reachable and accepting)
        display_state = "PRINTING" if state == "printing" else (
            "PAUSED" if reachable and not accepting else ("ONLINE" if reachable else "OFFLINE")
        )
        rows.append({
            "name": name,
            "is_default": bool(p.get("is_default")),
            # `online` is queue reachability for cloud list compatibility.
            # The cloud submission guard consumes `available`/`accepting`.
            "online": reachable,
            "reachable": reachable,
            "queue_online": reachable,
            "accepting": accepting,
            "available": available,
            "availability": "AVAILABLE" if available else ("NOT_ACCEPTING" if reachable else "OFFLINE"),
            "state": display_state,
            "driver_name": _s(p.get("make_model") or p.get("display_name")),
            "port_name": _s(p.get("device_uri")),
            "capabilities": cups.get_printer_capabilities(name),
        })
    return rows


def _valid_hplip_usb_uri(uri):
    raw = str(uri or "")
    if not raw or len(raw) > 2048:
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return False
    value = raw.strip()
    if value != raw or not value.lower().startswith("hp:/usb/"):
        return False
    # Do not allow percent-encoded control bytes to bypass the raw control check.
    if re.search(r"%(?:0[0-9a-f]|1[0-9a-f]|7f)", value, re.I):
        return False
    rest = value[len("hp:/usb/"):]
    if not rest or rest.startswith(("?", "/")) or "#" in rest or any(ch.isspace() for ch in rest):
        return False
    path, sep, query = rest.partition("?")
    if not path or not re.fullmatch(r"[A-Za-z0-9._~%()+,-]+", path):
        return False
    if sep:
        if not query:
            return False
        for pair in query.split("&"):
            if "=" not in pair:
                return False
            key, value_part = pair.split("=", 1)
            if not key or not re.fullmatch(r"[A-Za-z0-9._~-]+", key):
                return False
            if not re.fullmatch(r"[A-Za-z0-9._~%:+,-]*", value_part):
                return False
    return True


def _replace(html, pairs):
    for old, new in pairs:
        html = html.replace(old, new)
    return html


def _hide_row(html, label):
    pat = re.compile(
        r"<tr(?P<a>[^>]*)>(?P<b>\s*<td[^>]*>\s*" + re.escape(label) + r"\s*</td>.*?</tr>)",
        re.I | re.S,
    )
    def repl(m):
        attrs = m.group("a") or ""
        if "display:none" not in attrs.replace(" ", "").lower():
            attrs += ' style="display:none"'
        return "<tr{}>{}".format(attrs, m.group("b"))
    return pat.sub(repl, html)


def rewrite_customer_html(html, path):
    # Reduce existing admin-only polling; printing/cloud heartbeat cadence is untouched.
    html = html.replace(
        "setInterval(function () { loadPairingCode(false); }, 5000);",
        "setInterval(function () { if (!document.hidden) loadPairingCode(false); }, 60000);",
    ).replace(
        """setInterval(function () {
                if (!document.hidden) readPendingJoins();
            }, 2000);""",
        """setInterval(function () {
                if (!document.hidden) readPendingJoins();
            }, 30000);""",
    ).replace(">驱动管理<", ">高级驱动维护<")

    if path == "/printers":
        html = html.replace('id="virtualPairingCode"', 'id="virtualPairingCodePrinterPageDisabled"')
        html = html.replace('id="virtualPairingCountdown"', 'id="virtualPairingCountdownPrinterPageDisabled"')
        if "fnos_customer_ux.js" not in html:
            html = html.replace(
                "</body>",
                '<style>#virtualPairingCard{display:none!important}</style>'
                '<script src="/static/js/fnos_customer_ux.js?v=customer-ux-1"></script></body>',
            )

    elif path == "/about":
        html = _replace(html, [
            ("📱 微信小程序 · fnOS 当前开放能力", "📱 微信小程序打印"),
            ("当前 fnOS 向云端开放普通文件打印和图片打印；其他专项处理器不作为 fnOS 云端能力对外声明。",
             "支持普通文件和图片打印。绑定当前设备后，可直接在微信小程序中选择本机打印机。"),
            ("文件打印 · 已开放", "文件打印"), ("图片打印 · 已开放", "图片打印"),
            ("运行本地处理器自检", "检查打印环境"),
            ("🧩 基于 CUPS 的本地打印基础", "🖨️ 打印服务"),
            ("CUPS 状态", "打印服务状态"),
            ("EasyPrinter fnOS 的底层打印队列、USB/网络打印机管理与打印任务提交基于 <strong style=\"color:var(--text-primary);\">CUPS（Common UNIX Printing System）</strong>。",
             "EasyPrinter 可管理连接到飞牛 NAS 的 USB 和网络打印机，并提供本地、云端和移动端打印。"),
            ("EasyPrinter 在 CUPS 之上提供打印机发现、驱动管理、LibreOffice Office 转 PDF、Web 打印、AirPrint、云打印/小程序普通打印、本地专项处理器和耗材管理。",
             "系统会自动完成打印机发现、文档处理、网络共享、云打印及耗材管理。"),
            ("A3 试卷拆分与 OFD 当前仍保持关闭，不会向不支持的飞牛版本下发。",
             "可用功能会根据当前版本和打印机能力自动显示。"),
            ("程序热更新 + Docker 整包更新，两级更新均保留校验和回滚保护。",
             "可在线检查并安装 EasyPrinter 更新，更新失败时会自动保护当前可用版本。"),
            ("程序热更新", "快速更新"), ("Docker 整包更新", "完整更新"),
            ("更新 Docker", "安装完整更新"), ("基础镜像版本", "当前版本"),
            ("手机复印、试卷还原、证件打印、发票打印等专项处理当前不向 fnOS 设备下发；本地处理器自检仅用于验证运行环境，不代表小程序会向本设备开放对应能力。最终 CUPS 与实体打印机仍需实机测试。",
             "如遇到文件处理或打印异常，可运行环境检查，并通过“问题反馈”提交诊断信息。"),
        ])
        html = re.sub(r"版本：[^<]+<br>", "", html)
        for label in ("设备来源", "设备 ID"):
            html = _hide_row(html, label)

    elif path == "/settings":
        html = _replace(html, [
            ("默认账号: admin / admin123。上传打印页面始终无需登录即可访问。",
             "建议设置独立的管理员密码，并定期更新。"),
            ("默认600秒（10分钟），避免频繁调用硬件接口", "建议保持默认值，减少不必要的设备检测。"),
            ("同一耗材告警两次之间的最小间隔，避免消息轰炸", "控制同一耗材重复提醒的最短间隔。"),
            ("<b>读取顺序：</b>IPP → SNMP → 厂商工具<br>\n            系统优先通过IPP协议读取精确百分比；IPP不可用时尝试SNMP；最后回退到系统厂商工具检测。结果会缓存5分钟避免高频调用。",
             "<b>耗材检测：</b>系统会自动选择可用的检测方式，并缓存结果以减少设备负载。"),
            ("飞牛 NAS 作为独立打印终端接入现有云服务器，会员、设备绑定、打印次数与 Windows 客户端共用同一套系统。",
             "登录 EasyPrinter 账号后，可使用云打印、微信小程序和设备绑定功能。"),
            ("Office 原文件从云端下载后仍在本 NAS 使用 LibreOffice 转换，不在云服务器转换。",
             "文档会在当前设备完成打印所需的处理。"),
        ])
        # Hide the advanced SNMP field without removing/rebuilding its DOM.
        # This preserves the existing value and avoids unbalanced form markup.
        html = re.sub(
            r'<div class="form-group">(\s*<label class="form-label">SNMP Community</label>)',
            r'<div class="form-group" style="display:none">\1',
            html, count=1, flags=re.I,
        )
        for label in ("设备来源", "设备 ID"):
            html = _hide_row(html, label)

    elif path == "/drivers":
        html = _replace(html, [
            ("驱动管理 - EasyPrinter 易打印", "高级驱动维护 - EasyPrinter 易打印"),
            ("🖨️ 打印机驱动管理", "🖨️ 高级驱动维护"),
            ("当前运行环境为 Debian Bookworm / amd64。系统驱动包与用户导入驱动都必须经过真实安装和 CUPS 校验；\n        “已安装”不代表“已正常打印”。",
             "正常添加打印机无需进入本页。仅当自动安装无法匹配驱动时，可在这里维护兼容驱动。"),
            (">CUPS<", ">打印服务<"), ("可用 PPD/模型", "可用驱动"), ("自定义厂商驱动", "厂商驱动"),
            ("安全状态：UPLOADED → PRECHECKED → INSTALLED → CUPS_VALIDATED → BOUND → PRINT_VERIFIED。\n    只有最后的 PRINT_VERIFIED 才表示“驱动已验证，可正常打印”。",
             "系统会依次完成文件检查、安装、打印服务验证和真实打印验证。只有完成真实打印验证后，才会标记为可用。"),
            ("上传并检查/验证", "导入并验证"), ("💡 验证说明", "💡 使用说明"),
            ("CUPS 验证通过，等待绑定打印机", "基础检查通过，等待绑定打印机"),
            ("已绑定，等待真实打印验证", "已绑定，等待打印验证"),
            ("真实打印验证通过", "打印验证通过"),
        ])
        html = html.replace(
            "pollTimer = setInterval(function(){checkInstallStatus(false);}, 1500);",
            "pollTimer = setInterval(function(){checkInstallStatus(false);}, 5000);",
        )

    elif path == "/fonts":
        html = _replace(html, [
            ("可一次选择多个 TTF / TTC / OTF 字体。1.6.9 会刷新全局 Fontconfig 缓存，并显示 LibreOffice 实际命中的字体文件，方便确认上传字体真的生效。",
             "可一次选择多个 TTF / TTC / OTF 字体。上传后系统会自动启用，并显示字体是否已生效。"),
            ("Office 转换诊断", "字体兼容状态"), ("当前 Fontconfig 实际匹配", "当前使用字体"),
            ("1.6.9 使用每任务隔离 Profile", "已启用独立文档处理环境"),
            ("刷新字体缓存", "刷新字体"), ("LibreOffice 实际匹配", "使用状态"),
        ])

    elif path == "/virtual-clients":
        html = _replace(html, [
            ("局域网自动发现", "局域网连接"), ("重新发布发现服务", "重新检测局域网连接"),
            ("连接排查", "连接帮助"),
            ("Windows 虚拟客户端仍使用与 Windows 主程序相同的 Virtual Client V2 服务类型。Windows 主程序通常是 8989；飞牛 NAS 的实际 API 端口是 6310，由发现响应直接返回，不会改变 Windows 端连接或打印协议。",
             "Windows 虚拟打印客户端会自动发现当前飞牛 NAS。正常情况下无需手工填写 IP 地址或端口。"),
        ])
        for label in ("服务", "API 端口", "发现请求", "发布方式"):
            pat = re.compile(
                r'(<div class="label">\s*' + re.escape(label) + r'\s*</div>\s*<div class="value"[^>]*>.*?</div>)',
                re.I | re.S)
            html = pat.sub(lambda m: '<div style="display:none">' + m.group(1) + "</div>", html)
        html = html.replace(
            "loadVirtualDiscovery(true);setInterval(function(){loadVirtualDiscovery(true);},10000);",
            "loadVirtualDiscovery(true);setInterval(function(){if(!document.hidden)loadVirtualDiscovery(true);},60000);",
        )

    elif path == "/queue":
        html = _replace(html, [
            ("EasyPrinter 状态与 CUPS 终态同时跟踪。云任务不能在 NAS 本地绕过会员流程直接重试/重打。",
             "显示本机和云端打印任务状态。云端任务请从原提交入口重新操作。"),
            ("✓ 已完成", "✓ 已发送至打印机"), ("CUPS: ", "打印服务: "),
            ("队列规则", "任务说明"),
            ("等待/处理/打印中的任务只能“取消”，不能直接删除；只有 CUPS 真正完成后才显示“已完成”。云端/小程序任务由现有会员与额度系统创建，失败或完成后不会提供 NAS 本地“重试/再次打印”按钮，避免绕过云端计费和权限。原文件已清理的任务也不会显示无效重打按钮。若 CUPS 提交结果无法确认，系统会禁止直接重试，以避免同一任务重复出纸。",
             "等待、处理中或正在打印的任务可取消。显示“已发送至打印机”表示系统已完成队列提交与处理，不等同于确认纸张已经实际输出。云端/小程序任务请从原入口重新提交；当提交结果无法确认时，系统会禁止直接重试，避免重复出纸。"),
        ])

    elif path == "/":
        html = html.replace(">已完成<", ">已发送<")

    elif path == "/supplies":
        html = _replace(html, [
            ("真实联盟商品", "可购买商品"), ("联盟商品", "推荐商品"),
            ("联盟暂未搜索到该耗材的真实商品", "暂未找到该耗材的可购买商品"),
            ("云服务器尚未配置拼多多联盟", "商品服务暂不可用"),
            ("云服务器拼多多联盟当前未启用", "商品服务暂不可用"),
            ("云服务器联盟 AppKey/AppSecret 配置不完整", "商品服务暂不可用"),
            ("云端联盟暂未返回该耗材的真实购买地址", "暂未找到该耗材的购买地址"),
        ])

    elif path == "/cloud-print":
        html = _replace(html, [
            ("☁️ 云打印 / 微信小程序 / 账号权益", "☁️ 云打印 / 微信小程序"),
            ("云端连接", "云打印状态"), ("终端来源", "设备类型"),
            ("离线/连接中", "未连接"), ("已同步打印机", "可用打印机"),
        ])
        for label in ("设备 ID", "云服务器", "最近错误"):
            html = _hide_row(html, label)
        html = re.sub(r">\s*ONLINE\s*<", ">在线<", html)
        html = re.sub(r">\s*PRINTING\s*<", ">打印中<", html)
        html = re.sub(r">\s*PAUSED\s*<", ">在线 · 暂停接收<", html)
        html = re.sub(r">\s*OFFLINE\s*<", ">离线<", html)

    return html


def apply_customer_experience(app, base_app):
    from flask import request
    global _APPLIED
    if _APPLIED:
        return
    _APPLIED = True
    cups = base_app.cups_mgr

    old_validate = cups.validate_device_uri
    def validate(self, uri):
        raw = str(uri or "")
        if not raw or len(raw) > 2048 or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
            return False
        if raw.lower().startswith("hp:"):
            return _valid_hplip_usb_uri(raw)
        return old_validate(raw)
    cups.validate_device_uri = types.MethodType(validate, cups)

    old_discover = cups.discover_devices
    def discover(self):
        return dedupe_discovered_devices(old_discover())
    cups.discover_devices = types.MethodType(discover, cups)

    cloud = getattr(base_app, "cloud_client", None)
    if cloud is not None:
        def payload(self):
            return build_customer_printer_payload(cups)
        cloud._printer_payload = types.MethodType(payload, cloud)

    @app.after_request
    def customer_html(response):
        if request.method != "GET" or request.path not in _HTML_PATHS:
            return response
        if "text/html" not in _s(response.headers.get("Content-Type")).lower():
            return response
        try:
            original = response.get_data(as_text=True)
            changed = rewrite_customer_html(original, request.path)
            if changed != original:
                response.set_data(changed)
        except Exception as exc:
            logger.warning("customer UI rewrite skipped path=%s: %s", request.path, exc)
        return response

    logger.info("fnOS customer UX enabled; no new background worker or print-path probe")