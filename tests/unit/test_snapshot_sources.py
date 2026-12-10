"""The snapshot rebuild's sources: SEC listings and share counts, Massive closes (ADR 0017)."""

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import httpx
import pytest

from financial_analyst_agent.domain.errors import ProviderError
from financial_analyst_agent.snapshot_sources import (
    Filer,
    Listing,
    SectorLabeller,
    SharesOutstanding,
    calendar_quarters_before,
    fetch_closing_prices,
    fetch_shares_outstanding,
    market_rows,
    sec_listings,
)
from financial_analyst_agent.universe import (
    UniverseCompany,
    UniverseSnapshot,
    build_universe_snapshot,
)


def _company(cik: str, ticker: str, *, cap: str, price: str, **extra: Any) -> UniverseCompany:
    return UniverseCompany(
        cik=cik,
        name=extra.pop("name", ticker),
        ticker=ticker,
        sector=extra.pop("sector", "Technology"),
        industry=extra.pop("industry", "Software - Infrastructure"),
        exchange="NASDAQ",
        market_cap=Decimal(cap),
        price=Decimal(price),
        **extra,
    )


PREVIOUS = UniverseSnapshot(
    as_of=datetime(2026, 10, 12, tzinfo=UTC),
    companies=[
        _company("0000789019", "MSFT", cap="3000", price="300"),
        _company(
            "0000001001", "SPLT", cap="1000", price="100",
            sector="Healthcare", industry="Biotechnology",
        ),
        _company("0000001002", "ADSX", cap="500", price="50"),
        _company("0000001003", "NOCT", cap="800", price="40"),
        _company("0000001004", "FRGN", cap="900", price="30", files_quarterly=False),
    ],
)


def test_sec_listings_keep_nasdaq_nyse_and_texas_in_sec_order() -> None:
    payload = {
        "fields": ["cik", "name", "ticker", "exchange"],
        "data": [
            [789019, "MICROSOFT CORP", "MSFT", "Nasdaq"],
            [1067983, "BERKSHIRE HATHAWAY INC", "BRK-B", "NYSE"],
            [1067983, "BERKSHIRE HATHAWAY INC", "BRK-A", "NYSE"],
            [28917, "DILLARD'S, INC.", "DDS", "TXSE"],
            [2000, "PINK SHEET CO", "PINK", "OTC"],
            [2001, "OPTIONS VENUE CO", "CBX", "CBOE"],
            [2002, "NO EXCHANGE CO", "NOEX", None],
        ],
    }

    listings = sec_listings(payload)

    assert [(row.ticker, row.exchange) for row in listings] == [
        ("MSFT", "NASDAQ"),
        ("BRK-B", "NYSE"),
        ("BRK-A", "NYSE"),
        ("DDS", "TXSE"),
    ]
    assert listings[1].cik == "0001067983"


def test_closing_prices_come_from_the_latest_full_trading_day() -> None:
    requested: list[str] = []
    many = [{"T": f"T{i}", "c": 1.5} for i in range(1200)]

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(request.url.path.rsplit("/", 1)[-1])
        assert request.url.params["apiKey"] == "key"
        if request.url.path.endswith("2026-12-07"):
            return httpx.Response(200, json={"results": [*many, {"T": "BRK.B", "c": 480.123}]})
        # Not yet published, or a holiday.
        return httpx.Response(200, json={"resultsCount": 0})

    day, closes = fetch_closing_prices(
        "key",
        base_url="https://massive.example",
        before=date(2026, 12, 9),  # a Wednesday
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    # Tuesday has nothing yet, Monday is complete; the weekend is never asked.
    assert requested == ["2026-12-08", "2026-12-07"]
    assert day == date(2026, 12, 7)
    assert closes["BRK-B"] == Decimal("480.12")


def test_a_refused_massive_key_says_which_setting_to_check() -> None:
    client = httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(401)))
    with pytest.raises(ProviderError, match="MASSIVE_API_KEY"):
        fetch_closing_prices(
            "bad", base_url="https://massive.example", before=date(2026, 12, 9), client=client
        )


class _Frames:
    def __init__(self, frames: dict[tuple[str, str], list[dict[str, Any]]]) -> None:
        self.frames = frames
        self.asked: list[tuple[str, str]] = []

    def get_frame(self, taxonomy: str, tag: str, unit: str, period: str) -> dict[str, Any]:
        self.asked.append((tag, period))
        if (tag, period) not in self.frames:
            raise ProviderError("not found", details={"status_code": 404})
        return {"data": self.frames[(tag, period)]}


