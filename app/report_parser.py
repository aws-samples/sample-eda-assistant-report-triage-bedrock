"""
ChipAssist — report parser module

Turns raw EDA reports into the one-line violation records that
classifier.py reads (lines starting with rule= / type=).

Supported inputs (auto-detected)
  DRC  - Calibre ASCII results database (.rdb / .db)
       - Calibre DRC summary report ("RULECHECK ... TOTAL Result Count = N")
  STA  - PrimeTime / Tempus `report_timing` path reports (setup = max, hold = min)
       - PrimeTime `report_constraint -all_violators` (max_transition, max_capacitance)

Pure Python, no AWS dependencies, so it runs locally and inside Lambda.

CLI
    python report_parser.py samples/calibre_drc.rdb
    python report_parser.py samples/pt_timing.rpt --json
"""

from __future__ import annotations

import json
import re
import sys
from dataclasses import asdict, dataclass, field
from typing import Optional


@dataclass
class Violation:
    kind: str                 # "drc" or "timing"
    record: str               # one-line text record for classifier.py
    fields: dict = field(default_factory=dict)


# ===========================================================================
# DRC: Calibre ASCII results database
#   <topcell> <precision>
#   <rulecheck name>
#   <count> <orig count> <num comment lines> <date...>
#   <comment lines...>
#   p <ordinal> <num vertices>   followed by "x y" lines
#   e <ordinal> <num edges>      followed by "x1 y1 x2 y2" lines
# ===========================================================================
_RESULT_HDR = re.compile(r"^([pe])\s+(\d+)\s+(\d+)\s*$")
_LAYER = re.compile(r"^([A-Za-z]+\d*)")


def _layer_from_rule(rule: str) -> str:
    # Antenna rules are named ANT.<layer>.<x> or SKY130 ar_q.<layer>.1; layer is the second token
    parts = rule.split(".")
    if parts[0].upper() in ("ANT", "ANTENNA", "AR", "AR_Q") and len(parts) > 1:
        rule = parts[1]
    m = _LAYER.match(rule)
    if not m:
        return ""
    layer = m.group(1).upper()
    return "M" + layer[3:] if layer.startswith("MET") and layer[3:].isdigit() else layer  # SKY130 met2 -> M2


def parse_calibre_rdb(text: str, max_locations: int = 5) -> list[Violation]:
    lines = [ln.rstrip() for ln in text.splitlines()]
    if not lines:
        return []
    try:
        precision = float(lines[0].split()[1])
    except (IndexError, ValueError):
        raise ValueError("Not a Calibre ASCII RDB: first line must be '<topcell> <precision>'")

    out: list[Violation] = []
    i = 1
    while i < len(lines):
        rule = lines[i].strip()
        if not rule:
            i += 1
            continue
        try:
            counts = lines[i + 1].split()
            count, n_comments = int(counts[0]), int(counts[2])
        except (IndexError, ValueError):
            raise ValueError(f"Malformed rulecheck header near line {i + 1}: {rule!r}")
        comments = lines[i + 2:i + 2 + n_comments]
        desc = next((c.strip() for c in reversed(comments)
                     if c.strip() and not c.lower().startswith("rule file")), "")
        i += 2 + n_comments

        # Results for this rulecheck
        locations: list[tuple[float, float]] = []
        while i < len(lines):
            m = _RESULT_HDR.match(lines[i].strip())
            if not m:
                break
            n = int(m.group(3))
            coord_lines = lines[i + 1:i + 1 + n]
            nums = [float(v) for ln in coord_lines for v in ln.split()]
            if len(nums) >= 2 and len(locations) < max_locations:
                locations.append((round(nums[0] / precision, 3), round(nums[1] / precision, 3)))
            i += 1 + n

        if count == 0:
            continue
        layer = _layer_from_rule(rule)
        at = f" at ({locations[0][0]}, {locations[0][1]})" if locations else ""
        rec = f"rule={rule}" + (f" '{desc}'" if desc else "") + \
              (f" layer={layer}" if layer else "") + at + f" count={count}"
        out.append(Violation("drc", rec, {"rule": rule, "description": desc, "layer": layer,
                                          "count": count, "locations": locations}))
    return out


# ===========================================================================
# DRC: Calibre summary report
#   RULECHECK M1.S.1 ............................ TOTAL Result Count = 2   (2)
# ===========================================================================
_SUMMARY = re.compile(r"^\s*RULECHECK\s+(\S+)\s+\.*\s*TOTAL Result Count\s*=\s*(\d+)", re.I)


def parse_calibre_summary(text: str) -> list[Violation]:
    out = []
    for ln in text.splitlines():
        m = _SUMMARY.match(ln)
        if m and int(m.group(2)) > 0:
            rule, count = m.group(1), int(m.group(2))
            layer = _layer_from_rule(rule)
            rec = f"rule={rule}" + (f" layer={layer}" if layer else "") + f" count={count}"
            out.append(Violation("drc", rec, {"rule": rule, "layer": layer, "count": count}))
    return out


# ===========================================================================
# STA: report_timing paths
# ===========================================================================
_START = re.compile(r"^\s*Startpoint:\s*(\S+)")
_END = re.compile(r"^\s*Endpoint:\s*(\S+)")
_CLOCKED = re.compile(r"clocked by\s+(\S+?)\)")
_PTYPE = re.compile(r"^\s*Path Type:\s*(max|min)", re.I)
_CLK_EDGE = re.compile(r"^\s*clock\s+(\S+)\s+\((rise|fall) edge\)\s+(-?[\d.]+)\s+(-?[\d.]+)")
_CELL_PIN = re.compile(r"^\s*(\S+)/[^/\s]+\s+\(([^)]+)\)")
_SLACK = re.compile(r"^\s*slack\s+\((VIOLATED|MET)[^)]*\)\s+(-?[\d.]+)", re.I)


