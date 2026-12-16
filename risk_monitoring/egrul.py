"""Выписки ЕГРЮЛ через API внешней системы и признаки связанности участников (10.12.2026).

Внешняя система запрашивает выписку в ФНС по ИНН юрлица, хранит PDF и отдаёт номер записи (``egrul_extracts``):

* ``POST /api/risk-monitoring/egrul/extracts`` (``{"inn", "region"?}``) → ``201``, ``data.id``, ``data.source_data``
  (краткие реквизиты ФНС: ``g`` — руководитель, ``r`` — дата регистрации, ``e`` — дата прекращения, если есть),
  ``data.document.sha256``. Запрос синхронный, ФНС отвечает до минуты; каждый ``POST`` создаёт новую запись;
* ``GET …/egrul/extracts/{id}/pdf`` — PDF выписки;
* ``PATCH /api/risk-monitoring/ai-analysis`` (``table = egrul_extracts``) — наш разбор, ``summary`` видна в реестре.

Адрес — тот же ``SYSTEM_URL_*`` окружения, токен — ``SYSTEM_BEARER_KEY`` (``Config.get_risk_api_config``). Только
юрлица (ИНН из 10 цифр): ИП в ЕГРЮЛ нет. Включено для окружений ``EGRUL_ENVS`` (``configs/settings.py``).

Модуль делит работу на ввод-вывод (:class:`EgrulClient`) и чистые функции: разбор текста выписки
(:func:`parse_extract`), признаки по профилю (:func:`flags`) и связи между организациями (:func:`links`) — их
использует профиль организации (:mod:`risk_monitoring.org_profile`).
"""
import hashlib
import re
from datetime import date, datetime
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from configs.logger import get_logger

logger = get_logger(__name__)

UL_INN_RE = re.compile(r"^\d{10}$")


class EgrulError(Exception):
    """Ошибка запроса выписки. ``stop`` — ФНС ограничила запросы (CAPTCHA, лимит): прогон пора прервать."""

    def __init__(self, message: str, status: Optional[int] = None, stop: bool = False):
        super().__init__(message)
        self.status = status
        self.stop = stop


def _message(status: int, text: str) -> str:
    """Текст ошибки API: ``message`` из JSON (кириллица читаемая) с подсказкой для ``status: disabled``."""
    import json

    try:
        body = json.loads(text)
        msg = body.get("message") or text
        if body.get("status") == "disabled":
            msg += " (API выписок выключен во внешней системе: администратору — проверить токен API ЕГРЮЛ)"
    except (ValueError, AttributeError):
        msg = text
    return f"HTTP {status}: {str(msg)[:500]}"


