import asyncio
import json

import httpx

from skydive_agent.actions.parser import parse_action_line
from skydive_agent.config import LLMConfig
from skydive_agent.llm.client import (
    UnifiedDualModeLLM,
    _computer_actions_to_command_lines,
    _normalize_responses_usage,
    _responses_input_from_messages,
)


def _sample_messages():
    return [
        {"role": "system", "content": "SYSTEM PROMPT"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "click the button"},
                {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAAA"}},
            ],
        },
        {"role": "assistant", "content": "click 10 20"},
    ]


def test_responses_input_conversion():
    instructions, items = _responses_input_from_messages(_sample_messages())
    assert instructions == "SYSTEM PROMPT"
    assert items[0] == {
        "role": "user",
        "content": [
            {"type": "input_text", "text": "click the button"},
            {"type": "input_image", "image_url": "data:image/jpeg;base64,AAAA"},
        ],
    }
    assert items[1] == {"role": "assistant", "content": "click 10 20"}


def test_computer_actions_to_command_lines_roundtrip_parser():
    actions = [
        {"type": "click", "x": 405, "y": 157, "button": "left"},
        {"type": "click", "x": 10, "y": 20, "button": "right"},
        {"type": "double_click", "x": 5, "y": 6},
        {"type": "move", "x": 7, "y": 8},
        {"type": "drag", "path": [{"x": 1, "y": 2}, {"x": 3, "y": 4}, {"x": 9, "y": 10}]},
        {"type": "scroll", "x": 100, "y": 200, "scroll_x": 0, "scroll_y": -480},
        {"type": "type", "text": 'hi "there"'},
        {"type": "keypress", "keys": ["CTRL", "L"]},
        {"type": "keypress", "keys": ["ENTER"]},
        {"type": "wait"},
        {"type": "screenshot"},
    ]
    lines = _computer_actions_to_command_lines(actions)
    assert lines == [
        "click 405 157",
        "click 10 20 right",
        "double_click 5 6",
        "move 7 8",
        "drag 1 2 9 10",
        "scroll 100 200 0 -480",
        'type "hi \\"there\\""',
        "hotkey ctrl+l",
        "press enter",
        "wait 500",
        "noop",
    ]
    for line in lines:
        assert parse_action_line(line) is not None, line
    typed = parse_action_line('type "hi \\"there\\""')
    assert typed is not None and typed.verb == "type" and typed.args["text"] == 'hi "there"'


def test_normalize_responses_usage():
    usage = _normalize_responses_usage(
        {
            "input_tokens": 1200,
            "input_tokens_details": {"cached_tokens": 900},
            "output_tokens": 42,
            "output_tokens_details": {"reasoning_tokens": 7},
            "total_tokens": 1242,
        }
    )
    assert usage["prompt_tokens"] == 1200
    assert usage["completion_tokens"] == 42
    assert usage["total_tokens"] == 1242
    assert usage["prompt_tokens_details"]["cached_tokens"] == 900
    assert usage["completion_tokens_details"]["reasoning_tokens"] == 7


def test_responses_payloads_have_computer_tool_and_json_reflect():
    llm = UnifiedDualModeLLM(
        LLMConfig(dialect="openai_responses", model="gpt-6.1-terra", base_url="https://api.openai.com/v1")
    )
    assert llm._endpoint() == "https://api.openai.com/v1/responses"

    fast = llm.build_fast_action_payload(_sample_messages())
    assert fast["stream"] is True
    assert fast["tools"] == [{"type": "computer"}]
    assert fast["max_output_tokens"] == llm.cfg.action_max_tokens
    assert "chat_template_kwargs" not in fast
    assert "SYSTEM PROMPT" in fast["instructions"]
    assert "computer" in fast["instructions"]

    ref = llm.build_low_reflect_payload(_sample_messages())
    assert ref["stream"] is False
    assert ref["text"] == {"format": {"type": "json_object"}}
    assert ref["reasoning"] == {"effort": "low"}
    assert "tools" not in ref


def test_responses_stream_and_reflect_mock_transport():
    events = [
        {
            "type": "response.output_item.done",
            "item": {
                "type": "computer_call",
                "actions": [
                    {"type": "click", "x": 100, "y": 200, "button": "left"},
                    {"type": "type", "text": "hello"},
                ],
            },
        },
        {"type": "response.output_text.delta", "delta": 'say "done"\n'},
        {
            "type": "response.completed",
            "response": {
                "usage": {
                    "input_tokens": 1200,
                    "input_tokens_details": {"cached_tokens": 900},
                    "output_tokens": 42,
                    "output_tokens_details": {"reasoning_tokens": 0},
                    "total_tokens": 1242,
                }
            },
        },
    ]
    sse = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events) + "data: [DONE]\n\n"

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode())
        assert req.url.path.endswith("/responses")
        if body.get("stream"):
            return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})
        return httpx.Response(
            200,
            json={
                "output": [
                    {"type": "reasoning", "summary": [{"type": "summary_text", "text": "think"}]},
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [
                            {
                                "type": "output_text",
                                "text": json.dumps(
                                    {
                                        "task_completed": True,
                                        "should_continue": False,
                                        "next_action_plan": "",
                                    }
                                ),
                            }
                        ],
                    },
                ],
                "usage": {
                    "input_tokens": 100,
                    "input_tokens_details": {"cached_tokens": 0},
                    "output_tokens": 20,
                    "total_tokens": 120,
                },
            },
        )

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            llm = UnifiedDualModeLLM(
                LLMConfig(
                    dialect="openai_responses",
                    model="gpt-6.1-terra",
                    base_url="https://api.openai.com/v1",
                ),
                http_client=http,
            )
            chunks = [c async for c in llm.stream_fast_action(_sample_messages())]
            fast_usage = dict(llm.last_usage)
            ref = await llm.reflect_low_thinking(_sample_messages())
            return "".join(chunks), fast_usage, ref

    text, fast_usage, ref = asyncio.run(run())
    assert "click 100 200" in text
    assert 'type "hello"' in text
    assert 'say "done"' in text
    assert fast_usage["prompt_tokens"] == 1200
    assert fast_usage["prompt_tokens_details"]["cached_tokens"] == 900
    assert fast_usage["completion_tokens"] == 42
    assert ref.content.startswith("{")
    json.loads(ref.content)
    assert ref.reasoning_content == "think"
    assert ref.usage["prompt_tokens"] == 100


def test_responses_stream_error_event_raises():
    def handler(req: httpx.Request) -> httpx.Response:
        sse = 'data: {"type":"error","message":"boom"}\n\n'
        return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            llm = UnifiedDualModeLLM(
                LLMConfig(dialect="openai_responses", model="m", base_url="https://x/v1"), http_client=http
            )
            try:
                async for _ in llm.stream_fast_action(_sample_messages()):
                    pass
            except RuntimeError as exc:
                return str(exc)
            return None

    assert asyncio.run(run()) == "Fast action LLM stream error"
