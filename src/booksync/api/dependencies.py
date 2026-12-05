import re
from dataclasses import dataclass
from typing import Annotated

from fastapi import Header

CLIENT_PATTERN = re.compile(
    r"(?P<name>[^\s/()]+)/(?P<version>[^\s/()]+)(?: \(sync (?P<sync>[0-9]+)\))?",
    re.ASCII,
)


@dataclass(frozen=True)
class ClientInfo:
    name: str
    version: str
    sync_protocol: int | None


def parse_client_header(value: str | None) -> ClientInfo | None:
    """Unidentified or malformed clients are allowed until negotiation is enforced."""
    match = CLIENT_PATTERN.fullmatch(value.strip()) if value else None
    if match is None:
        return None
    protocol = match["sync"]
    try:
        return ClientInfo(
            name=match["name"],
            version=match["version"],
            sync_protocol=int(protocol) if protocol is not None else None,
        )
    except ValueError:
        return None


def get_client_info(
    booksync_client: Annotated[str | None, Header(alias="Booksync-Client")] = None,
) -> ClientInfo | None:
    return parse_client_header(booksync_client)
