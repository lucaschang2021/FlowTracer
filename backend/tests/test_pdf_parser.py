"""Offline tests for bounded stdlib PDF notice extraction and PDF acquisition wiring.

Synthesizes minimal valid PDF byte streams in memory (raw, FlateDecode, UTF-16BE
BOM, ToUnicode CMap, encrypted, corrupt, scanned-image-only, oversized, and zlib
bomb vectors) with zero external fixtures or network calls.
"""

from __future__ import annotations

import zlib
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from app.models.entities import SourceType
from app.schemas.resources import AcquisitionProfileV1
from app.services.acquisition_parsers import parse_html, parse_pdf
from app.services.acquisition_policy import OperatorSitePolicy, effective_site_policy
from app.services.acquisition_types import CollectionError, FetchResponse
from app.services.opportunity_facts import extract_opportunity_facts
from app.services.pdf_parser import MAX_DECOMPRESSED_BYTES, MAX_PDF_BYTES, extract_pdf_text
from app.services.safe_fetcher import SafeFetcher, WireResponse


def _build_pdf(
    streams: list[tuple[bytes, bytes]],
    *,
    page_count: int = 1,
    declared_pages: int | None = None,
    title_entry: bytes = b"",
    extra_trailer: bytes = b"",
) -> bytes:
    """Synthesize a minimal valid PDF with explicit page objects and content streams."""
    objs: list[bytes] = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        (f"2 0 obj\n<< /Type /Pages /Count {declared_pages or page_count} >>\nendobj\n").encode(
            "ascii"
        ),
    ]
    obj_id = 3
    for _ in range(page_count):
        objs.append(f"{obj_id} 0 obj\n<< /Type /Page /Parent 2 0 R >>\nendobj\n".encode("ascii"))
        obj_id += 1
    if title_entry:
        objs.append(f"{obj_id} 0 obj\n<< /Title ".encode("ascii") + title_entry + b" >>\nendobj\n")
        obj_id += 1
    for header, payload in streams:
        dict_body = header.strip()
        if dict_body:
            dict_bytes = b"<< " + dict_body + f" /Length {len(payload)} >>".encode("ascii")
        else:
            dict_bytes = f"<< /Length {len(payload)} >>".encode("ascii")
        objs.append(
            f"{obj_id} 0 obj\n".encode("ascii")
            + dict_bytes
            + b"\nstream\n"
            + payload
            + b"\nendstream\nendobj\n"
        )
        obj_id += 1
    trailer = b"trailer\n<< /Root 1 0 R " + extra_trailer + b" >>\n%%EOF\n"
    return b"%PDF-1.4\n" + b"".join(objs) + trailer


def _utf16be_hex(text: str) -> bytes:
    return b"<" + (b"\xfe\xff" + text.encode("utf-16-be")).hex().upper().encode("ascii") + b">"


