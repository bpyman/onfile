"""Rebuild the dated universe snapshot from a stub dump, or from SEC and Massive (ADR 0017)."""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Protocol

import httpx

from financial_analyst_agent.config import Settings, get_settings
from financial_analyst_agent.domain.errors import ConfigurationError, ProviderError
from financial_analyst_agent.providers.sec.cache import CachingSECDataSource
from financial_analyst_agent.providers.sec.client import SECClient
from financial_analyst_agent.providers.sec.submissions import files_quarterly_reports
from financial_analyst_agent.providers.sec.tickers import (
    extract_usable_ticker_entries,
    normalize_ticker,
    parse_cik,
)
from financial_analyst_agent.snapshot_sources import (
    Filer,
    SectorLabeller,
    fetch_closing_prices,
    fetch_shares_outstanding,
    market_rows,
    sec_listings,
)
from financial_analyst_agent.universe import (
    DEFAULT_SNAPSHOT_PATH,
    US_EXCHANGES,
    UniverseCompany,
    UniverseSnapshot,
    build_universe_snapshot,
    load_universe_snapshot,
    write_universe_snapshot,
)

LIVE_SOURCE = "sec_massive_universe_snapshot"
_EXCHANGE_ALIASES: dict[str, str] = {
    "NASDAQ GLOBAL SELECT": "NASDAQ",
    "NASDAQ GLOBAL MARKET": "NASDAQ",
    "NASDAQ CAPITAL MARKET": "NASDAQ",
    "NEW YORK STOCK EXCHANGE": "NYSE",
    "NYSE ARCA": "NYSEARCA",
    "NYSE AMERICAN": "NYSEAMERICAN",
    "AMERICAN STOCK EXCHANGE": "AMEX",
}


def _ticker_cik_index(tickers_payload: dict[str, Any]) -> dict[str, str]:
    return {
        entry["ticker"]: entry["cik"] for entry in extract_usable_ticker_entries(tickers_payload)
    }


def primary_tickers(tickers_payload: dict[str, Any]) -> dict[str, str]:
    """The ticker SEC lists first for each CIK, which is its common share."""
    primary: dict[str, str] = {}
    for entry in extract_usable_ticker_entries(tickers_payload):
        primary.setdefault(entry["cik"], entry["ticker"])
    return primary


def _canonical_exchange(payload: dict[str, Any]) -> str:
    short = str(payload.get("exchangeShortName") or "").strip()
    descriptive = str(payload.get("exchange") or "").strip()
    candidate = short or descriptive
    upper = candidate.upper()
    if upper in US_EXCHANGES:
        return upper
    return _EXCHANGE_ALIASES.get(upper, candidate)


def _listing_symbol(payload: dict[str, Any]) -> str:
    return normalize_ticker(str(payload.get("ticker") or payload.get("symbol") or ""))


def _enrich_screener_row(
    payload: dict[str, Any], cik_by_ticker: Mapping[str, str]
) -> dict[str, Any] | None:
    enriched = dict(payload)
    symbol = _listing_symbol(enriched)
    if not symbol:
        return None
    sec_cik = cik_by_ticker.get(symbol)
    if sec_cik is not None:
        enriched["cik"] = sec_cik
        return enriched
    if cik_by_ticker:
        return None
    cik = parse_cik(enriched.get("cik"))
    if cik is None:
        return None
    enriched["cik"] = cik
    return enriched


def vendor_company_from_mapping(payload: dict[str, Any]) -> UniverseCompany | None:
    cik = parse_cik(payload.get("cik"))
    if cik is None:
        return None
    market_cap = _market_cap_to_decimal_str(payload.get("market_cap", payload.get("marketCap")))
    if market_cap is None:
        return None
    name = str(payload.get("name") or payload.get("companyName") or "").strip()
    ticker = str(payload.get("ticker") or payload.get("symbol") or "").strip()
    sector = str(payload.get("sector") or "").strip()
    if not name or not ticker or not sector:
        return None
    return UniverseCompany(
        cik=cik,
        name=name,
        ticker=ticker,
        sector=sector,
        exchange=_canonical_exchange(payload),
        market_cap=Decimal(market_cap),
        price=_price_to_decimal(payload.get("price")),
        is_etf=bool(payload.get("is_etf", payload.get("isEtf", payload.get("isETF", False)))),
        is_fund=bool(payload.get("is_fund", payload.get("isFund", False))),
        industry=str(payload.get("industry") or "").strip(),
    )


