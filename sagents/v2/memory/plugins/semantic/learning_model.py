"""Bounded learning inference through the borrowed model provider."""

async def stream_learning_model(model, source, system, payload, schema):
    from sagents.v2.contracts.common import new_id
    from sagents.v2.contracts.items import TextBlock
    from sagents.v2.context.plugins.summarizer_model.auxiliary import stream_auxiliary_model
    from sagents.v2.model.contracts import ModelMessage, ModelRequest
    from sagents.v2.model.provider import auxiliary_model_timeout_error
    request = ModelRequest(request_id=new_id("memory_learning"), run_id=source.run_id,
        session_id=source.session_id, model_binding="fast",
        messages=(ModelMessage(role="system", content=(TextBlock(text=system),)), ModelMessage(role="user", content=(TextBlock(text=payload),))),
        tools=(), tool_choice="none", metadata={"purpose": "memory_learning", "output_validation_schema": schema})
    response = None
    stream = stream_auxiliary_model(model, request, timeout_seconds=120,
        timeout_error=auxiliary_model_timeout_error(code="memory.learning.timeout", operation="memory learning", timeout_seconds=120,
                                                   plugin_id="sage.memory.engine.semantic").info)
    try:
        async for event in stream:
            if event.response is not None:
                response = event.response
    finally:
        await stream.aclose()
    if response is None:
        raise ValueError("memory learning model returned no completed response")
    return response.text