class TestPdfTextExtraction:
    def test_extracts_uncompressed_literal_escapes_and_tj_arrays(self) -> None:
        stream = (
            b"BT /F1 12 Tf 72 720 Td "
            b"(Horizon Europe \\(2026\\) Grant Call) Tj "
            b"0 -18 Td [(Funding:) -240 (EUR) -220 (1.5M)] TJ "
            b"T* (Deadline: Dec 31, 2026) ' ET"
        )
        pdf = _build_pdf([(b"", stream)], title_entry=b"(Horizon Europe AI Grant)")
        result = extract_pdf_text(pdf)
        assert result.title == "Horizon Europe AI Grant"
        assert result.page_count == 1
        assert "Horizon Europe (2026) Grant Call" in result.text
        assert "Funding: EUR 1.5M" in result.text
        assert "Deadline: Dec 31, 2026" in result.text

    def test_extracts_flatedecode_bilingual_utf16be_notice_and_title(self) -> None:
        cn_line = _utf16be_hex(
            "北京市人工智能算力补贴申报指南 预算金额 500万元 截止时间 2026年12月31日"
        )
        en_line = b"(Issuing Agency: Beijing Municipal Bureau)"
        plain_stream = b"BT " + cn_line + b" Tj T* " + en_line + b" Tj ET"
        compressed = zlib.compress(plain_stream)
        pdf = _build_pdf(
            [(b"/Filter /FlateDecode", compressed)],
            title_entry=_utf16be_hex("2026年人工智能专项补贴公告"),
        )
        result = extract_pdf_text(pdf)
        assert result.title == "2026年人工智能专项补贴公告"
        assert "北京市人工智能算力补贴申报指南" in result.text
        assert "500万元" in result.text
        assert "2026年12月31日" in result.text
        assert "Issuing Agency: Beijing Municipal Bureau" in result.text

    def test_extracts_tounicode_cmap_cid_strings(self) -> None:
        # Map CID 0001..0003 via beginbfchar and 0010..0011 via beginbfrange.
        cmap_stream = (
            b"beginbfchar\n"
            b"<0001> <653F>\n"  # 政
            b"<0002> <7B56>\n"  # 策
            b"<0003> <8865>\n"  # 补
            b"endbfchar\n"
            b"beginbfrange\n"
            b"<0010> <0011> <0041>\n"  # A, B
            b"endbfrange\n"
        )
        text_stream = b"BT <000100020003> Tj 0 -14 Td <00100011> Tj ET"
        pdf = _build_pdf(
            [
                (b"/Filter /FlateDecode", zlib.compress(cmap_stream)),
                (b"/Filter /FlateDecode", zlib.compress(text_stream)),
            ]
        )
        result = extract_pdf_text(pdf)
        assert "政策补" in result.text
        assert "AB" in result.text

    def test_multi_font_same_page_isolates_tounicode_cmaps_for_colliding_glyph_codes(self) -> None:
        # P2-3: /F1 maps <01> -> "A" and /F2 maps <01> -> "B" on the same page; must decode "AB".
        cmap_f1 = zlib.compress(b"beginbfchar\n<01> <0041>\nendbfchar\n")
        cmap_f2 = zlib.compress(b"beginbfchar\n<01> <0042>\nendbfchar\n")
        page_content = zlib.compress(b"BT /F1 12 Tf <01> Tj /F2 12 Tf <01> Tj ET")
        pdf = b"".join(
            [
                b"%PDF-1.4\n",
                b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
                b"2 0 obj\n<< /Type /Pages /Count 1 /Kids [3 0 R] >>\nendobj\n",
                b"3 0 obj\n<< /Type /Page /Parent 2 0 R "
                b"/Resources << /Font << /F1 4 0 R /F2 5 0 R >> >> /Contents 8 0 R >>\nendobj\n",
                b"4 0 obj\n<< /Type /Font /Subtype /Type0 /ToUnicode 6 0 R >>\nendobj\n",
                b"5 0 obj\n<< /Type /Font /Subtype /Type0 /ToUnicode 7 0 R >>\nendobj\n",
                f"6 0 obj\n<< /Filter /FlateDecode /Length {len(cmap_f1)} >>\nstream\n".encode(
                    "ascii"
                )
                + cmap_f1
                + b"\nendstream\nendobj\n",
                f"7 0 obj\n<< /Filter /FlateDecode /Length {len(cmap_f2)} >>\nstream\n".encode(
                    "ascii"
                )
                + cmap_f2
                + b"\nendstream\nendobj\n",
                f"8 0 obj\n<< /Filter /FlateDecode /Length {len(page_content)} >>\nstream\n".encode(
                    "ascii"
                )
                + page_content
                + b"\nendstream\nendobj\n",
                b"trailer\n<< /Root 1 0 R >>\n%%EOF\n",
            ]
        )
        result = extract_pdf_text(pdf)
        assert result.text == "AB"

    def test_multi_font_indirect_resources_unmapped_ascii_font_and_per_page_isolation(
        self,
    ) -> None:
        # Page 1: indirect /Resources -> indirect /Font with /F1 (<41>->"政"), /F2 (no ToUnicode).
        # Page 2: reuses font name /F1 with a DIFFERENT ToUnicode (<41>->"策"), plus q/Q & TJ array.
        cmap_p1 = zlib.compress(b"beginbfchar\n<41> <653F>\nendbfchar\n")
        cmap_p2 = zlib.compress(b"beginbfchar\n<41> <7B56>\nendbfchar\n")
        content_p1 = zlib.compress(b"BT /F1 12 Tf [<41>] TJ /F2 12 Tf (AB) Tj ET")
        content_p2 = zlib.compress(b"BT /F1 12 Tf q /F2 12 Tf (OK) Tj Q <41> Tj ET")
        pdf = b"".join(
            [
                b"%PDF-1.4\n",
                b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
                b"2 0 obj\n<< /Type /Pages /Count 2 /Kids [3 0 R 4 0 R] >>\nendobj\n",
                b"3 0 obj\n<< /Type /Page /Parent 2 0 R "
                b"/Resources 5 0 R /Contents 11 0 R >>\nendobj\n",
                b"4 0 obj\n<< /Type /Page /Parent 2 0 R "
                b"/Resources << /Font << /F1 << /Type /Font /ToUnicode 10 0 R >> "
                b"/F2 << /Type /Font /Subtype /Type1 >> >> >> /Contents 12 0 R >>\nendobj\n",
                b"5 0 obj\n<< /Font 6 0 R >>\nendobj\n",
                b"6 0 obj\n<< /F1 7 0 R /F2 8 0 R >>\nendobj\n",
                b"7 0 obj\n<< /Type /Font /Subtype /Type0 /ToUnicode 9 0 R >>\nendobj\n",
                b"8 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
                f"9 0 obj\n<< /Filter /FlateDecode /Length {len(cmap_p1)} >>\nstream\n".encode(
                    "ascii"
                )
                + cmap_p1
                + b"\nendstream\nendobj\n",
                f"10 0 obj\n<< /Filter /FlateDecode /Length {len(cmap_p2)} >>\nstream\n".encode(
                    "ascii"
                )
                + cmap_p2
                + b"\nendstream\nendobj\n",
                f"11 0 obj\n<< /Filter /FlateDecode /Length {len(content_p1)} >>\nstream\n".encode(
                    "ascii"
                )
                + content_p1
                + b"\nendstream\nendobj\n",
                f"12 0 obj\n<< /Filter /FlateDecode /Length {len(content_p2)} >>\nstream\n".encode(
                    "ascii"
                )
                + content_p2
                + b"\nendstream\nendobj\n",
                # Cyclic font ref objects must never hang resolution.
                b"20 0 obj\n21 0 R\nendobj\n",
                b"21 0 obj\n20 0 R\nendobj\n",
                b"trailer\n<< /Root 1 0 R >>\n%%EOF\n",
            ]
        )
        result = extract_pdf_text(pdf)
        assert result.page_count == 2
        assert result.text == "政AB\nOK策"


