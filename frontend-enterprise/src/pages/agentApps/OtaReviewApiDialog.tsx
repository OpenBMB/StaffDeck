import { Check, Code2, Copy, KeyRound } from 'lucide-react';
import { useEffect, useMemo, useState } from 'react';

import {
  OTA_REVIEW_FALLBACK_DOCS_PATH,
  OTA_REVIEW_FALLBACK_PATH,
  OTA_REVIEW_FALLBACK_SCOPE,
  OTA_REVIEW_MAX_BATCH,
  OTA_REVIEW_MAX_CHARS,
  OTA_REVIEW_MAX_TAGS,
  fetchOtaReviewApiAccess,
  type OtaReviewApiAccess,
} from '@/api/otaReview';
import { Button, Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle, notify } from '@/components/ui';
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs';
import { copyTextToClipboard } from '@/lib/clipboard';

import { buildOtaReviewApiSamples, otaReviewRequestBodyPreview } from './otaReviewApiSamples';

type SampleLanguage = 'curl' | 'python' | 'node';

const LANGUAGES: { id: SampleLanguage; label: string }[] = [
  { id: 'curl', label: 'cURL' },
  { id: 'python', label: 'Python' },
  { id: 'node', label: 'Node.js' },
];

/** 错误码表：与后端 `OtaReviewError` 的真实取值一一对应，文案讲清「谁该去改什么」。 */
const ERROR_ROWS: { status: string; code: string; meaning: string }[] = [
  { status: '400', code: 'INVALID_REQUEST', meaning: 'reviews 为空 / 超上限 / max_tags 越界 / text 非字符串，detail 指出字段与下标' },
  { status: '401', code: 'UNAUTHORIZED', meaning: '没有带 key，或 key 无效、已过期' },
  { status: '403', code: 'INSUFFICIENT_SCOPE', meaning: 'key 缺少 ota-review:run 权限，去「API 密钥」补 scope' },
  { status: '409', code: 'CATALOG_NOT_READY', meaning: '标签库未加载或校验失败，联系平台维护者执行转换脚本' },
  { status: '503', code: 'FEATURE_MODEL_NOT_CONFIGURED', meaning: '该功能未配置模型或被停用，联系平台维护者补配置' },
  { status: '502', code: 'MODEL_UPSTREAM_ERROR', meaning: '上游模型报错，可重试；持续失败看模型配置' },
  { status: '504', code: 'MODEL_TIMEOUT', meaning: '上游模型超时，减小批量或稍后重试' },
  { status: '502', code: 'OTA_REVIEW_FAILED', meaning: '全部条目分析失败（逐条 error 里也有说明）' },
];

/**
 * 字段说明表：字段名与后端 schema 同源。
 *
 * 用函数而非常量，是因为 `max_tags` 的上限取自 `:api-access`（服务端配置只能收紧），
 * 写死会把「服务端已收敛到 4 个」说成 6 个。
 */
function buildFieldRows(maxLabels: number): { name: string; type: string; required: string; note: string }[] {
  return [
    { name: 'reviews', type: 'array', required: '是', note: `1..${OTA_REVIEW_MAX_BATCH} 条` },
    { name: 'reviews[].id', type: 'string', required: '否', note: '可省略（回填为 idx-N）；给了原样回传，用于对齐' },
    {
      name: 'reviews[].text',
      type: 'string',
      required: '是',
      note: `非空；超 ${OTA_REVIEW_MAX_CHARS} 字截断并标 truncated`,
    },
    { name: 'reviews[].channel', type: 'string', required: '否', note: '渠道标识，原样回显，不参与判定' },
    { name: 'reviews[].store_id', type: 'string', required: '否', note: '门店标识，原样回显，不参与判定' },
    { name: 'max_tags', type: 'int', required: '否', note: `1..${maxLabels}，默认 ${maxLabels}` },
  ];
}

/**
 * OTA 渠道评价分析的「API 接入」弹窗。
 *
 * 与 `OcrApiDialog` 同一套结构：接入信息条（值全部取自 `:api-access`）→ 端点 →
 * 三种语言示例 → 字段说明 → 错误码。差别只有两点：
 *
 * 1. 请求体是 JSON（不是 multipart），**示例必须是 2 条批量** —— 让用户第一次就知道支持批量。
 * 2. 请求体只有上面这几个字段：不接受模型选择，也不接受 `catalog_version`
 *    （两者都由服务端决定，不在接入契约里）。
 *
 * 接口未就绪时全部退回占位值，弹窗照样能开，不白屏。
 */
