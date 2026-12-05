#!/usr/bin/env python3
"""Render source-bound scientific diagram IR into an editable SVG plus real PNG/PDF previews.

Standard library handles validation, layered layout, collision-aware routing,
SVG emission, evidence mapping and result assembly. PNG/PDF previews use an
actual local backend (CairoSVG, svglib/reportlab, rsvg-convert, Inkscape or a
Chromium-family browser); when none succeeds the SVG and honest reports remain.
"""
from __future__ import annotations

import argparse
import copy
import csv
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape, quoteattr

IR_SCHEMA = "sci-diagram-ir/1"
RESULT_SCHEMA = "apparatus-route-result/1"
DEFAULT_FONT = "Noto Sans CJK SC, Source Han Sans SC, Microsoft YaHei, PingFang SC, SimHei, Arial Unicode MS, Arial, sans-serif"
COLORS = {
    "material": "#1d4ed8", "energy": "#dc2626", "information": "#047857",
    "sequence": "#334155", "dependency": "#7c3aed", "control": "#c2410c",
    "recycle": "#047857", "waste": "#b45309", "default": "#334155",
}
SHAPES = {
    "process", "vessel", "tank", "reactor", "pump", "valve", "sensor",
    "instrument", "heat_exchanger", "filter", "separator", "column",
    "decision", "note", "group_label", "default",
}
GLYPH_SHAPES = {"pump", "valve", "sensor", "instrument", "decision", "heat_exchanger", "filter", "separator"}
POINT = Tuple[float, float]


# --------------------------------------------------------------------------- utilities


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def load_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8-sig") as handle:
        return json.load(handle)


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def file_record(path: Path, role: str) -> Dict[str, Any]:
    return {"role": role, "path": path.name, "bytes": path.stat().st_size, "sha256": sha256(path)}


def as_source(source: Any) -> Dict[str, Any]:
    if isinstance(source, dict):
        return source
    if isinstance(source, list):
        return {"sources": source}
    if source:
        return {"locator": str(source)}
    return {}


def uncertainty_of(item: Dict[str, Any]) -> Dict[str, Any]:
    value = item.get("uncertainty", {})
    if isinstance(value, str):
        return {"status": value, "note": ""}
    return value if isinstance(value, dict) else {}


def text_units(text: Any) -> float:
    units = 0.0
    for char in str(text):
        if char == "\t":
            units += 2.0
        elif ord(char) >= 0x2E80:
            units += 1.0
        elif char.isupper():
            units += 0.68
        elif char in "ilj.,:;'()[]|!":
            units += 0.34
        else:
            units += 0.55
    return units


def wrap_text(text: Any, max_units: float, limit: int = 6) -> List[str]:
    raw_lines = str(text if text is not None else "").splitlines() or [""]
    result: List[str] = []
    for raw in raw_lines:
        if not raw:
            result.append("")
            continue
        current = ""
        for char in raw:
            candidate = current + char
            if current and text_units(candidate) > max_units:
                split_at = current.rfind(" ")
                if split_at >= max(2, int(len(current) * 0.5)):
                    result.append(current[:split_at].rstrip())
                    current = current[split_at + 1:] + char
                else:
                    result.append(current.rstrip())
                    current = char
            else:
                current = candidate
        result.append(current.strip())
    if len(result) > limit:  # guard against pathological inputs blowing up node height
        kept = result[:limit]
        kept[-1] = kept[-1][:max(1, len(kept[-1]) - 1)] + "…"
        result = kept
    return result or [""]


def annotation_lines(node: Dict[str, Any], max_units: float) -> List[str]:
    lines: List[str] = []
    for annotation in node.get("annotations", []):
        key = annotation.get("key", "")
        value = annotation.get("value", "")
        unit = annotation.get("unit", "")
        core = f"{key}: {value}" if key else str(value)
        text = f"{core} {unit}".strip()
        if annotation.get("status") not in (None, "", "confirmed"):
            text = f"{text} [{annotation['status']}]"
        lines.extend(wrap_text(text, max_units, limit=3))
    return lines


# --------------------------------------------------------------------------- layout


def node_geometry(node: Dict[str, Any]) -> Tuple[float, float]:
    w = max([150.0] + [text_units(line) * 17 + 40 for line in wrap_text(node.get("label", node.get("id", "")), 22, limit=3)])
    w = min(max(w, 150.0), 340.0)
    label_lines = wrap_text(node.get("label", node.get("id", "")), max(4.0, (w - 28) / 17), limit=3)
    ann_lines = annotation_lines(node, max(6.0, (w - 26) / 12))
    band = 56 if node.get("shape") in GLYPH_SHAPES else 0
    height = band + 30 + 22 * len(label_lines) + 16 * len(ann_lines)
    if node.get("shape") in {"vessel", "tank", "column", "reactor"}:
        height += 16
    return round(min(w, 340.0), 2), round(max(height, 86.0), 2)


def longest_path_depth(nodes: List[Dict[str, Any]], edges: List[Dict[str, Any]]) -> Tuple[Dict[str, int], List[str]]:
    """Assign left-to-right column depth and identify cycle-closing (back) edges."""
    ids = [node["id"] for node in nodes]
    adjacency: Dict[str, List[Tuple[str, str]]] = {node_id: [] for node_id in ids}
    indegree: Dict[str, int] = {node_id: 0 for node_id in ids}
    back_edges: List[str] = []
    valid = [edge for edge in edges if edge.get("from") in adjacency and edge.get("to") in adjacency]
    for edge in valid:
        if edge.get("from") != edge.get("to"):
            adjacency[edge["from"]].append((edge["to"], str(edge.get("id", ""))))

    # Iterative DFS from free sources then remaining nodes, classifying back edges.
    for start in [node_id for node_id in ids if not any(edge.get("to") == node_id for edge in valid)] + ids:
        if start in _VISITED_HOLDER:
            continue
        stack: List[Tuple[str, int]] = [(start, 0)]
        on_path: List[str] = []
        while stack:
            current, index = stack.pop()
            if index == 0:
                if current in _VISITED_HOLDER and current not in on_path:
                    continue
                _VISITED_HOLDER.add(current)
                on_path.append(current)
            neighbours = adjacency[current]
            if index < len(neighbours):
                stack.append((current, index + 1))
                target, edge_id = neighbours[index]
                if target in on_path:
                    back_edges.append(edge_id)
                elif target not in _VISITED_HOLDER:
                    stack.append((target, 0))
            else:
                if on_path and on_path[-1] == current:
                    on_path.pop()

    _VISITED_HOLDER.clear()
    forward = [edge for edge in valid if edge.get("id") not in back_edges and edge.get("from") != edge.get("to")]
    adjacency = {node_id: [] for node_id in ids}
    indegree = {node_id: 0 for node_id in ids}
    for edge in forward:
        adjacency[edge["from"]].append(edge["to"])
        indegree[edge["to"]] += 1
    depth = {node_id: 0 for node_id in ids}
    queue = [node_id for node_id in ids if indegree[node_id] == 0]
    order: List[str] = []
    while queue:
        current = queue.pop(0)
        order.append(current)
        for target in adjacency[current]:
            depth[target] = max(depth[target], depth[current] + 1)
            indegree[target] -= 1
            if indegree[target] == 0:
                queue.append(target)
    remaining = [node_id for node_id in ids if node_id not in order]
    if remaining:  # defensive: residual cycle members form their own columns
        base = max(depth.values(), default=0) + 1
        for offset, node_id in enumerate(remaining):
            depth[node_id] = base + offset
    return depth, back_edges


_VISITED_HOLDER: set = set()


def layout_ir(ir: Dict[str, Any]) -> List[str]:
    adjustments: List[str] = []
    canvas = ir.setdefault("canvas", {})
    canvas.setdefault("width", 1400)
    canvas.setdefault("height", 850)
    canvas.setdefault("margin", 64)
    canvas.setdefault("safe_margin", 24)
    canvas.setdefault("background", "#ffffff")
    metadata = ir.setdefault("metadata", {})
    metadata.setdefault("font_family", DEFAULT_FONT)
    export = metadata.setdefault("export", {})
    export.setdefault("png_width", max(1600, int(canvas["width"] * 1.5)))
    ir.setdefault("nodes", [])
    ir.setdefault("edges", [])
    ir.setdefault("legend", [])
    nodes = ir["nodes"]
    if not nodes:
        return adjustments

    for index, node in enumerate(nodes):
        node.setdefault("id", f"node-{index + 1}")
        node.setdefault("shape", "process")
        auto_w, auto_h = node_geometry(node)
        if "w" not in node:
            node["w"] = auto_w
        if "h" not in node:
            node["h"] = auto_h

    depth, back_edges = longest_path_depth(nodes, ir["edges"])
    for node in nodes:
        node.setdefault("_depth", depth.get(node["id"], 0))

    stage_for: Dict[str, int] = {}
    for stage_index, stage in enumerate(ir.get("stages", [])):
        for node_id in stage.get("node_ids", []):
            stage_for[node_id] = stage_index
    if stage_for:
        for node in nodes:
            if node["id"] in stage_for:
                node["_depth"] = stage_for[node["id"]]

    span_jump = sum(1 for edge in ir["edges"]
                    if edge.get("from") in depth and edge.get("to") in depth
                    and depth[edge["to"]] - depth[edge["from"]] >= 2 and edge["id"] not in back_edges)
    bypass = len(back_edges) + span_jump + sum(1 for edge in ir["edges"] if edge.get("from") == edge.get("to"))
    band_height = 46 + 32 * max(0, bypass)

    columns: Dict[int, List[Dict[str, Any]]] = {}
    for node in nodes:
        columns.setdefault(int(node["_depth"]), []).append(node)
    margin = float(canvas["margin"])
    y_start = margin + 84 + band_height
    has_explicit = any("x" in node or "y" in node for node in nodes)
    ir["_preserve_positions"] = has_explicit
    if not has_explicit:
        x = margin
        for column_index in sorted(columns):
            column = columns[column_index]
            column_width = max(float(node["w"]) for node in column)
            y = y_start
            for node in column:
                node["x"] = round(x + (column_width - float(node["w"])) / 2, 2)
                node["y"] = round(y, 2)
                y += float(node["h"]) + 44
            x += column_width + 168
        adjustments.append(
            f"Layered layout placed {len(nodes)} node(s) into {len(columns)} column(s); "
            f"{len(back_edges)} cycle-closing edge(s) routed through a reserved channel band.")
    else:
        missing = [node for node in nodes if "x" not in node or "y" not in node]
        positioned = [node for node in nodes if "x" in node and "y" in node]
        next_x = max([margin] + [float(node["x"]) + float(node["w"]) + 168 for node in positioned])
        y = y_start
        for node in missing:
            node["x"] = round(next_x, 2)
            node["y"] = round(y, 2)
            y += float(node["h"]) + 44
        adjustments.append(
            f"Preserved {len(positioned)} explicitly positioned node(s); auto-placed {len(missing)} remaining node(s) to their right.")
    for node in nodes:
        node.pop("_depth", None)

    right = max(float(node["x"]) + float(node["w"]) for node in nodes) + margin
    bottom = max(float(node["y"]) + float(node["h"]) for node in nodes) + margin + band_height + 40
    if ir.get("chart"):
        bottom += 460
    if float(canvas["width"]) < right:
        canvas["width"] = int(math.ceil(right / 20.0) * 20)
        adjustments.append("Canvas width expanded to prevent node clipping.")
    if float(canvas["height"]) < bottom:
        canvas["height"] = int(math.ceil(bottom / 20.0) * 20)
        adjustments.append("Canvas height expanded to prevent node clipping.")
    return adjustments


