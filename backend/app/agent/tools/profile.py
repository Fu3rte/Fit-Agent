from app.agent.tool import AgentTool, ToolDeclaration
from app.agent.tools import common as C
from app.application.business.profile import ProfileService
from app.domain.business.models import (
    BusinessContext,
    BusinessModel,
    ProfileProposalArguments,
    ProfileStatusArguments,
)

GET_PROFILE_DESCRIPTION = "读取已保存的个人画像，返回 version 与 content；未建档时均为 null。"
PREPARE_PROFILE_UPDATE_DESCRIPTION = "创建完整六键画像（goal/experience/gender/height_cm/body_weight_kg/body_weight_measured_on）的待确认快照（不保存）。profile_id 固定为 1，base_profile_version 取 get_profile 返回值（未建档为 null）；height_cm/body_weight_kg 为有限正数，body_weight_measured_on 为 YYYY-MM-DD 或 null，gender 为 male/female 或 null。"
GET_PROFILE_UPDATE_STATUS_DESCRIPTION = "按原 proposal_id 只读核对画像快照状态（pending/processing/saved/invalidated/conflicted），仅 saved 返回完整固定结果。"

class GetProfileArguments(BusinessModel):
    pass

_SPECS = (
    C.ToolSpec("get_profile", GET_PROFILE_DESCRIPTION, GetProfileArguments),
    C.ToolSpec("prepare_profile_update", PREPARE_PROFILE_UPDATE_DESCRIPTION, ProfileProposalArguments, execution_mode="sequential", prepare_arguments=C.normalize_null_literals("base_profile_version")),
    C.ToolSpec("get_profile_update_status", GET_PROFILE_UPDATE_STATUS_DESCRIPTION, ProfileStatusArguments),
)

def profile_tool_declarations() -> list[ToolDeclaration]:
    return C.declarations(_SPECS)

def bind_profile_tools(service: ProfileService, context: BusinessContext, call: C.MainLoopCall, prepared: dict[str, str]) -> dict[str, AgentTool]:
    frozen = C.freeze_context(context)
    return C.make_tools(_SPECS, {
        "get_profile": lambda _i, _p, _s, _u: C.business_result(service.get_profile(), call),
        "prepare_profile_update": lambda tid, p, sig, _u: C.business_result(service.prepare_profile_update(frozen, p, sig), call, lambda prop: prepared.__setitem__(tid, prop.proposal_id)),
        "get_profile_update_status": lambda _i, p, sig, _u: C.business_result(service.get_profile_update_status(frozen, p.proposal_id, sig), call),
    })
