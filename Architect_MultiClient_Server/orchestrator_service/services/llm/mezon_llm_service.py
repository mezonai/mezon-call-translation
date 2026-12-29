from typing import TypeVar

from openai import AsyncOpenAI
from pydantic import BaseModel

from orchestrator_service.config.application_config import LLMConfig
from orchestrator_service.services.llm.base_llm_service import BaseLLMService
from orchestrator_service.utils.llm_utils import extract_json_from_llm
from orchestrator_service.utils.logger import get_logger

logger = get_logger(__name__)
T = TypeVar("T", bound=BaseModel)


class MezonLLMService(BaseLLMService):
    def __init__(self, config: LLMConfig):
        super().__init__(config)
        clean_url = config.base_url.replace("/chat/completions", "").rstrip("/") if config.base_url else ""
        self.client = AsyncOpenAI(
            base_url=clean_url or None,
            api_key=config.api_key,
            default_headers={"User-Agent": "Mezon-Orchestrator/1.0"}
        )

    async def generate(
        self,
        prompt: str,
        response_model: type[T],
        model: str,
        temperature: float,
        top_p: float,
        timeout: int,
        room_id: str | None = None,
    ) -> T:
        room_tag = f"[Room: {room_id}] " if room_id else ""
        response = await self.client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": prompt}],
            temperature=temperature,
            top_p=top_p,
            timeout=timeout,
            response_format={"type": "json_object"},
        )
        if not response.choices:
            logger.warning(
                f"{room_tag}Mezon LLM returned empty choices: model={model}, "
                f"usage={getattr(response, 'usage', None)}, prompt_chars={len(prompt)}"
            )
            raise ValueError("Empty response choices from Mezon LLM")

        choice = response.choices[0]
        finish_reason = getattr(choice, "finish_reason", None)
        refusal = getattr(choice.message, "refusal", None)
        usage = getattr(response, "usage", None)
        raw_text = choice.message.content

        if not raw_text:
            logger.warning(
                f"{room_tag}Empty response text from Mezon LLM: model={model}, finish_reason={finish_reason}, "
                f"refusal={refusal}, usage={usage}, prompt_chars={len(prompt)}"
            )
            raise ValueError("Empty response text from Mezon LLM")

        if finish_reason == "length":
            logger.warning(
                f"{room_tag}Mezon LLM response truncated (finish_reason=length): model={model}, "
                f"usage={usage}, prompt_chars={len(prompt)}, response_chars={len(raw_text)}"
            )

        parsed_json = extract_json_from_llm(raw_text, room_id=room_id)
        return response_model.model_validate(parsed_json)
