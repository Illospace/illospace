"""The foundation client and the service must agree on auth and events."""

import pytest

from brain.server import create_app
from illo.brain.client import BrainClient, RunRequest
from tests.brain_service.conftest import serve


async def test_foundation_client_echo_contract(fake_mcp, monkeypatch):
    monkeypatch.setenv("ILLO_BRAIN_SECRET", "acme-service-secret")
    request = RunRequest(
        run_id=42,
        system_prompt="Acme",
        user_message="List the tools",
        mcp_url=fake_mcp.url,
        mcp_token="fake-run-token",
        provider="fake",
        model="none",
        max_tool_calls=1,
        timeout_s=5,
    )
    async with serve(create_app()) as base:
        client = BrainClient(base)
        events = [item async for item in client.run(request)]
    assert events[0].type == "started"
    assert events[-1].type == "final"
    assert events[-1].run_id == 42
    assert events[-1].usage == {}
    assert "lanes_search" in events[-1].text


async def test_foundation_client_wrong_secret(fake_mcp, monkeypatch):
    import httpx

    monkeypatch.setenv("ILLO_BRAIN_SECRET", "acme-service-secret")
    request = RunRequest(
        run_id=42,
        system_prompt="Acme",
        user_message="List the tools",
        mcp_url=fake_mcp.url,
        mcp_token="fake-run-token",
        provider="fake",
        model="none",
        max_tool_calls=1,
        timeout_s=5,
    )
    async with serve(create_app()) as base:
        with pytest.raises(httpx.HTTPStatusError) as error:
            _ = [item async for item in BrainClient(base, secret="wrong").run(request)]
    assert error.value.response.status_code == 401


async def test_minimal_request_and_transient_event_round_trip(monkeypatch):
    from brain.errors import RunError, failure_event
    from brain.providers import load

    monkeypatch.setenv("ILLO_BRAIN_SECRET", "fake-brain-secret")
    request = RunRequest(
        run_id=42, system_prompt="Acme", user_message="List the tools",
        mcp_url="http://illo.example/mcp", mcp_token="fake-token", provider="gemini",
        model="gemini-4-neon", effort="minimal", max_tool_calls=1, timeout_s=5,
    )
    table = load({"ILLO_PROVIDER_GEMINI_API_KEY": "fake-gemini-key"})

    async def runner(received, provider, _fallback):
        assert received.wire() == request.wire() | {"smoke": False}
        assert received.effort == "minimal" and provider == table["gemini"]
        yield failure_event(RunError("transient", "The model request failed", http_status=503))

    async with serve(create_app(runner=runner, table=table)) as base:
        events = [item async for item in BrainClient(base).run(request)]
    assert events[-1].type == "error"
    assert events[-1].category == "transient"
    assert events[-1].http_status == 503


def test_workspace_minimal_effort_requires_provider_support(workspace):
    from illo.brain.routes import check_routes
    from illo.workspace import RouteSettings
    from tests.workspaces import provider_catalog

    workspace = workspace.model_copy(deep=True)
    route = RouteSettings(provider="gemini", model="gemini-4-neon", effort="minimal")
    workspace.config.brain.routes["person_dm"] = route
    check_routes(workspace, provider_catalog())
    route.provider = "openai"
    with pytest.raises(ValueError, match="openai does not accept the effort minimal"):
        check_routes(workspace, provider_catalog())


async def test_real_gateway_mcp_catalog(app, rpc_token, monkeypatch):
    import json

    monkeypatch.setenv("ILLO_BRAIN_SECRET", "acme-service-secret")
    run, token = rpc_token
    from illo.tools.registry import ToolContext

    ctx = app.state.ctx
    async with ctx.pool.connection() as conn:
        expected = [tool["name"] for tool in await ctx.registry.list_tools_for(ToolContext(conn, run, ctx))]
    async with serve(app) as gateway_base, serve(create_app()) as brain_base:
        request = RunRequest(
            run_id=run["id"],
            system_prompt="Acme",
            user_message="List tools",
            mcp_url=gateway_base + "/brain/mcp",
            mcp_token=token,
            provider="fake",
            model="none",
            max_tool_calls=1,
            timeout_s=5,
        )
        events = [item async for item in BrainClient(brain_base).run(request)]
    assert events[-1].type == "final"
    assert json.loads(events[-1].text) == expected


