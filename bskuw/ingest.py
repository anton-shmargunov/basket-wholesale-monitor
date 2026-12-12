"""Load tracking, SKU attributes, and wholesale sales into DuckDB."""

import csv
import tempfile
import zipfile
from pathlib import Path

from bskuw import db

TRACKING_COLUMNS = (
    ("year_week", "year_week"),
    ("basket", "basket"),
    ("product bs", "product BS"),
    ("sku", "SKU"),
    ("stockqty_w", "StockQty_W"),
)

QUANT_COLUMNS = (
    ("id", "ID"),
    ("sku", "SKU"),
    ("internal category", "Internal Category"),
    ("product name", "Product Name"),
    ("condition", "Condition"),
    ("brand", "Brand"),
    ("model", "Model"),
    ("size", "Size"),
    ("section", "Section"),
    ("aspect", "Aspect"),
    ("rim", "Rim"),
    ("tread", "Tread"),
    ("majority", "Majority"),
    ("location", "Location"),
    ("incoming date to saleable location", "Incoming date to saleable location"),
    ("sales order (int) number", "Sales Order (int) Number"),
)

# A tire on this location is a wholesale sale. The sales order date and number are not required.
WHOLESALE_LOCATION = "Physical Locations / FRD / Utilisation Scrap"
# A tire whose Location contains this text is in saleable stock. The match is the substring.
SALEABLE_MARK = "Saleable"


def load_tracking(path, on_progress=None):
    """Replace tracking rows for every week present in this file."""
    path = _existing_file(path, "Tracking")
    suffix = path.suffix.lower()
    if path.name.startswith("~$"):
        raise ValueError("This is an Excel lock file, not the report. Close the file chooser and pick the .xlsx itself.")
    if suffix == ".csv":
        _tracking_stage_from_csv(path)
    elif suffix == ".xlsx":
        _tracking_stage_from_xlsx(path, on_progress=on_progress)
    else:
        raise ValueError("Tracking file must be .xlsx or .csv.")

    staged = db.fetch_one("SELECT count(*) FROM tracking_stage")[0]
    if not staged:
        raise ValueError(
            "No SKU rows found. Rows are kept only when SKU starts with 'SKU' and week and basket are filled in."
        )

    weeks = [row[0] for row in db.fetchall("SELECT DISTINCT year_week FROM tracking_stage ORDER BY year_week")[1]]
    baskets = db.fetch_one("SELECT count(DISTINCT basket) FROM tracking_stage")[0]

    with db.transaction():
        db.execute(
            """
            DELETE FROM tracking
            WHERE year_week IN (SELECT DISTINCT year_week FROM tracking_stage)
            """
        )
        db.execute("INSERT INTO tracking SELECT * FROM tracking_stage")

    return {"rows": staged, "weeks": weeks, "baskets": baskets, "source_file": str(path)}


def load_quant(path):
    """Replace sku_dim and wholesale sales from one quant CSV.

    The file is scanned once. Wholesale rows are tires whose Location is
    WHOLESALE_LOCATION. Saleable rows are tires whose Location contains
    SALEABLE_MARK, one row per tire, including its ID. The stored date is
    Incoming date to saleable location.
    """
    path = _existing_file(path, "Quant")
    if path.stat().st_size == 0:
        raise ValueError(
            f"{path.name} is empty. Point this at the real quant export (CSV, about 2 GB)."
        )
    if path.suffix.lower() != ".csv":
        raise ValueError("Quant report must be a .csv file.")

    header = _header(path)
    mapping = _match_columns(header, QUANT_COLUMNS, path.name)
    _quant_raw(path, mapping)
    _sku_stage_from_quant()
    _wholesale_stage_from_quant(path)
    _saleable_stage_from_quant()

    sku_rows = db.fetch_one("SELECT count(*) FROM sku_stage")[0]
    if not sku_rows:
        raise ValueError("The quant file returned no SKUs. The previous tables were left unchanged.")
    wholesale_rows = db.fetch_one("SELECT count(*) FROM wholesale_stage")[0]
    saleable_rows = db.fetch_one("SELECT count(*) FROM saleable_stage")[0]
    unparsed_dates = db.fetch_one(
        "SELECT count(*) FROM wholesale_stage WHERE sale_date IS NULL"
    )[0]
    last_sale_date = db.fetch_one(
        """
        SELECT max(parse_sale_date(incoming_date_raw))
        FROM quant_raw
        WHERE incoming_date_raw IS NOT NULL
        """
    )[0]

    db.ensure_quant_report()
    with db.transaction():
        db.execute("DELETE FROM quant_report")
        db.execute(
            "INSERT INTO quant_report (source_file, last_sale_date) VALUES (?, ?)",
            [str(path), last_sale_date],
        )
        db.execute("DELETE FROM sku_dim")
        db.execute(
            """
            INSERT INTO sku_dim (
                sku, name, brand, model, size, section, aspect, rim, tread, condition,
                internal_category, majority, source
            )
            SELECT
                sku, name, brand, model, size, section, aspect, rim, tread, condition,
                internal_category, majority, source
            FROM sku_stage
            """
        )
        db.execute("DELETE FROM wholesale")
        db.execute(
            """
            INSERT INTO wholesale (sku, sale_date, sale_number, source_file, majority)
            SELECT sku, sale_date, sale_number, source_file, majority
            FROM wholesale_stage
            """
        )
        db.execute("DELETE FROM saleable")
        db.execute(
            """
            INSERT INTO saleable (tire_id, sku, majority, location, sale_number)
            SELECT tire_id, sku, majority, location, sale_number
            FROM saleable_stage
            """
        )
    return {
        "rows": sku_rows,
        "wholesale_rows": wholesale_rows,
        "saleable_rows": saleable_rows,
        "unparsed_dates": unparsed_dates,
        "last_sale_date": last_sale_date,
        "source": "quant",
    }


