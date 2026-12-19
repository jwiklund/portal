"""Stored event info only fills gaps in scraped event data."""

from born_portal.tool.model import EventInfo
from born_portal.upcoming.model import UpcomingData
from born_portal.upcoming.routes import _apply_stored_info


def test_stored_info_fills_missing_location():
    event = UpcomingData(url="https://event/a", name="Party")
    info = EventInfo(event_url="https://event/a", location="Venue")

    _apply_stored_info(event, info)

    assert event.location == "Venue"


def test_scraped_location_is_not_overwritten():
    event = UpcomingData(url="https://event/a", name="Party", location="Scraped")
    info = EventInfo(event_url="https://event/a", location="Stored")

    _apply_stored_info(event, info)

    assert event.location == "Scraped"


def test_store_location_is_not_used_as_event_location():
    event = UpcomingData(url="https://event/a", name="Party")
    info = EventInfo(
        event_url="https://event/a",
        store_location="Box office, 1 Main St",
    )

    _apply_stored_info(event, info)

    assert event.location is None
    assert event.description == "Store location: Box office, 1 Main St"


def test_stored_description_is_merged_not_replaced():
    event = UpcomingData(url="https://event/a", name="Party", description="Scraped")
    info = EventInfo(event_url="https://event/a", description="Stored")

    _apply_stored_info(event, info)

    assert event.description == "Scraped\n\nStored"


def test_ticket_link_is_appended_once():
    event = UpcomingData(url="https://event/a", name="Party", description="Scraped")
    info = EventInfo(
        event_url="https://event/a",
        ticket_link="https://tickets/a",
    )

    _apply_stored_info(event, info)
    _apply_stored_info(event, info)

    assert event.ticket is False
    assert event.description == "Scraped\n\nTickets: https://tickets/a"
