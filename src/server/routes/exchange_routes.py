from __future__ import annotations

import asyncio
import logging
from typing import Any, Optional

from fastapi import APIRouter, status
from pydantic import BaseModel, Field

from src.exchange.managers.exchange_credential_manager import ExchangeCredentialManager
from src.server.i18n.api_error import LocalizedHttpException

logger = logging.getLogger(__name__)


class SaveExchangeCredentialRequest(BaseModel):
    """Payload for saving or updating exchange API credentials."""

    provider: str = Field(description="Exchange provider identifier (e.g. REVOLUT_X).")
    api_key: Optional[str] = Field(default=None, description="Exchange API key.")
    secret_key: Optional[str] = Field(
        default=None,
        description="Signing secret (HMAC secret key or Ed25519 PEM private key).",
    )
    extra_config: Optional[dict[str, Any]] = Field(
        default=None,
        description="Non-secret provider settings (e.g. region, fee overrides).",
    )


class TestExchangeConnectionRequest(BaseModel):
    """Payload for testing authenticated exchange connectivity."""

    provider: str = Field(description="Exchange provider identifier to test.")


def create_exchange_router(
        credential_manager: ExchangeCredentialManager,
) -> APIRouter:
    """Create FastAPI router for managing exchange credentials."""
    router = APIRouter(prefix="/api/v1/exchanges", tags=["exchanges"])

    @router.get("")
    async def list_exchanges_endpoint():
        try:
            return {
                "exchanges": credential_manager.list_providers_status(),
            }
        except Exception as exc:
            logger.error("Failed to list exchange credentials: %s", type(exc).__name__)
            raise LocalizedHttpException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                error_code="EXCHANGE_CREDENTIALS_LIST_FAILED",
                detail="Failed to list exchange credentials.",
            ) from exc

    @router.post("/credentials")
    async def save_exchange_credentials_endpoint(req: SaveExchangeCredentialRequest):
        try:
            updated = credential_manager.save_credential(
                provider=req.provider,
                api_key=req.api_key,
                secret_key=req.secret_key,
                extra_config=req.extra_config,
            )
            return {
                "provider": updated["provider"],
                "status": "saved",
                "exchange": updated,
            }
        except ValueError as exc:
            raise LocalizedHttpException(
                status_code=status.HTTP_400_BAD_REQUEST,
                error_code="EXCHANGE_INVALID_REQUEST",
                detail=str(exc),
                error_params={"reason": str(exc)},
            ) from exc
        except Exception as exc:
            logger.error(
                "Failed to save credentials for '%s': %s",
                req.provider,
                type(exc).__name__,
            )
            raise LocalizedHttpException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                error_code="EXCHANGE_CREDENTIALS_SAVE_FAILED",
                detail=f"Failed to save credentials for '{req.provider}'.",
                error_params={"provider": req.provider},
            ) from exc

    @router.delete("/credentials/{provider}")
    async def delete_exchange_credentials_endpoint(provider: str):
        try:
            deleted = credential_manager.delete_credential(provider)
            return {
                "provider": provider.strip().upper(),
                "deleted": deleted,
            }
        except ValueError as exc:
            raise LocalizedHttpException(
                status_code=status.HTTP_400_BAD_REQUEST,
                error_code="EXCHANGE_INVALID_REQUEST",
                detail=str(exc),
                error_params={"reason": str(exc)},
            ) from exc
        except Exception as exc:
            logger.error(
                "Failed to delete credentials for '%s': %s",
                provider,
                type(exc).__name__,
            )
            raise LocalizedHttpException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                error_code="EXCHANGE_CREDENTIALS_DELETE_FAILED",
                detail=f"Failed to delete credentials for '{provider}'.",
                error_params={"provider": provider},
            ) from exc

    @router.post("/test-connection")
    async def test_exchange_connection_endpoint(req: TestExchangeConnectionRequest):
        try:
            return await asyncio.to_thread(
                credential_manager.test_connection,
                req.provider,
            )
        except ValueError as exc:
            raise LocalizedHttpException(
                status_code=status.HTTP_400_BAD_REQUEST,
                error_code="EXCHANGE_INVALID_REQUEST",
                detail=str(exc),
                error_params={"reason": str(exc)},
            ) from exc
        except Exception as exc:
            logger.error(
                "Connection test failed for '%s': %s",
                req.provider,
                type(exc).__name__,
            )
            raise LocalizedHttpException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                error_code="EXCHANGE_CONNECTION_TEST_FAILED",
                detail=f"Connection test failed for '{req.provider}'.",
                error_params={"provider": req.provider},
            ) from exc

    @router.get("/{provider}/instruments/{symbol}")
    async def validate_exchange_instrument_endpoint(provider: str, symbol: str):
        try:
            return await asyncio.to_thread(
                credential_manager.validate_instrument,
                provider,
                symbol,
            )
        except ValueError as exc:
            raise LocalizedHttpException(
                status_code=status.HTTP_400_BAD_REQUEST,
                error_code="EXCHANGE_INVALID_REQUEST",
                detail=str(exc),
                error_params={"reason": str(exc)},
            ) from exc
        except Exception as exc:
            logger.error(
                "Instrument validation failed for '%s' on '%s': %s",
                symbol,
                provider,
                type(exc).__name__,
            )
            raise LocalizedHttpException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                error_code="EXCHANGE_INSTRUMENT_VALIDATION_FAILED",
                detail=f"Instrument validation failed for '{provider}'.",
                error_params={"provider": provider},
            ) from exc

    return router
