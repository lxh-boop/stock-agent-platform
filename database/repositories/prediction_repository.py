from __future__ import annotations

from datetime import datetime, timezone
from contextlib import nullcontext
import json
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from database.schemas import json_dumps, json_loads
from database.postgres_store import PostgresStore


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _code(value: Any) -> str:
    text = str(value or "").split(".")[0]
    return text.zfill(6) if text.isdigit() else text


def _date(value: Any) -> str:
    return str(value or "").split(" ")[0][:10]


def _float_or_none(value: Any) -> float | None:
    try:
        number = float(value)
        return None if number != number else number
    except (TypeError, ValueError):
        return None


def _int_or_none(value: Any) -> int | None:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _bool_or_none(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    text = str(value or "").strip().lower()
    if text in {"1", "true", "yes", "y"}:
        return True
    if text in {"0", "false", "no", "n"}:
        return False
    return None


_RANKING_FLOAT_FIELDS = {
    "score", "pred_score", "raw_score", "model_score", "member_1_raw_score",
    "member_1_rank_pct", "member_2_raw_score", "member_2_rank_pct", "close",
    "open", "high", "low", "amount", "volume", "pct_chg", "ret_5", "ret_20",
    "vol_20", "drawdown_20", "pred_return", "pred_5d_ret", "up_prob",
    "up_prob_calibrated", "historical_rank_bucket_up_rate",
    "top5_daily_average_up_rate", "top10_daily_average_up_rate",
    "top15_daily_average_up_rate", "risk_score", "confidence_score",
}
_RANKING_INT_FIELDS = {
    "rank", "pred_rank", "top15_observation_days", "top15_complete_days",
    "top15_observation_count", "top15_rise_count", "calibration_top_k",
}
_RANKING_BOOL_FIELDS = {"top15_up_signal", "calibrated", "up_prob_calibrated_available"}

# Keep the published model/date scope used by list_latest_predictions. Tie-breakers
# keep adjacent HTTP pages disjoint even when two stocks have the same rank.
_LATEST_RANKING = """source_kind='ranking' AND lower(model_name) LIKE %s
    AND trade_date=(SELECT MAX(trade_date) FROM model_prediction WHERE source_kind='ranking')"""
_RANK_ORDER = "pred_rank NULLS LAST, pred_score DESC, stock_code, prediction_id"


def _normalize_payload_types(payload: dict[str, Any]) -> dict[str, Any]:
    normalized = dict(payload)
    for key in _RANKING_FLOAT_FIELDS.intersection(normalized):
        normalized[key] = _float_or_none(normalized.get(key))
    for key in _RANKING_INT_FIELDS.intersection(normalized):
        normalized[key] = _int_or_none(normalized.get(key))
    for key in _RANKING_BOOL_FIELDS.intersection(normalized):
        normalized[key] = _bool_or_none(normalized.get(key))
    return normalized


class PredictionRepository:
    """Database authority for live ranking/model-prediction results."""

    def __init__(self, db_path: str | Path | None = None):
        self.store = PostgresStore()

    @staticmethod
    def normalize_ranking_record(record: dict[str, Any], *, source_kind: str = "ranking") -> dict[str, Any]:
        payload = _normalize_payload_types(dict(record or {}))
        trade_date = _date(payload.get("trade_date") or payload.get("date"))
        predict_for_date = _date(
            payload.get("prediction_for_date")
            or payload.get("predict_for_date")
            or payload.get("prediction_date")
            or payload.get("next_trade_date")
        )
        stock_code = _code(payload.get("stock_code") or payload.get("code") or payload.get("ts_code"))
        model_name = str(payload.get("model_name") or payload.get("model_version") or "unknown")
        rank = _int_or_none(payload.get("pred_rank", payload.get("rank")))
        score = _float_or_none(payload.get("pred_score", payload.get("score")))
        prediction_id = "prediction_" + uuid5(
            NAMESPACE_URL,
            f"runtime-ranking|{source_kind}|{trade_date}|{predict_for_date}|{model_name}|{stock_code}",
        ).hex[:24]
        return {
            "prediction_id": prediction_id,
            "trade_date": trade_date,
            "prediction_for_date": predict_for_date,
            "stock_code": stock_code,
            "stock_name": str(payload.get("stock_name") or payload.get("name") or ""),
            "model_name": model_name,
            "pred_score": score,
            "pred_rank": rank,
            "pred_return": _float_or_none(payload.get("pred_return") or payload.get("pred_5d_ret")),
            "risk_score": _float_or_none(payload.get("risk_score")),
            "risk_level": str(payload.get("risk_level") or ""),
            "confidence": str(payload.get("confidence") or payload.get("confidence_score") or ""),
            "source_kind": str(source_kind or "ranking"),
            "payload_json": json_dumps(payload),
            "created_at": str(payload.get("created_at") or _now()),
            "updated_at": _now(),
        }

    @staticmethod
    def _hydrate(row: dict[str, Any]) -> dict[str, Any]:
        payload = json_loads(row.get("payload_json"), default={})
        result = dict(payload if isinstance(payload, dict) else {})
        result.update(
            {
                "prediction_id": row.get("prediction_id"),
                "trade_date": row.get("trade_date"),
                "date": row.get("trade_date"),
                "prediction_for_date": row.get("prediction_for_date"),
                "predict_for_date": row.get("prediction_for_date"),
                "prediction_date": row.get("prediction_for_date"),
                "stock_code": row.get("stock_code"),
                "code": row.get("stock_code"),
                "stock_name": row.get("stock_name"),
                "name": row.get("stock_name"),
                "model_name": row.get("model_name"),
                "pred_score": row.get("pred_score"),
                "score": row.get("pred_score"),
                "pred_rank": row.get("pred_rank"),
                "rank": row.get("pred_rank"),
                "pred_return": row.get("pred_return"),
                "risk_score": row.get("risk_score"),
                "risk_level": row.get("risk_level"),
                "confidence": row.get("confidence"),
                "source_kind": row.get("source_kind"),
            }
        )
        return result

    def insert_prediction(self, record: dict[str, Any]) -> dict[str, Any]:
        payload = dict(record)
        if "payload_json" not in payload:
            explicit_id = str(payload.get("prediction_id") or "")
            payload = self.normalize_ranking_record(
                payload,
                source_kind=str(payload.get("source_kind") or "prediction"),
            )
            if explicit_id:
                payload["prediction_id"] = explicit_id
        return self.store.upsert("model_prediction", payload)

    def replace_snapshot(
        self,
        records: list[dict[str, Any]],
        *,
        source_kind: str = "ranking",
        exclusive_scope: bool = False,
        connection=None,
    ) -> list[dict[str, Any]]:
        normalized = [self.normalize_ranking_record(row, source_kind=source_kind) for row in records]
        if not normalized:
            return []
        if any(not row["trade_date"] or not row["stock_code"] for row in normalized):
            raise ValueError("ranking_identity_fields_required")
        snapshot_keys = {
            (str(row["trade_date"]), str(row["model_name"]), str(row["source_kind"]))
            for row in normalized
        }

        with (self.store.transaction() if connection is None else nullcontext(connection)) as conn:
            if exclusive_scope:
                for trade_date, _model_name, kind in snapshot_keys:
                    self.store.delete_where(
                        "model_prediction",
                        {"trade_date": trade_date, "source_kind": kind},
                        connection=conn,
                    )
            else:
                for trade_date, model_name, kind in snapshot_keys:
                    self.store.delete_where(
                        "model_prediction",
                        {"trade_date": trade_date, "model_name": model_name, "source_kind": kind},
                        connection=conn,
                    )
            for row in normalized:
                self.store.insert("model_prediction", row, connection=conn)

        return normalized

    def get_prediction(self, prediction_id: str) -> dict[str, Any] | None:
        row = self.store.get("model_prediction", {"prediction_id": prediction_id})
        return self._hydrate(row) if row else None

    def list_latest_predictions(
        self,
        *,
        source_kind: str = "ranking",
        stock_code: str | None = None,
        model_name: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        clauses = ["source_kind=%s"]
        params: list[Any] = [str(source_kind)]
        if stock_code:
            clauses.append("stock_code=%s")
            params.append(_code(stock_code))
        if model_name:
            clauses.append("lower(model_name) LIKE %s")
            params.append(f"%{str(model_name).lower()}%")
        where = " AND ".join(clauses)
        sql = f"""SELECT * FROM model_prediction
                  WHERE {where}
                    AND trade_date=(SELECT MAX(trade_date) FROM model_prediction WHERE source_kind=%s)
                  ORDER BY CASE WHEN pred_rank IS NULL THEN 1 ELSE 0 END, pred_rank, pred_score DESC"""
        params.append(str(source_kind))
        if limit is not None:
            sql += " LIMIT %s"
            params.append(max(0, int(limit)))
        rows = self.store.fetch_all(sql, params)
        return [self._hydrate(row) for row in rows]

    def latest_ranking_snapshot(self, model_name: str) -> dict[str, Any]:
        rows = self.store.fetch_all(
            f"""SELECT COUNT(*) OVER () AS total, trade_date, prediction_for_date,
                       updated_at, created_at FROM model_prediction
                WHERE {_LATEST_RANKING} ORDER BY {_RANK_ORDER} LIMIT 1""",
            [f"%{model_name.lower()}%"],
        )
        return rows[0] if rows else {}

    def latest_ranking_table(self, model_name: str, offset: int, limit: int) -> tuple[int, list[dict[str, Any]]]:
        # Return the total even when the requested page is past the end. Both
        # reads see the same published snapshot during a daily ranking refresh.
        rows = self.store.fetch_all(
            f"""WITH matching AS NOT MATERIALIZED (
                    SELECT * FROM model_prediction WHERE {_LATEST_RANKING}
                )
                SELECT page.*, totals.total FROM (SELECT COUNT(*) AS total FROM matching) totals
                LEFT JOIN (SELECT * FROM matching ORDER BY {_RANK_ORDER} LIMIT %s OFFSET %s) page ON TRUE
                ORDER BY {_RANK_ORDER}""",
            [f"%{model_name.lower()}%", limit, offset],
        )
        return int(rows[0]["total"]), [self._hydrate(row) for row in rows if row["prediction_id"] is not None]

    def latest_ranking_overview(self, model_name: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        # Historical group statistics are usually repeated on every prediction.
        # Older snapshots may carry them on just one record outside the top 50.
        rows = self.store.fetch_all(
            f"""WITH matching AS NOT MATERIALIZED (
                    SELECT * FROM model_prediction WHERE {_LATEST_RANKING}
                )
                SELECT ARRAY(SELECT row_to_json(points) FROM (
                    SELECT stock_code, pred_score, payload_json FROM matching
                    ORDER BY {_RANK_ORDER} LIMIT 50
                ) points) AS points,
                    (SELECT payload_json FROM matching
                     WHERE payload_json ~ '"top15_daily_average_up_rate"[[:space:]]*:[[:space:]]*"?-?[0-9]'
                     ORDER BY {_RANK_ORDER} LIMIT 1) AS statistics""",
            [f"%{model_name.lower()}%"],
        )[0]
        points = []
        for row in rows["points"]:
            payload = json_loads(row["payload_json"], default={})
            if not isinstance(payload, dict):
                payload = {}
            # Preserve the chart's model_score -> pred_score -> legacy alias priority.
            candidates = (payload.get("model_score"), row["pred_score"], payload.get("raw_score"),
                          payload.get("prediction_score"), payload.get("pred_5d_ret"))
            score = next((n for item in candidates if (n := _float_or_none(item)) is not None), None)
            if score is not None:
                points.append({"code": _code(row["stock_code"]), "model_score": score})
        statistics = json_loads(rows["statistics"], default={})
        return points, statistics if isinstance(statistics, dict) else {}

    def list_predictions(
        self,
        trade_date: str | None = None,
        stock_code: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        if not trade_date:
            return self.list_latest_predictions(stock_code=stock_code, limit=limit)
        filters: dict[str, Any] = {"trade_date": _date(trade_date)}
        if stock_code:
            filters["stock_code"] = _code(stock_code)
        rows = self.store.list("model_prediction", filters=filters, order_by="pred_rank", limit=limit)
        return [self._hydrate(row) for row in rows]

    def lookup_ranking(
        self,
        *,
        trade_date: str | None,
        prediction_for_date: str | None,
        model_name: str | None,
        model_version: str | None,
        securities: list[str],
        rank_from: int | None,
        rank_to: int | None,
        code_prefix: str | None,
    ) -> dict[str, Any]:
        """Select compact rows and their snapshot identity in one PostgreSQL read."""
        where = ["source_kind = 'ranking'"]
        params: list[Any] = []
        version = "COALESCE(NULLIF(payload_json, '')::jsonb ->> 'model_version', '')"
        for column, value in (
            ("trade_date", trade_date), ("prediction_for_date", prediction_for_date),
            ("model_name", model_name), (version, model_version),
        ):
            if value is not None:
                where.append(f"{column} = %s")
                params.append(value)
        if trade_date is None and prediction_for_date is None:
            where.append("trade_date = (SELECT MAX(trade_date) FROM model_prediction WHERE source_kind = 'ranking')")

        requested = ["(SELECT COUNT(*) FROM snapshots) = 1"]
        if securities:
            requested.append("(stock_code = ANY(%s) OR stock_name = ANY(%s))")
            params.extend([securities, securities])
        if rank_from is not None:
            requested.append("pred_rank BETWEEN %s AND %s")
            params.extend([rank_from, rank_to])
        if code_prefix:
            requested.append("stock_code LIKE %s")
            params.append(code_prefix + "%")

        # Never merge snapshots that happen to share a signal date or an ordinal rank.
        # If the metadata selection is ambiguous the agent receives choices and no rows.
        sql = f"""
            WITH dated AS (
                SELECT trade_date, prediction_for_date, model_name, {version} AS model_version,
                       prediction_id, stock_code, stock_name, pred_rank, pred_score
                FROM model_prediction WHERE {' AND '.join(where)}
            ), snapshots AS (
                SELECT trade_date, prediction_for_date, model_name, model_version, COUNT(*) AS universe_size
                FROM dated GROUP BY trade_date, prediction_for_date, model_name, model_version
            ), requested_rows AS (
                SELECT prediction_id, stock_code, stock_name, pred_rank AS rank, pred_score AS score
                FROM dated WHERE {' AND '.join(requested)}
                ORDER BY pred_rank NULLS LAST, stock_code LIMIT 51
            )
            SELECT (SELECT COUNT(*) FROM snapshots) AS snapshot_count,
                   (SELECT json_agg(s) FROM (SELECT * FROM snapshots ORDER BY trade_date DESC,
                        prediction_for_date, model_name, model_version LIMIT 10) s) AS snapshots,
                   (SELECT json_agg(r ORDER BY rank NULLS LAST, stock_code) FROM requested_rows r) AS records
        """
        return self.store.fetch_all(sql, params)[0]

    def ranking_date_range(self) -> dict[str, Any]:
        return self.store.fetch_all(
            """SELECT MIN(trade_date) AS first_signal_date, MAX(trade_date) AS latest_signal_date,
                      MIN(NULLIF(prediction_for_date, '')) AS first_prediction_date,
                      MAX(NULLIF(prediction_for_date, '')) AS latest_prediction_date
               FROM model_prediction WHERE source_kind='ranking'"""
        )[0]

    def update_prediction(self, prediction_id: str, changes: dict[str, Any]) -> int:
        return self.store.update("model_prediction", {"prediction_id": prediction_id}, changes)


class RecommendationRepository:
    def __init__(self, db_path: str | Path | None = None) -> None:
        self.store = PostgresStore()

    def replace_snapshot(self, user_id: str, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
        user = str(user_id or "default")
        now = _now()
        normalized: list[dict[str, Any]] = []
        for source in records:
            payload = dict(source or {})
            trade_date = _date(payload.get("trade_date") or payload.get("date"))
            stock_code = _code(payload.get("stock_code") or payload.get("code"))
            model_name = str(payload.get("model_name") or "")
            recommendation_id = "recommendation_" + uuid5(
                NAMESPACE_URL,
                f"runtime-recommendation|{user}|{trade_date}|{model_name}|{stock_code}",
            ).hex[:24]
            normalized.append(
                {
                    "recommendation_id": recommendation_id,
                    "user_id": user,
                    "trade_date": trade_date,
                    "stock_code": stock_code,
                    "stock_name": str(payload.get("stock_name") or payload.get("name") or ""),
                    "model_name": model_name,
                    "original_rank": _int_or_none(payload.get("original_rank") or payload.get("pred_rank") or payload.get("rank")),
                    "combined_adjustment": _float_or_none(payload.get("combined_adjustment")),
                    "target_weight": _float_or_none(payload.get("target_weight")),
                    "payload_json": json_dumps(payload),
                    "created_at": str(payload.get("created_at") or now),
                    "updated_at": now,
                }
            )
        if not normalized:
            return []
        dates = {str(row["trade_date"]) for row in normalized}
        if len(dates) != 1 or not next(iter(dates)):
            raise ValueError("recommendation_snapshot_trade_date_required")
        trade_date = next(iter(dates))

        with self.store.transaction() as conn:
            self.store.delete_where(
                "portfolio_recommendation_result",
                {"user_id": user, "trade_date": trade_date},
                connection=conn,
            )
            for row in normalized:
                self.store.insert("portfolio_recommendation_result", row, connection=conn)

        return normalized

    def list_latest(self, user_id: str) -> list[dict[str, Any]]:
        rows = self.store.fetch_all(
            """SELECT * FROM portfolio_recommendation_result
               WHERE user_id=%s AND trade_date=(
                   SELECT MAX(trade_date) FROM portfolio_recommendation_result WHERE user_id=%s
               )
               ORDER BY CASE WHEN original_rank IS NULL THEN 1 ELSE 0 END, original_rank""",
            (str(user_id or "default"), str(user_id or "default")),
        )
        output: list[dict[str, Any]] = []
        for row in rows:
            payload = json_loads(row.pop("payload_json", "{}"), default={})
            output.append({**dict(payload or {}), **row})
        return output

    def list_for_date(
        self,
        user_id: str,
        trade_date: str,
    ) -> list[dict[str, Any]]:
        rows = self.store.list(
            "portfolio_recommendation_result",
            filters={
                "user_id": str(user_id or "default"),
                "trade_date": _date(trade_date),
            },
            order_by="original_rank",
        )
        output: list[dict[str, Any]] = []
        for row in rows:
            payload = json_loads(row.pop("payload_json", "{}"), default={})
            output.append({**dict(payload or {}), **row})
        return output


class RuntimeDataImportAuditRepository:
    def __init__(self, db_path: str | Path | None = None) -> None:
        self.store = PostgresStore()

    def upsert(self, record: dict[str, Any]) -> dict[str, Any]:
        payload = dict(record)
        payload["details_json"] = json.dumps(payload.pop("details", {}), ensure_ascii=False, sort_keys=True)
        return self.store.upsert("runtime_data_import_audit", payload)

    def find(self, source_kind: str, source_sha256: str) -> dict[str, Any] | None:
        rows = self.store.list(
            "runtime_data_import_audit",
            filters={"source_kind": str(source_kind), "source_sha256": str(source_sha256)},
            limit=1,
        )
        return rows[0] if rows else None
