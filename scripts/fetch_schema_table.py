#!/usr/bin/env python3
"""Fetch schema tables from Google Sheet tabs and save them as CSV.

Each schema gets one config file under ``config/schemas/``:

    schema_name: Patch-seq              # -> docs/schemas/Patch-seq/
    gsheet_id: "1KrYMnW..."
    description_row: true               # row 2 explains the columns (BICAN template); dropped
    tabs:
      - name: Fields v0.1
        gid: "123"
        output: Patch-seq.csv           # optional; see below
      - name: Classes
        gid: "456"

A single ``tab:`` mapping (instead of ``tabs:``) still works. ``output``
defaults to ``<schema_name>.csv`` for the first tab and
``<schema_name>_<tab name>.csv`` for the others. ``description_row`` can also
be set per tab.

The tab is exported unauthenticated, so the sheet must be link-shared
("anyone with the link can view").

What is removed, so that only the schema itself is published:

- schemasheets directive rows (first cell starts with ``>``); their count varies
  by tab, so every such row is removed rather than a fixed number of lines;
- the row explaining the columns, when ``description_row`` is true;
- review and working columns: any column whose name starts with ``Review:``,
  and ``Notes``, ``Definition Source``, ``Data Source`` and ``Source``
  (see docs/templates/README.md). A config can keep some of them with
  ``keep_columns: [Notes]``.

Usage:
    python3 scripts/fetch_schema_table.py --all
    python3 scripts/fetch_schema_table.py --schema Cell-Taxonomy
    python3 scripts/fetch_schema_table.py --config config/schemas/foo.yaml
"""

from __future__ import annotations

import argparse
import csv
import io
import sys
import urllib.error
import urllib.request
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = ROOT / "config" / "schemas"
SCHEMA_DIR = ROOT / "docs" / "schemas"

EXPORT_URL = "https://docs.google.com/spreadsheets/d/{gsheet_id}/export?format=csv&gid={gid}"

REQUIRED_KEYS = ("schema_name", "gsheet_id")

# Columns that help review or modeling but are not part of the published schema
DROPPED_COLUMNS = ("Notes", "Definition Source", "Data Source", "Source")
DROPPED_PREFIXES = ("Review:",)


class ConfigError(Exception):
    """A config file is missing something or says something impossible."""


def load_config(path: Path) -> dict:
    """Read one config file and check it has what we need."""
    try:
        cfg = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path}: not valid YAML: {exc}") from exc

    if not isinstance(cfg, dict):
        raise ConfigError(f"{path}: expected a mapping at the top level")

    missing = [k for k in REQUIRED_KEYS if not cfg.get(k)]
    if missing:
        raise ConfigError(f"{path}: missing required key(s): {', '.join(missing)}")

    if ("tab" in cfg) == ("tabs" in cfg):
        raise ConfigError(f"{path}: give either 'tab' (one tab) or 'tabs' (a list), not both or neither")
    tabs = [cfg["tab"]] if "tab" in cfg else cfg["tabs"]
    if not isinstance(tabs, list) or not tabs:
        raise ConfigError(f"{path}: 'tabs' must be a non-empty list")
    for tab in tabs:
        if not isinstance(tab, dict) or not tab.get("gid"):
            raise ConfigError(f"{path}: every tab must be a mapping with a 'gid'")
    outputs = [tab_output(cfg["schema_name"], tab, i) for i, tab in enumerate(tabs)]
    if len(set(outputs)) != len(outputs):
        raise ConfigError(f"{path}: two tabs would write the same file: {outputs}")
    keep = cfg.get("keep_columns", [])
    if not isinstance(keep, list):
        raise ConfigError(f"{path}: 'keep_columns' must be a list of column names")
    cfg["_tabs"] = tabs

    name = cfg["schema_name"]
    if "/" in name or name in (".", ".."):
        raise ConfigError(f"{path}: schema_name {name!r} must be a single directory name")

    cfg["_path"] = path
    return cfg


def download_csv(gsheet_id: str, gid: str) -> str:
    """Export one tab as CSV text."""
    url = EXPORT_URL.format(gsheet_id=gsheet_id, gid=gid)
    try:
        with urllib.request.urlopen(url, timeout=60) as resp:
            raw = resp.read()
            content_type = resp.headers.get("Content-Type", "")
    except urllib.error.HTTPError as exc:
        raise ConfigError(
            f"export failed with HTTP {exc.code} for gid={gid}. "
            "Check the gsheet_id/gid, and that the sheet is link-shared."
        ) from exc
    except urllib.error.URLError as exc:
        raise ConfigError(f"could not reach Google Sheets: {exc.reason}") from exc

    # A sheet that is not link-shared answers 200 with a sign-in HTML page.
    # Writing that to a .csv would look like success, so refuse it explicitly.
    if "text/csv" not in content_type:
        raise ConfigError(
            f"expected text/csv for gid={gid} but got {content_type!r}. "
            "The sheet is most likely not shared as 'anyone with the link can view'."
        )

    return raw.decode("utf-8")


