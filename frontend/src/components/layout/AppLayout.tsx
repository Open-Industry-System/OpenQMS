import { useState, useEffect, ReactNode, useMemo } from "react";
import { Outlet, useNavigate, useLocation } from "react-router-dom";
import { Layout, Menu, Button, Avatar, Dropdown, Space, Select, Tooltip, Badge, Drawer, Grid } from "antd";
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
  MenuOutlined,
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
import "./AppLayout.css";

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
  "/quality-goals": ["grp:governance"],
  "/internal-audits": ["grp:governance"],
  "/management-reviews": ["grp:governance"],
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
        ],
      },
      {
        key: "grp:governance",
        icon: <SafetyCertificateOutlined />,
        label: t("menu.governance"),
        children: [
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
  const [taskHost, setTaskHost] = useState<HTMLDivElement | null>(null);
  const [assistantHost, setAssistantHost] = useState<HTMLDivElement | null>(null);
  const [mobileMenuOpen, setMobileMenuOpen] = useState(false);
  const narrow = Grid.useBreakpoint().lg === false;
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
  useEffect(() => {
    if (!narrow) setMobileMenuOpen(false);
  }, [narrow]);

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

  const menuLabel = t(narrow ? "header.navigation" : collapsed ? "header.expandMenu" : "header.collapseMenu");
  const navigation = (
    <nav aria-label={t("header.navigation")}>
      <Menu
        mode="inline"
        inlineCollapsed={!narrow && collapsed}
        selectedKeys={[selectedKey]}
        openKeys={openKeys}
        onOpenChange={setOpenKeys}
        items={stripModuleField(visibleMenuItems)}
        onClick={({ key }) => {
          if (key.startsWith("grp:")) return;
          setMobileMenuOpen(false);
          navigate(key);
        }}
        className="qf-menu"
        theme="dark"
      />
    </nav>
  );

  return (
    <Layout className="qf-app">
      {narrow ? (
        <Drawer
          title={t("header.navigation")}
          placement="left"
          width="min(320px, 90vw)"
          open={mobileMenuOpen}
          onClose={() => setMobileMenuOpen(false)}
          styles={{ body: { padding: 0 } }}
        >
          {navigation}
        </Drawer>
      ) : (
        <Sider
          className="qf-app__sider"
          trigger={null}
          collapsible
          collapsed={collapsed}
          width={240}
          collapsedWidth={72}
        >
          <div className="qf-app__brand">
            <span className="qf-app__mark" aria-hidden="true">Q</span>
            {!collapsed && <span>OpenQMS</span>}
          </div>
          {navigation}
        </Sider>
      )}
      <Layout className="qf-app__main">
        <Header className="qf-app__header">
          <Tooltip title={menuLabel}>
            <Button
              className="qf-app__navigation"
              type="text"
              aria-label={menuLabel}
              aria-expanded={narrow ? mobileMenuOpen : undefined}
              icon={narrow ? <MenuOutlined /> : collapsed ? <MenuUnfoldOutlined /> : <MenuFoldOutlined />}
              onClick={() => {
                if (narrow) setMobileMenuOpen(true);
                else setCollapsed(!collapsed);
              }}
            />
          </Tooltip>
          <div className="qf-app__scope">
            {showFactorySwitcher && (
              <Select
                data-e2e="factory-switcher"
                aria-label={t("header.selectFactory")}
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
              aria-label={t("header.allProductLines")}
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
          </div>
          <div className="qf-app__assistants">
            <div ref={setTaskHost} />
            <div ref={setAssistantHost} />
          </div>
          <Space className="qf-app__account" size="small">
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
              <Button
                className="qf-app__account-button"
                type="text"
                aria-haspopup="menu"
                aria-label={narrow ? t("header.accountMenu") : undefined}
              >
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
                  <span className="qf-app__account-name">
                    {user?.display_name || user?.username}
                  </span>
                </Space>
              </Button>
            </Dropdown>
            {user && <AccountAccessDialog user={user} open={showAccount} onClose={() => setShowAccount(false)} />}
          </Space>
        </Header>
        <Content className="qf-app__content">
          <AgentTaskProvider>
            <PageAssistantProvider launcherHost={assistantHost} pageKey={location.key} menu={pageKey ? findMenuItem(visibleMenuItems, pageKey) : undefined}>
              <AgentSidebar launcherHost={taskHost} />
              <Outlet />
            </PageAssistantProvider>
          </AgentTaskProvider>
        </Content>
      </Layout>
    </Layout>
  );
}
