"""Copyable text for Indic PDFs.

WeasyPrint writes one ToUnicode entry per glyph. Malayalam (and other Indic scripts) share glyphs between letters
(the aa sign inside the o sign) and reorder vowel signs, so copied text came out as stray H or cent signs and wrong
vowels. Wrapping every text line in marked content with /ActualText gives viewers the real string to copy and search,
while the drawn glyphs stay exactly as Pango shaped them."""
import pydyf
import weasyprint.draw as _draw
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


def install() -> None:
    global _installed
    if not _installed:
        _draw.draw_text = _wrapped  # the draw package imported the name, so patch it there
        _installed = True
