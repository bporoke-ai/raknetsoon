"""Handle Black Russia's waiting room with the pinned PyRakBR session."""

from queue import Empty
import re
import time


QUEUE_POSITION_RPC = 450
INIT_GAME_WAIT_SECONDS = 120.0
INIT_GAME_STATUS_AFTER = 15.0
PRE_AUTH_WAIT_STATES = {"server_queue", "waiting_init_game"}
_QUEUE_WAIT = "bbot_server_queue_wait"
_QUEUE_TEXT = re.compile(
    r"вы находитесь в очереди[.!]?\s+ваша позиция(?: в очереди)?\s*:\s*([0-9]{1,9})[.!]?",
    re.IGNORECASE,
)


class ServerQueue:
    def __init__(self):
        self.position = None
        self.auth_opened = False
        self.awaiting_init_game = False

    def update(self, payload):
        if len(payload) != 4:
            return False
        return self.set_position(int.from_bytes(payload, "little"))

    def update_text(self, text):
        if not isinstance(text, str):
            return False
        message = re.sub(r"\{[0-9a-fA-F]{6,8}\}", "", text)
        match = _QUEUE_TEXT.fullmatch(" ".join(message.split()))
        return self.set_position(int(match[1])) if match else False

    def set_position(self, position):
        if self.auth_opened or position >= 2**31 or position == self.position:
            return False
        self.position = position
        return True

    def open_auth(self):
        self.auth_opened = True
        self.admitted()

    def admitted(self):
        self.position = None
        self.awaiting_init_game = False

    def state(self, current):
        if current not in ("connecting", "idle"):
            return current
        if self.position:
            return "server_queue"
        if self.awaiting_init_game and not self.auth_opened:
            return "waiting_init_game"
        return current

    def install(self, session, on_waiting, clock=time.monotonic):
        """Wait for INIT_GAME after the normal handshake and keep confirmed queues alive."""
        reset_runtime = session._reset_session_runtime_flags
        stage_timeout = session._handshake_stage_timeout
        stage_reason = session._handshake_timeout_reason

        def timeout_for(stage):
            base = stage_timeout(stage)
            return max(base, INIT_GAME_WAIT_SECONDS) if stage == "init_game" else base

        def timeout_reason(stage):
            if stage == "init_game":
                return f"no INIT_GAME after CLIENT_JOIN within {timeout_for(stage):.1f}s"
            return stage_reason(stage)

        def reset():
            reset_runtime()
            self.admitted()
            self.auth_opened = False
            receive = session._handshake_packets.get
            started = None

            def receive_handshake_packet(*, timeout):
                nonlocal started
                waiting_for_init = (session.connected and session._handshake_stage == "init_game"
                                    and not session._init_game_received.is_set())
                if waiting_for_init and not self.auth_opened:
                    now = clock()
                    if started is None:
                        started = now
                    if not self.awaiting_init_game and now - started >= INIT_GAME_STATUS_AFTER:
                        self.awaiting_init_game = True
                        if not self.position:
                            on_waiting()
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
        session._handshake_stage_timeout = timeout_for
        session._handshake_timeout_reason = timeout_reason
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
        if state in PRE_AUTH_WAIT_STATES:
            self.deadline = None
            return False
        if self.deadline is None:
            self.deadline = now + self.seconds
        return now >= self.deadline
