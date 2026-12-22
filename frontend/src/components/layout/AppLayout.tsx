import { useState, useEffect, ReactNode, useMemo } from "react";
import { Outlet, useNavigate, useLocation } from "react-router-dom";
import { Layout, Menu, Button, Avatar, Dropdown, Drawer, Grid, Space, Select, Tooltip, Badge } from "antd";
import { AgentTaskProvider } from "../agent/AgentTaskContext";
import AgentSidebar from "../agent/AgentSidebar";
import { PageAssistantProvider } from "../agent/PageAssistant";
import LanguageSwitcher from "../LanguageSwitcher";
import type { MenuProps } from "antd";
import {
  DashboardOutlined,
  FileTextOutlined,
  BugOutlined,
  AimOutlined,
  SafetyOutlined,
  SafetyCertificateOutlined,
  ShopOutlined,
  ToolOutlined,
  ExperimentOutlined,
  LogoutOutlined,
  UserOutlined,
  MenuFoldOutlined,
  MenuUnfoldOutlined,
  TeamOutlined,
  CustomerServiceOutlined,
  BarChartOutlined,
  AlertOutlined,
  ProjectOutlined,
  FileProtectOutlined,
  AuditOutlined,
  ShareAltOutlined,
  RadarChartOutlined,
  BuildOutlined,
  SettingOutlined,
  WarningOutlined,
  GlobalOutlined,
  BankOutlined,
  HeatMapOutlined,
  AppstoreOutlined,
  ProfileOutlined,
} from "@ant-design/icons";
import { useTranslation } from "react-i18next";
import { useAuthStore } from "../../store/authStore";
import { useProductLineStore } from "../../store/productLineStore";
import { usePermission } from "../../hooks/usePermission";
import type { ModuleKey } from "../../hooks/usePermission";
import AccountAccessDialog from "./AccountAccessDialog";

const { Header, Sider, Content } = Layout;

const MENU_KEYS = [
  "/dashboard",
  "/fmea", "/control-plans", "/apqp", "/ppap",
  "/special-characteristics", "/special-characteristics/matrix", "/special-characteristics/traceability",
  "/spc", "/msa/gauges", "/msa/studies", "/quality-goals",
  "/internal-audits", "/management-reviews",
  "/customer-quality", "/customer-audits", "/capa",
  "/suppliers", "/suppliers/quality", "/supplier-risk", "/supplier-risk/config", "/supply-chain-risk-map",
  "/iqc/inspections", "/iqc/materials", "/iqc/aql-optimization", "/scars",
  "/knowledge-graph",
  "/change-impact",
  "/mes/dashboard", "/mes/orders", "/mes/scrap", "/mes/connections",
  "/plm/dashboard", "/plm/connections", "/plm/parts", "/plm/change-orders",
  "/erp", "/erp/connections", "/erp/master-data", "/erp/supply-chain", "/erp/commercial", "/erp/traceability",
  "/group/dashboard", "/group/comparison", "/group/suppliers", "/group/audits", "/group/factories",
  "/admin/ai-config", "/admin/product-types", "/admin/product-lines", "/admin/users", "/admin/logs", "/admin/review-skills",
];

