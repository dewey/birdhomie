"""Flask web application for birdhomie."""

import logging
import shutil
from datetime import datetime
from io import BytesIO
from pathlib import Path

from flask import (
    Flask,
    Response,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    send_from_directory,
    url_for,
)
from flask_babel import Babel, _
from markupsafe import Markup
from PIL import Image

from . import database as db
from .config import Config
from .constants import DATA_DIR, DEFAULT_LANGUAGE, SUPPORTED_LANGUAGES


# Setup logging
def setup_logging():
    """Configure structured logging for the application.

    Logs to stdout only (12-factor app pattern for containers).
    Docker/container runtimes handle log collection and rotation.
    """
    import sys

    # Create handler with explicit flush on each record
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(
        logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")
    )
    # Flush after each log message for immediate output in containers
    handler.flush = lambda: sys.stdout.flush()

    logging.basicConfig(
        level=logging.INFO,
        handlers=[handler],
        force=True,  # Override any existing config
    )


setup_logging()
logger = logging.getLogger(__name__)

# Initialize Flask app
app = Flask(__name__)

# Load configuration
try:
    config = Config.from_env()
    app.config["SECRET_KEY"] = config.secret_key
    app.config["DEBUG"] = config.flask_debug
except ValueError as e:
    logger.error("config_validation_failed", extra={"error": str(e)})
    raise

# Initialize Babel for i18n
babel = Babel(app)


def get_locale():
    """Return the current language with fallback."""
    # Check cookie
    lang = request.cookies.get("lang")
    if lang in SUPPORTED_LANGUAGES:
        return lang

    # Check Accept-Language header
    lang = request.accept_languages.best_match(SUPPORTED_LANGUAGES.keys())
    if lang:
        return lang

    # Default
    return DEFAULT_LANGUAGE


babel.init_app(app, locale_selector=get_locale)


@app.template_filter("format_datetime")
def format_datetime_filter(dt, format_type="full", show_tooltip=True):
    """
    Format datetime based on locale and format type.

    Args:
        dt: Datetime object or ISO string
        format_type: 'date', 'time', 'datetime', or 'full'
        show_tooltip: If True, wrap in span with title attribute showing full timestamp

    Returns:
        Formatted datetime string or HTML with tooltip
    """
    if not dt:
        return "N/A"

    if isinstance(dt, str):
        dt = datetime.fromisoformat(dt)

    # Convert UTC datetime to local time for display
    if dt.tzinfo is not None:
        dt = dt.astimezone().replace(tzinfo=None)

    locale = g.get("locale", "en")

    # Generate full timestamp for tooltip
    if locale == "de":
        full_timestamp = dt.strftime("%-d. %B %Y, %H:%M:%S")
    else:
        full_timestamp = dt.strftime("%B %-d, %Y, %-I:%M:%S %p")

    # Format display text
    if format_type == "date":
        # Short date: Jan 7, 2026 (en) or 7. Jan. 2026 (de)
        if locale == "de":
            display = dt.strftime("%-d. %b. %Y")
        else:
            display = dt.strftime("%b %-d, %Y")

    elif format_type == "time":
        # Time only
        if locale == "de":
            display = dt.strftime("%H:%M")  # 24h format
        else:
            display = dt.strftime("%-I:%M %p")  # 12h format with am/pm

    elif format_type == "datetime":
        # Full datetime
        if locale == "de":
            display = dt.strftime("%-d. %b. %Y, %H:%M")
        else:
            display = dt.strftime("%b %-d, %Y, %-I:%M %p")

    else:  # 'full' with seconds
        if locale == "de":
            display = dt.strftime("%-d. %b. %Y, %H:%M:%S")
        else:
            display = dt.strftime("%b %-d, %Y, %-I:%M:%S %p")

    # Wrap with tooltip if requested
    if show_tooltip and format_type != "full":
        return Markup(
            f'<span title="{full_timestamp}" class="cursor-help">{display}</span>'
        )

    return display


@app.template_filter("format_time_ago")
def format_time_ago_filter(dt):
    """
    Format datetime as relative time with tooltip showing full timestamp.
    Always includes hover tooltip with full timestamp.

    Returns:
        HTML string with relative time and tooltip
    """
    if not dt:
        return "N/A"

    if isinstance(dt, str):
        dt = datetime.fromisoformat(dt)

    # Convert UTC datetime to local time for display and comparison
    if dt.tzinfo is not None:
        # Convert to local time, then make naive for comparison with datetime.now()
        dt = dt.astimezone().replace(tzinfo=None)

    now = datetime.now()
    diff = now - dt

    locale = g.get("locale", "en")

    # Generate full timestamp for tooltip
    if locale == "de":
        full_timestamp = dt.strftime("%-d. %B %Y, %H:%M:%S")
    else:
        full_timestamp = dt.strftime("%B %-d, %Y, %-I:%M:%S %p")

    # Generate relative time display
    if diff.days > 0:
        if diff.days == 1:
            display = "gestern" if locale == "de" else "yesterday"
        elif diff.days < 7:
            if locale == "de":
                display = f"vor {diff.days} Tagen"
            else:
                display = f"{diff.days} days ago"
        elif diff.days < 30:
            weeks = diff.days // 7
            if locale == "de":
                display = f"vor {weeks} {'Woche' if weeks == 1 else 'Wochen'}"
            else:
                display = f"{weeks} {'week' if weeks == 1 else 'weeks'} ago"
        else:
            months = diff.days // 30
            if locale == "de":
                display = f"vor {months} {'Monat' if months == 1 else 'Monaten'}"
            else:
                display = f"{months} {'month' if months == 1 else 'months'} ago"
    else:
        hours = diff.seconds // 3600
        if hours > 0:
            if locale == "de":
                display = f"vor {hours} {'Stunde' if hours == 1 else 'Stunden'}"
            else:
                display = f"{hours} {'hour' if hours == 1 else 'hours'} ago"
        else:
            minutes = diff.seconds // 60
            if minutes > 0:
                if locale == "de":
                    display = f"vor {minutes} {'Minute' if minutes == 1 else 'Minuten'}"
                else:
                    display = f"{minutes} {'minute' if minutes == 1 else 'minutes'} ago"
            else:
                display = "gerade eben" if locale == "de" else "just now"

    # Always return with tooltip
    return Markup(
        f'<span title="{full_timestamp}" class="cursor-help">{display}</span>'
    )


@app.template_filter("data_path")
def data_path_filter(path):
    """
    Convert an image path to a URL-safe relative path for /data/ route.

    Handles both:
    - Old absolute paths: /app/data/species_images/123_1.jpg or /Users/.../data/species_images/123_1.jpg
    - New relative paths: species_images/123_1.jpg
    """
    if not path:
        return ""

    path = str(path)

    # Handle absolute paths - extract everything after 'data/'
    if "/data/" in path:
        path = path.split("/data/", 1)[-1]

    # Remove any leading slashes
    return path.lstrip("/")


def build_external_url(
    source: str, identifier: str, language_code: str | None = None
) -> str:
    """Build full URL from source and identifier."""
    if source == "wikipedia":
        return identifier  # Already full URL

    url_templates = {
        "inaturalist": "https://www.inaturalist.org/taxa/{id}",
        "wikidata": "https://www.wikidata.org/wiki/{id}",
        "ebird": "https://ebird.org/species/{id}",
    }
    return url_templates.get(source, identifier).format(id=identifier)


def get_source_icon(source: str) -> str:
    """Get Bootstrap Icon class for source."""
    icons = {
        "inaturalist": "bi-binoculars-fill",
        "wikipedia": "bi-wikipedia",
        "wikidata": "bi-database",
        "ebird": "bi-egg",
    }
    return icons.get(source, "bi-link-45deg")


def get_source_label(source: str, language_code: str | None = None) -> str:
    """Get localized display label with language code for multi-language resources."""
    labels = {
        "inaturalist": _("iNaturalist"),
        "wikipedia": _("Wikipedia"),
        "wikidata": _("Wikidata"),
        "ebird": _("eBird"),
    }

    label = labels.get(source, source.title())

    # Append language code if present
    if language_code:
        label = f"{label} ({language_code.upper()})"

    return label


def get_source_description(source: str) -> str:
    """Get localized description for source."""
    descriptions = {
        "inaturalist": _("Species taxonomy and observations"),
        "wikipedia": _("Encyclopedia article"),
        "wikidata": _("Structured data"),
        "ebird": _("Sightings and range maps"),
    }
    return descriptions.get(source, "")


# Register external identifier helpers as template globals
app.jinja_env.globals["build_external_url"] = build_external_url
app.jinja_env.globals["get_source_icon"] = get_source_icon
app.jinja_env.globals["get_source_label"] = get_source_label
app.jinja_env.globals["get_source_description"] = get_source_description


@app.before_request
def before_request():
    """Set up request context."""
    g.locale = get_locale()


