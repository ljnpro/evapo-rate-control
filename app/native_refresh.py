"""Request-driven native idle refresh; never periodic or model-owned I/O."""
from dataclasses import dataclass
import time
from protocol import ProfileReadCancelled
from control_profile import verify_profile


@dataclass(frozen=True)
class RefreshRequest:
    request_id: str
    session_id: str
    run_id: str | None
    target_revision: int
    stop_revision: int
    prior_identity: tuple = ()


class IdleProfileRefresh:
    def __init__(self):
        self.pending = None
        self.result = None

    def request(self, request):
        if not isinstance(request, RefreshRequest) or not request.request_id or not request.session_id:
            raise ValueError("Explicit native refresh request required")
        if self.pending is not None:
            return self.pending == request
        self.pending = request
        self.result = None
        return True

    def service(self, app, now=None):
        request = self.pending
        if request is None:
            return None
        now = time.monotonic() if now is None else now
        def superseded():
            run = app.run or {}
            return (app.emergency.is_set() or app.done.is_set() or app.pending_stops or app._stopping
                or app._native_context.session_id != request.session_id
                or run.get('id') != request.run_id or run.get('target_revision',0) != request.target_revision
                or app.stop_intent_revision != request.stop_revision)
        if superseded():
            self.pending = None;self.result = 'superseded';return None
        if (app._mist.active or app._mist.deadline.off_required
                or not app.connected or app.controller is None
                or not app.readback_verified or now-app._native_observed_at > 3.
                or any(c.get('output_disabled') is not True for c in app.channels)):
            return None
        if not app.operations.acquire(blocking=False):return None
        try:
            if not app.write_gate.acquire(blocking=False):return None
            try:
                if superseded() or app._mist.active or app._mist.deadline.off_required:return None
                reader = getattr(app.controller,'read_profile_snapshot',None)
                if not callable(reader):
                    self.pending=None;self.result='reader_unavailable';return None
                provider=getattr(app,'_native_qualification',None)
                token=None
                if provider is not None:provider.begin_owned_refresh(request)
                try:
                    app._invalidate_native_context('owned_idle_refresh')
                    revision = app._native_context.revision
                    def cancelled():
                        return superseded() or app._native_context.revision != revision
                    try:
                        observed = reader(should_cancel=cancelled)
                        if cancelled():raise ProfileReadCancelled('Refresh superseded')
                        profile = (app.run or {}).get('hardware_profile')
                        if not isinstance(profile,dict):
                            self.pending=None;self.result='armed_profile_unavailable';return None
                        verify_profile(profile,observed['channels'])
                        if cancelled():raise ProfileReadCancelled('Refresh superseded')
                        app._native_context.verified(observed['channels'],time.monotonic(),
                            parameters_received_at=observed['parameters_received_at'])
                        app._accept(observed['channels'],observed_at=observed['observed_at'])
                        token = app._native_context.snapshot(observed['channels'],time.monotonic(),
                            target_revision=request.target_revision,observed_at=observed['observed_at'])
                        self.pending=None;self.result='verified' if token is not None else 'stale'
                        return token
                    except ProfileReadCancelled:
                        app._invalidate_native_context('refresh_cancelled')
                        self.pending=None;self.result='superseded';return None
                    except Exception:
                        app._invalidate_native_context('refresh_failed')
                        self.pending=None;self.result='failed'
                        raise  # Existing native fault path, never algorithm fallback.
                finally:
                    if provider is not None:provider.finish_owned_refresh(request,token)
            finally:app.write_gate.release()
        finally:app.operations.release()
