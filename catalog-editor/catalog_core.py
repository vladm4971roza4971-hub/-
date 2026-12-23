# -*- coding: utf-8 -*-
"""Ядро автономного редактора каталога «Канская колбаса».

Модуль без GUI:
  * рабочая папка (catalog.json, products/, export/, settings.json);
  * транслитерация русских имён файлов в латиницу (slug);
  * конвертация фото в webp с ресайзом;
  * генерация products.js в формате сайта;
  * экспорт (products.js + assets/img/products/*.webp).
"""

from __future__ import annotations

import copy
import json
import re
import shutil
import unicodedata
from pathlib import Path

# ---------------------------------------------------------------------------
# Константы
# ---------------------------------------------------------------------------

CATALOG_FILENAME = "catalog.json"
SETTINGS_FILENAME = "settings.json"
PRODUCTS_DIRNAME = "products"
EXPORT_DIRNAME = "export"
BACKUP_SUFFIX = ".bak"

# Путь до картинки, который попадает в products.js
SITE_IMAGE_PREFIX = "assets/img/products/"

DEFAULT_SETTINGS = {"max_width": 1200, "quality": 80}

SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")

JS_HEADER = (
    "/* =========================================================\n"
    "   КАТАЛОГ ПРОДУКЦИИ «КАНСКИЕ КОЛБАСЫ»\n"
    "   ========================================================= */\n"
    "\n"
)

# ---------------------------------------------------------------------------
# Транслитерация
# ---------------------------------------------------------------------------

_RU_TO_LAT = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "h", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
}


def translit_slug(text: str) -> str:
    """Русское имя файла → латинский slug строчными.

    «Краковская.jpg» → «krakovskaya»; всё не-буквенное → дефис.
    """
    text = unicodedata.normalize("NFC", (text or "").strip().lower())
    out: list[str] = []
    for ch in text:
        if ch in _RU_TO_LAT:
            out.append(_RU_TO_LAT[ch])
        elif ch.isascii() and ch.isalnum():
            out.append(ch)
        else:
            out.append("-")
    slug = re.sub(r"-+", "-", "".join(out)).strip("-")
    return slug


def validate_slug(slug: str) -> str:
    """Проверка slug; возвращает нормализованный или ValueError."""
    slug = (slug or "").strip().lower()
    if not SLUG_RE.match(slug):
        raise ValueError(
            "Имя файла: разрешены только строчные латинские буквы, цифры "
            "и дефисы (например: krakow, pork-brisket)."
        )
    return slug


def validate_product(name: str, description: str, slug: str) -> tuple[str, str, str]:
    name = (name or "").strip()
    description = (description or "").strip()
    if not name:
        raise ValueError("Название товара обязательно.")
    if not description:
        raise ValueError("Описание товара обязательно.")
    slug = validate_slug(slug)
    return name, description, slug


# ---------------------------------------------------------------------------
# Пакетная замена фото: сопоставление имён файлов с товарами
# ---------------------------------------------------------------------------

def normalize_name(text: str) -> str:
    """Нормализация имени для сравнения: нижний регистр, ё→е, прочее → пробел."""
    text = (text or "").strip().lower().replace("ё", "е")
    text = re.sub(r"[^0-9a-zа-я]+", " ", text)
    return " ".join(text.split())


