// Common
import type { FilterField } from '../constants/filterFields';

export interface APIResponse<T> {
  success: boolean;
  data: T;
  error: { code: string; message: string; stack?: string; details?: unknown } | null;
  meta?: { page: number; page_size: number; total: number };
}

// Channel
export type ChannelStatus = 'active' | 'inactive' | 'error';
export type RequiredMetadataDefaults = Record<string, string | string[]>;
// Channel primary metadata source (two-source architecture). The wider
// MetadataSource union remains for legacy manual-search paths.
export type ChannelMetadataSource = 'wikipedia' | 'tmdb';
export type MetadataSource = 'wikipedia' | 'tmdb' | 'bangumi';
export interface Channel {
  id: string;
  name: string;
  type: 'rss_feed';
  url: string;
  fetch_interval: number;
  status: ChannelStatus;
  field_mapping: FieldMapping;
  metadata_agent_enabled: boolean;
  metadata_source: ChannelMetadataSource | null;
  // Ordered Exa-fallback site whitelist; null = default order, [] = disabled.
  metadata_fallback_sources: string[] | null;
  // Channel-declared required work-metadata fields (catalog keys). Drives the
  // resource-list display column and agent filter-DSL gating; null =
  // unrestricted (legacy), [] = agent filters locked to resource-level fields.
  required_metadata_fields?: string[] | null;
  required_metadata_defaults?: RequiredMetadataDefaults;
  auto_cleanup_unresolved_enabled: boolean;
  auto_cleanup_unresolved_days: number;
  // Periodic work-metadata refresh (per-channel; off by default). Refreshes
  // the works linked to this channel's resources via the channel's own
  // metadata source; only fills empty fields and never overrides manual edits.
  metadata_refresh_enabled: boolean;
  metadata_refresh_interval_minutes: number | null;
  metadata_refresh_full_scope: boolean;
  // Default is_anime flag for works matched from this channel; immutable after creation.
  default_is_anime: boolean;
  last_fetched_at: string | null;
  last_fetch_status: string | null;
  last_fetch_error: string | null;
  created_at: string;
  updated_at: string;
}

// External-identity display link on work detail pages (computed server-side
// by the site registry).
export interface SourceLink {
  source: string;
  label: string;
  url: string;
}

export interface FieldMapping {
  list_locator?: { source: string };
  field_mappings?: Record<string, FieldMappingRule>;
}

export interface FieldMappingRule {
  source?: string;
  regex?: string;
  group?: number;
  transform?: string;
}

export interface ChannelDetail extends Channel {
  recent_resources?: FileResource[];
  resource_count?: number;
  agent_count?: number;
}

// Linked work summary embedded in FileResource payloads (flat resources API
// serializes the loaded series/movie relationships).
export interface ResourceWorkRef {
  id: string;
  title_cn?: string | null;
  title_en?: string | null;
  original_title?: string | null;
  poster_url?: string | null;
  genre?: string[] | null;
  status?: string | null;
  is_anime?: boolean | null;
  rating?: number | null;
  number_of_seasons?: number | null;
  // Per-season works: the season this work IS (0 = specials). The series
  // brief is serialized from the ORM object, so the column flows through.
  season_number?: number | null;
  number_of_episodes?: number | null;
  start_date?: string | null;
  release_date?: string | null;
  description?: string | null;
  // Work-collection brief, present when the list query eager-loads it.
  collection?: { title_cn?: string | null; title_en?: string | null } | null;
  // Serialized straight from the ORM object, so the column flows through
  // (series: always set; movie: nullable).
  collection_id?: string | null;
}

// FileResource
export interface FileResource {
  id: string;
  channel_id: string;
  guid: string;
  title_raw: string;
  title_cn: string | null;
  title_en: string | null;
  search_title: string | null;
  subtitle_group: string | null;
  subtitle_groups: string[] | null;
  episode: number | null;
  season: number | null;
  is_batch: boolean;
  // Torrent content detection (P1): batch scope sub-classification
  // (null = single-episode resource or a legacy pre-scope batch row) and the
  // franchise-pack collection link.
  batch_scope: BatchScope | null;
  collection_id: string | null;
  collection_name: string | null;
  episode_start: number | null;
  episode_end: number | null;
  absolute_episode: number | null;
  episode_confidence: 'raw' | 'reconciled' | 'ambiguous' | 'manual' | null;
  resolution: string | null;
  source: string | null;
  video_codec: string | null;
  audio_codec: string | null;
  subtitle_type: string | null;
  subtitle_langs: string[] | null;
  container: string | null;
  channel_default_fields?: string[] | null;
  file_size: number | null;
  torrent_url: string;
  detail_url: string | null;
  published_at: string | null;
  parsed_at: string | null;
  series_id: string | null;
  movie_id: string | null;
  // AudioWork link for non-TV/non-movie works (ASMR / music / drama CD).
  audio_work_id: string | null;
  series?: ResourceWorkRef | null;
  movie?: ResourceWorkRef | null;
  metadata_matched_at: string | null;
  created_at: string;
  // Any task ever created for this resource, regardless of origin/status.
  has_download_task: boolean;
  // Status of the most recent download task (null when never dispatched);
  // drives the dispatch-outcome tag in the resource list. "organized" =
  // completed and its organize plan is done; "cancelled" only when the task
  // never completed (organize cleanup flips completed tasks to cancelled).
  download_status?: TaskStatus | 'organized' | null;
  // True while the resource is a candidate of a pending PendingDecision.
  pending_decision?: boolean;
  // Seasons covered by a multi_season/franchise pack (from torrent content
  // analysis); drives strict content-coverage dedup server-side.
  batch_seasons?: number[] | null;
  // Per-season episode runs ([{season, episode_start, episode_end}]).
  season_ranges?: SeasonRange[] | null;
}

