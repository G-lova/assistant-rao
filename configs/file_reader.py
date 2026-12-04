
import aiofiles
import asyncio
import bz2
import gzip
import json
import lzma
import os
import pandas as pd
import py7zr
import rarfile
import re
import shutil
import subprocess
import tarfile
import tempfile
import zipfile

from bs4 import BeautifulSoup
from defusedxml import ElementTree as ET
from docx import Document
from pathlib import Path
from typing import Dict, List, Optional
from pptx import Presentation
from pdf2image import convert_from_path

from configs.logger import get_logger
from configs.rate_limiter import llm_rate_limiter
from evaluate_documents.ocr import OCRProcessor
from configs.text_clean import clean_surrogates  # текст без суррогатов (UTF-8, хеш, БД)
from configs.file_errors import BrokenFile  # повреждённый файл (лёгкий модуль: его ловит анализ файлов РМ)


logger = get_logger(__name__)


def excel_limits() -> dict:
    """Ограничения чтения Excel из настроек (``EXCEL_MAX_ROWS``, ``EXCEL_MAX_COLS``, ``EXCEL_MAX_SHEETS``,
    ``EXCEL_MAX_CHARS``); без настроек — значения по умолчанию."""
    try:
        from configs import settings as cfg
    except Exception:  # noqa: BLE001 — модуль используется и без настроек
        cfg = None
    return {"max_rows": int(getattr(cfg, "EXCEL_MAX_ROWS", 500)), "max_cols": int(getattr(cfg, "EXCEL_MAX_COLS", 60)),
            "max_sheets": int(getattr(cfg, "EXCEL_MAX_SHEETS", 20)),
            "max_chars": int(getattr(cfg, "EXCEL_MAX_CHARS", 300_000))}


def xlsx_text_limited(path: str, max_rows: int = 500, max_cols: int = 60, max_sheets: int = 20,
                      max_chars: int = 300_000) -> str:
    """Текст .xlsx потоковым чтением (openpyxl ``read_only``) с ограничениями — память и время не зависят от
    размеченного размера листа.

    Пустые строки и ячейки пропускаются; читается не больше ``max_rows`` непустых строк и ``max_cols`` столбцов на
    лист, ``max_sheets`` листов и ``max_chars`` символов всего. Обрезанный лист помечается.

    Args:
        path: Путь к .xlsx.
        max_rows: Непустых строк на лист.
        max_cols: Столбцов на строку.
        max_sheets: Листов.
        max_chars: Символов всего.

    Returns:
        str: «Лист: имя», затем строки с ячейками через « | »; листы через пустую строку.
    """
    from openpyxl import load_workbook

    wb = load_workbook(path, read_only=True, data_only=True)
    out, size = [], 0
    try:
        for n, ws in enumerate(wb.worksheets):
            if n >= max_sheets:
                out.append(f"[Листов больше {max_sheets}, остальные не прочитаны]")
                break
            lines, scanned = [], 0
            for row in ws.iter_rows(max_col=max_cols, values_only=True):
                scanned += 1
                cells = [str(v).strip() for v in row if v is not None and str(v).strip()]
                if cells:
                    lines.append(" | ".join(cells))
                    if len(lines) >= max_rows:
                        lines.append(f"[Лист обрезан: прочитано {max_rows} строк]")
                        break
                if scanned >= max_rows * 20:   # лист из пустых строк (форматирование до конца листа)
                    break
            if lines:
                block = f"Лист: {ws.title}\n" + "\n".join(lines)
                out.append(block)
                size += len(block)
                if size >= max_chars:
                    break
    finally:
        wb.close()
    return "\n\n".join(out)[:max_chars].strip()


def sniff_spreadsheet(path: str) -> str:
    """Настоящий формат таблицы по первым байтам (расширение .xls / .xlsx часто не соответствует содержимому).

    Returns:
        str: ``ole2`` — двоичный Excel 97–2003; ``zip`` — OOXML (.xlsx) или OpenDocument (.ods); ``markup`` — HTML или
        XML-таблица Excel 2003 (выгрузки 1С, ЕИС, банков с расширением .xls); ``unknown``.
    """
    try:
        with open(path, "rb") as f:
            head = f.read(512)
    except OSError:
        return "unknown"
    if head.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        return "ole2"
    if head.startswith(b"PK\x03\x04"):
        return "zip"
    if head.lstrip(b"\xef\xbb\xbf \t\r\n").startswith(b"<"):
        return "markup"
    return "unknown"


def _cell_text(value) -> str:
    """Значение ячейки строкой: 123.0 → «123», пустые — «»."""
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def xls_text_limited(path: str, max_rows: int = 500, max_cols: int = 60, max_sheets: int = 20,
                     max_chars: int = 300_000) -> str:
    """Текст двоичного .xls напрямую через ``xlrd`` — с теми же ограничениями, что :func:`xlsx_text_limited`.

    25.11.2026: pandas 2.x требует xlrd ≥ 2.0.1, а в окружении xlrd 1.2.0 — ``pd.read_excel(engine="xlrd")`` не
    работал ни для одного .xls («Обоснование НМЦК 87-ЭА 2026.xls», попытка 3). ``xlrd.open_workbook`` читает .xls в
    обеих версиях xlrd.
    """
    import xlrd

    book = xlrd.open_workbook(path, on_demand=True)
    out, size = [], 0
    try:
        for n in range(book.nsheets):
            if n >= max_sheets:
                out.append(f"[Листов больше {max_sheets}, остальные не прочитаны]")
                break
            sh = book.sheet_by_index(n)
            lines = []
            for r in range(min(sh.nrows, max_rows * 20)):
                cells = [_cell_text(v) for v in sh.row_values(r, 0, min(sh.ncols, max_cols))]
                cells = [c for c in cells if c]
                if cells:
                    lines.append(" | ".join(cells))
                    if len(lines) >= max_rows:
                        lines.append(f"[Лист обрезан: прочитано {max_rows} строк]")
                        break
            if lines:
                block = f"Лист: {sh.name}\n" + "\n".join(lines)
                out.append(block)
                size += len(block)
                if size >= max_chars:
                    break
            book.unload_sheet(n)
    finally:
        book.release_resources()
    return "\n\n".join(out)[:max_chars].strip()


def csv_files_text(paths: list, max_rows: int = 500, max_cols: int = 60, max_sheets: int = 20,
                   max_chars: int = 300_000) -> str:
    """Текст CSV-файлов (листов, выгруженных LibreOffice) с ограничениями, как у :func:`xlsx_text_limited`."""
    import csv

    out, size = [], 0
    for n, path in enumerate(sorted(paths)):
        if n >= max_sheets:
            break
        lines = []
        with open(path, encoding="utf-8", errors="replace", newline="") as f:
            for row in csv.reader(f):
                cells = [c.strip() for c in row[:max_cols] if c and c.strip()]
                if cells:
                    lines.append(" | ".join(cells))
                    if len(lines) >= max_rows:
                        lines.append(f"[Лист обрезан: прочитано {max_rows} строк]")
                        break
        if lines:
            name = os.path.splitext(os.path.basename(path))[0]
            block = f"Лист: {name}\n" + "\n".join(lines)
            out.append(block)
            size += len(block)
            if size >= max_chars:
                break
    return "\n\n".join(out)[:max_chars].strip()


SOFFICE_TIMEOUT = 60


async def run_soffice(args: list, timeout: int = SOFFICE_TIMEOUT) -> subprocess.CompletedProcess:
    """Запускает LibreOffice (``soffice --headless``) со своим временным профилем.

    - Профиль (``lo_profile_*``) удаляется после запуска — раньше каталог оставался в /tmp после каждой
      конвертации.
    - Процесс запускается в своей группе; по таймауту завершается вся группа. ``subprocess.run(timeout=…)``
      завершал только запускающий скрипт, а ``soffice.bin`` продолжал работать и занимать процессор
      (06.11.2026: «Контракт 464-ЭК_2026.docx», конвертация дольше 60 с).
    - Свой профиль у каждого запуска: параллельные конвертации не мешают друг другу.

    Args:
        args: Аргументы после ``soffice --headless …`` (``--convert-to``, ``--outdir``, файл).
        timeout: Таймаут, секунд.

    Returns:
        subprocess.CompletedProcess: Результат с ``stdout`` и ``stderr``.

    Raises:
        subprocess.TimeoutExpired: Не уложился в таймаут (процессы завершены).
        subprocess.CalledProcessError: Ненулевой код возврата.
        FileNotFoundError: LibreOffice не установлен.
    """
    import signal

    profile = tempfile.mkdtemp(prefix="lo_profile_")
    cmd = ["soffice", "--headless", "--norestore", "--nofirststartwizard",
           f"-env:UserInstallation=file://{profile}", *args]

    def run() -> subprocess.CompletedProcess:
        """Запуск с ожиданием; по таймауту — завершение группы процессов."""
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                start_new_session=True)
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.communicate()
            raise
        if proc.returncode != 0:
            raise subprocess.CalledProcessError(proc.returncode, cmd, out, err)
        return subprocess.CompletedProcess(cmd, proc.returncode, out, err)

    try:
        return await asyncio.to_thread(run)
    finally:
        shutil.rmtree(profile, ignore_errors=True)


PDF_OCR_DPI = 140          # разрешение страниц для OCR в экспертизе (как было)