# --------------------------------------------------------------------------- routing


def bbox(node: Dict[str, Any], inflate: float = 6.0) -> Tuple[float, float, float, float]:
    x, y, w, h = (float(node[key]) for key in ("x", "y", "w", "h"))
    return x - inflate, y - inflate, x + w + inflate, y + h + inflate


def segment_hits(points: Sequence[POINT], obstacles: List[Tuple[Tuple[float, float, float, float], str]]) -> List[str]:
    hits: List[str] = []
    for (x0, y0), (x1, y1) in zip(points, points[1:]):
        lo_x, hi_x = min(x0, x1), max(x0, x1)
        lo_y, hi_y = min(y0, y1), max(y0, y1)
        if abs(x1 - x0) < 0.5:  # vertical
            lo_x, hi_x = x0 - 0.5, x0 + 0.5
        if abs(y1 - y0) < 0.5:  # horizontal
            lo_y, hi_y = y0 - 0.5, y0 + 0.5
        for (bx0, by0, bx1, by1), name in obstacles:
            if lo_x <= bx1 and hi_x >= bx0 and lo_y <= by1 and hi_y >= by0:
                if name not in hits:
                    hits.append(name)
    return hits


def dedupe(points: Sequence[POINT]) -> List[POINT]:
    result: List[POINT] = []
    for point in points:
        if not result or (abs(point[0] - result[-1][0]) > 0.5 or abs(point[1] - result[-1][1]) > 0.5):
            result.append((round(point[0], 2), round(point[1], 2)))
    return result


def glyph_metrics(node: Dict[str, Any]) -> Tuple[float, float, float]:
    x, y, w = float(node["x"]), float(node["y"]), float(node["w"])
    radius = 24.0 if node.get("shape") in {"decision", "heat_exchanger", "filter", "separator"} else (20.0 if node.get("shape") == "valve" else 19.0)
    return x + w / 2, y + 30.0, radius


def shape_interval(node: Dict[str, Any]) -> Tuple[float, float]:
    if node.get("shape") in GLYPH_SHAPES:
        _cx, cy, radius = glyph_metrics(node)
        return cy - radius + 2, cy + radius - 2
    y, h = float(node["y"]), float(node["h"])
    return y + 8, y + h - 8


def side_point(node: Dict[str, Any], side: str, y: float) -> POINT:
    if node.get("shape") in GLYPH_SHAPES:
        cx, cy, radius = glyph_metrics(node)
        dy = max(-radius, min(radius, y - cy))
        if node.get("shape") in {"pump", "sensor", "instrument"}:
            dx = math.sqrt(max(0.0, radius * radius - dy * dy))
        elif node.get("shape") == "heat_exchanger":
            dx = 50.0
        elif node.get("shape") in {"filter", "separator"}:
            dx = max(12.0, 35.0 * (1 - 0.45 * abs(dy) / radius))
        else:  # valve/diamond: width tapers towards the tips
            dx = max(3.0, radius * (1 - abs(dy) / radius))
        return (cx - dx if side == "left" else cx + dx, cy + dy)
    x, height, width = float(node["x"]), float(node["h"]), float(node["w"])
    top, bottom = shape_interval(node)
    py = max(top, min(bottom, y))
    return (x if side == "left" else x + width, py)


def vertical_point(node: Dict[str, Any], which: str) -> POINT:
    if node.get("shape") in GLYPH_SHAPES:
        cx, cy, radius = glyph_metrics(node)
        return (cx, cy - radius) if which == "top" else (cx, cy + radius)
    x, y, w, h = (float(node[key]) for key in ("x", "y", "w", "h"))
    return (x + w / 2, y if which == "top" else y + h)


def node_ports(nodes: List[Dict[str, Any]]) -> Dict[str, Dict[str, POINT]]:
    ports: Dict[str, Dict[str, POINT]] = {}
    for node in nodes:
        center_y = sum(shape_interval(node)) / 2
        ports[node["id"]] = {
            "left": side_point(node, "left", center_y), "right": side_point(node, "right", center_y),
            "top": vertical_point(node, "top"), "bottom": vertical_point(node, "bottom"),
        }
    return ports


