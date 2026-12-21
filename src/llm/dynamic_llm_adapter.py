from __future__ import annotations

import time
from typing import Any, AsyncIterator, List, Optional, Type, TypeVar

from langchain_core.tools import BaseTool
from pydantic import BaseModel

from src.core.interfaces.llm_adapter import ChatTurn, LlmAdapter
from src.entities.llm_token_budget import (
    ExtractedTokenUsage,
    LlmCallAttribution,
    ReservationHandle,
)
from src.llm.base_langchain_adapter import BaseLangChainAdapter
from src.llm.llm_call_context import LlmCallContext
from src.llm.llm_token_budget_manager import LlmTokenBudgetManager, TokenBudgetExceededError
from src.llm.provider_usage_mapper import ProviderUsageMapper

Structured = TypeVar("Structured", bound=BaseModel)


class DynamicLlmAdapter(LlmAdapter):
    """Proxy adapter routing calls to the active LLM with budget & usage governance."""

    def __init__(self, manager: Any):
        self._manager = manager

    def _get_budget_manager(self) -> Optional[LlmTokenBudgetManager]:
        try:
            mgr = self._manager.budget_manager
        except AttributeError:
            return None
        return mgr if isinstance(mgr, LlmTokenBudgetManager) else None

    def _active_model_and_provider(self) -> tuple[str, str]:
        try:
            model_id = str(self._manager.active_model_id or "default")
        except AttributeError:
            model_id = "default"
        try:
            provider = str(self._manager.active_provider_name or "")
        except AttributeError:
            provider = ""
        return model_id, provider

    def _effective_system_prompt(
            self,
            system_prompt: Optional[str],
            adapter: Optional[LlmAdapter] = None,
    ) -> str:
        if system_prompt:
            return system_prompt
        target = adapter
        if target is None:
            try:
                target = self._manager.get_active_adapter()
            except (AttributeError, ValueError):
                return ""
        if isinstance(target, BaseLangChainAdapter):
            return target.default_system_prompt
        return ""

    @staticmethod
    def _build_prompt_text(
            prompt: str,
            history: Optional[List[ChatTurn]],
            system_prompt: Optional[str],
    ) -> str:
        parts = [system_prompt or ""]
        for turn in history or []:
            parts.append(turn.content)
        parts.append(prompt)
        return "\n".join(p for p in parts if p)

    def _reserve_for_call(
            self,
            prompt_text: str,
            operation: str,
            target_adapter: Optional[LlmAdapter] = None,
    ) -> tuple[Optional[ReservationHandle], LlmAdapter]:
        resolved_adapter = (
            target_adapter
            if target_adapter is not None
            else self._manager.get_active_adapter()
        )
        budget_mgr = self._get_budget_manager()
        if budget_mgr is None:
            return None, resolved_adapter

        current = LlmCallContext.current()
        caps = current.required_capabilities
        if operation == "structured" and "structured_output" not in caps:
            caps = (*caps, "structured_output")
        attribution: LlmCallAttribution = current.model_copy(
            update={"operation": operation, "required_capabilities": caps}
        )
        model_id, provider = self._active_model_and_provider()
        est_input = ProviderUsageMapper.estimate_tokens_from_text(prompt_text)

        handle = budget_mgr.reserve(
            model_id=model_id,
            provider=provider,
            estimated_input_tokens=est_input,
            attribution=attribution,
        )
        if handle is not None and handle.action == "fallback_local" and handle.fallback_model_id:
            fallback_adapter = None
            try:
                fallback_adapter = self._manager.get_adapter_for_model(handle.fallback_model_id)
            except AttributeError:
                fallback_adapter = None
            if fallback_adapter is not None:
                return handle, fallback_adapter
            raise TokenBudgetExceededError(
                message=handle.warning_message or f"Budget exceeded for {model_id}.",
                model_id=model_id,
                window="daily",
                limit_type="cost",
            )

        return handle, resolved_adapter

    def _finalize_call(  # pylint: disable=too-many-arguments,too-many-positional-arguments
            self,
            handle: Optional[ReservationHandle],
            turn_usages: list[ExtractedTokenUsage],
            prompt_text: str,
            completion_text: str,
            failed: bool,
            duration_ms: Optional[float] = None,
    ) -> None:
        budget_mgr = self._get_budget_manager()
        if budget_mgr is None or handle is None:
            return
        if turn_usages:
            usage = ProviderUsageMapper.merge(turn_usages)
        else:
            usage = ProviderUsageMapper.fallback_usage(
                prompt_text=prompt_text,
                completion_text=completion_text,
            )
        budget_mgr.finalize(
            handle=handle,
            usage=usage,
            status="failed" if failed else "completed",
            duration_ms=duration_ms,
        )

    def generate(
            self,
            prompt: str,
            history: Optional[List[ChatTurn]] = None,
            system_prompt: Optional[str] = None,
    ) -> str:
        effective_sys = self._effective_system_prompt(system_prompt)
        full_prompt = self._build_prompt_text(prompt, history, effective_sys)
        handle, adapter = self._reserve_for_call(full_prompt, operation="generate")
        completion_text = ""
        failed = False
        started = time.perf_counter()
        failover_adapter_candidate: Optional[LlmAdapter] = None
        with BaseLangChainAdapter.collect_usage() as turn_usages:
            try:
                try:
                    completion_text = adapter.generate(
                        prompt=prompt, history=history, system_prompt=system_prompt
                    )
                    return completion_text
                except TokenBudgetExceededError:
                    failed = True
                    raise
                except Exception as exc:  # pylint: disable=broad-except
                    if self._should_failover(exc):
                        failover_adapter_candidate = self._try_failover(exc)
                        if failover_adapter_candidate is not None:
                            failed = True
                    if failover_adapter_candidate is None:
                        failed = True
                        raise
            finally:
                duration_ms = (time.perf_counter() - started) * 1000.0
                self._finalize_call(
                    handle=handle,
                    turn_usages=turn_usages,
                    prompt_text=full_prompt,
                    completion_text=completion_text,
                    failed=failed,
                    duration_ms=duration_ms,
                )

        failover_sys = self._effective_system_prompt(
            system_prompt, adapter=failover_adapter_candidate
        )
        failover_prompt = self._build_prompt_text(prompt, history, failover_sys)
        failover_handle, failover_adapter = self._reserve_for_call(
            failover_prompt,
            operation="generate",
            target_adapter=failover_adapter_candidate,
        )
        failover_completion = ""
        failover_failed = False
        failover_started = time.perf_counter()
        with BaseLangChainAdapter.collect_usage() as failover_usages:
            try:
                failover_completion = failover_adapter.generate(
                    prompt=prompt, history=history, system_prompt=system_prompt
                )
                return failover_completion
            except Exception:
                failover_failed = True
                raise
            finally:
                failover_duration_ms = (time.perf_counter() - failover_started) * 1000.0
                self._finalize_call(
                    handle=failover_handle,
                    turn_usages=failover_usages,
                    prompt_text=failover_prompt,
                    completion_text=failover_completion,
                    failed=failover_failed,
                    duration_ms=failover_duration_ms,
                )

    async def stream(
            self,
            prompt: str,
            history: Optional[List[ChatTurn]] = None,
            system_prompt: Optional[str] = None,
    ) -> AsyncIterator[str]:
        effective_sys = self._effective_system_prompt(system_prompt)
        full_prompt = self._build_prompt_text(prompt, history, effective_sys)
        handle, adapter = self._reserve_for_call(full_prompt, operation="stream")
        chunks: list[str] = []
        failed = False
        started = time.perf_counter()
        failover_adapter_candidate: Optional[LlmAdapter] = None
        with BaseLangChainAdapter.collect_usage() as turn_usages:
            try:
                try:
                    async for chunk in adapter.stream(
                        prompt=prompt, history=history, system_prompt=system_prompt
                    ):
                        chunks.append(chunk)
                        yield chunk
                    return
                except TokenBudgetExceededError:
                    failed = True
                    raise
                except Exception as exc:  # pylint: disable=broad-except
                    if self._should_failover(exc):
                        failover_adapter_candidate = self._try_failover(exc)
                        if failover_adapter_candidate is not None:
                            failed = True
                    if failover_adapter_candidate is None:
                        failed = True
                        raise
            except BaseException:
                failed = True
                raise
            finally:
                duration_ms = (time.perf_counter() - started) * 1000.0
                self._finalize_call(
                    handle=handle,
                    turn_usages=turn_usages,
                    prompt_text=full_prompt,
                    completion_text="".join(chunks),
                    failed=failed,
                    duration_ms=duration_ms,
                )

        if failover_adapter_candidate is None:
            return
        failover_sys = self._effective_system_prompt(
            system_prompt, adapter=failover_adapter_candidate
        )
        failover_prompt = self._build_prompt_text(prompt, history, failover_sys)
        failover_handle, failover_adapter = self._reserve_for_call(
            failover_prompt,
            operation="stream",
            target_adapter=failover_adapter_candidate,
        )
        failover_chunks: list[str] = []
        failover_failed = False
        failover_started = time.perf_counter()
        with BaseLangChainAdapter.collect_usage() as failover_usages:
            try:
                async for chunk in failover_adapter.stream(
                    prompt=prompt, history=history, system_prompt=system_prompt
                ):
                    failover_chunks.append(chunk)
                    yield chunk
            except BaseException:
                failover_failed = True
                raise
            finally:
                failover_duration_ms = (time.perf_counter() - failover_started) * 1000.0
                self._finalize_call(
                    handle=failover_handle,
                    turn_usages=failover_usages,
                    prompt_text=failover_prompt,
                    completion_text="".join(failover_chunks),
                    failed=failover_failed,
                    duration_ms=failover_duration_ms,
                )

    def bind_tools(self, tools: List[BaseTool]) -> None:
        self._manager.set_bound_tools(tools)

    def get_tool(self, name: str) -> Optional[BaseTool]:
        return self._manager.get_active_adapter().get_tool(name)

    def generate_structured(
            self, schema: Type[Structured], prompt: str, system_prompt: str
    ) -> Structured:
        full_prompt = self._build_prompt_text(prompt, None, system_prompt)
        handle, adapter = self._reserve_for_call(full_prompt, operation="structured")
        completion_text = ""
        failed = False
        started = time.perf_counter()
        failover_adapter_candidate: Optional[LlmAdapter] = None
        with BaseLangChainAdapter.collect_usage() as turn_usages:
            try:
                try:
                    result = adapter.generate_structured(
                        schema=schema, prompt=prompt, system_prompt=system_prompt
                    )
                    completion_text = str(result)
                    return result
                except TokenBudgetExceededError:
                    failed = True
                    raise
                except Exception as exc:  # pylint: disable=broad-except
                    if self._should_failover(exc):
                        failover_adapter_candidate = self._try_failover(exc)
                        if failover_adapter_candidate is not None:
                            failed = True
                    if failover_adapter_candidate is None:
                        failed = True
                        raise
            finally:
                duration_ms = (time.perf_counter() - started) * 1000.0
                self._finalize_call(
                    handle=handle,
                    turn_usages=turn_usages,
                    prompt_text=full_prompt,
                    completion_text=completion_text,
                    failed=failed,
                    duration_ms=duration_ms,
                )

        failover_handle, failover_adapter = self._reserve_for_call(
            full_prompt,
            operation="structured",
            target_adapter=failover_adapter_candidate,
        )
        failover_completion = ""
        failover_failed = False
        failover_started = time.perf_counter()
        with BaseLangChainAdapter.collect_usage() as failover_usages:
            try:
                result = failover_adapter.generate_structured(
                    schema=schema, prompt=prompt, system_prompt=system_prompt
                )
                failover_completion = str(result)
                return result
            except Exception:
                failover_failed = True
                raise
            finally:
                failover_duration_ms = (time.perf_counter() - failover_started) * 1000.0
                self._finalize_call(
                    handle=failover_handle,
                    turn_usages=failover_usages,
                    prompt_text=full_prompt,
                    completion_text=failover_completion,
                    failed=failover_failed,
                    duration_ms=failover_duration_ms,
                )

    @staticmethod
    def _should_failover(exc: Exception) -> bool:
        return BaseLangChainAdapter.is_non_recoverable_provider_error(exc)

    def _try_failover(self, exc: Exception) -> Optional[LlmAdapter]:
        try:
            failover_fn = self._manager.try_failover_adapter
        except AttributeError:
            return None
        if callable(failover_fn):
            return failover_fn(str(exc))
        return None
