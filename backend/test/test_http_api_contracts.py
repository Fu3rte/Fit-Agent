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

from app.agent.tool import CredentialDetectedError
from app.ai.types import CONTEXT_WINDOW_PRESETS, MAX_TOKENS_PRESETS
from app.application.session.credentials import CredentialFilter
from app.domain.session.models import SessionRun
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
