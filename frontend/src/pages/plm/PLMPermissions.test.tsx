import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { App } from "antd";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { getFMEA } from "../../api/fmea";
import * as plmApi from "../../api/plm";
import i18n from "../../i18n";
import { useAuthStore } from "../../store/authStore";
import { useProductLineStore } from "../../store/productLineStore";
import PLMChangeOrdersPage from "./PLMChangeOrdersPage";
import PLMConnectionsPage from "./PLMConnectionsPage";
import PLMPartsPage from "./PLMPartsPage";

vi.mock("../../api/plm");
vi.mock("../../api/fmea", () => ({ getFMEA: vi.fn() }));

const targetId = "92e01635-0736-4ef4-85a2-a9da6db70db1";
const targetDoc = {
  fmea_id: targetId,
  document_no: "DF-100",
  title: "Pump",
  status: "draft",
  product_line_code: "DC-DC-100",
  lock_version: 7,
} as Awaited<ReturnType<typeof getFMEA>>;

const connection = {
  connection_id: "conn-1",
  name: "Mock PLM",
  connector_type: "mock",
  config: {},
  is_active: true,
  product_line_code: "DC-DC-100",
  created_by: "u1",
  created_at: "2026-06-01T00:00:00Z",
  updated_at: "2026-06-01T00:00:00Z",
};

const changeOrder = {
  change_id: "co-1",
  connection_id: "conn-1",
  external_id: "co-ext-1",
  change_number: "ECN-001",
  title: "Replace key material",
  description: null,
  change_type: "ECN",
  status: "open",
  priority: "high",
  affected_part_numbers: ["P-100"],
  proposed_changes: null,
  requested_by: null,
  approved_by: null,
  planned_implementation_date: null,
  actual_implementation_date: null,
  source_updated_at: null,
  product_line_code: "DC-DC-100",
  plm_raw_data: null,
};

function setPermissions(permissions: Record<string, number>) {
  useAuthStore.setState({
    user: {
      user_id: "u1",
      username: "tester",
      role_key: permissions.plm >= 5 ? "admin" : "quality_engineer",
      permissions,
    } as any,
    token: "test-token",
  });
}

function setPLMPermission(level: number) {
  setPermissions({ plm: level });
}

function createPart(overrides: Partial<any> = {}) {
  return {
    part_id: "part-1",
    connection_id: "conn-1",
    external_id: "ext-1",
    part_number: "P-1",
    name: "Part 1",
    revision: "A",
    material: null,
    specification: null,
    status: "active",
    is_safety_related: true,
    is_key_characteristic: false,
    source_updated_at: null,
    product_line_code: "DC-DC-100",
    plm_raw_data: null,
    sc_links: [
      { link_id: "link-1", characteristic_type: "safety", status: "pending", sc_id: null, confirmed_at: null },
    ],
    ...overrides,
  };
}

function seedPartMocks(parts: any[]) {
  vi.mocked(plmApi.getPLMParts).mockResolvedValue({
    items: parts,
    total: parts.length,
    page: 1,
    page_size: 20,
  });
}

function renderWithApp(ui: React.ReactElement) {
  return render(<App>{ui}</App>);
}