class TestPdfSecurityBoundsAndFailClosed:
    def test_rejects_oversized_input_over_5_mib(self) -> None:
        oversized = b"%PDF-1.4\n" + (b"0" * MAX_PDF_BYTES)
        with pytest.raises(CollectionError) as raised:
            extract_pdf_text(oversized)
        assert raised.value.code == "response_too_large"

    def test_enforces_200_page_limit_for_declared_and_page_objects(self) -> None:
        stream = b"BT (Valid 200-page notice) Tj ET"
        ok_200 = _build_pdf([(b"", stream)], page_count=1, declared_pages=200)
        assert extract_pdf_text(ok_200).page_count == 200

        too_many_declared = _build_pdf([(b"", stream)], page_count=1, declared_pages=201)
        with pytest.raises(CollectionError, match="200 page") as raised_decl:
            extract_pdf_text(too_many_declared)
        assert raised_decl.value.code == "extraction_failed"

        too_many_objs = _build_pdf([(b"", stream)], page_count=201, declared_pages=1)
        with pytest.raises(CollectionError, match="200 page") as raised_objs:
            extract_pdf_text(too_many_objs)
        assert raised_objs.value.code == "extraction_failed"

    def test_stops_single_and_cumulative_flatedecode_zlib_bombs(self) -> None:
        # Single stream expanding to 12 MiB (> 5 MiB cap) from a tiny compressed payload.
        bomb = zlib.compress(b"A" * (12 * 1024 * 1024))
        assert len(bomb) < 100 * 1024
        pdf_bomb = _build_pdf([(b"/Filter /FlateDecode", bomb)])
        with pytest.raises(CollectionError) as raised:
            extract_pdf_text(pdf_bomb)
        assert raised.value.code == "response_too_large"

        # Cumulative multi-stream bomb: 3 streams x 2 MiB = 6 MiB > 5 MiB cap.
        two_mib = zlib.compress(b"BT (" + (b"B" * (2 * 1024 * 1024)) + b") Tj ET")
        pdf_cum = _build_pdf(
            [
                (b"/Filter /FlateDecode", two_mib),
                (b"/Filter /FlateDecode", two_mib),
                (b"/Filter /FlateDecode", two_mib),
            ]
        )
        assert len(pdf_cum) < MAX_DECOMPRESSED_BYTES
        with pytest.raises(CollectionError) as raised_cum:
            extract_pdf_text(pdf_cum)
        assert raised_cum.value.code == "response_too_large"

    def test_fails_closed_on_encrypted_corrupt_and_scanned_image_pdfs(self) -> None:
        encrypted = _build_pdf([(b"", b"BT (Secret) Tj ET")], extra_trailer=b"/Encrypt 99 0 R")
        with pytest.raises(CollectionError, match="Encrypted") as enc_err:
            extract_pdf_text(encrypted)
        assert enc_err.value.code == "extraction_failed"

        with pytest.raises(CollectionError) as non_pdf:
            extract_pdf_text(b"<html><body>not a pdf</body></html>")
        assert non_pdf.value.code == "extraction_failed"

        corrupt_flate = _build_pdf([(b"/Filter /FlateDecode", b"not-valid-zlib-bytes")])
        with pytest.raises(CollectionError, match="Corrupt") as flate_err:
            extract_pdf_text(corrupt_flate)
        assert flate_err.value.code == "extraction_failed"

        truncated = b"%PDF-1.4\n1 0 obj\n<< /Length 50 >>\nstream\nhello"
        with pytest.raises(CollectionError) as trunc_err:
            extract_pdf_text(truncated)
        assert trunc_err.value.code == "extraction_failed"

        # Scanned image-only PDF: only /Subtype /Image stream, zero text operators.
        scanned = _build_pdf([(b"/Subtype /Image /Filter /DCTDecode", b"\xff\xd8\xff\xe0fakejpeg")])
        with pytest.raises(CollectionError) as empty_err:
            extract_pdf_text(scanned)
        assert empty_err.value.code == "empty_content"


