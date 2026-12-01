import { describe, it, expect } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import RiskTable, { computeSeverity, aggregateSpecialCharacteristic } from './RiskTable';
import type { GraphNode, GraphEdge } from '../../types';
import { I18nTestWrapper } from './__test-utils__/I18nWrapper';

const Z = { severity: 0, occurrence: 0, detection: 0 };

const baseRow = () => {
  const nodes: GraphNode[] = [
    { id: 'psf', type: 'ProcessStepFunction', name: 'Accurate placement', classification: 'CC', ...Z },
    { id: 'fm', type: 'FailureMode', name: 'Placement offset', ...Z },
    { id: 'fe', type: 'FailureEffect', name: 'Function loss', ...Z, severity_plant: 0, severity_customer: 0, severity_user: 0 },
    { id: 'fc', type: 'FailureCause', name: 'Nozzle wear', ...Z },
    { id: 'pc', type: 'PreventionControl', name: 'Calibration', ...Z },
    { id: 'dc', type: 'DetectionControl', name: 'AOI', ...Z },
  ];
  const edges: GraphEdge[] = [
    { source: 'psf', target: 'fm', type: 'HAS_FAILURE_MODE' },
    { source: 'fm', target: 'fe', type: 'EFFECT_OF' },
    { source: 'fc', target: 'fm', type: 'CAUSE_OF' },
    { source: 'fc', target: 'pc', type: 'PREVENTED_BY' },
    { source: 'fc', target: 'dc', type: 'DETECTED_BY' },
  ];
  return { nodes, edges };
};