def companies_from_vendor_payloads(
    payloads: Sequence[Any],
    *,
    tickers_payload: dict[str, Any] | None = None,
) -> list[UniverseCompany]:
    cik_by_ticker = _ticker_cik_index(tickers_payload or {})
    rows: list[UniverseCompany] = []
    for item in payloads:
        if not isinstance(item, dict):
            continue
        enriched = _enrich_screener_row(item, cik_by_ticker)
        if enriched is None:
            continue
        company = vendor_company_from_mapping(enriched)
        if company is not None:
            rows.append(company)
    return rows


def load_vendor_rows(path: Path) -> list[UniverseCompany]:
    raw: Any = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        raw = raw.get("companies", [])
    if not isinstance(raw, list):
        raise ValueError("vendor dump must be a list or an object with companies")
    return companies_from_vendor_payloads(raw)


class SubmissionsSource(Protocol):
    def get_submissions(self, cik: str) -> dict[str, Any]: ...


def annotate_filers(
    snapshot: UniverseSnapshot,
    sec: SubmissionsSource,
    *,
    workers: int = 4,
    progress: Callable[[int, int], None] | None = None,
) -> tuple[UniverseSnapshot, list[str]]:
    """Set ``files_quarterly`` from each company's SEC submissions.

    Membership, order, ``as_of``, and market caps are untouched. A company whose
    submissions cannot be read keeps its current flag; its CIK is returned so
    the caller can report it. Workers share the SEC client's rate limiter, so
    more of them only hide request latency.
    """

    def classify(company: UniverseCompany) -> bool | None:
        try:
            return files_quarterly_reports(sec.get_submissions(company.cik))
        except ProviderError:
            return None

    total = len(snapshot.companies)
    companies: list[UniverseCompany] = []
    failed: list[str] = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for done, (company, flag) in enumerate(
            zip(snapshot.companies, pool.map(classify, snapshot.companies), strict=True),
            start=1,
        ):
            if flag is None:
                failed.append(company.cik)
                companies.append(company)
            else:
                companies.append(company.model_copy(update={"files_quarterly": flag}))
            if progress is not None:
                progress(done, total)
    return snapshot.model_copy(update={"companies": companies}), failed


def read_filers(
    ciks: Sequence[str],
    sec: SubmissionsSource,
    *,
    workers: int = 4,
    progress: Callable[[int, int], None] | None = None,
) -> tuple[dict[str, Filer], list[str]]:
    """Each CIK's SIC code and whether it files 10-Qs, from its SEC submissions."""

    def read(cik: str) -> Filer | None:
        try:
            payload = sec.get_submissions(cik)
        except ProviderError:
            return None
        return Filer(
            sic=str(payload.get("sic") or "").strip(),
            files_quarterly=files_quarterly_reports(payload),
        )

    filers: dict[str, Filer] = {}
    failed: list[str] = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for done, (cik, filer) in enumerate(zip(ciks, pool.map(read, ciks), strict=True), start=1):
            if filer is None:
                failed.append(cik)
            else:
                filers[cik] = filer
            if progress is not None:
                progress(done, len(ciks))
    return filers, failed


def live_rows(
    settings: Settings, previous: UniverseSnapshot, *, today: date
) -> tuple[list[UniverseCompany], dict[str, str], date]:
    """Priced snapshot rows from SEC listings, SEC share counts and Massive closes.

    Returns the rows, SEC's first ticker per CIK (its common share), and the
    trading day the closes are from.
    """
    api_key = settings.require_massive_api_key()
    sec_client = SECClient(settings)
    sec = _sec_submissions_source(settings, sec_client)
    http = httpx.Client(timeout=60.0)
    try:
        close_day, closes = fetch_closing_prices(
            api_key, base_url=settings.massive_base_url, before=today, client=http
        )
        print(f"{len(closes)} closing prices from Massive for {close_day}")
        listings = sec_listings(sec_client.get_company_tickers_exchange())
        primary: dict[str, str] = {}
        for listing in listings:
            primary.setdefault(listing.cik, listing.ticker)
        priced = [listing for listing in listings if listing.ticker in closes]
        shares = fetch_shares_outstanding(sec_client, as_of=close_day)
        print(
            f"{len(listings)} Nasdaq/NYSE/TXSE listings, {len(priced)} priced; "
            f"{len(shares)} SEC share counts"
        )
        ciks = list(dict.fromkeys(listing.cik for listing in priced))
        filers, failed = read_filers(ciks, sec, progress=_print_progress)
        if failed:
            print(f"Could not read SEC submissions for {len(failed)} CIKs: {', '.join(failed)}")
        labeller = SectorLabeller(previous, {cik: filer.sic for cik, filer in filers.items()})
        rows, report = market_rows(
            priced,
            closes=closes,
            shares=shares,
            filers=filers,
            previous=previous,
            labeller=labeller,
        )
    finally:
        http.close()
        sec.close()
    print(
        f"{len(report.no_shares)} priced listings had no share count and "
        f"{len(report.no_sector)} no sector; "
        f"{len(report.shares_from_previous)} carried the previous freeze's share count"
    )
    if report.splits:
        print(f"Splits (SEC count taken): {', '.join(report.splits)}")
    if report.shares_disagree:
        print(
            "SEC count over 2x off the previous freeze, previous kept "
            f"(check for ADS listings or a missed split): {', '.join(report.shares_disagree)}"
        )
    return rows, primary, close_day