def pdf_text_layer_enabled() -> bool:
    """Брать ли текст PDF из текстового слоя (настройка ``EVAL_PDF_TEXT_LAYER``, по умолчанию да)."""
    try:
        from configs import settings as cfg
    except Exception:  # noqa: BLE001 — модуль используется и без настроек
        return True
    return bool(getattr(cfg, "EVAL_PDF_TEXT_LAYER", True))


def _ocr_image_pages() -> bool:
    """Отправлять ли в OCR страницы с растровыми изображениями (``EVAL_PDF_OCR_IMAGE_PAGES``, по умолчанию да)."""
    try:
        from configs import settings as cfg
    except Exception:  # noqa: BLE001
        return True
    return bool(getattr(cfg, "EVAL_PDF_OCR_IMAGE_PAGES", True))


def _xobjects_have_image(resources, depth: int = 0) -> bool:
    """Есть ли среди XObject ресурсов страницы растровое изображение (с заходом в формы, до 3 уровней).

    Args:
        resources: Словарь ``/Resources`` страницы или формы (pypdf).
        depth: Текущая глубина вложенности форм.

    Returns:
        bool: ``True`` — есть ``/Subtype /Image``.
    """
    if resources is None or depth > 3:
        return False
    resources = resources.get_object() if hasattr(resources, "get_object") else resources
    xobjects = resources.get("/XObject") if hasattr(resources, "get") else None
    if xobjects is None:
        return False
    xobjects = xobjects.get_object() if hasattr(xobjects, "get_object") else xobjects
    for ref in xobjects.values():
        obj = ref.get_object() if hasattr(ref, "get_object") else ref
        subtype = obj.get("/Subtype")
        if subtype == "/Image":
            return True
        if subtype == "/Form" and _xobjects_have_image(obj.get("/Resources"), depth + 1):
            return True
    return False


def pdf_image_pages(path: str) -> list:
    """Флаги «на странице есть растровое изображение» по страницам PDF.

    Сначала pypdf (смотрит только словари ресурсов, изображения не декодирует — быстро), иначе pdfplumber.

    Args:
        path: Путь к PDF.

    Returns:
        list: ``[bool, …]`` по страницам; пустой список — определить не удалось.
    """
    try:
        from pypdf import PdfReader

        return [_xobjects_have_image(page.get("/Resources")) for page in PdfReader(path).pages]
    except Exception as e:  # noqa: BLE001 — пробуем pdfplumber
        logger.debug(f"PDF {path}: pypdf не определил изображения: {type(e).__name__}: {e}")
    try:
        import pdfplumber
    except ImportError:   # pdfplumber не входит в requirements — запасной путь только при ручной установке
        return []
    try:
        with pdfplumber.open(path) as pdf:
            return [bool(page.images) for page in pdf.pages]
    except Exception as e:  # noqa: BLE001
        logger.info(f"PDF {path}: изображения на страницах не определены: {type(e).__name__}: {e}")
        return []


def pdf_layer_pages(path: str) -> list:
    """Текстовый слой PDF по страницам и пригодность каждой страницы без OCR.

    Страница пригодна, если текст слоя проходит ``risk_monitoring.pdf_text.layer_page_ok`` и (при
    ``EVAL_PDF_OCR_IMAGE_PAGES``) на ней нет растровых изображений. Если изображения определить не удалось,
    страница считается непригодной — она уйдёт в OCR, как раньше.

    Args:
        path: Путь к PDF.

    Returns:
        list: ``[(текст, пригодна), …]``; пустой список — слой не прочитан (все страницы — в OCR).
    """
    from risk_monitoring.pdf_text import layer_page_ok, text_layer

    texts = text_layer(path)
    if not texts:
        return []
    images = pdf_image_pages(path) if _ocr_image_pages() else [False] * len(texts)
    if len(images) != len(texts):
        images = [True] * len(texts)
    return [(t, layer_page_ok(t) and not img) for t, img in zip(texts, images)]


def pdf_page_count(path: str) -> int:
    """Число страниц PDF (``pdfinfo``); 0 — не определено."""
    try:
        from pdf2image import pdfinfo_from_path

        return int(pdfinfo_from_path(path).get("Pages") or 0)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"PDF {path}: число страниц не определено: {type(e).__name__}: {e}")
        return 0


# Служебные файлы в архивах: не документы (временные файлы Word/Excel «~$…», метаданные macOS и Windows)
_ARCHIVE_JUNK_NAMES = {"thumbs.db", ".ds_store", "desktop.ini"}
ARCHIVE_RANK_DOC, ARCHIVE_RANK_TABLE, ARCHIVE_RANK_OTHER, ARCHIVE_RANK_IMAGE = 0, 1, 2, 3
_DOC_EXT = {".pdf", ".doc", ".docx", ".odt", ".rtf", ".txt", ".html", ".htm", ".xml"}
_TABLE_EXT = {".xlsx", ".xls", ".csv"}
_IMAGE_EXT = {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".tif", ".tiff"}


# Предел длины одной части пути в байтах UTF-8 (NAME_MAX 255 у ext4/overlayfs, с запасом)
_MEMBER_NAME_BYTES = 240


def zip_name(name: str) -> str:
    """Имя члена zip без флага UTF-8: zipfile декодирует его как cp437; архивы из Windows пишут cp866.

    Args:
        name: Имя от zipfile.

    Returns:
        str: Имя в cp866, если оно так перекодируется, иначе исходное.
    """
    try:
        return name.encode("cp437").decode("cp866")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return name


def _short_part(part: str) -> str:
    """Часть пути не длиннее ``_MEMBER_NAME_BYTES`` байт: начало имени + ``~хеш`` + расширение."""
    if len(part.encode("utf-8")) <= _MEMBER_NAME_BYTES:
        return part
    import hashlib

    stem, ext = os.path.splitext(part)
    if len(ext.encode("utf-8")) > 16:   # «расширение» из длинного хвоста после точки — не расширение
        stem, ext = part, ""
    tag = "~" + hashlib.sha1(part.encode("utf-8")).hexdigest()[:8]
    room = _MEMBER_NAME_BYTES - len(tag.encode("utf-8")) - len(ext.encode("utf-8"))
    stem = stem.encode("utf-8")[:room].decode("utf-8", errors="ignore").rstrip(" .")
    return f"{stem}{tag}{ext}"


def safe_member_path(name: str, output_dir: str) -> str:
    """Безопасный относительный путь члена архива: без «..», абсолютных путей и слишком длинных частей.

    Совпадения после сокращения различаются суффиксом ``(2)``, ``(3)`` …

    Args:
        name: Имя члена в архиве.
        output_dir: Каталог распаковки (проверка, что файл с таким именем ещё не записан).

    Returns:
        str: Относительный путь (пусто — имя без пригодных частей).
    """
    parts = [p for p in re.split(r"[\\/]+", name or "") if p not in ("", ".", "..")]
    parts = [_short_part(p) for p in parts]
    if not parts:
        return ""
    rel = os.path.join(*parts)
    stem, ext = os.path.splitext(rel)
    n = 2
    while os.path.exists(os.path.join(output_dir, rel)):
        rel = f"{stem}({n}){ext}"
        n += 1
    return rel


def docx_row_texts(row) -> List[str]:
    """Тексты ячеек строки таблицы DOCX.

    Обычно — ``row.cells`` python-docx: вертикально объединённая ячейка (``w:vMerge``) повторяется в каждой строке
    объединения. На испорченном объединении (продолжение без начала, ссылка на саму себя) python-docx уходит в
    бесконечную рекурсию ``iter_tc_cells → _tc_above`` (03.12.2026, «приложение № 2 к контракту.docx» — файл не
    читался целиком). Тогда тексты берутся прямо из XML ячеек строки (``w:tc`` → ``w:t``), без разворачивания
    объединений: текст объединённой ячейки — один раз, в первой строке.

    Args:
        row: ``docx.table._Row``.

    Returns:
        List[str]: Тексты ячеек по порядку.
    """
    try:
        return [cell.text for cell in row.cells]
    except RecursionError:
        from docx.oxml.ns import qn

        texts = []
        for tc in row._tr.findall(qn("w:tc")):
            paras = ["".join(t.text or "" for t in p.iter(qn("w:t"))) for p in tc.iter(qn("w:p"))]
            texts.append("\n".join(paras))
        return texts


