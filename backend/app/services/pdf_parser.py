"""Zero-dependency bounded PDF text extractor for policy/tender/grant notices.

Stdlib only (``re``, ``unicodedata``, ``zlib``); bounds input <= 5 MiB, pages <= 200,
cumulative FlateDecode <= 5 MiB, and isolates per-font ToUnicode CMaps via ``Tf``.
"""

from __future__ import annotations

import re
import unicodedata
import zlib
from dataclasses import dataclass

from app.services.acquisition_types import CollectionError

MAX_PDF_BYTES, MAX_PDF_PAGES = 5 * 1024 * 1024, 200
MAX_DECOMPRESSED_BYTES, MAX_PDF_STREAMS = 5 * 1024 * 1024, 1000
MAX_EXTRACTED_CHARS, MAX_CMAP_ENTRIES, MAX_TOTAL_CMAP_ENTRIES = 500_000, 8192, 65_536
MAX_PDF_OBJECTS, MAX_FONT_ENTRIES, _MAX_REF_DEPTH = 10_000, 512, 4
_DECOMPRESS_CHUNK, _DICT_LOOKBACK = 64 * 1024, 4096
_PDF_WS = frozenset({0, 9, 10, 12, 13, 32})
_PDF_DELIMS = frozenset({0, 9, 10, 12, 13, 32, 37, 40, 41, 47, 60, 62, 91, 93})

_ENCRYPT_RE = re.compile(rb"/Encrypt(?![A-Za-z0-9])")
_PAGE_OBJ_RE = re.compile(rb"/Type\s*/Page(?![A-Za-z0-9])")
_PAGES_COUNT_RE = re.compile(
    rb"/Type\s*/Pages\b[^>]{0,512}?/Count\s+(\d+)|/Count\s+(\d+)[^>]{0,512}?/Type\s*/Pages\b",
    re.DOTALL,
)
_OBJ_HEADER_RE = re.compile(rb"(?<![0-9A-Za-z])(\d+)\s+(\d+)\s+obj\b")
_INDIRECT_OBJ_RE = re.compile(rb"(?<![0-9A-Za-z])(\d+)\s+(\d+)\s+obj\b(.*?)endobj", re.DOTALL)
_OBJ_REF_RE = re.compile(rb"(\d+)\s+(\d+)\s+R(?![0-9A-Za-z])")
_TITLE_LITERAL_RE = re.compile(rb"/Title\s*\(([^)]{1,1024})\)")
_TITLE_HEX_RE = re.compile(rb"/Title\s*<([0-9A-Fa-f\s]{2,2048})>")
_FILTER_NAME_RE = re.compile(rb"/Filter\s*(?:\[([^\]]{1,256})\]|/([A-Za-z0-9]+))")
_SKIP_SUBTYPE_RE = re.compile(rb"/Subtype\s*/(?:Image|Type1C|CIDFontType0C|OpenType)\b")
_BFCHAR_RE = re.compile(rb"beginbfchar\s*(.*?)\s*endbfchar", re.DOTALL)
_BFRANGE_RE = re.compile(rb"beginbfrange\s*(.*?)\s*endbfrange", re.DOTALL)
_HEX_PAIR_RE = re.compile(rb"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>")
_HEX_TRIPLE_RE = re.compile(rb"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>")
_ESCAPES = tuple(
    (ord(k), v) for k, v in (("n", b"\n"), ("r", b"\r"), ("t", b"\t"), ("b", b"\b"), ("f", b"\f"))
)
type _ObjRef = tuple[int, int]
type _CMap = dict[bytes, str]
type _FontCMaps = dict[bytes, _CMap]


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
    if raw.find(b"%PDF-", 0, 1024) == -1:
        raise CollectionError("extraction_failed", "Input is not a valid PDF document")
    if b"%%EOF" not in raw and b"endobj" not in raw and b"trailer" not in raw:
        raise CollectionError("extraction_failed", "PDF structure is corrupt or truncated")
    stream_spans, non_stream = _locate_streams(raw)
    if _ENCRYPT_RE.search(non_stream):
        raise CollectionError("extraction_failed", "Encrypted PDF documents are not supported")
    page_count, title = _validate_page_count(non_stream), _extract_title(non_stream)
    decoded_streams = _decode_streams(raw, stream_spans)
    stream_cmaps, fallback_cmap = _index_stream_cmaps(decoded_streams)
    stream_fonts, doc_fonts = _build_font_cmap_index(_parse_objects(non_stream), stream_cmaps)
    fragments: list[str] = []
    total_chars = 0
    for obj_ref, content in decoded_streams:
        if b"BT" not in content and b"Tj" not in content and b"TJ" not in content:
            continue
        page_fonts = (stream_fonts.get(obj_ref) if obj_ref is not None else None) or doc_fonts
        piece = _extract_text_operators(content, page_fonts, {} if page_fonts else fallback_cmap)
        if not piece or (remaining := MAX_EXTRACTED_CHARS - total_chars) <= 0:
            continue
        trimmed = piece[:remaining]
        fragments.append(trimmed)
        total_chars += len(trimmed)
    cleaned = _clean_text("\n".join(fragments))
    if not cleaned:
        raise CollectionError("empty_content", "PDF contains no extractable text")
    return PdfExtractResult(text=cleaned, title=title, page_count=page_count)


