# 多平台 AI 協作協定（AgentQ）通用版

> 來源：jokersosmart/Project_2md_controll 的 `docs/project-management/agent-collaboration-protocol.md`（共識摘要 v4，懸賞制，五狀態）。
> 本版只保留和專案無關的規則，拿掉該專案專屬的 PRD 決策編號、Gerrit、公司資料隔離等內容。

## 1. AgentQ 是什麼

AgentQ 是讓一位使用者和多個 AI 平台（Claude Code、Cursor、Codex、Gemini、Grok Build、MUSE 等）一起開發同一個 repo 的任務看板。
每件工作是一張卡片，卡片狀態存在 git 的 `governance` 分支，所有平台都讀寫同一份，所以不會各做各的、互相覆蓋。
程式有兩套，都只用 Python 標準函式庫：

- `tools/agentq/`：任務佇列 CLI，負責建卡、核准、認領、交件、結案。
- `tools/agentq_board/`：視覺化看板，在瀏覽器看工單和進度，屬選用。

## 2. 角色

| 角色 | 誰 | 做什麼 |
|---|---|---|
| 規劃者 | Agent 起草、使用者核准 | 拆卡片、排依賴 |
| 工作者 | 任何有空的 Agent | 認領並完成卡片 |
| 審查者 | 兩個互相隔離的全新審查 | 雙重獨立審查 |
| 整合者 | Agent 跑驗收、使用者結案 | 合併、勾選 `tasks.md` |

## 3. 卡片

- 編號：`C-<規格編號>-<NN>`，例如 `C-001-01`。
- 一張卡片是一個能用單一驗收指令判定的小工作，事先列出會動到的檔案 `touches`，一個 Session 內做得完。
- 主要欄位：`id`、`title`、`ref`（對應 `specs/.../tasks.md#Txxx`）、`depends_on`、`touches`、`accept`（驗收指令）、`status`、`owner`、`branch`。
- `tasks.md` 是範圍和驗收的依據，只有使用者結案時才勾選。

## 4. 五個狀態

```
草稿 ──(核准)──→ 待承接 ──(認領)──→ 進行中 ──(交件)──→ 驗收中 ──(結案或取消)──→ 已關閉
```

- 草稿 `draft`：等使用者核准。Agent 自己提出的任務一律先是草稿。
- 待承接 `open`：公開懸賞，或指派給某個 Agent。指派 4 小時沒接受就轉回懸賞。
- 進行中 `in_progress`：由認領的 Agent 負責。
- 驗收中 `in_review`：等驗收和使用者決定，Agent 不再修改。
- 已關閉 `done`：結案或取消，取消要寫原因。

## 5. 操作流程

```bash
# 第一次使用（bootstrap 已做過可略過）
python -B -m tools.agentq init

# 開工前看看板
python -B -m tools.agentq --actor codex status

# 建草稿卡
python -B -m tools.agentq --actor codex draft --id C-001-01 --title "..." --touches "specs/001-*/*" --accept "<驗收指令>" --ref specs/001-xxx/tasks.md#T001

# 使用者核准
python -B -m tools.agentq --actor joker approve C-001-01

# 認領（懸賞）或接受指派
python -B -m tools.agentq --actor codex next --agent codex
python -B -m tools.agentq --actor claude-code accept C-001-01 --agent claude-code

# 交件、退件、結案
python -B -m tools.agentq --actor codex submit C-001-01
python -B -m tools.agentq --actor joker reject C-001-01 --reason "..."
python -B -m tools.agentq --actor joker close C-001-01
```

各子指令的參數用 `python -B -m tools.agentq <子指令> --help` 查看。

## 6. 分支與 commit

- 長期分支只有 `main`，任務狀態放 `governance`。
- 每張卡片一條分支 `joker/<卡片ID>-<短名>`，換 Agent 接手也不換分支。
- 同步用 `git rebase origin/main`。
- commit 格式 `type(scope): 摘要`，並加上 `Card:`、`Agent:`、`Evidence:`、`Next:`。
- Agent 可以推卡片分支和 `governance`，`main` 由使用者或整合者處理。
- 不要手動改 `governance` 分支。

## 7. 防止互相覆蓋

- 資料夾跟 Agent：需要隔離時用 repo 外的 worktree。
- 分支跟卡片：方便別人接力。
- `touches` 認領：和進行中卡片重疊就不能認領，避免合併衝突。

## 8. 失聯

- 認領後 30 分鐘還沒有第一個 commit，下一個執行 `next` 的 Agent 會釋放它。
- 2 小時沒有新 commit 視為疑似失聯，要換人需使用者確認，原分支保留。
- 開工時如果看到疑似失聯的卡片、待核准的草稿或逾時的指派，要先告訴使用者。

## 9. 視覺化看板

```bash
python -B -m tools.agentq_board --open
```

Windows 可以雙擊根目錄的 `Open-AgentQBoard.cmd`。看板只在本機 `127.0.0.1` 開啟，每 60 秒同步一次 `governance` 分支。

## 10. 不做的事

- 不架伺服器或資料庫。
- Agent 不自動接手別人的卡、不自行核准草稿、不自己結案。
