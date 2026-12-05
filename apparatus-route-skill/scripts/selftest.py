#!/usr/bin/env python3
"""Run local synthetic validation for the Skill; never uses official cases."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Dict, List
from xml.etree import ElementTree as ET


def run(command: List[str]) -> subprocess.CompletedProcess:
    return subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=180)


def require(condition: bool, message: str, checks: List[Dict[str, str]], name: str) -> None:
    checks.append({"check": name, "status": "pass" if condition else "fail", "detail": message})
    if not condition:
        raise AssertionError(f"{name}: {message}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", type=Path, help="Optional directory for retaining actual test artifacts")
    args = parser.parse_args()
    skill_dir = Path(__file__).resolve().parent.parent
    render_script = skill_dir / "scripts" / "render_diagram.py"
    edit_script = skill_dir / "scripts" / "svg_edit.py"
    example = skill_dir / "examples" / "minimal" / "ir.json"
    checks: List[Dict[str, str]] = []

    def execute(work: Path) -> None:
        minimal_out = work / "minimal"
        completed = run([sys.executable, str(render_script), "--ir", str(example), "--out", str(minimal_out), "--strict"])
        require(completed.returncode == 0, completed.stdout + completed.stderr, checks, "minimal_render_exit")
        result = json.loads((minimal_out / "result.json").read_text(encoding="utf-8"))
        require(result["status"] == "complete", json.dumps(result.get("limits", []), ensure_ascii=False), checks, "minimal_status")
        require((minimal_out / "diagram.png").read_bytes()[:8] == b"\x89PNG\r\n\x1a\n", "PNG signature", checks, "real_png")
        require((minimal_out / "diagram.pdf").read_bytes()[:5] == b"%PDF-", "PDF signature", checks, "real_pdf")
        svg_text = (minimal_out / "diagram.svg").read_text(encoding="utf-8")
        require("node-pump-label" in svg_text and "edge-e4-label" in svg_text, "Stable edit IDs", checks, "stable_ids")

        invalid_ir = {
            "schema": "sci-diagram-ir/1", "case_id": "synthetic-selftest-invalid", "title": "Invalid fixture",
            "diagram_type": "process", "metadata": {"source_documents": [], "export": {}}, "legend": [],
            "nodes": [{"id": "a", "label": "Missing source"}],
            "edges": [{"id": "bad", "from": "a", "to": "absent", "kind": "material", "source": "selftest"}],
        }
        invalid_path = work / "invalid.json"
        invalid_path.write_text(json.dumps(invalid_ir), encoding="utf-8")
        invalid_out = work / "invalid"
        completed = run([sys.executable, str(render_script), "--ir", str(invalid_path), "--out", str(invalid_out), "--strict"])
        require(completed.returncode != 0, "Strict mode must fail on missing source and dangling edge", checks, "invalid_exit")
        invalid_result = json.loads((invalid_out / "result.json").read_text(encoding="utf-8"))
        codes = {item["code"] for item in invalid_result["audit"]["errors"]}
        require(invalid_result["status"] == "partial" and {"node_source", "edge_endpoint"}.issubset(codes),
                ",".join(sorted(codes)), checks, "invalid_diagnosis")

        malformed_path = work / "malformed.json"
        malformed_path.write_text("{not valid json", encoding="utf-8")
        malformed_out = work / "malformed"
        completed = run([sys.executable, str(render_script), "--ir", str(malformed_path), "--out", str(malformed_out), "--strict"])
        require(completed.returncode != 0 and (malformed_out / "result.json").is_file(),
                completed.stdout + completed.stderr, checks, "malformed_exit_and_result")
        malformed_result = json.loads((malformed_out / "result.json").read_text(encoding="utf-8"))
        require(malformed_result["status"] == "failed" and malformed_result["deliverables"] == [],
                json.dumps(malformed_result.get("limits", []), ensure_ascii=False), checks, "malformed_failed_status")

        edits_path = work / "edits.json"
        edits_path.write_text(json.dumps([
            {"target": "node-pump-label", "text": "Validated pump", "reason": "selftest", "source": "selftest"},
            {"target": "edge-e1", "set": {"stroke": "#123456"}, "reason": "selftest", "source": "selftest"},
        ]), encoding="utf-8")
        edited_svg = work / "edited.svg"
        edit_report = work / "edit-report.json"
        original_hash = hashlib.sha256((minimal_out / "diagram.svg").read_bytes()).hexdigest()
        completed = run([sys.executable, str(edit_script), "--svg", str(minimal_out / "diagram.svg"),
                         "--edits", str(edits_path), "--out", str(edited_svg), "--report", str(edit_report), "--strict"])
        require(completed.returncode == 0, completed.stdout + completed.stderr, checks, "source_edit_exit")
        root = ET.parse(edited_svg).getroot()
        labels = [element for element in root.iter() if element.get("id") == "node-pump-label"]
        require(len(labels) == 1 and "Validated pump" in "".join(labels[0].itertext()), "Edited label", checks, "source_edit_text")
        unchanged = hashlib.sha256((minimal_out / "diagram.svg").read_bytes()).hexdigest()
        require(original_hash == unchanged, "Original SVG result hash unchanged", checks, "source_immutable")

        unsafe_path = work / "unsafe.json"
        unsafe_path.write_text(json.dumps([{"target": "node-pump", "text": "forbidden", "source": "selftest"}]), encoding="utf-8")
        completed = run([sys.executable, str(edit_script), "--svg", str(minimal_out / "diagram.svg"),
                         "--edits", str(unsafe_path), "--out", str(work / "unsafe.svg"),
                         "--report", str(work / "unsafe-report.json"), "--strict"])
        require(completed.returncode != 0 and "refusing to remove graphical children" in completed.stderr,
                completed.stdout + completed.stderr, checks, "unsafe_edit_rejected")

        completed = run([sys.executable, str(edit_script), "--svg", str(minimal_out / "diagram.svg"),
                         "--edits", str(edits_path), "--out", str(minimal_out / "diagram.svg"),
                         "--report", str(work / "in-place-report.json"), "--strict"])
        require(completed.returncode != 0 and "forbids using the original SVG" in completed.stderr,
                completed.stdout + completed.stderr, checks, "in_place_edit_rejected")
        require(original_hash == hashlib.sha256((minimal_out / "diagram.svg").read_bytes()).hexdigest(),
                "Original SVG hash unchanged after in-place attempt", checks, "in_place_source_immutable")

    try:
        if args.workdir:
            args.workdir.mkdir(parents=True, exist_ok=True)
            execute(args.workdir.resolve())
            report_path = args.workdir.resolve() / "selftest-report.json"
        else:
            with tempfile.TemporaryDirectory(prefix="apparatus-skill-selftest-") as temporary:
                execute(Path(temporary))
            report_path = None
        report = {"schema": "skill-selftest/1", "status": "pass", "checks": checks,
                  "note": "Synthetic fixtures only; no official case, score, or benchmark claim."}
        if report_path:
            report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(report, ensure_ascii=False))
        return 0
    except Exception as exc:
        report = {"schema": "skill-selftest/1", "status": "fail", "error": f"{type(exc).__name__}: {exc}", "checks": checks}
        print(json.dumps(report, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
