"""用 Laya 决策头给点评打「标签 + 整条极性」，结果写回 Excel 末尾两列。

## 极性规则（业务方 2026-12-04 明确口径）

整条评价只有一个结论：负面 / 正面 / 中性。
  负面  只要包含任何批评、吐槽、抱怨、投诉、诉求 → 负面（混合评价也判负面）
  正面  完全没有负面内容，且明确表达满意、夸赞、认可、推荐、复购意愿
  中性  既无夸赞也无吐槽：客观陈述、信息说明、单纯提问（标签列留空）

## 结构

极性判定（新增，Laya 侧最薄弱的一环，需多措辞组合）
  P1  「这条评价提到了餐厅的缺点、问题或不好的地方。」   ← 主假设
  P2  「这条评价有负面评价。」                          ← 兜底
  取两者最大值 >= 0.55 判负面。实测（J 列星级基准，163 条）：
    单用 P1    低星召回 10/11，5星误判 1/150
    P1 或 P2   低星召回 10/11，5星误判 0/150
  换措辞影响极大：把主假设换成「包含批评、吐槽、抱怨或不满」低星只召回 4/11。
  这是 Laya 的固有缺陷——它做话题相似度，不做细腻的语义判断。

标签抽取（沿用之前三层）
  L1  维度门控 7 个 noul
  L2  分类门控 命中维度下的分类各一个 noul
  L3  明细定稿 命中分类下 2~6 条明细的 choice（带拒绝项）

## 四道确定性护栏（优先级：确定性 > 探针 > Laya）

  词汇前置过滤 LEXICAL_GATES   摆盘/服务响应/氛围 必须有对应词根才问
  明细词汇守卫 DETAIL_KEYWORDS 「菜系正宗」缺 正宗/地道 就丢弃，回退同向兄弟明细
  否定正则 NEGATION_RULES      「无需排队」→ 等位时间短；「不值」→ 性价比低
  负向标签升级                 出现任一负向标签即整条判负向（业务口径）

接口：StaffDeck 开放 API `POST {base}/api/v1/decisions/predict`，
账号级密钥 `sd_live_*`（scope `decisions:run`）。

用法：
    cd backend
    .venv/bin/python scripts/label_reviews.py
    .venv/bin/python scripts/label_reviews.py --dry-run
    .venv/bin/python scripts/label_reviews.py --inplace
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor, as_completed
from copy import copy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from openpyxl import load_workbook
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter

DEFAULT_BASE_URL = os.environ.get("STAFFDECK_BASE_URL", "https://ai-staff.folidaymall.com")
#: 运行时标签库产物（由 scripts/build_review_tag_catalog.py 从 Excel 生成，随代码提交）。
#: 脚本只读这份 JSON，不读 xlsx。相对路径按 backend/ 根解析（见 resolve_tags_path）。
DEFAULT_TAGS = "config/ota_tag_catalog.v1203.json"
PREDICT_PATH = "/api/v1/decisions/predict"

#: backend/ 根目录：`--tags` 传相对路径时以此为基准，而不是当前工作目录。
BACKEND_ROOT = Path(__file__).resolve().parent.parent


def resolve_tags_path(raw: str) -> Path:
    """把 `--tags` 的取值解析成绝对路径：`~` 展开；相对路径按 backend/ 根解析。"""
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = BACKEND_ROOT / path
    return path

#: 打标逻辑的版本号。改判定规则时必须 +1，否则缓存会把旧结果原样喂回来。
TAGGER_VERSION = "laya-v9-heading"

#: 第二段里的拒绝出口
REJECT_LABEL = "不构成具体观点"

POLARITY_POS = "正向"
POLARITY_NEG = "负向"
POLARITY_NEU = "中性"

#: 无实际内容、直接判中性的占位符
SKIP_TEXTS = {"-", "——", "无", "无内容", "此用户未填写评价内容", "该用户未填写评价", "暂无评价"}

#: 极性判定的多措辞假设。取最大值再比阈值——单假设召回不足（见模块说明）。
POLARITY_GATES: dict[str, str] = {
    "negative_primary": "这条评价提到了餐厅的缺点、问题或不好的地方。",
    "negative_backup": "这条评价有负面评价。",
}

#: 正向极性的多措辞假设。实测在 5 星/低星上区分度很干净（中位 0.86 vs 0.075），
#: 取最大值 >= POSITIVE_GATE_THRESHOLD 即判正向。
#: 存在的意义：标签库覆盖不到的方面（订座、停车、消费券、宴会厅、催菜…）
#: 依然要能给出正确的正负判断——极性判定必须与「有没有命中标签」解耦。
POSITIVE_GATES: dict[str, str] = {
    "positive_primary": "这条评价表达了明确的满意、夸赞或推荐意愿。",
    "positive_praise": "这条评价在夸这家餐厅好。",
    "positive_worth": "这条评价让读者觉得这家餐厅值得去。",
    "positive_attitude": "这条评价对餐厅给出了正面评价。",
}

#: 正向 gate 阈值。0.50 时 5 星判正 144/150、低星零误判；
#: 再往上抬只是把短句好话推回中性，收益为负。
POSITIVE_GATE_THRESHOLD = 0.50

#: 维度门控假设。必须是「一句话能判真假」的具体命题，
#: 不能写成「是否评价了X维度」这种抽象问法——抽象问法会退化成主题相似度。
DIM_GATES = {
    "菜品与口味": "这条评价提到了菜品的口味、食材、份量、种类或摆盘。",
    "服务与运营": "这条评价提到了服务员、服务态度、上菜速度、补餐或排队等位。",
    "性价比与定价": "这条评价提到了价格、人均消费、门票或是否物有所值。",
    "卫生与安全": "这条评价提到了餐具、桌面或餐区的卫生状况、食品安全。",
    "亲子与儿童": "这条评价提到了儿童餐、儿童餐具或带孩子用餐。",
    "环境氛围": "这条评价提到了餐厅环境，如灯光、窗外景色、空间大小、人多、噪音、装修、温度或氛围。",
    "整体体验": "这条评价只给出总体结论（好或差、推荐或不推荐、还会不会再来），没有具体说明是菜品、服务、价格还是环境。",
}

#: 维度门控阈值的逐维度覆盖。亲子/整体在实测里持续误触发，单独抬高。
DIM_THRESHOLDS = {
    "亲子与儿童": 0.75,
    "整体体验": 0.65,
}

#: L2 分类门控假设。同样必须具体；抽象问法会退化为主题相似度。
CATEGORY_GATES = {
    "菜品种类": "这段评价提到了菜品或菜式的种类多、种类少，或菜系是否正宗。",
    "口味与口感": "这段评价提到了菜好不好吃、味道、口感。",
    "食材品质": "这段评价提到了食材的档次或用料好坏。",
    "食材新鲜度": "这段评价提到了食材是否新鲜、是否活鲜。",
    "份量": "这段评价提到了菜量多少、够不够吃。",
    "摆盘与视觉": "这段评价提到了摆盘、卖相或出品好不好看（只夸菜好吃、没提卖相的不算）。",
    "服务态度": "这段评价提到了服务员的态度，如热情、冷漠、不耐烦。",
    "服务专业度": "这段评价提到了服务是否专业、主动、规范，或处理问题是否得当（只笼统说服务好或差的不算）。",
    "服务响应与效率": "这段评价提到了上菜速度、补餐速度、点单结账或叫服务员的快慢（只笼统说服务好或差、没提速度的不算）。",
    "等位与入座": "这段评价提到了排队、等位、叫号或入座带位。",
    "价格水平": "这段评价提到了价格高低、人均消费或门票贵不贵。",
    "性价比综合": "这段评价提到了划不划算、值不值、物有所值。",
    "餐具与环境卫生": "这段评价提到了餐具、桌面、餐区卫生或食品安全。",
    "儿童餐食": "这段评价提到了儿童餐、儿童餐具或带孩子用餐。",
    "灯光照明": "这段评价提到了光线明暗或灯光。",
    "景观视野": "这段评价提到了窗外景色或视野。",
    "就餐空间": "这段评价提到了空间大小、座位宽窄或桌距。",
    "人流密度": "这段评价提到了店里人多不多、挤不挤。",
    "声环境": "这段评价提到了安静、嘈杂或噪音。",
    "装潢设计": "这段评价提到了装修风格、新旧程度或有没有格调。",
    "温度体感": "这段评价提到了空调冷热或室内温度。",
    "氛围调性": "这段评价提到了氛围感、情调或适合什么场合（只笼统说环境好或不好的不算）。",
    "环境整体": "这段评价只笼统说环境好不好，没有提到灯光、景色、空间、噪音、装修、温度这些具体方面。",
    "整体评价": "这段评价只给出总体结论，如满意或失望、推荐或不推荐、会不会再来。",
}

#: 兜底探针：只给「服务态度」留了补丁。它在实测里是唯一一个话题门控完全失效、
#: 且高频漏判的分类（「服务很热情」在话题式假设上只有 0.02，短断言是 0.97）。
#: 短断言的问题是正向偏置——任何褒义文本都会让「菜品种类很丰富。」虚高到 0.9，
#: 所以只把它当召回补丁（与话题门控取或），精度仍由第三段的拒绝项把关。
CATEGORY_PROBES: dict[str, tuple[str, str]] = {
    "服务态度": ("服务态度很好。", "服务态度很差。"),
}

#: 探针单独成立的门槛（话题门控不成立时才看它）
PROBE_ALONE_THRESHOLD = 0.7

#: 确定性词汇前置过滤：这三个分类会被泛化褒义灌满，但它们有明确词根可锚定。
LEXICAL_GATES: dict[str, tuple[str, ...]] = {
    "摆盘与视觉": ("摆盘", "卖相", "出品", "颜值", "装盘", "造型", "摆得"),
    "服务响应与效率": (
        "上菜",
        "补餐",
        "加菜",
        "补货",
        "催",
        "结账",
        "买单",
        "叫服务",
        "响应",
        "出餐",
        "等菜",
    ),
    "氛围调性": ("氛围", "情调", "气氛", "仪式感", "浪漫"),
}

#: 明细级的词汇守卫：这两个明细会被正向偏置硬塞给不相关文本。
DETAIL_KEYWORDS: dict[str, tuple[str, ...]] = {
    "菜品种类丰富": ("种类", "品种", "丰富", "多样", "齐全", "可选", "选择", "菜式"),
    "菜系正宗": ("正宗", "地道", "本地", "风味", "传统"),
    "服务专业": ("专业", "主动", "周到", "规范", "靠谱", "细心", "耐心介绍"),
}

#: 否定句的确定性纠正。NLI 头对中文否定最不敏感。
NEGATION_RULES: tuple[tuple[str, str, str, str], ...] = (
    (
        r"(无需|不用|不必|不需)[^。；;，,]{0,6}(排队|等位|等候)",
        "服务与运营",
        "等位时间短",
        "等位与入座",
    ),
    (r"(不值|不划算|没有优势|没啥优势|没优势)", "性价比与定价", "性价比低", "性价比综合"),
    (r"价位[^。；;，,]{0,10}(没有优势|没优势|不占优势)", "性价比与定价", "价格偏高", "价格水平"),
    (
        r"(种类|品种|品类|菜式)[^。；;，,]{0,8}(少|不多|单一|有限)",
        "菜品与口味",
        "菜品种类单一",
        "菜品种类",
    ),
)

#: L2 分类门控阈值的逐分类覆盖。这两个分类在实测里误触发最多。
CATEGORY_THRESHOLDS = {
    "服务响应与效率": 0.7,
    "氛围调性": 0.65,
}

#: L2 判定口径
DETAIL_HINTS = {
    "菜品种类丰富": "正面：菜式数量多、可选的菜品品类多（只夸好吃或地道不算）",
    "菜品种类单一": "负面：菜式少、种类单一、没什么可选",
    "菜系正宗": "正面：味道地道、符合该菜系的正宗做法（只说种类多不算）",
    "菜系不正宗": "负面：不地道、不正宗、像改良版",
    "好吃美味": "正面：好吃、味道好、出品惊艳",
    "口味欠佳": "负面：难吃、味道差、太咸太淡",
    "食材高品质": "正面：食材高档、用料讲究",
    "食材品质差": "负面：食材廉价、用料差、合成肉",
    "食材新鲜": "正面：新鲜、活鲜、海鲜鲜活",
    "食材不新鲜": "负面：不新鲜、有异味、变质",
    "份量足": "正面：量足、给得多、吃得饱",
    "份量小": "负面：量少、不够吃、份量太小",
    "摆盘精致": "正面：摆盘好看、出品精致、颜值高",
    "摆盘粗糙": "负面：摆盘随意、卖相差",
    "服务态度好": "正面：礼貌、热情、耐心（只说服务好而没提具体环节也算这条）",
    "服务态度差": "负面：冷漠、不耐烦、爱搭不理（只说服务差而没提具体环节也算这条）",
    "服务专业": "正面：专业、主动、规范、处理问题到位",
    "服务不专业": "负面：不专业、业务不熟、处理不当",
    "上菜快": "正面：上菜快、出品速度快",
    "上菜慢": "负面：上菜慢、等很久、催了才上",
    "补餐速度快": "正面：补餐快、加菜及时、补货勤",
    "补餐速度慢": "负面：补餐慢、菜空了不补",
    "服务效率快": "正面：点单结账快、叫得应、需求响应快",
    "服务效率慢": "负面：叫不到人、结账排队、响应拖沓",
    "等位时间短": "正面：不用排队、等位快",
    "等位时间长": "负面：排队久、等了很久才入座",
    "价格实惠": "正面：便宜、价格不高、人均低",
    "价格偏高": "负面：贵、价格高、人均高",
    "性价比高": "正面：划算、物有所值、值这个价",
    "性价比低": "负面：不划算、不值、性价比低",
    "餐具洁净": "正面：餐具干净、桌面整洁、卫生放心",
    "餐具不洁": "负面：餐具脏、有油污水渍、卫生差",
    "儿童餐丰富": "正面：儿童餐选择多、有儿童餐具、亲子友好",
    "儿童餐少": "负面：儿童餐少、没有儿童餐、孩子没得吃",
    "光线明亮": "正面：光线好、明亮",
    "光线昏暗": "负面：昏暗、灯光太暗",
    "景观视野佳": "正面：景色好、江景海景、视野开阔",
    "景观视野差": "负面：没景色、视野被遮挡",
    "就餐空间大": "正面：空间大、宽敞、桌距宽",
    "就餐空间小": "负面：空间小、拥挤、座位窄",
    "人流适中": "正面：人不算多、不拥挤",
    "人流密集": "负面：人很多、爆满、拥挤",
    "环境安静": "正面：安静、不吵",
    "环境嘈杂": "负面：嘈杂、吵、闹",
    "装修有格调": "正面：装修好看、有设计感、有格调",
    "装修陈旧": "负面：装修旧、设施老化",
    "温度适宜": "正面：温度舒服、空调合适",
    "温度不适": "负面：太冷或太热、空调不行",
    "氛围感强": "正面：有氛围、有情调、适合约会聚会",
    "氛围感弱": "负面：没氛围、像食堂、不像宣传那样",
    "环境整体佳": "正面：只笼统说环境好，没落到具体方面",
    "环境整体差": "负面：只笼统说环境差，没落到具体方面",
    "整体满意": "正面：总体满意、推荐、还会再来",
    "整体失望": "负面：总体失望、不推荐、不会再来",
}

_WS_RE = re.compile(r"[ \t\u3000]+")

#: 负向明细的确定性词根。Laya 的明细级 choice 有强烈正向偏置，
#: 在纯好评文本上也会硬塞一条负向明细（实测 22/150 条 5 星评价被塞入「等位时间长」，
#: 「环境干净」被塞入「餐具不洁」）。判定为负向明细时必须满足其一：
#:   1) 极性 gate 已判定整条在吐槽（neg >= NEGATIVE_LEXICON_TRUST_SCORE）；
#:   2) 原文能查到该明细的负面词根。
#: 否定式（不用排队/没有怪味/不难吃）先剔除，避免「无需排队」再去匹配「排队」。
NEGATIVE_LEXICON: dict[str, tuple[str, ...]] = {
    "菜品种类单一": (
        "种类少",
        "品种少",
        "种类很少",
        "品种很少",
        "没什么可吃",
        "选择少",
        "就几种",
        "没什么选择",
    ),
    "菜系不正宗": ("不正宗", "不地道", "不像", "没有本地", "改良"),
    "口味欠佳": (
        "难吃",
        "不好吃",
        "一般般",
        "太咸",
        "太淡",
        "偏咸",
        "偏淡",
        "没味道",
        "口味差",
        "味道差",
    ),
    "食材品质差": ("品质差", "廉价", "合成", "不新鲜的高级", "质量差", "食材差"),
    "食材不新鲜": ("不新鲜", "不活", "死的", "死虾", "死蟹", "有异味", "变质", "臭", "发酸"),
    "份量小": ("量少", "份量少", "太少", "不够吃", "份量小", "量不大", "一点点"),
    "摆盘粗糙": ("摆盘随", "卖相差", "摆得乱"),
    "服务态度差": ("态度差", "态度不", "冷漠", "不耐烦", "爱搭不理", "态度一般", "服务差", "甩脸"),
    "服务不专业": ("不专业", "业务不熟", "不熟练", "不会处理"),
    "上菜慢": ("上菜慢", "等很久", "催了才", "出餐慢", "等菜"),
    "补餐速度慢": ("补餐慢", "不补", "空了不", "补得慢", "补货慢"),
    "服务效率慢": (
        "叫不动",
        "叫不到",
        "没人理",
        "没人管",
        "等结账",
        "结账慢",
        "响应慢",
        "拖沓",
        "服务效率",
    ),
    "等位时间长": ("排队", "等位", "等了很久", "等了半天", "等候"),
    "价格偏高": ("贵", "价格高", "人均高", "价格不便宜", "太贵"),
    "性价比低": ("不划算", "不值", "性价比低", "性价比不高", "不值这个价", "不值这价"),
    "餐具不洁": ("餐具脏", "餐具不", "油污", "水渍", "不干净", "卫生差", "脏"),
    "儿童餐少": ("儿童餐少", "没有儿童餐", "儿童餐不多"),
    "光线昏暗": ("昏暗", "灯光暗", "光线暗", "太暗"),
    "景观视野差": ("没景色", "没有景色", "遮挡", "看不到景"),
    "就餐空间小": ("空间小", "拥挤", "太挤", "座位窄", "桌距小", "地方小"),
    "人流密集": ("人很多", "人太多", "爆满", "人山人海", "排长队"),
    "环境嘈杂": ("嘈杂", "太吵", "很吵", "闹哄哄", "吵"),
    "装修陈旧": ("装修旧", "陈旧", "老化", "老旧", "掉漆"),
    "温度不适": ("太冷", "太热", "空调不", "闷热", "温度不"),
    "氛围感弱": ("没氛围", "没有氛围", "像食堂", "氛围差", "没什么氛围"),
    "环境整体差": ("环境差", "环境不好", "环境一般"),
    "整体失望": ("失望", "不推荐", "再也不来", "不会再来", "不值", "一般", "劝退", "踩雷", "避雷"),
}

#: 上面的词根先剔除否定式：这些模式命中时不参与负向词根匹配。
NEGATION_STRIP_PATTERNS: tuple[str, ...] = (
    r"(?:无需|不用|不必|不需|没有|没|不)[^。；;，,！!？?]{0,4}(?:排队|等位|等候)",
    r"(?:没有|没|毫无|无)[^。；;，,！!？?]{0,3}(?:怪味|异味|异味感)",
    r"(?:不|不算|并不|没有)[^。；;，,！!？?]{0,2}(?:太?贵|太?吵|太?挤|拥挤)",
    r"(?:不|不算)[^。；;，,！!？?]{0,2}(?:难吃|一般)",
)

#: 低于这个负向 gate 分数时，负向明细必须能在原文找到词根才保留。
NEGATIVE_LEXICON_TRUST_SCORE = 0.50

#: 结构化评价的分段小标题特征：行首最多 12 个非冒号字符 + 中/英文冒号。
_SECTION_HEAD_RE = re.compile(r"(?m)^[^\n：:]{0,12}?[：:]")

#: 只有出现这些词的分段标题才剥（避免误剥正常句子里的冒号）。
SECTION_HEADING_WORDS: tuple[str, ...] = (
    "口味",
    "环境",
    "服务",
    "性价比",
    "排队",
    "等位",
    "停车",
    "分量",
    "份量",
    "位置",
    "氛围",
    "价格",
    "卫生",
    "推荐",
    "整体",
    "菜品",
    "食材",
    "甜品",
    "饮料",
    "酒水",
    "交通",
    "设施",
    "体验",
    "人均",
)

#: 无词根可查的负向明细（语义太泛，词表容易误伤），只信任 gate 结论。
NEGATIVE_NO_LEXICON: frozenset[str] = frozenset()

#: 总体结论的确定性兜底。极短评价（「他家不错」「很不错呀」「值得一来」）里，
#: 维度 gate 常常一个都点不亮，三层都没机会跑，整行会空掉。
#: 这里的短语足够强，命中即视为「整体满意」；只在无任何标签且非负向时启用。
OVERALL_PRAISE_PATTERNS: tuple[str, ...] = (
    "值得一来",
    "下次还来",
    "还会再来",
    "还会来",
    "再来",
    "十分推荐",
    "强烈推荐",
    "推荐来",
    "很不错",
    "非常不错",
    "挺不错",
    "不错",
    "很好",
    "很棒",
    "满意",
    "夯到爆",
    "超赞",
    "值得",
)

#: 兜底命中前必须没有这些转折/限定词，避免把「不错但很贵」判成总体满意。
OVERALL_PRAISE_BLOCKERS: tuple[str, ...] = ("但是", "但", "不过", "可惜", "只有", "唯一")

#: 极性兜底的确定性正向词根。noul 在极短句上分数会塌（「催菜响应很快。」0.065、
#: 「停车不收费，很划算。」0.176），而这几行明显是好评。命中即判正向，标签留空——
#: 只有在既无标签、又未被 gate 判负/判正时才启用。
#: 注意：这里的词根都已排除「不值得」「不错但…」这类否定式（见 NEGATION_STRIP_PATTERNS）。
POSITIVE_CUES: tuple[str, ...] = (
    "很划算",
    "划算",
    "实惠",
    "性价比高",
    "很方便",
    "方便",
    "很快",
    "及时",
    "新鲜",
    "丰富",
    "好吃",
    "美味",
    "不错",
    "很好",
    "干净",
    "整洁",
    "热情",
    "周到",
    "专业",
    "充足",
    "宽敞",
    "明亮",
    "舒服",
    "舒适",
    "满意",
    "推荐",
    "值得",
    "喜欢",
    "超赞",
    "很棒",
    "便宜",
    "不贵",
    "超值",
)


class FatalError(RuntimeError):
    """鉴权失败或上游不可用——继续跑只会把每行都刷成失败，直接中止。"""


@dataclass
class Label:
    dimension: str
    category: str
    detail: str
    polarity: str
    dim_prob: float = 0.0
    detail_prob: float = 0.0
    cat_prob: float = 0.0


@dataclass
class RowResult:
    row: int
    text: str
    polarity: str = POLARITY_NEU
    labels: list[Label] = field(default_factory=list)
    gate_answers: dict[str, Any] = field(default_factory=dict)
    stage1: dict[str, Any] = field(default_factory=dict)
    stage2: dict[str, Any] = field(default_factory=dict)
    stage3: dict[str, Any] = field(default_factory=dict)
    elapsed_ms: float = 0.0
    error: str | None = None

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


def load_taglib(path: Path) -> list[dict[str, Any]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    dims = raw.get("dimensions") if isinstance(raw, dict) else raw
    if not isinstance(dims, list) or not dims:
        raise SystemExit(f"标签库结构不对，期望 dimensions[]：{path}")
    return dims


def build_polarity_questions() -> dict[str, dict[str, Any]]:
    questions = {
        key: {"type": "noul", "instructions": value} for key, value in POLARITY_GATES.items()
    }
    questions.update(
        {key: {"type": "noul", "instructions": value} for key, value in POSITIVE_GATES.items()}
    )
    return questions


def build_stage1_questions(dims: Iterable[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """维度门控 + 高频分类的兜底探针，合并成一次请求。"""
    questions = {
        f"dim::{dim['dimension']}": {
            "type": "noul",
            "instructions": DIM_GATES.get(
                dim["dimension"], f"这条评价提到了「{dim['dimension']}」相关的内容。"
            ),
        }
        for dim in dims
    }
    for category, (positive, negative) in CATEGORY_PROBES.items():
        questions[f"probe+::{category}"] = {"type": "noul", "instructions": positive}
        questions[f"probe-::{category}"] = {"type": "noul", "instructions": negative}
    return questions


def build_stage2_questions(hit_dims: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """命中的维度下，每个分类一个 noul：这一句是否在评价这个分类。"""
    questions: dict[str, dict[str, Any]] = {}
    for dim in hit_dims:
        for cat in dim["categories"]:
            questions[f"cat::{dim['dimension']}::{cat['category']}"] = {
                "type": "noul",
                "instructions": CATEGORY_GATES.get(
                    cat["category"], f"这段评价提到了「{cat['category']}」相关内容。"
                ),
            }
    return questions


def build_stage3_questions(hit_cats: list[tuple[dict[str, Any], dict[str, Any]]]) -> dict:
    """命中的分类各一问，选项只有该分类下 2~6 条明细 + 拒绝项。"""
    questions: dict[str, dict[str, Any]] = {}
    for dim, cat in hit_cats:
        criteria = {
            item["detail"]: DETAIL_HINTS.get(
                item["detail"],
                f"{'正面' if item['polarity'] == '正向' else '负面'}：{item['detail']}",
            )
            for item in cat["details"]
        }
        criteria[REJECT_LABEL] = "只是顺口提到该话题，或说得太空泛，不构成一条可归类的评价"
        questions[f"pick::{dim['dimension']}::{cat['category']}"] = {
            "type": "choice",
            "instructions": (
                f"这段评价是在称赞、还是在抱怨「{cat['category']}」？"
                f"先在正面与负面之间定方向，再在该方向里挑最接近的一条——"
                f"称赞绝不能落到负面那条，抱怨也不能落到正面那条。"
                f"若同时涉及多个方面，选原文着墨最多的那条；"
                f"若只是顺口提到、没有具体褒贬，选「{REJECT_LABEL}」。"
            ),
            "criteria": criteria,
        }
    return questions


# ---------------------------------------------------------------- 调用


def call_predict(
    client: httpx.Client,
    base_url: str,
    token: str,
    text: str,
    questions: dict[str, dict[str, Any]],
    timeout: float,
    retries: int,
) -> dict[str, Any]:
    url = f"{base_url.rstrip('/')}{PREDICT_PATH}"
    payload = {"state": {"background": text}, "questions": questions}
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    last: Exception | None = None
    for attempt in range(retries + 1):
        try:
            response = client.post(url, json=payload, headers=headers, timeout=timeout)
            if response.status_code in (401, 403):
                raise FatalError(f"鉴权失败（{response.status_code}）：检查 STAFFDECK_API_TOKEN")
            if response.status_code in (502, 504):
                raise FatalError(
                    f"Laya 上游不可用（{response.status_code}）：{response.text[:200]}"
                )
            response.raise_for_status()
            body = response.json()
            if not isinstance(body.get("answers"), dict):
                raise TypeError("回包缺少 answers")
            return body
        except FatalError:
            raise
        except Exception as exc:  # noqa: BLE001 —— 逐行兜底，别让单行拖垮整批
            last = exc
            if attempt < retries:
                time.sleep(0.5 * (attempt + 1))
    raise RuntimeError(f"调用失败：{last}")


def apply_negation_rules(text: str, labels: list[Label], dims: list[dict[str, Any]]) -> list[Label]:
    """命中否定模式时，用确定的明细覆盖同分类下的相反判定。"""
    for pattern, dimension, detail, category in NEGATION_RULES:
        if not re.search(pattern, text):
            continue
        if any(item.detail == detail for item in labels):
            continue
        target = next(
            (
                item
                for dim in dims
                if dim["dimension"] == dimension
                for cat in dim["categories"]
                if cat["category"] == category
                for item in cat["details"]
                if item["detail"] == detail
            ),
            None,
        )
        if target is None:
            continue
        labels = [item for item in labels if item.category != category]
        labels.append(
            Label(
                dimension=dimension,
                category=category,
                detail=target["detail"],
                polarity=target["polarity"],
                dim_prob=1.0,
                detail_prob=1.0,
                cat_prob=1.0,
            )
        )
    return labels


def strip_section_headings(text: str) -> str:
    """去掉「👫🏻排队：」「[服务铃]服务：」「[米饭]口味：」这类分段标题，只留正文。

    点评平台的结构化评价会把维度名当小标题写在行首，标题本身就含「排队」「服务」
    「性价比」等词根。若直接拿去匹配，「无需排队」会先被标题「排队」命中，
    整条好评被误判成「等位时间长」（实测美团数据 4 条）。标题不带褒贬，先剥掉最稳。
    """
    out: list[str] = []
    for line in text.split("\n"):
        match = _SECTION_HEAD_RE.match(line)
        if match and any(word in match.group(0) for word in SECTION_HEADING_WORDS):
            line = line[match.end() :]
        out.append(line)
    return "\n".join(out)


def strip_negations(text: str) -> str:
    """把「不用排队」「没什么怪味」这类否定式整体抹掉，再交给词根匹配。"""
    for pattern in NEGATION_STRIP_PATTERNS:
        text = re.sub(pattern, "◇", text)
    return text


def evidence_text(text: str) -> str:
    """词根匹配前的统一预处理：先剥分段标题，再抹掉否定式。"""
    return strip_negations(strip_section_headings(text))


def has_positive_cue(text: str) -> bool:
    """原文是否有明确的正向词根（已剔除否定式）。用于极性兜底。"""
    probe = evidence_text(text)
    return any(word in probe for word in POSITIVE_CUES)


def find_detail(dims: list[dict[str, Any]], detail: str) -> dict[str, Any] | None:
    for dim in dims:
        for cat in dim["categories"]:
            for item in cat["details"]:
                if item["detail"] == detail:
                    return {**item, "dimension": dim["dimension"], "category": cat["category"]}
    return None


def apply_overall_fallback(
    text: str, labels: list[Label], dims: list[dict[str, Any]], polarity: str
) -> list[Label]:
    """三层全空但原文有明显总体好评时，补一条「整体满意」。"""
    if labels or polarity == POLARITY_NEG:
        return labels
    if any(word in text for word in OVERALL_PRAISE_BLOCKERS):
        return labels
    if not any(word in text for word in OVERALL_PRAISE_PATTERNS):
        return labels
    item = find_detail(dims, "整体满意")
    if item is None:
        return labels
    return [
        Label(
            dimension=item["dimension"],
            category=item["category"],
            detail=item["detail"],
            polarity=item["polarity"],
            dim_prob=0.0,
            detail_prob=0.0,
            cat_prob=0.0,
        )
    ]


def drop_unsupported_negative_labels(
    text: str, labels: list[Label], negative_score: float
) -> list[Label]:
    """负向明细缺少原文证据时剔除。

    只有整条评价确实在吐槽（gate 分数够高）时，才无条件相信 Laya 的负向明细；
    否则必须能在原文找到该明细的负面词根。Laya 的正向偏置会往纯好评里塞负向项，
    而这些负向项会顺着「有负向标签即整条负向」的规则把评价整体翻成负向。
    """
    if negative_score >= NEGATIVE_LEXICON_TRUST_SCORE:
        return labels
    probe = evidence_text(text)
    kept: list[Label] = []
    for item in labels:
        if item.polarity != POLARITY_NEG:
            kept.append(item)
            continue
        if item.detail in NEGATIVE_NO_LEXICON:
            kept.append(item)
            continue
        lexicon = NEGATIVE_LEXICON.get(item.detail)
        if lexicon is None or any(word in probe for word in lexicon):
            kept.append(item)
    return kept


def label_one(
    client: httpx.Client,
    base_url: str,
    token: str,
    dims: list[dict[str, Any]],
    row: int,
    text: str,
    args: argparse.Namespace,
) -> RowResult:
    started = time.perf_counter()
    result = RowResult(row=row, text=text)

    # 剥掉「👫🏻排队：」「[服务铃]服务：」这类分段标题后的正文，用于所有词根匹配
    body_text = evidence_text(text)

    # 极性与维度门控合并成一次请求：都是 noul，上层不关心分组
    merged = build_polarity_questions()
    merged.update(build_stage1_questions(dims))
    body1 = call_predict(client, base_url, token, text, merged, args.timeout, args.retries)
    result.gate_answers = {
        key: body1["answers"][key]
        for key in (*POLARITY_GATES, *POSITIVE_GATES)
        if key in body1["answers"]
    }
    result.stage1 = body1["answers"]

    negative_score = max(
        float((result.gate_answers.get(key) or {}).get("noul") or 0.0) for key in POLARITY_GATES
    )
    positive_score = max(
        float((result.gate_answers.get(key) or {}).get("noul") or 0.0) for key in POSITIVE_GATES
    )

    hit_dims = []
    for dim in dims:
        answer = body1["answers"].get(f"dim::{dim['dimension']}") or {}
        score = float(answer.get("noul") or 0.0)
        threshold = DIM_THRESHOLDS.get(dim["dimension"], args.dimension_threshold)
        if score >= threshold:
            hit_dims.append(dim)

    if hit_dims:
        body2 = call_predict(
            client,
            base_url,
            token,
            text,
            build_stage2_questions(hit_dims),
            args.timeout,
            args.retries,
        )
        result.stage2 = body2["answers"]

        probe_scores = {
            category: max(
                float((body1["answers"].get(f"probe+::{category}") or {}).get("noul") or 0.0),
                float((body1["answers"].get(f"probe-::{category}") or {}).get("noul") or 0.0),
            )
            for category in CATEGORY_PROBES
        }

        hit_cats: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for dim in hit_dims:
            for cat in dim["categories"]:
                answer = body2["answers"].get(f"cat::{dim['dimension']}::{cat['category']}") or {}
                threshold = CATEGORY_THRESHOLDS.get(cat["category"], args.category_threshold)
                topic_score = float(answer.get("noul") or 0.0)
                probe_score = probe_scores.get(cat["category"], 0.0)
                lexical = LEXICAL_GATES.get(cat["category"])
                # 用去掉分段标题的正文做词根门控：标题里的「服务」「排队」不算证据
                if lexical and not any(word in body_text for word in lexical):
                    continue
                if topic_score >= threshold or probe_score >= PROBE_ALONE_THRESHOLD:
                    hit_cats.append((dim, cat))

        if hit_cats:
            body3 = call_predict(
                client,
                base_url,
                token,
                text,
                build_stage3_questions(hit_cats),
                args.timeout,
                args.retries,
            )
            result.stage3 = body3["answers"]

            for dim, cat in hit_cats:
                key = f"pick::{dim['dimension']}::{cat['category']}"
                answer = body3["answers"].get(key) or {}
                probs = {k: float(v) for k, v in (answer.get("probabilities") or {}).items()}
                choice = answer.get("choice")
                if not choice:
                    continue
                reject_prob = probs.get(REJECT_LABEL, 0.0)
                if choice == REJECT_LABEL:
                    if reject_prob >= args.reject_confident:
                        continue
                    alternatives = [(k, v) for k, v in probs.items() if k != REJECT_LABEL]
                    if not alternatives:
                        continue
                    choice, best = max(alternatives, key=lambda item: item[1])
                    if reject_prob >= best:
                        continue
                elif reject_prob > probs.get(choice, 0.0):
                    continue
                detail_prob = probs.get(choice, 0.0)
                if detail_prob < args.min_detail_prob:
                    continue
                item = next((d for d in cat["details"] if d["detail"] == choice), None)
                if item is None:
                    continue
                keywords = DETAIL_KEYWORDS.get(item["detail"])
                if keywords and not any(word in body_text for word in keywords):
                    # 被拒的多半是正向偏置硬塞的，先在同分类同方向找词汇能对上的兄弟明细
                    alternative = next(
                        (
                            d
                            for d in cat["details"]
                            if d["polarity"] == item["polarity"]
                            and d["detail"] != item["detail"]
                            and (
                                not DETAIL_KEYWORDS.get(d["detail"])
                                or any(word in body_text for word in DETAIL_KEYWORDS[d["detail"]])
                            )
                        ),
                        None,
                    )
                    if alternative is None:
                        continue
                    item = alternative
                result.labels.append(
                    Label(
                        dimension=dim["dimension"],
                        category=cat["category"],
                        detail=item["detail"],
                        polarity=item["polarity"],
                        dim_prob=round(
                            float(
                                (result.stage1.get(f"dim::{dim['dimension']}") or {}).get("noul")
                                or 0.0
                            ),
                            4,
                        ),
                        detail_prob=round(detail_prob, 4),
                        cat_prob=round(
                            float(
                                (result.stage2.get(key.replace("pick::", "cat::")) or {}).get(
                                    "noul"
                                )
                                or 0.0
                            ),
                            4,
                        ),
                    )
                )

    # 先截断再纠正：纠正规则补进来的标签必须能活下来
    result.labels = apply_negation_rules(text, result.labels[: args.max_labels], dims)

    # 负向明细的证据校验：gate 没判定在吐槽时，负向明细必须有原文词根
    result.labels = drop_unsupported_negative_labels(text, result.labels, negative_score)

    # 极性收敛（业务口径，先负后正）：
    #   负向 —— 出现任一负向标签，或 gate 判定整条在吐槽；
    #   正向 —— 标签全为正向，或正向 gate 判定在夸（哪怕一个标签都没命中）；
    #   中性 —— 两者都不成立，只陈述事实/提问。
    # 正向这一条与标签无关：标签库没覆盖到的方面（订座、停车、消费券…）照样判正向，
    # 只是标签留空。极性判断不能依赖「有没有命中标签」。
    has_negative_label = any(item.polarity == POLARITY_NEG for item in result.labels)
    if has_negative_label or negative_score >= args.negative_threshold:
        result.polarity = POLARITY_NEG
    elif result.labels or positive_score >= POSITIVE_GATE_THRESHOLD:
        result.polarity = POLARITY_POS
    else:
        result.polarity = POLARITY_NEU

    # 最后一层兜底：既没标签、gate 也没判正，但原文有明确正向词根（多为极短句）
    if result.polarity == POLARITY_NEU and has_positive_cue(text):
        result.polarity = POLARITY_POS

    # 三层都没命中，但原文有明确总体好评 → 补「整体满意」（放在极性收敛之后）
    result.labels = apply_overall_fallback(text, result.labels, dims, result.polarity)
    if result.labels and result.polarity == POLARITY_NEU:
        result.polarity = POLARITY_POS
    if result.polarity == POLARITY_NEU:
        result.labels = []

    result.elapsed_ms = round((time.perf_counter() - started) * 1000, 1)
    return result


# ---------------------------------------------------------------- Excel


def normalize(text: str) -> str:
    return _WS_RE.sub(" ", (text or "").replace("\r", " ").strip())


def find_text_column(ws: Any, header: str) -> int:
    for col in range(1, ws.max_column + 1):
        value = ws.cell(row=1, column=col).value
        if isinstance(value, str) and value.strip() == header:
            return col
    headers = [c.value for c in ws[1]]
    raise SystemExit(f"表头里找不到「{header}」列，现有表头：{headers}")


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
        description="用 Laya 给点评打标签 + 整条极性，写回 Excel 末尾两列。",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--input", default="~/Desktop/抖音点评导出.xlsx")
    parser.add_argument("--output", default="", help="默认 <input>_Laya打标.xlsx")
    parser.add_argument("--inplace", action="store_true")
    parser.add_argument("--sheet", default="门店评价-1")
    parser.add_argument("--text-column", default="文本内容")
    parser.add_argument("--tags", default=DEFAULT_TAGS)
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument("--token", default=os.environ.get("STAFFDECK_API_TOKEN", ""))
    parser.add_argument("--concurrency", type=int, default=8)
    parser.add_argument("--timeout", type=float, default=60.0)
    parser.add_argument("--retries", type=int, default=2)
    parser.add_argument(
        "--negative-threshold",
        type=float,
        default=0.55,
        help="负面假设阈值；0.55 时低星召回 10/11、5星误判 0/150",
    )
    parser.add_argument("--dimension-threshold", type=float, default=0.35)
    parser.add_argument("--category-threshold", type=float, default=0.5)
    parser.add_argument("--min-detail-prob", type=float, default=0.3)
    parser.add_argument("--reject-confident", type=float, default=0.45)
    parser.add_argument("--max-labels", type=int, default=6)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--max-chars", type=int, default=800)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-cache", action="store_true")
    parser.add_argument("--quiet", action="store_true")
    return parser.parse_args(argv)


def log(args: argparse.Namespace, message: str) -> None:
    if not args.quiet:
        print(message, flush=True)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    src = Path(args.input).expanduser()
    tags_path = resolve_tags_path(args.tags)
    if not src.exists():
        raise SystemExit(f"源文件不存在：{src}")
    if not tags_path.exists():
        raise SystemExit(f"标签库不存在：{tags_path}")

    dims = load_taglib(tags_path)
    total_details = sum(len(c["details"]) for d in dims for c in d["categories"])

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

    log(
        args,
        f"源表 {src.name} / sheet「{sheet}」：{len(rows)} 行；标签库 "
        f"{len(dims)} 维度 / {sum(len(d['categories']) for d in dims)} 分类 / {total_details} 明细",
    )

    if args.dry_run:
        sample = next((text for _row, text in rows if text and text not in SKIP_TEXTS), "")
        merged = build_polarity_questions()
        merged.update(build_stage1_questions(dims))
        print("--- 第一段：极性假设 + 维度门控（合并一次请求）---")
        print(
            json.dumps(
                {"state": {"background": sample}, "questions": merged}, ensure_ascii=False, indent=2
            )[:2600]
        )
        return 0

    if not args.token:
        raise SystemExit("缺少密钥：--token 或环境变量 STAFFDECK_API_TOKEN（sd_live_*）")

    output = (
        Path(args.output).expanduser()
        if args.output
        else src.with_name(f"{src.stem}_Laya打标{src.suffix}")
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

    def cache_key(text: str) -> str:
        digest = hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]
        return (
            f"{TAGGER_VERSION}:{fingerprint}:{args.dimension_threshold}:{args.category_threshold}:"
            f"{args.min_detail_prob}:{args.reject_confident}:{args.negative_threshold}:"
            f"{args.max_labels}:{digest}"
        )

    results: dict[int, RowResult] = {}
    pending: list[tuple[int, str]] = []
    for row, text in rows:
        if not text or text in SKIP_TEXTS:
            results[row] = RowResult(row=row, text=text)
            continue
        cached = cache.get(cache_key(text[: args.max_chars]))
        if cached and not args.no_cache:
            results[row] = RowResult(
                row=row,
                text=text,
                polarity=cached.get("polarity", POLARITY_NEU),
                labels=[Label(**item) for item in cached.get("labels", [])],
            )
            continue
        pending.append((row, text[: args.max_chars]))

    log(args, f"缓存命中 {len(results)} 行，实际需调用 {len(pending)} 行")

    started = time.perf_counter()
    done = 0

    with httpx.Client(
        timeout=args.timeout,
        limits=httpx.Limits(
            max_connections=args.concurrency * 2,
            max_keepalive_connections=args.concurrency,
        ),
    ) as client:
        if pending:
            with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
                futures = {
                    pool.submit(
                        label_one, client, args.base_url, args.token, dims, row, text, args
                    ): (row, text)
                    for row, text in pending
                }
                try:
                    for future in as_completed(futures):
                        row, text = futures[future]
                        try:
                            result = future.result()
                        except FatalError:
                            raise
                        except Exception as exc:  # noqa: BLE001
                            result = RowResult(row=row, text=text, error=str(exc)[:200])
                        results[row] = result
                        done += 1
                        if not result.error:
                            cache[cache_key(text)] = {
                                "polarity": result.polarity,
                                "labels": [item.__dict__ for item in result.labels],
                            }
                        if done % 20 == 0 or done == len(pending):
                            log(args, f"  进度 {done}/{len(pending)}")
                except FatalError as exc:
                    pool.shutdown(wait=False, cancel_futures=True)
                    raise SystemExit(f"已中止：{exc}") from exc
                except KeyboardInterrupt:
                    pool.shutdown(wait=False, cancel_futures=True)
                    raise SystemExit("已中断，未写入任何文件") from None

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
                        "tags": result.tags_text,
                        "labels": [item.__dict__ for item in result.labels],
                        "negative_score": round(
                            max(
                                [
                                    float((result.gate_answers.get(key) or {}).get("noul") or 0.0)
                                    for key in POLARITY_GATES
                                ]
                                or [0.0]
                            ),
                            4,
                        ),
                        "positive_score": round(
                            max(
                                [
                                    float((result.gate_answers.get(key) or {}).get("noul") or 0.0)
                                    for key in POSITIVE_GATES
                                ]
                                or [0.0]
                            ),
                            4,
                        ),
                        "elapsed_ms": result.elapsed_ms,
                        "error": result.error,
                        "gate_answers": result.gate_answers,
                        "stage1": result.stage1,
                        "stage2": result.stage2,
                        "stage3": result.stage3,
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