def capture_quant_last_date(path):
    """Store the latest incoming date to saleable location in the whole quant file.

    This reads every row, not only wholesale sales. The loaded tables stay as they are.
    """
    path = _existing_file(path, "Quant")
    header = _header(path)
    mapping = _match_columns(header, QUANT_COLUMNS, path.name)
    column = _quote(mapping["incoming date to saleable location"])
    last_sale_date = db.fetch_one(
        """
        SELECT max(parse_sale_date(NULLIF(trim(CAST({column} AS VARCHAR)), '')))
        FROM read_csv(?, header = true, all_varchar = true)
        """.format(column=column),
        [str(path)],
    )[0]
    db.ensure_quant_report()
    with db.transaction():
        db.execute("DELETE FROM quant_report")
        db.execute(
            "INSERT INTO quant_report (source_file, last_sale_date) VALUES (?, ?)",
            [str(path), last_sale_date],
        )
    return last_sale_date


def load_mysql():
    """Replace sku_dim from clear_data.clear_sku. Does not load wholesale sales."""
    import pymysql

    from bskuw.settings import mysql_settings

    settings = mysql_settings()
    connection = pymysql.connect(
        host=settings["host"],
        port=settings["port"],
        user=settings["user"],
        password=settings["password"],
        database=settings["database"],
        charset="utf8mb4",
        cursorclass=pymysql.cursors.SSCursor,
    )
    try:
        cursor = connection.cursor()
        cursor.execute(
            """
            SELECT sku, name, brand, model, size, tread, condition
            FROM clear_data.clear_sku
            """
        )
        db.execute("DROP TABLE IF EXISTS sku_stage")
        db.execute(
            """
            CREATE TEMP TABLE sku_stage (
                sku VARCHAR,
                name VARCHAR,
                brand VARCHAR,
                model VARCHAR,
                size VARCHAR,
                section VARCHAR,
                aspect VARCHAR,
                rim VARCHAR,
                tread VARCHAR,
                condition VARCHAR,
                internal_category VARCHAR,
                majority VARCHAR,
                source VARCHAR
            )
            """
        )
        while True:
            batch = cursor.fetchmany(5000)
            if not batch:
                break
            rows = [_mysql_row(row) for row in batch]
            rows = [row for row in rows if row is not None]
            if rows:
                db.executemany(
                    "INSERT INTO sku_stage VALUES (?, ?, ?, ?, ?, NULL, NULL, NULL, ?, ?, ?, NULL, NULL, 'mysql')",
                    rows,
                )
    finally:
        connection.close()

    db.execute("DROP TABLE IF EXISTS sku_stage_grouped")
    db.execute(
        """
        CREATE TEMP TABLE sku_stage_grouped AS
        SELECT
            sku,
            mode(name) AS name,
            mode(brand) AS brand,
            mode(model) AS model,
            mode(size) AS size,
            NULL AS section,
            NULL AS aspect,
            NULL AS rim,
            mode(tread) AS tread,
            mode(condition) AS condition,
            NULL AS internal_category,
            NULL AS majority,
            'mysql' AS source
        FROM sku_stage
        WHERE sku IS NOT NULL
        GROUP BY sku
        """
    )
    db.execute("DROP TABLE sku_stage")
    db.execute("ALTER TABLE sku_stage_grouped RENAME TO sku_stage")
    return _replace_sku_dim("mysql")