def _sec_submissions_source(
    settings: Settings, client: SECClient | None = None
) -> CachingSECDataSource:
    cache_dir = settings.sec_cache_dir or Path(".cache") / "sec"
    return CachingSECDataSource(client or SECClient(settings), Path(cache_dir))


def _print_progress(done: int, total: int) -> None:
    if done % 250 == 0 or done == total:
        print(f"Checked SEC filings for {done}/{total} companies", flush=True)


def _annotate_with_sec(snapshot: UniverseSnapshot, settings: Settings) -> UniverseSnapshot:
    sec = _sec_submissions_source(settings)
    try:
        annotated, failed = annotate_filers(snapshot, sec, progress=_print_progress)
    finally:
        sec.close()
    flagged = sum(1 for company in annotated.companies if not company.files_quarterly)
    print(f"{flagged} companies are foreign filers with no 10-Qs; ranking skips them")
    if failed:
        print(f"Could not read SEC submissions for {len(failed)} CIKs: {', '.join(failed)}")
    return annotated


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Rebuild the dated universe snapshot. "
            "Ranking reads this file; nothing calls SEC frames or Massive at request time."
        )
    )
    parser.add_argument(
        "--input",
        type=Path,
        help="Stub vendor JSON (list or {companies: [...]}). Skips live SEC and Massive.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_SNAPSHOT_PATH,
        help="Snapshot path the rank adapter reads.",
    )
    parser.add_argument(
        "--annotate-filers",
        action="store_true",
        help=(
            "Re-check which companies in the existing --output snapshot file 10-Qs, "
            "using SEC submissions only. Keeps as_of, membership, and market caps."
        ),
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.annotate_filers:
        if args.input is not None:
            parser.error("--annotate-filers reads --output; it does not take --input")
        settings = get_settings()
        try:
            settings.require_user_agent()
        except ConfigurationError as exc:
            parser.error(str(exc))
        existing = load_universe_snapshot(args.output)
        written = write_universe_snapshot(_annotate_with_sec(existing, settings), args.output)
        print(f"Annotated {len(existing.companies)} companies in {written}")
        return
    primary: dict[str, str] = {}
    if args.input is not None:
        rows = load_vendor_rows(args.input)
        source = "universe_snapshot"
        as_of = datetime.now(UTC)
    else:
        settings = get_settings()
        try:
            settings.require_massive_api_key()
            settings.require_user_agent()
        except ConfigurationError as exc:
            parser.error(str(exc))
        previous = load_universe_snapshot(args.output)
        rows, primary, close_day = live_rows(settings, previous, today=datetime.now(UTC).date())
        source = LIVE_SOURCE
        # Dated by the close the market caps use; 21:00 UTC is after the 4 pm New York close.
        as_of = datetime.combine(close_day, time(21, 0), tzinfo=UTC)
    snapshot = build_universe_snapshot(
        rows,
        as_of=as_of,
        source=source,
        primary_tickers=primary,
    )
    if not snapshot.companies:
        raise ValueError(
            "refusing to write empty universe snapshot; "
            "check CIK identity enrichment and US operating-company filters"
        )
    written = write_universe_snapshot(snapshot, args.output)
    print(f"Wrote {len(snapshot.companies)} companies to {written}")


def _price_to_decimal(value: Any) -> Decimal | None:
    """A positive share price from a vendor row, kept to the cent as quoted."""
    if value is None or isinstance(value, bool):
        return None
    try:
        price = Decimal(str(value))
    except InvalidOperation:
        return None
    return price if price.is_finite() and price > 0 else None


def _market_cap_to_decimal_str(value: Any) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return format(value, ".0f")
    if isinstance(value, str):
        try:
            return str(Decimal(value))
        except InvalidOperation:
            return None
    return None


if __name__ == "__main__":
    main()
