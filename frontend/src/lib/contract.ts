import type { components as ApiComponents, paths as ApiPaths } from "./api.generated";
import type { components as SseComponents } from "./sse.generated";

type ApiSchema = ApiComponents["schemas"];
type SseSchema = SseComponents["schemas"];

// REST types derived from OpenAPI 3.1 generated schemas
export type SessionWire = ApiSchema["SessionResponse"];
export type SessionListWire = ApiSchema["SessionListResponse"];
export type SessionDeleteWire = ApiSchema["SessionDeleteResponse"];
export type SessionCreateBody = ApiSchema["CreateSessionRequest"];
export type SessionRunWire = ApiSchema["SessionRunResponse"];
export type SessionRunListWire = ApiSchema["SessionRunListResponse"];
export type HistoryRunWire = SessionRunWire;

export type RunStatusWire = SessionRunWire["status"];
export type RunStopReasonWire = NonNullable<SessionRunWire["stop_reason"]>;

export type AttachmentUploadWire = ApiSchema["AttachmentUpload"];
export type AttachmentReferenceWire = ApiSchema["AttachmentReference"];
export type AttachmentInputWire = AttachmentUploadWire | AttachmentReferenceWire;
export type AttachmentWire = ApiSchema["AttachmentResponse"];
export type AttachmentContentWire = ApiSchema["AttachmentContentResponse"];

export type SteeringInputWire = ApiSchema["SteeringInputResponse"];
export type SteeringStatusWire = SteeringInputWire["status"];
export type DiscardReasonWire = NonNullable<SteeringInputWire["reason"]>;
export type SteeringBody = ApiSchema["SteeringRequest"];
export type SteeringReceiveWire = ApiSchema["SteeringReceiveResponse"];
export type SteeringReceiveStatusWire = SteeringReceiveWire["status"];
export type SteeringWithdrawBody = ApiSchema["WithdrawRequest"];
export type SteeringWithdrawWire = ApiSchema["SteeringWithdrawResponse"];
export type HistorySteeringWire = ApiSchema["HistorySteeringResponse"];
export type RunSteeringItemWire = HistorySteeringWire;
export type RunSteeringListWire = ApiSchema["RunSteeringListResponse"];

export type ReActRunBody = ApiSchema["RunRequest"];
export type EditRunBody = ApiSchema["EditPayload"];
export type RegenerateRunBody = ApiSchema["RegeneratePayload"];
export type SendRunRepeatWire = ApiSchema["SendResultResponse"];

export type OperationQueryWire = ApiSchema["OperationQueryResponse"];
export type OperationKindWire = NonNullable<OperationQueryWire["kind"]>;

export type ClientAttemptBody = ApiSchema["ClientAttemptPayload"];
export type ClientTerminalKindWire = ClientAttemptBody["client_terminal_kind"];
export type ClientAttemptReceiptWire = ApiSchema["ClientAttemptReceiptResponse"];

export type PublicMessageWire = ApiSchema["HistoryMessageEntryResponse"]["message"];
export type HistoryEntryWire = ApiSchema["SessionHistoryResponse"]["entries"][number];
export type SessionHistoryWire = ApiSchema["SessionHistoryResponse"];

export type ProfileContentWire = ApiSchema["ProfileContent"];
export type ProfileResponseWire = ApiSchema["ProfileResponse"];
export type ProfileSaveResultWire = ApiSchema["ProfileSaveResult"];

export type MemoryWikiEntryWire = ApiSchema["MemoryWikiEntry"];
export type MemoryKindWire = MemoryWikiEntryWire["kind"];
export type MemoryPreviewResponseWire = ApiSchema["MemoryPreviewResponse"];

export type WorkoutSetWire = ApiSchema["WorkoutSet"];
export type WorkoutExerciseWire = ApiSchema["WorkoutExercise"];
export type WorkoutContentWire = ApiSchema["WorkoutContent"];
export type WorkoutRecordWire = ApiSchema["WorkoutRecord"];
export type WorkoutSaveResultWire = ApiSchema["WorkoutSaveResult"];
export type WorkoutListWire = ApiSchema["WorkoutListResult"];
export type WorkoutLoadConvention = NonNullable<WorkoutExerciseWire["load_convention"]>;

export type PlanExerciseWire = ApiSchema["PlanExercise"];
export type PlanDayWire = ApiSchema["PlanDay"];
export type PlanContentWire = ApiSchema["PlanContent"];
export type CurrentPlanWire = ApiSchema["CurrentPlan"];
export type PlanRecordWire = ApiSchema["PlanRecord"];
export type PlanListWire = PlanRecordWire[];
export type PlanSaveResultWire = ApiSchema["PlanSaveResult"];
export type PlanLoadConvention = NonNullable<PlanExerciseWire["load_convention"]>;
export type PlanFieldErrorWire = ApiSchema["BusinessFieldError"];

