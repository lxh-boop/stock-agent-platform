"""Byte-range index for immutable, code/date-sorted raw quote snapshots.

The CSV remains a normal historical export. Only its changing tail is decoded
during a routine daily merge; scoring and Alpha158 can seek individual stocks.
"""
from __future__ import annotations

from bisect import bisect_left
from contextlib import contextmanager
import csv
from datetime import date
import errno
import io
import json
import os
from pathlib import Path
import sqlite3

import pandas as pd

from core.alpha158_contract import LOOKBACK_ROWS, as_date, retention_cutoff
from factor_history import _replace_file


def index_path(raw: Path) -> Path:
    return raw.with_suffix('.offsets.sqlite3')


def _identity(raw: Path):
    st = raw.stat()
    return [st.st_size, st.st_mtime_ns]


@contextmanager
def read_index(raw: Path):
    index = index_path(raw)
    db = None
    meta = None
    if raw.is_file() and index.is_file():
        try:
            db = sqlite3.connect(index.resolve().as_uri() + '?mode=ro', uri=True)
            row = db.execute('SELECT payload FROM metadata').fetchone()
            candidate = json.loads(row[0])
            if candidate['format'] == 1 and candidate['identity'] == _identity(raw):
                meta = candidate
        except (sqlite3.DatabaseError, ValueError, TypeError, KeyError):
            # Either a legacy export or a crash between the atomic CSV/index renames.
            meta = None
    try:
        yield (db, meta) if meta is not None else (None, None)
    finally:
        if db is not None:
            db.close()


def _new_db(path):
    db = sqlite3.connect(path)
    db.execute('CREATE TABLE stocks (code TEXT PRIMARY KEY, start INTEGER, entries TEXT, dirty TEXT)')
    db.execute('CREATE TABLE metadata (payload TEXT)')
    return db


def _put(db, code, start, entries, dirty):
    db.execute('INSERT INTO stocks VALUES (?,?,?,?)',
               (code, start, json.dumps(entries, separators=(',', ':')), dirty))


def _finish(db, raw, pool, day, base):
    meta = {'format': 1, 'identity': _identity(raw), 'pool': pool,
            'as_of': str(day), 'base_signal': base}
    db.execute('INSERT INTO metadata VALUES (?)', (json.dumps(meta),))
    db.commit()


def _read_entries(data: bytes, code: str):
    # csv.reader handles commas, quotes and line breaks in security names.
    stream = io.BytesIO(data)
    rows = csv.reader(iter(lambda: stream.readline().decode('utf8'), ''))
    entries = []
    offset = 0
    for fields in rows:
        if fields[1] != code:
            raise ValueError('raw_history_index_unexpected_code')
        end = stream.tell()
        entries.append((fields[0][:10], end - offset))
        offset = end
    return entries


def build_index(raw: Path, pool: dict, day: date):
    """Index older exports once. An initial index never claims a known prior factor state."""
    def write(destination):
        db = _new_db(destination)
        try:
            with raw.open('rb') as stream:
                rows = csv.reader(iter(lambda: stream.readline().decode('utf8'), ''))
                header = next(rows)
                if header[:2] != ['date', 'code']:
                    raise ValueError('raw_history_index_unexpected_header')
                start = previous = stream.tell()
                stock = None
                entries = []
                for fields in rows:
                    end = stream.tell()
                    current = fields[1]
                    if stock is not None and current != stock:
                        _put(db, stock, start, entries, None)
                        start, entries = previous, []
                    entries.append((fields[0][:10], end - previous))
                    stock, previous = current, end
                if stock is not None:
                    _put(db, stock, start, entries, None)
            _finish(db, raw, pool, day, None)
        finally:
            db.close()
    _replace_file(index_path(raw), write)


def _frame(source, header, start, length):
    source.seek(start)
    return pd.read_csv(io.BytesIO(header + source.read(length)), dtype={'code': str, 'name': str},
                       float_precision='round_trip')


def _copy_bytes(source, destination, start, length):
    """Transfer a retained prefix without parsing price rows into the Python heap."""
    source.seek(start)
    remaining = length
    copy = getattr(os, 'copy_file_range', None)
    while remaining:
        count = min(remaining, 2**20)
        if copy is not None:
            try:
                copied = copy(source.fileno(), destination.fileno(), count)
            except OSError as exc:
                if exc.errno not in (errno.ENOSYS, errno.EINVAL, errno.EXDEV, errno.EOPNOTSUPP):
                    raise
                copy = None
                continue
        else:
            copied = destination.write(source.read(count))
        if copied <= 0:
            raise OSError('short raw history copy')
        remaining -= copied


def _first_change(old, new):
    if new.empty:
        return None
    old = old.copy()
    old['date'] = pd.to_datetime(old['date'])
    a, b = old.set_index('date'), new.set_index('date')
    prior = a.reindex(index=b.index, columns=b.columns)
    matches = (prior.eq(b) | (prior.isna() & b.isna())).all(axis=1) & b.index.isin(a.index)
    return str(b.index[~matches].min().date()) if not matches.all() else None


