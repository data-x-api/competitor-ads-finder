#!/usr/bin/env python3
"""本机测试，不连外网、不花钱：python3 test_competitor_ads.py"""
import contextlib
import csv
import io
import json
import os
import re
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qsl, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
import competitor_ads as app  # noqa: E402

REAL_SLEEP = time.sleep


class Terminal(io.StringIO):
    def isatty(self):
        return True


class Service(BaseHTTPRequestHandler):
    """本机的替身接口：按编号记账，同一个编号只扣一次。"""
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def reply(self, body, status=200, headers=()):
        data = json.dumps(body).encode()
        self.send_response(status)
        for name, value in (("Content-Length", str(len(data))), *headers):
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        desk, url = self.server, urlsplit(self.path)
        path, query = url.path.replace("/v1/", "", 1), dict(parse_qsl(url.query))
        if path.startswith("catalog/capabilities/"):
            if self.headers.get("Authorization"):
                desk.leaks.append(path)
            endpoint = path.rsplit("/", 1)[1]
            return self.reply({"code": "ok", "data": {"capability": {"pricing": {"price": desk.price(endpoint)}, "page": {"typical": desk.pages.get(endpoint)}}}})
        if path == "account":
            return self.reply({"code": "ok", "data": {"balance": "5", "rate": {"per_minute": 60000, "concurrent": 5}}})
        if path == "calls":
            return self.reply({"code": "ok", "data": {"charged": desk.ledger.get(query["idempotency_key"], (None, "0"))[1]}})
        endpoint, token = path.replace("/", "."), self.headers["Idempotency-Key"]
        query.pop("view")
        with desk.turn:
            desk.asked.append((endpoint, query))
            how = desk.next(endpoint, query)
        if how == "redirect":
            return self.reply({}, 302, [("Location", desk.elsewhere)])
        if how == "busy":
            return self.reply({"code": "upstream_busy", "message": "Busy.", "message_zh": "忙。", "charged": False, "retry": "yes", "retry_after_seconds": 1}, 503)
        if how == "expired":
            return self.reply({"code": "cursor_expired", "charged": False, "retry": "no"}, 400)
        with desk.turn:
            again = token in desk.ledger
            if not again:
                desk.ledger[token] = (desk.answer(endpoint, query), desk.price(endpoint))
        answer, cost = desk.ledger[token]
        if how == "drop":  # 扣了钱，回答没送到
            self.close_connection = True
            return self.connection.close()
        if answer is None:
            return self.reply({"code": "not_found", "message": "Not there.", "message_zh": "没有。", "charged": False, "retry": "no"}, 404)
        self.reply({"code": "ok", **answer, "meta": {"billing": {"amount": "0" if again else cost}, "replayed": again}})


class Desk(ThreadingHTTPServer):
    daemon_threads, request_queue_size = True, 128  # 默认只排 5 个，电脑忙时连接会被拒

    def handle_error(self, *_):
        pass

    def __init__(self, answer, pages, price):
        super().__init__(("127.0.0.1", 0), Service)
        self.answer, self.pages, self.price = answer, pages, price
        self.turn, self.ledger, self.asked, self.leaks, self.how, self.elsewhere = threading.Lock(), {}, [], [], [], ""
        threading.Thread(target=self.serve_forever, args=(0.01,), daemon=True).start()

    def next(self, endpoint, query):
        """how：[(接口里有的字, 第几次起, 几次, 怎么坏)]"""
        for n, (part, skip, times, how) in enumerate(self.how):
            if part in endpoint:
                self.how[n] = (part, max(0, skip - 1), times if skip else times - 1, how)
                if not skip and times > 0:
                    return how
        return ""

    def bill(self):
        return round(sum(float(cost) for answer, cost in self.ledger.values() if answer is not None), 6)


