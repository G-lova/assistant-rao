"""Преобразование результата SQL рейтинга экспертов в ответ API ``{expert_id: rating}``.

Вынесено из ``RatingPipeline.to_rating_dict`` (29.12.2026), чтобы проверять без зависимостей пайплайна.
"""
import math
from typing import Any, Dict

import pandas as pd


def to_rating_dict(data: Any) -> Dict[Any, Any]:
    """Словарь ``{expert_id: criterion_rating}``: рейтинг округлён до 2 знаков, нет оценки — ``None``.

    Если за период ни у одного эксперта нет оценок, SQL отдаёт ``criterion_rating = NULL`` во всех строках: столбец
    получается типа ``object``, и ``round()`` падал с «Expected numeric dtype, got object instead» (ошибка 500).
    Поэтому значения сначала приводятся к числу (``NULL`` и нечисловое → ``NaN`` → ``None``), а эксперты
    возвращаются как обычно — с пустым рейтингом.

    Args:
        data: ``pandas.DataFrame`` со столбцами ``expert_id`` и ``criterion_rating`` (другое — пустой ответ).

    Returns:
        dict: ``{expert_id: float | None}``.
    """
    if not hasattr(data, "to_dict") or getattr(data, "empty", True) or "expert_id" not in data.columns:
        return {}
    if "criterion_rating" in data.columns:
        values = pd.to_numeric(data["criterion_rating"], errors="coerce")
    else:
        values = pd.Series(float("nan"), index=data.index)
    ratings = pd.Series(values.to_numpy(dtype=float), index=data["expert_id"]).round(2).to_dict()
    # NaN не сериализуется в JSON — заменяем на None
    return {k: (None if isinstance(v, float) and math.isnan(v) else v) for k, v in ratings.items()}
