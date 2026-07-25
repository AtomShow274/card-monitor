"""
Ежедневное обновление всех заполненных ячеек — и WB, и Ozon.
"""

from __future__ import annotations

import logging
from typing import Optional

from apscheduler.schedulers.background import BackgroundScheduler

import database as db
from ozon_parser import get_ozon_cards
from wb_parser import get_wb_cards

logger = logging.getLogger("scheduler")

_scheduler: Optional[BackgroundScheduler] = None


def start_scheduler(use_proxy: bool, with_reviews: bool = True, headless: bool = False) -> None:
    global _scheduler
    if _scheduler is not None:
        return

    _scheduler = BackgroundScheduler(timezone="Europe/Moscow")
    _scheduler.add_job(
        lambda: refresh_all_wb(use_proxy, with_reviews, headless),
        trigger="cron", hour=4, minute=0, id="daily_wb_refresh", replace_existing=True,
    )
    _scheduler.add_job(
        lambda: refresh_all_ozon(use_proxy, headless, with_reviews),
        trigger="cron", hour=4, minute=30, id="daily_ozon_refresh", replace_existing=True,
    )
    _scheduler.add_job(
        lambda: retry_pending_fields(use_proxy, headless),
        trigger="interval", minutes=0.5, id="retry_pending_fields", replace_existing=True,
    )
    _scheduler.add_job(
        lambda: retry_new_pending_slots(use_proxy, headless),
        trigger="interval", minutes=1, id="retry_new_pending_slots", replace_existing=True,
    )
    _scheduler.add_job(
        watchdog_chrome, trigger="interval", minutes=6, id="watchdog_chrome", replace_existing=True,
    )
    _scheduler.start()
    logger.info("Планировщик запущен (Europe/Moscow)")


def refresh_all_wb(use_proxy: bool, with_reviews: bool = True, headless: bool = False) -> None:
    slots = [s for s in db.get_all_slots() if s["article"] and s["marketplace"] == "wb"]
    if not slots: return

    article_to_slot_ids: dict[int, list[int]] = {}
    for s in slots:
        try:
            art = int(s["article"])
            article_to_slot_ids.setdefault(art, []).append(s["slot_id"])
        except (TypeError, ValueError):
            db.save_slot_error(s["slot_id"], f"Артикул {s['article']!r} не похож на число WB")

    if not article_to_slot_ids: return

    cards, errors = get_wb_cards(list(article_to_slot_ids.keys()), proxy=use_proxy, with_reviews=with_reviews, headless=headless)

    found_articles: set[int] = set()
    for card in cards:
        art = card["article"]
        found_articles.add(art)
        for slot_id in article_to_slot_ids.get(art, []):
            db.save_slot_result(slot_id, card)

    missing = {art: ids for art, ids in article_to_slot_ids.items() if art not in found_articles}
    for art, slot_ids in missing.items():
        reason = "Не удалось получить карточку"
        for err in errors:
            if err.get("article") == art or (err.get("batch") and art in err.get("batch")):
                reason = err["error"]
                break
        for slot_id in slot_ids:
            db.save_slot_refresh_failed(slot_id, reason)


def refresh_all_ozon(use_proxy: bool, headless: bool = False, with_reviews: bool = True) -> None:
    slots = [s for s in db.get_all_slots() if s["article"] and s["marketplace"] == "ozon"]
    if not slots: return

    sku_to_slot_ids: dict[int, list[int]] = {}
    for s in slots:
        try:
            sku = int(s["article"])
            sku_to_slot_ids.setdefault(sku, []).append(s["slot_id"])
        except (TypeError, ValueError):
            db.save_slot_error(s["slot_id"], f"Артикул {s['article']!r} не похож на число Ozon")

    if not sku_to_slot_ids: return

    cards, errors = get_ozon_cards(list(sku_to_slot_ids.keys()), proxy=use_proxy, headless=headless, with_reviews=with_reviews)

    found_skus: set[int] = set()
    for card in cards:
        sku = card["article"]
        found_skus.add(sku)
        for slot_id in sku_to_slot_ids.get(sku, []):
            db.save_slot_result(slot_id, card)

    missing = {sku: ids for sku, ids in sku_to_slot_ids.items() if sku not in found_skus}
    for sku, slot_ids in missing.items():
        reason = "Не удалось получить карточку"
        for err in errors:
            if err.get("article") == sku:
                reason = err["error"]
                break
        for slot_id in slot_ids:
            db.save_slot_refresh_failed(slot_id, reason)


