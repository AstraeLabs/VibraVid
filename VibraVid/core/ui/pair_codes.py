# 06.12.26

import contextlib
import sys
import threading
import uuid

_sink_state = threading.local()


class PairCodeBroker:
    def __init__(self):
        self._lock = threading.Lock()
        self._codes: dict[str, dict] = {}
        self._cancelled: set[str] = set()

    def publish(self, key: str, info: dict) -> None:
        with self._lock:
            self._codes[key] = {**info, "key": key}
            self._cancelled.discard(key)

    def clear(self, key: str) -> None:
        with self._lock:
            self._codes.pop(key, None)
            self._cancelled.discard(key)

    def cancel(self, key: str) -> bool:
        """Ask the pairing listed under *key* to stop waiting; False when there is none."""
        with self._lock:
            if key not in self._codes:
                return False
            self._cancelled.add(key)
            return True

    def is_cancelled(self, key: str) -> bool:
        with self._lock:
            return key in self._cancelled

    def list_pending(self) -> list[dict]:
        with self._lock:
            return [dict(info) for info in self._codes.values()]


pair_code_broker = PairCodeBroker()


class BrokerSink:
    def __init__(self, key: str | None = None, label: str = "", is_cancelled=None):
        self.key = key or uuid.uuid4().hex
        self.label = label
        self._is_cancelled = is_cancelled

    def show(self, info: dict) -> None:
        pair_code_broker.publish(self.key, {**info, "label": self.label})

    def clear(self) -> None:
        pair_code_broker.clear(self.key)

    def cancelled(self) -> bool:
        if pair_code_broker.is_cancelled(self.key):
            return True
        try:
            return bool(self._is_cancelled and self._is_cancelled())
        except Exception:
            return False


def current_pair_sink():
    """The sink bound to this thread, or ``None``."""
    return getattr(_sink_state, "sink", None)


@contextlib.contextmanager
def bind_pair_sink(sink):
    """Show the pair codes asked for on this thread to *sink* while the block runs."""
    previous = current_pair_sink()
    _sink_state.sink = sink
    try:
        yield sink
    finally:
        _sink_state.sink = previous


def can_pair() -> bool:
    """Whether a pair code shown now reaches somebody: a GUI/TUI/login job listens on this thread, or there is a console."""
    if current_pair_sink() is not None:
        return True
    from VibraVid.remote.isolation import current_job

    if current_job() is not None:
        return True
    try:
        return bool(sys.stdin and sys.stdin.isatty())
    except (AttributeError, ValueError):
        return False
