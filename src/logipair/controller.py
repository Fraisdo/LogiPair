from __future__ import annotations

import itertools
import logging
import queue
import threading
import time
from concurrent.futures import Future, TimeoutError
from dataclasses import dataclass
from enum import Enum, auto
from typing import Protocol

from .constants import VALID_HOSTS
from .model import DeviceRole, DeviceRuntime, DeviceState, HostChange, PairHealth, SwitchResult

log = logging.getLogger(__name__)


class SwitchTarget(Protocol):
    def switch(
        self, identity: str, target_host: int, observed_at: float, *, deadline: float | None = None
    ) -> Future[SwitchResult]: ...

    def ensure_ready(self, reason: str) -> None: ...


@dataclass(frozen=True)
class _PeerProgress:
    role: DeviceRole


@dataclass(frozen=True)
class _EdgeSwitch:
    target_host: int
    observed_at: float
    source_identity = "screen-edge"


class _SwitchOutcome(Enum):
    WRITTEN = auto()
    RETRY = auto()
    NO_REPLAY = auto()


@dataclass(frozen=True)
class _PendingSwitch:
    event: HostChange
    expires_at: float
    attempts: int = 0


class PairController(threading.Thread):
    """Serializes the one hot path: source notification -> peer write."""

    def __init__(
        self,
        status_changed,
        *,
        debounce_seconds: float = 0.4,
        pending_ttl_seconds: float = 3.0,
        pending_changed=lambda: None,
    ) -> None:
        super().__init__(name="PairController", daemon=True)
        self._queue: queue.PriorityQueue[tuple[int, int, HostChange | _EdgeSwitch | _PeerProgress | None]] = (
            queue.PriorityQueue(maxsize=4096)
        )
        self._sequence = itertools.count()
        self._lock = threading.RLock()
        self._devices: dict[str, tuple[DeviceRuntime, SwitchTarget]] = {}
        self._by_role: dict[DeviceRole, str] = {}
        self._debounce_seconds = debounce_seconds
        self._pending_ttl_seconds = pending_ttl_seconds
        self._last_event: tuple[str, int, float, int] | None = None
        self._pending: dict[DeviceRole, _PendingSwitch] = {}
        self._progress_queued: set[DeviceRole] = set()
        self._stop_requested = threading.Event()
        self._health = PairHealth.DEGRADED
        self._status_changed = status_changed
        self._pending_changed = pending_changed

    @property
    def health(self) -> PairHealth:
        with self._lock:
            return self._health

    def devices(self) -> list[DeviceRuntime]:
        with self._lock:
            return [entry[0] for entry in self._devices.values()]

    @property
    def pending_count(self) -> int:
        with self._lock:
            return len(self._pending)

    def status(self) -> tuple[PairHealth, list[DeviceRuntime]]:
        with self._lock:
            selected = (self._selected(role) for role in DeviceRole)
            return self._health, [device for device in selected if device is not None]

    def register(self, device: DeviceRuntime, target: SwitchTarget, *, publish_status: bool = True) -> None:
        if device.role is None:
            return
        with self._lock:
            existing = self._by_role.get(device.role)
            if existing and existing != device.identity:
                old = self._devices[existing][0]
                if old.state == DeviceState.READY and device.state != DeviceState.READY:
                    return
            self._devices[device.identity] = (device, target)
            self._by_role[device.role] = device.identity
        if publish_status:
            self.state_changed(device)
        else:
            self._notify_progress(device.role)

    def capability_changed(self, device: DeviceRuntime) -> None:
        if device.role is not None:
            self._notify_progress(device.role)

    def unregister(self, identity: str) -> None:
        with self._lock:
            entry = self._devices.pop(identity, None)
            if entry is not None and entry[0].role is not None and self._by_role.get(entry[0].role) == identity:
                self._by_role.pop(entry[0].role, None)

    def state_changed(self, device: DeviceRuntime) -> None:
        with self._lock:
            if device.role is not None and device.identity in self._devices:
                self._by_role[device.role] = device.identity
            old_health = self._health
            selected = [self._selected(role) for role in (DeviceRole.KEYBOARD, DeviceRole.MOUSE)]
            if all(item is not None and item.state == DeviceState.READY for item in selected):
                self._health = PairHealth.PAIR_READY
            elif any(
                item is not None
                and item.state
                in {
                    DeviceState.CONNECTING,
                    DeviceState.INITIALIZING,
                    DeviceState.ARMING,
                    DeviceState.RECOVERING,
                    DeviceState.SWITCHING,
                    # An expected Easy-Switch departure is transient, not a degradation.
                    DeviceState.EXPECTED_DISCONNECTED,
                }
                for item in selected
            ):
                self._health = PairHealth.RECOVERING
            else:
                self._health = PairHealth.DEGRADED
            health = self._health
            devices = [entry[0] for entry in self._devices.values()]
        if health != old_health:
            log.info("Pair health %s -> %s", old_health.value, health.value)
        if device.role is not None:
            self._notify_progress(device.role)
        self._status_changed(health, devices)

    def submit(self, event: HostChange) -> None:
        if not self._stop_requested.is_set():
            self._put(event)

    def submit_edge(self, target_host: int, observed_at: float) -> None:
        if not self._stop_requested.is_set():
            self._put(_EdgeSwitch(target_host, observed_at))

    def stop(self) -> None:
        self._stop_requested.set()
        self._put(None)

    def run(self) -> None:
        while not self._stop_requested.is_set():
            try:
                _, _, command = self._queue.get(timeout=self._pending_timeout())
            except queue.Empty:
                self._expire_pending()
                continue
            if command is None:
                break
            try:
                if isinstance(command, _PeerProgress):
                    with self._lock:
                        self._progress_queued.discard(command.role)
                    self._try_pending(command.role)
                elif isinstance(command, _EdgeSwitch):
                    self._switch_from_edge(command)
                else:
                    self._switch_pair(command)
            except Exception:
                log.exception("Unexpected PairController failure")
            self._expire_pending()

    def _switch_pair(self, event: HostChange) -> None:
        if event.target_host not in VALID_HOSTS:
            log.warning("Rejected invalid target host %s from %s", event.target_host, event.source_identity)
            return
        if time.monotonic() >= event.observed_at + self._pending_ttl_seconds:
            log.warning("Switch expired in queue source=%s target=%d", event.source_identity, event.target_host)
            return
        previous = self._last_event
        if (
            previous is not None
            and previous[0:2] == (event.source_identity, event.target_host)
            and previous[3] == event.connection_generation
            and 0 <= event.observed_at - previous[2] < self._debounce_seconds
        ):
            log.debug("Duplicate switch suppressed source=%s target=%s", event.source_identity, event.target_host)
            return
        peer_role = DeviceRole.MOUSE if event.source_role == DeviceRole.KEYBOARD else DeviceRole.KEYBOARD
        with self._lock:
            source = self._devices.get(event.source_identity)
            peer_identity = self._by_role.get(peer_role)
            peer_entry = self._devices.get(peer_identity) if peer_identity else None
        if source is None:
            log.warning("Ignoring switch from unknown source=%s", event.source_identity)
            return
        self._last_event = (
            event.source_identity, event.target_host, event.observed_at, event.connection_generation
        )
        with self._lock:
            previous_pending = self._pending.pop(peer_role, None)
        if previous_pending is not None:
            self._pending_changed()
            log.info(
                "Pending switch superseded peer=%s old_target=%d new_target=%d",
                peer_role.value, previous_pending.event.target_host, event.target_host,
            )
        if peer_entry is None:
            log.info(
                "Switch source=%s target=%d peer=%s result=pending-missing",
                event.source_identity,
                event.target_host,
                peer_role.value,
            )
            self._remember_pending(peer_role, event)
            self.state_changed(source[0])
            return

        peer, actor = peer_entry
        if peer.identity == event.source_identity:
            raise AssertionError("source exclusion invariant violated")
        if not peer.switch_capable:
            log.info(
                "Switch source=%s target=%d peer=%s result=pending state=%s",
                event.source_identity,
                event.target_host,
                peer.identity,
                peer.state.value,
            )
            self._remember_pending(peer_role, event)
            actor.ensure_ready("switch requested while peer not READY")
            self.state_changed(peer)
            return

        if self._execute_switch(event, peer, actor) is _SwitchOutcome.RETRY:
            self._remember_pending(peer_role, event, attempts=1)

    def _switch_from_edge(self, event: _EdgeSwitch) -> None:
        if (
            event.target_host not in VALID_HOSTS
            or self._stop_requested.is_set()
            or time.monotonic() >= event.observed_at + self._pending_ttl_seconds
        ):
            return
        with self._lock:
            mouse = self._devices.get(self._by_role.get(DeviceRole.MOUSE, ""))
            keyboard = self._devices.get(self._by_role.get(DeviceRole.KEYBOARD, ""))
            if mouse is None or keyboard is None or any(
                not device.switch_capable or device.away_expected for device, _ in (mouse, keyboard)
            ):
                log.info("Screen edge switch skipped target=%d reason=pair not switch-capable", event.target_host)
                return
            had_pending = bool(self._pending)
            self._pending.clear()
        if had_pending:
            self._pending_changed()
        # Send the mouse first. If its write fails or times out, keep the keyboard
        # local so the physical Easy-Switch buttons are still available for recovery.
        if self._execute_switch(event, *mouse) is _SwitchOutcome.WRITTEN and not self._stop_requested.is_set():
            self._execute_switch(event, *keyboard)

    def _execute_switch(
        self, event: HostChange | _EdgeSwitch, peer: DeviceRuntime, actor: SwitchTarget
    ) -> _SwitchOutcome:
        if peer.identity == event.source_identity:
            raise AssertionError("source exclusion invariant violated")

        queued_at = time.monotonic()
        deadline = event.observed_at + self._pending_ttl_seconds
        if queued_at >= deadline:
            log.warning("Switch expired before enqueue source=%s target=%d", event.source_identity, event.target_host)
            return _SwitchOutcome.NO_REPLAY
        future = actor.switch(peer.identity, event.target_host, event.observed_at, deadline=deadline)
        try:
            result = future.result(timeout=min(2.0, deadline - queued_at))
        except TimeoutError:
            cancelled = future.cancel()
            log.warning(
                "Switch source=%s target=%d peer=%s result=%s",
                event.source_identity, event.target_host, peer.identity,
                "queue-timeout" if cancelled else "write-outcome-unknown",
            )
            if cancelled:
                actor.ensure_ready("switch queue timeout")
                return _SwitchOutcome.RETRY
            # A native write already in progress can still succeed. Replaying it could
            # switch a device which has already left and returned to this host.
            future.add_done_callback(lambda completed: self._log_late_result(completed, peer.identity, event))
            return _SwitchOutcome.NO_REPLAY

        event_to_write_ms = (result.write_at - event.observed_at) * 1000
        enqueue_ms = (queued_at - event.observed_at) * 1000
        native_write_ms = (
            (result.write_at - result.write_started_at) * 1000 if result.write_started_at is not None else None
        )
        log.info(
            "Switch source=%s target=%d peer=%s event_to_enqueue_ms=%.2f event_to_write_ms=%.2f "
            "native_write_ms=%s result=%s detail=%s",
            event.source_identity,
            event.target_host,
            peer.identity,
            enqueue_ms,
            event_to_write_ms,
            f"{native_write_ms:.2f}" if native_write_ms is not None else "n/a",
            "ok" if result.ok else "failed",
            result.detail,
        )
        if result.ok:
            outcome = _SwitchOutcome.WRITTEN
        elif result.detail in {"intent expired", "actor stopping", "actor stopped"}:
            outcome = _SwitchOutcome.NO_REPLAY
        else:
            actor.ensure_ready("peer write failed")
            outcome = _SwitchOutcome.RETRY
        self.state_changed(peer)
        return outcome

    @staticmethod
    def _log_late_result(future: Future[SwitchResult], peer: str, event: HostChange | _EdgeSwitch) -> None:
        result = future.result()
        log.info(
            "Late switch completion source=%s target=%d peer=%s ok=%s detail=%s",
            event.source_identity, event.target_host, peer, result.ok, result.detail,
        )

    def _remember_pending(self, peer_role: DeviceRole, event: HostChange, *, attempts: int = 0) -> None:
        if attempts >= 2:
            log.warning("Pending switch exhausted retries peer=%s target=%d", peer_role.value, event.target_host)
            return
        expires_at = event.observed_at + self._pending_ttl_seconds
        if time.monotonic() >= expires_at:
            log.warning("Pending switch expired peer=%s target=%d", peer_role.value, event.target_host)
            return
        with self._lock:
            self._pending[peer_role] = _PendingSwitch(event, expires_at, attempts)
        self._pending_changed()
        self._notify_progress(peer_role)

    def _try_pending(self, peer_role: DeviceRole) -> None:
        with self._lock:
            pending = self._pending.get(peer_role)
            peer_identity = self._by_role.get(peer_role)
            peer_entry = self._devices.get(peer_identity) if peer_identity else None
            if pending is None or peer_entry is None or not peer_entry[0].switch_capable:
                return
            if time.monotonic() >= pending.expires_at:
                self._pending.pop(peer_role, None)
                self._pending_changed()
                log.warning("Pending switch expired peer=%s target=%d", peer_role.value, pending.event.target_host)
                return
            self._pending.pop(peer_role, None)
        self._pending_changed()
        peer, actor = peer_entry
        if self._execute_switch(pending.event, peer, actor) is _SwitchOutcome.RETRY:
            self._remember_pending(peer_role, pending.event, attempts=pending.attempts + 1)

    def _expire_pending(self) -> None:
        now = time.monotonic()
        with self._lock:
            expired = [(role, item) for role, item in self._pending.items() if now >= item.expires_at]
            for role, _ in expired:
                self._pending.pop(role, None)
        if expired:
            self._pending_changed()
        for role, item in expired:
            log.warning("Pending switch expired peer=%s target=%d", role.value, item.event.target_host)

    def _pending_timeout(self) -> float | None:
        with self._lock:
            if not self._pending:
                return None
            deadline = min(item.expires_at for item in self._pending.values())
        return max(0.0, deadline - time.monotonic())

    def _notify_progress(self, role: DeviceRole) -> None:
        with self._lock:
            if role not in self._pending or role in self._progress_queued:
                return
            self._progress_queued.add(role)
        if not self._put(_PeerProgress(role)):
            with self._lock:
                self._progress_queued.discard(role)

    def _put(self, command: HostChange | _EdgeSwitch | _PeerProgress | None) -> bool:
        # Already-observed presses supersede a deferred replay in the queue.
        priority = -1 if command is None else int(isinstance(command, _PeerProgress))
        try:
            self._queue.put_nowait((priority, next(self._sequence), command))
            return True
        except queue.Full:
            log.critical("Controller queue full; command rejected type=%s", type(command).__name__)
            return False

    def _selected(self, role: DeviceRole) -> DeviceRuntime | None:
        identity = self._by_role.get(role)
        entry = self._devices.get(identity) if identity else None
        return entry[0] if entry else None