// Detail payload (GET /resources/{id} and association mutations) carrying
// the batch enrichment tables. List payloads stay lean.
export interface FileResourceDetail extends FileResource {
  work_links: ResourceWorkLinkItem[];
  file_assignments: ResourceFileAssignmentItem[];
  confirmation_kinds?: ResourceConfirmationKind[];
  missing_fields?: string[];
}

export interface GroupedResource {
  type: 'series' | 'movie' | 'audio' | 'collection' | 'unknown';
  id: string | null;
  title: string;
  poster_url: string | null;
  resources: FileResource[];
  episode_count?: number;
  last_update?: string | null;
}

// GET /resources/{id}/files — torrent/download file listing for a resource.
// source="none" means no listing exists (magnet without metadata, not
// downloaded); files is empty in that case.
export interface ResourceFileItem {
  name: string;
  size: number;
}

export type ResourceFilesSource =
  | 'torrent_cache'
  | 'torrent_fetch'
  | 'downloader'
  | 'notification'
  | 'none';

export interface MagnetResolveState {
  status: 'pending' | 'running' | 'done' | 'failed' | null;
  error: string | null;
  attempts: number;
  updated_at: string | null;
  // Stored custom tracker list for resolution attempts; null = defaults only.
  trackers: string[] | null;
}

export interface ResourceFilesResponse {
  files: ResourceFileItem[];
  source: ResourceFilesSource;
  // Present only for magnet: resources without a listing — background
  // metadata-resolution state (libtorrent); status null = never attempted yet.
  magnet_resolve?: MagnetResolveState | null;
}

// PATCH /resources/{id} — manual correction of the parsed episode/batch
// fields plus generic media descriptors. Every key is optional; only
// explicitly sent keys are updated.
export interface ResourceCorrectionBody {
  episode?: number | null;
  season?: number | null;
  absolute_episode?: number | null;
  episode_start?: number | null;
  episode_end?: number | null;
  is_batch?: boolean;
  batch_scope?: BatchScope | null;
  resolution?: string | null;
  subtitle_group?: string | null;
  subtitle_groups?: string[] | null;
  source?: string | null;
  video_codec?: string | null;
  audio_codec?: string | null;
  subtitle_type?: string | null;
  container?: string | null;
  subtitle_langs?: string[] | null;
}

export type BatchScope = 'season' | 'multi_season' | 'franchise' | 'movies';

export type WorkRefType = 'series' | 'movie';

// resource_work_links row — one work association of a batch resource.
export interface ResourceWorkLinkItem {
  id: string;
  series_id: string | null;
  movie_id: string | null;
  source: 'auto' | 'llm' | 'manual';
  work_title: string | null;
  poster_url: string | null;
  // Resolved server-side from the linked work entity: its collection id and,
  // for series works, the season the work IS (0 = specials).
  collection_id: string | null;
  season_number: number | null;
  rating?: number | null;
  start_date?: string | null;
  release_date?: string | null;
  is_anime?: boolean | null;
  genre?: string[] | null;
}

export type FileAssignmentRole = 'episode' | 'subtitle' | 'extra' | 'excluded';

// resource_file_assignments row — per-file role, work/season/episode mapping,
// and the optional episode video a subtitle belongs to.
export interface ResourceFileAssignmentItem {
  id: string;
  file_path: string;
  file_size: number | null;
  file_role: FileAssignmentRole;
  attached_to_path?: string | null;
  series_id: string | null;
  movie_id: string | null;
  work_title_hint: string | null;
  season: number | null;
  episode_start: number | null;
  episode_end: number | null;
  source: 'auto' | 'llm' | 'manual';
  work_title: string | null;
}

export interface SeasonRange {
  season: number;
  episode_start: number | null;
  episode_end: number | null;
}

// PUT /resources/{id}/associations — the edit wizard's full desired state.
export interface AssociationWorkRef {
  work_type: WorkRefType;
  work_id: string;
  client_key?: string;
  /** Per-work season evidence. Forwarded as the upsert season hint for an
   * online series candidate so a series-level hit materializes the right
   * season work instead of parking as season-indeterminate. */
  season?: number | null;
  candidate?: MetadataCandidate;
}

export interface AssociationFileAssignmentInput {
  file_path: string;
  file_role: FileAssignmentRole;
  attached_to_path?: string | null;
  work_type?: WorkRefType;
  work_id?: string;
  file_size?: number | null;
  season?: number | null;
  episode_start?: number | null;
  episode_end?: number | null;
}

export interface AssociationWorkFieldsInput {
  work_type: WorkRefType;
  work_id: string;
  fields: {
    rating?: number | null;
    start_date?: string | null;
    release_date?: string | null;
    is_anime?: boolean | null;
    genre?: string[] | null;
  };
}

export interface AssociationUpdatePayload {
  is_batch: boolean;
  works: AssociationWorkRef[];
  collection_id?: string | null;
  assignments: AssociationFileAssignmentInput[];
  season?: number | null;
  episode?: number | null;
  absolute_episode?: number | null;
  fields?: Partial<
    Pick<
      FileResource,
      | 'title_cn'
      | 'title_en'
      | 'search_title'
      | 'resolution'
      | 'subtitle_group'
      | 'subtitle_groups'
      | 'source'
      | 'video_codec'
      | 'audio_codec'
      | 'subtitle_type'
      | 'container'
      | 'subtitle_langs'
    >
  >;
  work_fields?: AssociationWorkFieldsInput[];
}

