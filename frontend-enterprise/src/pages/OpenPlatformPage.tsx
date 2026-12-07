import {
  BranchesOutlined,
  FileSearchOutlined,
  ProfileOutlined,
  RobotOutlined,
  SolutionOutlined,
  ToolOutlined,
  UsergroupAddOutlined,
} from '../icons';
import {
  Dialog,
  DialogContent,
  DialogTitle,
  Select as UISelect,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
  Textarea,
  notify,
} from '@/components/ui';
import { ConfirmDialog } from '@/components/ConfirmDialog';
import { RevealGroup } from '@/components/RevealGroup';
import type { ComponentType, ReactNode, SVGProps } from 'react';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import { api, TENANT_ID } from '../api/client';
import { downloadGeneralSkillPackage } from '../lib/skill-package';
import { isGalleryEmployee, type EnterpriseAuthUser } from '../auth';
import EmployeeAvatar from '../components/EmployeeAvatar';
import IconAgents from '../assets/icons/nav-agents.svg?react';
import IconFolder from '../assets/icons/cap-folder.svg?react';
import IconMagicWand from '../assets/icons/cap-magicwand.svg?react';
import IconClipboard from '../assets/icons/cap-clipboard.svg?react';
import IconBriefcase from '../assets/icons/cap-briefcase.svg?react';
import IconSearch from '../assets/icons/search.svg?react';
import IconRefresh from '../assets/icons/refresh.svg?react';
import IconAdd from '../assets/icons/add.svg?react';
import plazaKnowledgeIcon from '../assets/icons/plaza-knowledge.svg';
import plazaAgentIcon from '../assets/icons/plaza-agent.svg';
import plazaSkillIcon from '../assets/icons/plaza-skill.svg';
import plazaSopIcon from '../assets/icons/plaza-sop.svg';
import plazaSquadIcon from '../assets/icons/plaza-squad.svg';
import plazaToolIcon from '../assets/icons/plaza-tool.svg';
import {
  agentResourceCount,
  canManageEmployeeAgent,
  employeeDisplayNameWithCreator,
  employeeProfile,
  resourceDisplayNameWithCreator,
} from '../employee';
import type { AgentProfileRead, GeneralSkillRead, KnowledgeBasePage, KnowledgeBaseRead, SkillRead, ToolRead } from '../types';

import AppHeader from '@/components/AppHeader';
import { Button as UIButton } from '@/components/ui/button';
import { cn } from '@/lib/utils';
import {
  PlatformEmployeeCard,
  PlatformEmployeeDrawer,
  PlatformGridSkeleton,
  PlatformResourceCard,
  PlatformResourceDrawer,
  type PlatformDetailKind,
  type PlatformResourceAccent,
  type PlatformStat,
} from '@/components/openPlatform';
import {
  emitAgentScopeChange,
  isTeamScope,
  persistSharedAgentScope,
  readEmployeeScope,
} from '@/lib/agent-scope-storage';
import PlazaAllTab from '@/components/openPlatform/PlazaAllTab';
import { PlazaPromoEntry } from '@/components/openPlatform/PlazaPromoEntry';
import { isPlazaKindHidden } from '@/lib/plazaVisibility';
import { listDispatchers, unpublishDispatcher, type DispatcherRead } from '@/lib/dispatcher';
import {
  GENERAL_SKILL_CATEGORY_ALL,
  GENERAL_SKILL_CATEGORY_NONE,
  GENERAL_SKILL_CATEGORIES,
} from '@/lib/general-skill-categories';
import {
  MOTION,
  prefersReducedMotion,
  reveal,
  settle,
  useStaggerReveal,
} from '@/lib/motion';
import { animate, spring } from 'animejs';
import {
  agentCatalogMeta,
  canUseAgentCatalogEntry,
  findAgentCatalogEntry,
  listAgentCatalog,
  type AgentCatalogEntry,
} from '@/lib/agentCatalog';

const ENTERPRISE_AGENT_STORAGE_KEY = 'ultrarag_enterprise_agent_scope';

// 广场模块标识只保留一处定义（PlatformKindDetailView 里那份），这里只是本页的别名，
// 避免两处字面量联合类型各自漂移。
type PlatformKind = PlatformDetailKind;

/** 广场 tab 值：各资源模块 + 「全部」热门总览 tab（默认落地，2026-10-13 吸收原站点首页）。 */
type TabKind = PlatformKind | 'all';

/** 每个广场模块各自的数据加载状态：进页面只拉当前 tab 用到的接口。 */
type KindLoadState = 'idle' | 'loading' | 'ready' | 'error';

type PlatformConfig = {
  kind: PlatformKind;
  title: string;
  subtitle: string;
  detail: string;
  useLabel: string;
  metricLabel: string;
  signals: string[];
  icon: ReactNode;
};

type PlatformItem = {
  id: string;
  deleteKey?: string;
  title: string;
  description: string;
  meta: string;
  tags: string[];
  /** 技能包累计下载次数（仅技能广场条目带）。 */
  downloadCount?: number;
  /** 标签分类（仅技能广场条目带；null = 未分类）。 */
  category?: string | null;
  agent?: AgentProfileRead;
  /** Agent 广场条目（来自本地清单，不落库）。 */
  agentEntry?: AgentCatalogEntry;
  /** 员工小队条目（已发布的多智能体）。 */
  squad?: DispatcherRead;
};

const PLATFORM_CONFIGS_ALL: PlatformConfig[] = [
  {
    kind: 'agents',
    title: '数字员工广场',
    subtitle: '已发布到广场，可在对话端直接使用。',
    detail: '选择一个数字员工查看能力、岗位和服务范围。',
    useLabel: '使用此员工',
    metricLabel: '数字员工',
    signals: ['聊天可用', '支持对话', '查看能力'],
    icon: <UsergroupAddOutlined />,
  },
  {
    kind: 'agent-apps',
    title: 'Agent 广场',
    subtitle: '平台统一定制的 Agent，直接使用，不需要配置。',
    detail: '这类 Agent 由平台统一维护，成员只能使用、不能编辑。',
    useLabel: '立即使用',
    metricLabel: 'Agent',
    signals: ['开箱即用', '只读不可编辑', '模型可选'],
    icon: <RobotOutlined />,
  },
  {
    kind: 'squads',
    title: '员工小队',
    subtitle: '已发布的员工小队：一个入口，自动分派给你要找的那位同事。',
    detail: '员工小队不直接回答业务问题，它只判断该由哪位同事处理，然后转接过去。',
    useLabel: '去对话',
    metricLabel: '小队',
    signals: ['自动分派', '多同事协作', '一个入口'],
    // 图标组件在下方 PLATFORM_ICON 处定义，这里用配置数组里已有的写法保持一致
    icon: <UsergroupAddOutlined />,
  },
  {
    kind: 'knowledge',
    title: '知识库广场',
    subtitle: '发布到广场的知识库，可复制到你的数字员工。',
    detail: '从广场复制到当前数字员工的知识库。',
    useLabel: '复制到知识库',
    metricLabel: '知识库',
    signals: ['知识图谱', '引用来源', '可复制'],
    icon: <FileSearchOutlined />,
  },
  {
    kind: 'general-skills',
    title: '技能广场',
    subtitle: '浏览器、MCP、查询工具等可复用能力。',
    detail: '从广场复制到当前数字员工的技能。',
    useLabel: '复制到技能',
    metricLabel: '技能',
    signals: ['运行测试', 'MCP/浏览器', '能力复用'],
    icon: <SolutionOutlined />,
  },
  {
    kind: 'skills',
    title: 'SOP 广场',
    subtitle: '可复制和复用的业务流程与执行规范。',
    detail: '从广场复制到当前数字员工的 SOP。',
    useLabel: '复制到 SOP',
    metricLabel: '业务 SOP',
    signals: ['流程推进', '执行规范', '可复制'],
    icon: <ProfileOutlined />,
  },
  {
    kind: 'tools',
    title: '工具广场',
    subtitle: '可申请给数字员工使用的工具能力。',
    detail: '查看工具名称与用途，申请后由工具创建者审批。',
    useLabel: '申请使用',
    metricLabel: '工具',
    signals: ['申请审批', '绑定员工', '默认关闭'],
    icon: <ToolOutlined />,
  },
];

/** 对外可见的广场模块配置（tab 栏与各类映射的唯一来源）。 */
const PLATFORM_CONFIGS: PlatformConfig[] = PLATFORM_CONFIGS_ALL.filter(
  (item) => !isPlazaKindHidden(item.kind),
);

const PLATFORM_BY_KIND = new Map(PLATFORM_CONFIGS.map((item) => [item.kind, item]));