def _quant_raw(path, mapping):
    fields = (
        ("id", "id"),
        ("sku", "sku"),
        ("product name", "name"),
        ("brand", "brand"),
        ("model", "model"),
        ("size", "size"),
        ("section", "section"),
        ("aspect", "aspect"),
        ("rim", "rim"),
        ("tread", "tread"),
        ("condition", "condition"),
        ("internal category", "internal_category"),
        ("majority", "majority"),
        ("location", "location"),
        ("incoming date to saleable location", "incoming_date_raw"),
        ("sales order (int) number", "sale_number"),
    )
    select_list = ", ".join(
        "NULLIF(trim(CAST({col} AS VARCHAR)), '') AS {alias}".format(
            col=_quote(mapping[key]),
            alias=alias,
        )
        for key, alias in fields
    )
    db.execute("DROP TABLE IF EXISTS quant_raw")
    db.execute(
        """
        CREATE TEMP TABLE quant_raw AS
        SELECT {select_list}
        FROM read_csv(?, header = true, all_varchar = true)
        """.format(select_list=select_list),
        [str(path)],
    )


def _sku_stage_from_quant():
    db.execute("DROP TABLE IF EXISTS sku_stage")
    db.execute(
        """
        CREATE TEMP TABLE sku_stage AS
        SELECT
            sku,
            mode(name) AS name,
            mode(brand) AS brand,
            mode(model) AS model,
            mode(size) AS size,
            mode(section) AS section,
            mode(aspect) AS aspect,
            mode(rim) AS rim,
            mode(tread) AS tread,
            mode(condition) AS condition,
            mode(internal_category) AS internal_category,
            mode(majority) AS majority,
            'quant' AS source
        FROM quant_raw
        WHERE sku IS NOT NULL
        GROUP BY sku
        """
    )


def _saleable_stage_from_quant():
    db.execute("DROP TABLE IF EXISTS saleable_stage")
    db.execute(
        """
        CREATE TEMP TABLE saleable_stage AS
        SELECT
            id AS tire_id,
            sku,
            majority,
            location,
            sale_number
        FROM quant_raw
        WHERE sku IS NOT NULL
          AND id IS NOT NULL
          AND position(? IN location) > 0
        """,
        [SALEABLE_MARK],
    )


def _wholesale_stage_from_quant(path):
    db.execute("DROP TABLE IF EXISTS wholesale_stage")
    db.execute(
        """
        CREATE TEMP TABLE wholesale_stage AS
        SELECT
            sku,
            parse_sale_date(incoming_date_raw) AS sale_date,
            sale_number,
            ? AS source_file,
            majority
        FROM quant_raw
        WHERE location = ?
        """,
        [str(path), WHOLESALE_LOCATION],
    )


def _replace_sku_dim(source):
    staged = db.fetch_one("SELECT count(*) FROM sku_stage")[0]
    if not staged:
        raise ValueError(f"The {source} source returned no SKUs. The previous SKU table was left unchanged.")
    with db.transaction():
        db.execute("DELETE FROM sku_dim")
        db.execute(
            """
            INSERT INTO sku_dim (
                sku, name, brand, model, size, section, aspect, rim, tread, condition,
                internal_category, majority, source
            )
            SELECT
                sku, name, brand, model, size, section, aspect, rim, tread, condition,
                internal_category, majority, source
            FROM sku_stage
            """
        )
    return {"rows": staged, "source": source}


def _tracking_stage_from_csv(path):
    header = _header(path)
    mapping = _match_columns(header, TRACKING_COLUMNS, path.name)
    db.execute("DROP TABLE IF EXISTS tracking_stage")
    db.execute(
        """
        CREATE TEMP TABLE tracking_stage AS
        SELECT
            NULLIF(trim(CAST({week} AS VARCHAR)), '') AS year_week,
            NULLIF(regexp_replace(trim(CAST({basket} AS VARCHAR)), '\\.0$', ''), '') AS basket,
            NULLIF(trim(CAST({product_bs} AS VARCHAR)), '') AS product_bs,
            NULLIF(trim(CAST({sku} AS VARCHAR)), '') AS sku,
            TRY_CAST(NULLIF(trim(CAST({stock} AS VARCHAR)), '') AS DOUBLE) AS stock_qty_w,
            ? AS source_file,
            {grade} AS grade
        FROM read_csv(?, header = true, all_varchar = true)
        """.format(
            week=_quote(mapping["year_week"]),
            basket=_quote(mapping["basket"]),
            product_bs=_quote(mapping["product bs"]),
            sku=_quote(mapping["sku"]),
            stock=_quote(mapping["stockqty_w"]),
            grade=_grade_select(_optional_column(header, "grade")),
        ),
        [str(path), str(path)],
    )
    _keep_tracking_sku_rows()


