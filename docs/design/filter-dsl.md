# Filter DSL 规范

Agent 的 `filter_config` 和 AgentWork 的 `filter_overrides` 均使用统一的布尔查询 DSL，类 Elasticsearch bool query 结构。

### 类型定义

```
FilterConfig = BoolCondition

BoolCondition = {
  "combinator": "and" | "or",
  "conditions": Array<BoolCondition | FieldCondition>,
  "is_not": bool?   // 可选，对整个条件组取反，默认 false
}

FieldCondition = {
  "field": "subtitle_group" | "subtitle_groups" | "resolution" | "source" | "video_codec" |
           "audio_codec" | "subtitle_type" | "container" | "file_size" |
           "episode" | "season" | "episode_start" | "episode_end" |
           "absolute_episode" | "is_batch" | "subtitle_langs" |
           "episode_confidence" | "content_type" |
           "title_raw" | "title_cn" | "title_en" | "search_title" |
           "movie.rating" | "movie.year" | "series.rating" | "series.year" |
           "movie.collection" | "series.collection" | "collection" |
           "series.genre" | "movie.genre" | "series.is_anime" | "movie.is_anime",
  "operator": "eq" | "ne" | "contains" | "fuzzy" | "in" | "regex" |
              "gt" | "gte" | "lt" | "lte" |
              "is_empty" | "is_not_empty",
  "value": string | number | boolean | string[]
           // is_empty / is_not_empty 不需要 value，key 可省略
}
```

FieldCondition 也被 **Agent 优选偏好**（`pick_preferences`）复用：一个有序 FieldCondition 列表，用于冲突解决中的确定性候选排序（只排序不过滤，见 business-logic.md「优选偏好层」）；校验共用同一套字段/操作符白名单（`validate_field_conditions`）。

`subtitle_groups` 是规范字幕组字段（列表）。`contains`、`in`、`fuzzy`、`regex` 按成员求值；`eq`/`ne` 保持完整列表精确比较。旧 `subtitle_group` 规则由 `scripts/subtitle_groups_eval.py --apply` 转换并保留精确单组语义。

### 求值语义

- **BoolCondition**：
  - `combinator="and"`：`conditions` 中所有子条件均通过时，本组通过。
  - `combinator="or"`：`conditions` 中任一子条件通过时，本组通过。
  - `is_not=true`：对最终结果取反。
