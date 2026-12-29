import asyncio
import secrets
import threading
import time
from contextlib import contextmanager

from fastapi import HTTPException

from api.core.models import (
    AgentStatus,
    ControlMode,
    ControlPolicyMode,
    ControlState,
    UserIntent,
)
from api.utils.files import get_instance_control_mode


class InputBroker:
    def __init__(self):
        self._lock = threading.RLock()
        self._observer_incarnation = secrets.token_urlsafe(24)
        # A revocation can preempt waiting asynchronous input commands.
        # This registry never owns or cancels unrelated lifecycle tasks.
        self._active_async_input = set()
        self.state = ControlState(
            session_id="unknown",
            interactive=False,
            control_mode=ControlMode.USER,
            user_intent=UserIntent.WAIT,
            agent_status=AgentStatus.IDLE,
            instance_control_mode=ControlPolicyMode(get_instance_control_mode()),
            session_control_mode=ControlPolicyMode.HYBRID,
            effective_control_mode=ControlPolicyMode.HYBRID,
        )
        self.last_user_activity = 0.0
        self.last_agent_activity = 0.0
        self._grant_challenge_token = None
        self._grant_challenge_expiry = 0.0

    def admit_observer(self, session_id: str) -> tuple[str, str] | None:
        """Issue an internal read-only observer receipt under the broker lock."""
        with self._lock:
            if not session_id or self.state.session_id != session_id:
                return None
            return (session_id, self._observer_incarnation)

    def validate_observer(self, session_id: str, incarnation: str) -> bool:
        """Reject receipts from previous sessions, including same-name reuse."""
        with self._lock:
            return bool(
                session_id and incarnation
                and self.state.session_id == session_id
                and secrets.compare_digest(self._observer_incarnation, incarnation)
            )

    @property
    def last_activity(self) -> float:
        return max(self.last_user_activity, self.last_agent_activity)

    def _compute_effective_mode(self) -> ControlPolicyMode:
        # Human priority is absolute if either scope requests it.
        if (
            self.state.instance_control_mode == ControlPolicyMode.HUMAN_ONLY
            or self.state.session_control_mode == ControlPolicyMode.HUMAN_ONLY
        ):
            return ControlPolicyMode.HUMAN_ONLY
        # Agent-only applies when no human-only restriction exists.
        if (
            self.state.instance_control_mode == ControlPolicyMode.AGENT_ONLY
            or self.state.session_control_mode == ControlPolicyMode.AGENT_ONLY
        ):
            return ControlPolicyMode.AGENT_ONLY
        return ControlPolicyMode.HYBRID

    async def set_instance_control_mode(self, mode: ControlPolicyMode):
        with self._lock:
            self.state.instance_control_mode = mode
            self.state.effective_control_mode = self._compute_effective_mode()
            if self.state.effective_control_mode == ControlPolicyMode.AGENT_ONLY:
                self.state.control_mode = ControlMode.AGENT
            else:
                self.state.control_mode = ControlMode.USER
                self.state.lease_expiry = None

    async def issue_grant_challenge(self, ttl_seconds: int = 30) -> dict:
        with self._lock:
            token = secrets.token_urlsafe(18)
            now = time.time()
            self._grant_challenge_token = token
            self._grant_challenge_expiry = now + max(5, ttl_seconds)
            return {"token": token, "expires_epoch": self._grant_challenge_expiry}

    async def set_session_control_mode(self, mode: ControlPolicyMode):
        with self._lock:
            self.state.session_control_mode = mode
            self.state.effective_control_mode = self._compute_effective_mode()
            if self.state.effective_control_mode == ControlPolicyMode.AGENT_ONLY:
                self.state.control_mode = ControlMode.AGENT
            else:
                self.state.control_mode = ControlMode.USER
                self.state.lease_expiry = None

    async def update_session(
        self,
        session_id: str,
        interactive: bool,
        session_control_mode: ControlPolicyMode = ControlPolicyMode.HYBRID,
    ):
        with self._lock:
            self._observer_incarnation = secrets.token_urlsafe(24)
            if self.state.session_id != session_id:
                # Grant challenges are scoped to a session. A token issued
                # before handover must not authorize control in the next one.
                self._grant_challenge_token = None
                self._grant_challenge_expiry = 0.0
                if self.state.control_mode == ControlMode.AGENT:
                    self.revoke_agent("session_changed")
                else:
                    self.state.lease_expiry = None
            self.state.session_id = session_id
            self.state.interactive = interactive
            self.state.instance_control_mode = ControlPolicyMode(get_instance_control_mode())
            self.state.session_control_mode = session_control_mode
            self.state.effective_control_mode = self._compute_effective_mode()
            if self.state.effective_control_mode == ControlPolicyMode.AGENT_ONLY:
                self.state.control_mode = ControlMode.AGENT
                self.state.lease_expiry = None
                return
            if self.state.effective_control_mode == ControlPolicyMode.HUMAN_ONLY:
                self.state.control_mode = ControlMode.USER
                self.state.lease_expiry = None
                return
            # If not interactive, default to AGENT allowed, else USER
            if not interactive:
                self.state.control_mode = ControlMode.AGENT
            else:
                # If switching to interactive, revoke agent
                if self.state.control_mode == ControlMode.AGENT:
                    self.revoke_agent("session_became_interactive")
                self.state.control_mode = ControlMode.USER

    async def grant_agent(
        self,
        lease_seconds: int,
        user_ack: bool = False,
        challenge_token: str = "",
    ):
        with self._lock:
            if not user_ack:
                raise HTTPException(
                    status_code=403,
                    detail="User acknowledgement is required to grant agent control",
                )
            now = time.time()
            if (
                not self._grant_challenge_token
                or now > self._grant_challenge_expiry
                or challenge_token != self._grant_challenge_token
            ):
                raise HTTPException(
                    status_code=403,
                    detail="A valid one-time challenge token is required to grant control",
                )
            if self.state.user_intent == UserIntent.STOP_NOW:
                raise HTTPException(
                    status_code=403,
                    detail="User emergency stop prohibits agent control",
                )
            if self.state.interactive and self.state.control_mode == ControlMode.AGENT:
                expiry = self.state.lease_expiry
                if expiry is None or now <= expiry:
                    raise HTTPException(
                        status_code=409,
                        detail="Agent input lease is already held",
                    )
                self.revoke_agent("lease_expired")
            # One-time token semantics.
            self._grant_challenge_token = None
            self._grant_challenge_expiry = 0.0
            if self.state.effective_control_mode == ControlPolicyMode.HUMAN_ONLY:
                raise HTTPException(
                    status_code=403,
                    detail="Control mode is human-only; agent control is disabled",
                )
            if not self.state.interactive:
                return  # Always implicit in non-interactive
            self.state.control_mode = ControlMode.AGENT
            self.state.lease_expiry = time.time() + lease_seconds
            self.state.user_intent = UserIntent.WAIT

    async def renew_agent(self, lease_seconds: int):
        with self._lock:
            if self.state.control_mode != ControlMode.AGENT:
                raise HTTPException(
                    status_code=403, detail="Agent does not hold control"
                )
            if self.state.user_intent == UserIntent.STOP_NOW:
                raise HTTPException(status_code=403, detail="User requested STOP_NOW")
            now = time.time()
            if self.state.lease_expiry is not None and now > self.state.lease_expiry:
                self.revoke_agent("lease_expired")
                raise HTTPException(status_code=403, detail="Agent lease expired")
            self.state.lease_expiry = now + lease_seconds

    @contextmanager
    def track_async_input(self):
        """Scope one cancellable asynchronous input dispatch to broker ownership.

        Register before the final lease check; a concurrent STOP_NOW must not
        miss a command being prepared or awaiting a subprocess.
        """
        task = asyncio.current_task()
        if task is None:
            raise RuntimeError("async input tracking requires a running task")
        loop = asyncio.get_running_loop()
        entry = (loop, task)
        with self._lock:
            self._active_async_input.add(entry)
            revoked = (
                self.state.user_intent == UserIntent.STOP_NOW
                or (self.state.interactive and self.state.control_mode != ControlMode.AGENT)
            )
        if revoked:
            loop.call_soon(task.cancel)
        try:
            yield
        finally:
            with self._lock:
                self._active_async_input.discard(entry)

    def revoke_agent(self, reason: str):
        # A revoked lease gates subsequent dispatch and interrupts registered
        # cancellable subprocess waits. Already-delivered input cannot be undone.
        with self._lock:
            self.state.control_mode = ControlMode.USER
            self.state.lease_expiry = None
            self.state.agent_status = AgentStatus.STOPPING
            active = tuple(self._active_async_input)
        for loop, task in active:
            if not task.done() and not loop.is_closed():
                loop.call_soon_threadsafe(task.cancel)
        print(f"Broker: Agent revoked ({reason})")

    async def report_user_activity(self):
        with self._lock:
            self.last_user_activity = time.time()
            if self.state.control_mode == ControlMode.AGENT:
                self.revoke_agent("user_input_override")

    async def report_agent_activity(self):
        with self._lock:
            self.last_agent_activity = time.time()

    async def set_user_intent(self, intent: UserIntent):
        with self._lock:
            self.state.user_intent = intent
            if intent == UserIntent.STOP_NOW:
                self.revoke_agent("user_stop_now")

    async def check_access(self) -> bool:
        """Returns True if agent is allowed to execute."""
        with self._lock:
            # Emergency stop overrides implicit headless/agent-only grants.
            # This check must run before every early-return mode shortcut.
            if self.state.user_intent == UserIntent.STOP_NOW:
                if self.state.control_mode == ControlMode.AGENT:
                    self.revoke_agent("user_stop_now")
                return False
            if self.state.effective_control_mode == ControlPolicyMode.HUMAN_ONLY:
                return False
            if self.state.effective_control_mode == ControlPolicyMode.AGENT_ONLY:
                return self.state.control_mode == ControlMode.AGENT
            if not self.state.interactive:
                return True
            if self.state.control_mode != ControlMode.AGENT:
                return False
            if self.state.lease_expiry and time.time() > self.state.lease_expiry:
                self.revoke_agent("lease_expired")
                return False
            if self.state.user_intent == UserIntent.STOP_NOW:
                self.revoke_agent("user_stop_now")
                return False
            return True

    def get_state(self) -> ControlState:
        # Return a detached snapshot so callers cannot mutate shared broker state.
        with self._lock:
            return self.state.model_copy(deep=True)


# Global singleton
broker = InputBroker()
