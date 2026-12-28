# How to see a competitor's ads: Facebook, Google, TikTok and LinkedIn in one CSV

Give a website, a Facebook page or a brand name. This command looks in the four public ad libraries at the same time (Meta for Facebook and Instagram, Google, TikTok, LinkedIn) and writes one table: headline, text, landing page, first day, days shown and a link to each ad. **No login, no ad account, no Meta access token.** 40 ads from each library cost about $0.02, and failed calls are not charged.

**竞品广告查询：给一个官网域名或品牌名，同时查 Meta、Google、TikTok、LinkedIn 四个公开广告库，合成一张 CSV。** 不用登录、不用广告账户，每个库 40 条一共约 $0.02。[中文说明](#中文)

[Get a key: $0.10 of free trial credit, no card](https://dataxapi.com/signin/?button=gh-competitor-ads-finder) · [What each library shows](#what-each-library-shows) · [Prices](#prices) · [中文](#中文)

## A real run

hubspot.com, December 25, 2026:

```text
$ python3 competitor_ads.py hubspot.com --en --yes
This run costs at most $0.02. Failed calls are not charged.
…
140 ads fetched, 125 in the table:
  Meta · HubSpot · 40
  Google · Hubspot, Inc. · 32
…
  LinkedIn · HubSpot · 45
…
Charged $0.014 this time; $0.014 in this folder in all.
```

It took about 23 seconds. The 125 are 40 ads on Meta, 45 on LinkedIn, and 40 on Google that lead to hubspot.com. The other 15, 12 from TikTok and 3 from LinkedIn, belong to companies whose names don't match; they were left out, and the run says so. Four rows, some of the columns:

| Ad library | Headline | Text | Landing page | First shown | Days shown | Ads with this copy |
|---|---|---|---|---|---:|---:|
| Meta | 1,000+ Free AI Prompts | Ready to scale with AI? Get 1,000+ free prompts for content, strategy, and productivity. | `offers.hubspot.com/ai-prompts` | 2026-06-22 | 186 | 12 |
| Meta | Google Ads in HubSpot | Turns out, running Google Ads from your CRM isn't complicated. Setup in HubSpot takes minutes, not months. | `www.hubspot.com/google-ads` | 2026-12-10 | 15 | 3 |
| Meta | See your next win | Ask ChatGPT what leads to prioritize. It uses your HubSpot data to give you your best move. | `www.hubspot.com/chatgpt` | 2026-12-11 | 14 | 3 |
| LinkedIn | Download for free | When AI agents can find your website, you sell more, faster.   Get HubSpot’s free agentic business playbook to… | `offers.hubspot.com/agent-ready-business-playbook` | 2026-12-21 | 5 | 3 |

The free prompts have run since June with the same text in 12 ads: a sign that it works. The Google Ads messages are two weeks old.

## Run it

Python 3.9 or later, standard library only. On Windows use `py` for `python3` and `copy` for `cp`.

```bash
git clone https://github.com/data-x-api/competitor-ads-finder && cd competitor-ads-finder
cp .env.example .env     # your key: https://dataxapi.com/signin/?button=gh-competitor-ads-finder
python3 competitor_ads.py hubspot.com --en
```

No code to download with [uv](https://docs.astral.sh/uv/): `uvx --from https://github.com/data-x-api/competitor-ads-finder/archive/refs/heads/main.tar.gz competitor-ads-finder hubspot.com --en`, or `pipx install https://github.com/data-x-api/competitor-ads-finder/archive/refs/heads/main.tar.gz`. The options are the same; `.env` and the results are in the current folder.

Every run first prints the most it can cost and starts once you type `y`. In a script or an agent, add `--yes`.

```bash
python3 competitor_ads.py hubspot.com --en --each 200 --country US                      # more ads, shown in one country
python3 competitor_ads.py "Allbirds" --en --libraries meta,linkedin --past              # two libraries, stopped ads too
python3 competitor_ads.py https://www.facebook.com/weareallbirds --en                   # start from a Facebook page
```

**Let an AI run it** (Claude Code, Codex, Cursor), with your own words in the brackets:

> Download https://github.com/data-x-api/competitor-ads-finder and read its README. Find the ads [hubspot.com] runs. Run it without `--yes` first, tell me the most it can cost, and add `--yes` once I agree. Then read the `.md` file it writes and tell me which offers have run longest and what the headlines have in common.

## How it knows whose ads they are

- **Meta**: the page whose name is exactly the brand's; if there are several, the one with the most likes. Give the Facebook page itself to be sure.
- **Google**: with a website, every ad that leads to it, so distributors and partners can be among them; the table names each advertiser. With only a name, the companies registered under it.
- **TikTok and LinkedIn** search by text. Only advertisers whose name starts with the brand's are put in the table; the others are listed, and `--include "their name"` adds one.
- When it can't tell, it doesn't guess: it lists the candidates with their numbers, and `--also meta:123…` or `--also google:AR…` adds the right one.

## What each library shows

| | Ads | More |
|---|---|---|
| Meta (Facebook, Instagram, Messenger, Threads) | Running now; `--past` adds stopped ones | Headline, text, button, landing page, first and last day, where it is shown, images and videos |
| Google (Search, YouTube, Display) | What the Ads Transparency Center lists | Advertiser, format, first and last day shown |
| TikTok | Ads shown in Europe, the UK, Brazil and Turkey | Video, first and last day, people reached |
| LinkedIn | Ads in LinkedIn's library | Headline, text, impressions by range, locations and languages targeted |

What a library doesn't publish is left empty, not written as 0.

## Prices

Checked on December 25, 2026. Each run reads the current price from the [live catalog](https://dataxapi.com/pricing/?ref=gh-competitor-ads-finder).

| Step | Price |
|---|---|
| A page of ads | $0.002: about 30 on Meta, 40 on Google, 12 on TikTok, 24 on LinkedIn |
| Finding the brand in Meta's library, or in Google's by name | $0.002 each, once |
| Reading a Facebook page you gave | $0.002, once |
| **All four libraries, 40 ads each** | **at most $0.02 from a website, $0.022 from a name** |

- It stops at the amount it quoted; `--max-spend` sets a lower one.
- If it is cut off, run the same command again. What it already has is not charged again.
- If it didn't get everything, it says from which library and how many pages are missing, and exits with 1.
- Your key is sent to `api.dataxapi.com` only. The brand isn't told.

## Files and options

In `out/` (change it with `--out`): `hubspot.com-ads.csv`, which opens in Excel, and the same table as `.md` to give to an AI.

| Option | Default | |
|---|---|---|
| `--name` | from the site | The brand's name in the ad libraries, if it differs from the domain |
| `--libraries` | all four | Any of `meta,google,tiktok,linkedin` |
| `--each` | 40 | About how many ads to take from each, in whole pages |
| `--country` | everywhere | Two letters: `US`, `DE`, `GB` |
| `--past` | off | Meta: stopped ads too |
| `--also`, `--include` | | Add an advertiser by number, or by name |
| `--yes` | off | You have seen the quote; start |
| `--max-spend` | the quote | Most to spend this time, in USD |
| `--refresh` | off | Fetch again what was already fetched (charged again) |
| `--en` | off | Output in English |

## Other ways

- A form in the browser instead of a command: the [competitor ads extension](https://github.com/data-x-api/competitor-ads-extension) searches the same four libraries from the site you are on.
- In your own code, or keyword searches across advertisers: [ad-library-api](https://github.com/data-x-api/ad-library-api) and the [ad data endpoints](https://dataxapi.com/categories/ads/?ref=gh-competitor-ads-finder).

## 中文

**怎么看竞品在投什么广告？** 给它的官网域名、Facebook 主页或品牌名，一条命令同时查 Meta、Google、TikTok、LinkedIn 四个公开广告库，合成一张表：标题、正文、落地页、开始日期、投放天数，每条都有原广告链接。

```bash
git clone https://github.com/data-x-api/competitor-ads-finder && cd competitor-ads-finder
cp .env.example .env     # 填 Key：https://dataxapi.com/zh/signin/?button=gh-competitor-ads-finder
python3 competitor_ads.py hubspot.com
```

不想下载代码，装了 uv 的直接 `uvx --from https://github.com/data-x-api/competitor-ads-finder/archive/refs/heads/main.tar.gz competitor-ads-finder hubspot.com`，也可以 `pipx install https://github.com/data-x-api/competitor-ads-finder/archive/refs/heads/main.tar.gz`。

- **先报价**：每次写明最多花多少，输入 `y` 才开始；交给 AI 或定时任务的，看过报价加 `--yes`。扣到报价就停。
- **不猜是谁的**：Meta 取名字完全一样、点赞最多的主页；Google 给了官网就取所有投向它的广告。名字对不上的广告主不进表，单独列出来，确实是它的再用 `--include` 或 `--also` 加上。
- **断了接着取**：同一条命令再跑，取过的不再花钱。没取全的写明差哪个库、差几页，退出码是 1。
- **真跑过**：2026-12-25，gymshark.com 在德国投的 82 条，$0.012；品牌名 Allbirds，含已经停投的，81 条，$0.014。
- 只想点几下，用[浏览器插件](https://github.com/data-x-api/competitor-ads-extension)。[注册领 Key，送 $0.10 试用，不用绑卡](https://dataxapi.com/zh/signin/?button=gh-competitor-ads-finder)。

## Tests and license

`python3 test_competitor_ads.py` runs on your computer, offline and free. An independent project, not affiliated with Meta, Google, TikTok or LinkedIn.

MIT
