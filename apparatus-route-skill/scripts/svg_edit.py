#!/usr/bin/env python3
"""Apply ID-targeted, source-preserving edits to an SVG and record every change."""
from __future__ import annotations

import argparse
import copy
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sys
from typing import Any, Dict, List, Optional
from xml.etree import ElementTree as ET

SVG_NS = "http://www.w3.org/2000/svg"
XLINK_NS = "http://www.w3.org/1999/xlink"
ET.register_namespace("", SVG_NS)
ET.register_namespace("xlink", XLINK_NS)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def digest(path: Path) -> str:
    value = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def load_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8-sig") as handle:
        return json.load(handle)


def find_by_id(root: ET.Element, target: str) -> Optional[ET.Element]:
    for element in root.iter():
        if element.get("id") == target:
            return element
    return None


def parent_map(root: ET.Element) -> Dict[ET.Element, ET.Element]:
    return {child: parent for parent in root.iter() for child in parent}


def local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def set_text(element: ET.Element, value: Any) -> Dict[str, Any]:
    lines = [str(item) for item in value] if isinstance(value, list) else str(value).splitlines()
    old = "".join(element.itertext())
    children = list(element)
    tspans = [child for child in children if local_name(child.tag) == "tspan"]
    if local_name(element.tag) == "text" and tspans:
        for index, tspan in enumerate(tspans):
            tspan.text = lines[index] if index < len(lines) else ""
            for nested in list(tspan):
                tspan.remove(nested)
        if len(lines) > len(tspans) and tspans:
            template = tspans[-1]
            for line in lines[len(tspans):]:
                new = copy.deepcopy(template)
                new.text = line
                try:
                    font_size = float(element.get("font-size", "16"))
                except ValueError:
                    font_size = 16.0
                new.set("dy", str(font_size * 1.28))
                element.append(new)
    else:
        for child in children:
            element.remove(child)
        element.text = "\n".join(lines)
    return {"old_text": old, "new_text": "\n".join(lines)}


def apply_edit(root: ET.Element, edit: Dict[str, Any]) -> Dict[str, Any]:
    target = str(edit.get("target", ""))
    record: Dict[str, Any] = {
        "target": target,
        "reason": edit.get("reason", ""),
        "source": edit.get("source", {}),
        "recorded_at": utc_now(),
    }
    element = find_by_id(root, target)
    if element is None:
        record.update({"status": "missing", "message": "No element with this ID exists."})
        return record
    if not target:
        record.update({"status": "invalid", "message": "Edit target must be a non-empty element ID."})
        return record
    changes: Dict[str, Any] = {}
    if edit.get("delete"):
        parents = parent_map(root)
        parent = parents.get(element)
        if parent is None:
            record.update({"status": "invalid", "message": "Cannot delete the SVG root."})
            return record
        parent.remove(element)
        changes["deleted"] = True
    else:
        attributes = edit.get("set", {})
        if attributes:
            if not isinstance(attributes, dict):
                raise ValueError(f"Edit {target}: 'set' must be an object.")
            attribute_changes = {}
            for key, value in attributes.items():
                if key in {"id", "data-element-id"}:
                    raise ValueError(f"Edit {target}: changing {key} is forbidden because it breaks evidence references.")
                old = element.get(key)
                if value is None:
                    if key in element.attrib:
                        del element.attrib[key]
                else:
                    element.set(key, str(value))
                attribute_changes[key] = {"old": old, "new": element.get(key)}
            changes["attributes"] = attribute_changes
        if "text" in edit:
            if local_name(element.tag) not in {"text", "tspan"}:
                raise ValueError(f"Edit {target}: text edits require a <text> or <tspan> target; refusing to remove graphical children.")
            changes["text"] = set_text(element, edit["text"])
        move = edit.get("move")
        if move is not None:
            if not isinstance(move, dict):
                raise ValueError(f"Edit {target}: move must contain numeric dx/dy.")
            dx, dy = float(move.get("dx", 0)), float(move.get("dy", 0))
            old_transform = element.get("transform", "")
            addition = f"translate({dx:g} {dy:g})"
            element.set("transform", (old_transform + " " + addition).strip())
            changes["move"] = {"dx": dx, "dy": dy, "old_transform": old_transform, "new_transform": element.get("transform")}
    record.update({"status": "changed", "changes": changes})
    return record