describe('RiskTable', () => {
  it('disables O/D inputs while PC/DC name empty', () => {
    const { nodes, edges } = baseRow();
    nodes[4] = { ...nodes[4], name: '' }; // empty PC
    nodes[5] = { ...nodes[5], name: '' }; // empty DC
    render(<RiskTable nodes={nodes} edges={edges} fmeaId="f1" onChange={() => {}} />, { wrapper: I18nTestWrapper });
    // O and D spin inputs should be disabled
    const disabledNums = screen.getAllByRole('spinbutton').filter((el) => (el as HTMLInputElement).disabled);
    expect(disabledNums.length).toBeGreaterThan(0);
  });

  it('shows CC (read-only) from ProcessStepFunction.classification', () => {
    const { nodes, edges } = baseRow();
    render(<RiskTable nodes={nodes} edges={edges} fmeaId="f1" onChange={() => {}} />, { wrapper: I18nTestWrapper });
    expect(screen.getByText('CC')).toBeInTheDocument();
  });

  it('shows SC list when no CC and WEFs have SC', () => {
    const { nodes, edges } = baseRow();
    nodes[0] = { ...nodes[0], classification: '' }; // step func no CC
    nodes.push({ id: 'wef', type: 'ProcessWorkElementFunction', name: 'Placement pressure', classification: 'SC', ...Z } as GraphNode);
    edges.push({ source: 'psf', target: 'wef', type: 'FUNCTION_MAPPED_TO' });
    render(<RiskTable nodes={nodes} edges={edges} fmeaId="f1" onChange={() => {}} />, { wrapper: I18nTestWrapper });
    expect(screen.getByText(/SC/)).toBeInTheDocument();
  });

  it('severity ButtonLike is keyboard-activatable with Enter and Space', () => {
    const { nodes, edges } = baseRow();
    render(<RiskTable nodes={nodes} edges={edges} fmeaId="f1" onChange={() => {}} />, { wrapper: I18nTestWrapper });
    const severityButton = screen.getByRole('button', { name: /severity/i });
    expect(severityButton).toHaveAttribute('tabIndex', '0');

    let clicked = false;
    severityButton.addEventListener('click', () => { clicked = true; });

    fireEvent.keyDown(severityButton, { key: 'Enter' });
    expect(clicked).toBe(true);

    clicked = false;
    fireEvent.keyDown(severityButton, { key: ' ' });
    expect(clicked).toBe(true);

    clicked = false;
    fireEvent.keyDown(severityButton, { key: 'ArrowDown' });
    expect(clicked).toBe(false);
  });

  it('opens the severity popover when the severity cell is clicked', async () => {
    const user = userEvent.setup();
    const { nodes, edges } = baseRow();
    render(<RiskTable nodes={nodes} edges={edges} fmeaId="f1" onChange={() => {}} />, { wrapper: I18nTestWrapper });
    const severityButton = screen.getByRole('button', { name: /severity/i });
    await user.click(severityButton);
    expect(await screen.findByText('Dreistufige Bewertung der Bedeutung')).toBeInTheDocument();
    expect(await screen.findByText('Bedeutung Werk')).toBeInTheDocument();
  });

  it('does NOT open the severity popover on hover (click-only)', async () => {
    const user = userEvent.setup();
    const { nodes, edges } = baseRow();
    render(<RiskTable nodes={nodes} edges={edges} fmeaId="f1" onChange={() => {}} />, { wrapper: I18nTestWrapper });
    const severityButton = screen.getByRole('button', { name: /severity/i });
    await user.hover(severityButton);
    // give rc-trigger's hover delay a chance to fire — must still NOT open
    await new Promise((r) => setTimeout(r, 250));
    expect(screen.queryByText('Dreistufige Bewertung der Bedeutung')).not.toBeInTheDocument();
    // click still opens it
    await user.click(severityButton);
    expect(await screen.findByText('Dreistufige Bewertung der Bedeutung')).toBeInTheDocument();
  });
  describe('computeSeverity', () => {
    it('returns the max of the three sub-fields', () => {
      expect(computeSeverity(4, 8, 8)).toBe(8);
      expect(computeSeverity(0, 0, 0)).toBe(0);
      expect(computeSeverity(9, 3, 1)).toBe(9);
    });
  });

  describe('aggregateSpecialCharacteristic', () => {
    const Z2 = { severity: 0, occurrence: 0, detection: 0 };
    it('CC wins over SC', () => {
      const stepFunc = { id: 'psf', type: 'ProcessStepFunction', name: 'f', classification: 'CC', ...Z2 } as GraphNode;
      const wefs = [{ id: 'wef', type: 'ProcessWorkElementFunction', name: 'n', classification: 'SC', ...Z2 } as GraphNode];
      const edges: GraphEdge[] = [{ source: 'psf', target: 'wef', type: 'FUNCTION_MAPPED_TO' }];
      expect(aggregateSpecialCharacteristic(stepFunc, wefs, edges).tag).toBe('CC');
    });
    it('lists SC WEF names when <=2 and no CC', () => {
      const stepFunc = { id: 'psf', type: 'ProcessStepFunction', name: 'f', classification: '', ...Z2 } as GraphNode;
      const wefs = [
        { id: 'wef1', type: 'ProcessWorkElementFunction', name: 'Pressure', classification: 'SC', ...Z2 } as GraphNode,
        { id: 'wef2', type: 'ProcessWorkElementFunction', name: 'Temperature', classification: 'SC', ...Z2 } as GraphNode,
      ];
      const edges: GraphEdge[] = [
        { source: 'psf', target: 'wef1', type: 'FUNCTION_MAPPED_TO' },
        { source: 'psf', target: 'wef2', type: 'FUNCTION_MAPPED_TO' },
      ];
      const r = aggregateSpecialCharacteristic(stepFunc, wefs, edges);
      expect(r.tag).toBe('SC');
      expect(r.label).toBe('SC(Pressure/Temperature)');
    });
    it('collapses to SC×N when >2', () => {
      const stepFunc = { id: 'psf', type: 'ProcessStepFunction', name: 'f', classification: '', ...Z2 } as GraphNode;
      const wefs = [1, 2, 3].map((i) => ({ id: `wef${i}`, type: 'ProcessWorkElementFunction', name: `n${i}`, classification: 'SC', ...Z2 } as GraphNode));
      const edges: GraphEdge[] = wefs.map((w) => ({ source: 'psf', target: w.id, type: 'FUNCTION_MAPPED_TO' }));
      expect(aggregateSpecialCharacteristic(stepFunc, wefs, edges).label).toBe('SC×3');
    });
    it('returns - when none', () => {
      const stepFunc = { id: 'psf', type: 'ProcessStepFunction', name: 'f', classification: '', ...Z2 } as GraphNode;
      expect(aggregateSpecialCharacteristic(stepFunc, [], []).label).toBe('-');
    });
    it('only counts WEFs linked to THIS step function (branch-local)', () => {
      const stepFunc = { id: 'psf', type: 'ProcessStepFunction', name: 'f', classification: '', ...Z2 } as GraphNode;
      const wefs = [{ id: 'wef', type: 'ProcessWorkElementFunction', name: 'Pressure', classification: 'SC', ...Z2 } as GraphNode];
      const edges: GraphEdge[] = [{ source: 'OTHER', target: 'wef', type: 'FUNCTION_MAPPED_TO' }]; // linked to a different step func
      expect(aggregateSpecialCharacteristic(stepFunc, wefs, edges).label).toBe('-');
    });

    it('uses structured collections as the authoritative classification source', () => {
      const structuredCC = {
        id: 'psf', type: 'ProcessStepFunction', name: 'f', classification: '',
        characteristics: [{ id: 'product-cc', kind: 'product', name: 'Offset value', specification: null, unit: null, classification: 'CC', reference: null, related_product_characteristic_ids: [] }],
        ...Z2,
      } as GraphNode;
      const explicitEmpty = { ...structuredCC, characteristics: [], classification: 'CC' } as GraphNode;
      const legacy = { ...structuredCC, characteristics: null, classification: 'CC' } as GraphNode;

      expect(aggregateSpecialCharacteristic(structuredCC, [], []).tag).toBe('CC');
      expect(aggregateSpecialCharacteristic(explicitEmpty, [], []).label).toBe('-');
      expect(aggregateSpecialCharacteristic(legacy, [], []).tag).toBe('CC');
    });
  });
});


it.each(["productSC", "processCC"])("renders independent structured classification %s", (example) => {
  const { nodes, edges } = baseRow();
  nodes[0] = { ...nodes[0], characteristics: example === "productSC" ? [{ id: "p", kind: "product", name: "Size", classification: "SC", specification: null, unit: null, reference: null, related_product_characteristic_ids: [] }] : [] };
  nodes.push({ id: "wef", type: "ProcessWorkElementFunction", name: "Force", ...Z, characteristics: [{ id: "q", kind: "process", name: "Force", classification: example === "processCC" ? "CC" : null, specification: null, unit: null, reference: null, related_product_characteristic_ids: [] }] });
  edges.push({ source: "psf", target: "wef", type: "FUNCTION_MAPPED_TO" });
  render(<RiskTable nodes={nodes} edges={edges} fmeaId="f1" onChange={() => {}} />, { wrapper: I18nTestWrapper });
  expect(screen.getByText(example === "processCC" ? "CC" : "SC(Accurate placement)")).toBeInTheDocument();
});