export type BatchSuggestionScope = 'movies' | 'mixed' | 'franchise';

export interface BatchSuggestionWork {
  candidate_key?: string | null;
  title: string;
  content_type: 'tv' | 'movie';
  files: {
    path: string;
    file_role?: FileAssignmentRole;
    attached_to_path?: string | null;
    season: number | null;
    episode_start: number | null;
    episode_end: number | null;
  }[];
}

// Deterministic layer of the analyze-batch response — always present, no
// LLM required. Per-file parses drive the wizard's prefill; clusters carry
// the top-level directory grouping.
export interface BatchSuggestionDeterministic {
  scope_hint: string;
  seasons: number[];
  season_ranges: SeasonRange[];
  files: {
    path: string;
    size: number | null;
    file_role?: FileAssignmentRole;
    attached_to_path?: string | null;
    season: number | null;
    episode: number | null;
  }[];
  clusters: { title: string; files: string[] }[];
}

// POST /resources/{id}/analyze-batch — non-persistent suggestions for the
// wizard's file-mapping step. ``deterministic`` is always populated from the
// listing; ``works`` is the optional LLM refinement. Candidate-keyed results
// bind by server-issued work identity; title matching is legacy fallback.
export interface BatchSuggestion {
  deterministic: BatchSuggestionDeterministic;
  works: BatchSuggestionWork[];
}

// TV Series
export interface CollectionSummary {
  id: string;
  name: string | null;
}

export interface CollectionSibling {
  id: string;
  title: string | null;
  year: number | null;
  type: 'series' | 'movie';
  // Per-season works: present on series siblings (0 = specials).
  season_number?: number | null;
}

// WorkCollection — franchise grouping (browse/manage in the /works 合集 view)
export interface WorkCollection {
  id: string;
  title_cn: string;
  title_en: string | null;
  external_id: string | null;
  external_source: string | null;
  poster_url: string | null;
  description: string | null;
  created_at: string;
  updated_at: string;
  // List-only field
  work_count?: number;
  // Detail-only fields
  works?: CollectionWork[];
  untracked_parts?: CollectionPart[];
}

export interface CollectionWork {
  id: string;
  title: string | null;
  year: number | null;
  type: 'series' | 'movie';
}

export interface CollectionPart {
  tmdb_id: string;
  title: string | null;
  year: number | null;
  poster_url: string | null;
}

export interface TVSeries {
  id: string;
  title_cn: string | null;
  title_en: string | null;
  original_title: string | null;
  aliases: string[] | null;
  external_id: string | null;
  external_source: string | null;
  canonical_name?: string | null;
  wikipedia_url?: string | null;
  description: string | null;
  poster_url: string | null;
  rating: number | null;
  genre: string[] | null;
  status: string | null;
  number_of_episodes: number | null;
  number_of_seasons: number | null;
  // Per-season works: which season of the IP this work IS (0 = specials).
  // Identity attribute — read-only in the UI; ``number_of_seasons`` /
  // ``seasons`` are legacy orphan columns.
  season_number: number | null;
  // Per-season episode counts — only present where the backend injects them
  // (resource metadata endpoint), used to prefill season from an absolute
  // episode number in the correction popover.
  seasons?: { season_number: number; episode_count: number }[] | null;
  start_date: string | null;
  end_date: string | null;
  content_type: string | null;
  // Tri-state: true = Japanese animation, false = confirmed live-action, null = undetermined
  is_anime?: boolean | null;
  // Fields the user edited manually via the edit form; auto scans skip these.
  manually_edited_fields?: string[] | null;
  collection_id?: string | null;
  created_at: string;
  updated_at: string;
  // Detail-only fields
  episodes?: Episode[];
  resources?: FileResource[];
  resource_count?: number;
  task_count?: number;
  agent_work_count?: number;
  collection?: CollectionSummary | null;
  collection_siblings?: CollectionSibling[];
  source_links?: SourceLink[];
}

// Movie
export interface Movie {
  id: string;
  title_cn: string | null;
  title_en: string | null;
  original_title: string | null;
  aliases: string[] | null;
  external_id: string | null;
  external_source: string | null;
  canonical_name?: string | null;
  wikipedia_url?: string | null;
  description: string | null;
  poster_url: string | null;
  rating: number | null;
  genre: string[] | null;
  status: string | null;
  release_date: string | null;
  runtime: number | null;
  content_type: string | null;
  // Tri-state: true = Japanese animation, false = confirmed live-action, null = undetermined
  is_anime?: boolean | null;
  // Fields the user edited manually via the edit form; auto scans skip these.
  manually_edited_fields?: string[] | null;
  collection_id?: string | null;
  created_at: string;
  updated_at: string;
  // Detail-only fields
  resources?: FileResource[];
  resource_count?: number;
  task_count?: number;
  agent_work_count?: number;
  collection?: CollectionSummary | null;
  collection_siblings?: CollectionSibling[];
  source_links?: SourceLink[];
}

// Unified Work (TVSeries | Movie | AudioWork) for repository view
export type AudioContentType = 'asmr' | 'music' | 'drama_cd' | 'radio' | 'other';
export type WorkContentType = 'tv' | 'movie' | AudioContentType | null;