class Base(unittest.TestCase):
    def setUp(self):
        self.desk = Desk(self.answer, self.PAGES, self.price)
        self.addCleanup(self.desk.server_close)
        self.addCleanup(self.desk.shutdown)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        before = os.getcwd()
        os.chdir(self.home)
        self.addCleanup(os.chdir, before)
        for patch in (mock.patch.object(app, "BASE", f"http://127.0.0.1:{self.desk.server_port}/v1/"), mock.patch.object(app.time, "sleep", lambda s: REAL_SLEEP(min(s, 0.002))),
                      mock.patch.dict(os.environ, {"DATAXAPI_API_KEY": "test-key", "DATAXAPI_CONFIG": str(self.home / "none.json")})):
            patch.start()
            self.addCleanup(patch.stop)

    def run_tool(self, *args, code=0, out=None):
        out = out or io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            try:
                got = app.main(list(args))
            except SystemExit as stop:
                got = stop.code
        self.assertEqual(got, code, out.getvalue())
        return out.getvalue()

    def table(self, pattern="*.csv"):
        found = sorted((self.home / "out").glob(pattern))
        self.assertTrue(found, pattern)
        with found[-1].open(encoding="utf-8-sig", newline="") as file:
            return list(csv.DictReader(file))

SIZE = {"meta": 30, "google": 40, "tiktok": 12, "linkedin": 24}


