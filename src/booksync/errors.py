"""Shared RFC 9457 problems. Never include request inputs in validation errors."""

import logging
from http import HTTPStatus

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException

logger = logging.getLogger(__name__)
PROBLEM_TYPE = (
    "https://github.com/elialbert/booksync/blob/main/docs/specs/"
    "sync-protocol.md#15-error-model"
)


class FieldProblem(BaseModel):
    path: str
    code: str


class Problem(BaseModel):
    type: str = PROBLEM_TYPE
    title: str
    status: int
    code: str
    detail: str
    errors: list[FieldProblem] = Field(default_factory=list)
    reason: str | None = None
    entity: dict | None = None
    offset: int | None = None


class ApiError(Exception):
    def __init__(
        self,
        status: int,
        code: str,
        title: str,
        detail: str,
        errors: list[FieldProblem | dict[str, str]] | None = None,
        *,
        reason: str | None = None,
        headers: dict[str, str] | None = None,
        entity: dict | None = None,
        offset: int | None = None,
    ) -> None:
        super().__init__(detail)
        self.status = status
        self.code = code
        self.title = title
        self.detail = detail
        self.errors = errors or []
        self.reason = reason
        self.headers = headers
        self.entity = entity
        self.offset = offset


def problem_response(error: ApiError) -> JSONResponse:
    problem = Problem(
        status=error.status,
        code=error.code,
        title=error.title,
        detail=error.detail,
        errors=error.errors,
        reason=error.reason,
        entity=error.entity,
        offset=error.offset,
    )
    return JSONResponse(
        status_code=error.status,
        content=problem.model_dump(exclude_none=True),
        media_type="application/problem+json",
        headers=error.headers,
    )


def validation_path(location: tuple[str | int, ...]) -> str:
    if location and location[0] in {"body", "query", "path", "header", "cookie"}:
        location = location[1:]
    path = ""
    for part in location:
        if isinstance(part, int):
            path += f"[{part}]"
        else:
            path += f".{part}" if path else part
    return path


HTTP_CODES = {
    400: "bad_request",
    401: "unauthenticated",
    403: "forbidden",
    404: "not_found",
    409: "precondition_failed",
    410: "gone",
    413: "payload_too_large",
    415: "unsupported_media_type",
    416: "range_not_satisfiable",
    422: "validation_failed",
    426: "client_too_old",
    429: "rate_limited",
    500: "internal",
    503: "unavailable",
}


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    async def api_error_handler(request: Request, error: ApiError) -> JSONResponse:
        return problem_response(error)

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(
        request: Request, error: RequestValidationError
    ) -> JSONResponse:
        # Invalid JSON is a malformed request, rather than a schema failure (§15).
        malformed = any(item["type"] == "json_invalid" for item in error.errors())
        return problem_response(
            ApiError(
                status=400 if malformed else 422,
                code="bad_request" if malformed else "validation_failed",
                title="Bad request" if malformed else "Validation failed",
                detail="Malformed JSON." if malformed else "Request validation failed.",
                errors=[
                    FieldProblem(
                        path=validation_path(item["loc"]),
                        code="required" if item["type"] == "missing" else item["type"],
                    )
                    for item in error.errors()
                    # JSON decoder locations are character offsets, not fields.
                    if item["type"] != "json_invalid"
                ],
            )
        )

    @app.exception_handler(HTTPException)
    async def http_error_handler(
        request: Request, error: HTTPException
    ) -> JSONResponse:
        try:
            title = HTTPStatus(error.status_code).phrase
        except ValueError:
            title = "HTTP error"
        return problem_response(
            ApiError(
                status=error.status_code,
                code=HTTP_CODES.get(
                    error.status_code,
                    "internal" if error.status_code >= 500 else "bad_request",
                ),
                title=title,
                detail=str(error.detail),
                headers=error.headers,
            )
        )

    @app.exception_handler(Exception)
    async def internal_error_handler(
        request: Request, error: Exception
    ) -> JSONResponse:
        logger.error("Unhandled request exception", exc_info=error)
        return problem_response(
            ApiError(
                500, "internal", "Internal server error", "An internal error occurred."
            )
        )
