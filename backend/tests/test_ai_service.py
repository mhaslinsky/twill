import base64
from io import BytesIO
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from PIL import Image

from app.services.ai_service import (
    DESCRIPTION_LANGUAGES,
    AIResponseTruncatedError,
    AIService,
)
from app.utils.locale import SUPPORTED_LOCALES

FAKE_REQUEST = httpx.Request("POST", "http://ai-endpoint.test/chat/completions")


def _mock_response(json_data: dict, status_code: int = 200) -> httpx.Response:
    return httpx.Response(status_code, json=json_data, request=FAKE_REQUEST)


async def _complete(service: AIService, path: str) -> str:
    if path == "text":
        return await service.generate_text("suggest an outfit")
    content, error, _ = await service._call_with_fallback(
        [{"role": "user", "content": "tag this"}], "tags"
    )
    if error is not None:
        raise error
    return content


class TestPreprocessImage:
    def _sent(self, path) -> Image.Image:
        return Image.open(BytesIO(base64.b64decode(AIService()._preprocess_image(path))))

    @pytest.mark.parametrize("size", [100, 1000])
    def test_a_cut_away_background_is_sent_white(self, tmp_path, size):
        cutout = Image.new("RGBA", (size, size), (220, 0, 0, 0))
        edge = size * 3 // 10
        cutout.paste((0, 0, 220, 255), (edge, edge, size - edge, size - edge))
        cutout.save(tmp_path / "piece.png")

        sent = self._sent(tmp_path / "piece.png")

        middle = sent.width // 2
        assert min(sent.getpixel((5, 5))) > 245
        assert sent.getpixel((middle, middle))[2] > 200
        assert sent.getpixel((middle, middle))[0] < 20

    @pytest.mark.parametrize(("mode", "name"), [("RGB", "photo.jpg"), ("RGBA", "photo.png")])
    def test_a_turned_photo_is_sent_upright(self, tmp_path, mode, name):
        exif = Image.Exif()
        exif[0x0112] = 6
        photo = Image.new(mode, (100, 50), "blue")
        photo.paste("red", (0, 0, 50, 50))
        photo.save(tmp_path / name, exif=exif)

        sent = self._sent(tmp_path / name)

        assert sent.size == (50, 100)
        assert sent.getpixel((25, 20))[0] > 200 and sent.getpixel((25, 80))[2] > 200


class TestLocalizedDescription:
    @pytest.mark.parametrize(
        ("locale", "language"),
        [
            ("en", "English"),
            ("zh-CN", "Simplified Chinese"),
            ("zh-TW", "Traditional Chinese"),
            ("ko", "Korean"),
            ("ja", "Japanese"),
            ("fr", "French"),
            ("de", "German"),
            ("it", "Italian"),
            ("unexpected", "English"),
        ],
    )
    @pytest.mark.asyncio
    async def test_only_description_prompt_uses_locale(self, locale, language):
        service = AIService()
        call = AsyncMock(
            side_effect=[
                (
                    None if locale == "unexpected" else '{"type": "shirt", "material": "cotton"}',
                    None,
                    None,
                ),
                ("A shirt", None, None),
            ]
        )
        with (
            patch.object(service, "_preprocess_image", return_value="image-data"),
            patch.object(service, "_call_with_fallback", call),
        ):
            tags = await service.analyze_image("unused.jpg", locale=locale)

        tagging_messages = call.call_args_list[0].args[0]
        description_messages = call.call_args_list[1].args[0]
        assert language in description_messages[0]["content"]
        assert "{language}" not in description_messages[0]["content"]
        assert language not in tagging_messages[0]["content"]
        if locale != "unexpected":
            assert tags.type == "shirt"
            assert tags.material == "cotton"
        assert tags.description == "A shirt"
        assert set(DESCRIPTION_LANGUAGES) == set(SUPPORTED_LOCALES)
        if locale == "unexpected":
            assert "in English" in description_messages[0]["content"]

    @pytest.mark.parametrize(
        ("reply", "expected"),
        [
            ('"A navy shirt"', "A navy shirt"),
            ("“Eine blaue Bluse”", "Eine blaue Bluse"),
            ("「紺色のシャツ」", "紺色のシャツ"),
            ("『藍色襯衫』", "藍色襯衫"),
            ("« Chemise bleue »", "Chemise bleue"),
            ('Un "trench" beige', 'Un "trench" beige'),
            ('"Levi\'s" jeans in "indigo"', '"Levi\'s" jeans in "indigo"'),
            ("「ユニクロ」のシャツ、色は「紺」", "「ユニクロ」のシャツ、色は「紺」"),
        ],
        ids=[
            "ascii",
            "curly",
            "kagikakko",
            "double-kagikakko",
            "guillemets",
            "inner-quotes",
            "two-quoted-spans",
            "two-kagikakko-spans",
        ],
    )
    @pytest.mark.asyncio
    async def test_description_loses_wrapping_quotes_of_any_script(self, reply, expected):
        service = AIService()
        call = AsyncMock(side_effect=[(None, None, None), (reply, None, None)])
        with (
            patch.object(service, "_preprocess_image", return_value="image-data"),
            patch.object(service, "_call_with_fallback", call),
        ):
            tags = await service.analyze_image("unused.jpg", locale="en")

        assert tags.description == expected


