import asyncio
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi.routing import APIRoute
from pydantic import ValidationError

from app import model_config
from app.agent.tool import CredentialDetectedError
from app.ai.messages import AssistantMessage, TextContent, Usage
from app.ai.types import CONTEXT_WINDOW_PRESETS, MAX_TOKENS_PRESETS
from app.application.business.catalog import Catalog
from app.application.session.credentials import CredentialFilter
from app.domain.session.models import SessionRun
from app.infrastructure.persistence.sqlite import database as database_module
from app.interfaces.http import app
from app.interfaces.http_api.contracts import (
    EditPayload,
    ProviderWriteBody,
    RunRequest,
    SaveConfirmationWire,
    SessionRunResponse,
    SseEventEnvelope,
    path_uuid,
)
from app.interfaces.http_api.events import HttpRunEvents
from app.interfaces.http_api.projections import run_object
from app.interfaces.http_api.routes import provider
from app.interfaces.http_api.stream import RunState
from test.regression_support import Server, client, temporary_root


def test_provider_router_entrypoint_contract():
    expected = {
        ("/api/provider", "GET"): provider.get_provider,
        ("/api/provider", "PUT"): provider.put_provider,
        ("/api/provider", "DELETE"): provider.delete_provider,
        ("/api/provider/test", "POST"): provider.test_provider,
    }
    routes = [
        route for route in provider.router.routes
        if isinstance(route, APIRoute) and route.path.startswith("/api/provider")
    ]
    assert len(routes) == len(expected)
    for route in routes:
        assert route.methods is not None and len(route.methods) == 1
        assert route.endpoint is expected[(route.path, next(iter(route.methods)))]
    async def check_boundary():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://forbidden.example",
            timeout=30,
        ) as client:
            for path, method in expected:
                response = await client.request(method, path)
                assert response.status_code == 403
                assert response.json()["detail"]["code"] == "host_forbidden"
                assert response.headers["cache-control"] == "no-store"

    asyncio.run(check_boundary())
    schema = app.openapi()
    assert schema["paths"]["/api/provider"]["put"]["requestBody"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/ProviderWriteBody"
    }


def test_request_contracts_preserve_validation():
    identifier = str(uuid4())
    assert path_uuid(identifier.upper()) == identifier
    for value in (identifier.replace("-", ""), "{" + identifier + "}", 1):
        with pytest.raises(ValueError):
            path_uuid(value)
    with pytest.raises(ValidationError):
        RunRequest(session_id=identifier, operation_id=identifier, request=" ")
    edit = EditPayload(
        session_id=identifier, operation_id=identifier,
        target_entry_id=identifier, request="",
    )
    assert "attachments" not in edit.model_fields_set
    with pytest.raises(ValidationError):
        EditPayload(**edit.model_dump())
    assert set(SaveConfirmationWire.model_fields) == {
        "operation_id", "business_kind", "proposal_id", "display_entry_id"
    }
    body = ProviderWriteBody(
        api="openai-completions", base_url="http://localhost:11434/v1",
        model="model", api_key="key",
    )
    assert body.provider == ""
    assert body.thinking == "high"
    assert body.max_tokens is None
    assert body.context_window is None
    for level in ("low", "medium", "high"):
        assert ProviderWriteBody(**{**body.model_dump(), "thinking": level}).thinking == level
    for invalid_thinking in ("none", "max", None, 1):
        with pytest.raises(ValidationError):
            ProviderWriteBody(**{**body.model_dump(), "thinking": invalid_thinking})
    for max_tokens, context_window in ((65536, 65536), (131072, 65536), (131072, 128000)):
        with pytest.raises(ValidationError, match="max_tokens 必须小于 context_window"):
            ProviderWriteBody(**{**body.model_dump(), "max_tokens": max_tokens, "context_window": context_window})
    for field, bad_value in (("max_tokens", 1000), ("max_tokens", "65536"), ("max_tokens", True), ("context_window", 32768), ("context_window", "65536"), ("context_window", True)):
        with pytest.raises(ValidationError):
            ProviderWriteBody(**{**body.model_dump(), field: bad_value})
    with pytest.raises(ValidationError):
        ProviderWriteBody(**{**body.model_dump(), "api_key": " "})
    schemas = app.openapi()["components"]["schemas"]
    assert "thinking" in schemas["ProviderStatusResponse"]["required"]
    assert "max_tokens" in schemas["ProviderStatusResponse"]["required"]
    assert "context_window" in schemas["ProviderStatusResponse"]["required"]
    for name in ("ProviderWriteBody", "ProviderStatusResponse"):
        assert schemas[name]["properties"]["thinking"]["enum"] == ["low", "medium", "high"]
        assert schemas[name]["properties"]["max_tokens"]["anyOf"] == [
            {"enum": list(MAX_TOKENS_PRESETS), "type": "integer"},
            {"type": "null"},
        ]
        assert schemas[name]["properties"]["context_window"]["anyOf"] == [
            {"enum": list(CONTEXT_WINDOW_PRESETS), "type": "integer"},
            {"type": "null"},
        ]


