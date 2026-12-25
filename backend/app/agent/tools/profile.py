from app.agent.tool import AgentTool, ToolDeclaration
from app.agent.tools import common as C
from app.application.business.profile import ProfileService
from app.domain.business.models import (
    BusinessContext,
    BusinessModel,
    ProfileProposalArguments,
    ProfileStatusArguments,
)

GET_PROFILE_DESCRIPTION = "读取已保存的个人画像，返回 version 与 content；未建档时两者均为 null。"
PREPARE_PROFILE_UPDATE_DESCRIPTION = '整理完整画像并创建待确认快照；传入 profile_id=1、base_profile_version 与完整 payload，payload 必须包含 height_cm、body_weight_kg 两个有限正数及 body_weight_measured_on 日期或 null，连同其余字段共十二键，gender 取值为 male 或 female、未知为 null；身高体重由用户提供，更新体重时未提供本次测量日期则日期为 null。返回 proposal_id、profile_id、base_profile_version 及 payload。base_profile_version 必须是 get_profile 返回的 version 原值：已建档时为正整数，未建档时该键必须存在且值为 JSON null；参数预处理仅将该字段的精确字符串 "None" 转为 null，其他字段和值保持原样，禁止使用 "null"、0 或省略。结果节点持久化后由后端绑定为展示消息，完整画像由该结果展示，无需重复输出；本工具不保存画像，须等待用户点击该快照的确认按钮。'
GET_PROFILE_UPDATE_STATUS_DESCRIPTION = "查询画像快照的保存状态；输入 proposal_id，返回 proposal_id、status、result。status 为 pending / processing / saved / invalidated / conflicted，仅 saved 时 result 为完整保存结果，其他状态为 null。保存结果未知时以此核对原操作。"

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
