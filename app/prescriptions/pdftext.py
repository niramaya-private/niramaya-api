"""Copyable text for Indic PDFs.

WeasyPrint writes one ToUnicode entry per glyph. Malayalam (and other Indic scripts) share glyphs between letters
(the aa sign inside the o sign) and reorder vowel signs, so copied text came out as stray H or cent signs and wrong
vowels. Wrapping every text line in marked content with /ActualText gives viewers the real string to copy and search,
while the drawn glyphs stay exactly as Pango shaped them."""
import pydyf
import weasyprint.draw as _draw
import weasyprint.pdf as _pdf
from weasyprint.draw import text as _draw_text



class _HexString(pydyf.Object):
    """A hex string. A literal one turns the byte 0x0D (the high byte of every Malayalam letter) into a line feed."""

    def __init__(self, raw: bytes):
        super().__init__()
        self._raw = raw

    @property
    def data(self) -> bytes:
        return b"<" + self._raw.hex().encode() + b">"


_original = _draw_text.draw_text
_installed = False


def _wrapped(stream, textbox, *args, **kwargs):
    text = textbox.text or ""
    if not text.strip() or all(ord(c) < 0x0900 for c in text):  # Latin only lines need nothing
        return _original(stream, textbox, *args, **kwargs)
    begin, end = stream.begin_text, stream.end_text
    props = pydyf.Dictionary({"ActualText": _HexString(b"\xfe\xff" + text.encode("utf-16-be"))})

    def begin_text():
        stream.begin_marked_content("Span", props)
        begin()

    def end_text():
        end()
        stream.end_marked_content()

    stream.begin_text, stream.end_text = begin_text, end_text
    try:
        return _original(stream, textbox, *args, **kwargs)
    finally:
        del stream.begin_text, stream.end_text


_build_fonts = _pdf.build_fonts_dictionary


def _build_fonts_blank_indic(pdf, fonts, *args, **kwargs):
    """The per glyph map is wrong for Indic scripts, and some extractors (MuPDF) add it on top of ActualText, so every word came out twice.
    Glyphs of Indic letters get an empty map: the ActualText on the line is the only text, in every extractor."""
    for font in fonts.values():
        font.to_unicode = {g: ("" if any(ord(c) >= 0x0900 for c in s) else s) for g, s in font.to_unicode.items()}
    return _build_fonts(pdf, fonts, *args, **kwargs)


def install() -> None:
    global _installed
    if not _installed:
        _pdf.build_fonts_dictionary = _build_fonts_blank_indic
        _draw.draw_text = _wrapped  # the draw package imported the name, so patch it there
        _installed = True
