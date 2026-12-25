#!/usr/bin/env python3
"""竞品广告查询：给一个官网域名、Facebook 主页或品牌名，同时查 Meta、Google、TikTok、LinkedIn 四个公开广告库，合成一张 CSV。
Find a competitor's ads: one site or brand name, four public ad libraries (Facebook and Instagram, Google, TikTok, LinkedIn), one CSV.

    python3 competitor_ads.py hubspot.com                               先报价，同意了才取
    python3 competitor_ads.py hubspot.com --each 100 --country US --yes
    python3 competitor_ads.py "Allbirds" --libraries meta,linkedin --past
    python3 competitor_ads.py https://www.facebook.com/weareallbirds --en

不用登录任何广告账户。只用 Python 自带模块，3.9 以上。断了用同一条命令再跑，取过的不再花钱。
Key 自己填进 .env，或放环境变量 DATAXAPI_API_KEY。English output: add --en.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import re
import signal
import sqlite3
import sys
import threading
import time
import unicodedata
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from decimal import Decimal
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, unquote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

SOURCE, COMMAND = "gh-competitor-ads-finder", "python3 competitor_ads.py"
if __package__:  # 从 PyPI 装的：命令是包名
    SOURCE, COMMAND = "pypi-competitor-ads-finder", "competitor-ads-finder"


# ---------- 取数和付费：每个请求发出前先记下编号和最高价。两个工具里这一段逐字相同 ----------

BASE = "https://api.dataxapi.com/v1/"
HERE = Path(__file__).resolve().parent
KEEP = 23 * 3600  # 同一个请求编号 24 小时内重发不会扣第二次；留一小时余量
ACCOUNT = {"unauthorized", "forbidden", "insufficient_balance", "account_suspended", "key_scope_denied", "key_budget_exceeded",
           "run_budget_exceeded", "cost_cap_exceeded", "uncharged_cost_limit"}  # 再问别的也一样
FINAL = {"not_found", "invalid_params", "request_not_served"}  # 再问一次也是这个回答
ENGLISH = False


def say(zh, en):
    return en if ENGLISH else zh


class Stop(Exception):
    """整次停下：Key、余额、花费上限、网络。"""


class Later(Exception):
    """这一项这次没取到，再跑一次会补。"""


class Cut(Exception):
    """隔了一个多小时，翻页接不上了。"""


class Unasked(Exception):
    """只报价的时候，碰到要花钱才知道的事。"""


class Stay(HTTPRedirectHandler):
    """不跟跳转：urllib 会带着 Key 跳到别的域名去。"""

    def redirect_request(self, *_):
        return None


OPENER = build_opener(Stay)


def http(path, key=None, headers=None, timeout=180):
    """一次请求。回答不完整、断线都当成没有回答。"""
    ask = Request(BASE + path, headers={"User-Agent": SOURCE, "X-Source": SOURCE, **({"Authorization": f"Bearer {key}"} if key else {}), **(headers or {})})
    try:
        try:
            with OPENER.open(ask, timeout=timeout) as reply:
                got = json.load(reply)
        except HTTPError as error:
            with error:
                got = json.load(error)
        return got if isinstance(got, dict) and "code" in got else {"code": "no_answer"}
    except (OSError, HTTPException, ValueError):
        return {"code": "no_answer"}


def usd(amount):
    whole, _, part = f"{Decimal(amount):.6f}".rstrip("0").partition(".")
    return f"${whole}.{part.ljust(2, '0')}"


class Store:
    """输出文件夹里的 .progress.sqlite3：问过什么、答了什么、花了多少。refresh：以前的回答都不算，重新问。"""

    def __init__(self, folder, refresh):
        self.path, self.db, self.turn = folder / ".progress.sqlite3", None, threading.RLock()
        self.since = time.time() if refresh else 0.0
        if self.path.exists():
            self.open()

    def open(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self.db.execute("create table if not exists asked(request text primary key, token text, sent real, cost text, answer text)")

    def row(self, request):
        with self.turn:
            found = self.db.execute("select token, sent, cost, answer from asked where request=?", (request,)).fetchone() if self.db else None
        return found if found and found[1] >= self.since else None

    def begin(self, request, price):
        """先记下再发。上次发出去没等到回答的，用回同一个编号。"""
        with self.turn:
            if not self.db:
                self.open()
            old = self.row(request)
            if old and time.time() - old[1] > KEEP:
                raise Later(say("上次问过、没等到回答，已经超过 23 小时；去控制台看那次扣没扣，要重新取就加 --refresh",
                                "asked over 23 hours ago with no answer; check your usage page, then add --refresh to ask anew"))
            if old:
                return old[0]
            self.db.execute("update asked set request=? where request=?", (f"old {uuid.uuid4()}", request))  # 花过的钱仍算在合计里
            token = str(uuid.uuid4())
            self.db.execute("insert into asked values(?,?,?,?,null)", (request, token, time.time(), str(price)))
            return token

    def settle(self, request, cost, answer):
        with self.turn:
            self.db.execute("update asked set cost=?, answer=? where request=?", (str(cost), json.dumps(answer, ensure_ascii=False), request))

    def free(self, request):
        """没有回答，又确定没扣钱。"""
        with self.turn:
            self.db.execute("delete from asked where request=?", (request,))

    def total(self):
        with self.turn:
            rows = self.db.execute("select cost, answer is null from asked").fetchall() if self.db else []
        return sum((Decimal(cost) for cost, _ in rows), Decimal(0)), sum(open_ for _, open_ in rows)


class Api:
    def __init__(self, key, store):
        self.key, self.store, self.known, self.turn = key, store, {}, threading.Lock()
        self.quoting, self.wanted, self.used = True, {}, {}
        self.cap = self.spent = self.earlier = self.held = Decimal(0)
        self.gap, self.next, self.lanes, self.silent, self.halt = 1.05, 0.0, 1, 0, None

    # 价格和账户，都不花钱
    def read(self, endpoints):
        """今天的价格和一页有几条。"""
        def one(endpoint):
            got = http(f"catalog/capabilities/{endpoint}", timeout=60)
            try:
                found = got["data"]["capability"]
                return endpoint, (Decimal(found["pricing"]["price"]), (found.get("page") or {}).get("typical"))
            except (KeyError, TypeError):
                raise Stop(say("读不到今天的价格，过一会儿再试", "Could not read today's prices; try again shortly")) from None
        with ThreadPoolExecutor(8) as pool:
            self.known.update(pool.map(one, dict.fromkeys(endpoints)))

    def price(self, endpoint):
        return self.known[endpoint][0]

    def page(self, endpoint):
        return self.known[endpoint][1]

    def account(self):
        """余额，和这个账户一秒能问几次。"""
        got = http("account", self.key, timeout=60)
        if got["code"] in ACCOUNT:
            raise Stop(message_of(got))
        if got["code"] != "ok":
            return None
        rate = got["data"]["rate"]
        self.gap, self.lanes = 60 / max(1, rate["per_minute"]) + 0.05, max(1, min(4, rate["concurrent"] - 1))
        return Decimal(got["data"]["balance"])

    # 问
    def want(self, endpoint, times=1):
        if times > 0:
            self.wanted[endpoint] = self.wanted.get(endpoint, 0) + times

    def most(self):
        return sum((self.price(endpoint) * times for endpoint, times in self.wanted.items()), Decimal(0))

    def ask(self, endpoint, params):
        """问一次，返回回答。问过的直接从本地读。"""
        request = json.dumps([endpoint, params], sort_keys=True, ensure_ascii=False)
        old = self.store.row(request)
        if old and old[3]:
            self.used[request] = old[1]
            return json.loads(old[3])
        if self.quoting:
            self.want(endpoint)
            raise Unasked(endpoint)
        price = self.price(endpoint)
        with self.turn:
            if self.halt:
                raise Stop(self.halt)
            if self.spent + self.held + price > self.cap:
                raise Stop(say(f"再取一项就超过上限 {usd(self.cap)}，加大 --max-spend 再跑", f"one more would pass the limit of {usd(self.cap)}; raise --max-spend and run again"))
            self.held += price
        cost, again = Decimal(0), False
        try:
            answer, cost, again = self.send(endpoint, params, request, price)
            return answer
        finally:
            waiting = self.store.row(request)
            with self.turn:  # 放回占着的额度和记下花费是一步；没等到回答、说不准扣没扣的，接着占着
                if not (waiting and not waiting[3]):
                    self.held -= price
                if again:
                    self.earlier += cost
                else:
                    self.spent += cost

    def send(self, endpoint, params, request, price):
        """返回 (回答, 花了多少, 是不是上一次运行时扣的)。"""
        tries = limited = 0
        while True:
            token = self.store.begin(request, price)
            with self.turn:
                at = max(time.monotonic(), self.next)
                self.next = at + self.gap
            time.sleep(max(0.0, at - time.monotonic()))
            got = http(f"{endpoint.replace('.', '/')}?{urlencode({**params, 'view': 'full'})}", self.key, {"Idempotency-Key": token, "X-Max-Price": str(price)})
            code = got["code"]
            if code == "ok" or code in FINAL:
                if code == "ok":
                    cost, answer = Decimal(str(got["meta"]["billing"]["amount"])), {"code": code, "data": got["data"], "page": got.get("page") or {}}
                else:
                    cost, answer = Decimal(str(got.get("amount") or 0)) if got.get("charged") else Decimal(0), {k: got.get(k) for k in ("code", "why", "message", "message_zh")}
                again = code == "ok" and got["meta"].get("replayed")
                if again:  # 头一次的回答丢了，那次扣了多少另查一下（不花钱）
                    past = http(f"calls?{urlencode({'idempotency_key': token})}", self.key, timeout=60)
                    cost = Decimal(str((past.get("data") or {}).get("charged") or price))
                self.silent = 0
                self.store.settle(request, cost, answer)
                self.used[request] = time.time()
                return answer, cost, bool(again and not tries)
            if got.get("charged") is False and got.get("retry") != "same_key":
                self.store.free(request)
            if code.startswith("cursor_"):
                raise Cut(code)
            if code == "max_price_exceeded":
                raise Stop(say("价格刚刚变了，再跑一次会按新价格报价", "the price has just changed; run it again for a new quote"))
            if code in ACCOUNT:
                raise Stop(message_of(got) + (f" {got['top_up_url']}" if got.get("top_up_url") else ""))
            limited, tries = (limited + 1, tries) if code == "rate_limited" else (limited, tries + 1)
            wait = got.get("retry_after_seconds") or 4
            if self.halt or limited >= 10 or tries >= (2 if got.get("retry") == "once" else 3) or wait > 90 or got.get("retry") in ("no", "after_fix"):
                with self.turn:
                    self.silent += 1
                    if self.silent >= 6:
                        raise Stop(say("连着 6 次没取到，先停下，过一会儿再跑", "six in a row did not come back; run it again in a while"))
                raise Later(say("没等到完整的回答", "no complete answer") if code == "no_answer" else message_of(got))
            time.sleep(wait)


def message_of(got):
    return got.get("message" if ENGLISH else "message_zh") or got.get("message") or got["code"]


def together(api, jobs):
    """几件事同时做，一件没成不连累别的；Key、余额、上限这类事才都停下。按 Ctrl+C 也停在这里，已取到的都在。"""
    left = list(jobs)

    def work():
        while not api.halt:
            try:
                job = left.pop(0)
            except IndexError:
                return
            try:
                job()
            except Stop as error:
                api.halt = api.halt or str(error)
            except Exception as error:  # 一个古怪的回答不毁掉别的
                print(f"  {type(error).__name__}: {error}", file=sys.stderr)

    lanes = [threading.Thread(target=work, daemon=True) for _ in range(min(api.lanes, len(left)))]
    try:
        for lane in lanes:
            lane.start()
        while any(lane.is_alive() for lane in lanes):
            time.sleep(0.05)
    except KeyboardInterrupt:  # 正在问的几项编号已经记下，下次用同一个编号取回，不会扣两次
        api.halt = say("中途被停了", "it was interrupted")


def find_key():
    """Key 依次找：环境变量、当前文件夹和本脚本旁边的 .env、以前用 DataXAPI 命令行登录时存下的。只发给 api.dataxapi.com，不打印。"""
    if os.environ.get("DATAXAPI_API_KEY", "").strip():
        return os.environ["DATAXAPI_API_KEY"].strip()
    for file in (Path(".env"), HERE / ".env"):
        if file.is_file():
            found = re.search(r"^\s*(?:export\s+)?DATAXAPI_API_KEY\s*=\s*[\"']?([^\s\"'#]+)", file.read_text("utf-8-sig"), re.M)
            if found:
                return found[1]
    try:
        login = Path(os.environ.get("DATAXAPI_CONFIG") or Path.home() / ".config" / "dataxapi" / "config.json")
        return str(json.loads(login.read_text("utf-8")).get("api_key") or "")
    except (OSError, ValueError, AttributeError):
        return ""


def agreed(api, names, limit, yes):
    """先说这次最多花多少，同意了才开始。返回 None 就往下走，返回数字就带着它退出。"""
    for endpoint, times in api.wanted.items():
        print(say(f"  {names[endpoint][0]}：最多 {times} 次 × {usd(api.price(endpoint))}", f"  {names[endpoint][1]}: at most {times} × {usd(api.price(endpoint))}"))
    most = api.most()
    api.cap = most if limit is None else min(limit, most)
    if not most:
        print(say("都取过了，这次不花钱。要重新取加 --refresh。", "Everything is already here: nothing to pay. Add --refresh to fetch it anew."))
        return None
    print(say(f"这次最多 {usd(most)}，失败不收费。", f"This run costs at most {usd(most)}. Failed calls are not charged.")
          + (say(f"到 --max-spend 的 {usd(limit)} 就停。", f" It stops at your --max-spend of {usd(limit)}.") if limit is not None and limit < most else ""))
    if not api.key:
        page = say(f"https://dataxapi.com/zh/signin/?button={SOURCE}", f"https://dataxapi.com/signin/?button={SOURCE}")
        print(say(f"还没有 Key，所以只报价。领 Key，注册送 $0.10 试用，不用绑卡：{page}\n自己填进当前文件夹的 .env：DATAXAPI_API_KEY=dx_...，再跑同一条命令。",
                  f"No key yet, so this is only the quote. Get one, with $0.10 of free trial credit and no card: {page}\nPut DATAXAPI_API_KEY=dx_... in a .env file in this folder yourself, then run the same command."))
        return 1 if yes else 0
    balance = api.account()
    if balance is not None and balance < api.cap:
        print(say(f"余额 {usd(balance)}，可能不够取完；不够时会停下，已取到的都留着。", f"Your balance is {usd(balance)}, which may not cover all of it; it stops there and keeps what it has."))
    if not yes:
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            print(say("以上是报价，还没花钱。加 --yes 再跑就开始。", "This is the quote: nothing was spent. Add --yes to start."))
            return 0
        try:
            answer = input(say("开始吗？[y/N] ", "Start? [y/N] "))
        except (EOFError, KeyboardInterrupt):
            answer = ""
        if answer.strip().lower() not in ("y", "yes", "是", "好"):
            print(say("没有开始，没花钱。", "Not started, nothing spent."))
            return 0
    return None


def closing(api):
    """花了多少。"""
    total, waiting = api.store.total()
    print(say(f"这次扣费 {usd(api.spent)}", f"Charged {usd(api.spent)} this time")
          + (say(f"，另取回上次断开前已扣 {usd(api.earlier)} 的结果", f", and got back what {usd(api.earlier)} had already paid for") if api.earlier else "")
          + say(f"；这个文件夹一共 {usd(total)}", f"; {usd(total)} in this folder in all")
          + (say(f"（含 {waiting} 个没等到回答的，按最高价算）", f" (with {waiting} unanswered, counted at their top price)") if waiting else "") + say("。", "."))
    if api.halt:
        print(say(f"停下了：{api.halt}。用同一条命令再跑，会接着来，取过的不再花钱。", f"Stopped: {api.halt}. Run the same command again to go on; what you have is not paid for again."))


# ---------- 存表 ----------

def text_of(value):
    return value.strip() if isinstance(value, str) and value.strip() else None


def figure(value):
    """平台给的数，9.0 写成 9。没有就是 None，不写成 0。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value) if float(value).is_integer() else value


