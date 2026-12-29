import asyncio
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException
from fastapi.exceptions import RequestValidationError

from app.agent.cloud_trace import CloudTraceExporter, load_cloud_trace_config
from app.agent.prompts import SYSTEM_PROMPT as SYSTEM_PROMPT
from app.agent.telemetry import connect_trace_store
from app.agent.tool import CredentialDetectedError as CredentialDetectedError
from app.application.business.catalog import Catalog
from app.application.business.confirmation import ConfirmationService
from app.application.business.coordination import ReplacementCoordinator
from app.application.business.retrieval_runtime import ActionRetrievalRuntime
from app.application.business.service import BusinessService
from app.application.health.service import SleepSyncService
from app.application.memory.dreamer import DreamService
from app.application.memory.scheduler import DreamScheduler
from app.application.memory.store import MemoryStore
from app.application.session.coordination import (
    COMPACTION_FAILED_MESSAGE as COMPACTION_FAILED_MESSAGE,
)
from app.application.session.coordination import (
    CONTEXT_BUDGET_EXCEEDED_MESSAGE as CONTEXT_BUDGET_EXCEEDED_MESSAGE,
)
from app.application.session.coordination import (
    CONTEXT_OVERFLOW_MESSAGE as CONTEXT_OVERFLOW_MESSAGE,
)
from app.application.session.coordination import (
    MODEL_OUTPUT_LIMIT_MESSAGE as MODEL_OUTPUT_LIMIT_MESSAGE,
)
from app.application.session.coordination import (
    PROVIDER_QUOTA_EXCEEDED_MESSAGE as PROVIDER_QUOTA_EXCEEDED_MESSAGE,
)
from app.application.session.coordination import publish_terminal as publish_terminal
from app.application.session.coordination import retire as retire
from app.application.session.coordination import terminal_decision as terminal_decision
from app.application.session.runtime import (
    accepting_runs,
    coordination,
    reset_fault_closure,
    runs,
    runs_lock,
)
from app.application.session.runtime import active as active
from app.application.session.runtime import is_fault_closed as is_fault_closed
from app.application.session.runtime import session_run_limits as session_run_limits
from app.application.session.service import SessionService
from app.application.session.steering import SteeringCoordinator
from app.domain.business.errors import BusinessError
from app.domain.session.attachments import AttachmentError
from app.health_config import wearable_secrets
from app.infrastructure.persistence.sqlite.business_repository import (
    SqliteBusinessRepository,
)
from app.infrastructure.persistence.sqlite.database import open_database
from app.infrastructure.persistence.sqlite.repository import SqliteSessionRepository
from app.interfaces.http_api import client_attempts, errors
from app.interfaces.http_api.contracts import ProviderWriteBody as ProviderWriteBody
from app.interfaces.http_api.contracts import RunRequest as RunRequest
from app.interfaces.http_api.projections import history_entry as history_entry
from app.interfaces.http_api.projections import public_content as public_content
from app.interfaces.http_api.projections import public_message as public_message
from app.interfaces.http_api.projections import (
    public_text_visible as public_text_visible,
)
from app.interfaces.http_api.projections import (
    public_tool_execution_end as public_tool_execution_end,
)
from app.interfaces.http_api.projections import (
    public_tool_execution_update as public_tool_execution_update,
)
from app.interfaces.http_api.routes import (
    agent,
    business,
    health,
    memory,
    observability,
    provider,
    sessions,
)
from app.interfaces.http_api.security import ALLOWED_HOSTS as ALLOWED_HOSTS
from app.interfaces.http_api.security import FRONTEND_PORT as FRONTEND_PORT
from app.interfaces.http_api.security import AttachmentBodyLimit, check_boundary
from app.interfaces.http_api.stream import RunState as RunState
from app.model_config import ModelNotConfigured, saved_api_key

_health_service: SleepSyncService | None = None


def retrieval_secret() -> str | None:
    value = os.environ.get("RERANKER_API_KEY")
    return value if value and value.strip() else None
def health_secrets() -> tuple[str, ...]:
    runtime = _health_service.runtime_secrets() if _health_service is not None else ()
    return wearable_secrets(runtime)
