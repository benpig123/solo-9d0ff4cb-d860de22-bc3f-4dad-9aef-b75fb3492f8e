"""Cycle-accurate simulation of the delivered ``rtl/bridge_scan.v`` (+ read_line).

The board is first expanded into a flat per-beat vector stream
(:func:`service.bridge.vector_stream`), then those exact vectors are handed to
Icarus Verilog running ``sim/tb_bridge_scan.v``.  The RTL's per-beat outputs are
cross-checked against the Python twin (:class:`service.bridge.BridgeModel`);
a mismatch is reported in ``warnings`` instead of being silently propagated.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .bridge import BridgeModel, BridgeTrace, vector_stream
from .engine import EngineError, find_iverilog

REPO_ROOT = Path(__file__).resolve().parent.parent
RTL_FILES = (
    REPO_ROOT / "rtl" / "read_line.v",
    REPO_ROOT / "rtl" / "bridge_scan.v",
    REPO_ROOT / "rtl" / "run_bridge_scan.v",
)
TB_FILE = REPO_ROOT / "sim" / "tb_bridge_scan.v"


@dataclass
class BridgeRunResult:
    engine: str
    trace: BridgeTrace
    rows: List[Dict[str, Any]]
    beats: int
    warnings: List[str] = field(default_factory=list)


def _fmt_vectors(stream: Sequence[Dict[str, Any]],
                 boundaries: Sequence[Tuple[int, int, int]]) -> str:
    starts = {s: idx for idx, s, _e in boundaries}
    ends = {e: idx for idx, _s, e in boundaries}
    lines = []
    for beat, vec in enumerate(stream):
        vals = [
            1 if vec["global_rst"] else 0,
            1 if vec["read_rst"] else 0,
            1 if vec["read_req"] else 0,
            1 if vec["main_clk"] else 0,
            1 if vec["backup_clk"] else 0,
            1 if vec["ink_bit"] else 0,
            1 if vec["row_accept"] else 0,
            1 if vec["row_rescan"] else 0,
            1 if beat in starts else 0,
            1 if beat in ends else 0,
            ends.get(beat, 0),
            0,
        ]
        lines.append(" ".join(str(v) for v in vals))
    return "\n".join(lines) + "\n"


class BridgeVerilogEngine:
    """Compile-once, run-many Icarus backend for ``run_bridge_scan``."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._compile_lock = threading.Lock()
        self._vvp: Optional[str] = None
        self._cache_dir: Optional[str] = None
        self.iverilog, self.vvp = find_iverilog()

    @property
    def available(self) -> bool:
        return (self.iverilog is not None and self.vvp is not None
                and all(p.exists() for p in RTL_FILES) and TB_FILE.exists())

    def _ensure_compiled(self) -> str:
        if self._vvp is not None:
            return self._vvp
        with self._compile_lock:
            if self._vvp is not None:
                return self._vvp
            if not self.available:
                raise EngineError(
                    "iverilog/vvp not found or bridge RTL/sim files missing; "
                    "set READ_LINE_IVERILOG or use engine=python")
            assert self.iverilog and self.vvp
            cache_dir = tempfile.mkdtemp(prefix="bridge_ivl_")
            vvp_path = str(Path(cache_dir) / "bridge_scan_sim.vvp")
            cmd = [self.iverilog, "-g2012", "-o", vvp_path]
            cmd += [str(p) for p in RTL_FILES] + [str(TB_FILE)]
            proc = subprocess.run(cmd, capture_output=True, text=True,
                                  timeout=120)
            if proc.returncode != 0 or not Path(vvp_path).exists():
                shutil.rmtree(cache_dir, ignore_errors=True)
                raise EngineError(
                    f"iverilog compile failed (rc={proc.returncode})\n"
                    f"cmd: {' '.join(cmd)}\n"
                    f"stdout: {proc.stdout[-2000:]}\n"
                    f"stderr: {proc.stderr[-2000:]}")
            self._cache_dir = cache_dir
            self._vvp = vvp_path
            return vvp_path

    def run(self, stream: Sequence[Dict[str, Any]],
            boundaries: Sequence[Tuple[int, int, int]]) -> BridgeRunResult:
        vvp_path = self._ensure_compiled()
        with self._lock:
            work = tempfile.mkdtemp(prefix="req_", dir=self._cache_dir)
            try:
                vec_path = Path(work) / "vectors.txt"
                trace_path = Path(work) / "trace.txt"
                summary_path = Path(work) / "summary.txt"
                vec_path.write_text(_fmt_vectors(stream, boundaries),
                                    encoding="ascii")
                cmd = [
                    self.vvp, vvp_path,
                    f"+VECTORS={vec_path}",
                    f"+TRACE={trace_path}",
                    f"+SUMMARY={summary_path}",
                ]
                proc = subprocess.run(cmd, capture_output=True, text=True,
                                      timeout=120, cwd=work)
                if proc.returncode != 0:
                    raise EngineError(
                        f"vvp run failed (rc={proc.returncode})\n"
                        f"stdout: {proc.stdout[-2000:]}\n"
                        f"stderr: {proc.stderr[-2000:]}")
                if not trace_path.exists():
                    raise EngineError(
                        f"testbench produced no trace; {proc.stdout[-500:]}")

                trace = _parse_trace(trace_path, len(stream))
                warnings: List[str] = []
                twin = _twin_trace(stream)
                mismatch = _compare(trace, twin)
                if mismatch:
                    warnings.append(
                        "RTL/Python bridge trace mismatch: "
                        + "; ".join(mismatch[:3]))
                return BridgeRunResult(
                    engine="verilog-iverilog",
                    trace=trace,
                    rows=_parse_summary(summary_path),
                    beats=len(stream),
                    warnings=warnings,
                )
            finally:
                shutil.rmtree(work, ignore_errors=True)


