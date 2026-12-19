import math
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import click
import psycopg
import requests
from psycopg.types.json import Jsonb

API = "https://api.ouraring.com"
SLEEP_FIELDS = {
    "total_sleep_seconds": ("integer", "total_sleep_duration"),
    "lowest_sleep_hr_bpm": ("smallint", "lowest_heart_rate"),
    "average_sleep_hrv_ms": ("numeric", "average_hrv"),
    "average_sleep_hr_bpm": ("numeric", "average_heart_rate"),
    "sleep_resp_rate_brpm": ("numeric", "average_breath"),
    "bedtime_start": ("timestamptz", "bedtime_start"),
    "bedtime_end": ("timestamptz", "bedtime_end"),
    "sleep_efficiency_pct": ("smallint", "efficiency"),
    "awake_seconds": ("integer", "awake_time"),
}
DAILY_FIELDS = {
    "readiness": {
        "temp_deviation_c": "temperature_deviation",
        "readiness_score": "score",
        "temperature_trend_deviation": "temperature_trend_deviation",
    },
    "spo2": {"breathing_disturbance_index": "breathing_disturbance_index"},
    "daily_stress": {"stress_high": "stress_high", "recovery_high": "recovery_high"},
    "daily_activity": {"non_wear_time": "non_wear_time"},
}
FIELDS = {
    **SLEEP_FIELDS,
    **{column: ("numeric", key) for columns in DAILY_FIELDS.values() for column, key in columns.items()},
    "sleep_spo2_avg_pct": ("numeric", "average"),
}


def request(session, method, endpoint, **kwargs):
    try:
        response = session.request(method, API + endpoint, timeout=30, allow_redirects=False, **kwargs)
        if response.status_code == 401:
            raise click.ClickException("Oura: HTTP 401。OURA_ACCESS_TOKENが期限切れか無効です。")
        if response.status_code != 200:
            raise click.ClickException(f"Oura {endpoint}: HTTP {response.status_code}")
        result = response.json()
        if isinstance(result, dict):
            return result
    except (requests.RequestException, ValueError):
        pass
    raise click.ClickException(f"Oura {endpoint}: 通信または応答形式のエラー")


def pages(session, access, kind, start, end):
    params = {"start_date": str(start), "end_date": str(end)}
    seen = set()
    while True:
        result = request(session, "GET", f"/v2/usercollection/{kind}", params=params.copy(), headers={"Authorization": f"Bearer {access}"})
        records = result.get("data")
        if not isinstance(records, list) or not all(isinstance(row, dict) for row in records):
            raise click.ClickException(f"Oura {kind}: 応答形式が不正です。")
        yield from records
        cursor = result.get("next_token")
        if cursor is None or cursor == "":
            return
        if not isinstance(cursor, str) or cursor in seen:
            raise click.ClickException(f"Oura {kind}: ページ送りが不正です。")
        seen.add(cursor)
        params["next_token"] = cursor


def supplemental_pages(session, access, kind, start, end):
    try:
        return list(pages(session, access, kind, start, end))
    except click.ClickException as error:
        click.echo(f"警告: {kind} をスキップします。{error.format_message()}", err=True)
        return ()


def number(value):
    return value if type(value) is int or (type(value) is float and math.isfinite(value)) else None


def timestamp(value):
    if not isinstance(value, str):
        return None
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed.isoformat() if parsed.tzinfo is not None else None