export interface Work {
  id: string;
  title_cn: string | null;
  title_en: string | null;
  original_title: string | null;
  poster_url: string | null;
  rating: number | null;
  status: string | null;
  content_type: WorkContentType;
  number_of_seasons: number | null;
  // Per-season works: present on tv items (0 = specials), absent elsewhere.
  season_number?: number | null;
  number_of_episodes: number | null;
  release_date: string | null;
  runtime: number | null;
  year: number | null;
  genre: string[] | null;
  // Tri-state: true = Japanese animation, false = confirmed live-action, null = undetermined
  is_anime?: boolean | null;
  // Franchise grouping — present on tv/movie items, null for audio/ungrouped
  collection_id?: string | null;
  collection_name?: string | null;
  resource_count: number;
  created_at: string;
  updated_at: string;
}

// AudioWork - non-TV/non-movie works (ASMR / music / drama CD / radio)
export interface AudioWork {
  id: string;
  title_cn: string | null;
  title_en: string | null;
  original_title: string | null;
  aliases: string[] | null;
  external_id: string | null;
  external_source: string | null;
  description: string | null;
  poster_url: string | null;
  rating: number | null;
  genre: string[] | null;
  status: string | null;
  release_date: string | null;
  runtime: number | null;
  content_type: AudioContentType | null;
  wikipedia_url: string | null;
  wikipedia_page_id: number | null;
  created_at: string;
  updated_at: string;
  // Detail-only fields
  resources?: FileResource[];
  resource_count?: number;
}

// Episode
export interface Episode {
  id: string;
  series_id: string;
  season: number;
  episode: number;
  title: string | null;
  air_date: string | null;
  created_at: string;
  updated_at: string;
}

// Filter DSL
// Field catalog types derive from the single-source metadata table in
// constants/filterFields.ts — add a field there, not here.
export type {
  FilterField,
  StringFilterField,
  NumberFilterField,
  BoolFilterField,
  ListFilterField,
} from '../constants/filterFields';

export type FilterOperator =
  | 'eq'
  | 'ne'
  | 'contains'
  | 'fuzzy'
  | 'in'
  | 'regex'
  | 'gt'
  | 'gte'
  | 'lt'
  | 'lte'
  | 'is_empty'
  | 'is_not_empty';

/** Operators that take no value (the backend ignores ``value`` for these). */
export type NoValueOperator = 'is_empty' | 'is_not_empty';
export type StringOperator = 'eq' | 'ne' | 'contains' | 'fuzzy' | 'in' | 'regex' | NoValueOperator;
export type NumberOperator = 'eq' | 'ne' | 'gt' | 'gte' | 'lt' | 'lte' | 'in' | NoValueOperator;
export type BoolOperator = 'eq' | 'ne' | NoValueOperator;
export type ListOperator = 'eq' | 'ne' | 'contains' | 'in' | NoValueOperator;

export interface FieldCondition {
  field: FilterField;
  operator: FilterOperator;
  value: string | number | boolean | string[];
}

export interface BoolCondition {
  combinator: 'and' | 'or';
  conditions: Array<BoolCondition | FieldCondition>;
  is_not?: boolean;
}

export type FilterConfig = BoolCondition;

// Channel resource-list field filters (JSON array query param, implicitly
// AND-ed). Separate from the Agent Filter DSL: only resource-local fields are
// supported. Backed by app/services/resource_search.py.
export type {
  ResourceFilterField,
  ResourceFilterFieldType,
} from '../constants/resourceFilters';

export interface ResourceFilterCondition {
  field: import('../constants/resourceFilters').ResourceFilterField;
  operator: FilterOperator;
  value?: string | number | boolean | string[];
}

// Agent
export type AgentStatus = 'active' | 'paused' | 'error';

export interface AgentWork {
  id: string;
  agent_id: string;
  content_type: 'tv' | 'movie';
  series_id: string | null;
  movie_id: string | null;
  enable_episode_dedup: boolean;
  filter_overrides: BoolCondition | null;
  display_name_override: string | null;
  // Latest completed download position for TV works (GET /agents/{id}).
  latest_completed_season?: number | null;
  latest_completed_episode?: number | null;
  created_at: string;
  updated_at: string;
  // populated by frontend joins
  series?: TVSeries;
  movie?: Movie;
}

export interface Agent {
  id: string;
  name: string;
  channel_id: string;
  downloader_id: string;
  download_subdir: string | null;
  task_expire_days: number;
  llm_enabled: boolean;
  scope_channel_wide: boolean;
  conflict_resolution: 'ask' | 'auto';
  llm_prompt: string | null;
  /** Ordered candidate-preference rules (deterministic ranking ahead of the
   *  LLM pick; rank-only, never filters candidates). */
  pick_preferences: FieldCondition[] | null;
  filter_config: BoolCondition | null;
  status: AgentStatus;
  last_run_at: string | null;
  last_run_status: string | null;
  created_at: string;
  updated_at: string;
  works?: AgentWork[];
  channel?: Channel;
  downloader?: DownloaderInstance;
}

export interface AgentCreate {
  name: string;
  channel_id: string;
  downloader_id: string;
  download_subdir?: string | null;
  task_expire_days?: number;
  llm_enabled?: boolean;
  scope_channel_wide?: boolean;
  conflict_resolution?: 'ask' | 'auto';
  llm_prompt?: string | null;
  pick_preferences?: FieldCondition[] | null;
  filter_config?: BoolCondition | null;
  status?: 'active' | 'paused';
  works?: AgentWorkCreate[];
  /** Resource ids selected from the rules-preview diff to backfill. Present
   *  (possibly empty) when the save went through the preview flow; null for
   *  plain non-rule edits. */
  dispatch_resource_ids?: string[] | null;
  /** "立即运行": enqueue a background full-history run right after creation. */
  run_immediately?: boolean;
}

