import { describe, it, expect } from "vitest";
import { filterMenuByPermission, type MenuItem } from "./AppLayout";
import type { ModuleKey } from "../../hooks/usePermission";

const canViewNone = (_m: ModuleKey) => false;
const canViewOnly = (...mods: ModuleKey[]) => (m: ModuleKey) => mods.includes(m);

describe("filterMenuByPermission", () => {
  it("groups without module/adminOnly filter their children recursively", () => {
    const items: MenuItem[] = [
      {
        key: "grp:admin",
        label: "System settings",
        children: [
          { key: "/admin/users", label: "User management", adminOnly: true },
          {
            key: "grp:integration",
            label: "System integration",
            children: [
              { key: "grp:mes", label: "MES", module: "mes", children: [
                { key: "/mes/dashboard", label: "MES Board", module: "mes" },
              ]},
            ],
          },
        ],
      },
    ];
    // non-admin without any module permission -> subtree empty, whole group hidden
    expect(filterMenuByPermission(items, canViewNone, false)).toEqual([]);
  });

  it("keep only integration sub groups with permission, hide the others", () => {
    const items: MenuItem[] = [
      {
        key: "grp:integration",
        label: "System integration",
        children: [
          { key: "grp:mes", label: "MES", module: "mes", children: [
            { key: "/mes/dashboard", label: "MES Board", module: "mes" },
          ]},
          { key: "grp:plm", label: "PLM", module: "plm", children: [
            { key: "/plm/dashboard", label: "PLM Board", module: "plm" },
          ]},
        ],
      },
    ];
    const out = filterMenuByPermission(items, canViewOnly("mes"), false);
    expect(out).toHaveLength(1);
    expect(out[0].children?.map((c) => c.key)).toEqual(["grp:mes"]);
  });

  it("adminOnly children hidden for non-admins, shown for admins", () => {
    const items: MenuItem[] = [
      { key: "grp:admin", label: "System settings", children: [
        { key: "/admin/users", label: "User management", adminOnly: true },
      ]},
    ];
    expect(filterMenuByPermission(items, canViewNone, false)).toEqual([]); // non-admin: the only child is filtered, parent empty -> hidden
    const out = filterMenuByPermission(items, canViewNone, true);           // admin: kept
    expect(out[0].children?.map((c) => c.key)).toEqual(["/admin/users"]);
  });

  it("leaf items without children are not affected by recursion", () => {
    const items: MenuItem[] = [{ key: "/dashboard", label: "Board" }];
    expect(filterMenuByPermission(items, canViewNone, false)).toHaveLength(1);
  });
});
