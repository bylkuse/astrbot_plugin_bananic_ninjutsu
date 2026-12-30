import asyncio
import base64
import json

from plugin.domain import ApiRequest, ApiType, ConnectionPreset, GenerationConfig
from plugin.providers.google import GoogleProvider


def response_data(parts):
    return {"candidates": [{"content": {"parts": parts}, "finishReason": "STOP"}]}


class ChunkedContent:
    def __init__(self, chunks):
        self.chunks = chunks

    async def iter_any(self):
        for chunk in self.chunks:
            yield chunk


class FakeResponse:
    status = 200

    def __init__(self, data, chunks=()):
        self.data = data
        self.content = ChunkedContent(chunks)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_value, traceback):
        return False

    async def json(self):
        return self.data


class FakeSession:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.response


def test_unary_hides_thoughts_when_disabled_and_shows_cleanly_when_enabled():
    provider = GoogleProvider(None)
    data = response_data(
        [
            {"thought": True, "text": "内部思考过程xyz"},
            {"thought": "gateway thought", "text": "not ordinary text"},
            {"thought": False, "text": "正常图片说明正文"},
            {"inlineData": {"data": base64.b64encode(b"img").decode("ascii")}},
        ]
    )
    hidden = provider._process_unary_response(data, "gemini-banana-pro", enable_thinking=False)
    assert not hidden.is_err()
    assert hidden.value.text_content == "正常图片说明正文"
    assert "内部思考过程xyz" not in hidden.value.text_content
    assert "True" not in hidden.value.text_content
    assert "[Thinking]" not in hidden.value.text_content
    assert hidden.value.images == [b"img"]
    default = provider._process_unary_response(data, "gemini-banana-pro")
    assert not default.is_err()
    assert default.value.text_content == hidden.value.text_content

    shown = provider._process_unary_response(data, "gemini-banana-pro", enable_thinking=True)
    assert not shown.is_err()
    assert "[Thinking] 内部思考过程xyz" in shown.value.text_content
    assert "[Thinking] gateway thought" in shown.value.text_content
    assert "not ordinary text" not in shown.value.text_content
    assert "[Thinking] True" not in shown.value.text_content
    assert shown.value.images == [b"img"]

    thought_only = response_data([{"thought": True, "text": "内部思考过程xyz"}])
    assert provider._process_unary_response(
        thought_only, "gemini-banana-pro", enable_thinking=False
    ).is_err()


def test_stream_hides_thoughts_when_disabled_and_keeps_images():
    provider = GoogleProvider(None)
    data = response_data(
        [
            {"thought": True, "text": "流式内部思考abc"},
            {"thought": "gateway stream thought"},
            {"text": "流式正常正文"},
            {"inlineData": {"data": base64.b64encode(b"pic").decode("ascii")}},
        ]
    )
    event = b"data: " + json.dumps(data, ensure_ascii=False).encode("utf-8") + b"\n\n"
    # Split inside a UTF-8 character as well as inside the JSON/SSE line.
    split = event.index("流".encode("utf-8")) + 1
    chunks = (event[:split], event[split:-1], event[-1:])

    hidden = asyncio.run(provider._process_stream_response(
        FakeResponse(data, chunks), "gemini-banana-pro", enable_thinking=False
    ))
    assert not hidden.is_err()
    assert hidden.value.text_content == "流式正常正文"
    assert "流式内部思考abc" not in hidden.value.text_content
    assert "[Thinking]" not in hidden.value.text_content
    assert hidden.value.images == [b"pic"]

    shown = asyncio.run(provider._process_stream_response(
        FakeResponse(data, chunks), "gemini-banana-pro", enable_thinking=True
    ))
    assert not shown.is_err()
    assert "[Thinking]: 流式内部思考abc" in shown.value.text_content
    assert "[Thinking]: gateway stream thought" in shown.value.text_content
    assert "[Thinking]: True" not in shown.value.text_content
    assert shown.value.images == [b"pic"]

    only = response_data([{"thought": True, "text": "流式内部思考abc"}])
    only_event = b"data: " + json.dumps(only).encode("utf-8") + b"\n\n"
    assert asyncio.run(provider._process_stream_response(
        FakeResponse(only, (only_event,)), "gemini-banana-pro"
    )).is_err()


def test_generate_passes_enable_thinking_flag_to_parsers():
    data = response_data(
        [{"thought": True, "text": "接线测试内部思考"}, {"text": "正常正文"}]
    )
    event = b"data: " + json.dumps(data).encode("utf-8") + b"\n\n"
    for stream in (False, True):
        session = FakeSession(FakeResponse(data, (event[:11], event[11:])))
        provider = GoogleProvider(session)
        preset = ConnectionPreset(
            name="google-test",
            api_type=ApiType.GOOGLE,
            api_base="https://example.test/v1beta",
            model="gemini-banana-pro",
            stream=stream,
            api_keys=["k"],
        )
        request = ApiRequest(
            api_key="k",
            preset=preset,
            gen_config=GenerationConfig(prompt="画只猫", enable_thinking=False),
        )
        hidden = asyncio.run(provider.generate(request))
        assert not hidden.is_err()
        assert hidden.value.text_content == "正常正文"
        assert "thinkingConfig" not in session.calls[-1][1]["json"]["generationConfig"]

        request.gen_config.enable_thinking = True
        shown = asyncio.run(provider.generate(request))
        assert not shown.is_err()
        assert "接线测试内部思考" in shown.value.text_content
        assert "正常正文" in shown.value.text_content
        assert "[Thinking]" in shown.value.text_content
        assert "True" not in shown.value.text_content
        assert session.calls[-1][1]["json"]["generationConfig"]["thinkingConfig"] == {
            "includeThoughts": True
        }
        assert len(session.calls) == 2


def test_generate_uses_request_time_thinking_flag_snapshot():
    data = response_data(
        [{"thought": True, "text": "snapshot thought"}, {"text": "ordinary text"}]
    )
    event = b"data: " + json.dumps(data).encode("utf-8") + b"\n\n"

    class MutatingResponse(FakeResponse):
        def __init__(self, request):
            super().__init__(data, (event[:11], event[11:]))
            self.request = request

        async def __aenter__(self):
            # Simulate shared configuration changing during network I/O.
            await asyncio.sleep(0)
            self.request.gen_config.enable_thinking = (
                not self.request.gen_config.enable_thinking
            )
            return self

    for stream in (False, True):
        for initial_thinking in (False, True):
            request = ApiRequest(
                api_key="k",
                preset=ConnectionPreset(
                    name="snapshot-test",
                    api_type=ApiType.GOOGLE,
                    api_base="https://example.test/v1beta",
                    model="gemini-banana-pro",
                    stream=stream,
                    api_keys=["k"],
                ),
                gen_config=GenerationConfig(
                    prompt="draw a cat", enable_thinking=initial_thinking
                ),
            )
            session = FakeSession(MutatingResponse(request))
            result = asyncio.run(GoogleProvider(session).generate(request))
            assert not result.is_err()
            assert request.gen_config.enable_thinking is not initial_thinking
            assert "ordinary text" in result.value.text_content
            assert ("snapshot thought" in result.value.text_content) is initial_thinking
            assert ("[Thinking]" in result.value.text_content) is initial_thinking
            if not initial_thinking:
                assert result.value.text_content == "ordinary text"
            config = session.calls[0][1]["json"]["generationConfig"]
            if initial_thinking:
                assert config["thinkingConfig"] == {"includeThoughts": True}
            else:
                assert "thinkingConfig" not in config
            assert len(session.calls) == 1