def _locate_streams(data: bytes) -> tuple[list[tuple[int, int, bytes, _ObjRef | None]], bytes]:
    spans: list[tuple[int, int, bytes, _ObjRef | None]] = []
    non_stream_parts: list[bytes] = []
    pos, length = 0, len(data)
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
        win = data[max(0, idx - _DICT_LOOKBACK) : idx]
        matches = list(_OBJ_HEADER_RE.finditer(win))
        obj_ref = (int(matches[-1].group(1)), int(matches[-1].group(2))) if matches else None
        d_pos = win.find(b"<<", matches[-1].end()) if matches else win.rfind(b"<<")
        spans.append((body_start, end_idx, win[d_pos:] if d_pos != -1 else b"", obj_ref))
        pos = end_idx + 9
    return spans, b"".join(non_stream_parts)


def _validate_page_count(non_stream: bytes) -> int:
    declared = max(
        (int(m.group(1) or m.group(2)) for m in _PAGES_COUNT_RE.finditer(non_stream)), default=0
    )
    page_objs = len(_PAGE_OBJ_RE.findall(non_stream))
    if declared > MAX_PDF_PAGES or page_objs > MAX_PDF_PAGES:
        raise CollectionError("extraction_failed", "PDF exceeds 200 page limit")
    return max(declared, page_objs)


def _extract_title(non_stream: bytes) -> str | None:
    if m := _TITLE_HEX_RE.search(non_stream):
        return _clean_text(_decode_pdf_bytes(_decode_hex_bytes(m.group(1)), {}))[:300] or None
    if m := _TITLE_LITERAL_RE.search(non_stream):
        return (
            _clean_text(_decode_pdf_bytes(_read_literal(b"(" + m.group(1) + b")", 0)[0], {}))[:300]
            or None
        )
    return None


def _stream_filters(header_dict: bytes) -> tuple[bytes, ...]:
    if not (m := _FILTER_NAME_RE.search(header_dict)):
        return ()
    return (m.group(2),) if m.group(2) else tuple(re.findall(rb"/([A-Za-z0-9]+)", m.group(1)))


