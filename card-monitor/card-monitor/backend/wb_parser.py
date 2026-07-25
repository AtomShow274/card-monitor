"""
Финальный продакшн-парсер карточек Wildberries.
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterable, List, Optional, Tuple

from models import Item, ItemsData, get_image_url

DETAIL_URL = "https://www.wildberries.ru/__internal/u-card/cards/v4/detail"
DETAIL_PARAMS = {
    "appType": "1", "curr": "rub", "dest": "-1257786", "spp": "30",
    "hide_vflags": "4294967296", "hide_dtype": "15", "mtype": "257",
    "lang": "ru", "ab_testing": "false",
}
FEEDBACK_HOST_RESOLVER_URL = "https://feedback-bt.wildberries.ru/feedback/api/v2/host"
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
LOCAL_RELAY = "127.0.0.1:8899"
# (PROXY_SERVER/PROXY_USER/PROXY_PASS убраны — были мёртвым кодом ещё до
# перехода на LTE.Center: нигде не использовались, только хранили старые
# креды mobpool.proxy.market. Актуальные устройства — только в
# proxy_pool.py::_DEFAULT_POOLS.)
TOKEN_CACHE_PATH = Path(__file__).parent / "wb_token_cache.json"
PROFILE_DIR = Path(__file__).parent / "wb_chrome_profile"
CHROME_DRIVER_VERSION = os.getenv("CHROME_DRIVER_VERSION")
TOKEN_TTL_HOURS = 2
# Было 12 — снижено по той же причине, что и COOKIE_TTL_HOURS в
# ozon_parser.py (переход на LTE.Center, ротация IP каждые 10 минут на
# тарифе "Общий"). Оставлено чуть щедрее, чем у Ozon (2ч против 1ч),
# т.к. WBAAS у WB и так задокументирован как более терпимый антибот —
# см. комментарии в local_proxy_relay.py. Скорректируйте по факту, когда
# будут реальные данные с продакшена.
BATCH_SIZE_DEFAULT = 20

_MINT_LOCK = threading.Lock()
_FEEDBACK_HOST_CACHE: dict[int, str] = {}

def _cleanup_profile_locks(profile_path: Path):
    try:
        for lock_name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
            lock_file = profile_path / lock_name
            if lock_file.exists(): lock_file.unlink()
    except Exception: pass

def harvest_token(proxy: bool = True, headless: bool = False) -> dict:
    from seleniumbase import Driver
    _cleanup_profile_locks(PROFILE_DIR)
    kwargs = {"uc": True, "headless": headless, "user_data_dir": str(PROFILE_DIR)}
    if CHROME_DRIVER_VERSION: kwargs["driver_version"] = CHROME_DRIVER_VERSION
    if proxy:
        import proxy_pool as _pool_mod
        best = _pool_mod.find_fastest_pool(timeout=4.0)
        if best: _pool_mod.mark_pool_good(best, host="www.wildberries.ru")
        kwargs["proxy"] = LOCAL_RELAY

    driver = Driver(**kwargs)
    try:
        try:
            driver.execute_cdp_cmd("Network.enable", {})
            driver.execute_cdp_cmd("Network.setBlockedURLs", {"urls": ["*.wbbasket.ru/*", "*wbbasket.ru/*", "*.wbcontent.net/*", "*.geobasket.ru/*"]})
        except Exception: pass
        driver.get("https://www.wildberries.ru/")
        time.sleep(7)
        try:
            cdp_cookies = driver.execute_cdp_cmd("Network.getAllCookies", {})["cookies"]
            cookies = {c["name"]: c["value"] for c in cdp_cookies}
        except Exception: cookies = {}

        device_id = None
        try:
            local_storage = driver.execute_script("var o = {}; for (var i = 0; i < localStorage.length; i++) { var k = localStorage.key(i); o[k] = localStorage.getItem(k); } return o;") or {}
            for v in local_storage.values():
                if isinstance(v, str) and v.startswith("site_"):
                    device_id = v
                    break
        except Exception: pass

        pinned_pool = None
        if proxy:
            import proxy_pool
            order = proxy_pool.get_pool_order(host="www.wildberries.ru")
            if order: pinned_pool = order[0]

        return {"cookies": cookies, "device_id": device_id, "minted_at": time.time(), "pool": pinned_pool}
    finally:
        driver.quit()

def _load_cached_token() -> Optional[dict]:
    if not TOKEN_CACHE_PATH.exists(): return None
    try: data = json.loads(TOKEN_CACHE_PATH.read_text(encoding="utf-8"))
    except Exception: return None
    if (time.time() - data.get("minted_at", 0)) / 3600 > TOKEN_TTL_HOURS: return None
    if not data.get("cookies") or "x_wbaas_token" not in data["cookies"]: return None
    return data

def _save_token_cache(token_data: dict) -> None:
    TOKEN_CACHE_PATH.write_text(json.dumps(token_data, ensure_ascii=False), encoding="utf-8")

def get_valid_token(proxy: bool = True, force_remint: bool = False, headless: bool = False) -> dict:
    if not force_remint:
        cached = _load_cached_token()
        if cached: return cached
    with _MINT_LOCK:
        # КРИТИЧНО: перепроверяем кеш ПОСЛЕ захвата лока, а не только при
        # force_remint. Пока этот поток ждал лок, другой поток мог уже
        # успеть смintить свежий токен и сохранить его — без этой проверки
        # каждый поток в очереди на лок запускал бы СВОЙ Chrome заново
        # (при массовом добавлении карточек — до N лишних последовательных
        # запусков браузера, отсюда минуты ожидания первой карточки).
        cached = _load_cached_token()
        if cached:
            if not force_remint:
                return cached
            if (time.time() - cached.get("minted_at", 0)) < 60:
                return cached
        token_data = harvest_token(proxy=proxy, headless=headless)
        if token_data.get("cookies") and token_data.get("device_id"):
            _save_token_cache(token_data)
        return token_data

def fetch_cards_batch(article_ids: List[int], token_data: dict, proxy: bool = True) -> dict:
    import proxy_pool
    cookies = token_data.get("cookies") or {}
    device_id = token_data.get("device_id")
    params = dict(DETAIL_PARAMS, nm=";".join(str(a) for a in article_ids))
    headers = {
        "accept": "*/*", "accept-language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
        "referer": f"https://www.wildberries.ru/catalog/{article_ids[0]}/detail.aspx",
        "user-agent": USER_AGENT, "x-requested-with": "XMLHttpRequest",
        "sec-fetch-dest": "empty", "sec-fetch-mode": "cors", "sec-fetch-site": "same-origin",
    }
    if device_id: headers["deviceid"] = device_id

    if proxy:
        resp = proxy_pool.request_pinned("GET", DETAIL_URL, token_data.get("pool"), params=params, cookies=cookies, headers=headers, timeout=15)
    else:
        from curl_cffi import requests as curl_requests
        resp = curl_requests.get(DETAIL_URL, params=params, cookies=cookies, headers=headers, impersonate="chrome120", timeout=15)

    if resp.status_code != 200: raise RuntimeError(f"v4/detail вернул статус {resp.status_code}")
    return resp.json()

def fetch_feedback_summary(imt_id: int, token_data: dict, proxy: bool = True) -> dict:
    import proxy_pool
    cookies = token_data.get("cookies") or {}
    device_id = token_data.get("device_id")
    headers = {
        "accept": "*/*", "accept-language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
        "referer": f"https://www.wildberries.ru/catalog/{imt_id}/feedbacks",
        "user-agent": USER_AGENT, "x-requested-with": "XMLHttpRequest",
    }
    if device_id: headers["deviceid"] = device_id

    def _get(url, **extra):
        # КРИТИЧНО: Fail-Fast. Ждем максимум 7 секунд, 1 попытка. Не задерживаем карточку!
        if proxy:
            from urllib.parse import urlparse
            return proxy_pool.request_pinned("GET", url, token_data.get("pool"), cookies=cookies, headers=headers, timeout=7, attempts=1, fallback_host=urlparse(url).hostname, **extra)
        from curl_cffi import requests as curl_requests
        return curl_requests.get(url, cookies=cookies, headers=headers, impersonate="chrome120", timeout=7, **extra)

    host = _FEEDBACK_HOST_CACHE.get(imt_id)
    if not host:
        try:
            host_resp = _get(FEEDBACK_HOST_RESOLVER_URL, params={"imt": imt_id})
            if host_resp.status_code == 200:
                h = host_resp.json()
                if isinstance(h, list): h = h[0]
                host = h.strip().rstrip("/")
                _FEEDBACK_HOST_CACHE[imt_id] = host
        except Exception: pass

    if not host: raise RuntimeError("Нет хоста")

    try: detail_resp = _get(f"{host}/feedbacks/v2/{imt_id}")
    except Exception: raise RuntimeError("Таймаут отзывов")
        
    if detail_resp.status_code != 200: raise RuntimeError("Ошибка отзывов")

    data = detail_resp.json()
    feedbacks = data.get("feedbacks") or []
    last_review_rating = None
    last_review_date = None
    if feedbacks:
        latest = max(feedbacks, key=lambda f: f.get("createdDate", ""))
        last_review_rating = latest.get("productValuation")
        last_review_date = latest.get("createdDate")

    return {
        "valuation": float(data.get("valuation")) if data.get("valuation") is not None else None,
        "feedback_count": data.get("feedbackCount"),
        "last_review_rating": last_review_rating,
        "last_review_date": last_review_date,
    }

def _to_public_dict(item: Item) -> dict:
    delivery_hours = item.delivery_hours
    delivery_date = None
    if delivery_hours is not None:
        eta = datetime.now() + timedelta(hours=delivery_hours)
        delivery_date = eta.strftime("%Y-%m-%d")

    return {
        "article": item.id, "marketplace": "wildberries", "name": item.name,
        "seller": item.supplier, "price": item.price_rub, "original_price": item.basic_price_rub,
        "rating": item.reviewRating, "reviews_count": item.feedbacks,
        "delivery_hours": delivery_hours, "delivery_date": delivery_date,
        "delivery_status": "done", "last_review_rating": None, "image": get_image_url(item.id),
    }

def get_wb_cards(
    article_ids: Iterable[int], proxy: bool = True, batch_size: int = BATCH_SIZE_DEFAULT,
    force_remint: bool = False, with_reviews: bool = False, headless: bool = False,
) -> Tuple[List[dict], List[dict]]:
    article_ids = list(article_ids)
    try:
        token_data = get_valid_token(proxy=proxy, force_remint=force_remint, headless=headless)
    except Exception as e:
        # РАНЬШЕ: исключение отсюда улетало наверх необработанным и убивало
        # весь запрос — а поскольку main.py::_refresh_slot тоже ничего не
        # ловит, а _worker_pool.submit() результат никто не проверяет,
        # ячейка молча зависала в "pending" НАВСЕГДА без единой ошибки.
        # ТЕПЕРЬ: это видимая ошибка для каждого артикула партии, и
        # retry_pending_fields/retry_new_pending_slots попробуют снова.
        return [], [{"batch": article_ids, "error": f"Не удалось получить токен WB: {e}"}]

    results: List[dict] = []
    errors: List[dict] = []

    for i in range(0, len(article_ids), batch_size):
        batch = article_ids[i : i + batch_size]
        try:
            raw = fetch_cards_batch(batch, token_data, proxy=proxy)
        except Exception as e:
            if any(err in str(e) for err in ("401", "403", "429")):
                try:
                    token_data = get_valid_token(proxy=proxy, force_remint=True, headless=headless)
                    raw = fetch_cards_batch(batch, token_data, proxy=proxy)
                except Exception as e2:
                    errors.append({"batch": batch, "error": str(e2)})
                    continue
            else:
                errors.append({"batch": batch, "error": str(e)})
                continue

        try: parsed = ItemsData.model_validate(raw)
        except Exception as e:
            errors.append({"batch": batch, "error": f"Pydantic: {e}"})
            continue

        batch_cards = []
        items_to_fetch_fb = []
        
        for item in parsed.products:
            card = _to_public_dict(item)
            batch_cards.append(card)
            
            if with_reviews:
                if card.get("reviews_count") == 0:
                    card["last_review_rating"] = None
                    card["last_review_date"] = None
                    card["review_status"] = "done"
                else:
                    items_to_fetch_fb.append((item, card))

        if items_to_fetch_fb:
            def _fetch_one_fb(pair):
                item_obj, card_dict = pair
                try:
                    fb = fetch_feedback_summary(item_obj.root, token_data, proxy=proxy)
                    card_dict["last_review_rating"] = fb["last_review_rating"]
                    card_dict["last_review_date"] = fb["last_review_date"]
                    card_dict["review_status"] = "done"
                except Exception:
                    # Если прокси не успел за 7 секунд — просто оставляем отзыв пустым,
                    # но ставим "done", чтобы карточка больше не зависала!
                    card_dict["last_review_rating"] = None
                    card_dict["last_review_date"] = None
                    card_dict["review_status"] = "done"

            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
                list(executor.map(_fetch_one_fb, items_to_fetch_fb))

        results.extend(batch_cards)

    return results, errors