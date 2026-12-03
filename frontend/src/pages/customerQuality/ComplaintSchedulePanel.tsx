import { useState } from "react";
import { App, Button, DatePicker, Form, Input, Modal, Select, Space } from "antd";
import { isAxiosError } from "axios";
import dayjs, { type Dayjs } from "dayjs";
import timezone from "dayjs/plugin/timezone";
import utc from "dayjs/plugin/utc";
import { useTranslation } from "react-i18next";
import { recordComplaintShipmentNotice, scheduleComplaintReplies } from "../../api/customerQuality";
import { DataCard } from "../../components/design";
import type { CustomerComplaintDetail } from "../../types";

dayjs.extend(utc);
dayjs.extend(timezone);

const stages = ["acknowledge", "preliminary", "final"] as const;
type Stage = typeof stages[number];
type DeadlineForm = { factory_timezone: string; deadlines: Record<Stage, Dayjs> };
type NoticeForm = {
  shipment_id: string;
  serials: string[];
  recipient_address: string;
  notice_text: string;
  notified_at: Dayjs;
  delivery_reference: string;
  delivery_status: "delivered" | "returned_mail" | "delivery_unknown";
  recipient_confirmed_at?: Dayjs;
};

export default function ComplaintSchedulePanel({ complaint, canApprove, reload }: {
  complaint: CustomerComplaintDetail;
  canApprove: boolean;
  reload: () => Promise<void>;
}) {
  const { t } = useTranslation("customerQuality");
  const { t: tc } = useTranslation("common");
  const { message } = App.useApp();
  const [deadlineForm] = Form.useForm<DeadlineForm>();
  const [noticeForm] = Form.useForm<NoticeForm>();
  const [active, setActive] = useState<"schedule" | "notice">();
  const [pending, setPending] = useState(false);
  const schedule = complaint.reply_schedule;
  const noticeStatus = Form.useWatch("delivery_status", noticeForm);
  const shipments = complaint.affected_scope.customer_shipments.filter((row) => row.destination);
  const open = !["closed", "cancelled"].includes(complaint.status);

  function showSchedule() {
    const zone = schedule?.factory_timezone ?? dayjs.tz.guess();
    deadlineForm.setFieldsValue({
      factory_timezone: zone,
      deadlines: schedule ? {
        acknowledge: dayjs(schedule.deadlines.acknowledge).tz(zone),
        preliminary: dayjs(schedule.deadlines.preliminary).tz(zone),
        final: dayjs(schedule.deadlines.final).tz(zone),
      } : undefined,
    });
    setActive("schedule");
  }

  async function save(write: () => Promise<void>) {
    if (pending) return;
    setPending(true);
    try {
      await write();
      setActive(undefined);
      noticeForm.resetFields();
      await reload();
      message.success(tc("messages.saveSuccess"));
    } catch (error) {
      const response: unknown = isAxiosError(error) ? error.response?.data?.detail : undefined;
      message.error(error instanceof RangeError ? t("customerFollowup.invalidZone")
        : typeof response === "string" ? response : tc("messages.operationFailed"));
    } finally {
      setPending(false);
    }
  }

  function scheduleReplies(values: DeadlineForm) {
    void save(() => scheduleComplaintReplies(complaint.complaint_id, {
      factory_timezone: values.factory_timezone,
      checked_at: dayjs().tz(values.factory_timezone).format(),
      deadlines: Object.fromEntries(stages.map((stage) => [stage, dayjs.tz(
        values.deadlines[stage].format("YYYY-MM-DD HH:mm:ss"), values.factory_timezone,
      ).format()])),
    }));
  }

  function recordNotice(values: NoticeForm) {
    const shipment = shipments.find((row) => row.shipment_id === values.shipment_id);
    if (!shipment) return;
    void save(() => recordComplaintShipmentNotice(complaint.complaint_id, {
      recipient_address: values.recipient_address, recipient_customer_id: complaint.customer_id,
      recipient_site: shipment.destination, channel: "manual_record",
      notice_version: Math.max(0, ...complaint.shipment_notices.map((row) => row.notice_version)) + 1,
      notice_text: values.notice_text, notified_at: values.notified_at.format(), affected_quantity: values.serials.length,
      delivery_reference: values.delivery_reference, delivery_status: values.delivery_status,
      recipient_confirmed_at: values.recipient_confirmed_at?.format(),
      shipment_evidence: { status: "confirmed", shipment_id: shipment.shipment_id, confirmed_serial_numbers: values.serials },
    }));
  }

  return (
    <DataCard title={t("customerFollowup.title")}>
      <Space wrap>
        {open && canApprove && complaint.assignee_id && <Button onClick={showSchedule}>{t("customerFollowup.schedule")}</Button>}
        {open && canApprove && shipments.length > 0 && <Button onClick={() => setActive("notice")}>{t("customerFollowup.notice")}</Button>}
      </Space>
      {schedule && <ul>{stages.map((stage) => <li key={stage}>
        {t(`customerFollowup.stages.${stage}`)} · {dayjs(schedule.deadlines[stage]).tz(schedule.factory_timezone).format("YYYY-MM-DD HH:mm:ss Z")}
      </li>)}</ul>}
      {complaint.shipment_notices.length > 0 && <ul>{complaint.shipment_notices.map((row) => <li key={row.notice_id}>
        V{row.notice_version} · {row.delivery_reference} · {t(`customerFollowup.delivery.${row.delivery_status}`)} · {row.affected_quantity}
        {row.requires_follow_up && ` · ${t("customerFollowup.requiresFollowup")}`}
      </li>)}</ul>}
      <Modal title={t("customerFollowup.schedule")} open={active === "schedule"} forceRender
        onCancel={() => setActive(undefined)} onOk={() => deadlineForm.submit()} confirmLoading={pending}>
        <Form form={deadlineForm} layout="vertical" onFinish={scheduleReplies}>
          <Form.Item name="factory_timezone" label={t("customerFollowup.timezone")} rules={[{ required: true, whitespace: true }]}>
            <Input placeholder="Asia/Shanghai" />
          </Form.Item>
          {stages.map((stage) => <Form.Item key={stage} name={["deadlines", stage]}
            label={t(`customerFollowup.stages.${stage}`)} rules={[{ required: true }]}>
            <DatePicker showTime />
          </Form.Item>)}
        </Form>
      </Modal>
      <Modal title={t("customerFollowup.notice")} open={active === "notice"} forceRender
        onCancel={() => setActive(undefined)} onOk={() => noticeForm.submit()} confirmLoading={pending}>
        <Form form={noticeForm} layout="vertical" onFinish={recordNotice}>
          <Form.Item name="shipment_id" label={t("impact.shipment")} rules={[{ required: true }]}>
            <Select options={shipments.map((row) => ({
              value: row.shipment_id, label: `${row.shipment_date} · ${row.destination} · ${row.quantity}`,
            }))} />
          </Form.Item>
          <Form.Item name="serials" label={t("rmaEvidence.serialNumbers")} rules={[{ required: true, type: "array", min: 1 }]}>
            <Select mode={complaint.confirmed_serial_numbers.length ? "multiple" : "tags"}
              options={complaint.confirmed_serial_numbers.map((value) => ({ value, label: value }))} />
          </Form.Item>
          <Form.Item name="recipient_address" label={t("customerFollowup.recipient")} rules={[{ required: true, whitespace: true }]}>
            <Input maxLength={200} />
          </Form.Item>
          <Form.Item name="notice_text" label={t("customerFollowup.noticeText")} rules={[{ required: true, whitespace: true }]}>
            <Input.TextArea maxLength={2000} />
          </Form.Item>
          <Form.Item name="notified_at" label={t("customerFollowup.notifiedAt")} rules={[{ required: true }]}><DatePicker showTime /></Form.Item>
          <Form.Item name="delivery_status" label={t("evidence.deliveryStatus")} rules={[{ required: true }]}>
            <Select options={["delivered", "returned_mail", "delivery_unknown"].map((value) => ({
              value, label: t(`customerFollowup.delivery.${value}`),
            }))} />
          </Form.Item>
          <Form.Item name="delivery_reference" label={t("evidence.deliveryRef")} rules={[{ required: true, whitespace: true }]}>
            <Input maxLength={200} />
          </Form.Item>
          {noticeStatus === "delivered" && <Form.Item name="recipient_confirmed_at" label={t("customerFollowup.recipientConfirmedAt")} preserve={false}>
            <DatePicker showTime />
          </Form.Item>}
        </Form>
      </Modal>
    </DataCard>
  );
}