def _parse_trace(path: Path, expected: int) -> BridgeTrace:
    trace = BridgeTrace()
    for lineno, line in enumerate(path.read_text().splitlines()):
        parts = line.split()
        if len(parts) != 9:
            raise EngineError(f"bad trace line {lineno}: {line!r}")
        beat, cr, br, ra, ov, sc, sh, ld, mask = (int(p) for p in parts)
        trace.can_read.append(cr)
        trace.bridge_row.append(br)
        trace.rows_accepted.append(ra)
        trace.overflow.append(ov)
        trace.sample_count.append(sc)
        trace.shift_clk.append(sh)
        trace.line_done.append(ld)
        trace.last_ink_mask.append(mask)
    if len(trace.can_read) != expected:
        raise EngineError(
            f"trace length {len(trace.can_read)} != vector beats {expected}")
    return trace


def _parse_summary(path: Path) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for line in path.read_text().splitlines():
        parts = line.split()
        if len(parts) != 11:
            continue
        (idx, cr, br, ra, ov, sc, ld, mask, beat, acc, rsc) = (
            int(p) for p in parts)
        rows.append({
            "index": idx,
            "can_read": cr,
            "bridge_row": br,
            "rows_accepted": ra,
            "overflow": ov,
            "sample_count": sc,
            "line_done": ld,
            "last_ink_mask": mask,
            "beat": beat,
            "accept": acc,
            "rescan": rsc,
        })
    return rows


def _twin_trace(stream: Sequence[Dict[str, Any]]) -> BridgeTrace:
    model = BridgeModel()
    trace = BridgeTrace()
    for vec in stream:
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
    return trace


def _compare(a: BridgeTrace, b: BridgeTrace) -> List[str]:
    errs: List[str] = []
    for name in ("can_read", "bridge_row", "rows_accepted", "overflow",
                 "sample_count", "last_ink_mask"):
        av = getattr(a, name)
        bv = getattr(b, name)
        for i, (x, y) in enumerate(zip(av, bv)):
            if x != y:
                errs.append(f"{name} beat {i}: verilog={x} python={y}")
                break
        if len(av) != len(bv):
            errs.append(f"{name} length {len(av)} vs {len(bv)}")
    return errs


bridge_verilog_engine = BridgeVerilogEngine()
