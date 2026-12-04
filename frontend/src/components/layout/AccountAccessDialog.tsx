import { Descriptions, Modal, Space, Tag } from "antd";
import { useTranslation } from "react-i18next";
import type { User } from "../../types";

export default function AccountAccessDialog({ user, open, onClose }: {
  user: User;
  open: boolean;
  onClose: () => void;
}) {
  const { t } = useTranslation("layout");
  const permissions = Object.entries(user.permissions).filter(([, level]) => level > 0);

  return (
    <Modal title={t("header.myAccess")} open={open} onCancel={onClose} footer={null}>
      <Descriptions column={1}>
        <Descriptions.Item label={t("account.role")}>{user.role_key}</Descriptions.Item>
        <Descriptions.Item label={t("account.factories")}>
          <Space wrap>{(user.factories ?? []).map((factory) => <Tag key={factory.id}>{factory.name}</Tag>)}</Space>
          {!user.factories?.length && t("account.noFactories")}
        </Descriptions.Item>
        <Descriptions.Item label={t("account.productLines")}>
          <Space wrap>
            {user.product_lines.map((line) => (
              <Tag key={line.product_line_code}>{line.name ?? line.product_line_code}</Tag>
            ))}
          </Space>
          {!user.product_lines.length && t("header.noProductLines")}
        </Descriptions.Item>
        <Descriptions.Item label={t("account.actions")}>
          <Space wrap>
            {permissions.map(([module, level]) => (
              <Tag key={module}>{module} · {t(`account.level.${level}`, { defaultValue: String(level) })}</Tag>
            ))}
          </Space>
          {!permissions.length && t("account.noActions")}
        </Descriptions.Item>
      </Descriptions>
    </Modal>
  );
}
