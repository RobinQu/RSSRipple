import { useState, useEffect, useCallback } from 'react';
import { Link } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import useDocumentTitle from '../hooks/useDocumentTitle';
import { Plus, Trash2, Edit, RefreshCw, Pause, Play } from 'lucide-react';
import { Table, Button, Space, Typography, App, Empty, Spin, Tag } from 'antd';
import type { TableColumnsType } from 'antd';
import { channelsApi } from '../api/channels';
import StatusBadge from '../components/StatusBadge';
import { timeAgo } from '../utils/format';
import { withMobileLabels } from '../utils/table';
import { isManualImportChannel } from '../constants/channels';
import type { Channel } from '../types';

const { Title } = Typography;

export default function Channels() {
  const { t } = useTranslation();
  useDocumentTitle(t('channels.title'));
  const [channels, setChannels] = useState<Channel[]>([]);
  const [page, setPage] = useState(1);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(true);
  const [fetchingIds, setFetchingIds] = useState<Set<string>>(new Set());
  const { message, modal } = App.useApp();

  const loadChannels = useCallback(async () => {
    const res = await channelsApi.list(page, 20);
    if (res.success) {
      setChannels(res.data);
      if (res.meta) setTotal(res.meta.total);
    }
    setLoading(false);
  }, [page]);

  useEffect(() => {
    setLoading(true);
    loadChannels();
  }, [loadChannels]);

  // Poll fetch status
  useEffect(() => {
    if (fetchingIds.size === 0) return;
    const timer = setInterval(async () => {
      const updates: Record<string, boolean> = {};
      await Promise.all(
        Array.from(fetchingIds).map(async (cid) => {
          try {
            const r = await channelsApi.fetchStatus(cid);
            if (r.success && r.data) {
              const s = r.data.status;
              if (s === 'done' || s === 'failed' || s === 'success') {
                updates[cid] = false;
              }
            }
          } catch {
            /* ignore */
          }
        }),
      );
      const done = Object.keys(updates);
      if (done.length > 0) {
        setFetchingIds((prev) => {
          const n = new Set(prev);
          done.forEach((id) => n.delete(id));
          return n;
        });
        loadChannels();
        done.forEach(() => message.success(t('channels.updated')));
      }
    }, 2000);
    return () => clearInterval(timer);
  }, [fetchingIds, loadChannels, message, t]);

  const handleDelete = (id: string) => {
    modal.confirm({
      title: t('channels.deleteConfirm'),
      content: t('channels.deleteWarning'),
      okText: t('common.delete'),
      okButtonProps: { danger: true },
      cancelText: t('common.cancel'),
      onOk: async () => {
        const r = await channelsApi.delete(id);
        if (r.success) {
          message.success(t('channels.deleted'));
          loadChannels();
        } else {
          message.error(r.error?.message || t('channels.deleteFailed'));
        }
      },
    });
  };

  const handleFetch = async (id: string) => {
    if (fetchingIds.has(id)) return;
    setFetchingIds((prev) => new Set(prev).add(id));
    const r = await channelsApi.fetch(id);
    if (!r.success) {
      setFetchingIds((prev) => {
        const n = new Set(prev);
        n.delete(id);
        return n;
      });
      message.error(r.error?.message || t('channels.fetchFailed'));
    }
  };

  const handleTogglePause = (record: Channel) => {
    const isPaused = record.status === 'inactive';
    modal.confirm({
      title: t(isPaused ? 'channels.resumeConfirm' : 'channels.pauseConfirm'),
      content: t(isPaused ? 'channels.resumeConfirmContent' : 'channels.pauseConfirmContent'),
      okText: t('common.confirm'),
      cancelText: t('common.cancel'),
      onOk: async () => {
        const r = isPaused
          ? await channelsApi.resume(record.id)
          : await channelsApi.pause(record.id);
        if (r.success) {
          message.success(t(isPaused ? 'channels.resumed' : 'channels.paused'));
          loadChannels();
        } else {
          message.error(
            r.error?.message || t(isPaused ? 'channels.resumeFailed' : 'channels.pauseFailed'),
          );
        }
      },
    });
  };

  const columns: TableColumnsType<Channel> = [
    {
      title: t('common.name'),
      dataIndex: 'name',
      key: 'name',
      render: (name: string, record) => (
        <div>
          <Link to={`/channels/${record.id}`}>{name}</Link>
          <Space size={[4, 4]} wrap style={{ display: 'flex', marginTop: 4 }}>
            <StatusBadge status={record.status} />
            {record.metadata_source && (
              <Tag color="cyan" style={{ margin: 0 }}>
                {t(`channels.sources.${record.metadata_source}`, { defaultValue: record.metadata_source })}
              </Tag>
            )}
            {record.metadata_agent_enabled ? (
              <Tag color="blue" style={{ margin: 0 }}>{t('channels.agent')}</Tag>
            ) : (
              <Tag style={{ margin: 0 }}>{t('agents.off')}</Tag>
            )}
            {record.last_fetch_status === 'failed' && (
              <Tag color="error" style={{ margin: 0 }}>{t('channels.lastFailed')}</Tag>
            )}
          </Space>
        </div>
      ),
    },
    {
      title: t('channels.fetchInterval'),
      dataIndex: 'fetch_interval',
      key: 'fetch_interval',
      width: 120,
      render: (v: number) => t('channels.minutesUnit', { n: Math.round(v / 60) }),
    },
    {
      title: t('channels.lastFetch'),
      dataIndex: 'last_fetched_at',
      key: 'last_fetched_at',
      width: 150,
      render: (val: string | null) => (val ? timeAgo(val) : t('common.never')),
    },
    {
      title: t('common.operation'),
      key: 'actions',
      width: 210,
      align: 'right',
      render: (_, record) => {
        const isFetching = fetchingIds.has(record.id);
        const isPaused = record.status === 'inactive';
        const isManual = isManualImportChannel(record);
        return (
          <Space size={4}>
            {!isManual && (
              <>
                <Button aria-label={t('channels.fetchNow')}
                  type="text"
                  size="small"
                  disabled={isFetching || isPaused}
                  icon={isFetching ? <Spin size="small" /> : <RefreshCw size={14} />}
                  onClick={() => handleFetch(record.id)}
                  title={isPaused ? t('channels.fetchPausedTip') : t('channels.fetchNow')}
                />
                <Button
                  aria-label={t(isPaused ? 'channels.resume' : 'channels.pause')}
                  type="text"
                  size="small"
                  icon={isPaused ? <Play size={14} /> : <Pause size={14} />}
                  onClick={() => handleTogglePause(record)}
                  title={t(isPaused ? 'channels.resume' : 'channels.pause')}
                />
              </>
            )}
            <Link to={`/channels/${record.id}/edit`}>
              <Button aria-label={t('common.edit')} type="text" size="small" icon={<Edit size={14} />} title={t('common.edit')} />
            </Link>
            {!isManual && (
              <Button aria-label={t('common.delete')}
                type="text"
                size="small"
                danger
                icon={<Trash2 size={14} />}
                onClick={() => handleDelete(record.id)}
                title={t('common.delete')}
              />
            )}
          </Space>
        );
      },
    },
  ];

  return (
    <div>
      <div
        style={{
          display: 'flex',
          justifyContent: 'space-between',
          alignItems: 'center',
          flexWrap: 'wrap',
          gap: 8,
          marginBottom: 24,
        }}
      >
        <Title level={3} style={{ margin: 0 }}>
          {t('channels.title')}
        </Title>
        <Link to="/channels/new">
            <Button type="primary" icon={<Plus size={14} />}>
              {t('channels.newChannel')}
            </Button>
        </Link>
      </div>

      <Table
        className="stack-table"
        columns={withMobileLabels(columns)}
        dataSource={channels}
        rowKey="id"
        loading={loading}
        locale={{
          emptyText: <Empty description={t('channels.noChannels')} />,
        }}
        pagination={{
          current: page,
          pageSize: 20,
          total,
          onChange: setPage,
          showSizeChanger: false,
        }}
      />
    </div>
  );
}
