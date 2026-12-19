from datetime import UTC, datetime

from blacksheep import Request
from blacksheep.server.responses import redirect

from born_portal import upcoming
from born_portal.auth.guard import auth
from born_portal.core import ADMIN_ROLE, VIEWER_ROLE, form_value, render
from born_portal.errors import record_error
from born_portal.tool.store import EventInfoStore
from born_portal.upcoming import potential
from born_portal.upcoming.model import UpcomingData
from born_portal.utils.parse_dates import upcoming_weekend


def _split_date(date: str | None) -> tuple[str | None, str | None]:
    """Split a rendered date string into (start, end) parts for display."""
    if not date:
        return None, None
    i = date.find(" - ")
    if i != -1:
        return date[:i], date[i + 3 :]
    i = date.find(" ")
    if i != -1:
        return date[:i], date[i + 1 :]
    return date, None


def _is_upcoming(event_date: str | None, today: str) -> bool:
    """Whether a rendered event date is today or later.

    Dates are stored as ISO strings (optionally with a time and/or a range), so
    they compare lexicographically against the ISO reference date. Shared by the
    upcoming list and the potential page so both hide the same events.
    """
    return bool(event_date) and event_date >= today


def _append_paragraph(description: str, text: str) -> str:
    """Append ``text`` to ``description`` unless it is already present."""
    if not text or text in description:
        return description
    return f"{description}\n\n{text}" if description else text


def _apply_stored_info(event: UpcomingData, info) -> None:
    """Fill gaps in scraped event data with info from the store tool.

    Scraped values win: the stored location only fills a missing location, and
    stored details are appended to the description rather than replacing it.
    ``store_location`` is a box office/store address, not the event venue, so
    it is added to the description rather than assigned to ``location``.
    """
    if info.location and not event.location:
        event.location = info.location
    if info.description:
        event.description = _append_paragraph(event.description, info.description)
    if info.store_location:
        event.description = _append_paragraph(
            event.description, f"Store location: {info.store_location}"
        )
    if info.ticket_link:
        event.ticket = True
        event.description = _append_paragraph(
            event.description, f"Tickets: {info.ticket_link}"
        )


