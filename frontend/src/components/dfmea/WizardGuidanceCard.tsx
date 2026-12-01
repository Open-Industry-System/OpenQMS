import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import GuidancePanel from '../design/GuidancePanel';

const STORAGE_KEY = 'dfmea_wizard_card_collapsed';

function getInitialCollapsed(): boolean {
  try {
    return localStorage.getItem(STORAGE_KEY) === 'true';
  } catch {
    return false;
  }
}

interface WizardGuidanceCardProps {
  stepIndex: number;
}

export default function WizardGuidanceCard({ stepIndex }: WizardGuidanceCardProps) {
  const { t } = useTranslation('dfmea');
  const [collapsed, setCollapsed] = useState(getInitialCollapsed);

  const toggle = () => {
    const next = !collapsed;
    setCollapsed(next);
    try {
      localStorage.setItem(STORAGE_KEY, String(next));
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
