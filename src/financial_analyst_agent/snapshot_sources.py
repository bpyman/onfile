"""What the snapshot rebuild reads: SEC listings and share counts, Massive closing prices.

ADR 0017. A listing is a ticker SEC's ``company_tickers_exchange.json`` places on
Nasdaq, NYSE or the Texas Stock Exchange. Market cap is the latest close times the
shares the company reports outstanding (``SHARE_COUNT_TAGS``, read for every filer
at once from SEC frames). Sector and industry labels carry over from the previous
freeze; a new member gets the labels most members with its SEC industry code (SIC)
already have.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol

import httpx

from financial_analyst_agent.domain.errors import ProviderError
from financial_analyst_agent.providers.sec.tickers import normalize_ticker, parse_cik
from financial_analyst_agent.universe import UniverseCompany, UniverseSnapshot

# SEC's exchange names for the listings the freeze covers, and the snapshot's.
# SEC names one exchange per ticker: a company dual-listed on the Texas Stock
# Exchange (Energy Transfer, Dillard's, Cullen/Frost) shows only TXSE.
SEC_EXCHANGES: dict[str, str] = {"Nasdaq": "NASDAQ", "NYSE": "NYSE", "TXSE": "TXSE"}
MASSIVE_GROUPED_DAILY_PATH = "/v2/aggs/grouped/locale/us/market/stocks/{day}"
# A trading day has thousands of closes; a holiday or a not-yet-published day has none.
_MIN_CLOSES_FOR_A_TRADING_DAY = 1000
# Share counts in the order they are trusted. The cover page is the most recent
# count, but a company that reports it per share class has no undimensioned fact
# there; the balance-sheet count, then the quarter's diluted weighted average,
# cover most of those (Alphabet, Meta, Mastercard). Each is read for every filer
# at once from SEC frames.
SHARE_COUNT_TAGS: tuple[tuple[str, str, bool], ...] = (
    ("dei", "EntityCommonStockSharesOutstanding", True),
    ("us-gaap", "CommonStockSharesOutstanding", True),
    ("us-gaap", "WeightedAverageNumberOfDilutedSharesOutstanding", False),
)
# A share count older than this is not used for a market cap.
_SHARES_MAX_AGE = timedelta(days=200)
# SIC codes SEC gives blank-check companies and funds; FMP called the first "Shell Companies".
SHELL_SIC = frozenset({"6770"})
FUND_SIC = frozenset({"6221", "6722", "6726"})

# Sector by SIC range, for a new member whose SIC no previous member has.
_SIC_DIVISION_SECTORS: tuple[tuple[int, int, str], ...] = (
    (100, 999, "Consumer Defensive"),
    (1000, 1499, "Basic Materials"),
    (1300, 1399, "Energy"),
    (1500, 1799, "Industrials"),
    (2000, 2199, "Consumer Defensive"),
    (2800, 2836, "Healthcare"),
    (2900, 2999, "Energy"),
    (3570, 3579, "Technology"),
    (3600, 3699, "Technology"),
    (3840, 3851, "Healthcare"),
    (4800, 4899, "Communication Services"),
    (4900, 4999, "Utilities"),
    (5200, 5999, "Consumer Cyclical"),
    (6000, 6499, "Financial Services"),
    (6500, 6799, "Real Estate"),
    (7370, 7379, "Technology"),
    (8000, 8099, "Healthcare"),
)


@dataclass(frozen=True)
class Listing:
    cik: str
    name: str
    ticker: str
    exchange: str


@dataclass(frozen=True)
class SharesOutstanding:
    shares: Decimal
    as_of: date


@dataclass(frozen=True)
class Filer:
    """What the rebuild reads from one company's SEC submissions."""

    sic: str = ""
    files_quarterly: bool = True


class FrameSource(Protocol):
    def get_frame(self, taxonomy: str, tag: str, unit: str, period: str) -> dict[str, Any]: ...


def sec_listings(payload: Mapping[str, Any]) -> list[Listing]:
    """Nasdaq, NYSE and TXSE tickers from ``company_tickers_exchange.json``, in SEC's order.

    SEC lists a company's common share first, so order is kept for the
    common-share choice the builder makes per CIK.
    """
    fields = list(payload.get("fields") or [])
    try:
        cik_at, name_at, ticker_at, exchange_at = (
            fields.index(field) for field in ("cik", "name", "ticker", "exchange")
        )
    except ValueError as exc:
        raise ValueError("company_tickers_exchange.json lacks cik/name/ticker/exchange") from exc
    listings: list[Listing] = []
    for row in payload.get("data") or []:
        if not isinstance(row, list) or len(row) < len(fields):
            continue
        exchange = SEC_EXCHANGES.get(str(row[exchange_at] or ""))
        cik = parse_cik(row[cik_at])
        ticker = normalize_ticker(str(row[ticker_at] or ""))
        name = str(row[name_at] or "").strip()
        if exchange is None or cik is None or not ticker or not name:
            continue
        listings.append(Listing(cik=cik, name=name, ticker=ticker, exchange=exchange))
    return listings


