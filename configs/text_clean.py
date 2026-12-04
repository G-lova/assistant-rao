"""Очистка извлечённого текста (лёгкий модуль без зависимостей: импортируется и чтением файлов, и РМ)."""

def clean_surrogates(text: str) -> str:
    """Текст без суррогатных кодовых точек (U+D800–U+DFFF): такой текст не кодируется в UTF-8 и не сохраняется.

    Из некоторых PDF математические символы (𝐀, 𝑥 — вне базовой плоскости Unicode) извлекаются «половинками»
    суррогатной пары. 04.12.2026 файл 983434 читался 740 с и падал на ``text.encode("utf-8")`` («surrogates not
    allowed»). Пары склеиваются в настоящий символ, одиночные половинки заменяются на «�».

    Args:
        text: Текст.

    Returns:
        str: Текст, который кодируется в UTF-8.
    """
    if not text:
        return text
    try:
        text.encode("utf-8")
        return text
    except UnicodeEncodeError:
        return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
