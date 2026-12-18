r"""
One-time idempotent migration script to import Neon PostgreSQL `.sql` backups
from `D:\TG bot\Neon DB backup` into Turso (`libsql` / SQLite).

Usage:
    python import_neon_backups.py
    python import_neon_backups.py --dir "D:\TG bot\Neon DB backup"
"""

import os
import sys
import asyncio
import logging
import argparse
from pathlib import Path

from dotenv import load_dotenv

import database as db

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("import_neon_backups")

DEFAULT_BACKUP_DIR = Path(r"D:\TG bot\Neon DB backup")

# Tables where existing rows should be updated/replaced on conflict
REPLACE_TABLES = {
    "bot_settings",
    "chat_settings",
    "required_channels",
    "templates",
}

# Tables to import first (parent tables for foreign keys)
PRIORITY_TABLES = ["achievements"]


def _unescape_pg_string(raw: str, is_escape_string: bool) -> str:
    """Unescapes PostgreSQL `'...'` or `E'...'` string content."""
    if not is_escape_string:
        return raw.replace("''", "'")

    out: list[str] = []
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if ch == "'" and i + 1 < n and raw[i + 1] == "'":
            out.append("'")
            i += 2
        elif ch == "\\" and i + 1 < n:
            nxt = raw[i + 1]
            if nxt == "n":
                out.append("\n")
            elif nxt == "r":
                out.append("\r")
            elif nxt == "t":
                out.append("\t")
            elif nxt == "b":
                out.append("\b")
            elif nxt == "f":
                out.append("\f")
            elif nxt == "\\":
                out.append("\\")
            elif nxt == "'":
                out.append("'")
            elif nxt == '"':
                out.append('"')
            else:
                out.append(nxt)
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _split_sql_statements(content: str) -> list[str]:
    """
    Splits a `.sql` file into individual statements, respecting `--` comments
    and `'...'` / `E'...'` string literals (including multiline strings).
    """
    statements: list[str] = []
    buf: list[str] = []
    i = 0
    n = len(content)
    in_string = False

    while i < n:
        ch = content[i]

        if not in_string:
            # Skip single-line comments
            if ch == "-" and i + 1 < n and content[i + 1] == "-":
                nl = content.find("\n", i)
                if nl == -1:
                    break
                i = nl + 1
                continue

            if ch == "'":
                in_string = True
                buf.append(ch)
                i += 1
                continue

            if ch == ";":
                stmt = "".join(buf).strip()
                if stmt:
                    statements.append(stmt)
                buf.clear()
                i += 1
                continue

            buf.append(ch)
            i += 1
        else:
            buf.append(ch)
            if ch == "\\":
                if i + 1 < n:
                    buf.append(content[i + 1])
                    i += 2
                else:
                    i += 1
            elif ch == "'":
                if i + 1 < n and content[i + 1] == "'":
                    buf.append("'")
                    i += 2
                else:
                    in_string = False
                    i += 1
            else:
                i += 1

    tail = "".join(buf).strip()
    if tail:
        statements.append(tail)
    return statements


def _parse_values_tuple(values_str: str) -> list:
    """Parses the comma-separated expressions inside `VALUES (...)`."""
    values: list = []
    i = 0
    n = len(values_str)

    while i < n:
        while i < n and values_str[i].isspace():
            i += 1
        if i >= n:
            break

        # E'...' or '...' string literal
        is_escape = False
        if (values_str[i] in ("E", "e")) and i + 1 < n and values_str[i + 1] == "'":
            is_escape = True
            i += 1

        if values_str[i] == "'":
            i += 1  # skip opening quote
            start = i
            while i < n:
                ch = values_str[i]
                if is_escape and ch == "\\":
                    i += 2
                elif ch == "'":
                    if i + 1 < n and values_str[i + 1] == "'":
                        i += 2
                    else:
                        break
                else:
                    i += 1
            raw_str = values_str[start:i]
            i += 1  # skip closing quote
            values.append(_unescape_pg_string(raw_str, is_escape))
        else:
            # Unquoted token: NULL, TRUE, FALSE, number
            start = i
            while i < n and values_str[i] != ",":
                i += 1
            token = values_str[start:i].strip()
            upper = token.upper()
            if upper == "NULL":
                values.append(None)
            elif upper == "TRUE":
                values.append(1)
            elif upper == "FALSE":
                values.append(0)
            else:
                try:
                    values.append(int(token))
                except ValueError:
                    try:
                        values.append(float(token))
                    except ValueError:
                        values.append(token)

        while i < n and values_str[i].isspace():
            i += 1
        if i < n and values_str[i] == ",":
            i += 1

    return values


