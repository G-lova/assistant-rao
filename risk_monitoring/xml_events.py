"""Событие ЕИС из XML-документа: разбор, сравнение версий, классификация, сведения, вложения.

Чистые функции без сети и БД (их покрывают тесты ``tests/test_rm_xml_events.py``). Детерминированное
считает код (концепция, гл. 9, 11): тип события по тегу и версии, изменения «было → стало» с процентом
изменения, подтипы изменений (НМЦК, сроки, обеспечение, документация, доп. соглашение …), изменения
приложенных файлов, ключевые сведения (номера, ИКЗ, суммы, даты, стороны) и привязку «сирот» по ИКЗ.
LLM (``EventAnalyzer``) получает уже подготовленный пакет и оценивает значимость и риски.
"""
import hashlib
import json
import re
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

from risk_monitoring import risk_catalog
from risk_monitoring.passport import merge_risks, now_iso, total_risk, SCHEMA_VERSION_XML

MAX_XML_BYTES = 30 * 1024 * 1024   # больше — облегчённый разбор (parse_xml_lite)


class XmlTooLarge(ValueError):
    """XML больше предела облегчённого разбора (``settings.XML_LITE_MAX_BYTES``): не разбирается, повтор не поможет."""
MAX_CHANGES_STORED = 200
MAX_CHANGES_LLM = 60

# Служебные поля, изменение которых не является событием
IGNORED_KEYS = {
    "id", "externalId", "versionNumber", "docNumber", "fileSize", "publishedContentId", "createDate", "modifyDate",
    "uploadDate", "exportDate", "schemaVersion", "schemeVersion", "guid", "uuid", "versionGUID", "cryptoSigns",
    "fileHash", "signature", "serviceSigns", "printFormInfo", "extPrintFormInfo", "printForm", "extPrintForm",
    "docPublishDTInEIS", "publishDTInEIS", "publishDate", "docPublishDate", "href", "contentId",
    "docDate", "plannedPublishDate", "docRegDate",
    "_lite",   # отметка облегчённого разбора (parse_xml_lite)
}
# Поля, по которым элементы повторяющихся блоков сопоставляются между версиями
LIST_KEY_FIELDS = ("sid", "externalSid", "ordinalNumber", "stageOrdinalNumber", "regNum", "code", "fileName", "url")
DICT_KEY_FIELDS = ("sid", "externalSid", "ordinalNumber", "stageOrdinalNumber")

FIELD_LABELS = {
    "maxPrice": "НМЦК", "price": "Цена", "priceRUR": "Цена, руб.", "priceRub": "Цена, руб.",
    "currency": "Валюта", "endDT": "Окончание подачи заявок", "startDT": "Начало подачи заявок",
    "summarizingDate": "Дата подведения итогов", "biddingDate": "Дата проведения торгов",
    "firstPartsDate": "Дата рассмотрения первых частей", "secondPartsDate": "Дата рассмотрения вторых частей",
    "endDate": "Дата окончания", "startDate": "Дата начала", "signDate": "Дата подписания",
    "executionPeriod": "Срок исполнения", "advancePaymentSum": "Аванс", "advancePaymentPercents": "Аванс, %",
    "amount": "Сумма", "part": "Размер, %", "purchaseObjectInfo": "Предмет закупки",
    "contractSubject": "Предмет контракта", "fileName": "Файл", "docDescription": "Описание документа",
    "url": "Ссылка", "quantity": "Количество", "name": "Наименование", "code": "Код",
}

# (шаблон пути в нижнем регистре, код подтипа) — для извещений
NOTICE_SUBTYPES: List[Tuple[str, str]] = [
    (r"maxprice", "PUR-003"),
    (r"(guarantee|advance|обесп)", "PUR-014"),
    (r"(enddt|startdt|summarizingdate|biddingdate|firstpartsdate|secondpartsdate|collectinginfo|procedureinfo)", "PUR-004"),
    (r"attachment", "PUR-005"),
]
# — для контрактов
CONTRACT_SUBTYPES: List[Tuple[str, str]] = [
    (r"modification", "CON-004"),
    (r"(priceinfo|(^|\.)price(rur|rub)?$|\.price\b)", "CON-002"),
    (r"(executionperiod|enddate|startdate|executiondate|stages?\b|stage\[)", "CON-003"),
    (r"(supplier|participant)", "CON-008"),
]

# Значимые для риск-мониторинга изменения (путь в нижнем регистре): деньги, сроки, требования,
# объект закупки, условия и исполнение контракта. Только они требуют анализа моделью.
SIGNIFICANT_PATH_RE = re.compile(
    r"price|maxprice|\bsum|amount|advance|guarantee|\bpart$|percent"
    r"|enddt|startdt|biddingdate|summarizingdate|firstpartsdate|secondpartsdate|collectinginfo"
    r"|executionperiod|executionterm|relativeterms|termdaytype|stagesinfo|stageinfo|enddate|startdate|executiondate"
    r"|requirement|preferense|preference|restriction|prohibition|nationalregime"
    r"|purchaseobject|okpd|ktru|kvr|quantity|characteristic|contractsubject|purchasesubject"
    r"|modification|termination|penalt|claim|refusal|cancel|supplier|participant|winner|subcontract"
)
# Служебные и справочные сведения: реквизиты счетов, контакты, подписи, сведения о вложениях
# (вложения сравниваются отдельно — document_changes)
SERVICE_PATH_RE = re.compile(
    r"account|creditorg|corraccount|\bbik\b|bik$|contactinfo|contactperson|phone|email|fax|\bfio\b|lastname|firstname"
    r"|middlename|postaddress|factaddress|attachment|filename|docdescription|\.url$|signature|responsiblerole"
    r"|responsibleinfo\.(orginfo|contact)"
)


