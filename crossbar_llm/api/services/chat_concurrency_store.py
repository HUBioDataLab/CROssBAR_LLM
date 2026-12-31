from threading import BoundedSemaphore

from crossbar_llm.api.core.settings import Settings


class ChatConcurrencyStore:
    """Track how many chat requests are running in this API worker."""

    def __init__(self, max_concurrent_runs: int) -> None:
        self._slots = BoundedSemaphore(max_concurrent_runs)

    def try_acquire(self) -> bool:
        """Take a slot if one is free, or return False immediately."""
        return self._slots.acquire(blocking=False)

    def release(self) -> None:
        """Return a slot after the chat request ends."""
        self._slots.release()



chat_concurrency_store = ChatConcurrencyStore(max_concurrent_runs=Settings().chat_max_concurrent_runs)