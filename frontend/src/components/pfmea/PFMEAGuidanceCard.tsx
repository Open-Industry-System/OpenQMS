import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import GuidancePanel from '../design/GuidancePanel';

const STORAGE_KEY = 'pfmea_wizard_card_collapsed';

function getInitialCollapsed(): boolean {
  // Expanded by default: collapse only when the user explicitly collapsed it before (stored 'true'); older versions stored 'false' which is treated as unset
  try {
    return localStorage.getItem(STORAGE_KEY) === 'true';
  } catch {
    return false;
  }
}

interface PFMEAGuidanceCardProps {
  stepIndex: number;
}

export default function PFMEAGuidanceCard({ stepIndex }: PFMEAGuidanceCardProps) {
  const { t } = useTranslation('pfmea');
  const [collapsed, setCollapsed] = useState(getInitialCollapsed);

  const toggle = () => {
    const next = !collapsed;
    setCollapsed(next);
    try {
      // only record"user collapsed"this preference; expanded is the default and not persisted
      if (next) {
        localStorage.setItem(STORAGE_KEY, 'true');
      } else {
        localStorage.removeItem(STORAGE_KEY);
      }
    } catch {
      // ignore write failures
    }
  };

  const prefix = `wizard.guidance.step${stepIndex}`;
  const title = t(`${prefix}.title`);

  // Per-field fill-in guidance (array of {name, desc}) — empty if absent
  const fieldsRaw = t(`${prefix}.fields`, { returnObjects: true }) as unknown as { name: string; desc: string }[] | string;
  const fields: { name: string; desc: string }[] = Array.isArray(fieldsRaw) ? fieldsRaw : [];

  return (
    <GuidancePanel
      title={title}
      collapsed={collapsed}
      onToggle={toggle}
      toggleLabel={collapsed ? t('wizard.guidance.expand') : t('wizard.guidance.collapse')}
      purposeLabel={t('wizard.guidance.labelPurpose')}
      purpose={t(`${prefix}.purpose`)}
      pointsLabel={t('wizard.guidance.labelPoints')}
      points={t(`${prefix}.points`)}
      fieldsLabel={t('wizard.guidance.labelFields')}
      fields={fields}
      exampleLabel={t('wizard.guidance.labelExample')}
      example={t(`${prefix}.example`)}
    />
  );
}