def parse_timing_paths(text: str, only_violated: bool = True) -> list[Violation]:
    out: list[Violation] = []
    blocks = re.split(r"(?=^\s*Startpoint:)", text, flags=re.M)
    for blk in blocks:
        lines = blk.splitlines()
        sm = next((_START.match(l) for l in lines if _START.match(l)), None)
        if not sm:
            continue
        em = next((_END.match(l) for l in lines if _END.match(l)), None)
        pm = next((_PTYPE.match(l) for l in lines if _PTYPE.match(l)), None)
        slm = next((_SLACK.match(l) for l in lines if _SLACK.match(l)), None)
        if not (em and slm):
            continue
        slack = float(slm.group(2))
        if only_violated and slack >= 0:
            continue
        ptype = "hold" if pm and pm.group(1).lower() == "min" else "setup"

        # Capture clock: the endpoint's "clocked by"
        clocks = [c.group(1) for l in lines for c in [_CLOCKED.search(l)] if c]
        clock = clocks[-1] if clocks else ""

        # Period = capture edge time - launch edge time (setup paths)
        edges = [float(m.group(4)) for l in lines for m in [_CLK_EDGE.match(l)] if m]
        period = round(edges[1] - edges[0], 3) if len(edges) >= 2 and ptype == "setup" else None

        # Logic levels: distinct cell instances on the data path, minus start/end flops
        arrival_part = blk.split("data arrival time")[0]
        insts = []
        for l in arrival_part.splitlines():
            m = _CELL_PIN.match(l)
            if m and m.group(1) not in insts:
                insts.append(m.group(1))
        levels = max(len(insts) - 2, 0) if insts else None

        rec = (f"type={ptype} startpoint={sm.group(1)} endpoint={em.group(1)}"
               + (f" clock={clock}" if clock else "")
               + (f" period={period}ns" if period else "")
               + f" slack={slack:.3f}ns"
               + (f" logic_levels={levels}" if levels is not None and ptype == "setup" else ""))
        out.append(Violation("timing", rec, {"type": ptype, "startpoint": sm.group(1),
                                             "endpoint": em.group(1), "clock": clock,
                                             "period_ns": period, "slack_ns": slack,
                                             "logic_levels": levels}))
    return out


# ===========================================================================
# STA: report_constraint -all_violators (max_transition / max_capacitance)
#   <pin or net>   <required>   <actual>   <slack>  (VIOLATED)
# ===========================================================================
_SECTION = re.compile(r"^\s*(max_transition|max_capacitance|max_fanout|min_delay|max_delay)\b", re.I)
_ROW = re.compile(r"^\s*(\S+)\s+(-?[\d.]+)\s+(-?[\d.]+)\s+(-?[\d.]+)\s*\(VIOLATED", re.I)


def parse_constraint_report(text: str) -> list[Violation]:
    out: list[Violation] = []
    section = None
    for ln in text.splitlines():
        sm = _SECTION.match(ln)
        if sm and not _ROW.match(ln):
            section = sm.group(1).lower()
            continue
        rm = _ROW.match(ln)
        if not rm or section not in ("max_transition", "max_capacitance"):
            continue
        name, req, act, slack = rm.group(1), float(rm.group(2)), float(rm.group(3)), float(rm.group(4))
        if section == "max_transition":
            key = "pin" if "/" in name else "net"
            rec = f"type=max_transition {key}={name} required={req:.3f}ns actual={act:.3f}ns"
        else:
            key = "pin" if "/" in name else "net"
            rec = f"type=max_capacitance {key}={name} limit={req:.3f}pF actual={act:.3f}pF"
        out.append(Violation("timing", rec, {"type": section, key: name, "required": req,
                                             "actual": act, "slack": slack}))
    return out


# ===========================================================================
# Auto-detection
# ===========================================================================
def detect_format(text: str) -> str:
    head = text[:20000]
    if "Startpoint:" in head:
        return "pt_timing"
    if re.search(r"^\s*(max_transition|max_capacitance)\b", head, re.M) and "VIOLATED" in head:
        return "pt_constraint"
    if re.search(r"RULECHECK\s+\S+.*TOTAL Result Count", head):
        return "calibre_summary"
    first = head.splitlines()[0].split() if head.strip() else []
    if len(first) == 2 and first[1].replace(".", "").isdigit():
        return "calibre_rdb"
    return "unknown"


def parse_report(text: str) -> tuple[str, list[Violation]]:
    """Detect the format and parse. Returns (format, violations)."""
    fmt = detect_format(text)
    if fmt == "pt_timing":
        # A timing report can also contain report_constraint output
        return fmt, parse_timing_paths(text) + parse_constraint_report(text)
    if fmt == "pt_constraint":
        return fmt, parse_constraint_report(text)
    if fmt == "calibre_summary":
        return fmt, parse_calibre_summary(text)
    if fmt == "calibre_rdb":
        return fmt, parse_calibre_rdb(text)
    return fmt, []


def to_records(violations: list[Violation]) -> str:
    return "\n".join(v.record for v in violations) + ("\n" if violations else "")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("usage: python report_parser.py <report file> [--json]")
        sys.exit(1)
    with open(sys.argv[1], encoding="utf-8", errors="replace") as f:
        fmt, vios = parse_report(f.read())
    print(f"# format={fmt} violations={len(vios)}", file=sys.stderr)
    if "--json" in sys.argv:
        print(json.dumps([asdict(v) for v in vios], indent=2))
    else:
        print(to_records(vios), end="")
