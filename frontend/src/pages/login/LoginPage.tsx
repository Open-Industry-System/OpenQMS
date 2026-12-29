import { useRef, useState, type ComponentRef } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { Form, Input, Button, Typography, App, Alert, Space } from "antd";
import { UserOutlined, LockOutlined } from "@ant-design/icons";
import { isAxiosError } from "axios";
import { useTranslation } from "react-i18next";
import { useAuthStore } from "../../store/authStore";
import { track } from "../../utils/a7s";
import LanguageSwitcher from "../../components/LanguageSwitcher";
import { getAdditionalDemoRole, getPublicDemoConfig } from "../../config/publicDemo";

const { Title, Text } = Typography;
type LoginFeedback = "loginError" | "loginUnavailable" | "loginRateLimited";

export default function LoginPage() {
  const { t } = useTranslation("login");
  const [loading, setLoading] = useState(false);
  const [feedback, setFeedback] = useState<LoginFeedback | null>(null);
  const submitButton = useRef<ComponentRef<typeof Button>>(null);
  const login = useAuthStore((s) => s.login);
  const navigate = useNavigate();
  const { message } = App.useApp();
  const [form] = Form.useForm<{ username: string; password: string }>();
  const [searchParams] = useSearchParams();
  const configuredDemo = getPublicDemoConfig();
  const demoAccounts = configuredDemo
    ? [
      { username: configuredDemo.username, password: configuredDemo.password, role: "viewer" as const },
      ...(configuredDemo.additionalAccounts ?? []).map((account) => ({
        ...account,
        role: getAdditionalDemoRole(account.username),
      })),
    ]
    : [];
  const isMultiRoleDemo = demoAccounts.length === 3;
  const showDemo = Boolean(configuredDemo && (isMultiRoleDemo || searchParams.get("demo") === "viewer"));

  const onFinish = async (values: { username: string; password: string }) => {
    setFeedback(null);
    setLoading(true);
    try {
      await login(values.username, values.password);
      track("login_succeeded");
      message.success(t("loginSuccess"));
      navigate("/dashboard", { replace: true });
    } catch (error) {
      const status = isAxiosError(error) ? error.response?.status : undefined;
      if (status === 401 || status === 403) {
        setFeedback("loginError");
      } else if (status === 429) {
        setFeedback("loginRateLimited");
      } else {
        setFeedback("loginUnavailable");
      }
    } finally {
      setLoading(false);
    }
  };

  return (
    <div
      style={{
        minHeight: "100vh",
        maxHeight: "100vh",
        display: "flex",
        alignItems: "safe center",
        justifyContent: "center",
        background: "var(--qf-bg-base)",
        position: "relative",
        overflowX: "hidden",
        overflowY: "auto",
        padding: "24px 16px",
      }}
    >
      {/* 背景网格 */}
      <div
        style={{
          position: "absolute",
          inset: 0,
          backgroundImage:
            "linear-gradient(rgba(0, 229, 255, 0.04) 1px, transparent 1px), linear-gradient(90deg, rgba(0, 229, 255, 0.04) 1px, transparent 1px)",
          backgroundSize: "40px 40px",
          maskImage: "radial-gradient(circle at 50% 40%, black 0%, transparent 70%)",
          WebkitMaskImage: "radial-gradient(circle at 50% 40%, black 0%, transparent 70%)",
          pointerEvents: "none",
        }}
      />

      {/* 浮动光晕 */}
      <div
        style={{
          position: "absolute",
          width: 600,
          height: 600,
          borderRadius: "50%",
          background: "radial-gradient(circle, rgba(0, 229, 255, 0.12) 0%, transparent 65%)",
          top: "-120px",
          right: "-120px",
          filter: "blur(40px)",
          pointerEvents: "none",
        }}
      />
      <div
        style={{
          position: "absolute",
          width: 500,
          height: 500,
          borderRadius: "50%",
          background: "radial-gradient(circle, rgba(0, 214, 143, 0.08) 0%, transparent 65%)",
          bottom: "-100px",
          left: "-100px",
          filter: "blur(50px)",
          pointerEvents: "none",
        }}
      />

      <div
        style={{
          width: 420,
          maxWidth: "100%",
          position: "relative",
          zIndex: 1,
        }}
      >
        <div
          style={{
            background: "var(--qf-bg-panel)",
            border: "1px solid var(--qf-border)",
            borderRadius: "var(--qf-radius-lg)",
            boxShadow: "var(--qf-shadow-glow), var(--qf-shadow-md)",
            padding: "32px clamp(16px, 8vw, 36px)",
          }}
        >
          <div style={{ textAlign: "center", marginBottom: 36 }}>
            <div
              style={{
                width: 56,
                height: 56,
                borderRadius: 12,
                background: "linear-gradient(135deg, var(--qf-cyan), #00b8d4)",
                display: "flex",
                alignItems: "center",
                justifyContent: "center",
                margin: "0 auto 16px",
                boxShadow: "0 0 24px rgba(0, 229, 255, 0.35)",
              }}
            >
              <span
                style={{
                  fontFamily: "var(--qf-font-mono)",
                  fontSize: 28,
                  fontWeight: 700,
                  color: "#0b0d12",
                }}
              >
                Q
              </span>
            </div>
            <Title
              level={3}
              style={{
                margin: 0,
                fontFamily: "var(--qf-font-display)",
                fontSize: 28,
                letterSpacing: "0.04em",
                color: "var(--qf-text-primary)",
              }}
            >
              OpenQMS
            </Title>
            <Text style={{ color: "var(--qf-text-secondary)", fontSize: 13 }}>
              {t("subtitle")}
            </Text>
          </div>

          {showDemo && (
            <Alert
              type="info"
              message={t(isMultiRoleDemo ? "demo.multiRoleTitle" : "demo.title")}
              description={(
                <Space direction="vertical" size={8}>
                  <Text>{t(isMultiRoleDemo ? "demo.sharedWarning" : "demo.description")}</Text>
                  <Space wrap size={8}>
                    {demoAccounts.map((account) => (
                      <Button
                        key={account.role}
                        disabled={loading}
                        onClick={() => {
                          form.setFieldsValue({
                            username: account.username,
                            password: account.password,
                          });
                          setFeedback(null);
                          submitButton.current?.focus();
                        }}
                      >
                        {t("demo.fill", { role: t(`demo.roles.${account.role}`) })}
                      </Button>
                    ))}
                  </Space>
                </Space>
              )}
              style={{ marginBottom: 24 }}
            />
          )}

          <Form form={form} onFinish={onFinish} onValuesChange={() => setFeedback(null)} size="large" layout="vertical">
            <Form.Item
              name="username"
              rules={[{ required: true, message: t("usernameRequired") }]}
              style={{ marginBottom: 20 }}
            >
              <Input
                prefix={<UserOutlined style={{ color: "var(--qf-cyan)", marginRight: 8 }} />}
                placeholder={t("username")}
                autoComplete="username"
                style={{
                  background: "var(--qf-bg-input)",
                  borderColor: "var(--qf-border)",
                  color: "var(--qf-text-primary)",
                  fontFamily: "var(--qf-font-body)",
                }}
              />
            </Form.Item>
            <Form.Item
              name="password"
              rules={[{ required: true, message: t("passwordRequired") }]}
              style={{ marginBottom: 28 }}
            >
              <Input.Password
                prefix={<LockOutlined style={{ color: "var(--qf-cyan)", marginRight: 8 }} />}
                placeholder={t("password")}
                autoComplete="current-password"
                style={{
                  background: "var(--qf-bg-input)",
                  borderColor: "var(--qf-border)",
                  color: "var(--qf-text-primary)",
                  fontFamily: "var(--qf-font-body)",
                }}
              />
            </Form.Item>
            <Form.Item style={{ marginBottom: 0 }}>
              {feedback && <Alert type="error" message={t(feedback)} style={{ marginBottom: 12 }} />}
              <Button
                ref={submitButton}
                type="primary"
                htmlType="submit"
                loading={loading}
                aria-busy={loading}
                block
                size="large"
                style={{
                  height: 48,
                  fontSize: 16,
                  fontWeight: 600,
                  borderRadius: "var(--qf-radius-md)",
                }}
                className="qf-btn-primary"
              >
                {t("login")}
              </Button>
            </Form.Item>
          </Form>

          {showDemo && (
            <details style={{ marginTop: 16 }}>
              <summary>{t("demo.showCredentials")}</summary>
              <Space direction="vertical" size={8} style={{ marginTop: 8 }}>
                {demoAccounts.map((account) => (
                  <Space direction="vertical" size={2} key={account.role}>
                    <Text strong>{t(`demo.roles.${account.role}`)}</Text>
                    <Text>
                      {t("demo.username")}: <Text code style={{ wordBreak: "break-all" }}>{account.username}</Text>
                    </Text>
                    <Text>
                      {t("demo.password")}: <Text code style={{ wordBreak: "break-all" }}>{account.password}</Text>
                    </Text>
                  </Space>
                ))}
              </Space>
            </details>
          )}
        </div>

        <div style={{ textAlign: "center", marginTop: 16 }}>
          <LanguageSwitcher />
        </div>

        <Text
          style={{
            display: "block",
            textAlign: "center",
            fontSize: 11,
            color: "var(--qf-text-tertiary)",
            marginTop: 16,
          }}
        >
          {t("footer")}
        </Text>
      </div>
    </div>
  );
}
