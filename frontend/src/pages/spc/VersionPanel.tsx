import React, { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { Drawer, List, Button, message, Badge, Input, Modal } from "antd";
import { HistoryOutlined } from "@ant-design/icons";
import dayjs from "dayjs";
import StatusBadge from "../../components/design/StatusBadge";
import type { ControlLimitSnapshot } from "../../types/spc";
import { getSnapshots, activateSnapshot } from "../../api/spc";
import { usePermission } from "../../hooks/usePermission";

interface VersionPanelProps {
  icId: string;
  onActivated: () => void;
}

const VersionPanel: React.FC<VersionPanelProps> = ({ icId, onActivated }) => {
  const { t } = useTranslation("spc");
  const [open, setOpen] = useState(false);
  const [snapshots, setSnapshots] = useState<ControlLimitSnapshot[]>([]);
  const [loading, setLoading] = useState(false);
  const [snapshotToActivate, setSnapshotToActivate] = useState<string | null>(null);
  const [reason, setReason] = useState("");
  const [activating, setActivating] = useState(false);
  const { canApprove } = usePermission();

  const fetchSnapshots = async () => {
    setLoading(true);
    try {
      const data = await getSnapshots(icId);
      setSnapshots(data);
    } catch {
      message.error(t("versionPanel.loadFailed"));
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    if (open) fetchSnapshots();
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, icId]);

  const handleActivate = async () => {
    if (!snapshotToActivate || !reason.trim()) return;
    setActivating(true);
    try {
      await activateSnapshot(icId, snapshotToActivate, reason.trim());
      message.success(t("versionPanel.activateSuccess"));
      setSnapshotToActivate(null);
      fetchSnapshots();
      onActivated();
    } catch {
      message.error(t("versionPanel.activateFailed"));
    } finally {
      setActivating(false);
    }
  };

  return (
    <>
      <Button icon={<HistoryOutlined />} onClick={() => setOpen(true)}>
        {t("versionPanel.button")}
      </Button>
      <Drawer
        title={t("versionPanel.title")}
        open={open}
        onClose={() => setOpen(false)}
        width={400}
      >
        <List
          loading={loading}
          dataSource={snapshots}
          renderItem={(snap) => (
            <List.Item
              style={{ background: snap.is_active ? "var(--qf-cyan-dim)" : undefined, borderRadius: 4 }}
              actions={[
                snap.is_active ? (
                  <StatusBadge status="info">{t("versionPanel.current")}</StatusBadge>
                ) : canApprove("spc") ? (
                  <Button size="small" onClick={() => {
                    setReason("");
                    setSnapshotToActivate(snap.snapshot_id);
                  }}>
                    {t("versionPanel.activate")}
                  </Button>
                ) : null,
              ]}
            >
              <List.Item.Meta
                title={
                  <span>
                    <Badge
                      count={`v${snap.version_no}`}
                      style={{ backgroundColor: snap.is_active ? "var(--qf-cyan)" : "var(--qf-text-secondary)", color: "var(--qf-bg-base)" }}
                    />
                    <span style={{ marginLeft: 8 }}>
                      UCL: {snap.ucl} / LCL: {snap.lcl}
                    </span>
                  </span>
                }
                description={dayjs(snap.calculated_at).format("YYYY-MM-DD HH:mm")}
              />
            </List.Item>
          )}
          locale={{ emptyText: t("versionPanel.empty") }}
        />
      </Drawer>
      <Modal title={t("versionPanel.changeReason")} open={snapshotToActivate != null}
        onOk={handleActivate} onCancel={() => setSnapshotToActivate(null)}
        okButtonProps={{ disabled: !reason.trim() }} confirmLoading={activating}>
        <Input.TextArea aria-label={t("versionPanel.changeReason")} value={reason}
          maxLength={500} onChange={(event) => setReason(event.target.value)} />
      </Modal>
    </>
  );
};

export default VersionPanel;