@app.route("/")
def dashboard():
    """Main dashboard."""
    period = request.args.get("period", "month")
    page = request.args.get("page", 1, type=int)
    per_page = 9  # 3 rows × 3 columns on large screens

    # Calculate date range
    if period == "week":
        date_filter = "DATE('now', '-7 days')"
    elif period == "month":
        date_filter = "DATE('now', '-30 days')"
    else:  # today
        date_filter = "DATE('now', '-1 day')"

    with db.get_connection() as conn:
        # Get total species count for pagination
        total = conn.execute(f"""
            SELECT COUNT(DISTINCT t.taxon_id) as count
            FROM visits v
            JOIN files f ON v.file_id = f.id
            JOIN inaturalist_taxa t ON COALESCE(v.override_taxon_id, v.inaturalist_taxon_id) = t.taxon_id
            WHERE f.event_start >= {date_filter}
                AND v.deleted_at IS NULL
        """).fetchone()["count"]

        total_pages = (total + per_page - 1) // per_page if total > 0 else 1
        page = max(1, min(page, total_pages))
        offset = (page - 1) * per_page

        species = conn.execute(
            f"""
            SELECT
                t.taxon_id,
                t.scientific_name,
                COALESCE(t.common_name_{g.locale}, t.scientific_name) as name,
                COUNT(DISTINCT v.id) as visit_count,
                si.local_path as image_path,
                si.attribution
            FROM visits v
            JOIN files f ON v.file_id = f.id
            JOIN inaturalist_taxa t ON COALESCE(v.override_taxon_id, v.inaturalist_taxon_id) = t.taxon_id
            LEFT JOIN species_images si ON t.taxon_id = si.taxon_id AND si.is_default = 1
            WHERE f.event_start >= {date_filter}
                AND v.deleted_at IS NULL
            GROUP BY t.taxon_id
            ORDER BY visit_count DESC
            LIMIT ? OFFSET ?
        """,
            (per_page, offset),
        ).fetchall()

        stats = conn.execute(f"""
            SELECT
                COUNT(DISTINCT v.id) as total_visits,
                COUNT(DISTINCT t.taxon_id) as unique_species,
                COUNT(DISTINCT d.id) as total_detections
            FROM visits v
            JOIN files f ON v.file_id = f.id
            JOIN inaturalist_taxa t ON COALESCE(v.override_taxon_id, v.inaturalist_taxon_id) = t.taxon_id
            LEFT JOIN detections d ON v.id = d.visit_id
            WHERE f.event_start >= {date_filter}
                AND v.deleted_at IS NULL
        """).fetchone()

        most_active_hour_row = conn.execute(f"""
            SELECT CAST(strftime('%H', f.event_start) AS INTEGER) as hour
            FROM visits v
            JOIN files f ON v.file_id = f.id
            WHERE f.event_start >= {date_filter}
                AND v.deleted_at IS NULL
            GROUP BY hour
            ORDER BY COUNT(*) DESC
            LIMIT 1
        """).fetchone()

        most_popular_day_row = conn.execute(f"""
            SELECT CAST(strftime('%w', f.event_start) AS INTEGER) as day_of_week
            FROM visits v
            JOIN files f ON v.file_id = f.id
            WHERE f.event_start >= {date_filter}
                AND v.deleted_at IS NULL
            GROUP BY day_of_week
            ORDER BY COUNT(*) DESC
            LIMIT 1
        """).fetchone()

        stats = dict(stats) if stats else {}
        stats["most_active_hour"] = (
            most_active_hour_row["hour"] if most_active_hour_row else None
        )

        day_names = {
            0: _("Sunday"),
            1: _("Monday"),
            2: _("Tuesday"),
            3: _("Wednesday"),
            4: _("Thursday"),
            5: _("Friday"),
            6: _("Saturday"),
        }
        stats["most_popular_day"] = (
            most_popular_day_row["day_of_week"] if most_popular_day_row else None
        )
        stats["most_popular_day_name"] = (
            day_names.get(stats["most_popular_day"], _("N/A"))
            if stats["most_popular_day"] is not None
            else _("N/A")
        )

        # Calculate longest visiting streaks for all species
        streak_data = conn.execute(f"""
            WITH visit_dates AS (
                SELECT DISTINCT
                    COALESCE(v.override_taxon_id, v.inaturalist_taxon_id) as taxon_id,
                    DATE(f.event_start) as visit_date
                FROM visits v
                JOIN files f ON v.file_id = f.id
                WHERE f.event_start >= {date_filter}
                    AND v.deleted_at IS NULL
            ),
            dates_with_prev AS (
                SELECT
                    taxon_id,
                    visit_date,
                    LAG(visit_date) OVER (PARTITION BY taxon_id ORDER BY visit_date) as prev_date,
                    julianday(visit_date) - julianday(LAG(visit_date) OVER (PARTITION BY taxon_id ORDER BY visit_date)) as days_diff
                FROM visit_dates
            ),
            streak_groups AS (
                SELECT
                    taxon_id,
                    visit_date,
                    SUM(CASE WHEN days_diff = 1 OR days_diff IS NULL THEN 0 ELSE 1 END)
                        OVER (PARTITION BY taxon_id ORDER BY visit_date) as streak_group
                FROM dates_with_prev
            ),
            streak_lengths AS (
                SELECT
                    taxon_id,
                    streak_group,
                    COUNT(*) as streak_days
                FROM streak_groups
                GROUP BY taxon_id, streak_group
            ),
            max_streaks AS (
                SELECT
                    taxon_id,
                    MAX(streak_days) as longest_streak
                FROM streak_lengths
                GROUP BY taxon_id
            )
            SELECT
                t.taxon_id,
                COALESCE(t.common_name_{g.locale}, t.scientific_name) as species_name,
                ms.longest_streak
            FROM max_streaks ms
            JOIN inaturalist_taxa t ON ms.taxon_id = t.taxon_id
            ORDER BY ms.longest_streak DESC, species_name ASC
            LIMIT 5
        """).fetchall()

    return render_template(
        "dashboard.html",
        species=species,
        period=period,
        stats=stats,
        streak_data=streak_data,
        page=page,
        total_pages=total_pages,
    )


@app.route("/api/stats/hourly-activity")
def hourly_activity():
    """Get hourly activity data for chart."""
    period = request.args.get("period", "month")

    if period == "week":
        date_filter = "DATE('now', '-7 days')"
    elif period == "month":
        date_filter = "DATE('now', '-30 days')"
    else:
        date_filter = "DATE('now', '-1 day')"

    with db.get_connection() as conn:
        hourly_data = conn.execute(f"""
            SELECT
                CAST(strftime('%H', f.event_start) AS INTEGER) as hour,
                COUNT(DISTINCT v.id) as visit_count
            FROM visits v
            JOIN files f ON v.file_id = f.id
            WHERE f.event_start >= {date_filter}
                AND v.deleted_at IS NULL
            GROUP BY hour
            ORDER BY hour
        """).fetchall()

    hours = list(range(24))
    visit_counts = [0] * 24
    for row in hourly_data:
        visit_counts[row["hour"]] = row["visit_count"]

    return jsonify({"labels": hours, "data": visit_counts})


@app.route("/species")
def species_list():
    """List all species with pagination."""
    page = request.args.get("page", 1, type=int)
    per_page = 10

    with db.get_connection() as conn:
        # Get total count for pagination
        total = conn.execute("""
            SELECT COUNT(*) as count FROM (
                SELECT t.taxon_id
                FROM inaturalist_taxa t
                LEFT JOIN visits v ON t.taxon_id IN (v.inaturalist_taxon_id, v.override_taxon_id) AND v.deleted_at IS NULL
                GROUP BY t.taxon_id
                HAVING COUNT(DISTINCT v.id) > 0
            )
        """).fetchone()["count"]

        total_pages = (total + per_page - 1) // per_page if total > 0 else 1

        # Ensure page is within bounds
        page = max(1, min(page, total_pages))
        offset = (page - 1) * per_page

        species = conn.execute(
            f"""
            SELECT
                t.taxon_id,
                t.scientific_name,
                COALESCE(t.common_name_{g.locale}, t.scientific_name) as name,
                COUNT(DISTINCT v.id) as visit_count,
                MAX(f.event_start) as last_seen,
                si.local_path as image_path
            FROM inaturalist_taxa t
            LEFT JOIN visits v ON t.taxon_id IN (v.inaturalist_taxon_id, v.override_taxon_id) AND v.deleted_at IS NULL
            LEFT JOIN files f ON v.file_id = f.id
            LEFT JOIN species_images si ON t.taxon_id = si.taxon_id AND si.is_default = 1
            GROUP BY t.taxon_id
            HAVING visit_count > 0
            ORDER BY visit_count DESC
            LIMIT ? OFFSET ?
        """,
            (per_page, offset),
        ).fetchall()

    return render_template(
        "species_list.html",
        species=species,
        page=page,
        total_pages=total_pages,
    )


