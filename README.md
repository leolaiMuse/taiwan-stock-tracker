# 台股追蹤網站

深色版台股追蹤頁：追蹤清單卡片、AI追蹤強勢股、破底反彈候選、高檔回檔警戒、
成交量/成交額、漲停/跌停、
指數貢獻、法人買賣超、融資增減排行，點任一檔看日K線明細與相關新聞。
紅漲綠跌，上市＋上櫃合併（不含 ETF、權證、興櫃）。

資料由 `update_data.py` 抓證交所／櫃買中心盤後公開資料與 Yahoo Finance，
寫入 `data.json`；GitHub Actions 平日台北時間 14:10、15:30、21:30 自動更新並重新部署。

## 部署步驟（GitHub Pages，免費）

1. 登入 GitHub，右上角「＋」→「New repository」，名稱隨意（例如 `taiwan-stock-site`），
   選 **Public**，不要勾選加入 README，按「Create repository」。
2. 在新倉庫頁面點「uploading an existing file」，把這個資料夾裡的**所有檔案**
   （含 `.github` 資料夾、`index.html`、`data.json`、`update_data.py`、`.nojekyll`、`README.md`）
   拖進去，按「Commit changes」。
   - 注意：`.github/workflows/update.yml` 的資料夾結構要保留。
     如果拖放時 `.github` 沒被上傳，改用「Add file → Create new file」，
     檔名輸入 `.github/workflows/update.yml`，把內容貼上再 commit。
3. 進倉庫的 **Settings → Pages**，Source 選 **GitHub Actions**。
4. 進 **Settings → Actions → General**，確認 Actions 是啟用的；
   「Workflow permissions」選 **Read and write permissions** 後存檔。
5. 進 **Actions** 分頁，點左邊「更新台股資料並部署網站」→「Run workflow」手動跑一次。
   跑完（綠色勾勾）後，Settings → Pages 上面會出現網站網址，
   格式像 `https://你的帳號.github.io/taiwan-stock-site/`，把這個連結傳給朋友就能看。

之後平日 14:10（量額、漲跌停、指數貢獻、AI強勢股）、15:30（法人買賣超）、
21:30（融資增減）台北時間會自動抓新資料、更新網站，不用手動操作。
假日或資料還沒公布時，會保留前一交易日資料並標明日期。

## 本機預覽

```bash
python3 -m http.server 8000
# 瀏覽器開 http://localhost:8000
```

手動更新資料：

```bash
python3 update_data.py
```

## 注意

- 排行與 AI 強勢股評分僅供參考，非投資建議。
- Yahoo Finance 或證交所／櫃買中心任一來源暫時失敗時，該區塊保留舊資料與原日期，
  不會用假數字補。

## 股癌追蹤頁（gooaye.json）

網站最上面有「台股分析｜股癌追蹤」切換，股癌頁也可直接分享
`https://leolaimuse.github.io/taiwan-stock-tracker/#gooaye`。

`gooaye.json` 結構：

- `episodes`：每集 `{epNumber, title, publishedDate, mentionCount, summary, sourceUrl}`，最新在前。
- `cards`：一檔一張卡 `{symbol, name, market(TW/US), currency, price, change,
  changePercent, asOfDate, isThisWeek, latestStance, mentions}`；
  `latestStance` 與每筆 mention 的 `stance` 為
  `bullish`（看多）/`bearish`（看空）/`neutral`（中立）/`mentioned`（僅提及）。
- `mentions`：`{epNumber, publishedDate, stance, context, mentionClose,
  mentionCloseDate, sincePercent}`，最新提到在前。

更新分工：

- **新集數內容**（提到哪些股票、態度、脈絡、集數摘要）由 Muse 排程在股癌
  出新集數後，實際聽節目內容、轉逐字稿、萃取分析，再上傳新的 `gooaye.json`
  到這個倉庫；GitHub Actions 本身不會聽節目。