// Mirrors the backend AgentUpdate schema (app/schemas/agent.py): every field
// is optional so partial edits don't need to resend unchanged values. The
// full-form save flow (AgentForm) may still send a complete AgentCreate-shaped
// payload, which satisfies this type.
export interface AgentUpdate {
  name?: string;
  channel_id?: string;
  downloader_id?: string;
  download_subdir?: string | null;
  task_expire_days?: number;
  llm_enabled?: boolean;
  scope_channel_wide?: boolean;
  conflict_resolution?: 'ask' | 'auto';
  llm_prompt?: string | null;
  pick_preferences?: FieldCondition[] | null;
  filter_config?: BoolCondition | null;
  status?: 'active' | 'paused';
  works?: AgentWorkCreate[];
  /** See AgentCreate.dispatch_resource_ids. */
  dispatch_resource_ids?: string[] | null;
}

export interface RulesPreviewRequest {
  agent_id?: string;
  channel_id?: string;
  scope_channel_wide: boolean;
  filter_config?: BoolCondition | null;
  works?: AgentWorkCreate[];
}

export interface RulesPreviewResource {
  id: string;
  title_raw: string;
  title_cn?: string | null;
  title_en?: string | null;
  search_title?: string | null;
  subtitle_group?: string | null;
  subtitle_groups?: string[] | null;
  resolution?: string | null;
  source?: string | null;
  video_codec?: string | null;
  audio_codec?: string | null;
  subtitle_type?: string | null;
  subtitle_langs?: string[] | null;
  container?: string | null;
  file_size?: number | null;
  episode?: number | null;
  season?: number | null;
  episode_confidence?: string | null;
  published_at?: string | null;
  series_id?: string | null;
  movie_id?: string | null;
  collection_id?: string | null;
  collection_name?: string | null;
  // Only populated on AgentRun.matched_resources entries: true while the
  // resource still has an unresolved pending decision.
  pending_decision?: boolean;
  // Only populated on AgentRun.matched_resources entries: true when the run
  // dispatched this resource (a DownloadTask exists for it).
  dispatched?: boolean;
}

export interface RulesPreviewResponse {
  newly_matching: RulesPreviewResource[];
  no_longer_matching: RulesPreviewResource[];
  in_queue_skipped: number;
}

export interface AgentRunResource {
  id: string;
  title_raw: string;
  title_cn?: string | null;
  subtitle_group?: string | null;
  subtitle_groups?: string[] | null;
  resolution?: string | null;
  episode?: number | null;
  season?: number | null;
}

export interface AgentRun {
  id: string;
  agent_id: string;
  started_at: string;
  finished_at: string | null;
  status: string;
  total_resources: number;
  matched: number;
  dispatched: number;
  pending_decisions: number;
  filter_failed: number;
  duplicates_skipped: number;
  unrecognized: number;
  matched_resource_ids: string[];
  errors: string[];
  // Scan-window lower bound for manual windowed runs; null/absent for
  // delta/targeted runs, 1970-01-01 for an explicit "no limit" full scan.
  scan_since?: string | null;
  matched_resources: RulesPreviewResource[];
}

export interface AgentWorkCreate {
  content_type: 'tv' | 'movie';
  series_id?: string | null;
  movie_id?: string | null;
  enable_episode_dedup?: boolean;
  filter_overrides?: BoolCondition | null;
  display_name_override?: string | null;
}

// DownloadTask
export type TaskStatus =
  | 'pending'
  | 'queued'
  | 'downloading'
  | 'paused'
  | 'completed'
  | 'error'
  | 'cancelled'
  // Display-only outcome: the raw row says "cancelled" but ``completed_at``
  // proves the download finished and its organize plan is done (organize
  // cleanup flips completed tasks to cancelled).
  | 'organized';

export interface DownloadTask {
  id: string;
  agent_id: string;
  file_resource_id: string;
  downloader_id: string;
  download_dir: string | null;
  keep_seeding: boolean;
  transmission_torrent_id: number | null;
  status: TaskStatus;
  progress: number;
  download_speed: number;
  upload_speed: number;
  eta: number | null;
  error_message: string | null;
  retry_count: number;
  max_retries: number;
  confirmed_at: string | null;
  completed_at: string | null;
  created_at: string;
  updated_at: string;
  file_resource?: FileResource;
  agent?: Agent;
}

// POST /downloaders/{id}/tasks/import — manual batch task creation from
// pasted magnet links and/or uploaded .torrent files.
export interface ManualTaskImportCreated {
  task_id: string;
  resource_id: string;
  title: string;
  status: TaskStatus;
  metadata_queued: boolean;
}

export interface ManualTaskImportFailure {
  kind: 'magnet' | 'torrent';
  name: string;
  message: string;
}

export interface ManualTaskImportResult {
  created: ManualTaskImportCreated[];
  failed: ManualTaskImportFailure[];
}

// PendingDecision
export type DecisionStatus = 'pending' | 'decided' | 'expired' | 'skipped';

export interface PendingDecision {
  id: string;
  agent_id: string;
  series_id: string | null;
  movie_id: string | null;
  episode: number | null;
  season: number | null;
  candidates: string[];
  reason: string;
  // UI-localizable reason (from the versioned decision_scope); absent on
  // rows predating versioned scopes — render ``reason`` then.
  reason_code?: string | null;
  reason_params?: {
    title?: string | null;
    season?: number | null;
    episode?: number | null;
  } | null;
  llm_suggestion: string | null;
  llm_picked_resource_id: string | null;
  decided_resource_id: string | null;
  status: DecisionStatus;
  expires_at: string | null;
  created_at: string;
  decided_at: string | null;
  // populated for display
  candidate_resources?: FileResource[];
  series?: TVSeries;
  movie?: Movie;
}

