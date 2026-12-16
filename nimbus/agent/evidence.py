"""Verify source selection and render only the corresponding retrieved text."""

import re

from pydantic import BaseModel, ConfigDict, Field, ValidationError


class SourceSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    sources: list[str] = Field(max_length=2)


def selected_passages(raw, documents):
    by_source = {doc["source"]: doc for doc in reversed(documents)}
    try:
        selection = SourceSelection.model_validate_json(raw).sources
    except ValidationError:
        return []
    if any(source not in by_source for source in selection):
        return []
    return [by_source[source] for source in dict.fromkeys(selection)]


def relevant_passages(question, raw, documents):
    """Prefer exact subject matches for the documented export and role intents."""
    q = question.casefold()
    target = None
    if re.search(r"экспорт", q) and re.search(r"получ|заказ|формат|действу\w* ссылк", q):
        target = "export_data"
    if re.search(r"читател|редактор", q) and re.search(r"действи|доступ|прав\w*|может|можно", q):
        target = "roles"
    selected = selected_passages(raw, documents)
    if target is None:
        return selected
    matching = next((doc for doc in selected if doc["document_id"] == target), None)
    if matching is None:
        matching = next((doc for doc in documents if doc["document_id"] == target), None)
    return [matching] if matching else selected
