"""Tests for PDF watermark stripping and record extraction."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import fitz  # type: ignore[import-untyped]  # PyMuPDF
import pytest

from apps.intake.pdf_utils import (
    extract_explicit_record_number,
    extract_pdf_text,
    strip_watermark_and_extract_record,
)


class TestWatermarkStripping:
    """strip_watermark_and_extract_record removes watermarks and extracts record."""

    def test_extracts_code_label_pattern(self) -> None:
        text = "Paciente: João\nCódigo: 12345\nRelatório de endoscopia"
        cleaned, record = strip_watermark_and_extract_record(text)
        assert record == "12345"
        assert "12345" not in cleaned
        assert "João" in cleaned

    def test_extracts_relatorio_pattern(self) -> None:
        text = "RELATÓRIO DE OCORRÊNCIAS\nRegistro: 98765\nPaciente: Maria"
        cleaned, record = strip_watermark_and_extract_record(text)
        assert record == "98765"

    def test_strips_five_digit_watermark_repeated_across_document(self) -> None:
        text = "\n".join(["Paciente: João", *(["12345"] * 11), "Relatório"])
        cleaned, _record = strip_watermark_and_extract_record(text)
        assert "12345" not in cleaned
        assert "Paciente: João" in cleaned
        assert "Relatório" in cleaned

    def test_strips_three_digit_watermark_repeated_more_than_ten_times(self) -> None:
        text = "\n".join(["Paciente: João", *(["321"] * 11), "Relatório"])
        cleaned, _record = strip_watermark_and_extract_record(text)
        assert "321" not in cleaned

    def test_strips_watermark_with_more_than_six_digits(self) -> None:
        text = "\n".join(["Paciente: João", *(["123456789"] * 11), "Relatório"])
        cleaned, _record = strip_watermark_and_extract_record(text)
        assert "123456789" not in cleaned

    def test_preserves_numeric_token_repeated_exactly_ten_times(self) -> None:
        text = "\n".join(["Valor 321"] * 10)
        cleaned, _record = strip_watermark_and_extract_record(text)
        assert cleaned.count("321") == 10

    def test_preserves_token_with_fewer_than_three_digits(self) -> None:
        text = "\n".join(["Valor 42"] * 11)
        cleaned, _record = strip_watermark_and_extract_record(text)
        assert cleaned.count("42") == 11

    def test_fallback_to_epoch_when_no_record(self) -> None:
        text = "Paciente: João\nRelatório de endoscopia"
        cleaned, record = strip_watermark_and_extract_record(text)
        # Fallback is epoch millis — all digits
        assert record.isdigit()
        assert len(record) >= 10

    def test_removes_record_from_text(self) -> None:
        text = "Código: 55555\nPaciente com registro 55555 e outro 55555"
        cleaned, record = strip_watermark_and_extract_record(text)
        assert record == "55555"
        assert "55555" not in cleaned

    def test_normalizes_whitespace(self) -> None:
        text = "Código: 12345\nPaciente:  João   \n\n\nRelatório"
        cleaned, record = strip_watermark_and_extract_record(text)
        assert "João   " not in cleaned  # extra spaces removed
        assert "João" in cleaned


class TestExtractRegulationDaysOnScreen:
    """extract_regulation_days_on_screen extrai "Dias em tela: N" do texto."""

    def test_returns_none_when_not_found(self) -> None:
        from apps.intake.pdf_utils import extract_regulation_days_on_screen

        text = "Paciente: João\nRelatório de endoscopia\nCódigo: 12345"
        assert extract_regulation_days_on_screen(text) is None

    def test_returns_zero(self) -> None:
        from apps.intake.pdf_utils import extract_regulation_days_on_screen

        text = "Dias em tela: 0"
        assert extract_regulation_days_on_screen(text) == 0

    def test_returns_positive_integer(self) -> None:
        from apps.intake.pdf_utils import extract_regulation_days_on_screen

        text = "Dias em tela: 12"
        assert extract_regulation_days_on_screen(text) == 12

    def test_case_insensitive(self) -> None:
        from apps.intake.pdf_utils import extract_regulation_days_on_screen

        text = "DIAS EM TELA : 7"
        assert extract_regulation_days_on_screen(text) == 7

    def test_extra_spaces_variations(self) -> None:
        from apps.intake.pdf_utils import extract_regulation_days_on_screen

        text = "Dias  em  tela:  5"
        assert extract_regulation_days_on_screen(text) == 5

    def test_returns_max_when_multiple_occurrences(self) -> None:
        from apps.intake.pdf_utils import extract_regulation_days_on_screen

        text = "Dias em tela: 3\nAlgum texto\nDias em tela: 5\nMais texto\nDias em tela: 4"
        assert extract_regulation_days_on_screen(text) == 5

    def test_returns_max_when_same_value_repeated(self) -> None:
        from apps.intake.pdf_utils import extract_regulation_days_on_screen

        text = "Dias em tela: 3\nDias em tela: 3\nDias em tela: 3"
        assert extract_regulation_days_on_screen(text) == 3

    def test_ignores_numbers_not_after_dias_em_tela(self) -> None:
        from apps.intake.pdf_utils import extract_regulation_days_on_screen

        text = "Paciente: 123\nTelefone: 98765\nDias em tela: 8"
        assert extract_regulation_days_on_screen(text) == 8


# ── Estrutural 3+ (R1) ───────────────────────────────────────────────────

_DATE_FORMS = ("15/09/2026", "15-09-2026", "15.09.2026", "2026-09-15")


class TestStructuralWatermarkCleaning:
    """R1: marca 3+ exige duas linhas elegíveis; frequência não autoriza."""

    @pytest.mark.parametrize("token", ["321", "98765", "123456", "123456789"])
    def test_removes_token_from_loose_and_diagonal_lines(self, token: str) -> None:
        text = "\n".join(["Paciente: Joao", token, f"{token} {token}", "Resumo clinico"])
        cleaned, _record = strip_watermark_and_extract_record(text)
        assert token not in cleaned
        assert "Paciente: Joao" in cleaned
        assert "Resumo clinico" in cleaned

    def test_removes_diagonal_mark_lines(self) -> None:
        text = "\n".join(["321", "321 321", "321 321 321", "Resumo clinico"])
        cleaned, _record = strip_watermark_and_extract_record(text)
        assert "321" not in cleaned
        assert "Resumo clinico" in cleaned

    def test_removes_four_digit_token_from_two_bands(self) -> None:
        text = "\n".join(["2026 2026", "2026 2026 2026", "Resumo clinico"])
        cleaned, _record = strip_watermark_and_extract_record(text)
        assert "2026" not in cleaned
        assert "Resumo clinico" in cleaned

    @pytest.mark.parametrize("token", ["321", "98765", "123456789"])
    def test_removes_eleven_loose_token_lines(self, token: str) -> None:
        text = "\n".join(["Paciente: Joao", *([token] * 11), "Resumo clinico"])
        cleaned, _record = strip_watermark_and_extract_record(text)
        assert token not in cleaned
        assert "Paciente: Joao" in cleaned

    def test_preserves_single_band_with_eleven_repetitions(self) -> None:
        band = " ".join(["321"] * 11)
        text = "\n".join(["Paciente: Joao", band, "Resumo clinico"])
        cleaned, _record = strip_watermark_and_extract_record(text)
        assert band in cleaned

    def test_preserves_isolated_loose_token_line(self) -> None:
        text = "\n".join(["Paciente: Joao", "321", "Resumo clinico"])
        cleaned, _record = strip_watermark_and_extract_record(text)
        assert "321" in cleaned

    @pytest.mark.parametrize(
        "lines",
        [
            ["321 654", "321 654"],
            ["321/321", "321/321"],
            ["abc321", "abc321"],
            ["321abc", "321abc"],
            ["４２１", "４２１ ４２１"],
            ["42", "42 42"],
        ],
    )
    def test_preserves_lines_outside_whole_line_ascii_grammar(self, lines: list[str]) -> None:
        text = "\n".join(["Paciente: Joao", *lines, "Resumo clinico"])
        cleaned, _record = strip_watermark_and_extract_record(text)
        for line in lines:
            assert line in cleaned


# ── Números inline preservados (R2) ──────────────────────────────────────


class TestInlineNumbersPreserved:
    """R2: datas e valores clínicos nunca são varridos pela heurística."""

    @pytest.mark.parametrize("date", _DATE_FORMS)
    def test_preserves_year_in_eleven_repeated_dates(self, date: str) -> None:
        text = "\n".join([f"Exame em {date}"] * 11)
        cleaned, _record = strip_watermark_and_extract_record(text)
        assert cleaned.count(date) == 11

    def test_preserves_inline_value_equal_to_named_mark(self) -> None:
        text = "\n".join(["321", "321 321", *(["Glicemia 321 mg/dL"] * 11)])
        cleaned, _record = strip_watermark_and_extract_record(text)
        assert cleaned.count("Glicemia 321 mg/dL") == 11
        assert [line for line in cleaned.splitlines() if line.strip() in {"321", "321 321"}] == []

    def test_preserves_inline_year_when_token_is_named_mark(self) -> None:
        text = "\n".join(["2026 2026", "2026 2026", "Exame em 15/09/2026", "Exame em 15/09/2026"])
        cleaned, _record = strip_watermark_and_extract_record(text)
        assert cleaned.splitlines() == ["Exame em 15/09/2026", "Exame em 15/09/2026"]

    def test_preserves_inline_protocol_code_repeated_eleven_times(self) -> None:
        text = "\n".join(["48291", "48291 48291", *(["Protocolo 48291"] * 11)])
        cleaned, _record = strip_watermark_and_extract_record(text)
        assert cleaned.count("Protocolo 48291") == 11

    def test_preserves_clinical_value_repeated_without_structural_evidence(self) -> None:
        text = "\n".join(["Glicemia 321 mg/dL"] * 11)
        cleaned, _record = strip_watermark_and_extract_record(text)
        assert cleaned.count("Glicemia 321 mg/dL") == 11


# ── Linhas numéricas protegidas (R3) ─────────────────────────────────────


class TestProtectedNumericLines:
    """R3: unitária de quatro dígitos e valor após rótulo não são evidência."""

    def test_preserves_eleven_standalone_four_digit_years(self) -> None:
        text = "\n".join(["2026"] * 11)
        cleaned, _record = strip_watermark_and_extract_record(text)
        assert cleaned.splitlines() == ["2026"] * 11

    def test_preserves_fragmented_date_years_repeated_eleven_times(self) -> None:
        text = "\n".join(["15/09/", "2026"] * 11)
        cleaned, _record = strip_watermark_and_extract_record(text)
        assert cleaned.count("2026") == 11
        assert cleaned.count("15/09/") == 11

    def test_preserves_unit_four_digit_year_while_removing_bands(self) -> None:
        text = "\n".join(["2026 2026", "2026 2026", "2026", "Resumo clinico"])
        cleaned, _record = strip_watermark_and_extract_record(text)
        assert cleaned.splitlines() == ["2026", "Resumo clinico"]

    def test_preserves_value_after_label_with_blank_lines(self) -> None:
        text = "\n".join(["321", "321 321", "Glicemia:", "", "", "321", "Resumo clinico"])
        cleaned, _record = strip_watermark_and_extract_record(text)
        assert [line for line in cleaned.splitlines() if line.strip()] == ["Glicemia:", "321", "Resumo clinico"]

    def test_preserves_value_after_label_with_trailing_spaces(self) -> None:
        text = "\n".join(["Glicemia:   ", "321", "321", "Resumo clinico"])
        cleaned, _record = strip_watermark_and_extract_record(text)
        assert [line for line in cleaned.splitlines() if line.strip()] == ["Glicemia:", "321", "321", "Resumo clinico"]

    def test_protection_does_not_create_evidence_of_mark(self) -> None:
        text = "\n".join(["Glicemia:", "321", "321", "Resumo clinico"])
        cleaned, _record = strip_watermark_and_extract_record(text)
        assert [line for line in cleaned.splitlines() if line.strip() == "321"] == ["321", "321"]

    def test_protected_line_does_not_count_while_consecutive_second_is_eligible(self) -> None:
        text = "\n".join(["Glicemia:", "321", "321", "321 321", "Resumo clinico"])
        cleaned, _record = strip_watermark_and_extract_record(text)
        assert [line for line in cleaned.splitlines() if line.strip()] == ["Glicemia:", "321", "Resumo clinico"]

    def test_band_after_label_is_not_protected(self) -> None:
        text = "\n".join(["Glicemia:", "321 321", "321", "Resumo clinico"])
        cleaned, _record = strip_watermark_and_extract_record(text)
        assert "321" not in cleaned
        assert "Glicemia:" in cleaned


# ── Contrato de registro e normalização (R4) ─────────────────────────────


class TestRecordExtractionContract:
    """R4: registro, fallback e normalização continuam com o contrato atual."""

    def test_captures_record_and_removes_mark_lines(self) -> None:
        text = "\n".join(["Codigo: 98765", "321", "321 321", "Protocolo 98765", "Resumo clinico"])
        cleaned, record = strip_watermark_and_extract_record(text)
        assert record == "98765"
        assert "98765" not in cleaned
        assert "Protocolo" in cleaned
        assert "321" not in cleaned

    def test_analysis_uses_raw_text_not_record_stripped_text(self) -> None:
        text = "\n".join(["Codigo: 98765", "321", "321 321", "Resumo clinico"])
        cleaned, record = strip_watermark_and_extract_record(text)
        assert record == "98765"
        assert "321" not in cleaned

    def test_record_equal_to_named_mark_is_captured_from_raw_text(self) -> None:
        text = "\n".join(["Codigo: 98765", "98765", "98765 98765", "Resumo clinico"])
        cleaned, record = strip_watermark_and_extract_record(text)
        assert record == "98765"
        assert "98765" not in cleaned
        assert "Codigo:" in cleaned

    def test_fallback_is_epoch_and_not_the_watermark(self) -> None:
        text = "\n".join(["321", "321 321", "Resumo clinico"])
        cleaned, record = strip_watermark_and_extract_record(text)
        assert record.isdigit()
        assert len(record) >= 10
        assert record != "321"
        assert extract_explicit_record_number(text) == ""
        assert "321" not in cleaned

    def test_preserves_whitespace_normalization_with_mark_lines(self) -> None:
        text = "Paciente:  Joao\t\tSilva  \n321\n321 321\n\n\nResumo   clinico"
        cleaned, _record = strip_watermark_and_extract_record(text)
        assert "Joao Silva" in cleaned
        assert "Resumo clinico" in cleaned
        assert "  " not in cleaned
        assert "321" not in cleaned

    def test_record_removal_applies_to_protected_label_line(self) -> None:
        text = "\n".join(["Codigo: 98765", "Glicemia:", "98765", "Resumo clinico"])
        cleaned, record = strip_watermark_and_extract_record(text)
        assert record == "98765"
        assert "98765" not in cleaned
        assert "Glicemia:" in cleaned


# ── Fronteira de páginas (R5) ────────────────────────────────────────────


class _FakePdfPage:
    def __init__(self, text: str) -> None:
        self._text = text

    def get_text(self) -> str:
        return self._text


class _FakePdfDocument:
    def __init__(self, pages: list[str]) -> None:
        self._pages = [_FakePdfPage(text) for text in pages]
        self.closed = False

    def __iter__(self) -> Iterator[_FakePdfPage]:
        return iter(self._pages)

    def close(self) -> None:
        self.closed = True


class TestPdfPageBoundary:
    """R5: páginas são concatenadas com newline explícito."""

    def test_joins_pages_without_provider_newline(self, monkeypatch) -> None:
        document = _FakePdfDocument(["Pagina um\n321 321", "321 321\nPagina dois"])
        monkeypatch.setattr("apps.intake.pdf_utils.fitz.open", lambda _path: document)

        extracted = extract_pdf_text("synthetic.pdf")

        assert extracted == "Pagina um\n321 321\n321 321\nPagina dois"
        assert document.closed is True
        cleaned, _record = strip_watermark_and_extract_record(extracted)
        assert "321" not in cleaned
        assert "Pagina um" in cleaned
        assert "Pagina dois" in cleaned

    def test_generated_multipage_pdf_keeps_mark_lines_separate(self, tmp_path: Path) -> None:
        pdf_path = tmp_path / "synthetic_multipage.pdf"
        document = fitz.open()
        first_page = document.new_page()
        for index, line in enumerate(
            [
                "RELATORIO DE OCORRENCIAS",
                "Governo do Estado da Bahia",
                "Codigo: 98765",
                "Paciente: Maria Teste",
                "Abertura: 15/09/2026",
                "321",
            ]
        ):
            first_page.insert_text((72, 72 + 18 * index), line)
        second_page = document.new_page()
        for index, line in enumerate(
            [
                "321 321",
                "Exame em 15/09/2026",
                "Resumo Clinico: Paciente de 45 anos.",
            ]
        ):
            second_page.insert_text((72, 72 + 18 * index), line)
        document.save(str(pdf_path))
        document.close()

        extracted = extract_pdf_text(str(pdf_path))
        cleaned, record = strip_watermark_and_extract_record(extracted)

        mark_lines = [line.strip() for line in extracted.splitlines() if line.strip() in {"321", "321 321"}]
        assert mark_lines == ["321", "321 321"]
        assert record == "98765"
        assert "321" not in cleaned
        assert "Abertura: 15/09/2026" in cleaned
        assert "Exame em 15/09/2026" in cleaned
        assert "Resumo Clinico: Paciente de 45 anos." in cleaned
