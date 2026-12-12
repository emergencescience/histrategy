"""Run with python -m histrategy.rpc.server on a private network."""

from __future__ import annotations

import hmac
import logging
import os
from concurrent.futures import ThreadPoolExecutor

import grpc

from . import chronicle
from .v1 import chronicle_pb2_grpc as rpc


class ChronicleReadService(rpc.ChronicleReadServiceServicer):
    def __init__(self, token: str):
        if not token:
            raise ValueError("HISTRATEGY_CHRONICLE_TOKEN is required")
        self.token = token

    def _call(self, request, context, operation):
        supplied = dict(context.invocation_metadata()).get("authorization", "")
        if not hmac.compare_digest(supplied, f"Bearer {self.token}"):
            context.abort(grpc.StatusCode.UNAUTHENTICATED, "Service authentication required")
        if not request.room_id or len(request.room_id) > 128:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, "Invalid room ID")
        try:
            return operation()
        except chronicle.RoomUnavailable:
            context.abort(grpc.StatusCode.NOT_FOUND, "Room unavailable")
        except ValueError:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, "Invalid replay request or scenario")
        except Exception:
            logging.getLogger(__name__).exception("Chronicle read failed")
            context.abort(grpc.StatusCode.INTERNAL, "Replay unavailable")

    def GetPublicRoom(self, request, context):
        return self._call(request, context, lambda: chronicle.get_room(request.room_id))

    def GetScenarioMapManifest(self, request, context):
        return self._call(request, context, lambda: chronicle.get_manifest(request.room_id))

    def ListPublicTurns(self, request, context):
        return self._call(
            request, context,
            lambda: chronicle.list_turns(request.room_id, request.page_size, request.page_token),
        )


def create_server(token: str):
    server = grpc.server(ThreadPoolExecutor(max_workers=8), maximum_concurrent_rpcs=32)
    rpc.add_ChronicleReadServiceServicer_to_server(ChronicleReadService(token), server)
    return server


def main():
    from histrategy.db.connection import init_db

    server = create_server(os.environ.get("HISTRATEGY_CHRONICLE_TOKEN", ""))
    address = os.environ.get("HISTRATEGY_CHRONICLE_BIND", "127.0.0.1:50051")
    if not server.add_insecure_port(address):
        raise RuntimeError("Could not bind Chronicle RPC address")
    init_db()
    server.start()
    logging.getLogger(__name__).info("Chronicle RPC started")
    try:
        server.wait_for_termination()
    except KeyboardInterrupt:
        server.stop(grace=5).wait()


if __name__ == "__main__":
    main()
