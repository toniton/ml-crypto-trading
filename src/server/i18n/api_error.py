from __future__ import annotations

from typing import Optional

from fastapi import HTTPException
from fastapi.responses import JSONResponse

ErrorParamValue = str | int | float | bool


class LocalizedHttpException(HTTPException):
    """HTTPException carrying a canonical error code and interpolation params."""

    def __init__(
        self,
        status_code: int,
        error_code: str,
        detail: str | dict | list,
        error_params: Optional[dict[str, ErrorParamValue]] = None,
    ) -> None:
        super().__init__(status_code=status_code, detail=detail)
        self.error_code = error_code
        self.error_params: dict[str, ErrorParamValue] = (
            dict(error_params) if error_params is not None else {}
        )


class ApiErrorFormatter:
    """Formats HTTP exceptions into backward-compatible structured JSON payloads."""

    @staticmethod
    def build_payload(
        status_code: int,
        detail: str | dict | list,
        error_code: Optional[str] = None,
        error_params: Optional[dict[str, ErrorParamValue]] = None,
    ) -> dict[str, object]:
        """Build the structured JSON error body preserving FastAPI's detail field."""
        resolved_code = error_code or f"HTTP_{status_code}"
        return {
            "detail": detail,
            "error_code": resolved_code,
            "error_params": dict(error_params) if error_params is not None else {},
        }

    @classmethod
    def format_localized(cls, exc: LocalizedHttpException) -> JSONResponse:
        """Convert a LocalizedHttpException into a structured JSONResponse."""
        payload = cls.build_payload(
            status_code=exc.status_code,
            detail=exc.detail,
            error_code=exc.error_code,
            error_params=exc.error_params,
        )
        return JSONResponse(
            status_code=exc.status_code,
            content=payload,
            headers=exc.headers,
        )

    @classmethod
    def format_http(cls, exc: HTTPException) -> JSONResponse:
        """Convert a standard HTTPException into a structured JSONResponse."""
        payload = cls.build_payload(
            status_code=exc.status_code,
            detail=exc.detail,
            error_code=f"HTTP_{exc.status_code}",
        )
        return JSONResponse(
            status_code=exc.status_code,
            content=payload,
            headers=exc.headers,
        )
