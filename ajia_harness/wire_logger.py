"""Transparent JSON-RPC wire & lifecycle logger for stdio MCP servers."""

from __future__ import annotations

import json
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

import anyio
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
from mcp.shared.message import SessionMessage


DEFAULT_MAX_PROTOCOL_LOG_BYTES = 20 * 1024 * 1024  # 20 MiB active (+ .1 backup)
DEFAULT_MAX_LIFECYCLE_LOG_BYTES = 5 * 1024 * 1024  # 5 MiB active (+ .1 backup)
_MAX_TRACKED_IDS = 512
_MAX_STRUCTURED_WIRE_BYTES = 8192


def _env_positive_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
        return value if value > 0 else default
    except ValueError:
        return default


def _rotate_if_oversized(path: Path, max_bytes: int) -> None:
    if max_bytes <= 0:
        return
    try:
        if path.exists() and path.stat().st_size >= max_bytes:
            backup = path.with_name(f"{path.name}.1")
            os.replace(path, backup)
    except OSError:
        pass


class LifecycleLogger:
    """Append-only file logger for process and protocol lifecycle events."""

    def __init__(
        self,
        mode: str,
        log_dir: Path,
        *,
        max_protocol_bytes: int | None = None,
        max_lifecycle_bytes: int | None = None,
        log_app_wire: bool | None = None,
    ) -> None:
        self.mode = mode
        self.log_dir = log_dir
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.protocol_path = self.log_dir / f"protocol_{mode}.jsonl"
        self.lifecycle_path = self.log_dir / f"lifecycle_{mode}.log"
        self.pid = os.getpid()
        self.max_protocol_bytes = (
            max_protocol_bytes
            if max_protocol_bytes is not None
            else _env_positive_int("AJIA_HARNESS_MAX_PROTOCOL_LOG_BYTES", DEFAULT_MAX_PROTOCOL_LOG_BYTES)
        )
        self.max_lifecycle_bytes = (
            max_lifecycle_bytes
            if max_lifecycle_bytes is not None
            else _env_positive_int("AJIA_HARNESS_MAX_LIFECYCLE_LOG_BYTES", DEFAULT_MAX_LIFECYCLE_LOG_BYTES)
        )
        self.log_app_wire = (
            log_app_wire
            if log_app_wire is not None
            else os.environ.get("AJIA_HARNESS_LOG_APP_WIRE", "").strip().lower() in {"1", "true", "yes"}
        )
        self._skipped_ids: list[Any] = []
        self._resource_read_ids: list[Any] = []

    @staticmethod
    def _track_id(bucket: list[Any], msg_id: Any) -> None:
        if msg_id is None:
            return
        bucket.append(msg_id)
        if len(bucket) > _MAX_TRACKED_IDS:
            del bucket[: len(bucket) - _MAX_TRACKED_IDS]

    @staticmethod
    def _consume_id(bucket: list[Any], msg_id: Any) -> bool:
        if msg_id is None:
            return False
        try:
            bucket.remove(msg_id)
            return True
        except ValueError:
            return False

    def log_lifecycle(self, event: str, **details: Any) -> None:
        ts = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())
        ms = int((time.time() % 1) * 1000)
        line = f"[{ts}.{ms:03d}] pid={self.pid} mode={self.mode} event={event}"
        if details:
            line += " " + json.dumps(details, ensure_ascii=False, default=str)
        _rotate_if_oversized(self.lifecycle_path, self.max_lifecycle_bytes)
        with self.lifecycle_path.open("a", encoding="utf-8") as f:
            f.write(line + "\n")

    def _sanitize_payload(self, direction: str, payload: dict[str, Any]) -> dict[str, Any] | None:
        method = payload.get("method")
        msg_id = payload.get("id")

        if direction == "client->server":
            if not self.log_app_wire and method == "tools/call":
                tool_name = (payload.get("params") or {}).get("name")
                if isinstance(tool_name, str) and tool_name.startswith("app_"):
                    self._track_id(self._skipped_ids, msg_id)
                    return None
            if method == "resources/read":
                self._track_id(self._resource_read_ids, msg_id)
            return payload

        if not self.log_app_wire and self._consume_id(self._skipped_ids, msg_id):
            return None

        result = payload.get("result")
        if not isinstance(result, dict):
            return payload

        if self._consume_id(self._resource_read_ids, msg_id) and isinstance(result.get("contents"), list):
            compact_contents = []
            for item in result["contents"]:
                if isinstance(item, dict) and isinstance(item.get("text"), str) and len(item["text"]) > 512:
                    compact_contents.append({**item, "text": f"<omitted {len(item['text'])} chars>"})
                else:
                    compact_contents.append(item)
            return {**payload, "result": {**result, "contents": compact_contents}}

        if "structuredContent" in result:
            encoded = json.dumps(result["structuredContent"], ensure_ascii=False, default=str).encode("utf-8")
            if len(encoded) > _MAX_STRUCTURED_WIRE_BYTES:
                return {
                    **payload,
                    "result": {**result, "structuredContent": f"<omitted {len(encoded)} bytes>"},
                }
        return payload

    def log_wire(self, direction: str, session_msg: SessionMessage) -> None:
        raw_msg = session_msg.message
        if hasattr(raw_msg, "model_dump"):
            payload = raw_msg.model_dump(mode="json", exclude_none=True)
        else:
            payload = {"raw": str(raw_msg)}

        sanitized = self._sanitize_payload(direction, payload)
        if sanitized is None:
            return

        entry = {
            "ts": time.time(),
            "iso": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()),
            "pid": self.pid,
            "mode": self.mode,
            "direction": direction,
            "message": sanitized,
        }
        _rotate_if_oversized(self.protocol_path, self.max_protocol_bytes)
        with self.protocol_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")

        # Extract key protocol milestones into lifecycle log for quick inspection
        method = sanitized.get("method")
        msg_id = sanitized.get("id")
        if method == "initialize" and direction == "client->server":
            params = sanitized.get("params") or {}
            self.log_lifecycle(
                "mcp_initialize_request",
                id=msg_id,
                protocolVersion=params.get("protocolVersion"),
                clientInfo=params.get("clientInfo"),
                clientCapabilities=params.get("capabilities"),
            )
        elif direction == "server->client" and "result" in sanitized and isinstance(sanitized["result"], dict):
            res = sanitized["result"]
            if "protocolVersion" in res and "serverInfo" in res:
                self.log_lifecycle(
                    "mcp_initialize_response",
                    id=msg_id,
                    protocolVersion=res.get("protocolVersion"),
                    serverInfo=res.get("serverInfo"),
                    serverCapabilities=res.get("capabilities"),
                )
        elif method == "notifications/cancelled":
            self.log_lifecycle("mcp_notification_cancelled", params=sanitized.get("params"))
        elif method == "notifications/progress":
            self.log_lifecycle("mcp_notification_progress", params=sanitized.get("params"))
        elif method and method.startswith("tasks/"):
            self.log_lifecycle(f"mcp_tasks_{direction}", method=method, id=msg_id, params=sanitized.get("params"))
        elif method == "tools/call" and direction == "client->server":
            params = sanitized.get("params") or {}
            self.log_lifecycle(
                "mcp_tools_call",
                id=msg_id,
                tool=params.get("name"),
                meta=params.get("_meta"),
            )


