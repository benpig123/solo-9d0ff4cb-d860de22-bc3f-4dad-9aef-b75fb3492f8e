"""Request parsing for ``POST /bridge-scan``.

Canonical request body::

    {
      "rows": [
        {"main_clk": [...], "backup_clk": [...], "read_req": [...],
         "ink": [0, 1, 1, 0, 0, 0, 0, 0], "rescan": false},
        ...
      ],
      "max_rows": 64,              # optional, capped at 64
      "engine": "auto"              # auto | verilog | python
    }

Every entry is one trial read of one line (one ``POST /read-line`` worth of
clock/pulse data) plus that line's eight ink bits.  ``rows`` may also be a
list of bare 8-bit ink rows (clock fields are then generated internally), and
the ink row may live under ``ink``/``ink_bits``/``pixels``/``bits``/``row``.

If the inspector already has the per-beat ink trace (the level seen at each
monitoring beat), ``ink_signal``/``ink_beats``/``ink_trace`` can carry it
instead; its length must equal the row's read-line beat count.

``rescan`` (aliases ``retry``/``reread``/``redo``) marks the line as a rescan:
the module reads it in place, the eight columns are discarded, they consume no
row number and never take part in the bridge decision.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import scenarios

MAX_ROWS = 64
_HARD_ROW_CAP = 256          # protocol-level reject threshold (not a silent cap)
_MAX_BEATS_PER_ROW = 20000

_INK_KEYS = ("ink", "ink_bits", "ink_row", "pixels", "bits", "row", "cells",
             "ink_pixels", "ink_mask", "dots")
_INK_SIGNAL_KEYS = ("ink_signal", "ink_beats", "ink_trace", "ink_per_beat",
                    "ink_levels", "ink_seq")
_ACCEPT_KEYS = ("accept", "row_accept", "keep", "answer")
_RESCAN_KEYS = ("rescan", "re_scan", "retry", "reread", "re_read", "redo",
                "rescan_flag")
_ROWS_KEYS = ("rows", "lines", "board", "reads", "row_records", "scans")
_ENGINE_KEYS = ("engine", "simulator", "backend")


class BridgeProtocolError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


@dataclass
class BridgeRow:
    index: int                    # 1-based submission order
    ink: List[int]                # 8 bits, left-to-right
    rescan: bool                  # True => discard, no row number
    accept: bool = True           # only meaningful when rescan is False
    main_clk: List[int] = field(default_factory=list)
    backup_clk: List[int] = field(default_factory=list)
    read_req: List[int] = field(default_factory=list)
    reset: Optional[List[int]] = None
    provided_clocks: bool = False
    ink_signal: Optional[List[int]] = None

    def ink_beats(self) -> List[int]:
        """Per-beat ``ink_bit``: each bit is held over its shift pulse.

        ``read_line`` presents ``shift_clk`` as a register, so the bridge
        module observes a shift rising edge one monitoring beat after the
        read-line trace's rising index.  The ink source holds the pixel's
        level for the whole high phase (two beats), which covers both the
        rise beat and the beat on which the bridge samples it.

        A per-beat ink signal supplied in the request is used verbatim.
        """
        from .reference import simulate
        n = len(self.main_clk)
        if self.ink_signal is not None:
            return list(self.ink_signal)
        rst = self.reset if self.reset is not None else [
            1 if i == 0 else 0 for i in range(n)]
        trace = simulate(self.read_req, self.main_clk, self.backup_clk, rst)
        out = [0] * n
        prev = 0
        k = 0
        for i in range(n):
            if trace.shift_clk[i] and not prev and k < len(self.ink):
                out[i] = self.ink[k]
                if i + 1 < n:
                    out[i + 1] = self.ink[k]
                k += 1
            prev = trace.shift_clk[i]
        return out


@dataclass
class BridgeRequest:
    rows: List[BridgeRow]
    max_rows: int = MAX_ROWS
    engine_pref: str = "auto"
    warnings: List[str] = field(default_factory=list)


def _as_bit(value: Any, where: str) -> int:
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, int) and value in (0, 1):
        return value
    if isinstance(value, float) and value.is_integer() and int(value) in (0, 1):
        return int(value)
    if isinstance(value, str) and value in ("0", "1"):
        return int(value)
    raise BridgeProtocolError(f"{where}={value!r} is not a binary level (0 or 1)")


def _ink_row(value: Any, where: str, cols: int = 8) -> List[int]:
    if isinstance(value, int) and not isinstance(value, bool):
        if value < 0 or value >= (1 << cols):
            raise BridgeProtocolError(
                f"{where}={value} does not fit in {cols} ink bits")
        return [(value >> i) & 1 for i in range(cols)]
    if isinstance(value, str):
        cleaned = value.replace(" ", "").replace(",", "").replace("_", "")
        if any(ch not in "01" for ch in cleaned):
            raise BridgeProtocolError(
                f"{where} bitstring must contain only '0'/'1'")
        if len(cleaned) != cols:
            raise BridgeProtocolError(
                f"{where} bitstring must have exactly {cols} bits "
                f"(got {len(cleaned)})")
        return [int(ch) for ch in cleaned]
    if isinstance(value, dict):
        for k in _INK_KEYS:
            if k in value:
                return _ink_row(value[k], f"{where}.{k}", cols)
        raise BridgeProtocolError(f"{where} object has no ink field "
                                  f"(expected one of {_INK_KEYS})")
    if not isinstance(value, (list, tuple)):
        raise BridgeProtocolError(
            f"{where} must be a list of {cols} ink bits, a bitstring, or an "
            "integer mask")
    if len(value) != cols:
        raise BridgeProtocolError(
            f"{where} has {len(value)} ink bits; exactly {cols} are required")
    return [_as_bit(v, f"{where}[{i}]") for i, v in enumerate(value)]


def _flag(obj: Dict[str, Any], keys: Sequence[str]) -> Optional[bool]:
    for k in keys:
        if k in obj and obj[k] is not None:
            v = obj[k]
            if isinstance(v, bool):
                return v
            if isinstance(v, int) and v in (0, 1):
                return bool(v)
            if isinstance(v, str) and v.strip().lower() in (
                    "1", "true", "yes", "y", "on", "rescan", "retry"):
                return True
            if isinstance(v, str) and v.strip().lower() in (
                    "0", "false", "no", "n", "off", "accept", "ok"):
                return False
            raise BridgeProtocolError(
                f"field {k!r}={v!r} is not a boolean")
    return None


def _find_rows(body: Dict[str, Any]) -> Any:
    for k in _ROWS_KEYS:
        if k in body:
            return body[k]
    lower = {str(k).lower(): v for k, v in body.items()}
    for k in _ROWS_KEYS:
        if k in lower:
            return lower[k]
    return None


def _generate_clocks(accept: bool, rescan: bool) -> Tuple[List[int], List[int], List[int]]:
    """Internal read-line clock schedule for a row without submitted clocks.

    ``normal_main`` is exactly 8 clean main-clock pulses (done at beat 47).
    """
    sc = scenarios.build_scenario("normal_main", n=60)
    return sc.main_clk, sc.backup_clk, sc.read_req


def _build_row_clocks(row_obj: Dict[str, Any], where: str,
                      warnings: List[str]) -> Tuple[List[int], List[int],
                                                      List[int], Optional[List[int]],
                                                      bool]:
    main_val = row_obj.get("main_clk", row_obj.get("main"))
    backup_val = row_obj.get("backup_clk", row_obj.get("backup"))
    req_val = row_obj.get("read_req", row_obj.get("read_pulse"))
    rst_val = row_obj.get("reset", row_obj.get("rst"))

    if main_val is None and backup_val is None:
        main, backup, req = _generate_clocks(True, False)
        return list(main), list(backup), list(req), None, False
    if main_val is None or backup_val is None:
        raise BridgeProtocolError(
            f"{where} must provide both main_clk and backup_clk")

    from .protocol import _binary_seq, _expand_pulse
    main = _binary_seq(main_val, f"{where}.main_clk")
    backup = _binary_seq(backup_val, f"{where}.backup_clk")
    if len(main) != len(backup):
        raise BridgeProtocolError(
            f"{where}: main_clk length {len(main)} != backup_clk length "
            f"{len(backup)}")
    if len(main) > _MAX_BEATS_PER_ROW:
        raise BridgeProtocolError(
            f"{where}: {len(main)} beats > limit {_MAX_BEATS_PER_ROW}")
    req = _expand_pulse(req_val, len(main))
    if req is None:
        req = [0] * len(main)
        if len(main) > 1:
            req[1] = 1
        warnings.append(f"{where}: read_req omitted; pulse at beat 1")
    elif len(req) != len(main):
        raise BridgeProtocolError(f"{where}: read_req length mismatch")
    reset = None
    if rst_val is not None:
        reset = _binary_seq(rst_val, f"{where}.reset")
        if len(reset) != len(main):
            raise BridgeProtocolError(
                f"{where}: reset length must match clock sequences")
    return main, backup, req, reset, True


def parse_bridge_payload(body: Any) -> BridgeRequest:
    warnings: List[str] = []

    if isinstance(body, list):
        body = {"rows": body}
    if not isinstance(body, dict):
        raise BridgeProtocolError("request body must be a JSON object")

    raw_rows = _find_rows(body)
    if raw_rows is None:
        raise BridgeProtocolError(
            "missing required field 'rows' (a list of per-line trial reads)")
    if not isinstance(raw_rows, list):
        raise BridgeProtocolError("field 'rows' must be a list")
    if len(raw_rows) == 0:
        raise BridgeProtocolError("field 'rows' is empty")
    if len(raw_rows) > _HARD_ROW_CAP:
        raise BridgeProtocolError(
            f"board has {len(raw_rows)} submitted rows > protocol limit "
            f"{_HARD_ROW_CAP}")

    max_rows = MAX_ROWS
    if "max_rows" in body and body["max_rows"] is not None:
        mr = body["max_rows"]
        if not isinstance(mr, int) or isinstance(mr, bool) or mr < 1:
            raise BridgeProtocolError("max_rows must be a positive integer")
        if mr > MAX_ROWS:
            warnings.append(f"max_rows {mr} capped at {MAX_ROWS}")
            mr = MAX_ROWS
        max_rows = mr

    eng = "auto"
    for k in _ENGINE_KEYS:
        if k in body and body[k] is not None:
            v = body[k]
            if not isinstance(v, str) or v.lower() not in (
                    "auto", "verilog", "python", "iverilog"):
                raise BridgeProtocolError(
                    "engine must be one of auto|verilog|python")
            eng = "verilog" if v.lower() in ("verilog", "iverilog") else v.lower()
            break

    rows: List[BridgeRow] = []
    for idx, raw in enumerate(raw_rows):
        where = f"rows[{idx}]"
        if isinstance(raw, dict):
            row_obj = raw
        elif isinstance(raw, (list, tuple, str, int)):
            row_obj = {"ink": raw}
        else:
            raise BridgeProtocolError(f"{where} must be an object or ink row")

        # Embedded per-row read-line data is accepted but optional.
        ink_val = None
        for k in _INK_KEYS:
            if k in row_obj and row_obj[k] is not None:
                ink_val = row_obj[k]
                break
        if ink_val is None:
            raise BridgeProtocolError(
                f"{where} is missing the 8-bit ink row "
                f"(one of {', '.join(_INK_KEYS)})")
        ink = _ink_row(ink_val, f"{where}.ink")

        ink_signal: Optional[List[int]] = None
        for k in _INK_SIGNAL_KEYS:
            if k in row_obj and row_obj[k] is not None:
                from .protocol import _binary_seq
                ink_signal = _binary_seq(row_obj[k], f"{where}.{k}")
                break

        rescan = _flag(row_obj, _RESCAN_KEYS)
        accept = _flag(row_obj, _ACCEPT_KEYS)
        rescan_b = bool(rescan) if rescan is not None else False
        if rescan_b and accept:
            warnings.append(
                f"{where}: both accept and rescan set; rescan wins")
        accept_b = True if accept is None else bool(accept)
        if accept is False and not rescan_b:
            # An explicitly rejected line without a rescan marker is read in
            # place again; treat it as a rescan so it consumes no row number.
            rescan_b = True

        main, backup, req, reset, provided = _build_row_clocks(
            row_obj, where, warnings)
        if ink_signal is not None and len(ink_signal) != len(main):
            raise BridgeProtocolError(
                f"{where}: ink signal length {len(ink_signal)} must match "
                f"the read-line beats {len(main)}")

        rows.append(BridgeRow(
            index=idx + 1,
            ink=ink,
            rescan=rescan_b,
            accept=accept_b,
            main_clk=list(main),
            backup_clk=list(backup),
            read_req=list(req),
            reset=reset,
            provided_clocks=provided,
            ink_signal=ink_signal,
        ))

    return BridgeRequest(rows=rows, max_rows=max_rows, engine_pref=eng,
                         warnings=warnings)
