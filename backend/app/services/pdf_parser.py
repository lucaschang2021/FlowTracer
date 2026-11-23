"""Zero-dependency bounded PDF text extractor for policy/tender/grant notices.

Uses Python stdlib only (``re``, ``unicodedata``, ``zlib``). Enforces strict
defensive bounds against PDF/zlib bombs, encrypted documents, excessive page
counts, and scanned image-only PDFs with no extractable text:

- Input size <= 5 MiB (``MAX_PDF_BYTES``)
- Page count <= 200 (``MAX_PDF_PAGES``)
- Per-stream and cumulative FlateDecode decompression <= 5 MiB
- Fail-closed ``CollectionError`` on encrypted, corrupt, oversized, or empty PDFs
"""

from __future__ import annotations

import re
import unicodedata
import zlib
from dataclasses import dataclass

from app.services.acquisition_types import CollectionError

MAX_PDF_BYTES = 5 * 1024 * 1024
MAX_PDF_PAGES = 200
MAX_DECOMPRESSED_BYTES = 5 * 1024 * 1024
MAX_PDF_STREAMS = 1000
MAX_EXTRACTED_CHARS = 500_000
MAX_CMAP_ENTRIES = 8192
_DECOMPRESS_CHUNK = 64 * 1024
_DICT_LOOKBACK = 4096

_ENCRYPT_RE = re.compile(rb"/Encrypt(?![A-Za-z0-9])")
_PAGE_OBJ_RE = re.compile(rb"/Type\s*/Page(?![A-Za-z0-9])")
_PAGES_COUNT_RE = re.compile(
    rb"/Type\s*/Pages\b[^>]{0,512}?/Count\s+(\d+)|/Count\s+(\d+)[^>]{0,512}?/Type\s*/Pages\b",
    re.DOTALL,
)
_TITLE_LITERAL_RE = re.compile(rb"/Title\s*\(([^)]{1,1024})\)")
_TITLE_HEX_RE = re.compile(rb"/Title\s*<([0-9A-Fa-f\s]{2,2048})>")
_FILTER_NAME_RE = re.compile(rb"/Filter\s*(?:\[([^\]]{1,256})\]|/([A-Za-z0-9]+))")
_SKIP_SUBTYPE_RE = re.compile(rb"/Subtype\s*/(?:Image|Type1C|CIDFontType0C|OpenType)\b")
_BFCHAR_RE = re.compile(rb"beginbfchar\s*(.*?)\s*endbfchar", re.DOTALL)
_BFRANGE_RE = re.compile(rb"beginbfrange\s*(.*?)\s*endbfrange", re.DOTALL)
_HEX_PAIR_RE = re.compile(rb"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>")
_HEX_TRIPLE_RE = re.compile(rb"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>")
_ESCAPES = (
    (ord("n"), b"\n"),
    (ord("r"), b"\r"),
    (ord("t"), b"\t"),
    (ord("b"), b"\b"),
    (ord("f"), b"\f"),
)


@dataclass(frozen=True, slots=True)
class PdfExtractResult:
    """Bounded extracted text and metadata from one PDF document."""

    text: str
    title: str | None
    page_count: int


def extract_pdf_text(data: bytes) -> PdfExtractResult:
    """Extract readable UTF-8 text from raw or FlateDecode PDF bytes safely."""
    if not isinstance(data, (bytes, bytearray)):
        raise CollectionError("extraction_failed", "PDF payload must be bytes")
    raw = bytes(data)
    if len(raw) > MAX_PDF_BYTES:
        raise CollectionError("response_too_large", "PDF exceeds 5 MiB")
    header_pos = raw.find(b"%PDF-", 0, 1024)
    if header_pos == -1:
        raise CollectionError("extraction_failed", "Input is not a valid PDF document")
    if b"%%EOF" not in raw and b"endobj" not in raw and b"trailer" not in raw:
        raise CollectionError("extraction_failed", "PDF structure is corrupt or truncated")

    stream_spans, non_stream = _locate_streams(raw)
    if _ENCRYPT_RE.search(non_stream):
        raise CollectionError("extraction_failed", "Encrypted PDF documents are not supported")
    page_count = _validate_page_count(non_stream)
    title = _extract_title(non_stream)
    decoded_streams = _decode_streams(raw, stream_spans)

    cmap: dict[bytes, str] = {}
    for content in decoded_streams:
        if b"beginbfchar" in content or b"beginbfrange" in content:
            _collect_cmap(content, cmap)

    fragments: list[str] = []
    total_chars = 0
    for content in decoded_streams:
        if b"BT" not in content and b"Tj" not in content and b"TJ" not in content:
            continue
        piece = _extract_text_operators(content, cmap)
        if not piece:
            continue
        remaining = MAX_EXTRACTED_CHARS - total_chars
        if remaining <= 0:
            break
        trimmed = piece[:remaining]
        fragments.append(trimmed)
        total_chars += len(trimmed)

    cleaned = _clean_text("\n".join(fragments))
    if not cleaned:
        raise CollectionError("empty_content", "PDF contains no extractable text")
    return PdfExtractResult(text=cleaned, title=title, page_count=page_count)