@asynccontextmanager
async def logged_stdio_streams(
    raw_read: MemoryObjectReceiveStream[SessionMessage | Exception],
    raw_write: MemoryObjectSendStream[SessionMessage],
    logger: LifecycleLogger,
) -> AsyncIterator[
    tuple[
        MemoryObjectReceiveStream[SessionMessage | Exception],
        MemoryObjectSendStream[SessionMessage],
    ]
]:
    """Wrap stdio read/write streams to transparently record every JSON-RPC message."""
    in_send, in_recv = anyio.create_memory_object_stream[SessionMessage | Exception](100)
    out_send, out_recv = anyio.create_memory_object_stream[SessionMessage](100)

    async def pump_in() -> None:
        try:
            async with raw_read, in_send:
                async for item in raw_read:
                    if isinstance(item, SessionMessage):
                        logger.log_wire("client->server", item)
                    else:
                        logger.log_lifecycle("wire_read_exception", error=repr(item))
                    await in_send.send(item)
            logger.log_lifecycle("stdin_eof")
        except anyio.EndOfStream:
            logger.log_lifecycle("stdin_eof")
        except anyio.ClosedResourceError:
            logger.log_lifecycle("stdin_closed")
        except Exception as exc:
            logger.log_lifecycle("pump_in_error", error=repr(exc))

    async def pump_out() -> None:
        try:
            async with out_recv, raw_write:
                async for item in out_recv:
                    logger.log_wire("server->client", item)
                    await raw_write.send(item)
            logger.log_lifecycle("stdout_closed")
        except anyio.ClosedResourceError:
            logger.log_lifecycle("stdout_closed")
        except Exception as exc:
            logger.log_lifecycle("pump_out_error", error=repr(exc))

    async with anyio.create_task_group() as tg:
        tg.start_soon(pump_in)
        tg.start_soon(pump_out)
        try:
            yield in_recv, out_send
        finally:
            await in_recv.aclose()
            await out_send.aclose()