def test_share_counts_prefer_the_cover_then_the_balance_sheet_then_diluted_average() -> None:
    frames = _Frames(
        {
            ("EntityCommonStockSharesOutstanding", "CY2026Q3I"): [
                {"cik": 1, "val": 100, "end": "2026-10-20"},
            ],
            ("EntityCommonStockSharesOutstanding", "CY2026Q2I"): [
                {"cik": 1, "val": 90, "end": "2026-07-20"},
                # Older than 200 days before the close: not used.
                {"cik": 4, "val": 5, "end": "2026-04-01"},
            ],
            ("CommonStockSharesOutstanding", "CY2026Q3I"): [
                {"cik": 1, "val": 1, "end": "2026-09-30"},
                {"cik": 2, "val": 200, "end": "2026-09-30"},
            ],
            ("WeightedAverageNumberOfDilutedSharesOutstanding", "CY2026Q3"): [
                {"cik": 2, "val": 2, "end": "2026-09-30"},
                {"cik": 3, "val": 300, "end": "2026-09-30"},
            ],
        }
    )

    counts = fetch_shares_outstanding(frames, as_of=date(2026, 12, 9))

    assert counts == {
        "0000000001": SharesOutstanding(Decimal(100), date(2026, 10, 20)),
        "0000000002": SharesOutstanding(Decimal(200), date(2026, 9, 30)),
        "0000000003": SharesOutstanding(Decimal(300), date(2026, 9, 30)),
    }
    # The current quarter's frame may not exist yet; that is not an error.
    assert ("EntityCommonStockSharesOutstanding", "CY2026Q4I") in frames.asked


def test_calendar_quarters_cross_the_year() -> None:
    assert calendar_quarters_before(date(2026, 2, 1), 3) == ["CY2026Q1I", "CY2025Q4I", "CY2025Q3I"]
    assert calendar_quarters_before(date(2026, 2, 1), 1, instant=False) == ["CY2026Q1"]


def test_market_rows_price_sec_counts_and_carry_what_sec_cannot_count() -> None:
    listings = [
        Listing("0000789019", "MICROSOFT CORP", "MSFT", "NASDAQ"),
        Listing("0000001001", "SPLIT CO", "SPLT", "NASDAQ"),
        Listing("0000001002", "ADS CO", "ADSX", "NASDAQ"),
        Listing("0000001003", "NO COUNT CO", "NOCT", "NASDAQ"),
        Listing("0000001004", "FOREIGN CO", "FRGN", "NYSE"),
        Listing("0000001005", "NEW BIOTECH", "NEWB", "NASDAQ"),
        Listing("0000001006", "NEW SHELL", "SHLL", "NASDAQ"),
        Listing("0000001007", "NEW UNCOUNTED", "NEWU", "NASDAQ"),
        Listing("0000001008", "UNPRICED", "NOPX", "NASDAQ"),
    ]
    closes = {
        "MSFT": Decimal("310"),
        "SPLT": Decimal("25"),  # was 100: a 4-for-1 split
        "ADSX": Decimal("50"),
        "NOCT": Decimal("50"),
        "FRGN": Decimal("33"),
        "NEWB": Decimal("12"),
        "SHLL": Decimal("10"),
        "NEWU": Decimal("10"),
    }
    day = date(2026, 10, 1)
    shares = {
        "0000789019": SharesOutstanding(Decimal(10), day),
        "0000001001": SharesOutstanding(Decimal(40), day),  # 4x the previous 10
        "0000001002": SharesOutstanding(Decimal(100), day),  # 10x, price flat: an ADS
        "0000001004": SharesOutstanding(Decimal(999), day),  # 20-F cover: ordinary shares
        "0000001005": SharesOutstanding(Decimal(7), day),
        "0000001006": SharesOutstanding(Decimal(7), day),
    }
    filers = {
        "0000001004": Filer(sic="2834", files_quarterly=False),
        "0000001005": Filer(sic="2836"),
        "0000001006": Filer(sic="6770"),
    }
    labeller = SectorLabeller(PREVIOUS, {"0000001001": "2836"})

    rows, report = market_rows(
        listings,
        closes=closes,
        shares=shares,
        filers=filers,
        previous=PREVIOUS,
        labeller=labeller,
    )

    caps = {row.ticker: row.market_cap for row in rows}
    assert caps == {
        "MSFT": Decimal(3100),
        "SPLT": Decimal(1000),
        "ADSX": Decimal(500),
        "NOCT": Decimal(1000),
        "FRGN": Decimal(990),
        "NEWB": Decimal(84),
        "SHLL": Decimal(70),
    }
    assert report.splits == ["SPLT"]
    assert report.shares_disagree == ["ADSX"]
    assert report.shares_from_previous == ["NOCT", "FRGN"]
    assert report.no_shares == ["NEWU"]
    assert report.no_price == ["NOPX"]
    by_ticker = {row.ticker: row for row in rows}
    assert not by_ticker["FRGN"].files_quarterly
    # A new company takes the labels of members with its SIC code.
    assert (by_ticker["NEWB"].sector, by_ticker["NEWB"].industry) == (
        "Healthcare",
        "Biotechnology",
    )
    # A blank check is a shell, which the membership rule drops (ADR 0001).
    assert by_ticker["SHLL"].industry == "Shell Companies"
    frozen = build_universe_snapshot(rows, as_of=datetime(2026, 12, 9, tzinfo=UTC))
    assert "SHLL" not in {company.ticker for company in frozen.companies}


def test_a_new_company_with_an_unseen_sic_gets_a_sector_from_its_range() -> None:
    labeller = SectorLabeller(PREVIOUS, {})
    labels = labeller.labels("0000009999", "4911")
    assert labels is not None
    assert (labels.sector, labels.industry) == ("Utilities", "")
    assert labeller.labels("0000009999", "") is None