export type SaveConfirmationRequestWire = ApiSchema["SaveConfirmationWire"];
export type ConfirmationErrorWire = ApiSchema["ConfirmationErrorResponse"];
export type ConfirmationOperationWire = ApiSchema["ConfirmationOperationResponse"];
export type SaveConfirmationOperationWire = ConfirmationOperationWire;
export type ConfirmationSaveResultWire = NonNullable<ConfirmationOperationWire["result"]>;
export type ConfirmationBusinessKindWire = ConfirmationOperationWire["business_kind"];
export type ConfirmationStatusWire = ConfirmationOperationWire["status"];
export type PendingProposalReferenceWire = ApiSchema["PendingProposalReferenceResponse"];
export type PendingProposalStatusWire = PendingProposalReferenceWire["status"];

export type ModelApi = "openai-completions" | "anthropic-messages";
export type ModelThinking = ApiSchema["ProviderStatusResponse"]["thinking"];
export type ModelMaxTokens = ApiSchema["ProviderStatusResponse"]["max_tokens"];
export type ModelContextWindow = ApiSchema["ProviderStatusResponse"]["context_window"];
export type ProviderWriteBody = Omit<ApiSchema["ProviderWriteBody"], "api"> & { api: ModelApi };
export type ProviderStatusWire = Omit<ApiSchema["ProviderStatusResponse"], "api"> & { api: ModelApi | null };
export type ProviderTestWire = ApiSchema["ProviderTestResponse"];

// Agent Harness observability REST types
export type UsageTokensWire = ApiSchema["UsageTokensResponse"];
export type UsageSummaryWire = ApiSchema["UsageSummaryResponse"];
export type SystemPromptSnapshotWire = ApiSchema["SystemPromptSnapshotResponse"];
export type ContextWindowBreakdownWire = ApiSchema["ContextWindowBreakdown"];
export type CompactionSummaryMetaWire = ApiSchema["CompactionSummaryMetaResponse"];
export type SessionContextWire = ApiSchema["SessionContextResponse"];
export type CacheObservationItemWire = ApiSchema["CacheObservationItemResponse"];
export type CacheObservationListWire = ApiSchema["CacheObservationListResponse"];
export type TraceRunSummaryWire = ApiSchema["TraceRunSummaryResponse"];
export type TraceAgentRunSpanWire = ApiSchema["TraceAgentRunSpanResponse"];
export type TraceTurnSpanWire = ApiSchema["TraceTurnSpanResponse"];
export type TraceModelSpanWire = ApiSchema["TraceModelSpanResponse"];
export type TraceToolSpanWire = ApiSchema["TraceToolSpanResponse"];
export type TraceCompactionSpanWire = ApiSchema["TraceCompactionSpanResponse"];
export type RunCompactionItemWire = ApiSchema["RunCompactionItemResponse"];
export type RunTraceWire = ApiSchema["RunTraceResponse"];
export type TraceSpanWire = RunTraceWire["spans"][number];
export type AssistantEntryDetailWire = ApiSchema["AssistantEntryDetailResponse"];
export type ToolResultEntryDetailWire = ApiSchema["ToolResultEntryDetailResponse"];
export type SystemEntryDetailWire = ApiSchema["SystemEntryDetailResponse"];
export type CompactionEntryDetailWire = ApiSchema["CompactionEntryDetailResponse"];
export type CustomMessageEntryDetailWire = ApiSchema["CustomMessageEntryDetailResponse"];
export type EntryDetailWire = ApiPaths["/api/sessions/{session_id}/entries/{entry_id}/detail"]["get"]["responses"]["200"]["content"]["application/json"];
export type ContextStreamItemWire = ApiSchema["ContextStreamItemResponse"];
export type ContextStreamToolWire = ApiSchema["ContextStreamToolResponse"];
export type ContextStreamWire = ApiSchema["ContextStreamResponse"];
export type ModelSpanDetailWire = ApiSchema["ModelSpanDetailResponse"];
export type ToolSpanDetailWire = ApiSchema["ToolSpanDetailResponse"];
export type CompactionSpanDetailWire = ApiSchema["CompactionSpanDetailResponse"];
export type SpanDetailWire = ApiPaths["/api/sessions/{session_id}/runs/{run_id}/spans/{span_id}/detail"]["get"]["responses"]["200"]["content"]["application/json"];

// SSE event types derived from Pydantic JSON Schema
export type ReActContent =
  | SseSchema["PublicTextContent"]
  | SseSchema["PublicThinkingContent"]
  | SseSchema["PublicToolCallContent"];