# Сигнатуры архивов по расширению (tar без сигнатуры в начале — не проверяется)
_ARCHIVE_MAGIC = {
    ".zip": (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"),
    ".rar": (b"Rar!\x1a\x07",),
    ".7z": (b"7z\xbc\xaf\x27\x1c",),
    ".gz": (b"\x1f\x8b",), ".tgz": (b"\x1f\x8b",), ".tar.gz": (b"\x1f\x8b",),
    ".bz2": (b"BZh",), ".tbz2": (b"BZh",), ".tar.bz2": (b"BZh",),
    ".xz": (b"\xfd7zXZ\x00",), ".txz": (b"\xfd7zXZ\x00",), ".tar.xz": (b"\xfd7zXZ\x00",),
}


def _zip_kind(path: str) -> str:
    """Zip-контейнер по составу: ``.docx`` / ``.xlsx`` / ``.pptx`` или обычный ``.zip``."""
    try:
        with zipfile.ZipFile(path) as zf:
            names = zf.namelist()
    except zipfile.BadZipFile:
        return ".zip"
    for prefix, kind in (("word/", ".docx"), ("xl/", ".xlsx"), ("ppt/", ".pptx")):
        if any(n.startswith(prefix) for n in names):
            return kind
    return ".zip"


def zip_open(archive: "zipfile.ZipFile", archive_path: str, info: "zipfile.ZipInfo"):
    """Открывает запись zip, даже если имя в оглавлении и в локальном заголовке записаны по-разному.

    Некоторые архиваторы пишут имя в оглавлении в одной кодировке, а в заголовке записи — в другой; zipfile тогда
    отказывается открывать запись («File name in directory … and header … differ», 03.12.2026, «Контракт № 918-ОЭК-25-КР
    плюс лок. сметы.zip» — архив не читался целиком). Данные записи при этом целы: имя для сверки берётся из
    локального заголовка.

    Args:
        archive: Открытый архив.
        archive_path: Путь к архиву (чтение локального заголовка).
        info: Запись.

    Returns:
        Файловый объект записи.
    """
    import struct

    try:
        return archive.open(info)
    except zipfile.BadZipFile as e:
        if "differ" not in str(e):
            raise
    with open(archive_path, "rb") as f:
        f.seek(info.header_offset)
        header = struct.unpack(zipfile.structFileHeader, f.read(zipfile.sizeFileHeader))
        raw = f.read(header[zipfile._FH_FILENAME_LENGTH])
    flags = header[zipfile._FH_GENERAL_PURPOSE_FLAG_BITS]
    info.orig_filename = raw.decode("utf-8" if flags & 0x800 else (archive.metadata_encoding or "cp437"),
                                    errors="replace")
    return archive.open(info)



def is_archive_junk(relative_name: str) -> bool:
    """Служебный файл архива: ``~$*.docx`` (файл-владелец открытого документа Word, 162 байта — LibreOffice и
    python-docx его не открывают), ``._*`` и ``__MACOSX`` (macOS), ``Thumbs.db``, ``.DS_Store``, ``desktop.ini``."""
    parts = re.split(r"[\\/]", relative_name or "")
    base = parts[-1] if parts else ""
    return (base.startswith("~$") or base.startswith("._") or base.lower() in _ARCHIVE_JUNK_NAMES
            or "__MACOSX" in parts)


# Расширения, которые читает read_file (остальные дают лишь строку «Бинарный файл …»)
_READABLE_EXT = {".txt", ".csv", ".json", ".pdf", ".xlsx", ".xls", ".pptx", ".doc", ".docx", ".odt", ".rtf",
                 ".html", ".xml", ".sig", ".jpg", ".jpeg", ".png", ".gif", ".bmp", ".tiff",
                 ".zip", ".rar", ".7z", ".tar", ".tgz", ".tbz2", ".txz", ".gz", ".bz2", ".xz", ".bin"}


def is_readable_name(relative_name: str) -> bool:
    """Файл архива стоит читать: формат, который понимает ``read_file``, или без расширения (определяется по
    содержимому). Чертежи (``.dwg``, ``.dwl``), временные ``.tmp`` и пр. — нет (21.11.2026, архив «РД (КЖ …).rar»)."""
    ext = os.path.splitext(relative_name or "")[1].lower()
    return not ext or ext in _READABLE_EXT


def archive_entry_rank(relative_name: str) -> int:
    """Очередь чтения файла архива при пределах: документы, таблицы, прочее (вложенные архивы …), картинки."""
    ext = os.path.splitext(relative_name or "")[1].lower()
    if ext in _DOC_EXT:
        return ARCHIVE_RANK_DOC
    if ext in _TABLE_EXT:
        return ARCHIVE_RANK_TABLE
    if ext in _IMAGE_EXT:
        return ARCHIVE_RANK_IMAGE
    return ARCHIVE_RANK_OTHER


class FileReader:
    """
    """
    def __init__(self, llm_client, model):
        self.ocr_processor = OCRProcessor(llm_client, model)
        # Пределы чтения архива (process_archive): None — архив читается целиком (экспертиза); риск-мониторинг
        # задаёт словарь max_files / max_images / max_chars / concurrency (settings.RM_ARCHIVE_*)
        self.archive_limits: Optional[Dict[str, int]] = None

        self.semaphore = asyncio.Semaphore(3)
        self.rate_limiter = llm_rate_limiter()  # общий на процесс лимит частоты запросов к модели


    async def read_txt_file(self, file_path: str) -> str:
        """
        Читает и возвращает содержимое текстового файла в кодировке UTF-8.

        Args:
            file_path (str): Путь к .txt файлу, который необходимо прочитать.

        Returns:
            str: Содержимое файла в виде строки. Возвращает пустую строку, если файл пустой.
        """
        async with aiofiles.open(file_path, "r", encoding="utf-8") as f:
            return await f.read()


    async def convert_to_pdf(self, file_path: str, ext: str, original_filename: str) -> str:
        """
        Конвертирует DOC/DOCX в PDF и передает PDF на дальнейшее чтение.

        При ошибке конвертации возвращается к обычному способу чтения
        исходного документа.
        """
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                tmpdir_path = Path(tmpdir)

                logger.info(f"Конвертация {original_filename} в PDF...")
                result = await run_soffice(
                    ["--convert-to", "pdf:writer_pdf_Export", "--outdir", str(tmpdir_path), file_path])
                
                # LibreOffice сохраняет PDF с тем же именем, что и исходный файл
                pdf_path = tmpdir_path / f"{Path(file_path).stem}.pdf"
                if not pdf_path.exists():
                    raise FileNotFoundError(f"LibreOffice не создал PDF. STDERR: {result.stderr}")

                logger.info(f"Файл {original_filename} успешно конвертирован в PDF: {pdf_path}")
                return await self.read_pdf_file(str(pdf_path), original_filename)

            
        except subprocess.TimeoutExpired:
            # большой документ: без трассировки, текст читается напрямую
            logger.warning(f"Конвертация {ext.upper()} → PDF для {original_filename} дольше {SOFFICE_TIMEOUT} с — "
                           f"читаем {ext.upper()} напрямую")
            return await self.read_doc_file(file_path, ext, original_filename)
        except Exception as e:
            logger.error(f"Ошибка конвертации {ext.upper()} → PDF для {original_filename}: {e}", exc_info=True)
            logger.info(f"Пробуем обычный способ чтения {ext.upper()} файла: {original_filename}")
            return await self.read_doc_file(file_path, ext, original_filename)


    async def read_doc_file(self, file_path: str, ext: str, original_filename:str) -> str:
        """
        Читает файл формата .doc или .docx и извлекает из него текстовое содержимое.

        Для .docx дополнительно извлекается текст с изображений с помощью OCR.
        Проверяет существование файла, его размер и поддержку формата.

        Args:
            file_path (str): Путь к файлу .doc или .docx.

        Raises:
            ValueError: Если файл не существует.
            ValueError: Если файл пустой.
            ValueError: Если формат файла не поддерживается (не .doc и не .docx).
            ValueError: Если возникает ошибка при чтении файла .doc.
            ValueError: Если происходит ошибка на этапе обработки.

        Returns:
            str: Извлечённый текст из документа. В случае ошибки — исключение.
        """
        try:
            if not os.path.exists(file_path):
                raise ValueError("Файл не существует")
            if os.path.getsize(file_path) == 0:
                raise ValueError("Файл пустой")
            if ext == '.docx':
                return await self.extract_text_and_images_from_docx(file_path, original_filename, ocr_func=self.ocr_processor.ocr_image_with_qwen_vl)
            elif ext in {'.doc', '.odt', '.rtf'}:
                with tempfile.TemporaryDirectory() as tmpdir:
                    tmpdir = Path(tmpdir)

                    # Пробуем конвертацию DOC → DOCX через LibreOffice
                    try:
                        # таймаут и свой профиль: раньше без таймаута — зависший LibreOffice держал прогон
                        await run_soffice(["--convert-to", "docx", "--outdir", str(tmpdir), file_path])

                        docx_path = tmpdir / (Path(file_path).stem + ".docx")
                        if docx_path.exists():
                            return await self.extract_text_and_images_from_docx(
                                str(docx_path),
                                original_filename,
                                ocr_func=self.ocr_processor.ocr_image_with_qwen_vl
                            )

                    except Exception as e:
                        logger.warning(f"LibreOffice не сработал для {original_filename}: {e}. Пробуем antiword...")
                        
                        if ext == '.doc':
                            try:
                                # Пробуем antiword
                                # .stdout — у результата, а не у корутины (раньше antiword не срабатывал никогда)
                                res = await asyncio.to_thread(
                                    subprocess.run, ["antiword", file_path], capture_output=True, text=True,
                                    timeout=SOFFICE_TIMEOUT)
                                text = (res.stdout or "").strip()

                                if text:
                                    return text
                                else:
                                    raise ValueError("antiword не вернул текст")

                            except Exception as e:
                                logger.warning(f"antiword не сработал: {e}. Пробуем catdoc...")

                                # Используем catdoc
                                try:
                                    result = await asyncio.to_thread(
                                        subprocess.run,
                                        ["catdoc", file_path],
                                        capture_output=True,
                                        text=True
                                    )
                                    return result.stdout.strip()
                                except Exception as e2:
                                    raise ValueError(f"Ошибка чтения DOC: {e2}")
                
            else:
                raise ValueError("Неподдерживаемый формат файла")
            
        except Exception as e:
            logger.error(f"Ошибка обработки документа: {str(e)}")
            raise ValueError(f"Ошибка обработки файла: {str(e)}")


    async def read_pptx_file(self, file_path: str) -> str:
        """
        Извлекает текстовое содержимое из презентации PowerPoint (.pptx).

        Проходит по всем слайдам и извлекает текст из всех доступных фигур (shape),
        включая заголовки, пункты списка и другие текстовые блоки.

        Args:
            file_path (str): Путь к файлу .pptx.

        Returns:
            str: Объединённый текст всех слайдов, разделённый переносами строк.
                Возвращает пустую строку, если текст не найден.
        """
        presentation = await asyncio.to_thread(Presentation, file_path)
        text_content = []
        for slide in presentation.slides:
            for shape in slide.shapes:
                if hasattr(shape, "text"):
                    text_content.append(shape.text)
        return "\n".join(text_content)


    async def read_pdf_file(self, file_path: str, original_filename:str) -> str:
        """
        Извлекает текст из PDF: текстовый слой там, где он пригоден, OCR (Qwen-VL) — для остальных страниц.

        Раньше в OCR шла каждая страница, даже если в PDF уже был текст (в том числе все документы Word,
        которые читаются через конвертацию в PDF). Теперь страница берётся из текстового слоя, если:

        - включена настройка ``EVAL_PDF_TEXT_LAYER``;
        - текст слоя пригоден (``risk_monitoring.pdf_text.layer_page_ok``: достаточно букв, нет ``(cid:NN)``
          и «кракозябр»);
        - на странице нет растровых изображений (при ``EVAL_PDF_OCR_IMAGE_PAGES``). Изображение на странице —
          это может быть скан, подпись или печать: модель OCR описывает их в ``visual_notes``, а проверка
          полноты документов на это опирается, поэтому такие страницы по-прежнему распознаются моделью.

        Страницы для OCR рендерятся по одной сразу в JPEG (``paths_only``), так что в памяти не держатся
        изображения всех страниц документа.

        Разметка: ``Page N:`` + ``Страница N: <текст слоя>`` или ``Page N:`` + ``Страница N (OCR): <ответ OCR>``
        (как раньше) — оба варианта понимает ``knowledge_store.pages.PAGE_MARKER_RE``.

        Args:
            file_path (str): Путь к PDF-файлу.
            original_filename (str): Имя исходного файла (для журнала и OCR).

        Raises:
            ValueError: Если произошла ошибка при чтении или обработке файла.

        Returns:
            str: Объединённый текст всех страниц.
                Если текст не распознан, возвращает "[Нет читаемого текста]".
        """
        async def process_page(i: int, temp_dir: str) -> str:
            """Рендерит одну страницу сразу в JPEG и распознаёт её (в памяти — только эта страница)."""
            async with self.semaphore:
                paths = await asyncio.to_thread(
                    convert_from_path, file_path, dpi=PDF_OCR_DPI, first_page=i + 1, last_page=i + 1,
                    output_folder=temp_dir, fmt="jpeg", paths_only=True, output_file=f"page_{i + 1}",
                )
                if not paths:
                    raise ValueError("страница не отрисована")
                ocr_text = await self.ocr_processor.ocr_image_with_qwen_vl(paths[0], original_filename)
                try:
                    os.remove(paths[0])          # изображение больше не нужно — не копим их во временной папке
                except OSError:
                    pass
                return f"Страница {i+1} (OCR): {ocr_text}"

        try:
            layer = await asyncio.to_thread(pdf_layer_pages, file_path) if pdf_text_layer_enabled() else []
            total = len(layer) or await asyncio.to_thread(pdf_page_count, file_path)
            if not total:
                # ни pypdf, ни poppler не прочитали структуру (нет trailer / xref, «EOF marker not found»):
                # файл повреждён или обрезан — повторное чтение того же файла ничего не даст
                raise BrokenFile("не удалось определить число страниц — PDF повреждён или обрезан")
            need_ocr = [i for i in range(total) if i >= len(layer) or not layer[i][1]]

            ocr_texts: dict = {}
            if need_ocr:
                with tempfile.TemporaryDirectory() as temp_dir:
                    res = await asyncio.gather(*(process_page(i, temp_dir) for i in need_ocr),
                                               return_exceptions=True)
                ocr_texts = dict(zip(need_ocr, res))

            results = []
            for i in range(total):
                if i not in ocr_texts:
                    results.append(f"Page {i+1}:\nСтраница {i+1}: {layer[i][0].strip()}")
                elif isinstance(ocr_texts[i], Exception):
                    results.append(f"Страница {i+1} (OCR): [Ошибка: {ocr_texts[i]}]")
                else:
                    results.append(f'Page {i+1}:\n{ocr_texts[i]}')
            logger.info(f"PDF {original_filename}: страниц {total}, текстовый слой {total - len(need_ocr)}, "
                        f"OCR {len(need_ocr)}")

            result = "\n\n".join(results)
            return result.strip() if result.strip() else "[Нет читаемого текста]"

        except BrokenFile:
            raise
        except Exception as e:
            raise ValueError(f"Ошибка при обработке {original_filename} через OCR: {str(e)}")


    async def read_excel_file(self, file_path: str, ext: str) -> str:
        """
        Читает содержимое Excel-файла (.xls или .xlsx) и преобразует его в текстовый формат.

        .xlsx читается потоково (:func:`xlsx_text_limited`, openpyxl ``read_only``) с ограничениями строк, столбцов,
        листов и символов (``EXCEL_MAX_*``): память и время не зависят от размеченного размера листа. .xls — через
        `openpyxl`, затем `xlrd` (не больше ``EXCEL_MAX_ROWS`` строк на лист), при неудаче — LibreOffice.

        Args:
            file_path (str): Путь к Excel-файлу на диске.

        Raises:
            ValueError: Если файл не существует или имеет неподдерживаемое расширение.
            RuntimeError: Если все попытки чтения файла завершились ошибкой.
            ValueError: Если указан неверный путь к файлу.
            RuntimeError: Если возникла ошибка при обработке данных Excel.

        Returns:
            str: Текстовое представление всех листов Excel-файла, включая:
                - название каждого листа,
                - табличные данные в читаемом формате (ограничено 20 строками на лист),
                - очищенные от NaN значения.
                Отсутствующие ячейки заменяются пустыми строками, технические названия колонок (например, 'Unnamed') переименовываются.
                В случае ошибки чтения — вызывается исключение.
        """
        if not os.path.exists(file_path):
            raise ValueError(f"Файл не найден: {file_path}")
        limits = excel_limits()
        if ext not in ('.xls', '.xlsx'):
            raise ValueError("Поддерживаются только файлы .xls и .xlsx")
        # формат — по содержимому, а не по расширению (25.11.2026): .xls бывает OOXML/ODS-архивом или HTML-таблицей,
        # .xlsx — ODS; прежняя цепочка «openpyxl → pandas + xlrd → LibreOffice» для .xls не работала вовсе
        # (pandas 2.x не принимает xlrd 1.2.0), а нечитаемый файл давал ошибку анализа с повторами
        kind = sniff_spreadsheet(file_path)
        errors = []
        full_text = ""
        try:
            if kind == "ole2":
                full_text = await asyncio.to_thread(xls_text_limited, file_path, **limits)
            elif kind == "zip":
                # потоково, с ограничениями: полная загрузка книги-сметы (лист размечен до 1 048 576 строк) занимала
                # гигабайты памяти и подвешивала прогон (РМ 31.10.2026)
                full_text = await asyncio.to_thread(xlsx_text_limited, file_path, **limits)
            elif kind == "markup":
                full_text = await self.read_html(file_path)
        except Exception as e:  # noqa: BLE001 — дальше LibreOffice
            errors.append(f"{kind}: {type(e).__name__}: {e}")
            logger.warning(f"Таблица {os.path.basename(file_path)} ({kind}) не прочитана напрямую: {e} — LibreOffice")
        if full_text and full_text.strip():
            logger.info(f"Успешно извлечен текст из Excel ({kind}): {len(full_text)} символов")
            return full_text
        if kind != "markup":
            try:
                full_text = await self.read_excel_with_libreoffice(file_path)
                if full_text and full_text.strip():
                    return full_text
            except Exception as e:  # noqa: BLE001 — дальше CSV
                errors.append(f"LibreOffice→xlsx: {e}")
            try:
                full_text = await self.read_spreadsheet_csv_libreoffice(file_path)
                if full_text and full_text.strip():
                    logger.info(f"Таблица прочитана через LibreOffice → CSV: {len(full_text)} символов")
                    return full_text
            except Exception as e:  # noqa: BLE001
                errors.append(f"LibreOffice→csv: {e}")
        # повреждённый или пустой файл: не ошибка анализа с повторами (повторное чтение ничего не даст), а документ
        # «нет текста» (ai_file_analyzer._load_document, BrokenFile) — сначала пробуется ссылка ЕИС
        raise BrokenFile("таблица не читается (" + "; ".join(errors)[:400] + ")" if errors
                         else "в таблице нет текста")

    async def read_spreadsheet_csv_libreoffice(self, file_path: str) -> str:
        """Таблица через LibreOffice в CSV — без разбора XML (последняя попытка, когда xlsx после конвертации не
        читается: «StartTag: invalid element name», 25.11.2026). Сначала все листы (LibreOffice ≥ 7.2, лист ``-1``),
        иначе первый лист.

        Returns:
            str: Текст листов (:func:`csv_files_text`) или пустая строка.
        """
        temp_dir = tempfile.mkdtemp()
        try:
            # кодировка вывода — явно UTF-8 (76) в обоих вариантах: без параметров фильтра LibreOffice пишет CSV в
            # кодировке системы, и в контейнере (без локали UTF-8) кириллица превращалась в «Ð¨Ð¿…» (CI 25.11.2026)
            for target in ('csv:Text - txt - csv (StarCalc):44,34,76,1,,0,false,true,false,false,false,-1',
                           'csv:Text - txt - csv (StarCalc):44,34,76,1'):
                try:
                    await run_soffice(['--convert-to', target, '--outdir', temp_dir, file_path])
                except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
                    logger.warning(f"LibreOffice → CSV ({target[:3]}…): {type(e).__name__}")
                    continue
                files = [os.path.join(temp_dir, f) for f in os.listdir(temp_dir) if f.endswith('.csv')]
                if files:
                    return await asyncio.to_thread(csv_files_text, files, **excel_limits())
            return ""
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)


    async def read_excel_with_libreoffice(self, file_path: str) -> str:
        """
        Читает Excel-файл (.xls и др.) с помощью LibreOffice, конвертируя его в .xlsx и извлекая текстовое содержимое.

        Является резервным методом для обработки старых или повреждённых Excel-файлов, которые не удаётся прочитать
        стандартными библиотеками (например, `xlrd` или `openpyxl`). Запускает LibreOffice в headless-режиме,
        конвертирует файл во временный формат .xlsx, затем читает его с помощью pandas и преобразует в строку.

        Args:
            file_path (str): Путь к исходному Excel-файлу (обычно .xls), который необходимо обработать.

        Raises:
            RuntimeError: Если LibreOffice не установлен или недоступен в системе.
            RuntimeError: Если команда конвертации завершилась с ошибкой.
            RuntimeError: Если после конвертации не найден выходной .xlsx-файл.
            RuntimeError: Если произошла ошибка при чтении сконвертированного файла.
            RuntimeError: Если возникла любая другая ошибка на этапе обработки (общее исключение).

        Returns:
            str: Текстовое представление всех листов файла, включая:
                - название каждого листа,
                - строки с ячейками через « | » (не больше ``EXCEL_MAX_ROWS`` строк на лист, см. ``xlsx_text_limited``).
                При ошибке — выбрасывает исключение с детализацией проблемы.
        """
        temp_dir = None
        try:
            temp_dir = tempfile.mkdtemp()
            temp_xlsx_path = os.path.join(temp_dir, "converted.xlsx")
            
            try:
                await run_soffice(['--convert-to', 'xlsx:Calc MS Excel 2007 XML', '--outdir', temp_dir, file_path])
            except FileNotFoundError:
                raise RuntimeError("LibreOffice не доступен")
            except subprocess.TimeoutExpired:
                raise RuntimeError(f"Конвертация дольше {SOFFICE_TIMEOUT} с")
            except subprocess.CalledProcessError as e:
                raise RuntimeError(f"Ошибка конвертации: {e.stderr}")
            
            # Ищем сконвертированный файл
            converted_files = [f for f in os.listdir(temp_dir) if f.endswith('.xlsx')]
            if not converted_files:
                raise RuntimeError("Не удалось найти сконвертированный файл")
            
            temp_xlsx_path = os.path.join(temp_dir, converted_files[0])
            # потоково и с ограничениями, как .xlsx (полная загрузка pandas подвешивала прогон на больших книгах)
            return await asyncio.to_thread(xlsx_text_limited, temp_xlsx_path, **excel_limits())
            
        except Exception as e:
            logger.error(f"Ошибка конвертации через LibreOffice: {str(e)}")
            raise RuntimeError(f"Не удалось обработать Excel файл даже через LibreOffice: {str(e)}")
        finally:
            if temp_dir and os.path.exists(temp_dir):
                try:
                    shutil.rmtree(temp_dir)
                except Exception as cleanup_error:
                    logger.warning(f"Ошибка при очистке временных файлов: {cleanup_error}")


    async def extract_text_and_images_from_docx(self, file_path: str, original_filename:str, ocr_func=None) -> str:
        """
        Извлекает текст и распознаёт текст с изображений из файла DOCX.

        Функция извлекает текст из абзацев и таблиц документа, а также обрабатывает встроенные изображения,
        извлекая их из ZIP-структуры DOCX. Для каждого изображения можно выполнить OCR с помощью переданной
        функции `ocr_func`. Результаты объединяются в единый текстовый вывод.

        Args:
            file_path (str): Путь к файлу .docx.
            ocr_func (callable, optional): Функция для распознавания текста на изображении. 
                                        Должна принимать путь к изображению и возвращать строку с текстом.
                                        Если не указана, изображения помечаются без распознавания.
                                        Defaults to None.

        Raises:
            ValueError: Если произошла ошибка при обработке файла DOCX.

        Returns:
            str: Объединённый текст, содержащий:
                - обычный текст из документа;
                - результаты OCR с изображений (если `ocr_func` указана) или метки изображений.
                Все элементы разделены переносами строк. В случае ошибки — исключение.
        """
        try:
            with tempfile.TemporaryDirectory() as temp_dir:
                doc = await asyncio.to_thread(Document, file_path)
                result = []
                for para in doc.paragraphs:
                    if para.text.strip():
                        result.append(para.text)
                for table in doc.tables:
                    for row in table.rows:
                        for text in docx_row_texts(row):
                            if text.strip():
                                result.append(text)

                image_texts = []
                doc_zip = await asyncio.to_thread(zipfile.ZipFile, file_path)
                image_files = [name for name in doc_zip.namelist() if name.startswith('word/media/')]
                for img_file in image_files:
                    try:
                        if img_file.lower().endswith(('.wmf', '.emf')):
                            logger.info(f"Пропускаем неподдерживаемый формат изображения: {img_file}")
                            continue
                        img_data = doc_zip.read(img_file)
                        img_path = os.path.join(temp_dir, os.path.basename(img_file))
                        async with aiofiles.open(img_path, 'wb') as f:
                            await f.write(img_data)
                        if ocr_func:
                            ocr_text = await ocr_func(img_path, original_filename)
                            image_texts.append(f"[OCR из изображения {os.path.basename(img_file)}]: {ocr_text}")
                        else:
                            image_texts.append(f"[Изображение: {os.path.basename(img_file)}]")
                    except Exception as e:
                        logger.error(f"Ошибка обработки изображения {img_file}: {str(e)}")
                        continue

                if image_texts:
                    result.append("\n".join(image_texts))
                return "\n".join(result)

        except Exception as e:
            logger.error(f"Ошибка обработки DOCX: {str(e)}")
            raise ValueError(f"Ошибка обработки DOCX: {str(e)}")
        

    async def extract_archive(self, archive_path: str, ext: str, output_dir: str) -> Dict[str, str]:
        """Извлекает архив любого поддерживаемого типа.

        zip, rar и tar распаковываются по одному файлу с безопасными именами (:func:`safe_member_path`): имя длиннее
        предела файловой системы (255 байт; кириллица — 2 байта на символ) сокращается — 20.11.2026 архив
        с файлом «33. Аппаратно-программный комплекс … с виртуальным пациентом.pdf» не читался целиком (Errno 36);
        пути с «..» и абсолютные не выходят за ``output_dir``; русские имена zip без флага UTF-8 — в cp866.

        Args:
            archive_path: Путь к архиву.
            ext: Расширение архива.
            output_dir: Каталог распаковки.

        Returns:
            Dict[str, str]: Сохранённое имя (относительно ``output_dir``) → исходное имя в архиве, для файлов,
            имя которых пришлось изменить.
        """
        renamed: Dict[str, str] = {}

        def _save(name: str, open_member) -> None:
            """Записывает член архива под безопасным именем."""
            rel = safe_member_path(name, output_dir)
            if not rel:
                return
            dst = os.path.join(output_dir, rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            try:
                with open_member() as src, open(dst, "wb") as out:
                    shutil.copyfileobj(src, out)
            except BaseException:
                if os.path.exists(dst):
                    os.unlink(dst)   # недописанный файл (запись продолжается в отсутствующем томе) не читаем
                raise
            original = name.replace("\\", "/").lstrip("/")
            if rel.replace(os.sep, "/") != original:
                renamed[rel] = original

        def _extract():

            if ext == ".zip":
                with zipfile.ZipFile(archive_path) as archive:
                    for info in archive.infolist():
                        if not info.is_dir():
                            name = info.filename if info.flag_bits & 0x800 else zip_name(info.filename)
                            try:
                                _save(name, lambda i=info: zip_open(archive, archive_path, i))
                            except Exception as e:  # noqa: BLE001 — одна запись не должна ронять весь архив
                                logger.warning(f"Архив {os.path.basename(archive_path)}: запись «{name}» не "
                                               f"извлечена: {type(e).__name__}: {e}")

            elif ext == ".rar":
                with rarfile.RarFile(archive_path) as archive:
                    for info in archive.infolist():
                        if not info.is_dir():
                            try:
                                _save(info.filename, lambda i=info: archive.open(i))
                            except Exception as e:  # noqa: BLE001
                                # 04.12.2026 «… (ПД).part1.rar» без следующих томов: запись, продолжающаяся во
                                # втором томе, обрывалась («Failed the read enough data») и падал весь архив
                                logger.warning(f"Архив {os.path.basename(archive_path)}: запись «{info.filename}» "
                                               f"не извлечена (нет следующего тома или запись повреждена): "
                                               f"{type(e).__name__}: {e}")

            elif ext == ".7z":
                with py7zr.SevenZipFile(archive_path, "r") as archive:
                    archive.extractall(output_dir)

            elif ext in [
                ".tar",
                ".tar.gz",
                ".tgz",
                ".tar.bz2",
                ".tbz2",
                ".tar.xz",
                ".txz",
            ]:
                with tarfile.open(archive_path, "r:*") as archive:
                    for member in archive.getmembers():
                        if member.isfile():
                            _save(member.name, lambda m=member: archive.extractfile(m))

            elif ext == ".gz":
                filename = os.path.basename(archive_path[:-3])

                out_file = os.path.join(output_dir, filename)

                with gzip.open(archive_path, "rb") as fin:
                    with open(out_file, "wb") as fout:
                        shutil.copyfileobj(fin, fout)

            elif ext == ".bz2":

                filename = os.path.basename(archive_path[:-4])

                out_file = os.path.join(output_dir, filename)

                with bz2.open(archive_path, "rb") as fin:
                    with open(out_file, "wb") as fout:
                        shutil.copyfileobj(fin, fout)

            elif ext == ".xz":

                filename = os.path.basename(archive_path[:-3])

                out_file = os.path.join(output_dir, filename)

                with lzma.open(archive_path, "rb") as fin:
                    with open(out_file, "wb") as fout:
                        shutil.copyfileobj(fin, fout)

            else:
                raise ValueError(f"Архив {ext} не поддерживается")

        await asyncio.to_thread(_extract)
        return renamed


    async def process_archive(self, file_path: str, ext: str) -> str:
        """Извлекает архив и читает вложенные документы.

        Служебные файлы (временные файлы Word ``~$*.docx``, ``Thumbs.db``, ``__MACOSX`` …) пропускаются всегда:
        это не документы, а их чтение давало ошибки с трассировкой (18.11.2026, архив проектной документации).

        Без ``self.archive_limits`` (экспертиза) читаются все остальные файлы, как раньше — параллельно. С пределами
        (риск-мониторинг): файлы по очереди «документы → таблицы → прочее → картинки», не больше ``max_files``
        файлов и ``max_images`` картинок (OCR), пока текст не превысит ``max_chars``; по ``concurrency`` файлов
        одновременно. Непрочитанные файлы перечисляются в конце текста именами.

        Args:
            file_path: Путь к архиву.
            ext: Расширение архива.

        Returns:
            str: Тексты файлов с заголовками ``=== имя ===``.
        """

        async def process_single_file(file_path, relative_name):
            try:
                text = await self.read_file(
                    file_path,
                    original_filename=relative_name
                )
                return f"=== {relative_name} ===\n{text}"

            except Exception as e:
                return f"=== {relative_name} ===\n[Ошибка чтения: {e}]"

        limits = self.archive_limits
        with tempfile.TemporaryDirectory() as tmpdir:

            renamed = await self.extract_archive(file_path, ext, tmpdir) or {}

            entries = []   # (полный путь, имя внутри архива)
            not_text = []  # файлы форматов без текста — только имена
            skipped_junk = 0
            for root, _, files in os.walk(tmpdir):
                for filename in files:
                    full_path = os.path.join(root, filename)
                    relative_name = os.path.relpath(full_path, tmpdir)
                    relative_name = renamed.get(relative_name, relative_name)   # исходное имя, если сокращено
                    if is_archive_junk(relative_name):
                        skipped_junk += 1
                        continue
                    if not is_readable_name(relative_name):
                        not_text.append(relative_name)   # чертежи .dwg, .tmp и пр.: read_file их не читает
                        continue
                    entries.append((full_path, relative_name))
            if skipped_junk:
                logger.info(f"Архив {os.path.basename(file_path)}: пропущено служебных файлов {skipped_junk}")

            if not_text:
                logger.info(f"Архив {os.path.basename(file_path)}: нетекстовых файлов {len(not_text)} "
                            f"({', '.join(sorted({os.path.splitext(n)[1].lower() or '?' for n in not_text}))}) — "
                            f"перечислены по именам")
            if not limits:
                results = list(await asyncio.gather(*(process_single_file(f, n) for f, n in entries)))
                skipped, total = [], 0
            else:
                results, skipped, total = await self._read_archive_limited(entries, limits, process_single_file)
        if not_text:
            shown = sorted(not_text)[:100]
            more = f"\nи ещё {len(not_text) - len(shown)}" if len(not_text) > len(shown) else ""
            results.append("=== Нетекстовые файлы (чертежи, служебные и пр. — не читались) ===\n"
                           + "\n".join(shown) + more)
        if not limits:
            return "\n\n".join(results)

        if skipped:
            shown = skipped[:100]
            more = f" и ещё {len(skipped) - len(shown)}" if len(skipped) > len(shown) else ""
            results.append(f"=== Не прочитано (предел чтения архива: прочитано {len(entries) - len(skipped)} из "
                           f"{len(entries)} файлов, {total} символов) ===\n" + "\n".join(n for _, n in shown) + more)
            logger.info(f"Архив {os.path.basename(file_path)}: прочитано {len(entries) - len(skipped)} из "
                        f"{len(entries)} файлов ({total} символов), остальные — по пределам архива")
        return "\n\n".join(results)

    @staticmethod
    async def _read_archive_limited(entries, limits, read_one):
        """Читает файлы архива по очереди приоритета до пределов (см. :meth:`process_archive`).

        Args:
            entries: ``[(путь, имя в архиве)]``.
            limits: ``max_files``, ``max_images``, ``max_chars``, ``concurrency``.
            read_one: Корутина ``(путь, имя) -> текст``.

        Returns:
            tuple: ``(тексты, непрочитанные [(путь, имя)], символов прочитано)``.
        """
        max_files = int(limits.get("max_files") or len(entries) or 1)
        max_images = int(limits.get("max_images", max_files))
        max_chars = int(limits.get("max_chars") or 0)
        step = max(1, int(limits.get("concurrency") or 4))
        ordered = sorted(entries, key=lambda e: (archive_entry_rank(e[1]), e[1]))
        chosen, images = [], 0
        for e in ordered:
            if len(chosen) >= max_files:
                break
            if archive_entry_rank(e[1]) == ARCHIVE_RANK_IMAGE:
                if images >= max_images:
                    continue
                images += 1
            chosen.append(e)
        results, total, done = [], 0, 0
        while done < len(chosen) and not (max_chars and total >= max_chars):
            batch = chosen[done:done + step]
            texts = await asyncio.gather(*(read_one(f, n) for f, n in batch))
            results.extend(texts)
            total += sum(len(t) for t in texts)
            done += len(batch)
        read = {n for _, n in chosen[:done]}
        skipped = [e for e in ordered if e[1] not in read]
        return results, skipped, total


    async def read_html(self, html_path: str) -> str:
        """Текст HTML-файла (печатные формы ЕИС, платёжки из банка) без служебных тегов.

        Args:
            html_path: Путь к файлу.

        Returns:
            str: Текст по строкам, без пустых строк.
        """
        async with aiofiles.open(html_path, 'rb') as f:
            raw_html = await f.read()
        # кодировка: UTF-8, а если не декодируется — windows-1251 (старые печатные формы)
        try:
            html_content = raw_html.decode("utf-8-sig")
        except UnicodeDecodeError:
            html_content = raw_html.decode("cp1251", errors="replace")

        soup = BeautifulSoup(html_content, 'html.parser')

        # Удаляем служебные блоки, если они есть
        for tag in soup(['script', 'style', 'meta', 'link']):
            tag.decompose()

        # Заменяем <br> и <p> на переносы строк
        for br in soup.find_all('br'):
            br.replace_with('\n')

        # Извлекаем текст, убираем лишние пробелы и пустые строки
        text = soup.get_text(separator='\n', strip=True)
        clean_lines = [line.strip() for line in text.splitlines() if line.strip()]
        
        return '\n'.join(clean_lines)


    async def html_to_pdf(self, html_path: str, original_filename:str) -> str:
        """Асинхронно конвертирует HTML-файл в PDF с помощью wkhtmltopdf"""
        with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf") as tmp:
            pdf_path = tmp.name

        try:
            result = await asyncio.to_thread(
                subprocess.run,
                [
                    "wkhtmltopdf",

                    # 🔥 ключевые настройки
                    "--print-media-type",          # использовать @media print
                    "--enable-local-file-access",  # доступ к локальным ресурсам
                    "--encoding", "utf-8",

                    # 📄 формат страницы
                    "--page-size", "A4",
                    "--margin-top", "10mm",
                    "--margin-bottom", "10mm",
                    "--margin-left", "10mm",
                    "--margin-right", "10mm",

                    # ⚙️ стабильность
                    "--load-error-handling", "ignore",
                    "--load-media-error-handling", "ignore",
                    # "--no-images",
                    # "--disable-javascript",

                    html_path,
                    pdf_path
                ],
                capture_output=True,
                text=True,
                timeout=30)
            
            if result.returncode != 0:
                raise RuntimeError(f"wkhtmltopdf failed: {result.stderr}")
            
            return await self.read_pdf_file(pdf_path, original_filename)
        
        except Exception as e:
            logger.error(f"Ошибка конвертации HTML → PDF для {original_filename}: {e}")
            raise


    async def read_xml_file(self, file_path: str) -> str:
        """
        Асинхронно читает XML-файл и преобразует в плоский текст.
        Безопасно для внешних XML.
        """

        def _parse_xml():
            try:
                lines = []

                for event, elem in ET.iterparse(file_path, events=("end",)):
                    tag = elem.tag.split('}')[-1]
                    text = (elem.text or "").strip()

                    if text:
                        lines.append(f"{tag}: {text}")

                    elem.clear()

                return "\n".join(lines)

            except Exception as e:
                logger.warning(f"Не удалось распарсить XML: {e}")

                try:
                    with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
                        return f.read()
                except Exception:
                    return ""

        return await asyncio.to_thread(_parse_xml)


    def get_extension(self, filename: str) -> str:
        """Расширение файла в нижнем регистре (``.pdf``, ``.tar.gz``) или пустая строка.

        Печатные формы ЕИС скачиваются с именем без расширения, но с точкой внутри:
        «Печатная-форма-контракта-№-…-(версия-0,-док.-15406010760260001600001)». ``os.path.splitext`` давал
        «расширение» ``.-15406010760260001600001)``, файл считался неподдерживаемым и превращался в строку
        «Бинарный файл tmp…» (19.10.2026). Теперь такое «расширение» не считается расширением, и формат
        определяется по содержимому.

        Args:
            filename: Имя файла.

        Returns:
            str: Расширение с точкой или ``""``.
        """
        filename = (filename or "").lower()

        for ext in (
            ".tar.gz",
            ".tar.bz2",
            ".tar.xz",
            ".tgz",
            ".tbz2",
            ".txz",
        ):
            if filename.endswith(ext):
                return ext

        ext = os.path.splitext(filename)[1]
        # настоящее расширение — точка и 1–5 латинских букв/цифр; «.-1540…)» и «. док» — часть имени
        return ext if re.fullmatch(r"\.[a-z0-9]{1,5}", ext) else ""

    async def source_format(self, file_path: str, filename: str) -> str:
        """Настоящий формат файла: по расширению имени, а если его нет или оно незнакомое — по содержимому.

        Нужен для названия документа («…, печатная форма ЕИС», «(формат XML)»): у печатных форм ЕИС расширения в
        имени нет, а текст HTML после чтения уже не отличить от текста PDF.

        Args:
            file_path: Путь к файлу на диске.
            filename: Имя файла.

        Returns:
            str: Расширение с точкой (``.html``, ``.xml``, ``.pdf`` …) или ``.bin``.
        """
        ext = self.get_extension(filename)
        if ext and ext in _READABLE_EXT and ext not in (".bin", ".txt"):
            return ext
        try:
            return await self.detect_binary_file_type(file_path)
        except Exception:  # noqa: BLE001 — формат нужен только для названия
            return ext or ".bin"


    async def read_file(self, file_path: str, original_filename: str = None) -> str:
        """Текст файла (:meth:`_read_file_raw`) без суррогатных символов (:func:`clean_surrogates`).

        Args:
            file_path: Путь к файлу на диске.
            original_filename: Оригинальное имя файла (по нему определяется расширение).

        Returns:
            str: Извлечённый текст.
        """
        text = await self._read_file_raw(file_path, original_filename)
        return clean_surrogates(text) if isinstance(text, str) else text

    async def _read_file_raw(self, file_path: str, original_filename: str = None) -> str:
        """
        Читает файл и извлекает текстовое содержимое с улучшенной обработкой бинарных файлов

        Args:
            file_path (str): Путь к файлу на диске.
            original_filename (str, optional): Оригинальное имя файла (может отличаться от имени во временном хранилище).
                                            Используется для определения расширения. Defaults to None.

        Raises:
            ValueError: Если произошла ошибка при чтении файла (например, повреждён, недоступен).

        Returns:
            str: Извлечённый текст или сообщение о типе файла, если формат не поддерживается.
                Для неподдерживаемых бинарных форматов возвращается строка вида "Бинарный файл ...".
        """
        ext = self.get_extension(original_filename)
        logger.info(f"Чтение файла: {original_filename} (расширение: {ext})")
        if is_archive_junk(os.path.basename(original_filename or "")):
            # 03.12.2026: «~$явка Капица 25 .docx» (0 КБ) загружен как документ — это файл-владелец открытого
            # документа Word, текста в нём нет; LibreOffice и python-docx его не открывают
            raise BrokenFile(f"служебный файл «{original_filename}» (файл-владелец Word/Excel), не документ")
        if ext in _ARCHIVE_MAGIC:
            real = await self._real_archive_type(file_path, ext)
            if real != ext:
                # «Приложение № 6 к контракту.zip» — не zip, «Сметы … .rar» — не rar (03.12.2026): читаем по формату
                logger.info(f"Файл {original_filename}: расширение {ext}, а по содержимому {real} — читаем как {real}")
                new_path = file_path + real
                shutil.copy2(file_path, new_path)
                try:
                    return await self.read_file(new_path, os.path.splitext(original_filename or "file")[0] + real)
                finally:
                    if os.path.exists(new_path):
                        os.unlink(new_path)

        try:
            # Нет расширения, .bin или незнакомое расширение — определяем настоящий тип по содержимому
            # (печатные формы ЕИС приходят без расширения, а внутри это HTML)
            if ext == ".bin" or ext not in _READABLE_EXT:
                real_extension = await self.detect_binary_file_type(file_path)
                logger.info(f"Определен реальный тип бинарного файла: {real_extension}")
                
                # Создаем копию файла с правильным расширением для обработки
                if real_extension not in (".bin", ext):
                    new_path = file_path + real_extension
                    shutil.copy2(file_path, new_path)
                    try:
                        result = await self.read_file(new_path, (original_filename or "file") + real_extension)
                        os.unlink(new_path)
                        return result
                    except Exception as e:
                        logger.warning(f"Не удалось обработать файл с определенным расширением {real_extension}: {str(e)}")
                        os.unlink(new_path)
                        # Продолжаем с оригинальным .bin файлом

            # Основная логика обработки по расширениям
            if ext in [".txt", ".csv", ".json"]:
                text = await self.read_txt_file(file_path)
                logger.info(f"Прочитан {ext.upper()}-файл: {original_filename}, длина: {len(text)}")
                return text 
            elif ext == ".pdf":
                text = await self.read_pdf_file(file_path, original_filename)
                logger.info(f"Извлечён текст из PDF: {original_filename}, длина: {len(text)}")
                return text
            elif ext in [".xlsx", ".xls"]:
                text = await self.read_excel_file(file_path, ext)
                logger.info(f"Извлечён текст из Excel: {original_filename}, длина: {len(text)}")
                return text
            elif ext == ".pptx":
                text = await self.read_pptx_file(file_path)
                logger.info(f"Извлечён текст из PPTX: {original_filename}, длина: {len(text)}")
                return text
            elif ext in [".doc", ".docx", '.odt', '.rtf']:
                text = await self.convert_to_pdf(file_path, ext, original_filename)
                logger.info(f"Извлечён текст из DOC(X): {original_filename}, длина: {len(text)}")
                return text
            elif ext in [".zip", ".rar", ".7z", ".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz", ".txz", ".gz", ".bz2", ".xz"]:
                text = await self.process_archive(file_path, ext)
                logger.info(f"Извлечён текст из архива: {original_filename}, длина: {len(text)}")
                return text
            elif ext in [".html"]:
                text = await self.read_html(file_path)
                logger.info(f"Извлечён текст из HTML: {original_filename}, длина: {len(text)}")
                return text
            elif ext in [".xml"]:
                text = await self.read_xml_file(file_path)
                logger.info(f"Извлечён текст из XML: {original_filename}, длина: {len(text)}")
                return text
            elif ext in [".sig"]:
                return "Документ заверен электронной подписью."
            elif ext in [".jpg", ".jpeg", ".png", ".gif", ".bmp", ".tiff"]:
                # Обработка изображений через OCR
                try:
                    text = await self.ocr_processor.ocr_image_with_qwen_vl(file_path, original_filename)
                    logger.info(f"Извлечён текст из изображения через OCR: {original_filename}, длина: {len(text)}")
                    return text
                except Exception as e:
                    logger.warning(f"Не удалось извлечь текст из изображения {original_filename}: {str(e)}")
                    return f"Изображение {os.path.basename(file_path)} (текст не распознан)"
            else:
                # Для неизвестных форматов пробуем определить тип и обработать
                # Имя — исходное, а не временного файла: строка попадает в текст документа, и модель «называла»
                # документ «Бинарный файл tmp61wjkjn9». Начало «Бинарный файл» сохранено — по нему код узнаёт
                # такие строки (evaluate_documents.doc_names.is_unsupported_text)
                shown = original_filename or os.path.basename(file_path)
                if ext in (".bin", ""):
                    msg = f"Бинарный файл «{shown}» (не удалось определить формат)"
                else:
                    msg = f"Бинарный файл «{shown}» (формат {ext} не поддерживается)"
                
                logger.warning(f"Неподдерживаемый формат файла: {original_filename}")
                return msg
                
        except BrokenFile as e:
            # повреждённый файл — без трассировки: причина в файле, а не в коде
            logger.warning(f"Файл {original_filename} повреждён: {e}")
            raise BrokenFile(f"Ошибка чтения файла: {e}") from e
        except Exception as e:
            logger.error(f"Ошибка чтения файла {original_filename}: {str(e)}", exc_info=True)
            raise ValueError(f"Ошибка чтения файла: {str(e)}")


    async def _sniff_markup(self, file_path: str) -> Optional[str]:
        """``.html`` / ``.xml`` по началу файла (BOM, пробелы, ``<?xml``, ``<!DOCTYPE html``, ``<html``) или ``None``.

        Args:
            file_path: Путь к файлу.

        Returns:
            str | None: Расширение разметки или ``None``.
        """
        try:
            async with aiofiles.open(file_path, 'rb') as f:
                head = await f.read(4096)
        except Exception:  # noqa: BLE001
            return None
        for bom in (b"\xef\xbb\xbf", b"\xff\xfe", b"\xfe\xff"):
            if head.startswith(bom):
                head = head[len(bom):]
                break
        text = ""
        for encoding in ("utf-8", "cp1251", "utf-16"):
            try:
                text = head.decode(encoding)
                break
            except UnicodeDecodeError:
                continue
        text = text.lstrip().lower()
        if text.startswith("<!doctype html") or text.startswith("<html") or (
                text.startswith("<") and "<html" in text[:1500]):
            return ".html"
        if text.startswith("<?xml"):
            return ".html" if "<html" in text[:1500] else ".xml"
        return None

    async def _real_archive_type(self, file_path: str, ext: str) -> str:
        """Настоящий формат файла с расширением архива (по сигнатуре).

        Args:
            file_path: Путь к файлу.
            ext: Расширение из имени (ключ ``_ARCHIVE_MAGIC``).

        Returns:
            str: ``ext``, если сигнатура совпадает; иначе расширение настоящего формата (``.rar``, ``.pdf``,
            ``.docx`` …).

        Raises:
            BrokenFile: Содержимое не похоже ни на архив, ни на документ (повреждён или не тот файл).
        """
        def head_bytes() -> bytes:
            with open(file_path, "rb") as f:
                return f.read(16)

        head = await asyncio.to_thread(head_bytes)
        if any(head.startswith(m) for m in _ARCHIVE_MAGIC[ext]):
            return ext
        for real, magics in _ARCHIVE_MAGIC.items():      # архив другого формата (rar под именем .zip и т. п.)
            if not real.startswith(".tar") and real not in (".tgz", ".tbz2", ".txz") and \
                    any(head.startswith(m) for m in magics):
                if real == ".zip":                       # zip внутри может оказаться docx/xlsx
                    return await asyncio.to_thread(_zip_kind, file_path)
                return real
        if head.startswith(b"%PDF"):
            return ".pdf"
        if head.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):   # OLE: .doc / .xls
            return ".doc"
        raise BrokenFile(f"файл не является архивом {ext} (начало: {head[:8]!r})")

    async def detect_binary_file_type(self, file_path: str) -> str:
        """
        Определяет тип бинарного файла по его содержимому (сигнатурам)
        
        Args:
            file_path (str): Путь к файлу
            
        Returns:
            str: Расширение файла (.pdf, .docx, .jpg и т.д.) или .bin если не удалось определить
        """
        try:
            async with aiofiles.open(file_path, 'rb') as f:
                header = await f.read(12)  # Читаем первые 12 байт для лучшего определения
            # PDF - %PDF
            if header.startswith(b'%PDF'):
                return '.pdf'
            # ZIP-based formats (DOCX, XLSX, PPTX, ODT и т.д.)
            if header.startswith(b'PK\x03\x04'):
                # Можно попробовать определить точный тип по структуре ZIP
                try:
                    with await asyncio.to_thread(zipfile.ZipFile, file_path, 'r') as zip_file:
                        namelist = zip_file.namelist()
                        # Проверяем структуру для разных форматов
                        if any(name.startswith('word/') for name in namelist):
                            return '.docx'
                        elif any(name.startswith('xl/') for name in namelist):
                            return '.xlsx'
                        elif any(name.startswith('ppt/') for name in namelist):
                            return '.pptx'
                        else:
                            return '.zip'  # обычный ZIP архив
                except:
                    return '.docx'  # по умолчанию считаем DOCX
            # Microsoft Office old formats (DOC, XLS, PPT)
            if header.startswith(b'\xD0\xCF\x11\xE0\xA1\xB1\x1A\xE1'):
                return '.doc'  # по умолчанию DOC
            # JPEG
            if header.startswith(b'\xFF\xD8\xFF'):
                return '.jpg'
            # PNG
            if header.startswith(b'\x89PNG\r\n\x1a\n'):
                return '.png'
            # GIF
            if header.startswith(b'GIF8'):
                return '.gif'
            # BMP
            if header.startswith(b'BM'):
                return '.bmp'
            # TIFF
            if header.startswith(b'II\x2A\x00') or header.startswith(b'MM\x00\x2A'):
                return '.tiff'
            # RAR
            if header.startswith(b'Rar!\x1A\x07\x00') or header.startswith(b'Rar!\x1A\x07\x01'):
                return '.rar'
            # 7Z
            if header.startswith(b'7z\xBC\xAF\x27\x1C'):
                return '.7z'
            # Microsoft Cabinet (CAB)
            if header.startswith(b'MSCF'):
                return '.cab'
            # Windows Executable
            if header.startswith(b'MZ'):
                return '.exe'
            # Текст разметки: HTML (печатные формы ЕИС) и XML — до проверки BOM, иначе они читались бы как .txt
            markup = await self._sniff_markup(file_path)
            if markup:
                return markup
            # UTF-8/16 text files with BOM
            if header.startswith(b'\xEF\xBB\xBF'):  # UTF-8 BOM
                return '.txt'
            if header.startswith(b'\xFF\xFE') or header.startswith(b'\xFE\xFF'):  # UTF-16 BOM
                return '.txt'
            # gzip
            if header.startswith(b"\x1f\x8b"):
                return ".gz"
            # bzip2
            if header.startswith(b"BZh"):
                return ".bz2"
            # xz
            if header.startswith(b"\xfd7zXZ\x00"):
                return ".xz"
            # tar
            try:
                with open(file_path, "rb") as f:
                    f.seek(257)
                    if f.read(5) == b"ustar":
                        return ".tar"
            except Exception:
                pass
            # Пробуем определить как текстовый файл
            try:
                async with aiofiles.open(file_path, 'r', encoding='utf-8') as f:
                    await f.read(1024)  # Пробуем прочитать как текст
                return '.txt'
            except:
                pass
                
            return '.bin'
            
        except Exception as e:
            logger.error(f"Ошибка определения типа бинарного файла {file_path}: {str(e)}")
            return '.bin'