def match_source_base(base: str, products: list) -> list[str]:
    """Кандидаты-товары для имени исходного файла (без расширения).

    1) транслит имени совпадает со слагом товара;
    2) нормализованное имя файла == нормализованное название товара;
    3) по наборам слов (порядок не важен), название ≥6 символов:
       равенство наборов → точное совпадение перестановкой;
       полное название ⊆ имени файла → файл целиком про товар;
       имя файла ⊆ названия → файл — фрагмент названия.

    Возвращает список slug-кандидатов: ровно один — автосопоставление,
    больше одного или ни одного — выбор за пользователем в предпросмотре.
    """
    norm = normalize_name(base)
    if not norm:
        return []
    slug_guess = translit_slug(base)
    exact: list[str] = []
    for p in products:
        slug = p.get("slug") or ""
        if not slug:
            continue
        if slug == slug_guess or normalize_name(p.get("name") or "") == norm:
            if slug not in exact:
                exact.append(slug)
    if exact:
        return exact
    # Шаг 3: по наборам слов (порядок не важен). Уровни приоритета;
    # несколько кандидатов на уровне — выбор за пользователем.
    file_tokens = set(norm.split())
    if not file_tokens:
        return []
    equal: list[str] = []       # наборы слов совпали (перестановка)
    contains: list[str] = []    # полное название содержится в имени файла
    fragment: list[str] = []    # имя файла — фрагмент названия
    for p in products:
        slug = p.get("slug") or ""
        pname = normalize_name(p.get("name") or "")
        if not slug or len(pname) < 6:
            continue
        ptokens = set(pname.split())
        if not ptokens:
            continue
        if ptokens == file_tokens:
            equal.append(slug)
        elif ptokens < file_tokens:
            contains.append(slug)
        elif file_tokens < ptokens:
            fragment.append(slug)
    return equal or contains or fragment or []


def format_file_size(nbytes: int) -> str:
    """Вес файла для подписи под превью: «0.42 МБ» / «430 КБ».

    МБ — начиная с 100 КБ (обычные фото), мельче — килобайты.
    """
    if nbytes >= 100 * 1024:
        return f"{nbytes / (1024 * 1024):.2f} МБ"
    return f"{max(1, round(nbytes / 1024))} КБ"


