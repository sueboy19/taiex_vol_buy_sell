from __future__ import annotations

from datetime import date

from pydantic_settings import BaseSettings, SettingsConfigDict

TWSE_MARGIN_LOOKBACK_TRADING_DAYS = 5
TWSE_MARGIN_LOOKBACK_MAX_DAYS = 21
TWSE_MARGIN_FIELDS = ("margin_buy", "margin_sell", "margin_balance", "short_buy", "short_sell", "short_balance")
# Verified closures with existing historical rows reserved for separate review.
TWSE_MARGIN_KNOWN_CLOSED_DATES = frozenset({date(2026, 10, 23), date(2026, 10, 26)})


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    duckdb_path: str = "/data/taiex.duckdb"

    twse_openapi_base: str = "https://openapi.twse.com.tw/v1"
    twse_report_base: str = "https://www.twse.com.tw/rwd/zh"
    twse_mis_base: str = "https://mis.twse.com.tw"
    yahoo_chart_base: str = "https://query1.finance.yahoo.com"
    finmind_base: str = "https://api.finmindtrade.com/api/v4/data"
    finmind_token: str = ""
    taifex_base: str = "https://www.taifex.com.tw"

    twse_index_symbol: str = "tse_t00.tw"
    yahoo_index_symbol: str = "^TWII"

    market_open: str = "09:00"
    market_close: str = "13:30"
    tz_name: str = "Asia/Taipei"

    intraday_index_interval_sec: int = 30
    intraday_volume_interval_sec: int = 10

    daily_fetch_hour: int = 13
    daily_fetch_minute: int = 35
    # 收盤後 TWSE 日線/量通常晚間才公布，13:35 抓不到；這些時間再重試（冪等 upsert）。
    daily_fetch_retry_times: str = "19:00,20:30,22:00"

    http_timeout_sec: float = 15.0
    http_min_interval_sec: float = 3.0
    taifex_backfill_days: int = 90
    # 買賣權 Put/Call 比回填天數（期交所 CSV 一次最多 30 日，內部自動分段）
    pcr_backfill_days: int = 365

    # 允許跨源的來源（逗號分隔，含 scheme，例如 https://taiex.mkinweb.com）。
    # "*" 時為公開唯讀 API：自動停用 credentials（瀏覽器規範不允許 * + credentials）。
    cors_origins: str = "*"

    # WebSocket 連線數上限（防資源耗盡）；0 = 不限制
    ws_max_connections: int = 200


settings = Settings()