- **字段类型与 operator 支持**：
  - 数字字段（`file_size`, `episode`, `season`, `episode_start`, `episode_end`, `absolute_episode`）支持：`eq`, `ne`, `gt`, `gte`, `lt`, `lte`, `in`。
  - 关联作品字段（`movie.rating`, `movie.year`, `series.rating`, `series.year`）是带命名空间的数字字段，取值来自资源关联的 Movie/TVSeries，支持的操作符同数字字段：
    - `rating`：作品评分，0-10 量程（TMDB `vote_average` 等来源，见 data-models.md）。
    - `year`：作品年份，由 `Movie.release_date` / `TVSeries.start_date` 取年份派生。links-carried 合集包（终态 multi_season，互斥 FK 全清、作品在 `resource_work_links` 上）无单一关联作品，`year` 回退聚合全部已加载 link 作品的**最晚**年份（max）；无日期作品不参与聚合，全部无日期时仍为空。links 或其作品未 eager-load 时按空值处理（求值点须链式 `selectinload(FileResource.work_links).selectinload(ResourceWorkLink.series/movie)`）。频道必填 `year` 键同口径跨 links 取最晚；其余作品字段（rating/is_anime/genre 等）在 links 形态下仍取首个 link 作品；「首个」按 series 优先、`season_number` 升序（未知季最后）、id 决胜，避免批量创建导致 `created_at` 相同而让 Channel 确认与编辑向导取到不同作品。
    - 资源未关联作品（或关联关系未加载）时字段值为空，适用空值语义：`gte 7` 不通过、`ne 7` 通过、可用 `is_empty`/`is_not_empty` 显式匹配。
    - 求值路径（rules-preview、test-filter、Agent 运行、回填提交）查询 FileResource 时必须 `selectinload` `series`/`movie` 关系，异步会话禁止触发 lazy load；未加载的关系按"无关联作品"处理。
  - 合集字段（`movie.collection`, `series.collection`）是带命名空间的字符串字段，取值为作品所属 WorkCollection 的显示名（`title_cn or title_en`），支持字符串字段操作符：
    - 解析链有两层：资源的 `series`/`movie` 关系 + 作品的 `collection` 关系，任一未 eager-load（或未关联）时值为空，适用标准空值语义（`eq` 不通过、`ne` 通过、空值匹配用 `is_empty`/`is_not_empty`）。
    - 所有求值过滤的查询点必须链式加载 `.selectinload(FileResource.series).selectinload(TVSeries.collection)`（movie 同理），否则过滤静默误评。已知求值点：Agent 派发（main.py 后台任务）、回填提交、rules-preview、test-filter、PendingDecision LLM 重选。
  - 资源级合集字段（`collection`，无命名空间）是字符串字段，取值为资源**直接**关联的 WorkCollection 显示名（franchise 多作品包的 `resource.collection_id`，见 data-models.md「合集资源识别」），操作符与空值语义同上；求值点须 `selectinload(FileResource.collection)`。
  - 布尔字段（`is_batch`, `series.is_anime`, `movie.is_anime`）支持：`eq`, `ne`。value 接受原生 bool、数字 `1/0`、字符串 `"true"/"false"/"yes"/"no"/"1"/"0"`。
    - `series.is_anime` / `movie.is_anime` 是带命名空间的三态布尔字段，取值来自资源关联的作品（True=日本动画 / False=确认实拍 / NULL=未判定，见 data-models.md「is_anime 判定约定」）。bool 空值语义与标量空值规则一致：值为 NULL 时正取值操作符（`eq`）不通过、`ne` 通过；区分「确认非动漫」（False）与「未判定」（NULL）必须用 `is_empty`/`is_not_empty`。（此前 bool 字段 NULL 被当 False 求值，已修正为与本文档记载的空值语义一致；`is_batch` 为 NOT NULL 不受影响。）
  - 列表字段（`subtitle_langs`）支持：`eq`, `ne`, `contains`, `in`。
    - `contains`：value 是单个 tag，若列表元素包含该 tag（大小写不敏感）则通过。
    - `in`：value 是 tag 数组，任一元素在列表中即通过。
    - `eq` / `ne`：视为**集合相等/不等**（忽略顺序）。
  - genre 字段（`series.genre`, `movie.genre`）是带命名空间的列表字段，取值为资源关联作品的 `genre`（封闭 TMDB 27 类英文 canonical 名，见 data-models.md「genre 取值约定」），支持操作符与逐元素语义同列表字段；资源未关联作品时值为空，适用标准空值语义。
  - 枚举字段（`episode_confidence`）在存储层是普通字符串，走字符串字段求值路径；UI 限制取值为 `"raw" | "reconciled" | "ambiguous" | "manual"`。
  - 作品类型字段（`content_type`）是派生枚举字符串字段：值由资源互斥的作品 FK 派生——`series_id` 非空 → `"tv"`、`movie_id` 非空 → `"movie"`、`audio_work_id` 非空 → `"audio"`、三者皆空（未识别、仅挂 WorkCollection 的 franchise 包、以及作品单季化后 FK 全清的 links-only multi_season 包）→ 空值（适用标准空值语义，`is_empty` 可匹配）。走字符串字段求值路径；UI 限制取值为 `"tv" | "movie" | "audio"`。franchise 可混合 TV/电影/OVA 且按不变量清除 flat FK，不存在合法的单一枚举值，因此该字段对 franchise 必填门禁不适用；其形态由 `is_batch` + `resource_collection` 表达。links-only multi_season 包的必填字段**展示/门禁**经 `resource_work_links` 派生媒介（required_fields `_semantic_field_value`），但 DSL 求值本身只读 FK id、不感知 links。该派生只读 FK id，无需 eager-load作品关系，所有求值点均安全。
  - 字符串字段（其余全部）支持：`eq`, `ne`, `contains`, `fuzzy`, `in`, `regex`。
