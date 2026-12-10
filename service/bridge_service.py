"""Board-level verdict for ``POST /bridge-scan``.

Ties the request parser (:mod:`service.bridge_protocol`), the board expansion
(:mod:`service.bridge`), the bridge-scan Verilog engine
(:mod:`service.bridge_engine`) and the standalone read-line engine together.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from .bridge import (
    BoardRow, BridgeModel, BridgeTrace, board_first_bridge, row_boundaries,
    vector_stream,
)
from .bridge_engine import BridgeRunResult, bridge_verilog_engine
from .bridge_protocol import BridgeRequest, parse_bridge_payload
from .engine import EngineError


def _to_board_rows(req: BridgeRequest) -> List[BoardRow]:
    return [
        BoardRow(
            main_clk=row.main_clk,
            backup_clk=row.backup_clk,
            read_req=row.read_req,
            reset=row.reset,
            ink_beats=row.ink_beats(),
            accept=row.accept,
            rescan=row.rescan,
        )
        for row in req.rows
    ]


def _python_run(rows: List[BoardRow],
                boundaries: List[Tuple[int, int, int]]) -> BridgeRunResult:
    model = BridgeModel()
    stream = vector_stream(rows)
    trace = BridgeTrace()
    summaries: List[Dict[str, Any]] = []
    ends = {end: idx for idx, _start, end in boundaries}
    for beat, vec in enumerate(stream):
        snap = model.step(
            rst=vec["global_rst"],
            read_req=vec["read_req"],
            shift_clk=vec["shift_clk"],
            line_done=vec["line_done"],
            ink_bit=vec["ink_bit"],
            row_accept=vec["row_accept"],
            row_rescan=vec["row_rescan"],
        )
        trace.can_read.append(snap["can_read"])
        trace.bridge_row.append(snap["bridge_row"])
        trace.rows_accepted.append(snap["rows_accepted"])
        trace.overflow.append(snap["overflow"])
        trace.sample_count.append(snap["sample_count"])
        trace.last_ink_mask.append(snap["last_ink_mask"])
        trace.shift_clk.append(vec["shift_clk"])
        trace.line_done.append(vec["line_done"])
        if beat in ends:
            summaries.append({
                "index": ends[beat],
                "rescan": 1 if rows[ends[beat] - 1].rescan else 0,
                "accept": 0 if rows[ends[beat] - 1].rescan else 1,
                "can_read": snap["can_read"],
                "bridge_row": snap["bridge_row"],
                "rows_accepted": snap["rows_accepted"],
                "last_ink_mask": snap["last_ink_mask"],
                "sample_count": snap["sample_count"],
                "overflow": snap["overflow"],
                "beat": beat,
            })
    return BridgeRunResult(
        engine="python-reference",
        trace=trace,
        rows=summaries,
        beats=len(stream),
    )


def run_bridge_request(body: Any) -> Dict[str, Any]:
    """Parse + simulate one ``/bridge-scan`` request; returns the response body."""
    req = parse_bridge_payload(body)
    rows = _to_board_rows(req)
    boundaries = row_boundaries(rows)
    stream = vector_stream(rows)

    warnings: List[str] = list(req.warnings)
    pref = (req.engine_pref or "auto").lower()

    result: Optional[BridgeRunResult] = None
    if pref == "verilog":
        result = bridge_verilog_engine.run(stream, boundaries)
    elif pref == "auto":
        if bridge_verilog_engine.available:
            try:
                result = bridge_verilog_engine.run(stream, boundaries)
            except EngineError as exc:
                warnings.append(
                    "Verilog engine unavailable, fell back to Python "
                    f"reference: {exc}")
        else:
            warnings.append(
                "iverilog not found on PATH; using Python cycle-accurate "
                "reference model")
    if result is None:
        result = _python_run(rows, boundaries)

    warnings.extend(result.warnings)

    # Independent cross-check: full-history connectivity over accepted rows.
    accepted_rows = [row.ink for row in req.rows if not row.rescan]
    truth = board_first_bridge(accepted_rows)
    first_bridge = result.trace.bridge_row[-1] if result.trace.bridge_row else 0
    if first_bridge != truth:
        warnings.append(
            f"model first bridge row {first_bridge} != independent "
            f"full-history check {truth}")

    rows_out: List[Dict[str, Any]] = []
    for i, row in enumerate(req.rows):
        summary = result.rows[i] if i < len(result.rows) else {}
        rows_out.append({
            "index": row.index,
            "rescan": 1 if row.rescan else 0,
            "counted": 0 if row.rescan else 1,
            "ink": row.ink,
            "ink_mask": _mask(row.ink),
            "rows_accepted": summary.get("rows_accepted", 0),
            "bridge_row": summary.get("bridge_row", 0),
            "can_read": summary.get("can_read", 1),
            "sample_count": summary.get("sample_count", 0),
            "beat": summary.get("beat", summary.get("settle_beat")),
            "provided_clocks": bool(row.provided_clocks),
        })

    trace = result.trace
    done_beats = [i for i, v in enumerate(trace.line_done) if v]
    rows_accepted = trace.rows_accepted[-1] if trace.rows_accepted else 0
    return {
        "ok": True,
        "service": "bridge-scan-inspection",
        "module": "bridge_scan",
        "engine": result.engine,
        "beats": result.beats,
        "rows_submitted": len(req.rows),
        "rows_accepted": rows_accepted,
        "first_bridge_row": first_bridge,
        "bridge_row": first_bridge,
        "overflow": trace.overflow[-1] if trace.overflow else 0,
        "max_rows": req.max_rows,
        # Per-beat module simulation of the can-read gate (same length as
        # ``beats``); the full output set is grouped under ``trace``.
        "can_read": trace.can_read,
        "rows": rows_out,
        "trace": {
            "can_read": trace.can_read,
            "bridge_row": trace.bridge_row,
            "rows_accepted": trace.rows_accepted,
            "overflow": trace.overflow,
            "sample_count": trace.sample_count,
            "last_ink_mask": trace.last_ink_mask,
            "shift_clk": trace.shift_clk,
            "line_done": trace.line_done,
        },
        "counts": {
            "beats": result.beats,
            "rows_submitted": len(req.rows),
            "rows_accepted": rows_accepted,
            "rescans": sum(1 for row in req.rows if row.rescan),
            "line_done_beats": done_beats,
        },
        "warnings": warnings,
    }


def _mask(ink: List[int]) -> int:
    m = 0
    for i, v in enumerate(ink):
        if v:
            m |= 1 << i
    return m
