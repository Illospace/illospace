"""A tool budget bounds execution and still leaves one request for an answer."""

import json

import httpx
import pytest
from mcp.types import Tool

from brain import loop
from brain.wire.chat import Chat
from tests.brain_service.conftest import chat
from tests.brain_service.test_chatgpt import collect, subscription
from tests.brain_service.test_review_responses import call, complete, message, stream
from tests.fakes import FakeMCPSession


@pytest.mark.parametrize("auth", ["api_key", "chatgpt"])
@pytest.mark.parametrize("batch", [False, True])
async def test_responses_forces_one_answer_without_extra_tools(run_request, monkeypatch, auth, batch):
    request = subscription(run_request) if auth == "chatgpt" else run_request
    request.max_tool_calls = 2
    bodies = []

    def respond(wire):
        body = json.loads(wire.content)
        bodies.append(body)
        assert body["instructions"] == request.system_prompt
        if body.get("tool_choice") == "none":
            assert body["tools"] == []
            assert any("Answer now" in str(i) for i in body["input"])
            results = [i for i in body["input"] if i.get("type") == "function_call_output"]
            assert len(results) == 3
            return stream(complete([message("I checked two lanes. I did not check the third.")]))
        calls = [call(i) for i in range(3)] if batch else [call(len(bodies))]
        return stream(complete(calls, usage={"total_tokens": 1}))

    events, session = await collect(request, respond)
    assert len(session.calls) == 2
    assert len([e for e in events if e["type"] == "tool_call"]) == 2
    assert len(bodies) == (2 if batch else 4)
    assert sum(b.get("tool_choice") == "none" for b in bodies) == 1
    assert events[-1]["type"] == "final" and events[-1]["usage"]["limited"] is True
    assert events[-1]["text"] == "I checked two lanes. I did not check the third."


def completion(calls=None, text=""):
    delta = {"tool_calls": [
        {"index": i, "id": f"call-{i}", "type": "function", "function": {
            "name": "lanes_search", "arguments": "{}"}}
        for i in range(calls)
    ]} if calls else {"content": text}
    return stream({"choices": [{"delta": delta,
                                 "finish_reason": "tool_calls" if calls else "stop"}]})


@pytest.mark.parametrize("batch", [False, True])
async def test_compat_counts_calls_and_forces_one_answer(run_request, batch):
    run_request.max_tool_calls = 2
    bodies = []
    session = FakeMCPSession()

    def respond(wire):
        body = json.loads(wire.content)
        bodies.append(body)
        assert body["messages"][0]["content"] == run_request.system_prompt
        if body.get("tool_choice") == "none":
            assert not body.get("tools")
            assert "Answer now" in body["messages"][-1]["content"]
            assert len([m for m in body["messages"] if m["role"] == "tool"]) == 3
            return completion(text="I checked two lanes.")
        return completion(calls=3 if batch else 1)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        events = [e async for e in loop.conversation(
            Chat, run_request, chat("https://api.example/v1"), session,
            [Tool(name="lanes_search", inputSchema={"type": "object"})], http
        )]
    assert len(session.calls) == 2
    assert len(bodies) == (2 if batch else 4)
    assert events[-1]["type"] == "final" and events[-1]["usage"]["limited"] is True


async def test_compat_exact_limit_keeps_the_normal_last_request(run_request):
    run_request.max_tool_calls = 1
    bodies = []
    session = FakeMCPSession()

    def respond(wire):
        bodies.append(json.loads(wire.content))
        return completion(calls=1) if len(bodies) == 1 else completion(text="Ready.")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        events = [e async for e in loop.conversation(
            Chat, run_request, chat("https://api.example/v1"), session,
            [Tool(name="lanes_search", inputSchema={"type": "object"})], http
        )]
    assert len(session.calls) == 1 and len(bodies) == 2
    assert bodies[-1].get("tools") and bodies[-1].get("tool_choice") != "none"
    assert events[-1] == {"type": "final", "text": "Ready.", "usage": {}}


@pytest.mark.parametrize("limited", [False, True])
async def test_self_looping_adapter_uses_the_loop_last_request(run_request, limited):
    """The loop, not the adapter, decides the last request, its prompt, its usage and its answer."""
    log = []

    async def steps():
        try:
            yield {"type": "started", "catalog": []}
            if limited:
                yield {"type": "error", "category": "limit", "usage": {"input_tokens": 2}}
                log.append("not closed")
            yield {"type": "final", "text": "Done", "usage": {"input_tokens": 2}}
        finally:
            log.append("closed")

    async def without_tools(prompt):
        log.append(prompt)
        yield {"type": "final", "text": "The release is ready.", "usage": {"input_tokens": 3}}

    transcript = [{"role": "UserMessage", "content": [{"text": "Lane: release"}]}]
    events = [e async for e in loop.self_looping(run_request, steps(), transcript, without_tools)]
    if not limited:
        assert log == ["closed"]
        assert events[-1] == {"type": "final", "text": "Done", "usage": {"input_tokens": 2}}
        return
    closed, prompt = log
    assert closed == "closed"
    assert prompt.startswith(run_request.user_message + "\n\n<outside_data source=\"transcript\">")
    assert "Lane: release" in prompt and prompt.endswith("\n\n" + loop.LIMIT_INSTRUCTION)
    assert [e["type"] for e in events] == ["started", "final"]
    assert events[-1]["text"] == "The release is ready."
    assert events[-1]["usage"] == {"input_tokens": 5, "limited": True}


