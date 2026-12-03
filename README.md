# TAIEX 大盤 K線圖系統

台股大盤指數 K線圖，含成交量、融資融券，支援盤中推播與畫線工具。

## 展示
![alt text](runtime_pic/1782184263980.jpg)

![alt text](runtime_pic/2026-06-23_112631.png)

## 功能

- **K線圖**（日線 / 分鐘線）— KLineChart
- **成交量**副圖
- **融資 / 融券**副圖（每日，證交所資料）
- **買賣權 P/C 比**副圖（臺指選擇權 TXO：成交量比＋未平倉比，附 1.0 基準線；P/C 升高代表賣權交易／避險需求升溫，可搭配外資期貨部位觀察主力反向風險對沖）
- **盤中推播**（台北時間 09:00–13:30）。分 K 畫面顯示 Yahoo Finance 的最新資料時間與盤中延遲，並標示最新分 K 的成交量缺漏。
- **畫線工具**：線段、射線、水平線、畫筆（自由手繪）、箭頭
  - 畫線儲存於瀏覽器 localStorage

## 技術架構

| 層 | 技術 |
|----|------|
| 後端 | Python + FastAPI |
| 資料庫 | DuckDB（列式，適合時序聚合） |
| 前端 | React + TypeScript + Vite |
| 圖表 | KLineChart v9（含畫線工具） |
| 即時推送 | WebSocket |
| 容器 | Docker Compose（開發/正式分離） |

## 資料來源

| 資料 | 來源 | 頻率 |
|------|------|------|
| 日線 OHLC | TWSE OpenAPI `/indicesReport/MI_5MINS_HIST` | 收盤後 |
| 日成交量 | TWSE OpenAPI `/exchangeReport/FMTQIK` | 收盤後 |
| 融資融券 | TWSE 依日期查詢的 `/rwd/zh/marginTrading/MI_MARGN` 市場總計 | 收盤後 |
| 買賣權 P/C 比 | TAIFEX `/cht/3/dlPcRatioDown` CSV（臺指選擇權 TXO，區間≤30日） | 收盤後 |
| 盤中分鐘 K 指數 | Yahoo Finance v8 `^TWII` | 盤中每 30 秒輪詢，來源資料可能延遲 |
| 分鐘成交量 | TWSE 依日期查詢的 `/rwd/zh/afterTrading/MI_5MINS` 累計量差值 | 盤中每 10 秒輪詢，收盤後於 13:35、13:45、14:00 獨立重試 |

啟動與 21:30 缺口檢查也會回補分鐘成交量。盤後回補等待日期相符且可由累計量算出 13:30 的成交量，完成後略過同日的後續重試。若個別分鐘缺少可計算的樣本，該分鐘仍為缺資料。

## 快速開始

### 開發模式

```bash
docker compose -f docker-compose.dev.yml up --build
```

- 後端：http://localhost:8000 （API 文件：http://localhost:8000/docs）
- 前端：http://localhost:5173

### 正式部署（Coolify）

1. 將此 repo 連接到 Coolify
2. Build Pack 選 **Docker Compose**
3. Docker Compose Location 指定 `docker-compose.prod.yml`
4. 在 Coolify UI 為 `frontend` service 指派網域
5. 部署

#### Coolify 環境變數

在 Coolify 專案的 **Environment variables** 頁面設定（並勾選可用於 build/deploy）：

| 變數 | 必填 | 說明 |
|------|------|------|
| `SERVICE_URL_FRONTEND` | 自動 | Coolify 依 frontend 指派的網域**自動產生**（如 `https://taiex.mkinweb.com`），compose 檔用它帶入 `CORS_ORIGINS`，不需手動設 |
| `FINMIND_TOKEN` | 否 | FinMind API token，提升資料回填額度 |
| `WS_MAX_CONNECTIONS` | 否 | WebSocket 連線數上限，預設 200 |

注意：CORS 是否正確收緊，取決於 **frontend service 有在 Coolify 指派網域**（產生 `SERVICE_URL_FRONTEND`）。
若想明確固定，也可直接在 Coolify 加一組 `CORS_ORIGINS=https://taiex.mkinweb.com` 覆蓋。

#### 資安設計

- API 為公開唯讀（GET only）；`CORS_ORIGINS=*` 時自動停用 credentials
- WebSocket 允許同源連線（本站前端）；跨站需符合 Origin 白名單，並限制連線數（防跨站 WS 劫持與資源耗盡）
- nginx 限流優先以 `CF-Connecting-IP` 為鍵（Cloudflare 強制覆寫、不可偽造；備援 `X-Forwarded-For` → `$remote_addr`）：API 20 r/s、WS 10 條連線 / 客戶端；並提供安全標頭（CSP / nosniff / frame-ancestors）
- 建議於伺服器防火牆將 80/443 限制為 Cloudflare IP 範圍（https://www.cloudflare.com/ips/），防止直連 origin 偽造標頭繞過限流
- 後端容器以非 root（appuser）執行；frontend 僅保留 nginx 最小權限（cap_drop ALL + 最小 cap_add）
- Python 相依套件已鎖定版本（`backend/requirements.txt`）
- CA 事件（如 2026-10 eMudhra/emSign 中繼 CA 私鑰外洩）：更新 `requirements.txt` 中的
  `certifi` 版本號即可觸發 Docker layer 重建（一般 Redeploy 即可，不必清 cache）；
  build 時並先升級 pip 以修補其內建信任庫