def active_secrets(session_id: str | None = None) -> tuple[str, ...]:
    current = saved_api_key()
    with runs_lock:
        states = list(runs.values())
    held = [s for st in states if session_id is None or str(st.session_id) == str(session_id) for s in st.secrets]
    return tuple(s for s in (current, retrieval_secret(), *health_secrets(), *held) if s)
@asynccontextmanager
async def lifespan(app: FastAPI):
    global _health_service
    reset_fault_closure()
    database = await open_database()
    service = SessionService(SqliteSessionRepository(database))
    await service.runs.recover_interrupted()
    memory_store = MemoryStore(database)
    service.attach_memory(memory_store)
    await memory_store.recover_interrupted_dreams()
    for existing_session in await service.queries.list_sessions():
        await memory_store.sync_session_entries(existing_session.id)
    dream_service = DreamService(memory_store, service.queries)
    dream_scheduler = DreamScheduler(memory_store, dream_service, service.queries)
    business_repo = SqliteBusinessRepository(database)
    catalog, replacements, retrieval = Catalog.load(), ReplacementCoordinator(), ActionRetrievalRuntime()
    health_service = SleepSyncService()
    _health_service = health_service
    business_svc = BusinessService(business_repo, catalog, service.queries, replacements, retrieval, health=health_service)
    service.attach_snapshots(business_svc.proposals)
    confirmations = ConfirmationService(business_repo, service.queries, service.operations, service.entries, business_svc)
    await business_repo.recover_interrupted_saves()
    await business_repo.recover_interrupted_workout_saves()
    await business_repo.recover_interrupted_plan_saves()
    await confirmations.recover_interrupted()
    async with business_repo.transaction():
        await business_repo.replace_exercises(catalog.all())
    trace_store, cloud_trace = await connect_trace_store(), CloudTraceExporter.create(load_cloud_trace_config())
    loop, executor = asyncio.get_running_loop(), ThreadPoolExecutor(max_workers=1)
    for k, v in {
        "trace_store": trace_store, "cloud_trace": cloud_trace, "session_service": service,
        "session_queries": service.queries, "session_entries": service.entries, "session_runs": service.runs,
        "session_operations": service.operations, "session_attachments": service.attachments,
        "active_secrets": active_secrets, "retrieval_secret": retrieval_secret, "health_secrets": health_secrets,
        "health": health_service, "steering": SteeringCoordinator(service, service.operations, service.runs),
        "business": business_svc, "business_repository": business_repo, "confirmations": confirmations,
        "database": database, "replacements": replacements, "retrieval": retrieval, "loop": loop, "executor": executor,
        "memory": memory_store, "dream_service": dream_service, "dream_scheduler": dream_scheduler,
    }.items():
        setattr(app.state, k, v)
    coordination.clear()
    accepting_runs.set()
    dream_scheduler.start()
    try:
        yield
    finally:
        accepting_runs.clear()
        await dream_scheduler.aclose()
        with runs_lock:
            states = list(runs.values())
        for st in states:
            st.control.request_cancel("cancelled")
            if st.coordinator is not None:
                st.coordinator.close(str(st.run_id))
        while True:
            with runs_lock:
                tasks = list(coordination)
            if not tasks:
                break
            await asyncio.gather(*tasks, return_exceptions=True)
        await loop.run_in_executor(None, executor.shutdown, True)
        if cloud_trace is not None:
            cloud_trace.close(cloud_trace.close_timeout_seconds)
        await retrieval.close()
        try:
            await health_service.aclose()
        finally:
            _health_service = None
        if trace_store is not None:
            await trace_store.close()
        await database.close()
app = FastAPI(lifespan=lifespan)
for exc_cls, handler in (
    (RequestValidationError, errors.invalid_request), (HTTPException, errors.http_error),
    (BusinessError, errors.business_error), (ValueError, errors.attachment_metadata_error),
    (AttachmentError, errors.attachment_error), (OSError, errors.attachment_native_error),
    (UnicodeDecodeError, errors.attachment_native_error), (Exception, errors.internal_error),
    (ModelNotConfigured, errors.model_not_configured),
):
    app.add_exception_handler(exc_cls, handler)
app.add_middleware(AttachmentBodyLimit)
for mod in (provider, sessions, business, agent, client_attempts, health, memory, observability):
    app.include_router(mod.router, dependencies=[Depends(check_boundary)])