def assemble_result(args: argparse.Namespace, case: Dict[str, Any], edits_document: Any,
                    report: Dict[str, Any], render_report: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    from render_diagram import contract_seed, file_record

    contract = contract_seed(case.get("output_contract"))
    png_name = args.out.with_suffix(".png").name
    pdf_name = args.out.with_suffix(".pdf").name
    for key, value in list(contract.items()):
        if value not in (None, ""):
            continue
        normalized = "".join(char for char in key.lower() if char.isalnum())
        if "png" in normalized:
            contract[key] = png_name if render_report and render_report["png"]["valid_signature"] else None
        elif "pdf" in normalized:
            contract[key] = pdf_name if render_report and render_report["pdf"]["valid_signature"] else None
        elif "svg" in normalized or normalized in {"editablesource", "sourcefile", "editablediagram"}:
            contract[key] = args.out.name
        elif any(token in normalized for token in ("evidencemap", "sourcemap", "provenancemap", "sourcetrace", "changerecord")):
            contract[key] = args.report.name
    case_id = case.get("case_id") or case.get("id")
    if not case_id and isinstance(edits_document, dict):
        case_id = edits_document.get("case_id")
    deliverables = [file_record(args.out, "edited_editable_source"), file_record(args.report, "source_edit_record")]
    for path, role in ((args.out.with_suffix(".png"), "rendered_png"), (args.out.with_suffix(".pdf"), "rendered_pdf")):
        if path.is_file() and path.stat().st_size > 0:
            deliverables.append(file_record(path, role))
    failures = [record for record in report["records"] if record["status"] != "changed"]
    unresolved = [key for key in contract if contract.get(key) in (None, "")]
    limits = [f"Edit target {record['target']}: {record.get('message', record['status'])}" for record in failures]
    if not case_id:
        limits.append("case_id was not present in case.json or the edits document.")
    if render_report is None:
        limits.append("PNG/PDF previews were not requested; the runtime contract requires them for final delivery.")
    elif render_report["status"] != "complete":
        limits.append("One or both real previews failed; inspect the sibling render report.")
    if unresolved:
        limits.append("Output-contract fields require case-specific Agent completion: " + ", ".join(unresolved))
    status = "complete" if not limits else "partial"
    result: Dict[str, Any] = dict(contract)
    result.update({
        "schema": "apparatus-route-result/1",
        "case_id": case_id,
        "status": status,
        "generated_at": utc_now(),
        "main_result": {"edited_source": args.out.name, "original_source_sha256": report["source"]["sha256"],
                        "edited_source_sha256": report["output"]["sha256"],
                        "png_preview": png_name if render_report and render_report["png"]["valid_signature"] else None,
                        "pdf_preview": pdf_name if render_report and render_report["pdf"]["valid_signature"] else None},
        "deliverables": deliverables,
        "sources": [record.get("source", {}) for record in report["records"]],
        "uncertainties": [record for record in report["records"]
                          if record.get("changes", {}).get("attributes", {}).get("data-uncertainty", {}).get("new", "confirmed") != "confirmed"],
        "changes": report["records"],
        "render_checks": render_report or {"status": "not_requested"},
        "limits": limits,
        "output_contract_fields": list(contract.keys()),
        "output_contract_unresolved": unresolved,
    })
    result_path = args.out.parent / "result.json"
    result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--svg", type=Path, required=True, help="Existing editable SVG; never modified in place")
    parser.add_argument("--edits", type=Path, required=True, help="JSON list of ID-targeted edits")
    parser.add_argument("--out", type=Path, required=True, help="Output edited SVG")
    parser.add_argument("--report", type=Path, required=True, help="Output edit report JSON")
    parser.add_argument("--case", type=Path, help="Original case.json; enables result.json assembly")
    parser.add_argument("--previews", action="store_true", help="Render real PNG/PDF previews beside the edited SVG")
    parser.add_argument("--png-width", type=int, default=0, help="Preview width in pixels; default 1.5x SVG width")
    parser.add_argument("--strict", action="store_true", help="Return nonzero if edits or required outputs are incomplete")
    args = parser.parse_args()
    try:
        source_resolved = args.svg.resolve()
        if args.out.resolve() == source_resolved or args.report.resolve() == source_resolved:
            raise ValueError("Source-preserving edit forbids using the original SVG as --out or --report.")
        edits_document = load_json(args.edits)
        edits = edits_document.get("edits") if isinstance(edits_document, dict) else edits_document
        if not isinstance(edits, list):
            raise ValueError("Edits file must be a JSON list or an object containing an 'edits' list.")
        tree = ET.parse(args.svg)
        root = tree.getroot()
        records: List[Dict[str, Any]] = [apply_edit(root, edit) for edit in edits]
        args.out.parent.mkdir(parents=True, exist_ok=True)
        tree.write(args.out, encoding="utf-8", xml_declaration=True, short_empty_elements=True)
        failures = [record for record in records if record["status"] != "changed"]
        report = {
            "schema": "svg-edit-report/1",
            "generated_at": utc_now(),
            "status": "complete" if not failures else "partial",
            "source": {"path": str(args.svg), "sha256": digest(args.svg)},
            "output": {"path": str(args.out), "sha256": digest(args.out), "bytes": args.out.stat().st_size},
            "requested_edits": len(records),
            "applied_edits": len(records) - len(failures),
            "records": records,
            "note": "The source file is read-only. Review the output and edit records before rendering final previews.",
        }
        render_report = None
        if args.previews:
            from render_diagram import export_previews, svg_size, write_json
            svg_width, _svg_height = svg_size(args.out)
            png_width = args.png_width or max(1200, int(svg_width * 1.5))
            render_report = export_previews(args.out, args.out.with_suffix(".png"), args.out.with_suffix(".pdf"), png_width)
            write_json(args.out.with_suffix(".render.json"), render_report)
            report["render_checks"] = render_report
            if render_report["status"] != "complete":
                report["status"] = "partial"
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        result = None
        if args.case:
            case = load_json(args.case)
            if not isinstance(case, dict):
                raise ValueError("case.json root must be an object.")
            result = assemble_result(args, case, edits_document, report, render_report)
        status = result["status"] if result else report["status"]
        print(json.dumps({"status": status, "applied": report["applied_edits"],
                          "requested": report["requested_edits"], "output": str(args.out),
                          "png": bool(render_report and render_report["png"]["valid_signature"]),
                          "pdf": bool(render_report and render_report["pdf"]["valid_signature"])}, ensure_ascii=False))
        return 2 if args.strict and status != "complete" else 0
    except Exception as exc:
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
