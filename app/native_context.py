"""Native-owned observation provenance; never an actuator or model permission.

A nonce identifies one process/serial-handle session, NOT a unique physical unit.
Full parameter freshness is explicit. FE/SP freshness cannot refresh an old full
profile check; missing/stale tokens must not authorize transferred model proof.
"""
from dataclasses import dataclass
import hashlib
import json
import math
import threading
import uuid


@dataclass(frozen=True)
class NativeContextToken:
    schema: str
    session_id: str
    revision: int
    profile_digest: str
    profile_verified_at: float
    observed_at: float
    expires_at: float
    target_revision: int
    # id, PV, operating SP, HY, MV, disabled; values are observed, not contacts.
    channels: tuple
    device_identity_is_unique: bool = False


class NativeContextAuthority:
    def __init__(self, *, max_age_s=3.):
        self.max_age_s = float(max_age_s)
        self._lock = threading.RLock()
        self.session_id = None
        self.revision = 0
        self.profile = None
        self.reason = "not_verified"

    def invalidate(self, reason, *, end_session=False):
        with self._lock:
            self.revision += 1
            self.profile = None
            self.reason = str(reason)
            if end_session:
                self.session_id = None

    def opened(self):
        with self._lock:
            self.invalidate("new_serial_handle", end_session=True)
            self.session_id = uuid.uuid4().hex

    @staticmethod
    def _facts(channels):
        if not isinstance(channels, list) or len(channels) != 4:
            raise ValueError("Four complete native channels are required")
        facts = []
        for index, channel in enumerate(channels, 1):
            if channel.get("id") != index or type(channel.get("output_disabled")) is not bool:
                raise ValueError("Native channel/disable identity is invalid")
            params = channel.get("parameters")
            if not isinstance(params, dict) or not params:
                raise ValueError("Full native parameter readback is missing")
            values = (channel.get("pv"), channel.get("sp"), params.get("hy"), channel.get("output"))
            if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in values):
                raise ValueError("Native numeric facts are invalid")
            facts.append((index, *map(float, values), channel["output_disabled"]))
        return tuple(facts)

    @staticmethod
    def _profile(channels):
        return tuple((c["id"], c.get("decimals"), c["sp"], tuple(sorted(c["parameters"].items()))) for c in channels)

    def verified(self, channels, now, *, parameters_received_at=None):
        """Called only after an actual full parameter read + profile verification."""
        with self._lock:
            if self.session_id is None:
                return
            if (isinstance(parameters_received_at, bool) or not isinstance(parameters_received_at, (int, float))
                    or not math.isfinite(parameters_received_at) or not 0. <= now-parameters_received_at <= self.max_age_s):
                self.invalidate("full_parameter_receipt_missing_or_stale")
                return
            try:
                self._facts(channels)
                facts = self._profile(channels)
                digest = hashlib.sha256(json.dumps(facts, separators=(",", ":"), allow_nan=False).encode()).hexdigest()
            except (ValueError, TypeError, KeyError):
                # Optional provenance must not turn an unused sensor warning
                # into a new physical control fault.
                self.invalidate("incomplete_profile_facts")
                return
            self.revision += 1
            self.profile = (float(parameters_received_at), digest, facts)
            self.reason = None

    def snapshot(self, channels, now, *, target_revision=0, stopped=False, observed_at=None):
        with self._lock:
            if stopped or self.session_id is None or self.profile is None:
                return None
            verified_at, digest, profile = self.profile
            observed_at = now if observed_at is None else observed_at
            # Never refresh the full-profile age using only another FE frame.
            if not (0. <= now-verified_at <= self.max_age_s and 0. <= now-observed_at <= self.max_age_s):
                return None
            try:
                facts = self._facts(channels)
                if self._profile(channels) != profile:
                    self.invalidate("profile_or_operating_sp_changed")
                    return None
            except (ValueError, TypeError, KeyError):
                self.invalidate("invalid_readback")
                return None
            return NativeContextToken("native-context-v1", self.session_id, self.revision,
                digest, verified_at, float(observed_at), min(verified_at, observed_at)+self.max_age_s,
                int(target_revision), facts)

    def matches(self, token, now):
        with self._lock:
            return bool(isinstance(token, NativeContextToken) and self.profile is not None
                and token.session_id == self.session_id and token.revision == self.revision
                and token.profile_digest == self.profile[1] and 0. <= now-token.observed_at <= self.max_age_s
                and now <= token.expires_at)