export type PublicAssistantContent = ReActContent;
export type ReActUpdateType = SseSchema["SseMessageUpdateData"]["update_type"];
export type ReActStopReason = SseSchema["SseMessageEndData"]["stop_reason"];
export type ReActEvent = SseSchema["SseEventEnvelope"];

export type SteeringStatus =
  | { status: "consumed"; entry_id: string; reason: null }
  | { status: "withdrawn"; entry_id: null; reason: null }
  | { status: "discarded"; entry_id: null; reason: DiscardReasonWire };

// SSE response headers & client-only tool_result JSON contracts
export interface AgentStreamHeaders { session_id: string; operation_id: string; run_id: string; request_entry_id: string; }

export type ProfileProposalStatusWire = "pending" | "processing" | "saved" | "invalidated" | "conflicted";
export type WorkoutProposalStatusWire = ProfileProposalStatusWire;
export interface ProfileProposalArgumentsWire { profile_id: number; base_profile_version: number | null; payload: ProfileContentWire; }
export interface ProfileProposalWire extends ProfileProposalArgumentsWire { proposal_id: string; }
export interface ProfileSaveArgumentsWire { proposal_id: string; display_entry_id: string; confirmation_entry_id: string; }
export interface ProfileStatusArgumentsWire { proposal_id: string; }
export interface ProfileStatusResultWire { proposal_id: string; status: ProfileProposalStatusWire; result: ProfileSaveResultWire | null; }

export interface WorkoutProposalWire { proposal_id: string; performed_on: string; base_workout_id: string | null; base_workout_version: number | null; payload: WorkoutContentWire; }
export interface WorkoutStatusResultWire { proposal_id: string; status: WorkoutProposalStatusWire; result: WorkoutSaveResultWire | null; }

export interface PlanGetArgumentsWire { plan_id: string; }
export interface PlanProposalArgumentsWire { base_profile_version: number; base_plan_id: string | null; payload: PlanContentWire; }
export interface PlanProposalWire extends PlanProposalArgumentsWire { proposal_id: string; }
export interface PlanImportArgumentsWire { base_profile_version: number | null; base_plan_id: string | null; payload: PlanContentWire; }
export type PlanAdjustmentArgumentsWire = PlanImportArgumentsWire;
export interface PlanImportProposalWire extends PlanImportArgumentsWire { proposal_id: string; preparation_kind: "import"; }
export interface PlanAdjustmentProposalWire extends PlanAdjustmentArgumentsWire { proposal_id: string; preparation_kind: "adjustment"; }
export type PreparedPlanProposalWire = PlanProposalWire | PlanImportProposalWire | PlanAdjustmentProposalWire;
export type PlanSaveArgumentsWire = ProfileSaveArgumentsWire;
export type PlanStatusArgumentsWire = ProfileStatusArgumentsWire;
export type PlanStatusResultWire =
  | { proposal_id: string; status: "saved"; result: PlanSaveResultWire }
  | { proposal_id: string; status: "pending" | "processing" | "invalidated" | "conflicted"; result: null };

export type PlanBusinessErrorCode =
  | "plan_not_found" | "plan_proposal_not_found" | "plan_proposal_invalidated" | "plan_save_processing"
  | "plan_version_conflict" | "profile_required" | "profile_version_conflict" | "plan_confirmation_invalid"
  | "plan_access_denied" | "proposal_already_saved" | "session_not_found";
export type PlanBusinessErrorWire =
  | { code: "invalid_business_payload"; message: string; errors: PlanFieldErrorWire[] }
  | { code: PlanBusinessErrorCode; message: string };

export type ErrorCode =
  | "host_forbidden" | "origin_forbidden" | "session_not_found" | "run_not_found" | "steering_not_found"
  | "entry_not_found" | "invalid_target_entry" | "session_conflict" | "session_mismatch" | "run_busy"
  | "run_closed" | "operation_conflict" | "confirmation_not_found" | "steering_consumption_conflict"
  | "incomplete_tool_chain" | "workout_not_found" | "profile_proposal_not_found" | "profile_proposal_invalidated"
  | "profile_update_processing" | "profile_version_conflict" | "profile_confirmation_invalid" | "profile_access_denied"
  | "plan_not_found" | "plan_proposal_not_found" | "plan_proposal_invalidated" | "plan_save_processing"
  | "plan_version_conflict" | "profile_required" | "plan_confirmation_invalid" | "plan_access_denied"
  | "proposal_already_saved" | "attachment_format_invalid" | "attachment_size_exceeded" | "attachment_not_found"
  | "attachment_access_denied" | "attachment_conflict" | "invalid_request" | "invalid_business_payload"
  | "credential_detected" | "model_not_configured" | "rate_limited" | "capacity_exceeded"
  | "service_unavailable" | "internal_error";
