from pathlib import Path

import threading
import time

import streamlit as st

from bskuw import ingest
from bskuw.db import database_bytes, export_snapshot, get_connection, replace_database, snapshot_path
from bskuw.paths import DB_PATH, DEFAULT_QUANT, DEFAULT_TRACKING, UPLOAD_DIR
from bskuw.settings import SecretsError, mysql_settings_or_none
from bskuw.auth import require_login
from bskuw.ui import remember_widgets, restore_widgets


require_login()


def _default_text(path):
    return str(path) if path.is_file() else ""


def _format_bytes(size):
    size = float(size or 0)
    if size >= 1024 * 1024:
        return "{0:.1f} MB".format(size / (1024.0 * 1024.0))
    if size >= 1024:
        return "{0:.1f} KB".format(size / 1024.0)
    return "{0:.0f} B".format(size)


def _progress(counting, unit, done_text, as_bytes=False):
    """A bar that starts by counting, then shows retrieved / total."""
    bar = st.progress(0, text=counting)

    def _amounts(retrieved, total):
        if as_bytes:
            return _format_bytes(retrieved), _format_bytes(total)
        return "{:,}".format(int(retrieved)), "{:,}".format(int(total))

    def show(retrieved, total):
        retrieved = int(retrieved or 0)
        if total is None:
            bar.progress(0, text="{:,} {unit}".format(retrieved, unit=unit))
            return
        total = int(total or 0)
        if total <= 0:
            bar.progress(1.0, text="0 {unit}".format(unit=unit))
            return
        fraction = min(1.0, float(retrieved) / float(total))
        percent = int(round(fraction * 100))
        left, right = _amounts(retrieved, total)
        if retrieved >= total and done_text:
            text = "{left} / {right} {unit} (100%). {done}".format(
                left=left,
                right=right,
                unit=unit,
                done=done_text,
            )
        else:
            text = "{left} / {right} {unit} ({percent}%)".format(
                left=left,
                right=right,
                unit=unit,
                percent=percent,
            )
        bar.progress(fraction, text=text)

    def show_bytes(seen, total):
        total = int(total or 0)
        seen = int(seen or 0)
        if total <= 0:
            return
        fraction = min(1.0, float(seen) / float(total))
        bar.progress(
            fraction,
            text="Counting {unit}… {seen} / {total} ({percent}%)".format(
                unit=unit,
                seen=_format_bytes(seen),
                total=_format_bytes(total),
                percent=int(round(fraction * 100)),
            ),
        )

    return bar, show, show_bytes


def _uploaded_path(uploaded):
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    destination = UPLOAD_DIR / uploaded.name
    destination.write_bytes(uploaded.getbuffer())
    return destination


get_connection()
restore_widgets(("data_tracking_path", "data_quant_path"))
if "data_tracking_path" not in st.session_state:
    st.session_state["data_tracking_path"] = _default_text(DEFAULT_TRACKING)
if "data_quant_path" not in st.session_state:
    st.session_state["data_quant_path"] = _default_text(DEFAULT_QUANT)

st.title("Data")
st.caption(
    "The working database is {path}. It stays outside this project folder, so Google Drive does not lock it. "
    "Download it to keep another copy. Upload that file to use it again, including after the online app restarts.".format(
        path=DB_PATH
    )
)

st.subheader("Database file")
if st.button("Prepare a copy"):
    total_bytes = database_bytes()
    target = snapshot_path()
    bar, show, _show_bytes = _progress("Writing a copy…", "bytes", "", as_bytes=True)
    show(0, total_bytes)
    holder = {}

    def _copy_database():
        try:
            holder["snapshot"] = export_snapshot()
        except Exception as exc:
            holder["error"] = exc

    worker = threading.Thread(target=_copy_database)
    worker.start()
    while worker.is_alive():
        written = target.stat().st_size if target.is_file() else 0
        if total_bytes:
            show(min(written, max(total_bytes - 1, 0)), total_bytes)
        time.sleep(0.25)
    worker.join()
    if holder.get("error") is not None:
        st.error(str(holder["error"]))
    else:
        show(total_bytes, total_bytes)
        bar.empty()
        st.session_state["db_export_path"] = str(holder["snapshot"])
export_path = st.session_state.get("db_export_path")
export_file = Path(export_path) if export_path else None
if export_file is not None and export_file.is_file():
    st.download_button(
        "Download database",
        data=export_file.read_bytes(),
        file_name="bskuw.duckdb",
        mime="application/octet-stream",
    )
database_upload = st.file_uploader("Upload a saved database", type=["duckdb"])
if st.button("Use this database", disabled=database_upload is None):
    payload = database_upload.getvalue()
    bar, show, _show_bytes = _progress("Writing the database…", "bytes", "Opening the database…", as_bytes=True)
    try:
        show(0, len(payload))
        replace_database(payload, on_progress=show)
        bar.empty()
        st.session_state.pop("db_export_path", None)
        st.success("This database is now the one the app reads.")
        st.rerun()
    except Exception as exc:
        st.error(str(exc))

