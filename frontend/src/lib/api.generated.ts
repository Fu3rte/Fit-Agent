export interface paths {
    "/api/agent/client-attempts": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Record Client Attempt */
        post: operations["record_client_attempt_api_agent_client_attempts_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/agent/edit": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Edit */
        post: operations["edit_api_agent_edit_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/agent/regenerate": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Regenerate */
        post: operations["regenerate_api_agent_regenerate_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/agent/run": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Run */
        post: operations["run_api_agent_run_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/agent/runs/{run_id}/steering": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Steering */
        post: operations["steering_api_agent_runs__run_id__steering_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/agent/runs/{run_id}/steering/{steering_id}/withdraw": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Withdraw */
        post: operations["withdraw_api_agent_runs__run_id__steering__steering_id__withdraw_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/exercises/equipment": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Get Exercise Equipment */
        get: operations["get_exercise_equipment_api_exercises_equipment_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/health-sync/config": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        /** Put Config */
        put: operations["put_config_api_health_sync_config_put"];
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/health-sync/disconnect": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Disconnect */
        post: operations["disconnect_api_health_sync_disconnect_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/health-sync/qr/poll": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Poll Qr */
        get: operations["poll_qr_api_health_sync_qr_poll_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/health-sync/qr/start": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Start Qr */
        post: operations["start_qr_api_health_sync_qr_start_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/health-sync/sleep": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Get Sleep */
        get: operations["get_sleep_api_health_sync_sleep_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/health-sync/status": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Get Status */
        get: operations["get_status_api_health_sync_status_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/health-sync/sync": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Sync Sleep */
        post: operations["sync_sleep_api_health_sync_sync_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/memory/dream": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Trigger Dream */
        post: operations["trigger_dream_api_memory_dream_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/memory/dreams": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** List Dreams */
        get: operations["list_dreams_api_memory_dreams_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/memory/preview": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Get Memory Preview */
        get: operations["get_memory_preview_api_memory_preview_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/memory/{wiki_id}": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Get Memory Detail */
        get: operations["get_memory_detail_api_memory__wiki_id__get"];
        put?: never;
        post?: never;
        /** Delete Memory */
        delete: operations["delete_memory_api_memory__wiki_id__delete"];
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/plans": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** List Plans */
        get: operations["list_plans_api_plans_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/plans/current": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Get Current Plan */
        get: operations["get_current_plan_api_plans_current_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/plans/{plan_id}": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Get Plan */
        get: operations["get_plan_api_plans__plan_id__get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/profile": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Get Profile */
        get: operations["get_profile_api_profile_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/provider": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Get Provider */
        get: operations["get_provider_api_provider_get"];
        /** Put Provider */
        put: operations["put_provider_api_provider_put"];
        post?: never;
        /** Delete Provider */
        delete: operations["delete_provider_api_provider_delete"];
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/provider/test": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Test Provider */
        post: operations["test_provider_api_provider_test_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/sessions": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** List Sessions */
        get: operations["list_sessions_api_sessions_get"];
        put?: never;
        /** Create Session */
        post: operations["create_session_api_sessions_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/sessions/{session_id}": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        post?: never;
        /** Delete Session */
        delete: operations["delete_session_api_sessions__session_id__delete"];
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/sessions/{session_id}/attachments/{attachment_id}": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Get Attachment */
        get: operations["get_attachment_api_sessions__session_id__attachments__attachment_id__get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/sessions/{session_id}/cache-observations": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Get Cache Observations */
        get: operations["get_cache_observations_api_sessions__session_id__cache_observations_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/sessions/{session_id}/confirmations": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Create Confirmation */
        post: operations["create_confirmation_api_sessions__session_id__confirmations_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/sessions/{session_id}/confirmations/{operation_id}": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Get Confirmation */
        get: operations["get_confirmation_api_sessions__session_id__confirmations__operation_id__get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/sessions/{session_id}/context": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Get Session Context */
        get: operations["get_session_context_api_sessions__session_id__context_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/sessions/{session_id}/context-stream": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Get Context Stream */
        get: operations["get_context_stream_api_sessions__session_id__context_stream_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/sessions/{session_id}/entries/{entry_id}/detail": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Get Entry Detail */
        get: operations["get_entry_detail_api_sessions__session_id__entries__entry_id__detail_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/sessions/{session_id}/history": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Get History */
        get: operations["get_history_api_sessions__session_id__history_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/sessions/{session_id}/operations/{operation_id}": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Get Operation */
        get: operations["get_operation_api_sessions__session_id__operations__operation_id__get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/sessions/{session_id}/runs": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** List Session Runs */
        get: operations["list_session_runs_api_sessions__session_id__runs_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/sessions/{session_id}/runs/{run_id}": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Get Run */
        get: operations["get_run_api_sessions__session_id__runs__run_id__get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/sessions/{session_id}/runs/{run_id}/spans/{span_id}/detail": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Get Span Detail */
        get: operations["get_span_detail_api_sessions__session_id__runs__run_id__spans__span_id__detail_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/sessions/{session_id}/runs/{run_id}/steering": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** List Run Steering */
        get: operations["list_run_steering_api_sessions__session_id__runs__run_id__steering_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/sessions/{session_id}/runs/{run_id}/trace": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Get Run Trace */
        get: operations["get_run_trace_api_sessions__session_id__runs__run_id__trace_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/workouts": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** List Workouts */
        get: operations["list_workouts_api_workouts_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/workouts/{workout_id}": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Get Workout */
        get: operations["get_workout_api_workouts__workout_id__get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
}
export type webhooks = Record<string, never>;
export interface components {
    schemas: {
        /** AgentRunAttributes */
        AgentRunAttributes: {
            /** Context Window */
            context_window?: number | null;
            /** First Text Ms */
            first_text_ms?: number | null;
            /** First Tool Name */
            first_tool_name?: string | null;
            /** Model Calls */
            model_calls?: number | null;
            /** Origin */
            origin?: string | null;
            /** Recovery Budget Used */
            recovery_budget_used?: number | null;
            /** Request Budget Used */
            request_budget_used?: number | null;
            /** Skills Read */
            skills_read?: string[] | null;
            /** Tool Error Count */
            tool_error_count?: number | null;
            /** Turn Count */
            turn_count?: number | null;
        };
        /** AssistantEntryDetailResponse */
        AssistantEntryDetailResponse: {
            /** Api */
            api: string;
            /** Content */
            content: (components["schemas"]["PublicTextContent"] | components["schemas"]["PublicThinkingContent"] | components["schemas"]["PublicToolCallContent"])[];
            /** Context Overflow */
            context_overflow: boolean;
            /** Created At */
            created_at: number;
            /**
             * @description discriminator enum property added by openapi-typescript
             * @enum {string}
             */
            detail_type: "assistant";
            /** Entry Id */
            entry_id: string;
            /** Error Message */
            error_message: string | null;
            /** Model */
            model: string;
            /** Parent Id */
            parent_id: string | null;
            /** Provider */
            provider: string;
            /** Raw Stop Reason */
            raw_stop_reason: string | null;
            /** Response Id */
            response_id: string | null;
            /** Response Model */
            response_model: string | null;
            /**
             * Role
             * @constant
             */
            role: "assistant";
            /** Run Id */
            run_id: string | null;
            /**
             * Stop Reason
             * @enum {string}
             */
            stop_reason: "stop" | "length" | "toolUse" | "error" | "aborted";
            usage: components["schemas"]["UsageTokensResponse"] | null;
        };
        /** AttachmentContentResponse */
        AttachmentContentResponse: {
            /** Attachment Id */
            attachment_id: string;
            /** Created At */
            created_at: number;
            /** File Name */
            file_name: string;
            /** Size Bytes */
            size_bytes: number;
            /** Text */
            text: string;
        };
        /** AttachmentReference */
        AttachmentReference: {
            /** Attachment Id */
            attachment_id: string;
            /**
             * @description discriminator enum property added by openapi-typescript
             * @enum {string}
             */
            kind: "reference";
        };
        /** AttachmentResponse */
        AttachmentResponse: {
            /** Attachment Id */
            attachment_id: string;
            /** Created At */
            created_at: number;
            /** File Name */
            file_name: string;
            /** Size Bytes */
            size_bytes: number;
        };
        /** AttachmentUpload */
        AttachmentUpload: {
            /** Attachment Id */
            attachment_id: string;
            /** Data Base64 */
            data_base64: string;
            /** File Name */
            file_name: string;
            /**
             * @description discriminator enum property added by openapi-typescript
             * @enum {string}
             */
            kind: "upload";
        };
        /** BusinessFieldError */
        BusinessFieldError: {
            /** Message */
            message: string;
            /** Path */
            path: string;
        };
        /** CacheObservationItemResponse */
        CacheObservationItemResponse: {
            /** Api */
            api: string;
            /** Attempt Index */
            attempt_index: number | null;
            /** Backoff Delay Ms */
            backoff_delay_ms: number | null;
            /** Cache Read Tokens */
            cache_read_tokens: number | null;
            /** Cache Write Tokens */
            cache_write_tokens: number | null;
            /** Call Index */
            call_index: number;
            /** Call Kind */
            call_kind: string;
            /** Category */
            category: string;
            /** Compaction Id */
            compaction_id: string | null;
            /** Endpoint */
            endpoint: string;
            /** Failure */
            failure: {
                [key: string]: components["schemas"]["JsonValue"];
            } | null;
            /** First Difference Index */
            first_difference_index: number | null;
            /** Input Tokens */
            input_tokens: number | null;
            /** Known Events */
            known_events: string[];
            /** Message Count */
            message_count: number;
            /** Message Id */
            message_id: string | null;
            /** Model */
            model: string;
            /** Observation Id */
            observation_id: string;
            /** Output Tokens */
            output_tokens: number | null;
            /** Provider */
            provider: string;
            /** Recorded At */
            recorded_at: number;
            /** Run Id */
            run_id: string;
            /** Session Id */
            session_id: string;
            /** Status */
            status: string;
            /** System Hash */
            system_hash: string;
            /** Tools Hash */
            tools_hash: string;
        };
        /** CacheObservationListResponse */
        CacheObservationListResponse: {
            /** Observations */
            observations: components["schemas"]["CacheObservationItemResponse"][];
            /** Run Id */
            run_id: string | null;
            /** Session Id */
            session_id: string;
        };
        /** ClientAttemptPayload */
        ClientAttemptPayload: {
            /**
             * Attempt Kind
             * @constant
             */
            attempt_kind: "send";
            /** Client Attempt Id */
            client_attempt_id: string;
            /** Client Duration Ms */
            client_duration_ms?: number | null;
            /** Client First Text Ms */
            client_first_text_ms?: number | null;
            /**
             * Client Terminal Kind
             * @enum {string}
             */
            client_terminal_kind: "completed" | "failed" | "cancelled" | "disconnected" | "unknown";
            /** Operation Id */
            operation_id: string;
            /** Run Id */
            run_id?: string | null;
            /** Session Id */
            session_id: string;
        };
        /** ClientAttemptReceiptResponse */
        ClientAttemptReceiptResponse: {
            /** Observation Id */
            observation_id: string;
            /** Reason */
            reason?: "cloud_unavailable" | null;
            /**
             * Status
             * @enum {string}
             */
            status: "recorded" | "duplicate" | "skipped";
        };
        /** CompactionAttributes */
        CompactionAttributes: {
            /** Compaction Id */
            compaction_id?: string | null;
            /** Context Window */
            context_window?: number | null;
            /** First Kept Entry Id */
            first_kept_entry_id?: string | null;
            /** Is Split Turn */
            is_split_turn?: boolean | null;
            /** Keep Recent Tokens */
            keep_recent_tokens?: number | null;
            /** Previous Compaction Id */
            previous_compaction_id?: string | null;
            /** Reason */
            reason?: ("threshold" | "overflow") | null;
            /** Reserve Tokens */
            reserve_tokens?: number | null;
            /** Summarized Entry Count */
            summarized_entry_count?: number | null;
            /** Tokens After */
            tokens_after?: number | null;
            /** Tokens Before */
            tokens_before?: number | null;
        };
        /** CompactionEntryDetailResponse */
        CompactionEntryDetailResponse: {
            /** Created At */
            created_at: number;
            /**
             * @description discriminator enum property added by openapi-typescript
             * @enum {string}
             */
            detail_type: "compaction";
            /** Entry Id */
            entry_id: string;
            /** First Kept Entry Id */
            first_kept_entry_id: string;
            /** Parent Id */
            parent_id: string | null;
            /** Previous Compaction Id */
            previous_compaction_id: string | null;
            /** Reason */
            reason: ("threshold" | "overflow") | null;
            /** Run Id */
            run_id: string | null;
            /** Summarized Entry Count */
            summarized_entry_count: number;
            /** Summarized Entry Ids */
            summarized_entry_ids: string[];
            /** Summary */
            summary: string;
            /** System Prompt */
            system_prompt: string | null;
            /** Tokens After */
            tokens_after: number | null;
            /** Tokens Before */
            tokens_before: number;
            usage: components["schemas"]["UsageTokensResponse"];
        };
        /** CompactionSpanDetailResponse */
        CompactionSpanDetailResponse: {
            /** Compaction Id */
            compaction_id: string | null;
            /** Duration Ms */
            duration_ms: number;
            /** Finished At */
            finished_at: number;
            /** First Kept Entry Id */
            first_kept_entry_id: string | null;
            /** Parent Span Id */
            parent_span_id: number | null;
            /** Reason */
            reason: ("threshold" | "overflow") | null;
            /** Run Id */
            run_id: string;
            /** Session Id */
            session_id: string;
            /** Span Id */
            span_id: number;
            /**
             * @description discriminator enum property added by openapi-typescript
             * @enum {string}
             */
            span_name: "compaction";
            /** Started At */
            started_at: number;
            /**
             * Status
             * @enum {string}
             */
            status: "completed" | "failed" | "cancelled";
            /** Summarized Entry Count */
            summarized_entry_count: number | null;
            /** Summary */
            summary: string | null;
            /** Tokens After */
            tokens_after: number | null;
            /** Tokens Before */
            tokens_before: number | null;
            /** Trace Id */
            trace_id: string;
        };
        /** CompactionSummaryMetaResponse */
        CompactionSummaryMetaResponse: {
            /** Created At */
            created_at: number;
            /** Entry Id */
            entry_id: string;
            /** First Kept Entry Id */
            first_kept_entry_id: string;
            /** Reason */
            reason: ("threshold" | "overflow") | null;
            /** Run Id */
            run_id: string;
            /** Summarized Entry Count */
            summarized_entry_count: number;
            /** Tokens After */
            tokens_after: number | null;
            /** Tokens Before */
            tokens_before: number;
        };
        /** ConfirmationErrorResponse */
        ConfirmationErrorResponse: {
            /** Code */
            code: string;
            /** Errors */
            errors?: components["schemas"]["BusinessFieldError"][] | null;
            /** Message */
            message: string;
        };
        /** ConfirmationOperationResponse */
        ConfirmationOperationResponse: {
            /**
             * Business Kind
             * @enum {string}
             */
            business_kind: "profile" | "plan" | "workout";
            /** Confirmation Entry Id */
            confirmation_entry_id: string;
            /** Created At */
            created_at: number;
            /** Display Entry Id */
            display_entry_id: string;
            error: components["schemas"]["ConfirmationErrorResponse"] | null;
            /** Operation Id */
            operation_id: string;
            /** Proposal Id */
            proposal_id: string;
            /** Result */
            result: components["schemas"]["ProfileSaveResult"] | components["schemas"]["PlanSaveResult"] | components["schemas"]["WorkoutSaveResult"] | null;
            /** Session Id */
            session_id: string;
            /**
             * Status
             * @enum {string}
             */
            status: "processing" | "saved" | "failed";
            /** Updated At */
            updated_at: number;
        };
        /** ContextStreamItemResponse */
        ContextStreamItemResponse: {
            /** Blocks */
            blocks?: (components["schemas"]["PublicTextContent"] | components["schemas"]["PublicToolCallContent"])[] | null;
            /** Content */
            content: string;
            /** Created At */
            created_at?: number | null;
            /** Custom Type */
            custom_type?: string | null;
            /** Entry Id */
            entry_id?: string | null;
            /** First Kept Entry Id */
            first_kept_entry_id?: string | null;
            /** Index */
            index: number;
            /** Is Error */
            is_error?: boolean | null;
            /**
             * Kind
             * @enum {string}
             */
            kind: "system" | "tools" | "user" | "assistant" | "toolResult" | "compaction" | "custom_message";
            /**
             * Role
             * @enum {string}
             */
            role: "system" | "user" | "assistant" | "toolResult";
            /** Title */
            title: string;
            /** Tokens Before */
            tokens_before?: number | null;
            /** Tool Call Id */
            tool_call_id?: string | null;
            /** Tool Name */
            tool_name?: string | null;
            /** Tools */
            tools?: components["schemas"]["ContextStreamToolResponse"][] | null;
        };
        /** ContextStreamResponse */
        ContextStreamResponse: {
            /** Active Leaf Id */
            active_leaf_id: string | null;
            /** Item Count */
            item_count: number;
            /** Items */
            items: components["schemas"]["ContextStreamItemResponse"][];
            /** Session Id */
            session_id: string;
        };
        /** ContextStreamToolResponse */
        ContextStreamToolResponse: {
            /** Description */
            description: string;
            /** Name */
            name: string;
            /** Parameters */
            parameters: {
                [key: string]: components["schemas"]["JsonValue"];
            };
        };
        /** ContextWindowBreakdown */
        ContextWindowBreakdown: {
            /** Context Window */
            context_window: number;
            /** Conversation Tokens */
            conversation_tokens: number;
            /** Free Tokens */
            free_tokens: number;
            /** Instructions And Tools Tokens */
            instructions_and_tools_tokens: number;
            /** Is Estimate */
            is_estimate: boolean;
            /** Keep Recent Tokens */
            keep_recent_tokens: number;
            /** Reserve Tokens */
            reserve_tokens: number;
            /** Used Percent */
            used_percent: number;
            /** Used Tokens */
            used_tokens: number;
        };
        /** CreateSessionRequest */
        CreateSessionRequest: {
            /** Session Id */
            session_id: string;
            /** Title */
            title: string;
        };
        /** CurrentPlan */
        CurrentPlan: {
            content: components["schemas"]["PlanContent"] | null;
            /** Id */
            id: string | null;
        };
        /** CustomMessageEntryDetailResponse */
        CustomMessageEntryDetailResponse: {
            /** Created At */
            created_at: number;
            /** Custom Type */
            custom_type: string;
            /**
             * @description discriminator enum property added by openapi-typescript
             * @enum {string}
             */
            detail_type: "custom_message";
            /** Display */
            display: boolean;
            /** Entry Id */
            entry_id: string;
            /** Parent Id */
            parent_id: string | null;
            /** Run Id */
            run_id: string | null;
        };
        /** DreamRun */
        DreamRun: {
            /** Error Summary */
            error_summary?: string | null;
            /** Finished At */
            finished_at?: number | null;
            /** Id */
            id: string;
            /** Input Watermark */
            input_watermark?: string | null;
            /** Output Watermark */
            output_watermark?: string | null;
            /** Started At */
            started_at: number;
            /**
             * Status
             * @enum {string}
             */
            status: "pending" | "running" | "completed" | "failed" | "cancelled";
            /**
             * Tier
             * @enum {string}
             */
            tier: "light" | "deep";
            /** Token Usage */
            token_usage?: {
                [key: string]: components["schemas"]["JsonValue"];
            } | null;
            /** Trigger Reason */
            trigger_reason: string;
        };
        /** DreamRunListResponse */
        DreamRunListResponse: {
            /** Runs */
            runs: components["schemas"]["DreamRun"][];
        };
        /** DreamTriggerRequest */
        DreamTriggerRequest: {
            /** Session Id */
            session_id?: string | null;
            /**
             * Tier
             * @enum {string}
             */
            tier: "light" | "deep";
        };
        /** DreamTriggerResponse */
        DreamTriggerResponse: {
            run?: components["schemas"]["DreamRun"] | null;
        };
        /** EditPayload */
        EditPayload: {
            /** Attachments */
            attachments?: (components["schemas"]["AttachmentUpload"] | components["schemas"]["AttachmentReference"])[];
            /** Operation Id */
            operation_id: string;
            /** Request */
            request: string;
            /** Session Id */
            session_id: string;
            /** Target Entry Id */
            target_entry_id: string;
        };
        /** HTTPValidationError */
        HTTPValidationError: {
            /** Detail */
            detail?: components["schemas"]["ValidationError"][];
        };
        /** HistoryCompactionEntryResponse */
        HistoryCompactionEntryResponse: {
            /** Created At */
            created_at: number;
            /** Entry Id */
            entry_id: string;
            /** Parent Id */
            parent_id: string | null;
            /** Run Id */
            run_id: string | null;
            /**
             * @description discriminator enum property added by openapi-typescript
             * @enum {string}
             */
            type: "compaction";
        };
        /** HistoryCustomMessageEntryResponse */
        HistoryCustomMessageEntryResponse: {
            /** Created At */
            created_at: number;
            /** Entry Id */
            entry_id: string;
            /** Parent Id */
            parent_id: string | null;
            /** Run Id */
            run_id: string | null;
            /**
             * @description discriminator enum property added by openapi-typescript
             * @enum {string}
             */
            type: "custom_message";
        };
        /** HistoryMessageEntryResponse */
        HistoryMessageEntryResponse: {
            /** Created At */
            created_at: number;
            /** Entry Id */
            entry_id: string;
            /** Message */
            message: components["schemas"]["PublicSystemMessage"] | components["schemas"]["PublicUserMessage"] | components["schemas"]["PublicAssistantMessage"] | components["schemas"]["PublicToolResultMessage"];
            /** Parent Id */
            parent_id: string | null;
            /** Run Id */
            run_id: string | null;
            /**
             * @description discriminator enum property added by openapi-typescript
             * @enum {string}
             */
            type: "message";
        };
        /** HistorySteeringResponse */
        HistorySteeringResponse: {
            /** Attachments */
            attachments: components["schemas"]["AttachmentResponse"][];
            /** Created At */
            created_at: number;
            /** Entry Id */
            entry_id: string | null;
            /** Reason */
            reason: ("completed" | "failed" | "cancelled" | "interrupted") | null;
            /** Run Id */
            run_id: string;
            /** Session Id */
            session_id: string;
            /**
             * Status
             * @enum {string}
             */
            status: "pending" | "consumed" | "withdrawn" | "discarded";
            /** Steering Id */
            steering_id: string;
            /** Text */
            text: string;
            /** Timestamp */
            timestamp: number;
            /** Updated At */
            updated_at: number;
        };
        JsonValue: unknown;
        /** MemoryCitation */
        MemoryCitation: {
            /** Created At */
            created_at: number;
            /** Entry Created At */
            entry_created_at: number;
            /** Entry Id */
            entry_id: string;
            /** Id */
            id: string;
            /** Quote */
            quote: string;
            /**
             * Role
             * @enum {string}
             */
            role: "user" | "assistant";
            /** Session Id */
            session_id: string;
            /**
             * Support Kind
             * @enum {string}
             */
            support_kind: "supports" | "contradicts" | "mentions";
            /** Wiki Id */
            wiki_id: string;
        };
        /** MemoryDeleteResponse */
        MemoryDeleteResponse: {
            /** Deleted */
            deleted: boolean;
            /** Id */
            id: string;
        };
        /** MemoryLink */
        MemoryLink: {
            /**
             * Relation
             * @enum {string}
             */
            relation: "related" | "causes" | "mitigates" | "constrains";
            /** Source Id */
            source_id: string;
            /** Target Id */
            target_id: string;
        };
        /** MemoryPreviewResponse */
        MemoryPreviewResponse: {
            /** Items */
            items: components["schemas"]["MemoryWikiEntry"][];
            /** Last Dream At */
            last_dream_at?: number | null;
            /** Total Active */
            total_active: number;
        };
        /** MemoryWikiDetail */
        MemoryWikiDetail: {
            /** Citations */
            citations?: components["schemas"]["MemoryCitation"][];
            entry: components["schemas"]["MemoryWikiEntry"];
            /** History */
            history?: components["schemas"]["MemoryWikiEntry"][];
            /** Links */
            links?: components["schemas"]["MemoryLink"][];
        };
        /** MemoryWikiEntry */
        MemoryWikiEntry: {
            /** Body */
            body: string;
            /** Confidence */
            confidence: number;
            /** Created At */
            created_at: number;
            /** Created By Run Id */
            created_by_run_id?: string | null;
            /** Id */
            id: string;
            /**
             * Is Pinned
             * @default false
             */
            is_pinned?: boolean;
            /**
             * Kind
             * @enum {string}
             */
            kind: "preference" | "fact" | "constraint" | "injury" | "goal" | "habit" | "summary";
            /** Last Confirmed At */
            last_confirmed_at: number;
            /** Merged Into Id */
            merged_into_id?: string | null;
            /**
             * Status
             * @enum {string}
             */
            status: "active" | "stale" | "superseded" | "archived";
            /** Summary */
            summary: string;
            /** Supersedes Id */
            supersedes_id?: string | null;
            /** Title */
            title: string;
            /** Topic Key */
            topic_key: string;
            /** Updated At */
            updated_at: number;
            /** Valid From */
            valid_from: number;
            /** Valid Until */
            valid_until?: number | null;
        };
        /** ModelAttributes */
        ModelAttributes: {
            /** Attempt Count */
            attempt_count?: number | null;
            /** Cache Category */
            cache_category?: ("first" | "append" | "summary" | "reset") | null;
            /** Cache Events */
            cache_events?: string[] | null;
            /** Cache Read Tokens */
            cache_read_tokens?: number | null;
            /** Cache Write 1H Tokens */
            cache_write_1h_tokens?: number | null;
            /** Cache Write Tokens */
            cache_write_tokens?: number | null;
            /** Call Kind */
            call_kind?: ("normal" | "history_summary" | "turn_prefix_summary") | null;
            /** Compaction Id */
            compaction_id?: string | null;
            /** Context Tokens Estimated */
            context_tokens_estimated?: number | null;
            /** Context Window */
            context_window?: number | null;
            /** Conversation Tokens */
            conversation_tokens?: number | null;
            /** First Difference Index */
            first_difference_index?: number | null;
            /** First Text Ms */
            first_text_ms?: number | null;
            /** Input Tokens */
            input_tokens?: number | null;
            /** Instructions And Tools Tokens */
            instructions_and_tools_tokens?: number | null;
            /** Max Tokens */
            max_tokens?: number | null;
            /** Message Id */
            message_id?: string | null;
            /** Model */
            model?: string | null;
            /** Observation Id */
            observation_id?: string | null;
            /** Output Tokens */
            output_tokens?: number | null;
            /** Provider */
            provider?: string | null;
            /** Raw Stop Reason */
            raw_stop_reason?: string | null;
            /** Reasoning Tokens */
            reasoning_tokens?: number | null;
            /** Reserve Tokens */
            reserve_tokens?: number | null;
            /** Response Id */
            response_id?: string | null;
            /** Response Model */
            response_model?: string | null;
            /** Stop Reason */
            stop_reason?: ("stop" | "length" | "toolUse" | "error" | "aborted") | null;
            /** Temperature */
            temperature?: number | null;
            /** Total Tokens */
            total_tokens?: number | null;
        };
        /** ModelSpanDetailResponse */
        ModelSpanDetailResponse: {
            /** Call Kind */
            call_kind: ("normal" | "history_summary" | "turn_prefix_summary") | null;
            /** Compaction Id */
            compaction_id: string | null;
            /** Duration Ms */
            duration_ms: number;
            /** Entry Id */
            entry_id: string | null;
            /** Finished At */
            finished_at: number;
            /** First Text Ms */
            first_text_ms: number | null;
            /** Input Messages */
            input_messages: components["schemas"]["ContextStreamItemResponse"][];
            /** Input Tokens */
            input_tokens: number | null;
            /**
             * Matched By
             * @enum {string}
             */
            matched_by: "entry_id" | "message_id" | "response_id" | "run_order" | "none";
            /** Message Id */
            message_id: string | null;
            /** Model */
            model: string | null;
            output_message: components["schemas"]["SpanModelOutputResponse"] | null;
            /** Output Tokens */
            output_tokens: number | null;
            /** Parent Span Id */
            parent_span_id: number | null;
            /** Raw Stop Reason */
            raw_stop_reason: string | null;
            /** Response Model */
            response_model: string | null;
            /** Run Id */
            run_id: string;
            /** Session Id */
            session_id: string;
            /** Span Id */
            span_id: number;
            /**
             * @description discriminator enum property added by openapi-typescript
             * @enum {string}
             */
            span_name: "model";
            /** Started At */
            started_at: number;
            /**
             * Status
             * @enum {string}
             */
            status: "completed" | "failed" | "cancelled";
            /** Stop Reason */
            stop_reason: ("stop" | "length" | "toolUse" | "error" | "aborted") | null;
            /** Total Tokens */
            total_tokens: number | null;
            /** Trace Id */
            trace_id: string;
        };
        /** OperationQueryResponse */
        OperationQueryResponse: {
            /** Accepted */
            accepted: boolean;
            /** Kind */
            kind: ("send" | "edit" | "regenerate" | "steering") | null;
            /** Operation Id */
            operation_id: string;
            run: components["schemas"]["SessionRunResponse"] | null;
            /** Session Id */
            session_id: string;
            steering: components["schemas"]["SteeringInputResponse"] | null;
        };
        /** PendingProposalReferenceResponse */
        PendingProposalReferenceResponse: {
            /**
             * Business Kind
             * @enum {string}
             */
            business_kind: "profile" | "plan" | "workout";
            /** Confirmation Entry Id */
            confirmation_entry_id: string | null;
            /** Display Entry Id */
            display_entry_id: string | null;
            /** Proposal Id */
            proposal_id: string;
            /** Request Entry Id */
            request_entry_id: string;
            /** Source Entry Id */
            source_entry_id: string;
            /**
             * Status
             * @enum {string}
             */
            status: "pending" | "processing";
        };
        /** PlanContent */
        PlanContent: {
            /** Days */
            days: components["schemas"]["PlanDay"][];
            /** Notes */
            notes: string | null;
            /** Repeat */
            repeat: boolean | null;
            /** Suggested Fields */
            suggested_fields: string[];
        };
        /** PlanDay */
        PlanDay: {
            /** Exercises */
            exercises: components["schemas"]["PlanExercise"][];
            /** Focus */
            focus: string | null;
            /**
             * Kind
             * @enum {string}
             */
            kind: "training" | "rest";
            /** Notes */
            notes: string | null;
        };
        /** PlanExercise */
        PlanExercise: {
            /** Duration Seconds */
            duration_seconds: number | null;
            /** Exercise Id */
            exercise_id: string | null;
            /** Load Convention */
            load_convention: ("per_implement" | "barbell_total" | "machine_display" | "plates_total" | "per_side" | "added_weight" | "assistance_weight") | null;
            /** Name */
            name: string;
            /** Reps */
            reps: number | null;
            /** Rest Seconds */
            rest_seconds: number | null;
            /** Sets */
            sets: number | null;
            /** Weight Kg */
            weight_kg: number | null;
        };
        /** PlanRecord */
        PlanRecord: {
            content: components["schemas"]["PlanContent"];
            /** Created At */
            created_at: number;
            /** Id */
            id: string;
            /** Is Current */
            is_current: boolean;
        };
        /** PlanSaveResult */
        PlanSaveResult: {
            content: components["schemas"]["PlanContent"];
            /** Created At */
            created_at: number;
            /** Id */
            id: string;
            /** Proposal Id */
            proposal_id: string;
            /** Saved At */
            saved_at: number;
        };
        /** ProfileContent */
        ProfileContent: {
            /** Body Weight Kg */
            body_weight_kg: number;
            /** Experience */
            experience: string;
            /**
             * Gender
             * @enum {string}
             */
            gender: "male" | "female";
            /** Goal */
            goal: string;
            /** Height Cm */
            height_cm: number;
        };
        /** ProfileResponse */
        ProfileResponse: {
            content: components["schemas"]["ProfileContent"] | null;
            /** Version */
            version: number | null;
        };
        /** ProfileSaveResult */
        ProfileSaveResult: {
            content: components["schemas"]["ProfileContent"];
            /** Profile Id */
            profile_id: number;
            /** Proposal Id */
            proposal_id: string;
            /** Saved At */
            saved_at: number;
            /** Version */
            version: number;
        };
        /** ProviderStatusResponse */
        ProviderStatusResponse: {
            /** Api */
            api: ("openai-completions" | "anthropic-messages") | null;
            /** Api Key */
            api_key: string | null;
            /** Base Url */
            base_url: string | null;
            /** Context Window */
            context_window: (65536 | 128000 | 200000 | 262144 | 524288 | 1000000) | null;
            /** Max Tokens */
            max_tokens: (4096 | 8192 | 16384 | 32768 | 65536 | 131072) | null;
            /** Model */
            model: string | null;
            /** Provider */
            provider: string | null;
            /**
             * Thinking
             * @enum {string}
             */
            thinking: "low" | "medium" | "high";
        };
        /** ProviderTestResponse */
        ProviderTestResponse: {
            /** Latency Ms */
            latency_ms: number;
            /** Message */
            message: string;
            /** Ok */
            ok: boolean;
        };
        /** ProviderWriteBody */
        ProviderWriteBody: {
            /** Api */
            api: string;
            /** Api Key */
            api_key: string;
            /** Base Url */
            base_url: string;
            /** Context Window */
            context_window?: (65536 | 128000 | 200000 | 262144 | 524288 | 1000000) | null;
            /** Max Tokens */
            max_tokens?: (4096 | 8192 | 16384 | 32768 | 65536 | 131072) | null;
            /** Model */
            model: string;
            /**
             * Provider
             * @default
             */
            provider?: string;
            /**
             * Thinking
             * @default high
             * @enum {string}
             */
            thinking?: "low" | "medium" | "high";
        };
        /** PublicAssistantMessage */
        PublicAssistantMessage: {
            /** Content */
            content: (components["schemas"]["PublicTextContent"] | components["schemas"]["PublicThinkingContent"] | components["schemas"]["PublicToolCallContent"])[];
            /**
             * @description discriminator enum property added by openapi-typescript
             * @enum {string}
             */
            role: "assistant";
            /**
             * Stop Reason
             * @enum {string}
             */
            stop_reason: "stop" | "length" | "toolUse" | "error" | "aborted";
            /** Timestamp */
            timestamp: number;
        };
        /** PublicSystemMessage */
        PublicSystemMessage: {
            /**
             * @description discriminator enum property added by openapi-typescript
             * @enum {string}
             */
            role: "system";
        };
        /** PublicTextContent */
        PublicTextContent: {
            /** Content Index */
            content_index: number;
            /** Text */
            text: string;
            /**
             * @description discriminator enum property added by openapi-typescript
             * @enum {string}
             */
            type: "text";
        };
        /** PublicThinkingContent */
        PublicThinkingContent: {
            /** Content Index */
            content_index: number;
            /** Thinking */
            thinking: string;
            /**
             * @description discriminator enum property added by openapi-typescript
             * @enum {string}
             */
            type: "thinking";
        };
        /** PublicToolCallContent */
        PublicToolCallContent: {
            /** Arguments */
            arguments: {
                [key: string]: components["schemas"]["JsonValue"];
            };
            /** Content Index */
            content_index: number;
            /** Name */
            name: string;
            /** Tool Call Id */
            tool_call_id: string;
            /**
             * @description discriminator enum property added by openapi-typescript
             * @enum {string}
             */
            type: "tool_call";
        };
        /** PublicToolResultMessage */
        PublicToolResultMessage: {
            /** Content */
            content: string;
            /** Is Error */
            is_error: boolean;
            /**
             * @description discriminator enum property added by openapi-typescript
             * @enum {string}
             */
            role: "toolResult";
            /** Timestamp */
            timestamp: number;
            /** Tool Call Id */
            tool_call_id: string;
            /** Tool Name */
            tool_name: string;
        };
        /** PublicUserMessage */
        PublicUserMessage: {
            /** Attachments */
            attachments: components["schemas"]["AttachmentResponse"][];
            /**
             * @description discriminator enum property added by openapi-typescript
             * @enum {string}
             */
            role: "user";
            /** Text */
            text: string;
            /** Timestamp */
            timestamp: number;
        };
        /** QrPollResponse */
        QrPollResponse: {
            /** Error */
            error?: string | null;
            /**
             * Status
             * @enum {string}
             */
            status: "waiting" | "confirmed" | "expired" | "error";
            /** User Id Masked */
            user_id_masked?: string | null;
        };
        /** QrStartResponse */
        QrStartResponse: {
            /** Expires In */
            expires_in: number;
            /** Qr Data Url */
            qr_data_url: string;
            /** Token */
            token: string;
        };
        /** RegeneratePayload */
        RegeneratePayload: {
            /** Operation Id */
            operation_id: string;
            /** Session Id */
            session_id: string;
            /** Target Entry Id */
            target_entry_id: string;
        };
        /** RunCompactionItemResponse */
        RunCompactionItemResponse: {
            /** Entry Id */
            entry_id: string;
            /** First Kept Entry Id */
            first_kept_entry_id: string;
            /** Reason */
            reason: ("threshold" | "overflow") | null;
            /** Summarized Entry Count */
            summarized_entry_count: number;
            /** Summary */
            summary: string;
            /** Tokens After */
            tokens_after: number | null;
            /** Tokens Before */
            tokens_before: number;
        };
        /** RunRequest */
        RunRequest: {
            /** Attachments */
            attachments?: (components["schemas"]["AttachmentUpload"] | components["schemas"]["AttachmentReference"])[];
            /** Operation Id */
            operation_id: string;
            /** Request */
            request: string;
            /** Session Id */
            session_id: string;
        };
        /** RunSteeringListResponse */
        RunSteeringListResponse: {
            /** Run Id */
            run_id: string;
            /** Session Id */
            session_id: string;
            /** Steering */
            steering: components["schemas"]["HistorySteeringResponse"][];
        };
        /** RunTraceResponse */
        RunTraceResponse: {
            /** Compactions */
            compactions: components["schemas"]["RunCompactionItemResponse"][];
            run: components["schemas"]["TraceRunSummaryResponse"];
            /** Spans */
            spans: (components["schemas"]["TraceAgentRunSpanResponse"] | components["schemas"]["TraceTurnSpanResponse"] | components["schemas"]["TraceModelSpanResponse"] | components["schemas"]["TraceToolSpanResponse"] | components["schemas"]["TraceCompactionSpanResponse"])[];
            /** Trace Available */
            trace_available: boolean;
            usage: components["schemas"]["UsageSummaryResponse"];
        };
        /** SaveConfirmationWire */
        SaveConfirmationWire: {
            /**
             * Business Kind
             * @enum {string}
             */
            business_kind: "profile" | "plan" | "workout";
            /** Display Entry Id */
            display_entry_id: string;
            /** Operation Id */
            operation_id: string;
            /** Proposal Id */
            proposal_id: string;
        };
        /** SendResultResponse */
        SendResultResponse: {
            /** Operation Id */
            operation_id: string;
            /** Request Entry Id */
            request_entry_id: string;
            /** Run Id */
            run_id: string;
            /** Session Id */
            session_id: string;
            /**
             * Status
             * @enum {string}
             */
            status: "running" | "completed" | "failed" | "cancelled" | "interrupted";
        };
        /** SessionContextResponse */
        SessionContextResponse: {
            breakdown: components["schemas"]["ContextWindowBreakdown"];
            /** Entry Count */
            entry_count: number;
            latest_compaction: components["schemas"]["CompactionSummaryMetaResponse"] | null;
            /** Run Count */
            run_count: number;
            /** Session Id */
            session_id: string;
            system_prompt: components["schemas"]["SystemPromptSnapshotResponse"] | null;
            /** Trace Available */
            trace_available: boolean;
            usage: components["schemas"]["UsageSummaryResponse"];
        };
        /** SessionDeleteResponse */
        SessionDeleteResponse: {
            /**
             * Deleted
             * @constant
             */
            deleted: true;
            /** Session Id */
            session_id: string;
        };
        /** SessionHistoryResponse */
        SessionHistoryResponse: {
            /** Confirmations */
            confirmations: components["schemas"]["ConfirmationOperationResponse"][];
            /** Entries */
            entries: (components["schemas"]["HistoryMessageEntryResponse"] | components["schemas"]["HistoryCompactionEntryResponse"] | components["schemas"]["HistoryCustomMessageEntryResponse"])[];
            /** Pending Proposals */
            pending_proposals: components["schemas"]["PendingProposalReferenceResponse"][];
            /** Runs */
            runs: components["schemas"]["SessionRunResponse"][];
            session: components["schemas"]["SessionResponse"];
            /** Steering */
            steering: components["schemas"]["HistorySteeringResponse"][];
        };
        /** SessionListResponse */
        SessionListResponse: {
            /** Sessions */
            sessions: components["schemas"]["SessionResponse"][];
        };
        /** SessionResponse */
        SessionResponse: {
            /** Active Leaf Id */
            active_leaf_id: string | null;
            /** Created At */
            created_at: number;
            /** Session Id */
            session_id: string;
            /** Title */
            title: string;
            /** Updated At */
            updated_at: number;
        };
        /** SessionRunListResponse */
        SessionRunListResponse: {
            /** Runs */
            runs: components["schemas"]["SessionRunResponse"][];
            /** Session Id */
            session_id: string;
        };
        /** SessionRunResponse */
        SessionRunResponse: {
            /** Error Code */
            error_code: string | null;
            /** Error Message */
            error_message: string | null;
            /** Finished At */
            finished_at: number | null;
            /** Last Entry Id */
            last_entry_id: string | null;
            /** Request Entry Id */
            request_entry_id: string;
            /** Run Id */
            run_id: string;
            /** Session Id */
            session_id: string;
            /** Started At */
            started_at: number;
            /**
             * Status
             * @enum {string}
             */
            status: "running" | "completed" | "failed" | "cancelled" | "interrupted";
            /** Stop Diagnostic */
            stop_diagnostic?: string | null;
            /** Stop Reason */
            stop_reason: ("model_timeout" | "tool_timeout" | "run_timeout" | "cancelled" | "slow_consumer" | "output_too_large") | null;
        };
        /** SleepDailySummary */
        SleepDailySummary: {
            /** Awake Minutes */
            awake_minutes: number;
            /** Bedtime */
            bedtime?: string | null;
            /** Bedtime Local */
            bedtime_local?: string | null;
            /** Date */
            date: string;
            /** Deep Minutes */
            deep_minutes: number;
            /**
             * Has Stages
             * @default false
             */
            has_stages?: boolean;
            /** Light Minutes */
            light_minutes: number;
            /** Nap Minutes */
            nap_minutes: number;
            /** Rem Minutes */
            rem_minutes: number;
            /** Sessions */
            sessions?: components["schemas"]["SleepSessionSummary"][];
            /**
             * Sessions Count
             * @default 0
             */
            sessions_count?: number;
            /** Sleep Efficiency */
            sleep_efficiency?: number | null;
            /** Sleep Score */
            sleep_score?: number | null;
            /**
             * Timezone
             * @default Asia/Shanghai
             */
            timezone?: string;
            /** Total Asleep Minutes */
            total_asleep_minutes: number;
            /**
             * Unstaged Minutes
             * @default 0
             */
            unstaged_minutes?: number;
            /** Wake Time */
            wake_time?: string | null;
            /** Wake Time Local */
            wake_time_local?: string | null;
        };
        /** SleepExtremum */
        SleepExtremum: {
            /** Date */
            date: string;
            /** Minutes */
            minutes: number;
        };
        /** SleepMeta */
        SleepMeta: {
            /** Data As Of */
            data_as_of?: string | null;
            /** Last Synced At */
            last_synced_at?: string | null;
            /** Last Synced Local */
            last_synced_local?: string | null;
            /**
             * Source
             * @default xiaomi_cloud
             */
            source?: string;
            /**
             * Stale
             * @default false
             */
            stale?: boolean;
        };
        /** SleepPeriodStats */
        SleepPeriodStats: {
            /** Available Metrics */
            available_metrics?: string[];
            /** Avg Asleep Minutes */
            avg_asleep_minutes?: number | null;
            /** Avg Awake Minutes */
            avg_awake_minutes?: number | null;
            /** Avg Deep Minutes */
            avg_deep_minutes?: number | null;
            /** Avg Light Minutes */
            avg_light_minutes?: number | null;
            /** Avg Rem Minutes */
            avg_rem_minutes?: number | null;
            /** Avg Sleep Efficiency */
            avg_sleep_efficiency?: number | null;
            /** Avg Sleep Score */
            avg_sleep_score?: number | null;
            /** Days Requested */
            days_requested: number;
            /** Earliest Bedtime Local */
            earliest_bedtime_local?: string | null;
            /** Earliest Wake Time Local */
            earliest_wake_time_local?: string | null;
            /** Last 3 Nights Avg Asleep Minutes */
            last_3_nights_avg_asleep_minutes?: number | null;
            /** Latest Bedtime Local */
            latest_bedtime_local?: string | null;
            latest_night?: components["schemas"]["SleepDailySummary"] | null;
            /** Latest Wake Time Local */
            latest_wake_time_local?: string | null;
            max_asleep?: components["schemas"]["SleepExtremum"] | null;
            max_awake?: components["schemas"]["SleepExtremum"] | null;
            min_asleep?: components["schemas"]["SleepExtremum"] | null;
            min_awake?: components["schemas"]["SleepExtremum"] | null;
            /**
             * Nights 7H Plus
             * @default 0
             */
            nights_7h_plus?: number;
            /** Nights With Data */
            nights_with_data: number;
            /**
             * Nights With Stages
             * @default 0
             */
            nights_with_stages?: number;
            /** Short Sleep Dates */
            short_sleep_dates?: string[];
            /**
             * Short Sleep Nights
             * @default 0
             */
            short_sleep_nights?: number;
            /** Unavailable Metrics */
            unavailable_metrics?: string[];
        };
        /** SleepSessionSummary */
        SleepSessionSummary: {
            /** Asleep Minutes */
            asleep_minutes: number;
            /** Awake Minutes */
            awake_minutes: number;
            /** End Local */
            end_local?: string | null;
            /** Has Stages */
            has_stages: boolean;
            /** Is Nap */
            is_nap: boolean;
            /** Start Local */
            start_local?: string | null;
        };
        /** SleepSummaryResponse */
        SleepSummaryResponse: {
            meta: components["schemas"]["SleepMeta"];
            /** Nights */
            nights?: components["schemas"]["SleepDailySummary"][];
            /**
             * Status
             * @enum {string}
             */
            status: "ok" | "disabled" | "unpaired" | "auth_expired" | "unavailable";
            summary: components["schemas"]["SleepPeriodStats"];
            /** Warnings */
            warnings?: string[];
        };
        /** SpanModelOutputResponse */
        SpanModelOutputResponse: {
            /** Content */
            content: (components["schemas"]["PublicTextContent"] | components["schemas"]["PublicToolCallContent"])[];
            /** Entry Id */
            entry_id: string;
            /** Text */
            text: string;
        };
        /** SteeringInputResponse */
        SteeringInputResponse: {
            /** Attachments */
            attachments: components["schemas"]["AttachmentResponse"][];
            /** Created At */
            created_at: number;
            /** Entry Id */
            entry_id: string | null;
            /** Reason */
            reason: ("completed" | "failed" | "cancelled" | "interrupted") | null;
            /** Run Id */
            run_id: string;
            /** Session Id */
            session_id: string;
            /**
             * Status
             * @enum {string}
             */
            status: "pending" | "consumed" | "withdrawn" | "discarded";
            /** Steering Id */
            steering_id: string;
            /** Updated At */
            updated_at: number;
        };
        /** SteeringReceiveResponse */
        SteeringReceiveResponse: {
            /** Created */
            created: boolean;
            /** Entry Id */
            entry_id: string | null;
            /** Operation Id */
            operation_id: string;
            /** Reason */
            reason: ("completed" | "failed" | "cancelled" | "interrupted") | null;
            /** Run Id */
            run_id: string;
            /** Session Id */
            session_id: string;
            /**
             * Status
             * @enum {string}
             */
            status: "accepted" | "pending" | "consumed" | "withdrawn" | "discarded";
            /** Steering Id */
            steering_id: string;
        };
        /** SteeringRequest */
        SteeringRequest: {
            /** Attachments */
            attachments?: (components["schemas"]["AttachmentUpload"] | components["schemas"]["AttachmentReference"])[];
            /** Message */
            message: string;
            /** Operation Id */
            operation_id: string;
            /** Session Id */
            session_id: string;
        };
        /** SteeringWithdrawResponse */
        SteeringWithdrawResponse: {
            /** Entry Id */
            entry_id: string | null;
            /** Reason */
            reason: ("completed" | "failed" | "cancelled" | "interrupted") | null;
            /** Run Id */
            run_id: string;
            /** Session Id */
            session_id: string;
            /**
             * Status
             * @enum {string}
             */
            status: "withdrawn" | "discarded";
            /** Steering Id */
            steering_id: string;
        };
        /** SystemEntryDetailResponse */
        SystemEntryDetailResponse: {
            /** Content */
            content: string;
            /** Created At */
            created_at: number;
            /**
             * @description discriminator enum property added by openapi-typescript
             * @enum {string}
             */
            detail_type: "system";
            /** Entry Id */
            entry_id: string;
            /** Parent Id */
            parent_id: string | null;
            /**
             * Role
             * @constant
             */
            role: "system";
            /** Run Id */
            run_id: string | null;
            /** Sections */
            sections: {
                [key: string]: string | null;
            } | null;
        };
        /** SystemPromptSnapshotResponse */
        SystemPromptSnapshotResponse: {
            /** Content */
            content: string;
            /** Created At */
            created_at: number;
            /** Entry Id */
            entry_id: string;
            /** Sections */
            sections: {
                [key: string]: string | null;
            } | null;
        };
        /** ToolAttributes */
        ToolAttributes: {
            /** Block Reason */
            block_reason?: string | null;
            /** Error Code */
            error_code?: string | null;
            /** Execution Mode */
            execution_mode?: ("parallel" | "sequential") | null;
            /** Execution Ms */
            execution_ms?: number | null;
            /** Is Error */
            is_error?: boolean | null;
            /** Output Chars */
            output_chars?: number | null;
            /** Permission Decision */
            permission_decision?: ("allow" | "block" | "check_failed" | "not_required") | null;
            /** Postprocess Ms */
            postprocess_ms?: number | null;
            /** Tool Call Id */
            tool_call_id?: string | null;
            /** Tool Name */
            tool_name?: string | null;
            /** Truncated */
            truncated?: boolean | null;
        };
        /** ToolResultEntryDetailResponse */
        ToolResultEntryDetailResponse: {
            /** Content */
            content: string;
            /** Created At */
            created_at: number;
            /**
             * @description discriminator enum property added by openapi-typescript
             * @enum {string}
             */
            detail_type: "toolResult";
            /** Entry Id */
            entry_id: string;
            /** Is Error */
            is_error: boolean;
            /** Parent Id */
            parent_id: string | null;
            /**
             * Role
             * @constant
             */
            role: "toolResult";
            /** Run Id */
            run_id: string | null;
            /** Tool Call Id */
            tool_call_id: string;
            /** Tool Name */
            tool_name: string;
        };
        /** ToolSpanDetailResponse */
        ToolSpanDetailResponse: {
            /** Arguments */
            arguments: {
                [key: string]: components["schemas"]["JsonValue"];
            } | null;
            /** Assistant Entry Id */
            assistant_entry_id: string | null;
            /** Duration Ms */
            duration_ms: number;
            /** Error Code */
            error_code: string | null;
            /** Execution Ms */
            execution_ms: number | null;
            /** Finished At */
            finished_at: number;
            /** Is Error */
            is_error: boolean | null;
            /** Output */
            output: string | null;
            /** Parent Span Id */
            parent_span_id: number | null;
            /** Postprocess Ms */
            postprocess_ms: number | null;
            /** Run Id */
            run_id: string;
            /** Session Id */
            session_id: string;
            /** Span Id */
            span_id: number;
            /**
             * @description discriminator enum property added by openapi-typescript
             * @enum {string}
             */
            span_name: "tool";
            /** Started At */
            started_at: number;
            /**
             * Status
             * @enum {string}
             */
            status: "completed" | "failed" | "cancelled";
            /** Tool Call Id */
            tool_call_id: string | null;
            /** Tool Name */
            tool_name: string | null;
            /** Tool Result Entry Id */
            tool_result_entry_id: string | null;
            /** Trace Id */
            trace_id: string;
        };
        /** TraceAgentRunSpanResponse */
        TraceAgentRunSpanResponse: {
            attributes: components["schemas"]["AgentRunAttributes"];
            /** Duration Ms */
            duration_ms: number;
            /** Error Code */
            error_code: string | null;
            /** Finished At */
            finished_at: number;
            /**
             * @description discriminator enum property added by openapi-typescript
             * @enum {string}
             */
            name: "agent_run";
            /** Operation Id */
            operation_id: string;
            /** Parent Span Id */
            parent_span_id: number | null;
            /** Run Id */
            run_id: string | null;
            /** Session Id */
            session_id: string;
            /** Span Id */
            span_id: number;
            /** Started At */
            started_at: number;
            /**
             * Status
             * @enum {string}
             */
            status: "completed" | "failed" | "cancelled";
            /** Trace Id */
            trace_id: string;
        };
        /** TraceCompactionSpanResponse */
        TraceCompactionSpanResponse: {
            attributes: components["schemas"]["CompactionAttributes"];
            /** Duration Ms */
            duration_ms: number;
            /** Error Code */
            error_code: string | null;
            /** Finished At */
            finished_at: number;
            /**
             * @description discriminator enum property added by openapi-typescript
             * @enum {string}
             */
            name: "compaction";
            /** Operation Id */
            operation_id: string;
            /** Parent Span Id */
            parent_span_id: number | null;
            /** Run Id */
            run_id: string | null;
            /** Session Id */
            session_id: string;
            /** Span Id */
            span_id: number;
            /** Started At */
            started_at: number;
            /**
             * Status
             * @enum {string}
             */
            status: "completed" | "failed" | "cancelled";
            /** Trace Id */
            trace_id: string;
        };
        /** TraceModelSpanResponse */
        TraceModelSpanResponse: {
            attributes: components["schemas"]["ModelAttributes"];
            /** Duration Ms */
            duration_ms: number;
            /** Error Code */
            error_code: string | null;
            /** Finished At */
            finished_at: number;
            /**
             * @description discriminator enum property added by openapi-typescript
             * @enum {string}
             */
            name: "model";
            /** Operation Id */
            operation_id: string;
            /** Parent Span Id */
            parent_span_id: number | null;
            /** Run Id */
            run_id: string | null;
            /** Session Id */
            session_id: string;
            /** Span Id */
            span_id: number;
            /** Started At */
            started_at: number;
            /**
             * Status
             * @enum {string}
             */
            status: "completed" | "failed" | "cancelled";
            /** Trace Id */
            trace_id: string;
        };
        /** TraceRunSummaryResponse */
        TraceRunSummaryResponse: {
            /** Error Code */
            error_code: string | null;
            /** Error Message */
            error_message: string | null;
            /** Finished At */
            finished_at: number | null;
            /** Run Id */
            run_id: string;
            /** Session Id */
            session_id: string;
            /** Started At */
            started_at: number;
            /**
             * Status
             * @enum {string}
             */
            status: "running" | "completed" | "failed" | "cancelled" | "interrupted";
            /** Stop Diagnostic */
            stop_diagnostic: string | null;
            /** Stop Reason */
            stop_reason: ("model_timeout" | "tool_timeout" | "run_timeout" | "cancelled" | "slow_consumer" | "output_too_large") | null;
        };
        /** TraceToolSpanResponse */
        TraceToolSpanResponse: {
            attributes: components["schemas"]["ToolAttributes"];
            /** Duration Ms */
            duration_ms: number;
            /** Error Code */
            error_code: string | null;
            /** Finished At */
            finished_at: number;
            /**
             * @description discriminator enum property added by openapi-typescript
             * @enum {string}
             */
            name: "tool";
            /** Operation Id */
            operation_id: string;
            /** Parent Span Id */
            parent_span_id: number | null;
            /** Run Id */
            run_id: string | null;
            /** Session Id */
            session_id: string;
            /** Span Id */
            span_id: number;
            /** Started At */
            started_at: number;
            /**
             * Status
             * @enum {string}
             */
            status: "completed" | "failed" | "cancelled";
            /** Trace Id */
            trace_id: string;
        };
        /** TraceTurnSpanResponse */
        TraceTurnSpanResponse: {
            attributes: components["schemas"]["TurnAttributes"];
            /** Duration Ms */
            duration_ms: number;
            /** Error Code */
            error_code: string | null;
            /** Finished At */
            finished_at: number;
            /**
             * @description discriminator enum property added by openapi-typescript
             * @enum {string}
             */
            name: "turn";
            /** Operation Id */
            operation_id: string;
            /** Parent Span Id */
            parent_span_id: number | null;
            /** Run Id */
            run_id: string | null;
            /** Session Id */
            session_id: string;
            /** Span Id */
            span_id: number;
            /** Started At */
            started_at: number;
            /**
             * Status
             * @enum {string}
             */
            status: "completed" | "failed" | "cancelled";
            /** Trace Id */
            trace_id: string;
        };
        /** TurnAttributes */
        TurnAttributes: {
            /** Tool Batch Wait Ms */
            tool_batch_wait_ms?: number | null;
            /** Tool Finalized Ms */
            tool_finalized_ms?: number | null;
            /** Tool First Result Ms */
            tool_first_result_ms?: number | null;
            /** Tool Prepare Started At Ms */
            tool_prepare_started_at_ms?: number | null;
            /** Turn Id */
            turn_id?: string | null;
            /** Turn Index */
            turn_index?: number | null;
        };
        /** UsageSummaryResponse */
        UsageSummaryResponse: {
            /** Cache Read */
            cache_read: number;
            /** Cache Write */
            cache_write: number;
            /** Cache Write 1H */
            cache_write_1h?: number | null;
            /** Call Count */
            call_count: number;
            /** Compaction Call Count */
            compaction_call_count: number;
            /** Input */
            input: number;
            /** Output */
            output: number;
            /** Reasoning */
            reasoning?: number | null;
            /** Total Tokens */
            total_tokens: number;
        };
        /** UsageTokensResponse */
        UsageTokensResponse: {
            /** Cache Read */
            cache_read: number;
            /** Cache Write */
            cache_write: number;
            /** Cache Write 1H */
            cache_write_1h?: number | null;
            /** Input */
            input: number;
            /** Output */
            output: number;
            /** Reasoning */
            reasoning?: number | null;
            /** Total Tokens */
            total_tokens: number;
        };
        /** ValidationError */
        ValidationError: {
            /** Context */
            ctx?: Record<string, never>;
            /** Input */
            input?: unknown;
            /** Location */
            loc: (string | number)[];
            /** Message */
            msg: string;
            /** Error Type */
            type: string;
        };
        /** WearableConfigWriteBody */
        WearableConfigWriteBody: {
            /** Enabled */
            enabled: boolean;
            /** Region */
            region?: string | null;
        };
        /** WearableStatusResponse */
        WearableStatusResponse: {
            /** Connected */
            connected: boolean;
            /** Enabled */
            enabled: boolean;
            /** Last Error */
            last_error?: string | null;
            /** Last Synced At */
            last_synced_at?: string | null;
            /** Paired */
            paired: boolean;
            /** Region */
            region: string;
            /** User Id Masked */
            user_id_masked?: string | null;
        };
        /** WithdrawRequest */
        WithdrawRequest: {
            /** Session Id */
            session_id: string;
        };
        /** WorkoutContent */
        WorkoutContent: {
            /** Exercises */
            exercises: components["schemas"]["WorkoutExercise"][];
            /**
             * Notes
             * @description 仅记录用户明确表达的训练感受或不适；新增记录未提供时必须为 JSON null。更新同日记录时保留本次未涉及的已有真实反馈。日期换算、目录匹配、字段缺失及处理过程等说明放在普通对话回复中，禁止写入 notes。
             */
            notes: string | null;
        };
        /** WorkoutExercise */
        WorkoutExercise: {
            /** Exercise Id */
            exercise_id: string | null;
            /** Load Convention */
            load_convention: ("per_implement" | "barbell_total" | "machine_display" | "plates_total" | "per_side" | "added_weight" | "assistance_weight") | null;
            /** Name */
            name: string;
            /** Sets */
            sets: components["schemas"]["WorkoutSet"][];
        };
        /** WorkoutListResult */
        WorkoutListResult: {
            /** Items */
            items: components["schemas"]["WorkoutRecord"][];
            /** Page */
            page: number;
            /** Page Size */
            page_size: number;
            /** Total */
            total: number;
        };
        /** WorkoutRecord */
        WorkoutRecord: {
            content: components["schemas"]["WorkoutContent"];
            /** Created At */
            created_at: number;
            /** Id */
            id: string;
            /** Performed On */
            performed_on: string;
            /** Updated At */
            updated_at: number;
            /** Version */
            version: number;
        };
        /** WorkoutSaveResult */
        WorkoutSaveResult: {
            content: components["schemas"]["WorkoutContent"];
            /** Created At */
            created_at: number;
            /** Id */
            id: string;
            /** Performed On */
            performed_on: string;
            /** Proposal Id */
            proposal_id: string;
            /** Saved At */
            saved_at: number;
            /** Updated At */
            updated_at: number;
            /** Version */
            version: number;
        };
        /** WorkoutSet */
        WorkoutSet: {
            /** Duration Seconds */
            duration_seconds: number | null;
            /** Reps */
            reps: number | null;
            /** Weight Kg */
            weight_kg: number | null;
        };
    };
    responses: never;
    parameters: never;
    requestBodies: never;
    headers: never;
    pathItems: never;
}
export type $defs = Record<string, never>;
export interface operations {
    record_client_attempt_api_agent_client_attempts_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["ClientAttemptPayload"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ClientAttemptReceiptResponse"];
                };
            };
            /** @description Accepted */
            202: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ClientAttemptReceiptResponse"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    edit_api_agent_edit_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["EditPayload"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["SendResultResponse"];
                    "text/event-stream": string;
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    regenerate_api_agent_regenerate_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["RegeneratePayload"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["SendResultResponse"];
                    "text/event-stream": string;
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    run_api_agent_run_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["RunRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["SendResultResponse"];
                    "text/event-stream": string;
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    steering_api_agent_runs__run_id__steering_post: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                run_id: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["SteeringRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["SteeringReceiveResponse"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    withdraw_api_agent_runs__run_id__steering__steering_id__withdraw_post: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                run_id: string;
                steering_id: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["WithdrawRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["SteeringWithdrawResponse"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    get_exercise_equipment_api_exercises_equipment_get: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": {
                        [key: string]: string;
                    };
                };
            };
        };
    };
    put_config_api_health_sync_config_put: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["WearableConfigWriteBody"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["WearableStatusResponse"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    disconnect_api_health_sync_disconnect_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["WearableStatusResponse"];
                };
            };
        };
    };
    poll_qr_api_health_sync_qr_poll_get: {
        parameters: {
            query: {
                token: string;
            };
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["QrPollResponse"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    start_qr_api_health_sync_qr_start_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["QrStartResponse"];
                };
            };
        };
    };
    get_sleep_api_health_sync_sleep_get: {
        parameters: {
            query?: {
                days?: number;
                refresh?: boolean;
            };
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["SleepSummaryResponse"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    get_status_api_health_sync_status_get: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["WearableStatusResponse"];
                };
            };
        };
    };
    sync_sleep_api_health_sync_sync_post: {
        parameters: {
            query?: {
                days?: number;
            };
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["SleepSummaryResponse"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    trigger_dream_api_memory_dream_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["DreamTriggerRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["DreamTriggerResponse"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    list_dreams_api_memory_dreams_get: {
        parameters: {
            query?: {
                limit?: number;
                tier?: ("light" | "deep") | null;
            };
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["DreamRunListResponse"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    get_memory_preview_api_memory_preview_get: {
        parameters: {
            query?: {
                limit?: number;
            };
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["MemoryPreviewResponse"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    get_memory_detail_api_memory__wiki_id__get: {
        parameters: {
            query?: {
                include_history?: boolean;
            };
            header?: never;
            path: {
                wiki_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["MemoryWikiDetail"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    delete_memory_api_memory__wiki_id__delete: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                wiki_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["MemoryDeleteResponse"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    list_plans_api_plans_get: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["PlanRecord"][];
                };
            };
        };
    };
    get_current_plan_api_plans_current_get: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["CurrentPlan"];
                };
            };
        };
    };
    get_plan_api_plans__plan_id__get: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                plan_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["PlanRecord"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    get_profile_api_profile_get: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ProfileResponse"];
                };
            };
        };
    };
    get_provider_api_provider_get: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ProviderStatusResponse"];
                };
            };
        };
    };
    put_provider_api_provider_put: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["ProviderWriteBody"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ProviderStatusResponse"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    delete_provider_api_provider_delete: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ProviderStatusResponse"];
                };
            };
        };
    };
    test_provider_api_provider_test_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["ProviderWriteBody"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ProviderTestResponse"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    list_sessions_api_sessions_get: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["SessionListResponse"];
                };
            };
        };
    };
    create_session_api_sessions_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["CreateSessionRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["SessionResponse"];
                };
            };
            /** @description Created */
            201: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["SessionResponse"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    delete_session_api_sessions__session_id__delete: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                session_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["SessionDeleteResponse"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    get_attachment_api_sessions__session_id__attachments__attachment_id__get: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                session_id: string;
                attachment_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["AttachmentContentResponse"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    get_cache_observations_api_sessions__session_id__cache_observations_get: {
        parameters: {
            query?: {
                run_id?: string | null;
            };
            header?: never;
            path: {
                session_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["CacheObservationListResponse"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    create_confirmation_api_sessions__session_id__confirmations_post: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                session_id: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["SaveConfirmationWire"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ConfirmationOperationResponse"];
                };
            };
            /** @description Accepted */
            202: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ConfirmationOperationResponse"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    get_confirmation_api_sessions__session_id__confirmations__operation_id__get: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                session_id: string;
                operation_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ConfirmationOperationResponse"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    get_session_context_api_sessions__session_id__context_get: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                session_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["SessionContextResponse"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    get_context_stream_api_sessions__session_id__context_stream_get: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                session_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ContextStreamResponse"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    get_entry_detail_api_sessions__session_id__entries__entry_id__detail_get: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                session_id: string;
                entry_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["AssistantEntryDetailResponse"] | components["schemas"]["ToolResultEntryDetailResponse"] | components["schemas"]["SystemEntryDetailResponse"] | components["schemas"]["CompactionEntryDetailResponse"] | components["schemas"]["CustomMessageEntryDetailResponse"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    get_history_api_sessions__session_id__history_get: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                session_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["SessionHistoryResponse"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    get_operation_api_sessions__session_id__operations__operation_id__get: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                session_id: string;
                operation_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["OperationQueryResponse"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    list_session_runs_api_sessions__session_id__runs_get: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                session_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["SessionRunListResponse"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    get_run_api_sessions__session_id__runs__run_id__get: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                session_id: string;
                run_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["SessionRunResponse"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    get_span_detail_api_sessions__session_id__runs__run_id__spans__span_id__detail_get: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                session_id: string;
                run_id: string;
                span_id: number;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ModelSpanDetailResponse"] | components["schemas"]["ToolSpanDetailResponse"] | components["schemas"]["CompactionSpanDetailResponse"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    list_run_steering_api_sessions__session_id__runs__run_id__steering_get: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                session_id: string;
                run_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["RunSteeringListResponse"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    get_run_trace_api_sessions__session_id__runs__run_id__trace_get: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                session_id: string;
                run_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["RunTraceResponse"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    list_workouts_api_workouts_get: {
        parameters: {
            query?: {
                date_from?: string | null;
                date_to?: string | null;
                page?: number;
                page_size?: number;
            };
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["WorkoutListResult"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    get_workout_api_workouts__workout_id__get: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                workout_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["WorkoutRecord"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
}