def indexed_merge(raw, db, meta, pool, day, keep_from, requested, fresh, merge, columns):
    """Merge a completed correction batch; preserve old released inodes across retries."""
    first = as_date(requested[0]).isoformat()
    same_day = meta['as_of'] == str(day)
    base = meta['base_signal'] if same_day else meta['as_of']
    retained = retention_cutoff(day).isoformat()
    updates = {str(k): v for k, v in fresh.groupby('code')} if not fresh.empty else {}
    current = []
    decoded = 0
    def write_index(index_tmp):
        nonlocal decoded
        index = _new_db(index_tmp)
        try:
            def write_csv(csv_tmp):
                nonlocal decoded
                with raw.open('rb', buffering=0) as src, csv_tmp.open('wb', buffering=0) as dst:
                    header = src.readline()
                    dst.write(header)
                    newline = '\r\n' if header.endswith(b'\r\n') else '\n'
                    for code in sorted(pool):
                        record = db.execute('SELECT start, entries, dirty FROM stocks WHERE code=?', (code,)).fetchone()
                        original, entries, previous_dirty = (record[0], json.loads(record[1]), record[2]) if record else (0, [], None)
                        dates = [entry[0] for entry in entries]
                        if dates and dates[-1] > str(day):
                            raise ValueError('alpha158_stale_raw_history_target')
                        lower = bisect_left(dates, str(keep_from))
                        split = max(lower, bisect_left(dates, first))
                        previous_start = original + sum(size for _, size in entries[:lower])
                        prefix = entries[lower:split]
                        prefix_size = sum(size for _, size in prefix)
                        tail_size = sum(size for _, size in entries[split:])
                        old = _frame(src, header, previous_start + prefix_size, tail_size)
                        decoded += len(old)
                        incoming = updates.get(code)
                        if old.empty and (incoming is None or incoming.empty) and not prefix:
                            continue
                        if old.empty and (incoming is None or incoming.empty):
                            frame = old
                        else:
                            frame = merge(old, incoming, pool).reindex(columns=columns)
                        dirty = _first_change(old, frame)
                        # If pruning time removes a still-relevant warmup row after a long suspension.
                        if lower and any(d >= retained for d in dates[lower:lower + LOOKBACK_ROWS]):
                            dirty = min(filter(None, [dirty, max(retained, dates[lower])]))
                        if same_day and previous_dirty:
                            dirty = min(filter(None, (dirty, previous_dirty)))
                        start_pos = dst.tell()
                        _copy_bytes(src, dst, previous_start, prefix_size)
                        suffix = frame.to_csv(index=False, header=False, lineterminator=newline).encode('utf8')
                        dst.write(suffix)
                        _put(index, code, start_pos, prefix + _read_entries(suffix, code), dirty)
                        last = frame[pd.to_datetime(frame['date']).eq(pd.Timestamp(day))]
                        if not last.empty:
                            current.append(last.copy())
                if not current:
                    raise RuntimeError('alpha158_history_target_missing_no_factor_prune')
            _replace_file(raw, write_csv)
            # Windows requires the old SQLite handle to close before replacing its inode.
            db.close()
            _finish(index, raw, pool, day, base)
        finally:
            index.close()
    _replace_file(index_path(raw), write_index)
    return pd.concat(current, ignore_index=True), decoded


def changed_windows(raw, db, day):
    """Read exact changed suffix and up to sixty earlier observations of that stock."""
    from factor_provider import _normalise_raw

    with raw.open('rb') as src:
        header = src.readline()
        for code, start, packed, dirty in db.execute('SELECT code, start, entries, dirty FROM stocks ORDER BY code'):
            entries = json.loads(packed)
            if not entries:
                continue
            dates = [r[0] for r in entries]
            if not dirty:
                if dates[-1] != str(day):
                    continue
                dirty = str(day)
            first_output = bisect_left(dates, dirty)
            left = max(0, first_output - LOOKBACK_ROWS)
            offset = start + sum(size for _, size in entries[:left])
            length = sum(size for _, size in entries[left:])
            frame = _frame(src, header, offset, length)
            if left:
                # Legacy rows can lack volume/VWAP. Alpha158 drops those rows
                # before rolling, so extend the warmup only when data requires it.
                missing = LOOKBACK_ROWS - len(_normalise_raw(frame.iloc[:first_output - left]))
                while left and missing > 0:
                    earlier = max(0, left - missing)
                    extra_size = sum(size for _, size in entries[earlier:left])
                    offset -= extra_size
                    extra = _frame(src, header, offset, extra_size)
                    frame = pd.concat([extra, frame], ignore_index=True)
                    missing -= len(_normalise_raw(extra))
                    left = earlier
            yield frame, as_date(dirty)


def quote_windows(raw, day, previous_signal):
    """Use a delta only when this file was derived from the committed formula watermark."""
    from factor_history_stream import iter_stock_history

    with read_index(raw) as (db, meta):
        if (previous_signal is not None and meta and meta['as_of'] == str(day)
                and meta['base_signal'] == str(previous_signal)):
            yield from changed_windows(raw, db, day)
        else:
            yield from ((group, None) for group in iter_stock_history(raw, name_as_text=True))
