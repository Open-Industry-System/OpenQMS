import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { App as AntdApp } from "antd";
import LoginPage from "./LoginPage";
import PublicHomePage from "../public/PublicHomePage";
import i18n from "../../i18n";

const login = vi.hoisted(() => vi.fn());
vi.mock("../../store/authStore", () => ({
  useAuthStore: (selector: (state: { login: typeof login }) => unknown) => selector({ login }),
}));

const accounts = [
  { role: "Viewer", username: "viewer", password: "viewer-sentinel" },
  { role: "Quality engineer", username: "engineer", password: "engineer-sentinel" },
  { role: "Manager", username: "manager", password: "manager-sentinel" },
];

function configureMultiRoleDemo(configuredAccounts = accounts) {
  vi.stubEnv("VITE_PUBLIC_DEMO_ENABLED", "true");
  vi.stubEnv("VITE_PUBLIC_DEMO_USERNAME", configuredAccounts[0].username);
  vi.stubEnv("VITE_PUBLIC_DEMO_PASSWORD", configuredAccounts[0].password);
  vi.stubEnv("VITE_PUBLIC_DEMO_ADDITIONAL_ACCOUNTS", JSON.stringify(configuredAccounts.slice(1).reverse().map(({ username, password }) => ({ username, password }))));
}

function renderLogin(path = "/login?demo=viewer") {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <AntdApp>
        <Routes>
          <Route path="/" element={<PublicHomePage />} />
          <Route path="/login" element={<LoginPage />} />
          <Route path="/dashboard" element={<h1>Dashboard</h1>} />
        </Routes>
      </AntdApp>
    </MemoryRouter>,
  );
}

beforeEach(async () => {
  vi.unstubAllEnvs();
  login.mockReset();
  await i18n.changeLanguage("en-US");
});