st.subheader("Tracking basket report")
st.caption(
    "xlsx or csv, about 5 MB. A new file replaces the weeks it contains. An upload is used instead of the path. "
    "Grade is kept when the file has that column. One SKU can be grade A and grade B."
)
tracking_upload = st.file_uploader("Upload a tracking export", type=["xlsx", "csv"])
tracking_path = st.text_input("Or tracking file path", key="data_tracking_path")
if st.button("Load tracking", type="primary"):
    bar, show, show_bytes = _progress("Counting rows…", "rows", "Saving the tracking rows…")
    try:
        source = _uploaded_path(tracking_upload) if tracking_upload is not None else tracking_path
        result = ingest.load_tracking(source, on_progress=show, on_bytes=show_bytes)
        bar.empty()
        st.success(
            "Loaded {rows:,} SKU rows for {weeks} ({baskets} baskets).".format(
                rows=result["rows"],
                weeks=", ".join(result["weeks"]),
                baskets=result["baskets"],
            )
        )
    except Exception as exc:
        st.error(str(exc))

st.subheader("Quant report")
st.caption(
    "CSV, about 2 GB. Paste a path. The uploader is not used because the file is larger than Streamlit's upload limit. "
    "This replaces the SKU attribute table and the wholesale sales. "
    "A wholesale sale is a tire at {location}. "
    "Each SKU keeps Tread. Each sale keeps its Majority, which is how Grade A and Grade B split wholesale. "
    "Each tire whose Location contains {mark} is stored with its ID, SKU, Majority, Location, and sales order number. "
    "Clear Data replaces the same tables.".format(
        location=ingest.WHOLESALE_LOCATION,
        mark=ingest.SALEABLE_MARK,
    )
)
quant_path = st.text_input("Quant CSV path", key="data_quant_path")
remember_widgets(("data_tracking_path", "data_quant_path"))
if st.button("Load quant"):
    bar, show, show_bytes = _progress("Counting rows…", "rows", "")
    build_steps = {"n": 0, "count": 4}

    def show_save(saved, total):
        total = int(total or 0)
        saved = int(saved or 0)
        fraction = 0 if total <= 0 else min(1.0, float(saved) / float(total))
        percent = int(round(fraction * 100))
        bar.progress(
            fraction,
            text="Saving quant rows… {saved:,} / {total:,} ({percent}%)".format(
                saved=saved,
                total=total,
                percent=percent,
            ),
        )

    def show_step(label):
        build_steps["n"] += 1
        _show_build(label)

    def show_detail(label):
        _show_build(label)

    def _show_build(label):
        count = build_steps["count"]
        current = max(build_steps["n"], 1)
        fraction = float(current - 1) / float(count)
        bar.progress(
            fraction,
            text="{label} ({current}/{count})".format(
                label=label,
                current=current,
                count=count,
            ),
        )

    try:
        result = ingest.load_quant(
            quant_path,
            on_progress=show,
            on_bytes=show_bytes,
            on_save=show_save,
            on_step=show_step,
            on_detail=show_detail,
        )
        bar.empty()
        last_date = result["last_sale_date"]
        last_text = last_date.isoformat()[:10] if last_date is not None else "none"
        st.success(
            "Loaded {rows:,} SKUs, {wholesale:,} wholesale sales, and {saleable:,} saleable tires. Last incoming date to saleable location: {last}.".format(
                rows=result["rows"],
                wholesale=result["wholesale_rows"],
                saleable=result["saleable_rows"],
                last=last_text,
            )
        )
        if result["unparsed_dates"]:
            st.warning(
                "{count:,} wholesale sales have a date that could not be read. They stay in the total, and drop out when a start or end date is set.".format(
                    count=result["unparsed_dates"]
                )
            )
    except Exception as exc:
        st.error(str(exc))

st.subheader("Clear Data")
st.caption(
    "Replaces SKU attributes, wholesale sales, and saleable tires. "
    "One quant row is one tire. The incoming date is the quant input date. "
    "The read copies every tire, so it can take a few minutes. "
    "Wholesale is {location}. Saleable is a location name that contains {mark}.".format(
        location=ingest.WHOLESALE_LOCATION,
        mark=ingest.SALEABLE_MARK,
    )
)
mysql = mysql_settings_or_none()
if mysql is None:
    st.info(
        "Clear Data is not configured. Copy .streamlit/secrets.toml.example to .streamlit/secrets.toml "
        "and set host, port, user, password, and database under [mysql]."
    )
else:
    st.caption(
        "Connecting as {user}@{host}:{port}, database {database}.".format(
            user=mysql["user"],
            host=mysql["host"],
            port=mysql["port"],
            database=mysql["database"],
        )
    )
if st.button("Load from Clear Data"):
    bar, show, _show_bytes = _progress(
        "Counting quants…",
        "quants",
        "Building SKU, wholesale, and saleable tables…",
    )
    try:
        result = ingest.load_clear_data(on_progress=show)
        bar.empty()
        last_date = result["last_sale_date"]
        last_text = last_date.isoformat()[:10] if last_date is not None else "none"
        st.success(
            "Loaded {rows:,} SKUs, {wholesale:,} wholesale sales, and {saleable:,} saleable tires from Clear Data. Last incoming date: {last}.".format(
                rows=result["rows"],
                wholesale=result["wholesale_rows"],
                saleable=result["saleable_rows"],
                last=last_text,
            )
        )
        if result["unparsed_dates"]:
            st.warning(
                "{count:,} wholesale sales have a date that could not be read. They stay in the total, and drop out when a start or end date is set.".format(
                    count=result["unparsed_dates"]
                )
            )
    except SecretsError as exc:
        st.error(str(exc))
    except Exception as exc:
        st.error(str(exc))
