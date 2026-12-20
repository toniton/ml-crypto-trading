from __future__ import annotations

import math
from typing import Any, Mapping, Optional

from src.entities.llm_token_budget import ExtractedTokenUsage


class ProviderUsageMapper:
    """Normalizes provider-specific token usage payloads into ExtractedTokenUsage."""

    @staticmethod
    def estimate_tokens_from_text(text: str) -> int:
        """Estimate token count conservatively (~4 characters per token)."""
        stripped = (text or "").strip()
        if not stripped:
            return 0
        return max(1, math.ceil(len(stripped) / 4))

    @classmethod
    def fallback_usage(
            cls,
            prompt_text: str = "",
            completion_text: str = "",
    ) -> ExtractedTokenUsage:
        """Build an estimated usage record when provider metadata is absent."""
        inp = cls.estimate_tokens_from_text(prompt_text)
        out = cls.estimate_tokens_from_text(completion_text)
        return ExtractedTokenUsage(
            input_tokens=inp,
            output_tokens=out,
            total_tokens=inp + out,
            is_estimated=True,
        )

    @staticmethod
    def _safe_int(value: Any) -> int:
        if isinstance(value, bool):
            return 0
        if isinstance(value, (int, float)):
            return max(0, int(value))
        return 0

    @classmethod
    def _from_langchain_usage_metadata(
            cls,
            usage_meta: Any,
    ) -> Optional[ExtractedTokenUsage]:
        if not isinstance(usage_meta, Mapping):
            return None
        inp = cls._safe_int(usage_meta.get("input_tokens"))
        out = cls._safe_int(usage_meta.get("output_tokens"))
        total = cls._safe_int(usage_meta.get("total_tokens"))
        if inp == 0 and out == 0 and total == 0:
            return None

        input_details = usage_meta.get("input_token_details")
        cached = (
            cls._safe_int(input_details.get("cache_read"))
            if isinstance(input_details, Mapping)
            else 0
        )
        output_details = usage_meta.get("output_token_details")
        reasoning = (
            cls._safe_int(output_details.get("reasoning"))
            if isinstance(output_details, Mapping)
            else 0
        )
        if total == 0:
            total = inp + out
        return ExtractedTokenUsage(
            input_tokens=inp,
            output_tokens=out,
            cached_input_tokens=cached,
            reasoning_tokens=reasoning,
            total_tokens=total,
            is_estimated=False,
        )

    @classmethod
    def _from_response_metadata(
            cls,
            provider: str,
            resp_meta: Any,
    ) -> Optional[ExtractedTokenUsage]:
        if not isinstance(resp_meta, Mapping):
            return None
        normalized_provider = provider.strip().lower()

        if normalized_provider == "ollama" or (
            "prompt_eval_count" in resp_meta or "eval_count" in resp_meta
        ):
            inp = cls._safe_int(resp_meta.get("prompt_eval_count"))
            out = cls._safe_int(resp_meta.get("eval_count"))
            if inp > 0 or out > 0:
                return ExtractedTokenUsage(
                    input_tokens=inp,
                    output_tokens=out,
                    total_tokens=inp + out,
                    is_estimated=False,
                )

        if normalized_provider == "gemini" or "usage_metadata" in resp_meta:
            gem = resp_meta.get("usage_metadata")
            if isinstance(gem, Mapping):
                inp = cls._safe_int(gem.get("prompt_token_count"))
                out = cls._safe_int(gem.get("candidates_token_count"))
                cached = cls._safe_int(gem.get("cached_content_token_count"))
                reasoning = cls._safe_int(gem.get("thoughts_token_count"))
                total = cls._safe_int(gem.get("total_token_count")) or (inp + out + reasoning)
                if inp > 0 or out > 0 or total > 0:
                    return ExtractedTokenUsage(
                        input_tokens=inp,
                        output_tokens=out,
                        cached_input_tokens=cached,
                        reasoning_tokens=reasoning,
                        total_tokens=total,
                        is_estimated=False,
                    )

        token_usage = resp_meta.get("token_usage") or resp_meta.get("usage")
        if isinstance(token_usage, Mapping):
            inp = cls._safe_int(
                token_usage.get("prompt_tokens") or token_usage.get("input_tokens")
            )
            out = cls._safe_int(
                token_usage.get("completion_tokens") or token_usage.get("output_tokens")
            )
            total = cls._safe_int(token_usage.get("total_tokens")) or (inp + out)

            cached = cls._safe_int(token_usage.get("prompt_cache_hit_tokens"))
            prompt_details = token_usage.get("prompt_tokens_details")
            if isinstance(prompt_details, Mapping):
                cached = max(cached, cls._safe_int(prompt_details.get("cached_tokens")))

            completion_details = token_usage.get("completion_tokens_details")
            reasoning = (
                cls._safe_int(completion_details.get("reasoning_tokens"))
                if isinstance(completion_details, Mapping)
                else 0
            )
            if inp > 0 or out > 0 or total > 0:
                return ExtractedTokenUsage(
                    input_tokens=inp,
                    output_tokens=out,
                    cached_input_tokens=cached,
                    reasoning_tokens=reasoning,
                    total_tokens=total,
                    is_estimated=False,
                )

        return None

    @staticmethod
    def _normalize_disjoint_output(
            provider: str,
            inp: int,
            raw_out: int,
            reasoning: int,
            total: int,
    ) -> tuple[int, int, int]:
        """Split output and reasoning tokens into disjoint buckets without double-counting."""
        if reasoning <= 0:
            return raw_out, 0, total or (inp + raw_out)

        normalized_provider = provider.strip().lower()
        if normalized_provider == "gemini":
            # Gemini reports candidates_token_count and thoughts_token_count separately,
            # unless LangChain folded thoughts into output_tokens so inp + raw_out == total.
            if total > 0 and inp + raw_out == total and raw_out >= reasoning:
                visible_out = raw_out - reasoning
                return visible_out, reasoning, total
            return raw_out, reasoning, total or (inp + raw_out + reasoning)

        # OpenAI-compatible providers include reasoning_tokens inside completion_tokens.
        if raw_out >= reasoning and (total == 0 or inp + raw_out >= total):
            visible_out = raw_out - reasoning
            return visible_out, reasoning, total or (inp + visible_out + reasoning)
        return raw_out, reasoning, total or (inp + raw_out + reasoning)

    @classmethod
    def extract(
            cls,
            provider: str,
            response: Any,
            prompt_text: str = "",
            completion_text: str = "",
    ) -> ExtractedTokenUsage:
        """Extract token & detail counts from LangChain/provider response objects."""
        usage_meta: Any = None
        resp_meta: Any = None
        if isinstance(response, Mapping):
            usage_meta = response.get("usage_metadata")
            resp_meta = response.get("response_metadata")
        elif response is not None:
            try:
                usage_meta = response.usage_metadata
            except AttributeError:
                usage_meta = None
            try:
                resp_meta = response.response_metadata
            except AttributeError:
                resp_meta = None

        lc_usage = cls._from_langchain_usage_metadata(usage_meta)
        meta_usage = cls._from_response_metadata(provider, resp_meta)

        if lc_usage is not None and meta_usage is not None:
            inp = lc_usage.input_tokens or meta_usage.input_tokens
            raw_out = lc_usage.output_tokens or meta_usage.output_tokens
            cached = max(lc_usage.cached_input_tokens, meta_usage.cached_input_tokens)
            reasoning = max(lc_usage.reasoning_tokens, meta_usage.reasoning_tokens)
            total = lc_usage.total_tokens or meta_usage.total_tokens
            visible_out, norm_reasoning, norm_total = cls._normalize_disjoint_output(
                provider=provider,
                inp=inp,
                raw_out=raw_out,
                reasoning=reasoning,
                total=total,
            )
            return ExtractedTokenUsage(
                input_tokens=inp,
                output_tokens=visible_out,
                cached_input_tokens=cached,
                reasoning_tokens=norm_reasoning,
                total_tokens=norm_total,
                is_estimated=False,
            )

        selected = lc_usage if lc_usage is not None else meta_usage
        if selected is not None:
            visible_out, norm_reasoning, norm_total = cls._normalize_disjoint_output(
                provider=provider,
                inp=selected.input_tokens,
                raw_out=selected.output_tokens,
                reasoning=selected.reasoning_tokens,
                total=selected.total_tokens,
            )
            return ExtractedTokenUsage(
                input_tokens=selected.input_tokens,
                output_tokens=visible_out,
                cached_input_tokens=selected.cached_input_tokens,
                reasoning_tokens=norm_reasoning,
                total_tokens=norm_total,
                is_estimated=False,
            )

        return cls.fallback_usage(
            prompt_text=prompt_text,
            completion_text=completion_text,
        )

    @staticmethod
    def merge(usages: list[ExtractedTokenUsage]) -> ExtractedTokenUsage:
        """Aggregate multiple turn-level usage snapshots into one request total."""
        if not usages:
            return ExtractedTokenUsage(is_estimated=True)

        inp = sum(u.input_tokens for u in usages)
        out = sum(u.output_tokens for u in usages)
        cached = sum(u.cached_input_tokens for u in usages)
        reasoning = sum(u.reasoning_tokens for u in usages)
        total = sum(u.total_tokens for u in usages) or (inp + out + reasoning)
        is_est = any(u.is_estimated for u in usages)
        return ExtractedTokenUsage(
            input_tokens=inp,
            output_tokens=out,
            cached_input_tokens=cached,
            reasoning_tokens=reasoning,
            total_tokens=total,
            is_estimated=is_est,
        )
