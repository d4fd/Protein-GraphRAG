"""Bounded retries and a run-wide stop for unhealthy model routes."""

from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http.client import IncompleteRead
from subprocess import TimeoutExpired
from threading import Event, Lock
from time import monotonic
from urllib.error import URLError

from .subscription import LunaAccessError
from .openrouter import ProviderHTTPError


class ProviderPaused(RuntimeError):
    """An unhealthy model route paused the run."""


class ProviderRecovery:
    attempts = 3
    max_wait = 60
    transient_statuses = {408, 429, 500, 502, 503, 504}
    access_statuses = {401, 402, 403}
    transport_errors = (TimeoutError, TimeoutExpired, ConnectionError, IncompleteRead)

    def __init__(self, events):
        self.events = events
        self.stop = Event()
        self.lock = Lock()
        self.failures = {}
        self.cooldown_until = {}
        self.reason = None

    @staticmethod
    def retry_after(value):
        if not value:
            return 0
        try:
            return max(0, int(value))
        except (TypeError, ValueError):
            try:
                when = parsedate_to_datetime(value)
                if when.tzinfo is None:
                    when = when.replace(tzinfo=timezone.utc)
                return max(0, (when - datetime.now(timezone.utc)).total_seconds())
            except (TypeError, ValueError, OverflowError):
                return 0

    def classify(self, error):
        if isinstance(error, ProviderHTTPError):
            if error.status in self.access_statuses | self.transient_statuses:
                return f'HTTP {error.status}', error.status in self.access_statuses, self.retry_after(error.retry_after)
        elif isinstance(error, LunaAccessError):
            return error.reason, error.reason != 'rate limited', 0
        elif isinstance(error, self.transport_errors) or (
            isinstance(error, URLError) and isinstance(error.reason, self.transport_errors)
        ):
            return type(error).__name__, False, 0
        return None

    def wait_for_route(self, route):
        while not self.stop.is_set():
            with self.lock:
                delay = self.cooldown_until.get(route, 0) - monotonic()
            if delay <= 0:
                return
            self.stop.wait(delay)
        raise ProviderPaused

    def call(self, route, invoke, *args, **kwargs):
        for attempt in range(1, self.attempts + 1):
            self.wait_for_route(route)
            try:
                result = invoke(*args, **kwargs)
            except (ProviderHTTPError, LunaAccessError, URLError, *self.transport_errors) as error:
                issue = self.classify(error)
                if issue is None:
                    raise
                reason, hard_stop, retry_after = issue
                delay = max(2 ** (attempt - 1), retry_after)
                with self.lock:
                    if self.stop.is_set():
                        raise ProviderPaused from error
                    count = self.failures.get(route, 0) + 1
                    self.failures[route] = count
                    pause = hard_stop or count >= self.attempts or delay > self.max_wait
                    if pause:
                        self.reason = {'route': route, 'reason': reason, 'retry_after_seconds': retry_after}
                        self.stop.set()
                    else:
                        self.cooldown_until[route] = max(self.cooldown_until.get(route, 0), monotonic() + delay)
                if pause:
                    self.events.emit('error', 'providers',
                                     f'{route} paused the run ({reason}). Checkpoint kept. Use --resume after recovery.',
                                     route=route, reason=reason, retry_after_seconds=retry_after)
                    raise ProviderPaused from error
                if attempt == self.attempts:
                    raise
                self.events.emit('warning', 'providers', f'{route} returned {reason}. Retrying in {delay:g} s.',
                                 route=route, attempt=attempt, retry_seconds=delay)
            else:
                with self.lock:
                    self.failures[route] = 0
                return result