def line(value):
    return " ".join(str(value or "").split())


def cell(value):
    """= + - @ 开头的文字，表格软件会当公式算，前面加个单引号，按文字存。"""
    if value is None:
        return ""
    return "'" + value if isinstance(value, str) and re.match(r"\s*[=+\-@\t\r＝＋－＠]", value) else value


def write(path, text, encoding="utf-8"):
    path.parent.mkdir(parents=True, exist_ok=True)
    draft = path.with_name(path.name + ".tmp")
    with draft.open("w", encoding=encoding, newline="") as file:
        file.write(text)
    draft.replace(path)


def write_csv(path, head, rows):
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerows([head, *([cell(value) for value in row] for row in rows)])
    write(path, out.getvalue(), "utf-8-sig")  # 带 BOM，Excel 打开中文不乱码


def markdown(head, rows):
    """一张 Markdown 表，整列都空的不写。"""
    kept = [n for n in range(len(head)) if any(row[n] is not None for row in rows)]
    show = lambda value: "" if value is None else re.sub(r"\s*[\r\n]+\s*", " ", re.sub(r"<(?=[a-zA-Z/!])", "&lt;", str(value))).replace("|", "\\|")
    return "\n".join("| " + " | ".join(row) + " |" for row in ([head[n] for n in kept], ["---"] * len(kept), *([show(row[n]) for n in kept] for row in rows)))


