import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { AlertTriangle, FileSpreadsheet, LoaderCircle } from 'lucide-react';

import {
  OTA_IMPORT_ERROR_CODES,
  OTA_IMPORT_MAX_BYTES,
  fetchOtaReviewImportProfiles,
  importOtaReviewExcel,
  otaReviewErrorCode,
  otaReviewErrorMessage,
  previewOtaReviewExcel,
  type OtaReviewImportColumnMap,
  type OtaReviewImportJobView,
  type OtaReviewImportPreviewResponse,
  type OtaReviewProfileView,
  type ScoreParserId,
} from '@/api/otaReview';
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui';

/**
 * Excel 导入弹窗（两阶段）。
 *
 * 第 1 阶段「预览」：选择文件只打 `:import:preview`，后端解析完当场返回 `profile` /
 * `column_map` / 行数统计，**不建单、不入队**。只有识别失败
 * （`IMPORT_PROFILE_NOT_MATCHED` / `IMPORT_COLUMN_MAP_INVALID`）才出现手工映射下拉。
 *
 * 第 2 阶段「建单」：用户点「确认导入」才打 `:import` 真正建单入队；手工映射过的话
 * 把当次 `column_map` 一并带上，避免后端二次识别出不同结果。
 *
 * 页面上**不铺原表的 13/20 列**，也**不渲染点评正文预览**：长点评会把弹窗撑破，
 * 且用户只需要数量级信息。原表字段与分析结果都在任务详情里按行查看。
 */