- **股價**由既有 GitHub Actions 排程（平日 14:10、15:30、21:30 台北時間）
  跑 `update_data.py` 時一併從 Yahoo 更新 `gooaye.json` 的價格、漲跌與
  提到後漲跌幅（`sincePercent`），抓不到的個股保留舊值。美股卡另存
  `bars`（近300個交易日日K，BRK 對應 BRK-B），點卡片開 K 線明細
  （MA5/20/60、年線MA240、布林、壓力/支撐、十字線資訊列、1/3/6個月/1年）＋提及紀錄；
  台股卡開既有台股明細。

## K線指標設定與漲跌停標記

- 明細頁「指標設定」面板可打勾開關：MA5/20/60、EMA5/20/60、主力/外資/投信/融資成本（估算）、布林軌道（20,2σ），以及事件標記（月營收公告、季財報公告、除權息、法說會、處置區間）。預設全開，設定記在訪客裝置（localStorage）。
- 成本線為估算：近6個月法人淨買超以當日收盤加權平均、賣超減倉（主力＝外資＋投信＋自營）；融資成本以融資餘額增減同法估算。非實際持倉成本。資料來自證交所 T86／融資餘額與櫃買三大法人／融資餘額歷史，成本估算窗口為近150個交易日，之後只抓新日期增量更新。
- 事件標記畫在K線圖上方標記列，不擋K線；滑到該日資訊列會顯示事件名稱。來源：證交所／櫃買除權息預告、處置公告、重大訊息中的法說會公告（每日累積）。月營收／季財報公告日無可靠免費批量來源，標示建置中、暫無標記，不編造日期。
- 漲停紅底白字／跌停綠底白字套用到所有排行分頁，判定為精確官方規則：收盤價等於當日漲跌停價（參考價±10%依升降單位取整），不用漲幅門檻猜測；接近漲停但未達漲停價不標記。

## 股票搜尋（search.json + search-bars-*.json）

頁面上方搜尋框可查全部上市／上櫃 4 位數代號個股（含 0050 等 ETF）。
`search.json` 是索引（代號、名稱、市場、收盤、漲跌%），訪客第一次點
搜尋框才載入；近300個交易日日 K 依代號首字分片在 `search-bars-0.json` …
`search-bars-9.json`，點開個股才載入該分片。歷史 K 線首次由
`update_data.py` 從 Yahoo 回補，之後每次排程只 append 當日官方盤後
一根，不重抓全市場。搜尋開啟的個股有完整 K 線與技術指標，但法人
成本／事件標記只有排行與股癌追蹤股有預先計算，畫面會註明。

## 籌碼摘要與跳空缺口／週K

- 明細頁指標設定新增「跳空缺口」「週K」勾選（與 MA／布林／壓力／支撐同一列，預設關閉）：缺口標記畫在 K 線上方標記列（紅▲向上、綠▼向下，資訊列顯示缺口區間）；週K（MA／布林／壓力支撐隨週K重算，區間對應見下），台股、搜尋股、股癌美股明細皆可切換。
- 明細頁訊號清單下方新增「籌碼摘要」：三大法人近5日買賣超累計（外資／投信／自營／合計，張）、融資使用率與券資比、千張大戶持股比例（集保股權分散表第15級距，持股1,000張以上占集保庫存%，每週更新，較上週變化由排程逐週累積）。
- 資料由 `update_data.py` 的 `enrich_chips()` 抓證交所 T86／MI_MARGN、櫃買三大法人／融資融券餘額、集保結算所開放資料（getOD.ashx?id=1-5），全市場一次抓取；排行／股癌明細股內嵌於 `data.json`，全市場另寫 `chips.json` 供搜尋股明細 lazy-load。來源失敗或未公布時保留前值／顯示「—」，不編造。

## 年線、一年區間與 K 線拖曳縮放

