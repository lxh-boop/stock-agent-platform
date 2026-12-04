"""Raw Tushare history used to calculate the registered ranker's daily factors."""
from __future__ import annotations

import gzip
from collections import Counter
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

import pandas as pd
from psycopg import sql

from core.market_scope import validate_source_schema
from core.tushare_cache import iter_source_chunks, trade_dates

FEEDS = ("daily_basic", "moneyflow", "margin_detail", "index_daily", "moneyflow_hsgt")
REQUIRED = {"daily_basic", "moneyflow", "index_daily"}


class RankingRawStore:
    """Each (feed, trading day) is one compressed CSV preserving the provider's decimal text."""

    def __init__(self, conn, schema):
        self.conn = conn
        self.schema = validate_source_schema(schema)
        self.table = sql.Identifier(schema, "ranking_raw_day")

    def _install(self):
        self.conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                          ("ranking-raw:" + self.schema,))
        exists = self.conn.execute("SELECT to_regclass(%s) IS NOT NULL AS present",
                                   (self.table.as_string(self.conn),)).fetchone()["present"]
        if not exists:
            self.conn.execute(sql.SQL("""CREATE TABLE {} (
                feed text NOT NULL, trade_date date NOT NULL, row_count integer NOT NULL CHECK(row_count>0),
                csv_header text NOT NULL, csv_gzip bytea NOT NULL, PRIMARY KEY(feed,trade_date))""").format(self.table))

    def _upsert(self, feed, day, count, csv_bytes):
        header = csv_bytes[:csv_bytes.index(b"\n")].decode("utf8")
        payload = gzip.compress(csv_bytes, compresslevel=3, mtime=0)
        self.conn.execute(sql.SQL("""INSERT INTO {} AS old (feed,trade_date,row_count,csv_header,csv_gzip)
            VALUES (%s,%s,%s,%s,%s) ON CONFLICT (feed,trade_date) DO UPDATE SET
            row_count=excluded.row_count,csv_header=excluded.csv_header,csv_gzip=excluded.csv_gzip
            WHERE old.csv_gzip IS DISTINCT FROM excluded.csv_gzip""").format(self.table),
            (feed, day, count, header, payload))

    def _write_chunks(self, feed, chunks):
        # A stock-sorted legacy file can distribute one trading day across many chunks.
        # Spooling one feed at a time keeps the bootstrap memory bound independent of its length.
        counts = Counter()
        with TemporaryDirectory(prefix="rank-input-") as spool:
            for chunk in chunks:
                if chunk.empty:
                    continue
                compact = chunk["trade_date"].astype(str).str.replace("-", "", regex=False)
                if not compact.str.fullmatch(r"[0-9]{8}").all():
                    raise ValueError("invalid_ranking_raw_date")
                for day, group in chunk.assign(trade_date=compact).groupby("trade_date", sort=False):
                    path = Path(spool) / day
                    group.to_csv(path, mode="a", header=day not in counts, index=False,
                                 encoding="utf8", lineterminator="\n")
                    counts[day] += len(group)
            for day, count in counts.items():
                self._upsert(feed, day, count, (Path(spool) / day).read_bytes())

    def sync_day(self, signal_date: str, *, history_dir: Path,
                 frames: dict[str, pd.DataFrame] | None = None, lookback: int = 400) -> dict[str, int]:
        """Bootstrap the available model window once, then update only the signal day's inputs."""
        day = pd.Timestamp(signal_date).strftime("%Y%m%d")
        directory = Path(history_dir)
        if frames is not None:
            missing = [feed for feed in sorted(REQUIRED) if feed not in frames or frames[feed].empty]
            if missing:
                raise ValueError("missing_ranking_raw_day:" + day + ":" + ",".join(missing))
        # Direct provider frames own the entire target day, including an explicitly empty optional feed.
        history_end = day if frames is None else (pd.Timestamp(day) - pd.Timedelta(days=1)).strftime("%Y%m%d")
        with self.conn.transaction():
            self._install()
            bootstrap = not self.source_exists(Path("daily_basic.csv"))
            low = day
            if bootstrap:
                dates = trade_dates(directory / "daily_basic.csv")
                sessions = sorted({d for d in dates if d < day} | {day})
                if len(sessions) == 1:
                    raise ValueError("ranking_raw_bootstrap_history_missing:" + day)
                low = sessions[-max(251, lookback):][0]
            for feed in FEEDS:
                if bootstrap or frames is None:
                    chunks = iter_source_chunks(directory / (feed + ".csv"), start_date=low, end_date=history_end)
                    self._write_chunks(feed, chunks)
                if frames is not None and feed in frames:
                    frame = frames[feed]
                    if frame.empty:
                        self.conn.execute(sql.SQL("DELETE FROM {} WHERE feed=%s AND trade_date=%s")
                                          .format(self.table), (feed, day))
                        continue
                    if not frame["trade_date"].astype(str).str.replace("-", "", regex=False).eq(day).all():
                        raise ValueError("unexpected_ranking_raw_date:" + feed)
                    csv_bytes = frame.assign(trade_date=day).to_csv(index=False, lineterminator="\n").encode("utf8")
                    self._upsert(feed, day, len(frame), csv_bytes)
            stored = self.conn.execute(sql.SQL("SELECT feed,row_count FROM {} WHERE trade_date=%s")
                                       .format(self.table), (day,)).fetchall()
            counts = {r["feed"]: r["row_count"] for r in stored}
            missing = REQUIRED - counts.keys()
            if missing:
                raise ValueError("missing_ranking_raw_day:" + day + ":" + ",".join(sorted(missing)))
        return {feed: counts.get(feed, 0) for feed in FEEDS}

    def recent_dates(self, end_date, limit):
        rows = self.conn.execute(sql.SQL("""SELECT trade_date FROM {} WHERE feed='daily_basic'
            AND trade_date<=%s ORDER BY trade_date DESC LIMIT %s""").format(self.table),
            (end_date, limit)).fetchall()
        return [row["trade_date"].strftime("%Y%m%d") for row in rows]

    def source_exists(self, path):
        return self.conn.execute(sql.SQL("SELECT 1 FROM {} WHERE feed=%s LIMIT 1").format(self.table),
                                 (path.stem,)).fetchone() is not None

    def read_window(self, path, start_date, end_date, columns=None):
        """Stream bounded blocks and parse the same decimal text with the file reader's dtypes."""
        frames = []
        buffer = BytesIO()
        header = None
        dtype = {"trade_date": str, "ts_code": str}

        def flush():
            buffer.seek(0)
            frames.append(pd.read_csv(buffer, dtype=dtype, usecols=columns))
            buffer.seek(0)
            buffer.truncate()

        statement = sql.SQL("""SELECT csv_gzip FROM {} WHERE feed=%s AND trade_date BETWEEN %s AND %s
                               ORDER BY trade_date""").format(self.table)
        with self.conn.cursor() as cursor:
            for row in cursor.stream(statement, (path.stem, start_date, end_date), binary=True):
                first, newline, body = gzip.decompress(row["csv_gzip"]).partition(b"\n")
                if buffer.tell() and (first != header or buffer.tell() >= 2 * 1024 * 1024):
                    flush()
                if not buffer.tell():
                    header = first
                    buffer.write(first + newline)
                buffer.write(body)
        if buffer.tell():
            flush()
        if frames:
            return pd.concat(frames, ignore_index=True)
        # An optional feed may exist only outside this window. Keep its source header.
        row = self.conn.execute(sql.SQL("SELECT csv_header FROM {} WHERE feed=%s ORDER BY trade_date DESC LIMIT 1").format(self.table),
                                (path.stem,), binary=True).fetchone()
        if not row:
            raise RuntimeError("ranking_raw_source_missing:" + path.stem)
        return pd.read_csv(BytesIO(row["csv_header"].encode("utf8")), dtype=dtype, usecols=columns, nrows=0)