def _bounded_flate_decompress(compressed: bytes, max_bytes: int) -> bytes:
    decomp, out, offset, total = zlib.decompressobj(), bytearray(), 0, len(compressed)
    try:
        while offset < total:
            pending = compressed[offset : offset + _DECOMPRESS_CHUNK]
            offset += len(pending)
            while pending:
                piece = decomp.decompress(pending, max_bytes - len(out) + 1)
                out.extend(piece)
                if len(out) > max_bytes:
                    raise CollectionError("response_too_large", "PDF stream exceeds 5 MiB limit")
                if decomp.unconsumed_tail == pending and not piece:
                    raise CollectionError("extraction_failed", "Corrupt PDF FlateDecode stream")
                pending = decomp.unconsumed_tail
        out.extend(decomp.flush(max_bytes - len(out) + 1))
        if len(out) > max_bytes:
            raise CollectionError("response_too_large", "PDF stream exceeds 5 MiB limit")
    except zlib.error:
        raise CollectionError("extraction_failed", "Corrupt PDF FlateDecode stream") from None
    return bytes(out)


def _decode_streams(
    data: bytes, spans: list[tuple[int, int, bytes, _ObjRef | None]]
) -> list[tuple[_ObjRef | None, bytes]]:
    decoded: list[tuple[_ObjRef | None, bytes]] = []
    total_bytes = 0
    for start, end, header_dict, obj_ref in spans:
        if _SKIP_SUBTYPE_RE.search(header_dict):
            continue
        payload = data[start:end]
        payload = (
            payload[:-2]
            if payload.endswith(b"\r\n")
            else (payload[:-1] if payload.endswith((b"\n", b"\r")) else payload)
        )
        filters = _stream_filters(header_dict)
        remaining = MAX_DECOMPRESSED_BYTES - total_bytes
        if remaining <= 0:
            raise CollectionError("response_too_large", "PDF decompressed content exceeds 5 MiB")
        if not filters:
            if len(payload) > remaining:
                raise CollectionError("response_too_large", "PDF content exceeds 5 MiB limit")
            plain = payload
        elif filters == (b"FlateDecode",):
            plain = _bounded_flate_decompress(payload, remaining)
        else:
            continue
        total_bytes += len(plain)
        decoded.append((obj_ref, plain))
    return decoded


def _collect_cmap(content: bytes, cmap: _CMap, limit: int = MAX_CMAP_ENTRIES) -> None:
    cap = min(limit, MAX_CMAP_ENTRIES)
    for block in _BFCHAR_RE.findall(content):
        for src_hex, dst_hex in _HEX_PAIR_RE.findall(block):
            if len(cmap) >= cap:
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
                if len(cmap) >= cap:
                    return
                src = code.to_bytes(width, "big")
                try:
                    cmap[src] = chr(base_dst + (code - lo))
                except ValueError:
                    break


def _index_stream_cmaps(
    decoded_streams: list[tuple[_ObjRef | None, bytes]],
) -> tuple[dict[_ObjRef, _CMap], _CMap]:
    stream_cmaps: dict[_ObjRef, _CMap] = {}
    fallback: _CMap = {}
    total_entries = 0
    for obj_ref, content in decoded_streams:
        if (b"beginbfchar" not in content and b"beginbfrange" not in content) or (
            remaining := MAX_TOTAL_CMAP_ENTRIES - total_entries
        ) <= 0:
            continue
        per_stream: _CMap = {}
        _collect_cmap(content, per_stream, remaining)
        total_entries += len(per_stream)
        if obj_ref is not None and per_stream:
            stream_cmaps[obj_ref] = per_stream
        for k, v in per_stream.items():
            if len(fallback) >= MAX_CMAP_ENTRIES:
                break
            fallback.setdefault(k, v)
    return stream_cmaps, fallback


def _parse_objects(non_stream: bytes) -> dict[_ObjRef, bytes]:
    objs: dict[_ObjRef, bytes] = {}
    for m in _INDIRECT_OBJ_RE.finditer(non_stream):
        if len(objs) >= MAX_PDF_OBJECTS:
            break
        objs[(int(m.group(1)), int(m.group(2)))] = m.group(3)
    return objs


def _extract_pdf_dict(buf: bytes, start: int) -> tuple[bytes, int] | None:
    if buf[start : start + 2] != b"<<":
        return None
    i, n, depth = start + 2, len(buf), 1
    while i < n and depth > 0:
        if buf[i] == 40:
            _, i = _read_literal(buf, i)
        elif buf[i : i + 2] == b"<<":
            depth, i = depth + 1, i + 2
        elif buf[i : i + 2] == b">>":
            depth -= 1
            if depth == 0:
                return buf[start + 2 : i], i + 2
            i += 2
        else:
            i += 1
    return None


