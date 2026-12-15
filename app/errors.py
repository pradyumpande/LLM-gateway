from collections.abc import Mapping

from fastapi import HTTPException
from fastapi.responses import JSONResponse


class OpenAIAPIError(HTTPException):
    def __init__(
        self,
        *,
        status: int,
        message: str,
        type: str,
        code: int | str,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(status_code=status, detail=message, headers=dict(headers or {}))
        self.message = message
        self.type = type
        self.code = code


def openai_error(
    status: int,
    message: str,
    type: str,
    code: int | str,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    # X-Gateway-Error lets the observability middleware record error_code
    # for every error path without each handler having to set it.
    merged = dict(headers) if headers else {}
    merged["X-Gateway-Error"] = str(code)
    return JSONResponse(
        status_code=status,
        headers=merged,
        content={
            "error": {
                "message": message,
                "type": type,
                "code": code,
            }
        },
    )