class TestPdfAcquisitionPipelineIntegration:
    @pytest.mark.asyncio
    async def test_safe_fetcher_and_site_policy_and_parsers_route_pdf_end_to_end(self) -> None:
        pdf_bytes = _build_pdf(
            [
                (
                    b"/Filter /FlateDecode",
                    zlib.compress(
                        b"BT "
                        + _utf16be_hex(
                            "2026年北京市政府采购公开招标公告\n"
                            "采购人: 北京市政务服务和数据管理局\n"
                            "预算金额: 350万元\n"
                            "截止时间: 2026年12月31日\n"
                            "投标人资格要求: 中小企业具备独立法人资格"
                        )
                        + b" Tj ET"
                    ),
                )
            ],
            title_entry=_utf16be_hex("2026年北京市政府采购公开招标公告"),
        )

        async def resolver(_hostname: str) -> list[str]:
            return ["93.184.216.34"]

        async def transport(**_kwargs: object) -> WireResponse:
            return WireResponse(200, {"content-type": "application/pdf"}, pdf_bytes)

        fetched = await SafeFetcher(resolver=resolver, transport=transport).fetch(
            "https://gov.example.cn/notices/2026-tender.pdf", SourceType.URL
        )
        assert fetched.content_type == "application/pdf"

        # Operator site policy permits application/pdf when source profile enables it.
        profile = AcquisitionProfileV1.model_validate(
            {"site_policy": {"allowed_content_types": ["text/html", "application/pdf"]}}
        )
        site = effective_site_policy(
            profile, "https://gov.example.cn/notices/2026-tender.pdf", OperatorSitePolicy()
        )
        site.validate_content_type(fetched.content_type)

        # parse_html routes application/pdf cleanly to parse_pdf -> ParseResult.
        parsed_via_html = parse_html(fetched, "https://gov.example.cn/notices/2026-tender.pdf")
        parsed_direct = parse_pdf(fetched, "https://gov.example.cn/notices/2026-tender.pdf")
        assert parsed_via_html == parsed_direct
        candidate = parsed_via_html.candidates[0]
        assert candidate.title == "2026年北京市政府采购公开招标公告"
        assert candidate.metadata == {"page_count": 1}

        # Feeds cleanly into bilingual opportunity fact extraction!
        extracted = extract_opportunity_facts(
            candidate, fetched.body, profile_version="policy-tender-grant-v1"
        )
        assert extracted is not None
        assert extracted.facts.currency == "CNY"
        assert extracted.facts.budget_max == 3500000
        assert extracted.facts.deadline is not None
        assert extracted.facts.deadline.year == 2026 and extracted.facts.deadline.month == 12
        assert extracted.client_metadata["issuing_agency"] == "北京市政务服务和数据管理局"
        assert "中小企业" in extracted.client_metadata["eligibility_keywords"]

    def test_parse_pdf_fallback_title_when_pdf_has_no_info_title(self) -> None:
        pdf_bytes = _build_pdf(
            [(b"", b"BT (Federal AI Research Grant NOFO) Tj T* (USD 250,000) Tj ET")]
        )
        resp = FetchResponse(
            final_url="https://grants.example.gov/nofo.pdf",
            content_type="application/pdf; charset=binary",
            body=pdf_bytes,
        )
        parsed = parse_html(resp, "https://grants.example.gov/nofo.pdf")
        assert parsed.candidates[0].title == "Federal AI Research Grant NOFO"

    def test_default_url_source_site_policy_allows_pdf_and_explicit_narrowing_blocks_pdf(
        self,
    ) -> None:
        # P2-2: Default AcquisitionProfileV1 allows application/pdf via effective_site_policy.
        default_site = effective_site_policy(
            AcquisitionProfileV1(),
            "https://gov.example.cn/notices/2026-tender.pdf",
            OperatorSitePolicy(),
        )
        assert "application/pdf" in default_site.allowed_content_types
        default_site.validate_content_type("application/pdf")
        default_site.validate_content_type("application/pdf; charset=binary")

        # Explicit source-level narrowing to text/html still blocks application/pdf fail-closed.
        narrowed_profile = AcquisitionProfileV1.model_validate(
            {"site_policy": {"allowed_content_types": ["text/html"]}}
        )
        narrowed_site = effective_site_policy(
            narrowed_profile,
            "https://gov.example.cn/notices/2026-tender.pdf",
            OperatorSitePolicy(),
        )
        assert "application/pdf" not in narrowed_site.allowed_content_types
        with pytest.raises(CollectionError) as raised:
            narrowed_site.validate_content_type("application/pdf")
        assert raised.value.code == "site_policy_denied"

    def test_untitled_pdf_crossing_160_char_boundary_preserves_deadline_offset_and_budget_range(
        self,
    ) -> None:
        # Case 1: char 160 falls right inside `Deadline: 2026-12-31T17:00:00+08:00` at `T17:0`.
        marker_1 = "Deadline: 2026-12-31T17:0"
        pad_1 = "Federal Research Grant Notice " + ("A" * (160 - 30 - len(marker_1) - 1)) + " "
        line_1 = f"{pad_1}Deadline: 2026-12-31T17:00:00+08:00 Funding USD 2-5 million for SMEs"
        assert line_1[:160].endswith(marker_1)
        pdf_1 = _build_pdf([(b"", b"BT (" + line_1.encode("ascii") + b") Tj ET")])
        resp_1 = FetchResponse(
            final_url="https://grants.example.gov/nofo-long.pdf",
            content_type="application/pdf",
            body=pdf_1,
        )
        parsed_1 = parse_pdf(resp_1, "https://grants.example.gov/nofo-long.pdf")
        cand_1 = parsed_1.candidates[0]
        assert cand_1.title is not None
        assert len(cand_1.title) <= 160
        assert not cand_1.title.endswith("2026-12-31T17:0")
        ext_1 = extract_opportunity_facts(
            cand_1, resp_1.body, profile_version="policy-tender-grant-v1"
        )
        assert ext_1 is not None
        assert ext_1.facts.deadline == datetime(2026, 12, 31, 9, 0, 0, tzinfo=UTC)
        assert ext_1.facts.budget_min == Decimal("2000000.00")
        assert ext_1.facts.budget_max == Decimal("5000000.00")
        assert ext_1.facts.currency == "USD"

        # Case 2: char 160 slices right before `+08:00` on a single-line PDF.
        marker_2 = "Deadline: 2026-12-31T17:00:00"
        pad_2 = "International Grant Call " + ("B" * (160 - 25 - len(marker_2) - 1)) + " "
        line_2 = f"{pad_2}Deadline: 2026-12-31T17:00:00+08:00 Award USD 2-5 million"
        assert line_2[:160].endswith(marker_2)
        pdf_2 = _build_pdf([(b"", b"BT (" + line_2.encode("ascii") + b") Tj ET")])
        resp_2 = FetchResponse(
            final_url="https://grants.example.gov/nofo-tz-cut.pdf",
            content_type="application/pdf",
            body=pdf_2,
        )
        cand_2 = parse_pdf(resp_2, "https://grants.example.gov/nofo-tz-cut.pdf").candidates[0]
        ext_2 = extract_opportunity_facts(
            cand_2, resp_2.body, profile_version="policy-tender-grant-v1"
        )
        assert ext_2 is not None
        assert ext_2.facts.deadline == datetime(2026, 12, 31, 9, 0, 0, tzinfo=UTC)
        assert ext_2.facts.budget_min == Decimal("2000000.00")
        assert ext_2.facts.budget_max == Decimal("5000000.00")

        # Case 3: char 160 slices right between `USD 2-5` and ` million`.
        marker_3 = "USD 2-5"
        pad_3 = "National Grant Funding " + ("C" * (160 - 23 - len(marker_3) - 1)) + " "
        line_3 = f"{pad_3}USD 2-5 million Deadline: 2026-12-31T17:00:00+08:00"
        assert line_3[:160].endswith(marker_3)
        pdf_3 = _build_pdf([(b"", b"BT (" + line_3.encode("ascii") + b") Tj ET")])
        resp_3 = FetchResponse(
            final_url="https://grants.example.gov/nofo-budget-cut.pdf",
            content_type="application/pdf",
            body=pdf_3,
        )
        cand_3 = parse_pdf(resp_3, "https://grants.example.gov/nofo-budget-cut.pdf").candidates[0]
        ext_3 = extract_opportunity_facts(
            cand_3, resp_3.body, profile_version="policy-tender-grant-v1"
        )
        assert ext_3 is not None
        assert ext_3.facts.budget_min == Decimal("2000000.00")
        assert ext_3.facts.budget_max == Decimal("5000000.00")
        assert ext_3.facts.currency == "USD"
        assert ext_3.facts.deadline == datetime(2026, 12, 31, 9, 0, 0, tzinfo=UTC)
