from app.agent.tool import AgentTool, ToolDeclaration
from app.agent.tools.common import MainLoopCall
from app.agent.tools.dates import bind_date_tools, date_tool_declarations
from app.agent.tools.exercises import bind_exercise_tools, exercise_tool_declarations
from app.agent.tools.health import bind_health_tools, health_tool_declarations
from app.agent.tools.memory import bind_memory_tools, memory_tool_declarations
from app.agent.tools.pending_proposals import (
    bind_pending_proposal_tools,
    pending_proposal_tool_declarations,
)
from app.agent.tools.plan_import import (
    bind_plan_import_tools,
    plan_import_tool_declarations,
)
from app.agent.tools.plans import bind_plan_tools, plan_tool_declarations
from app.agent.tools.profile import bind_profile_tools, profile_tool_declarations
from app.agent.tools.workouts import bind_workout_tools, workout_tool_declarations
from app.application.business.service import BusinessService
from app.application.memory.store import MemoryStore
from app.domain.business.models import BusinessContext


def business_tool_declarations() -> list[ToolDeclaration]:
    profile = profile_tool_declarations()
    return [
        profile[0], *exercise_tool_declarations(), *date_tool_declarations(),
        *profile[1:], *pending_proposal_tool_declarations(), *workout_tool_declarations(),
        *plan_tool_declarations(), *plan_import_tool_declarations(), *health_tool_declarations(),
        *memory_tool_declarations(),
    ]


def bind_business_tools(
    service: BusinessService, context: BusinessContext, call: MainLoopCall,
    prepared: dict[str, str], workout_prepared: dict[str, str],
    plan_prepared: dict[str, str] | None = None,
    memory: MemoryStore | None = None,
) -> dict[str, AgentTool]:
    profile = bind_profile_tools(service.profile, context, call, prepared)
    plan_registry = {} if plan_prepared is None else plan_prepared
    bound = {
        "get_profile": profile["get_profile"],
        **bind_exercise_tools(service, call),
        **bind_date_tools(context),
        **{k: v for k, v in profile.items() if k != "get_profile"},
        **bind_pending_proposal_tools(service.proposals, context, call),
        **bind_workout_tools(service.workouts, context, call, workout_prepared),
        **bind_plan_tools(service.plans, context, call, plan_registry),
        **bind_plan_import_tools(service.plans, context, call, plan_registry),
        **bind_health_tools(service.health, context, call),
    }
    if memory is not None:
        bound.update(bind_memory_tools(memory, context, call))
    return bound