def daily_rows(sleep, readiness, spo2, start, end, *, stress=(), activity=()):
    by_day, ranks = {}, {}
    sources = (("sleep", sleep), ("readiness", readiness), ("spo2", spo2), ("daily_stress", stress), ("daily_activity", activity))
    for kind, records in sources:
        for record in records:
            try:
                day = date.fromisoformat(record["day"])
            except (KeyError, TypeError, ValueError):
                if kind in ("daily_stress", "daily_activity"):
                    click.echo(f"警告: Oura {kind}: 日付が不正なレコードをスキップしました。", err=True)
                    continue
                raise click.ClickException(f"Oura {kind}: 日付が不正です。") from None
            if not start <= day <= end:
                continue
            if kind == "sleep":
                if record.get("type") != "long_sleep":
                    continue
                rank = (number(record.get("total_sleep_duration")) or 0, str(record.get("bedtime_end")), str(record.get("id")))
                if day in ranks and rank <= ranks[day]:
                    continue
                ranks[day] = rank
                changes = {column: (timestamp if data_type == "timestamptz" else number)(record.get(key)) for column, (data_type, key) in SLEEP_FIELDS.items()}
            else:
                changes = {column: number(record.get(key)) for column, key in DAILY_FIELDS[kind].items()}
                if kind == "spo2":
                    percentage = record.get("spo2_percentage")
                    changes["sleep_spo2_avg_pct"] = number(percentage.get("average")) if isinstance(percentage, dict) else None
            by_day.setdefault(day, {"day": day.isoformat()}).update(changes)
    return [row for _, row in sorted(by_day.items()) if any(row.get(key) is not None for key in FIELDS)]


def upsert(rows):
    cols = ", ".join(["day", *FIELDS])
    types = ", ".join(["day date", *(f"{key} {kind}" for key, (kind, _) in FIELDS.items())])
    updates = ", ".join(f"{key} = COALESCE(EXCLUDED.{key}, target.{key})" for key in FIELDS)
    query = f"""
INSERT INTO public.oura_daily_metrics AS target ({cols}, source)
SELECT {cols}, 'api_v2' FROM jsonb_to_recordset(%s) AS incoming({types})
ON CONFLICT (day) DO UPDATE SET {updates}, source = EXCLUDED.source, imported_at = now();
"""
    operation = "接続"
    try:
        with psycopg.connect() as connection:
            operation = "書き込み"
            connection.execute(query, (Jsonb(rows),))
    except psycopg.Error as error:
        sqlstate = f" (SQLSTATE {error.sqlstate})" if error.sqlstate else ""
        raise click.ClickException(f"PostgreSQLへの{operation}に失敗しました{sqlstate}。") from None


@click.command("oura", help="Oura APIの日次データをPostgreSQLに取り込む")
@click.option("--start", type=click.DateTime(formats=["%Y-%m-%d"]), help="開始日（既定は終了日の6日前）")
@click.option("--end", type=click.DateTime(formats=["%Y-%m-%d"]), help="終了日（既定は日本時間の今日）")
@click.option("--spo2/--no-spo2", default=True, help="夜間平均SpO₂と呼吸障害指数を取得する（既定は取得）")
@click.option("--dry-run", is_flag=True, help="Ouraから取得するがDBには書き込まない")
@click.option("--access-token", envvar="OURA_ACCESS_TOKEN", show_envvar=True, help="OuraのBearerトークン（環境変数での設定を推奨）")
def oura(start, end, spo2, dry_run, access_token):
    access = (access_token or "").strip()
    if not access or any(char.isspace() for char in access):
        raise click.ClickException("OURA_ACCESS_TOKENにBearerの後ろのトークン文字列だけを設定してください。")
    end_day = end.date() if end else datetime.now(ZoneInfo("Asia/Tokyo")).date()
    start_day = start.date() if start else end_day - timedelta(days=6)
    if start_day > end_day:
        raise click.ClickException("開始日は終了日以前にしてください。")
    with requests.Session() as session:
        session.headers["User-Agent"] = "kurashi/0.0.1"
        args = (session, access)
        sleep = list(pages(*args, "sleep", start_day, end_day))
        readiness = list(pages(*args, "daily_readiness", start_day, end_day))
        oxygen = list(pages(*args, "daily_spo2", start_day, end_day)) if spo2 else ()
        stress = supplemental_pages(*args, "daily_stress", start_day, end_day)
        activity = supplemental_pages(*args, "daily_activity", start_day, end_day)
        rows = daily_rows(sleep, readiness, oxygen, start_day, end_day, stress=stress, activity=activity)
        if rows and not dry_run:
            upsert(rows)
    click.echo(f"{'取得のみ' if dry_run else '取り込み'}: {len(rows)} 日分")
