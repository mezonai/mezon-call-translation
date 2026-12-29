"""Unit tests for transcript correction chunking/adaptive split, LLM empty-response diagnostics,
extract_json_from_llm wrapper stripping, and build_overall_context_prompt.
"""

import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from pydantic import BaseModel, ValidationError

from orchestrator_service.config.application_config import LLMConfig
from orchestrator_service.models.transcript_models import CorrectedEntry, TranscriptCorrectionResult
from orchestrator_service.services.llm.gemini_llm_service import GeminiLLMService
from orchestrator_service.services.llm.mezon_llm_service import MezonLLMService
from orchestrator_service.services.llm.prompt import build_overall_context_prompt
from orchestrator_service.services.transcript_correction_service import TranscriptCorrectionService
from orchestrator_service.utils.llm_utils import extract_json_from_llm

LLM_UTILS_MODULE = "orchestrator_service.utils.llm_utils"
MEZON_MODULE = "orchestrator_service.services.llm.mezon_llm_service"
GEMINI_MODULE = "orchestrator_service.services.llm.gemini_llm_service"


class _DummyModel(BaseModel):
    entries: list[str] = []


class ExtractJsonWrapperTest(unittest.TestCase):
    def test_strips_escape_tokens_without_warning(self) -> None:
        raw = '<escape>{\n  "entries": []\n}<escape>'
        with patch(f"{LLM_UTILS_MODULE}.logger") as mock_logger:
            result = extract_json_from_llm(raw, room_id="room-1")
        self.assertEqual(result, {"entries": []})
        mock_logger.warning.assert_not_called()

    def test_strips_closing_escape_tag_without_warning(self) -> None:
        raw = '<escape>{"entries": []}</escape>'
        with patch(f"{LLM_UTILS_MODULE}.logger") as mock_logger:
            result = extract_json_from_llm(raw, room_id="room-1")
        self.assertEqual(result, {"entries": []})
        mock_logger.warning.assert_not_called()

    def test_strips_think_block_without_warning(self) -> None:
        raw = '<think>analyzing transcript...</think>\n{"entries": []}'
        with patch(f"{LLM_UTILS_MODULE}.logger") as mock_logger:
            result = extract_json_from_llm(raw, room_id="room-1")
        self.assertEqual(result, {"entries": []})
        mock_logger.warning.assert_not_called()

    def test_strips_markdown_json_and_plain_fences_without_warning(self) -> None:
        for raw in (
            '```json\n{"entries": []}\n```',
            '```\n{"entries": []}\n```',
        ):
            with patch(f"{LLM_UTILS_MODULE}.logger") as mock_logger:
                result = extract_json_from_llm(raw, room_id="room-1")
            self.assertEqual(result, {"entries": []})
            mock_logger.warning.assert_not_called()

    def test_wrapper_only_raises_empty_error(self) -> None:
        with self.assertRaisesRegex(ValueError, "Empty LLM output"):
            extract_json_from_llm("<escape>   </escape>", room_id="room-1")

    def test_truncated_json_still_raises(self) -> None:
        raw = '{"entries":[{"index":0,"corrected_content":"Đã chờ thầy'
        with patch(f"{LLM_UTILS_MODULE}.logger"):
            with self.assertRaisesRegex(ValueError, "No valid JSON found"):
                extract_json_from_llm(raw, room_id="room-1")


class OverallContextPromptTest(unittest.TestCase):
    def test_no_markdown_fence_and_has_example_output(self) -> None:
        prompt = build_overall_context_prompt('[{"section_index": 1, "context": "Test"}]')
        self.assertNotIn("```json", prompt)
        self.assertIn("# EXAMPLE OUTPUT", prompt)
        self.assertIn('containing the keys "context" and "title"', prompt)
        self.assertIn("Do NOT include schema metadata keys (`properties`, `required`, `type`, `$defs`)", prompt)


class TranscriptCorrectionResultValidationTest(unittest.TestCase):
    def test_empty_entries_list_is_valid(self) -> None:
        result = TranscriptCorrectionResult.model_validate({"entries": []})
        self.assertEqual(result.entries, [])

    def test_missing_entries_key_raises_validation_error(self) -> None:
        for invalid_payload in (
            {},
            {"index": 0, "corrected_content": "a"},
            {"properties": {"entries": [{"index": 0, "corrected_content": "a"}]}},
        ):
            with self.subTest(payload=invalid_payload):
                with self.assertRaises(ValidationError):
                    TranscriptCorrectionResult.model_validate(invalid_payload)


