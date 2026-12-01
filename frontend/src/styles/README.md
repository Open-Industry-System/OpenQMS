# styles/

## Responsibility

Global CSS for the OpenQMS light theme: global element rules, layout
helpers and shared component classes (`.qf-*`). It **contains no colour,
font, radius or spacing values of its own** - it only references the
`--qf-*` CSS variables.

## Where the design tokens live

All design tokens (brand colours, typography, radii, spacing, shadows)
are defined once in `src/theme/brand.ts`:

- `applyCssVariables()` (called in `main.tsx` before the first render)
  writes them as `--qf-*` variables onto `<html>`.
- `src/theme/theme.ts` builds the Ant Design `ThemeConfig` from the
  same values.

To change the brand palette, edit `palette` in `src/theme/brand.ts`
only. See `docs/design-system.md`.

## Conventions & Constraints

- All tokens are prefixed `--qf-*`; do not add unprefixed globals.
- Do not hard-code hex colours in components; use `var(--qf-*)` (inline
  styles / CSS) or import `palette` from `theme/brand` (canvas/SVG/chart
  code that needs concrete values).
- Light theme only; `prefers-color-scheme` is not honoured.
- Reduced motion is honoured via the AntD motion tokens in `theme.ts`.

## Dependencies

- **Depends on:** the `--qf-*` variables from `theme/brand.ts`.
- **Depended on by:** `main.tsx` (single import) and every component
  through the cascade.
