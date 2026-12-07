import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { AlertTriangle, FileSpreadsheet, LoaderCircle } from 'lucide-react';

import {
  OTA_IMPORT_ERROR_CODES,
  OTA_IMPORT_MAX_BYTES,
  fetchOtaReviewImportProfiles,
  importOtaReviewExcel,
  otaReviewErrorCode,
  otaReviewErrorMessage,
  type OtaReviewImportColumnMap,
  type OtaReviewImportCreateResponse,
  type OtaReviewImportJobView,
  type OtaReviewProfileView,
  type ScoreParserId,
} from '@/api/otaReview';
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui';

/**
 * Excel 导入弹窗。
 *
 * 选择文件即上传：后端同步完成解析后当场返回 `profile` 与 `preview`，
 * 弹窗据此展示「识别格式 / 关键列 / 前 5 行」。只有识别失败
 * （`IMPORT_PROFILE_NOT_MATCHED` / `IMPORT_COLUMN_MAP_INVALID`）才出现手工映射下拉。
 *
 * 页面上**不铺原表的 13/20 列**：预览只取正文 + 评分两列，详情里也只看点评内容。
 */
export type OtaReviewImportDialogProps = {
  open: boolean;
  onClose: () => void;
  /** 建单成功并点「确认导入」后回调：工作台负责 toast + 切到任务 tab。 */
  onImported?: (job: OtaReviewImportJobView) => void;
};

type ManualMap = {
  score_parser: ScoreParserId;
  content: string;
  rating: string;
  store: string;
  city: string;
  review_time: string;
};

const EMPTY_MANUAL_MAP: ManualMap = {
  score_parser: 'none',
  content: '',
  rating: '',
  store: '',
  city: '',
  review_time: '',
};

/** 接口未就绪时的下拉兜底值（都来自注册表 profile 的真实表头）。 */
const FALLBACK_HEADERS = ['文本内容', '推荐等级', '门店名称', '门店所在城市', '评价时间'];

const SCORE_PARSERS: { id: ScoreParserId; label: string }[] = [
  { id: 'none', label: '不解析评分' },
  { id: 'float_0_5', label: '数值评分（0-5）' },
  { id: 'star_cn_1_5', label: '中文星级（如 5星）' },
];

const CONTENT_KEYS = ['content', 'text', 'review', '文本内容', '评价内容', '评价'];
const RATING_KEYS = ['rating', 'score', '评分', '推荐等级', '星级'];

/** 预览单元格：只认正文/评分两类语义键，其他原表列一律不上页面。 */
function previewCell(row: Record<string, unknown>, keys: string[]): string {
  for (const key of keys) {
    const value = row[key];
    if (typeof value === 'string') return value;
    if (typeof value === 'number') return String(value);
  }
  return '';
}

function metadataColumnMap(job: OtaReviewImportJobView | undefined): OtaReviewImportColumnMap | null {
  const raw = job?.metadata_json?.column_map;
  if (!raw || typeof raw !== 'object') return null;
  return raw as OtaReviewImportColumnMap;
}