class TestTagParsing:
    """Tests for AI response parsing."""

    def test_parse_valid_json(self):
        """Test parsing valid JSON response."""
        service = AIService()
        response = """
        {
            "type": "shirt",
            "primary_color": "blue",
            "colors": ["blue", "white"],
            "pattern": "striped",
            "material": "cotton",
            "formality": "casual",
            "confidence": 0.85
        }
        """
        tags = service._parse_tags_from_response(response)
        assert tags.type == "shirt"
        assert tags.primary_color == "blue"
        assert tags.colors == ["blue", "white"]
        assert tags.pattern == "striped"
        assert tags.material == "cotton"
        # Confidence is now computed by compute_tag_completeness (not AI self-reported)
        # type(0.25) + primary_color(0.20) + pattern(0.15) + formality(0.15) + material(0.10) + colors(0.05) = 0.90
        assert tags.confidence == 0.9
        partial = service._parse_tags_from_response('{"type": "shirt", "confidence": 1.5}')
        assert partial.confidence == 0.25

    def test_parse_json_in_markdown(self):
        """Test parsing JSON wrapped in markdown code block."""
        service = AIService()
        response = """
        Here's the analysis:
        ```json
        {
            "type": "pants",
            "primary_color": "black",
            "colors": ["black"],
            "material": "denim",
            "confidence": 0.9
        }
        ```
        """
        tags = service._parse_tags_from_response(response)
        assert tags.type == "pants"
        assert tags.primary_color == "black"
        assert tags.material == "denim"

    @pytest.mark.parametrize(
        ("response", "expected_type", "unrecognized"),
        [
            ('{"type": " Culottes ", "primary_color": "black"}', "unknown", "culottes"),
            ('{"type": " Tights ", "primary_color": "black"}', "tights", None),
            ('{"primary_color": "black"}', "unknown", None),
            ('{"type": "socks"}', None, None),
        ],
        ids=["unsupported", "normalized", "missing", "known"],
    )
    def test_type_and_unrecognized_type(self, response, expected_type, unrecognized):
        service = AIService()
        tags = service._parse_tags_from_response(response)
        if expected_type is not None:
            assert tags.type == expected_type
        assert tags.unrecognized_type == unrecognized

    @pytest.mark.parametrize(
        ("response", "primary", "colors"),
        [
            (
                '{"type":"shirt","primary_color":"chartreuse","colors":["blue","invalid_color","black"]}',
                None,
                ["blue", "black"],
            ),
            ('{"type":"shirt","primary_color":"grey"}', "gray", None),
            (
                '{"type":"belt","primary_color":"gold","colors":["gold","silver"]}',
                "gold",
                ["gold", "silver"],
            ),
        ],
        ids=["invalid", "grey", "metallic"],
    )
    def test_parse_colors(self, response, primary, colors):
        service = AIService()
        tags = service._parse_tags_from_response(response)
        assert tags.primary_color == primary
        if colors is not None:
            assert tags.colors == colors

    def test_frontend_only_names_normalise_to_stored_colors(self):
        service = AIService()
        tags = service._parse_tags_from_response(
            '{"type": "pants", "primary_color": "Charcoal", '
            '"colors": ["charcoal", "gray", "khaki", "teal", "army green", "light-blue"]}'
        )
        assert tags.primary_color == "gray"
        assert tags.colors == ["gray", "tan", "blue", "olive", "light-blue"]

    def test_parse_invalid_json(self):
        """Test parsing completely invalid response."""
        service = AIService()
        response = "This is not JSON at all, just some random text."
        tags = service._parse_tags_from_response(response)
        assert tags.type == "unknown"
        assert tags.raw_response == response

    @pytest.mark.parametrize(
        ("response", "expected"),
        [
            ('{"type":"blazer","formality":"business-casual"}', {"formality": "business-casual"}),
            ('{"type":"shirt","formality":"ultra-super-formal"}', {"formality": None}),
            (
                '{"type":"suit","formality":"very-formal","material":"shearling"}',
                {"type": "suit", "formality": "very-formal"},
            ),
        ],
        ids=["valid", "invalid", "formal"],
    )
    def test_parse_formality(self, response, expected):
        service = AIService()
        tags = service._parse_tags_from_response(response)
        assert {name: getattr(tags, name) for name in expected} == expected

    @pytest.mark.parametrize(
        ("response", "material"),
        [
            ('{"type":"suit","formality":"very-formal","material":"shearling"}', "shearling"),
            ('{"type":"jacket","material":"down"}', "down"),
        ],
    )
    def test_parse_material(self, response, material):
        tags = AIService()._parse_tags_from_response(response)
        assert tags.material == material


