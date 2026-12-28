from pathlib import Path
from uuid import uuid4

import pytest

from app.agent import prompts, skills
from app.ai.messages import SystemMessage, serialize_message
from app.application.session.service import SessionService
from app.domain.session.errors import CredentialDetected
from app.domain.session.models import SendCommand, SendRequest
from app.infrastructure.persistence.sqlite.database import open_database
from app.infrastructure.persistence.sqlite.repository import SqliteSessionRepository
from app.interfaces.http_api.contracts import RunRequest
from app.interfaces.http_api.routes import agent as agent_route


async def _open_service(tmp_path: Path):
    database = await open_database(tmp_path / "session.db")
    return database, SessionService(SqliteSessionRepository(database))


async def test_route_builds_system_prompt_only_for_new_session(monkeypatch, tmp_path: Path):
    database, service = await _open_service(tmp_path)
    try:
        session_id = str(uuid4())
        await service.create_session(session_id, "lazy-system")

        calls = {"sections": 0, "skills": 0}
        real_load_skills = skills.load_skills
        real_build_sections = prompts.build_system_prompt_sections

        def tracked_load_skills():
            calls["skills"] += 1
            return real_load_skills()

        def tracked_build_sections():
            calls["sections"] += 1
            return real_build_sections()

        monkeypatch.setattr(prompts, "load_skills", tracked_load_skills)
        monkeypatch.setattr(agent_route, "build_system_prompt_sections", tracked_build_sections)

        class _FakeRequest:
            query_params = {}

        async def _fake_launch_run(request, *, accept, **kwargs):
            return await accept(service, {}, ())

        monkeypatch.setattr(agent_route, "launch_run", _fake_launch_run)

        # Turn 1: brand-new session (parent_id is None).
        first = await agent_route.run(
            RunRequest(session_id=session_id, operation_id=str(uuid4()), request="你好"),
            _FakeRequest(),
        )
        assert calls == {"sections": 1, "skills": 1}
        await service.runs.finish_run(session_id, first.run.id, "completed")

        proj_1 = await service.queries.get_projection(session_id, first.run.request_entry_id)
        sys_msgs_1 = [m for m in proj_1.context.messages if isinstance(m, SystemMessage)]
        assert len(sys_msgs_1) == 1
        assert sys_msgs_1[0].sections == real_build_sections()
        assert proj_1.path[0].messages[0].role == "system"
        root_entry_id_1 = proj_1.path[0].id
        serialized_1 = serialize_message(sys_msgs_1[0])

        # Turn 2: continuing session (parent_id is not None) must not rebuild prompt or scan skills.
        calls["sections"] = 0
        calls["skills"] = 0
        second = await agent_route.run(
            RunRequest(session_id=session_id, operation_id=str(uuid4()), request="继续"),
            _FakeRequest(),
        )
        assert calls == {"sections": 0, "skills": 0}
        await service.runs.finish_run(session_id, second.run.id, "completed")

        proj_2 = await service.queries.get_projection(session_id, second.run.request_entry_id)
        sys_msgs_2 = [m for m in proj_2.context.messages if isinstance(m, SystemMessage)]
        assert len(sys_msgs_2) == 1
        assert proj_2.path[0].id == root_entry_id_1
        assert serialize_message(sys_msgs_2[0]) == serialized_1
    finally:
        await database.close()


async def test_accept_send_lazy_factory_skips_replay_and_validates_credentials(tmp_path: Path):
    database, service = await _open_service(tmp_path)
    try:
        session_id = str(uuid4())
        await service.create_session(session_id, "lazy-factory")

        built = 0

        def factory() -> SystemMessage:
            nonlocal built
            built += 1
            return SystemMessage(role="system", content="", sections={"persona": "p"}, timestamp=100)

        op_id = str(uuid4())
        first = await service.accept_send(
            SendCommand(operation_id=op_id, session_id=session_id, request=SendRequest(text="首轮")),
            system_message=factory,
        )
        assert built == 1
        await service.runs.finish_run(session_id, first.run.id, "completed")

        # Idempotent replay on the same operation_id must not invoke factory again.
        replay = await service.accept_send(
            SendCommand(operation_id=op_id, session_id=session_id, request=SendRequest(text="首轮")),
            system_message=factory,
        )
        assert not replay.created
        assert built == 1

        # Continuing turn must not invoke factory.
        second = await service.accept_send(
            SendCommand(operation_id=str(uuid4()), session_id=session_id, request=SendRequest(text="次轮")),
            system_message=factory,
        )
        assert built == 1
        await service.runs.finish_run(session_id, second.run.id, "completed")

        # Backward-compat: eager SystemMessage is still accepted and credential-checked on continuing turns.
        with pytest.raises(CredentialDetected):
            await service.accept_send(
                SendCommand(operation_id=str(uuid4()), session_id=session_id, request=SendRequest(text="安全")),
                system_message=SystemMessage(role="system", content="top-secret", timestamp=200),
                credentials=("top-secret",),
            )

        # Credential check also runs when a lazy factory resolves on a brand-new session.
        new_session_id = str(uuid4())
        await service.create_session(new_session_id, "lazy-cred")
        with pytest.raises(CredentialDetected):
            await service.accept_send(
                SendCommand(operation_id=str(uuid4()), session_id=new_session_id, request=SendRequest(text="安全")),
                system_message=lambda: SystemMessage(role="system", content="top-secret", timestamp=300),
                credentials=("top-secret",),
            )
    finally:
        await database.close()