const MENU_KEY_TO_OPEN_KEYS: Record<string, string[]> = {
  "/fmea": ["grp:planning"],
  "/control-plans": ["grp:planning"],
  "/apqp": ["grp:planning"],
  "/ppap": ["grp:planning"],
  "/special-characteristics": ["grp:planning"],
  "/special-characteristics/matrix": ["grp:planning"],
  "/special-characteristics/traceability": ["grp:planning"],
  "/spc": ["grp:shopfloor"],
  "/msa/gauges": ["grp:shopfloor", "grp:msa"],
  "/msa/studies": ["grp:shopfloor", "grp:msa"],
  "/quality-goals": ["grp:shopfloor"],
  "/internal-audits": ["grp:shopfloor"],
  "/management-reviews": ["grp:shopfloor"],
  "/customer-quality": ["grp:customer"],
  "/customer-audits": ["grp:customer"],
  "/capa": ["grp:customer"],
  "/suppliers": ["grp:supplier"],
  "/suppliers/quality": ["grp:supplier"],
  "/supplier-risk": ["grp:supplier"],
  "/supplier-risk/config": ["grp:supplier"],
  "/supply-chain-risk-map": ["grp:supplier"],
  "/iqc/inspections": ["grp:supplier", "grp:iqc"],
  "/iqc/materials": ["grp:supplier", "grp:iqc"],
  "/iqc/aql-optimization": ["grp:supplier", "grp:iqc"],
  "/scars": ["grp:supplier"],
  "/knowledge-graph": ["grp:planning"],
  "/change-impact": ["grp:planning"],
  "/mes/dashboard": ["grp:admin", "grp:integration", "grp:mes"],
  "/mes/orders": ["grp:admin", "grp:integration", "grp:mes"],
  "/mes/scrap": ["grp:admin", "grp:integration", "grp:mes"],
  "/mes/connections": ["grp:admin", "grp:integration", "grp:mes"],
  "/plm/dashboard": ["grp:admin", "grp:integration", "grp:plm"],
  "/plm/connections": ["grp:admin", "grp:integration", "grp:plm"],
  "/plm/parts": ["grp:admin", "grp:integration", "grp:plm"],
  "/plm/change-orders": ["grp:admin", "grp:integration", "grp:plm"],
  "/erp": ["grp:admin", "grp:integration", "grp:erp"],
  "/erp/connections": ["grp:admin", "grp:integration", "grp:erp"],
  "/erp/master-data": ["grp:admin", "grp:integration", "grp:erp"],
  "/erp/supply-chain": ["grp:admin", "grp:integration", "grp:erp"],
  "/erp/commercial": ["grp:admin", "grp:integration", "grp:erp"],
  "/erp/traceability": ["grp:admin", "grp:integration", "grp:erp"],
  "/group/dashboard": ["grp:group"],
  "/group/comparison": ["grp:group"],
  "/group/suppliers": ["grp:group"],
  "/group/audits": ["grp:group"],
  "/group/factories": ["grp:group"],
  "/admin/ai-config": ["grp:admin"],
  "/admin/product-types": ["grp:admin"],
  "/admin/product-lines": ["grp:admin"],
  "/admin/users": ["grp:admin"],
  "/admin/logs": ["grp:admin"],
  "/admin/review-skills": ["grp:admin"],
};

export interface MenuItem {
  key: string;
  icon?: ReactNode;
  label: string;
  module?: ModuleKey;
  /** Restrict to admin role (no module-level permission applies). */
  adminOnly?: boolean;
  children?: MenuItem[];
}

function stripModuleField(items: MenuItem[]): MenuProps["items"] {
  return items.map(({ module: _m, ...rest }) => ({
    ...rest,
    label: (
      <span data-e2e={`menu-${rest.key.replace(/^\//, "").replace(/\//g, "-")}`}>
        {rest.label}
      </span>
    ),
    ...(rest.children ? { children: stripModuleField(rest.children) } : {}),
  }));
}

function getSelectedMenuKey(pathname: string): string | undefined {
  const matched = MENU_KEYS
    .filter((key) => pathname === key || pathname.startsWith(key + "/"))
    .sort((a, b) => b.length - a.length);
  return matched[0];
}

function findMenuItem(items: MenuItem[], key: string): MenuItem | undefined {
  for (const item of items) {
    if (item.key === key) return item;
    const child = item.children && findMenuItem(item.children, key);
    if (child) return child;
  }
}