def _skip_ws(buf: bytes, i: int) -> int:
    n = len(buf)
    while i < n and (buf[i] in _PDF_WS or buf[i] == 37):
        i = (n if (nl := buf.find(b"\n", i)) == -1 else nl + 1) if buf[i] == 37 else i + 1
    return i


def _skip_val(buf: bytes, i: int) -> int:
    n = len(buf)
    if i >= n:
        return n
    if buf[i : i + 2] == b"<<":
        return parsed[1] if (parsed := _extract_pdf_dict(buf, i)) is not None else n
    if buf[i] == 40:
        return _read_literal(buf, i)[1]
    if buf[i] == 60:
        return n if (end := buf.find(b">", i + 1)) == -1 else end + 1
    if buf[i] == 91:
        depth, i = 1, i + 1
        while i < n and depth > 0:
            if buf[i] == 40:
                _, i = _read_literal(buf, i)
            else:
                depth += (1 if buf[i] == 91 else -1) if buf[i] in {91, 93} else 0
                i += 1
        return i
    if ref := _OBJ_REF_RE.match(buf, i):
        return ref.end()
    j = i + 1 if buf[i] == 47 else i
    while j < n and buf[j] not in _PDF_DELIMS:
        j += 1
    return max(j, i + 1)


def _dict_entries(dict_body: bytes) -> dict[bytes, bytes]:
    entries: dict[bytes, bytes] = {}
    i, n = 0, len(dict_body)
    while i < n and len(entries) < MAX_FONT_ENTRIES:
        if (i := _skip_ws(dict_body, i)) >= n:
            break
        if dict_body[i] != 47:
            i = _skip_val(dict_body, i)
            continue
        j = i + 1
        while j < n and dict_body[j] not in _PDF_DELIMS:
            j += 1
        val_start = _skip_ws(dict_body, j)
        val_end = _skip_val(dict_body, val_start)
        entries[dict_body[i + 1 : j]] = dict_body[val_start:val_end].strip()
        i = val_end
    return entries


def _resolve_dict(val: bytes, objects: dict[_ObjRef, bytes], depth: int = 0) -> bytes | None:
    pos = _skip_ws(val, 0)
    if val[pos : pos + 2] == b"<<":
        return parsed[0] if (parsed := _extract_pdf_dict(val, pos)) is not None else None
    if depth >= _MAX_REF_DEPTH or not (ref := _OBJ_REF_RE.match(val, pos)):
        return None
    body = objects.get((int(ref.group(1)), int(ref.group(2))))
    if body is None:
        return None
    if (inner_pos := body.find(b"<<")) != -1:
        return parsed[0] if (parsed := _extract_pdf_dict(body, inner_pos)) is not None else None
    return _resolve_dict(body, objects, depth + 1)


def _font_cmaps_from_resources(
    res_val: bytes, objects: dict[_ObjRef, bytes], stream_cmaps: dict[_ObjRef, _CMap]
) -> _FontCMaps:
    res_dict = _resolve_dict(res_val, objects)
    font_val = _dict_entries(res_dict).get(b"Font") if res_dict is not None else None
    font_dict = _resolve_dict(font_val, objects) if font_val is not None else None
    if font_dict is None:
        return {}
    result: _FontCMaps = {}
    for font_name, entry_val in _dict_entries(font_dict).items():
        fdict = _resolve_dict(entry_val, objects)
        tu = _dict_entries(fdict).get(b"ToUnicode") if fdict is not None else None
        ref = _OBJ_REF_RE.match(tu) if tu else None
        result[font_name] = (
            stream_cmaps.get((int(ref.group(1)), int(ref.group(2))), {}) if ref else {}
        )
    return result