def _locate_streams(data: bytes) -> tuple[list[tuple[int, int, bytes]], bytes]:
    spans: list[tuple[int, int, bytes]] = []
    non_stream_parts: list[bytes] = []
    pos = 0
    length = len(data)
    while pos < length:
        idx = data.find(b"stream", pos)
        if idx == -1:
            non_stream_parts.append(data[pos:])
            break
        if idx > 0 and data[idx - 1 : idx] not in {b"\n", b"\r", b" ", b"\t", b">", b"]"}:
            pos = idx + 6
            continue
        after = idx + 6
        if data[after : after + 2] == b"\r\n":
            body_start = after + 2
        elif data[after : after + 1] in {b"\n", b"\r"}:
            body_start = after + 1
        else:
            pos = after
            continue
        end_idx = data.find(b"endstream", body_start)
        if end_idx == -1:
            raise CollectionError("extraction_failed", "PDF stream is truncated")
        if len(spans) >= MAX_PDF_STREAMS:
            raise CollectionError("extraction_failed", "PDF exceeds maximum stream limit")
        non_stream_parts.append(data[pos:idx])
        dict_window = data[max(0, idx - _DICT_LOOKBACK) : idx]
        dict_start = dict_window.rfind(b"<<")
        header_dict = dict_window[dict_start:] if dict_start != -1 else b""
        spans.append((body_start, end_idx, header_dict))
        pos = end_idx + 9
    return spans, b"".join(non_stream_parts)


def _validate_page_count(non_stream: bytes) -> int:
    declared = 0
    for match in _PAGES_COUNT_RE.finditer(non_stream):
        count_val = int(match.group(1) or match.group(2))
        if count_val > MAX_PDF_PAGES:
            raise CollectionError("extraction_failed", "PDF exceeds 200 page limit")
        declared = max(declared, count_val)
    page_objs = len(_PAGE_OBJ_RE.findall(non_stream))
    if page_objs > MAX_PDF_PAGES:
        raise CollectionError("extraction_failed", "PDF exceeds 200 page limit")
    return max(declared, page_objs)


def _extract_title(non_stream: bytes) -> str | None:
    if match := _TITLE_HEX_RE.search(non_stream):
        raw = _decode_hex_bytes(match.group(1))
        cleaned = _clean_text(_decode_pdf_bytes(raw, {}))
        return cleaned[:300] or None
    if match := _TITLE_LITERAL_RE.search(non_stream):
        raw = _unescape_literal(match.group(1))
        cleaned = _clean_text(_decode_pdf_bytes(raw, {}))
        return cleaned[:300] or None
    return None


def _stream_filters(header_dict: bytes) -> tuple[bytes, ...]:
    match = _FILTER_NAME_RE.search(header_dict)
    if not match:
        return ()
    if match.group(2):
        return (match.group(2),)
    return tuple(re.findall(rb"/([A-Za-z0-9]+)", match.group(1)))


def _bounded_flate_decompress(compressed: bytes, max_bytes: int) -> bytes:
    decomp = zlib.decompressobj()
    out = bytearray()
    offset = 0
    total = len(compressed)
    try:
        while offset < total:
            chunk = compressed[offset : offset + _DECOMPRESS_CHUNK]
            offset += len(chunk)
            pending = chunk
            while pending:
                rem = max_bytes - len(out) + 1
                piece = decomp.decompress(pending, rem)
                out.extend(piece)
                if len(out) > max_bytes:
                    raise CollectionError("response_too_large", "PDF stream exceeds 5 MiB limit")
                tail = decomp.unconsumed_tail
                if tail == pending and not piece:
                    raise CollectionError("extraction_failed", "Corrupt PDF FlateDecode stream")
                pending = tail
        flushed = decomp.flush(max_bytes - len(out) + 1)
        out.extend(flushed)
        if len(out) > max_bytes:
            raise CollectionError("response_too_large", "PDF stream exceeds 5 MiB limit")
    except zlib.error:
        raise CollectionError("extraction_failed", "Corrupt PDF FlateDecode stream") from None
    return bytes(out)


