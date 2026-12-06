/** Internal channel that parks one-off downloader-import resources. It is
 * visible for metadata/file-association repair but is not an RSS feed and must
 * not expose fetch/pause/delete lifecycle actions. Keep in sync with
 * ``MANUAL_CHANNEL_URL`` in ``app/services/manual_task_import.py``. */
export const MANUAL_IMPORT_CHANNEL_URL = 'manual://downloads';

export function isManualImportChannel(channel: { url: string }): boolean {
  return channel.url === MANUAL_IMPORT_CHANNEL_URL;
}
