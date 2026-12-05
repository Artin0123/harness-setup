# agy-metrics

零外部依賴（僅使用 Python 3 標準函式庫）的 Antigravity Hub (`agy --hub`) 單檔啟動器、固定網址跳轉服務、本地遙測與額度後端 + 油猴內嵌監控插件。

> 原先針對雲端 Remote Control 設計的舊版已封存至 [`archive/agy/agy-metrics-remote/`](../../archive/agy/agy-metrics-remote/)。

## 功能特色

- **單檔一鍵啟動 `agy --hub` + 固定入口跳轉**：
  - 執行 `server.py` 即自動設定 `AGY_ENABLE_HUB=1` 並以內建 TTY（Windows ConPTY / POSIX PTY）啟動原生 `agy --hub`，同步在 `http://127.0.0.1:4789` 提供本地遙測與固定跳轉服務；按下 `Ctrl-C` 同時優雅關閉兩端。
  - 每次啟動時自動從 `agy --hub` 輸出擷取最新的隨機 `#t=<token>` 與實際埠號；瀏覽器只需固定開啟 **`http://localhost:4789`**，即自動 `302` 跳轉至 `http://<同Host>:<hubPort>/#t=<token>`（亦會原樣透傳查詢參數，例如 `http://localhost:4789/?customSubagent=build`）。
  - 若啟動前已設定原生區網環境變數 `$env:ANTIGRAVITY_CDE = "true"`（或 `CLOUD_WORKSTATIONS` / `GOOGLE_CLOUD_WORKSTATIONS` / `CLOUD_SHELL` 為 `true`），後端會自動同步綁定到 `0.0.0.0:4789` 並印出區網固定網址，手機只需固定書籤 `http://<電腦區網IP>:4789` 即可直達最新 token。
  - **零自訂參數**：不攔截任何 CLI 旗標，傳給 `server.py` 的所有參數皆 100% 原樣透傳給原生 `agy --hub`（例如 `--hub-port 5500`；若變更預設 `4400` 埠，需同步修改油猴腳本頂端的 `HUB_PORT` 常數）。
- **Hub 內嵌快取命中率指示器與明細面板（油猴腳本）**：
  - 內建 `agy-metrics-overlay.user.js`（`@grant none`，零跨域權限彈窗），直接嵌在 Hub 對話框模型選擇器右側，以快取層疊圖示與百分比顯示**快取命中率**（上下文用量由 Hub 原生指示器負責）。
  - 自動依目前頁面的 `location.hostname` 對應同主機 `4789` 埠，電腦與區網手機皆免手動輸入 IP。
  - 點擊展開面板：上方單排左右顯示「模型名稱」與「帳號」（手機窄螢幕自動換兩行），下方為可滾動輪次明細表（`執行時間`、`請求數`、`耗時`、`TPS`、`輸入 (已快取)`、`輸出`、`請求前額度`／`請求前額度 (5h)`，附底端加總列）。
- **自定義 `.md` 代理內建 Hook 補齊（油猴腳本）**：
  - 原生 Markdown 自定義代理（如 `excludeDefaultComponents: true` 的 `build.md`、`chat.md`）因前導 YAML 不支援宣告 `preInvocationHooks` / `stopHooks`，在 Hub 中無法使用 `/compact` 與 `/goal`。
  - 腳本於 `document-start` 攔截 `/connect-websocket` 的 `GetAgentScripts`、`GetSlashCommands` 與 `StartCascade`，僅為帶有 `mixinConfig` 的自定義代理補齊 `message_delivery`、`context_summary`（啟用 `/compact` 與自動壓縮）與 `goal_stop`（啟用 `/goal`），並在 `StartCascade` 移除 `agentPath` 避免後端重讀磁碟覆蓋設定。
  - 一般對話輪次對送出 payload 零額外 token 開銷（不注入額外系統提示詞或工具）；對話建立後 hook 設定會持久化寫入該對話 `.db`，之後關閉腳本或跨裝置開啟同一對話仍持續有效。
  - **使用須知**：修改磁碟上的 `.md` 代理檔案後，開新對話前請先重整 Hub 頁面或點開一次代理下拉選單，確保前端載入最新版本。
- **即時額度與帳號追蹤**：
  - 即時監看 `conversations/*.db`（含 `-wal`）新增使用者輸入步驟（`step_type = 14`），在送出請求當下直接讀取本機 OAuth Token 呼叫 CloudCode `v1internal:fetchAvailableModels` 取得即時 `gemini` 與 `3p` 家族剩餘額度快照與帳號 Email（遇到 `401` 自動透過 `agy models` 刷新 Token 並重試），並寫入 `~\.gemini\antigravity-cli\plugin_data\agy-metrics\agy_metrics_quota.db`（不使用本地 Language Server `GetUserStatus` RPC，因該端點回傳的是 LS 內部快取，連續發送請求時額度無法即時反映最新扣減）。

## 安裝與使用

```powershell
# 從 GitHub 倉庫安裝插件
agy plugin install https://github.com/Artin0123/harness-setup/tree/master/agy/agy-metrics
```

- **安裝油猴腳本**：開啟 [GitHub Raw 油猴腳本](https://raw.githubusercontent.com/Artin0123/harness-setup/master/agy/agy-metrics/agy-metrics-overlay.user.js) 安裝到 Tampermonkey（內建 `@updateURL` / `@downloadURL`）。
- **啟動方式**：
  ```powershell
  # 本機啟動
  $env:AGY_CLI_DISABLE_AUTO_UPDATE = "true"; python "$env:USERPROFILE\.gemini\config\plugins\agy-metrics\server.py"

  # 開啟區網／手機連線（與原生 agy --hub 相同）
  $env:ANTIGRAVITY_CDE = "true"; $env:AGY_CLI_DISABLE_AUTO_UPDATE = "true"; python "$env:USERPROFILE\.gemini\config\plugins\agy-metrics\server.py"
  ```

  > **提示**：`$env:AGY_CLI_DISABLE_AUTO_UPDATE = "true"` 為 `agy` 原生環境變數（值必須為小寫 `"true"`），可停用每 15 分鐘一次的背景自動更新檢查，避免背景刷新 Token 時在 Windows 畫面上閃出終端機視窗。

### 選配：VS Code 快捷鍵一鍵啟動

僅啟動服務（搭配瀏覽器固定書籤 `http://localhost:4789`）：

```json
"args": {
  "text": "$env:ANTIGRAVITY_CDE = 'true'; $env:AGY_CLI_DISABLE_AUTO_UPDATE = 'true'; python \"$env:USERPROFILE\\.gemini\\config\\plugins\\agy-metrics\\server.py\"\r"
}
```

啟動並自動開啟本機瀏覽器（設定 `AGY_METRICS_OPEN_BROWSER=1` 後，`server.py` 會在擷取到最新 `#t=<token>` 的當下直接開啟 `http://localhost:4789`，無需外部輪詢也不會閃過等待頁）：

```json
"args": {
  "text": "$env:ANTIGRAVITY_CDE = 'true'; $env:AGY_CLI_DISABLE_AUTO_UPDATE = 'true'; $env:AGY_METRICS_OPEN_BROWSER = '1'; python \"$env:USERPROFILE\\.gemini\\config\\plugins\\agy-metrics\\server.py\"\r"
}
```

### 執行單元測試

```powershell
python -m unittest discover -s .\agy\agy-metrics -p "test_*.py" -v
```
