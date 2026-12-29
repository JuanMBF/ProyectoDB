from decimal import Decimal

import pytest
from sqlalchemy import func, select

from preciosdb import pipeline
from preciosdb.config import Settings
from preciosdb.db.models import Listing, PriceSnapshot, Product, RunStatus, ScrapeRun, Supermarket
from preciosdb.raw_store import NullRawStore
from preciosdb.samples import DEMO_TERMS, SampleClient
from preciosdb.scrapers import SUPERMARKETS, build_scrapers
from tests.conftest import DAY1, DAY2, FakeClient


def scrapers(day: str = "day1"):
    return build_scrapers(SampleClient(day), Settings(_env_file=None))


def load_both_days(session, raw_store):
    for day, when in (("day1", DAY1), ("day2", DAY2)):
        for code in SUPERMARKETS:
            pipeline.scrape(session, scrapers(day)[code], raw_store, DEMO_TERMS, clock=lambda w=when: w)


def count(session, model) -> int:
    return session.scalar(select(func.count()).select_from(model))


def test_scrape_saves_listings_prices_and_raw_pages(session, raw_store):
    summary = pipeline.scrape(session, scrapers()["coto"], raw_store, ["leche", "queso"], clock=lambda: DAY1)

    assert summary.status is RunStatus.OK
    assert (summary.pages, summary.products, summary.prices) == (2, 3, 3)
    assert count(session, Listing) == 3
    run = session.get(ScrapeRun, summary.run_id)
    assert run.terms == "leche, queso"
    assert run.started_at == run.finished_at == DAY1
    assert raw_store.collection.count_documents({"run_id": summary.run_id}) == 2
    snapshot = session.scalars(select(PriceSnapshot)).first()
    assert snapshot.raw_ref is not None
    assert raw_store.collection.find_one({"run_id": summary.run_id, "term": "leche"}) is not None


def test_products_are_shared_by_barcode_across_supermarkets(session):
    for code in SUPERMARKETS:
        pipeline.scrape(session, scrapers()[code], NullRawStore(), DEMO_TERMS, clock=lambda: DAY1)

    # 6 products have a real barcode; Coto's weighed cheese and Día's own milk without EAN are not linked.
    assert count(session, Product) == 6
    assert count(session, Listing) == 20
    unlinked = session.scalars(select(Listing.name).where(Listing.product_id.is_(None))).all()
    assert sorted(unlinked) == ["Leche Descremada DIA 1 Lt.", "Queso Cremoso LA PAULINA Xkg"]
    leche = session.scalar(select(Product).where(Product.ean == "7790742363008"))
    chains = session.scalars(
        select(Supermarket.code)
        .join(Listing)
        .where(Listing.product_id == leche.id)
        .order_by(Supermarket.code)
    ).all()
    assert chains == ["carrefour", "coto", "dia"]


def test_same_sku_found_by_two_terms_gets_one_price_per_run(session):
    summary = pipeline.scrape(
        session, scrapers()["dia"], NullRawStore(), ["leche", "leche clasica"], clock=lambda: DAY1
    )

    assert summary.products > summary.prices
    repeated = session.scalars(
        select(PriceSnapshot.listing_id).group_by(PriceSnapshot.listing_id).having(func.count() > 1)
    ).all()
    assert repeated == []


def test_second_capture_appends_history_and_updates_listing(session):
    load_both_days(session, NullRawStore())

    listing = session.scalar(select(Listing).where(Listing.sku == "144373"))  # Carrefour milk
    prices = session.scalars(
        select(PriceSnapshot.price)
        .where(PriceSnapshot.listing_id == listing.id)
        .order_by(PriceSnapshot.captured_at)
    ).all()
    assert prices == [Decimal("1939.00"), Decimal("2915.00")]
    assert listing.first_seen_at == DAY1
    assert listing.last_seen_at == DAY2


def test_out_of_stock_is_recorded_without_price(session):
    load_both_days(session, NullRawStore())

    aceite = session.scalar(select(Listing).where(Listing.sku == "31792"))  # Carrefour, no stock on day 2
    last = session.scalar(
        select(PriceSnapshot)
        .where(PriceSnapshot.listing_id == aceite.id)
        .order_by(PriceSnapshot.captured_at.desc())
    )
    assert last.price is None
    assert not last.is_available


def test_failure_marks_the_run_and_keeps_pages_already_saved(session):
    good_page = {
        "response": {"results": [{"value": "Leche", "data": {"sku_plu": 1, "product_list_price": 10}}]}
    }
    client = FakeClient(good_page, ConnectionError("sitio caído"))
    coto = build_scrapers(client, Settings(_env_file=None))["coto"]

    summary = pipeline.scrape(session, coto, NullRawStore(), ["leche", "yerba"], clock=lambda: DAY1)

    assert summary.status is RunStatus.FAILED
    assert summary.error == "ConnectionError: sitio caído"
    assert count(session, PriceSnapshot) == 1
    assert session.get(ScrapeRun, summary.run_id).finished_at == DAY1


