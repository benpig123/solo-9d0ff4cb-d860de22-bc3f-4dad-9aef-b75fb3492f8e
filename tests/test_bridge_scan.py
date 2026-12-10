#!/usr/bin/env python3
"""Unit + HTTP contract tests for ``POST /bridge-scan`` and rtl/bridge_scan.v.

Run from the repository root:
    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import random
import sys
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from service.bridge import (  # noqa: E402
    BoardRow, BridgeModel, board_first_bridge, merge_row, row_boundaries,
    run_board, vector_stream,
)
from service.bridge_protocol import (  # noqa: E402
    BridgeProtocolError, parse_bridge_payload,
)
from service.bridge_service import run_bridge_request  # noqa: E402
from service.server import create_server  # noqa: E402


def sim(rows, engine="python"):
    body = {"rows": rows, "engine": engine}
    return run_bridge_request(body)


def board(rows):
    req = parse_bridge_payload({"rows": rows})
    return [
        BoardRow(r.main_clk, r.backup_clk, r.read_req, r.reset,
                 r.ink_beats(), r.accept, r.rescan)
        for r in req.rows
    ]


class ConnectivityUnitTests(unittest.TestCase):
    def test_merge_direct_horizontal_bridge(self):
        link, left, right, bridge = merge_row(
            [1] * 8, [0] * 8, [[False] * 8 for _ in range(8)],
            [0] * 8, [0] * 8)
        self.assertTrue(bridge)
        self.assertTrue(all(left))
        self.assertTrue(all(right))

    def test_single_side_not_bridge(self):
        _, _, _, bridge = merge_row(
            [1, 1, 0, 0, 0, 0, 0, 0], [0] * 8,
            [[False] * 8 for _ in range(8)], [0] * 8, [0] * 8)
        self.assertFalse(bridge)

    def test_vertical_plus_horizontal_bridge(self):
        # Row 1 inks column 0 only; row 2 inks all columns -> the left
        # electrode reaches row 1 col 0, row 2 col 0, then across to col 7.
        link1, left1, right1, b1 = merge_row(
            [1, 0, 0, 0, 0, 0, 0, 0], [0] * 8,
            [[False] * 8 for _ in range(8)], [0] * 8, [0] * 8)
        self.assertFalse(b1)
        _, _, _, b2 = merge_row([1] * 8, [1, 0, 0, 0, 0, 0, 0, 0], link1,
                                left1, right1)
        self.assertTrue(b2)

    def test_vertical_connection_requires_same_column(self):
        link1, left1, right1, _ = merge_row(
            [1, 0, 0, 0, 0, 0, 0, 0], [0] * 8,
            [[False] * 8 for _ in range(8)], [0] * 8, [0] * 8)
        # Row 2 has ink at columns 1..7, not column 0: no shared edge.
        _, _, _, b2 = merge_row([0, 1, 1, 1, 1, 1, 1, 1],
                                [1, 0, 0, 0, 0, 0, 0, 0], link1,
                                left1, right1)
        self.assertFalse(b2)

    def test_component_can_fold_back_through_previous_rows(self):
        # Row 1 links col0..col1; row 2 links col1..col7 (bridge at row 2).
        link1, left1, right1, b1 = merge_row(
            [1, 1, 0, 0, 0, 0, 0, 0], [0] * 8,
            [[False] * 8 for _ in range(8)], [0] * 8, [0] * 8)
        self.assertFalse(b1)
        _, _, _, b2 = merge_row([0, 1, 1, 1, 1, 1, 1, 1],
                                [1, 1, 0, 0, 0, 0, 0, 0], link1,
                                left1, right1)
        self.assertTrue(b2)

    def test_full_history_matches_incremental_summary_fuzz(self):
        rng = random.Random(4242)
        for _ in range(400):
            n = rng.randint(1, 8)
            rows = [[rng.randint(0, 1) for _ in range(8)] for _ in range(n)]
            model = BridgeModel()
            for row in rows:
                _feed_row(model, row)
            self.assertEqual(model.bridge_row, board_first_bridge(rows),
                             msg=str(rows))

    def test_rows_after_bridge_do_not_change_first_row(self):
        rows = [
            [1, 1, 0, 0, 0, 0, 0, 0],
            [0, 1, 1, 1, 1, 1, 1, 1],
            [0, 1, 1, 1, 1, 1, 1, 0],
        ]
        model = BridgeModel()
        for row in rows:
            _feed_row(model, row)
        self.assertEqual(model.bridge_row, 2)


def _feed_row(model: BridgeModel, ink_row):
    model.step(0, 1, 0, 0, 0, 1, 0)
    for bit in ink_row:
        model.step(0, 0, 1, 0, bit, 1, 0)
        model.step(0, 0, 1, 0, 0, 1, 0)
        model.step(0, 0, 0, 0, 0, 1, 0)
    model.step(0, 0, 0, 1, 0, 1, 0)
    model.step(0, 0, 0, 0, 0, 0, 0)


class BridgeProtocolTests(unittest.TestCase):
    def test_bare_rows_and_bitstrings(self):
        req = parse_bridge_payload({"rows": [[1, 0, 0, 0, 0, 0, 0, 1],
                                             "00000001",
                                             0x80]})
        self.assertEqual(len(req.rows), 3)
        self.assertEqual(req.rows[0].ink, [1, 0, 0, 0, 0, 0, 0, 1])
        self.assertEqual(req.rows[1].ink, [0, 0, 0, 0, 0, 0, 0, 1])
        self.assertEqual(req.rows[2].ink, [0, 0, 0, 0, 0, 0, 0, 1])

    def test_rescan_aliases(self):
        req = parse_bridge_payload({"rows": [
            {"ink": [0] * 8, "retry": True},
            {"ink": [0] * 8, "rescan": 1},
            {"ink": [0] * 8, "accept": False},
        ]})
        self.assertEqual([r.rescan for r in req.rows], [True, True, True])

    def test_accept_false_without_rescan_reads_in_place(self):
        req = parse_bridge_payload({"rows": [{"ink": [0] * 8, "accept": False}]})
        self.assertTrue(req.rows[0].rescan)
        self.assertEqual(req.max_rows, 64)

    def test_max_rows_capped(self):
        req = parse_bridge_payload({"rows": [[0] * 8], "max_rows": 200})
        self.assertEqual(req.max_rows, 64)
        self.assertTrue(any("capped" in w for w in req.warnings))

    def test_reject_bad_rows(self):
        cases = [
            {},
            {"rows": []},
            {"rows": [[0, 1]]},
            {"rows": [[0, 1, 0, 0, 0, 0, 0, 2]]},
            {"rows": [{"nope": 1}]},
            {"rows": [{"ink": [0] * 8, "main_clk": [0, 1]}]},
        ]
        for body in cases:
            with self.subTest(body=body):
                with self.assertRaises(BridgeProtocolError):
                    parse_bridge_payload(body)

    def test_explicit_clocks_accepted(self):
        req = parse_bridge_payload({"rows": [{
            "ink": [1] * 8,
            "main_clk": [0, 0, 0, 1, 1, 1, 0, 0],
            "backup_clk": [0, 0, 1, 1, 0, 0, 1, 1],
            "read_req": [0, 1, 0, 0, 0, 0, 0, 0],
        }]})
        self.assertTrue(req.rows[0].provided_clocks)
        self.assertEqual(len(req.rows[0].ink_beats()), 8)


class BridgeBoardTests(unittest.TestCase):
    def test_two_row_bridge_reported_on_second_row(self):
        resp = sim([
            {"ink": [1, 1, 0, 0, 0, 0, 0, 0]},
            {"ink": [0, 1, 1, 1, 1, 1, 1, 1]},
        ])
        self.assertEqual(resp["rows_accepted"], 2)
        self.assertEqual(resp["first_bridge_row"], 2)
        self.assertEqual(resp["rows"][0]["bridge_row"], 0)
        self.assertEqual(resp["rows"][1]["bridge_row"], 2)

    def test_first_row_bridge(self):
        resp = sim([{"ink": [1] * 8}, {"ink": [0] * 8}])
        self.assertEqual(resp["first_bridge_row"], 1)
        self.assertEqual(resp["rows"][0]["bridge_row"], 1)
        self.assertEqual(resp["rows"][1]["bridge_row"], 1)

    def test_no_bridge_reports_zero(self):
        resp = sim([
            {"ink": [1, 1, 0, 0, 0, 1, 1, 0]},
            {"ink": [0, 0, 1, 1, 0, 0, 0, 1]},
        ])
        self.assertEqual(resp["first_bridge_row"], 0)

    def test_rescan_does_not_consume_row_number(self):
        resp = sim([
            {"ink": [1, 1, 0, 0, 0, 0, 0, 0]},
            {"ink": [1] * 8, "rescan": True},
            {"ink": [0, 1, 1, 1, 1, 1, 1, 1]},
        ])
        self.assertEqual(resp["rows_accepted"], 2)
        self.assertEqual(resp["first_bridge_row"], 2)
        self.assertEqual(resp["rows"][1]["counted"], 0)
        self.assertEqual(resp["rows"][1]["bridge_row"], 0)
        self.assertEqual(resp["rows"][2]["bridge_row"], 2)

    def test_rescan_columns_never_take_part_in_bridge(self):
        # The full row on the rescan would bridge on its own if counted.
        resp = sim([{"ink": [1] * 8, "rescan": True}])
        self.assertEqual(resp["rows_accepted"], 0)
        self.assertEqual(resp["first_bridge_row"], 0)

    def test_wrap_through_previous_rows(self):
        # Row 3 reaches the right electrode through the row-2 component that
        # already touches the left electrode via row 1.
        resp = sim([
            {"ink": [1, 1, 0, 0, 0, 0, 0, 0]},
            {"ink": [0, 1, 1, 1, 1, 1, 1, 0]},
            {"ink": [0, 0, 0, 0, 0, 0, 1, 1]},
        ])
        self.assertEqual(resp["first_bridge_row"], 3)

    def test_bridge_row_stays_latched_until_board_end(self):
        resp = sim([
            {"ink": [1] * 8},
            {"ink": [0] * 8},
            {"ink": [0] * 8},
        ])
        trace = resp["trace"]["bridge_row"]
        first = next(i for i, v in enumerate(trace) if v)
        self.assertTrue(all(v == 1 for v in trace[first:]))

    def test_can_read_drops_on_request_and_returns_with_verdict(self):
        resp = sim([{"ink": [1, 1, 0, 0, 0, 0, 0, 0]},
                    {"ink": [0, 1, 1, 1, 1, 1, 1, 1]}])
        trace = resp["trace"]
        starts = [s for _i, s, _e in row_boundaries(board([
            {"ink": [1, 1, 0, 0, 0, 0, 0, 0]},
            {"ink": [0, 1, 1, 1, 1, 1, 1, 1]},
        ]))]
        # Request beat is the second beat of each row (start + 1).
        self.assertEqual(trace["can_read"][starts[0]], 1)
        self.assertEqual(trace["can_read"][starts[0] + 1], 0)
        # Each row's settle beat has can_read back high.
        for idx in range(len(resp["rows"])):
            settle = resp["rows"][idx]["beat"]
            self.assertEqual(trace["can_read"][settle], 1,
                             msg=f"row {idx + 1}")
        # The first row's verdict (0) is visible at its settle beat.
        self.assertEqual(resp["rows"][0]["bridge_row"], 0)
        self.assertEqual(trace["bridge_row"][resp["rows"][1]["beat"]], 2)

    def test_max_64_accepted_rows_and_overflow(self):
        rows = [{"ink": [i % 2] * 8} for i in range(67)]
        resp = sim(rows)
        self.assertEqual(resp["rows_accepted"], 64)
        self.assertEqual(resp["overflow"], 1)
        self.assertEqual(resp["rows"][63]["rows_accepted"], 64)
        self.assertEqual(resp["rows"][64]["rows_accepted"], 64)
        self.assertEqual(resp["rows"][64]["bridge_row"], 2)

    def test_engine_metadata_and_warnings(self):
        resp = sim([{"ink": [0] * 8}], engine="python")
        self.assertEqual(resp["engine"], "python-reference")
        self.assertTrue(resp["ok"])
        self.assertEqual(resp["module"], "bridge_scan")
        self.assertEqual(resp["warnings"], [])


class BridgeRandomizedTests(unittest.TestCase):
    def test_random_boards_match_ground_truth(self):
        rng = random.Random(20261210)
        for t in range(60):
            n = rng.randint(1, 8)
            rows = []
            accepted = []
            for _ in range(n):
                ink = [rng.randint(0, 1) for _ in range(8)]
                row = {"ink": ink}
                if rng.random() < 0.15:
                    row["rescan"] = True
                else:
                    accepted.append(ink)
                rows.append(row)
            resp = sim(rows)
            truth = board_first_bridge(accepted)
            self.assertEqual(resp["first_bridge_row"], truth,
                             msg=f"random #{t} rows={rows}")
            self.assertEqual(resp["rows_accepted"], len(accepted))


class BridgeHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = create_server("127.0.0.1", 0)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def _post(self, path, payload):
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            self.base + path, data=data,
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, json.loads(r.read().decode("utf-8"))

    def test_bridge_scan_endpoint(self):
        status, resp = self._post("/bridge-scan", {
            "rows": [
                {"ink": [1, 1, 0, 0, 0, 0, 0, 0]},
                {"ink": [0, 1, 1, 1, 1, 1, 1, 1]},
            ],
            "engine": "python",
        })
        self.assertEqual(status, 200)
        self.assertEqual(resp["first_bridge_row"], 2)
        self.assertEqual(resp["rows_accepted"], 2)
        self.assertIn("can_read", resp["trace"])
        self.assertEqual(len(resp["trace"]["can_read"]), resp["beats"])

    def test_bridge_scan_bad_payload_400(self):
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self._post("/bridge-scan", {"rows": [[0, 1]]})
        self.assertEqual(cm.exception.code, 400)

    def test_bridge_scan_bad_json_400(self):
        req = urllib.request.Request(
            self.base + "/bridge-scan", data=b"{oops",
            headers={"Content-Type": "application/json"}, method="POST")
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req, timeout=10)
        self.assertEqual(cm.exception.code, 400)


if __name__ == "__main__":
    unittest.main(verbosity=2)
