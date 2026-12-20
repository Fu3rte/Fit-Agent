export type RunStatusWire = "running" | "completed" | "failed" | "cancelled" | "interrupted";
export type RunStopReasonWire = "model_timeout" | "tool_timeout" | "run_timeout" | "cancelled" | "slow_consumer" | "output_too_large";
export type SteeringStatusWire = "pending" | "consumed" | "withdrawn" | "discarded";
export type DiscardReasonWire = "completed" | "failed" | "cancelled" | "interrupted";
export type OperationKindWire = "send" | "edit" | "regenerate" | "steering";
export type SteeringReceiveStatusWire = "accepted" | SteeringStatusWire;
export type ClientTerminalKindWire = "completed" | "failed" | "cancelled" | "disconnected" | "unknown";
export type ReActStopReason = "stop" | "toolUse" | "length" | "error" | "aborted";
export type ProfileProposalStatusWire = "pending" | "processing" | "saved" | "invalidated" | "conflicted";
export type WorkoutProposalStatusWire = ProfileProposalStatusWire;
export type WorkoutLoadConvention = "per_implement" | "barbell_total" | "machine_display" | "plates_total" | "per_side" | "added_weight" | "assistance_weight";
export type PlanLoadConvention = WorkoutLoadConvention;
export type ConfirmationBusinessKindWire = "profile" | "plan" | "workout";
export type ConfirmationStatusWire = "processing" | "saved" | "failed";
export type PendingProposalStatusWire = "pending" | "processing";
export type ModelApi = "openai-completions" | "anthropic-messages";

export interface SessionWire { session_id: string; title: string; active_leaf_id: string | null; created_at: number; updated_at: number; }
export interface SessionRunWire {
  session_id: string; run_id: string; request_entry_id: string; last_entry_id: string | null;
  status: RunStatusWire; started_at: number; finished_at: number | null;
  error_code: string | null; error_message: string | null; stop_reason: RunStopReasonWire | null;
}
export interface AttachmentUploadWire { kind: "upload"; attachment_id: string; file_name: string; data_base64: string; }
export interface AttachmentReferenceWire { kind: "reference"; attachment_id: string; }
export type AttachmentInputWire = AttachmentUploadWire | AttachmentReferenceWire;
export interface AttachmentWire { attachment_id: string; file_name: string; size_bytes: number; created_at: number; }
export interface AttachmentContentWire extends AttachmentWire { text: string; }

export interface SteeringInputWire {
  session_id: string; run_id: string; steering_id: string; status: SteeringStatusWire;
  entry_id: string | null; reason: DiscardReasonWire | null; created_at: number; updated_at: number;
  attachments: AttachmentWire[];
}
export interface SessionCreateBody { session_id: string; title: string; }
export interface ReActRunBody { session_id: string; operation_id: string; request: string; attachments: AttachmentInputWire[]; }
export interface EditRunBody { session_id: string; operation_id: string; target_entry_id: string; request: string; attachments?: AttachmentInputWire[]; }
export interface RegenerateRunBody { session_id: string; operation_id: string; target_entry_id: string; }
export interface SendRunRepeatWire { operation_id: string; session_id: string; run_id: string; request_entry_id: string; status: RunStatusWire; }
export interface SteeringBody { session_id: string; operation_id: string; message: string; attachments: AttachmentInputWire[]; }
export interface SteeringReceiveWire {
  operation_id: string; session_id: string; run_id: string; steering_id: string;
  created: boolean; status: SteeringReceiveStatusWire; entry_id: string | null; reason: DiscardReasonWire | null;
}
export interface SteeringWithdrawBody { session_id: string; }
export interface SteeringWithdrawWire {
  session_id: string; run_id: string; steering_id: string; status: "withdrawn" | "discarded";
  entry_id: string | null; reason: DiscardReasonWire | null;
}
export interface OperationQueryWire {
  operation_id: string; session_id: string; accepted: boolean;
  kind: OperationKindWire | null; run: SessionRunWire | null; steering: SteeringInputWire | null;
}
export interface AgentStreamHeaders { session_id: string; operation_id: string; run_id: string; request_entry_id: string; }
export interface ClientAttemptBody {
  session_id: string; operation_id: string; run_id: string | null; client_attempt_id: string;
  attempt_kind: "send"; client_terminal_kind: ClientTerminalKindWire;
  client_duration_ms?: number; client_first_text_ms?: number;
}
export type ClientAttemptReceiptWire =
  | { status: "recorded"; observation_id: string }
  | { status: "duplicate"; observation_id: string }
  | { status: "skipped"; observation_id: string; reason: "cloud_unavailable" };

export interface SessionListWire { sessions: SessionWire[]; }
export interface SessionDeleteWire { session_id: string; deleted: true; }
export type PublicAssistantContent = ReActContent;
export type PublicMessageWire =
  | { role: "system" }
  | { role: "user"; text: string; timestamp: number; attachments: AttachmentWire[] }
  | { role: "assistant"; content: PublicAssistantContent[]; stop_reason: ReActStopReason; timestamp: number }
  | { role: "toolResult"; tool_call_id: string; tool_name: string; content: string; is_error: boolean; timestamp: number };