def _tracking_stage_from_xlsx(path, on_progress=None):
    if _try_tracking_stage_from_duckdb(path, path):
        _keep_tracking_sku_rows()
        return
    repaired = _plain_styles_copy(path)
    try:
        if repaired is not None and _try_tracking_stage_from_duckdb(repaired, path):
            _keep_tracking_sku_rows()
            return
    finally:
        if repaired is not None:
            try:
                repaired.unlink(missing_ok=True)
            except OSError:
                pass
    _tracking_stage_from_openpyxl(path, on_progress=on_progress)


def _try_tracking_stage_from_duckdb(read_path, source_file):
    """Project the tracking columns with read_xlsx.

    all_varchar keeps a trailing Total row from aborting the scan. Callers
    drop rows whose SKU does not start with SKU. A file without grade is read
    again with an empty grade.
    """
    if _try_tracking_xlsx(read_path, source_file, True):
        return True
    return _try_tracking_xlsx(read_path, source_file, False)


def _try_tracking_xlsx(read_path, source_file, with_grade):
    grade_sql = 'NULLIF(upper(trim(CAST("grade" AS VARCHAR))), \'\')' if with_grade else "CAST(NULL AS VARCHAR)"
    try:
        _load_excel_extension()
        db.execute("DROP TABLE IF EXISTS tracking_stage")
        db.execute(
            """
            CREATE TEMP TABLE tracking_stage AS
            SELECT
                NULLIF(trim(CAST("year_week" AS VARCHAR)), '') AS year_week,
                NULLIF(regexp_replace(trim(CAST("basket" AS VARCHAR)), '\\.0$', ''), '') AS basket,
                NULLIF(trim(CAST("product BS" AS VARCHAR)), '') AS product_bs,
                NULLIF(trim(CAST("SKU" AS VARCHAR)), '') AS sku,
                TRY_CAST("StockQty_W" AS DOUBLE) AS stock_qty_w,
                ? AS source_file,
                {grade} AS grade
            FROM read_xlsx(?, header = true, all_varchar = true, sheet = 'Export')
            """.format(grade=grade_sql),
            [str(source_file), str(read_path)],
        )
        return True
    except Exception:
        _clear_failed_read()
        return False


_PLAIN_STYLES = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
<fonts count="1"><font><sz val="11"/><name val="Calibri"/></font></fonts>
<fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill></fills>
<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>
<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
<cellXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/></cellXfs>
<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>
</styleSheet>
"""


def _plain_styles_copy(path):
    """Copy an xlsx with a standards-compliant styles part.

    The tracking export's styles.xml has no cellStyleXfs, and DuckDB refuses
    to open it. Values are unchanged; only the style table is replaced.
    """
    temp = Path(tempfile.gettempdir()) / "bskuw-tracking-{pid}.xlsx".format(pid=path.stat().st_mtime_ns)
    try:
        with zipfile.ZipFile(path, "r") as source, zipfile.ZipFile(temp, "w", compression=zipfile.ZIP_DEFLATED) as dest:
            for item in source.infolist():
                payload = _PLAIN_STYLES.encode("utf-8") if item.filename == "xl/styles.xml" else source.read(item.filename)
                dest.writestr(item, payload)
    except Exception:
        temp.unlink(missing_ok=True)
        return None
    return temp


def _clear_failed_read():
    """A failed read_xlsx can leave DuckDB's transaction aborted."""
    try:
        db.execute("ROLLBACK")
    except Exception:
        pass
    try:
        db.execute("DROP TABLE IF EXISTS tracking_stage")
    except Exception:
        pass


def _load_excel_extension():
    connection = db.get_connection()
    try:
        connection.execute("LOAD excel")
    except Exception:
        connection.execute("INSTALL excel")
        connection.execute("LOAD excel")