export type OtaReviewImportDialogProps = {
  open: boolean;
  onClose: () => void;
  /** 点「确认导入」建单成功后回调：工作台负责 toast + 切到任务 tab。 */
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

/**
 * 会打开手工映射入口的错误码。
 *
 * 前两个是常规口径；`IMPORT_EMPTY_SHEET` 必须一起挂上——它与「表头认出来了但零数据
 * 行」共用同一个码。手工映射路径下把「正文列」选错一次，后端会扫完整表（override
 * 存在时扫描窗不再是前 5 行）仍找不到那一列，返回的还是 EMPTY_SHEET，detail 为
 * 「整表未找到表头行：手工指定的正文列「…」在任何一行都没有出现」。只挂两个码时
 * 用户看到的是「文件没数据」且没有任何自救入口，实际是死路。
 * 真正空表（零数据行）也会命中这个码，此时手工映射同样无效，但至少给了用户改列
 * 再试的机会——所以引导语不能指认单一成因，见下面 `MANUAL_HINT_EMPTY_SHEET`。
 */
const MANUAL_MAP_TRIGGER_CODES: readonly string[] = [
  OTA_IMPORT_ERROR_CODES.IMPORT_PROFILE_NOT_MATCHED,
  OTA_IMPORT_ERROR_CODES.IMPORT_COLUMN_MAP_INVALID,
  OTA_IMPORT_ERROR_CODES.IMPORT_EMPTY_SHEET,
];

/**
 * 手工映射引导语。
 *
 * `IMPORT_EMPTY_SHEET` 在后端对应 4 种成因（同码不同 detail）：注册表无正文候选、
 * 前 5 行找不到表头行（正文列选错 / 表头行不在前 5 行 / 陌生渠道）、工作簿无可解析
 * 工作表、**以及表头定位成功但零数据行**。前三种要改列映射，最后一种改列永远修不好
 * （运营里筛选条件不匹配时导出的就是空表）。
 *
 * 因此这句只描述「结果」不指认「原因」：指认某一种成因（如「正文列可能选错」）
 * 会让零数据行那类用户反复调列映射。真正的成因由上方透出的后端 detail 区分，用户
 * 两句话对照即可定位；手工映射入口保留，需要改列的用户照样能自救。
 *
 * **不要把这句升级成「覆写后端 detail」**：那 4 句里信息密度最高的正是 #2 的
 * 「未在前 5 行找到表头行」和 #4 的「Excel 中没有有效数据行」，它们本身就是后端
 * 已经算出来的诊断结论；覆写等于丢掉事实、换成人写的猜测。分工是「引导语给方向、
 * detail 给事实」。
 */
const MANUAL_HINT_HEADER = '未识别到必需表头，可手工调整列映射';
const MANUAL_HINT_EMPTY_SHEET = '未能定位表头，或表中没有数据行；可手工指定各列后重试';


export default function OtaReviewImportDialog({ open, onClose, onImported }: OtaReviewImportDialogProps) {
  const [file, setFile] = useState<File | null>(null);
  /** 第 1 阶段的解析结果（没有 job，只是预览）。 */
  const [preview, setPreview] = useState<OtaReviewImportPreviewResponse | null>(null);
  /** 第 2 阶段：正在建单。与 `uploading` 分开，文案与按钮禁用都要区分。 */
  const [creating, setCreating] = useState(false);
  /** 手工映射过的话记住它，点「确认导入」时原样带给建单接口。 */
  const [lastColumnMap, setLastColumnMap] = useState<OtaReviewImportColumnMap | null>(null);
  const [error, setError] = useState('');
  const [uploading, setUploading] = useState(false);
  const [progress, setProgress] = useState(0);
  const [parsing, setParsing] = useState(false);

  const [manualMode, setManualMode] = useState(false);
  /** 进入手工映射的触发码：只用于挑引导语文案（EMPTY_SHEET 的成因不同）。 */
  const [manualCode, setManualCode] = useState<string>('');
  const [manualMap, setManualMap] = useState<ManualMap>(EMPTY_MANUAL_MAP);
  const [headerOptions, setHeaderOptions] = useState<string[]>(FALLBACK_HEADERS);

  const aliveRef = useRef(true);

  useEffect(() => {
    aliveRef.current = true;
    return () => {
      aliveRef.current = false;
    };
  }, []);

  // 关闭后清空，下次打开不残留上一次的文件、识别结果与建单状态。
  useEffect(() => {
    if (open) return;
    setFile(null);
    setPreview(null);
    setCreating(false);
    setLastColumnMap(null);
    setError('');
    setUploading(false);
    setProgress(0);
    setParsing(false);
    setManualMode(false);
    setManualCode('');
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

  /**
   * 第 1 阶段：只预览，**绝不建单**。
   *
   * 手动映射重试也走这里（`columnMap` 有值时既是「预览」也是后续建单要用的映射）。
   */
  const doPreview = useCallback(
    async (target: File, columnMap?: OtaReviewImportColumnMap) => {
      setUploading(true);
      setParsing(false);
      setProgress(0);
      setError('');
      setPreview(null);
      try {
        const payload = await previewOtaReviewExcel(target, columnMap, (percent, stage) => {
          if (!aliveRef.current) return;
          setProgress(percent);
          setParsing(stage === 'parsing');
        });
        if (!aliveRef.current) return;
        setPreview(payload);
        setManualMode(false);
      } catch (caught: unknown) {
        if (!aliveRef.current) return;
        const code = otaReviewErrorCode(caught);
        if (code && MANUAL_MAP_TRIGGER_CODES.includes(code)) {
          setManualCode(code);
          setManualMode(true);
          void loadProfiles();
        }
        setError(otaReviewErrorMessage(caught, '预览失败，请稍后重试'));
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
      // 换文件即重置手工映射，避免把上一个文件的列映射带到这个文件。
      setLastColumnMap(null);
      void doPreview(candidate);
    },
    [doPreview],
  );

  const profileName = useMemo(() => {
    const name = preview?.profile?.name;
    return typeof name === 'string' && name ? name : '未识别';
  }, [preview]);

  const keyColumns = useMemo(() => {
    const mapped = preview?.column_map ?? null;
    const fields = preview?.profile?.semantic_fields ?? {};
    return {
      content: mapped?.content || fields.content?.headers?.[0] || '—',
      rating: mapped?.rating || fields.rating?.headers?.[0] || '—',
    };
  }, [preview]);

  /**
   * 预览的数字统计（**不做正文预览**）。
   *
   * 早先这里渲染前 5 行正文，长点评会把弹窗撑破——`truncate` 依赖父容器有确定
   * 宽度，弹窗宽度由内容撑开时它失效。用户明确要求「不要文字预览，只给数字
   * 统计」，因此只保留可量化指标：解析出的行数、跳过的空行数、告警条数。
   */
  const importStats = useMemo(() => {
    if (!preview) return [];
    const skipped = Number(preview.skipped_rows ?? 0);
    const rows = Number(preview.total_rows ?? 0);
    const warnings = (preview.warnings ?? []).length;
    return [
      { label: '解析行数', value: rows },
      { label: '跳过空行', value: skipped },
      { label: '告警', value: warnings },
    ];
  }, [preview]);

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
    setLastColumnMap(columnMap);
    void doPreview(file, columnMap);
  }

  /**
   * 第 2 阶段：确认导入才建单入队。
   *
   * 失败时**保持弹窗打开**（用户还能改映射重试或取消），成功才 `onClose()`。
   */
  const confirmImport = useCallback(async () => {
    if (!preview || !file) return;
    setCreating(true);
    setError('');
    try {
      const payload = await importOtaReviewExcel(file, lastColumnMap ?? undefined);
      if (!aliveRef.current) return;
      if (payload.job) onImported?.(payload.job);
      onClose();
    } catch (caught: unknown) {
      if (!aliveRef.current) return;
      setError(otaReviewErrorMessage(caught, '创建任务失败，请稍后重试'));
    } finally {
      if (aliveRef.current) setCreating(false);
    }
  }, [preview, file, lastColumnMap, onImported, onClose]);

  const busy = creating || uploading;

  return (
    <Dialog open={open} onOpenChange={(next) => { if (!next) onClose(); }}>
      <DialogContent className="max-w-[640px]">
        <DialogHeader>
          <DialogTitle>导入 Excel</DialogTitle>
          <DialogDescription>按表头识别格式；确认导入后才创建任务，可在「任务列表」查看进度。</DialogDescription>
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
          {busy && (
            <span className="flex items-center gap-[5px] text-[11px] text-[#6d6d72]">
              <LoaderCircle className="size-[12px] animate-spin" />
              {creating ? '创建任务中…' : parsing ? '服务端解析中…' : `上传中 ${progress}%`}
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
              {manualCode === OTA_IMPORT_ERROR_CODES.IMPORT_EMPTY_SHEET ? MANUAL_HINT_EMPTY_SHEET : MANUAL_HINT_HEADER}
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
              disabled={busy || !file}
              className="h-[28px] w-fit rounded-[8px] bg-[#18181a] px-[10px] text-[11px] text-white disabled:cursor-not-allowed disabled:opacity-40"
            >
              使用映射重试
            </button>
          </div>
        )}

        {preview && (
          <div className="flex flex-col gap-[8px]">
            <div className="flex flex-wrap items-center gap-[8px] text-[11px] text-[#4a4a4c]">
              <span className="rounded-[4px] bg-[#f2f4f8] px-[6px] py-[1px] text-[10px] text-[#6b7280]">自动识别</span>
              <span data-testid="ota-import-profile" className="text-[12px] font-medium text-[#18181a]">{profileName}</span>
            </div>
            <div className="flex flex-wrap gap-[12px] text-[11px] text-[#6d6d72]">
              <span className="flex gap-[4px]">正文列：<span className="text-[#18181a]">{keyColumns.content}</span></span>
              <span className="flex gap-[4px]">评分列：<span className="text-[#18181a]">{keyColumns.rating}</span></span>
            </div>
            <div className="flex gap-[8px]" data-testid="ota-import-stats">
              {importStats.map((stat) => (
                <div
                  key={stat.label}
                  className="flex flex-1 flex-col gap-[2px] rounded-[8px] border-[0.5px] border-[#eef0f5] bg-[#fafbfc] px-[10px] py-[6px]"
                >
                  <span className="text-[10px] text-[#9a9a9f]">{stat.label}</span>
                  <span className="text-[14px] font-medium leading-[1.2] text-[#18181a]">{stat.value}</span>
                </div>
              ))}
            </div>
            {(preview.warnings ?? []).length > 0 && (
              <div className="flex flex-col gap-[2px] rounded-[8px] bg-[#fffaeb] px-[10px] py-[6px] text-[11px] leading-[1.6] text-[#b45309]">
                {preview.warnings!.map((warning, index) => <span key={index}>{warning}</span>)}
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
            onClick={() => { void confirmImport(); }}
            disabled={!preview || uploading || creating}
            className="h-[30px] rounded-[8px] bg-[#18181a] px-[12px] text-[11px] text-white hover:bg-[#303030] disabled:cursor-not-allowed disabled:opacity-40"
          >
            {creating ? '创建任务中…' : '确认导入'}
          </button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
