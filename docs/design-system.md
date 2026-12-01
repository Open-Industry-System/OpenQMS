# Design-System und Markenfarben

OpenQMS verwendet ein helles, sachliches Erscheinungsbild für Labor- und
Qualitätssoftware (Primärblau, Akzent Petrol/Cyan, Anthrazit-Text, weiße
bzw. hellgraue Flächen).

## Wo die Farben definiert sind

**Alle** Farben, Schriften, Radien, Abstände und Schatten stehen in genau
einer Datei:

```
frontend/src/theme/brand.ts
```

- `palette` – Markenfarben (Primär, Hover, Akzent), Textfarben,
  Flächen, Rahmen und Statusfarben (Erfolg / Warnung / Fehler / Info).
- `typography`, `radius`, `spacing`, `shadows` – übrige Design-Tokens.

Daraus wird alles Weitere abgeleitet:

| Verbraucher | Mechanismus |
|---|---|
| CSS (`frontend/src/styles/design-system.css`, Inline-Styles `var(--qf-*)`) | `applyCssVariables()` schreibt beim Start (`main.tsx`) die `--qf-*`-Variablen auf `<html>` |
| Ant-Design-Komponenten | `frontend/src/theme/theme.ts` baut das `ThemeConfig` aus denselben Werten |
| Canvas/Diagramme (Wissensgraph, SPC-Regelkarten) | importieren `palette` direkt aus `theme/brand` |

## Markenfarben austauschen

1. In `frontend/src/theme/brand.ts` die Hex-Werte in `palette` ersetzen
   (z. B. `primary`, `primaryHover`, `primaryActive`, `accent`).
2. `npm run build` – fertig. Weitere Dateien müssen nicht angepasst werden.

Hinweise:

- Keine Hex-Farben direkt in Komponenten schreiben; stattdessen
  `var(--qf-…)` oder `palette` verwenden.
- Auf ausreichenden Kontrast achten (WCAG AA, mindestens 4,5:1 für
  Fließtext); das gilt besonders für `primary` auf Weiß und weißen Text
  auf `primary`.
- Abgeleitete Transparenzen (z. B. `--qf-primary-dim`) entstehen
  automatisch über die Hilfsfunktion `alpha()`.
