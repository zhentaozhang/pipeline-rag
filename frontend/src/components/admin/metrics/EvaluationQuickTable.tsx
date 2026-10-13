import React from 'react';
import { Play } from 'lucide-react';
import type { EvaluationDataset } from '../../../types/api';
import { Button } from '../../ui/Button';
import { DataTable, type DataTableColumn } from '../../ui/DataTable';
import { AdminStatusBadge } from '../AdminStatusBadge';
import { evaluationStatusMeta } from '../evaluation/statusMeta';

interface Props {
  rows: EvaluationDataset[];
  loading?: boolean;
  runningId: number | null;
  onRun: (item: EvaluationDataset) => void;
}

/** 指标页里的评估集摘要表：只为「随手挑一条样本重跑」服务，完整看板在评估页 */
export const EvaluationQuickTable: React.FC<Props> = ({ rows, loading, runningId, onRun }) => {
  const columns: DataTableColumn<EvaluationDataset>[] = [
    {
      key: 'question',
      header: '问题',
      render: (row) => (
        <span className="line-clamp-2 text-xs text-foreground">{row.question || row.description || '未填写问题'}</span>
      ),
    },
    {
      key: 'status',
      header: '状态',
      align: 'center',
      // 状态徽标用共享组件 + 共享映射，不再自己画一套（原来这里的三个 class 与
      // AdminStatusBadge 的 tone 样式已经漂移：边框透明度、字体粗细都不一样）
      render: (row) => {
        const meta = evaluationStatusMeta(row.status);
        return <AdminStatusBadge label={meta.label} tone={meta.tone} />;
      },
    },
    {
      key: 'action',
      header: '操作',
      align: 'right',
      render: (row) => (
        <Button
          size="sm"
          variant="ghost"
          loading={runningId === row.id}
          disabled={Number(row.status ?? 1) === 3}
          onClick={() => onRun(row)}
        >
          <Play size={12} aria-hidden="true" />
          运行
        </Button>
      ),
    },
  ];

  return (
    <DataTable
      caption="评估样本列表，可单独触发某一条的评估"
      columns={columns}
      rows={rows}
      rowKey={(row) => String(row.id)}
      loading={loading}
      skeletonRows={4}
      dense
      emptyTitle="评估集还是空的"
      emptyDescription="先到「评估看板」导入几条问题与标准答案，这里才有可运行的样本。"
    />
  );
};