// DownloadNotification
// Aggregated across the notification's per-webhook deliveries: pending while
// any delivery is still deliverable, done when all are done, failed otherwise.
export type NotificationStatus = 'pending' | 'done' | 'failed';

export interface DeliverySummary {
  total: number;
  done: number;
  failed: number;
  pending: number;
}

export interface DownloadNotification {
  id: string;
  agent_id: string;
  download_task_id: string;
  title_raw: string | null;
  status: NotificationStatus;
  delivery_summary: DeliverySummary;
  created_at: string;
  updated_at: string;
}

export interface WebhookDelivery {
  id: string;
  webhook_id: string;
  webhook_url: string;
  status: NotificationStatus;
  attempt_count: number;
  error_message: string | null;
  delivered_at: string | null;
  next_attempt_at: string | null;
  created_at: string;
}

// Detail view adds the full payload snapshot and per-webhook deliveries
// (absent from list items).
export interface DownloadNotificationDetail extends DownloadNotification {
  payload: Record<string, unknown> | null;
  deliveries: WebhookDelivery[];
}

/** One of possibly several webhook registrations on an agent. */
export interface AgentWebhook {
  id: string;
  url: string;
  mock: boolean;
  enabled: boolean;
  created_at: string;
}

// Auth
export interface AuthStatus {
  authenticated: boolean;
}

// API keys — `key` is returned only once, at creation/rotation time.
export interface ApiKey {
  id: string;
  name: string;
  prefix: string;
  created_at: string;
  expires_at: string | null;
}

export interface ApiKeyCreated extends ApiKey {
  key: string;
}

// Downloader
export type DownloaderStatus = 'connected' | 'disconnected' | 'error';

export interface DownloaderInstance {
  id: string;
  name: string;
  type: 'transmission' | 'mock';
  url: string;
  username: string | null;
  password: string | null;
  download_dir: string;
  keep_seeding: boolean;
  /** Volume binding (R1): daemon-view download_dir root ==
      volume.mount_path + volume_subpath; both null = identical views. */
  volume_id: string | null;
  volume_subpath: string | null;
  status: DownloaderStatus;
  last_checked_at: string | null;
  created_at: string;
  updated_at: string;
}

// TorrentInfo — live data from Transmission RPC
export type TorrentStatus =
  | 'stopped'
  | 'check pending'
  | 'checking'
  | 'download pending'
  | 'downloading'
  | 'seed pending'
  | 'seeding';

export interface TorrentInfo {
  id: number;
  name: string;
  hash: string;
  status: TorrentStatus;
  percent_done: number;
  rate_download: number;
  rate_upload: number;
  eta_seconds: number | null;
  total_size: number;
  have_valid: number;
  is_finished: boolean;
  error: number;
  error_string: string;
  added_date: string | null;
  peers_connected: number;
}

// Background job state
export type JobStatus = 'queued' | 'running' | 'done' | 'failed';

export interface FetchJobState {
  job_id?: string;
  task_id?: string;
  status: JobStatus;
  result?: Record<string, unknown> | null;
  error?: string | null;
  message?: string;
  progress?: number;
}

// Feed preview
export interface PreviewEntry {
  title?: string;
  link?: string;
  published?: string;
  description?: string;
  enclosures?: Array<{ url?: string; length?: string; type?: string }>;
  [key: string]: unknown;
}

export interface PreviewFeedData {
  entries: PreviewEntry[];
  parsed: Record<string, unknown>[];
}

// Metadata search
export interface MetadataSearchResult {
  title_cn: string | null;
  title_en: string | null;
  original_title: string | null;
  description: string | null;
  poster_url: string | null;
  year: number | null;
  external_id: string | null;
  content_type: 'tv' | 'movie';
  single_season_entry?: boolean | null;
}

export interface MetadataCandidate {
  origin: 'local' | 'external';
  content_type: 'tv' | 'movie';
  title_cn: string | null;
  title_en: string | null;
  original_title: string | null;
  year: number | null;
  poster_url: string | null;
  work_id: string | null;
  primary_source: MetadataSource | null;
  identity_source: string | null;
  external_id: string | null;
  match_path: 'local' | 'primary' | 'web_fallback';
  selectable: boolean;
  unavailable_reason: string | null;
  metadata: Record<string, unknown>;
}

// Agent suggestions
export interface AgentSuggestionGroup {
  id: string | null;
  sample_title: string;
  resources: string[];
  status: string;
  created_at: string | null;
  updated_at: string | null;
}

// Filter test result (mirrors backend TestFilterResult / TestFilterResourceResult)
export interface ConditionTestResult {
  path?: string;
  field: string;
  operator: string;
  value: string | number | string[] | null;
  actual?: unknown;
  passed: boolean;
}

export interface ResourceTestResult {
  resource_id: string;
  title_raw: string;
  passed: boolean;
  condition_results: ConditionTestResult[];
}

export interface FilterTestResponse {
  resources: ResourceTestResult[];
  total: number;
  passed: number;
}

// Dashboard
export interface DashboardDownloadGroup {
  type: 'series' | 'movie' | 'collection' | 'unknown' | 'untracked';
  id: string | null;
  title: string;
  poster_url: string | null;
  tasks: Array<{
    task_id: string;
    resource_title: string;
    progress: number;
    agent_id: string | null;
    agent_name: string | null;
    channel_id: string | null;
    channel_name: string | null;
    download_speed: number;
    // Present on 'untracked' entries (torrents RSSRipple did not dispatch).
    downloader_id?: string | null;
    downloader_name?: string | null;
    /** Raw Transmission status enum (downloading/stopped/…). */
    status?: string | null;
  }>;
}