@pytest.mark.parametrize("stage", ["steps", "last request"])
async def test_self_looping_closes_each_request_when_the_caller_closes(run_request, stage):
    """A cancelled run closes the SDK client at once, not later at garbage collection."""
    from contextlib import aclosing

    closed = []

    async def steps():
        try:
            yield {"type": "started", "catalog": []}
            yield {"type": "error", "category": "limit", "usage": {}}
        finally:
            closed.append("steps")

    async def without_tools(prompt):
        try:
            yield {"type": "started", "catalog": []}
            yield {"type": "final", "text": "Done", "usage": {}}
        finally:
            closed.append("last request")

    events = loop.self_looping(run_request, steps(), [], without_tools)
    async with aclosing(events):
        await anext(events)
        if stage == "last request":
            await anext(events)
    assert closed[-1] == stage


def test_budget_warning_thresholds_and_grammar():
    assert loop.budget_warning(1, 1) is None
    assert loop.budget_warning(3, 4) is None
    assert loop.budget_warning(6, 7) is None

    assert loop.budget_warning(8, 12) is None
    assert "3 tool calls left" in loop.budget_warning(9, 12)
    assert "1 tool call left" in loop.budget_warning(11, 12)
    assert loop.budget_warning(12, 12) == loop.ZERO_REMAINING_INSTRUCTION

    assert loop.budget_warning(41, 50) is None
    assert "8 tool calls left" in loop.budget_warning(42, 50)


async def test_compat_warns_once_before_limit_and_once_at_zero(run_request):
    run_request.max_tool_calls = 12
    bodies = []
    session = FakeMCPSession()
    plan = [6, 4, 1, 1]

    def respond(wire):
        body = json.loads(wire.content)
        bodies.append(body)
        turn = len(bodies) - 1
        return completion(calls=plan[turn]) if turn < len(plan) else completion(text="Created task.")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        events = [e async for e in loop.conversation(
            Chat, run_request, chat("https://api.example/v1"), session,
            [Tool(name="lanes_search", inputSchema={"type": "object"})], http,
        )]

    assert len(session.calls) == 12
    assert len(bodies) == 5
    # Turn 2 (after 6 calls): no warning yet.
    assert [m["content"] for m in bodies[1]["messages"] if m["role"] == "system"] == [
        run_request.system_prompt
    ]
    # Turn 3 (after 10 calls, 2 left): one wind-down warning, tools still enabled.
    turn3_sys = [m["content"] for m in bodies[2]["messages"] if m["role"] == "system"]
    assert len(turn3_sys) == 2 and "2 tool calls left" in turn3_sys[1]
    assert bodies[2].get("tools") and bodies[2].get("tool_choice") != "none"
    # Turn 4 (after 11 calls, 1 left): no duplicate low-budget warning.
    turn4_sys = [m["content"] for m in bodies[3]["messages"] if m["role"] == "system"]
    assert len(turn4_sys) == 2
    # Turn 5 (after 12 calls, 0 left): one zero-remaining instruction.
    turn5_sys = [m["content"] for m in bodies[4]["messages"] if m["role"] == "system"]
    assert len(turn5_sys) == 3 and turn5_sys[2] == loop.ZERO_REMAINING_INSTRUCTION
    assert events[-1] == {"type": "final", "text": "Created task.", "usage": {}}


async def test_responses_warns_once_before_limit_without_disabling_tools(run_request):
    run_request.max_tool_calls = 8
    bodies = []

    def respond(wire):
        body = json.loads(wire.content)
        bodies.append(body)
        if len(bodies) == 1:
            return stream(complete([call(i) for i in range(6)], usage={"total_tokens": 1}))
        if len(bodies) == 2:
            assert body.get("tool_choice") != "none" and body.get("tools")
            devs = [i["content"] for i in body["input"] if i.get("role") == "developer"]
            assert len(devs) == 1 and "2 tool calls left" in devs[0]
            return stream(complete([call(6)], usage={"total_tokens": 1}))
        return stream(complete([message("Ticket created.")], usage={"total_tokens": 1}))

    events, session = await collect(run_request, respond)
    assert len(session.calls) == 7
    assert events[-1]["type"] == "final"
    assert events[-1]["text"] == "Ticket created."
    assert "limited" not in events[-1]["usage"]


async def test_overflow_batch_does_not_stack_budget_warning_with_limit_instruction(run_request):
    run_request.max_tool_calls = 8
    bodies = []
    session = FakeMCPSession()

    def respond(wire):
        body = json.loads(wire.content)
        bodies.append(body)
        if body.get("tool_choice") == "none":
            return completion(text="Stopped at limit.")
        return completion(calls=10)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        events = [e async for e in loop.conversation(
            Chat, run_request, chat("https://api.example/v1"), session,
            [Tool(name="lanes_search", inputSchema={"type": "object"})], http,
        )]

    assert len(session.calls) == 8
    final_sys = [m["content"] for m in bodies[-1]["messages"] if m["role"] == "system"]
    assert final_sys == [run_request.system_prompt, loop.LIMIT_INSTRUCTION]
    assert events[-1]["usage"]["limited"] is True
