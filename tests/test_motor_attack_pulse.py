"""Frame-level motor actuation tests; no biological or combat-strength claim.

A new MaleCNS decision must be able to generate a new A/B/C key-down edge,
even when the identical button was selected in the previous 60-frame window.
Only the explicitly configured GARNET P1 candidate gets this experimental motor
protocol; canonical LIVE and standard P2 retain their legacy held-key behavior.
"""
from pathlib import Path
import numpy as np
import pytest

from connectome_fighter.contracts import Action, Decision, Observation
from connectome_fighter.session import Session
from connectome_fighter.trajectory import RoundLedger

ROOT=Path(__file__).resolve().parents[1]


class ConstantPolicy:
    version="motor-fixture"
    def __init__(self, action):
        self.action=int(action)
        self.decisions=0
        self.resets=0

    def reset(self):
        self.resets+=1

    def act(self, observation):
        self.decisions+=1
        return Decision(self.action, 0.0, 0.0, self.version)


def obs(frame: int, round_id: int = 0, facing_right: bool = True):
    return Observation(np.zeros(18, dtype=np.float32), round_id, frame, facing_right)


def run_frames(action, pulse, frames=180):
    trace=[]
    policy=ConstantPolicy(action)
    ledger=RoundLedger(trace.append)
    session=Session(policy, ledger, True, "fixture", "other", decision_interval=60,
                    attack_pulse_frames=pulse)
    keys=[session.process(obs(frame)) for frame in range(1,frames+1)]
    return session,policy,ledger,keys,trace


@pytest.mark.parametrize("action,key",[(Action.A,"A"),(Action.B,"B"),(Action.C,"C")])
def test_repeated_attack_neural_decisions_produce_distinct_key_presses(action,key):
    session,policy,ledger,keys,trace=run_frames(action,8)
    assert policy.decisions==3
    assert [row["frame"] for row in ledger.records]==[1,61,121]
    assert [row["action"] for row in ledger.records]==[int(action)]*3
    for i in range(3):
        assert all(keys[i*60+j][key] for j in range(8))
        assert all(not keys[i*60+j][key] for j in range(8,60))
    assert sum(bool(row[key]) for row in keys)==24
    assert session.motor_actuation_stats=={
        "attack_key_down_frames":24,"attack_key_released_frames":156,
        "repeated_attack_decisions":2,
    }
    # A stable neural decision is preserved; only the motor Key boolean pulses.
    assert all(row["requested_keys"][key] is True for row in ledger.records)


@pytest.mark.parametrize("action,key",[(Action.FORWARD,"R"),(Action.BACKWARD,"L"),
                                       (Action.UP,"U"),(Action.DOWN,"D")])
def test_directional_keys_are_continuously_held(action,key):
    _,policy,ledger,keys,_=run_frames(action,8)
    assert policy.decisions==3
    assert len(ledger.records)==3
    assert all(row[key] for row in keys)


def test_legacy_canonical_default_preserves_continuous_button_hold():
    _,policy,ledger,keys,_=run_frames(Action.B,0)
    assert policy.decisions==3
    assert all(row["B"] for row in keys)
    assert len(ledger.records)==3


def test_new_key_press_after_skipped_frames_and_duplicate_callback():
    policy=ConstantPolicy(Action.B)
    ledger=RoundLedger(lambda row: None)
    session=Session(policy,ledger,True,"fixture","other",decision_interval=60,
                    attack_pulse_frames=8)
    assert session.process(obs(1))["B"] is True
    assert session.process(obs(1))["B"] is True
    assert session.process(obs(10))["B"] is False
    assert session.process(obs(60))["B"] is False
    assert session.process(obs(61))["B"] is True
    assert session.process(obs(69))["B"] is False
    assert policy.decisions==2
    assert session.motor_actuation_stats == {
        'attack_key_down_frames':2,'attack_key_released_frames':3,
        'repeated_attack_decisions':1,
    }


def test_round_reset_does_not_inherit_prior_hold():
    policy=ConstantPolicy(Action.C)
    ledger=RoundLedger(lambda row: None)
    session=Session(policy,ledger,True,"fixture","other",decision_interval=60,
                    attack_pulse_frames=8)
    assert session.process(obs(1))["C"] is True
    assert session.process(obs(20))["C"] is False
    assert session.finish(0,[400,400],20) is True
    assert session._last_action is None
    assert session.motor_actuation_stats['attack_key_down_frames']==1
    assert session.process(obs(1,round_id=1))["C"] is True
    assert session.motor_actuation_stats['attack_key_down_frames']==2


@pytest.mark.parametrize("bad",[-1,60,61,True,1.2,"8"])
def test_invalid_pulse_durations_fail_closed(bad):
    with pytest.raises(ValueError,match="attack_pulse_frames"):
        Session(ConstantPolicy(Action.B),RoundLedger(lambda x:None),
                True,"fixture","other",decision_interval=60,attack_pulse_frames=bad)


def test_real_game_uses_p1_only_opt_in_and_explicit_motor_provenance():
    launcher=(ROOT/"scripts/run_game_malecns_lif.py").read_text()
    trainer=(ROOT/"scripts/combat_training_run.py").read_text()
    bridge=(ROOT/"src/connectome_fighter/pyftg_bridge.py").read_text()
    assert 'default=0' in launcher and '--attack-pulse-frames-p1' in launcher
    assert 'attack_pulse_frames=args.attack_pulse_frames_p1 if i == 0 else 0' in launcher
    assert 'motor-tap{args.attack_pulse_frames_p1}-v1' in launcher
    assert 'attack_pulse_frames=self.attack_pulse_frames' in bridge
    assert "MOTOR_ATTACK_PULSE_FRAMES_P1 = 8" in trainer
    assert "'--attack-pulse-frames-p1',str(MOTOR_ATTACK_PULSE_FRAMES_P1)" in trainer
    assert "status['attack_pulse_frames']==[MOTOR_ATTACK_PULSE_FRAMES_P1,0]" in trainer
    assert "gate=paired_evaluation_suite_gate(gate_cases,reward_config)" in trainer
    assert "alt_gate=paired_evaluation_suite_gate(alt_cases,reward_config)" in trainer
