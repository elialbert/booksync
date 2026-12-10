from fastapi import APIRouter

from booksync.api.annotations import router as annotations_router
from booksync.api.auth import router as auth_router
from booksync.api.books import router as books_router
from booksync.api.collections import router as collections_router
from booksync.api.credentials import router as credentials_router
from booksync.api.device_library import router as device_library_router
from booksync.api.prefs import router as prefs_router
from booksync.api.search import router as search_router
from booksync.api.server import router as server_router
from booksync.api.sync import router as sync_router
from booksync.api.team import router as team_router
from booksync.api.uploads import router as uploads_router
from booksync.errors import PROBLEM_TYPE, Problem

_problem_schema = Problem.model_json_schema()
# Inline the field schema so refs resolve within the full OpenAPI document.
_problem_schema["properties"]["errors"]["items"] = _problem_schema.pop("$defs")[
    "FieldProblem"
]

router = APIRouter(
    prefix="/v1",
    responses={
        422: {
            "description": "Request validation failed",
            "content": {
                "application/problem+json": {
                    "schema": _problem_schema,
                    "example": {
                        "type": PROBLEM_TYPE,
                        "title": "Validation failed",
                        "status": 422,
                        "code": "validation_failed",
                        "detail": "Request validation failed.",
                        "errors": [
                            {"path": "ops[2].fields.locator.href", "code": "required"}
                        ],
                    },
                }
            },
        }
    },
)
router.include_router(collections_router)
router.include_router(server_router)
router.include_router(search_router)
router.include_router(auth_router)
router.include_router(credentials_router)
router.include_router(books_router)
router.include_router(uploads_router)
router.include_router(annotations_router)
router.include_router(team_router)

router.include_router(sync_router)
router.include_router(prefs_router)

router.include_router(device_library_router)
