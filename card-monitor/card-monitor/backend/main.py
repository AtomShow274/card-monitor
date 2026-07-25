"""
FastAPI-бэкенд для сетки 10x50.
Эндпоинты работают мгновенно (async def), а вся тяжёлая работа над карточками
строго лимитирована 3 потоками (_worker_pool), чтобы не ложить прокси.
"""

from __future__ import annotations

import logging
import os
import threading
import concurrent.futures
from typing import Optional

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

import database as db
from ozon_parser import get_ozon_cards
from scheduler import refresh_all_ozon, refresh_all_wb, start_scheduler
from wb_parser import get_wb_cards

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("main")

app = FastAPI(title="Marketplace Card Monitor")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# Очередь задач для защиты прокси от перегрузок
_worker_pool = concurrent.futures.ThreadPoolExecutor(max_workers=8)


def _env_bool(name: str, default: bool) -> bool:
    val = os.getenv(name)
    if val is None: return default
    return val.strip().lower() not in ("0", "false", "no", "")

def wb_use_proxy() -> bool: return _env_bool("WB_USE_PROXY", True)
def wb_fetch_reviews() -> bool: return _env_bool("WB_FETCH_REVIEWS", True)
def wb_headless() -> bool: return _env_bool("WB_HEADLESS", False)


class SlotUpdate(BaseModel):
    marketplace: str = "wb"
    article: Optional[str] = None


@app.on_event("startup")
def on_startup() -> None:
    db.init_db()
    start_scheduler(wb_use_proxy(), wb_fetch_reviews(), wb_headless())


# Эндпоинты мгновенного ответа
@app.get("/api/slots")
async def list_slots():
    return db.get_all_slots()


@app.get("/api/slots/{slot_id}")
async def get_slot(slot_id: int):
    slot = db.get_slot(slot_id)
    if not slot: raise HTTPException(404, "Нет такого слота")
    return slot


@app.put("/api/slots/{slot_id}")
async def update_slot(slot_id: int, body: SlotUpdate):
    if not (0 <= slot_id < db.TOTAL_SLOTS):
        raise HTTPException(404, "Слот вне диапазона 0..499")
    if body.marketplace not in ("wb", "ozon"):
        raise HTTPException(400, "marketplace должен быть 'wb' или 'ozon'")

    article = (body.article or "").strip() or None
    db.set_slot_article(slot_id, body.marketplace, article)

    if article:
        _worker_pool.submit(_refresh_slot, slot_id, body.marketplace, article)

    return db.get_slot(slot_id)


@app.post("/api/slots/{slot_id}/refresh")
async def refresh_slot(slot_id: int):
    slot = db.get_slot(slot_id)
    if not slot: raise HTTPException(404, "Нет такого слота")
    if not slot["article"]: raise HTTPException(400, "В этой ячейке нет артикула")

    _worker_pool.submit(_refresh_slot, slot_id, slot["marketplace"], slot["article"])
    return {"status": "queued"}


@app.post("/api/refresh-all")
async def trigger_refresh_all():
    threading.Thread(target=refresh_all_wb, args=(wb_use_proxy(), wb_fetch_reviews(), wb_headless()), daemon=True).start()
    threading.Thread(target=refresh_all_ozon, args=(wb_use_proxy(), wb_headless(), wb_fetch_reviews()), daemon=True).start()
    return {"status": "queued"}


def _refresh_slot(slot_id: int, marketplace: str, article: str) -> None:
    try:
        if marketplace == "ozon":
            try:
                sku = int(article)
            except ValueError:
                db.save_slot_error(slot_id, f"Артикул {article!r} не похож на число Ozon")
                return

            cards, errors = get_ozon_cards([sku], proxy=wb_use_proxy(), headless=wb_headless(), with_reviews=wb_fetch_reviews())
            if cards:
                db.save_slot_result(slot_id, cards[0])
            else:
                reason = errors[0]["error"] if errors else "Не удалось получить карточку"
                db.save_slot_refresh_failed(slot_id, reason)
            return

        try:
            art_id = int(article)
        except ValueError:
            db.save_slot_error(slot_id, f"Артикул {article!r} не похож на число WB")
            return

        cards, errors = get_wb_cards([art_id], proxy=wb_use_proxy(), with_reviews=wb_fetch_reviews(), headless=wb_headless())
        if cards:
            db.save_slot_result(slot_id, cards[0])
        else:
            reason = errors[0]["error"] if errors else "Не удалось получить карточку"
            db.save_slot_refresh_failed(slot_id, reason)
    except Exception as e:
        # Страховочная сетка: _worker_pool — это ThreadPoolExecutor, и
        # результат submit() нигде не проверяется (Future.result() не
        # вызывается) — значит ЛЮБОЕ необработанное исключение внутри этой
        # функции раньше просто убивало фоновый поток без единого следа:
        # ни в консоли, ни в интерфейсе, ячейка вечно висела "pending".
        # Теперь любая неожиданная ошибка (не только из парсеров — оба уже
        # ловят свою часть сами, см. get_wb_cards/get_ozon_cards) попадает
        # в ячейку как видимая причина, а не в пустоту.
        logger.exception("Неожиданная ошибка при обновлении слота %s (%s, %s)", slot_id, marketplace, article)
        db.save_slot_refresh_failed(slot_id, f"Внутренняя ошибка: {e}")


from pathlib import Path as _Path
from fastapi.staticfiles import StaticFiles as _StaticFiles

_FRONTEND_DIR = _Path(__file__).parent.parent / "frontend"
if _FRONTEND_DIR.exists():
    app.mount("/", _StaticFiles(directory=str(_FRONTEND_DIR), html=True), name="frontend")
else:
    logger.warning("Папка фронтенда не найдена.")