def file_name(parts):
    """条件写进文件名：换个条件就是另一个文件，不盖掉上一次的。"""
    name = "-".join(re.sub(r"[\\/:*?\"<>|#%&{}$!'`@+=~^\s\x00-\x1f]+", " ", part).strip().replace(" ", "_") for part in parts if part)
    return name if len(name) <= 80 else f"{name[:70]}-{hashlib.sha256(name.encode()).hexdigest()[:6]}"


def fetched(api):
    """数据是什么时候取的：接着跑的，前后不是一个时间。"""
    show = lambda at: datetime.fromtimestamp(at).strftime("%Y-%m-%d %H:%M")
    times = [show(at) for at in (min(api.used.values()), max(api.used.values()))] if api.used else []
    return say(" 到 ", " to ").join(dict.fromkeys(times))


def number(text):
    """5万、1.2w、50k、10,000 都认。"""
    found = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(万|w|千|k)?", text.strip().replace(",", "").lower())
    if not found:
        raise argparse.ArgumentTypeError(say(f"“{text}”不是数字，可以写 50000、5万、50k", f"'{text}' is not a number; write 50000 or 50k"))
    value = Decimal(found[1]) * {"万": 10000, "w": 10000, "千": 1000, "k": 1000, None: 1}[found[2]]
    return int(value) if value == int(value) else float(value)


def dollars(text):
    try:
        value = Decimal(text)
        if value.is_finite() and value > 0:
            return value
    except ArithmeticError:
        pass
    raise argparse.ArgumentTypeError(say("要一个大于 0 的美元数", "a dollar amount above 0"))


