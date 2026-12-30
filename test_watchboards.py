import unittest
from datetime import date, timedelta
from unittest.mock import patch, Mock

from main import load_config, matches_filters, priority, stale, joining_date
from parsers.base import Vacancy, extract_dwt, priority_label
from parsers.watchboards import scan, listing, details


class WatchTests(unittest.TestCase):
    def setUp(self):
        self.cfg = load_config()
        self.f = self.cfg["filters"]
        self.cfg["network"]["polite_delay_seconds"] = 0

    def vacancy(self, text):
        return Vacancy("test", "", "https://example.org/1", raw_text=text, salary_usd_month=9200)

    def test_priority(self):
        for text in ["Master Bulk Carrier 388,139 DWT", "Master DWT 300000",
                     "Master 410 000 DWT", "Master 210k DWT", "Master DWT: 230000",
                     "Master 200000 DWT", "Master Guaibamax", "Master VLOC",
                     "Master LNG dual-fuel Newcastlemax", "Master Bulker X-DF",
                     "Master ME-GI Bulk Carrier", "Master Large Ore Carrier",
                     "Master Berge Aconcagua", "Comandant vrachier Capesize",
                     "Kapitan masowiec 180000 DWT"]:
            with self.subTest(text=text):
                v = self.vacancy(text)
                self.assertTrue(matches_filters(v, self.cfg))
                self.assertTrue(v.is_capesize)

    def test_exclude(self):
        for text in ["Master VLCC 300,000 DWT", "Master LNG Carrier 210k DWT",
                     "Master container 210000 DWT", "Chief Officer 388000 DWT",
                     "Master dual fuel Bulk Carrier 82000 DWT", "Master 199999 DWT",
                     "Master 230001 DWT", "Master 410001 DWT", "Master X-DF LNG"]:
            with self.subTest(text=text):
                self.assertFalse(matches_filters(self.vacancy(text), self.cfg))

    def test_numbers(self):
        for value in ["388 139 DWT", "388 139 MT DWT", "deadweight of 388,139", "DWT: 388.139"]:
            self.assertEqual(extract_dwt(value), 388139)

    def test_dates(self):
        future = date.today() + timedelta(days=40)
        past = date.today() - timedelta(days=2)
        self.assertFalse(stale(f"Posted 46 days ago Start date: {future:%d/%m/%Y}", self.f))
        self.assertTrue(stale("Posted 46 days ago", self.f))
        self.assertTrue(stale(f"Joining date {past:%d %b %Y}", self.f))
        self.assertEqual(joining_date("Joining date 1–31 Jan 2027"), date(2027, 1, 31))

    def test_cards(self):
        for name, path in dict(deckilo="/en/offer/69543d15-77e9-4913-8d07-8ca9f77cde7f",
                               rynda="/en/jobs/master-ext-54970",
                               crewboard="/vacancies/external/0226972a-afea-417b-9127-304bd42f9bde",
                               tidearo="/job/master-bulk-carrier-21372",
                               ainostri="/oferte/maritim/master/ofiteri-pentru-bulk-carrier-capesize-15187").items():
            spec = self.cfg["watchboards"][name]
            html = f'<a href="{path}">Master Bulk Carrier 388000 DWT</a><a href="https://other.invalid{path}">Master</a>'
            self.assertEqual(len(list(listing(html, spec["urls"][0], spec, self.f))), 1, name)

    @patch("parsers.watchboards.http_get")
    def test_detail_and_neighbors(self, get):
        get.side_effect = [Mock(text='<div><a href="/en/vacancy/646984">Master</a></div>'
                                '<div><a href="/en/vacancy/666666">Chief Officer Bulk Carrier 82000 DWT</a></div>'),
                           Mock(text='<main><h1>Master</h1>Bulk Carrier BERGE ACONCAGUA DWT 388000 '
                                     'Hot Vacancies Master Tanker 300000 DWT</main>')]
        result = scan("mz", {"urls": ["https://maritime-zone.com/en/vacancy-job-deck-master"],
                              "path": r"/en/vacancy/\d+$"}, self.cfg)
        self.assertEqual(len(result), 1)
        self.assertTrue(matches_filters(result[0], self.cfg))
        self.assertNotIn("Tanker", result[0].raw_text)
        self.assertNotIn("82000", result[0].raw_text)

    def test_order(self):
        a, b = [self.vacancy(t) for t in ("Master Danica Capesize", "Master Capesize")]
        self.assertLess(priority(a, self.f), priority(b, self.f))
        self.assertIn("LNG", priority_label("Master Bulk Carrier LNG Dual Fuel", self.f))

    def test_calendar_dates(self):
        with patch("main.date") as clock:
            clock.today.return_value = date(2026, 12, 30)
            self.assertTrue(stale("Posted 30 Nov Contract -", self.f))
            self.assertFalse(stale("Posted 30 Nov Joining date 15 Jan 2027", self.f))
            self.assertTrue(stale("Joining date 29 Nov – 29 Dec 2026", self.f))
            self.assertTrue(stale("Joining · 15 Dec 2026", self.f))
            clock.today.return_value = date(2027, 1, 5)
            self.assertFalse(stale("Posted 30 Dec", self.f))
            self.assertTrue(stale("Posted 30 Nov", self.f))

    @patch("parsers.watchboards.http_get")
    def test_unrelated_sidebar(self, get):
        for ship in ("VLCC", "Anchor Handling Tug Supply Vessel"):
            get.return_value.text = f'<a href="/jobs/master-34">Master on {ship}</a><aside>Bulk Carrier</aside>'
            self.assertFalse(scan("test", {"urls": ["https://example.org"]}, self.cfg))

    def test_large_digest(self):
        import main
        for count in (60, 66):
            seen = {}
            rows = [Vacancy("rynda", "Master", f"https://example.org/{i}",
                            raw_text="Bulk Carrier") for i in range(count)]
            rows[-1].raw_text = "Newcastlemax"
            with (patch("main.run_all_parsers", return_value=rows),
                  patch("main.load_seen", side_effect=lambda: dict(seen)),
                  patch("main.save_seen", side_effect=seen.update) as save,
                  patch("main.send_digest") as send,
                  patch("main.telegram_configured", return_value=False),
                  patch("main.logger")):
                send.side_effect = RuntimeError("offline")
                self.assertEqual(main.main(), 1)
                save.assert_not_called()
                send.side_effect = None
                self.assertEqual(main.main(), 0)
                first = send.call_args.args[0]
                self.assertEqual(len(first), 40)
                self.assertEqual(first[0].id, rows[-1].id)
                self.assertEqual(set(seen), {v.id for v in first})
                self.assertEqual(main.main(), 0)
                self.assertEqual(len(send.call_args.args[0]), count - 40)
                self.assertEqual(len(seen), count)
                self.assertEqual(main.main(), 0)
                self.assertEqual(send.call_count, 3)