export interface DashboardPendingItem {
  id: string;
  agent_id: string;
  agent_name: string;
  agent_status: AgentStatus;
  reason: string;
  reason_code?: string | null;
  reason_params?: {
    title?: string | null;
    season?: number | null;
    episode?: number | null;
  } | null;
  candidates: string[];
  candidate_resources?: FileResource[];
  season?: number | null;
  // Linked work identity (when the decision is work-scoped) — used to link
  // the work title from the dashboard pending list.
  title?: string | null;
  series_id?: string | null;
  movie_id?: string | null;
  llm_suggestion: string | null;
  created_at: string;
}

export type ResourceConfirmationKind =
  | 'metadata_unlinked'
  | 'required_fields_missing'
  | 'season_ambiguous'
  | 'episode_ambiguous'
  | 'batch_coverage_unknown';

// Channel-scoped file-resource metadata confirmation, independent of any
// Agent's multi-candidate download decision.
export interface DashboardConfirmationItem {
  resource: FileResource;
  channel_name: string | null;
  work_title: string | null;
  // Best library link target for the title: flat work FK first, then the
  // parked collection, then the first work-link carried by a batch pack.
  work_ref: { kind: 'series' | 'movie' | 'collection'; id: string } | null;
  kinds: ResourceConfirmationKind[];
  missing_fields: string[];
}

export interface DashboardAgentSummary {
  id: string;
  name: string;
  channel_id: string;
  channel_name: string | null;
  downloader_name: string | null;
  scope_channel_wide: boolean;
  filter_config: BoolCondition | null;
  active_task_count: number;
  works: Array<{
    id: string;
    filter_overrides: BoolCondition | null;
    display_name_override: string | null;
    series: Pick<TVSeries, 'id' | 'title_cn' | 'title_en' | 'original_title' | 'poster_url'> | null;
    movie: Pick<Movie, 'id' | 'title_cn' | 'title_en' | 'original_title' | 'poster_url'> | null;
  }>;
}

export interface DashboardOverviewData {
  active_agents: number;
  active_channels: number;
  top_agents: DashboardAgentSummary[];
  pending_decisions: DashboardPendingItem[];
  pending_decisions_total: number;
  pending_confirmations: DashboardConfirmationItem[];
  pending_confirmations_total: number;
  pending_plans: OrganizePlanListItem[];
  pending_plans_total: number;
}

export interface DashboardDownloadsData {
  active_download_count: number;
  active_download_groups: DashboardDownloadGroup[];
}

export interface DashboardData extends DashboardOverviewData, DashboardDownloadsData {}

// Filter suggestions (Agent-rules based)
export interface FilterSuggestionWork {
  content_type: 'tv' | 'movie';
  series_id: string | null;
  movie_id: string | null;
  title: string | null;
  poster_url: string | null;
  resource_count: number;
  /** Differentiating conditions for THIS work (merged AND with the agent's
   * global filter_config when the work is subscribed). */
  filter_overrides: BoolCondition | null;
  override_explanation: string;
}

export interface FilterSuggestionResponse {
  works: FilterSuggestionWork[];
  /** Conditions shared by ALL selected resources. */
  global_filter_config: BoolCondition | null;
  /** Selected resources not linked to any work. */
  unlinked_count: number;
  explanation: string;
}

// ---------------------------------------------------------------------------
// Built-in file organization (organize) — mirrors app/schemas/organize.py.

// Logical storage volumes — mirrors app/schemas/storage_volume.py.
export interface StorageVolume {
  id: string;
  name: string;
  /** Absolute path inside the RSSRipple container (mounted at compose time). */
  mount_path: string;
  remark: string | null;
  created_at: string;
  updated_at: string;
}

export interface StorageVolumeCreate {
  name: string;
  mount_path: string;
  remark?: string | null;
}

export type StorageVolumeUpdate = Partial<StorageVolumeCreate>;

export interface StorageVolumeCheckResult {
  exists: boolean;
  writable: boolean;
}

export type LibraryKind = 'tv' | 'movie' | 'mixed';

// Libraries are scan-derived from media servers (R2) — mirrors
// app/schemas/organize.py LibraryOut. `root_path` is a derived display field
// (volume mount_path + root_subpath resolution), null while unbound.
export interface Library {
  id: string;
  name: string;
  kind: LibraryKind;
  media_server_id: string | null;
  media_server_name: string | null;
  section_key: string | null;
  /** Library root as seen by the media server (raw). */
  server_path: string | null;
  volume_id: string | null;
  volume_name: string | null;
  root_subpath: string | null;
  /** Recycle dir for batch-move leftovers (volume-relative), null = keep in place. */
  recycle_subpath: string | null;
  root_path: string | null;
  /** Existing binding whose root/recycle path cannot be resolved safely. */
  path_error?: string | null;
  /** volume_id !== null; unbound libraries need an in-place binding fix. */
  bound: boolean;
  subtitle_lang_map: Record<string, string> | null;
  created_at: string;
  updated_at: string;
}

export interface LibraryListItem extends Library {
  pending_plan_count: number;
}

/** No create endpoint — libraries come from media-server scans. */
export interface LibraryUpdate {
  subtitle_lang_map?: Record<string, string> | null;
  volume_id?: string | null;
  root_subpath?: string | null;
  recycle_subpath?: string | null;
}

// Media servers — mirrors app/schemas/media_server.py.
export type MediaServerType = 'plex' | 'emby' | 'jellyfin';