def _page_resources(entries: dict[bytes, bytes], objects: dict[_ObjRef, bytes]) -> bytes | None:
    if b"Resources" in entries:
        return entries[b"Resources"]
    parent_val, seen = entries.get(b"Parent"), set()
    for _ in range(_MAX_REF_DEPTH):
        ref = _OBJ_REF_RE.match(parent_val) if parent_val else None
        key = (int(ref.group(1)), int(ref.group(2))) if ref else None
        if (
            key is None
            or key in seen
            or (p := _resolve_dict(objects.get(key, b""), objects)) is None
        ):
            return None
        seen.add(key)
        p_entries = _dict_entries(p)
        if b"Resources" in p_entries:
            return p_entries[b"Resources"]
        parent_val = p_entries.get(b"Parent")
    return None


def _build_font_cmap_index(
    objects: dict[_ObjRef, bytes], stream_cmaps: dict[_ObjRef, _CMap]
) -> tuple[dict[_ObjRef, _FontCMaps], _FontCMaps]:
    stream_fonts: dict[_ObjRef, _FontCMaps] = {}
    doc_fonts: _FontCMaps = {}
    for obj_ref, body in objects.items():
        parsed = _extract_pdf_dict(body, d_pos) if (d_pos := body.find(b"<<")) != -1 else None
        if parsed is None:
            continue
        entries = _dict_entries(parsed[0])
        is_page = entries.get(b"Type") == b"/Page"
        res_val = _page_resources(entries, objects) if is_page else entries.get(b"Resources")
        f_cmaps = _font_cmaps_from_resources(res_val, objects, stream_cmaps) if res_val else {}
        if not f_cmaps:
            continue
        for fname, cmap in f_cmaps.items():
            doc_fonts.setdefault(fname, cmap)
        if is_page and (c_val := entries.get(b"Contents")):
            refs = [(int(m.group(1)), int(m.group(2))) for m in _OBJ_REF_RE.finditer(c_val)]
            if (
                len(refs) == 1
                and not c_val.startswith(b"[")
                and objects.get(refs[0], b"").strip().startswith(b"[")
            ):
                refs = [
                    (int(m.group(1)), int(m.group(2)))
                    for m in _OBJ_REF_RE.finditer(objects[refs[0]])
                ] or refs
            for c_ref in refs:
                stream_fonts[c_ref] = f_cmaps
        elif entries.get(b"Subtype") == b"/Form":
            stream_fonts[obj_ref] = f_cmaps
    return stream_fonts, doc_fonts


def _read_literal(buf: bytes, pos: int) -> tuple[bytes, int]:
    depth, out, i, n = 1, bytearray(), pos + 1, len(buf)
    while i < n and depth > 0:
        ch = buf[i]
        if ch == 92:  # backslash
            i += 1
            if i >= n:
                break
            nxt = buf[i]
            if nxt in {10, 13}:
                i += 2 if (nxt == 13 and i + 1 < n and buf[i + 1] == 10) else 1
                continue
            if 48 <= nxt <= 55:
                j = i
                while j < min(n, i + 3) and 48 <= buf[j] <= 55:
                    j += 1
                out.append(int(buf[i:j], 8) & 0xFF)
                i = j
                continue
            out.extend(next((v for k, v in _ESCAPES if k == nxt), bytes((nxt,))))
        elif ch == 40:
            depth += 1
            out.append(ch)
        elif ch == 41:
            depth -= 1
            if depth > 0:
                out.append(ch)
        else:
            out.append(ch)
        i += 1
    return bytes(out), i


def _decode_hex_bytes(raw: bytes) -> bytes:
    cleaned = re.sub(rb"\s+", b"", raw)
    if len(cleaned) % 2 == 1:
        cleaned += b"0"
    try:
        return bytes.fromhex(cleaned.decode("ascii"))
    except ValueError:
        return b""


