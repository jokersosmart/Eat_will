# AGENTS.md：所有 AI 平台共用的規則來源

> 這份檔案是本 repo 的**唯一規則來源**。`CLAUDE.md`、`GEMINI.md` 只指向這裡，不另外寫規則。
> 要改規則，只改這一份。

## 1. 開工前先讀

1. [`CONTEXT.md`](CONTEXT.md)：這個專案是什麼、用哪些詞。
2. [`HANDOFF.md`](HANDOFF.md)：目前做到哪、下一步是什麼。
3. [`.specify/memory/constitution.md`](.specify/memory/constitution.md)：專案憲章。
4. [`docs/project-management/agent-collaboration-protocol.md`](docs/project-management/agent-collaboration-protocol.md)：多平台協作規則（AgentQ）。
5. 執行 `python -B -m tools.agentq --actor <你的 Agent id> status`，看誰正在做什麼。

## 2. 適用平台

Claude Code、Cursor、Codex、Gemini CLI、Grok Build、MUSE，以及其他會讀 repo 的 AI。
每個 Session 都視為一個獨立成員。預設名冊的 Agent id：`codex`、`claude-code`、`cursor`、`antigravity`、`gemini`、`grok`、`muse`。
名冊裡沒有的 id，可以用 `python -B -m tools.agentq roster set <id> --available` 加上。

## 3. Spec-kit 規格流程

規格放在 `specs/<NNN>-<名稱>/`，依序產出：

1. `spec.md`：要做什麼、給誰用、驗收情境（Given-When-Then）、不做的事。
2. `plan.md`：怎麼做、技術選擇。
3. `tasks.md`：拆成可以獨立驗收的小工作。

各平台的呼叫方式：Codex、Claude Code、Cursor、Grok Build 用 speckit 技能（`.agents/skills/`、`.claude/skills/`、`.cursor/skills/`、`.grok/skills/`）；Gemini CLI 用 `/speckit.specify` 等指令（`.gemini/commands/`）。
沒有技能功能的平台（例如只能聊天的介面），直接照 `.specify/templates/` 的範本寫檔案即可。

需求模糊時，先用 grill-me 拷問：讀 [`.agents/skills/grill-me/SKILL.md`](.agents/skills/grill-me/SKILL.md)，一輪一輪問到共識，共識前不動手。

## 4. 五階段開發護欄

1. **拷問**：需求不清楚先釐清，取得共識。
2. **短規格加決策紀錄**：規格寫錯就直接改規格並記下理由，不在舊內容上面疊補丁。
3. **垂直切片**：任務要切成從頭到尾走得通、馬上看得到成果的小塊。
4. **先出考卷再作答**：寫程式前先寫會失敗的驗收測試。
5. **雙重獨立審查**：完成後由兩個全新、互相隔離的審查各看一次，兩個都通過才算完成。

## 5. AgentQ 多平台協作

- 「誰正在做什麼」只看 AgentQ。狀態存在 git 的 `governance` 分支，由 `tools/agentq/` 讀寫。
- 流程：建草稿卡 `draft` → 使用者核准 `approve` → 認領 `next` 或 `accept` → 在卡片分支 `joker/<卡片ID>-<短名>` 開發 → 交件 `submit` → 使用者結案 `close`。
- 同一時間同一批檔案只有一個 Agent 在寫。認領時 `touches` 和進行中的卡片重疊就不能認領。
- 需要隔離時用 `git worktree add <repo 外路徑> <卡片分支>`，不要在共用資料夾切分支。
- 每個 commit 帶 `Card:`、`Agent:`、`Next:` 三行，`Next:` 寫下一步要做什麼。
- Agent 不直接推 `main`，不手動改 `governance` 分支，不自己勾選 `tasks.md`。
- 不刪除、不重設、不覆寫別人的工作區、未提交的修改或草稿。
- 視覺化看板是選用的：`python -B -m tools.agentq_board --open`（Windows 可雙擊 `Open-AgentQBoard.cmd`）。

## 6. 思考與決策紀錄

- 每個 Session、每個使用者 Turn，先確認：真正要的結果、不能違反的限制、手上的證據、需要查證還是可以直接做。
- 預設用輕量紀錄：每個 Turn 在回覆中留一行思考習慣檢查，例如「思考檢查：#19 證據基礎，已核對 README 與測試結果。」
- 只有做決策、進行不可逆或高風險的變更時，才在 `docs/reports/YYYY-MM-DD-<主題>-session.md` 追加完整的 `## Turn-NN` 紀錄，並在最後回覆附上連結。
- 沒實際跑過的測試或審查，不能寫成通過。
- 詳細格式見 [`docs/project-management/thinking-decision-protocol.md`](docs/project-management/thinking-decision-protocol.md)。

## 7. 上下文快滿時換對話

- 上下文用到大約八成時，先 commit 目前成果，更新 `HANDOFF.md`（狀態、已決定的事、下一步、相關檔案），再請使用者開新對話。
- 新對話只要讀第 1 節列出的檔案就能接手，不必重讀完整對話紀錄。
- `conversation-record.md` 只追加、不改寫，保留原文。

## 8. 寫作與資料

- 文件用繁體中文（台灣），白話，不用破折號。
- 密碼、金鑰、`.env` 不進 git。
- 不刪除檔案；不要的內容移到 `archive/`。