export interface MediaServerBinding {
  id: string;
  server_path_prefix: string;
  volume_id: string;
  subpath: string;
}

export type MediaServerBindingInput = Omit<MediaServerBinding, 'id'>;

export interface MediaServer {
  id: string;
  name: string;
  type: MediaServerType;
  url: string;
  enabled: boolean;
  bindings: MediaServerBinding[];
  created_at: string;
  updated_at: string;
}

export interface MediaServerListItem extends MediaServer {
  library_count: number;
  unbound_library_count: number;
}

export interface MediaServerCreate {
  name: string;
  type: MediaServerType;
  url: string;
  /** Secret; never echoed back. */
  token?: string | null;
  enabled?: boolean;
  /** Whole-array replacement semantics. */
  bindings?: MediaServerBindingInput[];
}

export interface MediaServerUpdate {
  name?: string;
  type?: MediaServerType;
  url?: string;
  /** null/omitted = keep the stored token. */
  token?: string | null;
  enabled?: boolean;
  /** omitted = untouched; array (incl. empty) = replace all. */
  bindings?: MediaServerBindingInput[];
}

export interface MediaServerTestResult {
  ok: boolean;
  server_version: string | null;
  message: string | null;
}

/** Optional overrides for `POST /media-servers/{id}/test` (edit-form probe). */
export interface MediaServerTestRequest {
  type?: MediaServerType;
  url?: string;
  /** undefined = keep the stored token. */
  token?: string;
}

/** Stateless probe body for `POST /media-servers/test` (create-form probe). */
export interface MediaServerTestPayload {
  type: MediaServerType;
  url: string;
  token?: string | null;
}

export interface MediaServerScanResult {
  created: number;
  updated: number;
  unbound: number;
}

export type OrganizeMode = 'standard' | 'preserve';

export interface OrganizeRule {
  id: string;
  name: string;
  priority: number;
  enabled: boolean;
  /** BoolCondition DSL root; null = match all. */
  filter: BoolCondition | null;
  library_id: string;
  mode?: OrganizeMode;
  path_template: string;
  file_op: 'move' | 'hardlink' | 'copy';
  auto_execute: boolean;
  created_at: string;
  updated_at: string;
}

export interface OrganizeRuleCreate {
  name: string;
  priority?: number;
  enabled?: boolean;
  filter?: BoolCondition | null;
  library_id: string;
  mode?: OrganizeMode;
  path_template: string;
  file_op?: 'move' | 'hardlink' | 'copy';
  auto_execute?: boolean;
}

export type OrganizeRuleUpdate = Partial<OrganizeRuleCreate>;

/** Non-persisted rule draft accepted by the preview endpoint. */
export interface OrganizeRuleDraft {
  name?: string;
  priority?: number;
  enabled?: boolean;
  filter?: BoolCondition | null;
  library_id: string;
  mode?: OrganizeMode;
  path_template: string;
  file_op?: 'move' | 'hardlink' | 'copy';
}

export interface OrganizePreviewRequest {
  notification_id?: string;
  resource_id?: string;
  rule?: OrganizeRuleDraft | null;
  category?: string | null;
}

export interface OrganizePreviewOp {
  op_type: string; // move | keep
  src: string;
  dst: string | null;
  size: number;
  reason: string;
}

export interface OrganizePreviewResponse {
  matched_rule: { id?: string | null; name: string } | null;
  library: { id: string; name: string } | null;
  category: string | null;
  needs_category: boolean;
  uncategorized: boolean;
  file_op: 'move' | 'hardlink' | 'copy' | null;
  keep_seeding: boolean;
  ops: OrganizePreviewOp[];
}

export type OrganizePlanStatus = 'pending' | 'running' | 'done' | 'failed' | 'cancelled';

export interface OrganizeOpsSummary {
  total: number;
  move: number;
  keep: number;
  movedir: number;
}

export interface OrganizePlanListItem {
  resource_title?: string | null;
  mode: OrganizeMode | 'undecided';
  id: string;
  revision: number;
  file_op: 'move' | 'hardlink' | 'copy' | null;
  needs_category: boolean;
  notification_id: string;
  rule_id: string | null;
  rule_name: string | null;
  library_id: string | null;
  library_name: string | null;
  category: string | null;
  status: OrganizePlanStatus;
  error_message: string | null;
  executed_at: string | null;
  created_at: string;
  updated_at: string;
  ops_summary: OrganizeOpsSummary;
  /** First few ops (sorted by seq) for inline list preview. */
  ops_preview: OrganizePlanOp[];
  /** True = long-term seeding; move rules are clamped to hardlink. */
  keep_seeding: boolean;
  /** Derived reason a plan stays pending: library/category unset →
      'unclassified'; target library has no volume binding → 'unbound'. */
  pending_reason: 'unclassified' | 'unbound' | 'choose_mode' | null;
}

export interface OrganizePlanOp {
  id: string;
  seq: number;
  op_type: string; // move | keep | movedir
  src: string;
  dst: string | null;
  size: number;
  status: string; // pending | done | kept | failed
  error_message: string | null;
}

export interface OrganizeAuditEntry {
  id: string;
  plan_id: string;
  action: string;
  detail: Record<string, unknown> | null;
  created_at: string;
}

export interface OrganizePlanDetail extends OrganizePlanListItem {
  can_preserve: boolean;
  resource_id: string | null;
  /** Frozen notification snapshot (shape: app/schemas/notification.py). */
  payload: Record<string, unknown>;
  ops: OrganizePlanOp[];
  audit_entries: OrganizeAuditEntry[];
}
