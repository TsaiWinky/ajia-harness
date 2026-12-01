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


class LifecycleLogger:
    """Append-only file logger for process and protocol lifecycle events."""

    def __init__(self, mode: str, log_dir: Path) -> None:
        self.mode = mode
        self.log_dir = log_dir
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.protocol_path = self.log_dir / f"protocol_{mode}.jsonl"
        self.lifecycle_path = self.log_dir / f"lifecycle_{mode}.log"
        self.pid = os.getpid()

    def log_lifecycle(self, event: str, **details: Any) -> None:
        ts = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())
        ms = int((time.time() % 1) * 1000)
        line = f"[{ts}.{ms:03d}] pid={self.pid} mode={self.mode} event={event}"
        if details:
            line += " " + json.dumps(details, ensure_ascii=False, default=str)
        with self.lifecycle_path.open("a", encoding="utf-8") as f:
            f.write(line + "\n")

    def log_wire(self, direction: str, session_msg: SessionMessage) -> None:
        raw_msg = session_msg.message
        if hasattr(raw_msg, "model_dump"):
            payload = raw_msg.model_dump(mode="json", exclude_none=True)
        else:
            payload = {"raw": str(raw_msg)}

        entry = {
            "ts": time.time(),
            "iso": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()),
            "pid": self.pid,
            "mode": self.mode,
            "direction": direction,
            "message": payload,
        }
        with self.protocol_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")

        # Extract key protocol milestones into lifecycle log for quick inspection
        method = payload.get("method")
        msg_id = payload.get("id")
        if method == "initialize" and direction == "client->server":
            params = payload.get("params") or {}
            self.log_lifecycle(
                "mcp_initialize_request",
                id=msg_id,
                protocolVersion=params.get("protocolVersion"),
                clientInfo=params.get("clientInfo"),
                clientCapabilities=params.get("capabilities"),
            )
        elif direction == "server->client" and "result" in payload and isinstance(payload["result"], dict):
            res = payload["result"]
            if "protocolVersion" in res and "serverInfo" in res:
                self.log_lifecycle(
                    "mcp_initialize_response",
                    id=msg_id,
                    protocolVersion=res.get("protocolVersion"),
                    serverInfo=res.get("serverInfo"),
                    serverCapabilities=res.get("capabilities"),
                )
        elif method == "notifications/cancelled":
            self.log_lifecycle("mcp_notification_cancelled", params=payload.get("params"))
        elif method == "notifications/progress":
            self.log_lifecycle("mcp_notification_progress", params=payload.get("params"))
        elif method and method.startswith("tasks/"):
            self.log_lifecycle(f"mcp_tasks_{direction}", method=method, id=msg_id, params=payload.get("params"))
        elif method == "tools/call" and direction == "client->server":
            params = payload.get("params") or {}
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
