from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class AgentEvent:
    event: Literal[
        "turn_start", "turn_end",
        "message_start", "message_update", "message_end", "tool_start",
        "tool_execution_update", "tool_execution_end", "tool_result",
        "steering_status", "compaction_start", "compaction_end",
        "custom_message", "done", "error",
    ]
    data: dict
