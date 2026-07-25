"""
Модели данных карточки Wildberries — под РЕАЛЬНУЮ структуру эндпоинта
https://www.wildberries.ru/__internal/u-card/cards/v4/detail,
подтверждённую живым ответом (не под старую гипотезу card.wb.ru/v1).

Главное отличие от исходной модели, с которой стартовали:
  - salePriceU на верхнем уровне НЕ существует. Цена лежит во
    products[].sizes[0].price.{basic, product} (в копейках).
    "basic" — цена до скидки, "product" — итоговая цена покупателя.
  - rating (int) — округлённое значение для отображения звёзд;
    reviewRating / nmReviewRating (float) — точный рейтинг, который
    реально показывают покупателю рядом со звездой. Используем его.
  - time1/time2 (часы) — это и есть та самая "дата доставки": сумма
    time1+time2 совпадает с deliveryHours, который WB показывает в
    каталоге. Без выдуманных данных — посчитано из реального ответа.
"""

from __future__ import annotations

from typing import List, Optional

from pydantic import BaseModel, Field


class SizePrice(BaseModel):
    basic: int      # цена до скидки, в копейках
    product: int    # итоговая цена покупателя, в копейках
    logistics: int = 0
    return_: int = Field(0, alias="return")
    cashback: int = 0

    @property
    def basic_rub(self) -> float:
        return self.basic / 100

    @property
    def product_rub(self) -> float:
        return self.product / 100


class Stock(BaseModel):
    wh: int
    qty: int
    time1: Optional[int] = None
    time2: Optional[int] = None


class Size(BaseModel):
    name: str
    optionId: int
    price: Optional[SizePrice] = None  # у размеров без остатков (stocks: []) WB не присылает price вообще
    time1: Optional[int] = None
    time2: Optional[int] = None
    stocks: List[Stock] = Field(default_factory=list)


class Item(BaseModel):
    id: int
    root: int
    name: str
    pics: int
    supplier: Optional[str] = None    # магазин-продавец, как на витрине WB
    rating: int                       # округлённое значение под звёзды
    reviewRating: float               # точный рейтинг, как видит покупатель
    nmReviewRating: Optional[float] = None
    feedbacks: int
    nmFeedbacks: Optional[int] = None
    totalQuantity: int = 0
    time1: Optional[int] = None       # часы до отгрузки (быстрейший склад)
    time2: Optional[int] = None       # часы в пути после отгрузки
    sizes: List[Size] = Field(default_factory=list)

    @property
    def best_size(self) -> Optional[Size]:
        # Берём первый размер, у которого реально есть price (т.е. он в
        # наличии хоть на одном складе) — а не слепо sizes[0], который
        # может оказаться раскупленным размером без price вообще.
        for size in self.sizes:
            if size.price is not None:
                return size
        return self.sizes[0] if self.sizes else None

    @property
    def price_rub(self) -> Optional[float]:
        size = self.best_size
        return size.price.product_rub if size and size.price else None

    @property
    def basic_price_rub(self) -> Optional[float]:
        size = self.best_size
        return size.price.basic_rub if size and size.price else None

    @property
    def delivery_hours(self) -> Optional[int]:
        if self.time1 is None or self.time2 is None:
            return None
        return self.time1 + self.time2


class ItemsData(BaseModel):
    products: List[Item]


def get_image_url(product_id: int) -> str:
    """
    Формула картинки CDN. Таблица диапазонов взята из реального
    cdn-config-v2 (mediabasket_route_map), который мы сами захватили из
    localStorage в этом же проекте — не угадана, а списана с живых данных
    WB. Домен сейчас именно wbbasket.ru (не wb.ru — на старом домене 404).

    Путь подтверждён живым запросом: /images/big/1.webp — папка "big" даёт
    полноразмерное фото 900x1200 (WB перешёл на .webp везде, не .jpg).
    Если нужны конкретные фиксированные размеры — есть варианты вида
    /images/c246x328/1.webp, /images/c516x688/1.webp (тоже подтверждены
    живыми запросами), но для карточки товара обычно нужен максимальный.

    Тем не менее это статичная копия таблицы диапазонов на момент написания:
    если WB в будущем перераспределит бакеты — придётся обновить вручную
    (или дёргать cdn-config-v2 динамически, что надёжнее, но дороже).
    """
    vol = product_id // 100000
    basket_ranges = [
        (143, "01"), (287, "02"), (431, "03"), (719, "04"), (1007, "05"),
        (1061, "06"), (1115, "07"), (1169, "08"), (1313, "09"), (1601, "10"),
        (1655, "11"), (1919, "12"), (2045, "13"), (2189, "14"), (2405, "15"),
        (2621, "16"), (2837, "17"), (3053, "18"), (3269, "19"), (3485, "20"),
        (3701, "21"), (3917, "22"), (4133, "23"), (4349, "24"), (4565, "25"),
        (4877, "26"), (5189, "27"), (5501, "28"), (5813, "29"), (6125, "30"),
        (6437, "31"), (6749, "32"), (7061, "33"), (7373, "34"), (7685, "35"),
        (7997, "36"), (8309, "37"), (8741, "38"), (9173, "39"), (9605, "40"),
        (10373, "41"), (11141, "42"), (11909, "43"), (12677, "44"), (13445, "45"),
        (14213, "46"),
    ]
    basket = "46"  # фоллбэк на последний известный бакет, не на придуманный "16"
    for upper_bound, basket_value in basket_ranges:
        if vol <= upper_bound:
            basket = basket_value
            break
    return (
        f"https://basket-{basket}.wbbasket.ru/vol{vol}/part{product_id // 1000}"
        f"/{product_id}/images/big/1.webp"
    )
