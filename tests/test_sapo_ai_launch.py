from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ADMISSION = ROOT / "outputs/C10611_rl_admission_manifest.json"
BENCHMARK = ROOT / "evals/benchmarks/quantum_sapo_c10611_rl_tasks.txt"


class SapOAiLaunchTests(unittest.TestCase):
    def test_status_preserves_pins_and_does_not_start_sidecar(self):
        with tempfile.TemporaryDirectory() as temporary:
            target = Path(temporary)
            scripts = target / "scripts"
            scripts.mkdir()
            marker = target / "sidecar-started"
            (scripts / "sapo_ensure_repair_sidecar.sh").write_text('touch "$SIDECAR_MARKER"\n')
            engine = scripts / "engine.sh"
            engine.write_text('printf "engine %s [%s] [%s]\\n" "$1" "${RESUME_STATE:-}" "${VERIFIED_TASK_MANIFEST:-}"\n')
            run = subprocess.run(["bash", str(ROOT / "scripts/ai_launch_sapo_direct.sh"), "status"],
                                 env={"PATH": os.environ["PATH"], "AI_SAPO_ROOT": str(target),
                                      "AI_SAPO_ENGINE_LAUNCHER": str(engine), "SIDECAR_MARKER": str(marker),
                                      "AI_SAPO_RESUME_STATE": str(target / "resume_state.json"),
                                      "AI_SAPO_VERIFIED_TASK_MANIFEST": "approved.json"},
                                 capture_output=True, text=True, timeout=10)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertIn(f"engine status [{target}/resume_state.json] [{target}/approved.json]", run.stdout)
            self.assertFalse(marker.exists(), "a read-only status request must never start the repair sidecar")

    def test_launch_delivers_the_pinned_tasks_and_resume_contract(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in ("training", "evals", "configs"):
                (root / name).symlink_to(ROOT / name, target_is_directory=True)
            scripts = root / "scripts"
            scripts.mkdir()
            for name in ("fv_gspo_repair_sidecar.sh", "fv_gspo_repair_stage.py", "sapo_repair_source_preflight.py"):
                (scripts / name).symlink_to(ROOT / "scripts" / name)
            marker = root / "sidecar-started"
            (scripts / "sapo_ensure_repair_sidecar.sh").write_text('touch "$SIDECAR_MARKER"\n')
            engine = scripts / "engine.sh"
            engine.write_text('printf "engine %s [%s] [%s] [%s] [%s]\\n" "$1" "$RESUME_STATE" '
                              '"$VERIFIED_TASK_MANIFEST" "$LORA_RANK" "$LORA_ALPHA"\n')
            deps = root / "deps"
            deps.mkdir()
            # Exercise the launcher's interpreter check without requiring an NPU environment.
            for name in ("numpy", "qiskit", "qiskit_aer"):
                (deps / f"{name}.py").touch()
            model = root / "model"
            model.mkdir()
            (model / "config.json").write_text("{}")
            adapter = root / "checkpoints/step-1941/adapter"
            adapter.mkdir(parents=True)
            (adapter / "adapter_config.json").write_text(json.dumps({"r": 16, "lora_alpha": 32}))
            (adapter / "adapter_model.safetensors").write_bytes(b"fixture")
            state = root / "resume_state.json"
            state.write_text(json.dumps({"version": 1, "step": 1941}))
            env = {"PATH": os.environ["PATH"], "PYTHONPATH": str(deps),
                   "AI_SAPO_ROOT": str(root), "AI_SAPO_MODEL_PATH": str(model),
                   "AI_SAPO_ADAPTER_INIT": str(adapter), "AI_SAPO_RESUME_STATE": str(state),
                   "AI_SAPO_ENGINE_LAUNCHER": str(engine),
                   "AI_SAPO_BENCHMARK_FILE": "evals/benchmarks/quantum_sapo_c10611_rl_tasks.txt",
                   "AI_SAPO_VERIFIED_TASK_MANIFEST": str(ADMISSION),
                   "AI_SAPO_LORA_RANK": "16", "AI_SAPO_LORA_ALPHA": "32",
                   "ASI3_SAPO_TRAINER_PY": sys.executable, "SIDECAR_MARKER": str(marker)}
            command = ["bash", str(ROOT / "scripts/ai_launch_sapo_direct.sh"), "launch"]
            run = subprocess.run(command, env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            self.assertIn("verified repair sources for 28 tasks", run.stdout)
            self.assertIn(f"engine launch [{state}] [{ADMISSION}] [16] [32]", run.stdout)
            self.assertTrue(marker.exists())

            marker.unlink()
            state.unlink()
            rejected = subprocess.run(command, env=env, capture_output=True, text=True, timeout=15)
            self.assertNotEqual(rejected.returncode, 0)
            self.assertIn("resume state missing", rejected.stderr)
            self.assertNotIn("engine launch", rejected.stdout)
            self.assertFalse(marker.exists())

    def test_preflight_reuses_the_28_pinned_task_contracts(self):
        admission = json.loads(ADMISSION.read_text())
        with tempfile.TemporaryDirectory() as temporary:
            target = Path(temporary)
            ids = target / "ids.txt"
            command = [sys.executable, str(ROOT / "scripts/sapo_repair_source_preflight.py"),
                       "--manifest", str(BENCHMARK), "--tasks-dir", str(ROOT / "evals/tasks"),
                       "--verified-task-manifest", str(ADMISSION)]
            run = subprocess.run(command, capture_output=True, text=True, timeout=15)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertIn("verified repair sources for 28 tasks", run.stdout)

            changed_manifest = target / "admission.json"
            changed_manifest.write_bytes(ADMISSION.read_bytes() + b"\n")
            command[-1] = str(changed_manifest)
            rejected = subprocess.run(command, capture_output=True, text=True, timeout=15)
            self.assertEqual(rejected.returncode, 1)
            self.assertIn("digest does not match benchmark pin", rejected.stderr)
            command[-1] = str(ADMISSION)

            first = admission["tasks"][0]
            ids.write_text(first["id"] + "\n")
            command[command.index("--manifest") + 1] = str(ids)
            scratch_tasks = target / "tasks"
            task = scratch_tasks / first["path"]
            shutil.copytree(ROOT / "evals/tasks" / first["path"], task)
            with (task / first["reference_file"]).open("a") as reference:
                reference.write("\n# changed after verification\n")
            command[command.index("--tasks-dir") + 1] = str(scratch_tasks)
            bad = subprocess.run(command, capture_output=True, text=True, timeout=15)
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn("verified_task_hash_mismatch", bad.stderr)


if __name__ == "__main__":
    unittest.main()
