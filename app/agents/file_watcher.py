import asyncio
import os
import stat
from pathlib import Path
from typing import AsyncGenerator, Optional

from pydantic import Field, PrivateAttr
from watchdog.events import FileSystemEventHandler
from watchdog.observers.polling import PollingObserver

from app.agents.base import BaseAgent
from app.models.config import FileWatcherConfig
from app.models.events import FileEvent, FileVersion


class FileEventHandler(FileSystemEventHandler):
    """Forward discovered file versions to the asyncio event loop."""

    def __init__(self, agent: 'FileWatcherAgent', category: str):
        super().__init__()
        self.agent = agent
        self.category = category

    def on_created(self, event):
        if not event.is_directory:
            self._submit(Path(event.src_path))

    def on_moved(self, event):
        if not event.is_directory:
            self._submit(Path(event.dest_path))

    def _submit(self, path: Path):
        event = self.agent._read_file_event(path, self.category)
        loop = self.agent.event_loop
        if event is None or loop is None:
            return
        try:
            loop.call_soon_threadsafe(self.agent._queue_file_event, event)
        except RuntimeError:
            # A watchdog callback can race event loop shutdown.
            if not loop.is_closed():
                raise


class FileWatcherAgent(BaseAgent):
    """Monitor upload folders and deduplicate discovery of the same file version."""

    agent_type: str = "file_watcher"
    config: FileWatcherConfig
    file_event_queue: asyncio.Queue = Field(default_factory=asyncio.Queue)
    event_loop: Optional[asyncio.AbstractEventLoop] = None
    _observer: Optional[PollingObserver] = PrivateAttr(default=None)
    _pending: set[tuple[Path, Optional[FileVersion]]] = PrivateAttr(default_factory=set)

    async def _start_work(self):
        self.event_loop = asyncio.get_running_loop()
        self.file_event_queue = asyncio.Queue()
        self._pending.clear()
        await asyncio.to_thread(self._start_observer)
        self.logger.info("file_watcher_started")

    def _start_observer(self):
        observer = PollingObserver(timeout=self.config.polling_interval)
        categories = self.config.ensure_category_directories()
        for category in categories:
            path = self.config.base_upload_folder / category
            observer.schedule(FileEventHandler(self, category), str(path), recursive=False)
        observer.start()
        self._observer = observer
        self.logger.info("observers_started", category_count=len(categories))

    async def _stop_work(self):
        self.event_loop = None
        self.file_event_queue.put_nowait(None)
        if self._observer is not None:
            await asyncio.to_thread(self._stop_observer)
        self.logger.info("observers_stopped")

    def _stop_observer(self):
        self._observer.stop()
        self._observer.join(timeout=5.0)
        self._observer = None

    def _read_file_event(self, path: Path, category: str) -> Optional[FileEvent]:
        if path.suffix.lower() not in self.config.file_extensions:
            return None
        try:
            info = path.stat()
        except FileNotFoundError:
            return None
        except OSError as error:
            self.logger.warning("file_stat_error", file_path=str(path), error=str(error))
            return None
        if not stat.S_ISREG(info.st_mode):
            return None
        return FileEvent(file_path=path, category=category, file_size=info.st_size,
                         file_version=FileEvent.version_of(info))

    def _queue_file_event(self, file_event: FileEvent):
        key = (file_event.file_path, file_event.file_version)
        if not self.is_running or key in self._pending:
            return
        self._pending.add(key)
        self.file_event_queue.put_nowait(file_event)
        self.logger.log_file_event("file_detected", str(file_event.file_path),
                                   file_event.category, file_size=file_event.file_size)
        if self.metrics:
            self.metrics.record_file_detected(file_event.category)

    async def get_file_events(self) -> AsyncGenerator[FileEvent, None]:
        while self.is_running:
            file_event = await self.file_event_queue.get()
            if file_event is None or not self.is_running:
                return
            yield file_event

    def finish_file_event(self, file_event: FileEvent):
        self._pending.discard((file_event.file_path, file_event.file_version))

    def refresh_file_event(self, previous: FileEvent):
        event = self._read_file_event(previous.file_path, previous.category)
        if event is not None and event.file_version != previous.file_version:
            self._queue_file_event(event)

    def get_queue_size(self) -> int:
        return self.file_event_queue.qsize()

    async def scan_existing_files(self):
        self.logger.info("scanning_existing_files")
        for event in await asyncio.to_thread(self._scan_existing_files):
            self._queue_file_event(event)

    def _scan_existing_files(self) -> list[FileEvent]:
        events = []
        for category in self.config.get_categories():
            folder = self.config.base_upload_folder / category
            try:
                with os.scandir(folder) as entries:
                    for entry in entries:
                        event = self._read_file_event(Path(entry.path), category)
                        if event is not None:
                            events.append(event)
            except FileNotFoundError:
                continue
            except OSError as error:
                self.logger.warning("category_scan_failed", file_path=str(folder), error=str(error))
        return events
