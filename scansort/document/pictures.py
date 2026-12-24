"""Decoding and placement of pictures in PDF pages, for blank check, preview and OCR."""

import io
import math

import pikepdf
from pikepdf.settings import set_qpdf_limits
from PIL import Image
from pypdf import PageObject
from pypdf.generic import ArrayObject, ContentStream, DictionaryObject, StreamObject

from scansort.core.constants import PDF_IMAGE_DECODE_LIMIT_BYTES

# Use with ``pypdf.apply_configuration`` around everything that touches a picture, text
# extraction included: pypdf does not read an object again that it has refused once, and
# the limits are context variables, which a new thread does not inherit by default.
PDF_DECODE_LIMITS = {
    "image_maximum_buffer_size": PDF_IMAGE_DECODE_LIMIT_BYTES,
    "zlib_maximum_output_length": PDF_IMAGE_DECODE_LIMIT_BYTES,
    "maximum_declared_stream_length": PDF_IMAGE_DECODE_LIMIT_BYTES,
    # This one adds up the stored and the decoded bytes of a stream.
    "stream_decoding_work_maximum_length": 2 * PDF_IMAGE_DECODE_LIMIT_BYTES,
}
# qpdf does not limit this memory by default. This setting applies to the whole process.
set_qpdf_limits(
    flate_max_memory=PDF_IMAGE_DECODE_LIMIT_BYTES,
    png_max_memory=PDF_IMAGE_DECODE_LIMIT_BYTES,
)

type Matrix = tuple[float, float, float, float, float, float]


def combine(first: Matrix, then: Matrix) -> Matrix:
    """Return the PDF matrix that applies *first* and *then* one after the other."""
    a, b, c, d, e, f = first
    a2, b2, c2, d2, e2, f2 = then
    return (
        a * a2 + b * c2,
        a * b2 + b * d2,
        c * a2 + d * c2,
        c * b2 + d * d2,
        e * a2 + f * c2 + e2,
        e * b2 + f * d2 + f2,
    )


def drawn_objects(node: PageObject | StreamObject) -> dict[str, list[Matrix]]:
    """Return the matrix in force at each object that a page or a form draws.

    The names are those of ``page.images``: ``~0~`` is the first inline picture.
    """
    drawn: dict[str, list[Matrix]] = {}
    matrix: Matrix = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
    saved: list[Matrix] = []
    inline = 0
    if isinstance(node, PageObject):
        contents = node.get_contents()
    else:
        contents = ContentStream(node, None)
    for operands, operator in contents.operations if contents is not None else ():
        if operator == b"q":
            saved.append(matrix)
        elif operator == b"Q" and saved:
            matrix = saved.pop()
        elif operator == b"cm" and len(operands) == 6:
            matrix = combine(tuple(float(value) for value in operands), matrix)  # type: ignore[arg-type]
        elif operator == b"Do" and operands:
            drawn.setdefault(str(operands[0]), []).append(matrix)
        elif operator == b"INLINE IMAGE":
            drawn[f"~{inline}~"] = [matrix]
            inline += 1
    return drawn


def picture_matrix(page: PageObject, key: str | list[str]) -> Matrix | None:
    """Return the matrix that places the picture behind a ``page.images`` key.

    It is None if the picture, or a form around it, is drawn more than once, or if a
    form cannot be read: the picture itself can still be fine.
    """
    matrix: Matrix = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
    node = page
    try:
        for name in [key] if isinstance(key, str) else key:
            (place,) = drawn_objects(node)[name]
            matrix = combine(place, matrix)
            if not name.startswith("~"):
                node = node["/Resources"]["/XObject"][name].get_object()
                if "/Matrix" in node:  # a form has a matrix of its own
                    own = tuple(float(value) for value in node["/Matrix"])
                    matrix = combine(own, matrix)  # type: ignore[arg-type]
    except Exception:  # noqa: BLE001 - pypdf raises varied errors on odd forms
        return None
    return matrix


def shown_turn(page: PageObject, matrix: Matrix | None) -> int:
    """Return the clockwise quarter turn, in degrees, with which a picture is shown.

    Both the page's ``/Rotate`` and the *matrix* that draws the picture can turn it.
    """
    rotation = page.rotation
    if not isinstance(rotation, (int, float)) or rotation % 90:
        rotation = 0
    quarters = 0
    if matrix is not None:  # its angle is counterclockwise
        quarters = round(math.degrees(math.atan2(matrix[1], matrix[0])) / 90)
    return int(rotation - 90 * quarters) % 360


def picture_stream(page: PageObject, key: str | list[str]) -> StreamObject | None:
    """Return the image object behind a ``page.images`` key, or None if inline."""
    node = page
    for name in [key] if isinstance(key, str) else key:
        if name.startswith("~"):
            return None
        node = node["/Resources"]["/XObject"][name].get_object()
    return node


def _number(source: DictionaryObject, name: str, default: int) -> int:
    """Return an integer entry; unlike ``get``, indexing resolves references."""
    return int(source[name]) if name in source else default


def declared_area(picture: StreamObject | None) -> int:
    """Return the pixels of a picture, or of its mask when that has more."""
    if picture is None:
        return 0
    streams = [picture]
    for name in ("/SMask", "/Mask"):
        mask = picture.get(name)
        mask = mask.get_object() if mask is not None else None
        if isinstance(mask, StreamObject):  # an array names masked colours instead
            streams.append(mask)
    return max(_number(s, "/Width", 0) * _number(s, "/Height", 0) for s in streams)


def _png_row_bits(picture: StreamObject) -> int | None:
    """Return the bits per pixel of PNG-filtered data, or None for other data."""
    parms = picture.get("/DecodeParms")
    parms = parms.get_object() if parms is not None else None
    if isinstance(parms, ArrayObject):
        parms = parms[-1].get_object() if parms else None
    if not isinstance(parms, DictionaryObject) or _number(parms, "/Predictor", 1) < 10:
        return None
    return _number(parms, "/Colors", 1) * _number(parms, "/BitsPerComponent", 8)


def _decode_with_pikepdf(picture: StreamObject) -> Image.Image:
    reference = picture.indirect_reference
    with pikepdf.open(io.BytesIO(reference.pdf.stream.getvalue())) as pdf:
        source = pdf.get_object(reference.idnum, reference.generation)
        return pikepdf.PdfImage(source).as_pil_image()


def decode_picture(page: PageObject, key: str | list[str]) -> Image.Image | None:
    """Return the picture behind a ``page.images`` key.

    pypdf undoes PNG row filters in Python and encodes every picture again, which takes
    many seconds for a page at 600 dpi. For pixels that do not fill whole bytes its
    result is wrong. pikepdf reads these pictures instead.

    Raises:
        Exception: pypdf, pikepdf and Pillow raise varied errors on damaged pictures.
    """
    stream = picture_stream(page, key)
    bits = _png_row_bits(stream) if stream is not None else None
    if stream is not None and bits is not None:
        if declared_area(stream) * bits > 8 * PDF_IMAGE_DECODE_LIMIT_BYTES:
            raise ValueError("the picture is too large to be decoded")
        if bits % 8 != 0:
            return _decode_with_pikepdf(stream)
        if "/SMask" not in stream and "/Mask" not in stream:  # pypdf applies masks
            try:
                return _decode_with_pikepdf(stream)
            except Exception:  # noqa: BLE001 - a colour space only pypdf may know
                return page.images[key].image
    return page.images[key].image