class TestGenerateTextTruncatedResponse:
    """Regression tests for issue #139: reasoning-capable models (e.g. Qwen3 via

    LM Studio) can exhaust the entire completion token budget on their
    ``reasoning_content`` chain-of-thought, leaving ``message.content`` empty with
    ``finish_reason == "length"``. That used to surface as an opaque "Could not parse
    AI response as JSON: " error, further masked upstream as a generic "AI service is
    not available" message. It should now raise AIResponseTruncatedError with the real
    cause, every retry attempt, so callers can tell the user what actually happened.
    """

    @staticmethod
    def _truncated_reasoning_response() -> dict:
        # Mirrors the exact shape reported in the issue's attached LM Studio /
        # backend logs: assistant content is empty, the model's chain-of-thought
        # landed in reasoning_content instead, and finish_reason is "length".
        return {
            "id": "chatcmpl-j0ue2a2xp0kziw0f8gof",
            "object": "chat.completion",
            "model": "qwen/qwen3.5-9b",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "reasoning_content": "The user wants me to create 3 outfits...",
                        "tool_calls": [],
                    },
                    "finish_reason": "length",
                }
            ],
            "usage": {"prompt_tokens": 3417, "completion_tokens": 4775, "total_tokens": 8192},
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize("missing", [False, True], ids=["empty", "missing"])
    async def test_empty_content_with_reasoning_raises_truncated_error(self, missing):
        service = AIService()
        payload = self._truncated_reasoning_response()
        if missing:
            del payload["choices"][0]["message"]["content"]
        mock_response = _mock_response(payload)

        with patch("httpx.AsyncClient.post", return_value=mock_response) as mock_post:
            with pytest.raises(AIResponseTruncatedError) as exc_info:
                await service.generate_text("suggest an outfit")

        message = str(exc_info.value)
        assert "reasoning" in message
        assert "AI_MAX_TOKENS" in message
        # Reasoning effort is already at its floor, so the cutoff repeats and is not retried.
        assert mock_post.call_count == 1

    @pytest.mark.asyncio
    async def test_normal_response_is_unaffected(self):
        service = AIService()
        payload = self._truncated_reasoning_response()
        payload["choices"][0]["message"]["content"] = '{"outfits": []}'
        payload["choices"][0]["message"]["reasoning_content"] = ""
        payload["choices"][0]["finish_reason"] = "stop"
        mock_response = _mock_response(payload)

        with patch("httpx.AsyncClient.post", return_value=mock_response):
            content = await service.generate_text("suggest an outfit")

        assert content == '{"outfits": []}'