- **operator 语义**（字符串比较均忽略大小写）：
  - `eq`：字段值等于 value（字符串去首尾空格后比较）。
  - `ne`：字段值不等于 value。
  - `contains`：字段值包含 value 子串。
  - `fuzzy`：使用内置相似度（`text_normalizer.similarity_score`：Levenshtein 比率与 bigram Dice 系数取较大值）>= 70 判定为匹配。
  - `in`：value 为字符串数组（或逗号分隔字符串拆分为数组），字段值命中任一元素（子串匹配，等价于多值 OR contains）。
  - `regex`：用 `re.search(pattern, field_value, re.IGNORECASE)` 匹配。**ReDoS 限制**：pattern 长度上限 200 字符，且禁止嵌套量词（量词化分组内再含量词，如 `(a+)+`、`(x|y+)*`——Python `re` 无执行超时，灾难性回溯不可中断，故以静态检测拦截）；保存时违规返回 422，存量违规配置在求值时视为不匹配并记 warning 日志（`check_regex_safety`）。
  - `gt/gte/lt/lte`：数值大小比较。
- **空值操作符**：`is_empty` / `is_not_empty` 对所有字段类型可用，不需要 `value`（key 可省略）。空定义为 `None`、空白字符串或空列表；数字 `0` 与布尔 `false` 不算空。匹配空字段必须用这两个操作符，**禁止**用 `eq ""` 表达。
- **空值处理**：若字段值为 None/空：
  - 对于 `is_required` 语义由 DSL 外层决定——即空值时 `eq/contains/fuzzy/regex/gt/...` 判定为不通过；`ne` 判定为通过。
- **非空值校验**：所有取值操作符（`eq/ne/contains/fuzzy/in/regex/gt/...`）的 `value` 在保存时（`validate_filter_config`，Agent 创建/更新接口）必须非空——空字符串、纯空白、null 一律返回 422。原因是 `eq ""` 这类条件对任何资源都不通过（正操作符遇空值失败，非空值又不等于 `""`），保存即静默过滤掉全部资源。校验只拦截保存，存量配置的求值语义不变。
- **频道必填字段门控**：频道必填字段清单 `required_metadata_fields` 覆盖**全部 DSL 字段**（资源级字段以 DSL 字段名为目录键；作品字段按 `series.`/`movie.` 成对归入语义键 `rating`/`year`/`genre`/`is_anime`/`collection`；资源级 franchise 合集展示名走 `resource_collection` 键）。该清单下 Agent 的 `filter_config` 与各 work 的 `filter_overrides` 在保存时仅允许使用资源级字段 + 已声明字段映射的作品字段，违规 422；运行时还按资源形态检查全部适用必填值，缺任一字段即阻止 Agent 过滤/派发并进入 Channel 文件资源待确认。清单**强制且创建后只增不删**：代码强制基线永不可清除；基线＝基础必选五件套（`search_title/content_type/is_batch/year/is_anime`），`title_cn`/`title_en` 为可选字段；其中 `content_type` 对无单一媒介类型的 franchise 行不适用，`year/is_anime` 只适用于单作品行。TV 单季合集要求 `episode_start`/`episode_end`，跨季合集由 `batch_seasons` 覆盖校验（links-only 形态校验关联季作品 links 与派生缓存一致），AudioWork 不进入 TV 合集字段检查。**作品单季化目录变更**：`season` 键从形态必填退役为**可选目录键**（季号由季作品身份承载；资源级 `season` DSL 字段本身保留为解析证据，`applies_to` 限 tv_single/tv_season_batch）；`absolute_episode`/`episode_confidence` 两键**退役出目录**（字段仍在资源模型与本 DSL 中，可正常用于过滤与 `pick_preferences`，但不再能声明为必填）；存量频道声明里的这三键由启动轻迁移一次性移除（哨兵 `required_fields_per_season_v1`），此后用户可在只增不删策略下重新加入 `season`。`pick_preferences`（优选偏好）与 OrganizeRule filter 不受字段声明门控；偏好引用的非必选字段为空时仅视为该偏好未命中，不阻止资源。权威目录：`app/services/required_fields.py`。
- **频道默认值与过滤**：`required_metadata_defaults` 中已配置的默认值会先持久化到资源，再参与必填字段门禁及本 DSL 求值，因此过滤规则看到的是默认值填充后的实际字段；`channel_default_fields` 仅记录来源，不改变比较或空值语义。未配置默认值的必填字段仍须人工修正；默认值也不会绕过 metadata 未链接、集号歧义或合集覆盖度门禁。
- `title_raw` 是资源原始标题，对应整理通知的 `resource.title_raw`。该字符串可在没有作品时用于原样入库筛选。频道可选，默认不强制。
- 现行基线变更：`title_cn`/`title_en` 均不再强制；启动轻迁移一次性移除旧基线遗留值，此后用户主动勾选仍按必填处理。
- **合并规则**：AgentWork 的 `filter_overrides` 若存在，则与全局 `filter_config` 按 AND 包装：
  ```json
  { "combinator": "and", "conditions": [agent.filter_config, work.filter_overrides] }
  ```
  若其中任一为 null，则直接使用另一个；两者均为 null 视为全部通过。

