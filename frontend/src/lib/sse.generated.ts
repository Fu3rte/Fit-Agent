export type paths = Record<string, never>;
export type webhooks = Record<string, never>;
export interface components {
    schemas: {
        JsonValue: unknown;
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
        /** SseCompactionEndData */
        SseCompactionEndData: {
            /** Compaction Id */
            compaction_id: string;
            /** Entry Id */
            entry_id: string;
            /** Parent Id */
            parent_id: string;
            /** Run Id */
            run_id: string;
        };
        /** SseCompactionEndEvent */
        SseCompactionEndEvent: {
            data: components["schemas"]["SseCompactionEndData"];
            /**
             * @description discriminator enum property added by openapi-typescript
             * @enum {string}
             */
            event: "compaction_end";
        };
        /** SseCompactionStartData */
        SseCompactionStartData: {
            /** Compaction Id */
            compaction_id: string;
            /**
             * Reason
             * @enum {string}
             */
            reason: "threshold" | "overflow";
            /** Run Id */
            run_id: string;
        };
        /** SseCompactionStartEvent */
        SseCompactionStartEvent: {
            data: components["schemas"]["SseCompactionStartData"];
            /**
             * @description discriminator enum property added by openapi-typescript
             * @enum {string}
             */
            event: "compaction_start";
        };
        /** SseCustomMessageData */
        SseCustomMessageData: {
            /** Created At */
            created_at: number;
            /** Entry Id */
            entry_id: string;
            /** Parent Id */
            parent_id: string | null;
            /** Run Id */
            run_id: string;
            /**
             * Type
             * @constant
             */
            type: "custom_message";
        };
        /** SseCustomMessageEvent */
        SseCustomMessageEvent: {
            data: components["schemas"]["SseCustomMessageData"];
            /**
             * @description discriminator enum property added by openapi-typescript
             * @enum {string}
             */
            event: "custom_message";
        };
        /** SseDoneData */
        SseDoneData: {
            /** Run Id */
            run_id: string;
            /**
             * Status
             * @constant
             */
            status: "completed";
            /**
             * Stop Reason
             * @constant
             */
            stop_reason: "stop";
        };
        /** SseDoneEvent */
        SseDoneEvent: {
            data: components["schemas"]["SseDoneData"];
            /**
             * @description discriminator enum property added by openapi-typescript
             * @enum {string}
             */
            event: "done";
        };
        /** SseErrorData */
        SseErrorData: {
            /**
             * Code
             * @enum {string}
             */
            code: "execution_failed" | "cancelled" | "credential_detected" | "compaction_failed" | "context_budget_exceeded" | "context_overflow" | "model_request_limit_exceeded" | "model_output_limit_exceeded" | "provider_quota_exceeded" | "model_timeout" | "tool_timeout" | "run_timeout" | "slow_consumer" | "output_too_large";
            /** Message */
            message: string;
            /** Run Id */
            run_id: string;
            /**
             * Status
             * @enum {string}
             */
            status: "failed" | "cancelled";
            /** Tool Call Id */
            tool_call_id: string | null;
        };
        /** SseErrorEvent */
        SseErrorEvent: {
            data: components["schemas"]["SseErrorData"];
            /**
             * @description discriminator enum property added by openapi-typescript
             * @enum {string}
             */
            event: "error";
        };
        /** SseMessageEndData */
        SseMessageEndData: {
            /** Content */
            content: (components["schemas"]["PublicTextContent"] | components["schemas"]["PublicThinkingContent"] | components["schemas"]["PublicToolCallContent"])[];
            /** Entry Id */
            entry_id: string;
            /** Message Id */
            message_id: string;
            /** Parent Id */
            parent_id: string | null;
            /** Run Id */
            run_id: string;
            /**
             * Stop Reason
             * @enum {string}
             */
            stop_reason: "stop" | "length" | "toolUse" | "error" | "aborted";
        };
        /** SseMessageEndEvent */
        SseMessageEndEvent: {
            data: components["schemas"]["SseMessageEndData"];
            /**
             * @description discriminator enum property added by openapi-typescript
             * @enum {string}
             */
            event: "message_end";
        };
        /** SseMessageStartData */
        SseMessageStartData: {
            /** Content */
            content: (components["schemas"]["PublicTextContent"] | components["schemas"]["PublicThinkingContent"] | components["schemas"]["PublicToolCallContent"])[];
            /** Message Id */
            message_id: string;
            /** Run Id */
            run_id: string;
        };
        /** SseMessageStartEvent */
        SseMessageStartEvent: {
            data: components["schemas"]["SseMessageStartData"];
            /**
             * @description discriminator enum property added by openapi-typescript
             * @enum {string}
             */
            event: "message_start";
        };
        /** SseMessageUpdateData */
        SseMessageUpdateData: {
            /** Content */
            content: (components["schemas"]["PublicTextContent"] | components["schemas"]["PublicThinkingContent"] | components["schemas"]["PublicToolCallContent"])[];
            /** Content Index */
            content_index: number;
            /** Message Id */
            message_id: string;
            /** Run Id */
            run_id: string;
            /**
             * Update Type
             * @enum {string}
             */
            update_type: "text_start" | "text_delta" | "text_end" | "thinking_start" | "thinking_delta" | "thinking_end" | "toolcall_start" | "toolcall_delta" | "toolcall_end";
        };
        /** SseMessageUpdateEvent */
        SseMessageUpdateEvent: {
            data: components["schemas"]["SseMessageUpdateData"];
            /**
             * @description discriminator enum property added by openapi-typescript
             * @enum {string}
             */
            event: "message_update";
        };
        /** SseSteeringStatusData */
        SseSteeringStatusData: {
            /** Entry Id */
            entry_id: string | null;
            /** Reason */
            reason: ("completed" | "failed" | "cancelled" | "interrupted") | null;
            /** Run Id */
            run_id: string;
            /**
             * Status
             * @enum {string}
             */
            status: "consumed" | "withdrawn" | "discarded";
            /** Steering Id */
            steering_id: string;
        };
        /** SseSteeringStatusEvent */
        SseSteeringStatusEvent: {
            data: components["schemas"]["SseSteeringStatusData"];
            /**
             * @description discriminator enum property added by openapi-typescript
             * @enum {string}
             */
            event: "steering_status";
        };
        /** SseToolExecutionEndData */
        SseToolExecutionEndData: {
            /** Content */
            content: string;
            /**
             * Duration Ms
             * @default null
             */
            duration_ms?: number | null;
            /** Is Error */
            is_error: boolean;
            /**
             * Postprocess Ms
             * @default null
             */
            postprocess_ms?: number | null;
            /** Run Id */
            run_id: string;
            /** Tool Call Id */
            tool_call_id: string;
            /** Tool Name */
            tool_name: string;
        };
        /** SseToolExecutionEndEvent */
        SseToolExecutionEndEvent: {
            data: components["schemas"]["SseToolExecutionEndData"];
            /**
             * @description discriminator enum property added by openapi-typescript
             * @enum {string}
             */
            event: "tool_execution_end";
        };
        /** SseToolExecutionUpdateData */
        SseToolExecutionUpdateData: {
            /** Content */
            content: string;
            /** Is Error */
            is_error: boolean;
            /** Run Id */
            run_id: string;
            /** Tool Call Id */
            tool_call_id: string;
            /** Tool Name */
            tool_name: string;
        };
        /** SseToolExecutionUpdateEvent */
        SseToolExecutionUpdateEvent: {
            data: components["schemas"]["SseToolExecutionUpdateData"];
            /**
             * @description discriminator enum property added by openapi-typescript
             * @enum {string}
             */
            event: "tool_execution_update";
        };
        /** SseToolResultData */
        SseToolResultData: {
            /** Content */
            content: string;
            /**
             * Duration Ms
             * @default null
             */
            duration_ms?: number | null;
            /** Entry Id */
            entry_id: string;
            /** Is Error */
            is_error: boolean;
            /** Parent Id */
            parent_id: string | null;
            /**
             * Postprocess Ms
             * @default null
             */
            postprocess_ms?: number | null;
            /** Run Id */
            run_id: string;
            /** Tool Call Id */
            tool_call_id: string;
        };
        /** SseToolResultEvent */
        SseToolResultEvent: {
            data: components["schemas"]["SseToolResultData"];
            /**
             * @description discriminator enum property added by openapi-typescript
             * @enum {string}
             */
            event: "tool_result";
        };
        /** SseToolStartData */
        SseToolStartData: {
            /** Arguments */
            arguments: {
                [key: string]: components["schemas"]["JsonValue"];
            };
            /** Name */
            name: string;
            /** Run Id */
            run_id: string;
            /** Tool Call Id */
            tool_call_id: string;
        };
        /** SseToolStartEvent */
        SseToolStartEvent: {
            data: components["schemas"]["SseToolStartData"];
            /**
             * @description discriminator enum property added by openapi-typescript
             * @enum {string}
             */
            event: "tool_start";
        };
        /** SseTurnEndData */
        SseTurnEndData: {
            /**
             * Duration Ms
             * @default null
             */
            duration_ms?: number | null;
            /** Run Id */
            run_id: string;
            /**
             * Status
             * @enum {string}
             */
            status: "completed" | "failed" | "cancelled";
            /**
             * Stop Reason
             * @default null
             */
            stop_reason?: string | null;
            /** Turn Id */
            turn_id: string;
        };
        /** SseTurnEndEvent */
        SseTurnEndEvent: {
            data: components["schemas"]["SseTurnEndData"];
            /**
             * @description discriminator enum property added by openapi-typescript
             * @enum {string}
             */
            event: "turn_end";
        };
        /** SseTurnStartData */
        SseTurnStartData: {
            /** Run Id */
            run_id: string;
            /**
             * Timestamp
             * @default null
             */
            timestamp?: number | null;
            /** Turn Id */
            turn_id: string;
            /**
             * Turn Index
             * @default null
             */
            turn_index?: number | null;
        };
        /** SseTurnStartEvent */
        SseTurnStartEvent: {
            data: components["schemas"]["SseTurnStartData"];
            /**
             * @description discriminator enum property added by openapi-typescript
             * @enum {string}
             */
            event: "turn_start";
        };
        /** SseEventEnvelope */
        SseEventEnvelope: components["schemas"]["SseTurnStartEvent"] | components["schemas"]["SseTurnEndEvent"] | components["schemas"]["SseMessageStartEvent"] | components["schemas"]["SseMessageUpdateEvent"] | components["schemas"]["SseMessageEndEvent"] | components["schemas"]["SseToolStartEvent"] | components["schemas"]["SseToolExecutionUpdateEvent"] | components["schemas"]["SseToolExecutionEndEvent"] | components["schemas"]["SseToolResultEvent"] | components["schemas"]["SseCompactionStartEvent"] | components["schemas"]["SseCompactionEndEvent"] | components["schemas"]["SseSteeringStatusEvent"] | components["schemas"]["SseCustomMessageEvent"] | components["schemas"]["SseDoneEvent"] | components["schemas"]["SseErrorEvent"];
    };
    responses: never;
    parameters: never;
    requestBodies: never;
    headers: never;
    pathItems: never;
}
export type $defs = Record<string, never>;
export type operations = Record<string, never>;