def add_common(parser):
    parser.add_argument("--yes", action="store_true", help=say("看过报价，直接开始", "start without asking"))
    parser.add_argument("--max-spend", type=dollars, metavar="USD", help=say("这次最多花多少美元，默认就是报价的那个数", "the most this run may cost; by default, what was quoted"))
    parser.add_argument("--out", type=Path, default=Path("out"), help=say("存到哪个文件夹，默认 out", "output folder, by default out"))
    parser.add_argument("--refresh", action="store_true", help=say("以前取过的不算，重新取（重新收费）", "fetch anew what is already here (paid again)"))
    parser.add_argument("--en", action="store_true", help="output in English")


def ready():
    """一行一行马上显示；打不出的字换成问号，不报错；被超时掐断也先存好。"""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(line_buffering=True, errors="replace")
    if threading.current_thread() is threading.main_thread():
        for stop in (signal.SIGINT, signal.SIGTERM):
            signal.signal(stop, signal.default_int_handler)


# ---------- 共用的到这里 ----------

# ---------- 四个广告库各怎么问 ----------

LIBRARIES = {"meta": "Meta", "google": "Google", "tiktok": "TikTok", "linkedin": "LinkedIn"}
# TikTok 的公开广告库只有这些国家：欧盟和欧洲经济区、英国、巴西、土耳其
TIKTOK = "AT BE BG HR CY CZ DK EE FI FR DE GR HU IE IT LV LT LU MT NL PL PT RO SK SI ES SE IS LI NO GB BR TR".split()
PAGE, WHO, WHO_GOOGLE = "facebook.pages.get", "meta.advertisers.search", "google.advertisers.search"
META, META_PAST, GOOGLE_SITE, GOOGLE_ONE = "meta.advertisers.ads.list", "meta.advertisers.ads.history.list", "google.domains.ads.list", "google.advertisers.ads.list"
TIKTOK_ALL, TIKTOK_IN, LINKEDIN = "tiktok.ads.search", "tiktok.ads.region.search", "linkedin.ads.search"
NAMES = {  # 接口：做什么
    PAGE: ("看 Facebook 主页是谁", "read the Facebook page"), WHO: ("在 Meta 广告库找这个品牌", "find the brand in Meta's library"),
    WHO_GOOGLE: ("在 Google 广告库找这个品牌", "find the brand in Google's library"),
    META: ("Meta 在投的广告，一页约 30 条", "Meta ads now running, about 30 a page"), META_PAST: ("Meta 广告，含已停投，一页约 30 条", "Meta ads, stopped ones too, about 30 a page"),
    GOOGLE_SITE: ("Google 投向官网的广告，一页约 40 条", "Google ads leading to the site, about 40 a page"), GOOGLE_ONE: ("Google 广告，一页约 40 条", "Google ads, about 40 a page"),
    TIKTOK_ALL: ("TikTok 广告，一页约 12 条", "TikTok ads, about 12 a page"), TIKTOK_IN: ("TikTok 广告，一页约 12 条", "TikTok ads, about 12 a page"),
    LINKEDIN: ("LinkedIn 广告，一页约 24 条", "LinkedIn ads, about 24 a page"),
}


def serves(library, country):
    return not country or library != "tiktok" or country in TIKTOK


# ---------- 要查的是谁：网址在本机拆开，发出去的只有域名、主页地址、编号或名字 ----------

SECOND = r"(?:com?|net|org|gov|edu|ac|or|ne)"  # shop.brand.co.uk 是 brand.co.uk 的
HOSTS = r"(?:^|\.)(?:myshopify\.com|wixsite\.com|webflow\.io|github\.io|vercel\.app|netlify\.app|pages\.dev|carrd\.co|blogspot\.com|wordpress\.com|squarespace\.com)$"
NOBODY = (r"(?:ads|business|groups|watch|marketplace|gaming|events|login|help|policies|privacy|share|reel|reels|photo|photos|video|videos|stories|hashtag|search|home"
          r"|sharer|plugins|dialog|tr|people|pages|profile\.php|permalink\.php|story\.php|photo\.php)")
PROFILES = ((r"(^|\.)linkedin\.com$", r"/(?:company|showcase|school)/([^/]+)"), (r"(^|\.)instagram\.com$", r"/(?!p/|reel|explore|stories|accounts)([\w.]+)/?$"),
            (r"(^|\.)tiktok\.com$", r"/@([\w.]+)"))


def domain_of(host):
    parts = host.lower().split(".")
    three = len(parts) > 2 and ((len(parts[-1]) == 2 and re.fullmatch(SECOND, parts[-2])) or re.search(HOSTS, host.lower()))
    return ".".join(parts[-3 if three else -2:])


def titled(text):
    return re.sub(r"[-_.]+", " ", text).strip()


def brand_at(address):
    """一个网址 → {name, domain?, page?, meta?}。认不出返回 None。"""
    text = address.strip()
    try:
        url = urlsplit(text if re.match(r"[a-z][a-z\d+.-]*:", text, re.I) else "https://" + text)
        host = (url.hostname or "").lower()
    except ValueError:
        return None
    if url.scheme not in ("http", "https") or not re.fullmatch(r"(?:[^\W_](?:[\w-]*[^\W_])?\.)+[^\W\d_][^\W_-]*(?:-[^\W_]+)*", host):
        return None
    query = {name: values[0] for name, values in parse_qs(url.query).items()}
    if re.search(r"(^|\.)(facebook|fb)\.com$", host):
        parts = [part for part in url.path.split("/") if part]
        first = parts[0] if parts else ""
        if url.path.startswith("/ads/library") and re.fullmatch(r"\d{5,}", query.get("view_all_page_id", "")):
            return {"name": "", "meta": query["view_all_page_id"]}
        if first.lower() == "profile.php":
            return {"name": "", "page": {"id": query["id"]}} if re.fullmatch(r"\d{5,}", query.get("id", "")) else None
        # 老地址：/pages/名字/编号、/people/名字/编号、/名字-编号
        old = next((part for part in parts if re.fullmatch(r"\d{5,}", part)), None) if first.lower() in ("pages", "people") else (re.search(r"-(\d{9,})$", first) or [None, None])[1]
        if old:
            return {"name": "", "page": {"id": old}}
        ok = re.fullmatch(r"[\w.-]{3,}", first, re.A) and not re.fullmatch(NOBODY, first, re.I)
        return {"name": "", "page": {"url": f"https://www.facebook.com/{first}"}} if ok else None
    if host == "adstransparency.google.com":
        return brand_at(query["domain"]) if query.get("domain") else None
    for of, path in PROFILES:
        if re.search(of, host):
            found = re.match(path, unquote(url.path))
            return {"name": titled(found[1])} if found else None
    if re.search(r"(^|\.)(facebook|fb|linkedin|instagram|tiktok|google|youtube|x|twitter)\.com$", host) and url.path not in ("", "/"):
        return None
    domain = domain_of(host)
    return {"name": titled(domain.split(".")[0]), "domain": domain}


