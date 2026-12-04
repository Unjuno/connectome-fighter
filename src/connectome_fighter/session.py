"""Callback state machine, independent of Java and pyftg."""
from __future__ import annotations
from typing import Any
from .contracts import Policy, Observation, Action, action_keys, player_index
from .trajectory import RoundLedger


class Session:
    def __init__(self, policy: Policy, ledger: RoundLedger, player: bool,
                 match_id: str, opponent_version: str, decision_interval: int = 4,
                 *, attack_pulse_frames: int = 0):
        player_index(player)
        if type(decision_interval) is not int or decision_interval <= 0:
            raise ValueError("decision_interval must be a positive integer")
        if (type(attack_pulse_frames) is not int or attack_pulse_frames < 0
                or (attack_pulse_frames and attack_pulse_frames >= decision_interval)):
            raise ValueError("attack_pulse_frames must be zero or an integer strictly below decision_interval")
        self.attack_pulse_frames = attack_pulse_frames
        self._last_action: int | None = None
        # Game-frame input counts, not inferred fight outcomes. Preserve across
        # completed rounds so a run can audit what Key booleans were emitted.
        self._motor_stats = {
            "attack_key_down_frames": 0,
            "attack_key_released_frames": 0,
            "repeated_attack_decisions": 0,
        }
        self.policy, self.ledger, self.player = policy, ledger, player
        self.match_id, self.opponent_version = match_id, opponent_version
        self.interval = decision_interval
        self.current_round: int | None = None
        self.last_seen = -1
        self.last_decision = -1
        self.keys = action_keys(Action.NEUTRAL, True)
        self.frame_gaps = 0

    def process(self, obs: Observation | None, *, display: dict[str, Any] | None = None) -> dict[str, bool]:
        if obs is None:
            self.keys = action_keys(Action.NEUTRAL, True)
            return self.keys.copy()
        if obs.round_id != self.current_round:
            self.ledger.abort("new_round_without_terminal_event")
            self.policy.reset()
            self.ledger.begin(self.match_id, obs.round_id, self.player, self.opponent_version)
            self.current_round = obs.round_id
            self.last_seen, self.last_decision = -1, -1
            self._last_action = None
            self.keys = action_keys(Action.NEUTRAL, obs.facing_right)
        if obs.frame == self.last_seen:
            return self.keys.copy()
        if obs.frame < self.last_seen:
            raise RuntimeError("Frame number regressed within a round")
        if self.last_seen >= 0:
            self.frame_gaps += max(0, obs.frame-self.last_seen-1)
        self.last_seen = obs.frame
        if self.last_decision < 0 or obs.frame-self.last_decision >= self.interval:
            # Optional hook for analysis-first policies. It carries game identity
            # only; it does not change observations or grant non-delayed state.
            context_fn = getattr(self.policy, "set_context", None)
            if callable(context_fn):
                context_fn(frame=int(obs.frame), round_id=int(obs.round_id))
            decision = self.policy.act(obs.vector)
            telemetry = None
            telemetry_fn = getattr(self.policy, "telemetry", None)
            if callable(telemetry_fn):
                telemetry = telemetry_fn()
            self.ledger.append(obs, decision, brain=telemetry, display=display)
            self.last_decision = obs.frame
            if (self.attack_pulse_frames
                    and int(decision.action) in (int(Action.A), int(Action.B), int(Action.C))
                    and int(decision.action) == self._last_action):
                self._motor_stats["repeated_attack_decisions"] += 1
            self._last_action = int(decision.action)
            self.keys = action_keys(decision.action, obs.facing_right)
        # A/B/C are button presses, not movement directions. Keeping their Key
        # boolean true for a full 60-frame neural window (or across consecutive
        # identical decisions) prevents a fresh press event. In this explicitly
        # opt-in motor protocol, release the button after a fixed number of
        # FightingICE frames; new neural decisions can then issue fresh presses.
        # There is no new neural decision, game-state lookup, or extra reward.
        if (self.attack_pulse_frames
                and self._last_action in (int(Action.A), int(Action.B), int(Action.C))
                and obs.frame - self.last_decision >= self.attack_pulse_frames):
            self.keys = action_keys(Action.NEUTRAL, obs.facing_right)
        if self.attack_pulse_frames and self._last_action in (int(Action.A), int(Action.B), int(Action.C)):
            which = ("A", "B", "C")[self._last_action - int(Action.A)]
            key = "attack_key_down_frames" if self.keys[which] else "attack_key_released_frames"
            self._motor_stats[key] += 1
        return self.keys.copy()

    @property
    def motor_actuation_stats(self) -> dict[str, int]:
        return dict(self._motor_stats)

    def finish(self, round_id: int, hps: list[int], elapsed_frame: int) -> bool:
        if self.current_round is None and self.ledger.round_id is None:
            if (self.match_id, round_id, self.player) not in self.ledger._finished:
                self.ledger.begin(self.match_id, round_id, self.player, self.opponent_version)
        done = self.ledger.finish(self.match_id, round_id, self.player, hps, elapsed_frame)
        if done:
            self.keys = action_keys(Action.NEUTRAL, True)
            self.current_round, self.last_seen, self.last_decision = None, -1, -1
            self._last_action = None
            self.policy.reset()
        return done

    def close(self, reason: str = "connection_closed_without_terminal_event") -> None:
        self.ledger.abort(reason)
        self._last_action = None
        self.keys = action_keys(Action.NEUTRAL, True)
