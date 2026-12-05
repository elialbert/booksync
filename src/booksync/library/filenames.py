import unicodedata
from urllib.parse import quote


def safe_filename(filename: str) -> str:
    name = "".join(
        char
        for char in filename
        if char not in "\"'\\/" and not unicodedata.category(char).startswith("C")
    ).strip()
    return name if name and name not in {".", ".."} else "book.epub"


def content_disposition(filename: str) -> str:
    name = safe_filename(filename)
    ascii_name = name.encode("ascii", "replace").decode("ascii")
    encoded_name = quote(name, safe="")
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{encoded_name}"
