import asyncio
from typing import Set, Tuple


class AnalyticsBroadcaster:
    """
    Thread-safe and async-safe pub/sub broadcaster for real-time
    counsellor KPI analytics updates.
    """

    def __init__(self):
        self._subscribers: Set[Tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = set()

    async def subscribe(self) -> asyncio.Queue:
        loop = asyncio.get_running_loop()
        queue = asyncio.Queue(maxsize=10)
        self._subscribers.add((loop, queue))
        return queue

    def unsubscribe(self, queue: asyncio.Queue):
        self._subscribers = {pair for pair in self._subscribers if pair[1] is not queue}

    def notify(self):
        """
        Notify all connected SSE streams that an evaluation, submission,
        or counsellor disposition update occurred.
        Safe to call from sync routes (threadpool) and async routes alike.
        """
        for loop, queue in list(self._subscribers):
            try:
                def _push():
                    if not queue.full():
                        try:
                            queue.put_nowait(True)
                        except Exception:
                            pass

                if loop.is_running():
                    loop.call_soon_threadsafe(_push)
            except Exception:
                pass


broadcaster = AnalyticsBroadcaster()


def notify_analytics_update():
    """Trigger real-time broadcast to all connected counsellor dashboard clients."""
    broadcaster.notify()
