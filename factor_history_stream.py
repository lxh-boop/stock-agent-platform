"""Bounded-memory history checkpoints; only one stock is merged at a time."""
from __future__ import annotations

import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory

import pandas as pd

from core.alpha158_contract import as_date, raw_history_start
from factor_history import _replace_file

RAW_CACHE_COLUMNS = ('date', 'code', 'name', 'open', 'close', 'high', 'low',
                     'volume', 'amount', 'pct_chg', 'vwap', 'turnover', 'adj_factor')


def iter_stock_history(path: str | Path, *, chunksize: int = 10000, name_as_text: bool = False):
    """Read the code-sorted cache produced below, keeping at most one stock tail."""
    tail = pd.DataFrame()
    previous = ''
    dtypes = {'code': str, 'name': str} if name_as_text else {'code': str}
    with pd.read_csv(path, dtype=dtypes, float_precision='round_trip',
                     chunksize=chunksize) as reader:
        for chunk in reader:
            if chunk.empty:
                continue
            chunk['code'] = chunk['code'].astype(str).str.zfill(6)
            chunk = pd.concat([tail, chunk], ignore_index=True) if not tail.empty else chunk
            if not chunk['code'].is_monotonic_increasing:
                raise ValueError('raw_history_cache_not_code_sorted')
            last = chunk['code'].iloc[-1]
            tail = chunk.loc[chunk['code'].eq(last)].copy()
            for code, group in chunk.loc[~chunk['code'].eq(last)].groupby('code', sort=False):
                if code <= previous:
                    raise ValueError('raw_history_duplicate_stock_partition')
                previous = code
                yield group.reset_index(drop=True)
        if not tail.empty:
            if str(tail['code'].iloc[0]) <= previous:
                raise ValueError('raw_history_duplicate_stock_partition')
            yield tail.reset_index(drop=True)


