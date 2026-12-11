"""PostgreSQL event wakeups. Consumers always replay from the audit ledger."""

import logging
from collections.abc import Callable
from threading import Event, Thread

_logger = logging.getLogger(__name__)


def notify(db, run_id: str) -> None:
    db.execute("SELECT pg_notify('ethnomed_events_' || md5(current_schema()), %s)", (run_id,))


class PostgresListener:
    def __init__(self, url: str, wake: Callable[[str], None]):
        self.url = url
        self.wake = wake
        self.stopped = Event()
        self.thread = Thread(target=self.listen, name="ethnomed-postgres-events", daemon=True)
        self.thread.start()

    def listen(self) -> None:
        import psycopg
        from psycopg import sql

        while not self.stopped.is_set():
            try:
                with psycopg.connect(self.url, connect_timeout=3, autocommit=True) as db:
                    (channel,) = db.execute("SELECT 'ethnomed_events_' || md5(current_schema())").fetchone()
                    db.execute(sql.SQL("LISTEN {}").format(sql.Identifier(channel)))
                    self.wake("")
                    while not self.stopped.is_set():
                        for change in db.notifies(timeout=0.5, stop_after=64):
                            self.wake(change.payload)
            except psycopg.Error:
                if not self.stopped.is_set():
                    _logger.warning("PostgreSQL notification listener will retry")
                    self.stopped.wait(3)

    def close(self) -> None:
        self.stopped.set()
        self.thread.join(timeout=4)