class EgrulClient:
    """Клиент API выписок ЕГРЮЛ внешней системы.

    Адрес — как у API анализа ИИ окружения (``SYSTEM_URL_*``). Токен (14.12.2026, ответ разработчика внешней
    системы): у запроса выписки и скачивания PDF свой ключ — ``EGRUL_API_TOKEN`` (секрет, в ``.env``); анализ
    выписки пишется общим клиентом API анализа ИИ с ``SYSTEM_BEARER_KEY``. Без ``EGRUL_API_TOKEN`` — ``SYSTEM_BEARER_KEY``.
    Лимит внешней системы — 60 вызовов в минуту с IP на оба токена: на ``429`` клиент ждёт ``Retry-After`` и повторяет.
    """

    RETRY_429 = 2            # повторов после 429
    RETRY_AFTER_MAX = 90.0   # дольше ждать не будем, сек

    def __init__(self, http_manager: Any, environment: str, timeout: float = 75.0):
        import os

        from configs.config import Config   # здесь, а не в заголовке: разбор и связи нужны без сетевых зависимостей

        cfg = Config.get_risk_api_config(environment)
        self.base = cfg["url"].rsplit("/ai-analysis", 1)[0]        # …/api/risk-monitoring
        self.headers = {k: v for k, v in cfg["headers"].items() if k.lower() != "content-type"}
        token = (os.getenv("EGRUL_API_TOKEN") or "").strip()
        if token:
            self.headers = {k: v for k, v in self.headers.items() if k.lower() != "authorization"}
            self.headers["Authorization"] = f"Bearer {token}"
        self.http_manager = http_manager
        self.timeout = timeout

    async def _call(self, method: str, url: str, **kwargs) -> Tuple[int, bytes]:
        """HTTP-вызов; на ``429`` — пауза ``Retry-After`` (не дольше ``RETRY_AFTER_MAX``) и повтор."""
        import asyncio

        import aiohttp

        session = self.http_manager.get_session()
        for attempt in range(self.RETRY_429 + 1):
            async with session.request(method, url, headers=self.headers,
                                       timeout=aiohttp.ClientTimeout(total=self.timeout), **kwargs) as resp:
                raw = await resp.read()
                if resp.status != 429 or attempt == self.RETRY_429:
                    return resp.status, raw
                try:
                    wait = float(resp.headers.get("Retry-After") or 30)
                except ValueError:
                    wait = 30.0
            logger.info(f"ЕГРЮЛ: лимит внешней системы (429), пауза {min(wait, self.RETRY_AFTER_MAX):.0f} с")
            await asyncio.sleep(min(wait, self.RETRY_AFTER_MAX))
        return 429, b""

    async def request_extract(self, inn: str, region: Optional[str] = None) -> Dict[str, Any]:
        """Запрос выписки (новая запись во внешней системе).

        Returns:
            Dict[str, Any]: ``data`` ответа (``id``, ``ogrn``, ``kpp``, ``name``, ``source_data``, ``document``).

        Raises:
            EgrulError: 404 — не найдено; 503 с CAPTCHA/ограничением ФНС — ``stop``; прочие — с кодом.
        """
        import json

        body = {"inn": inn, **({"region": region} if region else {})}
        status, raw = await self._call("POST", f"{self.base}/egrul/extracts", json=body)
        text = raw.decode("utf-8", "replace")
        if status in (200, 201):
            return json.loads(text)["data"]
        # 429 / 503 (CAPTCHA, лимит ФНС, API выключен — status: disabled) — дальше запрашивать бессмысленно
        raise EgrulError(_message(status, text), status, stop=status in (429, 503))

    async def download_pdf(self, extract_id: int, sha256: Optional[str] = None) -> bytes:
        """PDF выписки; при известной контрольной сумме — сверка."""
        status, raw = await self._call("GET", f"{self.base}/egrul/extracts/{int(extract_id)}/pdf")
        if status != 200 or not raw.startswith(b"%PDF"):
            # вместо PDF — JSON ошибки (10.12.2026: {"status":"disabled"} при ненастроенном токене API)
            raise EgrulError(f"PDF выписки {extract_id}: " + _message(status, raw.decode("utf-8", "replace")),
                             status, stop=status in (429, 503))
        if sha256 and hashlib.sha256(raw).hexdigest() != sha256:
            raise EgrulError(f"PDF выписки {extract_id}: контрольная сумма не совпала")
        return raw

    async def push_analysis(self, api: Any, extract_id: int, analysis: Dict[str, Any]) -> None:
        """Разбор выписки → ``egrul_extracts.ai_analysis`` (через общий клиент API анализа ИИ)."""
        await api.patch_ai_analysis("egrul_extracts", int(extract_id), analysis)


# ------------------------------------------------------------------ разбор текста выписки