# MIME-тип (поле media.mime_type портала) → расширение для чтения файла
_MIME_EXT = {
    "text/html": ".html", "application/xhtml+xml": ".html", "text/xml": ".xml", "application/xml": ".xml",
    "application/pdf": ".pdf", "text/plain": ".txt", "text/csv": ".csv", "application/json": ".json",
    "application/msword": ".doc", "application/rtf": ".rtf", "text/rtf": ".rtf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.ms-excel": ".xls", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
    "application/vnd.oasis.opendocument.text": ".odt",
    "application/zip": ".zip", "application/x-zip-compressed": ".zip", "application/x-rar-compressed": ".rar",
    "application/vnd.rar": ".rar", "application/x-7z-compressed": ".7z", "application/gzip": ".gz",
    "image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif", "image/bmp": ".bmp", "image/tiff": ".tiff",
    "application/pkcs7-signature": ".sig", "application/x-pkcs7-signature": ".sig",
}


def extension_from_mime(mime_type: Optional[str]) -> Optional[str]:
    """Расширение по MIME-типу (``text/html; charset=utf-8`` → ``.html``); ``None`` — тип неизвестен или общий.

    ``application/octet-stream`` и пустое значение ничего не говорят о формате — тогда формат определяется по
    содержимому файла.

    Args:
        mime_type: MIME-тип (поле ``media.mime_type`` портала).

    Returns:
        str | None: Расширение с точкой или ``None``.
    """
    if not mime_type:
        return None
    return _MIME_EXT.get(str(mime_type).split(";")[0].strip().lower())


def name_for_reading(filename: str, mime_type: Optional[str]) -> str:
    """Имя файла для чтения: если в имени нет понятного расширения, а MIME-тип известен — дописывает расширение.

    «Печатная-форма-контракта-№-…-(версия-0,-док.-15406010760260001600001)» + ``text/html`` →
    «…-15406010760260001600001).html». Имя в ответе эндпоинта не меняется — это имя только для ``read_file``.

    Args:
        filename: Имя файла.
        mime_type: MIME-тип из БД портала.

    Returns:
        str: Имя для чтения (исходное, если расширение уже понятное или тип неизвестен).
    """
    ext = FileReader.get_extension(None, filename)
    mime_ext = extension_from_mime(mime_type)
    if mime_ext and (not ext or ext not in _READABLE_EXT or ext == ".bin"):
        return f"{filename}{mime_ext}"
    return filename
