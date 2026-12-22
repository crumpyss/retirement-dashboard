import datetime as dt
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import auth  # noqa: E402
import simplefin  # noqa: E402
import statement  # noqa: E402
from store import Store, carry_forward, fmt_cents, parse_amount, parse_date  # noqa: E402


class AmountTests(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(parse_amount("$1,234.56"), 123456)
        self.assertEqual(parse_amount("(12.00)"), -1200)
        self.assertEqual(parse_amount("-0.005"), -1)
        self.assertEqual(parse_amount("100"), 10000)
        for bad in ("", "abc", "1e400", "NaN"):
            with self.assertRaises(ValueError):
                parse_amount(bad)

    def test_fmt(self):
        self.assertEqual(fmt_cents(123456789), "$1,234,567.89")
        self.assertEqual(fmt_cents(-5), "-$0.05")

    def test_date(self):
        self.assertEqual(parse_date("2026-03-31"), "2026-03-31")
        with self.assertRaises(ValueError):
            parse_date((dt.date.today() + dt.timedelta(days=5)).isoformat())


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.s = Store(os.path.join(self.tmp.name, "t.db"))

    def tearDown(self):
        self.tmp.cleanup()

    def test_statement_beats_simplefin_same_day(self):
        a = self.s.upsert_simplefin_account("ACT-1", "Big Brokerage", "Acme 401k", "USD")
        self.s.set_balance(a, "2026-01-01", 100, "simplefin")
        self.s.set_balance(a, "2026-01-01", 150, "manual")
        self.assertEqual(self.s.daily_series([a])[a], [("2026-01-01", 150)])

    def test_upsert_keeps_owner(self):
        a = self.s.upsert_simplefin_account("ACT-1", "Big Brokerage", "Acme 401k", "USD")
        self.s.update_account(a, owner="you")
        b = self.s.upsert_simplefin_account("ACT-1", "Big Brokerage Co", "Acme 401k", "USD")
        self.assertEqual(a, b)
        self.assertEqual(self.s.account(a)["owner"], "you")

    def test_carry_forward(self):
        dates, al = carry_forward({1: [("2026-01-01", 10), ("2026-01-03", 30)], 2: [("2026-01-02", 5)]})
        self.assertEqual(dates, ["2026-01-01", "2026-01-02", "2026-01-03"])
        self.assertEqual(al[1], [10, 10, 30])
        self.assertEqual(al[2], [None, 5, 5])

    def test_simplefin_rows_not_deletable(self):
        a = self.s.upsert_simplefin_account("X", "F", "N", "USD")
        bid = self.s.set_balance(a, "2026-01-01", 1, "simplefin")
        self.s.delete_balance(bid)
        self.assertEqual(len(self.s.balances(a)), 1)


class SimpleFINTests(unittest.TestCase):
    def test_decode_token(self):
        import base64
        tok = base64.b64encode(b"https://bridge.example/simplefin/claim/abc").decode()
        self.assertEqual(simplefin.decode_setup_token(tok), "https://bridge.example/simplefin/claim/abc")
        with self.assertRaises(simplefin.SimpleFINError):
            simplefin.decode_setup_token(base64.b64encode(b"http://insecure/claim").decode())

    def test_split_access(self):
        base, hdr = simplefin._split_access("https://us%40r:p%3Ass@bridge.example/simplefin")
        self.assertEqual(base, "https://bridge.example/simplefin")
        import base64
        self.assertEqual(base64.b64decode(hdr.split()[1]).decode(), "us@r:p:ss")

    def test_parse_payload(self):
        r = simplefin.parse_accounts_payload({
            "errors": ["Connection to Big Brokerage may need attention"],
            "accounts": [{"org": {"name": "Big Brokerage"}, "id": "A1", "name": "Acme 401(k)", "currency": "USD",
                          "balance": "250123.45", "balance-date": 1798000000},
                         {"org": {}, "id": "A2", "name": "bad", "balance": "x"}]})
        self.assertEqual(len(r.accounts), 1)
        self.assertEqual(r.accounts[0].balance_cents, 25012345)
        self.assertEqual(len(r.messages), 2)


class StatementTests(unittest.TestCase):
    def test_guess_statement_period(self):
        text = """
        Example Co 401(k) Plan            Statement Period: 07/01/2026 - 09/30/2026
        Beginning Balance                       $98,765.43
        Contributions                            $4,500.00
        Ending Balance                         $105,432.10
        """
        g = statement.guess(text)
        self.assertEqual(g.cents, 10543210)
        self.assertEqual(g.as_of, "2026-09-30")

    def test_guess_month_names(self):
        g = statement.guess("Account balance as of September 30, 2026: $12,000.00")
        self.assertEqual(g.cents, 1200000)
        self.assertEqual(g.as_of, "2026-09-30")

    def test_check_upload(self):
        self.assertEqual(statement.check_upload("a.PDF", b"%PDF-1.7 ...")[1], "application/pdf")
        with self.assertRaises(statement.UploadError):
            statement.check_upload("a.pdf", b"<html>")
        with self.assertRaises(statement.UploadError):
            statement.check_upload("a.exe", b"MZ")


class AuthTests(unittest.TestCase):
    def test_sign_roundtrip_and_tamper(self):
        s = auth.Signer("x" * 40)
        tok = s.sign({"u": "you", "exp": 9e9})
        self.assertEqual(s.unsign(tok)["u"], "you")
        self.assertIsNone(s.unsign(tok[:-2] + "AA"))
        self.assertIsNone(s.unsign(s.sign({"u": "you", "exp": 1})))


class StatsTests(unittest.TestCase):
    def test_stats(self):
        import server
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        s = Store(os.path.join(tmp.name, "t.db"))
        a = s.add_upload_account("P", "401k", "you")
        today = dt.date.today()
        s.set_balance(a, dt.date(today.year - 1, 12, 31).isoformat(), 100_000_00, "statement")
        s.set_balance(a, dt.date(today.year, 1, 31).isoformat() if today >= dt.date(today.year, 1, 31) else today.isoformat(), 120_000_00, "statement")
        st = server.compute_stats(s, s.accounts())
        self.assertEqual(st["ytd"][0], 20_000_00)
        self.assertAlmostEqual(st["ytd"][1], 20.0)
        self.assertEqual(st["ath"][0], 120_000_00)
        self.assertEqual(st["milestone"], 250_000_00)
        self.assertIn("Year to date", server.render_stats(st))


class NewAccountTests(unittest.TestCase):
    def test_new_account_counts_in_total_but_not_as_growth(self):
        import server
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        s = Store(os.path.join(tmp.name, "t.db"))
        today = dt.date.today()
        p = s.add_upload_account("Plan Provider", "Example 401k", "you")
        s.set_balance(p, (today - dt.timedelta(days=82)).isoformat(), 41_634_90, "statement")
        g = s.upsert_simplefin_account("ACME", "Big Brokerage", "Acme 401k", "USD")
        s.update_account(g, owner="you")
        # an evening sync used to store tomorrow's UTC date
        s.set_balance(g, (today + dt.timedelta(days=1)).isoformat(), 148_432_86, "simplefin")
        s.clamp_future_dates(today.isoformat())
        accts = server.view_accounts(s, "you")
        self.assertEqual(server.latest_total(s, accts), 190_067_76)
        ch = server.change_since(s, accts, (today - dt.timedelta(days=30)).isoformat())
        self.assertEqual(ch[0], 0)          # statement account unchanged; new account had no balance 30 days ago
        self.assertEqual((ch[2], ch[3]), (1, 2))
        st = server.compute_stats(s, accts)
        self.assertEqual(st["best"][1], 0)  # the new account's first balance is not a gain
        self.assertNotIn("Best month", server.render_stats(st))  # too little history to rank months
        self.assertEqual(st["ath"][0], 190_067_76)
        self.assertNotIn("milestone_eta", st)

    def test_simplefin_date_never_future(self):
        import time
        self.assertLessEqual(simplefin._epoch_to_date(int(time.time()) + 86400 * 3), dt.date.today().isoformat())


class HistoryCSVTests(unittest.TestCase):
    def test_balance_csv(self):
        rows, msg = statement.parse_history_csv('Plan\n\nAs of Date,Total Balance,Vested\n12/31/2025,$120,000.00,1\n'
                                                '03/31/2026,"$125,500.10",1\n')
        self.assertEqual(rows, [("2025-12-31", 12000000), ("2026-03-31", 12550010)])

    def test_transactions_refused(self):
        rows, msg = statement.parse_history_csv("Run Date,Action,Symbol,Amount\n09/30/2026,CONTRIBUTION,X,100\n")
        self.assertEqual(rows, [])
        self.assertIn("transaction history", msg)

    def test_to_style_period(self):
        g = statement.guess("Statement Period: 07/01/2026 to 09/30/2026\nBeginning Balance $1.00\nEnding Balance $145,602.77")
        self.assertEqual((g.as_of, g.cents), ("2026-09-30", 14560277))


class DeleteRenameTests(unittest.TestCase):
    def test_deleted_linked_account_stays_gone_and_rename_sticks(self):
        import server, simplefin as sf
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        s = Store(os.path.join(tmp.name, "t.db"))
        a = s.upsert_simplefin_account("SF-1", "Big Brokerage", "IRA", "USD")
        b = s.upsert_simplefin_account("SF-2", "Big Brokerage", "Checking", "USD")
        s.update_account(a, display_name="My IRA", institution="Big Brokerage Bank")
        s.upsert_simplefin_account("SF-1", "Big Brokerage Group", "IRA ACCOUNT", "USD")
        self.assertEqual(s.account(a)["display_name"], "My IRA")
        self.assertEqual(s.account(a)["institution"], "Big Brokerage Bank")
        s.set_balance(b, "2026-12-01", 100, "simplefin")
        s.delete_account(b, "you")
        self.assertIsNone(s.account(b))
        self.assertTrue(s.is_ignored("simplefin", "SF-2"))
        # a sync that still reports SF-2 must not recreate it
        orig = sf.fetch_accounts
        sf.fetch_accounts = lambda url: sf.FetchResult(accounts=[
            sf.Account("SF-1", "Big Brokerage", "IRA", "USD", 500, "2026-12-01"),
            sf.Account("SF-2", "Big Brokerage", "Checking", "USD", 100, "2026-12-01")])
        try:
            cfg = type("C", (), {"access_path": os.path.join(tmp.name, "acc")})()
            sf.save_access_url(cfg.access_path, "https://u:p@example.com/simplefin")
            ok, msg = server.run_sync(s, cfg, "test")
        finally:
            sf.fetch_accounts = orig
        self.assertTrue(ok, msg)
        self.assertIn("1 deleted one(s) skipped", msg)
        self.assertEqual([x["sf_id"] for x in s.accounts()], ["SF-1"])
        s.unignore("simplefin", "SF-2")
        self.assertFalse(s.is_ignored("simplefin", "SF-2"))


if __name__ == "__main__":
    unittest.main()
