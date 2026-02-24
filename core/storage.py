"""
SQLite persistence layer.

Tables
------
businesses  – scraped & enriched business records (deduped by name + address)
jobs        – persistent search-job queue
request_log – every outgoing request for auditing
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime
from typing import Any, Dict, List, Optional


def _dict_factory(cursor: sqlite3.Cursor, row: tuple) -> dict:
    return {col[0]: row[i] for i, col in enumerate(cursor.description)}


class Storage:
    """Thread-safe SQLite wrapper (one connection per thread via TLS)."""

    def __init__(self, db_path: str):
        self.db_path = db_path
        self._local = threading.local()
        self._init_schema()

    # ------------------------------------------------------------------
    # Connection
    # ------------------------------------------------------------------

    @property
    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.db_path, check_same_thread=False)
            conn.row_factory = _dict_factory
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            self._local.conn = conn
        return conn

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS businesses (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                name           TEXT,
                address        TEXT,
                lat            REAL,
                lng            REAL,
                phone          TEXT,
                website_url    TEXT,
                website_live   INTEGER DEFAULT 0,
                emails         TEXT DEFAULT '[]',
                social_links   TEXT DEFAULT '{}',
                google_rating  REAL,
                review_count   INTEGER DEFAULT 0,
                business_types TEXT DEFAULT '[]',
                hours          TEXT DEFAULT '{}',
                price_level    TEXT,
                plus_code      TEXT,
                discovered_at  TEXT,
                enriched_at    TEXT,
                job_id         INTEGER,
                UNIQUE(name, address)
            );

            CREATE TABLE IF NOT EXISTS jobs (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                query          TEXT NOT NULL,
                location       TEXT NOT NULL,
                status         TEXT DEFAULT 'pending',
                scroll_iters   INTEGER DEFAULT 3,
                lat_center     REAL,
                lng_center     REAL,
                bbox           TEXT,
                created_at     TEXT,
                started_at     TEXT,
                completed_at   TEXT,
                results_count  INTEGER DEFAULT 0,
                error          TEXT
            );

            CREATE TABLE IF NOT EXISTS request_log (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp    TEXT NOT NULL,
                request_type TEXT,
                url          TEXT,
                status       TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_biz_name_addr
                ON businesses(name, address);
            CREATE INDEX IF NOT EXISTS idx_jobs_status
                ON jobs(status);
            CREATE INDEX IF NOT EXISTS idx_reqlog_ts
                ON request_log(timestamp);
            """
        )
        self._conn.commit()
        self._migrate()

    def _migrate(self) -> None:
        """Add columns that may be missing in older databases."""
        c = self._conn
        existing = {
            row["name"]
            for row in c.execute("PRAGMA table_info(jobs)").fetchall()
        }
        migrations = [
            ("lat_center", "REAL"),
            ("lng_center", "REAL"),
            ("bbox", "TEXT"),
        ]
        for col, typ in migrations:
            if col not in existing:
                c.execute(f"ALTER TABLE jobs ADD COLUMN {col} {typ}")
        c.commit()

    # ------------------------------------------------------------------
    # Businesses
    # ------------------------------------------------------------------

    def upsert_business(self, biz: Dict[str, Any]) -> int:
        """Insert or update by (name, address).  Returns rowid."""
        c = self._conn
        c.execute(
            """
            INSERT INTO businesses
                (name, address, lat, lng, phone, website_url,
                 google_rating, review_count, business_types, hours,
                 price_level, plus_code, discovered_at, job_id)
            VALUES
                (:name, :address, :lat, :lng, :phone, :website_url,
                 :google_rating, :review_count, :business_types, :hours,
                 :price_level, :plus_code, :discovered_at, :job_id)
            ON CONFLICT(name, address) DO UPDATE SET
                lat            = COALESCE(excluded.lat, businesses.lat),
                lng            = COALESCE(excluded.lng, businesses.lng),
                phone          = COALESCE(excluded.phone, businesses.phone),
                website_url    = COALESCE(excluded.website_url, businesses.website_url),
                google_rating  = COALESCE(excluded.google_rating, businesses.google_rating),
                review_count   = COALESCE(excluded.review_count, businesses.review_count),
                business_types = COALESCE(excluded.business_types, businesses.business_types),
                hours          = COALESCE(excluded.hours, businesses.hours),
                price_level    = COALESCE(excluded.price_level, businesses.price_level),
                plus_code      = COALESCE(excluded.plus_code, businesses.plus_code)
            """,
            {
                "name": biz.get("name"),
                "address": biz.get("address"),
                "lat": biz.get("lat"),
                "lng": biz.get("lng"),
                "phone": biz.get("phone"),
                "website_url": biz.get("website_url"),
                "google_rating": biz.get("google_rating"),
                "review_count": biz.get("review_count", 0),
                "business_types": json.dumps(biz.get("business_types", [])),
                "hours": json.dumps(biz.get("hours", {})),
                "price_level": biz.get("price_level"),
                "plus_code": biz.get("plus_code"),
                "discovered_at": datetime.utcnow().isoformat(),
                "job_id": biz.get("job_id"),
            },
        )
        c.commit()
        return c.execute("SELECT last_insert_rowid()").fetchone()["last_insert_rowid()"]

    def update_enrichment(
        self,
        biz_id: int,
        website_live: bool,
        emails: List[str],
        social_links: Dict[str, str],
    ) -> None:
        self._conn.execute(
            """
            UPDATE businesses SET
                website_live = ?,
                emails       = ?,
                social_links = ?,
                enriched_at  = ?
            WHERE id = ?
            """,
            (
                int(website_live),
                json.dumps(emails),
                json.dumps(social_links),
                datetime.utcnow().isoformat(),
                biz_id,
            ),
        )
        self._conn.commit()

    def get_all_businesses(self) -> List[Dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM businesses ORDER BY discovered_at DESC"
        ).fetchall()
        return [self._deserialise_biz(r) for r in rows]

    def get_unenriched_businesses(self) -> List[Dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM businesses "
            "WHERE enriched_at IS NULL AND website_url IS NOT NULL AND website_url != ''"
        ).fetchall()
        return [self._deserialise_biz(r) for r in rows]

    def count_businesses(self) -> int:
        return self._conn.execute(
            "SELECT COUNT(*) AS cnt FROM businesses"
        ).fetchone()["cnt"]

    @staticmethod
    def _deserialise_biz(r: dict) -> dict:
        for key in ("emails", "business_types"):
            r[key] = json.loads(r[key]) if r.get(key) else []
        for key in ("social_links", "hours"):
            r[key] = json.loads(r[key]) if r.get(key) else {}
        return r

    # ------------------------------------------------------------------
    # Job queue
    # ------------------------------------------------------------------

    def create_job(
        self,
        query: str,
        location: str,
        scroll_iters: int = 3,
        bbox: Optional[Dict[str, float]] = None,
    ) -> int:
        """Create a search job.

        Parameters
        ----------
        bbox : optional dict with keys south, west, north, east (lat/lng).
               When provided, the job targets a map-drawn area instead of
               a text location.
        """
        lat_center = lng_center = None
        bbox_json = None
        if bbox:
            lat_center = (bbox["south"] + bbox["north"]) / 2
            lng_center = (bbox["west"] + bbox["east"]) / 2
            bbox_json = json.dumps(bbox)
            # Auto-generate a readable location label
            if not location or location == "📍 Map Area":
                location = f"📍 {lat_center:.4f}, {lng_center:.4f}"

        c = self._conn
        c.execute(
            "INSERT INTO jobs "
            "(query, location, scroll_iters, lat_center, lng_center, bbox, status, created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (
                query, location, scroll_iters,
                lat_center, lng_center, bbox_json,
                "pending", datetime.utcnow().isoformat(),
            ),
        )
        c.commit()
        return c.execute("SELECT last_insert_rowid()").fetchone()["last_insert_rowid()"]

    def get_pending_jobs(self) -> List[Dict[str, Any]]:
        return self._conn.execute(
            "SELECT * FROM jobs WHERE status = 'pending' ORDER BY created_at"
        ).fetchall()

    def get_all_jobs(self) -> List[Dict[str, Any]]:
        return self._conn.execute(
            "SELECT * FROM jobs ORDER BY created_at DESC"
        ).fetchall()

    def update_job_status(
        self,
        job_id: int,
        status: str,
        error: Optional[str] = None,
        results_count: Optional[int] = None,
    ) -> None:
        now = datetime.utcnow().isoformat()
        sets = ["status = ?"]
        vals: list = [status]

        if status == "running":
            sets.append("started_at = ?")
            vals.append(now)
        elif status in ("complete", "failed", "paused"):
            sets.append("completed_at = ?")
            vals.append(now)

        if error is not None:
            sets.append("error = ?")
            vals.append(error)
        if results_count is not None:
            sets.append("results_count = ?")
            vals.append(results_count)

        vals.append(job_id)
        self._conn.execute(
            f"UPDATE jobs SET {', '.join(sets)} WHERE id = ?", vals
        )
        self._conn.commit()

    def delete_job(self, job_id: int) -> None:
        self._conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
        self._conn.commit()

    # ------------------------------------------------------------------
    # Request log
    # ------------------------------------------------------------------

    def log_request(
        self, request_type: str, url: str, status: Any
    ) -> None:
        self._conn.execute(
            "INSERT INTO request_log (timestamp, request_type, url, status) "
            "VALUES (?,?,?,?)",
            (datetime.utcnow().isoformat(), request_type, url, str(status)),
        )
        self._conn.commit()

    def count_requests_since(
        self, since_date: str, request_type: Optional[str] = None
    ) -> int:
        if request_type:
            row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM request_log "
                "WHERE timestamp >= ? AND request_type = ?",
                (since_date, request_type),
            ).fetchone()
        else:
            row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM request_log WHERE timestamp >= ?",
                (since_date,),
            ).fetchone()
        return row["cnt"] if row else 0
