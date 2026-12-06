import { api } from './client';
import type {
  DownloaderInstance,
  DownloadTask,
  ManualTaskImportResult,
  TorrentInfo,
} from '../types';

export interface DownloaderCreate {
  name: string;
  type: 'transmission' | 'mock';
  url: string;
  username?: string;
  password?: string;
  download_dir: string;
  keep_seeding: boolean;
  volume_id?: string | null;
  volume_subpath?: string | null;
}

export interface DownloaderUpdate {
  name?: string;
  type?: 'transmission' | 'mock';
  url?: string;
  username?: string;
  password?: string;
  download_dir?: string;
  keep_seeding?: boolean;
  volume_id?: string | null;
  volume_subpath?: string | null;
}

export const downloadersApi = {
  list: (page = 1, pageSize = 50) =>
    api.get<DownloaderInstance[]>(`/downloaders?page=${page}&page_size=${pageSize}`),
  get: (id: string) => api.get<DownloaderInstance>(`/downloaders/${id}`),
  create: (data: DownloaderCreate) =>
    api.post<DownloaderInstance>('/downloaders', data),
  update: (id: string, data: DownloaderUpdate) =>
    api.put<DownloaderInstance>(`/downloaders/${id}`, data),
  delete: (id: string) => api.delete<null>(`/downloaders/${id}`),
  test: (id: string, overrides?: DownloaderUpdate) =>
    api.post<{
      success: boolean;
      message: string;
      version?: string | null;
      free_space?: number | null;
      volume_check?: { exists: boolean; readable: boolean; writable: boolean } | null;
    }>(`/downloaders/${id}/test`, overrides),
  listTorrents: (id: string) =>
    api.get<TorrentInfo[]>(`/downloaders/${id}/torrents`),
  listTasks: (id: string, page = 1, pageSize = 20, sort?: string, status?: string) =>
    api.get<DownloadTask[]>(
      `/downloaders/${id}/tasks?page=${page}&page_size=${pageSize}${sort ? `&sort=${encodeURIComponent(sort)}` : ''}${status ? `&status=${encodeURIComponent(status)}` : ''}`,
    ),
  importTasks: (
    id: string,
    body: {
      magnet_links?: string[];
      torrents?: { filename?: string; content_base64: string }[];
      keep_seeding?: boolean | null;
      parse_metadata?: boolean;
    },
  ) => api.post<ManualTaskImportResult>(`/downloaders/${id}/tasks/import`, body),
};
