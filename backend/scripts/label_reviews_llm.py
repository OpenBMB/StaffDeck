"""用 LLM 给点评打「标签 + 整条极性」，结果写回 Excel 末尾两列。

## 极性规则（业务方 2026-12-04 明确口径）

整条评价只有一个结论，不是每个标签各带方向：
  负面  只要包含任何批评、吐槽、抱怨、投诉、诉求 → 负面（混合评价也判负面）
  正面  完全没有负面内容，且明确表达满意、夸赞、认可、推荐、复购意愿
  中性  既无夸赞也无吐槽：客观陈述、信息说明、单纯提问

## 标签规则

中性时标签列留空（业务方要求，不写「暂无」）。
标签名本身已编码方向（「上菜慢」就是负面），所以负面评价里不该出现正向标签。

> 与实现对齐（2026-12 修订，两处历史缺陷已修）：
> * **D-1 方向过滤**：从模型返回的标签过完「detail 精确命中 + 去重」后，再按极性
>   丢掉反方向的标签——判负向就丢正向标签、判正向就丢负向标签。**丢标签不丢极性**。
> * **D-2 已移除**：原先那句「模型判中性但给了标签 → 改判正向」已删。它会把标签库
>   覆盖不到的客观陈述（「餐厅在二楼，晚上七点营业」）错误抬成正向。现在中性就是
>   中性，标签清空，极性不做任何基于「有没有标签」的翻转。
>
> 口径以生产链路 `app/ota_review/tagger.py`（`TAGGER_VERSION` 见该文件）为准；
> 本脚本只用于离线批量对比，不参与线上判定，改 prompt 或后处理任一步须同步升版本。

## 为什么极性交给 LLM 而不是 Laya

Laya 用 noul 做「是否含负面」的判定，实测（J 列星级作基准，163 条）：
换个措辞结果就从 4/11 跳到 10/11，措辞敏感性极高；单个假设最多召回 10/11。
LLM 直接读语义，「无需排队」「没有优势」这类否定式吐槽也能判对。

## 关键参数：必须关思考

`thinking: disabled`。不关时 2000 个 completion token 全花在 reasoning 上，
正文是空串（finish_reason=length, reasoning_tokens=2000, text_tokens=0），
表现为「模型什么都没说」而不是报错——这个坑排查了多次才定位到。

用法：
    cd backend
    .venv/bin/python scripts/label_reviews_llm.py                # 默认读桌面抖音点评表
    .venv/bin/python scripts/label_reviews_llm.py --inplace      # 原地改写
    .venv/bin/python scripts/label_reviews_llm.py --model auto/balanced

产出：
    <output>.xlsx         原表 + 末尾两列「标签」「正负向」
    <output>.jsonl        逐行明细（含模型原始输出、极性理由、耗时）
    <output>.cache.json   文本级缓存，key 含 TAGGER_VERSION + 标签库指纹
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from copy import copy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from openpyxl import load_workbook
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter
from sqlalchemy import create_engine, text

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import get_settings
from app.security.encryption import decrypt_secret

#: backend/ 根目录：`--tags` 传相对路径时以此为基准，而不是当前工作目录
#: （脚本常被 `cd backend && .venv/bin/python scripts/xxx.py` 以外的方式调用）。
BACKEND_ROOT = Path(__file__).resolve().parent.parent

#: 改提示词或判定逻辑时必须 +1，否则缓存会把旧结果原样喂回来
TAGGER_VERSION = "llm-v4-polarity-decoupled"

DEFAULT_MODEL_NAME = "flash"
#: 运行时标签库产物（由 scripts/build_review_tag_catalog.py 从 Excel 生成，随代码提交）。
#: 脚本只读这份 JSON，不读 xlsx。
DEFAULT_TAGS = "config/ota_tag_catalog.v1203.json"

#: 无实际内容、直接判中性的占位符
SKIP_TEXTS = {"-", "——", "无", "无内容", "此用户未填写评价内容", "该用户未填写评价", "暂无评价"}

POLARITY_POS = "正向"
POLARITY_NEG = "负向"
POLARITY_NEU = "中性"

SYSTEM_PROMPT = """你是餐饮点评标注员。任务分两步：先判定整条评价的极性，再从固定清单里选标签。只能从清单选标签，不得自创。

