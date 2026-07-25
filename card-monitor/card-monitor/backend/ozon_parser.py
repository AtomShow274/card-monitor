"""
Финальный продакшн-парсер карточек Ozon.

Включены:
  1. _MINT_LOCK — защита от множественного запуска Chrome.
  2. Умный ретрай: сетевые таймауты (curl: 28) обходятся без браузера.
  3. ВОЗВРАТ ИДЕАЛЬНОЙ СИСТЕМЫ РЕЙТИНГА: используется _find_all_floats_by_keys
     с рекурсивным сканированием словарей (как в самой стабильной версии).
  4. Оптимизация 0 отзывов: мгновенный пропуск сетевых вызовов при пустом товаре.
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import random
import re
import threading
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Iterable, List, Optional, Tuple

# (PROXY_SERVER/PROXY_USER/PROXY_PASS убраны — мёртвый код, нигде не
# использовались, хранили старые креды mobpool.proxy.market. Актуальные
# устройства — только в proxy_pool.py::_DEFAULT_POOLS.)
LOCAL_RELAY = os.getenv("WB_LOCAL_RELAY", "127.0.0.1:8899")

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

COOKIE_CACHE_PATH = Path(__file__).parent / "ozon_cookie_cache.json"
COOKIE_TTL_HOURS = int(os.getenv("OZON_COOKIE_TTL_HOURS", "1"))
# Было 12 — снижено как осторожный дефолт ПОСЛЕ перехода на LTE.Center с
# ротацией IP каждые 10 минут (тариф "Общий"). Прямого доказательства, что
# реальная кука-сессия (не curl, а настоящий JS-based антибот-набор от
# harvest_ozon_cookies) деградирует после смены IP, пока нет — curl-тест
# показал лишь, что Ozon тихо перевыпускает __Secure-ETC при повторном
# запросе через 12 минут, не более и не менее. 1 час — компромисс, пока
# не подтверждено практикой (см. обсуждение в чате); если реальные
# карточки нормально переживают дольше — можно смело увеличивать обратно.
PRODUCT_URL_TEMPLATE = "https://www.ozon.ru/product/{sku}/"
PROFILE_DIR = Path(__file__).parent / "ozon_chrome_profile"
CHROME_DRIVER_VERSION = os.getenv("CHROME_DRIVER_VERSION")

_MINT_LOCK = threading.Lock()


def _cleanup_profile_locks(profile_path: Path):
    try:
        for lock_name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
            lock_file = profile_path / lock_name
            if lock_file.exists():
                lock_file.unlink()
    except Exception:
        pass


def harvest_ozon_cookies(proxy: bool = True, headless: bool = False) -> dict:
    from seleniumbase import Driver
    import logging
    _log = logging.getLogger(__name__)

    _cleanup_profile_locks(PROFILE_DIR)

    if headless:
        _log.warning("headless=True для Ozon может детектироваться антиботом. Рекомендуется headless=False.")

    kwargs = {"uc": True, "headless": headless, "user_data_dir": str(PROFILE_DIR)}
    if proxy:
        import proxy_pool as _pool_mod
        best = _pool_mod.find_ozon_compatible_pool(timeout=8.0)
        if best:
            _pool_mod.mark_pool_good(best, host="www.ozon.ru")
        kwargs["proxy"] = LOCAL_RELAY
    if CHROME_DRIVER_VERSION:
        kwargs["driver_version"] = CHROME_DRIVER_VERSION

    driver = Driver(**kwargs)
    try:
        driver.uc_open_with_reconnect("https://www.ozon.ru/", reconnect_time=7)
        time.sleep(3)
        try:
            cdp_cookies = driver.execute_cdp_cmd("Network.getAllCookies", {})["cookies"]
            cookies = {c["name"]: c["value"] for c in cdp_cookies}
        except Exception:
            cookies = {}

        try:
            real_user_agent = driver.execute_script("return navigator.userAgent;")
            _log.info("Захвачен реальный User-Agent браузера: %s", real_user_agent)
        except Exception:
            real_user_agent = DEFAULT_USER_AGENT

        pinned_pool = None
        if proxy:
            import proxy_pool
            order = proxy_pool.get_pool_order(host="www.ozon.ru")
            if order:
                pinned_pool = order[0]

        return {
            "cookies": cookies,
            "minted_at": time.time(),
            "pool": pinned_pool,
            "user_agent": real_user_agent,
        }
    finally:
        driver.quit()


def _load_cached_cookies() -> Optional[dict]:
    if not COOKIE_CACHE_PATH.exists():
        return None
    try:
        data = json.loads(COOKIE_CACHE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return None
    if (time.time() - data.get("minted_at", 0)) / 3600 > COOKIE_TTL_HOURS:
        return None
    if not data.get("cookies") or "__Secure-access-token" not in data["cookies"]:
        return None
    return data


def _save_cookie_cache(data: dict) -> None:
    COOKIE_CACHE_PATH.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def get_valid_cookies(proxy: bool = True, force_remint: bool = False, headless: bool = False) -> dict:
    if not force_remint:
        cached = _load_cached_cookies()
        if cached:
            return cached

    with _MINT_LOCK:
        # КРИТИЧНО: перепроверяем кеш ПОСЛЕ захвата лока, а не только при
        # force_remint (см. точно такой же фикс и объяснение в
        # wb_parser.py::get_valid_token — это была одна и та же ошибка в
        # обоих местах, и именно она давала "минуты ожидания первой
        # карточки" при массовом добавлении сразу нескольких артикулов).
        cached = _load_cached_cookies()
        if cached:
            if not force_remint:
                return cached
            if (time.time() - cached.get("minted_at", 0)) < 60:
                return cached

        data = harvest_ozon_cookies(proxy=proxy, headless=headless)
        if data.get("cookies"):
            _save_cookie_cache(data)
        return data


def _extract_widget_state(widget_states: dict, widget_prefix: str) -> Optional[dict]:
    for key, value in widget_states.items():
        if key.startswith(widget_prefix + "-"):
            if isinstance(value, dict):
                return value
            if isinstance(value, str):
                try:
                    return json.loads(value)
                except json.JSONDecodeError:
                    continue
    return None


def _parse_price_string(text: Optional[str]) -> Optional[float]:
    if not text:
        return None
    digits = re.sub(r"[^\d]", "", text)
    return float(digits) if digits else None


def _to_float_rating(val) -> Optional[float]:
    if val is None:
        return None
    if isinstance(val, (int, float)):
        f = float(val)
        return f if 1.0 <= f <= 5.0 else None
    if isinstance(val, str):
        val_clean = val.strip().replace(",", ".")
        m = re.search(r"([1-5]\.\d+)", val_clean)
        if m:
            try:
                f = float(m.group(1))
                if 1.0 <= f <= 5.0:
                    return f
            except ValueError:
                pass
        m_single = re.match(r"^([1-5])$", val_clean)
        if m_single:
            return float(m_single.group(1))
    return None


# ВОТ ТА САМАЯ ИДЕАЛЬНАЯ СИСТЕМА ПАРСИНГА ОЦЕНОК, КОТОРАЯ БЫЛА РАНЬШЕ
def _find_all_floats_by_keys(obj, target_keys: list[str]) -> list[float]:
    results = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if any(tk.lower() in k.lower() for tk in target_keys):
                val = _to_float_rating(v)
                if val is not None:
                    results.append(val)
            results.extend(_find_all_floats_by_keys(v, target_keys))
    elif isinstance(obj, list):
        for item in obj:
            results.extend(_find_all_floats_by_keys(item, target_keys))
    return results


def fetch_product_via_api(
    sku: int, cookies: dict, proxy: bool = True, pool: dict | None = None, user_agent: str | None = None
) -> dict:
    import proxy_pool as _pp
    from urllib.parse import quote
    import logging
    _log = logging.getLogger(__name__)

    url = "https://www.ozon.ru/api/entrypoint-api.bx/page/json/v2?url=" + quote(f"/product/{sku}/", safe="")
    headers = {
        "accept": "application/json",
        "accept-language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
        "referer": f"https://www.ozon.ru/product/{sku}/",
        "sec-fetch-dest": "empty",
        "sec-fetch-mode": "cors",
        "sec-fetch-site": "same-origin",
        "user-agent": user_agent or DEFAULT_USER_AGENT,
    }

    if proxy:
        resp = _pp.request_pinned("GET", url, pool, headers=headers, cookies=cookies, timeout=15)
    else:
        from curl_cffi import requests as _curl
        resp = _curl.get(url, headers=headers, cookies=cookies, impersonate="chrome120", timeout=15)

    if resp.status_code != 200:
        if resp.status_code in (401, 403, 429):
            _log.warning("%s на JSON API sku=%s pool=%s — удаляем кеш", resp.status_code, sku, pool.get("user") if pool else "None")
            try:
                COOKIE_CACHE_PATH.unlink(missing_ok=True)
            except Exception:
                pass
        raise RuntimeError(f"Ozon JSON API вернул {resp.status_code} для sku={sku}")

    return resp.json().get("widgetStates", {})


def fetch_last_review(
    sku: int, cookies: dict, proxy: bool = True, pool: dict | None = None, user_agent: str | None = None
) -> Tuple[Optional[float], Optional[str], Optional[int], Optional[float]]:
    import proxy_pool
    from urllib.parse import quote

    inner_url = (
        f"/product/{sku}/?at=46tROZRxLHP3POlEU169WEInw3Bo8UqoER51toEL0Lx"
        f"&layout_container=reviewshelfpaginator&layout_page_index=3"
        f"&sh=TtEW0SRZHw&start_page_id=85c9be3738b1cd22f4e72dc0b732367e"
    )
    url = "https://www.ozon.ru/api/entrypoint-api.bx/page/json/v2?url=" + quote(inner_url, safe="")
    headers = {
        "accept": "application/json",
        "accept-language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
        "content-type": "application/json",
        "sec-fetch-dest": "empty",
        "sec-fetch-mode": "cors",
        "sec-fetch-site": "same-origin",
        "referer": f"https://www.ozon.ru/product/{sku}/",
        "user-agent": user_agent or DEFAULT_USER_AGENT,
    }

    if proxy:
        # Для отзывов и доставки: timeout=5, attempts=1 (Fail-Fast: быстро не ответил — идем дальше)
        resp = proxy_pool.request_pinned("GET", url, pool, headers=headers, cookies=cookies, timeout=5, attempts=1)
    else:
        from curl_cffi import requests as curl_requests
        resp = curl_requests.get(url, headers=headers, cookies=cookies, impersonate="chrome120", timeout=5)
        
    if resp.status_code != 200:
        raise RuntimeError(f"Ozon вернул {resp.status_code} для отзывов sku={sku}")

    data = resp.json()
    widget_states = data.get("widgetStates") or {}
    total_count = None
    overall_rating = None

    # Идеальная рекурсивная логика поиска рейтинга в отзывах
    for k, v_raw in widget_states.items():
        if any(w in k for w in ("Review", "Rating", "Score", "Summary")):
            try:
                w_obj = json.loads(v_raw) if isinstance(v_raw, str) else v_raw
                if not isinstance(w_obj, dict): continue
                if overall_rating is None:
                    found_r = _find_all_floats_by_keys(w_obj, ["ratingvalue", "averagescore", "averagerating", "score", "rating"])
                    if found_r: overall_rating = found_r[0]
                if total_count is None:
                    for sub in [w_obj, w_obj.get("summary", {}), w_obj.get("rating", {}), w_obj.get("score", {})]:
                        if not isinstance(sub, dict): continue
                        for c_k in ("reviewsCount", "reviewCount", "totalCount", "count"):
                            c_val = sub.get(c_k)
                            if c_val is not None and str(c_val).isdigit():
                                total_count = int(c_val)
                                break
            except Exception:
                continue

    review_key = next((k for k in widget_states if k.startswith("webListReviews")), None)
    if not review_key:
        return None, None, total_count, overall_rating

    parsed = json.loads(widget_states[review_key])
    reviews = parsed.get("reviews") or []
    if not reviews:
        return None, None, total_count, overall_rating

    active_sort = next((s["value"] for s in parsed.get("sortings", []) if s.get("active")), None)
    if active_sort != "published_at_desc":
        return None, None, total_count, overall_rating

    first = reviews[0]
    rating = _to_float_rating((first.get("content") or {}).get("score"))
    ts = first.get("publishedAt")
    date_str = None
    if ts:
        from datetime import datetime as _dt
        date_str = _dt.fromtimestamp(ts).strftime("%Y-%m-%d")

    return rating, date_str, total_count, overall_rating


_RU_MONTHS = {
    "января": 1, "февраля": 2, "марта": 3, "апреля": 4, "мая": 5, "июня": 6,
    "июля": 7, "августа": 8, "сентября": 9, "октября": 10, "ноября": 11, "декабря": 12,
}


def _parse_ru_delivery_text(text: Optional[str]) -> Optional[str]:
    if not text: return None
    text_lower = text.lower()
    today = date.today()
    if "послезавтра" in text_lower: return (today + timedelta(days=2)).isoformat()
    if "завтра" in text_lower: return (today + timedelta(days=1)).isoformat()
    if "сегодня" in text_lower: return today.isoformat()

    m = re.search(r"(\d{1,2})\s+([а-яё]+)", text_lower)
    if not m: return None
    month = _RU_MONTHS.get(m.group(2))
    if not month: return None
    try:
        candidate = date(today.year, month, int(m.group(1)))
    except ValueError:
        return None
    return candidate.isoformat() if candidate >= today else date(today.year + 1, month, int(m.group(1))).isoformat()


def fetch_delivery_date(
    sku: int, cookies: dict, proxy: bool = True, pool: dict | None = None, user_agent: str | None = None
) -> Optional[str]:
    import proxy_pool
    from curl_cffi import requests as curl_requests

    url = f"https://www.ozon.ru/api/composer-api.bx/_action/v2/pdpGetButtonTexts?product_id={sku}"
    headers = {
        "accept": "application/json",
        "accept-language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
        "content-type": "application/json",
        "sec-fetch-dest": "empty",
        "sec-fetch-mode": "cors",
        "sec-fetch-site": "same-origin",
        "referer": f"https://www.ozon.ru/product/{sku}/",
        "user-agent": user_agent or DEFAULT_USER_AGENT,
    }

    if proxy:
        # Для отзывов и доставки: timeout=5, attempts=1 (Fail-Fast: быстро не ответил — идем дальше)
        resp = proxy_pool.request_pinned("GET", url, pool, headers=headers, cookies=cookies, timeout=5, attempts=1)
    else:
        from curl_cffi import requests as curl_requests
        resp = curl_requests.get(url, headers=headers, cookies=cookies, impersonate="chrome120", timeout=5)
        
    if resp.status_code != 200:
        raise RuntimeError(f"Ozon вернул {resp.status_code} для дат доставки")

    data = resp.json()
    first_button = ((data.get("data") or {}).get("firstButton")) or {}
    text = (first_button.get("toCartText") or {}).get("text") or (first_button.get("inCartText") or {}).get("text")
    return _parse_ru_delivery_text(text)


def parse_ozon_widget_states(widget_states: dict, sku: int) -> dict:
    price_state   = _extract_widget_state(widget_states, "webPrice") or {}
    sticky_state  = _extract_widget_state(widget_states, "webStickyProducts") or {}
    heading_state = _extract_widget_state(widget_states, "webProductHeading") or {}
    gallery_state = _extract_widget_state(widget_states, "webGallery") or {}

    name = heading_state.get("title") or heading_state.get("name") or sticky_state.get("name")
    image = None
    gallery_images = gallery_state.get("images") or []
    if gallery_images:
        first_img = gallery_images[0]
        if isinstance(first_img, dict):
            image = first_img.get("src") or first_img.get("url") or first_img.get("coverImageUrl")
        elif isinstance(first_img, str):
            image = first_img
    if not image:
        image = sticky_state.get("coverImageUrl")

    seller = (sticky_state.get("seller") or {}).get("name")

    rating = None
    reviews_count = None

    # Идеальная рекурсивная логика (возврат к стабильной версии)
    for cand in [
        _extract_widget_state(widget_states, "webReviewProductScore") or {},
        _extract_widget_state(widget_states, "webReviewScore") or {},
        _extract_widget_state(widget_states, "webRatingProductPage") or {},
        sticky_state,
        heading_state,
    ]:
        if not cand: continue
        if rating is None:
            found_r = _find_all_floats_by_keys(cand, ["ratingvalue", "averagescore", "averagerating", "score", "rating"])
            if found_r: rating = found_r[0]
        if reviews_count is None:
            for c_k in ("reviewsCount", "reviewCount", "totalCount", "count", "feedbacksCount"):
                c_val = cand.get(c_k)
                if c_val is not None and str(c_val).isdigit():
                    reviews_count = int(c_val)
                    break
        if rating is not None and reviews_count is not None:
            break

    if rating is None:
        all_r = _find_all_floats_by_keys(widget_states, ["ratingvalue", "averagescore", "averagerating", "score", "rating"])
        if all_r: rating = all_r[0]

    price = _parse_price_string(price_state.get("price"))
    original_price = _parse_price_string(price_state.get("originalPrice")) if price_state.get("showOriginalPrice") else None

    return {
        "article": sku,
        "marketplace": "ozon",
        "name": name,
        "seller": seller,
        "price": price,
        "original_price": original_price,
        "rating": rating,
        "reviews_count": reviews_count,
        "delivery_hours": None,
        "delivery_date": None,
        "last_review_rating": None,
        "image": image,
    }


def get_ozon_cards(
    skus: Iterable[int],
    proxy: bool = True,
    force_remint: bool = False,
    headless: bool = False,
    with_reviews: bool = False,
) -> Tuple[List[dict], List[dict]]:
    skus = list(skus)
    if not skus: return [], []

    import logging
    _log = logging.getLogger(__name__)

    try:
        cookie_data = get_valid_cookies(proxy=proxy, force_remint=force_remint, headless=headless)
    except Exception as e:
        # Та же причина и тот же фикс, что и в wb_parser.py::get_wb_cards —
        # см. комментарий там. Без этого падение минтинга куки Ozon молча
        # хоронило все SKU из партии без единой видимой ошибки.
        return [], [{"article": sku, "error": f"Не удалось получить куки Ozon: {e}"} for sku in skus]
    cookies = cookie_data.get("cookies") or {}
    pool = cookie_data.get("pool")
    user_agent = cookie_data.get("user_agent")

    cards: List[dict] = []
    errors: List[dict] = []

    for _idx, sku in enumerate(skus):
        try:
            widget_states = fetch_product_via_api(sku, cookies, proxy=proxy, pool=pool, user_agent=user_agent)
        except Exception as e:
            if "timed out" in str(e) or "curl: (28)" in str(e) or "10054" in str(e):
                time.sleep(1)
                try:
                    widget_states = fetch_product_via_api(sku, cookies, proxy=proxy, pool=pool, user_agent=user_agent)
                except Exception as e2:
                    errors.append({"article": sku, "error": str(e2)})
                    continue
            elif any(err in str(e) for err in ("401", "403", "429", "fab_")):
                try:
                    cookie_data = get_valid_cookies(proxy=proxy, force_remint=True, headless=headless)
                    cookies = cookie_data.get("cookies") or {}
                    pool = cookie_data.get("pool")
                    user_agent = cookie_data.get("user_agent")
                    widget_states = fetch_product_via_api(sku, cookies, proxy=proxy, pool=pool, user_agent=user_agent)
                except Exception as e2:
                    errors.append({"article": sku, "error": str(e2)})
                    continue
            else:
                errors.append({"article": sku, "error": str(e)})
                continue

        try:
            card = parse_ozon_widget_states(widget_states, sku)
        except Exception as e:
            errors.append({"article": sku, "error": f"Парсинг JSON API упал: {e}"})
            continue

        if not card.get("name"):
            errors.append({"article": sku, "error": "Не удалось найти данные товара в widgetStates"})
            continue

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
            future_delivery = executor.submit(fetch_delivery_date, sku, cookies, proxy, pool, user_agent)
            
            future_reviews = None
            if with_reviews:
                if card.get("reviews_count") == 0:
                    card["last_review_rating"] = None
                    card["last_review_date"] = None
                    card["review_status"] = "done"
                else:
                    future_reviews = executor.submit(fetch_last_review, sku, cookies, proxy, pool, user_agent)

            try:
                card["delivery_date"] = future_delivery.result()
                card["delivery_status"] = "done"
            except Exception as e:
                _log.warning("Эндпоинт доставки sku=%s упал: %s", sku, e)
                card["delivery_status"] = "pending"

            if future_reviews:
                try:
                    last_rating, last_date, total_count, overall_rating = future_reviews.result()
                    card["last_review_rating"] = last_rating
                    card["last_review_date"] = last_date
                    card["review_status"] = "done"
                    
                    if card["rating"] is None and overall_rating is not None:
                        card["rating"] = overall_rating
                    if card["reviews_count"] is None and total_count is not None:
                        card["reviews_count"] = total_count
                except Exception as e:
                    _log.warning("Эндпоинт отзывов sku=%s упал: %s", sku, e)
                    card["review_status"] = "pending"

        cards.append(card)

        # Пауза между артикулами ТОЛЬКО когда их несколько подряд (batch-
        # обновление / retry_new_pending_slots / "Обновить всё") — для
        # одиночной карточки (skus из одного элемента) паузы нет, не
        # тормозим обычный случай. Без паузы 10-18 Ozon-запросов подряд
        # без задержек выглядят для антибота ровно как "слишком высокая
        # частота запросов" — та самая причина блокировки, которую сам
        # proxy.market называет в своей инструкции. Джиттер (не фиксированный
        # интервал) — потому что идеально ровные паузы сами по себе тоже
        # нехарактерны для живого пользователя.
        if _idx < len(skus) - 1:
            time.sleep(random.uniform(0.6, 1.4))

    return cards, errors