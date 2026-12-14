"""Project recovery instructions only into model-facing tool messages."""

from sagents.v2.contracts.errors import RuntimeErrorInfo, error_diagnostic_message
from sagents.v2.contracts.items import TextBlock

RECOVERY_GUIDANCE = (
    "Handle this failure autonomously using the recorded error and available tools. "
    "Correct invalid inputs, inspect status or outputs, or choose a safe alternative. "
    "Reuse successful sibling results; do not repeat completed operations. "
    "Do not ask the user to diagnose a tool failure. Approval and genuinely missing "
    "credentials, resources or task information still require the appropriate user action."
)


def with_recovery_feedback(content: tuple, error: RuntimeErrorInfo) -> tuple:
    diagnostic = error_diagnostic_message(error)
    if not any(
        isinstance(block, TextBlock) and diagnostic in block.text for block in content
    ):
        content = (*content, TextBlock(text=diagnostic))
    if not any(
        isinstance(block, TextBlock) and block.text == RECOVERY_GUIDANCE
        for block in content
    ):
        content = (*content, TextBlock(text=RECOVERY_GUIDANCE))
    return content
