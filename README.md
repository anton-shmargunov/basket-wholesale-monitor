# Basket-Wholesale Monitor (BWM)

Local Streamlit app for Basket-Wholesale Monitor. It keeps a DuckDB file on this machine and does not upload the quant report or the database password to GitHub.

## Run

From this folder, with Python 3.9:

```text
pip install -r requirements.txt
streamlit run app.py
```

Open the Data page and load a tracking basket export (`.xlsx` or `.csv`). The sample file next to this project is filled in as the default path when it is present.

Loaded tables live in `data/bskuw.duckdb`. That file is gitignored.

## What each source contributes

Tracking basket report, columns `year_week`, `basket`, `product BS`, `SKU`, `StockQty_W`, and `grade` when the file has it. Grade is `A` or `B`. One SKU can have both. Reloading a file replaces every week that file contains. Rows whose SKU does not start with `SKU` are dropped. `StockQty_W` is a weekly snapshot: the Basket SKUs page sums it across baskets for the one week you select, and across grades unless Grade is set.

Quant CSV supplies both the SKU attribute table and wholesale sales. Give a file path. The file is about 2 GB, so it is not sent through the browser upload. SKU attributes kept are `SKU`, `Internal Category`, `Product Name`, `Condition`, `Brand`, `Model`, `Size`, `Section`, `Aspect`, `Rim`, `Tread`, `Majority`, one row per SKU. If several quant rows share a SKU, the most common value of each attribute is kept.

A tire whose `Location` contains `Saleable` is kept as its own row: `ID`, `SKU`, `Majority`, `Location`, and sales order number. That is the quant snapshot on the file's date, so the count can differ from `StockQty_W`. Grade A is `No Repair` and `Minor Repair`. Grade B is `Major Repair` and `Close to Sidewall`. The Basket SKUs page shows the count and the ID list for the SKU you enter. Reload the quant file or Clear Data to fill this table.

A wholesale sale is one tire whose `Location` is `Physical Locations / FRD / Utilisation Scrap`. Each sale keeps its `Majority`. Grade A counts `No Repair` and `Minor Repair`. Grade B counts `Major Repair` and `Close to Sidewall`. A blank sales order date or number does not exclude it. Reload the quant file after this change so Majority is stored on each sale. Loading a quant file replaces the wholesale table and stores the latest `Incoming date to saleable location` in the whole file, including rows that are not wholesale. A time may include fractional seconds, such as `2021-11-02 21:19:18.443852`. The Basket SKUs page and the Wholesale page both count wholesale tires and filter that date. An empty start date means no lower bound, and an empty end date means no upper bound. The preset list is empty, last week, last month, and last year. Those three end on that latest incoming date and cover 7, 30, and 365 days. SKU, Brand, Size, Section, Aspect, and Rim match the whole value. Name matches any part of the name. A sale counts for a basket when its SKU is in that basket in the selected tracking week. Filters stay filled when you switch pages.

Clear Data is the MySQL database `clear_data`. Loading it replaces the same SKU, wholesale, and saleable tables as the quant file. One `clear_quant` row is one tire. The incoming date is `input_date`. The sales order number is `clear_sale_order.name`. Location names come from `clear_location.name`. Copy `.streamlit/secrets.toml.example` to `.streamlit/secrets.toml` and fill in host, port, user, password, and database under `[mysql]`. `secrets.toml` is gitignored. A user-level `.streamlit/secrets.toml` is also read.

## Pages

- Home — row counts and which weeks are loaded.
- Data — load tracking, the quant file, or Clear Data.
- Basket SKUs — SKUs for one or more baskets, grouped by SKU, size, brand, name, or basket, with stock and a wholesale count. Filters include SKU, size, brand, name, grade, sales order number, and a wholesale min and max. Saleable tires from the quant report or Clear Data appear with their IDs beside the tracking stock.
- Wholesale — count wholesale sales by SKU, size, brand, name, or basket, for a sales-order date range.

## Streamlit Community Cloud

This repo is the code only. Community Cloud cannot hold the 2 GB quant file, and it cannot reach a private MySQL host. Keep running the app locally until those sources are replaced by a small extract the cloud app can read.