def _parse_insert_statement(stmt: str) -> tuple[str, list[str], list] | None:
    """
    Parses `INSERT INTO "public"."<table>" ("c1", "c2") VALUES (...)`
    into `(table_name, columns, values)`.
    """
    upper = stmt.upper()
    if not upper.startswith("INSERT INTO"):
        return None

    # Find VALUES keyword outside quotes
    val_idx = -1
    i = 0
    n = len(stmt)
    in_str = False
    while i < n:
        ch = stmt[i]
        if ch == "'":
            in_str = not in_str
            i += 1
            continue
        if in_str:
            if ch == "\\":
                i += 2
            else:
                i += 1
            continue
        if stmt[i:i + 6].upper() == "VALUES" and (i == 0 or not stmt[i - 1].isalnum()):
            val_idx = i
            break
        i += 1

    if val_idx == -1:
        return None

    header = stmt[:val_idx].strip()
    rest = stmt[val_idx + 6:].strip()

    # Extract columns from (...) at end of header
    col_open = header.rfind("(")
    col_close = header.rfind(")")
    if col_open == -1 or col_close == -1 or col_close < col_open:
        return None

    table_part = header[len("INSERT INTO"):col_open].strip()
    table_name = table_part.split(".")[-1].strip().strip('"').strip("'")

    cols_raw = header[col_open + 1:col_close]
    columns = [c.strip().strip('"').strip("'") for c in cols_raw.split(",") if c.strip()]

    # Extract VALUES (...)
    if not rest.startswith("(") or not rest.endswith(")"):
        return None
    values = _parse_values_tuple(rest[1:-1])

    if len(columns) != len(values):
        raise ValueError(
            f"Column/value count mismatch for {table_name}: {len(columns)} cols vs {len(values)} vals"
        )

    return table_name, columns, values


def _extract_table_name_from_filename(path: Path) -> str:
    # e.g., public.chat_settings.loaded-rows.sql -> chat_settings
    name = path.name
    if name.startswith("public."):
        name = name[len("public."):]
    if name.endswith(".loaded-rows.sql"):
        name = name[:-len(".loaded-rows.sql")]
    elif name.endswith(".sql"):
        name = name[:-len(".sql")]
    return name


async def import_backups(backup_dir: Path) -> int:
    if not os.environ.get("TURSO_DATABASE_URL") or not os.environ.get("TURSO_AUTH_TOKEN"):
        logger.error("TURSO_DATABASE_URL and TURSO_AUTH_TOKEN must be set in the environment.")
        return 1

    if not backup_dir.exists() or not backup_dir.is_dir():
        logger.error(f"Backup directory does not exist: {backup_dir}")
        return 1

    logger.info("Ensuring Turso database schema exists via setup_database()...")
    await db.setup_database()

    sql_files = list(backup_dir.glob("*.sql"))
    if not sql_files:
        logger.warning(f"No .sql files found in {backup_dir}")
        return 0

    # Sort so priority parent tables (e.g., achievements) are imported first
    def _sort_key(p: Path):
        tname = _extract_table_name_from_filename(p)
        if tname in PRIORITY_TABLES:
            return (0, PRIORITY_TABLES.index(tname), tname)
        return (1, 0, tname)

    sql_files.sort(key=_sort_key)

    conn = db._get_conn_sync()
    if conn is None:
        logger.error("Could not connect to Turso database.")
        return 1

    # Verify which tables exist in Turso
    existing_tables = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }

    summary: list[tuple[str, int, int]] = []

    for sql_file in sql_files:
        expected_table = _extract_table_name_from_filename(sql_file)
        content = sql_file.read_text(encoding="utf-8")
        statements = _split_sql_statements(content)

        total_rows = 0
        imported_rows = 0

        for idx, stmt in enumerate(statements, start=1):
            try:
                parsed = _parse_insert_statement(stmt)
                if parsed is None:
                    continue
                total_rows += 1
                table_name, columns, values = parsed

                if table_name not in existing_tables:
                    logger.warning(
                        f"[{sql_file.name}] Skipping row {idx}: table '{table_name}' does not exist in Turso."
                    )
                    continue

                verb = "INSERT OR REPLACE" if table_name in REPLACE_TABLES else "INSERT OR IGNORE"
                col_sql = ", ".join(f'"{c}"' for c in columns)
                placeholders = ", ".join("?" for _ in columns)
                sql = f'{verb} INTO "{table_name}" ({col_sql}) VALUES ({placeholders})'

                conn.execute(sql, tuple(values))
                imported_rows += 1
            except Exception as e:
                logger.error(
                    f"[{sql_file.name}] Failed row {idx} (table={expected_table}): {e}"
                )

        conn.commit()
        summary.append((expected_table, imported_rows, total_rows))

    await db.close_db()

    print("\n=== Neon -> Turso Import Summary ===")
    for table, ok, total in summary:
        print(f"  {table:<24} imported {ok}/{total} rows")
    print("====================================\n")
    return 0


def main():
    parser = argparse.ArgumentParser(description="Import Neon SQL backups into Turso.")
    parser.add_argument(
        "--dir",
        type=Path,
        default=DEFAULT_BACKUP_DIR,
        help=f"Directory containing Neon .sql backup files (default: {DEFAULT_BACKUP_DIR})",
    )
    args = parser.parse_args()
    exit_code = asyncio.run(import_backups(args.dir))
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