### 示例

**示例 1**：字幕组必须是"XX字幕组"或"YY字幕组"，且分辨率为 1080p 或 2160p。

```json
{
  "combinator": "and",
  "conditions": [
    { "field": "subtitle_group", "operator": "in", "value": ["XX字幕组", "YY字幕组"] },
    { "field": "resolution", "operator": "in", "value": ["1080p", "2160p"] }
  ]
}
```

**示例 2**：字幕组包含"动漫"且文件大于 1GB，或字幕组等于"官方"且分辨率为 2160p。

```json
{
  "combinator": "or",
  "conditions": [
    {
      "combinator": "and",
      "conditions": [
        { "field": "subtitle_group", "operator": "contains", "value": "动漫" },
        { "field": "file_size", "operator": "gte", "value": 1073741824 }
      ]
    },
    {
      "combinator": "and",
      "conditions": [
        { "field": "subtitle_group", "operator": "eq", "value": "官方" },
        { "field": "resolution", "operator": "eq", "value": "2160p" }
      ]
    }
  ]
}
```

**示例 3**：排除 MKV 以外的容器，且视频编码不是 AVC。

```json
{
  "combinator": "and",
  "conditions": [
    { "field": "container", "operator": "eq", "value": "mkv" },
    { "field": "video_codec", "operator": "ne", "value": "AVC" }
  ]
}
```

**示例 4**：只要单集（排除合集）。

```json
{ "field": "is_batch", "operator": "eq", "value": false }
```

**示例 5**：只要覆盖 8 集以上的合集。

```json
{
  "combinator": "and",
  "conditions": [
    { "field": "is_batch", "operator": "eq", "value": true },
    { "field": "episode_end", "operator": "gte", "value": 8 }
  ]
}
```

**示例 6**：只要含简体或繁体中文字幕。

```json
{ "field": "subtitle_langs", "operator": "in", "value": ["zh-CN", "zh-TW"] }
```

**示例 7**：必须同时含简体和日文字幕。

```json
{
  "combinator": "and",
  "conditions": [
    { "field": "subtitle_langs", "operator": "contains", "value": "zh-CN" },
    { "field": "subtitle_langs", "operator": "contains", "value": "ja" }
  ]
}
```

**示例 8**：排除集号 ambiguous 的资源（仅下载 raw / reconciled / manual）。

```json
{ "field": "episode_confidence", "operator": "ne", "value": "ambiguous" }
```

**示例 9**：只要还没解析出字幕组的资源。

```json
{ "field": "subtitle_group", "operator": "is_empty" }
```

**示例 10**：只要评分不低于 7 的作品（电影或剧集均可；未关联作品的资源不通过）。

```json
{
  "combinator": "or",
  "conditions": [
    { "field": "movie.rating", "operator": "gte", "value": 7 },
    { "field": "series.rating", "operator": "gte", "value": 7 }
  ]
}
```

**示例 11**：只要 2020 年及以后的剧集。

```json
{ "field": "series.year", "operator": "gte", "value": 2020 }
```

---