# Заголовки разделов выписки ФНС (по началу строки без номера, без учёта регистра). Порядок важен: первое совпадение.
# Раскладка проверена на выписках с egrul.nalog.ru (10.12.2026): заголовки — строки без номера по центру или у левого
# края, перенос заголовка — следующая строка без номера; после «Сведения о записях …» идёт только история записей.
SECTIONS = [
    ("records", r"^сведения о записях, внесенных"),
    ("skip", r"^адрес электронной почты"),
    ("address", r"^место нахождения и адрес"),
    ("registration", r"^сведения о регистрации(\s+юридического.*)?$"),
    ("status", r"^сведения о состоянии"),
    ("termination", r"^сведения о прекращении"),
    ("director", r"^сведения о лице, имеющем право без доверенности"),
    ("founders", r"^сведения об (участниках|учредителях)"),
    ("founder_share", r"^сведения о доле"),
    ("founder_extra", r"^сведения (об органе|о залоге|о лице, осуществляющем управление|о номинальн|о доверительн)"),
    ("okved_main", r"^сведения об основном виде деятельности"),
    ("okved_extra", r"^сведения о дополнительных видах деятельности"),
    ("other", r"^(сведения|наименование$)"),
]
ROW_RE = re.compile(r"^(\s*)(\d{1,4})\s+(\S.*)$")       # строка показателя: «  N   Показатель   Значение»
SEG_RE = re.compile(r"\S+(?: \S+)*")                      # части строки, разделённые 2+ пробелами
FOOTER_RE = re.compile(r"^\s*(Выписка из ЕГРЮЛ\s*$|\d{2}\.\d{2}\.\d{4} \d{2}:\d{2}\s+ОГРН|Страница \d+ из)")
INN_RE = re.compile(r"\b(\d{10}|\d{12})\b")
FIO_LABELS = {"фамилия", "имя", "отчество"}
# публичный учредитель: государство, субъект, муниципалитет и органы власти от их имени — общий у многих
# госучреждений, поэтому связью не считается
# версия разбора выписки: выше сохранённой — выписка разбирается заново из готового PDF, без запроса в ФНС
# (2 — пометка person у учредителей, 16.12.2026)
PARSER_VERSION = 2

PUBLIC_RE = re.compile(r"российская федерация|субъект российской|муниципальн|область|край|республика|"
                       r"автономн|город федерального|^федеральн\w* (служба|агентство)|^министерство|^департамент|"
                       r"^комитет|^администрация|^управление|^правительство", re.I)


def _section(text: str, current: str) -> Optional[str]:
    """Раздел по строке-заголовку; ``None`` — не заголовок. После «Сведения о записях» заголовки не меняют раздел."""
    if current == "records":
        return None
    s = text.strip().lower()
    for key, pat in SECTIONS:
        if re.match(pat, s):
            if key == "founder_share":
                return "founders" if current in ("founders", "founder_extra") else "other"
            if key == "founder_extra" and current not in ("founders", "founder_extra"):
                return "other"
            return key
    return None


def _segments(line: str) -> List[Tuple[int, str]]:
    return [(m.start(), m.group(0)) for m in SEG_RE.finditer(line)]


def rows(text: str) -> List[Tuple[str, str, str]]:
    """Строки выписки: ``(раздел, показатель, значение)``.

    Раскладка ``pdftotext -layout``: номер, показатель (левая колонка), значение (правая колонка). Перенос показателя
    и значения — строки без номера; ФИО — три строки «Фамилия / Имя / Отчество» под одним номером (каждая — своя
    строка результата). Колонтитулы страниц, номера пунктов списка и переносы заголовков пропускаются. Начало
    нового лица у учредителей — строка ``(раздел, "#", "")``.
    """
    out: List[Tuple[str, str, str]] = []
    sec, header_open, vcol = "head", False, 10 ** 6
    for line in text.splitlines():
        if not line.strip() or FOOTER_RE.match(line):
            continue
        stripped = line.strip()
        if re.fullmatch(r"\d{1,3}", stripped):            # номер пункта списка (учредитель, филиал, ОКВЭД)
            if sec in ("founders", "founder_extra"):
                sec = "founders"
                out.append((sec, "#", ""))
            header_open = False
            continue
        m = ROW_RE.match(line)
        if m and not re.fullmatch(r"\d{1,4}", m.group(3).strip()):
            off = m.start(3)                               # части после номера (номер и показатель — через 1 пробел)
            segs = [(c + off, x) for c, x in _segments(m.group(3))]
            label_seg = segs[0]
            value = segs[1:]
            vcol = value[0][0] if value else vcol
            out.append((sec, label_seg[1], " ".join(v for _, v in value)))
            header_open = False
            continue
        new = _section(stripped, sec)
        if new:
            sec, header_open = new, True
            continue
        if header_open:                                    # перенос заголовка («лица», «лица до 1 июля 2002 года»)
            continue
        if not out or out[-1][0] != sec:
            continue
        segs = _segments(line)
        s_, k, v = out[-1]
        if segs[0][0] >= vcol - 3:                         # перенос значения
            out[-1] = (s_, k, f"{v} {' '.join(x for _, x in segs)}".strip())
            continue
        left = segs[0][1]
        right = " ".join(x for c, x in segs[1:] if c >= vcol - 3)
        if left.lower() in FIO_LABELS and k.lower() in FIO_LABELS:
            out.append((sec, left, right))                 # «Имя  РОМАН» — новая строка того же пункта
        else:
            out[-1] = (s_, f"{k} {left}".strip(), f"{v} {right}".strip())
    return out


