from importlib.metadata import version

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from booksync.sync import MIN_SYNC_PROTOCOL

router = APIRouter()


class ServerLimits(BaseModel):
    max_upload_mb: int
    push_max_ops: int
    pull_max_limit: int
    upload_chunk_size: int


class ServerInfo(BaseModel):
    name: str = "booksync"
    version: str
    api_versions: list[str] = Field(default_factory=lambda: ["v1"])
    sync_protocol: int = 1
    min_sync_protocol: int = MIN_SYNC_PROTOCOL
    limits: ServerLimits
    features: list[str] = Field(default_factory=lambda: ["resumable_uploads"])

    model_config = {
        "json_schema_extra": {
            "examples": [
                {
                    "name": "booksync",
                    "version": "0.1.0",
                    "api_versions": ["v1"],
                    "sync_protocol": 1,
                    "min_sync_protocol": MIN_SYNC_PROTOCOL,
                    "limits": {
                        "max_upload_mb": 200,
                        "push_max_ops": 500,
                        "pull_max_limit": 1000,
                        "upload_chunk_size": 8388608,
                    },
                    "features": ["resumable_uploads", "search"],
                }
            ]
        }
    }


@router.get("/server", response_model=ServerInfo)
def server_info(request: Request) -> ServerInfo:
    settings = request.app.state.settings
    return ServerInfo(
        version=version("booksync"),
        features=[
            "resumable_uploads",
            "search",
            "agent_tokens",
            "device_library_management",
            "collections",
            "prefs",
        ],
        limits=ServerLimits(
            max_upload_mb=settings.max_upload_mb,
            push_max_ops=settings.push_max_ops,
            pull_max_limit=settings.pull_max_limit,
            upload_chunk_size=settings.upload_chunk_size,
        ),
    )
