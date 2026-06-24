"""File system watcher for shared folders.

Monitors configured shared folders for file changes (add/remove/rename)
and triggers automatic rescans when changes are detected.

Uses the watchdog library for platform-native filesystem events
(ReadDirectoryChangesW on Windows, inotify on Linux, FSEvents on macOS).

Runs as a daemon thread, modeled after SSDPAdvertiser.
"""

import os
import threading

from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

DEBOUNCE_SECONDS = 2.0     # quiet period before triggering rescan
RETRY_INTERVAL = 30.0       # seconds between retries for missing folders


class _CreationHandler(FileSystemEventHandler):
    """Handles file system events and debounces them.

    Each new event resets a timer. When no events arrive for
    DEBOUNCE_SECONDS, the callback fires once.
    """

    def __init__(self, callback, lock):
        super().__init__()
        self._callback = callback
        self._lock = lock
        self._timer = None

    def on_any_event(self, event):
        # Ignore directory-only events
        if event.is_directory:
            return
        # Ignore hidden files (matches MediaStore._scan_folder behavior)
        name = os.path.basename(event.src_path)
        if name.startswith('.'):
            return
        self._reset_timer()

    def _reset_timer(self):
        """Cancel any pending timer and start a new one."""
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
            self._timer = threading.Timer(DEBOUNCE_SECONDS, self._fire)
            self._timer.daemon = True
            self._timer.start()

    def _fire(self):
        """Called when the debounce timer expires."""
        try:
            self._callback()
        except Exception as exc:
            print(f"  [WATCH] Error in rescan callback: {exc}")

    def cancel(self):
        """Cancel the pending timer, if any."""
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None


class FolderWatcher:
    """Watches shared folders for changes and triggers rescans.

    Usage:
        watcher = FolderWatcher(rescan_callback)
        watcher.set_folders(["/path/to/videos"])
        watcher.start()
        ...
        watcher.stop()
    """

    def __init__(self, callback):
        self._callback = callback
        self._running = False
        self._lock = threading.Lock()
        self._thread = None
        self._observer = None
        self._handler = None
        self._watched_folders = []

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def set_folders(self, folder_paths):
        """Update the list of folders to watch.

        Restarts the observer if already running so the new set
        takes effect immediately.
        """
        self._watched_folders = list(folder_paths)
        if self._running:
            self._restart_observer()

    def start(self):
        """Start the watcher thread."""
        if self._running:
            return
        self._running = True
        self._start_observer()
        self._thread = threading.Thread(
            target=self._run_loop,
            daemon=True,
            name="folder-watcher",
        )
        self._thread.start()

    def stop(self):
        """Stop the watcher thread and observer."""
        self._running = False
        self._stop_observer()

    def is_running(self):
        """Return whether the watcher is active."""
        return self._running

    def get_watched_folders(self):
        """Return a copy of the watched folder list."""
        return list(self._watched_folders)

    # ------------------------------------------------------------------
    # Observer management
    # ------------------------------------------------------------------

    def _start_observer(self):
        """Create observer and schedule all valid folders."""
        if self._observer is not None:
            return

        self._observer = Observer()
        self._handler = _CreationHandler(self._callback, self._lock)

        for folder_path in self._watched_folders:
            self._schedule_folder(folder_path)

        try:
            self._observer.start()
        except Exception as exc:
            print(f"  [WATCH] Failed to start observer: {exc}")
            self._stop_observer()

    def _stop_observer(self):
        """Stop and clean up the observer."""
        if self._handler is not None:
            self._handler.cancel()
            self._handler = None

        if self._observer is not None:
            try:
                self._observer.stop()
                self._observer.join(timeout=2.0)
            except Exception as exc:
                print(f"  [WATCH] Error stopping observer: {exc}")
            self._observer = None

    def _restart_observer(self):
        """Stop and restart the observer with the current folder list."""
        self._stop_observer()
        if self._running:
            self._start_observer()

    def _schedule_folder(self, folder_path):
        """Schedule a single folder for watching.

        Returns True if the folder was scheduled, False otherwise.
        """
        if self._observer is None:
            return False

        folder_path = os.path.normpath(folder_path)

        if not os.path.isdir(folder_path):
            print(f"  [WATCH] Folder not found, will retry: {folder_path}")
            return False

        # UNC paths are not supported by watchdog on Windows
        if os.name == 'nt' and folder_path.startswith('\\\\'):
            print(f"  [WATCH] UNC paths are not supported for auto-detection: "
                  f"{folder_path}")
            return False

        try:
            self._observer.schedule(
                self._handler, folder_path, recursive=True
            )
            print(f"  [WATCH] Watching: {folder_path}")
            return True
        except PermissionError:
            print(f"  [WATCH] Permission denied: {folder_path}")
            return False
        except OSError as exc:
            print(f"  [WATCH] Cannot watch {folder_path}: {exc}")
            return False

    # ------------------------------------------------------------------
    # Thread loop
    # ------------------------------------------------------------------

    def _run_loop(self):
        """Main watcher thread: periodically retry missing folders."""
        # Initial settle: give the observer time to start
        settling = 5.0
        while self._running and settling > 0:
            wait = min(1.0, settling)
            if not self._running:
                return
            # Use a short sleep in a loop so we check _running
            import time
            time.sleep(wait)
            settling -= wait

        while self._running:
            self._retry_missing_folders()
            # Sleep in 1s increments so we can respond to stop() quickly
            for _ in range(int(RETRY_INTERVAL)):
                if not self._running:
                    return
                import time
                time.sleep(1)

    def _retry_missing_folders(self):
        """Retry folders that were not available when first scheduled.

        Checks all configured folders against currently watched paths
        and restarts the observer if any are missing.
        """
        if not self._watched_folders:
            return

        # Collect currently scheduled paths from the observer
        watched_set = set()
        if self._observer is not None:
            watched_set = set(
                os.path.normpath(w.path)
                for w in self._observer._watches  # internal but stable
            )

        missing = [
            p for p in self._watched_folders
            if os.path.normpath(p) not in watched_set
        ]

        if missing:
            self._restart_observer()