class TestGenerateTextErrorEnvelope:
    """HTTP 200 provider error envelopes must use normal retry/fallback handling."""

    @staticmethod
    def _success_response() -> httpx.Response:
        return _mock_response(
            {
                "model": "text-model",
                "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            }
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("recovers", [True, False])
    async def test_generate_text_retries_after_200_error_envelope(self, recovers):
        service = AIService()
        if not recovers:
            service.settings = service.settings.model_copy(update={"ai_max_retries": 1})
        error_envelope = _mock_response({"error": {"message": "The operation was aborted"}})
        responses = [error_envelope, self._success_response()] if recovers else [error_envelope]
        with patch("httpx.AsyncClient.post", side_effect=responses) as mock_post:
            if recovers:
                assert await service.generate_text("suggest an outfit") == "ok"
                assert mock_post.call_count == 2
            else:
                with pytest.raises(RuntimeError, match="The operation was aborted"):
                    await service.generate_text("suggest an outfit")


class TestEmptyCompletion:
    """A blank vision completion read as success left analyze_image storing an "unknown"
    item with no error to raise, so both paths must treat it as a failed attempt."""

    @staticmethod
    def _empty_vision_response() -> dict:
        return {
            "model": "vision-model",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": ""},
                    "finish_reason": "length",
                }
            ],
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("first_endpoint", "retryable"),
        [("unreachable", True), ("cut-off", False)],
    )
    async def test_cutoff_is_retryable_unless_every_endpoint_cut_off(
        self, first_endpoint, retryable
    ):
        service = AIService(endpoints=[{"url": "http://custom:11434/v1", "name": "custom"}])
        service.settings = service.settings.model_copy(update={"ai_max_retries": 1})
        first = (
            httpx.ConnectError("custom down")
            if first_endpoint == "unreachable"
            else _mock_response(self._empty_vision_response())
        )

        with patch(
            "httpx.AsyncClient.post",
            side_effect=[first, _mock_response(self._empty_vision_response())],
        ):
            _, error, _ = await service._call_with_fallback(
                [{"role": "user", "content": "tag this"}], "tags"
            )

        assert isinstance(error, AIResponseTruncatedError)
        assert error.retryable is retryable

    @pytest.mark.asyncio
    @pytest.mark.parametrize("path", ["vision", "text"])
    @pytest.mark.parametrize(("finish_reason", "expected_calls"), [("length", 1), ("stop", 3)])
    async def test_only_an_empty_completion_that_can_change_is_retried(
        self, path, finish_reason, expected_calls
    ):
        service = AIService()
        service.settings = service.settings.model_copy(update={"ai_max_retries": 3})
        payload = self._empty_vision_response()
        payload["choices"][0]["finish_reason"] = finish_reason

        with (
            patch("httpx.AsyncClient.post", return_value=_mock_response(payload)) as mock_post,
            patch("app.services.ai_service.asyncio.sleep"),
        ):
            with pytest.raises(AIResponseTruncatedError) as exc_info:
                await _complete(service, path)

        assert mock_post.call_count == expected_calls
        assert exc_info.value.retryable is (finish_reason != "length")

    def _analyze_responses(self, tags_content: str, description: str | int) -> list:
        tags_payload = self._empty_vision_response()
        tags_payload["choices"][0]["message"]["content"] = tags_content
        if isinstance(description, int):
            return [
                _mock_response(tags_payload),
                _mock_response({"error": "upstream down"}, status_code=description),
            ]
        description_payload = self._empty_vision_response()
        description_payload["choices"][0]["message"]["content"] = description
        description_payload["choices"][0]["finish_reason"] = "stop" if description else "length"
        return [_mock_response(tags_payload), _mock_response(description_payload)]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("max_retries", "tags_content", "description", "expected_error", "message", "retryable"),
        [
            (1, "", "", AIResponseTruncatedError, "empty response", False),
            (1, "", 503, AIResponseTruncatedError, "empty response", True),
            (1, "I cannot identify this garment.", 500, RuntimeError, "no usable tags", True),
            (1, "{}", '""', RuntimeError, "empty description reply", True),
            (0, "", "", RuntimeError, "nothing usable", True),
        ],
        ids=[
            "empty-completions",
            "cut-tags-transient-description",
            "unparseable-tags",
            "empty-json-empty-description",
            "no-attempts",
        ],
    )
    async def test_analyze_image_raises_when_neither_pass_returns_anything_usable(
        self, max_retries, tags_content, description, expected_error, message, retryable
    ):
        service = AIService()
        service.settings = service.settings.model_copy(update={"ai_max_retries": max_retries})

        with (
            patch(
                "httpx.AsyncClient.post",
                side_effect=self._analyze_responses(tags_content, description),
            ),
            patch.object(AIService, "_preprocess_image", return_value="base64data"),
        ):
            with pytest.raises(expected_error, match=message) as exc_info:
                await service.analyze_image("/fake/image.jpg", locale="en")

        assert type(exc_info.value) is expected_error
        assert getattr(exc_info.value, "retryable", True) is retryable

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("tags_content", "description", "expected"),
        [
            ('{"type": "kimono"}', 500, {"unrecognized_type": "kimono"}),
            ('{"subtype": "maxi"}', 500, {"subtype": "maxi"}),
            ("", "A navy jumpsuit", {"description": "A navy jumpsuit"}),
        ],
        ids=["unsupported-type-only", "subtype-only", "description-only"],
    )
    async def test_analyze_image_keeps_a_partial_result(self, tags_content, description, expected):
        service = AIService()
        service.settings = service.settings.model_copy(update={"ai_max_retries": 1})

        with (
            patch(
                "httpx.AsyncClient.post",
                side_effect=self._analyze_responses(tags_content, description),
            ),
            patch.object(AIService, "_preprocess_image", return_value="base64data"),
        ):
            tags = await service.analyze_image("/fake/image.jpg", locale="en")

        assert tags.type == "unknown"
        for field, value in expected.items():
            assert getattr(tags, field) == value


