"""Load tracking, SKU attributes, and wholesale sales into DuckDB."""

import csv
import shutil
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
# Label stored on rows loaded from the Clear Data MySQL database.
CLEAR_DATA_SOURCE = "Clear Data"
# Rows copied per progress update. The id index makes each slice a range read.
CLEAR_DATA_BATCH = 100000


def load_tracking(path, on_progress=None, on_bytes=None):
    """Replace tracking rows for every week present in this file.

    on_bytes(seen, total) runs while a CSV is counted. on_progress(retrieved, total)
    runs as rows are read.
    """
    path = _existing_file(path, "Tracking")
    suffix = path.suffix.lower()
    if path.name.startswith("~$"):
        raise ValueError("This is an Excel lock file, not the report. Close the file chooser and pick the .xlsx itself.")
    if suffix == ".csv":
        total = _count_csv_rows(path, on_bytes)
        if on_progress:
            on_progress(0, total)
        _tracking_stage_from_csv(path, total, on_progress)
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


def load_quant(path, on_progress=None, on_bytes=None, on_save=None, on_step=None, on_detail=None):
    """Replace sku_dim and wholesale sales from one quant CSV.

    The file is scanned once. Wholesale rows are tires whose Location is
    WHOLESALE_LOCATION. Saleable rows are tires whose Location contains
    SALEABLE_MARK, one row per tire, including its ID. The stored date is
    Incoming date to saleable location.

    on_bytes(seen, total) runs while rows are counted. on_progress(retrieved, total)
    runs as those rows are read. on_save(saved, total) runs while those rows are
    written. on_step(label) runs for each table built after that. on_detail(label)
    updates the SKU step while that table is built.
    """
    path = _existing_file(path, "Quant")
    if path.stat().st_size == 0:
        raise ValueError(
            f"{path.name} is empty. Point this at the real quant export (CSV, about 2 GB)."
        )
    if path.suffix.lower() != ".csv":
        raise ValueError("Quant report must be a .csv file.")

    total = _count_csv_rows(path, on_bytes)
    if on_progress:
        on_progress(0, total)
    header = _header(path)
    mapping = _match_columns(header, QUANT_COLUMNS, path.name)
    _quant_raw(path, mapping, total, on_progress, on_save)
    if on_step:
        on_step("Building SKU attributes…")
    _sku_stage_from_quant("quant", on_detail=on_detail)
    if on_step:
        on_step("Building wholesale sales…")
    _wholesale_stage_from_quant(str(path))
    if on_step:
        on_step("Building saleable tires…")
    _saleable_stage_from_quant()
    if on_step:
        on_step("Replacing stored tables…")
    return _store_quant_tables(str(path))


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


def load_clear_data(on_progress=None):
    """Replace SKU attributes, wholesale sales, and saleable tires from Clear Data.

    One clear_quant row is one tire. Location is the full location name.
    Wholesale is the utilisation-scrap location. Saleable is a name containing
    Saleable. The incoming date is clear_quant.input_date. The sales order
    number is clear_sale_order.name. DuckDB reads the MySQL result directly.

    on_progress(retrieved, total) is called after the count and after each batch.
    """
    from bskuw.settings import mysql_settings

    settings = mysql_settings()
    _quant_raw_table()
    try:
        _attach_clear_data(settings)
        total = int(_mysql_value("SELECT COUNT(*) FROM clear_data.clear_quant") or 0)
        if on_progress:
            on_progress(0, total)
        after_id = None
        retrieved = 0
        while retrieved < total:
            end_id = _quant_batch_end(after_id)
            db.execute(
                "INSERT INTO quant_raw SELECT * FROM mysql_query('clear_mysql', ?, stream_results := true)",
                [_CLEAR_DATA_SQL + "\n" + _quant_id_filter(after_id, end_id)],
            )
            if end_id is None:
                retrieved = total
            else:
                retrieved += CLEAR_DATA_BATCH
                after_id = end_id
            if on_progress:
                on_progress(min(retrieved, total), total)
    except Exception as exc:
        _raise_clear_data_error(exc, settings)
    finally:
        _detach_clear_data()

    _sku_stage_from_quant(CLEAR_DATA_SOURCE)
    _wholesale_stage_from_quant(CLEAR_DATA_SOURCE)
    _saleable_stage_from_quant()
    return _store_quant_tables(CLEAR_DATA_SOURCE)


