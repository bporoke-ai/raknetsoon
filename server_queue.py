"""Handle Black Russia's waiting room with the pinned PyRakBR session."""

from queue import Empty


QUEUE_POSITION_RPC = 450
_QUEUE_WAIT = "bbot_server_queue_wait"


class ServerQueue:
    def __init__(self):
        self.position = None
        self.auth_opened = False

    def update(self, payload):
        if self.auth_opened or len(payload) != 4:
            return False
        position = int.from_bytes(payload, "little")
        if position >= 2**31 or position == self.position:
            return False
        self.position = position
        return True

    def open_auth(self):
        self.auth_opened = True
        self.position = None

    def install(self, session):
        """Refresh only the INIT_GAME deadline while the queue is active."""
        reset_runtime = session._reset_session_runtime_flags

        def reset():
            reset_runtime()
            self.position = None
            self.auth_opened = False
            receive = session._handshake_packets.get

            def receive_handshake_packet(*, timeout):
                try:
                    return receive(timeout=timeout)
                except Empty:
                    if (session.connected and session._handshake_stage == "init_game"
                            and (self.position or 0) > 0):
                        # The session refreshes the deadline when it handles
                        # this local event. No extra packet is sent to the server.
                        return {"type": _QUEUE_WAIT}
                    raise

            session._handshake_packets.get = receive_handshake_packet

        session._reset_session_runtime_flags = reset
        session._HANDSHAKE_REACTIONS = {
            **session._HANDSHAKE_REACTIONS,
            _QUEUE_WAIT: lambda _session, _event: None,
        }


class QueueAwareDeadline:
    """Give the next stage its usual time budget after leaving the queue."""

    def __init__(self, now, seconds):
        self.seconds = seconds
        self.deadline = now + seconds

    def expired(self, now, state):
        if state == "server_queue":
            self.deadline = None
            return False
        if self.deadline is None:
            self.deadline = now + self.seconds
        return now >= self.deadline