def brand_in(text):
    """写的是网址，还是名字。"""
    said = text.strip()
    if not re.search(r"\s", said) and re.search(r"[./]", said):
        return brand_at(said) or (None if "/" in said else {"name": said[:80]})
    return {"name": said[:80]} if re.search(r"[^\W_]", said) else None


# ---------- 是不是它：认不准的不混进来 ----------

def words_of(text):
    plain = "".join(char for char in unicodedata.normalize("NFKD", text) if not unicodedata.category(char).startswith("M"))
    return re.findall(r"[^\W_]+", plain.lower())


def squeezed(text):
    return "".join(words_of(text))


def same(one, other):
    return squeezed(one) != "" and squeezed(one) == squeezed(other)


def begins(wanted, name):
    begun = ""
    for word in name:
        begun += word
        if begun == wanted or (re.search(r"[\u3040-\u30ff\u3400-\u9fff]", wanted) and begun.startswith(wanted)):  # 中文、日文名字中间没有空格
            return True
        if not wanted.startswith(begun):
            return False
    return False


def belongs(brand, advertiser):
    """广告主的名字以品牌开头，按整个词算：Anker Innovations 是 Anker 的，Ankeri 不是。开头的 The 不算。"""
    wanted, name = squeezed(brand), words_of(advertiser)
    return wanted != "" and (begins(wanted, name) or begins(re.sub(r"^the(?=.{3})", "", wanted), name[1:] if name[:1] == ["the"] else name))


REGISTERED = set(("inc incorporated llc ltd limited co company corp corporation plc pty lp llp gmbh ag kg bv nv sa sas sarl srl spa sl ab as aps oy pte pvt kk group holding holdings "
                  "international global the usa us uk eu europe america americas canada australia ireland").split())


def registered(brand, advertiser):
    """品牌名后面只剩公司类型和地区：Gymshark USA Inc 就是 Gymshark；Anker Custom Homes, LLC 可能是任何人。"""
    name = words_of(re.sub(r"\b([^\W\d_])\.(?=[^\W\d_]\b)", r"\1", advertiser))
    upto = next((n for n in range(len(name)) if begins(squeezed(brand), name[:n + 1])), None)
    return squeezed(brand) != "" and upto is not None and all(word in REGISTERED for word in name[upto + 1:])


def best(library, brand, candidates):
    """Meta 取名字完全一样、点赞最多的主页，Google 取用这个名字注册、广告最多的公司。没有就不猜。"""
    fit = [one for one in candidates if one["library"] == library and (same if library == "meta" else registered)(brand, one["name"])]
    return max(fit, key=lambda one: one["size"], default=None)


# ---------- 取：先认人，再一个库一页一页取。只报价时走的是同一段 ----------

class Source:
    """问一个库的一个广告主、一个网站或一个名字。"""

    def __init__(self, library, key, endpoint, params, pages):
        self.library, self.key, self.endpoint, self.params, self.pages = library, key, endpoint, params, pages
        self.left, self.ended, self.why, self.more, self.rows = pages, "", "", False, []


class Job:
    def __init__(self, brand, args):
        self.brand, self.each, self.country, self.past, self.also = dict(brand), args.each, args.country, args.past, args.also
        self.asked = args.libraries
        self.usable = [library for library in self.asked if serves(library, self.country)]
        self.looked, self.unknown, self.candidates, self.sources = set(), {}, [], []

    def endpoint(self, library):
        return {"meta": META_PAST if self.past else META, "google": GOOGLE_SITE if self.brand.get("domain") else GOOGLE_ONE,
                "tiktok": TIKTOK_IN if self.country else TIKTOK_ALL, "linkedin": LINKEDIN}[library]

    def lookups(self):
        """认人要问的几件事。"""
        brand, wanted = self.brand, []
        if brand.get("page") and not brand.get("meta"):
            wanted.append("page")
        if "meta" in self.usable and not brand.get("meta") and not brand.get("page"):
            wanted.append("meta")
        if "google" in self.usable and not brand.get("domain"):
            wanted.append("google")
        return [name for name in wanted if name not in self.looked]