def retry_pending_fields(use_proxy: bool, headless: bool = False) -> None:
    slots = [
        s for s in db.get_all_slots()
        if s["status"] == "ok" and s["data"] and (
            s["data"].get("review_status") == "pending" or s["data"].get("delivery_status") == "pending"
        )
    ]
    if not slots: return

    # КРИТИЧНО: Берем только первые 15 штук! Остальные подождут следующей минуты.
    # Это спасет прокси от мгновенной смерти при массовых сбоях.
    slots = slots[:5]

    wb_slots = [s for s in slots if s["marketplace"] == "wb"]
    ozon_slots = [s for s in slots if s["marketplace"] == "ozon"]

    if wb_slots:
        article_to_slot_ids: dict[int, list[int]] = {}
        for s in wb_slots:
            try:
                article_to_slot_ids.setdefault(int(s["article"]), []).append(s["slot_id"])
            except: pass
        if article_to_slot_ids:
            cards, _ = get_wb_cards(list(article_to_slot_ids.keys()), proxy=use_proxy, with_reviews=True, headless=headless)
            for card in cards:
                for slot_id in article_to_slot_ids.get(card["article"], []):
                    db.save_slot_result(slot_id, card)

    if ozon_slots:
        sku_to_slot_ids: dict[int, list[int]] = {}
        for s in ozon_slots:
            try:
                sku_to_slot_ids.setdefault(int(s["article"]), []).append(s["slot_id"])
            except: pass
        if sku_to_slot_ids:
            cards, _ = get_ozon_cards(list(sku_to_slot_ids.keys()), proxy=use_proxy, headless=headless, with_reviews=True)
            for card in cards:
                for slot_id in sku_to_slot_ids.get(card["article"], []):
                    db.save_slot_result(slot_id, card)


def retry_new_pending_slots(use_proxy: bool, headless: bool = False) -> None:
    slots = [
        s for s in db.get_all_slots()
        if s["status"] == "pending"
        and s["article"]
        and not s["data"]
        and not s["error"]
    ]
    if not slots: return

    wb_slots = [s for s in slots if s["marketplace"] == "wb"]
    ozon_slots = [s for s in slots if s["marketplace"] == "ozon"]

    if wb_slots:
        article_to_slot_ids: dict[int, list[int]] = {}
        for s in wb_slots:
            try:
                article_to_slot_ids.setdefault(int(s["article"]), []).append(s["slot_id"])
            except: pass
        if article_to_slot_ids:
            cards, errors = get_wb_cards(list(article_to_slot_ids.keys()), proxy=use_proxy, with_reviews=True, headless=headless)
            for card in cards:
                for slot_id in article_to_slot_ids.get(card["article"], []):
                    db.save_slot_result(slot_id, card)
            found = {c["article"] for c in cards}
            for art, slot_ids in article_to_slot_ids.items():
                if art not in found:
                    reason = next((e["error"] for e in errors if e.get("article") == art or (e.get("batch") and art in e.get("batch"))), "Не удалось получить карточку")
                    for slot_id in slot_ids:
                        db.save_slot_refresh_failed(slot_id, reason)

    if ozon_slots:
        sku_to_slot_ids: dict[int, list[int]] = {}
        for s in ozon_slots:
            try:
                sku_to_slot_ids.setdefault(int(s["article"]), []).append(s["slot_id"])
            except: pass
        if sku_to_slot_ids:
            cards, errors = get_ozon_cards(list(sku_to_slot_ids.keys()), proxy=use_proxy, headless=headless, with_reviews=True)
            for card in cards:
                for slot_id in sku_to_slot_ids.get(card["article"], []):
                    db.save_slot_result(slot_id, card)
            found = {c["article"] for c in cards}
            for sku, slot_ids in sku_to_slot_ids.items():
                if sku not in found:
                    reason = next((e["error"] for e in errors if e.get("article") == sku), "Не удалось получить карточку")
                    for slot_id in slot_ids:
                        db.save_slot_refresh_failed(slot_id, reason)


def watchdog_chrome() -> None:
    import subprocess
    import sys

    # НЕ убиваем Chrome, если прямо сейчас идёт легитимный минтинг токена
    # (WB) или куки (Ozon) — единственное, что вообще открывает Chrome в
    # этом проекте, это harvest_token()/harvest_ozon_cookies() под их
    # собственными _MINT_LOCK. Раньше watchdog убивал ЛЮБОЙ chrome.exe раз
    # в 6 минут без разбора — если это совпадало с активным минтингом
    # (открытие сайта занимает 7-15+ сек), минтинг обрывался на середине,
    # харвест падал с ошибкой, а карточка молча зависала в "pending"
    # (см. фикс в main.py::_refresh_slot и get_wb_cards/get_ozon_cards).
    # Неблокирующая попытка захватить лок — если не получилось, значит
    # кто-то его уже держит прямо сейчас, пропускаем этот цикл целиком.
    import wb_parser
    import ozon_parser

    got_wb_lock = wb_parser._MINT_LOCK.acquire(blocking=False)
    if got_wb_lock:
        wb_parser._MINT_LOCK.release()

    got_ozon_lock = ozon_parser._MINT_LOCK.acquire(blocking=False)
    if got_ozon_lock:
        ozon_parser._MINT_LOCK.release()

    if not got_wb_lock or not got_ozon_lock:
        logger.info("Watchdog Chrome: пропускаем цикл — прямо сейчас идёт минтинг токена/куки")
        return

    try:
        if sys.platform == "win32":
            result = subprocess.run(["tasklist", "/FI", "IMAGENAME eq chrome.exe", "/FO", "CSV", "/NH"], capture_output=True, text=True)
            if result.stdout.count("chrome.exe") > 0:
                subprocess.run(["taskkill", "/F", "/IM", "chrome.exe"], capture_output=True)
        else:
            result = subprocess.run(["pgrep", "-x", "chrome"], capture_output=True, text=True)
            if result.returncode == 0:
                subprocess.run(["pkill", "-x", "chrome"], capture_output=True)
    except Exception as e:
        logger.error("Watchdog chrome: ошибка при проверке: %s", e)