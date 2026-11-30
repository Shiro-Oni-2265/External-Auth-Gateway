import logging
from io import BytesIO


def _extract_with_pypdfium2(data: bytes, max_bytes: int):
    import pypdfium2 as pdfium

    from app.workspace.service import WorkspaceError

    doc = pdfium.PdfDocument(data)
    decoded_bytes = 0
    results: list[tuple[str, str]] = []
    try:
        for number in range(1, len(doc) + 1):
            page = doc[number - 1]
            textpage = page.get_textpage()
            try:
                text = textpage.get_text_range() or ""
            finally:
                textpage.close()
                page.close()
            decoded_bytes += len(text.encode("utf-8"))
            if decoded_bytes > max_bytes:
                raise WorkspaceError("DECOMPRESSION_TOO_LARGE", "PDF exceeds 64 MiB decoded.")
            results.append((f"Page {number}", text))
    finally:
        doc.close()
    return results


def sections(data: bytes, max_bytes: int):
    from pypdf import PdfReader, apply_configuration
    from pypdf.errors import LimitReachedError

    from app.workspace.service import WorkspaceError

    # Prefer pypdfium2 (Google Chrome PDFium, Apache/BSD, 10-20x faster on large PDFs).
    # Fall back to pypdf if pypdfium2 yields no text (e.g. minimal synthetic font streams) or errors.
    try:
        fast_sections = _extract_with_pypdfium2(data, max_bytes)
        if any(text.strip() for _, text in fast_sections):
            for heading, text in fast_sections:
                yield heading, text
            return
    except WorkspaceError:
        raise
    except Exception:
        pass

    # Provider documents can contain sensitive object names in parser diagnostics.
    logging.getLogger("pypdf").setLevel(logging.CRITICAL + 1)
    with apply_configuration(
        maximum_declared_stream_length=max_bytes,
        array_based_stream_maximum_output_length=max_bytes,
        jbig2_maximum_output_length=max_bytes,
        lzw_maximum_output_length=max_bytes,
        run_length_maximum_output_length=max_bytes,
        zlib_maximum_output_length=max_bytes,
        jbig2dec_binary=None,
    ):
        try:
            reader = PdfReader(BytesIO(data))
            decoded_bytes = 0
            for number, page in enumerate(reader.pages, 1):
                contents = page.get_contents()
                if contents is not None:
                    decoded_bytes += len(contents.get_data())
                    if decoded_bytes > max_bytes:
                        raise WorkspaceError("DECOMPRESSION_TOO_LARGE", "PDF exceeds 64 MiB decoded.")
                yield f"Page {number}", page.extract_text()
        except LimitReachedError as exc:
            raise WorkspaceError("DECOMPRESSION_TOO_LARGE", "PDF exceeds decoding limits.") from exc
