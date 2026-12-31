import { fireEvent, render, screen } from "@testing-library/react";
import { App } from "antd";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import * as msa from "../../api/msa";
import { PermissionLevel } from "../../hooks/usePermission";
import i18n from "../../i18n";
import { useAuthStore } from "../../store/authStore";
import MsaStudyListPage from "./MsaStudyListPage";
import StudyDetailPage from "./StudyDetailPage";

vi.mock("../../api/msa");

function setMsaPermission(level: PermissionLevel) {
  useAuthStore.setState({
    user: {
      user_id: "u1", username: "tester", role_key: "quality_engineer", permissions: { msa: level },
      display_name: null, email: null, product_lines: [], bypass_row_level_security: false, is_active: true,
    },
    token: "test-token",
  });
}

function renderStudy(id: string) {
  render(
    <MemoryRouter initialEntries={[`/msa/studies/attribute/${id}`]}>
      <App>
        <Routes>
          <Route path="/msa/studies/:type/:id" element={<StudyDetailPage />} />
        </Routes>
      </App>
    </MemoryRouter>,
  );
}

describe("MSA study permissions", () => {
  beforeEach(async () => {
    await i18n.changeLanguage("en-US");
    vi.mocked(msa.listMsaStudies).mockResolvedValue({ items: [], total: 0, page: 1, page_size: 20 });
    vi.mocked(msa.listGauges).mockResolvedValue({ items: [], total: 0, page: 1, page_size: 100 });
    vi.mocked(msa.listSpcCharacteristics).mockResolvedValue([]);
    vi.mocked(msa.getAttributeStudy).mockResolvedValue({
      study_id: "abc", study_no: "ATT-01", title: "Study", characteristic_name: "Length", status: "ongoing",
    } as Awaited<ReturnType<typeof msa.getAttributeStudy>>);
    vi.mocked(msa.getAttributeMeasurements).mockResolvedValue([]);
    vi.mocked(msa.getAttributeResult).mockResolvedValue({
      conclusion: "test-summary",
    } as Awaited<ReturnType<typeof msa.getAttributeResult>>);
  });

  it.each([
    [PermissionLevel.VIEW, false],
    [PermissionLevel.CREATE, true],
  ] as const)("shows new study at CREATE and above (level %i)", async (level, canCreate) => {
    setMsaPermission(level);
    const list = render(<MemoryRouter><App><MsaStudyListPage /></App></MemoryRouter>);
    await screen.findAllByText(i18n.t("msa:study.title"));
    expect(Boolean(screen.queryByText(i18n.t("msa:study.new")))).toBe(canCreate);
    list.unmount();
    renderStudy("new");
    const submit = await screen.findByRole("button", { name: i18n.t("msa:study.new") });
    expect(submit.hasAttribute("disabled")).toBe(!canCreate);
  });

  it.each([
    [PermissionLevel.CREATE, false, false],
    [PermissionLevel.EDIT, true, false],
    [PermissionLevel.APPROVE, true, true],
  ] as const)("separates compute and completion at level %i", async (level, canCompute, canComplete) => {
    setMsaPermission(level);
    renderStudy("abc");
    fireEvent.click(await screen.findByRole("tab", { name: i18n.t("msa:study.tabs.results") }));
    await screen.findByText("test-summary");
    expect(Boolean(screen.queryByText(i18n.t("msa:study.actions.compute")))).toBe(canCompute);
    expect(Boolean(screen.queryByText(i18n.t("msa:study.actions.accept")))).toBe(canComplete);
    expect(Boolean(screen.queryByText(i18n.t("msa:study.actions.reject")))).toBe(canComplete);
  });
});
