import type { ThemeConfig } from "antd";
import { theme } from "antd";
import { alpha, palette as p, radius, typography } from "./brand";

const prefersReduced =
  typeof window !== "undefined" &&
  typeof window.matchMedia === "function" &&
  window.matchMedia("(prefers-reduced-motion: reduce)").matches;

/**
 * OpenQMS light theme for Ant Design. All values come from ./brand.ts -
 * do not put hex codes here.
 */
export const appTheme: ThemeConfig = {
  algorithm: theme.defaultAlgorithm,
  token: {
    colorPrimary: p.primary,
    colorSuccess: p.success,
    colorWarning: p.warning,
    colorError: p.error,
    colorInfo: p.info,
    colorLink: p.primary,
    colorLinkHover: p.primaryHover,

    colorBgLayout: p.bgBase,
    colorBgContainer: p.bgPanel,
    colorBgElevated: p.bgPanel,

    colorText: p.text,
    colorTextSecondary: p.textSecondary,
    colorTextTertiary: p.textTertiary,
    colorTextDisabled: p.textDisabled,
    colorTextHeading: p.text,

    colorBorder: p.border,
    colorBorderSecondary: p.divider,
    colorSplit: p.divider,

    fontFamily: typography.fontBody,
    fontFamilyCode: typography.fontMono,
    fontSize: typography.fontSize,

    borderRadius: radius.md,
    borderRadiusLG: radius.lg,
    borderRadiusSM: radius.sm,

    controlOutline: alpha(p.primary, 0.18),

    motionDurationFast: prefersReduced ? "0s" : "0.1s",
    motionDurationMid: prefersReduced ? "0s" : "0.2s",
    motionDurationSlow: prefersReduced ? "0s" : "0.3s",
  },
  components: {
    Layout: {
      headerBg: p.bgHeader,
      bodyBg: p.bgBase,
      siderBg: p.bgSider,
      triggerBg: p.bgElevated,
      triggerColor: p.textSecondary,
    },
    Menu: {
      itemBg: p.bgSider,
      subMenuItemBg: p.bgSider,
      itemColor: p.textSecondary,
      itemHoverColor: p.text,
      itemHoverBg: p.bgHover,
      itemSelectedColor: p.primary,
      itemSelectedBg: alpha(p.primary, 0.08),
      groupTitleColor: p.textTertiary,
      activeBarBorderWidth: 0,
    },
    Card: {
      headerFontSize: 15,
      colorBorderSecondary: p.border,
    },
    Table: {
      headerBg: p.bgElevated,
      headerColor: p.textSecondary,
      rowHoverBg: p.bgHover,
      rowSelectedBg: alpha(p.primary, 0.06),
      borderColor: p.divider,
    },
    Button: {
      primaryShadow: "none",
      defaultShadow: "none",
      dangerShadow: "none",
    },
    Collapse: {
      headerBg: p.bgElevated,
      contentBg: p.bgPanel,
      headerPadding: "12px 16px",
    },
    Steps: {
      colorPrimary: p.primary,
    },
    Tabs: {
      itemColor: p.textSecondary,
      itemSelectedColor: p.primary,
      itemHoverColor: p.primaryHover,
      inkBarColor: p.primary,
    },
    Tag: {
      defaultBg: p.bgElevated,
      defaultColor: p.textSecondary,
    },
  },
};