def _person(vals: Dict[str, str]) -> Optional[str]:
    fio = " ".join(vals.get(k, "") for k in ("фамилия", "имя", "отчество")).strip()
    return re.sub(r"\s+", " ", fio).upper() or None


def _people(items: Sequence[Tuple[str, str]]) -> List[Dict[str, str]]:
    """Лица раздела. Новое лицо — строка «ГРН и дата внесения в ЕГРЮЛ сведений о данном лице», «Участник /
    учредитель» или номер пункта списка (``#``) после уже собранных сведений."""
    people: List[Dict[str, str]] = []
    cur: Dict[str, str] = {}
    for k, v in items:
        key = re.sub(r"\s+", " ", k.lower()).strip()
        starts = key == "#" or key.startswith("грн и дата внесения в егрюл сведений о") \
            or key.startswith("участник / учредитель")
        if starts and any(x in cur for x in ("фамилия", "полное наименование", "инн", "участник / учредитель")):
            people.append(cur)
            cur = {}
        if key == "#" or key.startswith("грн"):
            continue
        if key.startswith("участник / учредитель"):
            key = "участник / учредитель"
        cur.setdefault(key, v)
    if cur:
        people.append(cur)
    return [p for p in people if p]


def norm_address(addr: Optional[str]) -> Optional[str]:
    """Адрес для сравнения: нижний регистр, без индекса, помещения/офиса и знаков препинания."""
    if not addr:
        return None
    s = addr.lower().replace("ё", "е")
    s = re.sub(r"\b\d{6}\b", " ", s)
    s = re.sub(r"\b(помещ\w*|пом|офис|оф|комн\w*|кв|квартира)\b\.?\s*[\w/\-]*", " ", s)
    s = re.sub(r"[^\w]+", " ", s)
    return re.sub(r"\s+", " ", s).strip() or None