class LLMServiceEmptyResponseTest(unittest.IsolatedAsyncioTestCase):
    async def test_mezon_empty_choices_logs_warning_and_raises(self) -> None:
        svc = MezonLLMService(LLMConfig(api_key="test-key", base_url="https://example.com/v1"))
        svc.client = MagicMock()
        svc.client.chat.completions.create = AsyncMock(
            return_value=SimpleNamespace(choices=[], usage={"total_tokens": 10})
        )

        with patch(f"{MEZON_MODULE}.logger") as mock_logger:
            with self.assertRaisesRegex(ValueError, "Empty response choices"):
                await svc.generate("hello", _DummyModel, "test-model", 0.2, 0.4, 30, room_id="room-1")

        mock_logger.warning.assert_called_once()
        mock_logger.error.assert_not_called()
        msg = mock_logger.warning.call_args.args[0]
        self.assertIn("[Room: room-1]", msg)
        self.assertIn("test-model", msg)

    async def test_mezon_empty_content_logs_diagnostics_and_raises(self) -> None:
        svc = MezonLLMService(LLMConfig(api_key="test-key", base_url="https://example.com/v1"))
        svc.client = MagicMock()
        choice = SimpleNamespace(
            finish_reason="length",
            message=SimpleNamespace(content="", refusal=None),
        )
        svc.client.chat.completions.create = AsyncMock(
            return_value=SimpleNamespace(choices=[choice], usage={"completion_tokens": 8192})
        )

        with patch(f"{MEZON_MODULE}.logger") as mock_logger:
            with self.assertRaisesRegex(ValueError, "Empty response text from Mezon LLM"):
                await svc.generate(
                    "hello prompt", _DummyModel, "gemini-3.8-flash-high", 0.2, 0.4, 30, room_id="room-2"
                )

        mock_logger.warning.assert_called_once()
        mock_logger.error.assert_not_called()
        msg = mock_logger.warning.call_args.args[0]
        self.assertIn("[Room: room-2]", msg)
        self.assertIn("finish_reason=length", msg)
        self.assertIn("prompt_chars=12", msg)

    async def test_mezon_finish_reason_length_with_partial_text_logs_warning(self) -> None:
        svc = MezonLLMService(LLMConfig(api_key="test-key", base_url="https://example.com/v1"))
        svc.client = MagicMock()
        choice = SimpleNamespace(
            finish_reason="length",
            message=SimpleNamespace(content='{"entries": ["ok"]}', refusal=None),
        )
        svc.client.chat.completions.create = AsyncMock(
            return_value=SimpleNamespace(choices=[choice], usage={"completion_tokens": 8192})
        )

        with patch(f"{MEZON_MODULE}.logger") as mock_logger:
            res = await svc.generate(
                "hello", _DummyModel, "gemini-3.8-flash-high", 0.2, 0.4, 30, room_id="room-3"
            )

        self.assertEqual(res.entries, ["ok"])
        mock_logger.warning.assert_called_once()
        self.assertIn("finish_reason=length", mock_logger.warning.call_args.args[0])

    async def test_gemini_empty_string_logs_warning_and_raises(self) -> None:
        svc = object.__new__(GeminiLLMService)
        svc.client = MagicMock()
        svc.client.aio.models.generate_content = AsyncMock(
            return_value=SimpleNamespace(
                text="",
                candidates=[SimpleNamespace(finish_reason="MAX_TOKENS")],
                usage_metadata={"total_token_count": 5000},
            )
        )
        mock_limiter = MagicMock()
        mock_limiter.acquire = AsyncMock()

        with (
            patch(f"{GEMINI_MODULE}.get_rate_limiter", return_value=mock_limiter),
            patch(f"{GEMINI_MODULE}.logger") as mock_logger,
        ):
            with self.assertRaisesRegex(ValueError, "Empty response text from Gemini API"):
                await svc.generate("hello", _DummyModel, "gemma-4-31b-it", 0.2, 0.4, 30, room_id="room-4")

        mock_logger.warning.assert_called_once()
        mock_logger.error.assert_not_called()
        msg = mock_logger.warning.call_args.args[0]
        self.assertIn("[Room: room-4]", msg)
        self.assertIn("MAX_TOKENS", msg)