// SD1 line glyph shown in each column header, matching the sidebar mapping.
// 广场 tab 头部字号图标用的是 SVG 组件签名，而 `icons.tsx` 里的 ant 风格图标是
// `(props: IconProps) => JSX`（rotate 收窄成 number，与 SVGProps 不兼容），这里薄包一层。
const AgentAppsIcon: ComponentType<SVGProps<SVGSVGElement>> = ({ className }) => (
  <RobotOutlined className={typeof className === 'string' ? className : undefined} />
);

// 员工小队（多智能体）：用分支图标表达「一个入口分派给多位同事」。
const SquadIcon: ComponentType<SVGProps<SVGSVGElement>> = ({ className }) => (
  <BranchesOutlined className={typeof className === 'string' ? className : undefined} />
);

const PLATFORM_ICON: Record<PlatformKind, ComponentType<SVGProps<SVGSVGElement>>> = {
  'agent-apps': AgentAppsIcon,
  agents: IconAgents,
  knowledge: IconFolder,
  'general-skills': IconMagicWand,
  skills: IconClipboard,
  squads: SquadIcon,
  tools: IconBriefcase,
};

// Colorful 3D module icon shown on each广场 resource card (agents use avatars instead).
const PLATFORM_RESOURCE_ICON: Partial<Record<PlatformKind, string>> = {
  'agent-apps': plazaAgentIcon,
  knowledge: plazaKnowledgeIcon,
  'general-skills': plazaSkillIcon,
  skills: plazaSopIcon,
  squads: plazaSquadIcon,
  tools: plazaToolIcon,
};

// Per-module accent color for the resource card meta line and tag pills (SD1 232:4634).
const PLATFORM_ACCENT: Partial<Record<PlatformKind, PlatformResourceAccent>> = {
  'agent-apps': 'violet',
  knowledge: 'green',
  'general-skills': 'indigo',
  skills: 'blue',
  squads: 'teal',
  tools: 'orange',
};

// Unit rendered after the header count, e.g. "12 员工" / "12 内容".
function platformCountLabel(kind: PlatformKind): string {
  if (kind === 'agents') return '员工';
  if (kind === 'agent-apps') return 'Agent';
  if (kind === 'squads') return '小队';
  return '内容';
}

// 广场资源挂在 is_overall 的宿主数字员工下，模块接口都要带它的 agent_id 取广场作用域。
function overallSuffixFor(rows: AgentProfileRead[]): string {
  const overall = rows.find((item) => item.is_overall);
  return overall ? `&agent_id=${encodeURIComponent(overall.id)}` : '';
}

// Bottom metric segments for a 数字员工广场 card.
function employeeStats(agent: AgentProfileRead): PlatformStat[] {
  const usageCount = Math.max(0, Number(agent.usage_count || 0));
  return [
    { value: agentResourceCount(agent, 'knowledge_base'), label: '资料' },
    { value: agentResourceCount(agent, 'general_skill'), label: '技能' },
    { value: agentResourceCount(agent, 'skill'), label: 'SOP' },
    { value: usageCount > 9999 ? '9999+' : usageCount, label: '被使用' },
  ];
}

function resourceDrawerBadge(kind: PlatformKind, item: PlatformItem): string {
  if (kind === 'skills') {
    const parts = item.meta.split(' / ');
    return parts[parts.length - 1] || item.tags[0] || '';
  }
  // 员工小队的角标是「成员名字」，对员工本身没意义，用成员数更有信息量
  if (kind === 'squads') return `${item.squad?.members.length || 0} 位同事`;
  return item.tags[0] || '';
}

/**
 * 详情抽屉第二格：按模块展示真实字段，并给一个对得上的名字。
 * 历史上一律标「分类」：SOP 格子里塞的是 skill_id/版本、知识库塞的是文档统计，
 * 名不副实（截图反馈：分类=project_delivery_pla…）。现在每个模块各归其位。
 */
function resourceMetaField(kind: PlatformKind, item: PlatformItem): { label: string; value: string } {
  switch (kind) {
    case 'general-skills':
      return { label: '分类', value: item.category || '未分类' };
    case 'agent-apps':
      return { label: '作者 / 更新时间', value: item.meta };
    case 'knowledge':
      return { label: '知识规模', value: item.meta };
    case 'skills':
      return { label: 'SOP 编号 / 版本', value: item.meta };
    case 'tools':
      return { label: '类型', value: item.meta };
    case 'squads':
      return { label: '成员 / 使用量', value: item.meta };
    default:
      return { label: '分类', value: item.meta };
  }
}

/**
 * 详情「说明」：优先用资源自己的描述（列表卡片同源），不再拿广场级的引导句凑数。
 * Agent 广场条目没有后端描述，保留「能力 + 只读口径」的说明；技能补充累计下载次数。
 */
function resourceDetailText(kind: PlatformKind, item: PlatformItem, config: PlatformConfig): string {
  if (item.agentEntry) {
    return `能力：${item.agentEntry.capability}｜由平台统一维护，所有成员只能使用、不能编辑或删除。`;
  }
  if (kind === 'squads' && item.squad) {
    // 多智能体的关键信息是「它会把你交给谁」，成员与分派方式比描述更有用
    const names = item.squad.members.map((member) => member.agent_name).join('、');
    return [
      item.description?.trim() || config.detail,
      `成员：${names || '暂无'}`,
      '它只负责判断该由谁处理，业务答案由被分派的那位同事给出。',
    ].join('\n');
  }
  const base = item.description?.trim() || config.detail;
  return kind === 'general-skills'
    ? `${base}（累计下载 ${item.downloadCount ?? 0} 次）`
    : base;
}

function DetailSkeleton({ kind }: { kind: PlatformKind }) {
  return <PlatformGridSkeleton kind={kind} />;
}

/** 广场网格容器：除了布局，还负责给卡片的 3D 倾斜提供透视（perspective 必须在父级）。 */
const PLATFORM_GRID_CLASS =
  'grid grid-cols-3 gap-[16px] [perspective:1200px] max-[900px]:grid-cols-2 max-[560px]:grid-cols-1';

/**
 * 广场类型 tab。
 *
 * 动效：成为选中项时用弹簧做一次「回弹入位」（`scale` 0.93 → 1）；右上角计数在
 * 数值变化时弹一下——角标来自懒加载/聚合接口，弹一下能提示「数字刚到」。
 * reduced-motion / jsdom 下由 `reveal` / `prefersReducedMotion` 自行落终态，不会卡住。
 */
function PlatformTab({
  label,
  count,
  active,
  onSelect,
}: {
  label: string;
  count?: number;
  active: boolean;
  onSelect: () => void;
}) {
  const ref = useRef<HTMLButtonElement>(null);
  const badgeRef = useRef<HTMLSpanElement>(null);

  useEffect(() => {
    const el = ref.current;
    if (!el || !active) return;
    const animation = reveal(el, {
      y: 0,
      scale: 0.93,
      duration: 520,
      ease: spring({ stiffness: 280, damping: 20 }),
    });
    return () => {
      animation?.pause();
      settle(el, { y: 0, scale: 0.93 });
    };
  }, [active]);

  useEffect(() => {
    const el = badgeRef.current;
    if (!el || count === undefined || prefersReducedMotion()) return;
    const animation = animate(el, {
      scale: [0.4, 1],
      duration: 460,
      ease: spring({ stiffness: 320, damping: 18 }),
    });
    return () => {
      animation.revert();
    };
  }, [count]);

  return (
    <button
      ref={ref}
      type="button"
      role="tab"
      aria-selected={active}
      onClick={onSelect}
      className={cn(
        'flex items-center justify-center gap-[7px] whitespace-nowrap rounded-full px-[15px] py-[8px] text-[14px] leading-[normal] transition-colors outline-none focus-visible:ring-2 focus-visible:ring-[#1a71ff] focus-visible:ring-offset-2',
        active
          ? 'bg-[#18181a] font-medium text-white shadow-[0_2px_8px_rgba(24,24,26,0.18)]'
          : 'font-normal text-[#4a4a4c] hover:bg-[#f4f4f2] hover:text-[#18181a]',
        'max-[560px]:px-[11px] max-[560px]:py-[6px] max-[560px]:text-[12px]',
      )}
    >
      <span>{label}</span>
      {count !== undefined && (
        <span
          ref={badgeRef}
          className={cn(
            'text-[12px] leading-none tabular-nums',
            active ? 'text-white/55' : 'text-[#9a9a9f]',
          )}
        >
          {count}
        </span>
      )}
    </button>
  );
}