def significant_changes(changes: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Изменения, значимые для риск-мониторинга (``SIGNIFICANT_PATH_RE``), без служебных (``SERVICE_PATH_RE``).

    Args:
        changes: Изменения (:func:`diff`).

    Returns:
        List[Dict[str, Any]]: Значимые изменения.
    """
    out = []
    for c in changes:
        p = c["path"].lower()
        if SERVICE_PATH_RE.search(p):
            continue
        if SIGNIFICANT_PATH_RE.search(p):
            out.append(c)
    return out


def llm_decision(event: Dict[str, Any], changes: Sequence[Dict[str, Any]], rules: Sequence[Dict[str, Any]]) -> Tuple[bool, str]:
    """Нужен ли анализ события моделью.

    Модель вызывается, если правила кода нашли риск, событие важное (``high`` / ``critical``: расторжение,
    жалоба, отмена, уклонение …) или есть значимые изменения. Первая версия документа и служебные
    изменения (даты публикации, ссылки и даты вложений, реквизиты счетов, контакты) описываются
    шаблоном (:func:`default_summary`).

    Args:
        event: Тип события (:func:`classify`).
        changes: Изменения.
        rules: Риски правил (:func:`rule_risks`).

    Returns:
        Tuple[bool, str]: ``(нужна ли модель, причина)`` — причина пишется в ``pipeline.llm``.
    """
    if rules:
        return True, "rule_risks"
    if event.get("importance") in ("high", "critical"):
        return True, "importance"
    if significant_changes(changes):
        return True, "significant_changes"
    if event.get("first_version"):
        return False, "first_version_template"
    return False, "service_changes_only" if changes else "no_changes"


KEY_RE = re.compile(r"^(?:\d{19}|\d{18,20})$")


# ------------------------------------------------------------------------------ разбор

def _local(key: str) -> str:
    """Локальное имя тега без префикса пространства имён и ``@`` атрибута."""
    key = key.lstrip("@")
    return key.split(":", 1)[1] if ":" in key else key


def normalize(node: Any) -> Any:
    """Приводит результат ``xmltodict`` к простому виду: без namespace, без ``xmlns``-атрибутов,
    ``{"#text": v}`` → ``v``, строки без крайних пробелов.

    Args:
        node: Узел ``xmltodict``.

    Returns:
        Any: Нормализованный узел.
    """
    if isinstance(node, dict):
        out: Dict[str, Any] = {}
        for k, v in node.items():
            if k.startswith("@xmlns") or k.startswith("xmlns") or k.startswith("@xsi") or k.startswith("@schema"):
                continue
            name = _local(k)
            out[name] = normalize(v)
        if set(out) == {"#text"}:
            return out["#text"]
        if "#text" in out and all(k == "#text" or not isinstance(out[k], (dict, list)) for k in out):
            return out["#text"]
        return out
    if isinstance(node, list):
        return [normalize(v) for v in node]
    if isinstance(node, str):
        return node.strip()
    return node


def parse_xml(raw: bytes) -> Tuple[str, Optional[int], Dict[str, Any]]:
    """Разбирает XML ЕИС: тег документа, номер версии из XML и нормализованное тело.

    Внешний ``<export>`` снимается. Внешние сущности не раскрываются (``xmltodict`` с
    ``disable_entities=True``), размер ограничен ``MAX_XML_BYTES``.

    Args:
        raw: Байты XML.

    Returns:
        Tuple[str, Optional[int], Dict[str, Any]]: ``(тег, versionNumber, тело)``.

    Raises:
        ValueError: Пустой, слишком большой или некорректный XML.
    """
    import xmltodict

    if not raw:
        raise ValueError("пустой XML")
    if len(raw) > MAX_XML_BYTES:
        raise ValueError(f"XML больше {MAX_XML_BYTES} байт")
    if b"<!DOCTYPE" in raw[:2048] or b"<!ENTITY" in raw[:4096]:
        raise ValueError("XML с DTD/сущностями не принимается")
    try:
        data = xmltodict.parse(raw, process_namespaces=False, disable_entities=True)
    except Exception as e:  # noqa: BLE001 — ExpatError и пр.
        raise ValueError(f"некорректный XML: {e}") from e
    data = normalize(data)
    if not isinstance(data, dict) or not data:
        raise ValueError("пустой XML")
    tag, body = next(iter(data.items()))
    if tag == "export" and isinstance(body, dict):
        inner = [(k, v) for k, v in body.items() if isinstance(v, dict)]
        if inner:
            tag, body = inner[0]
    body = body if isinstance(body, dict) else {"value": body}
    # versionNumber в корне тела (старые схемы) или в commonInfo (схемы 16.x: checkResult, unplannedCheck и др.)
    version = body.get("versionNumber")
    if version in (None, "") and isinstance(body.get("commonInfo"), dict):
        version = body["commonInfo"].get("versionNumber")
    try:
        version = int(version) if version not in (None, "") else None
    except (TypeError, ValueError):
        version = None
    return tag, version, body


def _setting(name: str, default: Any) -> Any:
    """Настройка из ``configs.settings`` (без неё — значение по умолчанию: модуль используется и в тестах)."""
    try:
        from configs import settings

        return getattr(settings, name, default)
    except Exception:  # noqa: BLE001
        return default


def parse_xml_lite(raw: bytes) -> Tuple[str, Optional[int], Dict[str, Any]]:
    """Облегчённый разбор большого XML (больше ``MAX_XML_BYTES``): потоком, с урезанием повторов и длинных текстов.

    Полный разбор (``xmltodict``) двух версий по 40 МБ занимает около 730 МБ памяти и даёт десятки тысяч
    «изменений» по позициям. Здесь ``lxml.iterparse`` читает XML потоком; у каждого родителя остаётся не больше
    ``XML_LITE_MAX_CHILDREN`` одноимённых элементов (лишние удаляются сразу после чтения — память не растёт),
    тексты длиннее ``XML_LITE_MAX_TEXT`` обрезаются. Урезанный XML разбирается как обычно (:func:`parse_xml`).

    В теле — ключ ``_lite``: сколько элементов отброшено и текстов обрезано, исходный размер. Сравнивать такие тела
    между версиями нельзя (урезанные списки дали бы ложные «удалённые позиции») — это решает вызывающий.

    Args:
        raw: Байты XML.

    Returns:
        Tuple[str, Optional[int], Dict[str, Any]]: ``(тег, versionNumber, тело)``, как у :func:`parse_xml`.

    Raises:
        XmlTooLarge: XML больше ``XML_LITE_MAX_BYTES``.
        ValueError: DTD/сущности или некорректный XML.
    """
    import io

    from lxml import etree

    hard = int(_setting("XML_LITE_MAX_BYTES", 200 * 1024 * 1024))
    if len(raw) > hard:
        raise XmlTooLarge(f"XML {len(raw) // 2 ** 20} МБ больше предела {hard // 2 ** 20} МБ")
    if b"<!DOCTYPE" in raw[:2048] or b"<!ENTITY" in raw[:4096]:
        raise ValueError("XML с DTD/сущностями не принимается")
    max_children = int(_setting("XML_LITE_MAX_CHILDREN", 200))
    max_text = int(_setting("XML_LITE_MAX_TEXT", 64 * 1024))
    dropped = cut = 0
    root = None
    try:
        # без сети, DTD и раскрытия сущностей; huge_tree — длинные тексты и глубокие деревья
        for event, el in etree.iterparse(io.BytesIO(raw), events=("start", "end"), resolve_entities=False,
                                         no_network=True, load_dtd=False, huge_tree=True):
            if event == "start":
                root = el if root is None else root
                continue
            if el.text and len(el.text) > max_text:
                el.text = el.text[:max_text]
                cut += 1
            parent = el.getparent()
            if parent is None or not isinstance(el.tag, str):   # корень, комментарии, инструкции
                continue
            # одноимённые дети, уже прочитанные у родителя (лишние удаляются сразу — их не больше предела + 1);
            # счётчик по id(parent) ненадёжен: обёртки элементов lxml создаются заново
            n = sum(1 for c in parent if c.tag == el.tag)
            if n > max_children:
                parent.remove(el)   # лишний повтор — сразу из дерева (освобождает память)
                dropped += 1
    except etree.XMLSyntaxError as e:
        raise ValueError(f"некорректный XML: {e}") from e
    if root is None:
        raise ValueError("пустой XML")
    reduced = etree.tostring(root, encoding="utf-8")
    if len(reduced) > MAX_XML_BYTES:   # огромным оказался не список, а что-то иное — полный разбор опасен
        raise XmlTooLarge(f"XML {len(raw) // 2 ** 20} МБ: после урезания повторов {len(reduced) // 2 ** 20} МБ")
    tag, version, body = parse_xml(reduced)
    body["_lite"] = {"size": len(raw), "dropped": dropped, "texts_cut": cut, "max_children": max_children}
    return tag, version, body

def strip_ignored(node: Any) -> Any:
    """Удаляет служебные поля (``IGNORED_KEYS``) на всех уровнях.

    Args:
        node: Узел.

    Returns:
        Any: Копия без служебных полей.
    """
    if isinstance(node, dict):
        return {k: strip_ignored(v) for k, v in node.items() if k not in IGNORED_KEYS}
    if isinstance(node, list):
        return [strip_ignored(v) for v in node]
    return node


# ------------------------------------------------------------------------- сравнение

def _item_key(item: Any, fields: Sequence[str]) -> Optional[str]:
    """Ключ элемента повторяющегося блока: ``поле=значение`` или ``None``."""
    if isinstance(item, dict):
        for f in fields:
            v = item.get(f)
            if v not in (None, "") and not isinstance(v, (dict, list)):
                return f"{f}={v}"
    return None


def _hash(item: Any) -> str:
    """Короткий хэш содержимого (ключ элемента без естественного ключа)."""
    return "#" + hashlib.sha1(json.dumps(item, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()[:8]


def flatten(node: Any, path: str = "", out: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Плоское представление «путь → значение» для сравнения версий.

    Повторяющиеся блоки индексируются естественным ключом (``sid``, ``ordinalNumber``, ``code``,
    ``url`` …), а не позицией: перестановка или вставка элемента не порождает ложных изменений.
    Одиночный элемент с ключом (``sid``, ``ordinalNumber``) индексируется так же, как в списке, —
    переход «один элемент → список» между версиями не даёт шума.

    Args:
        node: Узел.
        path: Путь родителя.
        out: Накопитель.

    Returns:
        Dict[str, Any]: Пути и скалярные значения.
    """
    out = {} if out is None else out
    if isinstance(node, dict):
        for k, v in node.items():
            p = f"{path}.{k}" if path else k
            if isinstance(v, dict) and _item_key(v, DICT_KEY_FIELDS):
                flatten([v], p, out)
            else:
                flatten(v, p, out)
    elif isinstance(node, list):
        if all(not isinstance(x, (dict, list)) for x in node):
            out[path] = "; ".join(sorted(str(x) for x in node if x not in (None, "")))
        else:
            used: Dict[str, int] = {}
            for item in node:
                key = _item_key(item, LIST_KEY_FIELDS) or _hash(item)
                if key in used:  # одинаковый ключ у разных элементов — различаем содержимым
                    used[key] += 1
                    key = f"{key}{_hash(item)}"
                else:
                    used[key] = 1
                flatten(item, f"{path}[{key}]", out)
    else:
        out[path] = node
    return out


def _num(v: Any) -> Optional[float]:
    """Число из значения XML (``"1 000,50"`` → 1000.5) или ``None``."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).replace(" ", "").replace(" ", "").replace(",", ".")
    if not re.fullmatch(r"-?\d+(?:\.\d+)?", s):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def label_for(path: str) -> Optional[str]:
    """Человекочитаемое название поля по последнему сегменту пути."""
    last = re.sub(r"\[.*?\]", "", path).split(".")[-1]
    return FIELD_LABELS.get(last)


def diff(old: Dict[str, Any], new: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Изменения между версиями документа.

    Args:
        old: Тело предыдущей версии (после :func:`strip_ignored`).
        new: Тело новой версии.

    Returns:
        List[Dict[str, Any]]: ``path``, ``label``, ``old``, ``new``, ``change`` (added / removed /
        modified), для чисел — ``delta`` и ``delta_pct``. Сначала поля с названиями.
    """
    a, b = flatten(old), flatten(new)
    changes: List[Dict[str, Any]] = []
    for path in sorted(set(a) | set(b)):
        o, n = a.get(path), b.get(path)
        if o == n or (o in (None, "") and n in (None, "")):
            continue
        change = "added" if path not in a else "removed" if path not in b else "modified"
        item: Dict[str, Any] = {"path": path, "label": label_for(path), "old": o, "new": n, "change": change}
        no, nn = _num(o), _num(n)
        if change == "modified" and no is not None and nn is not None:
            item["delta"] = round(nn - no, 2)
            item["delta_pct"] = round((nn - no) / no * 100, 2) if no else None
        changes.append(item)
    changes.sort(key=lambda c: (c["label"] is None, c["path"]))
    return changes


# --------------------------------------------------------------------------- сведения

def walk(node: Any, path: str = "") -> Iterator[Tuple[str, str, Any]]:
    """Обход дерева: ``(путь, имя поля, значение)`` для каждого поля."""
    if isinstance(node, dict):
        for k, v in node.items():
            p = f"{path}.{k}" if path else k
            yield p, k, v
            yield from walk(v, p)
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from walk(v, f"{path}[{i}]")


def find_values(body: Dict[str, Any], names: Iterable[str], path_re: Optional[str] = None) -> List[Tuple[str, Any]]:
    """Все скалярные значения полей с указанными именами (с фильтром по пути).

    Args:
        body: Тело документа.
        names: Имена полей.
        path_re: Регулярное выражение для пути (без учёта регистра).

    Returns:
        List[Tuple[str, Any]]: ``(путь, значение)``.
    """
    names = set(names)
    rx = re.compile(path_re, re.I) if path_re else None
    return [(p, v) for p, k, v in walk(body) if k in names and not isinstance(v, (dict, list))
            and v not in (None, "") and (rx is None or rx.search(p))]


def _first(body: Dict[str, Any], names: Iterable[str], path_re: Optional[str] = None,
           pred=None) -> Optional[Any]:
    """Первое значение поля (с фильтром по пути и предикату значения)."""
    for _, v in find_values(body, names, path_re):
        if pred is None or pred(str(v)):
            return v
    return None


def parse_ikz(ikz: Optional[str]) -> Optional[Dict[str, str]]:
    """Разбор ИКЗ (36 цифр, приказ Минфина № 567н).

    Позиции: 1–2 год; 3–22 ИКУ (1 знак уровня + ИНН 10 + КПП 9); 23–26 номер позиции плана-графика;
    27–29 порядковый номер закупки; 30–33 ОКПД2 (4 знака); 34–36 КВР.

    Args:
        ikz: ИКЗ.

    Returns:
        Optional[Dict[str, str]]: Части ИКЗ или ``None``, если формат не совпал.
    """
    s = re.sub(r"\D", "", str(ikz or ""))
    if len(s) != 36:
        return None
    return {"ikz": s, "year": "20" + s[0:2], "iku": s[2:22], "customer_inn": s[3:13], "customer_kpp": s[13:22],
            "plan_position": s[22:26], "purchase_no": s[26:29], "okpd2": s[29:33], "kvr": s[33:36]}


DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")


def acceptance_facts(body: Dict[str, Any]) -> Dict[str, Any]:
    """Фактические даты исполнения из сведений об исполнении (``contractProcedure``, документы ЦРК, 21.12.2026).

    Фактическая дата исполнения обязательства — дата подписания заказчиком документа о приёмке
    (``docAcceptance/deliveryAcceptDate``, в старых сведениях — ``docExecution``), а не дата размещения сведений в
    ЕИС: поле карточки ``ispolnenie.d_contr_fact`` содержит дату размещения (реестр замечаний, RM-001), и просрочка
    по нему завышается на срок размещения (5–10 рабочих дней). Без даты подписания берётся дата документа о
    приёмке (``documentDate``) — с пометкой источника.

    Returns:
        Dict[str, Any]: ``accept_dates`` (по возрастанию, до 20), ``accept_date`` (последняя), ``accept_date_source``
        (``deliveryAcceptDate`` / ``documentDate``); пусто — документов о приёмке нет.
    """
    signed, docs = set(), set()
    for path, k, v in walk(body):
        if not isinstance(v, (str, int)) or not re.search(r"docAcceptance|docExecution", path):
            continue
        m = DATE_RE.match(str(v))
        if not m:
            continue
        if k in ("deliveryAcceptDate", "deliveryAcceptDateEDI"):
            signed.add(m.group(1))
        elif k == "documentDate":
            docs.add(m.group(1))
    dates, src = (signed, "deliveryAcceptDate") if signed else (docs, "documentDate")
    if not dates:
        return {}
    ordered = sorted(dates)
    return {"accept_dates": ordered[-20:], "accept_date": ordered[-1], "accept_date_source": src}


def extract_facts(tag: str, body: Dict[str, Any]) -> Dict[str, Any]:
    """Ключевые сведения документа (номера, ИКЗ, стороны, суммы, даты, основания изменения/расторжения).

    Ищутся по именам полей во всём документе: схемы ЕИС разных типов кладут одно и то же в разные места.

    Args:
        tag: Тег документа.
        body: Нормализованное тело (до удаления служебных полей).

    Returns:
        Dict[str, Any]: Найденные сведения (отсутствующие — не включаются).
    """
    f: Dict[str, Any] = {"xml_tag": tag}
    f["purchase_number"] = _first(body, ["purchaseNumber", "notificationNumber"], pred=lambda v: re.fullmatch(r"\d{11,19}", v))
    f["contract_reg_number"] = _first(body, ["regNum", "contractRegNum", "reestrNumber"], pred=lambda v: re.fullmatch(r"\d{19}", v))
    ikz = _first(body, ["IKZ", "ikz", "purchaseCode", "IKZCode"], pred=lambda v: len(re.sub(r"\D", "", v)) == 36)
    if ikz:
        f["ikz"] = re.sub(r"\D", "", str(ikz))
        f["ikz_parts"] = parse_ikz(ikz)
    f["max_price"] = _num(_first(body, ["maxPrice"]))
    f["price"] = _num(_first(body, ["price", "priceRUR"], path_re=r"price"))
    f["currency"] = _first(body, ["code"], path_re=r"currency")
    f["placing_way"] = _first(body, ["name"], path_re=r"placingWay")
    f["placing_way_code"] = _first(body, ["code"], path_re=r"placingWay")
    f["subject"] = _first(body, ["purchaseObjectInfo", "contractSubject", "subject"])
    f["published_at"] = _first(body, ["publishDTInEIS", "docPublishDTInEIS", "publishDate", "docPublishDate"])
    # протоколы и уведомления без даты публикации (fcsPlacementResult, fcsProposalsResult,
    # contractAvailableForElAct — 87 XML за 03.07 и 06.07 без event_at, 422 API 26.10.2026)
    f["doc_date"] = _first(body, ["createDate", "createDT", "docDate", "protocolDate", "versionDate", "changeDate",
                                  "modificationDate"])
    f["sign_date"] = _first(body, ["signDate", "conclusionDate"])
    f["applications_end"] = _first(body, ["endDT"], path_re=r"collecting|procedure")
    f["execution_end"] = _first(body, ["endDate"], path_re=r"execution|period")
    f["customer_reg_num"] = _first(body, ["regNum"], path_re=r"customer", pred=lambda v: re.fullmatch(r"\d{11}", v))
    f["customer_inn"] = _first(body, ["INN", "inn"], path_re=r"customer")
    f["customer_kpp"] = _first(body, ["KPP", "kpp"], path_re=r"customer")
    # 28.12.2026: в извещениях первым ИНН по пути «customer» оказывался чужой (9710062939 у 1602 карточек 91
    # заказчика на проде — из блоков требований/реквизитов, а не сам заказчик). Заказчик закупки — тот, чей ИНН в ИКЗ
    # (приказ Минфина № 567н): при ИКЗ берём его, путь — только без ИКЗ
    ikz_inn = (f.get("ikz_parts") or {}).get("customer_inn")
    if ikz_inn and re.match(r"(epNotification|fcsNotification|purchaseNotice)", tag or ""):
        f["customer_inn"], f["customer_kpp"] = ikz_inn, (f.get("ikz_parts") or {}).get("customer_kpp")
    f["supplier_inn"] = _first(body, ["INN", "inn"], path_re=r"supplier|participant|winner")
    f["supplier_name"] = _first(body, ["fullName", "shortName", "organizationName"], path_re=r"supplier|participant|winner")
    mod = [v for p, k, v in walk(body) if k == "modification" and isinstance(v, (dict, list))]
    if mod:
        m = mod[0] if isinstance(mod[0], dict) else (mod[0][0] if mod[0] else {})
        f["modification_reason_code"] = _first(m, ["code"], path_re=r"reason|base")
        f["modification_reason"] = _first(m, ["name", "info", "description"], path_re=r"reason|base") or _first(m, ["info", "description"])
    term = [v for p, k, v in walk(body) if k in ("termination", "contractTermination") and isinstance(v, dict)]
    if term:
        f["termination_reason_code"] = _first(term[0], ["code"])
        f["termination_reason"] = _first(term[0], ["name", "reason"])
        f["termination_date"] = _first(term[0], ["terminationDate", "date", "paid"])
    f["final_stage"] = str(_first(body, ["finalStageExecution", "isFinalStage", "finalStage"]) or "").lower() == "true" or None
    # отмена документа о приёмке / сведений об исполнении — не приёмка (28.12.2026: cem…DocAcceptanceCancel)
    if "Cancel" not in (tag or ""):
        f.update(acceptance_facts(body))
    # checkResult — и решение по жалобе (есть блок complaint), и результат внеплановой проверки (base/unplannedCheck)
    if tag == "checkResult" and not isinstance(body.get("complaint"), dict):
        f.update(check_facts(body))
    f.update(check_cancel_facts(tag, body))
    f["refusal_side"] = refusal_side(tag, body)
    if "omplaint" in tag or tag == "tenderSuspension" or (tag == "checkResult" and isinstance(body.get("complaint"), dict)):
        f.update(complaint_facts(tag, body))
        # заказчик в жалобе не указан (в indicted — оператор площадки, комиссия или заказчик): берём из ИКЗ
        if not f.get("customer_inn") and (f.get("ikz_parts") or {}).get("customer_inn"):
            f["customer_inn"] = f["ikz_parts"]["customer_inn"]
            f["customer_kpp"] = f["ikz_parts"].get("customer_kpp")
    return {k: v for k, v in f.items() if v not in (None, "", [])}


# Кто принял решение об одностороннем отказе. В РНП включают поставщика при отказе ЗАКАЗЧИКА из-за существенного
# нарушения (ч. 16 ст. 95 44-ФЗ); отказ поставщика (ч. 19 ст. 95) к РНП не ведёт.
# 10.12.2026: сторону задаёт тип документа — спецификация ЕИС «Интеграционные контроли … Односторонний отказ (РДИК)»:
# contractProcedureUnilateralRefusal — решение, «сформированное заказчиком», parContractProcedureUnilateralRefusal —
# «сформированное поставщиком» (20 реальных решений выгрузки Москвы 26.10.2026 — все заказчика). Разбор тела
# (причина, получатель, формулировки) — только для документов, где тег стороны не задаёт: сведения об одностороннем
# расторжении в ЦРК (cemContractTeminationUnilateralRefusal — так в спецификации, ceContractTerminationUnilateral-
# Refusal — схемы 17.0), их размещает заказчик о решении любой стороны.
REFUSAL_TAG_RE = re.compile(r"UnilateralRefusal$")
REFUSAL_TAG_SIDES = {"contractProcedureUnilateralRefusal": "customer",
                     "parContractProcedureUnilateralRefusal": "supplier"}
REFUSAL_SIDE_FIELDS_RE = re.compile(r"^(initiator|decisionMaker|decisionAuthor|refusalSide|refusalBy|side|partyType|"
                                    r"refusalInitiator|refusalParty|initiatorType)$", re.I)
REFUSAL_SIDE_VALUES = (("supplier", re.compile(r"^(S|P|SUPPLIER|PARTICIPANT|EXECUTOR|CONTRACTOR)$|поставщик|"
                                               r"подрядчик|исполнител", re.I)),
                       ("customer", re.compile(r"^(C|CUSTOMER)$|заказчик", re.I)))
REFUSAL_SUPPLIER_TEXT_RE = re.compile(r"(решени\w*|отказ\w*)\s+поставщика|поставщик\w*\s*\(подрядчик\w*,?\s*"
                                      r"исполнител\w*\)\s+об\s+одностороннем|supplierRefusal|refusalSupplier", re.I)
REFUSAL_CUSTOMER_TEXT_RE = re.compile(r"(решени\w*|отказ\w*)\s+заказчика\s+об\s+одностороннем|customerRefusal|"
                                      r"refusalCustomer", re.I)


REFUSAL_REASON_CUSTOMER_RE = re.compile(r"вин\w*\s+(поставщик|подрядчик|исполнител)|по\s+инициативе\s+заказчик|"
                                        r"заказчик\w*\s+принят\w*\s+решени", re.I)
REFUSAL_REASON_SUPPLIER_RE = re.compile(r"вин\w*\s+заказчик|по\s+инициативе\s+(поставщик|подрядчик|исполнител)|"
                                        r"(поставщик|подрядчик|исполнител)\w*\s+принят\w*\s+решени", re.I)


def _norm_name(v: Any) -> str:
    """Наименование для сравнения: только буквы и цифры, верхний регистр."""
    return re.sub(r"[^0-9A-ZА-ЯЁ]", "", str(v or "").upper())


def _participant_names(body: Dict[str, Any]) -> List[str]:
    """Наименования участника контракта из ``commonInfo/participantInfo`` (юрлицо — полное и фирменное, физлицо и
    ИП — фамилия, имя, отчество)."""
    part = (body.get("commonInfo") or {}).get("participantInfo") or {}
    out = []
    for _, k, v in walk(part):
        if k in ("fullName", "firmName", "shortName") and isinstance(v, str):
            out.append(v)
    for _, k, v in walk(part):
        if k == "nameInfo" and isinstance(v, dict):
            out.append(" ".join(str(v.get(x) or "") for x in ("lastName", "firstName", "middleName")))
    return [n for n in (_norm_name(x) for x in out) if n]


def refusal_side(tag: str, body: Dict[str, Any]) -> Optional[str]:
    """Сторона одностороннего отказа от исполнения контракта: ``customer`` / ``supplier`` / ``None`` (не определена).

    0. Тег документа (``REFUSAL_TAG_SIDES``, 10.12.2026): решение заказчика и решение поставщика — разные типы
       документов ЕИС. Признаки ниже — для сведений о расторжении в ЦРК, где тег стороны не задаёт.

    Поля «кто принял решение» в схеме нет (URTypes, 16.3). В ``commonInfo/participantInfo`` — всегда поставщик
    (участник контракта), в ``printFormFieldsInfo/recipientName`` — получатель решения. Признаки по порядку:

    1. ``commonInfo/terminationReason``: «По вине поставщика», «Заказчиком принято решение …», «по инициативе
       Заказчика» — заказчик; «по вине заказчика», «по инициативе поставщика» — поставщик;
    2. получатель — сам поставщик (``recipientName`` совпадает с наименованием из ``participantInfo``) — решение
       заказчика; получатель другой (заказчик) — решение поставщика;
    3. поле-инициатор (``initiator``, ``decisionMaker`` …) и формулировки «решение заказчика / поставщика
       (подрядчика, исполнителя) об одностороннем отказе» в тексте.

    Args:
        tag: Тег документа.
        body: Нормализованное тело XML.

    Returns:
        Optional[str]: Сторона или ``None``.
    """
    if not REFUSAL_TAG_RE.search(tag or ""):
        return None
    if tag in REFUSAL_TAG_SIDES:
        return REFUSAL_TAG_SIDES[tag]
    reason = str((body.get("commonInfo") or {}).get("terminationReason") or "")
    if REFUSAL_REASON_CUSTOMER_RE.search(reason) and not REFUSAL_REASON_SUPPLIER_RE.search(reason):
        return "customer"
    if REFUSAL_REASON_SUPPLIER_RE.search(reason) and not REFUSAL_REASON_CUSTOMER_RE.search(reason):
        return "supplier"
    recipient = _norm_name(_first(body, ["recipientName"]))
    names = _participant_names(body)
    if recipient and names:
        same = any(n == recipient or n.startswith(recipient) or recipient.startswith(n) for n in names)
        return "customer" if same else "supplier"
    for path, key, val in walk(body):
        if isinstance(val, (dict, list)) or val in (None, ""):
            continue
        if REFUSAL_SIDE_FIELDS_RE.search(key):
            for side, rx in REFUSAL_SIDE_VALUES:
                if rx.search(str(val).strip()):
                    return side
    # блоки с данными поставщика есть и в решении заказчика (контрагент) — по наличию «supplier» сторону не судим
    text = " ".join(str(v) for _, _, v in walk(body) if isinstance(v, str))
    keys = " ".join(k for _, k, _ in walk(body))
    sup = REFUSAL_SUPPLIER_TEXT_RE.search(text) or REFUSAL_SUPPLIER_TEXT_RE.search(keys)
    cus = REFUSAL_CUSTOMER_TEXT_RE.search(text) or REFUSAL_CUSTOMER_TEXT_RE.search(keys)
    if sup and not cus:
        return "supplier"
    if cus and not sup:
        return "customer"
    return None


# Итог рассмотрения жалобы: коды ЕИС (complResult / checkResult …) и формулировки решений
COMPLAINT_RESULTS = (
    ("unfounded", re.compile(r"NOT_CONFIRMED|NO_VIOLATION|NOT_VALID|UNFOUNDED|REJECT|необоснован", re.I)),
    ("partly", re.compile(r"PARTIAL|PARTLY|частично", re.I)),
    ("returned", re.compile(r"RETURN|NOT_CONSIDER|возвра|без рассмотрения", re.I)),
    ("justified", re.compile(r"CONFIRMED|VIOLATION|VALID|JUSTIFIED|обоснован", re.I)),
)
# номер жалобы: 44-ФЗ — 18 цифр (202600100161005752), 223-ФЗ — «дата.номер» (19.10.2026.307017)
COMPLAINANT_IN_FILE_RE = re.compile(r"по\s+(?:жалобе|делу)\s+(.+?)\s+от\s+\d", re.I)
COMPLAINT_NUMBER_RE = re.compile(r"\d{18}|\d{2}\.\d{2}\.\d{4}\.\d+")
# номер проверки/результата: длинный числовой (202600100161018148), числовой с кириллической буквой у
# региональных органов (2026452А3086001084), либо «слэш»-формат приказа/проверки (ЕИ/50335/22, 26/44/104/621).
# Шире COMPLAINT_NUMBER_RE: москомконтроль и отмены проверок используют номера не из 18 цифр, и без этого
# такие проверки выпадали из checks_recent.sql и ежедневного прогона (check_number IS NULL).
# 24.12.2026 (сверка с РАО): у региональных органов в номере несколько букв, кириллица и латиница вперемешку —
# 2026113ИЧ6Ц9000008, 2026343ИJ9Н7000007: буквенно-цифровой номер от 4 цифр в начале и в конце
CHECK_NUMBER_RE = re.compile(r"\d{10,}|\d{4,}[0-9А-Яа-яЁёA-Za-z]*[А-Яа-яЁёA-Za-z][0-9А-Яа-яЁёA-Za-z]*\d{4,}"
                             r"|[0-9A-Za-zА-Яа-я]+(?:[/-][0-9A-Za-zА-Яа-я]+)+")


CHECK_RESULTS = (("no_violations", re.compile(r"NO_VIOLATION|NOT_VIOLATION|WITHOUT", re.I)),
                 ("violations", re.compile(r"VIOLATION", re.I)))


def _common_reg(body: Dict[str, Any]) -> Optional[str]:
    """``commonInfo/regNumber`` документа (номер результата, отмены или проверки), если похож на номер проверки."""
    ci = body.get("commonInfo") if isinstance(body.get("commonInfo"), dict) else {}
    # у unplannedCheckCancel номер — в корневом regNumber, без commonInfo (сверка с РАО 24.12.2026, XML 180000)
    for v in (ci.get("regNumber"), body.get("regNumber")):
        v = str(v or "").strip()
        if v and CHECK_NUMBER_RE.fullmatch(v):
            return v
    return None


def _check_num(v: Any) -> Optional[str]:
    """Строка номера проверки, если похожа на номер."""
    v = str(v or "").strip()
    return v if v and CHECK_NUMBER_RE.fullmatch(v) else None


# предписание в результате: в решении, в акте или отдельным блоком (проверка по жалобе) — 24.12.2026
PRESCRIPTION_KEYS = ("decisionPrescription", "actPrescription", "prescription")


def _prescription(node: Any) -> Tuple[bool, Optional[str]]:
    """Есть ли предписание и его дата (первая найденная)."""
    for _, k, v in walk(node):
        if k in PRESCRIPTION_KEYS and v not in (None, "", {}, []) and str(v).lower() not in ("false", "0"):
            date = _first(v, ["prescriptionDate", "date", "docDate"]) if isinstance(v, (dict, list)) else None
            return True, (str(date)[:10] if date else None)
    return False, None


# Отмены по проверкам (23.12.2026, ТЗ «ЦРК и проверки ЕИС» от 22.12.2026, XSD 16.3):
# checkResultCancel — commonInfo/regNumber = номер отменяемого РЕЗУЛЬТАТА (остальные результаты проверки в силе);
# unplannedCheckCancel — commonInfo/regNumber = реестровый номер ПРОВЕРКИ (снимаются начало и все её результаты).
CHECK_CANCEL_TAGS = {"checkResultCancel": "result", "closedCheckResultCancel": "result",
                     "unplannedCheckCancel": "check", "closedUnplannedCheckCancel": "check"}


def check_cancel_facts(tag: str, body: Dict[str, Any]) -> Dict[str, Any]:
    """Отмена результата или всей внеплановой проверки.

    Args:
        tag: Тег документа (:data:`CHECK_CANCEL_TAGS`).
        body: Нормализованное тело.

    Returns:
        Dict[str, Any]: ``check_cancel`` (``result`` / ``check``) и ``check_result_number`` (отмена результата) или
        ``check_number`` (отмена проверки); пусто — тег не отмена или номера нет.
    """
    kind = CHECK_CANCEL_TAGS.get(tag)
    num = _common_reg(body) if kind else None
    if not num:
        return {}
    return {"check_cancel": kind, ("check_result_number" if kind == "result" else "check_number"): num}


def check_facts(body: Dict[str, Any]) -> Dict[str, Any]:
    """Результат внеплановой проверки контрольного органа (``checkResult`` без блока ``complaint``, схема 16.3).

    Одна проверка охватывает много закупок (``base/unplannedCheck/orders[]``), поэтому список закупок и заказчиков
    (из ИКЗ) сохраняется целиком — по нему проверка связывается со всеми закупками, а не только с той, к которой
    привязан XML (проверено на результате ФАС России от 27.10.2026: 13+ закупок, VIOLATIONS, предписание).

    Args:
        body: Нормализованное тело.

    Returns:
        Dict[str, Any]: ``check_number``, ``check_version`` (номер редакции результата), ``check_result``
        (``violations`` / ``no_violations``), ``check_result_code``,
        ``check_prescription``, ``check_decision_date``, ``check_inspection_type``, ``check_subjects``
        (``role``, ``inn``, ``kpp``, ``name``), ``check_purchases`` (номера), ``check_customer_inns`` (ИНН заказчиков
        из ИКЗ).
    """
    # три формы основания (сверка с РАО 24.12.2026): base/unplannedCheck — обычная внеплановая (номер проверки —
    # её regNumber); base/unplannedCheckComplaint — внеплановая по жалобе (номер проверки — unplannedCheckRegNumber,
    # regNumber внутри — номер жалобы; закупки — в checkedObject); base/plannedCheck — плановая (checkNumber,
    # checkSubject), риска закупке не даёт, владелец — заказчик (M1)
    base = body.get("base") if isinstance(body.get("base"), dict) else {}
    form, uc = "unplanned", None
    for key, kind in (("unplannedCheck", "unplanned"), ("unplannedCheckComplaint", "unplanned_complaint"),
                      ("plannedCheck", "planned")):
        node = base.get(key) if isinstance(base.get(key), dict) else \
            next((v for p, k, v in walk(body) if k == key and isinstance(v, dict)), None)
        if node is not None:
            form, uc = kind, node
            break
    uc = uc if uc is not None else body
    code = _first(uc, ["checkResult"]) or _first(body, ["checkResult"], pred=lambda v: "VIOLATION" in v.upper())
    # версия редакции результата (commonInfo/versionNumber): по ней выбираем актуальную запись при дедупликации
    ver = (body.get("commonInfo") or {}).get("versionNumber") if isinstance(body.get("commonInfo"), dict) else None
    try:
        ver = int(ver) if ver not in (None, "") else None
    except (TypeError, ValueError):
        ver = None
    subjects = []
    for p, k, v in walk(uc.get("checkSubjects") or uc.get("checkSubject") or {}):
        if isinstance(v, dict) and (v.get("INN") or v.get("inn")):
            subjects.append({"role": re.sub(r"New$", "", k), "inn": str(v.get("INN") or v.get("inn")),
                             "kpp": v.get("KPP") or v.get("kpp"), "name": v.get("shortName") or v.get("fullName")})
    purchases, inns = [], []
    # у проверки по жалобе закупки — в checkedObject вне основания: смотрим всё тело
    scope = body if form == "unplanned_complaint" else uc
    for p, k, v in walk(scope):
        if k == "purchaseNumber" and re.fullmatch(r"\d{11,19}", str(v or "")) and str(v) not in purchases:
            purchases.append(str(v))
        if k == "purchaseCode":
            # у совместной закупки несколько purchaseCode — xmltodict отдаёт их списком, поэтому
            # разбираем и скаляр, и список (иначе ИНН заказчиков совместных закупок терялись: 36 из 80)
            for code_val in (v if isinstance(v, list) else [v]):
                parts = parse_ikz(code_val)
                if parts and parts["customer_inn"] not in inns:
                    inns.append(parts["customer_inn"])
    if form == "unplanned_complaint":
        check_no = _check_num(uc.get("unplannedCheckRegNumber")) or _first(uc, ["unplannedCheckRegNumber"])
        complaint_no = _check_num(uc.get("regNumber"))
    elif form == "planned":
        check_no, complaint_no = _check_num(uc.get("checkNumber")) or _first(uc, ["checkNumber"]), None
    else:
        check_no, complaint_no = _first(uc, ["regNumber"], pred=lambda v: CHECK_NUMBER_RE.fullmatch(v)), None
    has_presc, presc_date = _prescription(body)
    f = {"check_number": check_no,
         # номер самого результата (commonInfo/regNumber, 23.12.2026): у одной проверки бывает несколько
         # результатов — ключ результата, по нему же checkResultCancel снимает именно его
         "check_result_number": _common_reg(body),
         "check_type": form,
         "check_complaint_number": complaint_no,
         "check_version": ver,
         "check_result_code": code,
         "check_result": next((k for k, rx in CHECK_RESULTS if rx.search(str(code or ""))), None),
         # предписание — decisionPrescription, actPrescription или prescription (24.12.2026: раньше только первое)
         "check_prescription": has_presc,
         "check_prescription_date": presc_date,
         # дата решения, а при его отсутствии — дата акта (у региональных органов вместо decision — act)
         "check_decision_date": (_first(uc, ["decisionDate"], path_re=r"decision")
                                 or _first(uc, ["actDate"], path_re=r"act")
                                 or _first(body, ["decisionDate"], path_re=r"decision")
                                 or _first(body, ["actDate"], path_re=r"act")),
         "check_inspection_type": _first(uc, ["inspectionType"]),
         "check_subjects": subjects, "check_purchases": purchases, "check_customer_inns": inns}
    return {k: v for k, v in f.items() if v not in (None, "", [])}


def complaint_facts(tag: str, body: Dict[str, Any]) -> Dict[str, Any]:
    """Сведения жалобы: заявитель (раскрывается только в жалобе — участники процедур скрыты), номер, на кого
    подана, предмет, итог.

    Разбор проверен на XML ЕИС ``complaint``, ``complaintCancel``, ``tenderSuspension`` (схема 16.1, 28.10.2026):

    - заявитель — ``applicantNew/legalEntity`` (``INN``, ``KPP``, ``fullName``) или ``individualPerson`` /
      ``individualBusinessman``; в ``complaintCancel`` — только наименование (``name`` верхнего уровня);
    - номер жалобы — 18 цифр: ``commonInfo/regNumber``, ``regNumber``, ``complaintNumber`` (у документов одной
      жалобы он общий — по нему отзыв и решение сводятся с жалобой);
    - на кого подана — первый элемент ``indicted`` (``EP`` — оператор площадки, ``customer``, ``commission`` …);
    - отзыв — тег ``complaintCancel`` / ``complaintWithdraw``;
    - решение 223-ФЗ (``complaintDecision``, TFF-16.2) — ``complaintDecisionData``: ``registrationNumber``
      (номер жалобы «19.10.2026.307017»), ``complaintDecisionSolution`` (``CONFIRMED`` — обоснована …),
      ``complaintDecisionViolation`` (``Y`` / ``N`` — выявлены ли нарушения); заявителя и закупки в решении нет —
      оно сводится с жалобой по номеру;
    - решение по жалобе 44-ФЗ — ``checkResult`` с блоком ``complaint`` (16.3, решения УФАС по г. Москве 23–26.10.2026):
      ``complaint/regNumber`` — номер жалобы (``commonInfo/regNumber`` — номер самого решения), ``complaintResult``
      (``COMPLAINT_VIOLATIONS`` / ``COMPLAINT_NO_VIOLATIONS``), ``complaintResultInfo`` («Жалоба признана
      обоснованной»), заказчик — ``checkSubjects/subjectComplaint/customerNew``, закупка — ``checkedObject``;
      заявитель — только в имени файла решения. ``checkResult`` без ``complaint`` (``base/unplannedCheck``) —
      результат внеплановой проверки, не жалоба.

    Args:
        tag: Тег документа.
        body: Нормализованное тело.

    Returns:
        Dict[str, Any]: ``complainant_inn``, ``complainant_kpp``, ``complainant_name``, ``complaint_number``,
        ``complaint_target``, ``complaint_subject``, ``complaint_result`` (``justified`` / ``partly`` / ``unfounded``
        / ``returned`` / ``withdrawn``), ``complaint_result_text``.
    """
    who = r"applicant|complainant|declarant"
    indicted = next((v for p, k, v in walk(body) if k == "indicted" and isinstance(v, dict)), None)
    f: Dict[str, Any] = {
        "complainant_inn": _first(body, ["INN", "inn"], path_re=who, pred=lambda v: re.fullmatch(r"\d{10}|\d{12}", v)),
        "complainant_kpp": _first(body, ["KPP", "kpp"], path_re=who),
        "complainant_name": _first(body, ["fullName", "shortName", "organizationName", "lastName"], path_re=who),
        # checkResult: commonInfo/regNumber — номер самого решения, номер жалобы — complaint/regNumber
        "complaint_number": _first(body, ["complaintNumber"], pred=lambda v: COMPLAINT_NUMBER_RE.fullmatch(v))
        or _first(body, ["regNumber"], path_re=r"(^|\.)complaint\.regNumber$", pred=lambda v: COMPLAINT_NUMBER_RE.fullmatch(v))
        or _first(body, ["regNumber"], pred=lambda v: COMPLAINT_NUMBER_RE.fullmatch(v))
        or _first(body, ["registrationNumber"], path_re=r"complaint", pred=lambda v: COMPLAINT_NUMBER_RE.fullmatch(v)),
        "complaint_target": next(iter(indicted), None) if indicted else None,
        "complaint_subject": _first(body, ["shortName"], path_re=r"appealActionInfo"),
        # tenderSuspension: action — SUSPEND (приостановка закупки) / REOPENING (возобновление), 11.11.2026
        "suspension_action": (str(body.get("action")).upper() if tag == "tenderSuspension" and body.get("action")
                              else None),
    }
    if not f["complaint_target"]:
        subj = next((v for p, k, v in walk(body) if k == "subjectComplaint" and isinstance(v, dict)), None)
        if subj:
            f["complaint_target"] = re.sub(r"New$", "", next(iter(subj), "")) or None
    if not f["complainant_name"] and "Cancel" in tag and isinstance(body.get("name"), str):
        f["complainant_name"] = body["name"]
    if not f["complainant_name"] and tag == "checkResult":
        # в решении заявитель — только в имени файла: «Решение по жалобе ООО «Медея» от 23.10.2026.pdf»
        m = next((COMPLAINANT_IN_FILE_RE.search(str(v)) for _, v in find_values(body, ["fileName", "docDescription"])
                  if COMPLAINANT_IN_FILE_RE.search(str(v))), None)
        if m:
            f["complainant_name"] = m.group(1).strip()
    if "ithdraw" in tag or "Cancel" in tag:
        f["complaint_result"] = "withdrawn"
        return f
    # 223-ФЗ: complaintDecisionSolution (CONFIRMED …) и complaintDecisionViolation (Y / N) — решение УФАС
    # 19.10.2026.307017 от 27.10.2026; 44-ФЗ — complResult / checkResult
    # по приоритету имён, а не по порядку в документе: в checkResult есть и complaintResult, и checkResult
    raw = next((v for v in (_first(body, [n], pred=lambda v: len(v) < 400) for n in (
        "complaintDecisionSolution", "complaintResult", "complResult", "checkResult", "decisionType", "result"))
        if v is not None), None)
    info = _first(body, ["complaintResultInfo"])
    if info:
        f["complaint_result_info"] = str(info)[:200]
    if raw is not None:
        f["complaint_result_text"] = str(raw)[:200]
        f["complaint_result"] = next((k for k, rx in COMPLAINT_RESULTS if rx.search(str(raw))), None)
    violation = str(_first(body, ["complaintDecisionViolation"]) or "").upper()
    if violation:
        f["complaint_violation"] = violation == "Y"
        if not f.get("complaint_result") and violation in ("Y", "N"):
            f["complaint_result"] = "justified" if violation == "Y" else "unfounded"
    return f


def attachments(body: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Приложенные файлы: узлы со ссылкой (``url``) и именем или описанием документа.

    Args:
        body: Нормализованное тело.

    Returns:
        List[Dict[str, Any]]: ``url``, ``file_name``, ``description``, ``content_id``, ``path``,
        ``index`` (порядковый номер вложения в XML).
    """
    out, seen = [], set()

    def visit(node: Any, path: str) -> None:
        """Рекурсивный поиск узлов-вложений."""
        if isinstance(node, dict):
            url = node.get("url")
            if isinstance(url, str) and url and (node.get("fileName") or node.get("docDescription")):
                if url not in seen:
                    seen.add(url)
                    out.append({"url": url, "file_name": node.get("fileName"), "description": node.get("docDescription"),
                                "content_id": node.get("publishedContentId"), "path": path, "index": len(out)})
            for k, v in node.items():
                visit(v, f"{path}.{k}" if path else k)
        elif isinstance(node, list):
            for v in node:
                visit(v, path)

    visit(body, "")
    return out


REPLACE_MIN_SCORE = 0.5
_NUM_RE = re.compile(r"^\s*(\d+(?:\.\d+)*)[.)]?\s*")


def _att_name(att: Dict[str, Any]) -> str:
    """Имя вложения для сравнения: описание или имя файла без расширения, нумерации и регистра."""
    name = att.get("description") or re.sub(r"\.[A-Za-z0-9]{2,5}$", "", att.get("file_name") or "")
    return re.sub(r"\s+", " ", _NUM_RE.sub("", name)).strip().lower()


def _att_number(att: Dict[str, Any]) -> Optional[str]:
    """Номер вложения в начале имени («3.», «3)», «2.1») или ``None``."""
    m = _NUM_RE.match(att.get("description") or att.get("file_name") or "")
    return m.group(1) if m else None


def replacement_score(old: Dict[str, Any], new: Dict[str, Any]) -> float:
    """Насколько вероятно, что вложение ``new`` — новая редакция ``old``, если сменились ссылка и имя.

    Признаки: одинаковый тип документа по имени (``doc_kind.type_by_name``) — 0,5; одинаковый номер
    в начале имени («3.») — 0,3 (разный — минус 0,3); похожесть имён (``SequenceMatcher``) — до 0,5; та же позиция в списке
    вложений — 0,2. Разные типы по имени — минус 0,5. Одинаковые имена с разными номерами
    («1. Приложение», «2. Приложение») — не замена.

    Args:
        old: Вложение предыдущей версии.
        new: Вложение новой версии.

    Returns:
        float: Оценка (замена — от ``REPLACE_MIN_SCORE``).
    """
    from difflib import SequenceMatcher

    from risk_monitoring import doc_kind

    score = 0.0
    t_old = doc_kind.type_by_name(old.get("description") or old.get("file_name"))
    t_new = doc_kind.type_by_name(new.get("description") or new.get("file_name"))
    if t_old and t_new:
        score += 0.5 if t_old == t_new else -0.5
    n_old, n_new = _att_number(old), _att_number(new)
    if n_old and n_new:
        score += 0.3 if n_old == n_new else -0.3
    a, b = _att_name(old), _att_name(new)
    ratio = SequenceMatcher(None, a, b).ratio() if a and b else 0.0
    if n_old and n_new and n_old != n_new and ratio >= 0.95:
        return 0.0  # «1. Приложение …» и «2. Приложение …» — разные документы одной серии
    score += 0.5 * ratio
    if old.get("index") is not None and old.get("index") == new.get("index"):
        score += 0.2
    return round(score, 3)


def document_changes(old: Optional[List[Dict[str, Any]]], new: List[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    """Изменения приложенных файлов между версиями: добавлены, удалены, заменены.

    Замена — удалённый и добавленный файл:

    1. с тем же именем файла или описанием (``matched_by = name``);
    2. иначе — с наибольшей оценкой ``replacement_score`` не ниже 0,5 (``matched_by = similar``): у новой
       редакции могут смениться и ссылка, и имя («3.Требование к содер., составу заявки….docx» →
       «3. Требования к содержанию, составу заявки и инструкция….doc»).

    Args:
        old: Вложения предыдущей версии (``None`` — предыдущей версии нет: все файлы новые).
        new: Вложения новой версии.

    Returns:
        Dict[str, List]: ``added``, ``removed``, ``replaced`` (``{"before", "after", "matched_by", "score"}``).
    """
    old = old or []
    old_urls, new_urls = {a["url"] for a in old}, {a["url"] for a in new}
    added = [a for a in new if a["url"] not in old_urls]
    removed = [a for a in old if a["url"] not in new_urls]
    replaced = []
    for r in list(removed):
        key = (r.get("file_name") or "").lower(), (r.get("description") or "").lower()
        for a in list(added):
            if (key[0] and key[0] == (a.get("file_name") or "").lower()) or (key[1] and key[1] == (a.get("description") or "").lower()):
                replaced.append({"before": r, "after": a, "matched_by": "name", "score": 1.0})
                removed.remove(r)
                added.remove(a)
                break
    pairs = sorted(((replacement_score(r, a), i, j) for i, r in enumerate(removed) for j, a in enumerate(added)),
                   key=lambda t: -t[0])
    used_r, used_a = set(), set()
    for score, i, j in pairs:
        if score < REPLACE_MIN_SCORE:
            break
        if i in used_r or j in used_a:
            continue
        used_r.add(i)
        used_a.add(j)
        replaced.append({"before": removed[i], "after": added[j], "matched_by": "similar", "score": score})
    removed = [r for i, r in enumerate(removed) if i not in used_r]
    added = [a for j, a in enumerate(added) if j not in used_a]
    return {"added": added, "removed": removed, "replaced": replaced}


# ------------------------------------------------------------------------ классификация

PRICE_SUBTYPES = {"PUR-003", "CON-002"}


def _price_changed(c: Dict[str, Any]) -> bool:
    """Изменение цены — оба значения числа и они различаются."""
    old, new = _num(c.get("old")), _num(c.get("new"))
    return old is not None and new is not None and abs(old - new) > 0.005


def subtypes(tag: str, changes: Sequence[Dict[str, Any]]) -> List[str]:
    """Подтипы события по путям изменений (концепция, гл. 11.4–11.5).

    Args:
        tag: Тег документа.
        changes: Изменения (:func:`diff`).

    Returns:
        List[str]: Коды подтипов без повторов, в порядке важности.
    """
    rules = NOTICE_SUBTYPES if tag in risk_catalog.NOTICE_TAGS else CONTRACT_SUBTYPES if tag in risk_catalog.CONTRACT_TAGS else []
    found: List[str] = []
    for c in changes:
        p = c["path"].lower()
        for rx, code in rules:
            if code in PRICE_SUBTYPES and re.search(rx, p) and not _price_changed(c):
                break   # цена «появилась» или «исчезла» при перестройке XML, а не изменилась (2893, 20.10.2026)
            if re.search(rx, p) and code not in found:
                found.append(code)
                break
    order = risk_catalog.IMPORTANCE_ORDER
    found.sort(key=lambda code: -order.index(risk_catalog.event_card(code)["importance"]))
    return found


def classify(tag: str, version: Optional[int], has_previous: bool, changes: Sequence[Dict[str, Any]],
             facts: Dict[str, Any], doc_changes: Optional[Dict[str, List]] = None) -> Dict[str, Any]:
    """Тип события по тегу корня, версии и изменениям.

    Извещение версии 0 — «Опубликована закупка»; больше 0 — «Изменена закупка» с подтипами
    (НМЦК, сроки, обеспечение/аванс, документация). Контракт версии 0 — «Заключён контракт»;
    больше 0 — изменение с подтипами (стоимость, сроки, доп. соглашение). Сведения об исполнении —
    частичное или полное исполнение, расторжение. Остальные теги — по таблице «Верхние теги».

    Args:
        tag: Тег документа.
        version: Версия документа ЕИС (``eis_version``; первая версия — 0).
        has_previous: Найдена ли предыдущая версия в БД.
        changes: Изменения относительно предыдущей версии.
        facts: Сведения (:func:`extract_facts`).
        doc_changes: Изменения вложений.

    Returns:
        Dict[str, Any]: ``code``, ``title``, ``group``, ``importance``, ``subtypes``, ``first_version``,
        ``previous_missing``, ``xml_tag``, ``eis_version``.
    """
    first = version == 0 or (version is None and not has_previous)
    if tag in risk_catalog.NOTICE_TAGS:
        base = "PUR-001" if first else "PUR-002"
    elif tag in risk_catalog.CONTRACT_TAGS:
        base = "CON-001" if first else "CON-008"
    else:
        base = risk_catalog.TAG_EVENTS.get(tag, "OTH-000")
    if tag == "checkResult" and facts.get("complaint_number"):
        base = "CMP-001"      # решение по жалобе, а не результат проверки
    if tag in ("contractProcedure", "pprf615ContractProcedure", "performanceContract"):
        if facts.get("termination_reason_code") or facts.get("termination_reason") or facts.get("termination_date"):
            base = "CON-007"
        elif facts.get("final_stage"):
            base = "CON-006"

    subs = subtypes(tag, changes) if not first else []
    if tag in risk_catalog.CONTRACT_TAGS and not first and facts.get("modification_reason_code") and "CON-004" not in subs:
        subs.insert(0, "CON-004")
    if tag in risk_catalog.NOTICE_TAGS and not first and doc_changes and any(doc_changes.values()) and "PUR-005" not in subs:
        subs.append("PUR-005")

    code = subs[0] if subs and base in ("PUR-002", "CON-008") else base
    card = risk_catalog.event_card(code)
    importance = card["importance"]
    for c in changes:
        if (c.get("label") in ("НМЦК", "Цена", "Цена, руб.")) and abs(c.get("delta_pct") or 0) >= 10:
            importance = risk_catalog.max_importance(importance, "high")
    return {
        "code": card["code"],
        "event_type": card["code"],
        "title": card["title"],
        "group": card["group"],
        "importance": importance,
        "subtypes": [{"code": s, "title": risk_catalog.event_card(s)["title"]} for s in subs],
        "first_version": bool(first),
        "previous_missing": bool(not first and not has_previous),
        "xml_tag": tag,
        "eis_version": version,
        # для статуса закупки (purchase_status): приостановка / возобновление и итог жалобы — в событии, т. к.
        # анализ закупки читает из XML только $.event
        **{k: facts[k] for k in ("suspension_action", "complaint_result", "complaint_number", "refusal_side")
           if facts.get(k)},
    }


def _risk(code: str, description: str, level: float, evidence: List[Dict[str, Any]],
          verification: List[str]) -> Dict[str, Any]:
    """Риск детерминированного правила во внешнем формате (норма подставляется каталогом по закону закупки)."""
    return {"rule_id": code, "title": risk_catalog.title(code), "description": description, "level": level,
            "confidence": 1.0, "law": None, "evidence": evidence, "verification_needed": verification,
            "source": "rule"}


# Код основания изменения контракта (ЕИС) → риск каталога
MODIFICATION_REASON_RISKS = {
    "011": "CTR-004",  # изменение цены
    "012": "CTR-008",  # изменение объёма / количества
    "021": "CTR-005",  # изменение срока исполнения
    "051": "CTR-007",  # замена ТРУ на ТРУ с улучшенными характеристиками
}
CLAIM_TAGS = {"claimsCorrespondenceNotice", "parClaimsCorrespondenceNotice"}
# Неустойка в ЦРК (схемы 17.0): начисление, удержание, списание — меры ответственности по контракту → CTR-019
PENALTY_TAGS = {pre + "ContractExecutionPenalty" + kind for pre in ("ce", "ceClosed", "cem", "cemClosed")
                for kind in ("Accrual", "Holding", "WriteOff")}
APPLICATION_CANCEL_TAGS = {"epNoticeApplicationCancel"}


def rule_risks(event: Dict[str, Any], changes: Sequence[Dict[str, Any]], facts: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Риски, которые выставляет код (без LLM) по типу события и изменениям.

    Коды — по каталогу ``rm-catalog-2``: изменение НМЦК → FIN-013; цена контракта → CTR-004;
    сроки → CTR-005; доп. соглашение — по коду основания (011 → CTR-004, 012 → CTR-008,
    021 → CTR-005, 051 → CTR-007, иное → CTR-014); претензии и неустойка в ЦРК (CON-013) → CTR-019; расторжение и
    односторонний отказ → CTR-020; уклонение → PROC-009; нет заявок → PROC-001; отзыв заявки →
    PROC-005; отмена → PROC-002; жалобы → PROC-008.

    Args:
        event: Результат :func:`classify`.
        changes: Изменения.
        facts: Сведения.

    Returns:
        List[Dict[str, Any]]: Риски во внешнем формате (``source = rule``, уверенность 1.0).
    """
    risks: List[Dict[str, Any]] = []
    codes = {event["code"]} | {s["code"] for s in event.get("subtypes", [])}
    tag = event.get("xml_tag")
    tag_ev = [{"xml_tag": tag}]
    price_changes = [c for c in changes if c.get("label") in ("НМЦК", "Цена", "Цена, руб.") and c.get("delta_pct") is not None]
    ev = [{"path": c["path"], "before": c["old"], "after": c["new"], "delta_pct": c.get("delta_pct")} for c in price_changes[:3]]

    if "PUR-003" in codes and price_changes:
        d = max(abs(c["delta_pct"]) for c in price_changes)
        if d >= 10:
            risks.append(_risk("FIN-013", f"НМЦК изменена на {d:.1f} %", 0.8 if d >= 25 else 0.6, ev,
                               ["Проверить обоснование изменения НМЦК и обновлённое обоснование цены"]))
    if "CON-002" in codes and price_changes:
        d = max(abs(c["delta_pct"]) for c in price_changes)
        reason = facts.get("modification_reason")
        risks.append(_risk("CTR-004", f"Цена контракта изменена на {d:.1f} %" + (f" (основание: {reason})" if reason else ""),
                           0.8 if d >= 10 else 0.5, ev,
                           ["Проверить законность основания изменения цены и наличие доп. соглашения"]))
    if "CON-003" in codes:
        risks.append(_risk("CTR-005", "Изменены сроки исполнения контракта", 0.5,
                           [{"path": c["path"], "before": c["old"], "after": c["new"]} for c in changes
                            if re.search(r"date|period|stage", c["path"], re.I)][:3],
                           ["Проверить основание переноса сроков и применение неустоек"]))
    if "CON-004" in codes:
        reason_code = str(facts.get("modification_reason_code") or "")
        target = MODIFICATION_REASON_RISKS.get(reason_code, "CTR-014")
        text = "Дополнительное соглашение к контракту" + (
            f", основание {reason_code}: {facts.get('modification_reason') or ''}" if reason_code else "")
        risks.append(_risk(target, text, 0.5,
                           [{"modification_reason_code": reason_code or None,
                             "modification_reason": facts.get("modification_reason")}],
                           ["Проверить законность основания изменения и его отражение в доп. соглашении"]))
    if event["code"] == "CON-013" and tag in PENALTY_TAGS:
        kind = "списание" if tag.endswith("WriteOff") else "удержание" if tag.endswith("Holding") else "начисление"
        risks.append(_risk("CTR-019", f"{event['title']}: {kind} неустойки", 0.5, tag_ev,
                           ["Проверить основание и размер неустойки (ключевая ставка на дату, формула), "
                            "удержание из обеспечения и правомерность списания"]))
    if event["code"] == "CON-009" and tag in CLAIM_TAGS:
        risks.append(_risk("CTR-019", event["title"], 0.6, tag_ev,
                           ["Изучить предмет претензии и применение мер ответственности"]))
    elif event["code"] in ("CON-007", "CON-009"):
        risks.append(_risk("CTR-020", event["title"] + (f": {facts.get('termination_reason')}" if facts.get("termination_reason") else ""),
                           0.8, [{"termination_reason_code": facts.get("termination_reason_code"),
                                  "termination_reason": facts.get("termination_reason"),
                                  "termination_date": facts.get("termination_date")}],
                           ["Проверить причины расторжения или отказа, возврат аванса и включение поставщика в РНП"]))
    if event["code"] in ("PUR-013", "CON-012"):
        risks.append(_risk("PROC-009", event["title"], 0.7, tag_ev,
                           ["Проверить, кому перешло право заключения контракта и цену второго участника"]))
    if event["code"] == "PUR-012":
        if tag in APPLICATION_CANCEL_TAGS:
            risks.append(_risk("PROC-005", event["title"], 0.4, tag_ev,
                               ["Проверить причины отзыва заявок и число оставшихся участников"]))
        else:
            risks.append(_risk("PROC-001", event["title"], 0.6, tag_ev,
                               ["Проверить, не ограничивала ли документация круг участников"]))
    if event["code"] in ("PUR-008", "PUR-016"):
        risks.append(_risk("PROC-002", event["title"], 0.5, tag_ev,
                           ["Проверить причины отмены и наличие повторной закупки"]))
    if event["code"] == "CMP-001":
        # уровень — по итогу: обоснованная жалоба сильнее поданной, необоснованная или отозванная — слабый признак
        res = facts.get("complaint_result")
        level = {"justified": 0.8, "partly": 0.7, "unfounded": 0.2, "withdrawn": 0.2, "returned": 0.2}.get(res, 0.6)
        words = {"justified": "жалоба признана обоснованной", "partly": "жалоба признана частично обоснованной",
                 "unfounded": "жалоба признана необоснованной", "withdrawn": "жалоба отозвана",
                 "returned": "жалоба возвращена"}
        risks.append(_risk("PROC-008", event["title"] + (f": {words[res]}" if res in words else ""), level,
                           tag_ev + ([{"complaint_number": facts.get("complaint_number"), "complaint_result": res}]
                                     if facts.get("complaint_number") else []),
                           ["Изучить доводы жалобы и решение контрольного органа"]))
    return risks


# ---------------------------------------------------------------------- привязка «сирот»

def canonical_org(rows: Sequence[Dict[str, Any]], current_year: int) -> Optional[Dict[str, Any]]:
    """Каноническая строка организации из нескольких (по годам и дублям).

    Порядок: год (текущий, затем ближайший прошлый) → ``monitoring = 1`` → ``status_id = 1`` →
    заполненный ``source`` → минимальный ``id``.

    Args:
        rows: Строки ``risk_monitoring_organisations`` с одинаковыми ИНН/КПП.
        current_year: Текущий год.

    Returns:
        Optional[Dict[str, Any]]: Выбранная строка или ``None``.
    """
    def key(r: Dict[str, Any]):
        """Ключ сортировки (меньше — лучше)."""
        year = int(r.get("year") or 0)
        return (year > current_year, -year, -int(r.get("monitoring") or 0), int(r.get("status_id") or 0) != 1,
                not r.get("source"), int(r.get("id") or 0))
    rows = [r for r in rows if r]
    return sorted(rows, key=key)[0] if rows else None


def pick_by_ikz(cards: Sequence[Dict[str, Any]], event_date: Optional[str]) -> Tuple[Optional[Dict[str, Any]], bool]:
    """Выбор карточки закупки по ИКЗ: повторная закупка может иметь тот же ИКЗ.

    Берётся последняя закупка, опубликованная не позже события (если дата известна), иначе последняя.

    Args:
        cards: Карточки с тем же ИКЗ (``id``, ``number``, ``date_public``).
        event_date: Дата события (ISO; берутся первые 10 символов).

    Returns:
        Tuple[Optional[Dict], bool]: ``(карточка, неоднозначно)``.
    """
    if not cards:
        return None, False
    day = (event_date or "")[:10]
    pool = [c for c in cards if not day or not c.get("date_public") or str(c["date_public"])[:10] <= day] or list(cards)
    pool.sort(key=lambda c: (str(c.get("date_public") or ""), int(c.get("id") or 0)), reverse=True)
    return pool[0], len(cards) > 1


# --------------------------------------------------------------------- пакет и результат

def _short(v: Any, n: int = 300) -> Any:
    """Обрезка длинных строк для пакета LLM."""
    return v[:n] + "…" if isinstance(v, str) and len(v) > n else v


def build_llm_payload(event: Dict[str, Any], facts: Dict[str, Any], changes: Sequence[Dict[str, Any]],
                      doc_changes: Dict[str, List], files: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Компактный пакет события для ``EventAnalyzer``.

    Args:
        event: Тип события.
        facts: Сведения.
        changes: Изменения (в пакет — значимые, до ``MAX_CHANGES_LLM``; если значимых нет — все).
        doc_changes: Изменения вложений.
        files: Файлы события с кратким анализом (``file_id``, ``file_name``, ``detected_type``, ``resume``).

    Returns:
        Dict[str, Any]: Пакет.
    """
    return {
        "event": {k: event.get(k) for k in ("code", "title", "subtypes", "first_version", "previous_missing", "xml_tag", "eis_version")},
        "facts": {k: _short(v) for k, v in facts.items() if k != "ikz_parts"},
        "changes": [{k: _short(c.get(k)) for k in ("label", "path", "old", "new", "change", "delta_pct") if c.get(k) is not None}
                    for c in (significant_changes(changes) or list(changes))[:MAX_CHANGES_LLM]],
        "changes_total": len(changes),
        "documents": {k: [{"file_name": (d.get("after") or d).get("file_name") if isinstance(d, dict) else None,
                           "description": (d.get("after") or d).get("description") if isinstance(d, dict) else None}
                          for d in v[:20]] for k, v in (doc_changes or {}).items()},
        "files": [{k: _short(f.get(k), 600) for k in ("file_id", "file_name", "detected_type", "resume") if f.get(k)} for f in files[:15]],
    }


# Риски, которые выставляют только правила кода по типу события (отмена, нет заявок, жалоба …): модель
# называла «отменой» любое изменение извещения (XML 3209, 15.10.2026)
# CTR-017 (25.12.2026): просрочку исполнения считает только purchase_profiles.execution_profile по дате подписания
# документа о приёмке; модель выдавала за просрочку позднюю публикацию сведений, возврат этапа на исполнение и
# расхождение дат в метаданных (stage: карточки 1721, 1817, 1846)
RULE_ONLY_CODES = {"PROC-001", "PROC-002", "PROC-005", "PROC-008", "PROC-009", "CTR-017", "CTR-019", "CTR-020"}


def event_allows(code: str, event: Optional[Dict[str, Any]]) -> bool:
    """Подходит ли код риска модели к событию: коды контракта (CTR-*) — только к событиям контракта.

    Args:
        code: Код риска.
        event: Тип события (``group``: purchase / contract / …).

    Returns:
        bool: ``True`` — оставить.
    """
    if code in RULE_ONLY_CODES:
        return False
    group = (event or {}).get("group")
    if group == "purchase" and code.startswith("CTR-"):
        return False
    return True


EVENT_MIN_LEVEL = 0.3   # риски события ниже этого уровня модель сама считает несущественными


def to_external_event_risks(llm_risks: Sequence[Dict[str, Any]], event: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """Риски из ответа ``EventAnalyzer`` → внешний формат.

    Args:
        llm_risks: Риски модели (``rule_id``, ``title``, ``description``, ``level``, ``confidence``, ``law``, ``verification_needed``).

    Returns:
        List[Dict[str, Any]]: Риски с ``source = ai_event``.
    """
    from risk_monitoring.document_risk_analyzer import SELF_DENIAL_RE
    from risk_monitoring.passport import as_text_list, clamp01

    out = []
    for r in llm_risks or []:
        if not isinstance(r, dict):
            continue
        code = r.get("rule_id")
        if code not in risk_catalog.RISKS or not event_allows(code, event):
            continue
        # модель перечисляет и риски, которых нет («…что исключает риск», уровень 0.1) — это не риски
        level = clamp01(r.get("level"))
        if (level is not None and level < EVENT_MIN_LEVEL) or SELF_DENIAL_RE.search(
                f"{r.get('title') or ''} {r.get('description') or ''}"):
            continue
        out.append({"rule_id": code, "title": r.get("title") or risk_catalog.title(code),
                    "description": r.get("description") or "", "level": clamp01(r.get("level")) or 0.5,
                    "confidence": clamp01(r.get("confidence")) or 0.0,
                    "law": r.get("law"), "evidence": [],
                    "verification_needed": as_text_list(r.get("verification_needed")), "source": "ai_event"})
    return out


def with_required_event(ai: Dict[str, Any]) -> Dict[str, Any]:
    """Обязательные для API поля блока ``event`` сохранённого результата: ``event_type`` (:func:`with_event_type`) и
    ``event_at`` — при отсутствии дата выгрузки (``pipeline.export_date``) или время анализа (422 «event at
    обязательно», 26.10.2026: протоколы fcsPlacementResult / fcsProposalsResult без даты публикации).

    Args:
        ai: ``ai_analysis`` XML (меняется на месте).

    Returns:
        Dict[str, Any]: Тот же ``ai_analysis``.
    """
    ev = ai.get("event") if isinstance(ai, dict) else None
    if not isinstance(ev, dict):
        return ai
    with_event_type(ev)
    if not ev.get("event_at"):
        pipe = ai.get("pipeline") or {}
        # с явным поясом: PHP хранит rm_event_at в UTC, а время без пояса считает московским (+03:00, 28.10.2026).
        # Дата выгрузки — московская календарная дата; время анализа — локальное время сервиса (TZ контейнера
        # может быть не московским), поэтому пояс берётся из системы
        if pipe.get("export_date"):
            ev["event_at"], ev["event_at_source"] = f"{str(pipe['export_date'])[:10]}T00:00:00+03:00", "export_date"
        elif pipe.get("analyzed_at"):
            from risk_monitoring.passport import iso_tz

            try:
                ev["event_at"] = iso_tz(str(pipe["analyzed_at"]))
            except ValueError:
                ev["event_at"] = str(pipe["analyzed_at"])
            ev["event_at_source"] = "analyzed_at"
    return ai


def with_event_type(event: Dict[str, Any]) -> Dict[str, Any]:
    """Дополняет блок события обязательным для API полем ``event_type`` (код события из «Верхних тегов»).

    API ``PATCH /ai-analysis`` для ``risk_monitoring_eis_xml_sources`` требует ``ai_analysis.event.event_type``
    (422 с 23.10.2026). Значение — тот же код, что в ``code``; при отсутствии кода — тег корня XML.

    Args:
        event: Блок ``event`` (меняется на месте).

    Returns:
        Dict[str, Any]: Тот же блок.
    """
    if isinstance(event, dict) and not event.get("event_type"):
        event["event_type"] = event.get("code") or event.get("xml_tag") or "unknown"
    return event


def build_xml_analysis(*, event: Dict[str, Any], facts: Dict[str, Any], changes: Sequence[Dict[str, Any]],
                       doc_changes: Dict[str, List], files: Sequence[Dict[str, Any]], link: Optional[Dict[str, Any]],
                       rule_risk_list: Sequence[Dict[str, Any]], llm: Optional[Dict[str, Any]],
                       previous: Optional[Dict[str, Any]], pipeline: Dict[str, Any], model: Optional[str],
                       all_files: Optional[Sequence[Dict[str, Any]]] = None, fz: Any = None) -> Dict[str, Any]:
    """Собирает ``ai_analysis`` XML-документа (событие ЕИС).

    Args:
        event: Тип события.
        facts: Сведения.
        changes: Изменения относительно предыдущей версии.
        doc_changes: Изменения вложений.
        files: Файлы текущей версии события (id и краткий анализ).
        link: Предложенная привязка «сироты» (или ``None``).
        rule_risk_list: Риски детерминированных правил.
        llm: Ответ ``EventAnalyzer`` (или ``None``).
        previous: Предыдущая версия XML (``id``, ``eis_version``) или ``None``.
        pipeline: Блок ``pipeline``.
        model: Модель LLM.
        all_files: Файлы текущей и предыдущей версий (для id заменённых и удалённых вложений).
        fz: Закон закупки (44 / 223) — для норм и применимости рисков.

    Returns:
        Dict[str, Any]: ``ai_analysis`` для ``PATCH /api/risk-monitoring/ai-analysis``.
    """
    llm = llm or {}
    lookup = list(all_files) if all_files is not None else list(files)
    risks = merge_risks(list(rule_risk_list or []), to_external_event_risks(llm.get("risks") or [], event), fz=fz)
    event_out = with_event_type(dict(event))
    event_out["event_at"] = facts.get("published_at") or facts.get("sign_date") or facts.get("doc_date")
    if not event_out["event_at"]:
        # даты в документе нет — дата выгрузки ЕИС или время анализа (API требует event_at)
        with_required_event({"event": event_out, "pipeline": pipeline})
    event_out["previous_xml_id"] = int(previous["id"]) if previous else None
    event_out["previous_eis_version"] = previous.get("eis_version") if previous else None
    if llm.get("significance") is not None:
        event_out["significance"] = llm.get("significance")

    def _file_id(att: Dict[str, Any]) -> Optional[int]:
        """id файла по ссылке вложения."""
        for f in lookup:
            if f.get("source_url") == att.get("url"):
                return f.get("file_id")
        return None

    docs = {
        "added": [{"file_id": _file_id(a), "file_name": a.get("file_name"), "description": a.get("description"), "url": a["url"]}
                  for a in doc_changes.get("added", [])],
        "removed": [{"file_id": _file_id(a), "file_name": a.get("file_name"), "description": a.get("description"), "url": a["url"]}
                    for a in doc_changes.get("removed", [])],
        "replaced": [{"before_file_id": _file_id(r["before"]), "after_file_id": _file_id(r["after"]),
                      "file_name": r["after"].get("file_name"), "before_file_name": r["before"].get("file_name"),
                      "before_url": r["before"]["url"], "after_url": r["after"]["url"],
                      "matched_by": r.get("matched_by"), "score": r.get("score")}
                     for r in doc_changes.get("replaced", [])],
    }
    result = {
        "schema_version": SCHEMA_VERSION_XML,
        "status": "completed",
        "event": event_out,
        "facts": facts,
        "fz": risk_catalog.normalize_fz(fz),
        "changes": list(changes)[:MAX_CHANGES_STORED],
        "changes_total": len(changes),
        "changes_assessment": llm.get("changes") or [],
        "documents": docs,
        "files": [{"file_id": f.get("file_id"), "file_name": f.get("file_name"), "detected_type": f.get("detected_type"),
                   "total_doc_risk": f.get("total_doc_risk")} for f in files],
        "resume": _fmt(llm.get("event_summary") or default_summary(event, facts, changes)),
        "confidence": llm.get("confidence") if llm.get("confidence") is not None else (1.0 if not llm else 0.0),
        "risks": risks,
        "total_event_risk": total_risk(risks),
        "model": model,
        "analyzed_at": now_iso(),
        "pipeline": pipeline,
    }
    if link:
        result["link"] = link
    if llm.get("error"):
        result["llm_error"] = llm["error"]
    return result


def _fmt(text: str) -> str:
    """Резюме события в формате заключений ИИ (``text_format``)."""
    from risk_monitoring import text_format

    return text_format.normalize(text)


def default_summary(event: Dict[str, Any], facts: Dict[str, Any], changes: Sequence[Dict[str, Any]]) -> str:
    """Резюме события без LLM (если модель недоступна или событие незначимое).

    Args:
        event: Тип события.
        facts: Сведения.
        changes: Изменения.

    Returns:
        str: Одно-два предложения.
    """
    parts = [event["title"]]
    num = facts.get("purchase_number") or facts.get("contract_reg_number")
    if num:
        parts[0] += f" № {num}"
    sig = significant_changes(changes)
    labeled = ([c for c in sig if c.get("label")] or [c for c in changes if c.get("label")])[:3]
    if labeled:
        parts.append("Изменения: " + "; ".join(
            f"{c['label']}: {c.get('old')} → {c.get('new')}" + (f" ({c['delta_pct']:+.1f} %)" if c.get("delta_pct") is not None else "")
            for c in labeled))
    return ". ".join(parts) + "."