def massive_ticker(ticker: str) -> str:
    """SEC writes share classes with a hyphen (BRK-B); Massive with a dot (BRK.B)."""
    return ticker.replace("-", ".")


def fetch_closing_prices(
    api_key: str,
    *,
    base_url: str,
    before: date,
    client: httpx.Client,
    max_days_back: int = 7,
) -> tuple[date, dict[str, Decimal]]:
    """The latest full trading day's closes before ``before``, by SEC-style ticker.

    One Massive grouped-daily call per day tried, newest first; the free tier
    allows five a minute, which a long weekend never exhausts.
    """
    for back in range(1, max_days_back + 1):
        day = before - timedelta(days=back)
        if day.weekday() >= 5:
            continue
        response = client.get(
            base_url + MASSIVE_GROUPED_DAILY_PATH.format(day=day.isoformat()),
            params={"adjusted": "true", "apiKey": api_key},
        )
        if response.status_code in (401, 403):
            raise ProviderError(
                f"Massive refused the API key ({response.status_code}); check MASSIVE_API_KEY",
                details={"status_code": response.status_code, "retryable": False},
            )
        response.raise_for_status()
        closes = closes_by_ticker(response.json().get("results") or [])
        if len(closes) >= _MIN_CLOSES_FOR_A_TRADING_DAY:
            return day, closes
    raise ProviderError(
        f"Massive returned no full trading day in the {max_days_back} days before {before}",
        details={"retryable": True},
    )


def closes_by_ticker(results: Iterable[Any]) -> dict[str, Decimal]:
    closes: dict[str, Decimal] = {}
    for row in results:
        if not isinstance(row, dict):
            continue
        close = _positive_decimal(row.get("c"))
        ticker = str(row.get("T") or "").strip().upper()
        if close is None or not ticker:
            continue
        closes[ticker.replace(".", "-")] = close.quantize(Decimal("0.01"))
    return closes


def calendar_quarters_before(day: date, count: int, *, instant: bool = True) -> list[str]:
    """Frame periods for the ``count`` calendar quarters up to ``day``, newest first."""
    year, quarter = day.year, (day.month - 1) // 3 + 1
    periods: list[str] = []
    for _ in range(count):
        periods.append(f"CY{year}Q{quarter}{'I' if instant else ''}")
        quarter -= 1
        if quarter == 0:
            year, quarter = year - 1, 4
    return periods


def fetch_shares_outstanding(
    sec: FrameSource, *, as_of: date, quarters: int = 3
) -> dict[str, SharesOutstanding]:
    """Each filer's latest share count, by the first of ``SHARE_COUNT_TAGS`` it reports.

    A frame holds one undimensioned fact per filer. A company with none in any
    of them (Visa, Berkshire) falls back to the previous freeze in ``market_rows``.
    """
    counts: dict[str, SharesOutstanding] = {}
    for taxonomy, tag, instant in SHARE_COUNT_TAGS:
        found = _latest_frame_values(sec, taxonomy, tag, instant, as_of=as_of, quarters=quarters)
        for cik, count in found.items():
            counts.setdefault(cik, count)
    return counts


def _latest_frame_values(
    sec: FrameSource, taxonomy: str, tag: str, instant: bool, *, as_of: date, quarters: int
) -> dict[str, SharesOutstanding]:
    latest: dict[str, SharesOutstanding] = {}
    for period in calendar_quarters_before(as_of, quarters, instant=instant):
        try:
            frame = sec.get_frame(taxonomy, tag, "shares", period)
        except ProviderError:
            # The current quarter's frame does not exist until someone reports in it.
            continue
        for fact in frame.get("data") or []:
            if not isinstance(fact, dict):
                continue
            cik = parse_cik(fact.get("cik"))
            shares = _positive_decimal(fact.get("val"))
            try:
                end = date.fromisoformat(str(fact.get("end")))
            except ValueError:
                continue
            if cik is None or shares is None or as_of - end > _SHARES_MAX_AGE:
                continue
            current = latest.get(cik)
            if current is None or end > current.as_of:
                latest[cik] = SharesOutstanding(shares=shares, as_of=end)
    return latest


@dataclass(frozen=True)
class Labels:
    sector: str
    industry: str


class SectorLabeller:
    """Sector and industry for each member, in the previous freeze's (FMP) vocabulary.

    A company already in the freeze keeps its labels, so rankings, aliases and
    tests keep meaning what they did. A new company gets the labels most previous
    members with its SIC code have, else a sector from its SIC range and no
    industry. Blank-check SICs are labelled ``Shell Companies``, which the
    membership rule (ADR 0001) already excludes.
    """

    def __init__(self, previous: UniverseSnapshot, sic_by_cik: Mapping[str, str]) -> None:
        self._previous = {company.cik: company for company in previous.companies}
        votes: dict[str, Counter[tuple[str, str]]] = defaultdict(Counter)
        for company in previous.companies:
            sic = sic_by_cik.get(company.cik, "")
            if sic:
                votes[sic][(company.sector, company.industry)] += 1
        self._by_sic = {sic: counter.most_common(1)[0][0] for sic, counter in votes.items()}

    def labels(self, cik: str, sic: str) -> Labels | None:
        known = self._previous.get(cik)
        if known is not None:
            return Labels(sector=known.sector, industry=known.industry)
        if sic in SHELL_SIC:
            return Labels(sector="Financial Services", industry="Shell Companies")
        if sic in self._by_sic:
            sector, industry = self._by_sic[sic]
            return Labels(sector=sector, industry=industry)
        division = _sector_for_sic(sic)
        return Labels(sector=division, industry="") if division else None