- 指標設定 MA 列新增「MA240 年線」勾選（季線後面，預設關閉，萊姆綠線；勾選後資訊列同步顯示年線值）。
- 區間按鈕新增「1年」（日K 240 根）。明細股、搜尋分片、股癌美股 bars 皆保留近300個交易日（`HIST_BARS`），供一年區間與年線計算；成本估算仍只算近150日，盤移到更早日期資訊列成本值可能為空。
- 日K／週K／月K 按鈕在區間按鈕旁。週K、月K 不再由 300 根日K聚合（只有約64週／16月），改另抓 Yahoo 長期週/月K：週K約3年156根（`weeklyBars`，區間按鈕對應13/26/52/156週，年線MA52、季線MA60週有值）、月K約5年60根（`monthlyBars`，區間對應12/24/36/60根，年線MA12）。明細股與加權指數存於 `data.json`、股癌美股存於 `gooaye.json`；搜尋股依代號首字分片 `search-weekly-*.json`／`search-monthly-*.json`，切到週K/月K才 lazy-load。首次回補全市場，之後排程只以日K重算最新兩週/兩月，短歷史股最多每月重試回補。切換區間/週期只重繪圖表，不重渲染明細頁，捲動位置不跳動。
- K 線圖可左右拖曳平移、滑鼠滾輪以游標位置為中心縮放；手機一指移動看十字線、雙指捏合縮放（中點移動同時平移）。切換股票、區間或日/週K 會重置視窗；成交量、MACD、事件/缺口標記與資訊列皆跟隨可見窗口。

## 大盤資訊列（data.json `market`）

標題下方、台股分析｜股癌追蹤切換鈕上方有一列大盤卡片（手機可左右滑）：
加權指數、大盤當日走勢（09:00–13:30 五分鐘線，昨收虛線，滑鼠／手指
移動顯示時間與指數）、櫃買指數、成交金額（上市＋上櫃）、漲停／跌停
家數、三大法人合計買賣超、融資增減。卡片可點：加權指數與走勢卡開
加權指數 K 線明細；成交金額／漲跌停／法人／融資卡切換到對應分頁並
捲動到分頁區。

來源與估算揭露：加權指數與上市成交金額來自證交所 MI_INDEX 大盤統計、
櫃買指數來自櫃買中心 openapi（tpex_index）、上櫃成交金額來自櫃買
每日收盤行情總成交金額、上市法人買賣金額來自證交所 BFI82U、上市
融資金額增減來自證交所 MI_MARGN 信用交易統計。櫃買中心只公布法人
買賣超與融資餘額「張數」不公布金額，上櫃部分的法人金額與融資金額
增減以「張數×收盤價」估算（`otcEstYi`），合計為上市官方金額＋上櫃
估算。大盤當日走勢證交所無免費歷史分時序列，改用 Yahoo Finance
^TWII 五分鐘資料（`intraday.source` 有註明），盤後顯示當日完整走勢
並標日期。14:10 批次法人（15:30）與融資（21:30）尚未公布時，該卡
保留前一交易日數值並標明日期，不編造。

## 分K（1/5/15/60分）

- 明細頁日K／週K／月K 按鈕左邊有「分K」下拉選單：1分K／5分K／15分K／60分K，選了切到最新一個交易日的分K，按日K返回日線。前端以存好的 1 分 K 聚合 5/15/60 分（以開盤時間對齊時段），MA5/20/60、成交量、十字線資訊（時間＋開高低收）、拖曳平移與滾輪/雙指縮放照常；年線/季線/布林/壓力支撐/跳空缺口/事件標記不適用分K，不顯示，畫面有註明。
- 資料誠實揭露：本站為靜態網站、平日盤後分批更新，分K**非即時**，是最近一個交易日的完整分時。`update_data.py` 的 `yahoo_minute()` 抓 Yahoo Finance 1 分 K（`minuteBars`：`date` 交易日、`updatedAt` 抓取時間、`bars` 為 [HH:MM,開,高,低,收,量（股）]），存於明細股與 watchlist/加權指數（`data.json`）、股癌美股（`gooaye.json`）；圖上方註明交易日與資料更新時間。搜尋查到的其他股票不提供分K（全市場分K檔案過大），畫面註明「分K僅排行/股癌追蹤股提供」。
