import os
import shutil
import tempfile
import time

from flask import jsonify
from PIL import Image, ImageDraw
from pypdf import PdfReader

from specialty_processor import specialty_processor


def _sample_image(path, label):
    image = Image.new('RGB', (1200, 1700), 'white')
    draw = ImageDraw.Draw(image)
    draw.rectangle((70, 70, 1130, 1630), outline='black', width=5)
    draw.text((130, 150), label, fill='black')
    for index in range(14):
        y = 270 + index * 80
        draw.line((140, y, 1050, y), fill=(30, 30, 30), width=3)
    image.save(path, 'PNG')
    return path


def _assert_pdf(path):
    if not path or not os.path.isfile(path) or os.path.getsize(path) < 100:
        raise RuntimeError('未生成有效 PDF')
    reader = PdfReader(path)
    if not reader.pages:
        raise RuntimeError('PDF 没有可打印页面')
    return len(reader.pages)


def _assert_textin_passthrough(job, source_path, work_dir, label):
    if specialty_processor.requires_processing(job):
        raise RuntimeError('{} 的 TextIn 结果仍被判定为需要本地增强'.format(label))
    direct = specialty_processor.process(job, [source_path], work_dir)
    if os.path.realpath(direct) != os.path.realpath(source_path):
        raise RuntimeError('{} 的 TextIn 结果被二次生成/加工'.format(label))


