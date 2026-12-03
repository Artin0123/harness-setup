# agy-metrics

零外部依賴（僅使用 Python 3 標準函式庫）的 Antigravity CLI (`agy`) 與 Remote Control 本地遙測後端 + 油猴內嵌監控插件。

## 功能特色

- **自動啟停**：透過 VS Code 快捷鍵或手動執行 `ensure_server.py` 拉起背景後端服務（`http://127.0.0.1:47891`）；當所有 `agy.exe` 行程結束後約 1 秒優雅關閉（若當下正好有請求前額度正在查詢／重試中，則會待其完成後立即關閉，並設有 5 秒防卡死保護上限）。不採用 `SessionStart` Hook，是因為它必須在**新對話中發送訊息**才會觸發，僅啟動 `agy` 或在舊對話中發送訊息皆不會觸發。
- **Remote Control 內嵌上下文監控（油猴腳本）**：內建 `agy-metrics-overlay.user.js`，直接嵌在 `antigravity.google.com` 對話框模型選擇器右側，以空心圓環呈現上下文比例；點擊展開 2×2 完整統計（模型名稱、上下文 `X / Y`、帳號、快取命中率；其中「帳號」直接唯讀 `agy` 原生 `log/cli-*.log` 對應最新一次請求的帳號，零額外儲存）與單一可滾動輪次明細表（欄位依序為 `執行時間`、`請求數`、`耗時`、`TPS`、`輸入 (已快取)`、`輸出`、`請求前額度`／`請求前額度 (5h)`，附固定底端加總列與 `X 輪對話`）。
- **請求前額度追蹤**：透過即時監看 `conversations/*.db`（含 `-wal`）的新增使用者輸入步驟（`step_type = 14`，並以 `seek(0, 2)` 繞過 Windows NTFS `stat()` 快取），在使用者送出請求當下即建立進行中輪次列（立即顯示 `執行時間` 與 `請求數 = 1`，若已有歷史輪次則對齊最近一次模型，全新對話首輪未寫入實際模型前暫顯示 `—`），並立刻呼叫官方 Google CloudCode PA `fetchAvailableModels`（`{"project": "aicode-consumers"}`）取得當下 `gemini` 與 `3p` 家族的剩餘額度快照（若有可用 `3p` 模型則表頭顯示 `請求前額度 (5h)`，否則顯示 `請求前額度`）；成功即停止不再重試，失敗才最多重試 1 次（間隔 `2s`）；待 `gen_metadata` 寫入該輪結果後自動將快照與實際模型對齊合併。底端加總列不顯示請求前額度；遇到 Token 過期（HTTP 401）時自動於背景執行 `agy models` 透過 `refresh_token` 無感換發新 Token 並重試。
- **跨裝置區網／手機支援**：油猴腳本自動偵測 `127.0.0.1`，若未連線（例如手機瀏覽器）會自動顯示主機 IP 輸入框並儲存於油猴空間；對話框底部工具列支援橫向滑動，面板高度自動貼合標題欄不遮擋。

## 安裝與使用

```powershell
# 從 GitHub 倉庫安裝
agy plugin install https://github.com/Artin0123/harness-setup/tree/master/agy/agy-metrics
```

啟動 `agy` 後：
- **安裝油猴腳本**：開啟 [GitHub Raw 油猴腳本](https://raw.githubusercontent.com/Artin0123/harness-setup/master/agy/agy-metrics/agy-metrics-overlay.user.js) 直接安裝到 Tampermonkey（內建 `@updateURL` / `@downloadURL`，後續可一鍵檢查更新），之後開啟 Remote Control 頁面即可自動連線顯示。
- **區網／手機連線**：啟動指令加上 `--lan` 改綁 `0.0.0.0:47891`（`POST /api/shutdown` 僅限本機 loopback 呼叫以確保安全）。

### 選配：VS Code 快捷鍵一鍵啟動（自動接續最新有效專案對話 + 就緒後直達網頁 + `--lan`）

先透過一行指令同步 `latest_cid.py` 到 `~\.gemini\config\scripts\latest_cid.py`（`latest_cid.py` 與 `ensure_server.py` 皆優先挑選所屬 `~\.gemini\config\projects\<project_id>.json` 存在的最新頂層對話，自動跳過 `outside-of-project` 與已刪專案以確保兩端同步且不跳 `Invalid Project`；若皆無有效專案則統一退回最新一筆頂層對話。純 CLI 亦可單獨執行 `agy -r (python "$env:USERPROFILE\.gemini\config\scripts\latest_cid.py")` 用於 `/compact` 等操作）：

```powershell
irm https://raw.githubusercontent.com/Artin0123/harness-setup/master/agy/sync-setup.ps1 | iex
```

再於 VS Code `keybindings.json` 加入：

```json
"args": {
  "text": "python \"$env:USERPROFILE\\.gemini\\config\\plugins\\agy-metrics\\ensure_server.py\" --lan --open-remote; $cid = python \"$env:USERPROFILE\\.gemini\\config\\scripts\\latest_cid.py\"; if ($cid) { agy -r $cid --remote-control } else { agy --remote-control }\r"
}
```

（若資料庫完全沒有任何對話，`--open-remote` 會自動退回 `fixed` 模式開啟固定入口頁；若原本就只需固定入口也可直接傳 `--open-remote fixed`。腳本會優先從剛啟動的 `cli-*.log` 擷取實際登入帳號 Email 並帶入 `authuser=<email>`，找不到時再依 `ChainedAuth` 順序退回讀取本機憑證；`agy_metrics_quota.db` 與 `ensure_server.log` 皆統一存放在 `~\.gemini\antigravity-cli\plugin_data\agy-metrics\`。）

### 手動優雅關閉背景服務

```powershell
irm -Method Post http://127.0.0.1:47891/api/shutdown
```

### 執行單元測試

```powershell
python -m unittest discover -s .\agy\agy-metrics -p "test_*.py" -v
```
