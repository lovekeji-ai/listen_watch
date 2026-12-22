"""分开的短录音/会议队列。云端任务未完成时让出工作线程。"""
import heapq
import logging
import threading
import time
from pathlib import Path

logger = logging.getLogger(__name__)


class WorkQueue:
    def __init__(self, callback, is_meeting):
        self.callback = callback
        self.is_meeting = is_meeting
        self._condition = threading.Condition()
        self._heaps = {False: [], True: []}
        self._pending = set()
        self._sequence = 0
        self._stopped = False
        self._threads = []

    def start(self):
        for meeting in (False, True):
            thread = threading.Thread(target=self._run, args=(meeting,), daemon=True,
                                      name="meetings" if meeting else "voice-memos")
            thread.start()
            self._threads.append(thread)

    def submit(self, path: Path):
        path = path.resolve()
        with self._condition:
            if path in self._pending:
                return
            meeting = self.is_meeting(path)
            self._pending.add(path)
            self._push(path, meeting, 0)

    def _push(self, path, meeting, delay):
        self._sequence += 1
        heapq.heappush(self._heaps[meeting], (time.monotonic() + delay, self._sequence, path))
        self._condition.notify_all()

    def _run(self, meeting):
        from listen_watch.transcriber import TranscriptionPending
        while True:
            with self._condition:
                heap = self._heaps[meeting]
                while not self._stopped:
                    if not heap:
                        self._condition.wait()
                    elif heap[0][0] > time.monotonic():
                        self._condition.wait(timeout=heap[0][0] - time.monotonic())
                    else:
                        _, _, path = heapq.heappop(heap)
                        break
                if self._stopped:
                    return
            delay = None
            try:
                self.callback(path)
            except TranscriptionPending as exc:
                delay = exc.retry_after
            except Exception:
                logger.exception("队列处理失败: %s", path.name)
                delay = 300
            finally:
                with self._condition:
                    if delay is None:
                        self._pending.discard(path)
                    else:
                        self._push(path, meeting, delay)

    def stop(self):
        with self._condition:
            self._stopped = True
            self._condition.notify_all()
        for thread in self._threads:
            thread.join(timeout=2)
