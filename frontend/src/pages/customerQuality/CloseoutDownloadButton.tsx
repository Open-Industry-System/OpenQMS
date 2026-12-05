import { useState } from "react";
import { App, Button } from "antd";
import { isAxiosError } from "axios";
import { useTranslation } from "react-i18next";
import { downloadCustomerCloseout } from "../../api/customerQuality";

export default function CloseoutDownloadButton({ collection, id, number }: {
  collection: "customer-complaints" | "rma-records";
  id: string;
  number: string;
}) {
  const { t } = useTranslation("customerQuality");
  const { message } = App.useApp();
  const [downloading, setDownloading] = useState(false);

  async function download() {
    setDownloading(true);
    try {
      await downloadCustomerCloseout(collection, id, number);
    } catch (error) {
      const payload: unknown = isAxiosError(error) ? error.response?.data : undefined;
      const problem = payload instanceof Blob ? await payload.text().then((content) => {
        try {
          return JSON.parse(content).detail as unknown;
        } catch {
          return undefined;
        }
      }) : undefined;
      message.error(typeof problem === "string" ? problem : t("evidence.closeoutDownloadFailed"));
    } finally {
      setDownloading(false);
    }
  }

  return <Button loading={downloading} onClick={download}>{t("evidence.downloadCloseout")}</Button>;
}
