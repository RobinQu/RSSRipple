import { Tag } from 'antd';
import { useTranslation } from 'react-i18next';
import type { OrganizePlanListItem } from '../types';

// A file op stored as "move" is executed using the plan's effective operation.
export default function OrganizeOpTag({ type, fileOp }: {
  type: string;
  fileOp?: OrganizePlanListItem['file_op'];
}) {
  const { t } = useTranslation();
  const color = type === 'move' ? 'green' : type === 'movedir' ? 'blue' : undefined;
  const key = type === 'move'
    ? fileOp ? `libraries.fileOp_${fileOp}` : 'organize.opMove'
    : type === 'movedir' ? 'organize.opMovedir' : 'organize.opKeep';
  return <Tag color={color} style={{ margin: 0, flexShrink: 0 }}>{t(key)}</Tag>;
}
