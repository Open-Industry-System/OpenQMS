import { useEffect, useState } from "react";
import { App, DatePicker, Form, Input, InputNumber, Modal, Select } from "antd";
import type { Dayjs } from "dayjs";
import { useTranslation } from "react-i18next";
import { createInspection, listMaterials } from "../../api/iqc";
import { listProductLines } from "../../api/productLine";
import { listSuppliers } from "../../api/supplier";
import { fetchERPPurchaseOrders } from "../../api/erp";
import { usePermission } from "../../hooks/usePermission";
import { useProductLines } from "../../hooks/useProductLines";
import type { IqcMaterial, ProductLine, Supplier } from "../../types";
import type { ERPPurchaseOrder } from "../../types/erp";

interface CreateForm {
  product_line_code: string;
  supplier_id: string;
  material_id: string;
  inspection_mode: "quick" | "detailed";
  inspection_date?: Dayjs;
  lot_no?: string;
  lot_qty: number;
  part_revision?: string;
  purchase_id?: string;
  receipt_no?: string;
  receipt_line?: string;
  supplier_site?: string;
}

export default function IqcInspectionCreateModal({ close, onCreated }: {
  close: () => void;
  onCreated: (id: string) => void;
}) {
  const { t } = useTranslation("iqc");
  const { t: tc } = useTranslation("common");
  const { message } = App.useApp();
  const { canView } = usePermission();
  const { queryParam } = useProductLines();
  const [form] = Form.useForm<CreateForm>();
  const lineCode = Form.useWatch("product_line_code", form);
  const purchaseId = Form.useWatch("purchase_id", form);
  const materialId = Form.useWatch("material_id", form);
  const [lines, setLines] = useState<ProductLine[]>([]);
  const [materials, setMaterials] = useState<IqcMaterial[]>([]);
  const [suppliers, setSuppliers] = useState<Supplier[]>([]);
  const [purchases, setPurchases] = useState<ERPPurchaseOrder[]>([]);
  const [saving, setSaving] = useState(false);
  const [loading, setLoading] = useState(false);
  const canViewErp = canView("erp");

  useEffect(() => {
    let cancelled = false;
    listProductLines(true).then(
      data => { if (!cancelled) setLines(data); },
      () => { if (!cancelled) message.error(tc("messages.operationFailed")); },
    );
    return () => { cancelled = true; };
  }, [message, tc]);

  const factoryId = lines.find(line => line.code === lineCode)?.factory_id;
  useEffect(() => {
    if (!lineCode || !factoryId) return;
    let cancelled = false;
    setLoading(true);
    Promise.all([
      listMaterials({ product_line_code: lineCode, page_size: 100 }),
      listSuppliers({ factory_id: factoryId, page_size: 100 }),
      canViewErp ? fetchERPPurchaseOrders({ product_line_code: lineCode, page_size: 100 }) : null,
    ]).then(([materialData, supplierData, purchaseData]) => {
      if (cancelled) return;
      setMaterials(materialData.items);
      setSuppliers(supplierData.items.filter(supplier => supplier.factory_id === factoryId));
      setPurchases((purchaseData?.items ?? []).filter(purchase => (purchase.received_quantity ?? 0) > 0));
    }).catch(() => {
      if (!cancelled) message.error(tc("messages.operationFailed"));
    }).finally(() => {
      if (!cancelled) setLoading(false);
    });
    return () => { cancelled = true; };
  }, [lineCode, factoryId, canViewErp, message, tc]);

  const save = async () => {
    setSaving(true);
    try {
      const { purchase_id, inspection_date, ...values } = await form.validateFields();
      const purchase = purchases.find(row => row.po_id === purchase_id);
      const material = materials.find(row => row.material_id === values.material_id);
      const inspection = await createInspection({
        ...values, part_no: material?.part_no, part_name: material?.part_name,
        inspection_date: inspection_date?.format("YYYY-MM-DD"),
        ...(purchase ? {
          erp_purchase_order_id: purchase.po_id,
          purchase_order_no: purchase.po_number,
          purchase_order_line: purchase.line_number,
        } : {}),
      });
      onCreated(inspection.inspection_id);
    } catch (e: unknown) {
      const error = e as { errorFields?: unknown[]; response?: { data?: { detail?: unknown } } };
      const detail = error.response?.data?.detail;
      if (!error.errorFields) message.error(typeof detail === "string" ? detail : tc("messages.operationFailed"));
    } finally {
      setSaving(false);
    }
  };

  const partNo = materials.find(material => material.material_id === materialId)?.part_no;
  return <Modal open title={t("actions.newInspection")} onCancel={close} onOk={save}
    confirmLoading={saving} okButtonProps={{ disabled: loading }}>
    <Form form={form} layout="vertical" initialValues={{ product_line_code: queryParam, inspection_mode: "quick" }}>
      <Form.Item name="product_line_code" label={t("intake.productLine")} rules={[{ required: true }]}>
        <Select options={lines.map(line => ({ value: line.code, label: line.name }))} onChange={() => {
          form.resetFields(["supplier_id", "material_id", "purchase_id", "receipt_no", "receipt_line", "supplier_site", "lot_no", "lot_qty"]);
          setMaterials([]);
          setSuppliers([]);
          setPurchases([]);
        }} />
      </Form.Item>
      <Form.Item name="supplier_id" label={t("table.supplier")} rules={[{ required: true }]}>
        <Select showSearch optionFilterProp="label" loading={loading}
          options={suppliers.map(supplier => ({ value: supplier.supplier_id, label: supplier.name }))} />
      </Form.Item>
      <Form.Item name="material_id" label={t("table.partNo")} rules={[{ required: true }]}>
        <Select showSearch optionFilterProp="label" loading={loading} onChange={() => form.resetFields(["purchase_id"])}
          options={materials.map(material => ({ value: material.material_id, label: `${material.part_no} · ${material.part_name}` }))} />
      </Form.Item>
      <Form.Item name="inspection_mode" label={t("table.inspectionMode")}>
        <Select options={["quick", "detailed"].map(mode => ({ value: mode, label: t(`inspectionMode.${mode}`) }))} />
      </Form.Item>
      {canViewErp && <Form.Item name="purchase_id" label={t("intake.purchase")}>
        <Select allowClear showSearch optionFilterProp="label"
          options={purchases.filter(row => row.material_code === partNo).map(row => ({
            value: row.po_id, label: `${row.po_number} / ${row.line_number}`,
          }))} />
      </Form.Item>}
      {purchaseId && <>
        <Form.Item name="receipt_no" preserve={false} label={t("intake.receiptNo")} rules={[{ required: true, whitespace: true }]}>
          <Input maxLength={100} />
        </Form.Item>
        <Form.Item name="receipt_line" preserve={false} label={t("intake.receiptLine")} rules={[{ required: true, whitespace: true }]}>
          <Input maxLength={20} />
        </Form.Item>
        <Form.Item name="supplier_site" preserve={false} label={t("intake.manufacturingSite")}><Input maxLength={100} /></Form.Item>
      </>}
      <Form.Item name="part_revision" label={t("concession.partRevision")}><Input maxLength={50} /></Form.Item>
      <Form.Item name="lot_no" label={t("table.lotNo")} rules={[{ required: !purchaseId, whitespace: true }]}><Input maxLength={100} /></Form.Item>
      <Form.Item name="lot_qty" label={t("table.lotQty")} rules={[{ required: true }]}><InputNumber min={1} precision={0} /></Form.Item>
      <Form.Item name="inspection_date" label={t("table.inspectionDate")}><DatePicker /></Form.Item>
    </Form>
  </Modal>;
}
