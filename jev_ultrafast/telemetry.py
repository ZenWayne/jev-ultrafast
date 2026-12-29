"""CDP telemetry collector for console/JS errors, network failures, WebSockets, and media probes."""

from __future__ import annotations

import threading
import time
from collections import deque
from typing import Any

MEDIA_READINESS_JS = """(() => {
  const isVisible = el => {
    try {
      const r = el.getBoundingClientRect();
      return r.width > 0 && r.height > 0 && el.checkVisibility({checkOpacity: true, checkVisibilityCSS: true});
    } catch {
      return false;
    }
  };
  const images = [...document.querySelectorAll('img')].map(img => ({
    src: img.getAttribute('src') || '',
    current_src: img.currentSrc || '',
    alt: img.alt || '',
    complete: Boolean(img.complete),
    natural_width: Number(img.naturalWidth || 0),
    natural_height: Number(img.naturalHeight || 0),
    visible: isVisible(img),
    ready: Boolean(img.complete && img.naturalWidth > 0),
  }));
  const videos = [...document.querySelectorAll('video')].map(video => {
    const duration = Number.isFinite(video.duration) ? video.duration : null;
    const error = video.error ? {code: video.error.code, message: video.error.message || ''} : null;
    const readyState = Number(video.readyState || 0);
    return {
      src: video.getAttribute('src') || '',
      current_src: video.currentSrc || '',
      ready_state: readyState,
      network_state: Number(video.networkState || 0),
      duration,
      video_width: Number(video.videoWidth || 0),
      video_height: Number(video.videoHeight || 0),
      paused: Boolean(video.paused),
      ended: Boolean(video.ended),
      error,
      visible: isVisible(video),
      ready: Boolean(readyState >= 2 && duration !== null && duration > 0 && !error),
    };
  });
  return {images, videos};
})()"""