@app.route("/species/<int:taxon_id>")
def species_detail(taxon_id):
    """Species detail page."""
    with db.get_connection() as conn:
        # Get species info with wikidata_qid from external_identifiers
        species = conn.execute(
            """
            SELECT
                t.*,
                si.local_path as image_path,
                si.attribution,
                ei_wikidata.identifier as wikidata_qid,
                wp.extract as wikipedia_excerpt,
                wp.url as wikipedia_url,
                COUNT(DISTINCT v.id) as total_visits,
                MIN(f.event_start) as first_seen,
                MAX(f.event_start) as last_seen
            FROM inaturalist_taxa t
            LEFT JOIN species_images si ON t.taxon_id = si.taxon_id AND si.is_default = 1
            LEFT JOIN external_identifiers ei_wikidata ON t.taxon_id = ei_wikidata.taxon_id
                AND ei_wikidata.source = 'wikidata'
            LEFT JOIN wikipedia_pages wp ON ei_wikidata.identifier = wp.wikidata_qid
                AND wp.language_code = ?
            LEFT JOIN visits v ON t.taxon_id IN (v.inaturalist_taxon_id, v.override_taxon_id) AND v.deleted_at IS NULL
            LEFT JOIN files f ON v.file_id = f.id
            WHERE t.taxon_id = ?
            GROUP BY t.taxon_id
        """,
            (g.locale, taxon_id),
        ).fetchone()

        if not species:
            return "Species not found", 404

        # Fetch all external identifiers (iNaturalist, Wikipedia, Wikidata, eBird)
        external_identifiers = conn.execute(
            """
            SELECT source, identifier, language_code
            FROM external_identifiers
            WHERE taxon_id = ?
            ORDER BY
                CASE source
                    WHEN 'inaturalist' THEN 1
                    WHEN 'wikipedia' THEN 2
                    WHEN 'wikidata' THEN 3
                    WHEN 'ebird' THEN 4
                    ELSE 5
                END,
                language_code  -- Secondary sort for multiple language versions (NULL first)
        """,
            (taxon_id,),
        ).fetchall()

        # Get recent visits
        visits = conn.execute(
            """
            SELECT
                v.id,
                v.species_confidence,
                v.detection_count,
                v.cover_detection_id,
                f.event_start,
                d.crop_path as best_crop
            FROM visits v
            JOIN files f ON v.file_id = f.id
            LEFT JOIN detections d ON d.id = v.cover_detection_id
            WHERE COALESCE(v.override_taxon_id, v.inaturalist_taxon_id) = ?
                AND v.deleted_at IS NULL
            ORDER BY f.event_start DESC
            LIMIT 20
        """,
            (taxon_id,),
        ).fetchall()

        recent_crops = conn.execute(
            """
            SELECT
                d.id as detection_id,
                d.crop_path,
                d.detection_confidence,
                d.annotation_source,
                COALESCE(d.reviewed_at, d.annotated_at) as cache_key,
                v.id as visit_id,
                v.species_confidence,
                f.event_start
            FROM detections d
            JOIN visits v ON d.visit_id = v.id
            JOIN files f ON v.file_id = f.id
            WHERE COALESCE(v.override_taxon_id, v.inaturalist_taxon_id) = ?
                AND v.deleted_at IS NULL
                AND d.id = v.cover_detection_id
                AND d.crop_path IS NOT NULL
                AND (d.annotation_source IS NULL OR d.annotation_source != 'no_face')
            ORDER BY f.event_start DESC
            LIMIT 5
        """,
            (taxon_id,),
        ).fetchall()

        return render_template(
            "species_detail.html",
            species=species,
            visits=visits,
            recent_crops=recent_crops,
            external_identifiers=external_identifiers,
        )


def parse_external_identifier(source: str, input_value: str) -> str:
    """Parse identifier from URL or return as-is if already an identifier.

    Args:
        source: The external source type
        input_value: URL or identifier string from user input

    Returns:
        Parsed identifier or None if invalid
    """
    import re
    from urllib.parse import urlparse

    # If it doesn't look like a URL, return as-is (assume it's already an identifier)
    if not input_value.startswith(("http://", "https://")):
        return input_value

    # Parse URL patterns for each source
    try:
        parsed = urlparse(input_value)

        if source == "ebird":
            # https://ebird.org/species/gretit1 -> gretit1
            match = re.search(r"/species/([a-z0-9]+)", parsed.path)
            if match:
                return match.group(1)

        elif source == "wikipedia":
            # Return full URL for Wikipedia
            return input_value

        elif source == "wikidata":
            # https://www.wikidata.org/wiki/Q25394 -> Q25394
            match = re.search(r"/wiki/(Q\d+)", parsed.path)
            if match:
                return match.group(1)

        elif source == "inaturalist":
            # https://www.inaturalist.org/taxa/13094 -> 13094
            match = re.search(r"/taxa/(\d+)", parsed.path)
            if match:
                return match.group(1)

        # If we couldn't parse it, return None
        return None

    except Exception:
        return None


@app.route("/species/<int:taxon_id>/add-identifier", methods=["POST"])
def add_external_identifier(taxon_id):
    """Add an external identifier to a species."""
    source = request.form.get("source")
    identifier_input = request.form.get("identifier", "").strip()
    language_code = request.form.get("language_code") or None  # Use None instead of ''

    if not source or not identifier_input:
        flash(_("Source and identifier are required"), "error")
        return redirect(url_for("species_detail", taxon_id=taxon_id))

    # Parse identifier from URL if needed
    identifier = parse_external_identifier(source, identifier_input)

    if not identifier:
        flash(_("Invalid URL or identifier format"), "error")
        return redirect(url_for("species_detail", taxon_id=taxon_id))

    # Validate source
    valid_sources = ["inaturalist", "wikipedia", "wikidata", "ebird"]
    if source not in valid_sources:
        flash(_("Invalid source"), "error")
        return redirect(url_for("species_detail", taxon_id=taxon_id))

    # For Wikipedia, language_code is required
    if source == "wikipedia" and not language_code:
        flash(_("Language is required for Wikipedia"), "error")
        return redirect(url_for("species_detail", taxon_id=taxon_id))

    try:
        with db.get_connection() as conn:
            # Verify taxon exists
            taxon = conn.execute(
                "SELECT taxon_id FROM inaturalist_taxa WHERE taxon_id = ?", (taxon_id,)
            ).fetchone()

            if not taxon:
                flash(_("Species not found"), "error")
                return redirect(url_for("species_detail", taxon_id=taxon_id))

            # Insert or update external identifier
            # Use INSERT OR REPLACE pattern for upsert with partial unique indexes
            # First try to delete any existing matching row, then insert
            if language_code is None:
                conn.execute(
                    "DELETE FROM external_identifiers WHERE taxon_id = ? AND source = ? AND language_code IS NULL",
                    (taxon_id, source),
                )
            else:
                conn.execute(
                    "DELETE FROM external_identifiers WHERE taxon_id = ? AND source = ? AND language_code = ?",
                    (taxon_id, source, language_code),
                )
            conn.execute(
                """
                INSERT INTO external_identifiers (taxon_id, source, identifier, language_code, fetched_at)
                VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
            """,
                (taxon_id, source, identifier, language_code),
            )

        logger.info(
            "external_identifier_added",
            extra={
                "taxon_id": taxon_id,
                "source": source,
                "identifier": identifier,
                "language_code": language_code,
            },
        )

        flash(_("External resource added successfully"), "success")

    except Exception as e:
        logger.error(
            "external_identifier_add_failed",
            extra={
                "taxon_id": taxon_id,
                "source": source,
                "error": str(e),
            },
        )
        flash(_("Failed to add external resource"), "error")

    return redirect(url_for("species_detail", taxon_id=taxon_id))


@app.route("/species/<int:taxon_id>/delete-identifier", methods=["POST"])
def delete_external_identifier(taxon_id):
    """Delete an external identifier from a species."""
    source = request.form.get("source")
    language_code = request.form.get("language_code")

    # Convert empty string to None for database query
    if language_code == "":
        language_code = None

    if not source:
        flash(_("Source is required"), "error")
        return redirect(url_for("species_detail", taxon_id=taxon_id))

    # Prevent deletion of iNaturalist identifier (it's the primary link)
    if source == "inaturalist":
        flash(_("Cannot delete iNaturalist identifier"), "error")
        return redirect(url_for("species_detail", taxon_id=taxon_id))

    try:
        with db.get_connection() as conn:
            # Delete the identifier
            result = conn.execute(
                """
                DELETE FROM external_identifiers
                WHERE taxon_id = ? AND source = ? AND language_code IS ?
            """,
                (taxon_id, source, language_code),
            )

            if result.rowcount == 0:
                flash(_("External resource not found"), "error")
            else:
                logger.info(
                    "external_identifier_deleted",
                    extra={
                        "taxon_id": taxon_id,
                        "source": source,
                        "language_code": language_code,
                    },
                )
                flash(_("External resource deleted successfully"), "success")

    except Exception as e:
        logger.error(
            "external_identifier_delete_failed",
            extra={
                "taxon_id": taxon_id,
                "source": source,
                "error": str(e),
            },
        )
        flash(_("Failed to delete external resource"), "error")

    return redirect(url_for("species_detail", taxon_id=taxon_id))