def test_all_json_routes_declare_nonempty_response_schema():
    schema = app.openapi()
    operations = [
        (method.upper(), path, op)
        for path, methods in sorted(schema["paths"].items())
        for method, op in methods.items()
    ]
    assert len(operations) == 46
    for method, path, op in operations:
        json_resp = op["responses"]["200"]["content"]["application/json"]["schema"]
        assert json_resp and json_resp != {}, f"{method} {path} missing response_model schema"
    assert "text/event-stream" in schema["paths"]["/api/agent/run"]["post"]["responses"]["200"]["content"]
    assert "text/event-stream" in schema["paths"]["/api/agent/edit"]["post"]["responses"]["200"]["content"]
    assert "text/event-stream" in schema["paths"]["/api/agent/regenerate"]["post"]["responses"]["200"]["content"]
    for obs_path in (
        "/api/sessions/{session_id}/context",
        "/api/sessions/{session_id}/context-stream",
        "/api/sessions/{session_id}/cache-observations",
        "/api/sessions/{session_id}/runs/{run_id}/trace",
        "/api/sessions/{session_id}/runs/{run_id}/spans/{span_id}/detail",
        "/api/sessions/{session_id}/entries/{entry_id}/detail",
    ):
        assert obs_path in schema["paths"], f"Missing {obs_path}"
    profile_props = schema["components"]["schemas"]["ProfileContent"]["properties"]
    assert "gender" in profile_props


def test_run_object_includes_stop_diagnostic():
    run = SessionRun(
        session_id=str(uuid4()), id=str(uuid4()), request_entry_id=str(uuid4()),
        last_entry_id=None, status="failed", started_at=1, finished_at=2,
        error_code="run_timeout", error_message="timeout", stop_reason="run_timeout",
        stop_diagnostic="worker_stuck",
    )
    projected = run_object(run)
    assert projected["stop_diagnostic"] == "worker_stuck"
    validated = SessionRunResponse.model_validate(projected)
    assert validated.stop_diagnostic == "worker_stuck"


def test_sse_events_turn_timing_and_boundary_checks():
    published: list[tuple[str, dict]] = []
    parents: dict[str, str] = {"tool-node-1": "msg-1"}
    events = HttpRunEvents(
        lambda kind, data: published.append((kind, data)),
        CredentialFilter(("top-secret",)),
        parents,
        lambda: None,
    )
    run_id = str(uuid4())
    asyncio.run(events.emit({"type": "turn_start", "turn_id": "t1"}))
    asyncio.run(events.emit({
        "type": "tool_execution_end", "tool_call_id": "c1", "name": "read_file",
        "content": "ok", "is_error": False, "duration_ms": 12.5, "postprocess_ms": 1.2,
    }))
    asyncio.run(events.emit({
        "type": "tool_result", "tool_call_id": "c1", "content": "ok",
        "is_error": False, "message_id": "tool-node-1", "duration_ms": 12.5, "postprocess_ms": 1.2,
    }))
    asyncio.run(events.emit({"type": "turn_end", "turn_id": "t1", "status": "completed"}))

    assert [k for k, _ in published] == ["turn_start", "tool_execution_end", "tool_result", "turn_end"]
    for kind, data in published:
        envelope = SseEventEnvelope.model_validate({"event": kind, "data": {"run_id": run_id, **data}})
        assert envelope.root.event == kind
    assert len(json.dumps({"run_id": run_id, **published[0][1]}).encode("utf-8")) < 200
    assert len(json.dumps({"run_id": run_id, **published[3][1]}).encode("utf-8")) < 200
    assert published[1][1]["duration_ms"] == 12.5
    assert published[1][1]["postprocess_ms"] == 1.2
    assert published[2][1]["duration_ms"] == 12.5
    assert published[2][1]["postprocess_ms"] == 1.2

    with pytest.raises(CredentialDetectedError):
        events.tool_update("c1", "read_file", SimpleNamespace(content="top-secret", is_error=False))
    with pytest.raises(CredentialDetectedError):
        asyncio.run(events.emit({"type": "compaction_start", "compaction_id": "top-secret", "reason": "threshold"}))
    with pytest.raises(CredentialDetectedError):
        asyncio.run(events.emit({"type": "compaction_end", "compaction_id": "c", "entry_id": "top-secret", "parent_id": "p"}))

    sse_schema = SseEventEnvelope.model_json_schema()
    mapping = sse_schema["discriminator"]["mapping"]
    assert set(mapping) == {
        "turn_start", "turn_end", "message_start", "message_update", "message_end",
        "tool_start", "tool_execution_update", "tool_execution_end", "tool_result",
        "compaction_start", "compaction_end", "steering_status", "custom_message",
        "done", "error",
    }