def _mysql_value(sql):
    row = db.fetch_one("SELECT * FROM mysql_query('clear_mysql', ?)", [sql])
    if row is None:
        return None
    return row[0]


def _quant_batch_end(after_id):
    """Return the last quant id in the next batch, or None when fewer rows remain."""
    where = ""
    if after_id is not None:
        where = "WHERE id > {after}".format(after=int(after_id))
    sql = (
        "SELECT id FROM clear_data.clear_quant {where} "
        "ORDER BY id LIMIT 1 OFFSET {offset}"
    ).format(where=where, offset=CLEAR_DATA_BATCH - 1)
    value = _mysql_value(sql)
    if value is None:
        return None
    return int(value)


def _quant_id_filter(after_id, end_id):
    parts = []
    if after_id is not None:
        parts.append("quants.id > {after}".format(after=int(after_id)))
    if end_id is not None:
        parts.append("quants.id <= {end}".format(end=int(end_id)))
    if not parts:
        return ""
    return "WHERE " + " AND ".join(parts)


def _attach_clear_data(settings):
    """Attach Clear Data for this connection. The secret stays in memory only."""
    db.execute("INSTALL mysql")
    db.execute("LOAD mysql")
    _detach_clear_data()
    db.execute(
        """
        CREATE TEMPORARY SECRET clear_data_mysql (
            TYPE MYSQL,
            HOST {host},
            PORT {port},
            USER {user},
            PASSWORD {password},
            DATABASE {database}
        )
        """.format(
            host=_sql_literal(settings["host"]),
            port=int(settings["port"]),
            user=_sql_literal(settings["user"]),
            password=_sql_literal(settings["password"]),
            database=_sql_literal(settings["database"]),
        )
    )
    db.execute("ATTACH '' AS clear_mysql (TYPE mysql, SECRET clear_data_mysql)")


def _detach_clear_data():
    for statement in (
        "DETACH DATABASE IF EXISTS clear_mysql",
        "DROP SECRET IF EXISTS clear_data_mysql",
    ):
        try:
            db.execute(statement)
        except Exception:
            pass


def _sql_literal(value):
    return "'" + str(value).replace("'", "''") + "'"


def _raise_clear_data_error(exc, settings):
    text = str(exc)
    for key in ("password", "user", "host"):
        value = str(settings.get(key) or "")
        if not value:
            continue
        text = text.replace(value, "***")
        text = text.replace(value.replace("'", "''"), "***")
    raise RuntimeError(text) from None


_CLEAR_DATA_SQL = """
SELECT
    CAST(quants.id AS CHAR),
    NULLIF(TRIM(sku.sku), ''),
    NULLIF(TRIM(sku.name), ''),
    NULLIF(TRIM(sku.brand), ''),
    NULLIF(TRIM(sku.model), ''),
    NULLIF(TRIM(sku.size), ''),
    NULLIF(TRIM(sku.section), ''),
    NULLIF(TRIM(sku.aspect), ''),
    NULLIF(TRIM(sku.rim), ''),
    NULLIF(TRIM(sku.tread), ''),
    NULLIF(TRIM(quants.`condition`), ''),
    NULLIF(TRIM(sku.category), ''),
    NULLIF(TRIM(skuvariants.majority), ''),
    NULLIF(TRIM(locations.name), ''),
    DATE_FORMAT(quants.input_date, '%Y-%m-%d %H:%i:%s'),
    NULLIF(TRIM(so.name), '')
FROM clear_data.clear_quant AS quants
LEFT JOIN clear_data.clear_skuvariant AS skuvariants
    ON quants.skuvariant_id = skuvariants.id
LEFT JOIN clear_data.clear_sku AS sku
    ON skuvariants.sku_id = sku.id
LEFT JOIN clear_data.clear_location AS locations
    ON quants.location_id = locations.id
LEFT JOIN clear_data.clear_sale_order AS so
    ON quants.sale_order_id = so.id
"""


