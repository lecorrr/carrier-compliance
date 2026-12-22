from io import BytesIO

from pypdf import PdfReader
from pypdf.errors import PyPdfError

from carrier_compliance.core.errors import ReadingFailedError

_MAX_PAGES = 10


def extract_text(data: bytes) -> str:
    """The text with its layout kept, so a policy's number, dates and limit stay on one line.
    Empty for a scan. Blocking: run it in a thread."""
    if not data.startswith(b"%PDF-"):
        raise ReadingFailedError("the file is not a PDF")
    try:
        reader = PdfReader(BytesIO(data))
        if reader.is_encrypted:
            raise ReadingFailedError("the PDF is password-protected")
        if len(reader.pages) > _MAX_PAGES:
            raise ReadingFailedError(f"the PDF has more than {_MAX_PAGES} pages")
        pages = [page.extract_text(extraction_mode="layout") for page in reader.pages]
    # pypdf raises plain Python errors on some damaged files.
    except (PyPdfError, ArithmeticError, LookupError, TypeError, ValueError) as error:
        raise ReadingFailedError("the PDF is damaged") from error
    return "\n".join(pages).strip()
