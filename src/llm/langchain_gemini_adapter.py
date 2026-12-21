from __future__ import annotations

import re
from typing import Optional

from langchain_google_genai import ChatGoogleGenerativeAI

from src.core.interfaces.llm_adapter import LlmAdapter
from src.llm.base_langchain_adapter import BaseLangChainAdapter

_GEMINI_VERSION_PATTERN = re.compile(r"^(?:models/)?gemini-(\d+)(?:\.(\d+))?")
_UNSET = object()


class LangChainGeminiAdapter(BaseLangChainAdapter, LlmAdapter):
    # pylint: disable=too-many-arguments,too-many-positional-arguments
    def __init__(
            self,
            model_name: str,
            api_key: str,
            temperature: float = 0.0,
            timeout: float | None = None,
            base_url: Optional[str] = None,
            max_turns: int = 5,
            system_prompt: str | None = None,
            max_retries: int = 2,
            max_tokens: Optional[int] = None,
            thinking_budget: int | None | object = _UNSET,
    ):
        super().__init__(
            max_turns=max_turns,
            system_prompt=system_prompt,
            provider_name="gemini",
        )
        request_timeout = self.DEFAULT_TIMEOUT if timeout is None else timeout
        resolved_thinking_budget = (
            self._default_thinking_budget(model_name)
            if thinking_budget is _UNSET
            else thinking_budget
        )
        self._model = ChatGoogleGenerativeAI(
            model=model_name,
            google_api_key=api_key,
            base_url=base_url,
            temperature=temperature,
            timeout=request_timeout,
            max_retries=max_retries,
            max_output_tokens=max_tokens,
            thinking_budget=resolved_thinking_budget,
        )
        self._bound_model = self._model

    @staticmethod
    def _default_thinking_budget(model_name: str) -> Optional[int]:
        match = _GEMINI_VERSION_PATTERN.match(model_name.strip().lower())
        if match:
            major = int(match.group(1))
            minor = int(match.group(2) or 0)
            if (major, minor) >= (3, 5):
                return None
        return 0