@pytest.mark.parametrize(
    "category,code,expected",
    [
        ("runtime", "unsupported_parameter", "runtime unsupported_parameter"),
        ("auth", "invalid_api_key", "auth invalid_api_key"),
        ("timeout", "unknown", "timeout unknown"),
        ("runtime", "PRIVATE PROMPT", "runtime unknown"),
        ("provider_quota", "RESOURCE_EXHAUSTED", "provider_quota RESOURCE_EXHAUSTED"),
    ],
)
async def test_run_manager_keeps_safe_failure(app, replay, category, code, expected):
    from illo.brain.client import BrainEvent

    class FailedBrain:
        async def run(self, request):
            yield BrainEvent(
                type="error", category=category, code=code, message="PRIVATE PROVIDER MESSAGE"
            )

    app.state.ctx.brain_client = FailedBrain()
    await replay()
    async with app.state.ctx.pool.connection() as conn:
        row = await (await conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 1")).fetchone()
    assert row["error"] == "The brain run failed: " + expected
    assert row["status"] == ("timeout" if category == "timeout" else "failed")
    assert row["token_hash"] is None
    assert "PRIVATE" not in row["error"]


def test_error_categories_match_in_both_copies():
    from typing import get_args

    from brain.models import ErrorCategory
    from illo.brain.client import BrainEvent

    service = get_args(ErrorCategory.__value__)
    client = get_args(BrainEvent.model_fields["category"].annotation)
    assert service == client
    assert "provider_quota" in client and "limit" in client


@pytest.mark.parametrize(
    "fields,reason,details",
    [
        # Without provider facts, the reason keeps its old form.
        ({"category": "limit"}, "limit unknown", {}),
        ({"category": "runtime", "code": "server_error"}, "runtime server_error",
         {"provider_status": "server_error"}),
        # Gemini: the brain copies the status into the code. It is shown once.
        ({"category": "provider_quota", "code": "RESOURCE_EXHAUSTED",
          "provider_status": "RESOURCE_EXHAUSTED", "http_status": 429},
         "provider_quota RESOURCE_EXHAUSTED (HTTP 429)",
         {"http_status": 429, "provider_status": "RESOURCE_EXHAUSTED"}),
        ({"category": "provider_quota", "code": "quota_exceeded",
          "provider_status": "RESOURCE_EXHAUSTED", "http_status": 429},
         "provider_quota quota_exceeded RESOURCE_EXHAUSTED (HTTP 429)",
         {"http_status": 429, "provider_status": "RESOURCE_EXHAUSTED"}),
        ({"category": "provider_quota", "http_status": 429}, "provider_quota unknown (HTTP 429)",
         {"http_status": 429}),
        # A failed ChatGPT fallback without a fallback provider code does not copy usage_limit_reached.
        ({"category": "provider_quota", "code": "usage_limit_reached", "http_status": 503,
          "fallback_failed": True},
         "provider_quota usage_limit_reached (HTTP 503)", {"http_status": 503}),
        ({"category": "provider_quota", "code": "usage_limit_reached", "http_status": 429,
          "provider_status": "insufficient_quota", "fallback_failed": True},
         "provider_quota usage_limit_reached insufficient_quota (HTTP 429)",
         {"http_status": 429, "provider_status": "insufficient_quota"}),
        # Unsafe values never reach the run record.
        ({"category": "provider_quota", "code": "sk-fake key PRIVATE",
          "provider_status": "Bearer fake-api-key PRIVATE", "http_status": 99},
         "provider_quota unknown", {}),
        ({"category": "provider_quota", "provider_status": "unknown", "http_status": 600},
         "provider_quota unknown", {}),
        ({"category": "provider_quota", "provider_status": {"secret": "PRIVATE"},
          "http_status": "PRIVATE"}, "provider_quota unknown", {}),
        ({"category": "provider_quota", "provider_status": "x" * 65, "http_status": True},
         "provider_quota unknown", {}),
    ],
)
def test_failure_reason_and_details_keep_only_safe_provider_facts(fields, reason, details):
    from illo.brain.client import BrainEvent

    item = BrainEvent(type="error", message="PRIVATE fake-api-key", **fields)
    assert item.failure_reason() == "The brain run failed: " + reason
    assert item.failure_details() == details
    assert "PRIVATE" not in item.failure_reason() + str(item.failure_details())


def test_brain_event_usage_strips_untrusted_and_reserved_fields():
    from illo.brain.client import BrainEvent

    item = BrainEvent(
        type="error",
        category="provider_quota",
        usage={
            "input_tokens": 12,
            "input_tokens_details": {"cached_tokens": 3, "note": "PRIVATE"},
            "provider_status": "PRIVATE-UNRELATED",
            "failure_category": "limit",
            "http_status": 200,
            "fallback_provider": "spoof",
            "auth_kind": "chatgpt",
            "limited": True,
            "bad_bool": True,
        },
    )
    assert item.usage == {
        "input_tokens": 12,
        "input_tokens_details": {"cached_tokens": 3},
        "limited": True,
    }
    assert BrainEvent(type="error", usage=None).usage == {}


def test_s1_default_wire_accepts_a_brain_without_smoke():
    from pydantic import create_model

    from brain.models import RunRequest as ServiceRequest

    request = RunRequest(
        run_id=1, system_prompt="Acme", user_message="Hello", mcp_url="http://test/brain/mcp",
        mcp_token="fake", provider="openai", model="test", max_tool_calls=1, timeout_s=5,
    )
    fields = {
        name: (field.annotation, field)
        for name, field in ServiceRequest.model_fields.items() if name != "smoke"
    }
    old_request = create_model("OldRequest", __config__=ServiceRequest.model_config, **fields)
    assert old_request.model_validate(request.wire()).run_id == 1
    request.smoke = True
    assert request.wire()["smoke"] is True


TEXT = {"type": "string"}
SECRET = {"format": "password", "type": "string", "writeOnly": True}
OPTIONAL_SECRET = {"anyOf": [SECRET, {"type": "null"}], "default": None}

# The differences between the two copies that exist today. Each entry pins the exact schema
# of each side, so a change on one side still fails. Entry: (client, service, reason).
KNOWN = {
    "run_id": ({"type": "integer"}, {"anyOf": [TEXT, {"type": "integer"}]},
               "The app sends ledger IDs. The service also takes a text ID (its tests use one)."),
    "system_prompt": (TEXT, {**TEXT, "maxLength": 100_000},
                      "The service limits the size at its trust boundary."),
    "user_message": (TEXT, {**TEXT, "maxLength": 100_000},
                     "The service limits the size at its trust boundary."),
    "mcp_url": (TEXT, {**TEXT, "format": "uri", "maxLength": 2083, "minLength": 1},
                "The service checks the URL format."),
    "mcp_token": (TEXT, SECRET, "The service keeps the token out of logs and errors."),
    "provider": (TEXT, {**TEXT, "pattern": "^[a-z][a-z0-9_]{0,31}$"},
                 "The service checks the name. Its provider table checks the rest."),
    "model": (TEXT, {**TEXT, "maxLength": 128, "minLength": 1},
              "The service bounds the name."),
    "fallback_provider": (
        {"anyOf": [TEXT, {"type": "null"}], "default": None},
        {"anyOf": [{**TEXT, "pattern": "^[a-z][a-z0-9_]{0,31}$"}, {"type": "null"}],
         "default": None},
        "The service checks the name. Its provider table checks the rest."),
    "max_tool_calls": ({"type": "integer"},
                  {"type": "integer", "default": 8, "minimum": 1, "maximum": 200},
                  "The app always sends the limit; the service has a default and bounds."),
    "timeout_s": ({"type": "number"},
                  {"type": "number", "default": 300, "exclusiveMinimum": 0, "maximum": 3600},
                  "The app always sends the timeout; the service has a default and bounds."),
    "provider_auth": (
        {"type": "object", "additionalProperties": False, "properties": {
            "kind": {"default": "api_key", "enum": ["api_key", "chatgpt"], "type": "string"},
            "access_token": OPTIONAL_SECRET, "account_id": OPTIONAL_SECRET}},
        {"discriminator": {"propertyName": "kind", "mapping": {
            "api_key": "#/$defs/ApiKeyAuth", "chatgpt": "#/$defs/ChatGPTAuth"}},
         "oneOf": [
            {"type": "object", "additionalProperties": False, "properties": {
                "kind": {"const": "api_key", "default": "api_key", "type": "string"}}},
            {"type": "object", "additionalProperties": False, "properties": {
                "kind": {"const": "chatgpt", "default": "chatgpt", "type": "string"},
                "access_token": SECRET, "account_id": SECRET},
             "required": ["access_token", "account_id"]},
         ]},
        "One client model, two service models. test_wire_inputs.py pins the inputs."),
}
# The client must send these settings. The service has its own defaults for them.
REQUIRED_BY_CLIENT = {"max_tool_calls", "timeout_s"}
REQUIRED = {"run_id", "system_prompt", "user_message", "mcp_url", "mcp_token", "provider", "model"}


def contract(model) -> tuple[dict, dict]:
    return schema_contract(model.model_json_schema(), client=model is RunRequest)


def schema_contract(schema: dict, *, client: bool) -> tuple[dict, dict]:
    """Give the top-level schema keys, and each field with its references resolved.

    Pydantic makes each title from a name, so the titles are not compared.
    """
    schema = dict(schema)
    definitions = schema.pop("$defs", {})

    def walk(node):
        if isinstance(node, list):
            return [walk(item) for item in node]
        if not isinstance(node, dict):
            return node
        keywords = {key: {name: walk(item) for name, item in value.items()}
                    if key == "properties" else walk(value)
                    for key, value in node.items() if key not in ("$ref", "title")}
        if "$ref" not in node:
            return keywords
        # Keep the keywords beside a reference too, for example a bound or a default.
        resolved = walk(definitions[node["$ref"].removeprefix("#/$defs/")])
        return {"$ref": resolved, **keywords} if keywords else resolved

    fields = {name: walk(field) for name, field in schema.pop("properties").items()}
    required = set(schema.pop("required"))
    assert required == REQUIRED | (REQUIRED_BY_CLIENT if client else set())
    return walk(schema), fields


def test_contract_sees_a_keyword_beside_a_reference():
    schema = RunRequest.model_json_schema()
    name, field = next((name, field) for name, field in schema["properties"].items() if "$ref" in field)
    changed = {**schema, "properties": {**schema["properties"], name: {**field, "maxProperties": 1}}}
    assert contract(RunRequest)[1][name] != schema_contract(changed, client=True)[1][name]
    # A property named "title" beside a reference is a field, not a schema title.
    titled = {**field, "properties": {"title": {"type": "string"}}}
    other = {**field, "properties": {"title": {"type": "integer"}}}
    fields = [schema_contract({**schema, "properties": {**schema["properties"], name: value}}, client=True)[1][name]
              for value in (titled, other)]
    assert fields[0] != fields[1]


def test_one_wire_contract_in_two_copies():
    from brain.models import RunRequest as ServiceRequest

    (client_top, client), (service_top, service) = contract(RunRequest), contract(ServiceRequest)
    assert client_top == service_top
    assert list(client) == list(service)
    for name in client:
        expected = KNOWN.get(name, (client[name], client[name], ""))[:2]
        assert (client[name], service[name]) == expected, name


def test_effective_defaults():
    """Default factories are not in the schema. Compare the values that the models make."""
    from pydantic import BaseModel

    from brain.models import RunRequest as ServiceRequest

    sent = {"run_id": 1, "system_prompt": "Acme", "user_message": "Hello",
            "mcp_url": "http://illo.example/brain/mcp", "mcp_token": "fake-token",
            "provider": "fake", "model": "fake-model", "max_tool_calls": 3, "timeout_s": 5}
    client = RunRequest(**sent)
    service = ServiceRequest(**{name: sent[name] for name in REQUIRED})

    def effective(request, name):
        value = getattr(request, name)
        return value.model_dump(mode="json", exclude_none=True) if isinstance(value, BaseModel) else value

    for name in set(RunRequest.model_fields) - set(sent):
        assert effective(client, name) == effective(service, name), name
    assert {name: effective(service, name) for name in REQUIRED_BY_CLIENT} == {
        "max_tool_calls": 8, "timeout_s": 300}