function useMenuItems(): MenuItem[] {
  const { t } = useTranslation("layout");
  return useMemo(
    () => [
      { key: "/dashboard", icon: <DashboardOutlined />, label: t("menu.dashboard") },
      {
        key: "grp:planning",
        icon: <ExperimentOutlined />,
        label: t("menu.planning"),
        module: "planning",
        children: [
          { key: "/fmea", icon: <FileTextOutlined />, label: t("menu.fmea"), module: "fmea" },
          { key: "/control-plans", icon: <FileTextOutlined />, label: t("menu.controlPlan"), module: "planning" },
          { key: "/apqp", icon: <ProjectOutlined />, label: t("menu.apqp"), module: "planning" },
          { key: "/ppap", icon: <FileProtectOutlined />, label: t("menu.ppap"), module: "ppap" },
          { key: "/special-characteristics", icon: <SafetyCertificateOutlined />, label: t("menu.specialCharacteristics"), module: "special_characteristic" },
          { key: "/knowledge-graph", icon: <ShareAltOutlined />, label: t("menu.knowledgeGraph"), module: "knowledge_graph" },
          { key: "/change-impact", icon: <RadarChartOutlined />, label: t("menu.changeImpact"), module: "fmea" },
        ],
      },
      {
        key: "grp:shopfloor",
        icon: <ToolOutlined />,
        label: t("menu.shopfloor"),
        module: "spc",
        children: [
          { key: "/spc", icon: <BarChartOutlined />, label: t("menu.spc"), module: "spc" },
          {
            key: "grp:msa",
            icon: <ToolOutlined />,
            label: t("menu.msa"),
            module: "msa",
            children: [
              { key: "/msa/gauges", label: t("menu.gaugeManagement"), module: "msa" },
              { key: "/msa/studies", label: t("menu.studyManagement"), module: "msa" },
            ],
          },
          { key: "/quality-goals", icon: <AimOutlined />, label: t("menu.qualityGoals"), module: "quality_goal" },
          { key: "/internal-audits", icon: <SafetyOutlined />, label: t("menu.internalAudit"), module: "audit" },
          { key: "/management-reviews", icon: <TeamOutlined />, label: t("menu.managementReview"), module: "management_review" },
        ],
      },
      {
        key: "grp:customer",
        icon: <CustomerServiceOutlined />,
        label: t("menu.customerQuality"),
        module: "customer_quality",
        children: [
          { key: "/customer-quality", icon: <CustomerServiceOutlined />, label: t("menu.customerComplaints"), module: "customer_quality" },
          { key: "/customer-audits", icon: <AuditOutlined />, label: t("menu.customerAudit"), module: "customer_audit" },
          { key: "/capa", icon: <BugOutlined />, label: t("menu.capa"), module: "capa" },
        ],
      },
      {
        key: "grp:supplier",
        icon: <ShopOutlined />,
        label: t("menu.supplierQuality"),
        module: "supplier",
        children: [
          { key: "/suppliers", icon: <ShopOutlined />, label: t("menu.supplierManagement"), module: "supplier" },
          { key: "/suppliers/quality", icon: <BarChartOutlined />, label: t("menu.supplierQualityDashboard"), module: "supplier" },
          { key: "/supplier-risk", icon: <WarningOutlined />, label: t("menu.supplierRiskAlert"), module: "supplier_risk" },
          { key: "/supply-chain-risk-map", icon: <HeatMapOutlined />, label: t("menu.supplyChainRiskMap"), module: "supply_chain_risk_map" },
          { key: "/scars", icon: <AlertOutlined />, label: t("menu.scarManagement"), module: "scar" },
          {
            key: "grp:iqc",
            icon: <ExperimentOutlined />,
            label: t("menu.iqc"),
            module: "iqc",
            children: [
              { key: "/iqc/inspections", label: t("menu.inspectionOrders"), module: "iqc" },
              { key: "/iqc/materials", label: t("menu.materialManagement"), module: "iqc" },
              { key: "/iqc/aql-optimization", icon: <SafetyCertificateOutlined />, label: t("menu.samplingOptimization"), module: "iqc" },
            ],
          },
        ],
      },
      {
        key: "grp:group",
        icon: <GlobalOutlined />,
        label: t("menu.groupManagement"),
        module: "group",
        children: [
          { key: "/group/dashboard", icon: <DashboardOutlined />, label: t("menu.groupDashboard"), module: "group" },
          { key: "/group/comparison", icon: <RadarChartOutlined />, label: t("menu.factoryComparison"), module: "group" },
          { key: "/group/suppliers", icon: <ShareAltOutlined />, label: t("menu.sharedSuppliers"), module: "group" },
          { key: "/group/audits", icon: <AuditOutlined />, label: t("menu.crossFactoryAudit"), module: "group" },
          { key: "/group/factories", icon: <BankOutlined />, label: t("menu.factoryManagement"), module: "group" },
        ],
      },
      {
        key: "grp:admin",
        icon: <SettingOutlined />,
        label: t("menu.admin"),
        children: [
          { key: "/admin/ai-config", icon: <SettingOutlined />, label: t("menu.aiConfig"), adminOnly: true },
          { key: "/admin/product-types", icon: <AppstoreOutlined />, label: t("menu.productTypes"), adminOnly: true },
          { key: "/admin/product-lines", icon: <ProfileOutlined />, label: t("menu.productLines"), adminOnly: true },
          { key: "/admin/users", icon: <UserOutlined />, label: t("menu.users"), adminOnly: true },
          { key: "/admin/logs", icon: <FileTextOutlined />, label: t("menu.logs"), adminOnly: true },
          { key: "/admin/review-skills", icon: <AuditOutlined />, label: t("menu.reviewSkills"), adminOnly: true },
          {
            key: "grp:integration",
            icon: <ShareAltOutlined />,
            label: t("menu.integration"),
            children: [
              {
                key: "grp:mes",
                icon: <ToolOutlined />,
                label: t("menu.mesIntegration"),
                module: "mes",
                children: [
                  { key: "/mes/dashboard", label: t("menu.mesDashboard"), module: "mes" },
                  { key: "/mes/orders", label: t("menu.workOrders"), module: "mes" },
                  { key: "/mes/scrap", label: t("menu.scrapRework"), module: "mes" },
                  { key: "/mes/connections", label: t("menu.mesConnections"), module: "mes" },
                ],
              },
              {
                key: "grp:plm",
                icon: <BuildOutlined />,
                label: t("menu.plmIntegration"),
                module: "plm",
                children: [
                  { key: "/plm/dashboard", label: t("menu.plmDashboard"), module: "plm" },
                  { key: "/plm/parts", label: t("menu.partList"), module: "plm" },
                  { key: "/plm/change-orders", label: t("menu.changeOrderManagement"), module: "plm" },
                  { key: "/plm/connections", label: t("menu.plmConnections"), module: "plm" },
                ],
              },
              {
                key: "grp:erp",
                icon: <SettingOutlined />,
                label: t("menu.erpIntegration"),
                module: "erp",
                children: [
                  { key: "/erp", label: t("menu.erpDashboard"), module: "erp" },
                  { key: "/erp/connections", label: t("menu.erpConnections"), module: "erp" },
                  { key: "/erp/master-data", label: t("menu.masterData"), module: "erp" },
                  { key: "/erp/supply-chain", label: t("menu.supplyChain"), module: "erp" },
                  { key: "/erp/commercial", label: t("menu.salesCost"), module: "erp" },
                  { key: "/erp/traceability", label: t("menu.batchTraceability"), module: "erp" },
                ],
              },
            ],
          },
        ],
      },
    ],
    [t]
  );
}