@app.route("/visits/<int:visit_id>")
def visit_detail(visit_id):
    """Visit detail page with video player and detection crops."""
    with db.get_connection() as conn:
        # Get visit info with file and species data
        visit = conn.execute(
            f"""
            SELECT
                v.*,
                t.taxon_id,
                t.scientific_name,
                COALESCE(t.common_name_{g.locale}, t.scientific_name) as species_name,
                t.common_name_en,
                t.common_name_de,
                f.id as file_id,
                f.file_path,
                f.event_start,
                f.duration_seconds,
                f.status as file_status
            FROM visits v
            JOIN files f ON v.file_id = f.id
            JOIN inaturalist_taxa t ON COALESCE(v.override_taxon_id, v.inaturalist_taxon_id) = t.taxon_id
            WHERE v.id = ?
        """,
            (visit_id,),
        ).fetchone()

        if not visit:
            return "Visit not found", 404

        # Check if visit is soft-deleted
        if visit["deleted_at"] is not None:
            flash(_("This visit has been deleted"), "warning")
            return redirect(url_for("dashboard"))

        # Get all detections for this visit
        detections = conn.execute(
            """
            SELECT
                id,
                frame_number,
                frame_timestamp,
                detection_confidence,
                detection_confidence_model,
                species_confidence,
                species_confidence_model,
                crop_path,
                bbox_x1, bbox_y1, bbox_x2, bbox_y2,
                annotation_source
            FROM detections
            WHERE visit_id = ?
            ORDER BY frame_number
        """,
            (visit_id,),
        ).fetchall()

        # Get all known species for correction dropdown
        all_species = conn.execute(f"""
            SELECT
                taxon_id,
                scientific_name,
                COALESCE(common_name_{g.locale}, scientific_name) as name
            FROM inaturalist_taxa
            ORDER BY name
        """).fetchall()

        # Determine if file is video or image
        file_path = visit["file_path"]
        is_video = file_path.lower().endswith((".mp4", ".avi", ".mov", ".mkv"))

        # Check video availability
        annotated_path = None
        video_available = False
        file_status = visit["file_status"]

        if is_video and file_status == "success":
            annotated_path = f"output/{visit['file_id']}/annotated.mp4"
            annotated_full_path = DATA_DIR / annotated_path
            video_available = annotated_full_path.exists()

        # Get sibling visits if this is a split segment
        sibling_visits = []
        parent_visit_id = (
            visit["parent_visit_id"] if "parent_visit_id" in visit.keys() else None
        )
        if parent_visit_id:
            sibling_visits = conn.execute(
                f"""
                SELECT
                    v.id,
                    v.segment_start_time,
                    v.segment_end_time,
                    COALESCE(t.common_name_{g.locale}, t.scientific_name) as species_name
                FROM visits v
                JOIN inaturalist_taxa t ON COALESCE(v.override_taxon_id, v.inaturalist_taxon_id) = t.taxon_id
                WHERE v.parent_visit_id = ?
                  AND v.deleted_at IS NULL
                ORDER BY v.segment_start_time
            """,
                (parent_visit_id,),
            ).fetchall()

    return render_template(
        "visit_detail.html",
        visit=visit,
        detections=detections,
        all_species=all_species,
        is_video=is_video,
        annotated_path=annotated_path,
        video_available=video_available,
        file_status=file_status,
        sibling_visits=sibling_visits,
    )


@app.route("/visits/<int:visit_id>/correct", methods=["POST"])
def correct_visit_species(visit_id):
    """Correct species identification for a visit."""
    from .inaturalist import get_or_create_taxon_by_id, parse_inaturalist_url

    new_taxon_id = request.form.get("taxon_id", type=int)
    inaturalist_url = request.form.get("inaturalist_url", "").strip()

    # Handle iNaturalist URL if provided
    if inaturalist_url:
        taxon_id_from_url = parse_inaturalist_url(inaturalist_url)

        if not taxon_id_from_url:
            flash(
                "Invalid iNaturalist URL. Please use format: https://www.inaturalist.org/taxa/12345",
                "error",
            )
            return redirect(url_for("visit_detail", visit_id=visit_id))

        # Fetch and create species if not exists
        new_taxon_id = get_or_create_taxon_by_id(taxon_id_from_url)

        if not new_taxon_id:
            flash(
                "Failed to fetch species from iNaturalist. Please try again.", "error"
            )
            return redirect(url_for("visit_detail", visit_id=visit_id))

        flash(
            f"Species fetched from iNaturalist (taxon_id: {new_taxon_id}) and visit updated!",
            "success",
        )
    elif not new_taxon_id:
        flash("Please select a species or provide an iNaturalist URL", "error")
        return redirect(url_for("visit_detail", visit_id=visit_id))

    # Update visit with override taxon
    with db.get_connection() as conn:
        conn.execute(
            """
            UPDATE visits
            SET override_taxon_id = ?,
                corrected_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """,
            (new_taxon_id, visit_id),
        )
        conn.commit()

    if not inaturalist_url:
        flash("Species corrected successfully", "success")

    return redirect(url_for("visit_detail", visit_id=visit_id))


@app.route("/files")
def files_list():
    """List all files with pagination and filtering."""
    page = request.args.get("page", 1, type=int)
    status_filter = request.args.get("status", "", type=str)
    per_page = 100

    with db.get_connection() as conn:
        # Get status counts for pie chart
        status_counts = conn.execute("""
            SELECT
                COALESCE(status, 'pending') as status,
                COUNT(*) as count
            FROM files
            GROUP BY status
        """).fetchall()

        status_dict = {}
        for row in status_counts:
            status_dict[row["status"]] = row["count"]

        # Build WHERE clause for filtering
        where_clause = ""
        count_params = []
        query_params = []
        if status_filter:
            where_clause = "WHERE status = ?"
            count_params = [status_filter]
            query_params = [status_filter]

        # Get total count for pagination
        total = conn.execute(
            f"SELECT COUNT(*) as count FROM files {where_clause}", tuple(count_params)
        ).fetchone()["count"]
        total_pages = (total + per_page - 1) // per_page if total > 0 else 1

        # Ensure page is within bounds
        page = max(1, min(page, total_pages))
        offset = (page - 1) * per_page

        query_params.extend([per_page, offset])
        files = conn.execute(
            f"""
            SELECT * FROM files
            {where_clause}
            ORDER BY event_start DESC
            LIMIT ? OFFSET ?
        """,
            tuple(query_params),
        ).fetchall()

    return render_template(
        "files_list.html",
        files=files,
        status_counts=status_dict,
        status_filter=status_filter,
        page=page,
        total_pages=total_pages,
    )


@app.route("/api/visits/<int:visit_id>/set-cover/<int:detection_id>", methods=["POST"])
def set_visit_cover(visit_id, detection_id):
    """Set a detection as the cover image for a visit."""
    with db.get_connection() as conn:
        detection = conn.execute(
            """
            SELECT id FROM detections
            WHERE id = ? AND visit_id = ?
        """,
            (detection_id, visit_id),
        ).fetchone()

        if not detection:
            return jsonify(
                {
                    "success": False,
                    "error": "Detection not found or does not belong to visit",
                }
            ), 404

        conn.execute(
            """
            UPDATE visits
            SET cover_detection_id = ?
            WHERE id = ?
        """,
            (detection_id, visit_id),
        )
        conn.commit()

    return jsonify({"success": True})