第一步 极性（三选一，整条评价只给一个结论）：
- 负面：只要包含任何批评、吐槽、抱怨、投诉、诉求赔偿或整改，就是负面。混合评价（既有表扬又有吐槽）也判负面。
  例：菜有点凉、上菜太慢、服务员态度差、地面不干净、不值这个价、劝退、避雷。
- 正面：完全没有负面内容，且明确表达满意、夸赞、认可、推荐、复购意愿，或主动表扬店员/菜品/设施、表达感谢。
  例：味道很好、服务员很热情、环境干净、性价比高、下次还来。
- 中性：既没有夸赞也没有吐槽。仅客观陈述事实、信息说明、单纯提问，不带主观好恶。
  例：点了套餐、餐厅在二楼、晚上七点营业、请问有包厢吗。

注意隐藏的负面也要判负面：反问、讽刺、对比贬低，以及「不用排队」「没有优势」「不再是以前那样」这类否定式表达。

第二步 标签（仅在极性为正面或负面时给）：
1. 只标注原文明确提到的方面；同义表述归到清单里最贴近的标签。例如「种类多」→ 菜品种类丰富，「鲜活」→ 食材新鲜，「量足」→ 份量足，「热情」→ 服务态度好。
2. 标签名本身已带方向，必须与极性一致：判负面只能用负面标签（上菜慢、口味欠佳…），判正面只能用正面标签。
3. 一条最多 6 个，按原文着墨多少排序，不要为凑数勉强标注。
4. 「整体满意 / 整体失望」只在原文有笼统总评（推荐、还会再来、很失望、劝退）时才标。
5. 中性时 tags 必须是空数组。
6. 极性与标签相互独立：第一步的极性只看原文的褒贬事实，不要因为「挑不出合适的标签」就改判中性。
   标签库覆盖不到的方面（订座、停车、消费券、宴会厅、催菜、活动设施等）也要照常给出正确极性，
   此时 tags 留空即可，绝不能因为没标签而把明显的好评判成中性、或把明显的差评放过去。

只输出 JSON，不要解释、不要 markdown 代码块：
{"polarity":"负面","reason":"一句话说明依据","tags":[{"dimension":"维度名","category":"分类名","detail":"明细名"}]}"""

_WS_RE = re.compile(r"[ \t\u3000]+")


@dataclass
class Label:
    dimension: str
    category: str
    detail: str
    polarity: str


@dataclass
class RowResult:
    row: int
    text: str
    polarity: str = POLARITY_NEU
    reason: str = ""
    labels: list[Label] = field(default_factory=list)
    elapsed_ms: float = 0.0
    error: str | None = None
    raw: str = ""

    @property
    def tags_text(self) -> str | None:
        """中性留空（业务方要求），不写「暂无」。"""
        if self.error:
            return f"打标失败：{self.error}"
        if self.polarity == POLARITY_NEU or not self.labels:
            return None
        return "；".join(f"{item.category}/{item.detail}" for item in self.labels)

    @property
    def polarity_text(self) -> str:
        return "未知" if self.error else self.polarity


# ---------------------------------------------------------------- 标签库


def resolve_default_path(raw: str) -> Path:
    """把 `--tags` 的取值解析成绝对路径：`~` 展开；相对路径按 backend/ 根解析。"""
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = BACKEND_ROOT / path
    return path


def load_catalog(path: Path) -> tuple[dict[str, dict[str, str]], str]:
    """返回 {明细: {dimension, category, polarity}} 与「维度|分类|明细|方向」清单。"""
    raw = json.loads(path.read_text(encoding="utf-8"))
    dims = raw["dimensions"] if isinstance(raw, dict) else raw
    index: dict[str, dict[str, str]] = {}
    lines: list[str] = []
    for dim in dims:
        for cat in dim["categories"]:
            for item in cat["details"]:
                index[item["detail"]] = {
                    "dimension": dim["dimension"],
                    "category": cat["category"],
                    "polarity": item["polarity"],
                }
                lines.append(
                    f"{dim['dimension']}|{cat['category']}|{item['detail']}|{item['polarity']}"
                )
    return index, "\n".join(lines)


# ---------------------------------------------------------------- 模型


def resolve_model(engine: Any, name: str) -> tuple[str, str, str]:
    with engine.connect() as conn:
        row = conn.execute(
            text(
                "select base_url, model, api_key_encrypted from model_configs "
                "where name = :name and enabled = true limit 1"
            ),
            {"name": name},
        ).fetchone()
    if row is None:
        raise SystemExit(f"model_configs 里找不到启用中的 name='{name}'")
    return row[0], row[1], decrypt_secret(row[2])


def _parse_json(content: str) -> dict[str, Any] | None:
    """容错解析：容忍 ``` 包裹、前后废话、截断导致的括号不闭合。"""
    raw = (content or "").strip()
    if not raw:
        return None
    if raw.startswith("```"):
        parts = raw.split("```")
        raw = parts[1] if len(parts) > 1 else raw
        if raw.lstrip().lower().startswith("json"):
            raw = raw.lstrip()[4:]
    start, end = raw.find("{"), raw.rfind("}")
    if start >= 0 and end > start:
        raw = raw[start : end + 1]
    for attempt in (raw, raw + "]}", raw + "}]}"):
        try:
            parsed = json.loads(attempt)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            continue
    return None