def _decode_pdf_bytes(raw: bytes, cmap: _CMap) -> str:
    for bom, enc in (
        (b"\xfe\xff", "utf-16-be"),
        (b"\xff\xfe", "utf-16-le"),
        (b"\xef\xbb\xbf", "utf-8"),
    ):
        if raw.startswith(bom):
            return raw[len(bom) :].decode(enc, errors="replace")
    if cmap and (mapped := _apply_cmap(raw, cmap)) is not None:
        return mapped
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("latin-1")


def _apply_cmap(raw: bytes, cmap: _CMap) -> str | None:
    for width in (2, 1):
        if len(raw) >= width and len(raw) % width == 0:
            chunks = [cmap.get(raw[i : i + width]) for i in range(0, len(raw), width)]
            if all(chunk is not None for chunk in chunks):
                return "".join(chunk for chunk in chunks if chunk is not None)
    return None


def _scan_num(buf: bytes, i: int) -> tuple[float | None, int]:
    j, n = i + 1, len(buf)
    while j < n and (buf[j] == 46 or 48 <= buf[j] <= 57):
        j += 1
    try:
        return float(buf[i:j]), j
    except ValueError:
        return None, j


def _read_array(buf: bytes, pos: int, cmap: _CMap) -> tuple[str, int]:
    parts: list[str] = []
    i, n = pos + 1, len(buf)
    while i < n:
        ch = buf[i]
        if ch == 93:
            return "".join(parts), i + 1
        if ch == 40:
            raw, i = _read_literal(buf, i)
            parts.append(_decode_pdf_bytes(raw, cmap))
        elif ch == 60 and (i + 1 >= n or buf[i + 1] != 60):
            if (end := buf.find(b">", i + 1)) == -1:
                break
            parts.append(_decode_pdf_bytes(_decode_hex_bytes(buf[i + 1 : end]), cmap))
            i = end + 1
        elif ch in {45, 43, 46} or 48 <= ch <= 57:
            val, i = _scan_num(buf, i)
            if val is not None and val <= -180.0 and parts and not parts[-1].endswith(" "):
                parts.append(" ")
        else:
            i += 1
    return "".join(parts), n


def _extract_text_operators(stream: bytes, font_cmaps: _FontCMaps, default_cmap: _CMap) -> str:
    out: list[str] = []
    last_str: str | None = None
    last_arr: str | None = None
    last_name: bytes | None = None
    active_cmap: _CMap = default_cmap
    cmap_stack: list[_CMap] = []
    nums: list[float] = []
    i, n = 0, len(stream)
    while i < n:
        ch = stream[i]
        if ch in _PDF_WS or ch == 37:
            i = _skip_ws(stream, i)
        elif ch == 47:
            j = i + 1
            while j < n and stream[j] not in _PDF_DELIMS:
                j += 1
            last_name, i = stream[i + 1 : j], j
        elif ch == 40:
            raw, i = _read_literal(stream, i)
            last_str = _decode_pdf_bytes(raw, active_cmap)
        elif ch == 60 and i + 1 < n and stream[i + 1] == 60:
            i += 2
        elif ch == 60:
            if (end := stream.find(b">", i + 1)) == -1:
                break
            last_str, i = (
                _decode_pdf_bytes(_decode_hex_bytes(stream[i + 1 : end]), active_cmap),
                end + 1,
            )
        elif ch == 91:
            last_arr, i = _read_array(stream, i, active_cmap)
        elif ch in {45, 43, 46} or 48 <= ch <= 57:
            val, i = _scan_num(stream, i)
            if val is not None:
                nums = [*nums[-5:], val]
        else:
            j = i + 1
            while j < n and stream[j] not in _PDF_DELIMS:
                j += 1
            op, i = stream[i:j], j
            if op == b"Tf" and last_name is not None:
                active_cmap, last_name = font_cmaps.get(last_name, default_cmap), None
            elif op == b"q" and len(cmap_stack) < 64:
                cmap_stack.append(active_cmap)
            elif op == b"Q" and cmap_stack:
                active_cmap = cmap_stack.pop()
            elif op == b"Tj" and last_str is not None:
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
