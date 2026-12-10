"""Bridge-scan (导电墨迹桥连) reference model and board simulation.

The synthesizable RTL lives in ``rtl/bridge_scan.v``; this module is its
cycle-accurate twin plus the board-level bookkeeping used by the HTTP service.

Connectivity definition (matching the RTL)

* Column 0 touches the left electrode; column ``COLS-1`` touches the right.
* Two inked cells touch when they share an edge: horizontally within a row or
  vertically between consecutive accepted rows at the same column.
* Components may fold back into rows accepted earlier, so the model keeps
  the previous row's connectivity (transitive closure) with component-level
  electrode flags.  Any path from an older row into the new row must cross the
  previous row, so that summary is sufficient and equivalent to full history.

Beat alignment

Every submitted row is read with its own read-line reset (the row's first beat)
so the delivered ``read_line`` FSM returns to IDLE for the next line; the
bridge module itself only resets at the board reset beat.  After each row one
settle beat is inserted, on which ``can_read`` is high again and the row's
verdict is visible.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import reference

COLS = 8
MAX_ROWS = 64


# ---------------------------------------------------------------------------
# Combinational merge (twin of the always @* block in bridge_scan.v)
# ---------------------------------------------------------------------------
def _closure(link: List[List[bool]]) -> List[List[bool]]:
    for k in range(COLS):
        for i in range(COLS):
            if link[i][k]:
                for j in range(COLS):
                    if link[k][j]:
                        link[i][j] = True
    return link


def merge_row(
    ink_row: Sequence[int],
    prev_mask: Sequence[int],
    prev_link: Sequence[Sequence[bool]],
    prev_left: Sequence[int],
    prev_right: Sequence[int],
) -> Tuple[List[List[bool]], List[int], List[int], bool]:
    """Merge one accepted row into the previous-row summary.

    Returns ``(link, new_left, new_right, new_bridge)``.
    """
    ink = [1 if v else 0 for v in ink_row]
    link = [[False] * COLS for _ in range(COLS)]
    left_init = [0] * COLS
    right_init = [0] * COLS

    for ci in range(COLS):
        if not ink[ci]:
            continue
        link[ci][ci] = True
        if ci > 0 and ink[ci - 1]:
            link[ci][ci - 1] = True
        if ci < COLS - 1 and ink[ci + 1]:
            link[ci][ci + 1] = True
        if prev_mask[ci]:
            left_init[ci] = 1 if prev_left[ci] else 0
            right_init[ci] = 1 if prev_right[ci] else 0
            for cj in range(COLS):
                if ink[cj] and prev_mask[cj] and prev_link[ci][cj]:
                    link[ci][cj] = True
        if ci == 0:
            left_init[ci] = 1
        if ci == COLS - 1:
            right_init[ci] = 1

    _closure(link)

    new_left = [0] * COLS
    new_right = [0] * COLS
    new_bridge = False
    for ci in range(COLS):
        if not ink[ci]:
            continue
        for cj in range(COLS):
            if link[ci][cj]:
                new_left[ci] |= left_init[cj]
                new_right[ci] |= right_init[cj]
        if new_left[ci] and new_right[ci]:
            new_bridge = True

    return link, new_left, new_right, new_bridge


# ---------------------------------------------------------------------------
# Ground truth over full accepted-row history (used by tests)
# ---------------------------------------------------------------------------
def board_first_bridge(rows: Sequence[Sequence[int]]) -> int:
    """First bridge row (1-based) considering all accepted rows, else 0.

    Rows are unioned incrementally in reading order; after each row is added,
    its components' electrode flags are inspected.  A bridge that only becomes
    reachable on a later row is therefore reported on that later row.
    """
    masks = [[1 if v else 0 for v in row] for row in rows]
    n = len(masks)
    if n == 0:
        return 0
    parent = list(range(n * COLS))
    comp_left: Dict[int, bool] = {}
    comp_right: Dict[int, bool] = {}

    def find(a: int) -> int:
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra == rb:
            return
        parent[rb] = ra
        comp_left[ra] = comp_left.get(ra, False) or comp_left.get(rb, False)
        comp_right[ra] = comp_right.get(ra, False) or comp_right.get(rb, False)
        comp_left.pop(rb, None)
        comp_right.pop(rb, None)

    for r in range(n):
        for c in range(COLS):
            if not masks[r][c]:
                continue
            idx = r * COLS + c
            comp_left.setdefault(find(idx), False)
            comp_right.setdefault(find(idx), False)
            if c == 0:
                comp_left[find(idx)] = True
            if c == COLS - 1:
                comp_right[find(idx)] = True
            if c + 1 < COLS and masks[r][c + 1]:
                union(idx, idx + 1)
            if r > 0 and masks[r - 1][c]:
                union(idx, idx - COLS)

        # Inspect only the row just added.
        for c in range(COLS):
            if not masks[r][c]:
                continue
            root = find(r * COLS + c)
            if comp_left.get(root) and comp_right.get(root):
                return r + 1
    return 0


# ---------------------------------------------------------------------------
# RTL twin
# ---------------------------------------------------------------------------
@dataclass
class BridgeTrace:
    can_read: List[int] = field(default_factory=list)
    bridge_row: List[int] = field(default_factory=list)
    rows_accepted: List[int] = field(default_factory=list)
    overflow: List[int] = field(default_factory=list)
    sample_count: List[int] = field(default_factory=list)
    last_ink_mask: List[int] = field(default_factory=list)
    shift_clk: List[int] = field(default_factory=list)
    line_done: List[int] = field(default_factory=list)


class BridgeModel:
    """Register-level twin of ``rtl/bridge_scan.v``."""

    def __init__(self, cols: int = COLS, max_rows: int = MAX_ROWS) -> None:
        self.cols = cols
        self.max_rows = max_rows
        self._reset()

    def _reset(self) -> None:
        self.can_read = 1
        self.bridge_row = 0
        self.rows_accepted = 0
        self.last_ink_mask = 0
        self.overflow = 0
        self.prev_mask = [0] * self.cols
        self.prev_link = [[False] * self.cols for _ in range(self.cols)]
        self.prev_left = [0] * self.cols
        self.prev_right = [0] * self.cols
        self.ink_row = [0] * self.cols
        self.sample_cnt = 0
        self.shift_d = 0
        self.busy = 0

    def step(
        self,
        rst: int,
        read_req: int,
        shift_clk: int,
        line_done: int,
        ink_bit: int,
        row_accept: int,
        row_rescan: int,
    ) -> Dict[str, int]:
        """Advance one monitoring beat; return the post-edge outputs."""
        rst = 1 if rst else 0
        read_req = 1 if read_req else 0
        shift_clk = 1 if shift_clk else 0
        line_done = 1 if line_done else 0
        ink_bit = 1 if ink_bit else 0
        row_rescan = 1 if row_rescan else 0

        if rst:
            self._reset()
            return self.snapshot()

        link, new_left, new_right, new_bridge = merge_row(
            self.ink_row, self.prev_mask, self.prev_link,
            self.prev_left, self.prev_right,
        )

        shift_d_old = self.shift_d

        if line_done and self.busy:
            if row_rescan:
                self.can_read = 1
                self.busy = 0
                self.sample_cnt = 0
                self.ink_row = [0] * self.cols
            else:
                if (self.sample_cnt == self.cols
                        and self.rows_accepted < self.max_rows):
                    self.rows_accepted += 1
                    self.last_ink_mask = self._mask(self.ink_row)
                    self.prev_mask = list(self.ink_row)
                    self.prev_left = list(new_left)
                    self.prev_right = list(new_right)
                    self.prev_link = [list(r) for r in link]
                    if new_bridge and self.bridge_row == 0:
                        self.bridge_row = self.rows_accepted
                elif self.rows_accepted >= self.max_rows:
                    self.overflow = 1
                self.can_read = 1
                self.busy = 0
                self.sample_cnt = 0
                self.ink_row = [0] * self.cols
        elif read_req:
            self.can_read = 0
            self.busy = 1
            self.sample_cnt = 0
            self.ink_row = [0] * self.cols
        elif shift_clk and not shift_d_old and self.busy:
            if self.sample_cnt < self.cols:
                self.ink_row[self.sample_cnt] = ink_bit
                self.sample_cnt += 1

        self.shift_d = shift_clk
        return self.snapshot()

    @staticmethod
    def _mask(row: Sequence[int]) -> int:
        m = 0
        for i, v in enumerate(row):
            if v:
                m |= 1 << i
        return m

    def snapshot(self) -> Dict[str, int]:
        return {
            "can_read": self.can_read,
            "bridge_row": self.bridge_row,
            "rows_accepted": self.rows_accepted,
            "overflow": self.overflow,
            "sample_count": self.sample_cnt,
            "last_ink_mask": self.last_ink_mask,
        }


# ---------------------------------------------------------------------------
# Board-level driver
# ---------------------------------------------------------------------------
@dataclass
class BoardRow:
    """One submitted trial read for the board simulation.

    ``accept_beats``/``rescan_beats`` are optional per-beat marker sequences;
    when absent the scalar ``accept``/``rescan`` values apply to every beat
    (the RTL samples them on the line_done beat).
    """

    main_clk: List[int]
    backup_clk: List[int]
    read_req: List[int]
    reset: Optional[List[int]]
    ink_beats: List[int]
    accept: bool = True
    rescan: bool = False
    accept_beats: Optional[List[int]] = None
    rescan_beats: Optional[List[int]] = None

    def marker(self, beat: int) -> Tuple[int, int]:
        if self.rescan_beats is not None:
            rr = self.rescan_beats[beat] if beat < len(self.rescan_beats) else 0
        else:
            rr = 1 if self.rescan else 0
        if self.accept_beats is not None:
            aa = self.accept_beats[beat] if beat < len(self.accept_beats) else 0
        else:
            aa = 1 if self.accept else 0
        return (1 if aa else 0, 1 if rr else 0)


@dataclass
class BoardResult:
    trace: BridgeTrace
    model: BridgeModel
    beats: int
    rows: List[Dict[str, Any]] = field(default_factory=list)


def vector_stream(rows: Sequence[BoardRow]) -> List[Dict[str, int]]:
    """Expand a board into the flat per-beat vector stream driven to the DUT.

    The stream starts with one board-reset beat, then for every row:
    the row's own beats (first beat carries the read-line reset) followed by
    one settle beat with ``can_read`` high and the row verdict visible.
    Each entry also carries the ``shift_clk``/``line_done`` that the bridge
    module actually observes: ``read_line``'s register outputs are sampled by
    ``bridge_scan`` one monitoring beat later, so the vector stream uses the
    read-line trace delayed by one beat.  The RTL and the Python twin then see
    identical vectors.
    """
    out: List[Dict[str, int]] = [{
        "global_rst": 1, "read_rst": 0, "read_req": 0,
        "main_clk": 0, "backup_clk": 0, "ink_bit": 0,
        "row_accept": 0, "row_rescan": 0,
        "shift_clk": 0, "line_done": 0,
        "row_start": 0, "row_end": 0,
    }]
    for row in rows:
        n = len(row.main_clk)
        rst = row.reset if row.reset is not None else [
            1 if i == 0 else 0 for i in range(n)]
        rl = reference.simulate(row.read_req, row.main_clk, row.backup_clk, rst)
        for i in range(n):
            ink = row.ink_beats[i] if i < len(row.ink_beats) else 0
            acc, rsc = row.marker(i)
            out.append({
                "global_rst": 0,
                "read_rst": 1 if rst[i] else 0,
                "read_req": 1 if row.read_req[i] else 0,
                "main_clk": 1 if row.main_clk[i] else 0,
                "backup_clk": 1 if row.backup_clk[i] else 0,
                "ink_bit": 1 if ink else 0,
                "row_accept": acc,
                "row_rescan": rsc,
                "shift_clk": rl.shift_clk[i - 1] if i > 0 else 0,
                "line_done": rl.line_done[i - 1] if i > 0 else 0,
                "row_start": 1 if i == 0 else 0,
                "row_end": 0,
            })
        # settle beat carries the last read-line register output.
        out.append({
            "global_rst": 0, "read_rst": 0, "read_req": 0,
            "main_clk": 0, "backup_clk": 0, "ink_bit": 0,
            "row_accept": 0, "row_rescan": 0,
            "shift_clk": rl.shift_clk[n - 1] if n else 0,
            "line_done": rl.line_done[n - 1] if n else 0,
            "row_start": 0, "row_end": 1,
        })
    return out


def row_boundaries(rows: Sequence[BoardRow]) -> List[Tuple[int, int, int]]:
    """``(row_index, start_beat, settle_beat)`` for each submitted row."""
    out: List[Tuple[int, int, int]] = []
    pos = 1
    for idx, row in enumerate(rows):
        start = pos
        pos += len(row.main_clk)
        out.append((idx + 1, start, pos))
        pos += 1
    return out


def run_board(rows: Sequence[BoardRow]) -> BoardResult:
    """Jointly simulate ``read_line`` + ``bridge_scan`` for one board.

    The reference read-line trace for each row is produced by
    :func:`service.reference.simulate` with that row's reset column, exactly
    matching a per-row synchronous reset of ``read_line``.
    """
    model = BridgeModel()
    trace = BridgeTrace()
    summaries: List[Dict[str, Any]] = []
    stream = vector_stream(rows)
    boundaries: List[Tuple[int, int, int]] = row_boundaries(rows)
    starts = {start: idx for idx, start, _end in boundaries}
    ends = {end: idx for idx, _start, end in boundaries}

    read_traces = []
    for row in rows:
        n = len(row.main_clk)
        rst = row.reset if row.reset is not None else [
            1 if i == 0 else 0 for i in range(n)]
        read_traces.append(reference.simulate(
            row.read_req, row.main_clk, row.backup_clk, rst))

    read_row = 0
    for beat, vec in enumerate(stream):
        if vec["global_rst"]:
            snap = model.step(rst=1, read_req=0, shift_clk=0, line_done=0,
                              ink_bit=0, row_accept=0, row_rescan=0)
            _append(trace, snap, 0, 0)
            continue

        if beat in starts:
            read_row = starts[beat] - 1
        if read_row < len(rows) and beat < boundaries[read_row][2]:
            i = beat - boundaries[read_row][1]
            acc, rr = rows[read_row].marker(i)
        else:
            acc = rr = 0

        snap = model.step(
            rst=0,
            read_req=vec["read_req"],
            shift_clk=vec["shift_clk"],
            line_done=vec["line_done"],
            ink_bit=vec["ink_bit"],
            row_accept=acc,
            row_rescan=rr,
        )
        _append(trace, snap, vec["shift_clk"], vec["line_done"])

        if beat in ends:
            row_idx = ends[beat] - 1
            start = boundaries[row_idx][1]
            n = len(rows[row_idx].main_clk)
            line_done_beats = [start + i for i in range(n)
                               if read_traces[row_idx].line_done[i]]
            summaries.append({
                "index": row_idx + 1,
                "rescan": 1 if rows[row_idx].rescan else 0,
                "accept": 0 if rows[row_idx].rescan else (
                    1 if rows[row_idx].accept else 0),
                "start_beat": start,
                "settle_beat": beat,
                "line_done_beats": line_done_beats,
                "can_read": snap["can_read"],
                "bridge_row": snap["bridge_row"],
                "rows_accepted": snap["rows_accepted"],
                "sample_count": snap["sample_count"],
                "last_ink_mask": snap["last_ink_mask"],
                "overflow": snap["overflow"],
            })

    result = BoardResult(trace=trace, model=model, beats=len(stream))
    result.rows = summaries
    return result


def _append(trace: BridgeTrace, snap: Dict[str, int], shift: int, done: int) -> None:
    trace.can_read.append(snap["can_read"])
    trace.bridge_row.append(snap["bridge_row"])
    trace.rows_accepted.append(snap["rows_accepted"])
    trace.overflow.append(snap["overflow"])
    trace.sample_count.append(snap["sample_count"])
    trace.last_ink_mask.append(snap["last_ink_mask"])
    trace.shift_clk.append(1 if shift else 0)
    trace.line_done.append(1 if done else 0)