export function filterMenuByPermission(
  items: MenuItem[],
  canViewFn: (m: ModuleKey) => boolean,
  isAdmin: boolean,
): MenuItem[] {
  return items
    .map((item) => {
      // Admin-only items (e.g. AI model config) are hidden from non-admins;
      // the backend enforces require_admin regardless, but we hide the menu
      // entry so non-admins don't see a link that 403s on click.
      if (item.adminOnly && !isAdmin) return null;
      if (item.module && !canViewFn(item.module)) return null;
      if (item.children) {
        const filteredChildren = filterMenuByPermission(item.children, canViewFn, isAdmin);
        if (filteredChildren.length === 0) return null;
        return { ...item, children: filteredChildren };
      }
      return item;
    })
    .filter((item): item is MenuItem => item !== null);
}


export function SharedD4AcceptanceLink({ username, roleKey, hostname }: {
  username?: string;
  roleKey?: string;
  hostname: string;
}) {
  const { t } = useTranslation("layout");
  const isAcceptanceAccount = (username === "engineer" && roleKey === "field_qe")
    || (username === "manager" && roleKey === "manager");
  if (hostname !== "test.preview.openqms.smartindustry.world" || !isAcceptanceAccount) {
    return null;
  }

  return (
    <a
      href="https://d4.preview.openqms.smartindustry.world/"
      target="_blank"
      rel="noopener noreferrer"
      style={{ color: "var(--qf-cyan)" }}
    >
      {t("header.d4Acceptance")}
    </a>
  );
}