def _tracking_stage_from_openpyxl(path, on_progress=None):
    from openpyxl import load_workbook

    db.execute("DROP TABLE IF EXISTS tracking_stage")
    db.execute(
        """
        CREATE TEMP TABLE tracking_stage (
            year_week VARCHAR,
            basket VARCHAR,
            product_bs VARCHAR,
            sku VARCHAR,
            stock_qty_w DOUBLE,
            source_file VARCHAR,
            grade VARCHAR
        )
        """
    )
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        sheet = workbook["Export"] if "Export" in workbook.sheetnames else workbook.active
        row_iter = sheet.iter_rows(values_only=True)
        try:
            header = next(row_iter)
        except StopIteration:
            raise ValueError(f"{path.name} has no header row.")
        names = ["" if cell is None else str(cell).strip() for cell in header]
        mapping = _match_columns(names, TRACKING_COLUMNS, path.name)
        indexes = {key: names.index(mapping[key]) for key in mapping}
        grade_name = _optional_column(names, "grade")
        if grade_name:
            indexes["grade"] = names.index(grade_name)
        source = str(path)
        batch = []
        kept = 0
        for raw in row_iter:
            record = _tracking_record(raw, indexes, source)
            if record is None:
                continue
            batch.append(record)
            kept += 1
            if len(batch) >= 5000:
                db.executemany("INSERT INTO tracking_stage VALUES (?, ?, ?, ?, ?, ?, ?)", batch)
                batch = []
                if on_progress:
                    on_progress(kept)
        if batch:
            db.executemany("INSERT INTO tracking_stage VALUES (?, ?, ?, ?, ?, ?, ?)", batch)
            if on_progress:
                on_progress(kept)
    finally:
        workbook.close()


def _tracking_record(raw, indexes, source):
    def cell(key):
        position = indexes[key]
        if position >= len(raw):
            return None
        return raw[position]

    sku = _as_text(cell("sku"))
    year_week = _as_text(cell("year_week"))
    basket = _as_text(cell("basket"))
    if not sku or not sku.upper().startswith("SKU") or not year_week or not basket:
        return None
    grade = _as_text(cell("grade")) if "grade" in indexes else None
    if grade:
        grade = grade.upper()
    return (
        year_week,
        basket,
        _as_text(cell("product bs")),
        sku,
        _as_float(cell("stockqty_w")),
        source,
        grade,
    )


def _keep_tracking_sku_rows():
    db.execute(
        """
        DELETE FROM tracking_stage
        WHERE sku IS NULL
           OR upper(sku) NOT LIKE 'SKU%'
           OR year_week IS NULL
           OR basket IS NULL
        """
    )


def _mysql_row(row):
    sku = _as_text(row[0])
    if not sku:
        return None
    return (
        sku,
        _as_text(row[1]),
        _as_text(row[2]),
        _as_text(row[3]),
        _as_text(row[4]),
        _as_text(row[5]),
        _as_text(row[6]),
    )


def _existing_file(path, label):
    if path is None or not str(path).strip():
        raise ValueError(f"Choose a {label.lower()} file.")
    file_path = Path(path)
    if not file_path.is_file():
        raise FileNotFoundError(f"{label} file not found: {file_path}")
    return file_path


def _header(path):
    blob = path.open("rb").read(65536)
    if not blob.strip():
        raise ValueError(f"{path.name} is empty.")
    sample = blob.decode("utf-8-sig", errors="replace")
    try:
        dialect = csv.Sniffer().sniff(sample[:4096], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    line = sample.splitlines()[0]
    header = [name.strip() for name in next(csv.reader([line], dialect))]
    if not any(header):
        raise ValueError(f"{path.name} has no header row.")
    return header


def _optional_column(header, key):
    """Return the original header for a column that may be absent."""
    for name in header:
        if " ".join(str(name).strip().lower().split()) == key:
            return str(name).strip()
    return None


def _grade_select(column_name):
    if not column_name:
        return "CAST(NULL AS VARCHAR)"
    return "NULLIF(upper(trim(CAST({col} AS VARCHAR))), '')".format(col=_quote(column_name))


def _match_columns(header, required, file_name):
    by_key = {}
    for name in header:
        key = " ".join(name.strip().lower().split())
        if key and key not in by_key:
            by_key[key] = name.strip()
    missing = [label for key, label in required if key not in by_key]
    if missing:
        found = ", ".join(name for name in header if name) or "(none)"
        raise ValueError(
            "{file} is missing columns: {missing}. Found: {found}".format(
                file=file_name,
                missing=", ".join(missing),
                found=found,
            )
        )
    return {key: by_key[key] for key, _label in required}


def _quote(identifier):
    return '"' + identifier.replace('"', '""') + '"'


def _as_text(value):
    if value is None:
        return None
    if isinstance(value, float):
        if value != value:
            return None
        if value.is_integer():
            return str(int(value))
        text = str(value).strip()
        return text or None
    if isinstance(value, int):
        return str(value)
    text = str(value).strip()
    return text or None


def _as_float(value):
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if isinstance(value, float) and value != value:
            return None
        return float(value)
    text = str(value).strip().replace(",", "")
    if not text:
        return None
    return float(text)
