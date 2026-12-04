"""Private UDS control-plane routes mounted by ``RuntimeHost``."""
from __future__ import annotations

import asyncio
import json
import os
from typing import TYPE_CHECKING

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict

from ...interfaces.server.models import ChatInput, ObserveInput
from ...integrations.api.input_normalization import input_attachments, input_image_sources
from . import ScheduledDeliveryContext, scheduled_delivery_context, upsert_contact

if TYPE_CHECKING:
    from .host import RuntimeHost


class RuntimeChatInput(ChatInput):
    stream: bool = True
    channel: str = "cli"
    room_name: str | None = None
    sender_name: str = ""
    extra_message_metadata: dict | None = None
    channel_instructions: str = ""
    inbox_kind: str = "user_turn"
    max_agent_loops: int | None = None


class RuntimeObserveInput(ObserveInput):
    room_name: str | None = None
    channel: str | None = None
    user_id: str | None = None


class TurnControl(BaseModel):
    model_config = ConfigDict(extra="forbid")
    turn_id: str
    channel: str | None = "api"
    content: str = ""
    user_id: str | None = None
    room_name: str | None = None


class RuntimeStopInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    restart: bool = False


def register_control_routes(app: FastAPI, host: RuntimeHost) -> None:
  from ...interfaces.server.admin_routes import register_admin_routes

  register_admin_routes(app, lambda: host.admin)

  @app.get("/runtime/status")
  async def status():
      return await host.detailed_status()

  @app.get("/runtime/ready")
  async def ready():
      return {
          "pid": os.getpid(),
          "state": host.state,
          "runtime_ready": host.runtime_ready and not host._stop_event.is_set(),
      }

  @app.post("/runtime/channels/{channel}/connect")
  async def connect(channel: str):
      return await host.connect_channel(channel)

  @app.post("/runtime/channels/{channel}/disconnect")
  async def disconnect(channel: str):
      return await host.disconnect_channel(channel)

  @app.post("/runtime/stop")
  async def stop(payload: RuntimeStopInput | None = None):
      if not host._stop_event.is_set():
          host._restarting = bool(payload and payload.restart)
          if host._restarting:
              from ...interfaces.cli.channels import restart_channels_from_status

              host._restart_channels = [
                  channel
                  for channel in restart_channels_from_status({"channels": host.channel_status}) or []
                  if not (operation := host._channel_operations.get(channel)) or operation.done()
              ]
          host._stop_event.set()
      response = {"stopping": True}
      if host._restart_channels is not None:
          response["restart_channels"] = list(host._restart_channels)
      return response

  @app.post("/runtime/turns/stop")
  async def abort(payload: TurnControl):
      if not payload.turn_id:
          raise HTTPException(422, "turn_id is required")
      return {"stopped": host.agent.abort(payload.turn_id, channel=payload.channel)}

  @app.post("/runtime/turns/steer")
  async def steer(payload: TurnControl):
      return {
          "steered": await host.agent.steer(
              payload.turn_id,
              payload.content,
              channel=payload.channel,
              user_id=payload.user_id,
              room_name=payload.room_name,
          )
      }

  @app.post("/runtime/chat/events")
  @app.post("/runtime/chat")
  async def chat(payload: RuntimeChatInput):
      if not host.runtime_ready:
          raise HTTPException(503, "Agent runtime is not ready")
      attachments = input_attachments(payload)

      async def events():
          upsert_contact(
              host.api.contacts_file,
              channel="api",
              user_id=payload.user_id,
              target={"user_id": payload.user_id},
          )
          context = ScheduledDeliveryContext(
              channel="api",
              user_id=payload.user_id,
              target={"user_id": payload.user_id},
              metadata={"source": payload.channel},
          )
          with scheduled_delivery_context(context):
              async for event in host.agent.chat_events(
                  user_message=payload.user_message,
                  user_id=payload.user_id,
                  image_source=input_image_sources(payload, attachments=attachments),
                  attachments=attachments,
                  stream=payload.stream,
                  channel=payload.channel,
                  room_name=payload.room_name,
                  sender_name=payload.sender_name,
                  extra_message_metadata=payload.extra_message_metadata,
                  channel_instructions=payload.channel_instructions,
                  event_id=payload.event_id,
                  turn_id=payload.turn_id,
                  request_id=payload.request_id,
                  inbox_kind=payload.inbox_kind,
                  max_agent_loops=payload.max_agent_loops,
              ):
                  yield json.dumps(event, ensure_ascii=False) + "\n"

      return StreamingResponse(events(), media_type="application/x-ndjson")

  @app.post("/runtime/observe")
  async def observe(payload: RuntimeObserveInput):
      if not host.runtime_ready:
          raise HTTPException(503, "Agent runtime is not ready")
      result = await host.agent.observe(**payload.model_dump(exclude_none=True))
      return result.model_dump()

  @app.get("/runtime/events")
  async def subscribe(request: Request, user_id: str, resume: bool = False):
      queue = asyncio.Queue(maxsize=128)

      class Subscriber:
          async def send_json(self, payload):
              queue.put_nowait(payload)

      subscriber = Subscriber()

      async def events():
          await host.api.delivery.register_subscriber(user_id, subscriber)
          stopping = asyncio.create_task(host._stop_event.wait())
          incoming = None
          try:
              if resume:
                  yield json.dumps({"type": "subscribed"}) + "\n"
              while not host._stop_event.is_set() and not await request.is_disconnected():
                  incoming = asyncio.create_task(queue.get())
                  done, _ = await asyncio.wait(
                      {incoming, stopping},
                      timeout=15.0,
                      return_when=asyncio.FIRST_COMPLETED,
                  )
                  if stopping in done:
                      break
                  if incoming in done:
                      payload = incoming.result()
                  else:
                      incoming.cancel()
                      await asyncio.gather(incoming, return_exceptions=True)
                      payload = {"type": "keepalive"}
                  yield json.dumps(payload, ensure_ascii=False) + "\n"
          finally:
              stopping.cancel()
              if incoming is not None:
                  incoming.cancel()
              await asyncio.gather(
                  stopping,
                  *([incoming] if incoming is not None else []),
                  return_exceptions=True,
              )
              await host.api.delivery.unregister_subscriber(user_id, subscriber)

      return StreamingResponse(events(), media_type="application/x-ndjson")