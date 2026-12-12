# 香港飛日本・最平直航機票雷達 (HKG → FUK / KIX / NRT / HND)

每日上午 **10:00 AM（香港時間 HKT）** 自動搜尋未來 **3 個月（90 天）**、行程 **5 至 8 天**、由香港（HKG）直航來回日本四大機場的最平經濟艙機票，自動生成靜態互動網頁並部署上 Vercel。

## 追蹤航線與條件
- **出發地**：香港國際機場 (`HKG`)
- **目的地**：福岡 (`FUK`)、大阪關西 (`KIX`)、東京成田 (`NRT`)、東京羽田 (`HND`)
- **航班條件**：只限直航、同機場來回、1 位成人、經濟艙、港幣 (`HKD`)
- **行程長度**：5、6、7、8 天
- **資料來源**：Google Flights 公開票價（涵蓋 HK Express、樂桃航空等廉航及傳統航空）

## 專案結構
- `scripts/fetch_flights.py`：並發抓取 90 天 × 4 機場 × 4 種天數的直航票價，寫入 `public/data.json` 並生成 `public/index.html`
- `scripts/template.html`：互動式單頁儀表板模板（摘要卡、篩選排行榜、3 個月價格熱力圖月曆、Google Flights 一鍵預訂連結）
- `public/index.html` & `public/data.json`：部署到 Vercel 的靜態輸出檔案
- `.github/workflows/daily-update.yml`：每日 10:00 AM HKT（`0 2 * * *` UTC）自動排程更新
- `vercel.json`：Vercel 靜態輸出設定（`outputDirectory: "public"`）

## 本機手動執行
```powershell
.\.venv\Scripts\python.exe scripts\fetch_flights.py --days 90 --workers 8
```
執行後直接用瀏覽器打開 `public\index.html` 即可預覽。

## 部署到 GitHub + Vercel（只需設定一次）
1. 在 GitHub 建立新 repository（例如 `hkg-japan-flights`），將整個資料夾推送上去。
2. 到 GitHub repo 的 **Settings → Actions → General → Workflow permissions**，確認已勾選 **Read and write permissions**（讓每日排程可以自動 commit 更新後的 HTML）。
3. 登入 [Vercel](https://vercel.com)，點 **Add New → Project**，選擇剛才建立的 `hkg-japan-flights` repo，直接按 **Deploy**（`vercel.json` 已自動設定輸出 `public/`）。
4. 完成！之後每日 10:00 AM HKT GitHub Actions 會自動更新 `public/index.html` 並觸發 Vercel 自動重新部署；你也可以隨時在 GitHub 的 **Actions** 分頁按 **Run workflow** 手動立即更新。