def pages_for(api, endpoint, ads):
    return -(-ads // (api.page(endpoint) or 20))


def look(api, job):
    brand = job.brand

    def ask(name, endpoint, params):
        """返回一批结果；没有这个人返回空。这次没问到的，留着下次。"""
        try:
            got = api.ask(endpoint, params)
        except Unasked:
            return None
        except Later as error:
            job.unknown[name] = str(error)
            return None
        job.looked.add(name)
        data = got.get("data") or {}
        return data.get("items") or ([data["item"]] if data.get("item") else [])

    if "page" in job.lookups():
        found = ask("page", PAGE, brand["page"])
        if found:  # 主页说出它的名字和在广告库里的编号；官网明摆着是它的，Google 就按官网查，比按名字准
            page, more = found[0], found[0].get("ext") or {}
            brand["name"] = brand["name"] or page.get("name") or ""
            if isinstance(more.get("ad_library_id"), str):
                brand["meta"] = more["ad_library_id"]
            at = brand_in(str(more.get("website") or ""))
            if not brand.get("domain") and at and at.get("domain") and same(at["name"], brand["name"]):
                brand["domain"] = at["domain"]
        if "page" not in job.looked:
            if api.quoting and "google" in job.usable and not brand.get("domain"):
                api.want(WHO_GOOGLE)
            return
        if not brand["name"]:
            return
    names = {"meta": (WHO, {"query": brand["name"]}), "google": (WHO_GOOGLE, {"query": brand["name"], **({"region": job.country} if job.country else {})})}

    def one(library):
        for item in ask(library, *names[library]) or []:
            more = item.get("ext") or {}
            if isinstance(item.get("id"), str) and isinstance(item.get("name"), str) and not any(each["id"] == item["id"] for each in job.candidates):
                job.candidates.append({"library": library, "id": item["id"], "name": item["name"], "size": figure(more.get("likes" if library == "meta" else "ads_estimate")) or 0,
                                       "where": item.get("region") or more.get("username") or ""})

    jobs = [lambda library=library: one(library) for library in job.lookups() if library in names]
    if api.quoting or not jobs:
        for each in jobs:
            each()
    else:
        together(api, jobs)


def line_up(api, job):
    """知道是谁了，把每个库要取的排好。"""
    brand, region = job.brand, {"region": job.country} if job.country else {}

    def put(library, key, endpoint, params):
        if not any(source.key == key for source in job.sources):
            job.sources.append(Source(library, key, endpoint, {**params, **region}, pages_for(api, endpoint, job.each)))

    for library in job.usable:
        if library == "meta":
            one = brand.get("meta") or (best("meta", brand["name"], job.candidates) or {}).get("id")
            if one:
                put("meta", f"meta:{one}", job.endpoint("meta"), {"id": one})
        elif library == "google" and brand.get("domain"):
            put("google", "google", GOOGLE_SITE, {"domain": brand["domain"]})
        elif library == "google":
            one = best("google", brand["name"], job.candidates)
            if one:
                put("google", f"google:{one['id']}", GOOGLE_ONE, {"id": one["id"]})
        elif brand["name"]:
            put(library, library, job.endpoint(library), {"advertiser": brand["name"]})
        for of, id_ in job.also:
            if of == library:
                put(library, f"{library}:{id_}", job.endpoint("meta") if library == "meta" else GOOGLE_ONE, {"id": id_})


def by_name(library):
    """按名字模糊查的库，会混进别家。"""
    return library in ("tiktok", "linkedin")


def read(api, job, source):
    cursor = None
    for page in range(1, source.pages + 1):
        try:
            got = api.ask(source.endpoint, {**source.params, **({"cursor": cursor} if cursor else {})})
        except Unasked:
            return api.want(source.endpoint, source.left - 1)
        except Later as error:
            source.why = str(error)
            return
        except Cut:
            source.ended = "cut"
            return
        if got["code"] != "ok":
            source.left, source.ended = 0, "" if got["code"] == "not_found" else message_of(got)
            return
        items = got["data"].get("items") or []
        had = {row["id"] for row in source.rows}
        source.rows += [{**item, "library": source.library} for item in items if isinstance(item.get("id"), str) and item["id"] not in had]
        cursor = got["page"].get("next_cursor") if got["page"].get("has_more") else None
        if cursor and by_name(source.library) and not any(belongs(job.brand["name"], advertiser_of(item)) for item in items):
            cursor = None  # 一整页都是别家，后面的也是
        source.more, source.left = bool(cursor), source.left - 1 if cursor else 0
        if not api.quoting:
            print(say(f"  {LIBRARIES[source.library]} 第 {page} 页，已取到 {len(source.rows)} 条", f"  {LIBRARIES[source.library]}, page {page}: {len(source.rows)} so far"), flush=True)
        if not cursor:
            return


def fetch(api, job):
    look(api, job)
    line_up(api, job)
    if api.quoting:
        for source in job.sources:
            read(api, job, source)
        for library in job.usable:  # 还不知道是谁的，先按找得到算
            if job.lookups() and not any(source.library == library for source in job.sources) and ("page" in job.lookups() or library in job.lookups()):
                api.want(job.endpoint(library), pages_for(api, job.endpoint(library), job.each))
    else:
        together(api, [lambda source=source: read(api, job, source) for source in job.sources])


# ---------- 取回来的：谁的、几条同文案、表里有哪些列 ----------

def advertiser_of(row):
    return str((row.get("advertiser") or {}).get("name") or "")


def ads_of(job):
    """每条广告带上：同一个广告主有几条文案一字不差。按广告库排，库里按平台给的顺序。"""
    rows, had = [], set()
    for library in job.asked:
        for source in job.sources:
            for row in source.rows if source.library == library else ():
                if (library, row["id"]) not in had:
                    had.add((library, row["id"]))
                    rows.append(row)
    says = lambda row: bool(row.get("title") or row.get("text"))
    copy = lambda row: (row["library"], advertiser_of(row), row.get("title") or "", row.get("text") or "")
    alike = {}
    for row in rows:
        if says(row):
            alike[copy(row)] = alike.get(copy(row), 0) + 1
    return [{**row, "same": alike[copy(row)] if says(row) else None} for row in rows]


def ours(job, row, include):
    """是不是这个品牌的。Meta、Google 是按编号或官网取的；另外两个按名字对，对不上的不放进表。"""
    name = advertiser_of(row)
    return not by_name(row["library"]) or belongs(job.brand["name"], name) or any(squeezed(name) == squeezed(one) for one in include)


def ext(row):
    return row.get("ext") or {}


def day(value):
    return value[:10] if isinstance(value, str) and re.match(r"\d{4}-\d\d-\d\d", value) else None


def days_of(row):
    """第一天到最后一天，两头都算。"""
    first, last = day(row.get("first_shown_at")), day(row.get("last_shown_at"))
    try:
        return (date.fromisoformat(last) - date.fromisoformat(first)).days + 1 if first and last and last >= first else None
    except ValueError:
        return None


FORMATS = {"image": ("图片", "Image"), "video": ("视频", "Video"), "carousel": ("轮播", "Carousel"), "text": ("文字", "Text")}
PLACES = {"facebook": "Facebook", "instagram": "Instagram", "messenger": "Messenger", "audience_network": "Audience Network", "threads": "Threads", "whatsapp": "WhatsApp"}


def format_of(row):
    known = FORMATS.get(row.get("format"))
    return known[ENGLISH] if known else text_of(ext(row).get("format_label")) or (say("其他", "Other") if row.get("format") == "other" else None)


def places_of(row):
    shown = ext(row).get("platforms") or {}
    return text_of(say("、", ", ").join(name for id_, name in PLACES.items() if shown.get(id_) is True))


def aim(name):
    """平台写的一句定向说明，去掉每句都有的开头。"""
    return lambda row: text_of(line(re.sub(r"^\s*Targeting includes\s*", "", str(ext(row).get(name) or ""), flags=re.I)))


def links(value):
    return "\n".join(one for one in value if isinstance(one, str)) or None if isinstance(value, list) else None


def cards_of(row):
    said = list(dict.fromkeys(filter(None, (line(card.get("title")) for card in ext(row).get("cards") or []))))
    return "\n".join(f"{n}. {title}" for n, title in enumerate(said, 1)) if len(said) > 1 else None


def running(row):
    active = ext(row).get("active")
    return say("是", "Yes") if active is True else say("否", "No") if active is False else None


COLUMNS = (
    ("广告库", "Ad library", lambda row: LIBRARIES[row["library"]]), ("广告主", "Advertiser", lambda row: text_of(advertiser_of(row))), ("形式", "Format", format_of),
    ("标题", "Headline", lambda row: text_of(row.get("title"))), ("正文", "Text", lambda row: text_of(row.get("text"))), ("按钮", "Button", lambda row: text_of(ext(row).get("cta"))),
    ("落地页", "Landing page", lambda row: text_of(row.get("landing_url"))), ("开始投放", "First shown", lambda row: day(row.get("first_shown_at"))),
    ("最后投放", "Last shown", lambda row: day(row.get("last_shown_at"))), ("投放天数", "Days shown", days_of), ("同文案广告数", "Ads with this copy", lambda row: row["same"]),
    ("还在投", "Still running", running), ("投放位置", "Shown on", places_of), ("展示次数", "Impressions", lambda row: text_of(ext(row).get("impressions_range"))),
    ("触达人数", "People reached", lambda row: text_of(ext(row).get("audience_range"))), ("定向地区", "Locations targeted", aim("targeting_location")),
    ("定向语言", "Languages targeted", aim("targeting_language")), ("轮播各卡片标题", "Headlines of the cards", cards_of), ("原广告", "Ad", lambda row: text_of(row.get("url"))),
    ("图片链接", "Images", lambda row: links(row.get("images"))), ("视频链接", "Videos", lambda row: links(row.get("videos"))), ("广告编号", "Ad ID", lambda row: text_of(row.get("id"))),
)
UNREAD = ("Images", "Videos", "Ad ID")  # 长链接不放进给人和 AI 读的 Markdown
FIGURES = ("数据来自 Meta、Google、TikTok、LinkedIn 对外公开的广告库。展示次数和触达人数是平台给出的区间。",
           "From the public ad libraries of Meta, Google, TikTok and LinkedIn. Impressions and people reached are the ranges the platforms give.")


# ---------- 说清楚、存下来 ----------

def shortfall(job, rows, include):
    """少了什么、为什么。前半是还能补的，后半是平台就这么多，或者要人来定的。"""
    owed, known = [], []
    of = {library: [source for source in job.sources if source.library == library] for library in job.usable}
    if job.brand.get("page") and not job.brand["name"] and "page" in job.looked:
        return [say("没有找到这个 Facebook 主页，请检查网址，或者直接写品牌名。", "This Facebook page was not found. Check the address, or give the brand's name.")], []
    for library in job.usable:
        name, mine = LIBRARIES[library], [row for row in rows if row["library"] == library]
        for source in of[library]:
            if source.ended == "cut":
                owed.append(say(f"{name}：隔了一个多小时，翻页接不上了，还差 {source.left} 页。已取到的都在；要后面的，加 --refresh 重新取。",
                                f"{name}: more than an hour has passed, so it cannot go on; {source.left} page(s) are not here. Add --refresh to fetch it anew."))
            elif source.ended:
                owed.append(say(f"{name}：这样查不了，{source.ended}", f"{name}: this cannot be searched: {source.ended}"))
            elif source.left:
                owed.append(say(f"{name}：还差 {source.left} 页没取{'，' + source.why if source.why else ''}。", f"{name}: {source.left} page(s) not fetched yet{': ' + source.why if source.why else ''}."))
        if not of[library]:
            near = sorted((one for one in job.candidates if one["library"] == library), key=lambda one: -one["size"])[:5]
            if library in job.unknown or "page" in job.unknown or not (library in job.looked or "page" in job.looked):
                owed.append(say(f"{name}：还没问到它在这里是谁{'，' + job.unknown[library] if library in job.unknown else ''}。", f"{name}: not known yet who it is there{': ' + job.unknown[library] if library in job.unknown else ''}."))
            elif near:
                known.append(say(f"{name}：没有完全同名的广告主，所以没取。是下面哪个，就加上再跑：", f"{name}: no advertiser has exactly this name, so none was fetched. If it is one of these, add it and run again:")
                             + "".join(f"\n    --also {library}:{one['id']}  {one['name']}" + (f" ({one['where']})" if one["where"] else "") for one in near))
            else:
                known.append(say(f"{name}：没有找到叫这个名字的广告主。", f"{name}: no advertiser goes by this name."))
        elif not mine and not any(source.left for source in of[library]) and not any(source.ended for source in of[library]):
            known.append(say(f"{name}：公开广告库里没有它的广告。", f"{name}: the public library has none of its ads."))
        elif mine and not any(ours(job, row, include) for row in mine):
            known.append(say(f"{name}：只查到别的公司的广告。", f"{name}: only other companies' ads came up."))
    for library in job.asked:
        if library not in job.usable:
            known.append(say(f"{LIBRARIES[library]}：公开广告库里没有这个国家，这次没有查。", f"{LIBRARIES[library]}: its public library does not cover this country, so it was not searched."))
    return owed, known


def who_in(job, rows, include):
    """谁投的，各几条，算不算它的。"""
    count = {}
    for row in rows:
        key = (row["library"], advertiser_of(row), ours(job, row, include))
        count[key] = count.get(key, 0) + 1
    return count


def save(api, job, args, rows, notes):
    brand = job.brand.get("domain") or job.brand["name"] or next(iter((job.brand.get("page") or {"": job.brand.get("meta", "")}).values()))
    brand = re.sub(r"^https://www\.", "", brand)
    asked = [LIBRARIES[library] for library in job.asked] if len(job.asked) < 4 else []
    parts = [brand, "+".join(asked), job.country or "", say("含已停投", "with stopped ads") if job.past and "meta" in job.usable else ""]
    path = args.out / file_name([brand.replace("/", " "), say("广告", "ads"), " ".join(asked), *parts[2:]])
    csv_path, md_path = path.with_name(path.name + ".csv"), path.with_name(path.name + ".md")
    write_csv(csv_path, [column[ENGLISH] for column in COLUMNS], [[column[2](row) for column in COLUMNS] for row in rows])
    shown = [column for column in COLUMNS if column[1] not in UNREAD]
    write(md_path, "\n".join([f"# {' · '.join(filter(None, parts))}", "", markdown([column[ENGLISH] for column in shown], [[column[2](row) for column in shown] for row in rows]), "",
                              *([*notes, ""] if notes else []), FIGURES[ENGLISH] + say("取数时间 ", " Fetched ") + fetched(api) + say("。取数工具：DataXAPI，https://dataxapi.com", ". Fetched with DataXAPI, https://dataxapi.com"), ""]))
    return csv_path, md_path


# ---------- 命令行 ----------

def also_of(text):
    found = re.fullmatch(r"(meta):(\d{5,})|(google):(AR\d+)", text)
    if not found:
        raise argparse.ArgumentTypeError(say("写成 meta:数字编号 或 google:AR 开头的编号", "write meta:<number> or google:AR<number>"))
    return (found[1] or found[3], found[2] or found[4])


def country_of(text):
    code = {"UK": "GB"}.get(text.upper(), text.upper())
    if not re.fullmatch(r"[A-Z]{2}", code):
        raise argparse.ArgumentTypeError(say("写两个字母的国家代码，如 US、GB、DE", "a two-letter country code, such as US, GB or DE"))
    return code


def options(argv):
    parser = argparse.ArgumentParser(prog=COMMAND, description=__doc__.replace("python3 competitor_ads.py", COMMAND), formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("target", help=say("竞品的官网、Facebook 主页，或品牌名", "the competitor's site, Facebook page or name"))
    parser.add_argument("--name", default="", help=say("它在广告库里用的名字，和域名不一样时写上", "the name it advertises under, where the domain does not say it"))
    parser.add_argument("--libraries", default="meta,google,tiktok,linkedin", metavar="…", help=say("查哪几个库，逗号隔开，默认四个都查", "which libraries, separated by commas; all four by default"))
    parser.add_argument("--each", type=int, default=40, metavar="N", help=say("每个库最多约取几条，默认 40，按整页取", "about how many ads from each library, 40 by default, in whole pages"))
    parser.add_argument("--country", type=country_of, metavar="US", help=say("只看在这个国家投放的，两个字母的代码", "only ads shown in this country, a two-letter code"))
    parser.add_argument("--past", action="store_true", help=say("Meta 也取已经停投的", "Meta: include ads that have stopped"))
    parser.add_argument("--also", type=also_of, action="append", default=[], metavar="meta:ID", help=say("再加一个广告主，编号照提示里给的写，可以写几次", "one more advertiser, by the ID the tool names; can be repeated"))
    parser.add_argument("--include", action="append", default=[], metavar=say("广告主名字", "ADVERTISER"), help=say("名字对不上、但确实是它的广告主，也放进表，可以写几次", "an advertiser whose name does not match but is the brand's; can be repeated"))
    add_common(parser)
    args = parser.parse_args(argv)
    args.libraries = list(dict.fromkeys(filter(None, re.split(r"[,，\s]+", args.libraries.lower()))))
    for library in args.libraries:
        if library not in LIBRARIES:
            parser.error(say(f"--libraries 没有 {library}，可以写：{'、'.join(LIBRARIES)}", f"--libraries takes no {library}; choose from {', '.join(LIBRARIES)}"))
    if not args.libraries or not 1 <= args.each <= 2000:
        parser.error(say("--libraries 至少写一个，--each 要在 1 到 2000 之间", "--libraries takes at least one, --each 1 to 2000"))
    brand = brand_in(args.target)
    if not brand:
        parser.error(say("认不出是哪个品牌。请给官网首页、Facebook 主页，或者直接写品牌名", "this does not say which brand it is; give the site's home page, a Facebook page, or the name"))
    if args.name.strip():
        brand["name"] = args.name.strip()[:80]
    if not brand["name"] and not brand.get("page") and any(library != "meta" for library in args.libraries):
        parser.error(say("再加一个 --name 品牌名；只查 Meta 的话加 --libraries meta", "add --name with the brand's name, or --libraries meta to search Meta alone"))
    return args, brand


def main(argv=None):
    global ENGLISH
    argv = sys.argv[1:] if argv is None else argv
    ENGLISH = "--en" in argv
    ready()
    args, brand = options(argv)
    api = Api(find_key(), Store(args.out, args.refresh))
    try:
        api.read(NAMES)
        fetch(api, Job(brand, args))  # 先只读本地有的，把最多花多少算出来
        who = " · ".join(filter(None, (brand["name"], brand.get("domain"), str(next(iter((brand.get("page") or {"": brand.get("meta") or ""}).values()))))))
        print(say(f"要查的：{who}", f"Looking for: {who}"))
        code = agreed(api, NAMES, args.max_spend, args.yes)
        if code is not None:
            return code
        api.quoting = False
        job = Job(brand, args)
        fetch(api, job)
        rows = ads_of(job)
        mine = [row for row in rows if ours(job, row, args.include)]
        owed, known = shortfall(job, rows, args.include)
        print(say(f"\n取到 {len(rows)} 条，放进表 {len(mine)} 条" + ("：" if mine else "。"), f"\n{len(rows)} ads fetched, {len(mine)} in the table" + (":" if mine else ".")))
        left_out = []
        for (library, name, own), count in who_in(job, rows, args.include).items():
            if own:
                print(f"  {LIBRARIES[library]} · {name} · {count}")
            else:
                left_out.append(say(f"{LIBRARIES[library]}「{name}」{count} 条", f"{LIBRARIES[library]} “{name}” ({count})"))
        if job.brand.get("domain") and any(row["library"] == "google" for row in mine):
            print(say(f"  Google 是按官网查的：所有投向 {job.brand['domain']} 的广告，可能有经销商和推广合作方。", f"  Google is searched by site: every ad that leads to {job.brand['domain']}, distributors and partners among them."))
        if left_out:
            print(say("名字对不上、没放进表的：", "Names that do not match, left out: ") + say("、", ", ").join(left_out) + say("。确实是它的，加 --include \"名字\" 再跑，不再花钱。", ". If one is the brand's, add --include \"name\" and run again at no cost."))
        for note in owed + known:
            print(note)
        more = [LIBRARIES[source.library] for source in job.sources if source.more and not source.left]
        if more:
            print(say(f"{'、'.join(more)} 后面还有，加大 --each 再跑，前面的不重复收费。", f"{', '.join(more)}: there are more. Raise --each and run again; what is here is not paid for twice."))
        if mine:
            print(say("存到 ", "Saved to ") + say(" 和 ", " and ").join(map(str, save(api, job, args, mine, [note.split("\n")[0] for note in owed + known]))))
        closing(api)
        return 1 if api.halt or owed else 0
    except (Stop, KeyboardInterrupt) as error:
        print(str(error) or say("中途被停了", "interrupted"), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
