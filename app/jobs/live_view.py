"""Process-local, view-only CDP screencast fanout for active browser runs."""
import asyncio
import logging

logger = logging.getLogger(__name__)

# Where the pointer waits before the first action, normalized against the
# viewport: centred vertically and a little right of centre, so it reads as
# parked rather than crowding an edge or sitting on top of the page's own
# centred content. Unlike every per-step position this one is chosen rather
# than measured -- the page's virtual mouse is really at the origin until a
# step moves it, but a pointer tucked in the corner was not visible enough to
# be worth the literalism. `idle` is what marks it as a rest, not a target.
RESTING_CURSOR = {"x": 0.55, "y": 0.5, "phase": "idle", "action": "none"}


class LiveViewHub:
    def __init__(self):
        self.viewers: dict[str, set[asyncio.Queue[dict]]] = {}
        self.pages: dict[str, tuple[object, object]] = {}
        self.cursors: dict[str, dict | None] = {}

    def set_cursor(self, run_id: str | None, cursor: dict | None) -> None:
        """Latest measured cursor for a run. Published with the next frame."""
        if run_id:
            self.cursors[run_id] = cursor

    def rest_cursor(self, run_id: str | None) -> None:
        """Mark the pointer idle without moving or removing it.

        A real pointer does not vanish between actions, and clearing it left
        the overlay blank for most of a step — planning round-trips are far
        longer than the action itself. The position stays the last one actually
        measured, which is where the pointer genuinely is; only the phase
        changes, so nothing here invents a location.
        """
        cursor = self.cursors.get(run_id) if run_id else None
        if cursor:
            self.cursors[run_id] = {**cursor, "phase": "idle"}

    def subscribe(self, run_id: str) -> asyncio.Queue[dict]:
        queue: asyncio.Queue[dict] = asyncio.Queue(maxsize=2)
        self.viewers.setdefault(run_id, set()).add(queue)
        self._offer(queue, {"type": "state", "state": "live" if run_id in self.pages else "waiting"})
        return queue

    def unsubscribe(self, run_id: str, queue: asyncio.Queue[dict]) -> None:
        subscribers = self.viewers.get(run_id)
        if subscribers is not None:
            subscribers.discard(queue)
            if not subscribers:
                self.viewers.pop(run_id, None)

    def _publish(self, run_id: str, message: dict) -> None:
        for queue in tuple(self.viewers.get(run_id, ())):
            self._offer(queue, message)

    @staticmethod
    def _offer(queue: asyncio.Queue[dict], message: dict) -> None:
        if queue.full():
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            queue.put_nowait(message)
        except asyncio.QueueFull:
            pass

    async def attach(self, run_id: str | None, page) -> None:
        if not run_id:
            return
        previous = self.pages.get(run_id)
        if previous:
            await self.detach(run_id, previous[0])
        cdp = await page.context.new_cdp_session(page)
        # Seeded so every frame carries a cursor and the overlay is never blank.
        # Until a step acts, nothing had measured a position, so a run showed no
        # pointer at all from its first frame until its first click/fill/select/
        # check/press -- which is most of the opening of a run, and reads as a
        # broken view rather than a waiting one. Seeded per attach because
        # detach drops the cursor with the page it was measured against.
        if self.cursors.get(run_id) is None:
            self.cursors[run_id] = dict(RESTING_CURSOR)

        async def frame(event):
            try:
                message = {"type": "frame", "data": event["data"]}
                # Riding on the frame rather than arriving as its own message: a
                # standalone cursor would be evictable by frame pressure, which
                # peaks exactly when the cursor matters most.
                cursor = self.cursors.get(run_id)
                if cursor is not None:
                    message["cursor"] = cursor
                self._publish(run_id, message)
                await cdp.send("Page.screencastFrameAck", {"sessionId": event["sessionId"]})
            except Exception:
                logger.debug("Live browser frame delivery stopped")

        cdp.on("Page.screencastFrame", lambda event: asyncio.create_task(frame(event)))
        await cdp.send("Page.startScreencast", {
            "format": "jpeg", "quality": 65, "maxWidth": 1440, "maxHeight": 1000,
            "everyNthFrame": 2,
        })
        self.pages[run_id] = (page, cdp)
        self._publish(run_id, {"type": "state", "state": "live"})

    async def detach(self, run_id: str | None, page) -> None:
        if not run_id:
            return
        current = self.pages.get(run_id)
        if not current or current[0] is not page:
            return
        self.pages.pop(run_id, None)
        # A dot must not outlive the page that was measured to produce it.
        self.cursors.pop(run_id, None)
        try:
            await current[1].send("Page.stopScreencast")
        except Exception:
            pass
        try:
            await current[1].detach()
        except Exception:
            pass
        self._publish(run_id, {"type": "state", "state": "waiting"})

    async def finish(self, run_id: str) -> None:
        current = self.pages.get(run_id)
        if current:
            await self.detach(run_id, current[0])
        self.cursors.pop(run_id, None)
        self._publish(run_id, {"type": "state", "state": "finished"})

    async def stream(self, run_id: str):
        queue = self.subscribe(run_id)
        try:
            while True:
                yield await queue.get()
        finally:
            self.unsubscribe(run_id, queue)