@app.route("/visits/<int:visit_id>/split")
def split_visit_page(visit_id):
    """Split visit editor page with video timeline."""
    with db.get_connection() as conn:
        # Get visit info with file and species data
        visit = conn.execute(
            f"""
            SELECT
                v.*,
                t.taxon_id,
                t.scientific_name,
                COALESCE(t.common_name_{g.locale}, t.scientific_name) as species_name,
                f.id as file_id,
                f.file_path,
                f.event_start,
                f.duration_seconds,
                f.status as file_status
            FROM visits v
            JOIN files f ON v.file_id = f.id
            JOIN inaturalist_taxa t ON COALESCE(v.override_taxon_id, v.inaturalist_taxon_id) = t.taxon_id
            WHERE v.id = ?
        """,
            (visit_id,),
        ).fetchone()

        if not visit:
            flash(_("Visit not found"), "error")
            return redirect(url_for("dashboard"))

        # Check if visit is soft-deleted
        if visit["deleted_at"] is not None:
            flash(_("This visit has been deleted"), "warning")
            return redirect(url_for("dashboard"))

        # Check if already split
        if visit["segment_start_time"] is not None:
            flash(_("This visit has already been split"), "warning")
            return redirect(url_for("visit_detail", visit_id=visit_id))

        # Check if file is a video
        file_path = visit["file_path"]
        is_video = file_path.lower().endswith((".mp4", ".avi", ".mov", ".mkv"))
        if not is_video:
            flash(_("Split is only supported for video files"), "error")
            return redirect(url_for("visit_detail", visit_id=visit_id))

        # Get all detections for this visit
        detections = conn.execute(
            """
            SELECT
                id,
                frame_number,
                frame_timestamp,
                detection_confidence,
                species_confidence,
                crop_path
            FROM detections
            WHERE visit_id = ?
            ORDER BY frame_timestamp
        """,
            (visit_id,),
        ).fetchall()

        # Get all known species for correction dropdown
        all_species = conn.execute(f"""
            SELECT
                taxon_id,
                scientific_name,
                COALESCE(common_name_{g.locale}, scientific_name) as name
            FROM inaturalist_taxa
            ORDER BY name
        """).fetchall()

        # Check video availability
        annotated_path = None
        video_available = False
        file_status = visit["file_status"]

        if file_status == "success":
            annotated_path = f"output/{visit['file_id']}/annotated.mp4"
            annotated_full_path = DATA_DIR / annotated_path
            video_available = annotated_full_path.exists()

        if not video_available:
            flash(_("Video not available for splitting"), "error")
            return redirect(url_for("visit_detail", visit_id=visit_id))

    return render_template(
        "split_visit.html",
        visit=visit,
        detections=detections,
        all_species=all_species,
        annotated_path=annotated_path,
    )


@app.route("/api/visits/<int:visit_id>/split-preview")
def split_preview(visit_id):
    """Get data needed for the split visit UI."""
    with db.get_connection() as conn:
        # Get visit info with file metadata
        visit = conn.execute(
            f"""
            SELECT
                v.id as visit_id,
                v.file_id,
                v.segment_start_time,
                v.segment_end_time,
                v.parent_visit_id,
                f.duration_seconds,
                f.file_path,
                f.status as file_status,
                t.taxon_id,
                t.scientific_name,
                COALESCE(t.common_name_{g.locale}, t.scientific_name) as species_name
            FROM visits v
            JOIN files f ON v.file_id = f.id
            JOIN inaturalist_taxa t ON COALESCE(v.override_taxon_id, v.inaturalist_taxon_id) = t.taxon_id
            WHERE v.id = ?
                AND v.deleted_at IS NULL
        """,
            (visit_id,),
        ).fetchone()

        if not visit:
            return jsonify({"error": "Visit not found or already deleted"}), 404

        # Check if this visit was already split (has segment times)
        if visit["segment_start_time"] is not None:
            return jsonify(
                {"error": "This visit has already been split and cannot be split again"}
            ), 400

        # Check if file is a video
        file_path = visit["file_path"]
        is_video = file_path.lower().endswith((".mp4", ".avi", ".mov", ".mkv"))
        if not is_video:
            return jsonify({"error": "Split is only supported for video files"}), 400

        # Get all detections for this visit with timestamps
        detections = conn.execute(
            """
            SELECT
                id,
                frame_number,
                frame_timestamp,
                detection_confidence,
                species_confidence,
                crop_path
            FROM detections
            WHERE visit_id = ?
            ORDER BY frame_timestamp
        """,
            (visit_id,),
        ).fetchall()

        # Get all known species for the dropdown
        all_species = conn.execute(f"""
            SELECT
                taxon_id,
                scientific_name,
                COALESCE(common_name_{g.locale}, scientific_name) as name
            FROM inaturalist_taxa
            ORDER BY name
        """).fetchall()

        # Build video URL
        video_url = None
        if visit["file_status"] == "success":
            annotated_path = f"output/{visit['file_id']}/annotated.mp4"
            annotated_full_path = DATA_DIR / annotated_path
            if annotated_full_path.exists():
                video_url = f"/data/{annotated_path}"

        return jsonify(
            {
                "visit_id": visit["visit_id"],
                "file_id": visit["file_id"],
                "duration_seconds": visit["duration_seconds"],
                "video_url": video_url,
                "detections": [
                    {
                        "id": d["id"],
                        "frame_number": d["frame_number"],
                        "frame_timestamp": d["frame_timestamp"],
                        "detection_confidence": d["detection_confidence"],
                        "species_confidence": d["species_confidence"],
                        "crop_path": d["crop_path"],
                    }
                    for d in detections
                ],
                "current_species": {
                    "taxon_id": visit["taxon_id"],
                    "name": visit["species_name"],
                    "scientific_name": visit["scientific_name"],
                },
                "all_species": [
                    {
                        "taxon_id": s["taxon_id"],
                        "name": s["name"],
                        "scientific_name": s["scientific_name"],
                    }
                    for s in all_species
                ],
            }
        )


