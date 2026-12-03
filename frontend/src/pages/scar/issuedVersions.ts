import type { SCARIssuedVersion, SupplierSCAR } from "../../types";

export function formalIssuedVersions(scar?: SupplierSCAR | null): SCARIssuedVersion[] {
  return (scar?.issued_versions ?? []).filter((version): version is SCARIssuedVersion => "recipient" in version);
}
