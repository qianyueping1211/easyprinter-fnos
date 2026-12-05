import threading
import time


class CloudJobWakeupGate:
    """Thread-safe, generation-based wake coalescer for fnOS cloud polling.

    WebSocket is deliberately only a wake hint.  The caller still performs the
    released HTTP ``GET /api/v1/client/jobs`` request and all authoritative job
    handling stays in ``cloud_client.py``.

    Generations prevent a lost-wakeup race when a hint arrives while an HTTP
    poll is already in flight.  Multiple hints may coalesce into one immediate
    follow-up poll, but a hint that arrives after a generation was consumed
    remains pending for the next drain.
    """

    def __init__(self):
        self._condition = threading.Condition()
        self._requested_generation = 0
        self._consumed_generation = 0

    def request_wake(self):
        """Record one best-effort wake hint and wake any waiting poll loop."""
        with self._condition:
            self._requested_generation += 1
            generation = self._requested_generation
            self._condition.notify_all()
            return generation

    def has_pending_wake(self):
        with self._condition:
            return self._requested_generation != self._consumed_generation

    def consume_if_idle(self, poll_in_flight=False):
        """Consume all hints observed so far only when the HTTP poll is idle."""
        with self._condition:
            if poll_in_flight or self._requested_generation == self._consumed_generation:
                return False
            self._consumed_generation = self._requested_generation
            return True

    def wait(self, timeout, stop_event=None):
        """Wait without consuming: Preview consumes only immediately before GET."""
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._condition:
            while self._requested_generation == self._consumed_generation:
                if stop_event is not None and stop_event.is_set():
                    return False
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._condition.wait(remaining)
            return True

    def wait_for_change(self, generation, timeout, stop_event=None):
        """Busy workers retain pending wakes without spinning on an old hint."""
        with self._condition:
            return self._condition.wait_for(
                lambda: self._requested_generation != generation
                    or (stop_event is not None and stop_event.is_set()),
                timeout=max(0.0, float(timeout)))

    def wait_and_consume(self, timeout):
        """Wait up to ``timeout`` seconds for a wake and consume it atomically.

        This is intended to replace ``time.sleep(poll_interval)`` only in the
        later shadow-WebSocket integration stage.  If no wake arrives, False is
        returned at the normal fallback-poll deadline.  If a wake is already
        pending (including one received while the preceding HTTP request was in
        flight), the method returns True immediately.
        """
        timeout = max(0.0, float(timeout or 0.0))
        deadline = time.monotonic() + timeout
        with self._condition:
            while self._requested_generation == self._consumed_generation:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._condition.wait(remaining)

            self._consumed_generation = self._requested_generation
            return True

    def reset(self):
        with self._condition:
            self._requested_generation = 0
            self._consumed_generation = 0
            self._condition.notify_all()

    @property
    def requested_generation(self):
        with self._condition:
            return self._requested_generation

    @property
    def consumed_generation(self):
        with self._condition:
            return self._consumed_generation