def test_interrupted_run_is_marked_as_failed_and_keeps_pages_already_saved(session):
    # Ctrl+C is not an Exception: the run used to stay as "running" with no end date nor error.
    client = FakeClient(yerba("Yerba-1kg", 9000))
    dia = build_scrapers(client, Settings(_env_file=None))["dia"]
    answer = client.get_json

    def interrupted_on_the_second_request(url, params=None):
        if client.urls:
            raise KeyboardInterrupt
        return answer(url, params)

    client.get_json = interrupted_on_the_second_request

    with pytest.raises(KeyboardInterrupt):
        pipeline.scrape(session, dia, NullRawStore(), ["yerba", "leche"], clock=lambda: DAY1)

    session.expire_all()
    run = session.scalar(select(ScrapeRun))
    assert run.status is RunStatus.FAILED
    assert run.error == "Interrumpida por el usuario"
    assert run.finished_at == DAY1
    assert (run.pages, run.prices_saved) == (1, 1)
    assert count(session, PriceSnapshot) == 1


def test_absurd_unit_quantity_is_dropped_instead_of_breaking_the_listing(session):
    payload = [
        {
            "productName": "Yerba",
            "items": [
                {"itemId": "7", "unitMultiplier": 1e30, "sellers": [{"commertialOffer": {"Price": 5150}}]}
            ],
        }
    ]
    dia = build_scrapers(FakeClient(payload), Settings(_env_file=None))["dia"]

    summary = pipeline.scrape(session, dia, NullRawStore(), ["yerba"], clock=lambda: DAY1)

    assert summary.status is RunStatus.OK
    session.expire_all()
    listing = session.scalar(select(Listing))  # used to raise InvalidOperation when read back
    assert listing.unit_quantity is None
    assert session.scalar(select(PriceSnapshot.price)) == Decimal("5150.00")


def test_scrape_by_ean(session):
    summary = pipeline.scrape(
        session, scrapers()["carrefour"], NullRawStore(), eans=["7790742363008"], clock=lambda: DAY1
    )

    assert summary.prices == 1
    assert session.get(ScrapeRun, summary.run_id).terms == "ean:7790742363008"


def test_reprocess_rebuilds_prices_from_mongodb(session, raw_store):
    summary = pipeline.scrape(session, scrapers()["coto"], raw_store, DEMO_TERMS, clock=lambda: DAY1)
    before = session.scalars(select(PriceSnapshot.price).order_by(PriceSnapshot.listing_id)).all()

    again = pipeline.reprocess(session, summary.run_id, raw_store, scrapers())

    after = session.scalars(select(PriceSnapshot.price).order_by(PriceSnapshot.listing_id)).all()
    assert after == before
    assert (again.pages, again.prices) == (summary.pages, summary.prices)
    refs = session.scalars(select(PriceSnapshot.raw_ref).distinct()).all()
    assert all(refs)
    assert len(refs) == summary.pages


def yerba(name: str, price: int) -> list[dict]:
    offer = {"commertialOffer": {"Price": price}}
    return [{"productName": name, "linkText": name.lower(), "items": [{"itemId": "7", "sellers": [offer]}]}]


def test_reprocess_of_an_old_run_keeps_the_current_listing_data(session, raw_store):
    client = FakeClient(yerba("Yerba-500g", 5000), yerba("Yerba-1kg", 9000))
    dia = build_scrapers(client, Settings(_env_file=None))["dia"]
    old = pipeline.scrape(session, dia, raw_store, ["yerba"], clock=lambda: DAY1)
    pipeline.scrape(session, dia, raw_store, ["yerba"], clock=lambda: DAY2)

    pipeline.reprocess(session, old.run_id, raw_store, scrapers())

    # It used to bring back the name and URL of the old capture, still dated as seen on day 2.
    listing = session.scalar(select(Listing))
    assert listing.name == "Yerba-1kg"
    assert listing.url.endswith("/yerba-1kg/p")
    assert listing.last_seen_at == DAY2
    prices = session.scalars(select(PriceSnapshot.price).order_by(PriceSnapshot.captured_at)).all()
    assert prices == [Decimal("5000.00"), Decimal("9000.00")]


def test_reprocess_of_the_latest_run_updates_the_listing(session, raw_store):
    # MongoDB keeps milliseconds: the archived date comes back slightly older than last_seen_at.
    seen_at = DAY1.replace(microsecond=123_456)
    dia = build_scrapers(FakeClient(yerba("Yerba-1kg", 9000)), Settings(_env_file=None))["dia"]
    summary = pipeline.scrape(session, dia, raw_store, ["yerba"], clock=lambda: seen_at)
    session.scalar(select(Listing)).name = "nombre mal parseado"
    session.commit()

    pipeline.reprocess(session, summary.run_id, raw_store, scrapers())

    assert session.scalar(select(Listing.name)) == "Yerba-1kg"


def test_reprocess_errors(session, raw_store):
    with pytest.raises(LookupError, match="No existe"):
        pipeline.reprocess(session, 999, raw_store, scrapers())

    summary = pipeline.scrape(session, scrapers()["dia"], NullRawStore(), ["leche"], clock=lambda: DAY1)
    with pytest.raises(LookupError, match="no tiene respuestas"):
        pipeline.reprocess(session, summary.run_id, raw_store, scrapers())