interface HistoryEntryBase { entry_id: string; parent_id: string | null; run_id: string | null; created_at: number; }
export type HistoryEntryWire =
  | (HistoryEntryBase & { type: "message"; message: PublicMessageWire })
  | (HistoryEntryBase & { type: "compaction" })
  | (HistoryEntryBase & { type: "custom_message" });
export type HistoryRunWire = SessionRunWire;
export interface HistorySteeringWire {
  session_id: string; run_id: string; steering_id: string; text: string; attachments: AttachmentWire[];
  timestamp: number; status: SteeringStatusWire; entry_id: string | null; reason: DiscardReasonWire | null;
  created_at: number; updated_at: number;
}

export interface ProfileContentWire {
  goal: string | null; experience: string | null; environment: string | null; availability: string | null;
  health_notes: string | null; movement_restrictions: string | null;
  unavailable_equipment: string[] | null; forbidden_exercise_ids: string[] | null;
  height_cm: number; body_weight_kg: number; body_weight_measured_on: string | null;
}
export interface ProfileResponseWire { version: number | null; content: ProfileContentWire | null; }
export interface ProfileProposalArgumentsWire { profile_id: number; base_profile_version: number | null; payload: ProfileContentWire; }
export interface ProfileProposalWire extends ProfileProposalArgumentsWire { proposal_id: string; }
export interface ProfileSaveArgumentsWire { proposal_id: string; display_entry_id: string; confirmation_entry_id: string; }
export interface ProfileSaveResultWire { proposal_id: string; profile_id: number; version: number; content: ProfileContentWire; saved_at: number; }
export interface ProfileStatusArgumentsWire { proposal_id: string; }
export interface ProfileStatusResultWire { proposal_id: string; status: ProfileProposalStatusWire; result: ProfileSaveResultWire | null; }

export interface WorkoutSetWire { reps: number | null; weight_kg: number | null; duration_seconds: number | null; }
export interface WorkoutExerciseWire { exercise_id: string | null; name: string; load_convention: WorkoutLoadConvention | null; sets: WorkoutSetWire[]; }
export interface WorkoutContentWire { exercises: WorkoutExerciseWire[]; notes: string | null; }
export interface WorkoutRecordWire { id: string; performed_on: string; version: number; content: WorkoutContentWire; created_at: number; updated_at: number; }
export interface WorkoutProposalWire { proposal_id: string; performed_on: string; base_workout_id: string | null; base_workout_version: number | null; payload: WorkoutContentWire; }
export interface WorkoutSaveResultWire extends WorkoutRecordWire { proposal_id: string; saved_at: number; }
export interface WorkoutStatusResultWire { proposal_id: string; status: WorkoutProposalStatusWire; result: WorkoutSaveResultWire | null; }
export interface WorkoutListWire { items: WorkoutRecordWire[]; page: number; page_size: number; total: number; }

export interface PlanExerciseWire {
  exercise_id: string | null; name: string; sets: number | null; reps: number | null;
  duration_seconds: number | null; weight_kg: number | null; load_convention: PlanLoadConvention | null; rest_seconds: number | null;
}
export interface PlanDayWire { kind: "training" | "rest"; focus: string | null; exercises: PlanExerciseWire[]; notes: string | null; }
export interface PlanContentWire { repeat: boolean | null; days: PlanDayWire[]; notes: string | null; suggested_fields: string[]; }
export type CurrentPlanWire = { id: null; content: null } | { id: string; content: PlanContentWire };
export interface PlanRecordWire { id: string; is_current: boolean; created_at: number; content: PlanContentWire; }
export type PlanListWire = PlanRecordWire[];
export interface PlanGetArgumentsWire { plan_id: string; }
export interface PlanProposalArgumentsWire { base_profile_version: number; base_plan_id: string | null; payload: PlanContentWire; }
export interface PlanProposalWire extends PlanProposalArgumentsWire { proposal_id: string; }
export interface PlanImportArgumentsWire { base_profile_version: number | null; base_plan_id: string | null; payload: PlanContentWire; }
export type PlanAdjustmentArgumentsWire = PlanImportArgumentsWire;
export interface PlanImportProposalWire extends PlanImportArgumentsWire { proposal_id: string; preparation_kind: "import"; }
export interface PlanAdjustmentProposalWire extends PlanAdjustmentArgumentsWire { proposal_id: string; preparation_kind: "adjustment"; }
export type PreparedPlanProposalWire = PlanProposalWire | PlanImportProposalWire | PlanAdjustmentProposalWire;
export type PlanSaveArgumentsWire = ProfileSaveArgumentsWire;
export interface PlanSaveResultWire { proposal_id: string; id: string; content: PlanContentWire; created_at: number; saved_at: number; }
export type PlanStatusArgumentsWire = ProfileStatusArgumentsWire;
export type PlanStatusResultWire =
  | { proposal_id: string; status: "saved"; result: PlanSaveResultWire }
  | { proposal_id: string; status: "pending" | "processing" | "invalidated" | "conflicted"; result: null };
