from typing import Literal

from app.ai.messages import Model

COMPACTION_SUMMARY_PREFIX = "The conversation history before this point was compacted into the following summary:\n\n<summary>\n"
COMPACTION_SUMMARY_SUFFIX = "\n</summary>"


class CompactionSummaryMessage(Model):
    role: Literal["compactionSummary"]
    summary: str
    tokens_before: int
    timestamp: int | float
