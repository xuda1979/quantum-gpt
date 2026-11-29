#!/usr/bin/env python3
"""Check the selected SAPO tasks against the repair worker's source contract."""
from __future__ import annotations

import argparse
import ast
import hashlib
import importlib.util
import json
import re
import sys
from pathlib import Path

from fv_gspo_repair_stage import DEFAULT_REFERENCE_JSONL, load_reference_correction


def check_sources(
    benchmark: Path, tasks_dir: Path, verified_manifest: Path | None = None,
    check_runtime: bool = False,
) -> int:
    lines = benchmark.read_text(encoding="utf-8").splitlines()
    ids = {line.strip() for line in lines if line.strip() and not line.lstrip().startswith("#")}
    if not ids or any(not re.fullmatch(r"[\w-]+", task_id) for task_id in ids):
        raise ValueError("benchmark must contain valid task IDs")

    tasks_dir = tasks_dir.resolve()
    entries = None
    pins = [line.partition("=")[2].strip() for line in lines
            if line.startswith("# verified_task_manifest_sha256=")]
    if pins and verified_manifest is None:
        raise ValueError("benchmark requires its pinned verified task manifest")
    if verified_manifest is not None:
        from training.task_admission import read_manifest, verify_task_integrity

        if pins and pins != [hashlib.sha256(verified_manifest.read_bytes()).hexdigest()]:
            raise ValueError("verified task manifest digest does not match benchmark pin")
        entries = read_manifest(verified_manifest)
    imports = set()
    for task_id in sorted(ids):
        if entries is not None:
            if task_id not in entries:
                raise ValueError(f"{task_id}: absent from verified task manifest")
            entry = entries[task_id]
            task_dir = (tasks_dir / entry["path"]).resolve()
            if not task_dir.is_relative_to(tasks_dir):
                raise ValueError(f"{task_id}: task path escapes task directory")
        else:
            matches = list(tasks_dir.glob(f"*/{task_id}/task.json"))
            if len(matches) != 1:
                raise ValueError(f"{task_id}: task missing or ambiguous under {tasks_dir}")
            task_dir = matches[0].parent
        meta = json.loads((task_dir / "task.json").read_text(encoding="utf-8"))
        if not isinstance(meta, dict) or meta.get("id", task_dir.name) != task_id:
            raise ValueError(f"{task_id}: task identity mismatch")
        tests = task_dir / "tests.py"
        if not tests.is_file():
            raise ValueError(f"{task_id}: missing tests.py")
        if entries is not None:
            verify_task_integrity({"task_dir": task_dir, "meta": meta}, entry, tasks_dir)
            if meta.get("candidate_file") != entry.get("reference_file"):
                raise ValueError(f"{task_id}: repair source differs from the admitted reference")
        code = load_reference_correction(task_dir, meta, DEFAULT_REFERENCE_JSONL)
        if not code:
            raise ValueError(f"{task_id}: repair worker has no usable correction source")
        compile(code, f"{task_id}/reference", "exec")
        if check_runtime:
            for body in (code, tests.read_text(encoding="utf-8")):
                for node in ast.walk(ast.parse(body)):
                    if isinstance(node, ast.Import):
                        imports.update(alias.name.split(".")[0] for alias in node.names)
                    elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                        imports.add(node.module.split(".")[0])
    missing = sorted(name for name in imports if importlib.util.find_spec(name) is None)
    if missing:
        raise ValueError("trainer dependencies missing: " + ", ".join(missing))
    return len(ids)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True, help="Training task ID list")
    parser.add_argument("--tasks-dir", type=Path, required=True)
    parser.add_argument("--verified-task-manifest", type=Path)
    parser.add_argument("--check-runtime", action="store_true")
    args = parser.parse_args()
    try:
        count = check_sources(args.manifest, args.tasks_dir, args.verified_task_manifest, args.check_runtime)
    except (KeyError, OSError, SyntaxError, TypeError, ValueError) as exc:
        print(f"repair preflight failed: {exc}", file=sys.stderr)
        return 1
    print(f"verified repair sources for {count} tasks")
    return 0


if __name__ == "__main__":
    sys.exit(main())