export interface PlanFieldErrorWire { path: string; message: string; }
export type PlanBusinessErrorCode =
  | "plan_not_found" | "plan_proposal_not_found" | "plan_proposal_invalidated" | "plan_save_processing"
  | "plan_version_conflict" | "profile_required" | "profile_version_conflict" | "plan_confirmation_invalid"
  | "plan_access_denied" | "proposal_already_saved" | "session_not_found";
export type PlanBusinessErrorWire =
  | { code: "invalid_business_payload"; message: string; errors: PlanFieldErrorWire[] }
  | { code: PlanBusinessErrorCode; message: string };

export interface SaveConfirmationRequestWire { operation_id: string; business_kind: ConfirmationBusinessKindWire; proposal_id: string; display_entry_id: string; }
export interface ConfirmationErrorWire { code: string; message: string; errors?: PlanFieldErrorWire[]; }
export type ConfirmationSaveResultWire = ProfileSaveResultWire | PlanSaveResultWire | WorkoutSaveResultWire;
export interface SaveConfirmationOperationWire extends SaveConfirmationRequestWire {
  session_id: string; confirmation_entry_id: string; status: ConfirmationStatusWire;
  result: ConfirmationSaveResultWire | null; error: ConfirmationErrorWire | null; created_at: number; updated_at: number;
}
export interface PendingProposalReferenceWire {
  business_kind: ConfirmationBusinessKindWire; proposal_id: string; status: PendingProposalStatusWire;
  request_entry_id: string; source_entry_id: string; display_entry_id: string; confirmation_entry_id: string | null;
}
export interface SessionHistoryWire {
  session: SessionWire; entries: HistoryEntryWire[]; runs: HistoryRunWire[]; steering: HistorySteeringWire[];
  confirmations: SaveConfirmationOperationWire[]; pending_proposals: PendingProposalReferenceWire[];
}
export interface SessionRunListWire { session_id: string; runs: SessionRunWire[]; }
export type RunSteeringItemWire = Omit<HistorySteeringWire, "attachments">;
export interface RunSteeringListWire { session_id: string; run_id: string; steering: RunSteeringItemWire[]; }

export type ReActContent = { content_index: number } & (
  | { type: "text"; text: string }
  | { type: "thinking"; thinking: string }
  | { type: "tool_call"; tool_call_id: string; name: string; arguments: Record<string, unknown> }
);
export type ReActUpdateType =
  | "text_start" | "text_delta" | "text_end"
  | "thinking_start" | "thinking_delta" | "thinking_end"
  | "toolcall_start" | "toolcall_delta" | "toolcall_end";
export type SteeringStatus =
  | { status: "consumed"; entry_id: string; reason: null }
  | { status: "withdrawn"; entry_id: null; reason: null }
  | { status: "discarded"; entry_id: null; reason: DiscardReasonWire };
type ReActMessageData = { message_id: string; content: ReActContent[] };
interface ReActCommittedEntry { entry_id: string; parent_id: string | null; }
interface ReActToolSnapshot { tool_call_id: string; tool_name: string; content: string; is_error: boolean; }
export type ReActEvent = { data: { run_id: string } } & (
  | { event: "message_start"; data: ReActMessageData }
  | { event: "message_update"; data: ReActMessageData & { content_index: number; update_type: ReActUpdateType } }
  | { event: "message_end"; data: ReActMessageData & ReActCommittedEntry & { stop_reason: ReActStopReason } }
  | { event: "tool_start"; data: { tool_call_id: string; name: string; arguments: Record<string, unknown> } }
  | { event: "tool_execution_update"; data: ReActToolSnapshot }
  | { event: "tool_execution_end"; data: ReActToolSnapshot }
  | { event: "tool_result"; data: { tool_call_id: string; content: string; is_error: boolean } & ReActCommittedEntry }
  | { event: "compaction_start"; data: { compaction_id: string; reason: "threshold" | "overflow" } }
  | { event: "compaction_end"; data: ReActCommittedEntry & { compaction_id: string } }
  | { event: "steering_status"; data: { steering_id: string } & SteeringStatus }
  | { event: "custom_message"; data: { type: "custom_message"; entry_id: string; parent_id: string | null; created_at: number } }
  | { event: "done"; data: { status: "completed"; stop_reason: "stop" } }
  | {
      event: "error";
      data: {
        status: "failed" | "cancelled";
        code:
          | "execution_failed" | "cancelled" | "credential_detected" | "compaction_failed"
          | "context_budget_exceeded" | "context_overflow" | "model_request_limit_exceeded"
          | "model_output_limit_exceeded" | "provider_quota_exceeded" | "model_timeout"
          | "tool_timeout" | "run_timeout" | "slow_consumer" | "output_too_large";
        message: string; tool_call_id: string | null;
      };
    }
);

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

export interface ProviderWriteBody { api: ModelApi; base_url: string; model: string; api_key: string; provider?: string; }
export interface ProviderStatusWire { api: ModelApi | null; base_url: string | null; model: string | null; api_key: string | null; provider: string | null; }
export interface ProviderTestWire { ok: boolean; latency_ms: number; message: string; }
