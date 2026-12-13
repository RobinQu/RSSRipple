# RSSRipple Web UI Functional Cases

## Dashboard

1. Open `/`.
2. Assert the Dashboard heading is visible.
3. Assert active Agent, active channel, downloading, and pending decision summary cards are visible.
4. Assert shortcut buttons for adding a channel and adding an Agent are visible.
5. Assert the "下载代理" section below the stats shows up to 4 active agent cards (half width each, name links to agent detail, with subscribed-works/condition summary) and an in-progress downloads list or its empty fallback text.
6. Assert the "活跃下载" card sits below the 下载代理 section.
7. Assert the pending-decisions area: with pending items, a warning-styled "待决策" card with confirm/skip actions; with none, a "暂无待决策事项" hint directly under the stats and no 待决策 card.

### Direct download from a metadata confirmation

1. Open the metadata confirmations tab. Confirm that unlinked, ambiguous, incomplete and batch resources without a download task each offer 直接下载. Check that all actions have an icon and a borderless label.
2. Open a row and verify the release title in the existing task dialog. Cancel and verify no task was submitted. Check that the download action remains available after cancellation or a rejected creation request (HTTP 422).
3. Select a mock downloader. Check its keep-seeding default, override it and create the task. Verify the original resource ID, downloader ID and chosen setting in the single `POST /tasks`. The download button disappears immediately, even if the overview refresh fails. The row stays editable and shows its task status.
4. Simulate a created task with `status=error`. Verify the downloader failure warning and the error tag. Reload and check that resources with tasks, including failed, cancelled and completed tasks, show only Files, Full edit and Ignore.
5. Open a pending or failed organize plan for the same resource and click 编辑作品与文件关联. Unlinked resources start on work selection. Already linked resources start on file mapping. Verify both entry points and mobile layout with `frontend/tests/dashboard-direct-download.cjs` against local Vite and mocked API responses.

## Import an unlinked video with its original name

1. Use a temporary library and an unlinked completed video. Open the plan labelled 待选择整理方式. Verify that execution is disabled and the existing association editor is still available.
2. Choose 原样入库, select a destination and type a subfolder. Check that a seeding task offers only hardlink and copy. Generate the plan and verify the original file name, relative folders and effective file operation.
3. Change the subfolder. Execution stays disabled until the new plan is generated. Preview an original-name rule with an original title filter and verify the same paths.
4. Run `frontend/tests/organize-preserve.cjs` with `PLAYWRIGHT_MODULE` and either `PROBE_URL` or `PROBE_DIST` for the mocked Chinese and English desktop and mobile cases.

## Channel Create, Preview, Fetch, And Resources

1. Open `/channels/new`.
2. Enter a channel name and one supported RSS URL, for example `https://dmhy.org/topics/rss/rss.xml`.
3. Turn off automatic metadata search and choose no title cleaning for a non-LLM smoke run.
4. Assert the field mapping JSON textarea is visible and prefilled.
5. Click validate.
6. Assert a valid RSS message appears and the AI analysis button does not start loading when field mapping JSON is already present.
7. Click preview.
8. Assert the preview panel shows entries and parsed fields.
9. Submit the form.
10. Assert the channel list contains the new channel with local matching metadata mode.
11. Click manual fetch for the new channel.
12. Open the channel detail page.
13. Assert the resource total is positive, the resource table renders, and pagination limits the current page to the configured page size.
14. Click a resource row.
15. Assert the resource detail drawer opens with metadata correction actions.
16. Select several resources linked to works and click 生成过滤规则.
17. Assert the generated conditions are grouped by work under the 作品订阅 section (each work card holds its own conditions, common conditions folded into every work), and the 全局规则 section below is empty (manual editing only).
18. Switch between 新建 Agent and 应用到已有 Agent; assert the merge hint states generated rules only apply at the work level and never modify the target agent's global filter.

## Downloaders

1. Open `/downloaders`.
2. Assert the downloader list table and add button are visible.
3. Open the add downloader form.
4. Assert the default download directory is pre-filled with `/downloads/complete`.
5. Enter a Transmission RPC URL, for example `http://transmission:9091/transmission/rpc` (the default download directory can be kept as-is).
6. Submit the form.
7. Assert the downloader detail page opens.
8. Click test connection.
9. Assert the page remains usable and the Transmission torrent list can be refreshed.
10. Open the edit form, change the RPC URL without saving, and click test connection; assert the probe runs against the form's unsaved values (the result toast reflects the new URL, and the stored status is unchanged).

## Agents

1. Open `/agents`.
2. Assert the Agent list table and new Agent button are visible.
3. Assert each row shows channel, downloader, status, scope, conflict handling, LLM state, and run/delete actions only (no pause/resume shortcut).
4. Pause an Agent from its detail header and confirm the warning explains that an active run finishes naturally.
5. Assert the Paused badge appears, Run Now/Run From Start Time and decision confirm/AI actions are disabled, while decision skip and existing task controls remain available.
6. Resume the Agent from the detail header, reload, and assert the Active state persists and run actions are enabled.

## Works Repository

1. Open `/works`.
2. Assert the repository heading, the 4-way segmented control (全部/剧集/电影/音频), the search box, and the 元数据源设置 button are visible.
3. Assert the works table shows columns 类型/标题/评分/状态/季集(年份)/分类, or the 暂无作品数据 empty state.
4. Enter a known title fragment in the search box.
5. Assert the table filters to matching rows.
6. Switch the segmented control to 剧集 and then 电影; assert only rows with the corresponding type tag remain.
7. Click a row; assert the work detail page opens (series detail shows 剧集列表 + 最近资源 cards; movie detail shows 最近资源), then navigate back.
8. Open `/series` and `/movies` directly; assert both redirect to `/works`.