def sync_factor_history_streamed(*, pro, token, stock_pool, as_of, raw_path,
                                source_paths, fetcher, normalize, merge,
                                fetch_workers=None, batch_size=40, chunksize=10000, indexed=False):
    """Same gap/10-day-revision policy and atomic batch checkpoints, without a full frame."""
    end, start = as_date(as_of), raw_history_start(as_of)
    codes = sorted(stock_pool)
    if not codes or any(not re.fullmatch(r'\d{6}', code) for code in codes):
        raise ValueError('history_requires_six_digit_stock_codes')
    calendar = pro.trade_cal(exchange='SSE', start_date=start.strftime('%Y%m%d'),
                             end_date=end.strftime('%Y%m%d'), is_open='1', fields='cal_date,is_open')
    if calendar is None or calendar.empty:
        raise RuntimeError('alpha158_history_calendar_unavailable')
    days = sorted({str(v).replace('-', '')[:8] for v in calendar.loc[
        calendar['is_open'].astype(str).eq('1'), 'cal_date']})
    if not days or days[-1] != end.strftime('%Y%m%d'):
        raise RuntimeError('alpha158_history_calendar_target_missing')
    cache = Path(raw_path)
    cache.parent.mkdir(parents=True, exist_ok=True)
    progress = cache.with_suffix('.alpha158-coverage.json')
    saved = {}
    if progress.exists():
        try:
            saved = json.loads(progress.read_text(encoding='utf-8'))
        except (ValueError, OSError):
            pass
    if not isinstance(saved, dict):
        saved = {}
    if indexed:
        from raw_history_index import indexed_merge, read_index

        with read_index(cache) as (index, meta):
            if meta and meta['pool'] == stock_pool and saved.get('stock_codes') == codes:
                covered = set(saved.get('completed_dates') or [])
                needed = sorted((set(days) - covered) | set(days[-10:]))
                # Large backfills retain the legacy resumable batches. Normal updates
                # compare only the downloaded tail and copy older CSV bytes untouched.
                if len(needed) <= max(1, batch_size):
                    fresh = fetcher(token=token, stock_pool=stock_pool, end_date=end.strftime('%Y%m%d'),
                                    include_adj_factor=True, max_workers=fetch_workers,
                                    trade_dates=needed, require_complete=True)
                    completed = set(fresh.attrs.get('completed_trade_dates') or [])
                    if not set(needed).issubset(completed):
                        raise RuntimeError('alpha158_history_incomplete_batch_no_factor_prune')
                    current, decoded = indexed_merge(
                        cache, index, meta, stock_pool, end, start, needed,
                        normalize(fresh, stock_pool), merge, RAW_CACHE_COLUMNS,
                    )
                    coverage = {'stock_codes': codes, 'completed_dates': sorted((covered | completed) & set(days))}
                    _replace_file(progress, lambda path: path.write_text(json.dumps(coverage), encoding='utf-8'))
                    return current, {'requested_dates': len(needed), 'downloaded_rows': len(fresh),
                                     'old_quote_rows_decoded': decoded, 'raw_history_start': str(start),
                                     'history_processing': 'one_stock_at_a_time', 'history_merge_mode': 'indexed_tail'}
    latest = []
    with TemporaryDirectory(prefix='.stock-history-', dir=cache.parent) as directory:
        folder = Path(directory)
        seen, covered_dates = set(), set()

        def append(frame):
            frame = normalize(frame, stock_pool).reindex(columns=RAW_CACHE_COLUMNS)
            if frame.empty:
                return
            seen.update(frame['code'])
            covered_dates.update(pd.to_datetime(frame['date']).dt.strftime('%Y%m%d'))
            for code, group in frame.groupby('code', sort=False):
                path = folder / f'{code}.csv'
                group.to_csv(path, mode='a', index=False, header=not path.exists())

        selected_source = None
        source_sorted = True
        for source in dict.fromkeys([cache, *map(Path, source_paths)]):
            if not source.is_file() or not source.stat().st_size:
                continue
            previous_code = ''
            source_sorted = True
            with pd.read_csv(source, dtype={'code': str}, float_precision='round_trip',
                             chunksize=chunksize) as reader:
                for chunk in reader:
                    if chunk.empty:
                        continue
                    chunk_codes = chunk['code'].astype(str).str.zfill(6)
                    if not chunk_codes.is_monotonic_increasing or chunk_codes.iloc[0] < previous_code:
                        source_sorted = False
                    previous_code = chunk_codes.iloc[-1]
                    frame = normalize(chunk, stock_pool)
                    seen.update(frame['code'])
                    covered_dates.update(pd.to_datetime(frame['date']).dt.strftime('%Y%m%d'))
            if seen:
                selected_source = source
                break
        # Sorted caches can be merged directly with the bounded download batch.
        # Legacy unsorted input is partitioned once; every published cache is sorted.
        if selected_source is not None and not source_sorted:
            with pd.read_csv(selected_source, dtype={'code': str}, float_precision='round_trip',
                             chunksize=chunksize) as reader:
                for chunk in reader:
                    append(chunk)

        covered = set(saved.get('completed_dates') or []) if seen and saved.get('stock_codes') == codes else (
            covered_dates if seen and not saved and set(codes).issubset(seen) else set())
        if covered_dates and max(covered_dates) > end.strftime('%Y%m%d'):
            raise ValueError('alpha158_stale_raw_history_target')
        needed = sorted((set(days) - covered) | set(days[-10:]))
        fetched = 0

        def publish(fresh=None, *, compact=False):
            nonlocal selected_source
            latest.clear()
            target_present = False

            def write(destination):
                nonlocal target_present
                increments = {} if fresh is None or fresh.empty else {
                    str(code): group for code, group in fresh.groupby('code', sort=False)}
                histories = iter_stock_history(selected_source, chunksize=chunksize) if (
                    source_sorted and selected_source is not None) else iter(())
                try:
                    old = next(histories, None)
                    with destination.open('w', encoding='utf-8', newline='') as output:
                        header = True
                        for code in codes:
                            path = folder / f'{code}.csv'
                            if source_sorted:
                                while old is not None and str(old['code'].iloc[0]) < code:
                                    old = next(histories, None)
                                previous = pd.DataFrame()
                                if old is not None and str(old['code'].iloc[0]) == code:
                                    previous = old
                                    old = next(histories, None)
                                incoming = increments.get(code, pd.DataFrame())
                                if previous.empty and incoming.empty:
                                    continue
                                frame = merge(previous, incoming, stock_pool)
                            else:
                                if not path.exists():
                                    continue
                                frame = pd.read_csv(path, dtype={'code': str}, float_precision='round_trip')
                                frame = merge(pd.DataFrame(), frame, stock_pool)
                            dates = pd.to_datetime(frame['date'])
                            frame = frame.loc[dates.between(pd.Timestamp(start), pd.Timestamp(end))].reindex(columns=RAW_CACHE_COLUMNS)
                            if frame.empty:
                                continue
                            frame.to_csv(output, index=False, header=header)
                            header = False
                            if not source_sorted and compact:
                                frame.to_csv(path, index=False)
                            current = frame.loc[pd.to_datetime(frame['date']).eq(pd.Timestamp(end))]
                            if not current.empty:
                                target_present = True
                                latest.append(current.copy())
                        if header:
                            pd.DataFrame(columns=RAW_CACHE_COLUMNS).to_csv(output, index=False)
                finally:
                    # Close the reader before atomically replacing its file (Windows too).
                    if hasattr(histories, 'close'):
                        histories.close()

            _replace_file(cache, write)
            if source_sorted:
                selected_source = cache
            return target_present

        target_present = False
        for offset in range(0, len(needed), max(1, batch_size)):
            requested = needed[offset:offset + max(1, batch_size)]
            fresh = fetcher(token=token, stock_pool=stock_pool, end_date=end.strftime('%Y%m%d'),
                            include_adj_factor=True, max_workers=fetch_workers,
                            trade_dates=requested, require_complete=True)
            completed = set(fresh.attrs.get('completed_trade_dates') or [])
            if not set(requested).issubset(completed):
                raise RuntimeError('alpha158_history_incomplete_batch_no_factor_prune')
            fetched += len(fresh)
            if not source_sorted and not fresh.empty:
                append(fresh)
            target_present = publish(
                normalize(fresh, stock_pool) if source_sorted and not fresh.empty else None,
                compact=offset + max(1, batch_size) < len(needed),
            )
            del fresh
            covered.update(completed)
            payload = {'stock_codes': codes, 'completed_dates': sorted(covered & set(days))}
            _replace_file(progress, lambda path: path.write_text(json.dumps(payload), encoding='utf-8'))
        if not needed:
            target_present = publish()
        if not target_present:
            raise RuntimeError('alpha158_history_target_missing_no_factor_prune')
    current = pd.concat(latest, ignore_index=True) if latest else pd.DataFrame(columns=RAW_CACHE_COLUMNS)
    if indexed:
        from raw_history_index import build_index
        build_index(cache, stock_pool, end)
    return current, {'requested_dates': len(needed), 'downloaded_rows': fetched,
                     'raw_history_start': str(start), 'history_processing': 'one_stock_at_a_time',
                     'history_merge_mode': 'sorted_stream' if source_sorted else 'legacy_partition'}
