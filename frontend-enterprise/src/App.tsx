import { useCallback, useEffect, useMemo, useState, type CSSProperties } from "react";
import {
  BrowserRouter,
  Navigate,
  Route,
  Routes,
  useLocation,
  useNavigate,
} from "react-router-dom";
import { api, isAuthError, TENANT_ID } from "./api/client";
import {
  clearEnterpriseAuthSession,
  getEnterpriseAuthSession,
  isEnterpriseAdmin,
  isGalleryEmployee,
  mergeEnterpriseAuthSessionUser,
  setEnterpriseAuthSession,
  type EnterpriseAuthSession,
  type EnterpriseAuthUser,
} from "./auth";
import { finishExternalRedirectIfSignedIn } from "./auth-redirect";
import AppSidebar from "./components/AppSidebar";
import UpdateReminder from "./components/UpdateReminder";
import StaffdeckIcon from "./components/StaffdeckIcon";
import { SidebarProvider } from "@/components/ui/sidebar";
import { EnterpriseRoute } from "./enums/routes";
import { toClientDateISO } from "./lib/timezone";
import { resetUnreadNotificationCache } from "./lib/unreadNotifications";
import {
  employeeBlankMetadata,
  canAccessEmployeeAgent,
  canManageEmployeeAgent,
  canSelectCurrentEmployeeAgent,
  employeeDisplayName,
  employeeDisplayNameWithCreator,
  employeeProfile,
  preferredEmployeeAgent,
} from "./employee";
import AgentsPage from "./pages/AgentsPage";
import ChatPage from "./pages/chat/ChatPage";
import ChatGalleryPage from "./pages/chat/ChatGalleryPage";
import DashboardPage from "./pages/dashboard/DashboardPage";
import AgentAppPage from "./pages/agentApps/AgentAppPage";
import EmptyEmployeeState from "./components/EmptyEmployeeState";
import DistillPage from "./pages/DistillPage";
import GeneralSkillsPage, {
  GeneralSkillEditPage,
  GeneralSkillNewPage,
} from "./pages/GeneralSkillsPage";
import KnowledgeManagePage, { KnowledgeAddPage } from "./pages/KnowledgePage";
import LoginPage from "./pages/LoginPage";
import ShareChatPage from "./pages/ShareChatPage";
import ShareSkillPage from "./pages/ShareSkillPage";
import ModelsPage from "./pages/ModelsPage";
import RuntimeSettingsPage from "./pages/RuntimeSettingsPage";
import ScenePresetsPage from "./pages/ScenePresetsPage";
import BrowserExtensionPage from "./pages/BrowserExtensionPage";
import WechatPage from "./pages/WechatPage";
import WorkbuddyPage from "./pages/WorkbuddyPage";
import ApiKeyApprovalsPage from "./pages/ApiKeyApprovalsPage";
import OpenPlatformPage from "./pages/OpenPlatformPage";
import PlatformUpdatesPage from "./pages/PlatformUpdatesPage";
import PersonaPage from "./pages/PersonaPage";
import SkillsPage from "./pages/SkillsPage";
import ScenesPage from "./pages/scenes/ScenesPage";
import {
  ScheduledTaskEditPage,
  ScheduledTaskNewPage,
} from "./pages/dashboard/ScheduledTasksTab";
import ToolsPage, {
  McpServerEditPage,
  McpServerNewPage,
  ToolEditPage,
  ToolNewPage,
  ToolTestPage,
} from "./pages/ToolsPage";
import ToolSwaggerImportPage from "./pages/ToolSwaggerImportPage";
import { useIsMobile } from "./hooks/use-mobile";
import {
  Dialog,
  DialogContent,
  DialogTitle,
  Input,
  Select as UISelect,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
  Textarea,
} from "@/components/ui";
import { Button as UIButton } from "@/components/ui/button";
import { Toaster } from "@/components/ui/sonner";
import { TooltipProvider } from "@/components/ui/tooltip";
import { notify } from "@/components/ui/app-toast";
import {
  emitAgentRosterRefresh,
  emitAgentScopeChange,
  ENTERPRISE_AGENT_STORAGE_KEY,
  isTeamScope,
  onAgentRosterRefresh,
  persistSharedAgentScope,
} from "@/lib/agent-scope-storage";
import { cn } from "@/lib/utils";
import { useRouteReveal } from "./lib/motion";
import {
  SELECT_TRIGGER_CLASS,
  DIALOG_CANCEL_BUTTON_CLASS,
  DIALOG_FOOTER_CLASS,
  DIALOG_PRIMARY_BUTTON_CLASS,
} from "@/lib/enterprise-ui";
import type { AgentProfileRead, ModelConfigRead } from "./types";
import {
  listDispatchers,
  type DispatcherRead,
} from "@/lib/dispatcher";
import {
  isDispatcherScopeId,
  rememberDispatcherScopeIds,
} from "@/lib/dispatcher-scope";
import { useI18n } from "./i18n";

const ENTERPRISE_SIDEBAR_STORAGE_KEY = "ultrarag_enterprise_sidebar_expanded";
const MODEL_CONFIGS_UPDATED_EVENT = "ultrarag-enterprise-model-configs-updated";
type AgentCreateMode = "copy" | "blank";

/**
 * 这些是「创建/编辑动作页」，不是某个员工的资源清单页。
 *
 * 它们虽然挂在 /enterprise/general-skills、/enterprise/tools 下面，但作用域是
 * **当前账号**（技能广场 / 个人工具），不随左下角选中的员工变。判断时要把它们
 * 从「员工专属页」里摘出来，否则两条基于路径前缀的守卫会误伤：
 * - 员工小队作用域下点「创建技能/新建工具」被 `<Navigate>` 送回档案页（真实回归 bug）；
 * - 一个员工都没有时点「新建知识库」撞上「还没有数字员工」引导页。
 */