## 分鐘資料與部署驗證

- 分 K 以 UTC 整分鐘儲存，圖表以台北時間顯示。既有非整分鐘記錄仍保存在 DuckDB，每分鐘優先讀取既有的整分鐘記錄。缺少整分鐘記錄時，讀取該分鐘最新的一筆。
- 分鐘成交量使用證交所盤中統計的交易單位，日成交量維持股數。分鐘 API 的 `volume_available` 用於區分缺資料與確定為零。
- 前端首次載入最近三個有分 K 的交易日，向左捲動時補歷史。既有 API 呼叫仍可使用 `date` 或省略範圍。需要分頁時可用 `days` 搭配 `end`。
- `GET /api/status` 回傳各資料集最近入庫的日期或時間。正式環境可在交易時段用它監測分 K 資料是否停更。
- 新版本啟動時會新增 `minute_volume` 表；既有分 K 及成交量原始記錄會保留。啟動及晚間排程各檢查近 14 天，單次最多嘗試回補五個缺分鐘成交量的交易日。
- 部署前先備份 DuckDB，並在副本核對一個已收盤交易日的分鐘筆數、量及日線融資缺值。部署後透過 `/api/status` 觀察盤中與盤後的更新，並用相同範圍的公開查詢比對資料。

後端回歸測試可在 `backend` 目錄執行 `python -m unittest discover -s tests -v`。

### 融資融券歷史比對與修正

從 `backend` 目錄執行。輸入請使用已關閉且已完成 checkpoint 的 DuckDB 備份。工具會以唯讀方式打開輸入檔，依交易日查證交所報表並產生 JSON。兩個輸出路徑皆須為新檔案。

```sh
python -m app.margin_repair --database /path/to/backup.duckdb --start 2026-10-16 --end 2026-12-02 --report /path/to/comparison.json
```

指定日期試寫前，先查看報告中的 `different_fields`。沒有可核對報表或沒有本地記錄的日期會列入報告。指定這些日期試寫會報錯。修正一律寫入新的 DuckDB 副本，只更新六個買進、賣出及餘額欄位。

```sh
python -m app.margin_repair --database /path/to/backup.duckdb --start 2026-11-30 --end 2026-12-02 --report /path/to/repair-check.json --output-db /path/to/repaired.duckdb --apply-date 2026-11-30 --apply-date 2026-12-01 --apply-date 2026-12-02
```

`--twse-reference` 可讀取可信的本機 TWSE 快照以重跑測試。格式為以 ISO 日期索引的 JSON 物件，每日包含 `margin_buy`、`margin_sell`、`margin_balance`、`short_buy`、`short_sell` 和 `short_balance` 六個整數欄位。

在原本的 Coolify 正式應用程式手動 **Redeploy** 一次，後端會修正 2026-11-06、11-13、11-16 至 11-20、11-24 至 11-27 的 11 筆融資融券記錄。沿用原本的 `/data` 掛載。修正只會更新六個買進、賣出和餘額欄位。任一日原值不符會取消整批，並暫停例行排程對這 11 日的寫入。原本 11-30 至 12-02 的修正使用自己的完成紀錄。

在後端 Runtime Logs 查找 `Margin repair 2026-12-03 historical: 11 rows updated`。若看到 `aborted`，先核對日誌中的衝突日期。完成後保留 `/data/margin-repair-2026-12-03-historical.json` 與原本的 `/data/margin-repair-2026-12-02.json`。新檔包含原值、證交所目標值及完成紀錄。重啟會跳過已完成的修正並回報更新 0 筆。

用 `GET /api/margin?start=2026-11-06&end=2026-11-27` 查詢，逐日依新稽核檔的 `records[].twse` 核對六欄（交易單位）。11-30 至 12-02 可另查 `GET /api/margin?start=2026-11-30&end=2026-12-02`。

例行盤後排程另外核對當日及證交所日曆選出的前 5 個交易日，每輪最多查 6 份融資融券報表。只有報表日期相符且六欄齊全、數值有差異時才寫入。既有融資市值由原有的 FinMind 流程處理。

## 專案結構

```
├── docker-compose.dev.yml     # 開發
├── docker-compose.prod.yml    # 正式（Coolify）
├── backend/                   # FastAPI + DuckDB
│   ├── app/
│   │   ├── main.py
│   │   ├── config.py
│   │   ├── db.py
│   │   ├── twse_client.py
│   │   ├── yahoo_client.py
│   │   ├── scheduler.py
│   │   ├── aggregator.py
│   │   ├── routes/
│   │   └── ws/
│   ├── Dockerfile             # 正式
│   └── Dockerfile.dev         # 開發
└── frontend/                  # React + KLineChart
    ├── src/
    │   ├── components/
    │   ├── hooks/
    │   ├── store/
    │   └── api/
    ├── nginx.conf             # 正式反向代理
    ├── Dockerfile             # 正式
    └── Dockerfile.dev         # 開發
```