def call_llm(
    client: httpx.Client,
    base_url: str,
    model: str,
    key: str,
    catalog: str,
    text_value: str,
) -> tuple[dict[str, Any], float]:
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": f"标签清单（维度|分类|明细|方向）：\n{catalog}\n\n点评原文：\n{text_value}",
            },
        ],
        "temperature": 0,
        "max_tokens": 2000,
        # 必须关思考：开着时 token 全花在 reasoning 上，正文是空串
        "thinking": {"type": "disabled"},
        "response_format": {"type": "json_object"},
    }
    headers = {"Authorization": f"Bearer {key}"}
    url = f"{base_url.rstrip('/')}/chat/completions"
    started = time.perf_counter()
    response = client.post(url, json=payload, headers=headers)
    elapsed = (time.perf_counter() - started) * 1000
    if response.status_code >= 400:
        # 网关不支持 response_format / thinking 时退化重试一次
        payload.pop("response_format", None)
        payload.pop("thinking", None)
        started = time.perf_counter()
        response = client.post(url, json=payload, headers=headers)
        elapsed = (time.perf_counter() - started) * 1000
    response.raise_for_status()
    choice = response.json()["choices"][0]
    content = choice["message"].get("content") or ""
    if not content.strip() and choice.get("finish_reason") == "length":
        raise RuntimeError("输出被 max_tokens 截断且正文为空（思考模式未关闭？）")
    data = _parse_json(content)
    if data is None:
        raise RuntimeError(f"输出不是合法 JSON：{content[:120]}")
    return data, elapsed


def normalize_polarity(value: Any) -> str:
    raw = str(value or "").strip()
    if raw in (POLARITY_NEG, "负面", "negative", "负"):
        return POLARITY_NEG
    if raw in (POLARITY_POS, "正面", "positive", "正"):
        return POLARITY_POS
    return POLARITY_NEU


# ---------------------------------------------------------------- Excel


def normalize(text_value: str) -> str:
    return _WS_RE.sub(" ", (text_value or "").replace("\r", " ").strip())


def find_text_column(ws: Any, header: str) -> int:
    for col in range(1, ws.max_column + 1):
        value = ws.cell(row=1, column=col).value
        if isinstance(value, str) and value.strip() == header:
            return col
    raise SystemExit(f"表头里找不到「{header}」列：{[c.value for c in ws[1]]}")


def last_header_column(ws: Any) -> int:
    last = 1
    for col in range(1, ws.max_column + 1):
        if ws.cell(row=1, column=col).value not in (None, ""):
            last = col
    return last


def write_back(
    src: Path, dst: Path, sheet: str, text_column: str, results: dict[int, RowResult]
) -> tuple[int, int]:
    workbook = load_workbook(src)
    ws = workbook[sheet] if sheet and sheet in workbook.sheetnames else workbook.worksheets[0]
    text_col = find_text_column(ws, text_column)
    anchor = last_header_column(ws)
    tag_col, polarity_col = anchor + 1, anchor + 2

    template = ws.cell(row=1, column=anchor)
    for col, title in ((tag_col, "标签"), (polarity_col, "正负向")):
        cell = ws.cell(row=1, column=col, value=title)
        cell._style = copy(template._style)
    ws.column_dimensions[get_column_letter(tag_col)].width = 46
    ws.column_dimensions[get_column_letter(polarity_col)].width = 12

    for row, result in results.items():
        tag_cell = ws.cell(row=row, column=tag_col, value=result.tags_text)
        pol_cell = ws.cell(row=row, column=polarity_col, value=result.polarity_text)
        source = ws.cell(row=row, column=text_col)
        tag_cell.alignment = copy(source.alignment)
        pol_cell.alignment = copy(source.alignment)
        if result.error:
            tag_cell.font = Font(color="C00000")

    dst.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(dst)
    return tag_col, polarity_col