def _quant_raw_table():
    db.execute("DROP TABLE IF EXISTS quant_raw")
    db.execute(
        """
        CREATE TEMP TABLE quant_raw (
            id VARCHAR,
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
            location VARCHAR,
            incoming_date_raw VARCHAR,
            sale_number VARCHAR
        )
        """
    )


def _store_quant_tables(source_file):
    """Replace the stored quant tables from quant_raw's staged tables."""
    sku_rows = db.fetch_one("SELECT count(*) FROM sku_stage")[0]
    if not sku_rows:
        raise ValueError("The load returned no SKUs. The previous tables were left unchanged.")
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
            [source_file, last_sale_date],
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
        "source": source_file,
    }


def _quant_raw(path, mapping, total, on_progress, on_save=None):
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
    _quant_raw_table()
    _fill_from_query(
        "quant_raw",
        """
        SELECT {select_list}
        FROM read_csv(?, header = true, all_varchar = true)
        """.format(select_list=select_list),
        [str(path)],
        total,
        on_progress,
        100000,
        on_save,
    )


_SKU_VALUE_COLUMNS = (
    "name",
    "brand",
    "model",
    "size",
    "section",
    "aspect",
    "rim",
    "tread",
    "condition",
    "internal_category",
    "majority",
)


def _sku_stage_from_quant(source, on_detail=None):
    """Keep the most common value of each SKU attribute.

    Counting the distinct combinations once, then picking the most common
    value from that small table, matches mode() without scanning every tire
    once per attribute.
    """
    if on_detail:
        on_detail("Grouping SKU rows…")
    db.execute("DROP TABLE IF EXISTS sku_grouped")
    db.execute("DROP TABLE IF EXISTS sku_stage")
    try:
        db.execute(
            """
            CREATE TEMP TABLE sku_grouped AS
            SELECT
                sku,
                name,
                brand,
                model,
                size,
                section,
                aspect,
                rim,
                tread,
                condition,
                internal_category,
                majority,
                count(*)::BIGINT AS n
            FROM quant_raw
            WHERE sku IS NOT NULL
            GROUP BY ALL
            """
        )
        if on_detail:
            on_detail("Choosing the most common SKU values…")
        values = ", ".join(
            '{column}.val AS {column}'.format(column=_quote(column))
            for column in _SKU_VALUE_COLUMNS
        )
        joins = "\n".join(_sku_mode_join(column) for column in _SKU_VALUE_COLUMNS)
        db.execute(
            """
            CREATE TEMP TABLE sku_stage AS
            SELECT
                skus.sku,
                {values},
                ? AS source
            FROM (SELECT DISTINCT sku FROM sku_grouped) skus
            {joins}
            """.format(values=values, joins=joins),
            [source],
        )
    finally:
        db.execute("DROP TABLE IF EXISTS sku_grouped")


def _sku_mode_join(column):
    quoted = _quote(column)
    return """
        LEFT JOIN (
            SELECT sku, arg_max({column}, c) AS val
            FROM (
                SELECT sku, {column}, sum(n) AS c
                FROM sku_grouped
                WHERE {column} IS NOT NULL
                GROUP BY sku, {column}
            )
            GROUP BY sku
        ) {quoted} ON {quoted}.sku = skus.sku
        """.format(column=column, quoted=quoted)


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


def _wholesale_stage_from_quant(source_file):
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
        [source_file, WHOLESALE_LOCATION],
    )