export default function OtaReviewImportDialog({ open, onClose, onImported }: OtaReviewImportDialogProps) {
  const [file, setFile] = useState<File | null>(null);
  const [response, setResponse] = useState<OtaReviewImportCreateResponse | null>(null);
  const [error, setError] = useState('');
  const [uploading, setUploading] = useState(false);
  const [progress, setProgress] = useState(0);
  const [parsing, setParsing] = useState(false);

  const [manualMode, setManualMode] = useState(false);
  const [manualMap, setManualMap] = useState<ManualMap>(EMPTY_MANUAL_MAP);
  const [headerOptions, setHeaderOptions] = useState<string[]>(FALLBACK_HEADERS);

  const aliveRef = useRef(true);

  useEffect(() => {
    aliveRef.current = true;
    return () => {
      aliveRef.current = false;
    };
  }, []);

  // 关闭后清空，下次打开不残留上一次的文件与识别结果。
  useEffect(() => {
    if (open) return;
    setFile(null);
    setResponse(null);
    setError('');
    setUploading(false);
    setProgress(0);
    setParsing(false);
    setManualMode(false);
    setManualMap(EMPTY_MANUAL_MAP);
    setHeaderOptions(FALLBACK_HEADERS);
  }, [open]);

  const loadProfiles = useCallback(async () => {
    try {
      const payload = await fetchOtaReviewImportProfiles();
      if (!aliveRef.current) return;
      const profiles: OtaReviewProfileView[] = Array.isArray(payload.profiles) ? payload.profiles : [];
      const headers = new Set<string>(FALLBACK_HEADERS);
      for (const profile of profiles) {
        for (const header of profile.required_headers ?? []) headers.add(header);
        for (const header of profile.optional_headers ?? []) headers.add(header);
        for (const field of Object.values(profile.semantic_fields ?? {})) {
          for (const header of field.headers ?? []) headers.add(header);
        }
      }
      setHeaderOptions(Array.from(headers));
    } catch {
      // 下拉数据源不可用时仍保留兜底表头，手工映射不会因此不可用。
    }
  }, []);

  const doImport = useCallback(
    async (target: File, columnMap?: OtaReviewImportColumnMap) => {
      setUploading(true);
      setParsing(false);
      setProgress(0);
      setError('');
      setResponse(null);
      try {
        const payload = await importOtaReviewExcel(target, columnMap, (percent, stage) => {
          if (!aliveRef.current) return;
          setProgress(percent);
          setParsing(stage === 'parsing');
        });
        if (!aliveRef.current) return;
        setResponse(payload);
        setManualMode(false);
      } catch (caught: unknown) {
        if (!aliveRef.current) return;
        const code = otaReviewErrorCode(caught);
        if (
          code === OTA_IMPORT_ERROR_CODES.IMPORT_PROFILE_NOT_MATCHED ||
          code === OTA_IMPORT_ERROR_CODES.IMPORT_COLUMN_MAP_INVALID
        ) {
          setManualMode(true);
          void loadProfiles();
        }
        setError(otaReviewErrorMessage(caught, '导入失败，请稍后重试'));
      } finally {
        if (aliveRef.current) setUploading(false);
      }
    },
    [loadProfiles],
  );

  const handleFile = useCallback(
    (candidate: File) => {
      if (!candidate.name.toLowerCase().endsWith('.xlsx')) {
        setError('仅支持 .xlsx 文件');
        return;
      }
      if (candidate.size > OTA_IMPORT_MAX_BYTES) {
        setError('文件不能超过 20MB');
        return;
      }
      setFile(candidate);
      void doImport(candidate);
    },
    [doImport],
  );

  const profileName = useMemo(() => {
    const name = response?.profile?.name;
    if (typeof name === 'string' && name) return name;
    const metadataName = response?.job?.metadata_json?.profile_name;
    return typeof metadataName === 'string' && metadataName ? metadataName : '未识别';
  }, [response]);

  const keyColumns = useMemo(() => {
    const mapped = metadataColumnMap(response?.job);
    const fields = response?.profile?.semantic_fields ?? {};
    return {
      content: mapped?.content || fields.content?.headers?.[0] || '—',
      rating: mapped?.rating || fields.rating?.headers?.[0] || '—',
    };
  }, [response]);

  const previewRows = useMemo(() => (response?.preview ?? []).slice(0, 5), [response]);

  function retryWithManualMap() {
    if (!file || !manualMap.content) {
      setError('请选择正文列');
      return;
    }
    const columnMap: OtaReviewImportColumnMap = {
      score_parser: manualMap.score_parser,
      content: manualMap.content,
      rating: manualMap.rating || undefined,
      store: manualMap.store || undefined,
      city: manualMap.city || undefined,
      review_time: manualMap.review_time || undefined,
      reply: [],
    };
    void doImport(file, columnMap);
  }

  function confirmImport() {
    if (!response?.job) return;
    onImported?.(response.job);
    onClose();
  }

  return (
    <Dialog open={open} onOpenChange={(next) => { if (!next) onClose(); }}>
      <DialogContent className="max-w-[640px]">
        <DialogHeader>
          <DialogTitle>导入 Excel</DialogTitle>
          <DialogDescription>按表头识别格式，导入后可在「导入任务」查看进度。</DialogDescription>
        </DialogHeader>

        <div
          data-testid="ota-import-dropzone"
          onDragOver={(event) => event.preventDefault()}
          onDrop={(event) => {
            event.preventDefault();
            const dropped = event.dataTransfer.files?.[0];
            if (dropped) handleFile(dropped);
          }}
          className="flex flex-col items-center gap-[8px] rounded-[10px] border-[0.5px] border-dashed border-[#e6e4df] bg-[#f6f7f9] px-[16px] py-[20px] text-center"
        >
          <FileSpreadsheet className="size-[20px] text-[#6d6d72]" />
          <span className="text-[12px] text-[#4a4a4c]">拖拽文件到此处，或选择 .xlsx 文件</span>
          <label className="flex h-[28px] cursor-pointer items-center rounded-[8px] border-[0.5px] border-[#e6e4df] px-[10px] text-[11px] text-[#4a4a4c] hover:bg-[#f6f7f9]">
            选择 .xlsx 文件
            <input
              type="file"
              accept=".xlsx"
              aria-label="选择 .xlsx 文件"
              className="sr-only"
              onChange={(event) => {
                const chosen = event.target.files?.[0];
                if (chosen) handleFile(chosen);
              }}
            />
          </label>
          {file && <span className="text-[11px] text-[#6d6d72]">{file.name}</span>}
          {uploading && (
            <span className="flex items-center gap-[5px] text-[11px] text-[#6d6d72]">
              <LoaderCircle className="size-[12px] animate-spin" />
              {parsing ? '服务端解析中…' : `上传中 ${progress}%`}
            </span>
          )}
        </div>

        {error && (
          <div
            role="alert"
            className="flex items-start gap-[6px] rounded-[8px] border-[0.5px] border-[#f3d0d0] bg-[#fdf7f7] px-[10px] py-[6px] text-[11px] leading-[1.6] text-[#c0392b]"
          >
            <AlertTriangle className="mt-[1px] size-[13px] shrink-0" />
            <span className="min-w-0 flex-1">{error}</span>
          </div>
        )}

        {manualMode && (
          <div className="flex flex-col gap-[8px] rounded-[8px] border-[0.5px] border-[#f0d9a8] bg-[#fffaeb] px-[10px] py-[8px]">
            <div className="flex items-center gap-[6px] text-[11px] text-[#b45309]">
              <AlertTriangle className="size-[13px] shrink-0" />
              未识别到必需表头，可手工调整列映射
            </div>
            <div className="grid grid-cols-2 gap-[8px]">
              {([
                ['content', '正文列'],
                ['rating', '评分列'],
                ['store', '门店列'],
                ['city', '城市列'],
                ['review_time', '评价时间列'],
              ] as [keyof Omit<ManualMap, 'score_parser'>, string][]).map(([field, label]) => (
                <label key={field} className="flex flex-col gap-[4px] text-[11px] text-[#4a4a4c]">
                  {label}
                  <select
                    aria-label={label}
                    value={manualMap[field]}
                    onChange={(event) => setManualMap((current) => ({ ...current, [field]: event.target.value }))}
                    className="h-[28px] rounded-[8px] border-[0.5px] border-[#e6e4df] bg-white px-[6px] text-[11px]"
                  >
                    <option value="">不指定</option>
                    {headerOptions.map((header) => (
                      <option key={header} value={header}>{header}</option>
                    ))}
                  </select>
                </label>
              ))}
              <label className="flex flex-col gap-[4px] text-[11px] text-[#4a4a4c]">
                评分格式
                <select
                  aria-label="评分格式"
                  value={manualMap.score_parser}
                  onChange={(event) =>
                    setManualMap((current) => ({ ...current, score_parser: event.target.value as ScoreParserId }))
                  }
                  className="h-[28px] rounded-[8px] border-[0.5px] border-[#e6e4df] bg-white px-[6px] text-[11px]"
                >
                  {SCORE_PARSERS.map((parser) => (
                    <option key={parser.id} value={parser.id}>{parser.label}</option>
                  ))}
                </select>
              </label>
            </div>
            <button
              type="button"
              onClick={retryWithManualMap}
              disabled={uploading || !file}
              className="h-[28px] w-fit rounded-[8px] bg-[#18181a] px-[10px] text-[11px] text-white disabled:cursor-not-allowed disabled:opacity-40"
            >
              使用映射重试
            </button>
          </div>
        )}

        {response && (
          <div className="flex flex-col gap-[8px]">
            <div className="flex flex-wrap items-center gap-[8px] text-[11px] text-[#4a4a4c]">
              <span className="rounded-[4px] bg-[#f2f4f8] px-[6px] py-[1px] text-[10px] text-[#6b7280]">自动识别</span>
              <span data-testid="ota-import-profile" className="text-[12px] font-medium text-[#18181a]">{profileName}</span>
            </div>
            <div className="flex flex-wrap gap-[12px] text-[11px] text-[#6d6d72]">
              <span className="flex gap-[4px]">正文列：<span className="text-[#18181a]">{keyColumns.content}</span></span>
              <span className="flex gap-[4px]">评分列：<span className="text-[#18181a]">{keyColumns.rating}</span></span>
              <span className="flex gap-[4px]">行数：<span className="text-[#18181a]">{response.job?.total_rows ?? 0}</span></span>
            </div>
            {previewRows.length > 0 && (
              <div className="flex flex-col gap-[4px] rounded-[8px] border-[0.5px] border-[#eef0f5] px-[10px] py-[6px]">
                <span className="text-[11px] font-medium text-[#18181a]">前 5 行预览</span>
                {previewRows.map((row, index) => (
                  <div
                    key={index}
                    data-testid="ota-import-preview-row"
                    className="flex gap-[8px] text-[11px] leading-[1.5] text-[#4a4a4c]"
                  >
                    <span className="w-[18px] shrink-0 text-[#9a9a9f]">{index + 1}</span>
                    <span className="min-w-0 flex-1 truncate" title={previewCell(row, CONTENT_KEYS)}>
                      {previewCell(row, CONTENT_KEYS)}
                    </span>
                    <span className="shrink-0 text-[#9a9a9f]">{previewCell(row, RATING_KEYS)}</span>
                  </div>
                ))}
              </div>
            )}
            {(response.warnings ?? []).length > 0 && (
              <div className="flex flex-col gap-[2px] rounded-[8px] bg-[#fffaeb] px-[10px] py-[6px] text-[11px] leading-[1.6] text-[#b45309]">
                {response.warnings!.map((warning, index) => <span key={index}>{warning}</span>)}
              </div>
            )}
          </div>
        )}

        <DialogFooter>
          <button
            type="button"
            onClick={onClose}
            className="h-[30px] rounded-[8px] border-[0.5px] border-[#e6e4df] px-[12px] text-[11px] text-[#4a4a4c] hover:bg-[#f6f7f9]"
          >
            取消
          </button>
          <button
            type="button"
            onClick={confirmImport}
            disabled={!response?.job || uploading}
            className="h-[30px] rounded-[8px] bg-[#18181a] px-[12px] text-[11px] text-white hover:bg-[#303030] disabled:cursor-not-allowed disabled:opacity-40"
          >
            确认导入
          </button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