# ---------------------------------------------------------------- 主流程


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="用 LLM 给点评打标签 + 整条极性，写回 Excel 末尾两列。",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--input", default="~/Desktop/抖音点评导出.xlsx")
    parser.add_argument("--output", default="", help="默认 <input>_LLM打标.xlsx")
    parser.add_argument("--inplace", action="store_true")
    parser.add_argument("--sheet", default="门店评价-1")
    parser.add_argument("--text-column", default="文本内容")
    parser.add_argument("--tags", default=DEFAULT_TAGS)
    parser.add_argument("--model", default=DEFAULT_MODEL_NAME)
    parser.add_argument("--concurrency", type=int, default=6)
    parser.add_argument("--timeout", type=float, default=120.0)
    parser.add_argument("--retries", type=int, default=2)
    parser.add_argument("--max-labels", type=int, default=6)
    parser.add_argument("--max-chars", type=int, default=1500)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--no-cache", action="store_true")
    parser.add_argument("--quiet", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    src = Path(args.input).expanduser()
    tags_path = resolve_default_path(args.tags)
    if not src.exists():
        raise SystemExit(f"源文件不存在：{src}")
    if not tags_path.exists():
        raise SystemExit(f"标签库不存在：{tags_path}")

    index, catalog = load_catalog(tags_path)

    workbook = load_workbook(src, read_only=True)
    sheet = args.sheet if args.sheet in workbook.sheetnames else workbook.sheetnames[0]
    ws = workbook[sheet]
    text_col = find_text_column(ws, args.text_column)
    rows: list[tuple[int, str]] = []
    for idx, values in enumerate(
        ws.iter_rows(min_row=2, min_col=text_col, max_col=text_col, values_only=True), start=2
    ):
        raw = values[0] if values else None
        rows.append((idx, normalize(str(raw)) if raw is not None else ""))
    workbook.close()
    if args.limit:
        rows = rows[: args.limit]

    engine = create_engine(get_settings().database_url, connect_args={"connect_timeout": 8})
    base_url, model, key = resolve_model(engine, args.model)
    if not args.quiet:
        print(
            f"源表 {src.name} / sheet「{sheet}」：{len(rows)} 行；模型 {model}；"
            f"标签 {len(index)} 条"
        )

    output = (
        Path(args.output).expanduser()
        if args.output
        else src.with_name(f"{src.stem}_LLM打标{src.suffix}")
    )
    if args.inplace:
        output = src
    cache_path = output.with_name(f"{output.stem}.cache.json")
    log_path = output.with_name(f"{output.stem}.jsonl")

    cache: dict[str, Any] = {}
    if cache_path.exists() and not args.no_cache:
        try:
            cache = json.loads(cache_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            cache = {}

    fingerprint = hashlib.sha1(tags_path.read_bytes()).hexdigest()[:8]

    def cache_key(text_value: str) -> str:
        digest = hashlib.sha1(text_value.encode("utf-8")).hexdigest()[:16]
        return f"{TAGGER_VERSION}:{fingerprint}:{model}:{digest}"

    results: dict[int, RowResult] = {}
    pending: list[tuple[int, str]] = []
    for row, text_value in rows:
        if not text_value or text_value in SKIP_TEXTS:
            results[row] = RowResult(
                row=row, text=text_value, polarity=POLARITY_NEU, reason="空文本"
            )
            continue
        cached = cache.get(cache_key(text_value[: args.max_chars]))
        if cached and not args.no_cache:
            results[row] = RowResult(
                row=row,
                text=text_value,
                polarity=cached.get("polarity", POLARITY_NEU),
                reason=cached.get("reason", ""),
                labels=[Label(**item) for item in cached.get("labels", [])],
            )
            continue
        pending.append((row, text_value[: args.max_chars]))

    if not args.quiet:
        print(f"缓存命中 {len(results)} 行，需调用 {len(pending)} 行")

    started = time.perf_counter()
    done = 0

    with (
        httpx.Client(timeout=args.timeout) as client,
        ThreadPoolExecutor(max_workers=args.concurrency) as pool,
    ):
        futures = {
            pool.submit(call_llm, client, base_url, model, key, catalog, text_value): (
                row,
                text_value,
            )
            for row, text_value in pending
        }

        for future in as_completed(futures):
            row, text_value = futures[future]
            result = RowResult(row=row, text=text_value)
            for attempt in range(args.retries + 1):
                try:
                    data, elapsed = future.result()
                    result.elapsed_ms = round(elapsed, 1)
                    result.raw = json.dumps(data, ensure_ascii=False)
                    result.polarity = normalize_polarity(data.get("polarity"))
                    result.reason = str(data.get("reason") or "")[:200]
                    tags = data.get("tags")
                    kept: list[Label] = []
                    seen: set[str] = set()
                    for tag in tags if isinstance(tags, list) else []:
                        if not isinstance(tag, dict):
                            continue
                        detail = str(tag.get("detail") or "").strip()
                        meta = index.get(detail)
                        if meta is None or detail in seen:
                            continue
                        seen.add(detail)
                        kept.append(
                            Label(
                                dimension=meta["dimension"],
                                category=meta["category"],
                                detail=detail,
                                polarity=meta["polarity"],
                            )
                        )
                    result.labels = kept[: args.max_labels]
                    # D-1：方向过滤（丢标签不丢极性）。标签名自带方向，判负向就该
                    # 只留负向标签，否则下游按标签聚合时方向会算反。
                    if result.polarity == POLARITY_NEG:
                        result.labels = [
                            item for item in result.labels if item.polarity != POLARITY_POS
                        ]
                    elif result.polarity == POLARITY_POS:
                        result.labels = [
                            item for item in result.labels if item.polarity != POLARITY_NEG
                        ]
                    # 负向优先收紧：业务口径是「只要包含负面评价就判负向」，所以出现
                    # 任一负向标签就必须是负向——混合评价（表扬里夹一句吐槽）也算。
                    if any(item.polarity == POLARITY_NEG for item in result.labels):
                        result.polarity = POLARITY_NEG
                    # D-2 已移除：这里曾有「判中性却给了标签 → 改判正向」，会把标签库
                    # 覆盖不到的客观陈述错误抬成正向。中性就是中性，标签直接清空。
                    if result.polarity == POLARITY_NEU:
                        result.labels = []
                    break
                except Exception as exc:  # noqa: BLE001
                    if attempt >= args.retries:
                        result.error = f"{type(exc).__name__}: {str(exc)[:150]}"
                    else:
                        time.sleep(0.8 * (attempt + 1))
            results[row] = result
            if not result.error:
                cache[cache_key(text_value)] = {
                    "polarity": result.polarity,
                    "reason": result.reason,
                    "labels": [item.__dict__ for item in result.labels],
                }
            done += 1
            if not args.quiet and (done % 25 == 0 or done == len(pending)):
                print(f"  进度 {done}/{len(pending)}")

    wall = time.perf_counter() - started
    if not args.no_cache:
        cache_path.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")

    with log_path.open("w", encoding="utf-8") as handle:
        for row in sorted(results):
            result = results[row]
            handle.write(
                json.dumps(
                    {
                        "row": row,
                        "text": result.text,
                        "polarity": result.polarity_text,
                        "reason": result.reason,
                        "tags": result.tags_text,
                        "labels": [item.__dict__ for item in result.labels],
                        "elapsed_ms": result.elapsed_ms,
                        "error": result.error,
                        "raw": result.raw,
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )

    tag_col, polarity_col = write_back(src, output, sheet, args.text_column, results)

    ok = [r for r in results.values() if not r.error]
    failed = [r for r in results.values() if r.error]
    counts: dict[str, int] = {}
    for result in ok:
        counts[result.polarity_text] = counts.get(result.polarity_text, 0) + 1
    label_total = sum(len(r.labels) for r in ok)
    judged = counts.get(POLARITY_POS, 0) + counts.get(POLARITY_NEG, 0)

    print()
    print(f"完成：{len(results)} 行，耗时 {wall:.1f}s（并发 {args.concurrency}）")
    print("  极性 " + " / ".join(f"{k} {v}" for k, v in sorted(counts.items())))
    print(f"  标签 {label_total} 条，平均每条正负评价 {label_total / max(judged, 1):.2f} 条")
    print(f"  中性 {counts.get(POLARITY_NEU, 0)} 行（标签列留空）；失败 {len(failed)} 行")
    print(
        f"  写入 {output} 的 {get_column_letter(tag_col)} / {get_column_letter(polarity_col)} 列；"
        f"明细 {log_path.name}"
    )
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