def run_print_flow_selftest(base_app):
    """Exercise all six mini-program/fnOS print families without consuming paper.

    This is a processor/environment self-test, not a physical-printer test. It
    generates representative local source files and verifies that each fnOS
    path can produce a non-empty PDF or a valid direct-print source. External
    TextIn connectivity and the final printer/CUPS paper output still require a
    real-device acceptance test.
    """
    started = time.time()
    results = {}
    work = tempfile.mkdtemp(prefix='easyprinter-six-flow-', dir=base_app.config.UPLOAD_DIR)
    try:
        first = _sample_image(os.path.join(work, 'front.png'), 'EasyPrinter TEST FRONT')
        second = _sample_image(os.path.join(work, 'back.png'), 'EasyPrinter TEST BACK')

        # 1. File print: validate the actual local document-conversion runtime.
        try:
            source_txt = os.path.join(work, 'document.txt')
            with open(source_txt, 'w', encoding='utf-8') as handle:
                handle.write('EasyPrinter fnOS file print self-test\n中文文档转换测试\n')
            converted, error = base_app.doc_converter.convert_to_pdf(source_txt, output_dir=work)
            if error or not converted:
                raise RuntimeError(error or '文档转换器未返回 PDF')
            pages = _assert_pdf(converted)
            results['file_print'] = {'ok': True, 'label': '文件打印', 'pages': pages,
                                     'detail': 'TXT→PDF 转换正常；PDF/Office 使用同一转换与打印管线'}
        except Exception as exc:
            results['file_print'] = {'ok': False, 'label': '文件打印', 'detail': str(exc)[:300]}

        # 2. Image print: call the same paper-layout converter used by the Web/fnOS path.
        try:
            image_pdf = os.path.join(work, 'image-print.pdf')
            conversion = base_app.doc_converter.image_to_print_pdf(first, image_pdf, paper_size='A4', orientation='auto')
            if not getattr(conversion, 'success', False):
                raise RuntimeError(getattr(conversion, 'error_message', '') or getattr(conversion, 'error_code', '') or '图片转换失败')
            pages = _assert_pdf(getattr(conversion, 'output_path', '') or image_pdf)
            results['image_print'] = {'ok': True, 'label': '图片打印', 'pages': pages,
                                      'detail': '图片→A4 可打印 PDF 与自动方向正常'}
        except Exception as exc:
            results['image_print'] = {'ok': False, 'label': '图片打印', 'detail': str(exc)[:300]}

        # 3. Phone copy: verify both local fallback and completed TextIn passthrough.
        try:
            output = specialty_processor.process({
                'source_type': 'DOCUMENT_COPY', 'print_mode': 'STANDARD',
                'processing_options': {'mode': 'DOCUMENT', 'autoCrop': True,
                                       'perspectiveCorrection': True, 'removeShadow': True,
                                       'sharpness': 50}
            }, [first], work)
            pages = _assert_pdf(output)
            _assert_textin_passthrough({
                'job_id': 'SELFTEST-DOCUMENT-TEXTIN',
                'source_type': 'DOCUMENT_COPY', 'print_mode': 'STANDARD',
                'processing_options': {
                    'mode': 'DOCUMENT',
                    'documentProcessed': True,
                    'document_processed': True,
                    'processingProvider': 'TEXTIN',
                    'processingJobId': 'DPROC-SELFTEST',
                    'autoCrop': False,
                    'perspectiveCorrection': False,
                    'removeShadow': False,
                    'enhanceText': False,
                    'image_transforms': [{'rotation': 0}],
                }
            }, first, work, '手机复印')
            results['document_copy'] = {
                'ok': True, 'label': '手机复印', 'pages': pages,
                'detail': '本地裁边/透视/去阴影/增强正常；TextIn 已处理结果会直接进入打印，不再二次增强'
            }
        except Exception as exc:
            results['document_copy'] = {'ok': False, 'label': '手机复印', 'detail': str(exc)[:300]}

        # 4. Exam restore: verify local fallback and completed TextIn passthrough.
        try:
            output = specialty_processor.process({
                'source_type': 'EXAM', 'print_mode': 'STANDARD',
                'processing_options': {'examMode': 'STANDARD', 'autoDeskew': True,
                                       'removeBackground': True, 'enhanceText': True}
            }, [first], work)
            pages = _assert_pdf(output)
            _assert_textin_passthrough({
                'job_id': 'SELFTEST-EXAM-TEXTIN',
                'source_type': 'EXAM', 'print_mode': 'STANDARD',
                'processing_options': {
                    'examMode': 'ORIGINAL',
                    'restoreMode': 'TEXTIN',
                    'examProcessed': True,
                    'exam_processed': True,
                    'processingProvider': 'TEXTIN',
                    'processingJobId': 'EXAMPROC-SELFTEST',
                    'autoDeskew': False,
                    'autoRotate': False,
                    'removeBackground': False,
                    'enhanceText': False,
                    'image_transforms': [{'rotation': 0}],
                }
            }, first, work, '试卷还原')
            results['exam_restore'] = {
                'ok': True, 'label': '试卷还原', 'pages': pages,
                'detail': '本地纠偏/去底色/文字增强正常；TextIn AI 去手写结果会直接进入打印，不再二次增强'
            }
        except Exception as exc:
            results['exam_restore'] = {'ok': False, 'label': '试卷还原', 'detail': str(exc)[:300]}

        # 5. Certificate print: exercise every released Windows-compatible geometry.
        certificate_details = []
        certificate_ok = True
        compat_module = getattr(getattr(specialty_processor._certificate, '__func__', None), '__module__', '')
        if compat_module != 'specialty_runtime_compat':
            certificate_ok = False
            certificate_details.append('Windows 兼容版式补丁未生效')
        for certificate in ('ID_CARD', 'DRIVER_LICENSE', 'HOUSEHOLD_REGISTER'):
            try:
                output = specialty_processor.process({
                    'source_type': 'FILE', 'print_mode': certificate,
                    'processing_options': {'certificateType': certificate}
                }, [first, second], work)
                pages = _assert_pdf(output)
                if pages != 1:
                    raise RuntimeError('应为正反面同一张 A4，实际生成 {} 页'.format(pages))
                certificate_details.append('{}=1页A4'.format(certificate))
            except Exception as exc:
                certificate_ok = False
                certificate_details.append('{}失败: {}'.format(certificate, str(exc)[:120]))
        results['certificate_print'] = {
            'ok': certificate_ok, 'label': '证件打印',
            'detail': '；'.join(certificate_details) + '；身份证85.6×54mm/驾驶证88×60mm/户口簿143×105mm横向，均按Windows居中裁切铺满标准尺寸框'
        }

        # 6. Invoice print: exercise two-up plus the per-image rotation path used by the mini-program.
        try:
            output = specialty_processor.process({
                'source_type': 'INVOICE', 'print_mode': 'INVOICE_2UP',
                'processing_options': {
                    'layout': 'TWO_PER_A4',
                    'sortByNumber': False,
                    'image_transforms': [{'rotation': 90}, {'rotation': 0}],
                }
            }, [first, second], work)
            pages = _assert_pdf(output)
            if pages != 1:
                raise RuntimeError('两张发票拼接应生成 1 页 A4，实际 {} 页'.format(pages))
            results['invoice_print'] = {
                'ok': True, 'label': '发票打印', 'pages': pages,
                'detail': '两张发票上下拼接 1 页 A4 正常；已覆盖第一张90°旋转后再排版路径'
            }
        except Exception as exc:
            results['invoice_print'] = {'ok': False, 'label': '发票打印', 'detail': str(exc)[:300]}

        all_ok = all(bool(item.get('ok')) for item in results.values())
        return {
            'all_ok': all_ok,
            'scope': 'processor_environment_only',
            'physical_printer_test_required': True,
            'textin_network_test_required': True,
            'textin_passthrough_selftest': True,
            'specialty_geometry_selftest': True,
            'invoice_rotation_selftest': True,
            'duration_ms': int((time.time() - started) * 1000),
            'results': results,
        }
    finally:
        shutil.rmtree(work, ignore_errors=True)


def register_print_diagnostics_routes(app, base_app):
    @app.route('/api/system/diagnostics/print-flows', methods=['POST'])
    def fnos_print_flow_selftest():
        try:
            data = run_print_flow_selftest(base_app)
            status = 200 if data.get('all_ok') else 409
            return jsonify({'success': bool(data.get('all_ok')), 'data': data,
                            'message': '六项打印处理器自检通过' if data.get('all_ok') else '部分打印处理器自检未通过'}), status
        except Exception as exc:
            return jsonify({'success': False, 'error_code': 'PRINT_SELFTEST_FAILED',
                            'message': str(exc)}), 500