export default function OpenPlatformPage({
  currentUser,
  isAdmin = false,
  onLogout,
}: {
  currentUser?: EnterpriseAuthUser;
  isAdmin?: boolean;
  onLogout?: () => void;
}) {
  const navigate = useNavigate();
  const { kind } = useParams<{ kind?: string }>();
  // 默认落「全部」热门总览 tab；深链 :kind 仍可直达各模块。
  const initialKind: TabKind = kind && (kind === 'all' || PLATFORM_BY_KIND.has(kind as PlatformKind))
    ? (kind as TabKind)
    : 'all';
  const [activeKind, setActiveKind] = useState<TabKind>(initialKind);
  // 「全部」tab 已吸收原站点首页（快捷访问 + 新闻），广场成为站点默认落地页。
  // 支持 ?q= 深链（技能分享页「去技能广场查看」带上技能名）：进页面即预填搜索词，
  // 广场自动过滤出目标技能；用户可随时清空改查。
  const [searchText, setSearchText] = useState(() => new URLSearchParams(window.location.search).get('q') || '');
  // 技能广场专用：标签分类下拉过滤（其他 tab 不显示，但状态保留、切回时可用）。
  const [skillCategoryFilter, setSkillCategoryFilter] = useState(GENERAL_SKILL_CATEGORY_ALL);
  const [agents, setAgents] = useState<AgentProfileRead[]>([]);
  const [knowledgeBases, setKnowledgeBases] = useState<KnowledgeBaseRead[]>([]);
  const [generalSkills, setGeneralSkills] = useState<GeneralSkillRead[]>([]);
  const [skills, setSkills] = useState<SkillRead[]>([]);
  const [tools, setTools] = useState<ToolRead[]>([]);
  // 员工小队 = 已发布到广场的多智能体（kind=dispatcher 的 AgentProfile）。
  // 走 dispatcher 自己的列表接口 + gallery_only=true，不掺进 /agents 的口径。
  const [squads, setSquads] = useState<DispatcherRead[]>([]);
  const [kindStates, setKindStates] = useState<Partial<Record<PlatformKind, KindLoadState>>>({});
  // 首页角标：各模块可见资源数量来自聚合接口，一次请求即可填满 5 个 tab，不必等懒加载列表。
  const [galleryCounts, setGalleryCounts] = useState<Record<PlatformKind, number> | null>(null);
  const [deletingItemKey, setDeletingItemKey] = useState('');
  // 免费模型开关进行中的员工 id（'' = 空闲）
  const [freeModelTogglingKey, setFreeModelTogglingKey] = useState('');
  const [agentId, setAgentId] = useState(readEmployeeScope);
  const [detailItem, setDetailItem] = useState<{ kind: PlatformKind; item: PlatformItem } | null>(null);
  // 下载中的技能 slug（'' = 空闲）；drawer 的 downloading 收窄成 Boolean
  const [downloadingSkill, setDownloadingSkill] = useState('');
  // 大包下载进度浮层，与技能广场/档案页同一套交互
  const [transfer, setTransfer] = useState<{ label: string; percent: number | null; receivedBytes?: number } | null>(null);
  // 「全部」tab 无模块数据可刷：刷新按钮通过 key 重挂载 PlazaAllTab 重新拉热门数据
  // 「全部」tab 的刷新按钮已移除；key 仅保留重挂载能力
  const [allRefreshKey] = useState(0);
  const [confirmTarget, setConfirmTarget] = useState<{ kind: PlatformKind; item: PlatformItem } | null>(null);
  const [toolRequestItem, setToolRequestItem] = useState<PlatformItem | null>(null);
  const [toolRequestAgentId, setToolRequestAgentId] = useState('');
  const [toolRequestNote, setToolRequestNote] = useState('');
  const [toolRequestSubmitting, setToolRequestSubmitting] = useState(false);

  // 已加载过的模块不重复拉；同一模块并发只发一次请求（ref 与 state 同步写，保证守卫是同步准确的）。
  const agentsCacheRef = useRef<AgentProfileRead[] | null>(null);
  const kindStatesRef = useRef<Partial<Record<PlatformKind, KindLoadState>>>({});
  const inFlightKindsRef = useRef<Set<PlatformKind>>(new Set());
  const setKindState = useCallback((target: PlatformKind, state: KindLoadState) => {
    kindStatesRef.current = { ...kindStatesRef.current, [target]: state };
    setKindStates(kindStatesRef.current);
  }, []);

  useEffect(() => {
    if (kind && (kind === 'all' || PLATFORM_BY_KIND.has(kind as PlatformKind))) {
      setActiveKind(kind as TabKind);
      return;
    }
    // 下架模块的旧地址（书签 / 历史链接）：页面已经落「全部」，URL 也一并归正，
    // 否则地址栏留着 /platform/skills、内容却是热门总览，刷新后状态看着像坏了。
    if (kind && isPlazaKindHidden(kind)) {
      navigate('/enterprise/platform', { replace: true });
    }
  }, [kind, navigate]);

  // 切 tab 时清空上一 tab 的搜索词；首轮挂载跳过——q= 深链在 useState 初始化时
  // 预填了分享页带来的搜索词，这里立刻清空就退化了（点击去技能广场检索不生效的根因）。
  const isFirstKindEffect = useRef(true);
  useEffect(() => {
    if (isFirstKindEffect.current) {
      isFirstKindEffect.current = false;
      return;
    }
    setSearchText('');
    setSkillCategoryFilter(GENERAL_SKILL_CATEGORY_ALL);
  }, [activeKind]);

  useEffect(() => {
    const onScopeChange = (event: Event) => {
      const next = (event as CustomEvent<{ agentId?: string }>).detail?.agentId || '';
      setAgentId(next && !isTeamScope(next) ? next : readEmployeeScope());
    };
    window.addEventListener('ultrarag-enterprise-agent-scope-change', onScopeChange);
    return () => window.removeEventListener('ultrarag-enterprise-agent-scope-change', onScopeChange);
  }, []);

  // 角标数量：独立轻接口，一次请求填满 5 个 tab。随 fetchAgents（enterprise/agents）同步
  // 触发；挂载时也提前拼一次（兜底深链直进页面的时序）。
  const galleryCountsFetchedRef = useRef(false);
  const fetchGalleryCounts = useCallback(() => {
    if (galleryCountsFetchedRef.current) return Promise.resolve();
    galleryCountsFetchedRef.current = true;
    // 后端 snake_case（general_skills），前端模块 key 是 'general-skills'，这里归一化。
    return api
      .get<Partial<Record<'agents' | 'knowledge' | 'general_skills' | 'skills' | 'squads' | 'tools', number>>>(
        `/api/enterprise/gallery/counts?tenant_id=${TENANT_ID}`,
      )
      .then((rows) => {
        // 字段缺失（旧后端）时保留 undefined，让 tab 回落到原有懒加载本地计数，而不是假 0。
        setGalleryCounts({
          agents: rows.agents,
          knowledge: rows.knowledge,
          'general-skills': rows.general_skills,
          skills: rows.skills,
          squads: rows.squads,
          tools: rows.tools,
        } as Record<PlatformKind, number>);
      })
      .catch((error: unknown) => {
        // 允许重试：旧后端还没重启（404）时不至于永远没数字；下次 fetchAgents 时再拼。
        galleryCountsFetchedRef.current = false;
        if (import.meta.env.DEV) {
          console.warn('[gallery] counts request failed; badges fall back to local counts', error);
        }
      });
  }, []);

  // 各模块角标的聚合计数改在「全部」tab 拉取（一次填满所有角标）；
  // 其他模块 tab 不拉——原挂在 agents 拉取里会让落地「全部」时数字缺失。
  useEffect(() => {
    if (activeKind === 'all') {
      void fetchGalleryCounts();
    }
  }, [activeKind, fetchGalleryCounts]);

  const fetchAgents = useCallback(async (): Promise<AgentProfileRead[]> => {
    if (agentsCacheRef.current) return agentsCacheRef.current;
    const rows = await api.get<AgentProfileRead[]>(`/api/enterprise/agents?tenant_id=${TENANT_ID}`);
    agentsCacheRef.current = rows;
    setAgents(rows);
    return rows;
  }, []);

  /**
   * 加载某个广场模块的数据。
   *
   * 数字员工列表是其他模块的前置依赖（拿 overall 宿主 id 拼 agent_id，以及"复制到员工"的目标），
   * 所以统一先确保它到位，再按 target 只拉对应模块那一个接口 —— 不再一进页面就把 5 个接口全打一遍。
   */
  const loadKindData = useCallback(async (target: PlatformKind, options?: { force?: boolean }) => {
    if (!options?.force) {
      const current = kindStatesRef.current[target];
      if (current === 'ready' || current === 'loading') return;
    }
    if (inFlightKindsRef.current.has(target)) return;
    inFlightKindsRef.current.add(target);
    if (options?.force && target === 'agents') agentsCacheRef.current = null;
    setKindState(target, 'loading');
    try {
      // Agent 广场的数据在本地清单里，不需要任何网络请求，直接落终态。
      if (target === 'agent-apps') {
        setKindState(target, 'ready');
        return;
      }
      // 员工小队也不依赖 agents 列表（它自带成员与模型信息），单独一条查询即可，
      // 不必为了看小队先把整个员工花名册拉下来。
      if (target === 'squads') {
        setSquads(await listDispatchers(undefined, { galleryOnly: true }));
        setKindState(target, 'ready');
        return;
      }
      const agentRows = await fetchAgents();
      if (target === 'knowledge') {
        setKnowledgeBases((await api.get<KnowledgeBasePage>(`/api/enterprise/knowledge-bases?tenant_id=${TENANT_ID}${overallSuffixFor(agentRows)}&page=1&page_size=200`)).items);
      } else if (target === 'general-skills') {
        // include_files=0：广场只要元信息，文件包内容单租户就有 MB 级体量
        setGeneralSkills(await api.get<GeneralSkillRead[]>(`/api/enterprise/general-skills?tenant_id=${TENANT_ID}${overallSuffixFor(agentRows)}&include_files=0`));
      } else if (target === 'skills') {
        const overall = agentRows.find((item) => item.is_overall);
        setSkills(overall
          ? await api.get<SkillRead[]>(`/api/enterprise/agents/${overall.id}/skills?tenant_id=${TENANT_ID}`)
          : []);
      } else if (target === 'tools') {
        setTools(await api.get<ToolRead[]>(`/api/enterprise/tools?tenant_id=${TENANT_ID}${overallSuffixFor(agentRows)}`));
      }
      setKindState(target, 'ready');
    } catch (error) {
      // 失败也要落到终态，否则骨架屏会一直转
      setKindState(target, 'error');
      notify.error(error instanceof Error ? error.message : '加载开放广场失败');
    } finally {
      inFlightKindsRef.current.delete(target);
    }
  }, [fetchAgents, fetchGalleryCounts, setKindState]);

  useEffect(() => {
    // 「全部」tab 不拉模块列表（热门总览由 PlazaAllTab 自取）
    if (activeKind !== 'all') void loadKindData(activeKind);
  }, [activeKind, loadKindData]);

  const activeKindState = activeKind === 'all' ? 'ready' : (kindStates[activeKind] || 'idle');
  const loading = activeKindState === 'idle' || activeKindState === 'loading';

  const visibleAgents = useMemo(
    () => agents.filter((item) => !item.is_overall && item.status === 'active' && isGalleryEmployee(item)),
    [agents],
  );
  const overallAgent = agents.find((item) => item.is_overall) || null;
  const canManagePlatform = isAdmin;
  const currentAgent = agents.find((item) => item.id === agentId);
  const targetEmployee = currentAgent && canManageEmployeeAgent(currentAgent, currentUser)
    ? currentAgent
    : agents.find((item) => canManageEmployeeAgent(item, currentUser) && !item.is_overall);
  const requestableEmployees = useMemo(
    () => agents.filter((item) => (
      !item.is_overall
      && item.status === 'active'
      && canManageEmployeeAgent(item, currentUser)
    )),
    [agents, currentUser],
  );

  const platformItems = useMemo<Record<PlatformKind, PlatformItem[]>>(() => ({
    // Agent 广场的数据来自本地清单文件（src/data/agent-catalog.json），不请求后端：
    // 这批 Agent 是平台统一定制的，成员只能使用不能编辑，列表口径不随用户变化。
    'agent-apps': listAgentCatalog().map((entry) => ({
      id: entry.entry,
      deleteKey: entry.entry,
      title: entry.name,
      description: entry.summary || entry.description || '平台定制的 Agent，可直接使用。',
      meta: agentCatalogMeta(entry),
      tags: [entry.category, ...entry.tags],
      agentEntry: entry,
    })),
    agents: visibleAgents.map((item) => {
      const profile = employeeProfile(item);
      return {
        id: item.id,
        deleteKey: item.id,
        title: employeeDisplayNameWithCreator(item),
        description: item.description || '广场开放的数字员工。',
        meta: profile.roleName,
        tags: [
          item.status === 'active' ? '在线' : '下线',
          `SOP ${agentResourceCount(item, 'skill')}`,
          `技能 ${agentResourceCount(item, 'general_skill')}`,
        ],
        agent: item,
      };
    }),
    knowledge: knowledgeBases
      .filter((item) => item.status === 'active' && !isEmptyDefaultKnowledgeBase(item))
      .map((item) => ({
        id: item.id,
        deleteKey: item.id,
        title: resourceDisplayNameWithCreator(item.name, item),
        description: item.description || '广场沉淀的知识库。',
        meta: `${item.document_count} 文档 / ${item.bucket_count} 目录 / ${item.chunk_count} 引用`,
        tags: [item.version || 'v1.0.0', item.branch_sync_state || '广场版'],
      })),
    'general-skills': generalSkills
      .filter((item) => item.status === 'published')
      .map((item) => ({
        id: item.id,
        deleteKey: item.slug,
        title: resourceDisplayNameWithCreator(item.name, item),
        description: item.description || '可复制到当前数字员工的技能。',
        meta: item.slug,
        downloadCount: item.download_count ?? 0,
        category: item.category,
        // 顺序：能力（tags[0] = 抽屉角标，不能动）→ 下载次数 → 标签分类。
        // 技能卡片渲染 3 个 tag（其他模块仍只渲染 2 个，见 PlatformResourceCard 的调用处）；
        // 「已启用」不再占位——广场列表本身只列 published，属于冗余信息。
        tags: [
          item.homepage ? '外部能力' : '内置能力',
          `${item.download_count ?? 0} 次下载`,
          item.category || '未分类',
        ],
      })),
    skills: skills
      .filter((item) => item.status === 'published')
      .map((item) => ({
        id: item.id,
        deleteKey: item.skill_id,
        title: resourceDisplayNameWithCreator(item.name, item),
        description: item.description || '可复制和复用的业务 SOP。',
        meta: `${item.skill_id} / ${item.version}`,
        tags: [item.business_domain || '业务流程', `${item.total_call_count || item.call_count || 0} 次调用`],
      })),
    tools: tools.map((item) => ({
      id: item.id,
      deleteKey: item.id,
      title: resourceDisplayNameWithCreator(item.display_name || item.name, item),
      description: item.description || '可配置到员工工具的工具。',
      meta: `${item.bucket || '工具'} / ${item.tool_type.toUpperCase()}`,
      tags: [item.method, `${item.reference_count || 0} 个员工引用`],
    })),
    squads: squads.map((item) => ({
      id: item.id,
      deleteKey: item.id,
      title: item.name,
      // 不写「广场开放的多智能体」这种废话；没描述时告诉用户点进去能看到什么
      description: item.description || '一个入口，自动分派给最合适的同事。',
      meta: `${item.members.length} 位同事 · ${item.usage_count || 0} 次使用`,
      tags: item.members.slice(0, 2).map((member) => member.agent_name),
      squad: item,
    })),
  }), [generalSkills, knowledgeBases, isAdmin, skills, squads, tools, visibleAgents]);

  const filteredItems = useMemo(() => {
    // 「全部」tab 不消费模块列表（渲染走 PlazaAllTab）
    if (activeKind === 'all') return [];
    const items = platformItems[activeKind];
    const scoped = activeKind === 'general-skills' && skillCategoryFilter !== GENERAL_SKILL_CATEGORY_ALL
      ? items.filter((item) => (skillCategoryFilter === GENERAL_SKILL_CATEGORY_NONE
        ? !item.category
        : item.category === skillCategoryFilter))
      : items;
    const keyword = searchText.trim().toLowerCase();
    if (!keyword) return scoped;
    return scoped.filter((item) => [
      item.title,
      item.description,
      item.meta,
      item.category,
      item.tags.join(' '),
    ].some((value) => (value || '').toLowerCase().includes(keyword)));
  }, [activeKind, platformItems, searchText, skillCategoryFilter]);

  const tabItems = useMemo(
    () => {
      // 各模块角标：Agent 广场是本地清单永远即时可得；其余模块加载就绪时用本地
      // 列表长度（最准且随增删变化），否则用聚合计数接口的数字填满未访问模块。
      const moduleItems = PLATFORM_CONFIGS.map((config) => ({
        value: config.kind as TabKind,
        label: config.title,
        count:
          config.kind === 'agent-apps'
            ? platformItems['agent-apps'].length
            : kindStates[config.kind] === 'ready'
              ? platformItems[config.kind].length
              : galleryCounts && galleryCounts[config.kind] !== undefined
                ? galleryCounts[config.kind]
                : undefined,
      }));
      // 「全部」角标 = 各模块角标之和（口径与页面展示的分类数字严格一致）；
      // 一个模块数字都没有时（聚合接口未返回且未加载）不显示，避免假 0。
      const defined = moduleItems.filter((item) => typeof item.count === 'number');
      return [
        {
          value: 'all' as TabKind,
          label: '全部',
          count: defined.length
            ? defined.reduce<number>((acc, item) => acc + (item.count as number), 0)
            : undefined,
        },
        ...moduleItems,
      ];
    },
    [galleryCounts, kindStates, platformItems],
  );

  // 技能广场分类 chips：平铺点击过滤（替代原下拉），计数来自当前广场列表；
  // 存在未分类条目时才追加「未分类」chip，避免空选项常驻。
  const skillCategoryChips = useMemo(() => {
    const items = platformItems['general-skills'];
    const countOf = (category: string | null) => items.filter((item) => (
      category === null ? !item.category : item.category === category
    )).length;
    const chips: { value: string; label: string; count: number }[] = [
      { value: GENERAL_SKILL_CATEGORY_ALL, label: '全部', count: items.length },
    ];
    for (const category of GENERAL_SKILL_CATEGORIES) {
      chips.push({ value: category, label: category, count: countOf(category) });
    }
    const uncategorized = countOf(null);
    if (uncategorized > 0) {
      chips.push({ value: GENERAL_SKILL_CATEGORY_NONE, label: '未分类', count: uncategorized });
    }
    return chips;
  }, [platformItems]);

  function ensureTargetEmployee(): boolean {
    if (!targetEmployee) {
      notify.warning('请先选择一个员工，再从广场复制资源。');
      return false;
    }
    if (targetEmployee.id !== agentId) {
      window.localStorage.setItem(ENTERPRISE_AGENT_STORAGE_KEY, targetEmployee.id);
      window.dispatchEvent(new CustomEvent('ultrarag-enterprise-agent-scope-change', { detail: { agentId: targetEmployee.id } }));
      setAgentId(targetEmployee.id);
    }
    return true;
  }

  async function markPlatformAgentUsed(agent: AgentProfileRead) {
    const metadata = agent.metadata || {};
    if (metadata.used_by_current_user !== true && metadata.chat_used_by_current_user !== true) {
      await api.post<AgentProfileRead>(`/api/chat/agents/${agent.id}/use?tenant_id=${TENANT_ID}`, {});
    }
    setAgents((current) => current.map((item) => (
      item.id === agent.id
        ? {
          ...item,
          metadata: {
            ...(item.metadata || {}),
            used_by_current_user: true,
            chat_used_by_current_user: true,
          },
        }
        : item
    )));
    window.localStorage.setItem(ENTERPRISE_AGENT_STORAGE_KEY, agent.id);
    window.dispatchEvent(new Event('ultrarag-enterprise-agent-scope-refresh'));
    window.dispatchEvent(new CustomEvent('ultrarag-enterprise-agent-scope-change', { detail: { agentId: agent.id } }));
    setAgentId(agent.id);
  }

  /**
   * 把广场上的一个小队设为当前对话对象。
   *
   * 和普通员工不一样：`/enterprise/dashboard` 的工作台只认 `/api/enterprise/agents`
   * 返回的花名册，而那个接口**排除**了 dispatcher（见 list_agents 的 kind != DISPATCH_KIND）
   * → 落到 dashboard 会被换成别的员工，小队根本没被选中。
   * 所以这里沿用员工页 `selectDispatcher` 的落点：直进对话端的 draft 路由。
   */
  async function markPlatformSquadUsed(squad: DispatcherRead) {
    await api.post<unknown>(`/api/chat/agents/${squad.id}/use?tenant_id=${TENANT_ID}`, {});
    persistSharedAgentScope(squad.id);
    window.dispatchEvent(new Event('ultrarag-enterprise-agent-scope-refresh'));
    emitAgentScopeChange(squad.id);
    setAgentId(squad.id);
    navigate(`/workspace/chat/draft/${squad.id}`);
  }

  async function downloadPlazaSkillPackage(item: PlatformItem) {
    const slug = item.deleteKey || item.id;
    setDownloadingSkill(item.deleteKey || item.id);
    setTransfer({ label: `正在下载技能包 ${slug}.zip…`, percent: 0, receivedBytes: undefined });
    try {
      await downloadGeneralSkillPackage({
        slug,
        // 真实下载进度：XHR onprogress，无 Content-Length 时退化为已接收体积
        onProgress: ({ percent, receivedBytes, totalBytes }) => {
          setTransfer((current) => (current
            ? percent >= 0 || totalBytes > 0
              ? { ...current, percent: percent >= 0 ? percent : 0, receivedBytes }
              : { ...current, percent: null, receivedBytes }
            : current));
        },
      });
      notify.success(`已下载技能包：${slug}`);
      // 下载次数 +1 发生在后端，强刷技能列表让卡片上的「N 次下载」立即更新
      void loadKindData('general-skills', { force: true });
    } catch (error) {
      notify.error(error instanceof Error ? error.message : '技能包下载失败');
    } finally {
      setDownloadingSkill('');
      setTransfer(null);
    }
  }

  async function usePlatformItem(platformKind: PlatformKind, itemId?: string) {
    // Agent 广场：直接进该 Agent 的工作台，不做「复制到员工」这一步（Agent 本体不可编辑）。
    if (platformKind === 'agent-apps') {
      const entryId = itemId || platformItems['agent-apps'][0]?.id;
      if (!entryId) {
        notify.warning('Agent 广场暂无可用 Agent');
        return;
      }
      // 清单里配了 access 的 Agent（当前是 OTA 渠道评价分析）：非管理员 / 未授权成员
      // 点「使用」直接提示，不跳工作台；深链也由 AgentAppPage 兜住。
      const entry = findAgentCatalogEntry(entryId);
      if (entry && !canUseAgentCatalogEntry(entry, currentUser)) {
        notify.error('无权限，请联系管理员');
        return;
      }
      navigate(`/enterprise/agent-apps/${encodeURIComponent(entryId)}`);
      return;
    }
    if (platformKind === 'agents') {
      const agent = visibleAgents.find((item) => item.id === itemId) || visibleAgents[0];
      if (!agent) {
        notify.warning('广场暂无可用数字员工');
        return;
      }
      try {
        await markPlatformAgentUsed(agent);
        // 「使用员工」的意图就是开聊：直接落对话端 draft 路由，不再绕工作台。
        // 广场员工（published_to_gallery）本来就在对话花名册里（canAccessEmployeeAgent），
        // 且 markPlatformAgentUsed 已调 /use 打通选用标记，draft 路由能直接解析。
        navigate(`/workspace/chat/draft/${agent.id}`);
      } catch (error) {
        notify.error(error instanceof Error ? error.message : '使用数字员工失败');
      }
      return;
    }
    if (platformKind === 'squads') {
      const squad = squads.find((item) => item.id === itemId) || squads[0];
      if (!squad) {
        notify.warning('广场暂无可用的小队');
        return;
      }
      // 直接把该小队设为当前对话对象：多智能体就是对话入口，不需要「复制到员工」。
      // 落点（/workspace/chat/draft/:id）在 markPlatformSquadUsed 内部完成，
      // 这里不要再补 navigate('/enterprise/dashboard') —— 那条路由的工作台只认
      // /api/enterprise/agents 的花名册（已排除 dispatcher），会把作用域改回普通员工。
      try {
        await markPlatformSquadUsed(squad);
      } catch (error) {
        notify.error(error instanceof Error ? error.message : '打开小队失败');
      }
      return;
    }
    if (platformKind === 'tools') {
      const item = platformItems.tools.find((entry) => entry.id === itemId);
      if (!item) {
        notify.warning('工具不存在或已从广场移除');
        return;
      }
      if (!requestableEmployees.length) {
        notify.warning('当前没有可管理的数字员工，请先创建员工');
        return;
      }
      const preferredAgentId = requestableEmployees.some((employee) => employee.id === agentId)
        ? agentId
        : requestableEmployees.some((employee) => employee.id === targetEmployee?.id && !targetEmployee?.is_overall)
          ? targetEmployee?.id || ''
          : requestableEmployees[0].id;
      setToolRequestItem(item);
      setToolRequestAgentId(preferredAgentId);
      setToolRequestNote('');
      return;
    }
    if (!ensureTargetEmployee()) return;
    const resourceParam = itemId ? `&resourceId=${encodeURIComponent(itemId)}` : '';
    if (platformKind === 'knowledge') navigate(`/enterprise/knowledge?add=plaza${resourceParam}`);
    if (platformKind === 'general-skills') navigate(`/enterprise/general-skills?add=plaza${resourceParam}`);
    if (platformKind === 'skills') navigate(`/enterprise/skills?add=plaza${resourceParam}`);
  }

  async function submitToolAccessRequest() {
    if (!toolRequestItem) return;
    if (!toolRequestAgentId) {
      notify.warning('请选择要使用该工具的数字员工');
      return;
    }
    const note = toolRequestNote.trim();
    if (!note) {
      notify.warning('请填写申请备注，说明为什么需要使用该工具');
      return;
    }
    const employee = agents.find((item) => item.id === toolRequestAgentId);
    setToolRequestSubmitting(true);
    try {
      await api.post(
        `/api/enterprise/tool-access-requests/tools/${encodeURIComponent(toolRequestItem.id)}`,
        {
          tenant_id: TENANT_ID,
          agent_id: toolRequestAgentId,
          note,
        },
      );
      notify.success(`已提交申请，审批通过后会绑定到「${employee?.name || '所选员工'}」`);
      setToolRequestItem(null);
      setToolRequestNote('');
    } catch (error) {
      notify.error(error instanceof Error ? error.message : '提交工具使用申请失败');
    } finally {
      setToolRequestSubmitting(false);
    }
  }

  function platformItemDeleteKey(platformKind: PlatformKind, item: PlatformItem): string {
    return `${platformKind}:${item.deleteKey || item.id}`;
  }

  function platformDeleteUrl(platformKind: PlatformKind, item: PlatformItem): string {
    const resourceKey = encodeURIComponent(item.deleteKey || item.id);
    const overallSuffix = overallAgent ? `&agent_id=${encodeURIComponent(overallAgent.id)}` : '';
    if (platformKind === 'agents') return `/api/enterprise/agents/${resourceKey}?tenant_id=${TENANT_ID}`;
    if (platformKind === 'knowledge') return `/api/enterprise/knowledge-bases/${resourceKey}?tenant_id=${TENANT_ID}${overallSuffix}`;
    if (platformKind === 'general-skills') return `/api/enterprise/general-skills/${resourceKey}?tenant_id=${TENANT_ID}${overallSuffix}`;
    if (platformKind === 'skills') return `/api/enterprise/skills/${resourceKey}?tenant_id=${TENANT_ID}${overallSuffix}`;
    return `/api/enterprise/tools/${resourceKey}?tenant_id=${TENANT_ID}${overallSuffix}`;
  }

  /** 管理员标记/取消免费员工；成功后强刷列表，并把抽屉持有的旧快照换成新对象。 */
  async function toggleAgentFreeModel(agent: AgentProfileRead, enabled: boolean) {
    setFreeModelTogglingKey(agent.id);
    try {
      await api.post<AgentProfileRead>(
        `/api/enterprise/agents/${encodeURIComponent(agent.id)}/free-model?tenant_id=${encodeURIComponent(TENANT_ID)}`,
        { enabled },
      );
      notify.success(enabled ? `已开启「${agent.name}」的免费模型` : `已关闭「${agent.name}」的免费模型`);
      // 只强刷列表的话，抽屉还拿着打开时的旧 agent 快照 → 开关会一直显示旧值，
      // 必须用新对象同步替换 detailItem（卡片列表随 setAgents 自动更新）。
      agentsCacheRef.current = null;
      const rows = await fetchAgents();
      setDetailItem((current) => {
        if (!current || current.kind !== 'agents') return current;
        const fresh = rows.find((row) => row.id === current.item.agent?.id);
        return fresh ? { kind: 'agents', item: { ...current.item, agent: fresh } } : current;
      });
    } catch (error) {
      notify.error(error instanceof Error ? error.message : '免费模型设置失败');
    } finally {
      setFreeModelTogglingKey('');
    }
  }

  async function runDelete() {    if (!confirmTarget) return;
    const { kind: platformKind, item } = confirmTarget;
    // Agent 广场对所有人只读（抽屉不暴露删除入口），这里再兜一层，防止将来误接。
    if (platformKind === 'agent-apps') {
      setConfirmTarget(null);
      return;
    }
    const key = platformItemDeleteKey(platformKind, item);
    setDeletingItemKey(key);
    try {
      if (platformKind === 'agents' && item.agent) {
        await api.post<AgentProfileRead>(
          `/api/enterprise/agents/${encodeURIComponent(item.agent.id)}/gallery:unpublish?tenant_id=${encodeURIComponent(TENANT_ID)}`,
          {},
        );
        window.dispatchEvent(new Event('ultrarag-enterprise-agent-scope-refresh'));
      } else if (platformKind === 'squads' && item.squad) {
        // 只摘广场发布标记：入口本体、成员、会话全部保留，写回列表以免卡片变空
        const next = await unpublishDispatcher(item.squad.id);
        setSquads((current) => current.map((entry) => (entry.id === next.id ? next : entry)));
        window.dispatchEvent(new Event('ultrarag-enterprise-agent-scope-refresh'));
      } else {
        await api.delete(platformDeleteUrl(platformKind, item));
      }
      notify.success(
        platformKind === 'agents'
          ? '员工已从广场下线'
          : platformKind === 'squads'
            ? '小队已从广场下架'
            : '已从广场移除',
      );
      setDetailItem((current) => (
        current && current.kind === platformKind && current.item.id === item.id ? null : current
      ));
      setConfirmTarget(null);
      await loadKindData(platformKind, { force: true });
    } catch (error) {
      notify.error(error instanceof Error
        ? error.message
        : platformKind === 'agents'
          ? '员工广场下线失败'
          : platformKind === 'squads'
            ? '小队下架失败'
            : '删除失败');
    } finally {
      setDeletingItemKey('');
    }
  }

  function navigateDetailItem(offset: -1 | 1) {
    if (!detailItem) return;
    const items = platformItems[detailItem.kind];
    const currentIndex = items.findIndex((entry) => entry.id === detailItem.item.id);
    const nextItem = items[currentIndex + offset];
    if (!nextItem) return;
    setDetailItem({ kind: detailItem.kind, item: nextItem });
  }

  function handleCreateGeneralSkill() {
    navigate('/enterprise/general-skills/new?scope=gallery');
  }

  function handleKindChange(next: TabKind) {
    setActiveKind(next);
    navigate(next === 'all' ? '/enterprise/platform' : `/enterprise/platform/${next}`);
  }

  function renderItemDrawer() {
    if (!detailItem) return null;
    const config = PLATFORM_BY_KIND.get(detailItem.kind) || PLATFORM_CONFIGS[0];
    const { item } = detailItem;
    const deleteKey = platformItemDeleteKey(detailItem.kind, item);
    const drawerItems = platformItems[detailItem.kind];
    const drawerIndex = drawerItems.findIndex((entry) => entry.id === item.id);

    if (detailItem.kind === 'agents' && item.agent) {
      const agent = item.agent;
      const detailText = agent.persona_prompt
        || agent.description
        || config.detail;
      return (
        <PlatformEmployeeDrawer
          open
          agent={agent}
          platformTitle={config.title}
          name={item.title}
          role={item.meta}
          description={item.description}
          detailText={detailText}
          stats={employeeStats(agent)}
          online={agent.status === 'active'}
          canManage={canManagePlatform}
          unpublishing={deletingItemKey === deleteKey}
          freeModelEnabled={agent.free_model_enabled === true}
          freeModelToggling={freeModelTogglingKey === agent.id}
          hasPrev={drawerIndex > 0}
          hasNext={drawerIndex >= 0 && drawerIndex < drawerItems.length - 1}
          onClose={() => setDetailItem(null)}
          onPrev={() => navigateDetailItem(-1)}
          onNext={() => navigateDetailItem(1)}
          onUnpublish={() => setConfirmTarget({ kind: detailItem.kind, item })}
          onToggleFreeModel={(enabled) => void toggleAgentFreeModel(agent, enabled)}
          onUse={() => {
            setDetailItem(null);
            void usePlatformItem(detailItem.kind, item.id);
          }}
        />
      );
    }

    return (
      <PlatformResourceDrawer
        open
        platformTitle={config.title}
        icon={PLATFORM_RESOURCE_ICON[detailItem.kind]
          ? <img src={PLATFORM_RESOURCE_ICON[detailItem.kind]} alt="" className="size-[36px] object-contain" />
          : <span className="grid size-[36px] place-items-center text-[#6d6d72]">{config.icon}</span>}
        accent={PLATFORM_ACCENT[detailItem.kind]}
        title={item.title}
        description={item.agentEntry?.description || item.description}
        badge={resourceDrawerBadge(detailItem.kind, item)}
        categoryMeta={resourceMetaField(detailItem.kind, item).value}
        categoryMetaLabel={resourceMetaField(detailItem.kind, item).label}
        detailText={resourceDetailText(detailItem.kind, item, config)}
        useLabel={config.useLabel}
        // Agent 广场对所有成员一律只读：不暴露删除/下线入口。
        canManage={detailItem.kind === 'agent-apps' ? false : canManagePlatform}
        deleting={deletingItemKey === deleteKey}
        // 「员工小队」是下架而不是删除：只摘发布标记，入口本体还在。
        deleteLabel={detailItem.kind === 'squads' ? '从广场下架' : '删除'}
        deleteIsUnpublish={detailItem.kind === 'squads'}
        hasPrev={drawerIndex > 0}
        hasNext={drawerIndex >= 0 && drawerIndex < drawerItems.length - 1}
        onClose={() => setDetailItem(null)}
        onPrev={() => navigateDetailItem(-1)}
        onNext={() => navigateDetailItem(1)}
        onDelete={detailItem.kind === 'agent-apps'
          ? undefined
          : () => setConfirmTarget({ kind: detailItem.kind, item })}
        onDownload={
          detailItem.kind === 'general-skills'
            ? () => void downloadPlazaSkillPackage(item)
            : undefined
        }
        downloading={Boolean(downloadingSkill) && detailItem.item.deleteKey === downloadingSkill}
        downloadProgress={downloadingSkill && detailItem.item.deleteKey === downloadingSkill
          ? transfer
            ? { percent: transfer.percent, receivedBytes: transfer.receivedBytes }
            : { percent: null }
          : null}
        onUse={() => {
          setDetailItem(null);
          void usePlatformItem(detailItem.kind, item.id);
        }}
      />
    );
  }

  function renderConfirm() {
    const config = confirmTarget ? PLATFORM_BY_KIND.get(confirmTarget.kind) || PLATFORM_CONFIGS[0] : null;
    // 「下线」语义的两种：员工下架、小队下架——都只摘发布标记，不删本体。
    const isUnpublish = confirmTarget?.kind === 'agents' || confirmTarget?.kind === 'squads';
    return (
      <ConfirmDialog
        open={Boolean(confirmTarget)}
        onOpenChange={(next) => { if (!next) setConfirmTarget(null); }}
        title={confirmTarget && config
          ? confirmTarget.kind === 'agents'
            ? `从广场下线员工「${confirmTarget.item.title}」？`
            : confirmTarget.kind === 'squads'
              ? `从广场下架小队「${confirmTarget.item.title}」？`
              : `删除${config.metricLabel}「${confirmTarget.item.title}」？`
          : ''}
        description={confirmTarget?.kind === 'agents'
          ? '下线后该员工不再出现在开放广场，也不能被新用户添加；员工本体及其资源、已有使用记录都会保留。'
          : confirmTarget?.kind === 'squads'
            ? '下架后该小队不再出现在开放广场；入口本体、成员配置和已有对话都会保留，可随时重新发布。'
            : '删除后该广场内容会从开放平台移除，已复制到员工侧的引用可能不再可同步。'}
        confirmText={isUnpublish ? '确认下线' : '删除'}
        loading={Boolean(confirmTarget) && deletingItemKey === (confirmTarget ? platformItemDeleteKey(confirmTarget.kind, confirmTarget.item) : '')}
        onConfirm={() => void runDelete()}
      />
    );
  }

  function renderToolRequestDialog() {
    return (
      <Dialog
        open={Boolean(toolRequestItem)}
        onOpenChange={(next) => {
          if (!next) {
            setToolRequestItem(null);
            setToolRequestNote('');
          }
        }}
      >
        <DialogContent className="flex w-[calc(100%-32px)] flex-col gap-0 overflow-hidden rounded-[16px] p-0 sm:max-w-[500px]">
          <div className="border-b border-[#ecebe7] px-[20px] py-[16px]">
            <DialogTitle className="text-[16px] font-semibold text-[#18181a]">
              申请使用工具
            </DialogTitle>
          </div>
          <div className="flex flex-col gap-[16px] px-[20px] py-[18px]">
            <div className="rounded-[12px] border border-[#ecebe7] bg-[#f2f1ee] px-[14px] py-[12px]">
              <strong className="block text-[14px] font-medium text-[#18181a]">
                {toolRequestItem?.title || ''}
              </strong>
              <p className="mt-[4px] text-[12px] leading-[1.55] text-[#6d6d72]">
                {toolRequestItem?.description || '申请审批通过后，工具会绑定到所选员工，并默认关闭。'}
              </p>
            </div>
            <div className="flex flex-col gap-[6px]">
              <label className="text-[12px] font-medium text-[#18181a]" htmlFor="tool-request-agent">
                使用该工具的数字员工
              </label>
              <UISelect value={toolRequestAgentId} onValueChange={setToolRequestAgentId}>
                <SelectTrigger id="tool-request-agent" className="h-[38px] w-full rounded-[10px] border-[0.5px] border-[#e6e4df] bg-white px-[12px] text-[13px]">
                  <SelectValue placeholder="选择数字员工" />
                </SelectTrigger>
                <SelectContent>
                  {requestableEmployees.map((employee) => (
                    <SelectItem key={employee.id} value={employee.id}>
                      {employee.name}
                    </SelectItem>
                  ))}
                </SelectContent>
              </UISelect>
            </div>
            <div className="flex flex-col gap-[6px]">
              <label className="text-[12px] font-medium text-[#18181a]" htmlFor="tool-request-note">
                申请备注
              </label>
              <Textarea
                id="tool-request-note"
                rows={4}
                value={toolRequestNote}
                onChange={(event) => setToolRequestNote(event.target.value)}
                placeholder="说明为什么需要使用这个工具，例如：销售员工需要查询客户所在城市的天气，用于安排上门拜访。"
              />
              <span className="text-[11px] leading-[1.5] text-[#6d6d72]">
                备注会展示给工具创建者，用于判断是否通过申请。
              </span>
            </div>
          </div>
          <div className="flex items-center justify-end gap-[10px] border-t border-[#ecebe7] px-[20px] py-[12px]">
            <UIButton
              variant="outline"
              onClick={() => {
                setToolRequestItem(null);
                setToolRequestNote('');
              }}
              className="h-8 rounded-[10px] border-[0.5px] border-[#e6e4df] bg-white px-5 text-[12px] font-normal text-[#6d6d72]"
            >
              取消
            </UIButton>
            <UIButton
              disabled={toolRequestSubmitting}
              onClick={() => void submitToolAccessRequest()}
              className="h-8 rounded-[10px] bg-[#18181a] px-5 text-[12px] font-normal text-white hover:bg-[#303030]"
            >
              {toolRequestSubmitting ? '提交中…' : '提交申请'}
            </UIButton>
          </div>
        </DialogContent>
      </Dialog>
    );
  }

  const config = activeKind === 'all' ? null : (PLATFORM_BY_KIND.get(activeKind) || PLATFORM_CONFIGS[0]);
  const PlatformIcon = activeKind === 'all' ? null : PLATFORM_ICON[activeKind];
  // 切 tab 时区块标题 / 信号 chips 做一次轻微错开入场（内容本体由网格波承担）
  const headerRef = useStaggerReveal<HTMLDivElement>(true, {
    selector: ':scope > *',
    replayKey: activeKind,
    y: 8,
    stagger: 45,
    duration: MOTION.base,
  });

  // 广场分类胶囊栏 + 右侧操作按钮：「全部」tab 时作为插槽传给 PlazaAllTab
  // 渲染在编辑式大标题之下（demo 同序）；其他模块 tab 仍渲染在内容区顶部。
  //
  // 胶囊栏这一行右侧原本是空的（justify-between 只有一个子元素），引流入口
  // 就落在那个空档：优先顺序是「分类胶囊 → 引流入口 → 该 tab 的操作按钮」。
  // 引流入口在「全部」tab 也显示，所以位置在 activeKind 判断之外。
  const toolbar = (
    <div className="flex flex-wrap items-center justify-between gap-[12px]">
      <div
        role="tablist"
        aria-label="广场类型"
        className="inline-flex max-w-full flex-wrap items-center gap-[2px] rounded-full border border-black/[0.06] bg-white p-[4px] shadow-[0_1px_2px_rgba(17,17,17,0.04),0_6px_20px_rgba(17,17,17,0.05)] max-[560px]:rounded-[22px]"
      >
        {tabItems.map((item) => (
          <PlatformTab
            key={item.value}
            label={item.label}
            count={item.count}
            active={item.value === activeKind}
            onSelect={() => handleKindChange(item.value)}
          />
        ))}
      </div>

      <div className="flex flex-wrap items-center justify-end gap-[10px]">
        <PlazaPromoEntry />

        {activeKind !== 'all' && (
          <div className="flex flex-wrap items-center gap-[8px]">
            {activeKind === 'general-skills' && (
              <UIButton onClick={handleCreateGeneralSkill} className="h-8 gap-1 rounded-[10px] bg-[#18181a] px-5 text-[12px] font-normal text-white hover:bg-[#303030]">
                <IconAdd className="size-3.5" />
                创建开放 Skill
              </UIButton>
            )}
            <UIButton
              variant="outline"
              onClick={() => {
                void loadKindData(activeKind, { force: true });
              }}
              disabled={loading}
              className="h-8 gap-1 rounded-[10px] border-[0.5px] border-[#e6e4df] bg-white px-5 text-[12px] font-normal text-[#6d6d72] hover:border-[#ddd9d2] hover:bg-white hover:text-[#18181a]"
            >
              <IconRefresh className={cn('size-[14px]', loading && 'animate-spin')} />
              刷新
            </UIButton>
          </div>
        )}
      </div>
    </div>
  );

  return (
    <div className="min-h-full box-border px-[48px] pt-[20px] pb-[43px] max-[900px]:px-[16px]" aria-busy={loading}>
      <AppHeader
        className="mb-[16px]"
        onLogout={onLogout}
        userName={currentUser?.username}
        title="开放广场平台"
      />

      <div className="flex flex-col gap-[20px] rounded-[20px] bg-white p-[18px_18px_24px_18px] shadow-[0_-4px_16px_0_rgba(0,0,0,0.05)]">
        {activeKind === 'all' ? (
          // 「全部」热门总览：№1 主推卡 + Top10 排行榜 + 快捷访问 + 新闻（原站点首页能力并入）；
          // 分类胶囊栏插到大标题之下，由 PlazaAllTab 统一排版。
          <PlazaAllTab key={allRefreshKey} toolbar={toolbar} />
        ) : (
        <>
        {toolbar}

        {config && PlatformIcon && (
        <>
        <div ref={headerRef} className="flex flex-col gap-[10px] px-[12px]">
          <div className="flex items-center gap-[8px] text-[#18181a]">
            <PlatformIcon className="size-[16px] shrink-0" />
            <span className="text-[18px] font-medium leading-none">{config.title}</span>
          </div>

          {config.signals.length > 0 && (
            <div className="flex flex-wrap items-center gap-[8px]">
              {config.signals.map((signal) => (
                <span
                  key={signal}
                  className="rounded-[20px] border-[0.5px] border-[#e6e4df] px-[10px] py-[3px] text-[11px] leading-[normal] text-[#6d6d72]"
                >
                  {signal}
                </span>
              ))}
            </div>
          )}
        </div>

        <div className="flex flex-col gap-[16px]">
          <div className="flex flex-wrap items-center gap-[12px]">
            <label className="flex h-[34px] w-full max-w-[360px] items-center gap-[8px] overflow-hidden rounded-[10px] border-[0.5px] border-[#e6e4df] bg-white px-[12px] transition-colors focus-within:border-[#18181a]">
              <IconSearch className="size-[14px] shrink-0 text-[#6d6d72]" />
              <input
                autoComplete="off"
                data-1p-ignore="true"
                data-lpignore="true"
                data-bwignore="true"
                value={searchText}
                placeholder={`搜索${platformCountLabel(activeKind)}`}
                onChange={(event) => setSearchText(event.target.value)}
                className="min-w-0 flex-1 border-0 bg-transparent text-[12px] text-[#18181a] outline-none placeholder:text-[#6d6d72]"
              />
            </label>

            {activeKind === 'general-skills' && (
              <div className="flex flex-wrap items-center gap-[8px]" role="group" aria-label="标签分类筛选">
                {skillCategoryChips.map((chip) => {
                  const active = skillCategoryFilter === chip.value;
                  return (
                    <button
                      key={chip.value}
                      type="button"
                      aria-pressed={active}
                      onClick={() => setSkillCategoryFilter(chip.value)}
                      className={cn(
                        'flex h-[34px] items-center gap-[6px] rounded-[10px] border-[0.5px] px-[12px] text-[12px] leading-[normal] transition-colors outline-none focus-visible:ring-2 focus-visible:ring-[#1a71ff] focus-visible:ring-offset-2',
                        active
                          ? 'border-[#1a71ff] bg-[#eef0ff] font-medium text-[#1a71ff]'
                          : 'border-[#e6e4df] bg-white font-normal text-[#4a4a4c] hover:border-[#ddd9d2] hover:bg-[#f6f7fa] hover:text-[#18181a]',
                      )}
                    >
                      {chip.label}
                      <span className={cn('text-[10px]', active ? 'text-[#1a71ff]' : 'text-[#6d6d72]')}>
                        {chip.count}
                      </span>
                    </button>
                  );
                })}
              </div>
            )}
          </div>

          {loading ? (
            <DetailSkeleton kind={activeKind} />
          ) : filteredItems.length === 0 ? (
            <div className="grid min-h-[180px] w-full place-items-center content-center gap-[10px] rounded-[18px] border border-dashed border-[#dfe4ec] bg-[#fbfcfd] px-[20px] py-[40px] text-center font-bold text-[#8b94aa]">
              <IconSearch className="size-[20px] shrink-0" />
              <span>{platformItems[activeKind].length === 0 ? '暂无开放内容' : '没有匹配的广场内容'}</span>
            </div>
          ) : activeKind === 'agents' ? (
            <RevealGroup
              className={PLATFORM_GRID_CLASS}
              itemCount={filteredItems.length}
              replayKey={activeKind}
              wave
            >
              {filteredItems.map((item) => item.agent && (
                <PlatformEmployeeCard
                  key={item.id}
                  avatar={(
                    <EmployeeAvatar
                      agent={item.agent}
                      width={66}
                      height={78}
                      fit="contain"
                      objectPosition="center bottom"
                      className="overflow-visible! rounded-none! border-0! bg-transparent! bg-none! shadow-none! after:hidden!"
                    />
                  )}
                  name={item.title}
                  role={item.meta}
                  online={item.agent.status === 'active'}
                  description={item.description}
                  stats={employeeStats(item.agent)}
                  freeBadge={item.agent.free_model_enabled === true}
                  onOpen={() => setDetailItem({ kind: activeKind, item })}
                  onUnpublish={canManagePlatform
                    ? () => setConfirmTarget({ kind: activeKind, item })
                    : undefined}
                  unpublishing={deletingItemKey === platformItemDeleteKey(activeKind, item)}
                />
              ))}
            </RevealGroup>
          ) : (
            <RevealGroup
              className={PLATFORM_GRID_CLASS}
              itemCount={filteredItems.length}
              replayKey={activeKind}
              wave
            >
              {filteredItems.map((item) => (
                // 技能广场比其它模块多一个「标签分类」tag：窄屏下标签会换行，而卡片是
                // h-[150px] + overflow-hidden，会把图标和标签裁掉。这里改成「最小 150px、
                // 内容多则长高」——宽屏（标签一行放下）时高度与原来完全一致。
                <PlatformResourceCard
                  key={item.id}
                  icon={PLATFORM_RESOURCE_ICON[activeKind]
                    ? <img src={PLATFORM_RESOURCE_ICON[activeKind]} alt="" className="size-[32px] shrink-0 object-contain" />
                    : undefined}
                  accent={PLATFORM_ACCENT[activeKind]}
                  title={item.title}
                  meta={item.meta}
                  description={item.description}
                  tags={item.tags.slice(0, activeKind === 'general-skills' ? 3 : 2)}
                  className={activeKind === 'general-skills' ? 'h-auto min-h-[150px]' : undefined}
                  onClick={() => setDetailItem({ kind: activeKind, item })}
                />
              ))}
            </RevealGroup>
          )}
        </div>
        </>
        )}
        </>
        )}
      </div>

      {renderItemDrawer()}
      {renderConfirm()}
      {renderToolRequestDialog()}

      {transfer && (
        <div aria-live="polite" className="fixed bottom-[24px] right-[24px] z-[60] w-[300px] rounded-[14px] border border-[#e4e9f2] bg-white/95 p-[14px] shadow-[0_8px_24px_rgba(0,0,0,0.12)]">
          <p className="mb-[8px] flex items-center justify-between gap-[8px] text-[12px] text-[#3d3d3f]">
            <span className="truncate">{transfer.label}</span>
            <span className="tabular-nums text-[#6d6d72]">
              {transfer.percent !== null && transfer.percent > 0
                ? `${transfer.percent}%`
                : transfer.receivedBytes
                  ? `已接收 ${(transfer.receivedBytes / 1_048_576).toFixed(1)} MB`
                  : ''}
            </span>
          </p>
          <div
            role="progressbar"
            aria-label="技能包下载进度"
            aria-valuenow={transfer.percent ?? undefined}
            aria-valuemin={0}
            aria-valuemax={100}
            className="h-[6px] w-full overflow-hidden rounded-full bg-[#eef1f7]"
          >
            <div
              className={cn(
                'h-full rounded-full bg-[#18181a] transition-[width] duration-150',
                (transfer.percent === null || transfer.percent === 0) && 'w-1/3 animate-pulse',
              )}
              style={transfer.percent !== null && transfer.percent > 0 ? { width: `${transfer.percent}%` } : undefined}
            />
          </div>
        </div>
      )}
    </div>
  );
}

function isEmptyDefaultKnowledgeBase(item: KnowledgeBaseRead): boolean {
  return item.name === '默认知识库' && item.document_count === 0 && item.bucket_count === 0 && item.chunk_count === 0;
}