describe("LoginPage public demo", () => {
  it("opens demo login from home, prefills Engineer and reports success only after explicit login", async ({
    onTestFinished,
  }) => {
    configureMultiRoleDemo();
    const tracker = vi.fn(() => { throw new Error("blocked"); });
    vi.stubGlobal("a7s", tracker);
    onTestFinished(() => { vi.unstubAllGlobals(); });
    login.mockRejectedValueOnce({ isAxiosError: true, response: { status: 401 } }).mockResolvedValueOnce(undefined);
    renderLogin("/");
    fireEvent.click(screen.getByRole("link", { name: "Online demo" }));
    fireEvent.click(screen.getByRole("button", { name: "Use Quality engineer account" }));
    const submit = screen.getByRole("button", { name: "Login" });
    expect(submit).toHaveFocus();
    expect(login).not.toHaveBeenCalled();

    fireEvent.click(submit);
    await screen.findByText("Invalid username or password");
    expect(login).toHaveBeenLastCalledWith(accounts[1].username, accounts[1].password);
    expect(tracker.mock.calls).toEqual([["demo_clicked"]]);
    expect(screen.queryByRole("heading", { name: "Dashboard" })).not.toBeInTheDocument();

    await waitFor(() => expect(screen.getByRole("button", { name: "Login" })).toHaveAttribute("aria-busy", "false"));
    fireEvent.click(screen.getByRole("button", { name: "Login" }));
    await screen.findByRole("heading", { name: "Dashboard" });
    expect(login).toHaveBeenCalledTimes(2);
    expect(tracker.mock.calls).toEqual([["demo_clicked"], ["login_succeeded"]]);
  });

  it.each([
    [undefined, "Could not sign in. Check your connection and try again."],
    [429, "Too many sign-in attempts. Wait a moment and try again."],
  ])("shows actionable feedback for login status %s and clears it when changing roles", async (status, message) => {
    configureMultiRoleDemo();
    login.mockRejectedValueOnce({ isAxiosError: true, response: { status } });
    renderLogin("/login");

    fireEvent.click(screen.getByRole("button", { name: "Use Quality engineer account" }));
    fireEvent.click(screen.getByRole("button", { name: "Login" }));
    await screen.findByText(message);
    fireEvent.click(screen.getByRole("button", { name: "Use Viewer account" }));
    expect(screen.queryByText(message)).not.toBeInTheDocument();
    expect(login).toHaveBeenCalledTimes(1);
  });

  it("shows no credentials when public demo is disabled", () => {
    renderLogin();
    expect(screen.queryByText("viewer-sentinel")).not.toBeInTheDocument();
    expect(screen.queryByText("admin-sentinel")).not.toBeInTheDocument();
  });

  it("fails closed when enabled Viewer config is incomplete", () => {
    vi.stubEnv("VITE_PUBLIC_DEMO_ENABLED", "true");
    vi.stubEnv("VITE_PUBLIC_DEMO_USERNAME", "viewer");
    renderLogin();
    expect(screen.queryByRole("button", { name: /use viewer account/i })).not.toBeInTheDocument();
  });

  it("keeps Viewer-only credentials limited to the demo URL", () => {
    vi.stubEnv("VITE_PUBLIC_DEMO_ENABLED", "true");
    vi.stubEnv("VITE_PUBLIC_DEMO_USERNAME", "readonly-demo");
    vi.stubEnv("VITE_PUBLIC_DEMO_PASSWORD", "public-readonly-password");

    const { unmount } = renderLogin("/login");
    expect(screen.queryByText("readonly-demo")).not.toBeInTheDocument();
    unmount();

    renderLogin("/login?demo=viewer");
    fireEvent.click(screen.getByText("Show demo credentials"));
    expect(screen.getByText("readonly-demo")).toBeInTheDocument();
    expect(screen.getByText("public-readonly-password")).toBeInTheDocument();
    expect(screen.getByText(/viewer read-only demo/i)).toBeInTheDocument();
  });

  it.each(["/login", "/login?demo=viewer"])("shows only the three approved public accounts on %s when fully configured", (path) => {
    configureMultiRoleDemo();
    renderLogin(path);

    expect(screen.getByText("Shared writable demo")).toBeInTheDocument();
    fireEvent.click(screen.getByText("Show demo credentials"));
    for (const account of accounts) {
      expect(screen.getByText(account.role)).toBeInTheDocument();
      expect(screen.getByText(account.username)).toBeInTheDocument();
      expect(screen.getByText(account.password)).toBeInTheDocument();
    }
    expect(screen.queryByText("admin")).not.toBeInTheDocument();
    expect(screen.queryByText("groupadmin")).not.toBeInTheDocument();
  });

  it("prefills every multi-role account without invoking login", () => {
    configureMultiRoleDemo();
    renderLogin("/login");

    for (const account of accounts) {
      fireEvent.click(screen.getByRole("button", { name: `Use ${account.role} account` }));
      expect(screen.getByPlaceholderText("Username")).toHaveValue(account.username);
      expect(screen.getByPlaceholderText("Password")).toHaveValue(account.password);
    }
    expect(login).not.toHaveBeenCalled();
  });

  it("shows and prefills all three shared-preview accounts under their role labels", () => {
    const sharedPreviewAccounts = [
      accounts[0],
      { ...accounts[1], username: "demo-engineer", password: "demo-engineer-sentinel" },
      { ...accounts[2], username: "demo-manager", password: "demo-manager-sentinel" },
    ];
    configureMultiRoleDemo(sharedPreviewAccounts);
    renderLogin("/login");

    fireEvent.click(screen.getByText("Show demo credentials"));
    for (const account of sharedPreviewAccounts) {
      expect(screen.getByText(account.username)).toBeInTheDocument();
      expect(screen.getByText(account.password)).toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: `Use ${account.role} account` }));
      expect(screen.getByPlaceholderText("Username")).toHaveValue(account.username);
      expect(screen.getByPlaceholderText("Password")).toHaveValue(account.password);
    }
    expect(screen.queryByText("engineer", { exact: true })).not.toBeInTheDocument();
    expect(screen.queryByText("manager", { exact: true })).not.toBeInTheDocument();
    expect(login).not.toHaveBeenCalled();
  });

  it("localizes the shared writable-demo warning", async () => {
    configureMultiRoleDemo();
    await i18n.changeLanguage("zh-CN");
    renderLogin("/login");

    expect(screen.getByText("其他访问者可以修改共享演示数据。请勿输入真实或个人数据。")).toBeInTheDocument();
  });
});