def _decode_streams(data: bytes, spans: list[tuple[int, int, bytes]]) -> list[bytes]:
    decoded: list[bytes] = []
    total_bytes = 0
    for start, end, header_dict in spans:
        if _SKIP_SUBTYPE_RE.search(header_dict):
            continue
        payload = data[start:end]
        if payload.endswith(b"\r\n"):
            payload = payload[:-2]
        elif payload.endswith((b"\n", b"\r")):
            payload = payload[:-1]
        filters = _stream_filters(header_dict)
        remaining = MAX_DECOMPRESSED_BYTES - total_bytes
        if remaining <= 0:
            raise CollectionError("response_too_large", "PDF decompressed content exceeds 5 MiB")
        if not filters:
            if len(payload) > remaining:
                raise CollectionError("response_too_large", "PDF content exceeds 5 MiB limit")
            total_bytes += len(payload)
            decoded.append(payload)
        elif filters == (b"FlateDecode",):
            plain = _bounded_flate_decompress(payload, remaining)
            total_bytes += len(plain)
            decoded.append(plain)
    return decoded


def _collect_cmap(content: bytes, cmap: dict[bytes, str]) -> None:
    for block in _BFCHAR_RE.findall(content):
        for src_hex, dst_hex in _HEX_PAIR_RE.findall(block):
            if len(cmap) >= MAX_CMAP_ENTRIES:
                return
            src = _decode_hex_bytes(src_hex)
            dst = _decode_hex_bytes(dst_hex).decode("utf-16-be", errors="replace")
            if src and dst:
                cmap[src] = dst
    for block in _BFRANGE_RE.findall(content):
        for lo_hex, hi_hex, dst_hex in _HEX_TRIPLE_RE.findall(block):
            lo, hi = int(lo_hex, 16), int(hi_hex, 16)
            width = max(1, (len(lo_hex) + 1) // 2)
            base_dst = int(dst_hex, 16)
            for code in range(lo, min(hi + 1, lo + 256)):
                if len(cmap) >= MAX_CMAP_ENTRIES:
                    return
                src = code.to_bytes(width, "big")
                try:
                    cmap[src] = chr(base_dst + (code - lo))
                except ValueError:
                    break


def _read_literal(buf: bytes, pos: int) -> tuple[bytes, int]:
    depth = 1
    out = bytearray()
    i = pos + 1
    n = len(buf)
    while i < n and depth > 0:
        ch = buf[i]
        if ch == 92:  # backslash
            i += 1
            if i >= n:
                break
            nxt = buf[i]
            if nxt == 13 and i + 1 < n and buf[i + 1] == 10:
                i += 2
                continue
            if nxt in {10, 13}:
                i += 1
                continue
            if 48 <= nxt <= 55:
                oct_end = min(n, i + 3)
                j = i
                while j < oct_end and 48 <= buf[j] <= 55:
                    j += 1
                out.append(int(buf[i:j], 8) & 0xFF)
                i = j
                continue
            mapped = next((val for k, val in _ESCAPES if k == nxt), None)
            out.extend(mapped if mapped is not None else bytes((nxt,)))
            i += 1
        elif ch == 40:  # '('
            depth += 1
            out.append(ch)
            i += 1
        elif ch == 41:  # ')'
            depth -= 1
            if depth > 0:
                out.append(ch)
            i += 1
        else:
            out.append(ch)
            i += 1
    return bytes(out), i


def _unescape_literal(raw: bytes) -> bytes:
    parsed, _ = _read_literal(b"(" + raw + b")", 0)
    return parsed


def _decode_hex_bytes(raw: bytes) -> bytes:
    cleaned = re.sub(rb"\s+", b"", raw)
    if len(cleaned) % 2 == 1:
        cleaned += b"0"
    try:
        return bytes.fromhex(cleaned.decode("ascii"))
    except ValueError:
        return b""


def _decode_pdf_bytes(raw: bytes, cmap: dict[bytes, str]) -> str:
    if raw.startswith(b"\xfe\xff"):
        return raw[2:].decode("utf-16-be", errors="replace")
    if raw.startswith(b"\xff\xfe"):
        return raw[2:].decode("utf-16-le", errors="replace")
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw[3:].decode("utf-8", errors="replace")
    if cmap:
        mapped = _apply_cmap(raw, cmap)
        if mapped is not None:
            return mapped
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("latin-1")


def _apply_cmap(raw: bytes, cmap: dict[bytes, str]) -> str | None:
    if len(raw) >= 2 and len(raw) % 2 == 0:
        chunks = [cmap.get(raw[i : i + 2]) for i in range(0, len(raw), 2)]
        if all(chunk is not None for chunk in chunks):
            return "".join(chunk for chunk in chunks if chunk is not None)
    single = [cmap.get(raw[i : i + 1]) for i in range(len(raw))]
    if single and all(chunk is not None for chunk in single):
        return "".join(chunk for chunk in single if chunk is not None)
    return None


def _read_array(buf: bytes, pos: int, cmap: dict[bytes, str]) -> tuple[str, int]:
    parts: list[str] = []
    i = pos + 1
    n = len(buf)
    while i < n:
        ch = buf[i]
        if ch == 93:  # ']'
            return "".join(parts), i + 1
        if ch == 40:  # '('
            raw, i = _read_literal(buf, i)
            parts.append(_decode_pdf_bytes(raw, cmap))
        elif ch == 60 and (i + 1 >= n or buf[i + 1] != 60):  # '<'
            end = buf.find(b">", i + 1)
            if end == -1:
                break
            parts.append(_decode_pdf_bytes(_decode_hex_bytes(buf[i + 1 : end]), cmap))
            i = end + 1
        elif ch in {45, 43, 46} or 48 <= ch <= 57:
            j = i + 1
            while j < n and (buf[j] in {46} or 48 <= buf[j] <= 57):
                j += 1
            try:
                if float(buf[i:j]) <= -180.0 and parts and not parts[-1].endswith(" "):
                    parts.append(" ")
            except ValueError:
                pass
            i = j
        else:
            i += 1
    return "".join(parts), n


def _extract_text_operators(stream: bytes, cmap: dict[bytes, str]) -> str:
    out: list[str] = []
    last_str: str | None = None
    last_arr: str | None = None
    nums: list[float] = []
    i, n = 0, len(stream)
    while i < n:
        ch = stream[i]
        if ch in {9, 10, 12, 13, 32}:
            i += 1
        elif ch == 37:  # '%' comment
            nl = stream.find(b"\n", i)
            i = n if nl == -1 else nl + 1
        elif ch == 40:  # '('
            raw, i = _read_literal(stream, i)
            last_str = _decode_pdf_bytes(raw, cmap)
        elif ch == 60 and (i + 1 >= n or stream[i + 1] != 60):  # '<'
            end = stream.find(b">", i + 1)
            if end == -1:
                break
            last_str = _decode_pdf_bytes(_decode_hex_bytes(stream[i + 1 : end]), cmap)
            i = end + 1
        elif ch == 91:  # '['
            last_arr, i = _read_array(stream, i, cmap)
        elif ch in {45, 43, 46} or 48 <= ch <= 57:
            j = i + 1
            while j < n and (stream[j] == 46 or 48 <= stream[j] <= 57):
                j += 1
            try:
                nums.append(float(stream[i:j]))
                if len(nums) > 6:
                    nums = nums[-6:]
            except ValueError:
                pass
            i = j
        else:
            j = i + 1
            while j < n and stream[j] not in {9, 10, 12, 13, 32, 40, 41, 60, 62, 91, 93, 47, 37}:
                j += 1
            op = stream[i:j]
            i = j
            if op == b"Tj" and last_str is not None:
                out.append(last_str)
                last_str = None
            elif op == b"TJ" and last_arr is not None:
                out.append(last_arr)
                last_arr = None
            elif op in {b"'", b'"'} and last_str is not None:
                out.append("\n" + last_str)
                last_str = None
            elif op == b"T*" or (op in {b"Td", b"TD"} and len(nums) >= 2 and abs(nums[-1]) > 0.5):
                out.append("\n")
            elif op == b"ET":
                out.append("\n")
                nums.clear()
    return "".join(out)


def _clean_text(value: str) -> str:
    normalized = unicodedata.normalize("NFC", value.replace("\r\n", "\n").replace("\r", "\n"))
    cleaned = "".join(ch for ch in normalized if ch in {"\n", "\t"} or ord(ch) >= 32)
    lines = [" ".join(line.split()) for line in cleaned.split("\n")]
    return "\n".join(line for line in lines if line).strip()