def route_edges(ir: Dict[str, Any]) -> Tuple[Dict[str, Dict[str, Any]], List[Dict[str, str]]]:
    nodes = ir.get("nodes", [])
    edges = ir.get("edges", [])
    warnings: List[Dict[str, str]] = []
    if not nodes:
        return {}, warnings
    node_by_id = {node["id"]: node for node in nodes}
    ports = node_ports(nodes)
    depth, back_edges = longest_path_depth(nodes, edges)
    obstacles = [(bbox(node), node["id"]) for node in nodes]
    top_of_nodes = min(float(node["y"]) for node in nodes)
    bottom_of_nodes = max(float(node["y"]) + float(node["h"]) for node in nodes)
    lane_index = 0
    plan: Dict[str, Dict[str, Any]] = {}

    def lane_y(index: int) -> float:
        # Clear both node glyphs and the stage/group title band above them.
        return top_of_nodes - 66 - 32 * index

    def lane_below_y(index: int) -> float:
        return bottom_of_nodes + 40 + 32 * index

    ordered = sorted(edges, key=lambda edge: (edge.get("id") not in back_edges, edge.get("id")))
    for edge in ordered:
        edge_id = str(edge.get("id", ""))
        source, target = edge.get("from"), edge.get("to")
        if source not in node_by_id or target not in node_by_id:
            continue
        s_node, t_node = node_by_id[source], node_by_id[target]
        forward = depth.get(source, 0) <= depth.get(target, 0) and edge_id not in back_edges
        candidates: List[Tuple[str, List[POINT], Optional[str], Optional[str]]] = []
        label_kind = "channel"

        supplied = edge.get("points")
        if supplied:
            try:
                intermediate = [(float(point[0]), float(point[1])) for point in supplied]
                sport = edge.get("source_port") if edge.get("source_port") in ports[source] else "right"
                tport = edge.get("target_port") if edge.get("target_port") in ports[target] else "left"
                points = dedupe([ports[source][sport]] + intermediate + [ports[target][tport]])
                hits = segment_hits(points, [entry for entry in obstacles if entry[1] not in (source, target)])
                if hits:
                    warnings.append({"code": "edge_crossing",
                                     "message": f"Explicit edge {edge_id} crosses node(s) {', '.join(hits)}; revise its points or ports."})
                plan[edge_id] = {"points": points, "label": points[len(points) // 2], "strategy": "explicit-points", "hits": hits}
            except (TypeError, ValueError, IndexError) as exc:
                warnings.append({"code": "edge_points", "message": f"Edge {edge_id} has invalid explicit points: {exc}"})
            continue

        forced_sport = edge.get("source_port") if edge.get("source_port") in ports[source] else None
        forced_tport = edge.get("target_port") if edge.get("target_port") in ports[target] else None
        if forced_sport or forced_tport:
            start = ports[source][forced_sport or "right"]
            end = ports[target][forced_tport or "left"]
            middle_x = (start[0] + end[0]) / 2
            middle_y = (start[1] + end[1]) / 2
            candidates.append(("explicit-ports", [start, end], None, None))
            candidates.append(("explicit-ports-elbow", [start, (middle_x, start[1]), (middle_x, end[1]), end], None, None))
            candidates.append(("explicit-ports-elbow-y", [start, (start[0], middle_y), (end[0], middle_y), end], None, None))
        elif source == target:  # self loop through the channel band
            y = lane_y(lane_index)
            lane_index += 1
            sp = ports[source]["top"]
            candidates.append(("loop", [sp, (sp[0], y), (sp[0] + 96, y), (sp[0] + 96, sp[1])], "top", "top"))
        elif forward:
            source_cx = float(s_node["x"]) + float(s_node["w"]) / 2
            target_cx = float(t_node["x"]) + float(t_node["w"]) / 2
            if abs(source_cx - target_cx) < 4:
                if ports[target]["top"][1] >= ports[source]["bottom"][1]:
                    candidates.append(("straight-vertical", [ports[source]["bottom"], ports[target]["top"]], None, None))
                else:
                    candidates.append(("straight-vertical", [ports[source]["top"], ports[target]["bottom"]], None, None))
            s_lo, s_hi = shape_interval(s_node)
            t_lo, t_hi = shape_interval(t_node)
            overlap_lo, overlap_hi = max(s_lo, t_lo), min(s_hi, t_hi)
            if overlap_lo <= overlap_hi:
                line_y = (overlap_lo + overlap_hi) / 2
                sr = side_point(s_node, "right", line_y)
                tl = side_point(t_node, "left", line_y)
                candidates.append(("straight", [sr, tl], None, None))
            else:
                sr, tl = ports[source]["right"], ports[target]["left"]
            gap_x = (sr[0] + tl[0]) / 2
            candidates.append(("elbow", [sr, (gap_x, sr[1]), (gap_x, tl[1]), tl], None, None))
            sl, tr = ports[source]["left"], ports[target]["right"]
            candidates.append(("elbow-left", [sl, tr], None, None))
            sb, tt = ports[source]["bottom"], ports[target]["top"]
            if abs(sr[1] - tl[1]) > 2:  # different rows: route vertically between columns
                candidates.append(("vertical", [sb, (sb[0], tt[1] - 28), (tt[0], tt[1] - 28), tt], None, None))
            y = lane_y(lane_index)
            candidates.append(("channel", [ports[source]["top"], (ports[source]["top"][0], y),
                                           (ports[target]["top"][0], y), ports[target]["top"]], "top", "top"))
            side_offset = 46 + 28 * lane_index
            candidates.append(("channel-side", [ports[source]["right"], (ports[source]["right"][0] + side_offset, ports[source]["right"][1]),
                                                (ports[source]["right"][0] + side_offset, y), (ports[target]["left"][0] - side_offset, y),
                                                (ports[target]["left"][0] - side_offset, ports[target]["left"][1]), ports[target]["left"]],
                               "right", "left"))
        else:  # cycle-closing edge: always use the reserved channel above the row
            y = lane_y(lane_index)
            lane_index += 1
            label_kind = "cycle-channel"
            candidates.append(("channel", [ports[source]["top"], (ports[source]["top"][0], y),
                                           (ports[target]["top"][0], y), ports[target]["top"]], "top", "top"))
            side_offset = 46 + 28 * lane_index
            candidates.append(("channel-side", [ports[source]["right"], (ports[source]["right"][0] + side_offset, ports[source]["right"][1]),
                                                (ports[source]["right"][0] + side_offset, y), (ports[target]["right"][0] + side_offset, y),
                                                (ports[target]["right"][0] + side_offset, ports[target]["right"][1]), ports[target]["right"]],
                               "right", "right"))
            y = lane_below_y(lane_index)
            lane_index += 1
            candidates.append(("below-channel", [ports[source]["bottom"], (ports[source]["bottom"][0], y),
                                                 (ports[target]["bottom"][0], y), ports[target]["bottom"]], "bottom", "bottom"))

        chosen: Optional[Tuple[str, List[POINT], Optional[str], Optional[str], List[str]]] = None
        for name, raw_points, sport, tport in candidates:
            start = ports[source][sport] if sport and sport in ports[source] else raw_points[0]
            end = ports[target][tport] if tport and tport in ports[target] else raw_points[-1]
            points = dedupe([start] + raw_points[1:-1] + [end])
            if len(points) < 2:
                continue
            hits = segment_hits(points, [entry for entry in obstacles if entry[1] not in (source, target)])
            if not hits:
                chosen = (name, points, sport, tport, hits)
                break
            if chosen is None:
                chosen = (name, points, sport, tport, hits)
        if chosen is None:
            warnings.append({"code": "edge_unroutable", "message": f"Edge {edge_id} could not be routed between {source} and {target}."})
            continue
        name, points, _sport, _tport, hits = chosen
        if forward and name in {"channel", "channel-side"}:
            lane_index += 1
        if hits:
            warnings.append({"code": "edge_crossing",
                             "message": f"Edge {edge_id} crosses node(s) {', '.join(hits)}; adjust coordinates or ports in the IR for a cleaner layout."})
        longest = max(zip(points, points[1:]), key=lambda pair: abs(pair[1][0] - pair[0][0]) + abs(pair[1][1] - pair[0][1]))
        label_xy = ((longest[0][0] + longest[1][0]) / 2, (longest[0][1] + longest[1][1]) / 2)
        if label_kind == "channel" or name.startswith("channel") or name == "loop":
            label_xy = (label_xy[0], label_xy[1] - 12)
        plan[edge_id] = {"points": points, "label": label_xy, "strategy": name, "hits": hits}

    # Keep the channel band inside the canvas.
    if lane_index and not ir.get("_preserve_positions"):
        canvas = ir["canvas"]
        needed_top = lane_y(lane_index - 1)
        if needed_top < 24:
            shift = 24 - needed_top
            for node in nodes:
                node["y"] = round(float(node["y"]) + shift, 2)
            canvas["height"] = int(math.ceil((float(canvas["height"]) + shift) / 20.0) * 20)
            warnings.append({"code": "layout_shift", "message": f"Diagram shifted down {shift:.0f} units so every channel stayed inside the canvas."})
    return plan, warnings


# --------------------------------------------------------------------------- validation


def validate_ir(ir: Dict[str, Any], route_warnings: Optional[List[Dict[str, str]]] = None) -> Dict[str, Any]:
    errors: List[Dict[str, str]] = []
    warnings: List[Dict[str, str]] = list(route_warnings or [])

    def error(code: str, message: str) -> None:
        errors.append({"code": code, "message": message})

    def warning(code: str, message: str) -> None:
        warnings.append({"code": code, "message": message})

    if ir.get("schema") != IR_SCHEMA:
        error("schema", f"Expected {IR_SCHEMA}.")
    if not ir.get("case_id"):
        error("case_id", "case_id is required.")
    if ir.get("diagram_type") not in {"apparatus", "process", "route", "chart", "mixed"}:
        error("diagram_type", "Unsupported or missing diagram_type.")
    nodes = ir.get("nodes", [])
    edges = ir.get("edges", [])
    if ir.get("diagram_type") != "chart" and not nodes:
        error("nodes", "At least one node is required for a non-chart diagram.")
    ids: List[str] = []
    for collection in (nodes, edges, ir.get("legend", []), ir.get("stages", []), ir.get("groups", []), ir.get("notes", [])):
        ids.extend(str(item.get("id", "")) for item in collection)
    duplicates = sorted({item for item in ids if item and ids.count(item) > 1})
    if duplicates:
        error("duplicate_ids", "Duplicate IDs: " + ", ".join(duplicates))
    node_by_id = {node.get("id"): node for node in nodes}
    for node in nodes:
        node_id = str(node.get("id", ""))
        if not node_id or not node.get("label"):
            error("node_label", f"Node {node_id or '<missing>'} needs id and label.")
        if node.get("shape", "process") not in SHAPES:
            warning("shape", f"Node {node_id} uses an unknown shape; default geometry is used.")
        if not as_source(node.get("source")):
            error("node_source", f"Key node {node_id} has no source locator.")
        status = uncertainty_of(node).get("status", "confirmed")
        if status in {"inferred", "ambiguous", "missing"} and not uncertainty_of(node).get("note"):
            error("uncertainty_note", f"Node {node_id} is {status} but has no uncertainty note.")
    for edge in edges:
        edge_id = str(edge.get("id", ""))
        source, target = edge.get("from"), edge.get("to")
        if source not in node_by_id or target not in node_by_id:
            error("edge_endpoint", f"Edge {edge_id} has a missing endpoint: {source} -> {target}.")
        if not as_source(edge.get("source")):
            error("edge_source", f"Key edge {edge_id} has no source locator.")
        if edge.get("kind") in {"material", "energy", "information", "control", "recycle"} and edge.get("arrow", "end") == "none":
            warning("edge_direction", f"Directed-flow edge {edge_id} has arrow=none; justify it in notes.")
        status = uncertainty_of(edge).get("status", "confirmed")
        if status in {"inferred", "ambiguous", "missing"} and not uncertainty_of(edge).get("note"):
            error("uncertainty_note", f"Edge {edge_id} is {status} but has no uncertainty note.")
    for stage in ir.get("stages", []):
        for node_id in stage.get("node_ids", []):
            if node_id not in node_by_id:
                error("stage_member", f"Stage {stage.get('id')} references missing node {node_id}.")
    for group in ir.get("groups", []):
        for node_id in group.get("member_ids", []):
            if node_id not in node_by_id:
                error("group_member", f"Group {group.get('id')} references missing node {node_id}.")
    canvas = ir.get("canvas", {})
    width, height = float(canvas.get("width", 0)), float(canvas.get("height", 0))
    view_x, view_y = float(canvas.get("view_x", 0)), float(canvas.get("view_y", 0))
    for node in nodes:
        try:
            x, y, w, h = (float(node[key]) for key in ("x", "y", "w", "h"))
        except (KeyError, TypeError, ValueError):
            error("geometry", f"Node {node.get('id')} lacks numeric x/y/w/h after layout.")
            continue
        if w <= 0 or h <= 0:
            error("geometry", f"Node {node.get('id')} has invalid geometry.")
        if x + w > view_x + width - 4 or y + h > view_y + height - 4 or x < view_x + 4 or y < view_y + 4:
            error("canvas_bounds", f"Node {node.get('id')} exceeds the canvas view box.")
        available = max(4.0, (w - 28) / 17)
        for line in wrap_text(node.get("label", ""), available, limit=3):
            if text_units(line) * 17 > w - 20:
                warning("text_fit", f"Node {node.get('id')} label may overflow its box.")
        for line in annotation_lines(node, max(6.0, (w - 26) / 12)):
            if text_units(line) * 12 > w - 18:
                warning("annotation_fit", f"Node {node.get('id')} annotation may overflow its box.")
    for index, first in enumerate(nodes):
        for second in nodes[index + 1:]:
            try:
                ox = min(float(first["x"]) + float(first["w"]), float(second["x"]) + float(second["w"])) - max(float(first["x"]), float(second["x"]))
                oy = min(float(first["y"]) + float(first["h"]), float(second["y"]) + float(second["h"])) - max(float(first["y"]), float(second["y"]))
                if ox > 2 and oy > 2:
                    warning("node_overlap", f"Nodes {first.get('id')} and {second.get('id')} overlap by {ox:.0f} x {oy:.0f} units.")
            except (KeyError, TypeError, ValueError):
                pass
    chart = ir.get("chart")
    if ir.get("diagram_type") in {"chart", "mixed"} and not chart:
        error("chart", "chart/mixed diagram requires chart data.")
    if chart:
        if not chart.get("series"):
            error("chart_series", "Chart requires at least one series.")
        for series in chart.get("series", []):
            if not series.get("points"):
                error("chart_points", f"Series {series.get('id')} has no points.")
            for point in series.get("points", []):
                try:
                    if not math.isfinite(float(point["y"])):
                        error("chart_value", f"Non-finite y value in {series.get('id')}.")
                    if not chart.get("x", {}).get("categories") and not math.isfinite(float(point["x"])):
                        error("chart_value", f"Non-finite x value in {series.get('id')}.")
                except (KeyError, TypeError, ValueError):
                    error("chart_value", f"Invalid point in series {series.get('id')}: {point}")
                if not (as_source(point.get("source")) or as_source(series.get("source")) or as_source(chart.get("source"))):
                    warning("chart_source", f"A point in {series.get('id')} lacks point/series/chart source.")
    for collection_name, items in (("legend", ir.get("legend", [])), ("stage", ir.get("stages", [])),
                                   ("group", ir.get("groups", [])), ("note", ir.get("notes", []))):
        for item in items:
            if not as_source(item.get("source")):
                warning(f"{collection_name}_source", f"{collection_name.title()} {item.get('id')} has no source locator.")
    for series in (chart or {}).get("series", []):
        for index, point in enumerate(series.get("points", [])):
            status = uncertainty_of(point).get("status", "confirmed")
            if status in {"inferred", "ambiguous", "missing"} and not uncertainty_of(point).get("note"):
                error("uncertainty_note", f"Chart point {series.get('id')}.{index} is {status} but has no uncertainty note.")
    legend_kinds = {item.get("kind") or item.get("id") for item in ir.get("legend", [])}
    for edge in edges:
        kind = edge.get("kind", "default")
        if kind not in legend_kinds:
            warning("legend_coverage", f"Edge kind '{kind}' has no legend entry.")
    missing_source = sorted({
        str(item.get("id", ""))
        for collection, in [(nodes,), (edges,)]
        for item in collection
        if not as_source(item.get("source"))
    })
    return {
        "schema": "diagram-audit/1", "generated_at": utc_now(),
        "status": "fail" if errors else ("warn" if warnings else "pass"),
        "errors": errors, "warnings": warnings, "missing_source": missing_source,
        "counts": {"nodes": len(nodes), "edges": len(edges), "stages": len(ir.get("stages", [])),
                   "groups": len(ir.get("groups", [])), "legend": len(ir.get("legend", [])),
                   "chart_series": len(chart.get("series", [])) if chart else 0},
    }


def collect_uncertainties(ir: Dict[str, Any]) -> List[Dict[str, Any]]:
    found: List[Dict[str, Any]] = []
    for kind, items in (("node", ir.get("nodes", [])), ("edge", ir.get("edges", [])), ("legend", ir.get("legend", [])),
                        ("stage", ir.get("stages", [])), ("group", ir.get("groups", [])), ("note", ir.get("notes", []))):
        for index, item in enumerate(items):
            uncertainty = uncertainty_of(item)
            status = uncertainty.get("status", "confirmed")
            if status != "confirmed" or item.get("conflicts"):
                found.append({"element_id": item.get("id", f"{kind}-{index + 1}"), "element_type": kind,
                              "status": status, "note": uncertainty.get("note", ""),
                              "conflicts": item.get("conflicts", [])})
    for series in ir.get("chart", {}).get("series", []):
        for index, point in enumerate(series.get("points", [])):
            uncertainty = uncertainty_of(point)
            if uncertainty.get("status", "confirmed") != "confirmed":
                found.append({"element_id": f"{series.get('id')}.points.{index}", "element_type": "chart_point",
                              "status": uncertainty.get("status"), "note": uncertainty.get("note", ""),
                              "conflicts": point.get("conflicts", [])})
    return found


# --------------------------------------------------------------------------- SVG emission


def xml_tag(name: str, attributes: Optional[Dict[str, Any]] = None, body: Optional[str] = None) -> str:
    attributes = attributes or {}
    attr_text = "".join(f" {key}={quoteattr(str(value))}" for key, value in attributes.items() if value is not None)
    if body is None:
        return f"<{name}{attr_text}/>"
    return f"<{name}{attr_text}>{body}</{name}>"


def json_attr(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def text_svg(x: float, y: float, lines: List[str], font: str, size: float = 17, fill: str = "#0f172a",
             weight: int = 400, anchor: str = "middle", line_height: Optional[float] = None,
             extra: Optional[Dict[str, Any]] = None) -> str:
    line_height = line_height or size * 1.28
    attributes: Dict[str, Any] = {"x": round(x, 2), "y": round(y, 2), "text-anchor": anchor,
                                  "font-family": font, "font-size": size, "font-weight": weight, "fill": fill}
    if extra:
        attributes.update(extra)
    spans = [xml_tag("tspan", {"x": round(x, 2), "dy": 0 if index == 0 else round(line_height, 2)}, escape(line))
             for index, line in enumerate(lines)]
    return xml_tag("text", attributes, "".join(spans))


def node_shape(node: Dict[str, Any], stroke: str, fill: str) -> str:
    x, y, w, h = (float(node[key]) for key in ("x", "y", "w", "h"))
    shape = node.get("shape", "process")
    common = {"fill": fill, "stroke": stroke, "stroke-width": 2, "vector-effect": "non-scaling-stroke"}
    cx = x + w / 2
    if shape in GLYPH_SHAPES:
        cy, r = y + 30, 19
        if shape == "pump":
            points = f"{cx - 8},{cy - 12} {cx + 12},{cy} {cx - 8},{cy + 12}"
            return (xml_tag("circle", {**common, "cx": cx, "cy": cy, "r": r}) +
                    xml_tag("polygon", {"points": points, "fill": stroke, "stroke": "none"}))
        if shape == "valve":
            return (xml_tag("polygon", {**common, "points": f"{cx-17},{cy-11} {cx-17},{cy+11} {cx},{cy}"}) +
                    xml_tag("polygon", {**common, "points": f"{cx+17},{cy-11} {cx+17},{cy+11} {cx},{cy}"}))
        if shape == "sensor":
            return (xml_tag("rect", {**common, "x": cx - 18, "y": cy - 14, "width": 36, "height": 28, "rx": 5}) +
                    xml_tag("line", {"x1": cx - 10, "y1": cy + 6, "x2": cx + 10, "y2": cy - 6, "stroke": stroke, "stroke-width": 2}))
        if shape == "decision":
            return xml_tag("polygon", {**common, "points": f"{cx},{cy-20} {cx+24},{cy} {cx},{cy+20} {cx-24},{cy}"})
        if shape == "heat_exchanger":
            points = [f"{cx - 42 + 84 * index / 8:.2f},{cy + (13 if index % 2 else -13)}" for index in range(9)]
            return (xml_tag("rect", {**common, "x": cx - 50, "y": cy - 24, "width": 100, "height": 48, "rx": 4}) +
                    xml_tag("polyline", {"points": " ".join(points), "fill": "none", "stroke": stroke, "stroke-width": 2}))
        if shape in {"filter", "separator"}:
            return (xml_tag("polygon", {**common, "points": f"{cx-35},{cy-24} {cx+35},{cy-24} {cx+14},{cy+24} {cx-14},{cy+24}"}) +
                    xml_tag("line", {"x1": cx - 26, "y1": cy, "x2": cx + 26, "y2": cy,
                                     "stroke": stroke, "stroke-width": 2, "stroke-dasharray": "5 4"}))
        return xml_tag("circle", {**common, "cx": cx, "cy": cy, "r": r})

    if shape in {"vessel", "tank", "column"}:
        ry = min(13, h * 0.10)
        body = xml_tag("rect", {**common, "x": x + 4, "y": y + ry, "width": w - 8, "height": h - 2 * ry, "rx": 4})
        body += xml_tag("ellipse", {**common, "cx": cx, "cy": y + ry, "rx": (w - 8) / 2, "ry": ry})
        body += xml_tag("path", {**common, "fill": "none",
                                 "d": f"M {x+4} {y+h-ry} A {(w-8)/2:.2f} {ry:.2f} 0 0 0 {x+w-4} {y+h-ry}"})
        return body
    if shape == "reactor":
        return (xml_tag("rect", {**common, "x": x, "y": y, "width": w, "height": h, "rx": 16}) +
                xml_tag("rect", {"x": x + 8, "y": y + 8, "width": w - 16, "height": h - 16, "rx": 11,
                                 "fill": "none", "stroke": stroke, "stroke-width": 1.2}))
    if shape == "heat_exchanger":
        points = [f"{x + 12 + (w - 24) * index / 8:.2f},{y + h/2 + (h * 0.16 if index % 2 else -h * 0.16):.2f}" for index in range(9)]
        return (xml_tag("rect", {**common, "x": x, "y": y, "width": w, "height": h, "rx": 5}) +
                xml_tag("polyline", {"points": " ".join(points), "fill": "none", "stroke": stroke, "stroke-width": 2}))
    if shape in {"filter", "separator"}:
        points = f"{x+w*0.14:.2f},{y+5} {x+w*0.86:.2f},{y+5} {x+w*0.62:.2f},{y+h-5} {x+w*0.38:.2f},{y+h-5}"
        return (xml_tag("polygon", {**common, "points": points}) +
                xml_tag("line", {"x1": x + w * 0.24, "y1": y + h / 2, "x2": x + w * 0.76, "y2": y + h / 2,
                                 "stroke": stroke, "stroke-width": 2, "stroke-dasharray": "5 4"}))
    if shape == "instrument":
        return xml_tag("circle", {**common, "cx": x + w / 2, "cy": y + h / 2, "r": min(w, h) * 0.35})
    radius = 12 if shape in {"process", "group_label"} else 4
    return xml_tag("rect", {**common, "x": x, "y": y, "width": w, "height": h, "rx": radius})


def legend_style(ir: Dict[str, Any], kind: str) -> Tuple[str, str]:
    for item in ir.get("legend", []):
        if item.get("kind") == kind or item.get("id") == kind:
            return item.get("color", COLORS.get(kind, COLORS["default"])), item.get("style", "solid")
    return COLORS.get(kind, COLORS["default"]), "solid"


def edge_svg(edge: Dict[str, Any], ir: Dict[str, Any], plan: Dict[str, Dict[str, Any]]) -> str:
    route = plan.get(str(edge.get("id", "")))
    if not route:
        return ""
    points = route["points"]
    kind = edge.get("kind", "default")
    color = edge.get("color") or legend_style(ir, kind)[0]
    style = edge.get("style") or legend_style(ir, kind)[1]
    dash = {"dashed": "9 6", "dotted": "2 5"}.get(style)
    marker = "arrow-" + re.sub(r"[^a-zA-Z0-9]", "", color.lstrip("#"))
    arrow = edge.get("arrow", "end")
    path_data = "M " + " L ".join(f"{x:.2f} {y:.2f}" for x, y in points)
    body = xml_tag("path", {"id": f"path-{edge['id']}", "d": path_data, "fill": "none", "stroke": color,
                            "stroke-width": edge.get("width", 2.4), "stroke-linejoin": "round",
                            "stroke-linecap": "round", "stroke-dasharray": dash,
                            "marker-end": f"url(#{marker})" if arrow in {"end", "both"} else None,
                            "marker-start": f"url(#{marker})" if arrow in {"start", "both"} else None})
    if edge.get("label"):
        lx, ly = route["label"]
        lines = wrap_text(edge["label"], 26, limit=2)
        text_width = max(text_units(line) for line in lines) * 13
        box_height = 18 * len(lines) + 6
        body += xml_tag("rect", {"id": f"edge-{edge['id']}-label-background",
                                 "x": round(lx - text_width / 2 - 5, 2), "y": round(ly - 15, 2),
                                 "width": round(text_width + 10, 2), "height": box_height, "rx": 4,
                                 "fill": "#ffffff", "fill-opacity": 0.94, "stroke": "none"})
        body += text_svg(lx, ly, lines, ir["metadata"]["font_family"], 13, color, 600, line_height=17,
                         extra={"id": f"edge-{edge['id']}-label"})
    group = {"id": f"edge-{edge['id']}", "data-element-id": edge["id"], "data-element-type": "edge",
             "data-from": edge.get("from"), "data-to": edge.get("to"), "data-kind": kind,
             "data-arrow": arrow, "data-route": route["strategy"],
             "data-source": json_attr(as_source(edge.get("source"))),
             "data-uncertainty": uncertainty_of(edge).get("status", "confirmed")}
    return xml_tag("g", group, body)


def container_svg(container: Dict[str, Any], node_by_id: Dict[str, Dict[str, Any]], font: str, pad: float = 22,
                  title_space: float = 34) -> str:
    members = [node_by_id[node_id] for node_id in container.get("node_ids", container.get("member_ids", [])) if node_id in node_by_id]
    if not members:
        return ""
    x = min(float(node["x"]) for node in members) - pad
    y = min(float(node["y"]) for node in members) - title_space
    right = max(float(node["x"]) + float(node["w"]) for node in members) + pad
    bottom = max(float(node["y"]) + float(node["h"]) for node in members) + pad
    color = container.get("color", "#64748b")
    body = xml_tag("rect", {"x": round(x, 2), "y": round(y, 2), "width": round(right - x, 2), "height": round(bottom - y, 2),
                            "rx": 14, "fill": container.get("fill", "#f8fafc"), "stroke": color,
                            "stroke-width": 1.5, "stroke-dasharray": "7 5"})
    lines = wrap_text(container.get("label", container.get("id", "")), 54, limit=2)
    body += text_svg(x + 16, y + 22, lines, font, 15, color, 700, "start")
    for extra in container.get("annotations", []):
        body += text_svg(x + 16, y + 40, wrap_text(annotation_text(extra), 50, limit=2), font, 12, "#475569", 400, "start")
    return xml_tag("g", {"id": f"container-{container.get('id')}", "data-element-id": container.get("id"),
                         "data-element-type": "container", "data-source": json_attr(as_source(container.get("source"))),
                         "data-uncertainty": uncertainty_of(container).get("status", "confirmed")}, body)


def annotation_text(annotation: Dict[str, Any]) -> str:
    key = annotation.get("key", "")
    value = annotation.get("value", "")
    unit = annotation.get("unit", "")
    core = f"{key}: {value}" if key else str(value)
    return f"{core} {unit}".strip()


def nice_ticks(minimum: float, maximum: float, count: int = 6) -> List[float]:
    if minimum == maximum:
        minimum, maximum = minimum - 0.5, maximum + 0.5
    raw = abs(maximum - minimum) / max(1, count)
    magnitude = 10 ** math.floor(math.log10(raw)) if raw > 0 else 1
    normalized = raw / magnitude
    step = (1 if normalized <= 1 else 2 if normalized <= 2 else 5 if normalized <= 5 else 10) * magnitude
    value = math.floor(minimum / step) * step
    end = math.ceil(maximum / step) * step
    ticks: List[float] = []
    while value <= end + step * 0.1 and len(ticks) < 120:
        ticks.append(0.0 if abs(value) < step * 1e-10 else value)
        value += step
    return ticks


def format_tick(value: float) -> str:
    if value != 0 and (abs(value) >= 100000 or abs(value) < 0.001):
        return f"{value:.2e}"
    text = f"{value:.6f}".rstrip("0").rstrip(".")
    return text or "0"


def chart_svg(chart: Dict[str, Any], area: Tuple[float, float, float, float], font: str) -> str:
    x, y, width, height = area
    legend_rows = max(1, math.ceil(len(chart.get("series", [])) / 3))
    left, right, top, bottom = x + 92, x + width - 30, y + 52 + 22 * (legend_rows - 1), y + height - 76
    plot_w, plot_h = max(20.0, right - left), max(20.0, bottom - top)
    body = xml_tag("rect", {"x": round(x, 2), "y": round(y, 2), "width": round(width, 2), "height": round(height, 2),
                            "rx": 10, "fill": "#ffffff", "stroke": "#cbd5e1"})
    x_axis, y_axis = chart.get("x", {}), chart.get("y", {})
    categories = x_axis.get("categories")
    all_y = [float(point["y"]) for series in chart.get("series", []) for point in series.get("points", [])]
    if not all_y:
        return xml_tag("g", {"id": "layer-chart", "data-layer": "chart"}, body)
    y_min = float(y_axis.get("min", min(0.0, min(all_y))))
    y_max = float(y_axis.get("max", max(all_y)))
    if y_min == y_max:
        y_max = y_min + 1

    def y_pos(value: Any) -> float:
        return bottom - (float(value) - y_min) / (y_max - y_min) * plot_h

    if categories:
        labels = [str(item) for item in categories]
        n = max(1, len(labels))

        def x_pos(value: Any) -> float:
            if str(value) in labels:
                index = labels.index(str(value))
            else:
                try:
                    index = int(float(value))
                except (TypeError, ValueError):
                    index = 0
            return left + plot_w * (index + 0.5) / n
        tick_values: List[float] = list(range(n))
        x_min, x_max = 0, n
    else:
        all_x = [float(point["x"]) for series in chart.get("series", []) for point in series.get("points", [])]
        x_min = float(x_axis.get("min", min(all_x)))
        x_max = float(x_axis.get("max", max(all_x)))
        if x_min == x_max:
            x_max = x_min + 1

        def x_pos(value: Any) -> float:
            return left + (float(value) - x_min) / (x_max - x_min) * plot_w
        tick_values = nice_ticks(x_min, x_max)
        labels = [format_tick(value) for value in tick_values]

    for tick in nice_ticks(y_min, y_max):
        py = y_pos(tick)
        body += xml_tag("line", {"x1": round(left, 2), "y1": round(py, 2), "x2": round(right, 2), "y2": round(py, 2),
                                 "stroke": "#e2e8f0", "stroke-width": 1})
        body += text_svg(left - 12, py + 4, [format_tick(tick)], font, 12, "#475569", 400, "end")
    body += xml_tag("line", {"x1": round(left, 2), "y1": round(bottom, 2), "x2": round(right, 2), "y2": round(bottom, 2),
                             "stroke": "#334155", "stroke-width": 1.6})
    body += xml_tag("line", {"x1": round(left, 2), "y1": round(top, 2), "x2": round(left, 2), "y2": round(bottom, 2),
                             "stroke": "#334155", "stroke-width": 1.6})
    for index, label in enumerate(labels):
        px = x_pos(tick_values[index])
        body += xml_tag("line", {"x1": round(px, 2), "y1": round(bottom, 2), "x2": round(px, 2), "y2": round(bottom + 6, 2),
                                 "stroke": "#334155", "stroke-width": 1})
        body += text_svg(px, bottom + 24, wrap_text(label, 14, limit=2), font, 12, "#475569", 400, "middle", 14)
    x_label = f"{x_axis.get('label', '')} ({x_axis.get('unit', '')})".replace(" ()", "").strip()
    y_label = f"{y_axis.get('label', '')} ({y_axis.get('unit', '')})".replace(" ()", "").strip()
    body += text_svg((left + right) / 2, y + height - 20, wrap_text(x_label, 60, limit=2), font, 15, "#0f172a", 600)
    body += xml_tag("g", {"transform": f"translate({round(x + 22, 2)} {round((top + bottom) / 2, 2)}) rotate(-90)"},
                    text_svg(0, 0, wrap_text(y_label, 40, limit=2), font, 15, "#0f172a", 600))

    palette = ["#1d4ed8", "#dc2626", "#047857", "#7c3aed", "#c2410c", "#0891b2"]
    series_list = chart.get("series", [])
    bar_series = [series for series in series_list if series.get("type") == "bar"]
    for series_index, series in enumerate(series_list):
        color = series.get("color", palette[series_index % len(palette)])
        series_id = str(series.get("id", f"series-{series_index + 1}"))
        series_source = as_source(series.get("source") or chart.get("source"))
        series_body = ""
        points = series.get("points", [])
        if series.get("type", "line") == "line":
            coords = [(x_pos(point["x"]), y_pos(point["y"])) for point in points]
            series_body += xml_tag("polyline", {"points": " ".join(f"{px:.2f},{py:.2f}" for px, py in coords),
                                                "fill": "none", "stroke": color, "stroke-width": 2.4,
                                                "stroke-linejoin": "round", "stroke-linecap": "round"})
        if series.get("type") == "bar":
            band = plot_w / max(1, len(categories or points))
            bar_width = min(64.0, band * 0.7 / max(1, len(bar_series)))
            bar_index = bar_series.index(series)
            zero = y_pos(max(y_min, min(0.0, y_max)))
            for point_index, point in enumerate(points):
                px = x_pos(point["x"]) + (bar_index - (len(bar_series) - 1) / 2) * bar_width
                py = y_pos(point["y"])
                series_body += xml_tag("rect", {"x": round(px - bar_width / 2, 2), "y": round(min(py, zero), 2),
                                                "width": round(bar_width, 2), "height": round(max(1.0, abs(zero - py)), 2),
                                                "fill": color, "fill-opacity": 0.75,
                                                "data-element-type": "chart_point",
                                                "data-source": json_attr(as_source(point.get("source") or series_source))})
        else:
            for point_index, point in enumerate(points):
                px, py = x_pos(point["x"]), y_pos(point["y"])
                if point.get("yerr") is not None:
                    error = abs(float(point["yerr"]))
                    series_body += xml_tag("line", {"x1": round(px, 2), "y1": round(y_pos(float(point["y"]) + error), 2),
                                                    "x2": round(px, 2), "y2": round(y_pos(float(point["y"]) - error), 2),
                                                    "stroke": color, "stroke-width": 1.4})
                series_body += xml_tag("circle", {"cx": round(px, 2), "cy": round(py, 2), "r": 4.2, "fill": "#ffffff",
                                                  "stroke": color, "stroke-width": 2, "data-element-type": "chart_point",
                                                  "data-point-index": point_index,
                                                  "data-source": json_attr(as_source(point.get("source") or series_source))})
        body += xml_tag("g", {"id": f"chart-{series_id}", "data-element-id": series_id, "data-element-type": "chart_series",
                              "data-source": json_attr(series_source)}, series_body)
        legend_col, legend_row = series_index % 3, series_index // 3
        legend_x = left + 10 + legend_col * plot_w / 3
        legend_y = y + 25 + 22 * legend_row
        body += xml_tag("line", {"x1": round(legend_x, 2), "y1": round(legend_y, 2),
                                 "x2": round(legend_x + 26, 2), "y2": round(legend_y, 2),
                                 "stroke": color, "stroke-width": 3})
        body += text_svg(legend_x + 34, legend_y + 4, wrap_text(series.get("label", series_id), 20, limit=1),
                         font, 12, "#334155", 400, "start")
    return xml_tag("g", {"id": "layer-chart", "data-layer": "chart"}, body)


def build_svg(ir: Dict[str, Any], plan: Dict[str, Dict[str, Any]]) -> str:
    canvas = ir["canvas"]
    width, height = float(canvas["width"]), float(canvas["height"])
    view_x, view_y = float(canvas.get("view_x", 0)), float(canvas.get("view_y", 0))
    margin = float(canvas["margin"])
    font = ir["metadata"]["font_family"]
    node_by_id = {node["id"]: node for node in ir.get("nodes", [])}
    colors = set(COLORS.values())
    colors.update(edge.get("color") or legend_style(ir, edge.get("kind", "default"))[0] for edge in ir.get("edges", []))
    colors.update(item.get("color", "") for item in ir.get("legend", []))
    colors.update(series.get("color", "") for series in ir.get("chart", {}).get("series", []))
    defs = []
    for color in sorted({item for item in colors if isinstance(item, str) and item.startswith("#")}):
        marker_id = "arrow-" + re.sub(r"[^a-zA-Z0-9]", "", color.lstrip("#"))
        defs.append(xml_tag("marker", {"id": marker_id, "viewBox": "0 0 10 10", "refX": 9, "refY": 5,
                                       "markerWidth": 7.5, "markerHeight": 7.5, "orient": "auto-start-reverse"},
                            xml_tag("path", {"d": "M 0 0 L 10 5 L 0 10 z", "fill": color})))
    header = xml_tag("defs", {}, "".join(defs))
    background = xml_tag("g", {"id": "layer-background", "data-layer": "background"},
                         xml_tag("rect", {"x": round(view_x, 2), "y": round(view_y, 2),
                                          "width": round(width, 2), "height": round(height, 2),
                                          "fill": canvas.get("background", "#ffffff")}))
    title_lines = wrap_text(ir.get("title", ""), max(20.0, (width - 2 * margin) / 25), limit=2)
    title_layer = xml_tag("g", {"id": "layer-title", "data-layer": "title"},
                          text_svg(view_x + margin, view_y + margin + 6, title_lines, font, 25, "#0f172a", 700, "start"))
    containers = "".join(container_svg(stage, node_by_id, font) for stage in ir.get("stages", []))
    containers += "".join(container_svg(group, node_by_id, font) for group in ir.get("groups", []))
    container_layer = xml_tag("g", {"id": "layer-containers", "data-layer": "containers"}, containers)
    edge_layer = xml_tag("g", {"id": "layer-edges", "data-layer": "edges"},
                         "".join(edge_svg(edge, ir, plan) for edge in ir.get("edges", [])))
    node_bodies = []
    for node in ir.get("nodes", []):
        stroke = node.get("color", "#334155")
        fill = node.get("fill", "#fffbeb" if node.get("shape") == "note" else "#f8fafc")
        x, y, w, h = (float(node[key]) for key in ("x", "y", "w", "h"))
        body = node_shape(node, stroke, fill)
        label_lines = wrap_text(node.get("label", node.get("id", "")), max(4.0, (w - 28) / 17), limit=3)
        ann_lines = annotation_lines(node, max(6.0, (w - 26) / 12))
        band = 56 if node.get("shape") in GLYPH_SHAPES else 0
        block = 22 * len(label_lines) + 16 * len(ann_lines)
        label_y = y + band + (h - band - block) / 2 + 14
        body += text_svg(x + w / 2, label_y, label_lines, font, 17, "#0f172a", 700, line_height=22,
                         extra={"id": f"node-{node['id']}-label", "pointer-events": "none"})
        if ann_lines:
            body += text_svg(x + w / 2, label_y + 22 * len(label_lines) + 3, ann_lines, font, 12, "#475569", 400,
                             line_height=16, extra={"id": f"node-{node['id']}-annotations", "pointer-events": "none"})
        node_bodies.append(xml_tag("g", {
            "id": f"node-{node['id']}", "data-element-id": node["id"], "data-element-type": "node",
            "data-shape": node.get("shape", "process"), "data-layer-name": node.get("layer", "entities"),
            "data-source": json_attr(as_source(node.get("source"))),
            "data-uncertainty": uncertainty_of(node).get("status", "confirmed")}, body))
    node_layer = xml_tag("g", {"id": "layer-nodes", "data-layer": "nodes"}, "".join(node_bodies))

    legend_items = ir.get("legend", [])
    legend_body, legend_box = "", (0.0, 0.0, 0.0, 0.0)
    if legend_items:
        legend_width = min(width - 2 * margin, max(250.0, max(text_units(item.get("label", "")) * 13 + 112 for item in legend_items)))
        legend_height = 30 + 28 * len(legend_items)
        lx = view_x + width - margin - legend_width
        ly = view_y + height - margin - legend_height
        legend_box = (lx, ly, legend_width, legend_height)
        legend_body += xml_tag("rect", {"x": round(lx, 2), "y": round(ly, 2), "width": round(legend_width, 2),
                                        "height": round(legend_height, 2), "rx": 9, "fill": "#ffffff",
                                        "fill-opacity": 0.95, "stroke": "#cbd5e1"})
        for index, item in enumerate(legend_items):
            iy = ly + 26 + index * 28
            color = item.get("color", COLORS.get(item.get("kind", ""), COLORS["default"]))
            dash = {"dashed": "8 5", "dotted": "2 4"}.get(item.get("style", "solid"))
            legend_body += xml_tag("line", {"x1": round(lx + 14, 2), "y1": round(iy, 2), "x2": round(lx + 52, 2),
                                            "y2": round(iy, 2), "stroke": color, "stroke-width": 2.6, "stroke-dasharray": dash})
            if item.get("marker_shape") == "circle":
                legend_body += xml_tag("circle", {"cx": round(lx + 33, 2), "cy": round(iy, 2), "r": 5, "fill": color})
            legend_body += xml_tag("text", {"id": f"legend-{item.get('id')}-label", "x": round(lx + 62, 2), "y": round(iy + 4, 2),
                                            "font-family": font, "font-size": 13, "fill": "#334155"},
                                   escape(str(item.get("label", item.get("id", "")))))
    legend_layer = xml_tag("g", {"id": "layer-legend", "data-layer": "legend"}, legend_body)

    chart_layer = ""
    if ir.get("chart"):
        if ir.get("diagram_type") == "chart" or not ir.get("nodes"):
            area = (view_x + margin, view_y + margin + 74, width - 2 * margin, height - 2 * margin - 90)
        else:
            node_bottom = max(float(node["y"]) + float(node["h"]) for node in ir.get("nodes", []))
            area = (view_x + margin, node_bottom + 52, width - 2 * margin, 400)
        chart_layer = chart_svg(ir["chart"], area, font)

    notes = ir.get("notes", [])
    note_layer = ""
    if notes:
        note_text = "  ".join(str(note.get("text", "")) for note in notes)
        note_layer = xml_tag("g", {"id": "layer-notes", "data-layer": "notes"},
                             text_svg(view_x + margin, view_y + height - margin + 26,
                                      wrap_text(note_text, max(20.0, (width - 2 * margin) / 12), limit=3),
                                      font, 12, "#64748b", 400, "start", 16))
    svg_attributes = {"xmlns": "http://www.w3.org/2000/svg", "width": round(width, 2), "height": round(height, 2),
                      "viewBox": f"{round(view_x, 2)} {round(view_y, 2)} {round(width, 2)} {round(height, 2)}", "role": "img",
                      "aria-labelledby": "diagram-title diagram-description", "data-schema": IR_SCHEMA,
                      "data-case-id": ir.get("case_id")}
    content = (xml_tag("title", {"id": "diagram-title"}, escape(str(ir.get("title", "Scientific diagram")))) +
               xml_tag("desc", {"id": "diagram-description"}, escape(
                   "Source-bound editable scientific diagram; evidence locators are stored on element groups and in evidence_map.csv.")) +
               xml_tag("metadata", {}, xml_tag("sci-diagram", {"schema": IR_SCHEMA, "case-id": ir.get("case_id"),
                                                               "generated-at": utc_now()})) +
               header + background + title_layer + container_layer + edge_layer + node_layer + chart_layer + legend_layer + note_layer)
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + xml_tag("svg", svg_attributes, content) + "\n"


def final_canvas_check(ir: Dict[str, Any], plan: Dict[str, Dict[str, Any]]) -> None:
    """Expand the view box without moving explicitly positioned scientific entities."""
    canvas = ir["canvas"]
    view_x = float(canvas.get("view_x", 0))
    view_y = float(canvas.get("view_y", 0))
    width, height = float(canvas["width"]), float(canvas["height"])
    xs: List[float] = [view_x, view_x + width]
    ys: List[float] = [view_y, view_y + height]
    for route in plan.values():
        for px, py in route["points"]:
            xs.append(px)
            ys.append(py)
        if route.get("label"):
            xs.append(route["label"][0])
            ys.extend([route["label"][1] - 34, route["label"][1] + 20])
    for node in ir.get("nodes", []):
        xs.extend([float(node["x"]), float(node["x"]) + float(node["w"])])
        ys.extend([float(node["y"]), float(node["y"]) + float(node["h"])])
    if ir.get("chart") and ir.get("diagram_type") != "chart" and ir.get("nodes"):
        ys.append(max(float(node["y"]) + float(node["h"]) for node in ir["nodes"]) + 452)
    if ir.get("nodes"):
        ys.append(max(float(node["y"]) + float(node["h"]) for node in ir["nodes"]) + 150)
    min_x, max_x = min(xs), max(xs) + float(canvas["margin"]) * 0.35
    min_y, max_y = min(ys), max(ys) + 60
    if min_x < view_x:
        new_view_x = math.floor((min_x - 20) / 20.0) * 20
        width += view_x - new_view_x
        view_x = new_view_x
    top_padding = 100 if ir.get("_preserve_positions") and ir.get("title") else 20
    required_view_y = math.floor((min_y - top_padding) / 20.0) * 20
    if required_view_y < view_y:
        height += view_y - required_view_y
        view_y = required_view_y
    if max_x > view_x + width:
        width = math.ceil((max_x - view_x) / 20.0) * 20
    if max_y > view_y + height:
        height = math.ceil((max_y - view_y) / 20.0) * 20
    canvas["view_x"], canvas["view_y"] = view_x, view_y
    canvas["width"], canvas["height"] = int(width), int(height)


def expand_for_channels(ir: Dict[str, Any]) -> None:
    nodes = ir.get("nodes", [])
    if not nodes or ir.get("_preserve_positions"):
        return
    canvas = ir["canvas"]
    margin = float(canvas["margin"])
    top = min(float(node["y"]) for node in nodes)
    needed_headroom = max(0.0, (margin + 100) - 20)
    if top < margin + 96:
        shift = margin + 100 - top
        for node in nodes:
            node["y"] = round(float(node["y"]) + shift, 2)
        canvas["height"] = int(math.ceil((float(canvas["height"]) + shift) / 20.0) * 20)


# --------------------------------------------------------------------------- evidence


def evidence_rows(ir: Dict[str, Any]) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []

    def add(element_id: str, element_type: str, label: Any, item: Dict[str, Any], relation: str = "", value: Any = "") -> None:
        source = as_source(item.get("source"))
        rows.append({
            "element_id": element_id, "element_type": element_type, "label": str(label or ""),
            "relation": relation, "source_file": source.get("file", source.get("url", "")),
            "page": source.get("page", ""), "line": source.get("line", ""),
            "locator": source.get("locator", ""), "quote": source.get("quote", ""),
            "table_cell": source.get("cell", ""), "value": value,
            "uncertainty": uncertainty_of(item).get("status", "confirmed"),
            "uncertainty_note": uncertainty_of(item).get("note", ""),
            "conflicts": json_attr(item.get("conflicts")) if item.get("conflicts") else "",
        })

    for node in ir.get("nodes", []):
        add(node["id"], "node", node.get("label", ""), node)
        for index, annotation in enumerate(node.get("annotations", [])):
            add(f"{node['id']}.annotations.{index}", "annotation", annotation.get("key", ""),
                {**annotation, "source": annotation.get("source") or node.get("source")},
                relation=node["id"], value=f"{annotation.get('value', '')} {annotation.get('unit', '')}".strip())
    for edge in ir.get("edges", []):
        add(edge["id"], "edge", edge.get("label", ""), edge, relation=f"{edge.get('from')}->{edge.get('to')}")
    for item_type, items in (("legend", ir.get("legend", [])), ("stage", ir.get("stages", [])),
                             ("group", ir.get("groups", [])), ("note", ir.get("notes", []))):
        for item in items:
            add(item.get("id", ""), item_type, item.get("label", item.get("text", "")), item)
    chart = ir.get("chart", {})
    for series in chart.get("series", []):
        add(series.get("id", ""), "chart_series", series.get("label", ""),
            {**series, "source": series.get("source") or chart.get("source")})
        for index, point in enumerate(series.get("points", [])):
            add(f"{series.get('id')}.points.{index}", "chart_point", series.get("label", ""),
                {**point, "source": point.get("source") or series.get("source") or chart.get("source")},
                relation=f"x={point.get('x')}", value=point.get("y"))
    return rows


def write_evidence(path: Path, rows: List[Dict[str, Any]]) -> None:
    fields = ["element_id", "element_type", "label", "relation", "source_file", "page", "line", "locator",
              "quote", "table_cell", "value", "uncertainty", "uncertainty_note", "conflicts"]
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


# --------------------------------------------------------------------------- previews


def browser_executable() -> Optional[str]:
    for name in ("chromium", "chromium-browser", "google-chrome", "chrome", "msedge", "microsoft-edge"):
        found = shutil.which(name)
        if found:
            return found
    candidates = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files\Chromium\Application\chrome.exe",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    ]
    return next((path for path in candidates if Path(path).is_file()), None)


def run_command(command: Sequence[str], timeout: int = 120) -> Tuple[bool, str]:
    try:
        completed = subprocess.run(list(command), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   text=True, timeout=timeout)
        return completed.returncode == 0, ((completed.stdout or "") + "\n" + (completed.stderr or "")).strip()[-3000:]
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def png_details(path: Path) -> Dict[str, Any]:
    try:
        with path.open("rb") as handle:
            header = handle.read(24)
        valid = len(header) >= 24 and header[:8] == b"\x89PNG\r\n\x1a\n"
        width, height = struct.unpack(">II", header[16:24]) if valid else (None, None)
        return {"exists": True, "valid_signature": valid, "width": width, "height": height,
                "bytes": path.stat().st_size, "sha256": sha256(path)}
    except FileNotFoundError:
        return {"exists": False, "valid_signature": False, "bytes": 0}


def pdf_details(path: Path) -> Dict[str, Any]:
    try:
        with path.open("rb") as handle:
            signature = handle.read(5)
        return {"exists": True, "valid_signature": signature == b"%PDF-", "bytes": path.stat().st_size,
                "sha256": sha256(path), "expected": "vector"}
    except FileNotFoundError:
        return {"exists": False, "valid_signature": False, "bytes": 0}


def svg_size(svg_path: Path) -> Tuple[float, float]:
    try:
        root = ET.parse(svg_path).getroot()
        return float(root.get("width", 1200)), float(root.get("height", 800))
    except Exception:
        return 1200.0, 800.0


def export_previews(svg_path: Path, png_path: Path, pdf_path: Path, png_width: int) -> Dict[str, Any]:
    for stale in (png_path, pdf_path):
        if stale.exists():
            try:
                stale.unlink()
            except OSError as exc:
                return {"status": "partial", "error": f"Cannot replace previous preview: {exc}", "attempts": [],
                        "png": png_details(png_path), "pdf": pdf_details(pdf_path)}
    svg_width, svg_height = svg_size(svg_path)
    png_height = max(1, round(png_width * svg_height / max(1.0, svg_width)))
    attempts: List[Dict[str, Any]] = []
    png_ok = pdf_ok = False

    def attempt(backend: str, fmt: str, action: Any) -> bool:
        try:
            ok, detail = action()
        except Exception as exc:
            ok, detail = False, f"{type(exc).__name__}: {exc}"
        attempts.append({"backend": backend, "format": fmt, "ok": bool(ok), "detail": str(detail)[-2000:]})
        return bool(ok)

    try:
        import cairosvg  # type: ignore

        if not png_ok:
            def cairo_png() -> Tuple[bool, str]:
                cairosvg.svg2png(url=str(svg_path), write_to=str(png_path), output_width=png_width, output_height=png_height)
                details = png_details(png_path)
                return details["valid_signature"] and details["bytes"] > 120, json.dumps(details)
            png_ok = attempt("cairosvg", "png", cairo_png)
        if not pdf_ok:
            def cairo_pdf() -> Tuple[bool, str]:
                cairosvg.svg2pdf(url=str(svg_path), write_to=str(pdf_path))
                details = pdf_details(pdf_path)
                return details["valid_signature"] and details["bytes"] > 120, json.dumps(details)
            pdf_ok = attempt("cairosvg", "pdf", cairo_pdf)
    except Exception as exc:
        attempts.append({"backend": "cairosvg", "format": "discovery", "ok": False, "detail": str(exc)[:2000]})

    if not png_ok or not pdf_ok:
        try:
            from svglib.svglib import svg2rlg  # type: ignore
            from reportlab.graphics import renderPM, renderPDF  # type: ignore

            drawing = svg2rlg(str(svg_path))
            if drawing is not None:
                scale = png_width / max(1.0, float(drawing.width))
                if not png_ok:
                    def svglib_png() -> Tuple[bool, str]:
                        renderPM.drawToFile(drawing, str(png_path), fmt="PNG", dpi=72 * scale)
                        details = png_details(png_path)
                        return details["valid_signature"] and details["bytes"] > 120, json.dumps(details)
                    png_ok = attempt("svglib", "png", svglib_png)
                if not pdf_ok:
                    def svglib_pdf() -> Tuple[bool, str]:
                        renderPDF.drawToFile(drawing, str(pdf_path))
                        details = pdf_details(pdf_path)
                        return details["valid_signature"] and details["bytes"] > 120, json.dumps(details)
                    pdf_ok = attempt("svglib", "pdf", svglib_pdf)
            else:
                attempts.append({"backend": "svglib", "format": "discovery", "ok": False, "detail": "svg2rlg returned None"})
        except Exception as exc:
            attempts.append({"backend": "svglib", "format": "discovery", "ok": False, "detail": str(exc)[:2000]})

    rsvg = shutil.which("rsvg-convert")
    if rsvg:
        if not png_ok:
            png_ok = attempt("rsvg-convert", "png", lambda: run_command(
                [rsvg, "-f", "png", "-w", str(png_width), "-h", str(png_height), "-o", str(png_path), str(svg_path)])) and png_details(png_path)["valid_signature"]
        if not pdf_ok:
            pdf_ok = attempt("rsvg-convert", "pdf", lambda: run_command(
                [rsvg, "-f", "pdf", "-o", str(pdf_path), str(svg_path)])) and pdf_details(pdf_path)["valid_signature"]
    inkscape = shutil.which("inkscape")
    if inkscape:
        if not png_ok:
            png_ok = attempt("inkscape", "png", lambda: run_command(
                [inkscape, str(svg_path), "--export-type=png", f"--export-filename={png_path}", f"--export-width={png_width}"])) and png_details(png_path)["valid_signature"]
        if not pdf_ok:
            pdf_ok = attempt("inkscape", "pdf", lambda: run_command(
                [inkscape, str(svg_path), "--export-type=pdf", f"--export-filename={pdf_path}"])) and pdf_details(pdf_path)["valid_signature"]
    browser = browser_executable()
    if browser:
        if not png_ok:
            png_ok = attempt("browser", "png", lambda: run_command(
                [browser, "--headless", "--disable-gpu", "--hide-scrollbars", f"--screenshot={png_path}",
                 f"--window-size={png_width},{png_height}", svg_path.resolve().as_uri()])) and png_details(png_path)["valid_signature"]
        if not pdf_ok:
            pdf_ok = attempt("browser", "pdf", lambda: run_command(
                [browser, "--headless", "--disable-gpu", "--no-pdf-header-footer", f"--print-to-pdf={pdf_path}",
                 svg_path.resolve().as_uri()])) and pdf_details(pdf_path)["valid_signature"]

    return {"schema": "render-report/1", "generated_at": utc_now(),
            "svg": {"width": svg_width, "height": svg_height, "sha256": sha256(svg_path), "bytes": svg_path.stat().st_size},
            "png": png_details(png_path), "pdf": pdf_details(pdf_path),
            "requested_png_width": png_width, "requested_png_height": png_height, "attempts": attempts,
            "status": "complete" if png_ok and pdf_ok else "partial",
            "note": "The report verifies real backend output and file signatures; glyph and clipping inspection remains an Agent responsibility."}


# --------------------------------------------------------------------------- result assembly


def contract_seed(contract: Any) -> Dict[str, Any]:
    if isinstance(contract, list):
        seed: Dict[str, Any] = {}
        for item in contract:
            if isinstance(item, str):
                seed[item] = None
            elif isinstance(item, dict):
                key = item.get("name") or item.get("key") or item.get("id")
                if key:
                    seed[str(key)] = item.get("default") if "default" in item else None
        return seed
    if not isinstance(contract, dict):
        return {}
    fields = contract.get("fields")
    if isinstance(fields, (list, dict)):
        return contract_seed(fields)
    seed = {}
    for key, value in contract.items():
        if str(key).lower() in {"description", "notes", "instructions", "help"}:
            continue
        seed[str(key)] = value if isinstance(value, (str, int, float, bool)) or value is None else None
    return seed


def populate_contract_aliases(seed: Dict[str, Any], ir: Dict[str, Any], render_report: Dict[str, Any]) -> Dict[str, Any]:
    """Fill only unambiguous path/title aliases; domain-specific fields stay unresolved."""
    populated = dict(seed)
    for key, value in list(populated.items()):
        if value not in (None, ""):
            continue
        normalized = re.sub(r"[^a-z0-9]", "", key.lower())
        if "png" in normalized:
            populated[key] = "diagram.png" if render_report["png"]["valid_signature"] else None
        elif "pdf" in normalized:
            populated[key] = "diagram.pdf" if render_report["pdf"]["valid_signature"] else None
        elif "svg" in normalized or normalized in {"editablesource", "sourcefile", "editablediagram"}:
            populated[key] = "diagram.svg"
        elif any(token in normalized for token in ("evidencemap", "sourcemap", "provenancemap", "sourcetrace")):
            populated[key] = "evidence_map.csv"
        elif normalized in {"title", "figuretitle", "diagramtitle"}:
            populated[key] = ir.get("title")
        elif normalized in {"diagramtype", "figuretype"}:
            populated[key] = ir.get("diagram_type")
    return populated


def audit_svg(path: Path) -> Dict[str, Any]:
    errors: List[Dict[str, str]] = []
    warnings: List[Dict[str, str]] = []
    try:
        root = ET.parse(path).getroot()
        ids = [element.get("id") for element in root.iter() if element.get("id")]
        duplicates = sorted({item for item in ids if ids.count(item) > 1})
        if duplicates:
            errors.append({"code": "duplicate_svg_ids", "message": ", ".join(duplicates)})
        if not root.get("viewBox") and not (root.get("width") and root.get("height")):
            errors.append({"code": "canvas", "message": "SVG has neither viewBox nor explicit width/height."})
        nodes = [element for element in root.iter() if element.get("data-element-type") == "node"]
        edges = [element for element in root.iter() if element.get("data-element-type") == "edge"]
        unsource = [element.get("data-element-id") for element in nodes + edges if element.get("data-source") in (None, "{}")]
        if unsource:
            warnings.append({"code": "svg_evidence", "message": "Elements without source: " + ", ".join(str(item) for item in unsource[:20])})
        if not nodes and not edges:
            warnings.append({"code": "semantic_attributes", "message": "No Skill node/edge semantics found; this may be a foreign SVG."})
        return {"schema": "svg-audit/1", "generated_at": utc_now(),
                "status": "fail" if errors else ("warn" if warnings else "pass"), "errors": errors,
                "warnings": warnings, "counts": {"nodes": len(nodes), "edges": len(edges)},
                "file": str(path), "sha256": sha256(path)}
    except Exception as exc:
        return {"schema": "svg-audit/1", "generated_at": utc_now(), "status": "fail",
                "errors": [{"code": "xml_parse", "message": f"{type(exc).__name__}: {exc}"}], "warnings": []}


def render(ir_path: Path, out_dir: Path, case_path: Optional[Path], strict: bool) -> int:
    out_dir.mkdir(parents=True, exist_ok=True)
    ir = load_json(ir_path)
    if not isinstance(ir, dict):
        raise ValueError("IR root must be a JSON object.")
    case = load_json(case_path) if case_path and case_path.is_file() else {}
    if isinstance(case, dict) and (case.get("case_id") or case.get("id")):
        ir["case_id"] = case.get("case_id") or case.get("id")
    layout_adjustments = layout_ir(ir)
    plan, route_warnings = route_edges(ir)
    expand_for_channels(ir)
    plan, route_warnings = route_edges(ir)  # re-route after any automatic geometry shift
    final_canvas_check(ir, plan)
    ir.pop("_preserve_positions", None)
    audit = validate_ir(ir, route_warnings)
    audit["layout_adjustments"] = layout_adjustments
    svg_path = out_dir / "diagram.svg"
    svg_path.write_text(build_svg(ir, plan), encoding="utf-8")
    write_json(out_dir / "ir.json", ir)
    rows = evidence_rows(ir)
    write_evidence(out_dir / "evidence_map.csv", rows)
    write_json(out_dir / "audit_report.json", audit)
    png_width = int(ir.get("metadata", {}).get("export", {}).get("png_width") or max(1600, int(ir["canvas"]["width"] * 1.5)))
    render_report = export_previews(svg_path, out_dir / "diagram.png", out_dir / "diagram.pdf", png_width)
    write_json(out_dir / "render_report.json", render_report)
    deliverables = [file_record(svg_path, "editable_source"), file_record(out_dir / "ir.json", "structured_ir"),
                    file_record(out_dir / "evidence_map.csv", "evidence_map"),
                    file_record(out_dir / "audit_report.json", "audit"),
                    file_record(out_dir / "render_report.json", "render_record")]
    for filename, role in (("diagram.png", "rendered_png"), ("diagram.pdf", "rendered_pdf")):
        path = out_dir / filename
        if path.is_file() and path.stat().st_size > 0:
            deliverables.append(file_record(path, role))
    limits: List[str] = []
    for item in audit["warnings"]:
        limits.append(f"Audit warning [{item['code']}]: {item['message']}")
    if render_report["status"] != "complete":
        limits.append("PNG and/or PDF preview was not produced by an available backend; inspect render_report.json attempts.")
    if audit["errors"]:
        limits.extend(f"Audit error [{item['code']}]: {item['message']}" for item in audit["errors"])
    status = "complete" if not audit["errors"] and render_report["status"] == "complete" else "partial"
    result: Dict[str, Any] = populate_contract_aliases(
        contract_seed(case.get("output_contract") if isinstance(case, dict) else None), ir, render_report)
    contract_keys = list(result.keys())
    result.update({
        "schema": RESULT_SCHEMA, "case_id": ir.get("case_id"), "status": status, "generated_at": utc_now(),
        "example": bool(str(ir.get("case_id", "")).startswith("synthetic-")),
        "task": ir.get("title"), "diagram_type": ir.get("diagram_type"),
        "main_result": {"title": ir.get("title"), "diagram_type": ir.get("diagram_type"),
                        "editable_source": "diagram.svg",
                        "png_preview": "diagram.png" if render_report["png"]["valid_signature"] else None,
                        "pdf_preview": "diagram.pdf" if render_report["pdf"]["valid_signature"] else None,
                        "node_count": len(ir.get("nodes", [])), "edge_count": len(ir.get("edges", [])),
                        "chart_series": len(ir.get("chart", {}).get("series", [])) if ir.get("chart") else 0},
        "inputs": {"ir": str(ir_path), "case": str(case_path) if case_path else None},
        "deliverables": deliverables,
        "evidence": {"map": "evidence_map.csv", "element_rows": len(rows), "missing_source": audit["missing_source"]},
        "sources": ir.get("metadata", {}).get("source_documents", []),
        "uncertainties": collect_uncertainties(ir),
        "conflicts": [item for item in collect_uncertainties(ir) if item.get("conflicts")],
        "changes": ir.get("changes", []) + [{"element_id": "layout", "action": "deterministic_layout",
                                             "reason": item, "recorded_at": utc_now()} for item in layout_adjustments],
        "render_checks": render_report,
        "audit": {"status": audit["status"], "errors": audit["errors"], "warnings": audit["warnings"],
                  "counts": audit["counts"]},
        "limits": limits,
    })
    unresolved = [key for key in contract_keys if result.get(key) in (None, "")]
    result["output_contract_fields"] = contract_keys
    result["output_contract_unresolved"] = unresolved
    if unresolved:
        result["status"] = "partial"
        result["limits"] = list(result["limits"]) + [
            "Output-contract fields require case-specific Agent completion: " + ", ".join(unresolved)]
    write_json(out_dir / "result.json", result)
    print(json.dumps({"status": result["status"], "output": str(out_dir), "audit_errors": len(audit["errors"]),
                      "audit_warnings": len(audit["warnings"]), "png": render_report["png"]["valid_signature"],
                      "pdf": render_report["pdf"]["valid_signature"],
                      "unresolved_contract_fields": unresolved}, ensure_ascii=False))
    if strict and result["status"] != "complete":
        return 2
    return 0


def write_failure_result(args: argparse.Namespace, exc: Exception) -> None:
    """Preserve an honest machine-readable failure without hiding an existing result."""
    if args.mode != "render":
        return
    out_dir = args.out
    result_path = out_dir / "result.json"
    if result_path.exists():
        return
    out_dir.mkdir(parents=True, exist_ok=True)
    case: Dict[str, Any] = {}
    ir: Dict[str, Any] = {}
    try:
        if args.case and args.case.is_file():
            loaded_case = load_json(args.case)
            case = loaded_case if isinstance(loaded_case, dict) else {}
    except Exception:
        case = {}
    try:
        if args.ir and args.ir.is_file():
            loaded_ir = load_json(args.ir)
            ir = loaded_ir if isinstance(loaded_ir, dict) else {}
    except Exception:
        ir = {}
    deliverables = []
    for filename, role in (("diagram.svg", "editable_source"), ("ir.json", "structured_ir"),
                           ("evidence_map.csv", "evidence_map"), ("audit_report.json", "audit"),
                           ("render_report.json", "render_record"), ("diagram.png", "rendered_png"),
                           ("diagram.pdf", "rendered_pdf")):
        path = out_dir / filename
        if path.is_file() and path.stat().st_size > 0:
            deliverables.append(file_record(path, role))
    usable = any(item["role"] in {"editable_source", "structured_ir"} for item in deliverables)
    result: Dict[str, Any] = contract_seed(case.get("output_contract"))
    contract_keys = list(result.keys())
    result.update({
        "schema": RESULT_SCHEMA,
        "case_id": case.get("case_id") or case.get("id") or ir.get("case_id"),
        "status": "partial" if usable else "failed",
        "generated_at": utc_now(),
        "main_result": None,
        "deliverables": deliverables,
        "sources": ir.get("metadata", {}).get("source_documents", []),
        "uncertainties": [],
        "changes": [],
        "render_checks": {"status": "failed", "error": f"{type(exc).__name__}: {exc}"},
        "limits": [f"Rendering stopped before completion: {type(exc).__name__}: {exc}"],
        "output_contract_fields": contract_keys,
        "output_contract_unresolved": [key for key in contract_keys if result.get(key) in (None, "")],
    })
    write_json(result_path, result)


def main() -> int:
    parser = argparse.ArgumentParser(description="Render or audit a source-bound scientific diagram IR.")
    parser.add_argument("--mode", choices=("render", "audit"), default="render")
    parser.add_argument("--ir", type=Path, help="Input sci-diagram-ir/1 JSON")
    parser.add_argument("--svg", type=Path, help="Existing SVG for --mode audit")
    parser.add_argument("--out", type=Path, default=Path("output"))
    parser.add_argument("--case", type=Path, help="Original case.json for case_id and output_contract")
    parser.add_argument("--report", type=Path, help="Audit output path for --mode audit")
    parser.add_argument("--strict", action="store_true", help="Return nonzero unless the render is complete")
    args = parser.parse_args()
    try:
        if args.mode == "audit":
            if not args.svg:
                parser.error("--mode audit requires --svg")
            report = audit_svg(args.svg)
            target = args.report or (args.out / "svg_audit.json")
            write_json(target, report)
            print(json.dumps({"status": report["status"], "report": str(target)}, ensure_ascii=False))
            return 2 if args.strict and report["status"] == "fail" else 0
        if not args.ir:
            parser.error("--mode render requires --ir")
        return render(args.ir, args.out, args.case, args.strict)
    except Exception as exc:
        try:
            write_failure_result(args, exc)
        except Exception as failure_exc:
            print(f"ERROR: additionally could not write result.json: {type(failure_exc).__name__}: {failure_exc}", file=sys.stderr)
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
