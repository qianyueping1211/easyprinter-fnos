import json
import logging
import os
import re
import threading
import time
from urllib.parse import unquote, urlparse

import requests

logger = logging.getLogger(__name__)


class ConsumableCatalog:
    """Printer -> consumable catalogue plus affiliate product lookup.

    The catalogue is shipped in the image so USB/offline printers can still be
    identified.  The cloud copy only refreshes that baseline; a temporary
    network problem must never make the consumable page empty.
    """

    def __init__(self):
        self.base_url = os.environ.get('EASYPRINTER_CLOUD_API_URL', 'https://api.ccwl.net.cn').strip().rstrip('/')
        self.timeout = max(5, int(os.environ.get('EASYPRINTER_CLOUD_TIMEOUT_SECONDS', '20') or 20))
        self.local_path = os.environ.get(
            'EASYPRINTER_CONSUMABLE_DATABASE',
            os.path.join(os.path.dirname(os.path.abspath(__file__)), 'consumable_database.json'))
        self._lock = threading.Lock()
        self._database = self._load_local_database()
        self._database_at = 0.0
        self._goods_cache = {}

    @staticmethod
    def _norm(value):
        value = unquote(str(value or ''))
        return re.sub(r'[^a-z0-9\u4e00-\u9fff]+', '', value.lower())

    @staticmethod
    def _hyphen_normalized(value):
        return re.sub(r'[‐‑‒–—―﹘﹣－]', '-', str(value or ''))

    def _load_local_database(self):
        try:
            with open(self.local_path, 'r', encoding='utf-8') as handle:
                payload = json.load(handle)
            brands = payload.get('brands') if isinstance(payload, dict) else None
            if isinstance(brands, dict) and brands:
                logger.info('Loaded bundled consumable catalogue version=%s brands=%s',
                            payload.get('version', ''), len(brands))
                return brands
        except Exception as exc:
            logger.warning('Bundled consumable catalogue unavailable: %s', exc)
        return {}

    @staticmethod
    def _is_direct_purchase_url(value):
        url = str(value or '').strip()
        if not url or len(url) > 4096:
            return False
        try:
            parsed = urlparse(url)
        except Exception:
            return False
        if parsed.scheme.lower() not in ('http', 'https') or not parsed.netloc:
            return False
        low_path = (parsed.path or '').lower()
        low_query = (parsed.query or '').lower()
        if 'search_result' in low_path or low_path.startswith('/search') or '/search/' in low_path:
            return False
        if low_path.endswith('/search') or low_path.endswith('/search.html'):
            return False
        if ('search_key=' in low_query or 'searchkey=' in low_query) and 'goods' not in low_path:
            return False
        if ('keyword=' in low_query or 'keywords=' in low_query) and ('search' in low_path or 'list' in low_path):
            return False
        return True

    def _get_json(self, path, params=None):
        response = requests.get(
            self.base_url + path,
            params=params or {},
            timeout=min(self.timeout, 8),
            headers={'User-Agent': 'EasyPrinter-fnOS/1.6.9'})
        response.raise_for_status()
        payload = response.json()
        if isinstance(payload, dict) and payload.get('code') not in (None, 0, '0'):
            raise RuntimeError(str(payload.get('message') or payload.get('error') or payload.get('code')))
        if isinstance(payload, dict) and isinstance(payload.get('data'), dict):
            return payload['data']
        return payload if isinstance(payload, dict) else {}

    def database(self, force=False):
        now = time.time()
        with self._lock:
            if self._database and not force and self._database_at and now - self._database_at < 21600:
                return self._database
        try:
            data = self._get_json('/api/v1/consumables/database')
            if isinstance(data.get('brands'), dict):
                catalog = data['brands']
            elif isinstance(data.get('database'), dict):
                catalog = data['database']
            else:
                catalog = data
            if not isinstance(catalog, dict) or not catalog:
                raise RuntimeError('cloud consumable catalogue is empty')
            with self._lock:
                self._database = catalog
                self._database_at = now
            return catalog
        except Exception as exc:
            logger.warning('Cloud consumable database unavailable; using bundled/cache catalogue: %s', exc)
            with self._lock:
                if self._database:
                    self._database_at = now
                    return self._database
            local = self._load_local_database()
            with self._lock:
                self._database = local
                self._database_at = now
            return local

    def _model_aliases(self, model, brand=''):
        """Return distinctive aliases such as HL2260 from 'HL-2260D'."""
        aliases = set()
        text = self._hyphen_normalized(model).lower()
        brand_norm = self._norm(brand)
        for segment in re.split(r'[/,;|]+', text):
            seg_norm = self._norm(segment)
            if seg_norm:
                aliases.add(seg_norm)
                if brand_norm and seg_norm.startswith(brand_norm):
                    aliases.add(seg_norm[len(brand_norm):])
            # Model codes are much safer than words such as Laser/Printer.
            for raw in re.findall(r'[a-z]{1,12}[\s-]*\d+[a-z0-9]*|\d{3,}[a-z0-9]*', segment, re.I):
                token = self._norm(raw)
                if len(token) < 4:
                    continue
                aliases.add(token)
                # Regional/suffix variants: HL-2260D must match HL-2260.
                stripped = re.sub(r'(?<=\d)[a-z]+$', '', token)
                if len(stripped) >= 4:
                    aliases.add(stripped)
        return {a for a in aliases if a and any(ch.isdigit() for ch in a)}

    def lookup_printer(self, printer_name, force=False):
        query = self._norm(printer_name)
        if not query:
            return {'brand': '', 'model': '', 'items': []}
        best = None
        best_score = -1
        catalog = self.database(force=force)
        for brand, models in catalog.items():
            if not isinstance(models, dict):
                continue
            brand_norm = self._norm(brand)
            brand_hit = bool(brand_norm and brand_norm in query)
            for model, items in models.items():
                model_norm = self._norm(model)
                if not model_norm:
                    continue
                score = 0
                if model_norm == query:
                    score = 1000
                elif model_norm in query:
                    score = 900 + len(model_norm)
                else:
                    aliases = self._model_aliases(model, brand)
                    hits = [alias for alias in aliases if alias in query]
                    if hits:
                        longest = max(hits, key=len)
                        score = 700 + len(longest) * 10 + (80 if brand_hit else 0)
                    elif query in model_norm and len(query) >= 6:
                        score = 500 + len(query)
                if score > best_score:
                    best_score = score
                    best = {
                        'brand': str(brand),
                        'model': str(model),
                        'items': items if isinstance(items, list) else [],
                        'score': score,
                    }
        if not best or best_score < 50:
            return {'brand': '', 'model': '', 'items': []}
        return best

    def _goods_keywords(self, printer_name, catalog_items=None):
        catalog_items = catalog_items or []
        keywords = []
        if catalog_items:
            item = catalog_items[0]
            model = str(item.get('model') or '').strip()
            brand = str(item.get('brand') or '').strip()
            if model:
                keywords.append(model)
                compact_model = re.sub(r'[^A-Za-z0-9\u4e00-\u9fff]+', '', model)
                if compact_model and compact_model.lower() != model.lower():
                    keywords.append(compact_model)
                if brand and brand.lower() not in model.lower():
                    keywords.append(f'{brand} {model}')
                if printer_name:
                    keywords.append(f'{printer_name} {model}')
        if not keywords:
            keywords = [f'{printer_name} 硒鼓', f'{printer_name} 粉盒', f'{printer_name} 墨盒']
        return list(dict.fromkeys(k.strip() for k in keywords if k.strip()))[:3]

    def goods_status(self, printer_name, catalog_items=None):
        key = tuple(self._goods_keywords(printer_name, catalog_items))
        with self._lock:
            cached = self._goods_cache.get(key) or {}
            return str(cached.get('status') or '')

    def recommend_goods(self, printer_name, catalog_items=None, force=False):
        catalog_items = catalog_items or []
        keywords = self._goods_keywords(printer_name, catalog_items)
        key = tuple(keywords)
        now = time.time()
        with self._lock:
            cached = self._goods_cache.get(key)
            if cached and not force and now - cached['at'] < 600:
                return cached['goods']
        params = {f'kw{i + 1}': kw for i, kw in enumerate(keywords)}
        try:
            data = self._get_json('/api/v1/affiliate/recommend_goods', params=params)
            status = str(data.get('recommend_status') or '') if isinstance(data, dict) else ''
            if isinstance(data, dict) and data.get('ads_enabled') is False:
                goods = []
                status = status or 'disabled'
            else:
                goods = data.get('goods') if isinstance(data, dict) else []
            if not isinstance(goods, list):
                goods = []
            cleaned = []
            seen_urls = set()
            for item in goods[:12]:
                if not isinstance(item, dict):
                    continue
                promotion_url = str(item.get('promotion_url') or item.get('purchase_url') or item.get('direct_url') or '').strip()
                if not self._is_direct_purchase_url(promotion_url):
                    logger.debug('Hide consumable search/fallback URL: %s', promotion_url[:180])
                    continue
                if promotion_url in seen_urls:
                    continue
                seen_urls.add(promotion_url)
                cleaned.append({
                    'keyword': str(item.get('keyword') or ''),
                    'title': str(item.get('title') or item.get('keyword') or '耗材推荐'),
                    'price': item.get('price') or 0,
                    'original_price': item.get('original_price') or 0,
                    'coupon': item.get('coupon') or 0,
                    'sales': item.get('sales') or 0,
                    'sales_text': str(item.get('sales_text') or ''),
                    'image_url': str(item.get('image_url') or ''),
                    'promotion_url': promotion_url,
                    'purchase_url': promotion_url,
                    'link_type': str(item.get('link_type') or 'promotion'),
                    'direct_purchase': True,
                    'platform': str(item.get('platform') or '联盟商品'),
                    'recommend_reason': str(item.get('recommend_reason') or ''),
                })
                if len(cleaned) >= 6:
                    break
            with self._lock:
                self._goods_cache[key] = {'at': now, 'goods': cleaned, 'status': status or ('ok' if cleaned else 'no_product')}
            return cleaned
        except Exception as exc:
            logger.warning('Consumable goods recommendation unavailable: %s', exc)
            with self._lock:
                cached = self._goods_cache.get(key)
                return cached['goods'] if cached else []


consumable_catalog = ConsumableCatalog()