def _tracking_stage_from_csv(path, total, on_progress):
    header = _header(path)
    mapping = _match_columns(header, TRACKING_COLUMNS, path.name)
    _empty_tracking_stage()
    _fill_from_query(
        "tracking_stage",
        """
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
        total,
        on_progress,
        20000,
    )
    if on_progress:
        on_progress(total, total)
    _keep_tracking_sku_rows()


def _tracking_stage_from_xlsx(path, on_progress=None):
    total = _xlsx_data_rows(path)
    if on_progress and total:
        on_progress(0, total)
    if _try_tracking_stage_from_duckdb(path, path, total, on_progress):
        _finish_tracking_stage(total, on_progress)
        return
    repaired = _plain_styles_copy(path)
    try:
        if repaired is not None and _try_tracking_stage_from_duckdb(repaired, path, total, on_progress):
            _finish_tracking_stage(total, on_progress)
            return
    finally:
        if repaired is not None:
            try:
                repaired.unlink(missing_ok=True)
            except OSError:
                pass
    _tracking_stage_from_openpyxl(path, total, on_progress)
    _finish_tracking_stage(total, on_progress)


def _finish_tracking_stage(total, on_progress):
    if on_progress:
        if not total:
            total = db.fetch_one("SELECT count(*) FROM tracking_stage")[0] or 0
        on_progress(total, total)
    _keep_tracking_sku_rows()


def _try_tracking_stage_from_duckdb(read_path, source_file, total, on_progress):
    """Project the tracking columns with read_xlsx.

    all_varchar keeps a trailing Total row from aborting the scan. Callers
    drop rows whose SKU does not start with SKU. A file without grade is read
    again with an empty grade.
    """
    if _try_tracking_xlsx(read_path, source_file, True, total, on_progress):
        return True
    return _try_tracking_xlsx(read_path, source_file, False, total, on_progress)


def _try_tracking_xlsx(read_path, source_file, with_grade, total, on_progress):
    grade_sql = 'NULLIF(upper(trim(CAST("grade" AS VARCHAR))), \'\')' if with_grade else "CAST(NULL AS VARCHAR)"
    select_sql = """
        SELECT
            NULLIF(trim(CAST("year_week" AS VARCHAR)), '') AS year_week,
            NULLIF(regexp_replace(trim(CAST("basket" AS VARCHAR)), '\\.0$', ''), '') AS basket,
            NULLIF(trim(CAST("product BS" AS VARCHAR)), '') AS product_bs,
            NULLIF(trim(CAST("SKU" AS VARCHAR)), '') AS sku,
            TRY_CAST("StockQty_W" AS DOUBLE) AS stock_qty_w,
            ? AS source_file,
            {grade} AS grade
        FROM read_xlsx(?, header = true, all_varchar = true, sheet = 'Export')
        """.format(grade=grade_sql)
    params = [str(source_file), str(read_path)]
    try:
        _load_excel_extension()
        _empty_tracking_stage()
        if on_progress is None:
            db.execute("INSERT INTO tracking_stage " + select_sql, params)
        else:
            _fill_from_query("tracking_stage", select_sql, params, total, on_progress, 20000)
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


def _tracking_stage_from_openpyxl(path, total, on_progress=None):
    from openpyxl import load_workbook

    _empty_tracking_stage()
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
        seen = 0
        for raw in row_iter:
            seen += 1
            record = _tracking_record(raw, indexes, source)
            if record is not None:
                batch.append(record)
            if len(batch) >= 5000:
                db.executemany("INSERT INTO tracking_stage VALUES (?, ?, ?, ?, ?, ?, ?)", batch)
                batch = []
            if on_progress and seen % 5000 == 0:
                if total:
                    on_progress(min(seen, total), total)
                else:
                    on_progress(seen, None)
        if batch:
            db.executemany("INSERT INTO tracking_stage VALUES (?, ?, ?, ?, ?, ?, ?)", batch)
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


def _empty_tracking_stage():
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


def _fill_from_query(table, sql, params, total, on_progress, batch_rows, on_save=None):
    """Read a query in batches and insert it. Progress follows rows read.

    on_save(saved, total) is called while the batches are written into the table.
    """
    import pyarrow as pa
    import pyarrow.parquet as pq

    if table not in ("quant_raw", "tracking_stage"):
        raise ValueError("Unexpected load table.")
    directory = Path(tempfile.mkdtemp(prefix="bskuw-load-"))
    parts = []
    part_rows = []
    retrieved = 0
    try:
        with db.scan(sql, params) as connection:
            reader = connection.fetch_record_batch(batch_rows)
            while True:
                try:
                    batch = reader.read_next_batch()
                except StopIteration:
                    break
                if not batch.num_rows:
                    continue
                part = directory / "part-{0}.parquet".format(len(parts))
                pq.write_table(pa.Table.from_batches([batch]), str(part))
                parts.append(str(part))
                part_rows.append(batch.num_rows)
                retrieved += batch.num_rows
                if on_progress is not None:
                    if total:
                        on_progress(min(retrieved, total), total)
                    else:
                        on_progress(retrieved, None)
        if parts:
            expected = total or retrieved
            saved = 0
            if on_save is not None:
                on_save(0, expected)
            for part, rows in zip(parts, part_rows):
                db.execute(
                    "INSERT INTO {table} SELECT * FROM read_parquet(?)".format(table=table),
                    [str(part)],
                )
                saved += rows
                if on_save is not None:
                    on_save(min(saved, expected), expected)
    finally:
        shutil.rmtree(str(directory), ignore_errors=True)
    return retrieved


def _count_csv_rows(path, on_bytes=None):
    """Count data rows by newlines. A header row is not included."""
    total_bytes = path.stat().st_size
    seen = 0
    newlines = 0
    last = b""
    with path.open("rb") as handle:
        while True:
            blob = handle.read(8 * 1024 * 1024)
            if not blob:
                break
            newlines += blob.count(b"\n")
            last = blob[-1:]
            seen += len(blob)
            if on_bytes is not None:
                on_bytes(seen, total_bytes)
    rows = newlines if last == b"\n" else newlines + 1
    return max(rows - 1, 0)


def _xlsx_data_rows(path):
    """Rows under the header, from the sheet dimension record.

    Opening the workbook scans every cell, which is slower than the load itself.
    The dimension is a few bytes at the start of the sheet. None means it was
    missing, so the load starts without a separate count.
    """
    import xml.etree.ElementTree as ET

    main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    office_rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    try:
        with zipfile.ZipFile(path) as archive:
            workbook = ET.fromstring(archive.read("xl/workbook.xml"))
            rels = ET.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
            targets = {}
            for node in rels:
                rid = node.attrib.get("Id")
                target = (node.attrib.get("Target") or "").replace("\\", "/")
                if not rid or not target:
                    continue
                if target.startswith("/"):
                    target = target.lstrip("/")
                elif not target.startswith("xl/"):
                    target = "xl/" + target
                targets[rid] = target
            chosen = None
            for sheet in workbook.iter("{%s}sheet" % main):
                rid = sheet.attrib.get("{%s}id" % office_rel)
                sheet_path = targets.get(rid)
                if not sheet_path:
                    continue
                if chosen is None:
                    chosen = sheet_path
                if sheet.attrib.get("name") == "Export":
                    chosen = sheet_path
                    break
            if not chosen or chosen not in archive.namelist():
                return None
            return _sheet_dimension_rows(archive, chosen)
    except Exception:
        return None


def _sheet_dimension_rows(archive, sheet_path):
    import re

    pattern = re.compile(
        br"dimension[^>]*ref=[\"']([A-Za-z]+)(\d+)(?::([A-Za-z]+)(\d+))?[\"']"
    )
    with archive.open(sheet_path) as handle:
        blob = b""
        while len(blob) < 1024 * 1024:
            chunk = handle.read(65536)
            if not chunk:
                break
            blob += chunk
            if b"sheetData" in blob and b"dimension" in blob:
                break
    match = pattern.search(blob)
    if not match:
        return None
    last_row = int(match.group(4) or match.group(2))
    if last_row <= 1 or last_row >= 1048576:
        return None
    return last_row - 1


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
