"""Zero-dependency ComfyUI idle VRAM/RAM unload watchdog."""
from __future__ import annotations

import os
import threading
import time
from typing import Any, Callable


def _parse_float_env(name: str, default: float, *, minimum: float | None = None) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        val = default
    else:
        try:
            val = float(raw)
        except ValueError:
            val = default
    if minimum is not None and val < minimum:
        return minimum
    return val


class IdleUnloadWatchdog:
    """Requests ComfyUI `unload_models` + `free_memory` after sustained queue idleness."""

    def __init__(
        self,
        prompt_queue: Any,
        has_loaded_models: Callable[[], bool],
        *,
        idle_unload_sec: float = 180.0,
        poll_sec: float = 15.0,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        logger: Callable[[str], None] | None = None,
    ) -> None:
        self.prompt_queue = prompt_queue
        self.has_loaded_models = has_loaded_models
        self.idle_unload_sec = float(idle_unload_sec)
        self.poll_sec = max(5.0, float(poll_sec)) if poll_sec > 0 else 5.0
        self._clock = clock
        self._wall_clock = wall_clock
        self._logger = logger or print
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

        now = self._clock()
        self.last_active_mono: float = now
        self.unloaded_since_activity: bool = False
        self._saw_clean: bool = False
        self._last_unload_request_mono: float | None = None
        self.unload_count: int = 0
        self.last_unload_at: float | None = None
        self.last_queue_busy: bool = False
        self.last_models_loaded: bool = False

    @property
    def enabled(self) -> bool:
        return self.idle_unload_sec > 0

    def _queue_busy(self) -> bool:
        running, pending = self.prompt_queue.get_current_queue()
        return bool(running or pending)

    def _safe_models_loaded(self) -> bool:
        try:
            return bool(self.has_loaded_models())
        except Exception:
            return False

    def tick(self) -> str:
        with self._lock:
            now = self._clock()
            if not self.enabled:
                return "disabled"
            try:
                busy = self._queue_busy()
                self.last_queue_busy = busy
                if busy:
                    self.last_active_mono = now
                    self.unloaded_since_activity = False
                    self._saw_clean = False
                    self._last_unload_request_mono = None
                    self.last_models_loaded = self._safe_models_loaded()
                    return "busy"

                loaded = self._safe_models_loaded()
                self.last_models_loaded = loaded
                if not loaded:
                    self.unloaded_since_activity = True
                    self._saw_clean = True
                    self._last_unload_request_mono = None
                    return "already_clean"

                if self.unloaded_since_activity:
                    # Detect models reloaded by a short task that completed between polling ticks.
                    if self._saw_clean:
                        self._saw_clean = False
                        self.unloaded_since_activity = False
                        self.last_active_mono = now
                        return "waiting"
                    q_flags = getattr(self.prompt_queue, "flags", None)
                    flags_consumed = isinstance(q_flags, dict) and not q_flags.get("unload_models")
                    last_req = self._last_unload_request_mono
                    elapsed_since_req = (now - last_req) if last_req is not None else float("inf")
                    retry_grace = self.idle_unload_sec if flags_consumed else max(self.idle_unload_sec * 2.0, 300.0)
                    if elapsed_since_req < retry_grace:
                        return "already_requested"
                    self.unloaded_since_activity = False
                    self._last_unload_request_mono = None

                idle_s = now - self.last_active_mono
                if idle_s < self.idle_unload_sec:
                    return "waiting"

                # Re-check queue immediately before setting unload flags to avoid racing new prompts.
                if self._queue_busy():
                    self.last_queue_busy = True
                    self.last_active_mono = self._clock()
                    self.unloaded_since_activity = False
                    self._saw_clean = False
                    self._last_unload_request_mono = None
                    return "busy"

                self.prompt_queue.set_flag("unload_models", True)
                self.prompt_queue.set_flag("free_memory", True)
                self.unloaded_since_activity = True
                self._saw_clean = False
                self._last_unload_request_mono = now
                self.unload_count += 1
                self.last_unload_at = self._wall_clock()
                self._logger(
                    f"[opl-idle-unload] idle>={idle_s:.1f}s (threshold={self.idle_unload_sec:.1f}s); "
                    "requested unload_models+free_memory"
                )
                return "unloaded"
            except Exception as exc:
                self._logger(f"[opl-idle-unload] tick error: {exc!r}")
                return "error"

    def status_snapshot(self) -> dict[str, Any]:
        with self._lock:
            now = self._clock()
            try:
                busy = self._queue_busy()
            except Exception:
                busy = self.last_queue_busy
            loaded = self._safe_models_loaded()
            idle_s = 0.0 if busy else max(0.0, now - self.last_active_mono)
            return {
                "enabled": self.enabled,
                "idle_unload_sec": self.idle_unload_sec,
                "poll_sec": self.poll_sec,
                "queue_busy": busy,
                "models_loaded": loaded,
                "idle_seconds": round(idle_s, 3),
                "unload_count": self.unload_count,
                "last_unload_at": self.last_unload_at,
            }

    def start(self) -> None:
        if not self.enabled:
            return
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            thread = threading.Thread(target=self._run_loop, name="opl-idle-unload", daemon=True)
            self._thread = thread
            thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=2.0)

    def _run_loop(self) -> None:
        while not self._stop_event.wait(timeout=self.poll_sec):
            self.tick()


NODE_CLASS_MAPPINGS: dict[str, Any] = {}
NODE_DISPLAY_NAME_MAPPINGS: dict[str, str] = {}
WATCHDOG: IdleUnloadWatchdog | None = None


def _default_has_loaded_models(model_management: Any) -> bool:
    loaded = getattr(model_management, "current_loaded_models", None)
    if loaded:
        return True
    try:
        import torch  # type: ignore[import-not-found]

        if torch.cuda.is_available() and torch.cuda.memory_allocated() > 64 * 1024 * 1024:
            return True
    except Exception:
        pass
    return False


def _install_into_comfy() -> None:
    global WATCHDOG
    from aiohttp import web  # type: ignore[import-not-found]
    import comfy.model_management as model_management  # type: ignore[import-not-found]
    from server import PromptServer  # type: ignore[import-not-found]

    server = getattr(PromptServer, "instance", None)
    if server is None:
        return

    idle_sec = _parse_float_env("OPL_COMFY_IDLE_UNLOAD_SEC", 180.0)
    poll_sec = _parse_float_env("OPL_COMFY_IDLE_POLL_SEC", 15.0, minimum=5.0)
    watchdog = IdleUnloadWatchdog(
        server.prompt_queue,
        lambda: _default_has_loaded_models(model_management),
        idle_unload_sec=idle_sec,
        poll_sec=poll_sec,
        logger=lambda msg: print(msg, flush=True),
    )
    WATCHDOG = watchdog
    watchdog.start()

    @server.routes.get("/opl-idle-unload/status")
    async def opl_idle_unload_status(_request: Any) -> Any:
        return web.json_response(watchdog.status_snapshot())


try:
    _install_into_comfy()
except Exception:
    # Fail-open so standalone imports and non-ComfyUI test runners never break.
    pass