def parse_extract(text: str, source_data: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Профиль организации из текста выписки ЕГРЮЛ (``pdftotext -layout``) и кратких реквизитов ФНС.

    Args:
        text: Текст PDF выписки (может быть пустым — тогда только краткие реквизиты).
        source_data: ``data.source_data`` ответа API (``g`` — руководитель, ``r`` — дата регистрации, ``e`` — дата
            прекращения).

    Returns:
        Dict[str, Any]: ``reg_date``, ``address`` и ``address_key`` (для сравнения), ``director`` (``fio``,
        ``inn``, ``position``), ``founders`` (``name``, ``inn``, ``share_pct``), ``okved_main``, ``status``
        (``active`` / ``liquidation`` / ``reorganization`` / ``terminated``), ``unreliable`` (сведения о
        недостоверности: адрес, руководитель, учредитель), ``parsed`` (разобран ли текст).
    """
    sd = source_data or {}
    rs = rows(text or "")
    by: Dict[str, List[Tuple[str, str]]] = {}
    for s, k, v in rs:
        by.setdefault(s, []).append((k, v))
    prof: Dict[str, Any] = {"parsed": bool(rs)}

    # адрес: строка «Адрес юридического лица» или части нового формата (субъект, город, улица, дом …)
    addr_parts = [v for k, v in by.get("address", []) if k.lower().startswith(("адрес", "место нахождения",
                                                                                "субъект", "муниципальн",
                                                                                "городское", "населенный",
                                                                                "элемент", "здание", "помещение",
                                                                                "город", "улица", "дом"))
                  and "недостоверн" not in v.lower()]
    prof["address"] = ", ".join(addr_parts) or None
    prof["address_key"] = norm_address(prof["address"])

    d = (_people(by.get("director", [])) or [{}])[0]
    fio = _person(d)
    position = d.get("должность")
    if not fio and sd.get("g"):            # «ГЕНЕРАЛЬНЫЙ ДИРЕКТОР: Иванов Игорь Владимирович»
        pos, _, name = str(sd["g"]).partition(":")
        fio, position = (name.strip().upper() or None), (pos.strip() or None)
    inn_m = INN_RE.search(d.get("инн", "")) if d else None
    prof["director"] = {"fio": fio, "inn": inn_m.group(1) if inn_m else None, "position": position} if fio else None

    founders = []
    for p in _people(by.get("founders", [])):
        public = p.get("участник / учредитель")             # «Российская Федерация», субъект РФ, муниципалитет
        name = _person(p) or p.get("полное наименование") or public
        inn = INN_RE.search(p.get("инн", ""))
        share = re.search(r"[\d]+(?:[.,]\d+)?", p.get("размер доли (в процентах)", "") or "")
        if name or inn:
            is_public = bool(PUBLIC_RE.search(public or "") or PUBLIC_RE.search(name or ""))
            inn_v = inn.group(1) if inn else None
            founders.append({"name": name, "inn": inn_v,
                             "share_pct": float(share.group(0).replace(",", ".")) if share else None,
                             "public": is_public,
                             # физлицо (16.12.2026): в выписке ФИО (фамилия / имя / отчество) или ИНН из 12 цифр;
                             # дашборд скрывает имя только у таких учредителей (ответ 4б по ТЗ)
                             "person": not is_public and bool(_person(p) or (inn_v and len(inn_v) == 12))})
    prof["founders"] = founders
    prof["parser"] = PARSER_VERSION

    okved = next((v for k, v in by.get("okved_main", []) if "код" in k.lower()), None)
    prof["okved_main"] = okved

    reg_rows = {k.lower(): v for k, v in by.get("registration", [])}
    reg = next((v for k, v in reg_rows.items() if k.startswith("дата регистрации")), None) \
        or reg_rows.get("дата присвоения огрн") or sd.get("r")
    m = re.search(r"(\d{2})\.(\d{2})\.(\d{4})", str(reg or ""))
    prof["reg_date"] = f"{m.group(3)}-{m.group(2)}-{m.group(1)}" if m else None

    state = " ".join(v for _, v in by.get("status", [])).lower()
    if sd.get("e") or by.get("termination"):
        prof["status"] = "terminated"
    elif "ликвидац" in state or "исключ" in state:
        prof["status"] = "liquidation"
    elif "реорганиз" in state:
        prof["status"] = "reorganization"
    else:
        prof["status"] = "active"

    unreliable = []
    for s, k, v in rs:
        # только действующие сведения (адрес, руководитель, учредители), не история записей
        if s in ("address", "director", "founders", "status") and "недостоверн" in f"{k} {v}".lower():
            what = {"address": "адрес", "director": "руководитель", "founders": "учредитель"}.get(s, s)
            if what not in unreliable:
                unreliable.append(what)
    prof["unreliable"] = unreliable
    return prof


def text_from_pdf(pdf: bytes) -> str:
    """Текст PDF выписки (``pdftotext -layout``; без утилиты — ``pypdf``)."""
    import shutil
    import subprocess
    import tempfile

    with tempfile.NamedTemporaryFile(suffix=".pdf") as f:
        f.write(pdf)
        f.flush()
        if shutil.which("pdftotext"):
            res = subprocess.run(["pdftotext", "-layout", "-enc", "UTF-8", f.name, "-"], capture_output=True,
                                 timeout=120)
            return res.stdout.decode("utf-8", "replace")
        from pypdf import PdfReader

        return "\n".join(p.extract_text() or "" for p in PdfReader(f.name).pages)


# ------------------------------------------------------------------ признаки по профилям

def flags(prof: Dict[str, Any], on: Optional[date] = None, young_months: int = 12) -> List[str]:
    """Отметки профиля для карточки: «зарегистрирована N мес. назад», ликвидация, недостоверные сведения."""
    out = []
    on = on or date.today()
    if prof.get("reg_date"):
        reg = date.fromisoformat(prof["reg_date"])
        months = (on.year - reg.year) * 12 + on.month - reg.month
        if 0 <= months < young_months:
            out.append(f"зарегистрирована {months} мес. назад")
    status = {"liquidation": "в стадии ликвидации", "reorganization": "в стадии реорганизации",
              "terminated": "деятельность прекращена"}.get(prof.get("status"))
    if status:
        out.append(status)
    if prof.get("unreliable"):
        out.append("недостоверные сведения: " + ", ".join(prof["unreliable"]))
    return out


def _keys(prof: Dict[str, Any]) -> Dict[str, set]:
    """Признаки для сравнения: учредители (ИНН или ФИО), руководитель (ИНН или ФИО), адрес."""
    # публичные учредители (РФ, субъект, муниципалитет) у госучреждений общие — это не связь
    founders = {f["inn"] or f["name"] for f in prof.get("founders") or []
                if (f.get("inn") or f.get("name")) and not f.get("public")}
    d = prof.get("director") or {}
    people = {x for x in (d.get("inn"), d.get("fio")) if x}
    # физлица (персональные данные): руководитель всегда; учредитель — ИНН из 12 цифр или без ИНН (консервативно)
    persons = set(people) | {f["inn"] or f["name"] for f in prof.get("founders") or []
                             if (f.get("inn") or f.get("name")) and not f.get("public")
                             and (f["person"] if "person" in f
                                  else not (f.get("inn") and len(str(f["inn"])) == 10))}
    return {"founder": founders, "director": people, "address": {prof["address_key"]} if prof.get("address_key")
            else set(), "people": founders | people, "persons": persons}


PERSON_LABEL = "физическое лицо"


def _mask(out: List[Dict[str, str]], persons: set) -> List[Dict[str, str]]:
    """ФИО и ИНН физлиц в связях → «физическое лицо» (16.12.2026).

    Связи попадают в профиль организации (видят все роли карточки), в описание риска и в факты резюме модели, а ФИО
    и доли видят только роли с полной выпиской ЕГРЮЛ (ответ 4б по ТЗ дашбордов). Учредитель-организация (ИНН из 10
    цифр) и адрес юрлица остаются как есть. Повторы после замены (два разных общих физлица) схлопываются.
    """
    seen, res = set(), []
    for x in out:
        y = {**x, "value": PERSON_LABEL, "person": True} if x["value"] in persons else x
        key = (y["kind"], y["value"])
        if key not in seen:
            seen.add(key)
            res.append(y)
    return res


def link(a: Dict[str, Any], b: Dict[str, Any]) -> List[Dict[str, str]]:
    """Связи двух организаций по выпискам: общий учредитель, руководитель, адрес; учредитель одной — руководитель
    другой; одна — учредитель другой.

    Returns:
        List[Dict[str, str]]: ``{"kind", "value"}``; у физлица ``value`` = «физическое лицо» и ``person = true``
        (ФИО и ИНН физлиц сюда не пишутся); пусто — связи нет.
    """
    ka, kb = _keys(a), _keys(b)
    out = []
    for v in sorted(ka["founder"] & kb["founder"]):
        out.append({"kind": "common_founder", "value": v})
    for v in sorted(ka["director"] & kb["director"]):
        out.append({"kind": "common_director", "value": v})
    for v in sorted((ka["founder"] & kb["director"]) | (ka["director"] & kb["founder"])):
        if not any(x["value"] == v for x in out):
            out.append({"kind": "founder_director", "value": v})
    for v in sorted(ka["address"] & kb["address"]):
        out.append({"kind": "common_address", "value": v})
    for x, y in ((a, b), (b, a)):
        if x.get("inn") and x["inn"] in {f.get("inn") for f in y.get("founders") or []}:
            out.append({"kind": "is_founder", "value": x["inn"]})
    return _mask(out, ka["persons"] | kb["persons"])


LINK_TITLES = {"common_founder": "общий учредитель", "common_director": "общий руководитель",
               "founder_director": "учредитель одной — руководитель другой", "common_address": "общий адрес",
               "is_founder": "одна — учредитель другой"}


def links(inns: Sequence[str], profiles: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Попарные связи организаций из ``inns`` по их профилям (``inn → профиль``); без профиля — пропуск."""
    have = [i for i in dict.fromkeys(str(x) for x in inns) if i in profiles]
    out = []
    for i, a in enumerate(have):
        for b in have[i + 1:]:
            found = link({**profiles[a], "inn": a}, {**profiles[b], "inn": b})
            if found:
                out.append({"inns": [a, b], "links": found,
                            "text": "; ".join(f"{LINK_TITLES[x['kind']]}: {x['value']}" for x in found)})
    return out


def strong(found: Sequence[Dict[str, Any]]) -> bool:
    """Связь «сильная» — через людей или участие в капитале; только общий адрес (бизнес-центр) — слабая."""
    return any(x["kind"] != "common_address" for f in found for x in f["links"])


def summary(prof: Dict[str, Any], name: Optional[str] = None) -> str:
    """Строка ``summary`` для реестра выписок внешней системы."""
    parts = [name or ""]
    if prof.get("director"):
        parts.append(f"руководитель {prof['director']['fio']}")
    if prof.get("founders"):
        parts.append(f"учредителей {len(prof['founders'])}")
    fl = flags(prof)
    parts.append("; ".join(fl) if fl else "отметок нет")
    if not prof.get("parsed"):
        parts.append("текст выписки не разобран — только краткие реквизиты ФНС")
    return ". ".join(p for p in parts if p) + "."


def is_due(stored: Optional[Dict[str, Any]], refresh_days: int, now: Optional[datetime] = None,
           retry_days: int = 1) -> bool:
    """Нужно ли запрашивать выписку: нет сохранённой, она старше ``refresh_days`` дней или прошлый запрос не дал
    выписки (``extract_id`` пуст: 401, 503, сеть) и с него прошло ``retry_days`` дней.

    16.12.2026: на stage неудачные запросы 10–14.12 (до настройки токена) иначе ждали бы повтора 90 дней.
    """
    if not stored or not stored.get("requested_at"):
        return True
    at = stored["requested_at"]
    if isinstance(at, str):
        at = datetime.fromisoformat(at.replace("Z", "+00:00"))
    now = now or datetime.now(at.tzinfo)
    days = (now - at).days
    if stored.get("extract_id") is None:
        return days >= retry_days
    return days >= refresh_days


def newer_available(stored: Optional[Dict[str, Any]], existing: Optional[Dict[str, Any]]) -> bool:
    """Есть ли во внешней системе выписка новее сохранённой у нас, которую стоит разобрать без запроса в ФНС
    (15.12.2026: у 7727083115 сохранена выписка без PDF, а через сайт запросили новую — она лежала без разбора).

    Берётся, если у нас нет выписки, сохранённая не разобрана (``parsed = false``), у внешней id больше или та же
    выписка разобрана старой версией разбора (``profile.parser`` < ``PARSER_VERSION``).
    """
    if not existing or existing.get("id") is None:
        return False
    if not stored or stored.get("extract_id") is None:
        return True
    prof = stored.get("profile") or {}
    if int(existing["id"]) == int(stored["extract_id"]):
        # та же выписка, но разобрана старой версией разбора — разобрать заново (PDF уже у внешней системы)
        return prof.get("parsed") is not False and int(prof.get("parser") or 1) < PARSER_VERSION
    return prof.get("parsed") is False or int(existing["id"]) > int(stored["extract_id"])


def candidates(org_results: Iterable[Dict[str, Any]]) -> List[Tuple[str, str]]:
    """ИНН юрлиц для проверки по ЕГРЮЛ из результатов организаций — по убыванию важности, без повторов.

    1. победители групп ротации у заказчика (``customer.collusion.rotation``);
    2. поставщик и уклонившийся участник повторяющихся пар (``supplier.collusion.evasion_pairs``);
    3. заказчик с «любимым поставщиком» (BEH-006) или признаками сговора и его крупнейший поставщик (для NET-001).

    Args:
        org_results: ``ai_analysis`` организаций (внутренняя БД).

    Returns:
        List[Tuple[str, str]]: ``(ИНН, причина)``; только ИНН из 10 цифр (юрлица).
    """
    tiers: List[List[Tuple[str, str]]] = [[], [], []]
    for ai in org_results:
        org = ai.get("organisation") or {}
        cust = ai.get("customer") or {}
        sup = ai.get("supplier") or {}
        for g in (cust.get("collusion") or {}).get("rotation") or []:
            tiers[0] += [(w["inn"], "ротация победителей") for w in g.get("winners") or []]
        for pr in (sup.get("collusion") or {}).get("evasion_pairs") or []:
            tiers[1] += [(org.get("inn"), "пара «уклонился — заключил»"),
                         (pr.get("evaded_inn"), "пара «уклонился — заключил»")]
        codes = {r.get("rule_id") for r in cust.get("risks") or []}
        if "BEH-006" in codes or (cust.get("collusion") or {}).get("signals"):
            top = (cust.get("top_suppliers") or [{}])[0]
            tiers[2] += [(org.get("inn"), "заказчик: связь с поставщиком"),
                         (top.get("inn"), "крупнейший поставщик заказчика")]
    out: Dict[str, str] = {}
    for tier in tiers:
        for inn, why in tier:
            inn = str(inn or "").strip()
            if UL_INN_RE.match(inn) and inn not in out:
                out[inn] = why
    return list(out.items())


def dependents(orgs: Iterable[Tuple[int, Dict[str, Any]]], inns: Iterable[str]) -> List[int]:
    """Организации, чей профиль зависит от выписок ``inns`` — их пересчитывают после ``egrul/check`` (16.12.2026).

    * сама организация с этим ИНН (блок «ЕГРЮЛ», отметки поставщика);
    * заказчик, у которого ИНН — победитель группы ротации (связи победителей) или крупнейший поставщик (связь
      заказчика с поставщиком);
    * поставщик, у которого ИНН — сторона пары «уклонился — заключил».

    Args:
        orgs: ``(id организации, ai_analysis)`` из внутренней БД.
        inns: ИНН с новыми или переразобранными выписками.

    Returns:
        List[int]: id организаций по возрастанию, без повторов.
    """
    want = {str(i).strip() for i in inns if i}
    out = set()
    for oid, ai in orgs:
        ai = ai or {}
        org = ai.get("organisation") or {}
        cust = ai.get("customer") or {}
        sup = ai.get("supplier") or {}
        related = {str(org.get("inn") or "")}
        for g in (cust.get("collusion") or {}).get("rotation") or []:
            related |= {str(w.get("inn") or "") for w in g.get("winners") or []}
        related.add(str(((cust.get("top_suppliers") or [{}])[0] or {}).get("inn") or ""))
        for pr in (sup.get("collusion") or {}).get("evasion_pairs") or []:
            related.add(str(pr.get("evaded_inn") or ""))
        if related & want:
            out.add(int(oid))
    return sorted(out)
