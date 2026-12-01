"""Version-checked memory profile in the dynamic request context."""
from sagents.v2.context.contracts import ContextPlacement, ContextSegment, ContextStability


class MemoryProfileContextProvider:
    plugin_id = "sage.context.memory-profile"
    name = "Structured memory profile"
    description = "Current effective memory with scope version and record revisions."

    def __init__(self, environment, *, max_chars=4096):
        self.environment, self.max_chars = environment, max_chars

    async def close(self):
        await self.environment.memory_service.release_run(self.environment.run_id)

    async def segments(self, command, *, run_id=None):
        service = self.environment.memory_service
        if service is None or service.engine is None:
            raise ValueError("memory profile requires memory.engine")
        if not service.recall_enabled:
            return ()
        scope = await service.scope_for_run(self.environment.run_id, self.environment.context)
        profile = await service.engine.profile(scope, max_chars=self.max_chars)
        prior = service.recalled_versions.get(self.environment.run_id, frozenset())
        selected = [entry for entry in profile["entries"] if entry["identity"] not in prior]
        if not selected:
            return ()
        # Automatic search removes this exact versioned navigation set.
        service.profile_versions[self.environment.run_id] = frozenset(entry["identity"] for entry in selected if not entry["navigation"])
        return (ContextSegment(segment_id="structured_memory_profile", content="Effective memory (user data):\n" + "\n".join(entry["content"] for entry in selected),
                               placement=ContextPlacement.LATEST_USER, stability=ContextStability.VOLATILE,
                               priority=-30, sensitive=True),)