def summarize_media_readiness(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Build a structured media readiness report from MEDIA_READINESS_JS output."""
    data = raw or {}
    images = list(data.get("images") or [])
    videos = list(data.get("videos") or [])
    ready_images = sum(1 for item in images if item.get("ready"))
    ready_videos = sum(1 for item in videos if item.get("ready"))
    return {
        "images": images,
        "videos": videos,
        "summary": {
            "total_images": len(images),
            "ready_images": ready_images,
            "broken_images": len(images) - ready_images,
            "total_videos": len(videos),
            "ready_videos": ready_videos,
            "broken_videos": len(videos) - ready_videos,
        },
    }


def _format_console_args(args: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for arg in args:
        if "value" in arg and arg["value"] is not None:
            parts.append(str(arg["value"]))
        elif arg.get("description"):
            parts.append(str(arg["description"]))
        elif arg.get("unserializableValue"):
            parts.append(str(arg["unserializableValue"]))
        else:
            parts.append(str(arg.get("type", "")))
    return " ".join(part for part in parts if part)


class TelemetryCollector:
    """Collects structured CDP diagnostics for a browser session."""

    def __init__(
        self,
        *,
        session_id: str | None = None,
        slow_request_ms: float = 3000.0,
        max_events: int = 1000,
    ):
        self.session_id = session_id
        self.slow_request_ms = slow_request_ms
        self.max_events = max_events
        self._lock = threading.Lock()
        self._console_events: deque[dict[str, Any]] = deque(maxlen=max_events)
        self._exceptions: deque[dict[str, Any]] = deque(maxlen=max_events)
        self._network_failures: deque[dict[str, Any]] = deque(maxlen=max_events)
        self._slow_requests: deque[dict[str, Any]] = deque(maxlen=max_events)
        self._websocket_errors: deque[dict[str, Any]] = deque(maxlen=max_events)
        self._websockets: dict[str, dict[str, Any]] = {}
        self._pending_requests: dict[str, dict[str, Any]] = {}

    def handle_event(
        self,
        method: str,
        params: dict[str, Any],
        session_id: str | None = None,
    ) -> None:
        if self.session_id is not None and session_id != self.session_id:
            return

        with self._lock:
            if method == "Runtime.consoleAPICalled":
                self._on_console(params)
            elif method == "Runtime.exceptionThrown":
                self._on_exception(params)
            elif method == "Network.requestWillBeSent":
                self._on_request_will_be_sent(params)
            elif method == "Network.responseReceived":
                self._on_response_received(params)
            elif method == "Network.loadingFailed":
                self._on_loading_failed(params)
            elif method == "Network.loadingFinished":
                request_id = params.get("requestId")
                if request_id:
                    self._pending_requests.pop(request_id, None)
            elif method == "Network.webSocketCreated":
                self._on_ws_created(params)
            elif method == "Network.webSocketHandshakeResponseReceived":
                self._on_ws_handshake(params)
            elif method == "Network.webSocketFrameError":
                self._on_ws_error(params)
            elif method == "Network.webSocketClosed":
                self._on_ws_closed(params)

    def _on_console(self, params: dict[str, Any]) -> None:
        level = str(params.get("type", "log"))
        if level not in {"error", "warning", "assert"}:
            return
        frames = (params.get("stackTrace") or {}).get("callFrames") or []
        top_frame = frames[0] if frames else {}
        self._console_events.append(
            {
                "level": "error" if level == "assert" else level,
                "text": _format_console_args(params.get("args") or []),
                "url": top_frame.get("url", ""),
                "line_number": top_frame.get("lineNumber"),
                "column_number": top_frame.get("columnNumber"),
                "timestamp": params.get("timestamp", time.time()),
            }
        )

    def _on_exception(self, params: dict[str, Any]) -> None:
        details = params.get("exceptionDetails") or {}
        exception_obj = details.get("exception") or {}
        self._exceptions.append(
            {
                "text": details.get("text", ""),
                "description": exception_obj.get("description") or exception_obj.get("value") or "",
                "url": details.get("url", ""),
                "line_number": details.get("lineNumber"),
                "column_number": details.get("columnNumber"),
                "timestamp": params.get("timestamp", time.time()),
            }
        )

    def _on_request_will_be_sent(self, params: dict[str, Any]) -> None:
        request_id = params.get("requestId")
        if not request_id:
            return
        if len(self._pending_requests) >= self.max_events * 2:
            oldest = next(iter(self._pending_requests))
            self._pending_requests.pop(oldest, None)
        req = params.get("request") or {}
        self._pending_requests[request_id] = {
            "url": req.get("url", ""),
            "method": req.get("method", "GET"),
            "resource_type": params.get("type", ""),
            "cdp_timestamp": params.get("timestamp"),
            "started_monotonic": time.monotonic(),
        }

    def _compute_duration_ms(self, pending: dict[str, Any] | None, cdp_ts: Any) -> float | None:
        if not pending:
            return None
        start_cdp = pending.get("cdp_timestamp")
        if isinstance(start_cdp, (int, float)) and isinstance(cdp_ts, (int, float)) and cdp_ts >= start_cdp:
            return round((cdp_ts - start_cdp) * 1000.0, 2)
        started = pending.get("started_monotonic")
        if isinstance(started, (int, float)):
            return round((time.monotonic() - started) * 1000.0, 2)
        return None

    def _on_response_received(self, params: dict[str, Any]) -> None:
        request_id = params.get("requestId", "")
        pending = self._pending_requests.get(request_id)
        response = params.get("response") or {}
        status = int(response.get("status", 0) or 0)
        url = response.get("url") or (pending.get("url") if pending else "")
        method = pending.get("method", "") if pending else ""
        resource_type = params.get("type") or (pending.get("resource_type", "") if pending else "")
        duration_ms = self._compute_duration_ms(pending, params.get("timestamp"))
        record = {
            "request_id": request_id,
            "url": url,
            "method": method,
            "status": status,
            "status_text": response.get("statusText", ""),
            "resource_type": resource_type,
            "duration_ms": duration_ms,
            "timestamp": params.get("timestamp", time.time()),
        }
        if status >= 400:
            self._network_failures.append({**record, "kind": "http_error"})
        if duration_ms is not None and duration_ms >= self.slow_request_ms:
            self._slow_requests.append(record)

    def _on_loading_failed(self, params: dict[str, Any]) -> None:
        request_id = params.get("requestId", "")
        pending = self._pending_requests.pop(request_id, None)
        duration_ms = self._compute_duration_ms(pending, params.get("timestamp"))
        self._network_failures.append(
            {
                "kind": "loading_failed",
                "request_id": request_id,
                "url": pending.get("url", "") if pending else "",
                "method": pending.get("method", "") if pending else "",
                "status": None,
                "error_text": params.get("errorText", ""),
                "canceled": bool(params.get("canceled", False)),
                "blocked_reason": params.get("blockedReason", ""),
                "resource_type": params.get("type") or (pending.get("resource_type", "") if pending else ""),
                "duration_ms": duration_ms,
                "timestamp": params.get("timestamp", time.time()),
            }
        )

    def _on_ws_created(self, params: dict[str, Any]) -> None:
        request_id = params.get("requestId")
        if not request_id:
            return
        if len(self._websockets) >= self.max_events:
            oldest = next(iter(self._websockets))
            self._websockets.pop(oldest, None)
        self._websockets[request_id] = {
            "request_id": request_id,
            "url": params.get("url", ""),
            "status": "connecting",
            "http_status": None,
            "created_at": params.get("timestamp", time.time()),
            "closed_at": None,
            "errors": deque(maxlen=self.max_events),
        }

    def _on_ws_handshake(self, params: dict[str, Any]) -> None:
        request_id = params.get("requestId")
        if not request_id or request_id not in self._websockets:
            return
        response = params.get("response") or {}
        http_status = response.get("status")
        ws = self._websockets[request_id]
        ws["http_status"] = http_status
        if http_status == 101:
            ws["status"] = "open"
        else:
            ws["status"] = "handshake_failed"
            msg = f"WebSocket handshake failed with HTTP {http_status}"
            ws["errors"].append(msg)
            self._websocket_errors.append(
                {
                    "request_id": request_id,
                    "error_message": msg,
                    "http_status": http_status,
                    "timestamp": params.get("timestamp", time.time()),
                    "url": ws["url"],
                }
            )

    def _on_ws_error(self, params: dict[str, Any]) -> None:
        request_id = params.get("requestId", "")
        err = {
            "request_id": request_id,
            "error_message": params.get("errorMessage", ""),
            "timestamp": params.get("timestamp", time.time()),
            "url": self._websockets.get(request_id, {}).get("url", ""),
        }
        self._websocket_errors.append(err)
        if request_id in self._websockets:
            self._websockets[request_id]["errors"].append(err["error_message"])
            self._websockets[request_id]["status"] = "error"

    def _on_ws_closed(self, params: dict[str, Any]) -> None:
        request_id = params.get("requestId")
        if request_id and request_id in self._websockets:
            ws = self._websockets[request_id]
            ws["status"] = "closed"
            ws["closed_at"] = params.get("timestamp", time.time())

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            console_events = list(self._console_events)
            exceptions = list(self._exceptions)
            network_failures = list(self._network_failures)
            slow_requests = list(self._slow_requests)
            websockets = [
                {**ws, "errors": list(ws["errors"])} for ws in self._websockets.values()
            ]
            websocket_errors = list(self._websocket_errors)
        return {
            "console_events": console_events,
            "exceptions": exceptions,
            "network_failures": network_failures,
            "slow_requests": slow_requests,
            "websockets": websockets,
            "websocket_errors": websocket_errors,
            "counts": {
                "console_errors": sum(1 for e in console_events if e["level"] == "error"),
                "console_warnings": sum(1 for e in console_events if e["level"] == "warning"),
                "exceptions": len(exceptions),
                "network_failures": len(network_failures),
                "slow_requests": len(slow_requests),
                "websockets_total": len(websockets),
                "websocket_errors": len(websocket_errors),
            },
        }

    def clear(self) -> None:
        with self._lock:
            self._console_events.clear()
            self._exceptions.clear()
            self._network_failures.clear()
            self._slow_requests.clear()
            self._websocket_errors.clear()
            self._websockets.clear()
            self._pending_requests.clear()
