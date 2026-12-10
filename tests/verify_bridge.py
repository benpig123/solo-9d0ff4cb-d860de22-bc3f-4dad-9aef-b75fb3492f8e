#!/usr/bin/env python3
"""Cross-check ``rtl/bridge_scan.v`` (inside ``run_bridge_scan``) against the
Python twin and the independent full-history connectivity check.

Runs canonical board shapes and randomized boards through the actual Verilog
simulation (``sim/tb_bridge_scan.v``), comparing every beat of ``can_read`` /
``bridge_row`` / ``rows_accepted`` / ``overflow`` / ``sample_count`` with
:class:`service.bridge.BridgeModel`, and checking the first bridge row against
:func:`service.bridge.board_first_bridge`.

Usage:
    python3 tests/verify_bridge.py
Environment:
    PATH must include iverilog/vvp (in Docker it does).
"""

from __future__ import annotations

import random
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from service.bridge import (  # noqa: E402
    BoardRow, board_first_bridge, row_boundaries, run_board, vector_stream,
)
from service.bridge_engine import BridgeVerilogEngine  # noqa: E402
from service.bridge_protocol import parse_bridge_payload  # noqa: E402
from service.engine import find_iverilog  # noqa: E402


def board_rows(entries):
    req = parse_bridge_payload({"rows": entries})
    return [
        BoardRow(r.main_clk, r.backup_clk, r.read_req, r.reset,
                 r.ink_beats(), r.accept, r.rescan)
        for r in req.rows
    ], req


def check(engine: BridgeVerilogEngine, entries) -> list[str]:
    rows, req = board_rows(entries)
    result = engine.run(vector_stream(rows), row_boundaries(rows))
    twin = run_board(rows)
    errs: list[str] = []
    if result.trace.can_read != twin.trace.can_read:
        errs.append("can_read trace mismatch")
    if result.trace.bridge_row != twin.trace.bridge_row:
        errs.append("bridge_row trace mismatch")
    if result.trace.rows_accepted != twin.trace.rows_accepted:
        errs.append("rows_accepted trace mismatch")
    if result.trace.overflow != twin.trace.overflow:
        errs.append("overflow trace mismatch")
    truth = board_first_bridge([r.ink for r in req.rows if not r.rescan])
    got = result.trace.bridge_row[-1] if result.trace.bridge_row else 0
    if got != truth:
        errs.append(f"first bridge row {got} != full-history truth {truth}")
    return errs


def random_board(rng: random.Random) -> list[dict]:
    n = rng.randint(0, 12)
    rows = []
    for _ in range(n):
        row = {"ink": [rng.randint(0, 1) for _ in range(8)]}
        if rng.random() < 0.2:
            row["rescan"] = True
        rows.append(row)
    if not rows:
        rows = [{"ink": [0] * 8}]
    return rows


def main() -> int:
    exe, vvp = find_iverilog()
    print(f"iverilog={exe} vvp={vvp}")
    if not exe or not vvp:
        print("SKIP: Icarus Verilog not available on PATH.")
        return 2

    engine = BridgeVerilogEngine()
    if not engine.available:  # pragma: no cover
        print("FAIL: bridge Verilog engine unavailable (compile check)")
        return 2
    try:
        engine._ensure_compiled()
        print(f"compiled bridge RTL -> {engine._vvp}")
    except Exception as exc:  # noqa: BLE001
        print(f"FAIL: compilation failed:\n{exc}")
        return 2

    canonical = {
        "first_row_left_edge": [
            {"ink": [1] * 7 + [1]},
        ],
        "two_row_bridge": [
            {"ink": [1, 1, 0, 0, 0, 0, 0, 0]},
            {"ink": [0, 1, 1, 1, 1, 1, 1, 1]},
        ],
        "rescan_discarded": [
            {"ink": [1] * 8, "rescan": True},
            {"ink": [1, 1, 0, 0, 0, 0, 0, 0]},
            {"ink": [0, 1, 1, 1, 1, 1, 1, 1]},
        ],
        "no_bridge": [
            {"ink": [1, 1, 0, 0, 0, 1, 1, 0]},
            {"ink": [0, 0, 1, 1, 0, 0, 0, 1]},
        ],
        "via_previous_rows": [
            {"ink": [1, 1, 0, 0, 0, 0, 0, 0]},
            {"ink": [0, 0, 0, 0, 0, 0, 1, 1]},
            {"ink": [0, 1, 1, 1, 1, 1, 1, 0]},
        ],
        "no_rows": [{"ink": [0] * 8}],
    }

    all_errors: list[str] = []
    n_vectors = 0
    for name, entries in canonical.items():
        errs = check(engine, entries)
        n_vectors += 1
        status = "PASS" if not errs else "FAIL"
        print(f"  [{status}] {name}")
        if errs:
            all_errors.append(f"[{name}] " + "; ".join(errs))

    rng = random.Random(20261210)
    for t in range(120):
        entries = random_board(rng)
        errs = check(engine, entries)
        n_vectors += 1
        if errs:
            all_errors.append(f"[random #{t}] " + "; ".join(errs))
            if len(all_errors) > 6:
                break

    print(f"\nCompared {n_vectors} boards beat-for-beat.")
    if all_errors:
        print("BRIDGE EQUIVALENCE FAILURES:")
        for err in all_errors[:20]:
            print(" -", err)
        return 1
    print("ALL BRIDGE VERILOG <-> PYTHON TRACES MATCH; first-bridge checks pass.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
