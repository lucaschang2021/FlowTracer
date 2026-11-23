"""Offline tests for bounded stdlib PDF notice extraction and PDF acquisition wiring.

Synthesizes minimal valid PDF byte streams in memory (raw, FlateDecode, UTF-16BE
BOM, ToUnicode CMap, encrypted, corrupt, scanned-image-only, oversized, and zlib
bomb vectors) with zero external fixtures or network calls.
"""

from __future__ import annotations

import zlib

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