def test_export_openapi_script(tmp_path: Path):
    script = Path(__file__).resolve().parents[1] / "scripts" / "export_openapi.py"
    out_dir = tmp_path / "openapi-export"
    res = subprocess.run([sys.executable, str(script), "--out", str(out_dir)], capture_output=True, text=True, check=False, timeout=30)
    assert res.returncode == 0, res.stderr
    openapi_data = json.loads((out_dir / "openapi.json").read_text(encoding="utf-8"))
    sse_data = json.loads((out_dir / "sse-events.schema.json").read_text(encoding="utf-8"))
    assert len(openapi_data["paths"]) == 42
    assert "turn_start" in sse_data["discriminator"]["mapping"]

    res_stdout = subprocess.run([sys.executable, str(script), "--stdout"], capture_output=True, text=True, check=False, timeout=30)
    assert res_stdout.returncode == 0, res_stdout.stderr
    combined = json.loads(res_stdout.stdout)
    assert set(combined) == {"openapi", "sse_schema"}


def test_exercise_equipment_http(monkeypatch):
    directory = temporary_root("exercise-equipment-http") / uuid4().hex
    directory.mkdir()
    monkeypatch.setattr(database_module, "default_database_path", lambda: directory / "test.db")
    monkeypatch.setattr(model_config, "DATA_ROOT", directory)
    expected = {exercise.id: exercise.equipment for exercise in Catalog.load().all()}
    assert "body weight" in expected.values()
    with Server(app) as server, client(server.base_url) as http:
        response = http.get("/api/exercises/equipment")
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert response.json() == expected
        for suffix in ("?unknown=1", "?page=1&page=2"):
            response = http.get("/api/exercises/equipment" + suffix)
            assert response.status_code == 422
            assert response.json()["detail"]["code"] == "invalid_request"
        for headers in ({"Host": "invalid.example"}, {"Origin": "http://invalid.example"}):
            assert http.get("/api/exercises/equipment", headers=headers).status_code == 403
    with Server(app) as server, client(server.base_url) as http:
        assert http.get("/api/exercises/equipment").json() == expected


def test_http_run_output_uses_accepted_run_identity():
    run_id = uuid4()
    state = RunState(uuid4(), run_id=run_id)
    assert state.run_id == state.output.run_id == run_id
    state.publish("custom_message", {"entry_id": "node"})
    state.publish_terminal("done", {"status": "completed"})
    assert state.events.get_nowait().data["run_id"] == str(run_id)
    assert state.events.get_nowait().data["run_id"] == str(run_id)


def test_http_run_events_shared_parent_and_first_public_text():
    published = []
    parents = {}
    events = HttpRunEvents(
        lambda kind, data: published.append((kind, data)),
        CredentialFilter(("secret",)), parents,
        lambda: published.append(("first_text", None)),
    )
    message = AssistantMessage(
        role="assistant", content=[TextContent(type="text", text="OK")],
        api="test", provider="test", model="test",
        usage=Usage(input=1, output=1, cache_read=0, cache_write=0, total_tokens=2),
        stop_reason="stop", timestamp=0,
    )
    asyncio.run(events.emit({
        "type": "message_start", "message_id": "node", "message": message,
    }))
    assert published[0][1]["content"][0]["text"] == ""
    parents["node"] = "committed-parent"
    asyncio.run(events.emit({
        "type": "message_end", "message_id": "node", "message": message,
    }))
    assert [kind for kind, _ in published] == ["message_start", "first_text", "message_end"]
    assert published[-1][1]["parent_id"] == "committed-parent"
    message.content[0].text = "secret"
    with pytest.raises(CredentialDetectedError):
        asyncio.run(events.emit({
            "type": "message_end", "message_id": "node", "message": message,
        }))
    assert len(published) == 3


def test_credential_filter_nested_values_and_stream_tail():
    secret = "credential-boundary-value"
    guard = CredentialFilter(("", secret))
    assert guard.contains({"nested": [{secret: "value"}]})
    assert not guard.contains({"nested": [None, 1, "safe"]})
    for index in range(len(secret) + 1):
        prefix = secret[:index]
        assert guard.contains(prefix) == (index == len(secret))
        assert secret not in guard.tail_safe(prefix)
    assert CredentialFilter(()).tail_safe("正文") == "正文"


def test_credentials_import_is_independent_of_http():
    result = subprocess.run(
        [sys.executable, "-c", (
            "import sys; "
            "from app.application.session.credentials import CredentialFilter; "
            "assert CredentialFilter(('secret',)).contains('secret'); "
            "assert not any(name.startswith(('app.interfaces', 'fastapi', 'starlette')) "
            "for name in sys.modules)"
        )],
        capture_output=True, text=True, check=False, timeout=30,
    )
    assert result.returncode == 0, result.stderr
