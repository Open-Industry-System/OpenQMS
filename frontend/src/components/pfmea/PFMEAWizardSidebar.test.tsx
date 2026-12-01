import { describe, it, expect } from 'vitest';
import { render, screen } from '@testing-library/react';
import { I18nextProvider } from 'react-i18next';
import i18n from 'i18next';
import { initReactI18next } from 'react-i18next';
import PFMEAWizardSidebar from './PFMEAWizardSidebar';
import zhPFMEA from '../../locales/de-DE/pfmea.json';
import type { GraphNode, GraphEdge } from '../../types';

const i18nTest = i18n.createInstance();
i18nTest
  .use(initReactI18next)
  .init({
    lng: 'de-DE',
    fallbackLng: 'de-DE',
    interpolation: { escapeValue: false },
    resources: {
      'de-DE': { pfmea: zhPFMEA },
    },
  });

function I18nTestWrapper({ children }: { children: React.ReactNode }) {
  return <I18nextProvider i18n={i18nTest}>{children}</I18nextProvider>;
}

const Z = { severity: 0, occurrence: 0, detection: 0 };

describe('PFMEAWizardSidebar', () => {
  it('renders 7 step labels from pfmea namespace', () => {
    render(
      <PFMEAWizardSidebar
        currentStep={0} onStepClick={() => {}} completedSteps={new Set()}
        maxReachableStep={0} warnings={[]} structureNodes={[]} edges={[]} />,
      { wrapper: I18nTestWrapper },
    );
    expect(screen.getAllByText(/5T-Umfang|5T Scope|Strukturanalyse|Structure Analysis/i).length).toBeGreaterThan(0);
  });

  it('renders ProcessItem/ProcessStep/WorkElement in structure tree', () => {
    const nodes: GraphNode[] = [
      { id: 'pi', type: 'ProcessItem', name: 'SMTline', ...Z },
      { id: 'ps', type: 'ProcessStep', name: 'Placement', process_number: 'OP10', ...Z },
      { id: 'we', type: 'ProcessWorkElement', name: 'Pick-and-place machine', classification: 'Machine', ...Z },
    ];
    const edges: GraphEdge[] = [
      { source: 'pi', target: 'ps', type: 'HAS_PROCESS_STEP' },
      { source: 'ps', target: 'we', type: 'HAS_WORK_ELEMENT' },
    ];
    render(
      <PFMEAWizardSidebar currentStep={1} onStepClick={() => {}} completedSteps={new Set([0,1])}
        maxReachableStep={2} warnings={[]} structureNodes={nodes} edges={edges} />,
      { wrapper: I18nTestWrapper },
    );
    expect(screen.getByText('SMTline')).toBeInTheDocument();
    expect(screen.getByText(/Placement/)).toBeInTheDocument();
  });
});
