from __future__ import annotations

from langchain_core.messages import AIMessage

from src.entities.llm_token_budget import ExtractedTokenUsage
from src.llm.provider_usage_mapper import ProviderUsageMapper


class TestProviderUsageMapper:
    """Unit tests for ProviderUsageMapper across all supported LLM providers."""

    def test_extracts_langchain_usage_metadata_with_cached_and_reasoning(self) -> None:
        msg = AIMessage(
            content="done",
            usage_metadata={
                "input_tokens": 1200,
                "output_tokens": 350,
                "total_tokens": 1550,
                "input_token_details": {"cache_read": 400},
                "output_token_details": {"reasoning": 120},
            },
        )

        usage = ProviderUsageMapper.extract("deepseek", msg)

        assert usage.input_tokens == 1200
        # OpenAI-compatible output_tokens (350) includes reasoning (120) -> disjoint 230 + 120
        assert usage.output_tokens == 230
        assert usage.cached_input_tokens == 400
        assert usage.reasoning_tokens == 120
        assert usage.total_tokens == 1550
        assert usage.is_estimated is False

    def test_extracts_openai_compatible_groq_and_deepseek_response_metadata(self) -> None:
        msg = AIMessage(
            content="ok",
            response_metadata={
                "token_usage": {
                    "prompt_tokens": 800,
                    "completion_tokens": 200,
                    "total_tokens": 1000,
                    "prompt_tokens_details": {"cached_tokens": 150},
                    "completion_tokens_details": {"reasoning_tokens": 50},
                }
            },
        )

        usage = ProviderUsageMapper.extract("groq", msg)

        assert usage.input_tokens == 800
        # Groq completion_tokens (200) includes reasoning_tokens (50) -> disjoint 150 + 50
        assert usage.output_tokens == 150
        assert usage.cached_input_tokens == 150
        assert usage.reasoning_tokens == 50
        assert usage.total_tokens == 1000
        assert usage.is_estimated is False

    def test_extracts_gemini_response_metadata(self) -> None:
        msg = AIMessage(
            content="gemini reply",
            response_metadata={
                "usage_metadata": {
                    "prompt_token_count": 500,
                    "candidates_token_count": 125,
                    "cached_content_token_count": 100,
                    "thoughts_token_count": 75,
                    "total_token_count": 700,
                }
            },
        )

        usage = ProviderUsageMapper.extract("gemini", msg)

        assert usage.input_tokens == 500
        assert usage.output_tokens == 125
        assert usage.cached_input_tokens == 100
        assert usage.reasoning_tokens == 75
        assert usage.total_tokens == 700
        assert usage.is_estimated is False

    def test_extracts_ollama_response_metadata(self) -> None:
        msg = AIMessage(
            content="local reply",
            response_metadata={
                "prompt_eval_count": 320,
                "eval_count": 88,
            },
        )

        usage = ProviderUsageMapper.extract("ollama", msg)

        assert usage.input_tokens == 320
        assert usage.output_tokens == 88
        assert usage.total_tokens == 408
        assert usage.is_estimated is False

    def test_falls_back_to_character_estimate_when_metadata_missing(self) -> None:
        msg = AIMessage(content="abcdefgh")

        usage = ProviderUsageMapper.extract(
            "opencode",
            msg,
            prompt_text="123456789012",
            completion_text="abcdefgh",
        )

        assert usage.input_tokens == 3
        assert usage.output_tokens == 2
        assert usage.total_tokens == 5
        assert usage.is_estimated is True

    def test_merges_multiple_turns_preserving_estimated_flag(self) -> None:
        turn_1 = ExtractedTokenUsage(
            input_tokens=100,
            output_tokens=40,
            cached_input_tokens=20,
            total_tokens=140,
            is_estimated=False,
        )
        turn_2 = ExtractedTokenUsage(
            input_tokens=150,
            output_tokens=60,
            reasoning_tokens=15,
            total_tokens=210,
            is_estimated=True,
        )

        merged = ProviderUsageMapper.merge([turn_1, turn_2])

        assert merged.input_tokens == 250
        assert merged.output_tokens == 100
        assert merged.cached_input_tokens == 20
        assert merged.reasoning_tokens == 15
        assert merged.total_tokens == 350
        assert merged.is_estimated is True

    def test_merged_langchain_and_response_metadata_does_not_double_count_reasoning(self) -> None:
        msg = AIMessage(
            content="done",
            usage_metadata={
                "input_tokens": 100,
                "output_tokens": 80,
                "total_tokens": 180,
            },
            response_metadata={
                "token_usage": {
                    "prompt_tokens": 100,
                    "completion_tokens": 80,
                    "total_tokens": 180,
                    "completion_tokens_details": {"reasoning_tokens": 30},
                }
            },
        )

        usage = ProviderUsageMapper.extract("deepseek", msg)

        assert usage.input_tokens == 100
        assert usage.output_tokens == 50
        assert usage.reasoning_tokens == 30
        assert usage.total_tokens == 180
