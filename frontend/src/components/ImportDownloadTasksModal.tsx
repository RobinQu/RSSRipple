import { useEffect, useMemo, useState } from 'react';
import { Alert, App, Input, Modal, Space, Switch, Tag, Typography, Upload } from 'antd';
import type { UploadFile, UploadProps } from 'antd';
import { InboxOutlined } from '@ant-design/icons';
import { useTranslation } from 'react-i18next';
import { downloadersApi } from '../api/downloaders';
import type { DownloaderInstance } from '../types';

const { Text } = Typography;

const MAX_TORRENT_BYTES = 20 * 1024 * 1024;
const MAX_IMPORT_ITEMS = 50;
const MAGNET_RE = /magnet:\?[^\s"'<>]+/gi;

/** Extract every magnet URI from pasted text (one per line or all in one line). */
function extractMagnetLinks(text: string): string[] {
  return Array.from(new Set(text.match(MAGNET_RE) ?? []));
}

function readFileAsBase64(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const result = reader.result;
      if (typeof result !== 'string') {
        reject(new Error('unexpected file-read result'));
        return;
      }
      const comma = result.indexOf(',');
      resolve(comma >= 0 ? result.slice(comma + 1) : result);
    };
    reader.onerror = () => reject(reader.error ?? new Error('file read failed'));
    reader.readAsDataURL(file);
  });
}

interface Props {
  open: boolean;
  downloader: DownloaderInstance;
  onClose: () => void;
  onCreated: (created: number) => void;
}

/** Batch-create download tasks from uploaded .torrent files and/or pasted
 * magnet links. Both sources can be combined; invalid entries are reported by
 * the backend without discarding the valid ones. */