@app.route("/api/visits/<int:visit_id>/split", methods=["POST"])
def split_visit(visit_id):
    """Split a visit into multiple visits based on time segments."""
    data = request.get_json()
    if not data or "segments" not in data:
        return jsonify({"error": "segments array is required"}), 400

    segments = data["segments"]

    # Validate we have at least 2 segments
    if len(segments) < 2:
        return jsonify({"error": "At least 2 segments are required for splitting"}), 400

    # Validate segment structure
    for i, seg in enumerate(segments):
        if "start_time" not in seg or "end_time" not in seg or "taxon_id" not in seg:
            return jsonify(
                {
                    "error": f"Segment {i} missing required fields (start_time, end_time, taxon_id)"
                }
            ), 400
        if seg["start_time"] >= seg["end_time"]:
            return jsonify(
                {"error": f"Segment {i} has invalid time range (start >= end)"}
            ), 400
        if seg["start_time"] < 0:
            return jsonify({"error": f"Segment {i} has negative start_time"}), 400

    # Check for overlapping segments
    sorted_segments = sorted(segments, key=lambda s: s["start_time"])
    for i in range(len(sorted_segments) - 1):
        if sorted_segments[i]["end_time"] > sorted_segments[i + 1]["start_time"]:
            return jsonify({"error": "Segments must not overlap"}), 400

    with db.get_connection() as conn:
        # Get original visit
        original = conn.execute(
            """
            SELECT
                v.*,
                f.duration_seconds
            FROM visits v
            JOIN files f ON v.file_id = f.id
            WHERE v.id = ?
                AND v.deleted_at IS NULL
        """,
            (visit_id,),
        ).fetchone()

        if not original:
            return jsonify({"error": "Visit not found or already deleted"}), 404

        # Check if already split
        if original["segment_start_time"] is not None:
            return jsonify({"error": "This visit has already been split"}), 400

        # Validate segment times against video duration
        duration = original["duration_seconds"]
        for seg in segments:
            if seg["end_time"] > duration:
                return jsonify(
                    {
                        "error": f"Segment end_time ({seg['end_time']}s) exceeds video duration ({duration}s)"
                    }
                ), 400

        # Get all detections for the original visit
        detections = conn.execute(
            """
            SELECT *
            FROM detections
            WHERE visit_id = ?
            ORDER BY frame_timestamp
        """,
            (visit_id,),
        ).fetchall()

        created_visits = []

        for segment in segments:
            start_time = segment["start_time"]
            end_time = segment["end_time"]
            taxon_id = segment["taxon_id"]

            # Find detections within this segment's time range
            segment_detections = [
                d for d in detections if start_time <= d["frame_timestamp"] <= end_time
            ]

            # Calculate metrics for the new visit
            if segment_detections:
                avg_species_confidence = sum(
                    d["species_confidence"] or 0 for d in segment_detections
                ) / len(segment_detections)
                detection_count = len(segment_detections)
            else:
                avg_species_confidence = 0
                detection_count = 0

            # Create the new visit
            cursor = conn.execute(
                """
                INSERT INTO visits (
                    file_id,
                    inaturalist_taxon_id,
                    override_taxon_id,
                    species_confidence,
                    species_confidence_model,
                    detection_count,
                    segment_start_time,
                    segment_end_time,
                    parent_visit_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
                (
                    original["file_id"],
                    taxon_id,
                    None,  # No override for new split visits
                    avg_species_confidence,
                    original["species_confidence_model"],
                    max(detection_count, 1),  # At least 1 to satisfy CHECK constraint
                    start_time,
                    end_time,
                    visit_id,
                ),
            )
            new_visit_id = cursor.lastrowid

            # Reassign detections to the new visit
            if segment_detections:
                detection_ids = [d["id"] for d in segment_detections]
                placeholders = ",".join("?" * len(detection_ids))
                conn.execute(
                    f"""
                    UPDATE detections
                    SET visit_id = ?
                    WHERE id IN ({placeholders})
                """,
                    [new_visit_id] + detection_ids,
                )

                # Set best and cover detection for new visit
                best_detection = max(
                    segment_detections, key=lambda d: d["detection_confidence"] or 0
                )
                conn.execute(
                    """
                    UPDATE visits
                    SET best_detection_id = ?,
                        cover_detection_id = ?
                    WHERE id = ?
                """,
                    (best_detection["id"], best_detection["id"], new_visit_id),
                )

            created_visits.append(
                {
                    "id": new_visit_id,
                    "taxon_id": taxon_id,
                    "segment_start_time": start_time,
                    "segment_end_time": end_time,
                    "detection_count": detection_count,
                }
            )

        # Soft-delete the original visit
        conn.execute(
            """
            UPDATE visits
            SET deleted_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """,
            (visit_id,),
        )

        conn.commit()

        logger.info(
            "visit_split",
            extra={
                "original_visit_id": visit_id,
                "created_visits": [v["id"] for v in created_visits],
                "segment_count": len(segments),
            },
        )

        return jsonify(
            {
                "success": True,
                "created_visits": created_visits,
                "original_visit_status": "archived",
            }
        )


@app.route("/files/<int:file_id>")
def file_detail(file_id):
    """File detail page showing all content from this file's output folder."""
    with db.get_connection() as conn:
        file = conn.execute(
            """
            SELECT
                id,
                file_path,
                event_start,
                duration_seconds,
                status,
                duplicate_of_file_id
            FROM files
            WHERE id = ?
        """,
            (file_id,),
        ).fetchone()

        if not file:
            return "File not found", 404

        visits = conn.execute(
            f"""
            SELECT
                v.id,
                v.species_confidence,
                v.detection_count,
                t.taxon_id,
                COALESCE(t.common_name_{g.locale}, t.scientific_name) as species_name,
                t.scientific_name
            FROM visits v
            JOIN inaturalist_taxa t ON COALESCE(v.override_taxon_id, v.inaturalist_taxon_id) = t.taxon_id
            WHERE v.file_id = ?
                AND v.deleted_at IS NULL
            ORDER BY v.species_confidence DESC
        """,
            (file_id,),
        ).fetchall()

        all_detections = conn.execute(
            """
            SELECT
                d.id as detection_id,
                d.crop_path,
                d.detection_confidence,
                d.frame_number,
                d.frame_timestamp,
                d.annotation_source,
                COALESCE(d.reviewed_at, d.annotated_at) as cache_key,
                v.id as visit_id,
                v.cover_detection_id as display_detection_id
            FROM detections d
            JOIN visits v ON d.visit_id = v.id
            WHERE v.file_id = ?
                AND v.deleted_at IS NULL
                AND d.crop_path IS NOT NULL
            ORDER BY d.frame_number ASC
        """,
            (file_id,),
        ).fetchall()

        total_detection_count = conn.execute(
            """
            SELECT COUNT(*) as cnt
            FROM detections d
            JOIN visits v ON d.visit_id = v.id
            WHERE v.file_id = ?
                AND v.deleted_at IS NULL
        """,
            (file_id,),
        ).fetchone()["cnt"]

        # Get available files for merge dropdown (excluding current file)
        available_files = conn.execute(
            """
            SELECT
                id,
                file_path,
                event_start,
                duration_seconds,
                status
            FROM files
            WHERE id != ?
            ORDER BY event_start DESC
            LIMIT 100
        """,
            (file_id,),
        ).fetchall()

        is_video = file["file_path"].lower().endswith((".mp4", ".avi", ".mov", ".mkv"))

        # Check if the input file still exists on disk
        input_available = Path(file["file_path"]).exists()

        # Check video availability
        annotated_path = None
        video_available = False
        file_status = file["status"]

        if is_video and file_status == "success":
            annotated_path = f"output/{file_id}/annotated.mp4"
            annotated_full_path = DATA_DIR / annotated_path
            video_available = annotated_full_path.exists()

    return render_template(
        "file_detail.html",
        file=file,
        visits=visits,
        detections=all_detections,
        total_detection_count=total_detection_count,
        available_files=available_files,
        is_video=is_video,
        input_available=input_available,
        annotated_path=annotated_path,
        video_available=video_available,
        file_status=file_status,
    )


@app.route("/files/<int:file_id>/unignore", methods=["POST"])
def unignore_file(file_id):
    """Remove ignored status from a file and mark it for processing."""
    with db.get_connection() as conn:
        conn.execute(
            """
            UPDATE files
            SET status = 'pending',
                duplicate_of_file_id = NULL
            WHERE id = ?
        """,
            (file_id,),
        )

    return redirect(url_for("file_detail", file_id=file_id))


@app.route("/files/<int:file_id>/merge", methods=["POST"])
def merge_file(file_id):
    """Merge a file into another file.

    This marks the source file as ignored, soft-deletes its visits,
    and keeps the file on disk for potential re-processing.
    """
    target_id = request.form.get("target_id", type=int)

    if not target_id:
        flash(_("Target file ID is required"), "error")
        return redirect(url_for("file_detail", file_id=file_id))

    if target_id == file_id:
        flash(_("Cannot merge a file into itself"), "error")
        return redirect(url_for("file_detail", file_id=file_id))

    with db.get_connection() as conn:
        # Verify both files exist
        source = conn.execute("SELECT * FROM files WHERE id = ?", (file_id,)).fetchone()
        target = conn.execute(
            "SELECT * FROM files WHERE id = ?", (target_id,)
        ).fetchone()

        if not source or not target:
            flash(_("One or both files not found"), "error")
            return redirect(url_for("files_list"))

        # Mark source file as ignored
        conn.execute(
            """
            UPDATE files
            SET status = 'ignored',
                duplicate_of_file_id = ?
            WHERE id = ?
        """,
            (target_id, file_id),
        )

        # Soft delete all visits from the source file
        conn.execute(
            """
            UPDATE visits
            SET deleted_at = CURRENT_TIMESTAMP
            WHERE file_id = ? AND deleted_at IS NULL
        """,
            (file_id,),
        )

        logger.info(
            "file_merged",
            extra={"source_file_id": file_id, "target_file_id": target_id},
        )

        flash(_("File merged successfully"), "success")

    return redirect(url_for("file_detail", file_id=target_id))


@app.route("/files/<int:file_id>/reprocess", methods=["POST"])
def reprocess_file(file_id):
    """Reprocess a file by clearing existing data and triggering immediate processing.

    This will:
    1. Delete all visits and detections for this file
    2. Remove the output directory (crops, annotated video)
    3. Set the file status back to 'pending'
    4. Trigger file processor immediately to process this file

    The file will be processed immediately in the background.
    """
    with db.get_connection() as conn:
        # Verify file exists
        file = conn.execute(
            "SELECT id, file_path, status FROM files WHERE id = ?", (file_id,)
        ).fetchone()

        if not file:
            flash(_("File not found"), "error")
            return redirect(url_for("files_list"))

        # Check if the input file still exists on disk
        if not Path(file["file_path"]).exists():
            flash(
                _(
                    "Cannot reprocess: the input file has been deleted by the retention policy."
                ),
                "error",
            )
            return redirect(url_for("file_detail", file_id=file_id))

        # Delete detections (cascade from visits)
        conn.execute(
            """
            DELETE FROM detections
            WHERE visit_id IN (SELECT id FROM visits WHERE file_id = ?)
        """,
            (file_id,),
        )

        # Delete visits (including soft-deleted ones)
        conn.execute("DELETE FROM visits WHERE file_id = ?", (file_id,))

        # Reset file status to pending
        conn.execute(
            """
            UPDATE files
            SET status = 'pending',
                processed_at = NULL,
                error_message = NULL,
                duplicate_of_file_id = NULL
            WHERE id = ?
        """,
            (file_id,),
        )

    # Remove output directory if it exists
    output_dir = DATA_DIR / "output" / str(file_id)
    if output_dir.exists():
        try:
            shutil.rmtree(output_dir)
            logger.info(
                "output_directory_removed",
                extra={"file_id": file_id, "path": str(output_dir)},
            )
        except Exception as e:
            logger.error(
                "output_directory_removal_failed",
                extra={"file_id": file_id, "error": str(e)},
            )
            flash(_("Warning: Could not remove output directory"), "warning")

    logger.info(
        "file_marked_for_reprocessing",
        extra={"file_id": file_id, "previous_status": file["status"]},
    )

    # Trigger file processor immediately in background
    import threading

    from .scheduler import process_files_task

    def run_reprocess():
        try:
            process_files_task(config)
        except Exception as e:
            logger.error(
                "reprocess_task_failed",
                extra={"file_id": file_id, "error": str(e)},
            )

    thread = threading.Thread(target=run_reprocess, daemon=True)
    thread.start()

    flash(
        _("File marked for reprocessing and processing started."),
        "success",
    )
    return redirect(url_for("file_detail", file_id=file_id))


@app.route("/data/<path:filename>")
def serve_data(filename):
    """Serve files from data directory."""
    return send_from_directory(DATA_DIR, filename)


@app.route("/tasks")
def tasks_list():
    """List all task runs with pagination and filtering."""
    page = request.args.get("page", 1, type=int)
    status_filter = request.args.get("status", "", type=str)
    per_page = 100

    with db.get_connection() as conn:
        # Get status counts for pie chart
        status_counts = conn.execute("""
            SELECT
                status,
                COUNT(*) as count
            FROM task_runs
            GROUP BY status
        """).fetchall()

        status_dict = {}
        for row in status_counts:
            status_dict[row["status"]] = row["count"]

        # Build WHERE clause for filtering
        where_clause = ""
        count_params = []
        query_params = []
        if status_filter:
            where_clause = "WHERE status = ?"
            count_params = [status_filter]
            query_params = [status_filter]

        # Get total count for pagination
        total = conn.execute(
            f"SELECT COUNT(*) as count FROM task_runs {where_clause}",
            tuple(count_params),
        ).fetchone()["count"]
        total_pages = (total + per_page - 1) // per_page if total > 0 else 1

        # Ensure page is within bounds
        page = max(1, min(page, total_pages))
        offset = (page - 1) * per_page

        # Get all recent tasks, showing running tasks first
        # Format timestamps as ISO 8601 with 'Z' suffix to indicate UTC
        query_params.extend([per_page, offset])
        tasks = conn.execute(
            f"""
            SELECT
                id,
                task_type,
                status,
                started_at || 'Z' as started_at,
                CASE WHEN completed_at IS NOT NULL THEN completed_at || 'Z' ELSE NULL END as completed_at,
                duration_seconds,
                items_processed,
                items_failed,
                error_message,
                hostname,
                pid
            FROM task_runs
            {where_clause}
            ORDER BY
                CASE status
                    WHEN 'running' THEN 0
                    ELSE 1
                END,
                COALESCE(completed_at, started_at) DESC
            LIMIT ? OFFSET ?
        """,
            tuple(query_params),
        ).fetchall()

    # Pass scheduler configuration
    schedule_info = {
        "unifi_download_interval": config.ufp_download_interval_minutes,
        "file_processor_interval": config.processor_interval_minutes,
        "face_annotation_interval": 10,  # Hardcoded in scheduler
    }

    return render_template(
        "tasks_list.html",
        tasks=tasks,
        schedule=schedule_info,
        status_counts=status_dict,
        status_filter=status_filter,
        page=page,
        total_pages=total_pages,
    )


@app.route("/tasks/api")
def tasks_api():
    """API endpoint to get task runs as JSON with optional status filtering."""
    status_filter = request.args.get("status", "", type=str)

    with db.get_connection() as conn:
        # Build WHERE clause for filtering
        where_clause = ""
        params = []
        if status_filter:
            where_clause = "WHERE status = ?"
            params = [status_filter]

        # Get all recent tasks, showing running tasks first
        # Format timestamps as ISO 8601 with 'Z' suffix to indicate UTC
        params.append(100)  # LIMIT
        tasks = conn.execute(
            f"""
            SELECT
                id,
                task_type,
                status,
                started_at || 'Z' as started_at,
                CASE WHEN completed_at IS NOT NULL THEN completed_at || 'Z' ELSE NULL END as completed_at,
                duration_seconds,
                items_processed,
                items_failed,
                error_message,
                hostname,
                pid
            FROM task_runs
            {where_clause}
            ORDER BY
                CASE status
                    WHEN 'running' THEN 0
                    ELSE 1
                END,
                COALESCE(completed_at, started_at) DESC
            LIMIT ?
        """,
            tuple(params),
        ).fetchall()

    return jsonify([dict(task) for task in tasks])


@app.route("/metrics")
def prometheus_metrics():
    """Prometheus metrics endpoint for scraping."""
    from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

    from . import metrics as m

    m.update_gauges()
    return Response(generate_latest(), mimetype=CONTENT_TYPE_LATEST)


@app.route("/tasks/trigger/<task_type>", methods=["POST"])
def trigger_task(task_type):
    """Manually trigger a background task."""
    import threading

    from .scheduler import (
        download_unifi_task,
        face_annotation_task,
        process_files_task,
        regenerate_thumbnails_task,
    )

    def run_task():
        try:
            if task_type == "file_processor":
                process_files_task(config)
            elif task_type == "unifi_download":
                download_unifi_task(config)
            elif task_type == "face_annotation":
                face_annotation_task(config)
            elif task_type == "regenerate_thumbnails":
                regenerate_thumbnails_task(config)
            else:
                logger.error("unknown_task_type", extra={"task_type": task_type})
        except Exception as e:
            logger.error(
                "manual_task_failed", extra={"task_type": task_type, "error": str(e)}
            )

    # Run in background thread
    thread = threading.Thread(target=run_task)
    thread.daemon = True
    thread.start()

    return jsonify({"status": "started", "task_type": task_type})


@app.route("/settings")
def settings():
    """Settings page."""
    import os

    settings_data = {
        "unifi": {
            "address": config.ufp_address,
            "camera_id": config.ufp_camera_id,
            "detection_types": config.ufp_detection_types,
            "download_interval": config.ufp_download_interval_minutes,
            "ssl_verify": config.ufp_ssl_verify,
        },
        "video": {
            "frame_skip": config.frame_skip,
        },
        "detection": {
            "detection_model": "YOLOv8m",
            "classification_model": "BioCLIP-2",
            "min_detection_confidence": config.min_detection_confidence,
            "min_species_confidence": config.min_species_confidence,
        },
        "tasks": {
            "processor_interval": config.processor_interval_minutes,
            "file_retention_days": config.file_retention_days,
        },
        "database": {
            "type": "SQLite with WAL mode",
            "path": "data/birdhomie.db",
            "size": db.get_db_size(),
        },
        "hardware": {
            "nnpack_disable": os.environ.get("NNPACK_DISABLE", "0") == "1",
        },
    }

    return render_template("settings.html", settings=settings_data)


def calculate_thumbnail_center(detection, img_width, img_height):
    """
    Calculate optimal center point for thumbnail crop using face bbox.

    Prioritizes showing the top portion of face (where eyes/beak are)
    rather than geometric center.

    Returns: (center_x, center_y) in crop-relative coordinates
    """
    if detection["face_bbox_x1"] is not None:
        # Face bbox is stored in absolute (full-frame) coordinates
        # Convert to crop-relative by subtracting crop offset
        face_crop_x1 = detection["face_bbox_x1"] - detection["bbox_x1"]
        face_crop_y1 = detection["face_bbox_y1"] - detection["bbox_y1"]
        face_crop_x2 = detection["face_bbox_x2"] - detection["bbox_x1"]
        face_crop_y2 = detection["face_bbox_y2"] - detection["bbox_y1"]

        # Center horizontally
        face_center_x = (face_crop_x1 + face_crop_x2) // 2

        # Vertically: bias toward upper portion (where eyes/beak are) while showing context
        face_height = face_crop_y2 - face_crop_y1
        face_center_y = face_crop_y1 + int(face_height * 0.40)

        return (face_center_x, face_center_y)

    # Fallback: use image center
    return (img_width // 2, img_height // 2)


@app.route("/thumbnail/<int:detection_id>/<int:size>")
def generate_thumbnail(detection_id: int, size: int):
    """Generate thumbnail centered on face bbox."""
    with db.get_connection() as conn:
        detection = conn.execute(
            """
            SELECT crop_path,
                   bbox_x1, bbox_y1, bbox_x2, bbox_y2,
                   face_bbox_x1, face_bbox_y1, face_bbox_x2, face_bbox_y2
            FROM detections
            WHERE id = ?
        """,
            (detection_id,),
        ).fetchone()

    if not detection or not detection["crop_path"]:
        return "Not found", 404

    # Construct full path to crop
    crop_path = DATA_DIR / "output" / detection["crop_path"]
    if not crop_path.exists():
        return "Image not found", 404

    # Load image
    img = Image.open(crop_path)

    # Calculate center point using face bbox (or fallback)
    center_x, center_y = calculate_thumbnail_center(detection, img.width, img.height)

    # Create square thumbnail centered on calculated point
    thumb_size = (size, size)

    # Use larger crop area to show more context (3.5x zoom factor)
    # This ensures the face is the focal point but shows more of the bird
    crop_size = int(size * 3.5)

    # Calculate crop box
    half_size = crop_size // 2
    left = max(0, center_x - half_size)
    top = max(0, center_y - half_size)
    right = min(img.width, left + crop_size)
    bottom = min(img.height, top + crop_size)

    # Adjust if we hit edges
    if right - left < crop_size:
        left = max(0, right - crop_size)
    if bottom - top < crop_size:
        top = max(0, bottom - crop_size)

    # Crop and resize
    thumb = img.crop((left, top, right, bottom))
    thumb = thumb.resize(thumb_size, Image.Resampling.LANCZOS)

    # Serve image
    img_io = BytesIO()
    thumb.save(img_io, "JPEG", quality=85)
    img_io.seek(0)

    return send_file(img_io, mimetype="image/jpeg")


@app.route("/labeling")
def labeling():
    """Labeling interface for reviewing face annotations."""
    detection_id = request.args.get("id", type=int)
    return_url = request.args.get("return_url", "")

    with db.get_connection() as conn:
        if detection_id:
            # Get specific detection by ID
            current = conn.execute(
                f"""
                SELECT d.id, d.crop_path, d.bbox_x1, d.bbox_y1, d.bbox_x2, d.bbox_y2,
                       d.face_bbox_x1, d.face_bbox_y1, d.face_bbox_x2, d.face_bbox_y2,
                       d.annotation_source, d.detection_confidence, d.frame_timestamp,
                       t.scientific_name,
                       COALESCE(t.common_name_{g.locale}, t.scientific_name) as species_name
                FROM detections d
                JOIN visits v ON d.visit_id = v.id
                JOIN inaturalist_taxa t ON COALESCE(v.override_taxon_id, v.inaturalist_taxon_id) = t.taxon_id
                WHERE d.id = ?
                    AND v.deleted_at IS NULL
            """,
                (detection_id,),
            ).fetchone()
        else:
            # Get next pending annotation
            current = conn.execute(f"""
                SELECT d.id, d.crop_path, d.bbox_x1, d.bbox_y1, d.bbox_x2, d.bbox_y2,
                       d.face_bbox_x1, d.face_bbox_y1, d.face_bbox_x2, d.face_bbox_y2,
                       d.annotation_source, d.detection_confidence, d.frame_timestamp,
                       t.scientific_name,
                       COALESCE(t.common_name_{g.locale}, t.scientific_name) as species_name
                FROM detections d
                JOIN visits v ON d.visit_id = v.id
                JOIN inaturalist_taxa t ON COALESCE(v.override_taxon_id, v.inaturalist_taxon_id) = t.taxon_id
                WHERE d.annotation_source = 'machine'
                    AND v.deleted_at IS NULL
                ORDER BY d.id ASC
                LIMIT 1
            """).fetchone()

        # Get statistics
        stats = conn.execute("""
            SELECT
                COUNT(*) as total,
                COUNT(CASE WHEN annotation_source IN ('human_confirmed', 'human_corrected', 'no_face')
                      THEN 1 END) as reviewed,
                COUNT(CASE WHEN annotation_source = 'machine' THEN 1 END) as pending
            FROM detections
            WHERE annotation_source IS NOT NULL
        """).fetchone()

    return render_template(
        "labeling.html",
        current_detection=current,
        stats=stats,
        current_index=stats["reviewed"] if stats else 0,
        return_url=return_url,
    )


@app.route("/api/labeling/<int:detection_id>/confirm", methods=["POST"])
def labeling_confirm(detection_id):
    """Confirm machine annotation as correct."""
    with db.get_connection() as conn:
        conn.execute(
            """
            UPDATE detections
            SET annotation_source = 'human_confirmed',
                reviewed_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """,
            (detection_id,),
        )
        conn.commit()
    return jsonify({"success": True})


@app.route("/api/labeling/<int:detection_id>/update", methods=["POST"])
def labeling_update(detection_id):
    """Update face bbox with human corrections."""
    data = request.json
    with db.get_connection() as conn:
        conn.execute(
            """
            UPDATE detections
            SET face_bbox_x1 = ?,
                face_bbox_y1 = ?,
                face_bbox_x2 = ?,
                face_bbox_y2 = ?,
                annotation_source = 'human_corrected',
                reviewed_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """,
            (data["x1"], data["y1"], data["x2"], data["y2"], detection_id),
        )
        conn.commit()
    return jsonify({"success": True})


@app.route("/api/labeling/<int:detection_id>/no-face", methods=["POST"])
def labeling_no_face(detection_id):
    """Mark detection as having no visible face."""
    with db.get_connection() as conn:
        conn.execute(
            """
            UPDATE detections
            SET annotation_source = 'no_face',
                reviewed_at = CURRENT_TIMESTAMP,
                face_bbox_x1 = NULL,
                face_bbox_y1 = NULL,
                face_bbox_x2 = NULL,
                face_bbox_y2 = NULL
            WHERE id = ?
        """,
            (detection_id,),
        )
        conn.commit()
    return jsonify({"success": True})


@app.route("/labeling/stats")
def labeling_stats():
    """Statistics dashboard for labeling progress."""
    with db.get_connection() as conn:
        # Overall stats
        stats = conn.execute("""
            SELECT
                COUNT(*) as total,
                COUNT(CASE WHEN annotation_source IN ('human_confirmed', 'human_corrected', 'no_face')
                      THEN 1 END) as reviewed,
                COUNT(CASE WHEN annotation_source = 'human_confirmed'
                      THEN 1 END) as confirmed,
                COUNT(CASE WHEN annotation_source = 'human_corrected'
                      THEN 1 END) as corrected,
                COUNT(CASE WHEN annotation_source = 'machine'
                      THEN 1 END) as pending,
                COUNT(CASE WHEN annotation_source IS NULL
                      THEN 1 END) as not_annotated
            FROM detections
        """).fetchone()

        # Calculate confirmation rate
        reviewed_total = stats["confirmed"] + stats["corrected"]
        confirmation_rate = (
            stats["confirmed"] / reviewed_total if reviewed_total > 0 else 0
        )
        stats = dict(stats)
        stats["confirmation_rate"] = confirmation_rate

        # Per-species breakdown
        species_stats = conn.execute(f"""
            SELECT
                t.taxon_id as species_id,
                COALESCE(t.common_name_{g.locale}, t.scientific_name) as species_name,
                COUNT(*) as total,
                COUNT(CASE WHEN d.annotation_source IN ('human_confirmed', 'human_corrected', 'no_face')
                      THEN 1 END) as reviewed,
                COUNT(CASE WHEN d.annotation_source = 'machine'
                      THEN 1 END) as pending,
                COUNT(CASE WHEN d.annotation_source = 'human_confirmed'
                      THEN 1 END) as confirmed,
                COUNT(CASE WHEN d.annotation_source = 'human_corrected'
                      THEN 1 END) as corrected
            FROM detections d
            JOIN visits v ON d.visit_id = v.id
            JOIN inaturalist_taxa t ON COALESCE(v.override_taxon_id, v.inaturalist_taxon_id) = t.taxon_id
            WHERE d.annotation_source IS NOT NULL
                AND v.deleted_at IS NULL
            GROUP BY t.taxon_id, t.scientific_name, species_name
            ORDER BY total DESC
        """).fetchall()

        # Calculate confirmation rate per species
        species_stats_list = []
        for species in species_stats:
            species_dict = dict(species)
            reviewed = species["confirmed"] + species["corrected"]
            species_dict["confirmation_rate"] = (
                species["confirmed"] / reviewed if reviewed > 0 else 0
            )
            species_stats_list.append(species_dict)

    return render_template(
        "labeling_stats.html", stats=stats, species_stats=species_stats_list
    )


@app.route("/set-language")
def set_language():
    """Set the user's language preference."""
    lang = request.args.get("lang", DEFAULT_LANGUAGE)
    next_url = request.args.get("next", "/")

    # Validate language
    if lang not in SUPPORTED_LANGUAGES:
        lang = DEFAULT_LANGUAGE

    # Create response with redirect
    response = redirect(next_url)

    # Set language cookie (1 year expiry)
    response.set_cookie("lang", lang, max_age=31536000)

    return response


def main():
    """Main entry point for the application."""
    from . import configure_pytorch
    from .scheduler import start_scheduler

    logger.info("starting_birdhomie_app")

    # Configure PyTorch for optimal CPU inference and log hardware capabilities
    configure_pytorch(logger=logger)

    # Initialize database
    db.init_database()

    # Start background scheduler
    scheduler = start_scheduler(config)
    logger.info("background_scheduler_started")

    # Start the Flask app
    try:
        app.run(host="0.0.0.0", port=config.port, debug=config.flask_debug)
    finally:
        # Ensure scheduler shuts down cleanly
        if scheduler.running:
            scheduler.shutdown(wait=True)
            logger.info("background_scheduler_stopped")


if __name__ == "__main__":
    main()
