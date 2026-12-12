// ---------------------------------------------------------------------------
// ResourceEditWizard — wizard state management hook: all state, the initial
// load effect, file-mapping selection (shift/drag), batch analysis streaming
// and the payload/change-summary builders. The component and the step panes
// only render what this hook returns.
// ---------------------------------------------------------------------------

import { useEffect, useMemo, useRef, useState, type SetStateAction } from 'react';
import { App } from 'antd';
import { useTranslation } from 'react-i18next';
import { collectionsApi } from '../../api/collections';
import { channelsApi, resourcesApi } from '../../api/channels';
import { DEFAULT_FALLBACK_SOURCES } from '../channel-form/constants';
import {
  admitWork,
  isEpisodePlacement,
  pickWorkMatch,
  placementWorkKey,
  stepFromSaveError,
  validateStep,
  workKeyOf,
  type WizardStepError,
} from '../wizardValidation';
import {
  DIRECT_METADATA_FIELD_KEYS,
  MEDIA_TEXT_KEYS,
  WORK_METADATA_FIELD_KEYS,
  mediaLabelI18nKey,
  missingReleaseMetadataFields,
  missingWorkMetadataFields,
  normTitle,
  scopeLabelOf,
  workMetadataFieldsUpdate,
  workMetadataLabelKey,
  worksAddedIsEmpty,
  type ChangesShape,
  type ClusterGroup,
  type DirectMetadataFieldKey,
  type MediaFieldKey,
  type Placement,
  type PoolRow,
  type WorkMetadataDraft,
  type WorkMetadataFieldKey,
} from './types';
import {
  attachSubtitleToEpisode,
  changePlacementRole,
  defaultRoleWork,
  isMappedPlacement,
  placementsFromAssignments,
  reconcileSubtitleAttachments,
  seasonForWork,
  shouldApplySuggestedEpisode,
  sharedEpisodeEntries,
  updateSharedEpisodes,
  type PlacementMap,
} from './placementState';
import type {
  AssociationUpdatePayload,
  AssociationWorkRef,
  BatchSuggestion,
  BatchSuggestionWork,
  FileAssignmentRole,
  FileResource,
  FileResourceDetail,
  MetadataSource,
  ResourceFileItem,
  ResourceFilesResponse,
  WorkRefType,
} from '../../types';

export interface UseResourceEditWizardOptions {
  resourceId: string;
  initialStep?: number;
  /** Called once a save settles: updated resource on success, null when
   * nothing changed / closed without applicable changes. */
  onDone: (updated: FileResource | null) => void;
  /** Called after a background metadata reparse is successfully triggered —
   * hosts showing todo lists should refresh so the entry disappears. */
  onReparse?: () => void;
}