export default function ImportDownloadTasksModal({
  open,
  downloader,
  onClose,
  onCreated,
}: Props) {
  const { t } = useTranslation();
  const { message, modal } = App.useApp();
  const [fileList, setFileList] = useState<UploadFile[]>([]);
  const [magnetText, setMagnetText] = useState('');
  const [keepSeeding, setKeepSeeding] = useState(downloader.keep_seeding);
  const [parseMetadata, setParseMetadata] = useState(true);
  const [submitting, setSubmitting] = useState(false);

  useEffect(() => {
    if (!open) return;
    setFileList([]);
    setMagnetText('');
    setKeepSeeding(downloader.keep_seeding);
    setParseMetadata(true);
    setSubmitting(false);
  }, [open, downloader.id, downloader.keep_seeding]);

  const magnetLinks = useMemo(() => extractMagnetLinks(magnetText), [magnetText]);
  const totalItems = fileList.length + magnetLinks.length;

  const uploadProps: UploadProps = {
    multiple: true,
    accept: '.torrent,application/x-bittorrent',
    fileList,
    beforeUpload: (file) => {
      if (file.size > MAX_TORRENT_BYTES) {
        message.error(t('downloaders.importFileTooLarge', { name: file.name }));
        return Upload.LIST_IGNORE;
      }
      return false;
    },
    onChange: ({ fileList: next }) => setFileList(next),
  };

  const handleOk = async () => {
    if (totalItems === 0) {
      message.warning(t('downloaders.importEmpty'));
      return;
    }
    if (totalItems > MAX_IMPORT_ITEMS) {
      message.warning(t('downloaders.importTooMany', { max: MAX_IMPORT_ITEMS }));
      return;
    }
    setSubmitting(true);
    try {
      const torrents = await Promise.all(
        fileList.map(async (upload) => {
          if (!upload.originFileObj) {
            throw new Error(t('downloaders.importReadFailed', { name: upload.name }));
          }
          return {
            filename: upload.name,
            content_base64: await readFileAsBase64(upload.originFileObj as File),
          };
        }),
      );
      const res = await downloadersApi.importTasks(downloader.id, {
        magnet_links: magnetLinks,
        torrents: torrents.length > 0 ? torrents : undefined,
        keep_seeding: keepSeeding,
        parse_metadata: parseMetadata,
      });
      if (!res.success) {
        message.error(res.error?.message || t('downloaders.importFailed'));
        return;
      }
      const { created, failed } = res.data;
      const metadataQueued = created.some((item) => item.metadata_queued);
      onCreated(created.length);
      onClose();
      if (failed.length === 0) {
        message.success(
          t(
            metadataQueued
              ? 'downloaders.importSuccessWithMetadata'
              : 'downloaders.importSuccess',
            { n: created.length },
          ),
        );
        return;
      }
      modal.warning({
        title:
          created.length > 0
            ? t('downloaders.importPartialTitle')
            : t('downloaders.importFailed'),
        width: 560,
        content: (
          <div>
            <div>
              {t('downloaders.importPartialSummary', {
                created: created.length,
                failed: failed.length,
              })}
            </div>
            <ul style={{ margin: '8px 0 0', paddingInlineStart: 20, maxHeight: 240, overflowY: 'auto' }}>
              {failed.map((item, index) => (
                <li key={`${item.kind}-${index}`}>
                  <Text strong>{item.name}</Text>
                  <Text type="secondary">: {item.message}</Text>
                </li>
              ))}
            </ul>
          </div>
        ),
      });
    } catch (err) {
      message.error(err instanceof Error ? err.message : t('downloaders.importFailed'));
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Modal
      open={open}
      title={t('downloaders.importTitle')}
      okText={t('downloaders.importSubmit')}
      cancelText={t('common.cancel')}
      confirmLoading={submitting}
      okButtonProps={{ disabled: totalItems === 0 }}
      onOk={handleOk}
      onCancel={onClose}
      width={640}
      destroyOnHidden
    >
      <div style={{ display: 'flex', flexDirection: 'column', gap: 16, marginTop: 8 }}>
        <div>
          <Text strong>{t('downloaders.importTorrentFiles')}</Text>
          <Upload.Dragger {...uploadProps} style={{ marginTop: 8 }}>
            <p className="ant-upload-drag-icon">
              <InboxOutlined />
            </p>
            <p className="ant-upload-text">{t('downloaders.importTorrentSelect')}</p>
            <p className="ant-upload-hint">{t('downloaders.importTorrentHint')}</p>
          </Upload.Dragger>
        </div>

        <div>
          <Space style={{ marginBottom: 8 }} size={8}>
            <Text strong>{t('downloaders.importMagnets')}</Text>
            {magnetLinks.length > 0 && (
              <Tag color="blue" style={{ marginInlineEnd: 0 }}>
                {t('downloaders.importMagnetsDetected', { n: magnetLinks.length })}
              </Tag>
            )}
          </Space>
          <Input.TextArea
            value={magnetText}
            onChange={(event) => setMagnetText(event.target.value)}
            placeholder={t('downloaders.importMagnetsPlaceholder')}
            rows={5}
            style={{ fontFamily: 'monospace' }}
          />
        </div>

        <div>
          <Space size={8}>
            <Switch checked={parseMetadata} onChange={setParseMetadata} />
            <Text>{t('downloaders.importParseMetadata')}</Text>
          </Space>
          <div>
            <Text type="secondary" style={{ fontSize: 12 }}>
              {t('downloaders.importParseMetadataExtra')}
            </Text>
          </div>
        </div>

        <div>
          <Space size={8}>
            <Switch checked={keepSeeding} onChange={setKeepSeeding} />
            <Text>{t('tasks.keepSeedingOnCompletion')}</Text>
          </Space>
          <div>
            <Text type="secondary" style={{ fontSize: 12 }}>
              {t('tasks.keepSeedingExtra')}
            </Text>
          </div>
        </div>

        {submitting && (
          <Alert
            type="info"
            showIcon
            message={t('downloaders.importSubmitting', { n: totalItems })}
          />
        )}
      </div>
    </Modal>
  );
}
