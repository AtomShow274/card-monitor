"""
Общий пул мобильных прокси с автоматическим переключением (failover).
...
ТЕКУЩИЙ ПРОВАЙДЕР — LTE.Center (или любой другой). 
Формат: общий user/password на весь аккаунт, а конкретное
устройство выбирается через свой уникальный host:port.
...
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import List

# ВНИМАНИЕ ПОЛЬЗОВАТЕЛЮ: 
# Вставьте данные ваших купленных прокси в словарь ниже.
# Если у вас несколько устройств (портов), просто скопируйте 
# строчку и добавьте новые порты в этот список.
_DEFAULT_POOLS = [
    {
        "host": "<ВСТАВЬТЕ_АДРЕС_СЕРВЕРА_ПРОКСИ>",   # например: msk-2.lte-center.ru
        "port": 0000,                                # например: 1141
        "user": "<ВСТАВЬТЕ_ЛОГИН_ОТ_ПРОКСИ>",        # ваш логин
        "password": "<ВСТАВЬТЕ_ПАРОЛЬ_ОТ_ПРОКСИ>"    # ваш пароль
    },
]

STATE_PATH = Path(__file__).parent / "proxy_pool_state.json"

def _load_pools() -> List[dict]:
    raw = os.getenv("PROXY_POOLS_JSON")
    if raw:
        try:
            pools = json.loads(raw)
            if isinstance(pools, list) and pools:
                return pools
        except json.JSONDecodeError:
            pass
    return _DEFAULT_POOLS

POOLS: List[dict] = _load_pools()


# ---------------------------------------------------------------------------
# Session-domain pinning — все поддомены одного сайта используют одно
# устройство прокси. Это критично для антибот-защиты Ozon: браузер во время
# минтинга открывает ДЕСЯТКИ параллельных соединений к CDN-поддоменам
# (xapi.ozon.ru, ir.ozone.ru, cdn1.ozonusercontent.com...). Без этой логики
# каждый поддомен мог попасть на РАЗНОЕ устройство пула → Ozon видел один
# браузер с множеством разных IP-адресов → помечал сессию как прокси/бот →
# куки "отравлялись" и любой последующий запрос с ними получал 403,
# даже если само устройство и куки были технически корректными.
# ---------------------------------------------------------------------------

_OZON_SESSION_HOST = "www.ozon.ru"
_WB_SESSION_HOST = "www.wildberries.ru"

_OZON_SUFFIXES = ("ozon.ru", "ozone.ru", "ozonusercontent.com")
_WB_SUFFIXES = (
    "wildberries.ru", "wb.ru", "wbbasket.ru",
    "wbcontent.net", "geobasket.ru",
)


def _session_domain(host: str) -> str:
    """
    Возвращает "канонический" хост для per-host пиннинга.
    Все поддомены одного маркетплейса (CDN, API, картинки) → один ключ.
    """
    h = host.lower().lstrip(".")
    if any(h == d or h.endswith("." + d) for d in _OZON_SUFFIXES):
        return _OZON_SESSION_HOST
    if any(h == d or h.endswith("." + d) for d in _WB_SUFFIXES):
        return _WB_SESSION_HOST
    return h


def _load_state() -> dict:
    if not STATE_PATH.exists():
        return {}
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_state(state: dict) -> None:
    try:
        STATE_PATH.write_text(json.dumps(state), encoding="utf-8")
    except Exception:
        pass  # сохранение состояния не критично — при сбое просто начнём со старта списка


def get_pool_order(host: str | None = None) -> List[dict]:
    """
    Список пулов в порядке перебора, начиная с того, что сработал последним
    (если известно). Не уникальный объект — POOLS переиспользуется, чтобы
    mark_pool_good() могла найти исходный индекс через .index().

    host — КРИТИЧНО для сессий с куками (см. mark_pool_good). Если не
    передан — используется общий "глобальный последний рабочий" указатель,
    который относится к ЛЮБОМУ хосту подряд (годится для разовых проверок
    доступности, но НЕ для подбора пула под уже выданные куки конкретного
    сайта — см. предупреждение ниже).

    Все поддомены одного маркетплейса (CDN, API, картинки) ищут одно
    и то же канонически закреплённое устройство через _session_domain().
    """
    state = _load_state()
    if host:
        canonical = _session_domain(host)
        by_host = state.get("last_good_by_host", {})
        last_good_index = by_host.get(canonical)
    else:
        last_good_index = state.get("last_good_index")
    if not isinstance(last_good_index, int) or not (0 <= last_good_index < len(POOLS)):
        last_good_index = 0
    return POOLS[last_good_index:] + POOLS[:last_good_index]


def mark_pool_good(pool: dict, host: str | None = None) -> None:
    """
    Запоминает на диск индекс сработавшего пула.

    host — все поддомены одного маркетплейса сохраняются под одним
    каноническим ключом (_session_domain). Это значит успех CDN-
    соединения (ir.ozone.ru) обновляет ТУ ЖЕ запись, что и основной
    домен (www.ozon.ru) — CDN не может "перебить" канонический выбор
    своим другим устройством (т.к. они разрешаются к тому же ключу).
    """
    try:
        idx = POOLS.index(pool)
    except ValueError:
        return
    state = _load_state()
    state["last_good_index"] = idx
    state["marked_at"] = time.time()
    if host:
        canonical = _session_domain(host)
        by_host = state.get("last_good_by_host", {})
        by_host[canonical] = idx
        state["last_good_by_host"] = by_host
    _save_state(state)


def build_proxy_url(pool: dict) -> str:
    return f"http://{pool['user']}:{pool['password']}@{pool['host']}:{pool['port']}"


def build_proxies_dict(pool: dict) -> dict:
    url = build_proxy_url(pool)
    return {"http": url, "https": url}


def resolve_pool(pinned: dict | None) -> dict | None:
    """
    Для прямых запросов с уже выданными куками/токеном — НЕ перебор, один
    конкретный пул. pinned обычно приходит из token_data["pool"]/
    cookie_data["pool"] (записан при минтинге, см. harvest_token() /
    harvest_ozon_cookies()). Если его нет (устаревший кеш с диска без
    этого поля, или редкий гонка) — берём текущий "последний рабочий" как
    разумную лучшую догадку; если он не подойдёт, обычный механизм
    retry+force_remint на уровне get_wb_cards()/get_ozon_cards() сам всё
    починит при следующей попытке, зафиксировав уже верный пул.
    """
    if pinned:
        return pinned
    order = get_pool_order()
    return order[0] if order else None


def request_pinned(
    method: str, url: str, pinned: dict | None, *, attempts: int = 3, timeout: int = 15,
    fallback_host: str | None = None, **kwargs,
):
    """
    Один запрос на ЗАФИКСИРОВАННОМ пуле (см. resolve_pool) — НЕ перебор
    устройств, в отличие от request_with_failover (переключать устройство
    для запроса с уже выданными куками опасно — см. предупреждение там).
    Несколько попыток (по умолчанию 3, пауза 2с/4с) НА ОДНОМ И ТОМ ЖЕ
    устройстве — для коротких сетевых сбоев. Наблюдали на практике:
    feedback-эндпоинт WB и delivery/reviews у Ozon иногда отвечают не с
    первого раза даже на исправном устройстве (один и тот же IP то
    отвечает, то нет за секунды) — здесь это переживается без смены IP.

    fallback_host — УЗКИЙ, явный последний резерв: если ВСЕ попытки на
    зафиксированном устройстве исчерпаны, делается ОДНА дополнительная
    попытка через другое устройство (с отдельным, независимым host-scoped
    state — см. mark_pool_good). Передавайте это ТОЛЬКО для эндпоинтов, на
    которых на практике НИКОГДА не наблюдалось антибот-отказа (HTML
    challenge/403 с явным блоком) — только сетевые таймауты. Это значит,
    что смена устройства тут не похожа на риск рассинхрона IP с куками
    (как было у Ozon — см. предупреждение про IP-привязку), а похожа на
    обычную сетевую недоступность КОНКРЕТНО этого поддомена с КОНКРЕТНО
    этого устройства в этот момент. Если есть малейшее сомнение —
    оставляйте None (это безопасный дефолт).

    kwargs прокидываются в curl_cffi как есть (headers, cookies, json,
    params, impersonate и т.п.).
    """
    from curl_cffi import requests as curl_requests
    from curl_cffi.requests.exceptions import RequestException

    pool = resolve_pool(pinned)
    proxies = build_proxies_dict(pool) if pool else None

    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            return curl_requests.request(
                method, url, proxies=proxies, timeout=timeout, impersonate="chrome120", **kwargs,
            )
        except RequestException as e:
            last_error = e
            if attempt < attempts:
                time.sleep(2 * attempt)

    if fallback_host:
        fallback_order = get_pool_order(host=fallback_host)
        # Пропускаем устройство, которое уже доказанно не работает прямо
        # сейчас — нет смысла пробовать его снова третьим лишним разом.
        fallback_candidates = [p for p in fallback_order if p != pool] or fallback_order
        if fallback_candidates:
            fallback_pool = fallback_candidates[0]
            try:
                resp = curl_requests.request(
                    method, url, proxies=build_proxies_dict(fallback_pool),
                    timeout=timeout, impersonate="chrome120", **kwargs,
                )
                # Запоминаем отдельно, НЕ трогая основной пиннинг сессии
                # (тот, что привязан к домену минтинга) — это узкий
                # "знаем, что хорошо отвечает именно на этот поддомен".
                mark_pool_good(fallback_pool, host=fallback_host)
                return resp
            except RequestException as e:
                last_error = e

    raise last_error


def find_ozon_compatible_pool(timeout: float = 10.0) -> dict | None:
    """
    Параллельно проверяет ВСЕ пулы на полную доступность Ozon-хостов.
    Устройство проходит ТОЛЬКО если curl_cffi получает HTTP-ответ
    (любой статус) со ВСЕХ трёх хостов без RequestException.

    RequestException = WinError 10054 (Ozon закрыл TCP-соединение) или
    таймаут — устройство "грязное", отфильтровывается.

    Прошлая версия проверяла только www.ozon.ru корень. Устройство
    проходило, но потом оказывалось заблокированным на xapi.ozon.ru /
    ir.ozone.ru → Chrome собирал куки из "рваной" сессии (часть
    CDN/API-запросов обрывалась WinError 10054) → Ozon помечал сессию
    как подозрительную → 403 на любой последующий запрос с этими куками.
    """
    from curl_cffi import requests as curl_requests
    from curl_cffi.requests.exceptions import RequestException
    import threading

    # Три хоста: основной сайт + API + CDN картинок.
    # Устройство должно достучаться до ВСЕХ трёх без TCP-ошибок.
    CHECK_URLS = [
        ("https://www.ozon.ru/", 6.0),
        ("https://xapi.ozon.ru/", 4.0),
        ("https://ir.ozone.ru/", 4.0),
    ]

    winner: dict | None = None
    found = threading.Event()
    lock = threading.Lock()

    def _check(pool: dict) -> None:
        nonlocal winner
        if found.is_set():
            return
        proxies = build_proxies_dict(pool)
        for url, t in CHECK_URLS:
            try:
                curl_requests.get(
                    url, proxies=proxies, impersonate="chrome120", timeout=t,
                )
                # Любой HTTP ответ = TCP-уровень работает
            except RequestException:
                # TCP-reset или таймаут = устройство заблокировано на этом хосте
                return
            if found.is_set():
                return
        with lock:
            if not found.is_set():
                winner = pool
                found.set()

    threads = [threading.Thread(target=_check, args=(p,), daemon=True) for p in POOLS]
    for t in threads:
        t.start()
    found.wait(timeout=timeout + 3)

    if winner:
        mark_pool_good(winner, host=_OZON_SESSION_HOST)
    return winner


def find_fastest_pool(timeout: float = 4.0) -> dict | None:
    """
    Параллельно проверяет ВСЕ пулы и возвращает первый ответивший.
    Намного быстрее последовательного перебора когда много пулов "мертвы":
    вместо N × timeout секунд ожидания — максимум 1 × timeout.

    Используется перед минтингом (Chrome) чтобы не тратить время на
    перебор мёртвых устройств по одному. Для запросов с уже выданными
    куками это НЕ подходит — там нужен конкретный зафиксированный пул
    (см. resolve_pool / request_pinned).
    """
    import socket
    import threading

    winner: dict | None = None
    found = threading.Event()
    lock = threading.Lock()

    def _check(pool: dict) -> None:
        nonlocal winner
        if found.is_set():
            return
        try:
            s = socket.create_connection((pool["host"], pool["port"]), timeout=timeout)
            s.close()
        except OSError:
            return
        with lock:
            if not found.is_set():
                winner = pool
                found.set()

    threads = [threading.Thread(target=_check, args=(p,), daemon=True) for p in POOLS]
    for t in threads:
        t.start()
    found.wait(timeout=timeout + 1)

    if winner:
        mark_pool_good(winner)
    return winner


def request_with_failover(method: str, url: str, attempt_timeout: float = 15.0, **kwargs):
    """
    ⚠️ НЕ используйте эту функцию для запросов с куками/токеном, выданными
    антибот-системой (WB, Ozon) — именно так уже сломался Ozon один раз:
    куки минтятся на IP одного устройства, а независимый перебор пулов
    здесь может отправить запрос через ДРУГОЕ устройство (другой IP) —
    антибот видит несовпадение и отклоняет. Для таких запросов нужен
    конкретный, зафиксированный при минтинге пул — см. resolve_pool() и
    то, как его используют fetch_cards_batch()/fetch_feedback_summary() в
    wb_parser.py и аналогичные функции в ozon_parser.py.

    Эта функция годится только для запросов БЕЗ куки-сессии, которым
    важна сама доступность (любой живой IP подойдёт) — например, простая
    проверка "что вообще отвечает прямо сейчас".

    Делает один HTTP-запрос (curl_cffi), перебирая пулы прокси по очереди
    (начиная с последнего сработавшего), пока один из них не ответит. При
    успехе — запоминает этот пул как рабочий для следующих вызовов (любым
    процессом, не только текущим).

    kwargs прокидываются как есть в curl_cffi (headers, cookies, params,
    json, impersonate и т.п.) — proxies и timeout сюда передавать не нужно,
    они выставляются этой функцией.

    Останавливается на первой СЕТЕВОЙ ошибке (таймаут/обрыв/не достучаться
    до прокси) — это и есть единственный сигнал "пул не годится". HTTP-
    статус вроде 403/404 НЕ считается поводом менять пул — это ответ от
    самого WB/Ozon, смена устройства тут не поможет и не должна тратить
    время на бесполезный перебор; такие случаи возвращаются как обычный
    Response с этим статусом, разбор — на стороне вызывающего кода.
    """
    from curl_cffi import requests as curl_requests
    from curl_cffi.requests.exceptions import RequestException

    pool_order = get_pool_order()
    last_error: Exception | None = None

    for pool in pool_order:
        try:
            resp = curl_requests.request(
                method, url, proxies=build_proxies_dict(pool),
                timeout=attempt_timeout, **kwargs,
            )
            mark_pool_good(pool)
            return resp
        except RequestException as e:
            last_error = e
            continue

    raise RuntimeError(
        f"Все {len(pool_order)} пул(ов) прокси не ответили на {url}. "
        f"Последняя ошибка: {last_error}"
    )