export default function AppLayout() {
  const [collapsed, setCollapsed] = useState(false);
  const narrow = Grid.useBreakpoint().lg === false;
  const [menuOpen, setMenuOpen] = useState(false);
  const [assistantHost, setAssistantHost] = useState<HTMLDivElement | null>(null);
  const [showAccount, setShowAccount] = useState(false);
  const navigate = useNavigate();
  const location = useLocation();
  const user = useAuthStore((s) => s.user);
  const logout = useAuthStore((s) => s.logout);
  const factoryScope = useAuthStore((s) => s.factoryScope);
  const factories = useAuthStore((s) => s.factories);
  const currentFactoryId = useAuthStore((s) => s.currentFactoryId);
  const setCurrentFactoryId = useAuthStore((s) => s.setCurrentFactoryId);
  const { productLines, selected, setSelected, load } = useProductLineStore();
  const { canView, isAdmin } = usePermission();
  const { t } = useTranslation("layout");
  useEffect(() => { void load(); }, [load, user, currentFactoryId]);

  const menuItems = useMenuItems();
  const pageKey = getSelectedMenuKey(location.pathname);
  const selectedKey = pageKey || "/dashboard";
  const requiredOpenKeys = MENU_KEY_TO_OPEN_KEYS[selectedKey] || [];
  const [openKeys, setOpenKeys] = useState<string[]>(requiredOpenKeys);

  useEffect(() => {
    setOpenKeys((prev) => {
      const merged = new Set(prev);
      requiredOpenKeys.forEach((k) => merged.add(k));
      return Array.from(merged);
    });
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedKey]);

  const visibleMenuItems = useMemo(
    () => filterMenuByPermission(menuItems, canView, isAdmin),
    [menuItems, canView, isAdmin]
  );

  const showFactorySwitcher = factoryScope?.accessible_factory_ids === null
    || (factoryScope?.accessible_factory_ids?.length ?? 0) > 1;
  const scopedLines = user?.product_lines.filter((line) => !currentFactoryId || !line.factory_id || line.factory_id === currentFactoryId) ?? [];

  const navigation = (
    <Menu
      mode="inline"
      inlineCollapsed={!narrow && collapsed}
      selectedKeys={[selectedKey]}
      openKeys={openKeys}
      onOpenChange={setOpenKeys}
      items={stripModuleField(visibleMenuItems)}
      onClick={({ key }) => {
        if (key.startsWith("grp:")) return;
        setMenuOpen(false);
        navigate(key);
      }}
      className="qf-menu"
      style={{
        background: "transparent",
        borderRight: 0,
        padding: "8px 0",
      }}
      theme="dark"
    />
  );
  const menuCollapsed = narrow ? !menuOpen : collapsed;
  const toggleLabel = menuCollapsed ? t("header.expandMenu") : t("header.collapseMenu");

  return (
    <Layout style={{ minHeight: "100vh", background: "var(--qf-bg-base)" }}>
      {narrow ? (
        <Drawer title="OpenQMS" placement="left" width={280} open={menuOpen} onClose={() => setMenuOpen(false)}>
          {navigation}
        </Drawer>
      ) : (
        <Sider
          trigger={null}
          collapsible
          collapsed={collapsed}
          width={240}
          collapsedWidth={72}
          style={{
            background: "var(--qf-bg-panel)",
            borderRight: "1px solid var(--qf-border)",
            boxShadow: "var(--qf-shadow-md)",
            zIndex: 10,
          }}
        >
          <div
            style={{
              height: 64,
              display: "flex",
              alignItems: "center",
              justifyContent: "center",
              borderBottom: "1px solid var(--qf-border)",
              gap: 8,
            }}
          >
            <div
              style={{
                width: 28,
                height: 28,
                borderRadius: 6,
                background: "linear-gradient(135deg, var(--qf-cyan), #00b8d4)",
                display: "flex",
                alignItems: "center",
                justifyContent: "center",
                fontWeight: 700,
                fontSize: 14,
                color: "#0b0d12",
                boxShadow: "0 0 12px rgba(0, 229, 255, 0.35)",
                fontFamily: "var(--qf-font-mono)",
                flexShrink: 0,
              }}
            >
              Q
            </div>
            {!collapsed && (
              <span
                style={{
                  fontFamily: "var(--qf-font-display)",
                  fontSize: 18,
                  fontWeight: 600,
                  letterSpacing: "0.04em",
                  color: "var(--qf-text-primary)",
                }}
              >
                OpenQMS
              </span>
            )}
          </div>
          {navigation}
        </Sider>
      )}
      <Layout style={{ background: "var(--qf-bg-base)" }}>
        <Header
          style={{
            height: "auto",
            minHeight: 64,
            lineHeight: "normal",
            padding: narrow ? "8px" : "8px 24px",
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            background: "var(--qf-bg-panel)",
            borderBottom: "1px solid var(--qf-border)",
            position: "sticky",
            top: 0,
            zIndex: 9,
          }}
        >
          <Tooltip title={toggleLabel}>
            <Button
              type="text"
              aria-label={toggleLabel}
              icon={menuCollapsed ? <MenuUnfoldOutlined /> : <MenuFoldOutlined />}
              onClick={() => narrow ? setMenuOpen(true) : setCollapsed(!collapsed)}
              style={{
                color: "var(--qf-text-secondary)",
                width: 36,
                height: 36,
                display: "flex",
                alignItems: "center",
                justifyContent: "center",
              }}
            />
          </Tooltip>
          <Space wrap size={narrow ? 8 : "middle"} style={{ justifyContent: "flex-end", minWidth: 0 }}>
            {showFactorySwitcher && (
              <Select
                data-e2e="factory-switcher"
                style={{ width: narrow ? 144 : 200 }}
                value={currentFactoryId || undefined}
                placeholder={t("header.selectFactory")}
                onChange={(v) => setCurrentFactoryId(v)}
              >
                {factories.map((f) => (
                  <Select.Option key={f.id} value={f.id}>
                    <span style={{ fontFamily: "var(--qf-font-mono)", color: "var(--qf-cyan)", marginRight: 8 }}>
                      {f.code}
                    </span>
                    {f.name}
                  </Select.Option>
                ))}
              </Select>
            )}
            {scopedLines.length ? <Select
              allowClear
              placeholder={t("header.allProductLines")}
              style={{ width: narrow ? 144 : 200 }}
              value={selected || undefined}
              onChange={(v) => setSelected(v || null)}
            >
                {productLines.filter((line) => scopedLines.some((grant) => grant.product_line_code === line.code)).map((pl) => (
                  <Select.Option key={pl.code} value={pl.code}>
                    <span style={{ fontFamily: "var(--qf-font-mono)", color: "var(--qf-cyan)", marginRight: 8 }}>
                      {pl.code}
                    </span>
                    {pl.name}
                  </Select.Option>
                ))}
              </Select> : <span>{t("header.noProductLines")}</span>}
            <SharedD4AcceptanceLink
              username={user?.username}
              roleKey={user?.is_active ? user.role_key : undefined}
              hostname={window.location.hostname}
            />
            <div ref={setAssistantHost} />
            <LanguageSwitcher />
            <Dropdown
              trigger={["hover", "click"]}
              menu={{
                items: [
                  {
                    key: "my-access",
                    icon: <UserOutlined />,
                    label: t("header.myAccess"),
                    onClick: () => setShowAccount(true),
                  },
                  {
                    key: "logout",
                    icon: <LogoutOutlined style={{ color: "var(--qf-red)" }} />,
                    label: t("header.logout"),
                    onClick: () => { setSelected(null); logout(); navigate("/login", { replace: true }); },
                  },
                ],
              }}
            >
              <Button type="text" aria-haspopup="menu" style={{ height: "auto", padding: "4px 8px" }}>
                <Space>
                  <Badge dot color="var(--qf-green)" offset={[-2, 24]}>
                    <Avatar
                      icon={<UserOutlined />}
                      style={{
                        background: "var(--qf-bg-elevated)",
                        color: "var(--qf-cyan)",
                        border: "1px solid var(--qf-border)",
                      }}
                    />
                  </Badge>
                  <span style={{ color: "var(--qf-text-primary)", fontWeight: 500 }}>
                    {user?.display_name || user?.username}
                  </span>
                </Space>
              </Button>
            </Dropdown>
            {user && <AccountAccessDialog user={user} open={showAccount} onClose={() => setShowAccount(false)} />}
          </Space>
        </Header>
        <Content style={{ padding: narrow ? 8 : 24, background: "var(--qf-bg-base)", minWidth: 0 }}>
          <AgentTaskProvider>
            <PageAssistantProvider launcherHost={assistantHost} pageKey={location.key} menu={pageKey ? findMenuItem(visibleMenuItems, pageKey) : undefined}>
              <AgentSidebar />
              <Outlet />
            </PageAssistantProvider>
          </AgentTaskProvider>
        </Content>
      </Layout>
    </Layout>
  );
}
