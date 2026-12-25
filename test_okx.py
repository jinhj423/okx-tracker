"""체결 조회·저장 시험(네트워크·텔레그램 없이). python3 -m unittest test_okx -q"""
import os
import tempfile
import unittest
from unittest import mock

for k in ("OKX_API_KEY", "OKX_API_SECRET", "OKX_API_PASSPHRASE", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
    os.environ.setdefault(k, "x")
import okx_telegram_bot as B  # noqa: E402


def fill(n, side="buy", sz=1, px=100, inst="BTC-USDT-SWAP"):
    # 2분 간격이라 한 건으로 합쳐지지 않는다
    return {"billId": str(n), "instId": inst, "posSide": "long", "side": side, "fillSz": str(sz), "fillPx": str(px), "ts": str(n * 120_000), "ordId": str(n)}


def pos(sz, px=100, inst="BTC-USDT-SWAP"):
    return {"instId": inst, "posSide": "long", "pos": str(sz), "avgPx": str(px), "lever": "3", "imr": "10"}


class Fills(unittest.TestCase):
    def api(self, fills, fail=0):
        self.nfail = fail

        def req(method, path, params=None):
            if self.nfail:
                self.nfail -= 1
                raise RuntimeError("일시 오류")
            got = [f for f in sorted(fills, key=lambda f: -int(f["billId"])) if int(f["billId"]) < int(params.get("after") or 10**9)]
            return got[:int(params["limit"])]
        return mock.patch.object(B, "okx_request", req)

    def setUp(self):
        for p in (mock.patch.object(B.time, "sleep"), mock.patch.object(B, "INST_TYPES", ["SWAP"]), mock.patch("builtins.print")):
            p.start()
            self.addCleanup(p.stop)

    def test_reads_every_page_back_to_checkpoint(self):
        with self.api([fill(n) for n in range(1, 251)]):
            self.assertEqual([int(f["billId"]) for f in B.get_new_fills("10")], list(range(11, 251)))

    def test_no_checkpoint_still_limits_to_30(self):
        with self.api([fill(n) for n in range(1, 251)]):
            self.assertEqual(len(B.get_new_fills(None)), 30)

    def test_retries_then_raises(self):
        with self.api([fill(5)], fail=2):
            self.assertEqual(len(B.get_new_fills("1")), 1)
        with self.api([fill(5)], fail=99), self.assertRaises(RuntimeError):
            B.get_new_fills("1")


class Run(unittest.TestCase):
    """main()을 통째로 돌린다."""

    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(), "state.json")
        self.sent = []
        led = B.new_ledger()
        for name, v in {"STATE_PATH": self.path, "get_account_balance": lambda: {"totalEq": "1000"}, "update_ledger": lambda led: [],
                        "run_reports": lambda *a: [], "classify_close_reason": lambda *a: None, "_get_instrument_meta": lambda *a, **k: {},
                        "tg_send": self.send}.items():
            p = mock.patch.object(B, name, v)
            p.start()
            self.addCleanup(p.stop)
        for p in (mock.patch.object(B.time, "sleep"), mock.patch("builtins.print")):
            p.start()
            self.addCleanup(p.stop)
        self.fail_at = None
        B.save_state({"initialized": True, "positions": {}, "last_bill_id": "1", "summary_message_id": 1, "pin_cleared": True, "pnl": led, "last_base_eq": 0})

    def send(self, text, reply_to=None):
        if self.fail_at is not None and len(self.sent) == self.fail_at:
            raise RuntimeError("텔레그램 오류")
        self.sent.append(text)
        return len(self.sent)

    def go(self, fills, curr):
        with mock.patch.object(B, "get_positions", lambda: curr), mock.patch.object(B, "get_new_fills", lambda last: [f for f in fills if int(f["billId"]) > int(last)]):
            B.main()

    def test_failed_fill_lookup_does_not_swallow_the_trade(self):
        with mock.patch.object(B, "get_positions", lambda: [pos(1)]), mock.patch.object(B, "okx_request", side_effect=RuntimeError("x")), self.assertRaises(RuntimeError):
            B.main()
        self.assertEqual(B.load_state()["positions"], {}, "체결을 못 받았으면 포지션도 새것으로 저장하지 않는다")

    def test_resume_after_telegram_failure_keeps_sizes_right(self):
        fills = [fill(2, sz=2, px=100), fill(3, sz=2, px=200), fill(4, "sell", sz=1, px=300)]
        self.fail_at = 2  # 세 번째 체결을 보내다 실패
        with self.assertRaises(RuntimeError):
            self.go(fills, [pos(3, 150)])
        st = B.load_state()
        self.assertEqual(st["last_bill_id"], "3")
        p = st["positions"]["BTC-USDT-SWAP|long"]
        self.assertEqual((float(p["pos"]), float(p["avgPx"])), (4.0, 150.0))
        seen = []
        real = B.format_fill_event
        self.fail_at = None
        with mock.patch.object(B, "format_fill_event", lambda ev: seen.append(ev) or real(ev)):
            self.go(fills, [pos(3, 150)])
        self.assertEqual([(e["type"], e["size_before"], e["size_after"], e["entry_px"]) for e in seen], [("partial_close", 4.0, 3.0, 150.0)])

    def test_closed_position_is_removed_when_later_send_fails(self):
        self.fail_at = 2
        fills = [fill(2), fill(3, "sell"), fill(4, inst="ETH-USDT-SWAP")]
        with self.assertRaises(RuntimeError):
            self.go(fills, [pos(1, inst="ETH-USDT-SWAP")])
        self.assertEqual(B.load_state()["positions"], {})


if __name__ == "__main__":
    unittest.main()
