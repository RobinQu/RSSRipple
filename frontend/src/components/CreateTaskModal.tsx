import { useEffect, useState, type ReactNode } from 'react';
import { Modal, Select, App, Tag, Empty, Typography, Switch } from 'antd';
import { useTranslation } from 'react-i18next';
import { tasksApi } from '../api/tasks';
import { downloadersApi } from '../api/downloaders';
import type { DownloaderInstance, DownloadTask } from '../types';

const { Text } = Typography;

interface Props {
  resourceId: string | null;
  open: boolean;
  onClose: () => void;
  onCreated?: (task: DownloadTask) => void;
  children?: ReactNode;
}

export default function CreateTaskModal({ resourceId, open, onClose, onCreated, children }: Props) {
  const { t } = useTranslation();
  const { message } = App.useApp();
  const [downloaders, setDownloaders] = useState<DownloaderInstance[]>([]);
  const [loading, setLoading] = useState(false);
  const [downloaderId, setDownloaderId] = useState<string | null>(null);
  const [keepSeeding, setKeepSeeding] = useState(false);
  const [submitting, setSubmitting] = useState(false);

  useEffect(() => {
    if (!open) return;
    let cancelled = false;
    setDownloaderId(null);
    setKeepSeeding(false);
    setDownloaders([]);
    setLoading(true);
    downloadersApi
      .list(1, 100)
      .then((res) => {
        if (cancelled) return;
        if (res.success) setDownloaders(res.data || []);
        else message.error(res.error?.message || t('tasks.loadDownloadersFailed'));
      })
      .catch(() => {
        if (!cancelled) message.error(t('tasks.loadDownloadersFailed'));
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => { cancelled = true; };
  }, [open, resourceId, message, t]);

  const handleDownloaderChange = (id: string) => {
    setDownloaderId(id);
    const downloader = downloaders.find((d) => d.id === id);
    setKeepSeeding(downloader?.keep_seeding ?? false);
  };

  const handleOk = async () => {
    if (submitting) return;
    if (!resourceId || !downloaderId) {
      message.warning(t('tasks.selectDownloaderPlaceholder'));
      return;
    }
    setSubmitting(true);
    try {
      const res = await tasksApi.create({
        resource_id: resourceId,
        downloader_id: downloaderId,
        keep_seeding: keepSeeding,
      });
      if (res.success) {
        if (res.data.status === 'error') {
          message.warning(t('tasks.submitFailed'));
        } else {
          message.success(t('tasks.createSuccess'));
        }
        onCreated?.(res.data);
        onClose();
      } else {
        message.error(res.error?.message || t('tasks.createFailed'));
      }
    } catch {
      message.error(t('tasks.createFailed'));
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Modal
      open={open}
      onCancel={() => { if (!submitting) onClose(); }}
      onOk={handleOk}
      title={t('tasks.createTask')}
      okText={t('common.create')}
      cancelText={t('common.cancel')}
      okButtonProps={{ disabled: !downloaderId }}
      cancelButtonProps={{ disabled: submitting }}
      confirmLoading={submitting}
      destroyOnHidden
      width={480}
    >
      <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
        {children}
        <Text type="secondary" style={{ fontSize: 12 }}>
          {t('tasks.selectDownloader')}
        </Text>
        <Select
          aria-label={t('tasks.selectDownloader')}
          disabled={loading || submitting}
          value={downloaderId}
          onChange={handleDownloaderChange}
          loading={loading}
          placeholder={t('tasks.selectDownloaderPlaceholder')}
          notFoundContent={<Empty description={t('tasks.noDownloaders')} />}
          style={{ width: '100%' }}
          options={downloaders.map((d) => ({
            value: d.id,
            label: (
              <span style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                <span>{d.name}</span>
                <Tag style={{ marginInlineEnd: 0 }}>{d.type}</Tag>
                <Tag
                  color={d.status === 'connected' ? 'green' : 'default'}
                  style={{ marginInlineEnd: 0 }}
                >
                  {d.status}
                </Tag>
              </span>
            ),
          }))}
        />
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginTop: 12 }}>
          <Switch
            aria-label={t('tasks.keepSeedingOnCompletion')}
            checked={keepSeeding}
            onChange={setKeepSeeding}
            disabled={!downloaderId || submitting}
          />
          <Text>{t('tasks.keepSeedingOnCompletion')}</Text>
        </div>
        <Text type="secondary" style={{ fontSize: 12 }}>
          {t('tasks.keepSeedingExtra')}
        </Text>
      </div>
    </Modal>
  );
}
