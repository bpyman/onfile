# The snapshot is built from SEC filings and Massive closing prices

The ranking snapshot was a dump of FMP's stock screener: membership, sector, industry, market cap and price in one call per exchange. In December 2026 the project's FMP plan stopped including the screener ("Restricted Endpoint", 402), and keeping it would cost $30 a month for a monthly rebuild. Onfile's figures already come from SEC filings. The only thing SEC cannot supply is a share price.

## Decision

- **Listings come from SEC.** `company_tickers_exchange.json` names each ticker's exchange. The snapshot takes Nasdaq, NYSE and Texas Stock Exchange tickers in SEC's order, which puts each company's common share first. SEC names one exchange per ticker, so a company dual-listed in Texas (Energy Transfer, Dillard's, Cullen/Frost) shows only `TXSE`. SEC's name for a listing is the company's name, never the instrument's, so a note or baby bond on its own ticker cannot be caught by its title. Each rebuild prints the companies that joined, for review under ADR 0001. ADR 0001's membership rules apply unchanged: product-suffix tickers, instrument titles, the shell and fund industries and the ineligible CIK list. Shells are SIC 6770 (blank checks). Funds are SIC 6221, 6722 and 6726 (commodity pools and investment trusts), which take the place of FMP's `isEtf`/`isFund`.
- **Prices come from Massive (formerly Polygon.io).** Its grouped-daily endpoint gives every US stock's close for one day in one call, and the free tier allows it. The build takes the latest full trading day before the day it runs. It needs `MASSIVE_API_KEY` and nothing else from Massive. The snapshot's `as_of` is that close, at 21:00 UTC, after the New York close.
- **Market cap is the close times the shares the company reports.** The build reads each filer's latest count from SEC frames, one request per tag and quarter for all filers at once. It takes the first count a filer has, in this order:
  1. the cover-page count (`dei:EntityCommonStockSharesOutstanding`);
  2. the balance-sheet count (`us-gaap:CommonStockSharesOutstanding`);
  3. the quarter's diluted weighted average (`us-gaap:WeightedAverageNumberOfDilutedSharesOutstanding`).

  A frame holds only undimensioned facts, so a company that reports its cover count per share class has no first choice. Alphabet, Meta and Mastercard get a count from the second or third.
- **A company the frames cannot count keeps its previous count.** That covers a company with no count in any tag (Visa, Berkshire) and a 20-F/40-F filer, whose cover counts ordinary shares while its US listing is often an ADS. The previous count is the previous freeze's market cap divided by its price, and the build multiplies it by today's close. A count more than twice or less than half the previous one is taken as a split when the close moved the opposite way by about as much. Otherwise the build keeps the previous count, which covers an ADS that files 10-Qs (BeOne). The build prints every such case for review. A new company with no SEC count, or a new 20-F filer, is left out of the freeze. Lookup still finds it by its SEC identity (ADR 0002).
- **Sector and industry stay in FMP's vocabulary.** A company already in the freeze keeps its labels, so industry rankings, aliases ("big pharma", "regional banks") and tests keep their meaning. A new company gets the labels most current members with its SIC code have. Failing that, it gets a sector from its SIC range and no industry.
- **`source` is `sec_massive_universe_snapshot`.** Nothing calls SEC frames or Massive at request time. As before, only the rebuild does.

## Consequences

- The rebuild costs nothing beyond a free Massive key. It makes a few Massive calls and about one SEC request per listed company, roughly 20 minutes at SEC's rate limit.
- Market cap now means the shares a company reports, at the latest close. For an Up-C or partnership structure (Blackstone, Interactive Brokers), that counts the listed class only, where FMP's total included the operating units. So those companies rank lower than before. The figure is cited to filings, like every other figure in Onfile.
- Carried counts drift between refreshes for the few companies without an SEC count (Visa, Berkshire and the 20-F filers). A share-count change only reaches them if the previous freeze already had it. The build lists them on every run.
- Labels for new companies are coarser than FMP's. A SIC code with no current member gets no industry, so the company appears in sector rankings but not in industry ones.
- `FMP_API_KEY` is no longer read. The recorded runtime's script (`scripts/record_sec_fixtures.py`) copies dates, caps and prices from the live freeze as before.

## Considered options

- **Keep paying FMP.** Simplest, and its labels stay current. But $30 a month for one call a month, in a project that wants to drop it.
- **The FMP free tier.** Profile lookups still work, but one symbol per call at 250 calls a day would take three weeks. The batch market-cap endpoint answered for 67 of 1,000 symbols.
- **Nasdaq's screener API.** One unauthenticated call with price, cap, sector and industry. It is undocumented, meant for nasdaq.com's own pages, and refuses clients that do not pose as a browser.
- **Stooq or Yahoo daily files.** Stooq resets the connection from the build environment. Yahoo rate-limits automated clients and has no supported API.
- **Rank by public float or revenue from SEC, with no price** (product review, item 7). Public float is reported once a year, as of the second quarter. P/E and the price figure (ADR 0008) need a price anyway.