export default function OtaReviewApiDialog({ open, onClose }: { open: boolean; onClose: () => void }) {
  const [access, setAccess] = useState<OtaReviewApiAccess | null>(null);
  const [accessFailed, setAccessFailed] = useState(false);
  const [language, setLanguage] = useState<SampleLanguage>('curl');
  const [copied, setCopied] = useState<SampleLanguage | null>(null);

  useEffect(() => {
    if (!open || access || accessFailed) return;
    let active = true;
    fetchOtaReviewApiAccess()
      .then((value) => {
        if (active) setAccess(value);
      })
      .catch(() => {
        if (active) setAccessFailed(true);
      });
    return () => {
      active = false;
    };
  }, [open, access, accessFailed]);

  useEffect(() => {
    if (open) setCopied(null);
  }, [open]);

  const baseUrl = (access?.public_base_url?.trim() || (typeof window === 'undefined' ? '' : window.location.origin))
    .replace(/\/+$/, '');
  const endpointUrl = `${baseUrl}${access?.endpoint_path || OTA_REVIEW_FALLBACK_PATH}`;
  const docsUrl = `${baseUrl}${access?.docs_path || OTA_REVIEW_FALLBACK_DOCS_PATH}`;
  const requiredScope = access?.required_scope || OTA_REVIEW_FALLBACK_SCOPE;
  const maxBatch = access?.max_batch ?? OTA_REVIEW_MAX_BATCH;
  const maxChars = access?.max_chars ?? OTA_REVIEW_MAX_CHARS;
  const maxLabels = access?.max_labels ?? OTA_REVIEW_MAX_TAGS;

  const fieldRows = useMemo(() => buildFieldRows(maxLabels), [maxLabels]);
  const samples = useMemo(() => buildOtaReviewApiSamples(endpointUrl), [endpointUrl]);
  const requestPreview = useMemo(() => otaReviewRequestBodyPreview(), []);
  const code = samples[language];

  async function copySample() {
    try {
      await copyTextToClipboard(code);
      setCopied(language);
      notify.success('已复制调用示例');
    } catch {
      setCopied(null);
      notify.error('复制失败，请手动选中代码复制');
    }
  }

  return (
    <Dialog open={open} onOpenChange={(next) => { if (!next) onClose(); }}>
      <DialogContent
        aria-describedby="ota-review-api-description"
        className="flex max-h-[calc(100dvh-3rem)] w-[calc(100%-2rem)] flex-col gap-0 overflow-hidden rounded-[18px] border-0 bg-[#f2f1ee] p-0 shadow-[0_28px_80px_rgba(24,31,46,0.20)] sm:max-w-[840px]"
      >
        <DialogHeader className="border-b border-[#ecebe7] bg-white px-[26px] py-[22px]">
          <div className="flex items-center gap-[12px]">
            <span className="grid size-[38px] place-items-center rounded-[12px] bg-[#18181a] text-white">
              <Code2 className="size-[18px]" />
            </span>
            <div>
              <DialogTitle className="text-[16px] font-semibold text-[#18181a]">API 接入 · OTA 渠道评价分析</DialogTitle>
              <DialogDescription id="ota-review-api-description" className="mt-[5px] text-[12px] text-[#6d6d72]">
                用账号 API 密钥直接调用同一个打标服务，单次最多 {maxBatch} 条，无需自己配模型。
              </DialogDescription>
            </div>
          </div>
        </DialogHeader>

        <div className="min-h-0 flex-1 space-y-[18px] overflow-y-auto px-[26px] py-[22px]">
          {access && access.warnings.length > 0 && (
            <section className="rounded-[12px] border border-[#f0d9a8] bg-[#fffaeb] px-[14px] py-[10px] text-[11px] leading-[18px] text-[#b45309]">
              <div className="font-semibold">配置侧有 {access.warnings.length} 条告警</div>
              <ul className="mt-[4px] grid gap-[2px]">
                {access.warnings.map((warning, index) => (
                  <li key={index}>{warning}</li>
                ))}
              </ul>
            </section>
          )}

          <section className="rounded-[16px] border border-[#cfe7dc] bg-[#eef8f3] p-[18px]">
            <div className="flex items-center gap-[8px] text-[13px] font-semibold text-[#18181a]">
              <KeyRound className="size-[15px] text-[#207451]" />
              第一步 · 拿到账号 API 全量密钥
            </div>
            <ol className="mt-[10px] grid gap-[6px] text-[12px] leading-[19px] text-[#3d3d3f]">
              <li>1. 点击右上角头像，选择「API 全量密钥」。</li>
              <li>2. 创建密钥并复制明文（仅显示一次，页面关掉就看不到）。</li>
              <li>
                3. 账号级密钥默认已包含{' '}
                <code className="rounded-[4px] bg-white/70 px-[4px] font-mono text-[11px]">{requiredScope}</code>{' '}
                权限，无需额外授权。
              </li>
            </ol>
            <p className="mt-[10px] text-[11px] leading-[17px] text-[#7f897f]">
              密钥等同于你的账号身份，不要写进前端代码或提交到仓库；泄露后到同一个入口吊销即可。
              员工级密钥（数字员工运行时密钥）不包含这个权限，只能用账号级全量密钥调用。
            </p>
          </section>

          <section className="rounded-[16px] border-[0.5px] border-[#e6e4df] bg-white p-[18px]">
            <div className="text-[13px] font-semibold text-[#18181a]">第二步 · 调用端点</div>
            <div className="mt-[10px] flex flex-wrap items-center gap-[8px]">
              <span className="rounded-[6px] bg-[#18181a] px-[8px] py-[3px] font-mono text-[10px] font-semibold text-white">
                POST
              </span>
              <code className="min-w-0 flex-1 truncate rounded-[8px] bg-[#f4f5f8] px-[10px] py-[6px] font-mono text-[11.5px] text-[#18181a]">
                {endpointUrl}
              </code>
            </div>
            <dl className="mt-[12px] grid gap-[8px] text-[12px] sm:grid-cols-[84px_minmax(0,1fr)]">
              <dt className="text-[#6d6d72]">请求头</dt>
              <dd>
                <code className="font-mono text-[11.5px] text-[#3d3d3f]">Authorization: Bearer sd_live_…</code>
              </dd>
              <dt className="text-[#6d6d72]">内容类型</dt>
              <dd>
                <code className="font-mono text-[11.5px] text-[#3d3d3f]">application/json</code>
              </dd>
              <dt className="text-[#6d6d72]">所需权限</dt>
              <dd>
                <code className="font-mono text-[11.5px] text-[#3d3d3f]">{requiredScope}</code>
              </dd>
              <dt className="text-[#6d6d72]">批量上限</dt>
              <dd className="text-[#3d3d3f]">
                {maxBatch} 条 / 次，单条 {maxChars} 字（超出部分截断，结果标 truncated）
              </dd>
              <dt className="text-[#6d6d72]">标签库版本</dt>
              <dd className="text-[#3d3d3f]">{access?.catalog_version || '—'}</dd>
              <dt className="text-[#6d6d72]">生效模型</dt>
              <dd className="text-[#3d3d3f]">
                {access?.model || access?.model_id || '—'}
                <span className="ml-[6px] text-[11px] text-[#9a9a9f]">（服务端按功能统一配置，不随请求传入）</span>
              </dd>
              <dt className="text-[#6d6d72]">接口文档</dt>
              <dd className="truncate">
                <code className="font-mono text-[11.5px] text-[#3d3d3f]">{docsUrl}</code>
              </dd>
              <dt className="text-[#6d6d72]">标签库</dt>
              <dd className="text-[#3d3d3f]">
                想先对齐口径可以 <code className="font-mono text-[11.5px]">GET</code>{' '}
                <code className="font-mono text-[11.5px]">{endpointUrl}/catalog</code> 拿全量标签树。
              </dd>
            </dl>
            <div className="mt-[12px]">
              <div className="text-[11px] text-[#6d6d72]">请求体（2 条批量）</div>
              <pre className="mt-[6px] overflow-auto rounded-[10px] bg-[#f4f5f8] p-[10px] font-mono text-[11px] leading-[17px] text-[#3d3d3f]">
                {requestPreview}
              </pre>
            </div>
          </section>

          <section className="rounded-[16px] border-[0.5px] border-[#e6e4df] bg-white p-[18px]">
            <div className="flex flex-wrap items-center justify-between gap-[10px]">
              <span className="text-[13px] font-semibold text-[#18181a]">第三步 · 复制示例代码（2 条批量）</span>
              <div className="flex items-center gap-[6px]">
                <Button
                  type="button"
                  onClick={() => void copySample()}
                  className="h-[26px] gap-[5px] rounded-[8px] bg-[#1d2027] px-[10px] text-[11px] text-white hover:bg-[#2b2f38]"
                >
                  {copied === language ? <Check className="size-[12px]" /> : <Copy className="size-[12px]" />}
                  {copied === language ? '已复制' : '复制'}
                </Button>
              </div>
            </div>

            <Tabs value={language} onValueChange={(value) => setLanguage(value as SampleLanguage)} className="mt-[12px] gap-0">
              <TabsList variant="line" className="h-auto w-full justify-start gap-[4px] rounded-none p-0">
                {LANGUAGES.map((item) => (
                  <TabsTrigger
                    key={item.id}
                    value={item.id}
                    className="h-[28px] flex-none rounded-[8px] px-[12px] text-[12px] data-active:bg-[#f4f5f8] data-active:text-[#18181a]"
                  >
                    {item.label}
                  </TabsTrigger>
                ))}
              </TabsList>

              {LANGUAGES.map((item) => (
                <TabsContent key={item.id} value={item.id} className="mt-[10px]">
                  <pre
                    data-testid={`ota-review-api-sample-${item.id}`}
                    className="max-h-[340px] overflow-auto rounded-[14px] bg-[#1d2027] p-[14px] font-mono text-[11.5px] leading-[18px] text-[#e7ebf3]"
                  >
                    {samples[item.id]}
                  </pre>
                </TabsContent>
              ))}
            </Tabs>
          </section>

          <section className="rounded-[16px] border-[0.5px] border-[#e6e4df] bg-white p-[18px]">
            <div className="text-[13px] font-semibold text-[#18181a]">字段说明</div>
            <div className="mt-[10px] overflow-x-auto">
              <table className="w-full min-w-[520px] border-collapse text-left text-[11.5px] leading-[18px] text-[#3d3d3f]">
                <thead>
                  <tr className="text-[#6d6d72]">
                    <th className="border-b border-[#eef0f5] py-[6px] pr-[10px] font-medium">字段</th>
                    <th className="border-b border-[#eef0f5] py-[6px] pr-[10px] font-medium">类型</th>
                    <th className="border-b border-[#eef0f5] py-[6px] pr-[10px] font-medium">必填</th>
                    <th className="border-b border-[#eef0f5] py-[6px] font-medium">说明</th>
                  </tr>
                </thead>
                <tbody>
                  {fieldRows.map((row) => (
                    <tr key={row.name}>
                      <td className="border-b border-[#f6f7f9] py-[6px] pr-[10px]">
                        <code className="font-mono text-[11px] text-[#18181a]">{row.name}</code>
                      </td>
                      <td className="border-b border-[#f6f7f9] py-[6px] pr-[10px] font-mono text-[11px] text-[#6d6d72]">
                        {row.type}
                      </td>
                      <td className="border-b border-[#f6f7f9] py-[6px] pr-[10px]">{row.required}</td>
                      <td className="border-b border-[#f6f7f9] py-[6px]">{row.note}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            <p className="mt-[10px] text-[11px] leading-[17px] text-[#6d6d72]">
              回包按 <code className="font-mono text-[11px]">results[]</code> 逐条给出：极性是
              「正向 / 负向 / 中性」三个字面量，标签是「维度 - 分类 - 明细」三级结构；
              单条失败写在 <code className="font-mono text-[11px]">error</code> 里、极性为
              null，其余条目照常返回（HTTP 仍 200）。
            </p>
          </section>

          <section className="rounded-[16px] border-[0.5px] border-[#e6e4df] bg-white p-[18px]">
            <div className="text-[13px] font-semibold text-[#18181a]">错误码</div>
            <div className="mt-[10px] overflow-x-auto">
              <table className="w-full min-w-[520px] border-collapse text-left text-[11.5px] leading-[18px] text-[#3d3d3f]">
                <thead>
                  <tr className="text-[#6d6d72]">
                    <th className="border-b border-[#eef0f5] py-[6px] pr-[10px] font-medium">状态</th>
                    <th className="border-b border-[#eef0f5] py-[6px] pr-[10px] font-medium">code</th>
                    <th className="border-b border-[#eef0f5] py-[6px] font-medium">说明</th>
                  </tr>
                </thead>
                <tbody>
                  {ERROR_ROWS.map((row) => (
                    <tr key={row.status}>
                      <td className="border-b border-[#f6f7f9] py-[6px] pr-[10px] font-mono text-[11px] text-[#18181a]">
                        {row.status}
                      </td>
                      <td className="border-b border-[#f6f7f9] py-[6px] pr-[10px] font-mono text-[11px] text-[#6d6d72]">
                        {row.code}
                      </td>
                      <td className="border-b border-[#f6f7f9] py-[6px]">{row.meaning}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </section>
        </div>
      </DialogContent>
    </Dialog>
  );
}