class TestLogprobsRejection:
    """Regression tests for issue #143: providers like Gemini reject the

    logprobs/top_logprobs request params with a 400, which used to burn every
    retry attempt and leave tags empty (while the separate, logprobs-free
    description call succeeded silently, giving no indication of the failure).
    """

    _TAGS_CONTENT = '{"type": "shirt", "primary_color": "blue", "colors": ["blue"]}'

    @staticmethod
    def _success_response(content: str) -> httpx.Response:
        return _mock_response(
            {
                "model": "gemini-2.0-flash",
                "choices": [{"message": {"content": content}}],
            }
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [400, 200], ids=["http-error", "error-envelope"])
    async def test_retries_without_logprobs_after_rejection(self, status):
        service = AIService()
        # One attempt: dropping logprobs must not spend the retry budget.
        service.settings = service.settings.model_copy(update={"ai_max_retries": 1})
        rejected = _mock_response(
            {"error": {"message": 'Unknown name "logprobs": Cannot find field.'}}, status
        )
        responses = [rejected, self._success_response(self._TAGS_CONTENT)]

        with patch("httpx.AsyncClient.post", side_effect=responses) as mock_post:
            content, err, logprobs_content = await service._call_with_fallback(
                [{"role": "user", "content": "tag this"}], "tags", request_logprobs=True
            )

        assert err is None
        assert content == self._TAGS_CONTENT
        assert logprobs_content is None
        assert mock_post.call_count == 2
        first_body = mock_post.call_args_list[0].kwargs["json"]
        second_body = mock_post.call_args_list[1].kwargs["json"]
        assert first_body["logprobs"] is True
        assert "logprobs" not in second_body
        assert "top_logprobs" not in second_body

    @pytest.mark.asyncio
    async def test_repeated_200_error_envelope_returns_controlled_error(self):
        service = AIService()
        service.settings = service.settings.model_copy(update={"ai_max_retries": 1})
        error_envelope = _mock_response({"error": {"message": "The operation was aborted"}})

        with patch("httpx.AsyncClient.post", return_value=error_envelope) as mock_post:
            content, err, logprobs_content = await service._call_with_fallback(
                [{"role": "user", "content": "tag this"}], "tags", request_logprobs=True
            )

        assert content is None
        assert isinstance(err, RuntimeError)
        assert "The operation was aborted" in str(err)
        assert logprobs_content is None
        assert mock_post.call_count == 1

    @pytest.mark.asyncio
    async def test_transient_200_error_envelope_keeps_logprobs_and_backs_off(self):
        # An overloaded provider says nothing about logprobs, so dropping them would cost
        # the item its logprobs confidence and hammer the endpoint with no backoff.
        service = AIService()
        service.settings = service.settings.model_copy(update={"ai_max_retries": 2})
        error_envelope = _mock_response({"error": {"message": "Model is overloaded"}})
        logprobs = [{"token": "shirt", "logprob": -0.1}]
        success = _mock_response(
            {
                "model": "gemini-2.0-flash",
                "choices": [
                    {"message": {"content": self._TAGS_CONTENT}, "logprobs": {"content": logprobs}}
                ],
            }
        )

        with (
            patch("httpx.AsyncClient.post", side_effect=[error_envelope, success]) as mock_post,
            patch("app.services.ai_service.asyncio.sleep") as mock_sleep,
        ):
            content, err, logprobs_content = await service._call_with_fallback(
                [{"role": "user", "content": "tag this"}], "tags", request_logprobs=True
            )

        assert err is None
        assert content == self._TAGS_CONTENT
        assert logprobs_content == logprobs
        assert mock_post.call_args_list[1].kwargs["json"]["logprobs"] is True
        mock_sleep.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_unrelated_400_is_not_treated_as_logprobs_rejection(self):
        service = AIService()
        service.settings = service.settings.model_copy(update={"ai_max_retries": 1})
        unrelated_400 = _mock_response({"error": {"message": "invalid model"}}, status_code=400)

        with patch("httpx.AsyncClient.post", return_value=unrelated_400) as mock_post:
            content, err, _ = await service._call_with_fallback(
                [{"role": "user", "content": "tag this"}], "tags", request_logprobs=True
            )

        assert content is None
        assert err is not None
        assert mock_post.call_count == 1