class TranscriptCorrectionChunkAndSplitTest(unittest.IsolatedAsyncioTestCase):
    def _make_service(
        self,
        chunk_duration_min: int = 15,
        previous_context_min: int = 5,
        max_messages_per_chunk: int = 25,
        max_chunk_chars: int = 4000,
    ) -> TranscriptCorrectionService:
        service = object.__new__(TranscriptCorrectionService)
        service.config = SimpleNamespace(
            chunk_duration_min=chunk_duration_min,
            previous_context_min=previous_context_min,
            max_messages_per_chunk=max_messages_per_chunk,
            max_chunk_chars=max_chunk_chars,
        )
        service.pg_summary_repo = AsyncMock()
        service.pg_summary_repo.flush_correction_progress.return_value = True
        return service

    def test_get_candidate_end_idx_caps_by_message_count(self) -> None:
        svc = self._make_service(max_messages_per_chunk=3, max_chunk_chars=10000)
        messages = [
            {"timestamp": f"14:00:0{i}", "content": "short"}
            for i in range(6)
        ]
        self.assertEqual(svc.get_candidate_end_idx(messages, 0, 15), 3)
        self.assertEqual(svc.get_candidate_end_idx(messages, 3, 15), 6)

    def test_get_candidate_end_idx_caps_by_char_count(self) -> None:
        svc = self._make_service(max_messages_per_chunk=25, max_chunk_chars=100)
        messages = [
            {"timestamp": "14:00:01", "content": "a" * 60},
            {"timestamp": "14:00:02", "content": "b" * 60},
            {"timestamp": "14:00:03", "content": "c" * 30},
        ]
        self.assertEqual(svc.get_candidate_end_idx(messages, 0, 15), 1)
        self.assertEqual(svc.get_candidate_end_idx(messages, 1, 15), 3)

    def test_get_candidate_end_idx_always_advances_for_oversized_single_message(self) -> None:
        svc = self._make_service(max_messages_per_chunk=25, max_chunk_chars=100)
        messages = [
            {"timestamp": "14:00:01", "content": "x" * 500},
            {"timestamp": "14:00:02", "content": "y" * 10},
        ]
        self.assertEqual(svc.get_candidate_end_idx(messages, 0, 15), 1)

    async def test_adaptive_split_recovers_failed_chunk_left_to_right(self) -> None:
        room_id = str(uuid.uuid4())
        svc = self._make_service(max_messages_per_chunk=10, max_chunk_chars=4000)
        messages = [
            {"timestamp": "14:00:01", "content": "raw 0"},
            {"timestamp": "14:00:02", "content": "raw 1"},
            {"timestamp": "14:00:03", "content": "raw 2"},
            {"timestamp": "14:00:04", "content": "raw 3"},
        ]
        summary = SimpleNamespace(messages=messages, correction_progress=None)
        svc.pg_summary_repo.get_summary_by_room_id.return_value = (summary, None)

        call_count = 0

        async def fake_llm(prompt: str, response_model: type[TranscriptCorrectionResult], room_id: str | None = None):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise ValueError("Empty response text from Mezon LLM")
            if call_count == 2:
                return TranscriptCorrectionResult(
                    entries=[CorrectedEntry(index=0, corrected_content="fixed 0")]
                )
            return TranscriptCorrectionResult(
                entries=[CorrectedEntry(index=2, corrected_content="fixed 2")]
            )

        svc._call_llm_with_fallback = AsyncMock(side_effect=fake_llm)

        result = await svc.correct_transcript_for_room(room_id)

        self.assertEqual(call_count, 3)
        self.assertEqual([m["content"] for m in result], ["fixed 0", "raw 1", "fixed 2", "raw 3"])
        flushed_indices = [
            call.args[2]["last_corrected_idx"]
            for call in svc.pg_summary_repo.flush_correction_progress.call_args_list
        ]
        self.assertEqual(flushed_indices, [1, 3, 3])
        self.assertEqual(
            svc.pg_summary_repo.flush_correction_progress.call_args_list[-1].args[2]["status"],
            "completed",
        )

    async def test_adaptive_split_does_not_split_on_timeout_error(self) -> None:
        room_id = str(uuid.uuid4())
        svc = self._make_service()
        messages = [
            {"timestamp": "14:00:01", "content": "raw 0"},
            {"timestamp": "14:00:02", "content": "raw 1"},
        ]
        summary = SimpleNamespace(messages=messages, correction_progress=None)
        svc.pg_summary_repo.get_summary_by_room_id.return_value = (summary, None)
        svc._call_llm_with_fallback = AsyncMock(side_effect=TimeoutError("timed out"))

        with self.assertRaises(TimeoutError):
            await svc.correct_transcript_for_room(room_id)

        self.assertEqual(svc._call_llm_with_fallback.call_count, 1)

    async def test_adaptive_split_stops_at_max_depth(self) -> None:
        room_id = str(uuid.uuid4())
        svc = self._make_service()
        messages = [
            {"timestamp": f"14:00:{i:02d}", "content": f"raw {i}"}
            for i in range(16)
        ]
        summary = SimpleNamespace(messages=messages, correction_progress=None)
        svc.pg_summary_repo.get_summary_by_room_id.return_value = (summary, None)
        svc._call_llm_with_fallback = AsyncMock(side_effect=ValueError("Empty response text from Mezon LLM"))

        with self.assertRaises(ValueError):
            await svc.correct_transcript_for_room(room_id)

        self.assertEqual(svc._call_llm_with_fallback.call_count, 3)


if __name__ == "__main__":
    unittest.main()