def make_square_image(src: str | Path, dst: str | Path, side: int,
                      quality: int) -> None:
    """Фото → квадрат side×side БЕЗ обрезки: вписать целиком (только
    уменьшение, без увеличения), прозрачные поля по краям — тема сайта
    переключается, залитый белым край сразу виден.
    """
    from PIL import Image, ImageOps

    with Image.open(src) as im:
        im = ImageOps.exif_transpose(im)
        im = im.convert("RGBA")
        # уменьшаем, только если не влезает (мелкие не размываем)
        if im.width > side or im.height > side:
            scale = side / max(im.width, im.height)
            new_w = max(1, round(im.width * scale))
            new_h = max(1, round(im.height * scale))
            im = im.resize((new_w, new_h), Image.LANCZOS)
        canvas = Image.new("RGBA", (side, side), (0, 0, 0, 0))
        canvas.paste(
            im, ((side - im.width) // 2, (side - im.height) // 2))
        Path(dst).parent.mkdir(parents=True, exist_ok=True)
        canvas.save(dst, "WEBP", quality=quality,
                    alpha_quality=100, method=6)


# ---------------------------------------------------------------------------
# Генерация products.js
# ---------------------------------------------------------------------------

def _dump_js(value, indent: int = 0) -> str:
    """Сериализация в литерал JS (ключи без кавычек — как на сайте)."""
    pad_inner = "  " * (indent + 1)
    if isinstance(value, dict):
        parts = [
            f"{pad_inner}{key}: {_dump_js(val, indent + 1)}"
            for key, val in value.items()
            if val is not None
        ]
        if not parts:
            return "{}"
        return "{\n" + ",\n".join(parts) + "\n" + "  " * indent + "}"
    if isinstance(value, list):
        if not value:
            return "[]"
        parts = [f"{pad_inner}{_dump_js(item, indent + 1)}" for item in value]
        return "[\n" + ",\n".join(parts) + "\n" + "  " * indent + "]"
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    return str(value)


def _export_view(catalog: dict) -> list[dict]:
    """Внутреннее представление → вид, который пишется в products.js."""
    categories = []
    for cat in catalog["categories"]:
        products = []
        for prod in cat["products"]:
            item = {
                "name": prod["name"],
                "description": prod["description"],
                "image": SITE_IMAGE_PREFIX + prod["slug"] + ".webp",
            }
            if prod.get("badge"):
                item["badge"] = prod["badge"]
            products.append(item)
        categories.append({
            "id": cat["id"],
            "title": cat["title"],
            "short": cat["short"],
            "icon": cat["icon"],
            "description": cat["description"],
            "products": products,
        })
    return categories


def generate_products_js(catalog: dict) -> str:
    """Полный текст products.js для сайта."""
    return JS_HEADER + "window.CATALOG = " + _dump_js(_export_view(catalog)) + ";\n"


# ---------------------------------------------------------------------------
# Начальные данные (как на сайте)
# ---------------------------------------------------------------------------

SEED_CATEGORIES = [
    {
        "id": "boiled",
        "title": "Варёные колбасы",
        "short": "Варёные",
        "icon": "assets/img/icon-boiled.webp",
        "description": "Нежные варёные колбасы по классическим рецептурам — для бутербродов, завтраков и праздничного стола.",
        "products": [
            {"name": "Колбаса вареная докторская",
             "description": "Классическая варёная колбаса по ГОСТу.",
             "slug": "boileddoctorssausage", "badge": "Хит"},
            {"name": "Колбаса вареная докторская в синюге",
             "description": "Докторская колбаса в натуральной оболочке (синюге).",
             "slug": "boileddoctorssausageinabluecasing"},
            {"name": "Ливерная печеночная",
             "description": "Нежная ливерная колбаса с печенью.",
             "slug": "liverpate"},
            {"name": "Кровяная",
             "description": "Сытная домашняя кровяная колбаса.",
             "slug": "bloody"},
            {"name": "Кремлевская",
             "description": "Варёная колбаса премиум-класса.",
             "slug": "kremlin"},
        ],
    },
    {
        "id": "half-smoked",
        "title": "Полукопчёные колбасы",
        "short": "Полукопчёные",
        "icon": "assets/img/icon-half.webp",
        "description": "Ароматные полукопчёные колбасы с насыщенным вкусом и лёгкой дымной ноткой.",
        "products": [
            {"name": "Краковская",
             "description": "Плотная полукопчёная колбаса с насыщенным пряным вкусом.",
             "slug": "krakow", "badge": "Хит"},
            {"name": "Колбаса ВК чесночная",
             "description": "Варено-копчёная колбаса с аппетитным чесночным ароматом.",
             "slug": "garlicsausagevk"},
            {"name": "Колбаса ВК Балыковая",
             "description": "Варено-копчёная колбаса из отборного мяса.",
             "slug": "balykovayavksausage"},
            {"name": "Колбаса ВК Армавирская",
             "description": "Варено-копчёная колбаса с ярким вкусом специй.",
             "slug": "vkarmavirskayasausage"},
            {"name": "Колбаса ВК Абсолют",
             "description": "Варено-копчёная колбаса высшего сорта.",
             "slug": "vkabsolutesausage"},
            {"name": "Казачья",
             "description": "Полукопчёная колбаса с пикантной ноткой.",
             "slug": "cossack"},
            {"name": "Астория",
             "description": "Нежная полукопчёная колбаса.",
             "slug": "astoria"},
            {"name": "Мраморная",
             "description": "Колбаса с красивым мраморным рисунком на срезе.",
             "slug": "marble"},
        ],
    },
    {
        "id": "sausages",
        "title": "Сосиски и сардельки",
        "short": "Сосиски и сардельки",
        "icon": "assets/img/icon-sausages.webp",
        "description": "Сочные сосиски и сардельки — быстрый и вкусный обед или ужин для всей семьи.",
        "products": [],
    },
    {
        "id": "deli",
        "title": "Деликатесы",
        "short": "Деликатесы",
        "icon": "assets/img/icon-deli.webp",
        "description": "Мясные деликатесы для особых случаев: буженина, карбонад, рулеты и многое другое.",
        "products": [
            {"name": "Корейка свиная варено-копченая",
             "description": "Нежная свиная корейка холодного копчения.",
             "slug": "porkloincookedandsmoked"},
            {"name": "Грудинка свиная варено-копченая",
             "description": "Ароматная грудинка с прослойками мяса.",
             "slug": "porkbrisketcookedandsmoked"},
            {"name": "Ветчина семейная",
             "description": "Сочная ветчина из отборного мяса.",
             "slug": "familyham", "badge": "Хит"},
            {"name": "Ветчина бутербродная",
             "description": "Нежная ветчина для идеальных бутербродов.",
             "slug": "sandwichham"},
            {"name": "Ветчина бутербродная в синюге",
             "description": "Ветчина в натуральной оболочке.",
             "slug": "sandwichhaminblueberrysauce"},
            {"name": "Мясо",
             "description": "Мясной деликатес из цельного куска мяса.",
             "slug": "meat"},
        ],
    },
    {
        "id": "other",
        "title": "Прочая мясная продукция",
        "short": "Прочее",
        "icon": "assets/img/icon-other.webp",
        "description": "Грудинка, шпик и другая мясная продукция нашего производства.",
        "products": [
            {"name": "Закуска печеночная",
             "description": "Сытная печеночная закуска в домашнем стиле.",
             "slug": "liverappetizer"},
        ],
    },
]


# ---------------------------------------------------------------------------
# Рабочая папка
# ---------------------------------------------------------------------------

class Workspace:
    """Автономная рабочая папка редактора."""

    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.catalog_path = self.root / CATALOG_FILENAME
        self.settings_path = self.root / SETTINGS_FILENAME
        self.products_dir = self.root / PRODUCTS_DIRNAME
        self.export_dir = self.root / EXPORT_DIRNAME
        self.catalog: dict = {"version": 1, "categories": []}
        self.settings: dict = dict(DEFAULT_SETTINGS)

    # -- открытие / сохранение -------------------------------------------

    def open(self) -> "Workspace":
        self.root.mkdir(parents=True, exist_ok=True)
        self.products_dir.mkdir(exist_ok=True)

        if self.catalog_path.exists():
            data = json.loads(self.catalog_path.read_text(encoding="utf-8"))
            if not isinstance(data.get("categories"), list):
                raise ValueError("catalog.json повреждён: нет списка категорий.")
            self.catalog = data
        else:
            self.catalog = {"version": 1,
                            "categories": copy.deepcopy(SEED_CATEGORIES)}
            self._write_catalog()

        if self.settings_path.exists():
            try:
                saved = json.loads(self.settings_path.read_text(encoding="utf-8"))
                for key in DEFAULT_SETTINGS:
                    if key in saved:
                        self.settings[key] = int(saved[key])
            except (ValueError, TypeError):
                pass
        return self

    def _write_catalog(self) -> None:
        if self.catalog_path.exists():
            shutil.copy2(self.catalog_path,
                         self.root / (CATALOG_FILENAME + BACKUP_SUFFIX))
        tmp = self.catalog_path.with_name(CATALOG_FILENAME + ".tmp")
        tmp.write_text(
            json.dumps(self.catalog, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        tmp.replace(self.catalog_path)

    def save_catalog(self) -> None:
        self._write_catalog()

    def save_settings(self, settings: dict) -> None:
        for key in DEFAULT_SETTINGS:
            if key in settings:
                self.settings[key] = int(settings[key])
        self.settings_path.write_text(
            json.dumps(self.settings, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    # -- поиск ------------------------------------------------------------

    def find_category(self, category_id: str) -> dict | None:
        for cat in self.catalog["categories"]:
            if cat["id"] == category_id:
                return cat
        return None

    def find_product(self, category_id: str, slug: str) -> tuple[dict, dict] | None:
        cat = self.find_category(category_id)
        if cat is None:
            return None
        for prod in cat["products"]:
            if prod["slug"] == slug:
                return cat, prod
        return None

    def iter_products(self):
        for cat in self.catalog["categories"]:
            for prod in cat["products"]:
                yield cat, prod

    def slug_taken(self, slug: str, exclude: tuple[str, str] | None = None) -> bool:
        for cat in self.catalog["categories"]:
            for prod in cat["products"]:
                if exclude == (cat["id"], prod["slug"]):
                    continue
                if prod["slug"] == slug:
                    return True
        return False

    def find_product_anywhere(self, slug: str) -> tuple[dict, dict] | None:
        """Первый товар с таким slug в любом категории."""
        for cat in self.catalog["categories"]:
            for prod in cat["products"]:
                if prod["slug"] == slug:
                    return cat, prod
        return None

    def image_path(self, slug: str) -> Path:
        return self.products_dir / f"{slug}.webp"

    # -- картинки ---------------------------------------------------------

    def convert_image(self, src: str | Path, slug: str) -> Path:
        """Фото → products/<slug>.webp (resize по max_width, quality)."""
        from PIL import Image, ImageOps

        src = Path(src)
        if not src.exists():
            raise ValueError(f"Файл не найден: {src}")

        max_width = int(self.settings.get("max_width", DEFAULT_SETTINGS["max_width"]))
        quality = int(self.settings.get("quality", DEFAULT_SETTINGS["quality"]))

        with Image.open(src) as im:
            im = ImageOps.exif_transpose(im)
            # Прозрачный фон сохраняем ОБЯЗАТЕЛЬНО: тема сайта
            # переключается, и залитый белым край сразу виден.
            has_alpha = (
                im.mode in ("RGBA", "LA", "PA")
                or (im.mode == "P" and "transparency" in im.info)
            )
            if has_alpha:
                im = im.convert("RGBA")
            elif im.mode != "RGB":
                im = im.convert("RGB")
            if im.width > max_width:
                new_h = max(1, round(im.height * max_width / im.width))
                im = im.resize((max_width, new_h), Image.LANCZOS)
            out = self.image_path(slug)
            out.parent.mkdir(parents=True, exist_ok=True)
            if out.exists():
                out.unlink()
            if im.mode == "RGBA":
                # alpha_quality=100 — край маски без потерь
                im.save(out, "WEBP", quality=quality,
                        alpha_quality=100, method=6)
            else:
                im.save(out, "WEBP", quality=quality, method=6)
        return out

    def replace_image(self, src: str | Path, slug: str) -> Path:
        """Замена фото существующего товара: старый webp → .bak, новый пережим.

        Прозрачность нового файла сохраняется (см. convert_image).
        """
        old = self.image_path(slug)
        if old.exists():
            try:
                Path(str(old) + ".bak").write_bytes(old.read_bytes())
            except OSError:
                pass  # бэкап — страховка; его отсутствие не ломает замену
        return self.convert_image(src, slug)

    # -- товары -----------------------------------------------------------

    def add_product(self, category_id: str, *, name: str, description: str,
                    slug: str, badge: str | None,
                    src_image: str | Path,
                    overwrite: bool = False) -> dict:
        cat = self.find_category(category_id)
        if cat is None:
            raise ValueError("Категория не найдена.")
        name, description, slug = validate_product(name, description, slug)

        existing = self.find_product_anywhere(slug) if self.slug_taken(slug) else None
        if existing and not overwrite:
            raise ValueError(
                f"Товар с именем файла «{slug}.webp» уже есть в каталоге. "
                f"Отметьте «Перезаписывать», чтобы заменить его."
            )

        self.convert_image(src_image, slug)
        product = {"name": name, "description": description, "slug": slug}
        if badge:
            product["badge"] = badge.strip()

        if existing:
            # перезапись: заменяем данные существующего товара его позиции
            old_cat, old_prod = existing
            index = old_cat["products"].index(old_prod)
            if old_cat["id"] == category_id:
                old_cat["products"][index] = product
            else:
                old_cat["products"].pop(index)
                cat["products"].append(product)
        else:
            cat["products"].append(product)
        self.save_catalog()
        return product

    def update_product(self, category_id: str, slug: str, *,
                       name: str, description: str, badge: str | None,
                       new_slug: str, new_cat_id: str,
                       overwrite: bool = False) -> dict:
        found = self.find_product(category_id, slug)
        if found is None:
            raise ValueError("Товар не найден.")
        src_cat, old_product = found
        name, description, new_slug = validate_product(name, description, new_slug)

        # чужой товар, занимающий new_slug (себя исключаем)
        other = None
        if self.slug_taken(new_slug, exclude=(category_id, slug)):
            if not overwrite:
                raise ValueError(
                    f"Товар с именем файла «{new_slug}.webp» уже есть в каталоге. "
                    f"Отметьте «Перезаписывать», чтобы заменить его."
                )
            other = self.find_product_anywhere(new_slug)
            if other is not None and other[1] is old_product:
                other = None
        dst_cat = self.find_category(new_cat_id)
        if dst_cat is None:
            raise ValueError("Категория не найдена.")

        # сначала убираем чужую карточку (индексы смещаются)
        if other is not None:
            other_cat, other_prod = other
            other_cat["products"].remove(other_prod)

        index = src_cat["products"].index(old_product)
        updated = {"name": name, "description": description, "slug": new_slug}
        if badge and badge.strip():
            updated["badge"] = badge.strip()

        # Переименование файла-картинки
        if new_slug != slug:
            old_file = self.image_path(slug)
            new_file = self.image_path(new_slug)
            if old_file.exists():
                if new_file.exists():
                    new_file.unlink()
                old_file.replace(new_file)
            # если своего файла нет, а файл «чужого» остался — он наш новый

        if new_cat_id == category_id:
            src_cat["products"][index] = updated
        else:
            src_cat["products"].pop(index)
            dst_cat["products"].append(updated)
        self.save_catalog()
        return updated

    def delete_product(self, category_id: str, slug: str) -> None:
        found = self.find_product(category_id, slug)
        if found is None:
            raise ValueError("Товар не найден.")
        cat, product = found
        cat["products"].remove(product)
        self.save_catalog()
        img = self.image_path(slug)
        if img.exists():
            img.unlink()

    def update_category(self, category_id: str, *, title: str, short: str,
                        description: str, icon: str | None = None) -> None:
        cat = self.find_category(category_id)
        if cat is None:
            raise ValueError("Категория не найдена.")
        title = (title or "").strip()
        short = (short or "").strip()
        description = (description or "").strip()
        if not title or not short:
            raise ValueError("Название и короткое название категории обязательны.")
        cat["title"] = title
        cat["short"] = short
        cat["description"] = description
        if icon and icon.strip():
            cat["icon"] = icon.strip()
        self.save_catalog()

    def add_category(self, *, title: str, short: str, description: str = "",
                     icon: str | None = None) -> dict:
        """Новая категория (id генерируется из названия, при дубле — суффикс)."""
        title = (title or "").strip()
        short = (short or "").strip()
        description = (description or "").strip()
        if not title or not short:
            raise ValueError("Название и короткое название категории обязательны.")
        base = translit_slug(title) or "category"
        cat_id, n = base, 2
        while self.find_category(cat_id) is not None:
            cat_id = f"{base}-{n}"
            n += 1
        cat = {
            "id": cat_id,
            "title": title,
            "short": short,
            "icon": (icon or "").strip() or f"assets/img/icon-{cat_id}.webp",
            "description": description,
            "products": [],
        }
        self.catalog["categories"].append(cat)
        self.save_catalog()
        return cat

    def delete_category(self, category_id: str) -> None:
        cat = self.find_category(category_id)
        if cat is None:
            raise ValueError("Категория не найдена.")
        if len(self.catalog["categories"]) <= 1:
            raise ValueError("Нельзя удалить последнюю категорию.")
        if cat["products"]:
            raise ValueError(
                f"Нельзя удалить: в категории «{cat['title']}» "
                f"товаров — {len(cat['products'])}. Сначала перенесите их."
            )
        self.catalog["categories"].remove(cat)
        self.save_catalog()

    def move_category_products(self, from_id: str, to_id: str) -> int:
        """Перенести все товары из одной категории в другую. Возвращает число."""
        if from_id == to_id:
            raise ValueError("Категории совпадают.")
        src = self.find_category(from_id)
        dst = self.find_category(to_id)
        if src is None or dst is None:
            raise ValueError("Категория не найдена.")
        moved = list(src["products"])
        dst["products"].extend(moved)
        src["products"] = []
        self.save_catalog()
        return len(moved)

    def delete_category_with_products(self, category_id: str) -> int:
        """Удалить категорию вместе с товарами и их файлами фото. Возвращает число."""
        cat = self.find_category(category_id)
        if cat is None:
            raise ValueError("Категория не найдена.")
        if len(self.catalog["categories"]) <= 1:
            raise ValueError("Нельзя удалить последнюю категорию.")
        n = len(cat["products"])
        for prod in cat["products"]:
            img = self.image_path(prod["slug"])
            if img.exists():
                img.unlink()
        self.catalog["categories"].remove(cat)
        self.save_catalog()
        return n

    # -- экспорт ----------------------------------------------------------

    def export(self, dest: str | Path | None = None,
               square: int | None = None) -> dict:
        """Пишет products.js и картинки в папку назначения (по умолчанию export/).

        square — сторона квадрата в px: каждое фото пережимается в
        side×side без обрезки (прозрачные поля); файлы в рабочей папке
        не трогаются. None — копировать как есть.
        """
        dest = Path(dest) if dest else self.export_dir
        dest.mkdir(parents=True, exist_ok=True)
        square = int(square) if square and int(square) >= 64 else None
        quality = int(self.settings.get("quality", DEFAULT_SETTINGS["quality"]))

        js_path = dest / "products.js"
        if js_path.exists():
            shutil.copy2(js_path, js_path.with_name("products.js" + BACKUP_SUFFIX))
        js_path.write_text(generate_products_js(self.catalog), encoding="utf-8")

        img_dir = dest / "assets" / "img" / "products"
        img_dir.mkdir(parents=True, exist_ok=True)

        total = 0
        copied: list[str] = []
        missing: list[str] = []
        for _cat, prod in self.iter_products():
            total += 1
            src = self.image_path(prod["slug"])
            if src.exists():
                if square:
                    make_square_image(src, img_dir / src.name, square, quality)
                else:
                    shutil.copy2(src, img_dir / src.name)
                copied.append(prod["slug"])
            else:
                missing.append(prod["slug"])

        # файл-инструкция рядом с результатом — куда что класть на сайт
        square_note = (
            f"Фото пережаты в квадрат {square}×{square} (без обрезки,\r\n"
            "прозрачные поля по краям).\r\n\r\n" if square else ""
        )
        (dest / "ИНСТРУКЦИЯ.txt").write_text(
            "КУДА ЗАГРУЖАТЬ НА САЙТ\r\n"
            "========================\r\n"
            "\r\n"
            + square_note +
            "1. products.js — заменить файл в той папке сайта, откуда его\r\n"
            "   грузит тег <script src=\"...\"> (обычно папка js/ или корень).\r\n"
            "\r\n"
            "2. Папка assets/img/products/ (*.webp) — положить в такую же\r\n"
            "   папку сайта assets/img/products/ (файлы заменить/добавить).\r\n"
            "\r\n"
            "3. НЕ удалять остальные файлы сайта: html, css, js, иконки\r\n"
            "   категорий (assets/img/icon-*.webp) и пр.\r\n"
            "\r\n"
            "ПРОВЕРКА:\r\n"
            "  • откройте в браузере адрес вида\r\n"
            "    https://ВАШ-САЙТ/assets/img/products/boileddoctorssausage.webp\r\n"
            "    — файл должен открыться; 404 = картинки лежат не в той папке\r\n"
            "    или не загрузились;\r\n"
            "  • F12 → Console: нет красных ошибок = products.js читается.\r\n"
            "\r\n"
            "ВАЖНО: если в отчёте экспорта «Нет файла в рабочей папке» —\r\n"
            "сначала замените фото в программе (карточка товара →\r\n"
            "«Заменить фото…» или «Заменить пачкой…»), иначе на сайт\r\n"
            "уедет products.js без картинок.\r\n",
            encoding="utf-8",
        )
        return {
            "dest": dest,
            "js_path": js_path,
            "total": total,
            "copied": copied,
            "missing": missing,
            "square": square,
        }


def migrate_legacy_workspace(legacy: Path, target: Path) -> str:
    """Однократный перенос данных из старой папки в новую.

    Копирует catalog.json (+ .bak) и products/. Возвращает:
    "ok" — перенесено полностью (или переносить нечего),
    "partial" — каталог скопирован, часть файлов фото нет,
    "fail" — каталог скопировать не удалось.
    """
    if legacy.resolve() == target.resolve():
        return "ok"
    target.mkdir(parents=True, exist_ok=True)
    try:
        shutil.copy2(legacy / CATALOG_FILENAME, target / CATALOG_FILENAME)
    except OSError:
        return "fail"
    try:
        bak = legacy / (CATALOG_FILENAME + BACKUP_SUFFIX)
        if bak.exists():
            shutil.copy2(bak, target / (CATALOG_FILENAME + BACKUP_SUFFIX))
    except OSError:
        pass
    src_products = legacy / PRODUCTS_DIRNAME
    if src_products.is_dir():
        try:
            shutil.copytree(src_products, target / PRODUCTS_DIRNAME,
                            dirs_exist_ok=True)
        except OSError:
            return "partial"
    return "ok"
