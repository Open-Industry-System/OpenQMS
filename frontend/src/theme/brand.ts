/**
 * OpenQMS brand tokens - the ONLY place where colours, typography, radii,
 * spacing and shadows are defined.
 *
 * - `applyCssVariables()` writes them as `--qf-*` CSS variables onto :root
 *   (consumed by styles/design-system.css and inline `var(--qf-*)` styles).
 * - `theme.ts` builds the Ant Design theme from the same values.
 *
 * To switch to the final brand palette, change the hex codes in `palette`
 * below; everything else derives from it. See docs/design-system.md.
 */

export const palette = {
  /** Primary brand blue (buttons, links, active navigation) */
  primary: "#0b5ea8",
  primaryHover: "#094d8a",
  primaryActive: "#073d6e",
  /** Secondary accent (teal/cyan highlights, charts) */
  accent: "#00a3b4",

  /** Text */
  text: "#1f2933",
  textSecondary: "#52606d",
  textTertiary: "#7b8794",
  textDisabled: "#a8b3bf",
  textOnPrimary: "#ffffff",

  /** Surfaces */
  bgBase: "#f5f7fa",
  bgPanel: "#ffffff",
  bgElevated: "#f8fafc",
  bgInput: "#ffffff",
  bgHover: "#eef3f8",
  bgActive: "#e2ecf6",
  /** Sidebar / header */
  bgSider: "#ffffff",
  bgHeader: "#ffffff",

  /** Lines */
  border: "#e1e6ec",
  borderStrong: "#c9d2dc",
  divider: "#edf0f4",

  /** Status */
  success: "#2f9e44",
  warning: "#d98a00",
  error: "#d64545",
  info: "#0b5ea8",
  purple: "#6f4fc8",
} as const;

/** Converts "#rrggbb" to "rgba(r, g, b, alpha)". */
export function alpha(hex: string, a: number): string {
  const n = parseInt(hex.slice(1), 16);
  return `rgba(${(n >> 16) & 255}, ${(n >> 8) & 255}, ${n & 255}, ${a})`;
}

export const typography = {
  fontDisplay: "'Inter', 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif",
  fontBody: "'Inter', 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif",
  fontMono: "'JetBrains Mono', 'SF Mono', Consolas, monospace",
  fontSize: 14,
} as const;

export const radius = { sm: 4, md: 6, lg: 10 } as const;

export const spacing = { xs: 4, sm: 8, md: 16, lg: 24, xl: 32 } as const;

export const shadows = {
  sm: "0 1px 2px rgba(16, 24, 40, 0.06)",
  md: "0 4px 14px rgba(16, 24, 40, 0.08)",
  focus: `0 0 0 3px ${alpha(palette.primary, 0.18)}`,
} as const;

/** All `--qf-*` CSS variables, derived from the tokens above. */
export function cssVariables(): Record<string, string> {
  const p = palette;
  return {
    "--qf-bg-base": p.bgBase,
    "--qf-bg-panel": p.bgPanel,
    "--qf-bg-elevated": p.bgElevated,
    "--qf-bg-input": p.bgInput,
    "--qf-bg-hover": p.bgHover,
    "--qf-bg-active": p.bgActive,
    "--qf-bg-sider": p.bgSider,
    "--qf-bg-header": p.bgHeader,

    "--qf-border": p.border,
    "--qf-border-strong": p.borderStrong,
    "--qf-divider": p.divider,

    "--qf-primary": p.primary,
    "--qf-primary-hover": p.primaryHover,
    "--qf-primary-dim": alpha(p.primary, 0.08),
    "--qf-primary-soft": alpha(p.primary, 0.16),
    "--qf-accent": p.accent,
    "--qf-accent-dim": alpha(p.accent, 0.1),
    "--qf-amber": p.warning,
    "--qf-amber-dim": alpha(p.warning, 0.1),
    "--qf-red": p.error,
    "--qf-red-dim": alpha(p.error, 0.08),
    "--qf-green": p.success,
    "--qf-green-dim": alpha(p.success, 0.1),
    "--qf-blue": p.info,
    "--qf-blue-dim": alpha(p.info, 0.08),
    "--qf-purple": p.purple,

    "--qf-text-primary": p.text,
    "--qf-text-secondary": p.textSecondary,
    "--qf-text-tertiary": p.textTertiary,
    "--qf-text-disabled": p.textDisabled,
    "--qf-text-on-primary": p.textOnPrimary,

    "--qf-font-display": typography.fontDisplay,
    "--qf-font-body": typography.fontBody,
    "--qf-font-mono": typography.fontMono,

    "--qf-space-xs": `${spacing.xs}px`,
    "--qf-space-sm": `${spacing.sm}px`,
    "--qf-space-md": `${spacing.md}px`,
    "--qf-space-lg": `${spacing.lg}px`,
    "--qf-space-xl": `${spacing.xl}px`,

    "--qf-radius-sm": `${radius.sm}px`,
    "--qf-radius-md": `${radius.md}px`,
    "--qf-radius-lg": `${radius.lg}px`,

    "--qf-shadow-sm": shadows.sm,
    "--qf-shadow-md": shadows.md,
    "--qf-shadow-focus": shadows.focus,
  };
}

/** Writes the CSS variables onto the given element (default: <html>). */
export function applyCssVariables(el: HTMLElement = document.documentElement): void {
  for (const [name, value] of Object.entries(cssVariables())) {
    el.style.setProperty(name, value);
  }
}
