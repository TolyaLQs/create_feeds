"""Динамический разбор выгрузок и генерация фидов.

Принцип: зашитых полей нет. Структура — единственное «стандартное» правило:

* CSV/TSV  — первая строка это параметры (заголовки), последующие строки это товары;
* XML/YML  — товар это повторяющийся элемент (или единственный структурный узел),
  а все вложенные теги и атрибуты этого элемента становятся параметрами товара.
  У разных товаров набор параметров может отличаться — это нормально.

Всё, что прочитано из файла, сохраняется как параметры (тег -> значение).
Эвристики с набором «известных» названий используются ТОЛЬКО для служебных целей:
  * найти идентификатор товара (чтобы при повторном импорте обновлять, а не дублировать);
  * найти категорию (чтобы связать товар с категорией каталога);
  * при выгрузке фида определить, какой параметр показать как <name>/<price>.
Ни одно поле при этом не отбрасывается — всё попадает в parameters_site/parameter_product_value.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from xml.sax.saxutils import escape, quoteattr

import openpyxl

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.utils import slugify
from app.product.models import (
    CategorySite,
    ParameterProductValue,
    ParametersSite,
    ProductSite,
    Site,
    Status,
    TypeParameters,
)

logger = logging.getLogger(__name__)

MAX_FILE_SIZE = 50 * 1024 * 1024  # 50 МБ
ALLOWED_EXTENSIONS = {".csv", ".xml", ".yml", ".xlsx", ".json"}

# --------------------------------------------------------------------------- #
# Служебные эвристики (не схема данных, а только «узнаём» служебные роли)
# --------------------------------------------------------------------------- #
#: роль -> допустимые токены тега (тег сравнивается по токенам через - _ пробел)
_ROLE_ALIASES: dict[str, set[str]] = {
    "external_id": {"id", "external", "sku", "article", "артикул", "код", "vendor",
                    "guid", "uuid", "айди", "номер"},
    "name": {"name", "title", "название", "наименование", "товар", "имя", "заголовок"},
    "price": {"price", "цена", "стоимость", "amount", "cost", "тариф"},
    "description": {"description", "описание", "desc", "детали", "характеристика"},
    "category": {"category", "категория", "раздел", "группа", "тип", "групп"},
    "url": {"url", "ссылка", "link", "адрес"},
    "image": {"image", "picture", "photo", "img", "картинка", "фото", "изображение",
              "превью", "preview"},
}

#: роль -> приоритет (чем меньше, тем важнее при коллизиях)
_ROLE_PRIORITY = ("name", "external_id", "price", "category", "description", "url", "image")

#: теги, которые чаще всего означают «товар» в XML (это только подсказка для
#: поиска узлов; если не совпало — узлы ищутся по повторяющимся соседям)
_PRODUCT_NODE_TAGS = {
    "offer", "item", "product", "goods", "card", "position", "entry", "row",
    "article", "listing", "товар", "объявление", "позиция", "запись",
}

#: атрибут элемента-значения, из которого берётся имя параметра:
#: <param name="Цвет">Серый</param>  ->  параметр «Цвет»
_NAMING_ATTRS = {"name", "title", "label", "key", "имя", "название", "параметр"}


@dataclass
class ParsedFeed:
    """Результат разбора файла."""
    items: list[dict] = field(default_factory=list)
    fields: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# Разбор CSV
# --------------------------------------------------------------------------- #
def _decode(raw: bytes) -> str:
    for encoding in ("utf-8-sig", "cp1251"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _make_dialect(text: str):
    try:
        return csv.Sniffer().sniff(text[:8192], delimiters=";,\t|")
    except csv.Error:
        header = text.splitlines()[0]

        class _Dialect(csv.excel):
            delimiter = max(";\t,", key=lambda d: header.count(d))

        return _Dialect


def _unique_tag(base: str, used: set[str]) -> str:
    tag = base or ""
    if not tag:
        return ""
    if tag not in used:
        used.add(tag)
        return tag
    index = 2
    while f"{tag}-{index}" in used:
        index += 1
    tag = f"{tag}-{index}"
    used.add(tag)
    return tag


def _row_to_item(fields: list[str], values) -> dict:
    """Собирает словарь параметров строки таблицы (общий для CSV/XLSX).

    Пустые ячейки сохраняются как "": по ним видно, что колонка в файле есть,
    но значение не заполнено (правило «название обязательно»).
    """
    item: dict = {}
    for tag, value in zip(fields, values):
        if not tag:
            continue
        if value is None:
            item[tag] = ""
        elif isinstance(value, str):
            item[tag] = value.strip()
        elif isinstance(value, (int, float, bool)):
            item[tag] = value
        else:
            item[tag] = str(value)  # даты и прочие объекты -> строка
    return item


def _parse_csv(raw: bytes) -> ParsedFeed:
    text = _decode(raw)
    if not text.strip():
        return ParsedFeed(warnings=["Файл пуст"])

    reader = csv.DictReader(io.StringIO(text), dialect=_make_dialect(text))
    headers = list(reader.fieldnames or [])
    if not headers:
        return ParsedFeed(warnings=["Не найдена строка с параметрами (первая строка файла)"])

    used: set[str] = set()
    fields = [_unique_tag(slugify(_clean_header(h)), used) for h in headers]

    items = [_row_to_item(fields, [row.get(h) for h in headers]) for row in reader]

    warnings = []
    if not items:
        warnings.append("В файле только строка с параметрами, товаров нет")
    return ParsedFeed(items=items, fields=[f for f in fields if f], warnings=warnings)


def _parse_xlsx(raw: bytes) -> ParsedFeed:
    """Разбирает XLSX: первый лист, первая строка — параметры, далее товары."""
    try:
        workbook = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    except Exception as exc:
        raise ValueError(f"Не удалось прочитать XLSX-файл: {exc}") from exc

    try:
        if not workbook.worksheets:
            return ParsedFeed(warnings=["В файле нет листов"])
        sheet = workbook.worksheets[0]
        rows = sheet.iter_rows(values_only=True)
        header_row = next(rows, None)
        if header_row is None:
            return ParsedFeed(warnings=["Файл пуст"])
        headers = ["" if h is None else str(h) for h in header_row]
        if not any(h.strip() for h in headers):
            return ParsedFeed(warnings=["Не найдена строка с параметрами (первая строка листа)"])

        used: set[str] = set()
        fields = [_unique_tag(slugify(_clean_header(h)), used) for h in headers]

        items: list[dict] = []
        for row in rows:
            if row is None or all(
                v is None or (isinstance(v, str) and not v.strip()) for v in row
            ):
                continue  # полностью пустая строка (Excel часто размечает их «вхолостую»)
            items.append(_row_to_item(fields, row))
    finally:
        workbook.close()

    warnings = []
    if not items:
        warnings.append("В файле только строка с параметрами, товаров нет")
    return ParsedFeed(items=items, fields=[f for f in fields if f], warnings=warnings)


def _clean_header(value: str) -> str:
    return (value or "").replace("\ufeff", "").strip().lower().rstrip("*").strip()


# --------------------------------------------------------------------------- #
# Разбор XML (произвольные форматы)
# --------------------------------------------------------------------------- #
def _local(tag: str) -> str:
    return (tag or "").split("}")[-1]


def _slug_key(value: str) -> str:
    return slugify(value) or ""


def _assign(params: dict, key: str, value) -> None:
    """Кладёт параметр, при коллизии добавляет суффикс -2, -3, ..."""
    if not key or value is None:
        return
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return
    if key in params:
        index = 2
        while f"{key}-{index}" in params:
            index += 1
        key = f"{key}-{index}"
    params[key] = value


def _collect_params(element: ET.Element, prefix: str, params: dict) -> None:
    """Собирает атрибуты и вложенные теги элемента в плоский словарь параметров."""
    for attr, value in element.attrib.items():
        if attr.startswith("{"):  # пространство имён
            continue
        key = f"{prefix}{_slug_key(attr)}" if prefix else _slug_key(attr)
        _assign(params, key, value)

    for child in element:
        tag = _slug_key(_local(child.tag))
        key = f"{prefix}{tag}" if prefix else tag
        kids = list(child)
        text = (child.text or "").strip()

        if not kids:
            naming_key = next(
                (k for k in child.attrib if _local(k).lower() in _NAMING_ATTRS), None
            )
            if naming_key is not None:
                # <param name="Цвет">Серый</param> -> параметр «Цвет»
                named = _slug_key(child.attrib[naming_key]) or key
                target = f"{prefix}{named}" if prefix else named
                _assign(params, target, text)
                for attr, value in child.attrib.items():
                    if attr == naming_key or attr.startswith("{"):
                        continue
                    _assign(params, f"{target}-{_slug_key(attr)}", value)
            else:
                _assign(params, key, text)
                # атрибуты листового тега: <price currency="RUB">899</price>
                for attr, value in child.attrib.items():
                    if attr.startswith("{"):
                        continue
                    _assign(params, f"{key}-{_slug_key(attr)}", value)
        else:
            _collect_params(child, f"{key}-", params)
            if text:
                _assign(params, key, text)


#: Служебные теги-свойства: их повторение НЕ означает «список товаров»
#: (<offer><param/><param/></offer> — это характеристики, а не два товара)
_PROPERTY_NODE_TAGS = {
    "param", "params", "prop", "props", "property", "properties",
    "attribute", "attributes", "feature", "features", "option", "options",
    "value", "values", "spec", "specs", "characteristic", "characteristics",
    "характеристика", "характеристики", "свойство", "свойства",
    "параметр", "параметры", "значение", "значения",
}


def _is_structured(element: ET.Element) -> bool:
    return bool(list(element)) or bool(element.attrib)


def _repeated_product_group(node: ET.Element) -> list[ET.Element] | None:
    """Повторяющаяся группа структурных детей, похожая на список товаров."""
    groups: dict[str, list[ET.Element]] = {}
    for child in node:
        groups.setdefault(_local(child.tag).lower(), []).append(child)
    for tag, group in groups.items():
        if tag in _PROPERTY_NODE_TAGS:
            continue
        if len(group) >= 2 and _is_structured(group[0]):
            return group
    return None


def _descend(node: ET.Element, depth: int = 0) -> list[ET.Element]:
    """Спускается в повторяющиеся дети-кандидаты (контейнер -> товары)."""
    if depth > 5:
        return [node]
    group = _repeated_product_group(node)
    if not group:
        return [node]
    result: list[ET.Element] = []
    for child in group:
        result.extend(_descend(child, depth + 1))
    return result


def _find_product_nodes(root: ET.Element) -> list[ET.Element]:
    """Находит узлы-товары в произвольном XML.

    Порядок: известные теги -> повторяющиеся соседние элементы ->
    структурные дети корня -> сам корень как единственный товар.
    """
    best: list[ET.Element] = []
    for node in root.iter():
        if _local(node.tag).lower() in _PRODUCT_NODE_TAGS and _is_structured(node):
            best.append(node)
    if best:
        # внутренние узлы: не берём <goods>, если внутри него есть <offer>
        def _inside(inner: ET.Element, outer: ET.Element) -> bool:
            return any(x is inner for x in outer.iter())

        innermost = [
            node for node in best
            if not any(other is not node and _inside(other, node) for other in best)
        ]
        result: list[ET.Element] = []
        for node in (innermost or best):
            result.extend(_descend(node))
        return result

    best_group: list[ET.Element] = []
    best_score = 0
    for parent in root.iter():
        groups: dict[str, list[ET.Element]] = {}
        for child in parent:
            groups.setdefault(_local(child.tag).lower(), []).append(child)
        for group in groups.values():
            score = len(group) * (2 if _is_structured(group[0]) else 1)
            if score > best_score and len(group) >= 2:
                best_group, best_score = group, score
    if best_group:
        return best_group

    structured_kids = [child for child in root if _is_structured(child)]
    if structured_kids:
        return structured_kids
    return [root]


def _parse_xml(raw: bytes) -> ParsedFeed:
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise ValueError(f"Файл не является корректным XML: {exc}") from exc

    # Справочник категорий YML: <category id="1">Название</category>
    category_names: dict[str, str] = {}
    for node in root.iter():
        if _local(node.tag).lower() == "category" and (node.text or "").strip():
            node_id = next(
                (v for k, v in node.attrib.items() if _local(k).lower() in {"id", "identifier"}),
                None,
            )
            if node_id:
                category_names[node_id] = (node.text or "").strip()

    warnings: list[str] = []
    items: list[dict] = []
    fields: list[str] = []
    used: set[str] = set()

    for node in _find_product_nodes(root):
        params: dict = {}
        _collect_params(node, "", params)
        if not params and (node.text or "").strip():
            params = {_slug_key(_local(node.tag)): node.text.strip()}

        # YML: <categoryId>1</categoryId> -> название из справочника
        for key in list(params):
            if key.replace("-", "") == "categoryid" and str(params[key]) in category_names:
                _assign(params, "category", category_names[str(params[key])])

        for key in params:
            if key not in used:
                used.add(key)
                fields.append(key)

        if params:
            items.append(params)
        else:
            warnings.append(f"Узел <{_local(node.tag)}> не содержит параметров и пропущен")

    if not items:
        warnings.append("Не найдено ни одного товара")
    return ParsedFeed(items=items, fields=fields, warnings=warnings)


# --------------------------------------------------------------------------- #
# Разбор JSON (произвольные форматы)
# --------------------------------------------------------------------------- #
#: ключи-контейнеры, в которых JSON чаще всего хранит список товаров
_JSON_LIST_KEYS = (
    "items", "products", "offers", "goods", "cards", "rows", "data",
    "results", "list", "entries", "товары", "продукты", "объявления", "позиции",
)


def _json_entries(data) -> list[dict]:
    """Достаёт список товаров из произвольной JSON-структуры."""
    if isinstance(data, list):
        return [entry for entry in data if isinstance(entry, dict)]
    if isinstance(data, dict):
        for key in _JSON_LIST_KEYS:
            value = data.get(key)
            if isinstance(value, list) and any(isinstance(v, dict) for v in value):
                return [entry for entry in value if isinstance(entry, dict)]
        for value in data.values():
            if isinstance(value, list) and any(isinstance(v, dict) for v in value):
                return [entry for entry in value if isinstance(entry, dict)]
        if data and all(isinstance(v, dict) for v in data.values()):
            # {"1": {...}, "2": {...}} — ключи-идентификаторы, значения-товары
            if all(str(k).isdigit() for k in data):
                return list(data.values())
        return [data]  # один объект = один товар
    return []


def _json_flatten(entry: dict, prefix: str, params: dict) -> None:
    """Превращает вложенный JSON-объект в плоский словарь параметров.

    {"main": {"n": "Фильтр"}} -> параметр "main-n";
    {"pictures": ["a.jpg", "b.jpg"]} -> "pictures-1", "pictures-2".
    """
    for key, value in entry.items():
        tag = _slug_key(str(key))
        if not tag or value is None:
            continue
        full = f"{prefix}{tag}" if prefix else tag
        if isinstance(value, dict):
            _json_flatten(value, f"{full}-", params)
        elif isinstance(value, list):
            for index, element in enumerate(value, 1):
                if isinstance(element, dict):
                    _json_flatten(element, f"{full}-{index}-", params)
                elif not isinstance(element, list) and element is not None:
                    _assign(params, f"{full}-{index}", element)
        else:
            _assign(params, full, value)  # строки/числа/булевы — как есть


def _parse_json(raw: bytes) -> ParsedFeed:
    text = _decode(raw)
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Файл не является корректным JSON: {exc}") from exc

    entries = _json_entries(data)
    if not entries:
        return ParsedFeed(warnings=["Не найдено ни одного товара (ожидается список объектов)"])

    items: list[dict] = []
    fields: list[str] = []
    used: set[str] = set()
    warnings: list[str] = []
    for entry in entries:
        params: dict = {}
        _json_flatten(entry, "", params)
        for key in params:
            if key not in used:
                used.add(key)
                fields.append(key)
        if params:
            items.append(params)
        else:
            warnings.append("Объект без данных пропущен")

    if not items:
        warnings.append("Не найдено ни одного товара")
    return ParsedFeed(items=items, fields=fields, warnings=warnings)


def parse_feed(raw: bytes, suffix: str) -> ParsedFeed:
    """Разбирает файл выгрузки. Бросает ValueError с описанием проблемы."""
    suffix = (suffix or "").lower()
    if suffix == ".csv":
        return _parse_csv(raw)
    if suffix in {".xml", ".yml"}:
        return _parse_xml(raw)
    if suffix == ".xlsx":
        return _parse_xlsx(raw)
    if suffix == ".json":
        return _parse_json(raw)
    raise ValueError(f"Неподдерживаемый формат файла: {suffix}")


# --------------------------------------------------------------------------- #
# Эвристики служебных ролей
# --------------------------------------------------------------------------- #
def _tokens(tag: str) -> list[str]:
    return [t for t in re.split(r"[-_\s]+", tag) if t]


def detect_roles(tags) -> dict[str, str]:
    """Определяет служебные роли (name/price/category/...) по тегам параметров.

    Возвращает {роль: тег}. Роли, которые определить не удалось, отсутствуют.
    """
    tags = list(tags)
    roles: dict[str, str] = {}

    # 1) точное совпадение тега с известным названием
    for tag in tags:
        for role in _ROLE_PRIORITY:
            if role not in roles and tag in _ROLE_ALIASES[role]:
                roles[role] = tag

    # 2) первый токен тега (category_name -> category)
    for tag in tags:
        first = _tokens(tag)[:1]
        if not first:
            continue
        for role in _ROLE_PRIORITY:
            if role not in roles and first[0] in _ROLE_ALIASES[role]:
                roles[role] = tag

    # 3) любой токен тега (vendor-code -> external_id)
    for tag in tags:
        token_set = set(_tokens(tag))
        for role in _ROLE_PRIORITY:
            if role not in roles and token_set & _ROLE_ALIASES[role]:
                roles[role] = tag
    return roles


# --------------------------------------------------------------------------- #
# Значения: приведение типов и сравнение
# --------------------------------------------------------------------------- #
def coerce_value(raw):
    """Приводит строку к int/float, если это число; иначе оставляет строкой."""
    if not isinstance(raw, str):
        return raw
    value = raw.strip()
    if not value:
        return None
    normalized = value.replace("\xa0", " ").replace(" ", "").replace(",", ".")
    if re.fullmatch(r"-?\d+", normalized):
        digits = normalized.lstrip("-")
        if len(digits) > 1 and digits.startswith("0"):
            return value  # ведущие нули — значимы (артикулы), оставляем строкой
        try:
            return int(normalized)
        except ValueError:
            return value
    if re.fullmatch(r"-?\d+\.\d+", normalized):
        try:
            return float(normalized)
        except ValueError:
            return value
    return value


def as_number(value) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if value is None:
        return None
    text = str(value).replace("\xa0", " ").replace(" ", "").replace(",", ".")
    text = re.sub(r"[^\d.\-]", "", text)
    try:
        return float(text)
    except ValueError:
        return None


def _values_equal(old, new) -> bool:
    old_number, new_number = as_number(old), as_number(new)
    if old_number is not None and new_number is not None:
        return abs(old_number - new_number) < 1e-9
    return str(old if old is not None else "").strip() == str(new if new is not None else "").strip()


def _infer_type(value) -> TypeParameters:
    if isinstance(value, bool):
        return TypeParameters.BOOL
    if isinstance(value, int):
        return TypeParameters.INT
    if isinstance(value, float):
        return TypeParameters.FLOAT
    return TypeParameters.STR


# --------------------------------------------------------------------------- #
# Работа с БД
# --------------------------------------------------------------------------- #
async def ensure_category(db: AsyncSession, site_id: int, name: str) -> CategorySite:
    slug = slugify(name) or "category"
    category = await db.scalar(
        select(CategorySite).where(CategorySite.site_id == site_id, CategorySite.slug == slug)
    )
    if category is None:
        category = CategorySite(site_id=site_id, name=name, slug=slug)
        db.add(category)
        await db.flush()
    return category


async def ensure_parameter(
    db: AsyncSession, site_id: int, tag: str, name: str, type_: TypeParameters
) -> ParametersSite:
    parameter = await db.scalar(
        select(ParametersSite).where(ParametersSite.site_id == site_id, ParametersSite.tag == tag)
    )
    if parameter is None:
        parameter = ParametersSite(site_id=site_id, name=name, tag=tag, type=type_)
        db.add(parameter)
        await db.flush()
    return parameter


async def load_products(db: AsyncSession, site_id: int) -> list[ProductSite]:
    result = await db.execute(
        select(ProductSite)
        .where(ProductSite.site_id == site_id)
        .options(
            selectinload(ProductSite.parameters).selectinload(ParameterProductValue.parameter),
            selectinload(ProductSite.categories),
        )
        .order_by(ProductSite.id)
    )
    return list(result.scalars().all())


def product_values(product: ProductSite) -> dict:
    """Словарь «тег параметра -> значение» для товара."""
    return {
        value.parameter.tag: value.value
        for value in product.parameters
        if value.parameter is not None
    }


def _identity(values: dict) -> str:
    """Ключ сопоставления товара при повторном импорте.

    Порядок: идентификатор (id/sku/артикул) -> название -> отпечаток содержимого.
    """
    roles = detect_roles(values.keys())
    if "external_id" in roles and values.get(roles["external_id"]) not in (None, ""):
        return f"id:{values[roles['external_id']]}"
    if "name" in roles and values.get(roles["name"]) not in (None, ""):
        return f"name:{values[roles['name']]}"
    fingerprint = "|".join(f"{key}={values[key]}" for key in sorted(values))
    return "fp:" + hashlib.sha1(fingerprint.encode("utf-8")).hexdigest()


def _display_name(tag: str) -> str:
    return tag.replace("-", " ").strip().capitalize() or tag


# --------------------------------------------------------------------------- #
# Импорт выгрузки
# --------------------------------------------------------------------------- #
async def import_feed(db: AsyncSession, site: Site, items: list[dict]) -> dict:
    """Создаёт/обновляет товары каталога из разобранных строк.

    Каждый ключ словаря товара становится параметром каталога — зашитого списка полей нет.
    """
    report: dict = {"created": 0, "updated": 0, "unchanged": 0, "errors": []}

    existing = await load_products(db, site.id)
    by_identity: dict[str, ProductSite] = {}
    for product in existing:
        by_identity[_identity(product_values(product))] = product

    # колонка «название» есть в файле — но она может быть пустой у конкретной строки;
    # если тега названия вовсе нет у товара (XML с разным набором тегов) — это нормально
    file_keys: set[str] = set()
    for item in items:
        file_keys.update(key for key in item if key)
    name_tag = detect_roles(file_keys).get("name")

    # Строки, добавленные в этом запуске: product_id -> {тег: строка}.
    # Коллекция product.parameters (lazy="noload") их не видит, поэтому держим
    # их отдельно — иначе повторная строка того же товара вставит дубль
    # и упрётся в UNIQUE(product_id, parameter_id, sort_order).
    inserted: dict[int, dict[str, ParameterProductValue]] = {}

    for row_number, item in enumerate(items, start=1):
        if name_tag is not None and name_tag in item and not str(item[name_tag] or "").strip():
            report["errors"].append({"row": row_number, "message": "не указано название товара"})
            continue
        desired = {tag: coerce_value(value) for tag, value in item.items() if tag}
        desired = {tag: value for tag, value in desired.items() if value not in (None, "")}
        if not desired:
            report["errors"].append({"row": row_number, "message": "строка без данных пропущена"})
            continue

        identity = _identity(desired)
        product = by_identity.get(identity)
        is_new = product is None

        if is_new:
            roles = detect_roles(desired.keys())
            external = desired.get(roles["external_id"]) if "external_id" in roles else None
            product = ProductSite(
                site_id=site.id,
                external_id=None if external in (None, "") else str(external),
                active=True,
                status=Status.new,
            )
            db.add(product)
            await db.flush()
            report["created"] += 1
        else:
            current = dict(product_values(product))
            current.update(inserted.get(product.id, {}))
            changed = set(current) != set(desired) or any(
                not _values_equal(current.get(tag), value) for tag, value in desired.items()
            )
            if not changed:
                report["unchanged"] += 1
                continue
            report["updated"] += 1

        # категория — только если такой параметр реально есть у этого товара
        roles = detect_roles(desired.keys())
        if "category" in roles:
            category_name = str(desired[roles["category"]])
            if category_name.strip():
                category = await ensure_category(db, site.id, category_name)
                if not any(c.id == category.id for c in product.categories):
                    product.categories = [category]

        current_values = {
            value.parameter.tag: value for value in product.parameters if value.parameter
        }
        current_values.update(inserted.get(product.id, {}))
        for order, (tag, value) in enumerate(desired.items()):
            parameter = await ensure_parameter(
                db, site.id, tag, _display_name(tag), _infer_type(value)
            )
            row = current_values.get(tag)
            if row is None and not is_new:
                # подстраховка: строка могла появиться в БД параллельным импортом
                # (для нового товара product.id только что создан — дубля быть не может)
                row = await db.scalar(
                    select(ParameterProductValue).where(
                        ParameterProductValue.product_id == product.id,
                        ParameterProductValue.parameter_id == parameter.id,
                    )
                )
            if row is None:
                # product=product кладёт строку в коллекцию: следующая строка
                # того же товара увидит её и обновит, а не вставит дубль
                row = ParameterProductValue(
                    product=product,
                    parameter=parameter,
                    value=value,
                    sort_order=order,
                    active=True,
                    status=Status.new if is_new else Status.update,
                )
                db.add(row)
            elif not _values_equal(row.value, value):
                row.value = value
                row.status = Status.update
            current_values[tag] = row
            inserted.setdefault(product.id, {})[tag] = row

        product.status = Status.new if is_new else Status.update
        if "external_id" in roles and desired.get(roles["external_id"]) not in (None, ""):
            product.external_id = str(desired[roles["external_id"]])
        by_identity[identity] = product

    site.last_update_at = datetime.now(timezone.utc)
    await db.commit()
    return report


# --------------------------------------------------------------------------- #
# Генерация фида (YML)
# --------------------------------------------------------------------------- #
def _yml_value(value) -> str:
    return escape(str(value)) if value is not None else ""


async def build_yml(db: AsyncSession, site: Site) -> str:
    """Собирает YML-фид по активным товарам каталога.

    Какой параметр станет <name>/<price>/<description> — определяется по тегам
    конкретного товара (см. detect_roles). Остальные параметры уходят в <param>.
    """
    products = await load_products(db, site.id)

    categories: dict[int, str] = {}
    offers: list[str] = []

    for product in products:
        if not product.active or product.status == Status.error:
            continue
        values = product_values(product)
        if not values:
            continue
        roles = detect_roles(values.keys())

        name = values.get(roles["name"]) if "name" in roles else None
        if name in (None, ""):
            name = product.external_id or f"Товар {product.id}"

        lines = [
            f'    <offer id={quoteattr(str(product.external_id or product.id))} available="true">',
            f"      <name>{_yml_value(name)}</name>",
        ]
        price = as_number(values.get(roles["price"])) if "price" in roles else None
        if price is not None:
            lines.append(f"      <price>{price:g}</price>")
        if "description" in roles and values.get(roles["description"]):
            lines.append(f"      <description>{_yml_value(values[roles['description']])}</description>")
        if "url" in roles and values.get(roles["url"]):
            lines.append(f"      <url>{_yml_value(values[roles['url']])}</url>")
        if "image" in roles and values.get(roles["image"]):
            lines.append(f"      <picture>{_yml_value(values[roles['image']])}</picture>")
        for category in product.categories:
            categories.setdefault(category.id, category.name)
            lines.append(f"      <categoryId>{category.id}</categoryId>")

        # остальные параметры товара — в <param name="...">
        used_roles = {role for role in ("name", "price", "description", "url", "image") if role in roles}
        used_tags = {roles[role] for role in used_roles}
        for value_row in product.parameters:
            if value_row.parameter is None or value_row.parameter.tag in used_tags:
                continue
            if value_row.value in (None, ""):
                continue
            title = value_row.parameter.name or _display_name(value_row.parameter.tag)
            lines.append(
                f'      <param name={quoteattr(str(title))}>{_yml_value(value_row.value)}</param>'
            )
        lines.append("    </offer>")
        offers.append("\n".join(lines))

    category_xml = "\n".join(
        f'    <category id="{category_id}">{escape(category_name)}</category>'
        for category_id, category_name in sorted(categories.items())
    )

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return "\n".join([
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<yml_catalog date="{now}">',
        "  <shop>",
        f"    <name>{escape(site.name)}</name>",
        "    <company>create_feeds</company>",
        "    <currencies>",
        '      <currency id="RUB" rate="1"/>',
        "    </currencies>",
        "    <categories>",
        category_xml,
        "    </categories>",
        "    <offers>",
        "\n".join(offers),
        "    </offers>",
        "  </shop>",
        "</yml_catalog>",
        "",
    ])