export function useResourceEditWizard({
  resourceId,
  initialStep = 0,
  onDone,
  onReparse,
}: UseResourceEditWizardOptions) {
  const { t } = useTranslation();
  const { message } = App.useApp();

  const [loading, setLoading] = useState(true);
  const [detail, setDetail] = useState<FileResourceDetail | null>(null);
  const [files, setFiles] = useState<ResourceFileItem[]>([]);
  const [filesSource, setFilesSource] = useState<ResourceFilesResponse['source'] | null>(null);
  const [filesRetrying, setFilesRetrying] = useState(false);
  // Batch editing state for the expanded work's assignment rows (step 1).
  const [checkedAssign, setCheckedAssign] = useState<string[]>([]);
  const [batchEpStart, setBatchEpStart] = useState<number | null>(null);
  const [step, setStep] = useState(0);
  const [saving, setSaving] = useState(false);
  const [reparsing, setReparsing] = useState(false);
  // Server 422 (VALIDATION_ERROR) surfaced in-place: the message lists the
  // per-work gaps; ``step`` is the wizard step that fixes it.
  const [saveError, setSaveError] = useState<{ step: number; message: string } | null>(null);

  const [isBatch, setIsBatch] = useState(false);
  const [works, setWorks] = useState<AssociationWorkRef[]>([]);
  const [workTitles, setWorkTitles] = useState<Record<string, string>>({});
  // Per-season works: a series work IS one season. The season applied to a
  // file placement comes from the work itself; null = unknown (legacy rows
  // and online candidates) and falls back to a per-work/manual input.
  const [workSeasons, setWorkSeasons] = useState<Record<string, number | null>>({});
  // Per-work collection membership (series only) — drives the cross-collection
  // hints in step ① and the admission rule in addWork.
  const [workCollections, setWorkCollections] = useState<Record<string, string | null>>({});
  const [placements, setPlacementsState] = useState<PlacementMap>({});
  const setPlacements = (next: SetStateAction<PlacementMap>) => {
    setPlacementsState((prev) => reconcileSubtitleAttachments(
      typeof next === 'function' ? next(prev) : next,
    ));
  };
  const [originalPlacements, setOriginalPlacements] = useState<PlacementMap>({});
  const [collectionId, setCollectionId] = useState<string | null>(null);
  const [collections, setCollections] = useState<
    { id: string; name: string }[]
  >([]);

  const [epSeasonDraft, setEpSeasonDraft] = useState<number | null>(null);
  const [epEpisodeDraft, setEpEpisodeDraft] = useState<number | null>(null);
  const [epAbsolute, setEpAbsolute] = useState<number | null>(null);

  const [media, setMedia] = useState<Record<MediaFieldKey, string>>({
    resolution: '',
    subtitle_groups: '',
    source: '',
    video_codec: '',
    audio_codec: '',
    subtitle_type: '',
    container: '',
  });
  const [mediaOptions, setMediaOptions] = useState<
    Partial<Record<MediaFieldKey, string[]>>
  >({});
  const [subtitleLangs, setSubtitleLangs] = useState<string[]>([]);
  const [directMetadata, setDirectMetadata] = useState<Record<DirectMetadataFieldKey, string>>({
    title_cn: '', title_en: '', search_title: '',
  });
  const [workFieldsTarget, setWorkFieldsTarget] = useState<AssociationWorkRef | null>(null);
  const [workMetadata, setWorkMetadata] = useState<WorkMetadataDraft>({
    date: null, rating: null, is_anime: null, genre: [],
  });
  const [originalWorkMetadata, setOriginalWorkMetadata] = useState<WorkMetadataDraft>({
    date: null, rating: null, is_anime: null, genre: [],
  });
  const [channelMetadataSource, setChannelMetadataSource] = useState<MetadataSource>('wikipedia');
  const [channelFallbackSources, setChannelFallbackSources] = useState<string[]>(DEFAULT_FALLBACK_SOURCES);

  const [pickerOpen, setPickerOpen] = useState(false);
  const [analyzing, setAnalyzing] = useState(false);
  const [analysisStatus, setAnalysisStatus] = useState('');
  const [analysisOutput, setAnalysisOutput] = useState('');
  const [suggestion, setSuggestion] = useState<BatchSuggestion | null>(null);
  const worksDirtyRef = useRef(false);

  // File-mapping selection state (step ① right pane).
  const [selectedWorkKey, setSelectedWorkKey] = useState<string | null>(null);
  const workSelectionExplicitRef = useRef(false);
  const selectWork = (key: string | null) => {
    workSelectionExplicitRef.current = true;
    setSelectedWorkKey(key);
  };
  const [checkedFiles, setCheckedFiles] = useState<string[]>([]);
  const [expandedClusters, setExpandedClusters] = useState<Set<string>>(new Set());
  // Cluster key waiting on a WorkPickerModal pick (whole-cluster binding).
  const [pickerCluster, setPickerCluster] = useState<string | null>(null);
  const lastCheckedIdxRef = useRef<number | null>(null);
  const [joinSeason, setJoinSeason] = useState<number | null>(1);
  // Mouse drag range-selection on the candidate list: press on a row to
  // anchor, hover more rows while held to extend, release to finish.
  const draggingRef = useRef(false);
  const dragAnchorIdxRef = useRef<number | null>(null);
  const dragModeRef = useRef<'add' | 'remove'>('add');
  const dragBaseRef = useRef<string[]>([]);

  // Collection search + create-in-place (step 0, batch resources).
  const [collSearching, setCollSearching] = useState(false);
  const [newCollTitle, setNewCollTitle] = useState('');
  const [creatingColl, setCreatingColl] = useState(false);

  const audioLinked = !!detail?.audio_work_id;

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setDetail(null);
    setFiles([]);
    setFilesSource(null);
    setCheckedAssign([]);
    setSuggestion(null);
    setCheckedFiles([]);
    setSelectedWorkKey(null);
    workSelectionExplicitRef.current = false;
    setPickerCluster(null);
    setExpandedClusters(new Set());
    setStep(initialStep);
    setSaveError(null);
    worksDirtyRef.current = false;
    (async () => {
      const res = await resourcesApi.get(resourceId);
      if (cancelled) return;
      if (!res.success) {
        message.error(res.error?.message || t('resource.correctLoadFailed'));
        setLoading(false);
        return;
      }
      const d = res.data as FileResourceDetail;
      setDetail(d);
      setIsBatch(d.is_batch);
      const nextWorks: AssociationWorkRef[] = [];
      const titles: Record<string, string> = {};
      for (const l of d.work_links ?? []) {
        if (l.series_id) {
          nextWorks.push({ work_type: 'series', work_id: l.series_id });
          titles[workKeyOf('series', l.series_id)] =
            l.work_title || l.series_id;
        } else if (l.movie_id) {
          nextWorks.push({ work_type: 'movie', work_id: l.movie_id });
          titles[workKeyOf('movie', l.movie_id)] = l.work_title || l.movie_id;
        }
      }
      if (!nextWorks.length && d.series_id) {
        nextWorks.push({ work_type: 'series', work_id: d.series_id });
        titles[workKeyOf('series', d.series_id)] =
          d.series?.original_title || d.series?.title_cn || d.series?.title_en || '';
      }
      if (!nextWorks.length && d.movie_id) {
        nextWorks.push({ work_type: 'movie', work_id: d.movie_id });
        titles[workKeyOf('movie', d.movie_id)] =
          d.movie?.original_title || d.movie?.title_cn || d.movie?.title_en || '';
      }
      // The organize drawer targets file assignment. Direct downloads can
      // still need a work before there is anything to assign those files to.
      if (initialStep === 1 && nextWorks.length === 0) setStep(0);
      setWorks(nextWorks);
      setWorkTitles(titles);
      // Season evidence per work: the series brief carries season_number;
      // link-table works fall back to their existing file placements.
      const nextWorkSeasons: Record<string, number | null> = {};
      if (d.series_id) {
        nextWorkSeasons[workKeyOf('series', d.series_id)] =
          d.series?.season_number ?? null;
      }
      for (const l of d.work_links ?? []) {
        if (l.series_id) {
          nextWorkSeasons[workKeyOf('series', l.series_id)] =
            l.season_number ?? null;
        }
      }
      for (const a of d.file_assignments ?? []) {
        const wt: WorkRefType | null = a.series_id ? 'series' : a.movie_id ? 'movie' : null;
        if (!wt || (a.file_role ?? 'episode') !== 'episode') continue;
        const key = workKeyOf(wt, (a.series_id || a.movie_id)!);
        if (nextWorkSeasons[key] == null && a.season != null) {
          nextWorkSeasons[key] = a.season;
        }
      }
      setWorkSeasons(nextWorkSeasons);
      // Collection membership per work (series only) — the cross-collection
      // hint in step ① derives from this.
      const nextWorkCollections: Record<string, string | null> = {};
      if (d.series_id) {
        nextWorkCollections[workKeyOf('series', d.series_id)] =
          d.series?.collection_id ?? null;
      }
      for (const l of d.work_links ?? []) {
        if (l.series_id) {
          nextWorkCollections[workKeyOf('series', l.series_id)] =
            l.collection_id ?? null;
        }
      }
      setWorkCollections(nextWorkCollections);
      // Default-expand the first work so existing file associations (the
      // season's mapping list) are visible without an extra click.
      if (nextWorks.length > 0) {
        setSelectedWorkKey(workKeyOf(nextWorks[0].work_type, nextWorks[0].work_id));
      }
      const nextPlacements = placementsFromAssignments(d.file_assignments ?? []);
      setOriginalPlacements({ ...nextPlacements });
      setPlacements(nextPlacements);
      // Collection preselection: season packs don't persist collection_id —
      // when it's null but every linked/FK work resolves to one and the same
      // collection, adopt it (mirrors the addWork adoption path).
      let nextCollectionId = d.collection_id ?? null;
      if (!nextCollectionId) {
        const ids = new Set<string>();
        for (const l of d.work_links ?? []) {
          if (l.collection_id) ids.add(l.collection_id);
        }
        if (d.series_id && d.series?.collection_id) {
          ids.add(d.series.collection_id);
        }
        if (d.movie_id && d.movie?.collection_id) {
          ids.add(d.movie.collection_id);
        }
        if (ids.size === 1) nextCollectionId = [...ids][0];
      }
      setCollectionId(nextCollectionId);
      setEpSeasonDraft(d.season ?? null);
      setEpEpisodeDraft(d.episode ?? null);
      setEpAbsolute(d.absolute_episode ?? null);
      setMedia({
        resolution: d.resolution || '',
        subtitle_groups: (d.subtitle_groups ?? (d.subtitle_group ? [d.subtitle_group] : [])).join(', '),
        source: d.source || '',
        video_codec: d.video_codec || '',
        audio_codec: d.audio_codec || '',
        subtitle_type: d.subtitle_type || '',
        container: d.container || '',
      });
      setSubtitleLangs([...(d.subtitle_langs ?? [])]);
      setDirectMetadata({
        title_cn: d.title_cn || '',
        title_en: d.title_en || '',
        search_title: d.search_title || '',
      });
      let nextWorkFieldsTarget: AssociationWorkRef | null = null;
      let workSource:
        | NonNullable<FileResourceDetail['series']>
        | FileResourceDetail['work_links'][number]
        | null = null;
      if (d.series_id && d.series) {
        nextWorkFieldsTarget = { work_type: 'series', work_id: d.series_id };
        workSource = d.series;
      } else if (d.movie_id && d.movie) {
        nextWorkFieldsTarget = { work_type: 'movie', work_id: d.movie_id };
        workSource = d.movie;
      } else {
        const link = (d.work_links ?? []).find((l) => l.series_id || l.movie_id);
        if (link) {
          nextWorkFieldsTarget = link.series_id
            ? { work_type: 'series', work_id: link.series_id }
            : { work_type: 'movie', work_id: link.movie_id! };
          workSource = link;
        }
      }
      const workDate = nextWorkFieldsTarget?.work_type === 'movie'
        ? workSource?.release_date
        : workSource?.start_date;
      const nextWorkMetadata: WorkMetadataDraft = {
        date: workDate?.slice(0, 4) ?? null,
        rating: workSource?.rating ?? null,
        is_anime: workSource?.is_anime ?? null,
        genre: [...(workSource?.genre ?? [])],
      };
      setWorkFieldsTarget(nextWorkFieldsTarget);
      setWorkMetadata({ ...nextWorkMetadata, genre: [...nextWorkMetadata.genre] });
      setOriginalWorkMetadata(nextWorkMetadata);
      setLoading(false);
      const channelRes = await channelsApi.get(d.channel_id);
      if (!cancelled && channelRes.success) {
        setChannelMetadataSource(channelRes.data.metadata_source || 'wikipedia');
        setChannelFallbackSources(
          channelRes.data.metadata_fallback_sources ?? DEFAULT_FALLBACK_SOURCES,
        );
      }
      const filesRes = await resourcesApi.getFiles(resourceId);
      if (!cancelled && filesRes.success) {
        setFiles(filesRes.data.files);
        setFilesSource(filesRes.data.source);
      }
      const collRes = await collectionsApi.list(1, 50);
      if (!cancelled && collRes.success) {
        setCollections(
          collRes.data.map((c) => ({ id: c.id, name: c.title_cn })),
        );
      }
    })();
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [resourceId, initialStep]);

  /** Re-call GET /resources/{id}/files — the server live-retries the torrent
   * fetch on every call, so this is the manual recovery entry when an earlier
   * download failed (source "none" despite an http(s) torrent_url). */
  const retryFetchFiles = async () => {
    if (!resourceId) return;
    setFilesRetrying(true);
    try {
      const res = await resourcesApi.getFiles(resourceId);
      if (res.success) {
        setFiles(res.data.files);
        setFilesSource(res.data.source);
      }
    } finally {
      setFilesRetrying(false);
    }
  };

  const loadMediaOptions = async () => {
    if (!detail) return;
    const fields: MediaFieldKey[] = ['resolution', 'source', 'video_codec', 'audio_codec', 'subtitle_type', 'container', 'subtitle_groups'];
    const results = await Promise.all(
      fields.map(async (f) => {
        try {
          const r = await channelsApi.fieldValues(detail.channel_id, f, '', 10);
          return [f, r.success ? (r.data as string[]) : []] as const;
        } catch {
          return [f, [] as string[]] as const;
        }
      }),
    );
    setMediaOptions(Object.fromEntries(results));
  };

  const detParses = useMemo(() => {
    const map: Record<string, { season: number | null; episode: number | null }> = {};
    for (const f of suggestion?.deterministic.files ?? []) {
      map[f.path] = { season: f.season, episode: f.episode };
    }
    return map;
  }, [suggestion]);

  // Candidate list = files not yet mapped to a work. Workless assignment
  // rows (parse evidence with a cleared/deferred work target) stay here so
  // they remain selectable and can be joined to a work.
  const poolFiles = useMemo(
    () => files.filter((f) => !isMappedPlacement(placements[f.name])),
    [files, placements],
  );

  // Cluster title per file path: persisted assignment hints first, then the
  // analyze-batch deterministic clusters as a fallback for fresh resources.
  const hintByPath = useMemo(() => {
    const map: Record<string, string> = {};
    for (const c of suggestion?.deterministic.clusters ?? []) {
      for (const p of c.files) {
        if (c.title) map[p] = c.title;
      }
    }
    for (const a of detail?.file_assignments ?? []) {
      if (a.work_title_hint) map[a.file_path] = a.work_title_hint;
    }
    return map;
  }, [detail, suggestion]);

  // Cluster-grouped view of the candidate pool: one group per distinct
  // work_title_hint, files without a hint collected into the trailing
  // "other" group. Drag/shift selection keeps indexing into poolFiles, so
  // every row resolves its global index through poolIndex.
  const poolIndex = useMemo(
    () => new Map(poolFiles.map((f, i) => [f.name, i])),
    [poolFiles],
  );

  const clusterGroups = useMemo<ClusterGroup[]>(() => {
    const groups = new Map<string, ClusterGroup>();
    for (const f of files) {
      const hint = hintByPath[f.name] || '';
      const key = hint ? `hint:${hint.toLowerCase()}` : '__other__';
      let g = groups.get(key);
      if (!g) {
        g = { key, title: hint || null, pool: [], assigned: [], allPaths: [] };
        groups.set(key, g);
      }
      g.allPaths.push(f.name);
      if (isMappedPlacement(placements[f.name])) g.assigned.push(f.name);
      else g.pool.push(f);
    }
    const hinted = [...groups.values()].filter((g) => g.title);
    hinted.sort((a, b) => (a.title ?? '').localeCompare(b.title ?? ''));
    const other = groups.get('__other__');
    return other ? [...hinted, other] : hinted;
  }, [files, hintByPath, placements]);

  // Flat render list for the candidate pane: cluster headers interleaved
  // with the (expanded) per-file rows. Kept flat so drag/shift selection
  // handlers stay in a single top-level map like the pre-cluster list.
  const poolRows = useMemo<PoolRow[]>(() => {
    const rows: PoolRow[] = [];
    for (const g of clusterGroups) {
      const showHeader = clusterGroups.length > 1 || g.title != null;
      const expanded = !showHeader || expandedClusters.has(g.key);
      if (showHeader) rows.push({ kind: 'header', group: g });
      if (!expanded) continue;
      for (const f of g.pool) {
        const idx = poolIndex.get(f.name);
        if (idx != null) rows.push({ kind: 'file', file: f, idx });
      }
      for (const path of g.assigned) {
        if (isMappedPlacement(placements[path])) rows.push({ kind: 'assigned', path });
      }
    }
    return rows;
  }, [clusterGroups, expandedClusters, poolIndex, placements]);

  const toggleCluster = (key: string) => {
    setExpandedClusters((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  };

  /** Compact S/E coverage preview of a cluster, e.g. "S1 E1-26 · S2 E1-24".
   * Parsed values win; existing placements fill the gaps. */
  const clusterRangePreview = (paths: string[]): string => {
    const bySeason = new Map<number, number[]>();
    let hasAny = false;
    for (const path of paths) {
      const parsed = detParses[path];
      const placed = placements[path];
      if (placed && !isEpisodePlacement(placed)) continue;
      const season = parsed?.season ?? placed?.season ?? null;
      const eps = [
        parsed?.episode ?? null,
        placed?.epStart ?? null,
        placed?.epEnd ?? null,
      ].filter((v): v is number => v != null);
      if (season == null && eps.length === 0) continue;
      hasAny = true;
      if (season != null && eps.length > 0) {
        const list = bySeason.get(season) ?? [];
        list.push(...eps);
        bySeason.set(season, list);
      } else if (season != null) {
        bySeason.set(season, bySeason.get(season) ?? []);
      }
    }
    if (!hasAny) return '';
    if (bySeason.size === 0) return '';
    return [...bySeason.entries()]
      .sort(([a], [b]) => a - b)
      .map(([s, eps]) =>
        eps.length > 0 ? `S${s} E${Math.min(...eps)}-${Math.max(...eps)}` : `S${s}`,
      )
      .join(' · ');
  };

  /** Current binding of a cluster: the shared work key, 'mixed' when its
   * files point at different works, or null when nothing is bound yet. */
  const clusterBinding = (paths: string[]): string | 'mixed' | null => {
    const keys = new Set(
      paths
        .map((p) => placements[p])
        .filter((p): p is Placement => p != null)
        .map(placementWorkKey)
        .filter((key): key is string => key != null),
    );
    if (keys.size === 0) return null;
    if (keys.size > 1) return 'mixed';
    return [...keys][0];
  };

  const deriveScopeLabel = useMemo(() => {
    if (!isBatch) return '';
    if (!works.length) return t('channels.batchFranchise');
    const types = new Set(works.map((w) => w.work_type));
    if (types.size === 1 && works[0].work_type === 'movie') {
      return t('channels.batchMovies');
    }
    if (types.size === 1 && works.length === 1) {
      const seasons = new Set(
        Object.values(placements)
          .filter((p) => isEpisodePlacement(p) && p.workId === works[0].work_id)
          .map((p) => p.season)
          .filter((s): s is number => s != null),
      );
      for (const s of detail?.batch_seasons ?? []) seasons.add(s);
      if (detail?.season != null) seasons.add(detail.season);
      for (const sr of suggestion?.deterministic.season_ranges ?? []) seasons.add(sr.season);
      return seasons.size >= 2
        ? t('channels.batchMultiSeason')
        : t('channels.batch');
    }
    return t('channels.batchFranchise');
  }, [isBatch, works, placements, detail, suggestion, t]);

  const addWork = (
    ref: AssociationWorkRef,
    title: string,
    meta?: { season?: number | null; collectionId?: string | null },
  ) => {
    const key = workKeyOf(ref.work_type, ref.work_id);
    if (works.some((w) => workKeyOf(w.work_type, w.work_id) === key)) {
      return;
    }
    if (!ref.work_type) return;
    // Two-level association (batch TV): the collection is a convenience
    // grouping — an outside-collection pick is legal (cross-collection links
    // settle resource.collection_id to NULL), so it clears the link instead
    // of being rejected. The server still 422s an explicit collection_id
    // combined with works outside it.
    const admission = admitWork(
      { isBatch, audioLinked, collectionId, works },
      { workType: ref.work_type, workId: ref.work_id },
      meta,
    );
    if (admission.action === 'clear-collection') {
      setCollectionId(null);
      const name = meta?.collectionId
        ? collections.find((c) => c.id === meta.collectionId)?.name ?? meta.collectionId
        : '';
      message.info(t('resource.collectionClearedCross', { name }));
    }
    setWorks((ws) => [...ws, ref]);
    setWorkTitles((prev) => ({ ...prev, [key]: title }));
    setWorkSeasons((prev) => ({ ...prev, [key]: meta?.season ?? null }));
    setWorkCollections((prev) => ({ ...prev, [key]: meta?.collectionId ?? null }));
    // Adopt the picked work's collection when none is selected yet (first
    // work only — a cross-collection clear must not silently re-adopt).
    if (admission.action === 'adopt-collection') {
      setCollectionId(admission.collectionId);
      const name = collections.find((c) => c.id === admission.collectionId)?.name;
      message.info(t('resource.collectionAdopted', { name: name ?? admission.collectionId }));
    }
    if (!selectedWorkKey) setSelectedWorkKey(key);
    worksDirtyRef.current = true;
  };

  const setWorkSeason = (key: string, season: number | null) => {
    setWorkSeasons((prev) => ({ ...prev, [key]: season }));
    setPlacements((prev) => {
      const next = { ...prev };
      for (const [path, placement] of Object.entries(next)) {
        if (placement.fileRole === 'episode' && placementWorkKey(placement) === key) {
          next[path] = { ...placement, season: seasonForWork(season, placement.season) };
        }
      }
      return next;
    });
  };

  const removeWork = (key: string) => {
    const idx = works.findIndex(
      (w) => workKeyOf(w.work_type, w.work_id) === key,
    );
    if (idx < 0) return;
    setWorks((ws) => ws.filter((_, i) => i !== idx));
    setWorkSeasons((prev) => {
      const next = { ...prev };
      delete next[key];
      return next;
    });
    setWorkCollections((prev) => {
      const next = { ...prev };
      delete next[key];
      return next;
    });
    setPlacements((prev) => Object.fromEntries(
      Object.entries(prev).filter(([, placement]) => placementWorkKey(placement) !== key),
    ));
    setCheckedAssign((prev) =>
      prev.filter((path) => {
        const p = placements[path];
        return p != null && placementWorkKey(p) !== key;
      }),
    );
    if (selectedWorkKey === key) {
      workSelectionExplicitRef.current = false;
      setSelectedWorkKey(null);
    }
    worksDirtyRef.current = true;
  };

  const unassignPaths = (paths: string[]) => {
    setPlacements((prev) => {
      const next = { ...prev };
      for (const p of paths) delete next[p];
      return next;
    });
    setCheckedFiles((prev) => prev.filter((p) => !paths.includes(p)));
    setCheckedAssign((prev) => prev.filter((p) => !paths.includes(p)));
  };

  const setPlacementField = (
    path: string,
    patch: Partial<Placement>,
  ) => {
    setPlacements((prev) => ({
      ...prev,
      [path]: { ...prev[path], ...patch },
    }));
  };

  const setSubtitleAttachment = (path: string, parentPath: string | null) => {
    setPlacements((prev) => attachSubtitleToEpisode(prev, path, parentPath));
  };

  const setFileRole = (path: string, fileRole: FileAssignmentRole) => {
    const existing = placements[path];
    const existingWorkKey = existing ? placementWorkKey(existing) : null;
    const work = existingWorkKey
      ? works.find((candidate) => workKeyOf(candidate.work_type, candidate.work_id) === existingWorkKey) ?? null
      : defaultRoleWork(works, selectedWorkKey, workSelectionExplicitRef.current);
    if (fileRole !== 'excluded' && !existingWorkKey && !work) {
      message.warning(t('resource.fileWorkRequired'));
      return;
    }
    const workKey = existingWorkKey ?? (work ? workKeyOf(work.work_type, work.work_id) : null);
    const parsed = detParses[path];
    setPlacements(changePlacementRole(placements, path, fileRole, {
      work,
      workSeason: workKey ? workSeasons[workKey] : null,
      parsedSeason: parsed?.season,
      parsedEpisode: parsed?.episode,
      fallbackSeason: joinSeason,
    }));
  };

  const resourceEpisodeEntries = !isBatch ? sharedEpisodeEntries(placements) : [];
  const resourceEpisodeEntry = resourceEpisodeEntries[0] ?? null;
  const resourceEpisodeKey = resourceEpisodeEntry
    ? placementWorkKey(resourceEpisodeEntry[1])
    : null;
  const resourceSeasonWorkKey = resourceEpisodeKey ?? (
    works.length === 1 && works[0].work_type === 'series'
      ? workKeyOf(works[0].work_type, works[0].work_id)
      : null
  );
  const identitySeason = resourceSeasonWorkKey ? workSeasons[resourceSeasonWorkKey] : null;
  const resourceSeasonLocked = identitySeason != null;
  const epSeason = identitySeason ?? (
    resourceEpisodeEntry ? resourceEpisodeEntry[1].season : epSeasonDraft
  );
  const epEpisode = resourceEpisodeEntry ? resourceEpisodeEntry[1].epStart : epEpisodeDraft;
  const setEpSeason = (value: number | null) => {
    if (resourceEpisodeEntry) {
      if (!resourceSeasonLocked) {
        setPlacements((prev) => updateSharedEpisodes(prev, 'season', value));
      }
    } else {
      setEpSeasonDraft(value);
    }
  };
  const setEpEpisode = (value: number | null) => {
    if (resourceEpisodeEntry) {
      setPlacements((prev) => updateSharedEpisodes(prev, 'episode', value));
    } else {
      setEpEpisodeDraft(value);
    }
  };

  /** Assignment rows of one work in display order (natural path sort, so the
   * episode numbers embedded in filenames ascend) — shared by the render and
   * the batch increment fill to guarantee identical ordering. */
  const sortedEntriesFor = (key: string): [string, Placement][] =>
    Object.entries(placements)
      .filter(([, p]) => placementWorkKey(p) === key)
      .sort(([a], [b]) => a.localeCompare(b, undefined, { numeric: true }));

  /** Fill checked episode rows with ascending episode numbers in display order. */
  const applyBatchEpisodeIncrement = () => {
    if (batchEpStart == null || !selectedWorkKey || checkedAssign.length === 0) return;
    const order = sortedEntriesFor(selectedWorkKey)
      .filter(([, placement]) => isEpisodePlacement(placement))
      .map(([path]) => path)
      .filter((path) => checkedAssign.includes(path));
    setPlacements((prev) => {
      const next = { ...prev };
      order.forEach((path, i) => {
        if (next[path]) {
          next[path] = { ...next[path], epStart: batchEpStart + i, epEnd: batchEpStart + i };
        }
      });
      return next;
    });
  };

  const seasonForJoin = (
    workKey: string,
    parsedSeason: number | null | undefined,
    pickedSeason?: number | null,
  ): number | null =>
    seasonForWork(pickedSeason ?? workSeasons[workKey], parsedSeason, joinSeason);

  const joinChecked = () => {
    if (!selectedWorkKey || checkedFiles.length === 0) return;
    const sep = selectedWorkKey.indexOf(':');
    const wt = selectedWorkKey.slice(0, sep) as WorkRefType;
    const wid = selectedWorkKey.slice(sep + 1);
    const missing: string[] = [];
    setPlacements((prev) => {
      const next = { ...prev };
      for (const path of checkedFiles) {
        const parsed = detParses[path];
        const existing = placements[path];
        const existingEpisode = existing && isEpisodePlacement(existing) ? existing : null;
        const season = seasonForJoin(
          selectedWorkKey,
          parsed?.season ?? existingEpisode?.season ?? null,
        );
        if (wt === 'series' && season == null) {
          missing.push(path);
          continue;
        }
        const ep = parsed?.episode ?? null;
        next[path] = {
          workType: wt,
          workId: wid,
          fileRole: 'episode',
          attachedToPath: null,
          season,
          epStart: ep ?? existingEpisode?.epStart ?? null,
          epEnd: ep ?? existingEpisode?.epEnd ?? null,
        };
      }
      return next;
    });
    if (missing.length > 0) {
      message.warning(
        t('resource.seasonParamRequired', { count: missing.length }),
      );
    }
    setCheckedFiles([]);
    lastCheckedIdxRef.current = null;
  };

  /** Bind a whole cluster to one work: adds the work to the association list
   * when new, then expands the cluster choice into per-file placements using
   * the picked work's season identity. Files already placed on the target work
   * keep their episode edits. */
  const applyClusterToWork = (
    group: ClusterGroup,
    ref: AssociationWorkRef,
    title: string,
    meta?: { season?: number | null; collectionId?: string | null },
  ) => {
    const targetKey = workKeyOf(ref.work_type, ref.work_id);
    if (!works.some((w) => workKeyOf(w.work_type, w.work_id) === targetKey)) {
      addWork(ref, title, meta);
    }
    const missing: string[] = [];
    let applied = 0;
    setPlacements((prev) => {
      const next = { ...prev };
      for (const path of group.allPaths) {
        const existing = next[path];
        if (existing && placementWorkKey(existing) === targetKey) {
          continue;
        }
        const parsed = detParses[path];
        const existingEpisode = existing && isEpisodePlacement(existing) ? existing : null;
        const s =
          ref.work_type === 'series'
            ? seasonForJoin(
                targetKey,
                parsed?.season ?? existingEpisode?.season ?? null,
                meta?.season,
              )
            : null;
        if (ref.work_type === 'series' && s == null) {
          missing.push(path);
          continue;
        }
        const ep = parsed?.episode ?? null;
        next[path] = {
          workType: ref.work_type,
          workId: ref.work_id,
          fileRole: 'episode',
          attachedToPath: null,
          season: s,
          epStart: ep ?? existingEpisode?.epStart ?? null,
          epEnd: ep ?? existingEpisode?.epEnd ?? null,
        };
        applied += 1;
      }
      return next;
    });
    setCheckedFiles((prev) => prev.filter((p) => !group.allPaths.includes(p)));
    if (missing.length > 0) {
      message.warning(t('resource.seasonParamRequired', { count: missing.length }));
    }
    if (applied > 0) {
      message.success(t('resource.clusterApplied', { count: applied, title }));
    }
  };

  const pickClusterWork = (group: ClusterGroup, value: string) => {
    if (value === '__new__') {
      setPickerCluster(group.key);
      setPickerOpen(true);
      return;
    }
    const sep = value.indexOf(':');
    const wt = value.slice(0, sep) as WorkRefType;
    const wid = value.slice(sep + 1);
    applyClusterToWork(
      group,
      { work_type: wt, work_id: wid },
      workTitles[value] || wid,
      { season: workSeasons[value] ?? null, collectionId: workCollections[value] ?? null },
    );
  };

  const toggleFileChecked = (
    path: string,
    index: number,
    shiftKey: boolean,
  ) => {
    setCheckedFiles((prev) => {
      if (shiftKey && lastCheckedIdxRef.current != null) {
        const lo = Math.min(lastCheckedIdxRef.current, index);
        const hi = Math.max(lastCheckedIdxRef.current, index);
        const rangePaths = poolFiles.slice(lo, hi + 1).map((f) => f.name);
        const merged = new Set(prev);
        for (const p of rangePaths) merged.add(p);
        lastCheckedIdxRef.current = index;
        return [...merged];
      }
      lastCheckedIdxRef.current = index;
      return prev.includes(path)
        ? prev.filter((p) => p !== path)
        : [...prev, path];
    });
  };

  /** Candidate rows are the UNASSIGNED files only, so ranges map 1:1 onto
   * ``poolFiles`` indices. */
  const applyDragRange = (anchorIdx: number, hoverIdx: number) => {
    const lo = Math.min(anchorIdx, hoverIdx);
    const hi = Math.max(anchorIdx, hoverIdx);
    const rangePaths = poolFiles.slice(lo, hi + 1).map((f) => f.name);
    const base = new Set(dragBaseRef.current);
    for (const p of rangePaths) {
      if (dragModeRef.current === 'add') base.add(p);
      else base.delete(p);
    }
    setCheckedFiles([...base]);
  };

  const beginDragSelect = (index: number) => {
    const path = poolFiles[index]?.name;
    if (!path) return;
    draggingRef.current = true;
    dragAnchorIdxRef.current = index;
    dragModeRef.current = checkedFiles.includes(path) ? 'remove' : 'add';
    dragBaseRef.current = [...checkedFiles];
    lastCheckedIdxRef.current = index;
    setCheckedFiles((prev) =>
      dragModeRef.current === 'add'
        ? prev.includes(path)
          ? prev
          : [...prev, path]
        : prev.filter((p) => p !== path),
    );
  };

  const beginPointerSelect = (
    event: React.PointerEvent<HTMLDivElement>,
    path: string,
    index: number,
  ) => {
    if (event.pointerType === 'mouse' && event.button !== 0) return;
    event.preventDefault();
    if (event.shiftKey && lastCheckedIdxRef.current != null) {
      toggleFileChecked(path, index, true);
      return;
    }
    beginDragSelect(index);
  };

  const extendTouchSelect = (event: React.PointerEvent<HTMLDivElement>) => {
    if (!draggingRef.current || event.pointerType === 'mouse') return;
    const bounds = event.currentTarget.getBoundingClientRect();
    if (event.clientY < bounds.top + 32) event.currentTarget.scrollBy(0, -12);
    if (event.clientY > bounds.bottom - 32) event.currentTarget.scrollBy(0, 12);
    const row = document
      .elementFromPoint(event.clientX, event.clientY)
      ?.closest<HTMLElement>('[data-file-index]');
    const index = Number(row?.dataset.fileIndex);
    if (Number.isInteger(index)) extendDragSelect(index);
  };

  const extendDragSelect = (index: number) => {
    if (!draggingRef.current || dragAnchorIdxRef.current == null) return;
    applyDragRange(dragAnchorIdxRef.current, index);
  };

  useEffect(() => {
    const end = () => {
      draggingRef.current = false;
    };
    window.addEventListener('pointerup', end);
    window.addEventListener('pointercancel', end);
    return () => {
      window.removeEventListener('pointerup', end);
      window.removeEventListener('pointercancel', end);
    };
  }, []);

  /** Season evidence of a suggested work cluster: the most frequent non-null
   * season across its files (LLM season first, deterministic filename parse
   * as fallback). */
  const clusterSeasonOf = (
    w: BatchSuggestionWork,
    detSeason: Map<string, number | null>,
  ): number | null => {
    const counts = new Map<number, number>();
    for (const f of w.files) {
      const s = f.season ?? detSeason.get(f.path) ?? null;
      if (s == null) continue;
      counts.set(s, (counts.get(s) ?? 0) + 1);
    }
    let best: number | null = null;
    let bestCount = 0;
    for (const [s, c] of counts) {
      if (c > bestCount) {
        best = s;
        bestCount = c;
      }
    }
    return best;
  };

  const applyAnalysisSuggestion = (sug: BatchSuggestion) => {
    setSuggestion(sug);
    const detSeason = new Map<string, number | null>(
      sug.deterministic.files.map((f) => [f.path, f.season]),
    );
    const soleSeries = works.length === 1 && works[0].work_type === 'series'
      ? works[0]
      : null;
    let applied = 0;
    const next = { ...placements };
    if (soleSeries) {
      const workKey = workKeyOf(soleSeries.work_type, soleSeries.work_id);
      for (const f of sug.deterministic.files) {
        if (!shouldApplySuggestedEpisode(next[f.path], f.file_role) || isMappedPlacement(next[f.path])) continue;
        const workSeason = workSeasons[workKey];
        if (workSeason != null && workSeason !== 0 && f.season != null && f.season !== 0 && f.season !== workSeason) continue;
        const season = seasonForWork(workSeason, f.season);
        if (isMappedPlacement(next[f.path]) || season == null) continue;
        next[f.path] = {
          workType: 'series', workId: soleSeries.work_id,
          fileRole: 'episode', attachedToPath: null,
          season, epStart: f.episode, epEnd: f.episode,
        };
        applied += 1;
      }
    }
    for (const w of sug.works) {
      const target =
        works.find((knownWork) => (
          w.candidate_key === workKeyOf(knownWork.work_type, knownWork.work_id)
        )) ??
        (() => {
          const titleMatches = works.filter((knownWork) => {
            const known = normTitle(workTitles[workKeyOf(knownWork.work_type, knownWork.work_id)]);
            const want = normTitle(w.title);
            return known === want || (!!known && (known.includes(want) || want.includes(known)));
          });
          return titleMatches.length > 0
            ? pickWorkMatch(
                titleMatches,
                clusterSeasonOf(w, detSeason),
                (candidate) => workSeasons[
                  workKeyOf(candidate.work_type, candidate.work_id)
                ] ?? null,
              )
            : undefined;
        })();
      if (!target) continue;
      const targetSeason = workSeasons[workKeyOf(target.work_type, target.work_id)];
      for (const f of w.files) {
        if (!shouldApplySuggestedEpisode(next[f.path], f.file_role)) continue;
        if (targetSeason != null && targetSeason !== 0 && f.season != null && f.season !== 0 && f.season !== targetSeason) continue;
        next[f.path] = {
          workType: target.work_type, workId: target.work_id,
          fileRole: 'episode', attachedToPath: null,
          season: seasonForWork(targetSeason, f.season),
          epStart: f.episode_start, epEnd: f.episode_end,
        };
        applied += 1;
      }
    }
    setPlacements(next);
    return applied;
  };

  const analyze = async (force = false) => {
    setAnalyzing(true);
    setAnalysisStatus(t('resource.analysisPreparing'));
    setAnalysisOutput('');
    try {
      const response = await resourcesApi.analyzeBatchStream(resourceId, force);
      if (!response.ok || !response.body) throw new Error(response.statusText);
      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = '';
      let finalSuggestion: BatchSuggestion | null = null;
      let streamError: string | null = null;
      while (true) {
        const { done, value } = await reader.read();
        buffer += decoder.decode(value, { stream: !done });
        const frames = buffer.split('\n\n');
        buffer = frames.pop() ?? '';
        for (const frame of frames) {
          const line = frame.split('\n').find((part) => part.startsWith('data: '));
          if (!line) continue;
          const event = JSON.parse(line.slice(6)) as {
            type: string; message?: string; content?: string; suggestion?: BatchSuggestion | null;
          };
          if (event.message) setAnalysisStatus(event.message);
          if (event.content) {
            setAnalysisOutput((prev) => `${prev}${event.content}`.slice(-50000));
          }
          // Server-side failures arrive as SSE `event: error` frames whose
          // data payload carries type 'error'.
          if (event.type === 'error') streamError = event.message || t('resource.reanalyzeFailed');
          if (event.type === 'result') finalSuggestion = event.suggestion ?? null;
        }
        if (done) break;
      }
      if (streamError) {
        message.error(streamError);
      } else if (!finalSuggestion) {
        message.info(t('resource.noListingHint'));
      } else {
        const applied = applyAnalysisSuggestion(finalSuggestion);
        const parsed = finalSuggestion.deterministic.files.filter((f) => f.episode != null).length;
        message.success(applied > 0
          ? `${t('resource.analyzeDone', { count: parsed })} · ${t('resource.suggestionApplied', { count: applied })}`
          : t('resource.analyzeDone', { count: parsed }));
      }
    } catch (error) {
      message.error(error instanceof Error && error.message ? error.message : t('resource.reanalyzeFailed'));
    } finally {
      setAnalyzing(false);
    }
  };

  const gotoStep = (next: number) => {
    if (next === 2) {
      void loadMediaOptions();
    }
    setStep(next);
  };

  const maybeAutoAnalyze = (next: number) => {
    if (
      next === 1 &&
      !suggestion &&
      !Object.values(placements).some((placement) => isMappedPlacement(placement)) &&
      isBatch &&
      files.length > 0 &&
      !audioLinked
    ) {
      void analyze();
    }
    gotoStep(next);
  };

  const workFieldsTargetActive = () => Boolean(workFieldsTarget && works.some((w) =>
    workKeyOf(w.work_type, w.work_id) ===
    workKeyOf(workFieldsTarget.work_type, workFieldsTarget.work_id)
  ));

  /** Snapshot of the wizard state the pure step validator reads. */
  const stepState = () => ({
    isBatch,
    audioLinked,
    works: works.map((w) => ({
      workType: w.work_type as string,
      workId: w.work_id,
      season: workSeasons[workKeyOf(w.work_type, w.work_id)] ?? null,
      isCandidate: !!w.candidate,
    })),
    placements,
    missingWorkFields: missingWorkMetadataFields(
      detail?.missing_fields ?? [], workFieldsTargetActive(),
    ),
    missingReleaseFields: missingReleaseMetadataFields(detail?.missing_fields ?? []),
    media,
    directMetadata,
    subtitleLangs,
    workMetadata,
  });

  /** Surface a step-validation failure: toast for the season gap (matches
   * the historical save behavior), pinned alert for the assignment gap. */
  const showStepError = (stepIdx: number, error: WizardStepError) => {
    if (error.code === 'tv_season_required') {
      message.error(t('resource.tvSeasonRequired'));
    } else if (error.code === 'tv_season_mismatch') {
      message.error(t('resource.tvSeasonMismatch'));
    } else if (error.code === 'subtitle_attachment_invalid') {
      setSaveError({
        step: stepIdx,
        message: t('resource.subtitleAttachmentInvalid', {
          paths: (error.paths ?? []).join('、'),
        }),
      });
    } else if (error.code === 'release_fields_required') {
      const fields = (error.fields ?? []).map((key) => t(mediaLabelI18nKey(key)));
      setSaveError({
        step: stepIdx,
        message: t('resource.releaseFieldsRequired', { fields: fields.join('、') }),
      });
    } else if (error.code === 'work_fields_required') {
      const fields = (error.fields ?? []).map((key) =>
        t(`resource.${workMetadataLabelKey(key as WorkMetadataFieldKey)}`)
      );
      setSaveError({
        step: stepIdx,
        message: t('resource.workFieldsRequired', { fields: fields.join('、') }),
      });
    } else {
      const names = (error.workKeys ?? []).map((k) => workTitles[k] || k);
      setSaveError({
        step: stepIdx,
        message: t('resource.multiWorkMissingAssignments', {
          names: names.join('、'),
        }),
      });
    }
    setStep(stepIdx);
  };

  /** Forward navigation is gated: the current step must pass the same
   * validation the save path runs (backward is always allowed). */
  const handleNext = () => {
    const error = validateStep(step, stepState());
    if (error) {
      showStepError(step, error);
      return;
    }
    setSaveError(null);
    maybeAutoAnalyze(step + 1);
  };

  const buildPayload = (): AssociationUpdatePayload | null => {
    if (!detail) return null;
    const payload: AssociationUpdatePayload = {
      is_batch: isBatch,
      // Carry the wizard's per-work season for online candidates. Existing
      // works already encode it in their identity; for a series-level candidate
      // this is the only season evidence, so the server can materialize the
      // right season work instead of failing with "cannot determine the
      // candidate's season".
      works: works.map((w) =>
        w.work_type === 'series' && w.candidate
          ? {
              ...w,
              season: workSeasons[workKeyOf(w.work_type, w.work_id)] ?? null,
            }
          : w,
      ),
      assignments: audioLinked
        ? []
        : Object.entries(placements)
            // Episode rows without a work target are stale parse evidence the
            // API cannot persist (episode requires work_type/work_id); omit
            // them so an unrelated save does not fail with a 422. Bound picks
            // are rebuilt by joinChecked/applyClusterToWork.
            .filter(([, p]) => p.fileRole !== 'episode' || (p.workType != null && p.workId != null))
            .map(([file_path, p]) => ({
              file_path,
              file_role: p.fileRole,
              attached_to_path: p.fileRole === 'subtitle' ? p.attachedToPath : null,
              ...(p.workType && p.workId
                ? { work_type: p.workType, work_id: p.workId }
                : {}),
              file_size: files.find((f) => f.name === file_path)?.size ?? null,
              season: p.fileRole === 'episode' || p.fileRole === 'extra' ? p.season : null,
              episode_start: p.fileRole === 'episode' ? p.epStart : null,
              episode_end: p.fileRole === 'episode' ? p.epEnd : null,
            })),
      ...(isBatch ? { collection_id: collectionId } : {}),
    };
    if (!isBatch && !audioLinked) {
      if ((epSeason ?? null) !== (detail.season ?? null)) payload.season = epSeason;
      if ((epEpisode ?? null) !== (detail.episode ?? null)) payload.episode = epEpisode;
      if ((epAbsolute ?? null) !== (detail.absolute_episode ?? null)) {
        payload.absolute_episode = epAbsolute;
      }
    }
    const fields: Record<string, unknown> = {};
    for (const k of MEDIA_TEXT_KEYS) {
      const cur = media[k].trim() || null;
      if (k === 'subtitle_groups') {
        const groups = cur ? cur.split(/[,，]/).map((x) => x.trim()).filter(Boolean) : [];
        const original = detail.subtitle_groups ?? (detail.subtitle_group ? [detail.subtitle_group] : []);
        if (JSON.stringify(groups) !== JSON.stringify(original)) fields.subtitle_groups = groups;
      } else if (cur !== (detail[k] || null)) fields[k] = cur;
    }
    for (const k of DIRECT_METADATA_FIELD_KEYS) {
      const cur = directMetadata[k].trim() || null;
      if (cur !== (detail[k] || null)) fields[k] = cur;
    }
    const origLangs = JSON.stringify([...(detail.subtitle_langs ?? [])].sort());
    if (JSON.stringify([...subtitleLangs].sort()) !== origLangs) {
      fields.subtitle_langs = subtitleLangs;
    }
    if (Object.keys(fields).length > 0) payload.fields = fields;
    if (workFieldsTargetActive() && workFieldsTarget) {
      const workFields = workMetadataFieldsUpdate(
        workFieldsTarget.work_type, workMetadata, originalWorkMetadata,
      );
      if (Object.keys(workFields).length > 0) {
        payload.work_fields = [{ ...workFieldsTarget, fields: workFields }];
      }
    }
    return payload;
  };

  /** Structured change summary for the confirmation page. */
  const computeChanges = (): ChangesShape | null => {
    const payload = buildPayload();
    if (!payload || !detail) return null;

    const origKeys = new Set([
      ...(detail.work_links ?? []).map((l) =>
        l.series_id ? workKeyOf('series', l.series_id) : workKeyOf('movie', l.movie_id!),
      ),
      ...(detail.series_id ? [workKeyOf('series', detail.series_id)] : []),
      ...(detail.movie_id ? [workKeyOf('movie', detail.movie_id)] : []),
    ]);
    const newKeys = new Set(payload.works.map((w) => workKeyOf(w.work_type, w.work_id)));
    const worksAdded = [...newKeys]
      .filter((k) => !origKeys.has(k))
      .map((k) => workTitles[k] || k);
    const worksRemoved = [...origKeys]
      .filter((k) => !newKeys.has(k))
      .map((k) => workTitles[k] || k);

    const mappingChanged: { path: string; label: string }[] = [];
    const mappingPaths = new Set([
      ...Object.keys(originalPlacements),
      ...Object.keys(placements),
    ]);
    for (const path of mappingPaths) {
      const p = placements[path];
      const orig = originalPlacements[path];
      if (!p) {
        mappingChanged.push({ path, label: t('resource.mappingRemoved') });
        continue;
      }
      const same =
        orig &&
        orig.workType === p.workType &&
        orig.workId === p.workId &&
        orig.fileRole === p.fileRole &&
        orig.attachedToPath === p.attachedToPath &&
        orig.season === p.season &&
        orig.epStart === p.epStart &&
        orig.epEnd === p.epEnd;
      if (!same) {
        const workKey = placementWorkKey(p);
        const workLabel = workKey ? workTitles[workKey] || workKey : null;
        const se =
          p.epStart != null
            ? p.epEnd != null && p.epEnd !== p.epStart
              ? `E${p.epStart}-${p.epEnd}`
              : `E${p.epStart}`
            : '';
        const labels = [
          t(`resource.fileRole_${p.fileRole}`),
          workLabel,
          p.fileRole === 'episode' && p.season != null ? `S${p.season}` : null,
          p.fileRole === 'episode' && se ? se : null,
          p.fileRole === 'subtitle' && p.attachedToPath
            ? t('resource.attachedToEpisode', { path: p.attachedToPath })
            : null,
        ].filter(Boolean);
        mappingChanged.push({ path, label: labels.join(' · ') });
      }
    }

    const mediaChanges: { key: MediaFieldKey | DirectMetadataFieldKey | 'subtitle_langs'; from: string; to: string }[] = [];
    for (const k of MEDIA_TEXT_KEYS) {
      const cur = media[k].trim() || null;
      const prev = k === 'subtitle_groups'
        ? ((detail.subtitle_groups?.length ? detail.subtitle_groups : (detail.subtitle_group ? [detail.subtitle_group] : [])).join(', ') || null)
        : (detail[k] || null);
      if (cur !== prev) {
        mediaChanges.push({
          key: k,
          from: prev || t('common.off'),
          to: cur || t('common.off'),
        });
      }
    }
    for (const k of DIRECT_METADATA_FIELD_KEYS) {
      const cur = directMetadata[k].trim() || null;
      const prev = detail[k] || null;
      if (cur !== prev) {
        mediaChanges.push({
          key: k,
          from: prev || t('common.off'),
          to: cur || t('common.off'),
        });
      }
    }
    const origLangsStr = JSON.stringify([...(detail.subtitle_langs ?? [])].sort());
    if (JSON.stringify([...subtitleLangs].sort()) !== origLangsStr) {
      mediaChanges.push({
        key: 'subtitle_langs',
        from: (detail.subtitle_langs ?? []).join(', ') || t('common.off'),
        to: subtitleLangs.join(', ') || t('common.off'),
      });
    }

    const singleEpChanges: { key: string; from: string; to: string }[] = [];
    if (!isBatch) {
      const pairs: [string, number | null, number | null][] = [
        [t('resource.seasonLabel'), detail.season ?? null, epSeason],
        [t('resource.episodePerSeasonLabel'), detail.episode ?? null, epEpisode],
        [t('resource.absoluteEpisode'), detail.absolute_episode ?? null, epAbsolute],
      ];
      for (const [key, from, to] of pairs) {
        if (from !== to) {
          singleEpChanges.push({
            key,
            from: from == null ? t('format.dash') : String(from),
            to: to == null ? t('format.dash') : String(to),
          });
        }
      }
    }

    const workChanges: ChangesShape['workChanges'] = [];
    if (payload.work_fields?.length) {
      const off = t('common.off');
      const animeLabel = (value: boolean | null) =>
        value == null ? off : value ? t('works.anime') : t('works.liveAction');
      const comparisons = {
        year: {
          changed: workMetadata.date !== originalWorkMetadata.date,
          from: originalWorkMetadata.date?.slice(0, 4) || off,
          to: workMetadata.date?.slice(0, 4) || off,
        },
        rating: {
          changed: workMetadata.rating !== originalWorkMetadata.rating,
          from: originalWorkMetadata.rating == null ? off : String(originalWorkMetadata.rating),
          to: workMetadata.rating == null ? off : String(workMetadata.rating),
        },
        is_anime: {
          changed: workMetadata.is_anime !== originalWorkMetadata.is_anime,
          from: animeLabel(originalWorkMetadata.is_anime),
          to: animeLabel(workMetadata.is_anime),
        },
        genre: {
          changed: JSON.stringify(workMetadata.genre) !== JSON.stringify(originalWorkMetadata.genre),
          from: originalWorkMetadata.genre.join(', ') || off,
          to: workMetadata.genre.join(', ') || off,
        },
      };
      for (const key of WORK_METADATA_FIELD_KEYS) {
        if (comparisons[key].changed) {
          workChanges.push({
            key, from: comparisons[key].from, to: comparisons[key].to,
          });
        }
      }
    }

    return {
      payload,
      scopeFrom: detail.batch_scope
        ? scopeLabelOf(t, detail.batch_scope)
        : t('format.dash'),
      scopeTo: isBatch ? deriveScopeLabel : t('format.dash'),
      worksAdded,
      worksRemoved,
      mappingChanged,
      collectionChanged:
        isBatch && collectionId !== (detail.collection_id ?? null)
          ? {
              from:
                collections.find((c) => c.id === detail.collection_id)?.name ??
                detail.collection_name ??
                detail.collection_id ??
                t('format.dash'),
              to:
                collectionId === null
                  ? t('resource.collectionClearedLabel')
                  : collections.find((c) => c.id === collectionId)?.name ??
                    collectionId ??
                    t('format.dash'),
            }
          : null,
      singleEpChanges,
      mediaChanges,
      workChanges,
    };
  };

  const handleSave = async () => {
    if (!detail) return;
    setSaveError(null);
    // Final defense — the same checks already gate forward navigation.
    for (const stepIdx of [1, 2]) {
      const stepError = validateStep(stepIdx, stepState());
      if (stepError) {
        showStepError(stepIdx, stepError);
        return;
      }
    }
    const changes = computeChanges();
    if (!changes) return;
    const payload = changes.payload;
    const noChange =
      worksAddedIsEmpty(changes) &&
      changes.mappingChanged.length === 0 &&
      changes.mediaChanges.length === 0 &&
      changes.workChanges.length === 0 &&
      changes.singleEpChanges.length === 0 &&
      !changes.collectionChanged &&
      changes.scopeFrom === changes.scopeTo;
    if (noChange) {
      message.info(t('resource.noChanges'));
      onDone(null);
      return;
    }
    setSaving(true);
    try {
      const res = await resourcesApi.updateAssociations(resourceId, payload);
      if (!res.success) {
        // The 422 carries a machine-readable meta.step naming the step that
        // fixes the violation (collection/work mismatch → 0, file-assignment
        // coverage → 1); the message text match is only a fallback.
        const msg = res.error?.message || t('resource.correctSaveFailed');
        const metaStep = (res.meta as { step?: string } | undefined)?.step;
        const target = stepFromSaveError(metaStep, msg);
        setSaveError({ step: target, message: msg });
        setStep(target);
        return;
      }
      const warnings = res.data.warnings ?? [];
      if (warnings.length > 0) {
        message.warning(warnings.join('；'));
      }
      message.success(t('resource.correctSaved'));
      onDone(res.data);
    } finally {
      setSaving(false);
    }
  };

  // Secondary footer action: full background metadata reparse. The server
  // hides the resource from dashboard confirmations up front and clears the
  // flag when the job finishes, so the wizard stays open.
  const handleReparse = async () => {
    setReparsing(true);
    try {
      const res = await resourcesApi.reparseMetadata(resourceId);
      if (!res.success) {
        if (res.error?.code === 'ALREADY_RUNNING') {
          message.warning(t('resource.reparseRunning'));
        } else {
          message.error(res.error?.message || t('resource.reparseFailed'));
        }
        return;
      }
      message.success(t('resource.reparseTriggered'));
      onReparse?.();
    } finally {
      setReparsing(false);
    }
  };

  const searchCollections = async (q: string) => {
    setCollSearching(true);
    try {
      const res = await collectionsApi.list(1, 20, q || undefined);
      if (res.success) {
        setCollections(res.data.map((c) => ({ id: c.id, name: c.title_cn })));
      }
    } finally {
      setCollSearching(false);
    }
  };

  const createCollectionAndAttach = async () => {
    const title = newCollTitle.trim();
    if (!title) return;
    setCreatingColl(true);
    try {
      const res = await collectionsApi.create({ title_cn: title });
      if (!res.success) {
        message.error(res.error?.message || t('collections.createTitle'));
        return;
      }
      setCollections((prev) =>
        prev.some((c) => c.id === res.data.id)
          ? prev
          : [{ id: res.data.id, name: res.data.title_cn }, ...prev],
      );
      setCollectionId(res.data.id);
      setNewCollTitle('');
      message.success(t('collections.created'));
    } finally {
      setCreatingColl(false);
    }
  };

  return {
    // load state
    loading,
    detail,
    files,
    filesSource,
    filesRetrying,
    retryFetchFiles,
    // navigation
    step,
    setStep,
    handleNext,
    saving,
    reparsing,
    saveError,
    setSaveError,
    handleSave,
    handleReparse,
    // association (step 0)
    isBatch,
    setIsBatch,
    audioLinked,
    works,
    workTitles,
    workSeasons,
    workCollections,
    setWorkSeason,
    collectionId,
    setCollectionId,
    collections,
    collSearching,
    searchCollections,
    newCollTitle,
    setNewCollTitle,
    creatingColl,
    createCollectionAndAttach,
    deriveScopeLabel,
    addWork,
    removeWork,
    // single-episode fields (step 1, non-batch)
    epSeason,
    setEpSeason,
    resourceSeasonLocked,
    epEpisode,
    setEpEpisode,
    epAbsolute,
    setEpAbsolute,
    // file mapping (step 1)
    checkedAssign,
    setCheckedAssign,
    batchEpStart,
    setBatchEpStart,
    placements,
    setPlacementField,
    setSubtitleAttachment,
    setFileRole,
    unassignPaths,
    sortedEntriesFor,
    applyBatchEpisodeIncrement,
    selectedWorkKey,
    setSelectedWorkKey: selectWork,
    checkedFiles,
    expandedClusters,
    toggleCluster,
    pickerCluster,
    setPickerCluster,
    joinSeason,
    setJoinSeason,
    joinChecked,
    applyClusterToWork,
    pickClusterWork,
    toggleFileChecked,
    beginPointerSelect,
    extendTouchSelect,
    extendDragSelect,
    detParses,
    poolFiles,
    clusterGroups,
    poolRows,
    clusterRangePreview,
    clusterBinding,
    // analysis
    analyzing,
    analysisStatus,
    analysisOutput,
    suggestion,
    analyze,
    // media fields (step 2)
    media,
    setMedia,
    mediaOptions,
    subtitleLangs,
    setSubtitleLangs,
    directMetadata,
    setDirectMetadata,
    workFieldsTarget,
    workMetadata,
    setWorkMetadata,
    // work picker
    pickerOpen,
    setPickerOpen,
    channelMetadataSource,
    channelFallbackSources,
    // confirmation (step 3)
    computeChanges,
  };
}

export type ResourceEditWizardState = ReturnType<typeof useResourceEditWizard>;
