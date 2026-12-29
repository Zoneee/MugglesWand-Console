"""Worker execution and bounded delivery to the Tk event loop."""
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from queue import Empty, Queue
from threading import Event, Thread
from traceback import format_exc
from typing import TypeVar

from console.device.session import DeviceLifetime

T = TypeVar("T")


def pending(mailbox: Queue[T], limit: int) -> Iterator[T]:
    """Run on Tk's thread and yield pending messages in arrival order."""
    for _ in range(limit):
        try:
            yield mailbox.get_nowait()
        except Empty:
            return


def start_worker(name: str, work: Callable[[], None]) -> Thread:
    thread = Thread(target=work, daemon=True, name=name)
    thread.start()
    return thread


def submit_result(name: str, work: Callable[[], T],
                  deliver: Callable[[T | None, Exception | None], None]) -> Thread:
    def execute() -> None:
        try:
            result = work()
        except Exception as error:
            deliver(None, error)
        else:
            deliver(result, None)

    return start_worker(name, execute)


def start_capture_job(name: str, operation: Callable[[], object], cancel: Event,
                      emit: Callable[..., None]) -> Thread:
    def work() -> None:
        try:
            emit("done", name=name, result=operation())
        except Exception as error:
            emit("log", message=format_exc())
            emit("failed", message=str(error), cancelled=cancel.is_set())

    return start_worker(f"wand-{name}", work)


@dataclass
class ConnectionEpoch:
    """Invalidates queued work when the host changes or a write supersedes a read."""

    generation: int = 0
    status_ticket: int = 0

    lifetime: DeviceLifetime = field(default_factory=DeviceLifetime)

    def change_host(self) -> bool:
        if not self.lifetime.retire():
            return False
        self.generation += 1
        self.lifetime = DeviceLifetime()
        return True

    def invalidate_status(self) -> None:
        self.status_ticket += 1

    def accepts_status(self, generation: int, ticket: int) -> bool:
        return (generation, ticket) == (self.generation, self.status_ticket)