def register_routes(app, engine, header):
    store = upcoming.UpcomingStore(engine)
    event_info = EventInfoStore(engine)
    header.register("/upcoming", "Upcoming", viewer_path="/upcoming/view", order=10)

    @app.router.get("/upcoming")
    @auth(roles=[ADMIN_ROLE])
    async def upcoming_list(request: Request, sort_by: str | None = None):
        all_upcoming = store.list_all()

        today_str = datetime.now(UTC).date().isoformat()

        future_upcoming = [e for e in all_upcoming if _is_upcoming(e.date, today_str)]

        if sort_by == "price":
            future_upcoming.sort(key=lambda e: (e.price or "", e.date or ""))
        else:
            future_upcoming.sort(key=lambda e: e.date or "")

        def render_upcoming(e: UpcomingData) -> dict:
            d = e.model_dump()
            d["date"], d["date_end"] = _split_date(d.get("date"))
            return d

        upcoming_items = [render_upcoming(e) for e in future_upcoming[:20]]

        return await render(
            "upcoming.html",
            request,
            upcoming=upcoming_items,
            sort_by=sort_by,
        )

    @app.router.get("/upcoming/import")
    @auth(roles=[ADMIN_ROLE])
    async def upcoming_import(request: Request):
        return await render("upcoming_import.html", request)

    @app.router.post("/upcoming/import")
    @auth(roles=[ADMIN_ROLE])
    async def upcoming_import_post(request: Request):
        form = await request.form()
        url = form_value(form, "url") or ""

        if not url:
            return await render(
                "upcoming_import.html", request, error="Please enter a URL"
            )

        try:
            upcoming_data = await upcoming.parse(url)
        except Exception as e:  # noqa: BLE001
            await record_error(request, e, context={"url": url})
            return await render("upcoming_import.html", request, error=str(e), url=url)

        # Check if the item already exists by URL
        existing = store.get(url)
        if existing:
            return await render(
                "upcoming_edit.html",
                request,
                upcoming=existing,
                from_import=True,
                is_update=True,
            )

        return await render(
            "upcoming_edit.html",
            request,
            upcoming=upcoming_data,
            from_import=True,
        )

    @app.router.get("/upcoming/potential")
    @auth(roles=[ADMIN_ROLE])
    async def upcoming_potential(request: Request):
        params = dict(request.query)
        refresh = params.get("refresh", [None])[0] == "1"

        start, end = upcoming_weekend()
        results = await potential.all_potential(start, end, refresh=refresh)
        existing = {e.url for e in store.list_all()}
        errors = [result for result in results if result.error]
        today = datetime.now(UTC).date().isoformat()

        def render_source_event(
            source_event: potential.SourceEvent, date: str | None = None
        ) -> dict:
            start_date, end_date = _split_date(date or source_event.event.date)
            return {
                "source": source_event.source,
                "event": source_event.event,
                "date": start_date,
                "date_end": end_date,
            }

        clusters = []
        for cluster in potential.cluster_results(results):
            if not _is_upcoming(cluster.date, today):
                continue
            members = [cluster.primary, *cluster.alternatives]
            links = [source_event.event.url for source_event in members]
            info = event_info.find_any(links)
            clusters.append(
                {
                    "primary": render_source_event(cluster.primary, cluster.date),
                    "alternatives": [
                        render_source_event(alternative)
                        for alternative in cluster.alternatives
                    ],
                    "imported": any(link in existing for link in links),
                    "links": links,
                    "info": info,
                }
            )

        return await render(
            "upcoming_potential.html",
            request,
            clusters=clusters,
            errors=errors,
            sources=potential.all_sources(),
            existing=existing,
            weekend_start=start,
            weekend_end=end,
        )

    @app.router.post("/upcoming/potential/import")
    @auth(roles=[ADMIN_ROLE])
    async def upcoming_potential_import(request: Request):
        form = await request.form()
        source_key = form_value(form, "source") or ""
        url = form_value(form, "url") or ""
        info_url = (form_value(form, "info_url") or url).strip()

        start, end = upcoming_weekend()
        event = await potential.find_event(source_key, url, start, end)
        if event is None:
            return await render(
                "error.html",
                request,
                message="Event is no longer available from the source.",
            )

        info = event_info.get(info_url) or event_info.get(url)
        if info is not None:
            _apply_stored_info(event, info)

        store.save(event)
        return redirect("/upcoming/potential")

    @app.router.get("/upcoming/{upcoming_id}")
    @auth(roles=[ADMIN_ROLE])
    async def upcoming_detail(request: Request, upcoming_id: int):
        upcoming_data = store.get_by_id(upcoming_id)
        if not upcoming_data:
            return await render(
                "error.html", request, message="Upcoming item not found"
            )

        return await render(
            "upcoming_detail.html",
            request,
            upcoming=upcoming_data,
        )

    @app.router.get("/upcoming/edit/{upcoming_id}")
    @auth(roles=[ADMIN_ROLE])
    async def upcoming_edit(request: Request, upcoming_id: int):
        upcoming_data = store.get_by_id(upcoming_id)
        if not upcoming_data:
            return await render(
                "error.html", request, message="Upcoming item not found"
            )

        return await render(
            "upcoming_edit.html", request, upcoming=upcoming_data, from_import=False
        )

    @app.router.post("/upcoming/save")
    @auth(roles=[ADMIN_ROLE])
    async def upcoming_save(request: Request):
        form = await request.form()
        if not form:
            return await render("error.html", request, message="No data provided")

        upcoming_id = form_value(form, "upcoming_id")
        # Determine if we're updating an existing item
        if upcoming_id and upcoming_id != "None":
            # Get the existing item and update its fields
            existing = store.get_by_id(int(upcoming_id))
            if existing:
                upcoming_data = upcoming.UpcomingData(
                    id=existing.id,
                    url=existing.url,  # Preserve original URL
                    name=form_value(form, "name") or "",
                    description=form_value(form, "description") or "",
                    location=form_value(form, "location"),
                    price=form_value(form, "price"),
                    date=form_value(form, "date"),
                    ticket=form_value(form, "ticket") == "on",
                )
            else:
                raise ValueError("Upcoming item does not exist")
        else:
            # No id, create a new one
            upcoming_data = upcoming.UpcomingData(
                url=form_value(form, "url") or "",
                name=form_value(form, "name") or "",
                description=form_value(form, "description") or "",
                location=form_value(form, "location"),
                price=form_value(form, "price"),
                date=form_value(form, "date"),
                ticket=form_value(form, "ticket") == "on",
            )
        saved_id = store.save(upcoming_data)

        return redirect(f"/upcoming/{saved_id}")

    @app.router.post("/upcoming/delete")
    @auth(roles=[ADMIN_ROLE])
    async def upcoming_delete(request: Request):
        form = await request.form()
        upcoming_id = form_value(form, "upcoming_id")

        if not upcoming_id:
            return await render(
                "error.html", request, message="No upcoming item provided"
            )

        # Get the URL before deleting
        upcoming_data = store.get_by_id(int(upcoming_id))
        if upcoming_data:
            store.delete(upcoming_data.url)

        return redirect("/upcoming")

    @app.router.get("/upcoming/{upcoming_id}/view")
    @auth(roles=[VIEWER_ROLE])
    async def view_upcoming_detail(request: Request, upcoming_id: int):
        return await upcoming_detail(request, upcoming_id)

    @app.router.get("/upcoming/view")
    @auth(roles=[VIEWER_ROLE])
    async def view_upcoming_list(request: Request, sort_by: str | None = None):
        return await upcoming_list(request, sort_by)
