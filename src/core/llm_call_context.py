from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Iterator, Optional
import uuid

from src.entities.llm_token_budget import CallerSource, LlmCallAttribution


class LlmCallContext:
    """Thread/async-safe attribution context for LLM calls across callers and workflows."""

    _CURRENT: ContextVar[Optional[LlmCallAttribution]] = ContextVar(
        "llm_call_attribution",
        default=None,
    )

    @classmethod
    def current(cls) -> LlmCallAttribution:
        """Return the active attribution context or a safe interactive default."""
        existing = cls._CURRENT.get()
        if existing is not None:
            return existing
        return LlmCallAttribution(
            caller_source="other",
            agent_name="",
            workflow="",
            operation="generate",
            request_id=uuid.uuid4().hex,
            required_capabilities=("tools",),
            critical=False,
        )

    @classmethod
    @contextmanager
    def scope(  # pylint: disable=too-many-arguments,too-many-positional-arguments
            cls,
            caller_source: Optional[CallerSource] = None,
            agent_name: Optional[str] = None,
            workflow: Optional[str] = None,
            operation: Optional[str] = None,
            request_id: Optional[str] = None,
            required_capabilities: Optional[tuple[str, ...]] = None,
            critical: Optional[bool] = None,
    ) -> Iterator[LlmCallAttribution]:
        """Enter a nested attribution scope merging any unspecified fields with parent."""
        parent = cls._CURRENT.get()
        merged = LlmCallAttribution(
            caller_source=caller_source
            or (parent.caller_source if parent is not None else "other"),
            agent_name=agent_name
            if agent_name is not None
            else (parent.agent_name if parent is not None else ""),
            workflow=workflow
            if workflow is not None
            else (parent.workflow if parent is not None else ""),
            operation=operation
            if operation is not None
            else (parent.operation if parent is not None else "generate"),
            request_id=request_id
            or (parent.request_id if parent is not None and parent.request_id else uuid.uuid4().hex),
            required_capabilities=required_capabilities
            if required_capabilities is not None
            else (parent.required_capabilities if parent is not None else ("tools",)),
            critical=critical
            if critical is not None
            else (parent.critical if parent is not None else False),
        )
        token = cls._CURRENT.set(merged)
        try:
            yield merged
        finally:
            cls._CURRENT.reset(token)
