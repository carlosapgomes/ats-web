"""Utilitários de extração de texto de PDF."""

from __future__ import annotations

import re
import time
from collections import Counter

import fitz  # type: ignore[import-untyped]  # PyMuPDF

# Watermark detection: whole lines made only of 1..N repetitions of a 3+
# ASCII digit token. Tokens are named by structural evidence across lines,
# never by global frequency, so inline dates/values are out of scope.
_WATERMARK_LINE_PATTERN = re.compile(r"^[ \t]*([0-9]{3,})(?:[ \t]+\1)*[ \t]*$")
_WATERMARK_MIN_ELIGIBLE_LINES = 2
_PROTECTED_YEAR_TOKEN_LENGTH = 4

# Patterns to extract agency record number from text
_CODE_LABEL_PATTERN = re.compile(
    r"\bC(?:[oO]|[óÓ])digo\s*:\s*([0-9]{5,})\b",
    flags=re.IGNORECASE,
)
_REPORT_HEADER_PATTERN = re.compile(
    r"RELAT(?:[OÓ])RIO\s+DE\s+OCORR(?:[EÊ])NCIAS"
    r"(?:\s*[:\-])?"
    r"[\s\S]{0,120}?"
    r"\b([0-9]{5,})\b",
    flags=re.IGNORECASE,
)


def extract_pdf_text(pdf_path: str) -> str:
    """Extrai texto de todas as páginas do PDF.

    Args:
        pdf_path: Caminho absoluto para o arquivo PDF.

    Returns:
        Texto concatenado de todas as páginas, com newline explícito entre
        elas, sem espaços extras.
    """
    doc = fitz.open(pdf_path)
    pages = [page.get_text() for page in doc]
    doc.close()
    return "\n".join(pages).strip()


def strip_watermark_and_extract_record(text: str) -> tuple[str, str]:
    """Remove marca d'água do texto e extrai número de registro.

    A marca é identificada por evidência estrutural em linhas inteiras do
    texto bruto: um token ASCII de 3+ dígitos é nomeado quando pelo menos
    duas linhas contêm somente 1..N repetições dele. Apenas essas linhas
    são descartadas; ocorrências inline (datas, valores, unidades) nunca
    são varridas pela heurística.

    Strategy:
    1. Capturar o registro explícito (Código:..., RELATÓRIO...) do texto bruto
    2. Classificar linhas de marca no texto bruto e descartar as nomeadas
    3. Remover as ocorrências delimitadas do registro, independente da marca
    4. Normalizar whitespace
    5. Fallback: usar timestamp se nenhum registro foi encontrado

    Returns:
        Tupla (texto_limpo, número_do_registro).
    """
    # 1. Extract explicit record number patterns from the raw text
    record_number = _extract_record_number(text)

    if not record_number:
        record_number = str(_current_epoch_millis())

    # 2. Drop watermark lines named by structural evidence in the raw text
    cleaned = "\n".join(_strip_watermark_lines(text))

    # 3. Remove all occurrences of the record number
    cleaned = re.sub(rf"\b{re.escape(record_number)}\b", " ", cleaned)

    # 4. Normalize whitespace
    cleaned = _normalize_whitespace(cleaned)

    return cleaned, record_number


def _extract_record_number(text: str) -> str:
    """Extract agency record number from explicit patterns in text."""
    for pattern in (_CODE_LABEL_PATTERN, _REPORT_HEADER_PATTERN):
        match = pattern.search(text)
        if match:
            return match.group(1)
    return ""


def _current_epoch_millis() -> int:
    """Return current UNIX epoch in milliseconds."""
    return time.time_ns() // 1_000_000


def _strip_watermark_lines(text: str) -> list[str]:
    """Descarta linhas de marca nomeadas, analisando o texto bruto.

    Linhas protegidas (unitária de quatro dígitos ou valor imediatamente
    após rótulo terminado em ``:``) não contam como evidência nem são
    descartadas, mesmo quando o token é nomeado em outras linhas.
    """
    lines = text.splitlines()
    eligible_tokens = [_eligible_watermark_token(lines, index) for index in range(len(lines))]
    token_lines = Counter(token for token in eligible_tokens if token is not None)
    named_tokens = {token for token, count in token_lines.items() if count >= _WATERMARK_MIN_ELIGIBLE_LINES}
    return [
        line for line, token in zip(lines, eligible_tokens, strict=True) if token is None or token not in named_tokens
    ]


def _eligible_watermark_token(lines: list[str], index: int) -> str | None:
    """Retorna o token da linha quando ela é evidência de marca; senão ``None``."""
    match = _WATERMARK_LINE_PATTERN.match(lines[index])
    if match is None:
        return None
    token = match.group(1)
    return None if _is_protected_watermark_line(lines, index, token) else token


def _is_protected_watermark_line(lines: list[str], index: int, token: str) -> bool:
    """Linha unitária que pode ser ano isolado ou valor de campo rotulado."""
    if lines[index].split() != [token]:
        return False
    if len(token) == _PROTECTED_YEAR_TOKEN_LENGTH:
        return True
    return _previous_nonempty_line(lines, index).rstrip().endswith(":")


def _previous_nonempty_line(lines: list[str], index: int) -> str:
    """Última linha não vazia antes de ``index`` no texto bruto."""
    for previous_index in range(index - 1, -1, -1):
        if lines[previous_index].strip():
            return lines[previous_index]
    return ""


def extract_explicit_record_number(text: str) -> str:
    """Extract explicit agency record number from raw PDF text.

    Returns the record number if found via explicit patterns
    (Código:..., RELATÓRIO... header), or empty string if none found
    (would be fallback/timestamp).
    """
    return _extract_record_number(text)


_DAYS_ON_SCREEN_PATTERN = re.compile(
    r"\bDias\s+em\s+tela\s*:\s*(\d+)\b",
    flags=re.IGNORECASE,
)


def extract_regulation_days_on_screen(text: str) -> int | None:
    """Extrai o maior valor de "Dias em tela: N" do texto.

    Procura por ocorrências do padrão "Dias em tela: <número>" (case-insensitive,
    com variações de espaços) e retorna o maior inteiro encontrado.
    Retorna None se nenhuma ocorrência for encontrada.
    """
    matches = [int(value) for value in _DAYS_ON_SCREEN_PATTERN.findall(text)]
    return max(matches) if matches else None


def _normalize_whitespace(text: str) -> str:
    """Normalize spaces while preserving paragraph linebreaks."""
    normalized_lines: list[str] = []
    for raw_line in text.splitlines():
        compact = re.sub(r"[ \t]+", " ", raw_line).strip()
        if not compact:
            if normalized_lines and normalized_lines[-1] != "":
                normalized_lines.append("")
            continue
        normalized_lines.append(compact)
    return "\n".join(normalized_lines).strip()