def tab_output(schema_name: str, tab: dict, index: int) -> str:
    if tab.get("output"):
        return tab["output"]
    if index == 0:
        return f"{schema_name}.csv"
    label = "".join(c if c.isalnum() or c in "-_." else "_" for c in str(tab.get("name", tab["gid"])))
    return f"{schema_name}_{label}.csv"


def is_dropped(column: str, keep: list[str]) -> bool:
    name = column.strip()
    if name in keep:
        return False
    return name in DROPPED_COLUMNS or name.startswith(DROPPED_PREFIXES)


def drop_columns(rows: list[list[str]], keep: list[str]) -> tuple[list[list[str]], list[str]]:
    """Remove review and working columns. Returns (rows, names of dropped columns)."""
    header = rows[0]
    kept_idx = [i for i, col in enumerate(header) if not is_dropped(col, keep)]
    dropped = [header[i] for i in range(len(header)) if i not in kept_idx]
    return [[row[i] if i < len(row) else "" for i in kept_idx] for row in rows], dropped


def drop_empty_rows(rows: list[list[str]]) -> list[list[str]]:
    """Rows left with no value once the review columns are gone (e.g. a pure comment row)."""
    return [rows[0]] + [r for r in rows[1:] if any(c.strip() for c in r)]


def strip_directive_rows(text: str) -> tuple[list[list[str]], int]:
    """Drop every row whose first cell starts with '>'. Returns (rows, dropped)."""
    rows = list(csv.reader(io.StringIO(text)))
    kept = [r for r in rows if not (r and r[0].lstrip().startswith(">"))]
    return kept, len(rows) - len(kept)


def write_csv(rows: list[list[str]], dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with dest.open("w", newline="", encoding="utf-8") as fh:
        csv.writer(fh, lineterminator="\n").writerows(rows)


def fetch_tab(cfg: dict, tab: dict, index: int) -> Path:
    name = cfg["schema_name"]
    dest = SCHEMA_DIR / name / tab_output(name, tab, index)
    label = tab.get("name", tab["gid"])

    text = download_csv(str(cfg["gsheet_id"]), str(tab["gid"]))
    rows, directives = strip_directive_rows(text)
    if not rows:
        raise ConfigError(f"{cfg['_path']}: tab {label} produced no rows after stripping")

    description = tab.get("description_row", cfg.get("description_row", False))
    if description:
        if len(rows) < 2:
            raise ConfigError(f"{cfg['_path']}: tab {label} has no description row to drop")
        rows = [rows[0]] + rows[2:]

    rows, dropped_cols = drop_columns(rows, cfg.get("keep_columns", []))
    rows = drop_empty_rows(rows)
    if len(rows) < 2:
        raise ConfigError(
            f"{cfg['_path']}: tab {label} left only a header row -- no data. "
            "Check the gid points at the intended tab."
        )

    write_csv(rows, dest)
    removed = [f"{directives} directive row(s)"] + (["the description row"] if description else [])
    if dropped_cols:
        removed.append("columns " + ", ".join(dropped_cols))
    print(
        f"{name}: tab {label} -> {dest.relative_to(ROOT)} "
        f"({len(rows) - 1} rows, {len(rows[0])} columns; removed {'; '.join(removed)})"
    )
    return dest


def fetch(cfg: dict) -> list[Path]:
    return [fetch_tab(cfg, tab, i) for i, tab in enumerate(cfg["_tabs"])]


def collect_configs(args: argparse.Namespace) -> list[dict]:
    if args.config:
        paths = [Path(args.config)]
    else:
        if not CONFIG_DIR.is_dir():
            raise ConfigError(f"no config directory at {CONFIG_DIR.relative_to(ROOT)}")
        paths = sorted(p for p in CONFIG_DIR.iterdir() if p.suffix in (".yaml", ".yml"))
        if not paths:
            raise ConfigError(f"no .yaml config files in {CONFIG_DIR.relative_to(ROOT)}")

    configs = [load_config(p) for p in paths]

    if args.schema:
        configs = [c for c in configs if c["schema_name"] == args.schema]
        if not configs:
            known = ", ".join(sorted(load_config(p)["schema_name"] for p in paths))
            raise ConfigError(f"no config with schema_name {args.schema!r}. Known: {known}")

    return configs


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--all", action="store_true", help="fetch every config in config/schemas/")
    group.add_argument("--schema", help="fetch only the config with this schema_name")
    group.add_argument("--config", help="fetch this one config file")
    args = parser.parse_args()

    try:
        configs = collect_configs(args)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    failures = 0
    for cfg in configs:
        try:
            fetch(cfg)
        except ConfigError as exc:
            print(f"error: {cfg['schema_name']}: {exc}", file=sys.stderr)
            failures += 1

    if failures:
        print(f"{failures} of {len(configs)} schema(s) failed", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