def _sector_for_sic(sic: str) -> str | None:
    try:
        code = int(sic)
    except ValueError:
        return None
    # Narrower ranges are listed after the division they sit in, so the last match wins.
    matched = [sector for low, high, sector in _SIC_DIVISION_SECTORS if low <= code <= high]
    return matched[-1] if matched else None


@dataclass
class BuildReport:
    """What the rebuild could not price or count, for the person running it."""

    no_price: list[str] = field(default_factory=list)
    no_shares: list[str] = field(default_factory=list)
    no_sector: list[str] = field(default_factory=list)
    # No SEC count (or a 20-F filer): the previous freeze's count at today's close.
    shares_from_previous: list[str] = field(default_factory=list)
    # SEC's count is over 2x off the previous one with no matching price move.
    shares_disagree: list[str] = field(default_factory=list)
    # SEC's count moved against the close: a split, taken from SEC.
    splits: list[str] = field(default_factory=list)


def market_rows(
    listings: Sequence[Listing],
    *,
    closes: Mapping[str, Decimal],
    shares: Mapping[str, SharesOutstanding],
    filers: Mapping[str, Filer],
    previous: UniverseSnapshot,
    labeller: SectorLabeller,
) -> tuple[list[UniverseCompany], BuildReport]:
    """One snapshot row per priced listing; the builder then applies ADR 0001.

    Shares come from the company's own cover page, except where SEC frames have
    none or the company files 20-F/40-F (its cover counts ordinary shares, while
    the US listing is often an ADS): then the previous freeze's implied share
    count (market cap / price) carries the company across at today's close.
    """
    previous_by_ticker = {
        (company.cik, company.ticker): company for company in previous.companies if company.price
    }
    report = BuildReport()
    noted = {
        "previous": report.shares_from_previous,
        "disagrees": report.shares_disagree,
        "split": report.splits,
    }
    rows: list[UniverseCompany] = []
    for listing in listings:
        close = closes.get(listing.ticker)
        if close is None:
            report.no_price.append(listing.ticker)
            continue
        filer = filers.get(listing.cik, Filer())
        count = _share_count(listing, filer, close, shares, previous_by_ticker)
        if count is None:
            report.no_shares.append(listing.ticker)
            continue
        share_count, origin = count
        if origin in noted:
            noted[origin].append(listing.ticker)
        labels = labeller.labels(listing.cik, filer.sic)
        if labels is None:
            report.no_sector.append(listing.ticker)
            continue
        rows.append(
            UniverseCompany(
                cik=listing.cik,
                name=listing.name,
                ticker=listing.ticker,
                sector=labels.sector,
                industry=labels.industry,
                exchange=listing.exchange,
                market_cap=(share_count * close).quantize(Decimal("1")),
                price=close,
                is_fund=filer.sic in FUND_SIC,
                files_quarterly=filer.files_quarterly,
            )
        )
    return rows, report


# A reported count more than this factor away from the previous freeze's is a
# split (the close moved the other way by about as much) or an ADS priced per
# depositary share while the filing counts ordinary shares (BeOne); the second
# keeps the previous count.
_SHARE_JUMP = Decimal(2)
_SPLIT_TOLERANCE = Decimal("0.25")


def _share_count(
    listing: Listing,
    filer: Filer,
    close: Decimal,
    shares: Mapping[str, SharesOutstanding],
    previous_by_ticker: Mapping[tuple[str, str], UniverseCompany],
) -> tuple[Decimal, str] | None:
    """The share count for a market cap, and where it came from (see ``BuildReport``)."""
    before = previous_by_ticker.get((listing.cik, listing.ticker))
    carried = (
        Decimal(before.market_cap) / Decimal(before.price)
        if before is not None and before.price
        else None
    )
    # A 20-F/40-F cover counts ordinary shares; its US listing is often an ADS.
    reported = shares.get(listing.cik) if filer.files_quarterly else None
    if reported is None:
        return (carried, "previous") if carried is not None else None
    if carried is None or before is None or before.price is None:
        return reported.shares, "sec"
    ratio = reported.shares / carried
    if 1 / _SHARE_JUMP <= ratio <= _SHARE_JUMP:
        return reported.shares, "sec"
    if abs(ratio / (Decimal(before.price) / close) - 1) <= _SPLIT_TOLERANCE:
        return reported.shares, "split"
    return carried, "disagrees"


def _positive_decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() and number > 0 else None

