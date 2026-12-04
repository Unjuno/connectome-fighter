"""Run FightingICE with two independent MaleCNS+Shiu LIF brains.

There is no learned artificial neural network in this control path. Each
character owns a separate Brian2 worker process with independent membrane/
synaptic state and RNG. Optional spectator video is captured through pyftg's
separate StreamInterface and is never exposed to either policy. Optional live
telemetry is a write-only spectator side channel and cannot influence actions.
Experimental temporal readouts are project-defined interface engineering and
use neural history only; canonical mode preserves the pinned worker action.
"""
from __future__ import annotations

import argparse
import asyncio
import importlib.metadata
import json
from pathlib import Path
import re
import sys
import traceback
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from connectome_fighter.characters import validate_character
from connectome_fighter.game_runtime import now_utc, write_json
from connectome_fighter.neural_readout import READOUT_MODES, TemporalReadoutPolicy


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=31415)
    p.add_argument("--character-p1", default="GARNET")
    p.add_argument("--character-p2", default="ZEN")
    p.add_argument("--seed-p1", type=int, default=10101)
    p.add_argument("--seed-p2", type=int, default=20202)
    p.add_argument("--reference-python", required=True,
                   help="Python executable containing pinned Brian2/Shiu runtime dependencies")
    p.add_argument("--reference-model", type=Path, required=True)
    p.add_argument("--worker-script", type=Path, default=ROOT / "scripts" / "malecns_lif_worker.py")
    p.add_argument("--adapter-dir", type=Path, required=True,
                   help="Default adapter used for both sides unless side-specific adapter is supplied")
    p.add_argument("--adapter-dir-p1", type=Path)
    p.add_argument("--adapter-dir-p2", type=Path)
    p.add_argument("--interface", type=Path, required=True)
    p.add_argument("--decision-interval", type=int, default=30,
                   help="FightingICE frames between expensive canonical LIF decisions")
    p.add_argument("--readout-mode-p1", choices=READOUT_MODES, default="canonical",
                   help="P1 output-group readout; residual modes use neural history only")
    p.add_argument("--readout-mode-p2", choices=READOUT_MODES, default="canonical",
                   help="P2 output-group readout; residual modes use neural history only")
    p.add_argument("--attack-pulse-frames-p1", type=int, default=0,
                   help="P1-only experimental A/B/C key-tap duration in game frames; 0 preserves legacy hold")
    p.add_argument("--games", type=int, default=1)
    p.add_argument("--expected-rounds", type=int, default=1)
    p.add_argument("--timeout", type=float, default=900.0)
    p.add_argument("--trainable-trace", action="store_true",
                   help="Mark round traces eligible for post-match plasticity; no weights change during play")
    p.add_argument("--live-telemetry-jsonl", type=Path,
                   help="Optional per-decision spectator JSONL. Observer failures never affect policy execution.")
    p.add_argument("--spectator-video", type=Path,
                   help="Optional MP4 written from official FightingICE ScreenData on a separate spectator socket")
    p.add_argument("--spectator-fps", type=int, default=60)
    p.add_argument("--ffmpeg", default="ffmpeg")
    p.add_argument("--run-id")
    p.add_argument("--out", type=Path, default=Path("runs/malecns-live"))
    args = p.parse_args()

    args.character_p1 = validate_character(args.character_p1)
    args.character_p2 = validate_character(args.character_p2)
    adapter_dirs = [args.adapter_dir_p1 or args.adapter_dir, args.adapter_dir_p2 or args.adapter_dir]
    readout_modes = [args.readout_mode_p1, args.readout_mode_p2]
    if args.games <= 0 or args.expected_rounds <= 0 or args.timeout <= 0:
        p.error("games/rounds/timeout must be positive")
    if args.decision_interval <= 0 or not 1 <= args.port <= 65535 or args.spectator_fps <= 0:
        p.error("invalid decision interval, port, or spectator fps")
    if args.attack_pulse_frames_p1 < 0 or (args.attack_pulse_frames_p1 and args.attack_pulse_frames_p1 >= args.decision_interval):
        p.error("P1 attack button pulse must be zero or shorter than the neural decision interval")
    if args.spectator_video is not None and args.games != 1:
        p.error("spectator-video currently requires --games 1")
    run_id = args.run_id or ("malecns-" + uuid.uuid4().hex[:10])
    if re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", run_id) is None:
        p.error("invalid run-id")
    for required in [args.reference_model, args.worker_script, args.interface]:
        if not required.exists():
            p.error(f"missing required canonical input: {required}")
    for adapter in adapter_dirs:
        for filename in ["manifest.json", "completeness.csv", "connectivity.parquet"]:
            required = adapter / filename
            if not required.exists():
                p.error(f"missing required per-character adapter input: {required}")

    out = (args.out / run_id).resolve()
    out.mkdir(parents=True, exist_ok=False)
    canonical_control = all(mode == "canonical" for mode in readout_modes)
    status = {
        "status": "STARTING",
        "started_at_utc": now_utc(),
        "run_id": run_id,
        "canonical": canonical_control,
        "learning_performed": False,
        "trace_trainable": bool(args.trainable_trace),
        "brain_model": "MaleCNS v1.0 + pinned Shiu LIF",
        "characters": [args.character_p1, args.character_p2],
        "seeds": [args.seed_p1, args.seed_p2],
        "decision_interval_frames": args.decision_interval,
        "attack_pulse_frames": [args.attack_pulse_frames_p1, 0],
        "motor_actuation_contract": (
            "p1-attack-button-tap-v1" if args.attack_pulse_frames_p1 else "legacy-held-keys"
        ),
        "readout_modes": readout_modes,
        "readout_contract": "canonical-worker-action" if canonical_control else "malecns-temporal-readout-v1",
        "readout_game_state_used": False,
        "games_requested": args.games,
        "host": args.host,
        "port": args.port,
        "live_telemetry_requested": args.live_telemetry_jsonl is not None,
        "live_telemetry_policy_access": False,
        "spectator_requested": args.spectator_video is not None,
        "spectator_policy_pixel_access": False,
    }
    write_json(out / "status.json", status)
    policies = []
    agents = []
    recorder = None
    code = 1

    try:
        from pyftg.socket.aio.gateway import Gateway
        from connectome_fighter.malecns_worker_policy import MaleCNSWorkerPolicy
        from connectome_fighter.pyftg_bridge import FighterAI
        from connectome_fighter.trajectory import JsonlSink

        try:
            status["pyftg"] = importlib.metadata.version("pyftg")
        except importlib.metadata.PackageNotFoundError:
            status["pyftg"] = None

        interface = json.loads(args.interface.read_text(encoding="utf-8"))
        interface_hash = interface["interface_sha256"]
        characters = [args.character_p1, args.character_p2]
        seeds = [args.seed_p1, args.seed_p2]
        status["character_adapters"] = []
        for i, (character, seed, adapter_dir, readout_mode) in enumerate(
            zip(characters, seeds, adapter_dirs, readout_modes), start=1
        ):
            adapter_manifest = json.loads((adapter_dir / "manifest.json").read_text(encoding="utf-8"))
            plasticity = adapter_manifest.get("plasticity") or {}
            generation = int(plasticity.get("generation", 0))
            version = f"malecns-shiu-{character.lower()}-g{generation:06d}-{interface_hash[:10]}-seed{seed}"
            base_policy = MaleCNSWorkerPolicy(
                character=character,
                seed=seed,
                version=version,
                python_executable=args.reference_python,
                worker_script=args.worker_script,
                reference_model=args.reference_model,
                adapter_dir=adapter_dir,
                interface_path=args.interface,
                trace_root=out / f"p{i}-brain",
                run_id=f"{run_id}-p{i}",
            )
            policy = base_policy if readout_mode == "canonical" else TemporalReadoutPolicy(base_policy, readout_mode)
            # Motor execution is explicitly versioned apart from the invariant
            # Shiu neuron dynamics and the unmodified temporal spike readout.
            if i == 1 and args.attack_pulse_frames_p1:
                policy.version += f"-motor-tap{args.attack_pulse_frames_p1}-v1"
            policies.append(policy)
            status["character_adapters"].append({
                "character": character,
                "adapter": adapter_manifest.get("adapter"),
                "plasticity": plasticity,
                "readout_mode": readout_mode,
                "attack_pulse_frames": args.attack_pulse_frames_p1 if i == 1 else 0,
            })
        status["workers"] = [p.worker_ready for p in policies]
        status["interface_sha256"] = interface_hash
        write_json(out / "status.json", status)

        live_sink = JsonlSink(args.live_telemetry_jsonl) if args.live_telemetry_jsonl is not None else None

        def spectator_sink(side: int, character: str):
            if live_sink is None:
                return None

            def emit(event: dict) -> None:
                live_sink({
                    **event,
                    "session_id": run_id,
                    "side": int(side),
                    "character": character,
                    "learning_enabled": False,
                    "policy_pixel_access": False,
                })

            return emit

        agents = [
            FighterAI(
                f"CF-{run_id}-P{i+1}-{characters[i]}", policies[i],
                JsonlSink(out / f"p{i+1}.jsonl"), run_id, policies[1-i].version,
                decision_interval=args.decision_interval,
                trainable=bool(args.trainable_trace),
                decision_sink=spectator_sink(i + 1, characters[i]),
                attack_pulse_frames=args.attack_pulse_frames_p1 if i == 0 else 0,
            )
            for i in range(2)
        ]

        if args.spectator_video is not None:
            from connectome_fighter.fightingice_spectator import FightingICEScreenRecorder
            recorder = FightingICEScreenRecorder(
                args.spectator_video,
                fps=args.spectator_fps,
                ffmpeg=args.ffmpeg,
            )

        async def run() -> None:
            gateway = Gateway(host=args.host, port=args.port)
            for ai in agents:
                gateway.register_ai(ai.name(), ai)
            stream_task = None
            if recorder is not None:
                gateway.register_stream(recorder)
                stream_task = asyncio.create_task(gateway.start_stream(keep_alive=False))
                await asyncio.sleep(0.25)
            try:
                await asyncio.wait_for(
                    gateway.run_game(characters, [a.name() for a in agents], args.games),
                    timeout=args.timeout,
                )
                if stream_task is not None:
                    try:
                        await asyncio.wait_for(stream_task, timeout=30)
                    except asyncio.TimeoutError:
                        stream_task.cancel()
                        await asyncio.gather(stream_task, return_exceptions=True)
            finally:
                if stream_task is not None and not stream_task.done():
                    stream_task.cancel()
                    await asyncio.gather(stream_task, return_exceptions=True)
                for ai in agents:
                    ai.close()
                if recorder is not None:
                    recorder.close()
                await asyncio.wait_for(gateway.close(), timeout=5)

        asyncio.run(run())
        from connectome_fighter.match_audit import audit_pair
        audit = audit_pair(
            out / "p1.jsonl", out / "p2.jsonl", args.expected_rounds,
            expected_trainable=bool(args.trainable_trace),
        )
        status["audit"] = audit
        if recorder is not None:
            status["spectator"] = recorder.summary()
            recorder.write_summary(out / "spectator.json")
            if recorder.frames <= 0 or not recorder.output.is_file() or recorder.output.stat().st_size <= 10_000:
                raise RuntimeError(f"spectator recording is not usable: {recorder.summary()}")
        status["status"] = (
            "COMPLETED_WITH_VALIDATED_CANONICAL_TRACES"
            if canonical_control
            else "COMPLETED_WITH_VALIDATED_EXPERIMENTAL_READOUT_TRACES"
        )
        code = 0
    except KeyboardInterrupt:
        status["status"] = "INTERRUPTED"
        status["error"] = "Interrupted by user"
        code = 130
    except Exception as exc:
        trace = traceback.format_exc()
        (out / "exception_traceback.txt").write_text(trace, encoding="utf-8")
        status["status"] = "FAILED"
        status["error"] = f"{type(exc).__name__}: {exc}"
        status["traceback_file"] = "exception_traceback.txt"
        print(trace, file=sys.stderr)
    finally:
        for ai in agents:
            try:
                ai.close()
            except Exception:
                pass
        for policy in policies:
            try:
                policy.close()
            except Exception:
                pass
        if recorder is not None:
            try:
                recorder.close()
            except Exception as exc:
                status["spectator_close_error"] = f"{type(exc).__name__}: {exc}"
            status["spectator"] = recorder.summary()
        status["completed_rounds_per_agent"] = [a.ledger.completed for a in agents]
        status["live_telemetry_observer_errors"] = [a.ledger.decision_sink_errors for a in agents]
        status["motor_actuation_stats"] = [
            a.session.motor_actuation_stats if a.session is not None else None for a in agents
        ]
        status["finished_at_utc"] = now_utc()
        status["exit_code"] = code
        write_json(out / "status.json", status)
        print(json.dumps({
            "status": status["status"],
            "path": str(out),
            "completed_rounds_per_agent": status["completed_rounds_per_agent"],
            "live_telemetry_observer_errors": status["live_telemetry_observer_errors"],
            "readout_modes": status["readout_modes"],
            "spectator": status.get("spectator"),
            "error": status.get("error"),
        }, indent=2))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