class TestReasoningEffort:
    """Tests for reasoning_effort configuration, rejection handling, and recovery."""

    @staticmethod
    def _success_response(content: str = '{"outfits": []}') -> httpx.Response:
        return _mock_response(
            {
                "model": "gemma4:12b",
                "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            }
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("error", "status"),
        [
            (
                {
                    "message": "Unsupported parameter: 'reasoning_effort' is not supported with this model."
                },
                400,
            ),
            ({"message": "Unsupported parameter: 'reasoning_effort'"}, 200),
            ('invalid think value: "none" (must be "high", "medium", "low", true, or false)', 400),
        ],
        ids=["http-error", "error-envelope", "ollama"],
    )
    async def test_generate_text_retries_without_reasoning_effort_after_rejection(
        self, error, status
    ):
        service = AIService()
        responses = [_mock_response({"error": error}, status), self._success_response()]

        with patch("httpx.AsyncClient.post", side_effect=responses) as mock_post:
            content = await service.generate_text("suggest an outfit")

        assert content == '{"outfits": []}'
        assert mock_post.call_count == 2
        first_body = mock_post.call_args_list[0].kwargs["json"]
        second_body = mock_post.call_args_list[1].kwargs["json"]
        assert first_body.get("reasoning_effort") == "none"
        assert "reasoning_effort" not in second_body

    @pytest.mark.asyncio
    async def test_vision_retries_without_reasoning_effort_after_200_error_envelope(self):
        service = AIService()
        service.settings = service.settings.model_copy(update={"ai_max_retries": 1})
        rejected = _mock_response(
            {"error": {"message": "Unsupported parameter: 'reasoning_effort'"}}
        )
        with patch(
            "httpx.AsyncClient.post", side_effect=[rejected, self._success_response("tags")]
        ) as mock_post:
            content, err, _ = await service._call_with_fallback(
                [{"role": "user", "content": "tag this"}], "tags"
            )

        assert err is None
        assert content == "tags"
        assert "reasoning_effort" not in mock_post.call_args_list[1].kwargs["json"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("path", ["vision", "text"])
    async def test_truncation_recovers_by_retrying_with_none(self, path):
        service = AIService()
        service.settings = service.settings.model_copy(update={"ai_reasoning_effort": "high"})
        truncated = _mock_response(
            {
                "id": "chatcmpl-123",
                "model": "gemma4:12b",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "reasoning": "Thinking consumed all tokens...",
                        },
                        "finish_reason": "length",
                    }
                ],
            }
        )
        success = self._success_response('{"outfits": [{"items": [1, 2]}]}')

        with patch("httpx.AsyncClient.post", side_effect=[truncated, success]) as mock_post:
            result = await _complete(service, path)

        assert "items" in result
        assert mock_post.call_count == 2
        # First call had reasoning_effort="high"
        assert mock_post.call_args_list[0].kwargs["json"].get("reasoning_effort") == "high"
        # Recovered call switched to reasoning_effort="none"
        assert mock_post.call_args_list[1].kwargs["json"].get("reasoning_effort") == "none"