## System Settings

1. Open `/settings`.
2. Assert the LLM API card (API Key with 已配置/未配置 tag, 模型, Base URL, 启用思考 switch) is visible.
3. Assert the 外部搜索数据源 card lists TMDB / Jina Search + Reader / Exa Agent rows (启用 switch + API Key field each) and a Wikipedia switch without API key.
4. Assert 保存更改 is disabled while nothing has been modified.

## Libraries And Organize Rules

1. Open `/libraries`.
2. Assert the Library cards/table (name, root path, kind, Plex section, pending-plan count) and the add button are visible.
3. Add a Library with an absolute root path; assert it appears in the list. Try a relative root path; assert the form shows a validation error and nothing is created.
4. Edit the Library (name/kind/plex_section/subtitle_lang_map); assert changes persist after refresh.
5. Assert the organize rules table below lists rules ordered by priority with enabled switches and priority move up/down controls.
6. Create a rule: pick a target Library, edit the filter with the FilterBuilder, fill a path template via a built-in preset button (TV / movie), and open the preview; assert the preview shows per-file src→dst rendering without creating any plan.
7. Assert invalid templates (unknown placeholder / absolute path) and value-less filter operators are rejected with validation errors.
8. Toggle a rule's enabled switch and reorder priorities; assert order and state persist after refresh.
9. Delete a Library that has no rules/plans; assert it disappears. Delete one referenced by a rule or plan; assert a blocked (409) error is shown.

## Organize Plans

1. Open `/organize`.
2. Assert the 计划/审计 Tabs, the status filter Tabs, the library filter, and the paginated plans table (status, library, category, ops summary, created_at) are visible.
3. With an auto_execute rule active and a completed download, assert a plan appears and transitions to done without manual action; open its detail Drawer and assert the per-file src→dst list (move/keep/movedir color-coded), the payload snapshot JSON, and the audit timeline are shown.
4. With no matching rule, assert a 待分类 plan (no library) appears; open it, assign a Library (and category for category templates), and assert the op destinations are re-rendered; then execute it and assert it turns done and files land under the Library root.
5. Select multiple pending plans and run batch execute; assert each row reports its own result and one failure does not block the others.
6. Cancel a pending plan; assert it becomes cancelled and its execute action disappears. For a failed plan, retry and assert it converges once the disk conflict is fixed.
7. Switch to the 审计 Tab; assert paginated audit entries newest-first, and filtering by plan id shows only that plan's entries.

## Metadata Eval Labeling Tool

Base URL: `http://localhost:9002`.

### Eval Smoke Load

1. Open `/`.
2. Assert the `Metadata Eval` heading is visible.
3. Assert feed checkboxes for `mikanani`, `kisssub`, `eztv`, and `dmhy` are visible.
4. Assert `Load Titles`, `Run All`, `Run Selected`, dataset selector, `New`, and `Delete` controls are visible after initial title load.
5. Assert at least one title card is rendered.
6. Assert stats for Total, Pending, Draft, Accepted, Skipped, TMDB, Exa, and Wiki are visible.

### Dataset Create And Search Method Selection

1. Open the eval tool.
2. Click `New`.
3. Assert the `New Dataset` modal opens.
4. Assert `Metadata Search Method` defaults to `Exo Agent Search`.
5. Select `TMDB Search`.
6. Click `Create`.
7. Assert the dataset selector changes to a dataset name beginning with `tmdb-eval-`.
8. Click `New` again.
9. Leave `Exo Agent Search` selected and click `Create`.
10. Assert the dataset selector changes to a dataset name beginning with `exa-eval-`.

### Dataset Switch Auto Save

1. Open the eval tool and create or select a dataset.
2. Edit the first title card.
3. Change `Clean Title` to a recognizable marker value.
4. Click `Save Changes`.
5. Select another dataset from the dataset selector.
6. Select the original dataset again.
7. Assert the edited card remains in `Draft` status and the marker value is retained.

### Label Edit, Accept, And Skip

1. Open the eval tool with loaded titles.
2. Click `Edit` on a pending or draft card.
3. Assert the edit modal opens with Raw Title, Clean Title, Content Type, Episode, Season, Title CN, and Title EN fields.
4. Fill `Clean Title`, choose a content type, and click `Save Changes`.
5. Assert the card status becomes `Draft`.
6. Click `Accept`.
7. Assert the card status becomes `Accepted`.
8. Click `Un-accept`.
9. Assert the card returns to `Draft`.
10. Click `Skip`.
11. Assert the card status becomes `Skipped`.

### Selection And Bulk Controls

1. Open the eval tool with loaded titles.
2. Select the checkbox on the first card.
3. Assert the selection hint shows `1 selected` and `Run Selected` is enabled.
4. Click `Select All`.
5. Assert all visible cards are selected and the button changes to `Deselect All`.
6. Click `Deselect All`.
7. Assert no card is selected and `Run Selected` is disabled.

### Dataset Delete

1. Create a dataset whose name starts with `exa-eval-` or `tmdb-eval-`.
2. Click `Delete`.
3. Confirm the browser dialog.
4. Assert the dataset selector no longer contains the deleted dataset.
5. Assert another dataset is selected or a fresh default dataset is created.

## UI Execution Record

Record each manual or automated UI validation run with:

- Date/time
- Browser or tool
- Base URL
- Test cases executed
- Result: pass/fail/blocked
- Evidence: screenshots, console/network errors, or relevant command output
- Notes and follow-up defects