class Tool(Base):
    PAGES = {**{endpoint: SIZE[endpoint.split(".")[0]] for endpoint in app.NAMES if "ads" in endpoint}}

    def price(self, endpoint):
        return "0.002"

    def answer(self, endpoint, query):
        library = endpoint.split(".")[0]
        if endpoint == "meta.advertisers.search":
            return {"data": {"items": [{"id": "3001", "name": "Birdlane Deals", "ext": {"likes": 90000}}, {"id": "100100", "name": "Birdlane", "ext": {"likes": 266844, "username": "birdlane"}}, {"id": "1002", "name": "BIRDLANE", "ext": {"likes": 1500}}]}}
        if endpoint == "google.advertisers.search":
            return {"data": {"items": [{"id": "AR900", "name": "Paul Birdlanes", "region": "US", "ext": {"ads_estimate": 9000}}, {"id": "AR100", "name": "Birdlane Ltd", "region": "GB", "ext": {"ads_estimate": 9}}, {"id": "AR101", "name": "Birdlane USA Inc", "ext": {"ads_estimate": 4000}}]}}
        if endpoint == "facebook.pages.get":
            return None if "nobody" in query.get("url", "") else {"data": {"item": {"id": "555", "name": "Birdlane", "ext": {"website": "https://birdlane.com/x", "ad_library_id": "100100"}}}}
        at, size = int(query.get("cursor", 0)), SIZE[library]
        who = (lambda n: "Birdlane") if library in ("meta", "google") else (lambda n: "Anybody GmbH" if n % 6 == 0 or "Nobody" in query["advertiser"] else f"{query['advertiser'].upper()} LTD")
        items = [{"id": f"{library}-{n}", "title": "=The Cruiser" if n == 1 else f"Headline {n // 4}", "text": "Two\nlines", "format": "video" if n % 3 else "other", "first_shown_at": "2026-12-01T00:00:00Z", "last_shown_at": "2026-12-24T00:00:00Z",
                  "advertiser": {"name": who(n)}, "images": ["https://img.example/1", "https://img.example/2"], "ext": {"format_label": "Job Ad", "active": n % 2 == 0, "platforms": {"facebook": True, "instagram": True, "messenger": False},
                  "cards": [{"title": "One"}, {"title": "Two"}], "targeting_location": "Targeting includes Finland\n  Norway"}} for n in range(at, at + size)]
        return {"data": {"items": items}, "page": {"has_more": True, "next_cursor": str(at + size)}}

    def test_quote_spends_nothing(self):
        self.assertIn("这次最多 $0.02，", self.run_tool("https://www.birdlane.com/"))
        self.assertIn("这次最多 $0.022，", self.run_tool("Birdlane"))
        self.assertIn("这次最多 $0.022，", self.run_tool("https://www.facebook.com/birdlane"))
        self.assertEqual((self.desk.asked, self.desk.leaks, os.listdir(self.home)), ([], [], []))

    def test_a_site(self):
        said = self.run_tool("https://www.birdlane.com/", "--yes")
        self.assertEqual(self.desk.bill(), 0.02)
        rows = self.table("birdlane.com-广告.csv")
        count = {name: sum(row["广告库"] == name for row in rows) for name in ("Meta", "Google", "TikTok", "LinkedIn")}
        self.assertEqual(count, {"Meta": 60, "Google": 40, "TikTok": 40, "LinkedIn": 40})  # 名字对不上的不在里面
        self.assertIn("TikTok「Anybody GmbH」8 条", said)
        first = rows[1]
        self.assertEqual([first[name] for name in ("标题", "正文", "形式", "投放天数", "同文案广告数", "还在投", "投放位置", "定向地区", "轮播各卡片标题", "图片链接")],
                         ["'=The Cruiser", "Two\nlines", "视频", "24", "1", "否", "Facebook、Instagram", "Finland Norway", "1. One\n2. Two", "https://img.example/1\nhttps://img.example/2"])
        self.assertEqual(rows[4]["同文案广告数"], "4")
        self.assertNotIn("img.example", next((self.home / "out").glob("*.md")).read_text("utf-8"))
        self.assertIn("这次不花钱", self.run_tool("birdlane.com", "--include", "anybody gmbh"))
        self.assertEqual((len(self.table()), self.desk.bill()), (196, 0.02))

    def test_a_name_takes_only_who_is_surely_them(self):
        self.run_tool("Birdlane", "--yes")
        asked = dict(self.desk.asked[::-1])
        self.assertEqual((asked["meta.advertisers.ads.list"]["id"], asked["google.advertisers.ads.list"]["id"]), ("100100", "AR101"))

    def test_nobody_of_that_name_is_offered_not_guessed(self):
        said = self.run_tool("Birdlan", "--libraries", "meta,google", "--yes")
        self.assertIn("--also meta:100100  Birdlane (birdlane)", said)
        self.assertEqual({endpoint for endpoint, _ in self.desk.asked}, {"meta.advertisers.search", "google.advertisers.search"})
        self.assertIn("这次最多 $0.004", self.run_tool("Birdlan", "--libraries", "meta,google", "--also", "meta:100100"))
        self.run_tool("Birdlan", "--libraries", "meta,google", "--also", "meta:100100", "--yes")
        self.assertEqual(len(self.table()), 60)

    def test_a_facebook_page(self):
        self.run_tool("https://www.facebook.com/birdlane", "--yes")
        asked = dict(self.desk.asked[::-1])
        self.assertEqual((asked["google.domains.ads.list"]["domain"], asked["meta.advertisers.ads.list"]["id"], asked["linkedin.ads.search"]["advertiser"]), ("birdlane.com", "100100", "Birdlane"))
        self.assertIn("没有找到这个 Facebook 主页", self.run_tool("https://www.facebook.com/nobody.here", "--out", "other", "--yes", code=1))

    def test_a_country(self):
        said = self.run_tool("birdlane.com", "--country", "us", "--past", "--yes")
        self.assertIn("TikTok：公开广告库里没有这个国家", said)
        self.assertEqual({query.get("region") for endpoint, query in self.desk.asked if "ads" in endpoint}, {"US"})
        self.assertTrue(any(endpoint == "meta.advertisers.ads.history.list" for endpoint, _ in self.desk.asked))
        self.table("birdlane.com-广告-US-含已停投.csv")

    def test_others_alone_are_not_paged_through(self):
        self.assertIn("只查到别的公司的广告", self.run_tool("Nobody", "--libraries", "tiktok", "--yes"))
        self.assertEqual(len(self.desk.asked), 1)

    def test_one_library_down_keeps_none_of_the_others_back(self):
        self.desk.how = [("linkedin", 0, 3, "busy")]
        said = self.run_tool("birdlane.com", "--yes", code=1)
        self.assertIn("LinkedIn：还差 2 页没取，忙。", said)
        self.assertEqual(self.desk.bill(), 0.016)
        self.assertIn("这次最多 $0.004", self.run_tool("birdlane.com"))
        self.run_tool("birdlane.com", "--yes")
        self.assertEqual(self.desk.bill(), 0.02)

    def test_lost_answers_are_not_paid_for_twice(self):
        self.desk.how = [("tiktok", 1, 3, "drop"), ("meta.advertisers.search", 0, 3, "drop")]
        said = self.run_tool("birdlane.com", "--yes", code=1)
        self.assertIn("Meta：还没问到它在这里是谁", said)
        self.run_tool("birdlane.com", "--yes")
        self.assertEqual((self.desk.bill(), len(self.table())), (0.02, 180))

    def test_never_over_the_limit(self):
        self.run_tool("birdlane.com", "--max-spend", "0.007", "--yes", code=1)
        self.assertLessEqual(self.desk.bill(), 0.007)
        self.run_tool("birdlane.com", "--yes")
        self.assertEqual(self.desk.bill(), 0.02)

    def test_cursor_gone(self):
        self.desk.how = [("meta.advertisers.ads", 1, 9, "expired")]
        self.assertIn("Meta：隔了一个多小时，翻页接不上了，还差 1 页", self.run_tool("birdlane.com", "--yes", code=1))

    def test_who_a_name_is(self):
        for brand, name, is_ in (("Anker", "Anker Innovations", True), ("Anker", "Ankeri", False), ("The North Face", "North Face", True), ("安克", "安克创新科技", True), ("Lancôme", "LANCOME PARIS", True), ("", "x", False)):
            self.assertEqual(app.belongs(brand, name), is_, (brand, name))
        for brand, name, is_ in (("Gymshark", "Gymshark USA Inc", True), ("Anker", "Anker Custom Homes, LLC", False), ("Nestle", "Nestlé S.A.", True)):
            self.assertEqual(app.registered(brand, name), is_, (brand, name))

    def test_addresses(self):
        for text, brand in (("https://shop.brand.co.uk/x", {"name": "brand", "domain": "brand.co.uk"}), ("my-shop.myshopify.com", {"name": "my shop", "domain": "my-shop.myshopify.com"}),
                            ("https://www.facebook.com/ads/library/?view_all_page_id=12345", {"name": "", "meta": "12345"}), ("facebook.com/Some-Name-123456789", {"name": "", "page": {"id": "123456789"}}),
                            ("https://www.linkedin.com/company/hub-spot/", {"name": "hub spot"}), ("https://www.facebook.com/groups", None), ("https://x.com/someone", None), ("Dr. Martens", {"name": "Dr. Martens"}), ("!!", None)):
            self.assertEqual(app.brand_in(text), brand, text)

    def test_key_does_not_follow_a_redirect(self):
        with Desk(self.answer, self.PAGES, self.price) as other:
            self.desk.elsewhere = f"http://127.0.0.1:{other.server_port}/v1/x"
            self.desk.how = [("", 0, 99, "redirect")]
            self.run_tool("birdlane.com", "--yes", code=1)
            self.assertEqual((other.asked, other.leaks), ([], []))

    def test_english(self):
        said = self.run_tool("birdlane.com", "--en", "--yes")
        self.assertNotRegex(said, r"[\u3400-\u9fff]")
        self.assertEqual(self.table("birdlane.com-ads.csv")[1]["Still running"], "No")

    def test_wrong_words(self):
        for args in (("!!",), ("birdlane.com", "--libraries", "bing"), ("birdlane.com", "--country", "Germany"), ("birdlane.com", "--each", "0"), ("birdlane.com", "--also", "tiktok:1"),
                     ("https://www.facebook.com/ads/library/?view_all_page_id=12345",)):
            self.run_tool(*args, code=2)


if __name__ == "__main__":
    unittest.main()