function isCreateOrEditRoute(pathname: string): boolean {
  const rest = pathname.replace(/^\/enterprise\/?/, "").replace(/\/+$/, "");
  if (!rest) return false;
  return /(^|\/)(new|edit|import|test)(\/|$)/.test(rest);
}

type AgentCreateFormState = {
  name: string;
  description: string;
  roleName: string;
  sourceMode: AgentCreateMode;
  copyFromAgentId: string;
};

const EMPTY_AGENT_FORM: AgentCreateFormState = {
  name: "",
  description: "",
  roleName: "",
  sourceMode: "copy",
  copyFromAgentId: "",
};

function Shell({
  auth,
  onLogout,
}: {
  auth: EnterpriseAuthSession;
  onLogout: () => void;
}) {
  const navigate = useNavigate();
  const location = useLocation();
  const { t } = useI18n();
  // 路由切换时给内容区一次淡入，避免页面「硬切」。仅动 opacity，
  // 不加 transform，以免给页面里的 fixed/sticky 元素创建包含块。
  const contentRef = useRouteReveal<HTMLDivElement>(location.pathname);
  const [agents, setAgents] = useState<AgentProfileRead[]>([]);
  const [agentsLoaded, setAgentsLoaded] = useState(false);
  /**
   * 多智能体不在 `/api/enterprise/agents` 里（后端按设计排除，见 list_agents），
   * 所以侧栏的「当前作用域」不能只看 agents —— 必须单独拿一份 dispatchers，
   * 否则选中多智能体时左下角会退化成「未选择 / -」，或被兜底改写成别的员工。
   */
  const [dispatchers, setDispatchers] = useState<DispatcherRead[]>([]);
  const [selectedAgentId, setSelectedAgentId] = useState(
    () => window.localStorage.getItem(ENTERPRISE_AGENT_STORAGE_KEY) || "",
  );
  const [sidebarExpanded, setSidebarExpanded] = useState(() => {
    const stored = window.localStorage.getItem(ENTERPRISE_SIDEBAR_STORAGE_KEY);
    return stored == null ? true : stored === "1";
  });
  const [agentCreateOpen, setAgentCreateOpen] = useState(false);
  const [agentForm, setAgentForm] =
    useState<AgentCreateFormState>(EMPTY_AGENT_FORM);
  const [modelConfigs, setModelConfigs] = useState<ModelConfigRead[]>([]);
  const [modelConfigsLoaded, setModelConfigsLoaded] = useState(false);
  const isMobile = useIsMobile();
  const isAdmin = isEnterpriseAdmin(auth.user);
  const accountRoleLabel = isAdmin ? "管理员" : "";
  const isDistillRoute = location.pathname === "/enterprise/skills/distill";
  // 开放广场平台命中 /enterprise/platform 与 /enterprise/platform/:kind。
  // 注意 /enterprise/platform-updates 也以该串开头，必须按路径段边界判断，
  // 否则「平台更新内容」会被误高亮成「开放广场平台」。
  const isOpenPlatformRoute =
    location.pathname === "/enterprise/platform" ||
    location.pathname.startsWith("/enterprise/platform/");
  const selected =
    location.pathname === "/enterprise" || isOpenPlatformRoute
      ? "/enterprise/platform"
        : location.pathname.startsWith("/enterprise/knowledge")
          ? "/enterprise/knowledge"
          : location.pathname.startsWith("/enterprise/scenes")
            ? "/enterprise/scenes"
            : location.pathname.startsWith("/enterprise/general-skills")
            ? "/enterprise/general-skills"
            : location.pathname.startsWith("/enterprise/tools")
              ? "/enterprise/tools"
              : location.pathname.startsWith("/enterprise/squads")
                ? "/enterprise/squads"
                : location.pathname.startsWith("/enterprise/scheduled-tasks")
                ? "/enterprise/scheduled-tasks"
                : isDistillRoute
                  ? "/enterprise/skills"
                  : location.pathname;
  const isAgentRosterRoute = location.pathname.startsWith("/enterprise/agents");
  const [lastDistillSearch, setLastDistillSearch] = useState(() =>
    isDistillRoute ? location.search : "",
  );
  const distillSearch = isDistillRoute ? location.search : lastDistillSearch;
  const distillSearchParams = useMemo(
    () => new URLSearchParams(distillSearch),
    [distillSearch],
  );

  useEffect(() => {
    if (isDistillRoute) {
      setLastDistillSearch(location.search);
    }
  }, [isDistillRoute, location.search]);

  useEffect(() => {
    loadAgents();
  }, []);

  const loadModelConfigs = useCallback(() => {
    return api
      .get<ModelConfigRead[]>(`/api/enterprise/model-configs?tenant_id=${TENANT_ID}`)
      .then((items) => {
        setModelConfigs(items);
        setModelConfigsLoaded(true);
      })
      .catch(() => {
        setModelConfigs([]);
        setModelConfigsLoaded(false);
      });
  }, []);

  useEffect(() => {
    void loadModelConfigs();
  }, [loadModelConfigs]);

  useEffect(() => {
    const onModelConfigsUpdated = (event: Event) => {
      const rows = (event as CustomEvent<{ models?: ModelConfigRead[] }>).detail?.models;
      if (rows) {
        setModelConfigs(rows);
        setModelConfigsLoaded(true);
      } else {
        void loadModelConfigs();
      }
    };
    window.addEventListener(MODEL_CONFIGS_UPDATED_EVENT, onModelConfigsUpdated);
    return () => window.removeEventListener(MODEL_CONFIGS_UPDATED_EVENT, onModelConfigsUpdated);
  }, [loadModelConfigs]);

  // Auto-collapse the sidebar on small screens; restore the saved preference on desktop.
  useEffect(() => {
    if (isMobile) {
      setSidebarExpanded(false);
    } else {
      const stored = window.localStorage.getItem(
        ENTERPRISE_SIDEBAR_STORAGE_KEY,
      );
      setSidebarExpanded(stored == null ? true : stored === "1");
    }
  }, [isMobile]);

  useEffect(() => {
    const onAgentRefresh = () => {
      void loadAgents();
    };
    return onAgentRosterRefresh(onAgentRefresh);
  }, []);

  useEffect(() => {
    const onScopeChange = (event: Event) => {
      const nextAgentId =
        (event as CustomEvent<{ agentId?: string }>).detail?.agentId ||
        window.localStorage.getItem(ENTERPRISE_AGENT_STORAGE_KEY) ||
        "";
      if (nextAgentId && !isTeamScope(nextAgentId)) {
        persistSharedAgentScope(nextAgentId, auth.user.id);
        const knownSelectableAgent = agents.some(
          (item) => item.id === nextAgentId && canUseAgentScope(item),
        );
        if (!knownSelectableAgent) void loadAgents(nextAgentId);
      }
      setSelectedAgentId(nextAgentId);
    };
    window.addEventListener(
      "ultrarag-enterprise-agent-scope-change",
      onScopeChange,
    );
    return () =>
      window.removeEventListener(
        "ultrarag-enterprise-agent-scope-change",
        onScopeChange,
      );
  }, [agents, auth.user.id]);

  useEffect(() => {
    const onCreateAgent = () => openCreateAgentModal();
    window.addEventListener("ultrarag-enterprise-agent-create", onCreateAgent);
    return () =>
      window.removeEventListener(
        "ultrarag-enterprise-agent-create",
        onCreateAgent,
      );
  }, []);

  function loadAgents(preferredAgentId = "") {
    return Promise.all([
      api.get<AgentProfileRead[]>(`/api/enterprise/agents?tenant_id=${TENANT_ID}`),
      // 多智能体是独立接口：这里的失败不能拖垮员工列表，故各自 catch
      listDispatchers().catch(() => [] as DispatcherRead[]),
    ])
      .then(([rows, dispatcherRows]) => {
        setAgents(rows);
        setDispatchers(dispatcherRows);
        // 同步缓存「哪些 id 是员工小队」：本页与其它页面（知识库作用域解析、档案页
        // 兜底、路由守卫）都靠它判断，不能等这份异步列表。
        rememberDispatcherScopeIds(dispatcherRows.map((item) => item.id));
        const dispatcherIds = new Set(dispatcherRows.map((item) => item.id));
        const selectableRows = rows.filter((item) => canUseAgentScope(item));
        setSelectedAgentId((current) => {
          // 历史残留的 team: 作用域不属于员工花名册；保持原值，别被兜底改写。
          if (isTeamScope(current)) return current;
          const requestedAgentId = preferredAgentId || current;
          if (
            requestedAgentId &&
            selectableRows.some((item) => item.id === requestedAgentId)
          ) {
            persistSharedAgentScope(requestedAgentId, auth.user.id);
            return requestedAgentId;
          }
          // 多智能体作用域是合法的，绝不能被「挑一个员工」的兜底覆盖掉
          // —— 否则用户点进多智能体，页面上却显示别人的档案。
          if (requestedAgentId && dispatcherIds.has(requestedAgentId)) {
            persistSharedAgentScope(requestedAgentId, auth.user.id);
            return requestedAgentId;
          }
          const manageableRows = selectableRows.filter((item) =>
            canManageEmployeeAgent(item, auth.user),
          );
          const next = isAdmin
            ? preferredEmployeeAgent(selectableRows)?.id || ""
            : preferredEmployeeAgent(manageableRows)?.id ||
              preferredEmployeeAgent(selectableRows)?.id ||
              "";
          if (next) {
            persistSharedAgentScope(next, auth.user.id);
            if (next !== current) {
              emitAgentScopeChange(next);
            }
          }
          return next;
        });
      })
      .catch(() => {
        setAgents([]);
        setDispatchers([]);
      })
      .finally(() => setAgentsLoaded(true));
  }

  function canUseAgentScope(agent: AgentProfileRead): boolean {
    return canSelectCurrentEmployeeAgent(agent, auth.user, { activeOnly: true });
  }

  function changeAgentScope(agentId: string) {
    setSelectedAgentId(agentId);
    persistSharedAgentScope(agentId, auth.user.id);
    emitAgentScopeChange(agentId);
  }

  function handleSidebarOpenChange(open: boolean) {
    setSidebarExpanded(open);
    window.localStorage.setItem(
      ENTERPRISE_SIDEBAR_STORAGE_KEY,
      open ? "1" : "0",
    );
  }

  const scopeAgents = agents.filter(canUseAgentScope);
  const hasUsableModelConfig = modelConfigs.some((item) => item.enabled);
  const showModelSetupNotice = modelConfigsLoaded && !hasUsableModelConfig;
  const modelSetupNoticeText = isAdmin
    ? t("还没有可用模型配置，数字员工暂不能调用模型。请先完成模型配置。")
    : t("当前账号还没有可用模型，数字员工暂不能调用模型。请在「模型配置」中完成配置。");
  const selectedAgent = scopeAgents.find((item) => item.id === selectedAgentId);
  const sidebarAgent = selectedAgent;
  /** 当前作用域是多智能体时，它是谁 —— 侧栏/折叠态/页头都靠它判断，不能靠 agents。 */
  const sidebarDispatcher =
    dispatchers.find((item) => item.id === selectedAgentId) || null;
  const selectedIsDispatcher = Boolean(sidebarDispatcher);
  // Routes that operate on a specific employee; show the empty guide when none exist.
  const EMPLOYEE_SCOPED_PREFIXES = [
    "/enterprise/dashboard",
    "/enterprise/scheduled-tasks",
    "/enterprise/memories",
    "/enterprise/feedback",
    "/enterprise/knowledge",
    "/enterprise/scenes",
    "/enterprise/skills",
    "/enterprise/tools",
  ];
  const hasEmployees = scopeAgents.some((item) => !item.is_overall);
  const isEmployeeScopedRoute =
    !isCreateOrEditRoute(location.pathname) &&
    EMPLOYEE_SCOPED_PREFIXES.some((prefix) =>
      location.pathname.startsWith(prefix),
    );
  const showEmployeeEmptyState =
    agentsLoaded && !hasEmployees && isEmployeeScopedRoute;
  /**
   * 多智能体不配知识库/技能/SOP/工具。若它还停在这类员工专属页上（收藏链接、
   * 旧会话回退、浏览器后退），页面会显示「这个员工的空资源」，与左下角自相矛盾。
   * 统一送回它的档案页 —— 那一页有成员、规则、兜底、模型，是它唯一成立的主页。
   *
   * 但「新建/编辑/导入」这类动作页不属于任何员工（作用域是当前账号的技能广场 /
   * 个人工具），不能被送回去 —— 否则员工小队作用域下点任何「新建」都跳档案页。
   */
  const DISPATCHER_UNSUPPORTED_PREFIXES = [
    "/enterprise/knowledge",
    "/enterprise/skills",
    "/enterprise/general-skills",
    "/enterprise/tools",
    "/enterprise/scenes",
    "/enterprise/memories",
  ];
  const dispatcherOnUnsupportedRoute =
    !isCreateOrEditRoute(location.pathname) &&
    // 用同步判定而不是 `dispatchers.some(...)`：那份列表要等远程 PG 往返（冷启动
    // 实测 3~8s），等它回来之前守卫恒 false → 先渲染出员工页/别人的档案再跳走。
    // 首次访问（缓存为空）仍回退到已加载的列表，行为不变。
    (isDispatcherScopeId(selectedAgentId) ||
      Boolean(dispatchers.some((item) => item.id === selectedAgentId))) &&
    DISPATCHER_UNSUPPORTED_PREFIXES.some((prefix) =>
      location.pathname.startsWith(prefix),
    );
  const sourceAgents = agents.filter((item) =>
    canAccessEmployeeAgent(item, auth.user, {
      activeOnly: true,
      includeOverall: isAdmin,
    }),
  );
  const selectedAgentName = sidebarDispatcher
    ? sidebarDispatcher.name
    : selectedAgent
      ? employeeDisplayName(selectedAgent)
      : "未选择";
  const selectedAgentCaption = sidebarDispatcher
    ? "员工小队"
    : selectedAgent
      ? selectedAgent.is_overall
        ? "开放广场"
        : employeeProfile(selectedAgent).roleName
      : "-";
  function openCreateAgentModal() {
    setAgentForm({
      ...EMPTY_AGENT_FORM,
      copyFromAgentId: (isTeamScope(selectedAgentId) ? "" : selectedAgentId) || sourceAgents[0]?.id || "",
    });
    setAgentCreateOpen(true);
  }

  async function saveAgentCreateModal() {
    const name = agentForm.name.trim();
    if (!name) {
      notify.error("请填写数字员工姓名");
      return;
    }
    const isBlankOnboarding = agentForm.sourceMode === "blank";
    const sourceAgent = agentForm.copyFromAgentId
      ? sourceAgents.find((item) => item.id === agentForm.copyFromAgentId)
      : undefined;
    const sourceMetadata =
      !isBlankOnboarding && sourceAgent?.metadata ? sourceAgent.metadata : {};
    const sourceRoleName =
      sourceAgent && !sourceAgent.is_overall
        ? employeeProfile(sourceAgent).roleName
        : "";
    const roleName =
      agentForm.roleName.trim() ||
      (!isBlankOnboarding ? sourceRoleName : "") ||
      "待补充职位";
    const description =
      agentForm.description.trim() ||
      (!isBlankOnboarding
        ? sourceAgent?.description ||
          String(sourceMetadata.system_prompt_summary || "")
        : "") ||
      "";
    const baseMetadata = {
      ...sourceMetadata,
      system_prompt_summary: description,
      owner_user_id: auth.user.id,
      owner_username: auth.user.username,
      owner_display_name: auth.user.display_name || auth.user.username,
      created_by_user_id: auth.user.id,
      created_by_username: auth.user.username,
      created_by: auth.user.username,
      created_by_display_name: auth.user.display_name || auth.user.username,
      creator_name: auth.user.username,
      role_key: "",
      role_name: roleName,
      onboarded_at: toClientDateISO(new Date()),
      blank_onboarding: isBlankOnboarding,
    };
    try {
      const created = await api.post<AgentProfileRead>(
        "/api/enterprise/agents",
        {
          tenant_id: TENANT_ID,
          name,
          description,
          source_mode: agentForm.sourceMode,
          copy_from_agent_id:
            agentForm.sourceMode === "copy"
              ? agentForm.copyFromAgentId || undefined
              : undefined,
          metadata: isBlankOnboarding
            ? employeeBlankMetadata(baseMetadata)
            : baseMetadata,
        },
      );
      // 广播「花名册已变更」而不是只刷新本组件：员工列表是各页各自拉取的
      // （数字员工页 / 员工广场），只更新 App 自己的 agents 会让已挂载的页面
      // 一直显示 mount 时的旧快照。App 自己也订阅了该事件，故这里无需重复拉取。
      emitAgentRosterRefresh();
      changeAgentScope(created.id);
      setAgentCreateOpen(false);
      notify.success("数字员工创建成功");
    } catch (error) {
      notify.error(error instanceof Error ? error.message : "创建数字员工失败");
    }
  }

  return (
    <SidebarProvider
      open={sidebarExpanded}
      onOpenChange={handleSidebarOpenChange}
      style={
        {
          "--sidebar-width": "220px",
          "--sidebar-width-icon": "72px",
        } as CSSProperties
      }
      className={`app-shell ${sidebarExpanded ? "sidebar-expanded" : "sidebar-collapsed"} ${isAgentRosterRoute ? "is-agent-roster" : ""}`}
    >
      <AppSidebar
        selected={selected}
        onNavigate={navigate}
        isAdmin={isAdmin}
        sidebarAgent={sidebarAgent}
        sidebarDispatcher={sidebarDispatcher}
        scopeAgents={scopeAgents}
        scopeDispatchers={dispatchers}
        selectedAgentId={selectedAgentId}
        onSelectAgent={(agentId) => {
          if (agentId !== selectedAgentId) changeAgentScope(agentId);
          navigate(EnterpriseRoute.Dashboard);
        }}
        onOpenChat={() => {
          navigate(EnterpriseRoute.Gallery);
        }}
        modelSetupAttention={isAdmin && showModelSetupNotice}
        scopeLoading={!agentsLoaded}
      />
      <div className="flex min-h-0 min-w-0 flex-1 flex-col">
        <div className="sd1-content-island" data-island="double">
        <div
          ref={contentRef}
          className={`content flex-1 ${isDistillRoute ? "flex min-h-0 flex-col overflow-hidden p-0!" : ""} ${selected === "/enterprise/dashboard" ? "sd1-dashboard-content" : ""} ${selected !== "/enterprise/dashboard" && !isDistillRoute ? "sd1-management-content" : ""}`}
        >
          {showModelSetupNotice && (
            <div className="mx-[24px] mt-[18px] mb-[10px] flex shrink-0 flex-col items-start justify-between gap-[12px] rounded-[12px] border border-[#f3d28b] bg-[#fff8e8] px-[18px] py-[12px] text-[#6f4500] shadow-[0_8px_24px_rgba(92,62,0,0.08)] sm:flex-row sm:items-center">
              <div className="flex min-w-0 items-center gap-[10px]">
                <span className="flex size-[28px] shrink-0 items-center justify-center rounded-[8px] bg-[#ffe7ad] text-[#8a4b00]">
                  <StaffdeckIcon name="model" className="size-[15px]" />
                </span>
                <span className="min-w-0 text-[13px] leading-[20px]">{modelSetupNoticeText}</span>
              </div>
              {isAdmin && (
                <UIButton
                  type="button"
                  size="sm"
                  onClick={() => navigate(EnterpriseRoute.Models)}
                  className="h-[32px] shrink-0 rounded-[8px] bg-[#1a71ff] px-[12px] text-[12px] text-white hover:bg-[#0f5ed7]"
                >
                  {t("去配置")}
                </UIButton>
              )}
            </div>
          )}
          <div
            className={
              isDistillRoute
                ? "persistent-distill active flex min-h-0 flex-1 flex-col"
                : "persistent-distill hidden"
            }
          >
            <DistillPage
              active={isDistillRoute}
              searchParamsOverride={distillSearchParams}
              currentUser={auth.user}
              onLogout={onLogout}
            />
          </div>
          {!isDistillRoute && showEmployeeEmptyState && (
            <EmptyEmployeeState
              isAdmin={isAdmin}
              onCreate={openCreateAgentModal}
              onBrowsePlatform={() => navigate(EnterpriseRoute.Platform)}
            />
          )}
          {!isDistillRoute && !showEmployeeEmptyState && dispatcherOnUnsupportedRoute && (
            <Navigate to={EnterpriseRoute.Dashboard} replace />
          )}
          {!isDistillRoute && !showEmployeeEmptyState && !dispatcherOnUnsupportedRoute && (
            <Routes>
              <Route
                path="/enterprise"
                element={<Navigate to={EnterpriseRoute.Platform} replace />}
              />
              {/* 站点首页已下线（2026-10-13）：首页能力（热门总览/快捷访问/新闻）并入开放广场「全部」tab */}
              <Route
                path={EnterpriseRoute.Home}
                element={<Navigate to={EnterpriseRoute.Platform} replace />}
              />
              {/* 旧广场首页链接一并落到广场 */}
              <Route
                path="/enterprise/platform/home"
                element={<Navigate to={EnterpriseRoute.Platform} replace />}
              />
              <Route
                path="/enterprise/platform"
                element={
                  <OpenPlatformPage
                    currentUser={auth.user}
                    isAdmin={isAdmin}
                    onLogout={onLogout}
                  />
                }
              />
              <Route
                path="/enterprise/platform/:kind"
                element={
                  <OpenPlatformPage
                    currentUser={auth.user}
                    isAdmin={isAdmin}
                    onLogout={onLogout}
                  />
                }
              />
              <Route
                path="/enterprise/platform-updates"
                element={
                  <PlatformUpdatesPage
                    currentUser={auth.user}
                    onLogout={onLogout}
                  />
                }
              />
              <Route
                path="/enterprise/dashboard"
                element={
                  <DashboardPage
                    currentUser={auth.user}
                    isAdmin={isAdmin}
                    onLogout={onLogout}
                  />
                }
              />
              <Route
                path="/enterprise/agents"
                element={
                  <AgentsPage
                    currentUser={auth.user}
                    isAdmin={isAdmin}
                    onCreateAgent={openCreateAgentModal}
                    onLogout={onLogout}
                  />
                }
              />
              <Route
                path="/enterprise/squads"
                element={
                  <AgentsPage
                    currentUser={auth.user}
                    isAdmin={isAdmin}
                    onLogout={onLogout}
                    mode="dispatchers"
                  />
                }
              />
              <Route
                path="/enterprise/memories"
                element={
                  <DashboardPage
                    currentUser={auth.user}
                    isAdmin={isAdmin}
                    profileTab="memories"
                    onLogout={onLogout}
                  />
                }
              />
              <Route
                path="/enterprise/knowledge"
                element={
                  <DashboardPage
                    currentUser={auth.user}
                    isAdmin={isAdmin}
                    profileTab="knowledge"
                    onLogout={onLogout}
                  />
                }
              />
              <Route
                path="/enterprise/scenes"
                element={
                  <DashboardPage
                    currentUser={auth.user}
                    isAdmin={isAdmin}
                    profileTab="scenes"
                    onLogout={onLogout}
                  />
                }
              />
              <Route
                path="/enterprise/knowledge/new"
                element={
                  <KnowledgeAddPage
                    currentUser={auth.user}
                    onLogout={onLogout}
                  />
                }
              />
              <Route
                path="/enterprise/feedback"
                element={
                  <DashboardPage
                    currentUser={auth.user}
                    isAdmin={isAdmin}
                    profileTab="logs"
                    onLogout={onLogout}
                  />
                }
              />
              <Route
                path="/enterprise/scheduled-tasks"
                element={
                  <DashboardPage
                    currentUser={auth.user}
                    isAdmin={isAdmin}
                    profileTab="scheduled"
                    onLogout={onLogout}
                  />
                }
              />
              <Route
                path="/enterprise/scheduled-tasks/new"
                element={
                  <ScheduledTaskNewPage
                    currentUser={auth.user}
                    onLogout={onLogout}
                  />
                }
              />
              <Route
                path="/enterprise/scheduled-tasks/:taskId/edit"
                element={
                  <ScheduledTaskEditPage
                    currentUser={auth.user}
                    onLogout={onLogout}
                  />
                }
              />
              <Route
                path="/enterprise/skills"
                element={
                  <DashboardPage
                    currentUser={auth.user}
                    isAdmin={isAdmin}
                    profileTab="sop"
                    onLogout={onLogout}
                  />
                }
              />
              <Route
                path="/enterprise/general-skills"
                element={
                  <DashboardPage
                    currentUser={auth.user}
                    isAdmin={isAdmin}
                    profileTab="skills"
                    onLogout={onLogout}
                  />
                }
              />
              <Route
                path="/enterprise/general-skills/new"
                element={
                  <GeneralSkillNewPage
                    currentUser={auth.user}
                    onLogout={onLogout}
                  />
                }
              />
              <Route
                path="/enterprise/general-skills/:slug/edit"
                element={
                  <GeneralSkillEditPage
                    currentUser={auth.user}
                    onLogout={onLogout}
                  />
                }
              />
              <Route
                path="/enterprise/accounts"
                // 账号管理已并入 API Key 审批页（用户管理 tab）；旧地址保留一层重定向，兼容收藏链接
                element={<Navigate to={EnterpriseRoute.ApiKeyApprovals} replace />}
              />
              <Route
                path="/enterprise/models"
                element={<ModelsPage currentUser={auth.user} onLogout={onLogout} />}
              />
              <Route
                path="/enterprise/runtime-settings"
                element={
                  isAdmin ? (
                    <RuntimeSettingsPage currentUser={auth.user} />
                  ) : (
                    <Navigate to={EnterpriseRoute.Platform} replace />
                  )
                }
              />
              <Route
                path="/enterprise/scene-presets"
                // 超管专属：这页改的是全局参数（按钮文案/兜底文案/匹配默认值），
                // 一改影响全租户所有场景，普通用户不该进来
                element={
                  isAdmin ? (
                    <ScenePresetsPage currentUser={auth.user} />
                  ) : (
                    <Navigate to={EnterpriseRoute.Platform} replace />
                  )
                }
              />
              <Route
                path="/enterprise/browser-extension"
                element={
                  <BrowserExtensionPage currentUser={auth.user} onLogout={onLogout} />
                }
              />
              <Route
                path="/enterprise/wechat"
                element={<WechatPage currentUser={auth.user} onLogout={onLogout} />}
              />
              <Route
                path={EnterpriseRoute.Workbuddy}
                element={<WorkbuddyPage currentUser={auth.user} />}
              />
              <Route
                path="/enterprise/api-key-approvals"
                element={
                  isAdmin ? (
                    <ApiKeyApprovalsPage currentUser={auth.user} onLogout={onLogout} />
                  ) : (
                    <Navigate to={EnterpriseRoute.Platform} replace />
                  )
                }
              />
              <Route
                path="/enterprise/decision-assistant"
                // 决策助手已移入 Agent 广场清单；旧地址保留一层重定向，兼容收藏链接与引导文案
                element={<Navigate to="/enterprise/agent-apps/decision-assistant" replace />}
              />
              <Route
                path="/enterprise/agent-apps/:entryId"
                element={
                  <AgentAppPage
                    currentUser={auth.user}
                    onLogout={onLogout}
                  />
                }
              />
              <Route
                path="/enterprise/ai-reviewer"
                // AI CodeReviewer 已移入 Agent 广场清单（adminOnly 条目）；旧地址保留一层重定向，
                // 管理员可见性由 AgentAppPage 里的 adminOnly 守卫兜底
                element={<Navigate to="/enterprise/agent-apps/code-reviewer" replace />}
              />
              <Route
                path="/enterprise/tools"
                element={
                  <DashboardPage
                    currentUser={auth.user}
                    isAdmin={isAdmin}
                    profileTab="tools"
                    onLogout={onLogout}
                  />
                }
              />
              <Route
                path="/enterprise/tools/new"
                element={
                  <ToolNewPage currentUser={auth.user} onLogout={onLogout} />
                }
              />
              <Route
                path="/enterprise/tools/mcp/new"
                element={
                  <McpServerNewPage
                    currentUser={auth.user}
                    onLogout={onLogout}
                  />
                }
              />
              <Route
                path="/enterprise/tools/mcp/:serverId/edit"
                element={
                  <McpServerEditPage
                    currentUser={auth.user}
                    onLogout={onLogout}
                  />
                }
              />
              <Route
                path="/enterprise/tools/import/swagger"
                element={
                  <ToolSwaggerImportPage
                    currentUser={auth.user}
                    onLogout={onLogout}
                  />
                }
              />
              <Route
                path="/enterprise/tools/:toolId/edit"
                element={
                  <ToolEditPage currentUser={auth.user} onLogout={onLogout} />
                }
              />
              <Route
                path="/enterprise/tools/:toolId/test"
                element={
                  <ToolTestPage currentUser={auth.user} onLogout={onLogout} />
                }
              />
              <Route
                path="/enterprise/persona"
                element={<PersonaPage />}
              />
              <Route
                path="*"
                element={<Navigate to="/enterprise/dashboard" replace />}
              />
            </Routes>
          )}
        </div>
        </div>
      </div>
      <Dialog open={agentCreateOpen} onOpenChange={setAgentCreateOpen}>
        <DialogContent className="flex max-h-[calc(100dvh-32px)] w-[calc(100%-32px)] flex-col gap-0 overflow-hidden rounded-[16px] p-0 sm:max-w-[520px]">
          <DialogTitle className="shrink-0 px-[24px] py-[16px] text-[16px] font-semibold text-foreground">
            新建数字员工
          </DialogTitle>
          <div className="agent-editor-form min-h-0 flex-1 overflow-y-auto px-[24px] pb-[16px]">
            <label>
              创建方式
              <div className="inline-flex w-fit gap-[4px] rounded-[10px] border border-border p-[2px]">
                {[
                  { label: "从广场复制", value: "copy" as const },
                  { label: "从空白开始", value: "blank" as const },
                ].map((option) => (
                  <button
                    key={option.value}
                    type="button"
                    className={cn(
                      "rounded-[8px] px-[14px] py-[5px] text-[13px] font-medium transition-colors",
                      agentForm.sourceMode === option.value
                        ? "bg-[#18181a] text-white"
                        : "text-[#55555a] hover:text-foreground",
                    )}
                    onClick={() =>
                      setAgentForm((prev) => ({
                        ...prev,
                        sourceMode: option.value,
                        copyFromAgentId:
                          option.value === "blank" ? "" : prev.copyFromAgentId,
                      }))
                    }
                  >
                    {option.label}
                  </button>
                ))}
              </div>
            </label>
            <label>
              职位
              <Input
                value={agentForm.roleName}
                onChange={(event) =>
                  setAgentForm((prev) => ({
                    ...prev,
                    roleName: event.target.value,
                  }))
                }
                placeholder="例如 研发工程师、财务助理"
              />
            </label>
            <div className="grid content-start gap-[6px]">
            {agentForm.sourceMode === "copy" && (
              <label>
                复制来源
                <UISelect
                  value={agentForm.copyFromAgentId || undefined}
                  onValueChange={(value) =>
                    setAgentForm((prev) => {
                      const nextSource = sourceAgents.find(
                        (item) => item.id === value,
                      );
                      return {
                        ...prev,
                        copyFromAgentId: value,
                        roleName:
                          prev.roleName ||
                          (nextSource && !nextSource.is_overall
                            ? employeeProfile(nextSource).roleName
                            : ""),
                      };
                    })
                  }
                >
                  <SelectTrigger className={cn(SELECT_TRIGGER_CLASS, "w-full")}>
                    <SelectValue placeholder="选择复制来源" />
                  </SelectTrigger>
                  <SelectContent>
                    {sourceAgents.map((agent) => (
                      <SelectItem key={agent.id} value={agent.id}>
                        {agent.is_overall
                          ? "开放广场"
                          : `${employeeDisplayNameWithCreator(agent)} · ${employeeProfile(agent).roleName}${isGalleryEmployee(agent) ? " · 广场" : ""}`}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </UISelect>
              </label>
            )}
            {agentForm.sourceMode === "blank" && (
              <div className="agent-definition-note">
                从空白开始创建，不继承任何已有配置。
              </div>
            )}
            </div>
            <label>
              数字员工姓名
              <Input
                value={agentForm.name}
                onChange={(event) =>
                  setAgentForm((prev) => ({
                    ...prev,
                    name: event.target.value,
                  }))
                }
              />
            </label>
            <label>
              岗位描述
              <Textarea
                rows={3}
                value={agentForm.description}
                onChange={(event) =>
                  setAgentForm((prev) => ({
                    ...prev,
                    description: event.target.value,
                  }))
                }
                placeholder="概括这个数字员工的岗位边界、服务风格和执行重点"
              />
            </label>
          </div>
          <div className={cn(DIALOG_FOOTER_CLASS, "shrink-0 border-t border-border")}>
            <UIButton
              variant="outline"
              className={DIALOG_CANCEL_BUTTON_CLASS}
              onClick={() => setAgentCreateOpen(false)}
            >
              取消
            </UIButton>
            <UIButton
              className={DIALOG_PRIMARY_BUTTON_CLASS}
              onClick={() => void saveAgentCreateModal()}
            >
              创建
            </UIButton>
          </div>
        </DialogContent>
      </Dialog>
    </SidebarProvider>
  );
}

function AuthedApp({
  auth,
  onLogout,
}: {
  auth: EnterpriseAuthSession;
  onLogout: () => void;
}) {
  const location = useLocation();
  if (location.pathname === "/") {
    // 站点默认落地 = 开放广场「全部」tab（原首页能力已并入）。
    return <Navigate to={EnterpriseRoute.Platform} replace />;
  }
  if (location.pathname === "/chat" || location.pathname === "/chat/") {
    return <Navigate to={EnterpriseRoute.Gallery} replace />;
  }
  if (location.pathname.startsWith("/chat/draft/")) {
    const nextPath = location.pathname.replace(/^\/chat/, EnterpriseRoute.Chat);
    return <Navigate to={`${nextPath}${location.search}`} replace />;
  }
  if (location.pathname.startsWith("/chat/session_")) {
    const nextPath = location.pathname.replace(/^\/chat/, EnterpriseRoute.Chat);
    return <Navigate to={`${nextPath}${location.search}`} replace />;
  }
  if (location.pathname === "/enterprise/chat" || location.pathname === "/enterprise/chat/") {
    return <Navigate to={EnterpriseRoute.Gallery} replace />;
  }
  if (location.pathname.startsWith("/enterprise/chat/draft/")) {
    const nextPath = location.pathname.replace(/^\/enterprise\/chat/, EnterpriseRoute.Chat);
    return <Navigate to={`${nextPath}${location.search}`} replace />;
  }
  if (location.pathname.startsWith("/enterprise/chat/session_")) {
    const nextPath = location.pathname.replace(/^\/enterprise\/chat/, EnterpriseRoute.Chat);
    return <Navigate to={`${nextPath}${location.search}`} replace />;
  }
  if (location.pathname.startsWith(EnterpriseRoute.Workspace)) {
    return (
      <Routes>
        <Route
          path="/workspace"
          element={<Navigate to="/workspace/gallery" replace />}
        />
        <Route path="/workspace/gallery" element={<ChatGalleryPage />} />
        <Route path="/workspace/chat" element={<ChatPage />} />
        <Route
          path="/workspace/chat/draft/:draftAgentId"
          element={<ChatPage />}
        />
        <Route path="/workspace/chat/:sessionId" element={<ChatPage />} />
      </Routes>
    );
  }
  return <Shell auth={auth} onLogout={onLogout} />;
}

export default function App() {
  // Subscribe the application tree to locale changes so locale-sensitive dates
  // and computed labels update without remounting or losing form state.
  useI18n();
  const [auth, setAuth] = useState<EnterpriseAuthSession | null>(() =>
    getEnterpriseAuthSession(),
  );
  const [authChecked, setAuthChecked] = useState(() => !auth?.token);

  useEffect(() => {
    if (!auth?.token) {
      setAuthChecked(true);
      return undefined;
    }
    let cancelled = false;
    setAuthChecked(false);
    void api.get<EnterpriseAuthUser>("/api/auth/me")
      .then((user) => {
        if (cancelled) return;
        // 保留 expires_at：直接拼 { token, user } 会把「记住账号」的 30 天窗口抹掉
        const refreshed = mergeEnterpriseAuthSessionUser(auth, user);
        setEnterpriseAuthSession(refreshed);
        setAuth(refreshed);
        setAuthChecked(true);
        // 已登录用户被外部站点用 `?redirect=` 打开时，这里是唯一的回跳点：
        // 站内应用直接渲染，LoginForm 的登录回调根本不会执行，若不在这里
        // 把 token 送回去，外部站点会一直停在「等待登录」。
        finishExternalRedirectIfSignedIn(refreshed.token);
      })
      .catch((error) => {
        if (cancelled) return;
        if (isAuthError(error)) {
          clearEnterpriseAuthSession();
          resetUnreadNotificationCache();
          setAuth(null);
        }
        setAuthChecked(true);
      });
    return () => {
      cancelled = true;
    };
  }, [auth?.token]);

  function logout() {
    clearEnterpriseAuthSession();
    // 未读数是跨会话共享的模块级缓存，不清会让下一个账号短暂看到上一个账号的数字
    resetUnreadNotificationCache();
    setAuth(null);
    setAuthChecked(true);
  }

  // 分享页是免登录的独立表面：不要叠加站内的引导 / 更新提醒浮层
  const isShareRoute = window.location.pathname.startsWith('/share/');

  return (
    <TooltipProvider>
      <BrowserRouter>
        <Routes>
          {/* 数字员工分享：访客免登录进入对话窗，不经过登录守卫 */}
          <Route path="/share/:token" element={<ShareChatPage />} />
          {/* 技能分享：免登录查看描述 + 下载技能包 */}
          <Route path="/share/skill/:token" element={<ShareSkillPage />} />
          <Route
            path="/*"
            element={
              auth && !authChecked ? null : auth ? (
                <AuthedApp auth={auth} onLogout={logout} />
              ) : (
                <LoginPage onLogin={setAuth} />
              )
            }
          />
        </Routes>
        {auth && authChecked && !isShareRoute ? <UpdateReminder /> : null}
      </BrowserRouter>
      <Toaster richColors closeButton position="top-center" />
    </TooltipProvider>
  );
}