describe("PLM page permissions", () => {
  beforeEach(async () => {
    vi.clearAllMocks();
    vi.mocked(getFMEA).mockResolvedValue(targetDoc);
    localStorage.clear();
    localStorage.setItem("openqms_locale", "en-US");
    await i18n.changeLanguage("en-US");
    useProductLineStore.setState({ selected: null });
    vi.mocked(plmApi.getPLMConnections).mockResolvedValue({
      items: [connection],
      total: 1,
      page: 1,
      page_size: 20,
    });
    vi.mocked(plmApi.getPLMChangeOrders).mockResolvedValue({
      items: [changeOrder],
      total: 1,
      page: 1,
      page_size: 20,
    });
    vi.mocked(plmApi.getPLMParts).mockResolvedValue({
      items: [],
      total: 0,
      page: 1,
      page_size: 20,
    });
    vi.mocked(plmApi.getPLMBOMTree).mockResolvedValue({
      root: "P-1",
      revision: "A",
      bom_revision: "A",
      items: [],
      total: 0,
    });
    vi.mocked(plmApi.importBOMToFMEA).mockResolvedValue({
      imported_nodes: 1,
      imported_edges: 0,
      root: "P-1",
      revision: "A",
      bom_revision: "A",
      fmea_id: targetId,
      lock_version: targetDoc.lock_version + 1,
    });
    vi.mocked(plmApi.confirmPLMPartSC).mockResolvedValue({
      status: "confirmed",
      sc_id: "sc-1",
      link_id: "link-1",
    });
  });

  it("hides connection mutation actions from PLM viewers", async () => {
    setPLMPermission(1);

    renderWithApp(<PLMConnectionsPage />);

    await screen.findByText("Mock PLM");
    expect(screen.queryByText("Edit")).not.toBeInTheDocument();
    expect(screen.queryByText("Test")).not.toBeInTheDocument();
    expect(screen.queryByText("Sync")).not.toBeInTheDocument();
    expect(screen.queryByText("Delete")).not.toBeInTheDocument();
  });

  it("lets PLM editors edit, test, and sync connections but not delete them", async () => {
    setPLMPermission(3);

    renderWithApp(<PLMConnectionsPage />);

    await screen.findByText("Mock PLM");
    expect(screen.getByText("Edit")).toBeInTheDocument();
    expect(screen.getByText("Test")).toBeInTheDocument();
    expect(screen.getByText("Sync")).toBeInTheDocument();
    expect(screen.queryByText("Delete")).not.toBeInTheDocument();
  });

  it("shows connection delete action only to PLM admins", async () => {
    setPLMPermission(5);

    renderWithApp(<PLMConnectionsPage />);

    await screen.findByText("Mock PLM");
    expect(screen.getByText("Delete")).toBeInTheDocument();
  });

  it("hides impact analysis from PLM viewers", async () => {
    setPLMPermission(1);

    renderWithApp(<PLMChangeOrdersPage />);

    await screen.findByText("ECN-001");
    await waitFor(() => {
      expect(screen.queryByText("Impact Analysis")).not.toBeInTheDocument();
    });
  });

  it("shows impact analysis to PLM editors", async () => {
    setPLMPermission(3);

    renderWithApp(<PLMChangeOrdersPage />);

    await screen.findByText("ECN-001");
    expect(screen.getByText("Impact Analysis")).toBeInTheDocument();
  });

  it("allows PLM viewers to view BOM but hides import and SC confirmation", async () => {
    setPermissions({ plm: 1, special_characteristic: 2 });
    seedPartMocks([createPart()]);

    renderWithApp(<PLMPartsPage />);

    await screen.findByText("Part 1");
    expect(screen.getByText("BOM")).toBeInTheDocument();
    expect(screen.queryByText("Import FMEA")).not.toBeInTheDocument();
    expect(screen.queryByText("Confirm SC")).not.toBeInTheDocument();
  });

  it("shows BOM/import/SC actions to users with PLM and FMEA edit and SC create when pending link exists", async () => {
    setPermissions({ plm: 3, fmea: 3, special_characteristic: 2 });
    seedPartMocks([createPart()]);

    renderWithApp(<PLMPartsPage />);

    await screen.findByText("Part 1");
    expect(screen.getByText("BOM")).toBeInTheDocument();
    expect(screen.getByText("Import FMEA")).toBeInTheDocument();
    expect(screen.getByText("Confirm SC")).toBeInTheDocument();
  });

  it("hides SC action from PLM editors without SC create permission", async () => {
    setPermissions({ plm: 3, fmea: 3, special_characteristic: 1 });
    seedPartMocks([createPart()]);

    renderWithApp(<PLMPartsPage />);

    await screen.findByText("Part 1");
    expect(screen.getByText("BOM")).toBeInTheDocument();
    expect(screen.getByText("Import FMEA")).toBeInTheDocument();
    expect(screen.queryByText("Confirm SC")).not.toBeInTheDocument();
  });

  it("hides SC action once link is confirmed even if part flag remains true", async () => {
    setPermissions({ plm: 3, fmea: 3, special_characteristic: 2 });
    seedPartMocks([createPart({
      sc_links: [
        { link_id: "link-1", characteristic_type: "safety", status: "confirmed", sc_id: "sc-1", confirmed_at: "2026-06-09T00:00:00Z" },
      ],
    })]);

    renderWithApp(<PLMPartsPage />);

    await screen.findByText("Part 1");
    expect(screen.getByText("BOM")).toBeInTheDocument();
    expect(screen.getByText("Import FMEA")).toBeInTheDocument();
    expect(screen.queryByText("Confirm SC")).not.toBeInTheDocument();
  });

  it("resets parts pagination to page 1 when product line changes", async () => {
    setPermissions({ plm: 3, fmea: 3, special_characteristic: 2 });
    vi.mocked(plmApi.getPLMParts).mockResolvedValue({
      items: [createPart()],
      total: 25,
      page: 1,
      page_size: 20,
    });

    renderWithApp(<PLMPartsPage />);

    await screen.findByText("Part 1");
    fireEvent.click(screen.getByTitle("2"));
    await waitFor(() => {
      expect(plmApi.getPLMParts).toHaveBeenLastCalledWith(expect.objectContaining({ page: 2 }));
    });

    act(() => {
      useProductLineStore.setState({ selected: "LINE-2" });
    });

    await waitFor(() => {
      expect(plmApi.getPLMParts).toHaveBeenLastCalledWith(expect.objectContaining({
        page: 1,
        product_line_code: "LINE-2",
      }));
    });
    expect(screen.getByTitle("1")).toHaveClass("ant-pagination-item-active");
  });

  it("allows BOM reads but not imports for a PLM editor with only FMEA view", async () => {
    setPermissions({ plm: 3, fmea: 1 });
    seedPartMocks([createPart()]);
    renderWithApp(<PLMPartsPage />);
    fireEvent.click(await screen.findByText("BOM"));
    const modal = await screen.findByRole("dialog", { name: "BOM: P-1" });
    fireEvent.click(within(modal).getByText("Query BOM"));
    await waitFor(() => expect(plmApi.getPLMBOMTree).toHaveBeenCalledWith(
      "conn-1", "P-1", { revision: "A", bom_revision: "A" },
    ));
    expect(screen.queryByText("Import FMEA")).not.toBeInTheDocument();
    expect(within(modal).queryByLabelText("FMEA ID")).not.toBeInTheDocument();
  });

  async function openImport() {
    setPermissions({ plm: 3, fmea: 3 });
    seedPartMocks([createPart()]);
    renderWithApp(<PLMPartsPage />);
    fireEvent.click(await screen.findByText("Import FMEA"));
    const modal = within(await screen.findByRole("dialog", { name: "BOM: P-1" }));
    const input = modal.getByLabelText("FMEA ID");
    fireEvent.change(input, { target: { value: targetId } });
    const submit = modal.getByRole("button", { name: "Import FMEA" });
    const load = modal.getByText("Load target");
    return { modal, input, load, submit };
  }

  it("clears a conflicted version and requires explicit reload before retry", async () => {
    vi.mocked(plmApi.importBOMToFMEA).mockRejectedValueOnce({ response: { status: 409 } });
    const { modal, load, submit, input } = await openImport();
    expect(submit).toBeDisabled();
    fireEvent.click(load);
    await modal.findByText(/DF-100.*Pump.*Draft.*Edit version 7/);
    fireEvent.click(submit);
    await screen.findByText(/The FMEA has changed/);
    expect(submit).toBeDisabled();
    expect(getFMEA).toHaveBeenCalledTimes(1);
    expect(plmApi.importBOMToFMEA).toHaveBeenCalledTimes(1);
    vi.mocked(getFMEA).mockResolvedValueOnce({ ...targetDoc, status: "rework", lock_version: 8 });
    fireEvent.click(load);
    await modal.findByText(/Rework.*Edit version 8/);
    expect(submit).toBeEnabled();
    fireEvent.change(input, { target: { value: "" } });
    expect(submit).toBeDisabled();
    expect(plmApi.importBOMToFMEA).toHaveBeenCalledTimes(1);
  });

  it.each([{ status: "approved" }, { status: "archived" }, { product_line_code: "OTHER" }])(
    "blocks ineligible FMEA %o", async fields => {
      vi.mocked(getFMEA).mockResolvedValueOnce({ ...targetDoc, ...fields });
      const { load, submit } = await openImport();
      fireEvent.click(load);
      await screen.findByText(/Select an editable draft/);
      expect(submit).toBeDisabled();
      expect(plmApi.importBOMToFMEA).not.toHaveBeenCalled();
    },
  );

  it("does not accept a stale target lookup after permissions change", async () => {
    let resolve!: (doc: typeof targetDoc) => void;
    vi.mocked(getFMEA).mockReturnValueOnce(new Promise(done => { resolve = done; }));
    const { load } = await openImport();
    fireEvent.click(load);
    act(() => setPermissions({ plm: 3, fmea: 1 }));
    await act(async () => resolve(targetDoc));
    expect(screen.queryByText(/Edit version 7/)).not.toBeInTheDocument();
    expect(screen.queryByText("Import FMEA")).not.toBeInTheDocument();
    expect(plmApi.importBOMToFMEA).not.toHaveBeenCalled();
  });

  it("imports BOM with query revisions and separate import fields", async () => {
    setPermissions({ plm: 3, fmea: 3, special_characteristic: 2 });
    seedPartMocks([createPart({ revision: "B" })]);

    renderWithApp(<PLMPartsPage />);

    await screen.findByText("Part 1");
    fireEvent.click(screen.getByText("Import FMEA"));

    const modal = await screen.findByRole("dialog", { name: "BOM: P-1" });
    const revisionInput = within(modal).getByLabelText("Part Revision");
    const bomRevisionInput = within(modal).getByLabelText("BOM Revision");
    const fmeaInput = within(modal).getByLabelText("FMEA ID");

    expect(revisionInput).toHaveValue("B");
    expect(bomRevisionInput).toHaveValue("B");
    fireEvent.change(revisionInput, { target: { value: "C" } });
    fireEvent.change(bomRevisionInput, { target: { value: "BOM-C" } });
    fireEvent.change(fmeaInput, { target: { value: targetId } });
    fireEvent.click(within(modal).getByText("Load target"));
    await within(modal).findByText(/Edit version 7/);
    fireEvent.click(within(modal).getByRole("button", { name: "Import FMEA" }));

    await waitFor(() => {
      expect(plmApi.importBOMToFMEA).toHaveBeenCalledWith(
        "conn-1",
        "P-1",
        { fmea_id: targetId, lock_version: 7, overwrite: false },
        { revision: "C", bom_revision: "BOM-C" },
      );
    });
  });
});
