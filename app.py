"""
biz-scraper — Streamlit UI for local-business discovery via Google Maps
scraping (Playwright) + website enrichment (httpx).

Run with:
    streamlit run app.py

No API keys required.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import math
import subprocess
import sys
import threading
import time
from datetime import date

import folium
from folium.plugins import Draw
import pandas as pd
import streamlit as st
from streamlit_folium import st_folium

from core.discovery import scrape_google_maps
from core.enrichment import enrich_all, enrich_business
from core.storage import Storage
from core.throttle import RateLimiter
from utils.config import Config

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ── Page config ──────────────────────────────────────────────────────
st.set_page_config(
    page_title="biz-scraper",
    page_icon="🏢",
    layout="wide",
    initial_sidebar_state="expanded",
)

# =====================================================================
#  Singletons (once per Streamlit server process)
# =====================================================================

@st.cache_resource
def get_storage() -> Storage:
    return Storage(Config.DB_PATH)


@st.cache_resource
def get_scrape_limiter() -> RateLimiter:
    return RateLimiter(
        name="scrape",
        interval=Config.SCRAPE_DELAY,
        storage=get_storage(),
        daily_budget=Config.DAILY_BUDGET,
        max_retries=Config.MAX_RETRIES,
        backoff_base=Config.BACKOFF_BASE,
        jitter=Config.SCRAPE_JITTER,
    )


@st.cache_resource
def get_enrich_limiter() -> RateLimiter:
    return RateLimiter(
        name="enrichment",
        interval=Config.ENRICHMENT_DELAY,
        storage=get_storage(),
        jitter=Config.SCRAPE_JITTER,
    )


@st.cache_resource
def ensure_playwright_browsers() -> bool:
    """Install Chromium on first run (cached so it only runs once)."""
    try:
        subprocess.run(
            [sys.executable, "-m", "playwright", "install", "chromium"],
            check=True,
            capture_output=True,
            timeout=120,
        )
        return True
    except Exception as exc:
        logger.error("Playwright browser install failed: %s", exc)
        return False


storage = get_storage()
scrape_limiter = get_scrape_limiter()
enrich_limiter = get_enrich_limiter()
_pw_ok = ensure_playwright_browsers()

# ── Session state defaults ───────────────────────────────────────────
_defaults = {
    "worker_running": False,
    "enrichment_running": False,
    "active_job_name": "",
    "captcha_detected": False,
    "worker_status": "",
}
for k, v in _defaults.items():
    if k not in st.session_state:
        st.session_state[k] = v

# =====================================================================
#  SIDEBAR
# =====================================================================

with st.sidebar:
    st.title("🏢 biz-scraper")
    st.caption("Free local-business discovery — no API keys needed")

    if not _pw_ok:
        st.error(
            "Playwright Chromium could not be installed. "
            "Run `playwright install chromium` manually."
        )

    st.subheader("New Search Job")
    category = st.text_input("Business Category", placeholder="e.g. plumber")

    loc_mode = st.radio(
        "Target area",
        ["📝 Text location", "🗺️ Draw on map"],
        horizontal=True,
        label_visibility="collapsed",
    )

    drawn_bbox = None  # will hold {south, west, north, east} if user draws

    if loc_mode == "📝 Text location":
        location = st.text_input(
            "Location / Zip Code",
            placeholder="e.g. Austin, TX or 78701",
        )
    else:
        location = ""
        st.caption("Draw a rectangle on the map below to select your area.")

        # Default map centre (US midpoint). Use session state to persist.
        _center = st.session_state.get("picker_center", [39.8, -98.5])
        _zoom = st.session_state.get("picker_zoom", 4)

        picker_map = folium.Map(location=_center, zoom_start=_zoom)
        Draw(
            export=False,
            draw_options={
                "polyline": False,
                "polygon": False,
                "circle": False,
                "circlemarker": False,
                "marker": False,
                "rectangle": {
                    "shapeOptions": {
                        "color": "#3388ff",
                        "weight": 2,
                        "fillOpacity": 0.15,
                    }
                },
            },
            edit_options={"edit": False},
        ).add_to(picker_map)

        picker_result = st_folium(
            picker_map,
            use_container_width=True,
            height=280,
            key="area_picker",
            returned_objects=["all_drawings"],
        )

        # Parse the drawn rectangle
        if picker_result and picker_result.get("all_drawings"):
            drawings = picker_result["all_drawings"]
            if drawings:
                last = drawings[-1]  # most recent shape
                geom = last.get("geometry", {})
                coords = geom.get("coordinates", [[]])
                if geom.get("type") == "Polygon" and coords and coords[0]:
                    ring = coords[0]  # list of [lng, lat] pairs
                    lats = [p[1] for p in ring]
                    lngs = [p[0] for p in ring]
                    drawn_bbox = {
                        "south": min(lats),
                        "north": max(lats),
                        "west": min(lngs),
                        "east": max(lngs),
                    }

        if drawn_bbox:
            lat_span = drawn_bbox["north"] - drawn_bbox["south"]
            lng_span = drawn_bbox["east"] - drawn_bbox["west"]
            # Rough area estimate (km²)
            area_km2 = lat_span * 111 * lng_span * 111 * math.cos(
                math.radians((drawn_bbox["south"] + drawn_bbox["north"]) / 2)
            )
            from core.discovery import subdivide_bbox
            n_cells = len(subdivide_bbox(drawn_bbox))
            st.success(
                f"Area selected: ~{area_km2:.1f} km² → {n_cells} search cell(s)"
            )
        else:
            st.info("Draw a rectangle to define the search area.")

    scroll_iters = st.slider(
        "Scroll iterations (≈20 results each)",
        min_value=1,
        max_value=10,
        value=Config.DEFAULT_SCROLL_ITERATIONS,
    )

    st.subheader("Rate Limits")
    scrape_delay = st.slider(
        "Seconds between Maps page loads",
        min_value=Config.SCRAPE_DELAY_MIN,
        max_value=Config.SCRAPE_DELAY_MAX,
        value=int(scrape_limiter.interval),
        step=5,
    )
    scrape_limiter.set_interval(scrape_delay)

    enrich_delay = st.slider(
        "Seconds between enrichment requests",
        min_value=1,
        max_value=30,
        value=int(enrich_limiter.interval),
        step=1,
    )
    enrich_limiter.set_interval(enrich_delay)

    # Add to queue
    if st.button("➕ Add to Queue", use_container_width=True, type="primary"):
        if not category:
            st.warning("Enter a business category.")
        elif loc_mode == "📝 Text location" and not location:
            st.warning("Enter a location.")
        elif loc_mode == "🗺️ Draw on map" and not drawn_bbox:
            st.warning("Draw a rectangle on the map first.")
        else:
            jid = storage.create_job(
                category,
                location or "📍 Map Area",
                scroll_iters,
                bbox=drawn_bbox,
            )
            st.success(f"Job #{jid} queued!")
            st.rerun()

    # ── Job Queue ─────────────────────────────────────────────────
    st.subheader("Job Queue")
    STATUS_ICONS = {
        "pending": "🕐",
        "running": "⏳",
        "complete": "✅",
        "paused": "⚠️",
        "failed": "❌",
    }
    jobs = storage.get_all_jobs()
    if not jobs:
        st.caption("No jobs yet.")
    for job in jobs:
        icon = STATUS_ICONS.get(job["status"], "❓")
        label = f"{icon} #{job['id']}  {job['query']} @ {job['location']}"
        if job["results_count"]:
            label += f"  ({job['results_count']})"
        if job["status"] == "paused":
            label += "  — CAPTCHA"
        if job["status"] == "failed" and job.get("error"):
            label += f"\n⚠️ {job['error'][:60]}"
        jcol1, jcol2 = st.columns([4, 1])
        with jcol1:
            st.text(label)
        with jcol2:
            if job["status"] != "running":
                if st.button("✕", key=f"del_{job['id']}"):
                    storage.delete_job(job["id"])
                    st.rerun()


# =====================================================================
#  BACKGROUND WORKER — async Playwright scraping in a thread
# =====================================================================

def _run_async_in_thread(coro):
    """Run an asyncio coroutine inside a new event loop on a daemon thread."""
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _process_queue():
    """Process pending jobs one by one (runs on a daemon thread)."""
    while True:
        pending = storage.get_pending_jobs()
        if not pending:
            st.session_state.worker_running = False
            st.session_state.active_job_name = ""
            st.session_state.worker_status = ""
            break

        job = pending[0]
        jid = job["id"]
        st.session_state.active_job_name = f"{job['query']} @ {job['location']}"
        storage.update_job_status(jid, "running")

        captcha_hit = False

        def on_progress(msg: str):
            st.session_state.worker_status = msg

        def on_captcha():
            nonlocal captcha_hit
            captcha_hit = True
            st.session_state.captcha_detected = True

        # Parse bbox from DB if present
        job_bbox = None
        if job.get("bbox"):
            try:
                job_bbox = json.loads(job["bbox"])
            except (json.JSONDecodeError, TypeError):
                pass

        try:
            results = _run_async_in_thread(
                scrape_google_maps(
                    query=job["query"],
                    location=job["location"],
                    scroll_iterations=job.get("scroll_iters", 3),
                    rate_limiter=scrape_limiter,
                    storage=storage,
                    job_id=jid,
                    bbox=job_bbox,
                    headless=Config.HEADLESS,
                    on_progress=on_progress,
                    on_captcha=on_captcha,
                )
            )

            if captcha_hit:
                storage.update_job_status(
                    jid, "paused",
                    error="CAPTCHA detected — paused",
                    results_count=len(results),
                )
                st.session_state.worker_running = False
                break
            else:
                storage.update_job_status(
                    jid, "complete", results_count=len(results)
                )
        except Exception as exc:
            logger.error("Job %d failed: %s", jid, exc)
            storage.update_job_status(jid, "failed", error=str(exc)[:500])

    st.session_state.active_job_name = ""
    st.session_state.worker_status = ""


def start_worker():
    if not st.session_state.worker_running:
        st.session_state.worker_running = True
        st.session_state.captcha_detected = False
        threading.Thread(target=_process_queue, daemon=True).start()


# Auto-start if pending jobs exist and no CAPTCHA block
if storage.get_pending_jobs() and not st.session_state.captcha_detected:
    start_worker()


# =====================================================================
#  MAIN — Dashboard
# =====================================================================

st.header("Dashboard")

# CAPTCHA banner
if st.session_state.captcha_detected:
    st.error(
        "⚠️ **CAPTCHA detected!** Google is blocking automated requests. "
        "The queue is paused. Wait a while (15–30 min), then click "
        "**Resume Queue** to retry."
    )
    if st.button("▶️ Resume Queue"):
        st.session_state.captcha_detected = False
        # Reset paused jobs back to pending
        for j in storage.get_all_jobs():
            if j["status"] == "paused":
                storage.update_job_status(j["id"], "pending")
        start_worker()
        st.rerun()

# Metrics row
col1, col2, col3, col4 = st.columns(4)
today_str = date.today().isoformat()
scrapes_today = storage.count_requests_since(today_str, "scrape")

with col1:
    st.metric("Scrapes Today", f"{scrapes_today} / {Config.DAILY_BUDGET}")
with col2:
    st.metric("Current Rate", f"1 req / {int(scrape_limiter.interval)}s")
with col3:
    active = st.session_state.active_job_name or "None"
    st.metric("Active Job", active[:30])
with col4:
    st.metric("Total Businesses", storage.count_businesses())

# Progress / ETA
pending_jobs = storage.get_pending_jobs()
if pending_jobs or st.session_state.worker_running:
    n_pending = len(pending_jobs)
    est_listings = sum(j.get("scroll_iters", 3) * 20 for j in pending_jobs)
    est_seconds = est_listings * scrape_limiter.interval
    est_minutes = est_seconds / 60
    progress_frac = min(scrapes_today / max(Config.DAILY_BUDGET, 1), 1.0)
    st.progress(
        progress_frac,
        text=(
            f"Queue: {n_pending} pending · ~{est_listings} listings · "
            f"ETA ≈ {est_minutes:.0f} min"
        ),
    )
    if st.session_state.worker_status:
        st.caption(f"Status: {st.session_state.worker_status}")

# Action buttons
bcol1, bcol2, bcol3 = st.columns(3)
with bcol1:
    if st.button("▶️ Process Queue", use_container_width=True):
        start_worker()
        st.rerun()
with bcol2:
    if st.button("🔄 Refresh", use_container_width=True):
        st.rerun()
with bcol3:
    enrich_btn = st.button("🔍 Enrich All", use_container_width=True)

# ── Enrichment ────────────────────────────────────────────────────
if enrich_btn and not st.session_state.enrichment_running:
    st.session_state.enrichment_running = True

    def _run_enrichment():
        try:
            enrich_all(storage, enrich_limiter, Config.REQUEST_TIMEOUT)
        except Exception as exc:
            logger.error("Enrichment error: %s", exc)
        finally:
            st.session_state.enrichment_running = False

    threading.Thread(target=_run_enrichment, daemon=True).start()
    st.info("Enrichment started in background. Refresh to see updates.")

if st.session_state.enrichment_running:
    st.info("⏳ Enrichment running in background…")


# =====================================================================
#  MAIN — Filters & Data
# =====================================================================

st.divider()

st.subheader("Filters")
fc1, fc2, fc3, fc4 = st.columns(4)
with fc1:
    f_no_web = st.checkbox("No website")
with fc2:
    f_has_email = st.checkbox("Has email")
with fc3:
    f_low_rating = st.checkbox("Low rating (<3★)")
with fc4:
    f_not_enriched = st.checkbox("Not yet enriched")

all_biz = storage.get_all_businesses()
filtered = all_biz
if f_no_web:
    filtered = [b for b in filtered if not b.get("website_url")]
if f_has_email:
    filtered = [b for b in filtered if b.get("emails") and len(b["emails"]) > 0]
if f_low_rating:
    filtered = [b for b in filtered if b.get("google_rating") and b["google_rating"] < 3.0]
if f_not_enriched:
    filtered = [b for b in filtered if not b.get("enriched_at")]

# View toggle
view = st.radio("View", ["📊 Table", "🗺️ Map"], horizontal=True, label_visibility="collapsed")

if view == "🗺️ Map":
    with_coords = [b for b in filtered if b.get("lat") and b.get("lng")]
    if with_coords:
        avg_lat = sum(b["lat"] for b in with_coords) / len(with_coords)
        avg_lng = sum(b["lng"] for b in with_coords) / len(with_coords)
        m = folium.Map(location=[avg_lat, avg_lng], zoom_start=12)

        # Overlay search-area rectangles from bbox-based jobs
        for job in storage.get_all_jobs():
            if job.get("bbox"):
                try:
                    jbbox = json.loads(job["bbox"]) if isinstance(job["bbox"], str) else job["bbox"]
                    folium.Rectangle(
                        bounds=[
                            [jbbox["south"], jbbox["west"]],
                            [jbbox["north"], jbbox["east"]],
                        ],
                        color="#3388ff",
                        fill=True,
                        fill_opacity=0.08,
                        weight=2,
                        tooltip=f"Search: {job['query']} (#{job['id']})",
                    ).add_to(m)
                except Exception:
                    pass

        for b in with_coords:
            popup = (
                f"<b>{b['name']}</b><br>"
                f"{b.get('address','N/A')}<br>"
                f"⭐ {b.get('google_rating','?')} ({b.get('review_count',0)})<br>"
                f"📞 {b.get('phone','N/A')}<br>"
                f"🌐 {'✅' if b.get('website_url') else '❌'}"
            )
            folium.Marker(
                [b["lat"], b["lng"]],
                popup=folium.Popup(popup, max_width=300),
                tooltip=b["name"],
                icon=folium.Icon(
                    color="green" if b.get("website_url") else "red",
                    icon="info-sign",
                ),
            ).add_to(m)
        st_folium(m, use_container_width=True, height=500)
    else:
        st.info("No businesses with coordinates to map.")

else:
    if filtered:
        df = pd.DataFrame(filtered)
        display = pd.DataFrame({
            "Name": df["name"],
            "Address": df["address"],
            "Phone": df["phone"].fillna("—"),
            "Website": df["website_url"].apply(lambda x: "✅" if x else "❌"),
            "URL": df["website_url"].fillna("—"),
            "Emails": df["emails"].apply(lambda x: len(x) if isinstance(x, list) else 0),
            "Rating": df["google_rating"].fillna(0).apply(lambda x: f"{x:.1f}" if x else "—"),
            "Reviews": df["review_count"].fillna(0).astype(int),
        })

        event = st.dataframe(
            display,
            use_container_width=True,
            hide_index=True,
            on_select="rerun",
            selection_mode="single-row",
        )

        selected = event.selection.rows if event.selection else []
        if selected:
            biz = filtered[selected[0]]
            with st.expander(f"📋 {biz['name']}", expanded=True):
                c1, c2 = st.columns(2)
                with c1:
                    st.markdown(f"**Address:** {biz.get('address','N/A')}")
                    st.markdown(f"**Phone:** {biz.get('phone','N/A')}")
                    st.markdown(f"**Website:** {biz.get('website_url','N/A')}")
                    st.markdown(f"**Live:** {'✅' if biz.get('website_live') else '❌'}")
                    st.markdown(
                        f"**Rating:** {biz.get('google_rating','N/A')} "
                        f"({biz.get('review_count',0)} reviews)"
                    )
                    if biz.get("price_level"):
                        st.markdown(f"**Price:** {biz['price_level']}")
                    if biz.get("plus_code"):
                        st.markdown(f"**Plus Code:** {biz['plus_code']}")
                with c2:
                    emails = biz.get("emails", [])
                    st.markdown(f"**Emails ({len(emails)}):**")
                    for e in emails:
                        st.code(e)
                    socials = biz.get("social_links", {})
                    if socials:
                        st.markdown("**Social Links:**")
                        for p, u in socials.items():
                            st.markdown(f"- [{p.title()}]({u})")
                    types = biz.get("business_types", [])
                    if types:
                        st.markdown(f"**Types:** {', '.join(types)}")
                    hours = biz.get("hours", {})
                    if hours:
                        st.markdown("**Hours:**")
                        if isinstance(hours, list):
                            for h in hours:
                                st.text(h)
                        elif isinstance(hours, dict):
                            for day, h in hours.items():
                                st.text(f"{day}: {h}")

                if not biz.get("enriched_at") and biz.get("website_url"):
                    if st.button(
                        f"🔍 Enrich {biz['name']}",
                        key=f"enrich_{biz['id']}",
                    ):
                        with st.spinner("Enriching…"):
                            enrich_business(
                                biz, storage, enrich_limiter, Config.REQUEST_TIMEOUT
                            )
                        st.success("Done!")
                        st.rerun()
    else:
        st.info("No businesses found. Add a search job in the sidebar.")


# =====================================================================
#  EXPORT
# =====================================================================

st.divider()

if filtered:
    st.subheader("Export")
    ec1, ec2 = st.columns(2)

    exp = pd.DataFrame(filtered)
    for col_name, ser in [
        ("emails", lambda x: "; ".join(x) if isinstance(x, list) else str(x)),
        ("social_links", lambda x: json.dumps(x) if isinstance(x, dict) else str(x)),
        ("business_types", lambda x: "; ".join(x) if isinstance(x, list) else str(x)),
        ("hours", lambda x: json.dumps(x) if isinstance(x, (dict, list)) else str(x)),
    ]:
        if col_name in exp.columns:
            exp[col_name] = exp[col_name].apply(ser)

    with ec1:
        st.download_button(
            "📥 CSV",
            data=exp.to_csv(index=False),
            file_name="biz_scraper_export.csv",
            mime="text/csv",
            use_container_width=True,
        )
    with ec2:
        buf = io.BytesIO()
        with pd.ExcelWriter(buf, engine="openpyxl") as w:
            exp.to_excel(w, index=False, sheet_name="Businesses")
        st.download_button(
            "📥 Excel",
            data=buf.getvalue(),
            file_name="biz_scraper_export.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            use_container_width=True,
        )
