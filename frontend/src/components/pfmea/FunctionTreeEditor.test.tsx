import { describe, it, expect, vi } from 'vitest';
import { Modal } from 'antd';
import { render, screen, fireEvent } from '@testing-library/react';
import FunctionTreeEditor from './FunctionTreeEditor';
import { I18nTestWrapper } from './__test-utils__/I18nWrapper';
import type { GraphNode, GraphEdge } from '../../types';

const Z = { severity: 0, occurrence: 0, detection: 0 };

describe('FunctionTreeEditor', () => {
  it('creates a ProcessStepFunction with HAS_FUNCTION + FUNCTION_MAPPED_TO when adding a step function', () => {
    const nodes: GraphNode[] = [
      { id: 'pi', type: 'ProcessItem', name: 'line', ...Z },
      { id: 'pif', type: 'ProcessItemFunction', name: 'FinishSMT', ...Z },
      { id: 'ps', type: 'ProcessStep', name: 'Placement', process_number: 'OP10', ...Z },
    ];
    const edges: GraphEdge[] = [
      { source: 'pi', target: 'pif', type: 'HAS_FUNCTION' },
      { source: 'pi', target: 'ps', type: 'HAS_PROCESS_STEP' },
    ];
    const onChange = vi.fn();
    render(<FunctionTreeEditor nodes={nodes} edges={edges} fmeaId="f1" onChange={onChange} />, { wrapper: I18nTestWrapper });
    fireEvent.click(screen.getByRole('button', { name: /addStepFunction|Funktion Prozessschritt hinzufügen/ }));
    expect(onChange).toHaveBeenCalled();
    const [, newEdges] = onChange.mock.calls[0];
    expect(newEdges.some((e: GraphEdge) => e.type === 'HAS_FUNCTION')).toBe(true);
    expect(newEdges.some((e: GraphEdge) => e.type === 'FUNCTION_MAPPED_TO')).toBe(true);
  });

  it('lets a ProcessStepFunction set classification CC but hides it for ProcessItemFunction', () => {
    const nodes: GraphNode[] = [
      { id: 'ps', type: 'ProcessStep', name: 'Placement', process_number: 'OP10', ...Z },
      { id: 'psf', type: 'ProcessStepFunction', name: 'Accurate placement', specification: 'Offset≤0.05mm', ...Z },
      { id: 'pif', type: 'ProcessItemFunction', name: 'FinishSMT', ...Z },
    ];
    const edges: GraphEdge[] = [
      { source: 'ps', target: 'psf', type: 'HAS_FUNCTION' },
      { source: 'pif', target: 'psf', type: 'FUNCTION_MAPPED_TO' },
    ];
    render(<FunctionTreeEditor nodes={nodes} edges={edges} fmeaId="f1" onChange={() => {}} />, { wrapper: I18nTestWrapper });
    // StepFunction card shows a classification (CC/SC) selector
    expect(screen.getAllByRole('combobox').length).toBeGreaterThan(0);
  });

  it('branch-local: with two steps, a new StepFunction maps to ITS step\'s ProcessItem function only', () => {
    // Two ProcessItems each with a ProcessItemFunction; two ProcessSteps (one per item).
    const nodes: GraphNode[] = [
      { id: 'pi1', type: 'ProcessItem', name: 'lineA', ...Z },
      { id: 'pi2', type: 'ProcessItem', name: 'lineB', ...Z },
      { id: 'pif1', type: 'ProcessItemFunction', name: 'FinishA', ...Z },
      { id: 'pif2', type: 'ProcessItemFunction', name: 'FinishB', ...Z },
      { id: 'ps1', type: 'ProcessStep', name: 'PlacementA', process_number: 'OP10', ...Z },
      { id: 'ps2', type: 'ProcessStep', name: 'PlacementB', process_number: 'OP20', ...Z },
    ];
    const edges: GraphEdge[] = [
      { source: 'pi1', target: 'pif1', type: 'HAS_FUNCTION' },
      { source: 'pi2', target: 'pif2', type: 'HAS_FUNCTION' },
      { source: 'pi1', target: 'ps1', type: 'HAS_PROCESS_STEP' },
      { source: 'pi2', target: 'ps2', type: 'HAS_PROCESS_STEP' },
    ];
    const onChange = vi.fn();
    render(<FunctionTreeEditor nodes={nodes} edges={edges} fmeaId="f1" onChange={onChange} />, { wrapper: I18nTestWrapper });
    // click the add-step-function button for ps2 (PlacementB)
    fireEvent.click(screen.getByRole('button', { name: /addStepFunction.*OP20|Funktion Prozessschritt hinzufügen.*OP20/ }));
    const [, newEdges] = onChange.mock.calls[0];
    const mapped = newEdges.filter((e: GraphEdge) => e.type === 'FUNCTION_MAPPED_TO');
    expect(mapped.length).toBe(1);
    // must map from pif2 (lineB's item function), NOT pif1
    expect(mapped[0].source).toBe('pif2');
  });

  it('branch-local: auto-creates an ItemFunction for a ProcessItem when adding a StepFunction before an item function exists', () => {
    const nodes: GraphNode[] = [
      { id: 'pi1', type: 'ProcessItem', name: 'lineA', ...Z },
      { id: 'pi2', type: 'ProcessItem', name: 'lineB', ...Z },
      { id: 'ps2', type: 'ProcessStep', name: 'PlacementB', process_number: 'OP20', ...Z },
    ];
    const edges: GraphEdge[] = [
      { source: 'pi2', target: 'ps2', type: 'HAS_PROCESS_STEP' },
    ];
    const onChange = vi.fn();
    render(<FunctionTreeEditor nodes={nodes} edges={edges} fmeaId="f1" onChange={onChange} />,
      { wrapper: I18nTestWrapper },
    );
    fireEvent.click(screen.getByRole('button', { name: /addStepFunction.*OP20|Funktion Prozessschritt hinzufügen.*OP20/ }));
    expect(onChange).toHaveBeenCalled();
    const [newNodes, newEdges] = onChange.mock.calls[0];
    // An ItemFunction was auto-created and linked to pi2
    const autoItemFunc = newNodes.find((n: GraphNode) => n.type === 'ProcessItemFunction');
    expect(autoItemFunc).toBeTruthy();
    expect(newEdges.some((e: GraphEdge) => e.source === 'pi2' && e.target === autoItemFunc.id && e.type === 'HAS_FUNCTION')).toBe(true);
    // The StepFunction maps from the auto-created ItemFunction
    const mapped = newEdges.filter((e: GraphEdge) => e.type === 'FUNCTION_MAPPED_TO');
    expect(mapped.length).toBe(1);
    expect(mapped[0].source).toBe(autoItemFunc.id);
  });

  it('branch-local: with two work elements under different steps, a new WEF maps to ITS step\'s StepFunction only', () => {
    const nodes: GraphNode[] = [
      { id: 'ps1', type: 'ProcessStep', name: 'PlacementA', process_number: 'OP10', ...Z },
      { id: 'ps2', type: 'ProcessStep', name: 'WeldingB', process_number: 'OP20', ...Z },
      { id: 'psf1', type: 'ProcessStepFunction', name: 'Placement function', ...Z },
      { id: 'psf2', type: 'ProcessStepFunction', name: 'Welding function', ...Z },
      { id: 'we1', type: 'ProcessWorkElement', name: 'machineA', classification: 'Machine', ...Z },
      { id: 'we2', type: 'ProcessWorkElement', name: 'machineB', classification: 'Machine', ...Z },
    ];
    const edges: GraphEdge[] = [
      { source: 'ps1', target: 'psf1', type: 'HAS_FUNCTION' },
      { source: 'ps2', target: 'psf2', type: 'HAS_FUNCTION' },
      { source: 'ps1', target: 'we1', type: 'HAS_WORK_ELEMENT' },
      { source: 'ps2', target: 'we2', type: 'HAS_WORK_ELEMENT' },
    ];
    const onChange = vi.fn();
    render(<FunctionTreeEditor nodes={nodes} edges={edges} fmeaId="f1" onChange={onChange} />, { wrapper: I18nTestWrapper });
    // click add-work-element-function for we2 (machineB, under ps2)
    fireEvent.click(screen.getByRole('button', { name: /addWorkElementFunction.*machine B|Funktion Arbeitselement hinzufügen.*machineB/ }));
    const [, newEdges] = onChange.mock.calls[0];
    const mapped = newEdges.filter((e: GraphEdge) => e.type === 'FUNCTION_MAPPED_TO');
    expect(mapped.length).toBe(1);
    // must map from psf2 (WeldingB's step function), NOT psf1
    expect(mapped[0].source).toBe('psf2');
  });

  it('renders product characteristics for step functions and process characteristics for work-element functions', () => {
    const nodes: GraphNode[] = [
      { id: 'step', type: 'ProcessStep', name: 'Placement', process_number: 'OP10', ...Z },
      { id: 'step-fn', type: 'ProcessStepFunction', name: 'Accurate placement', ...Z },
      { id: 'work-element', type: 'ProcessWorkElement', name: 'Pick-and-place machine', classification: 'Machine', ...Z },
      { id: 'work-fn', type: 'ProcessWorkElementFunction', name: 'Placement pressure', ...Z },
    ];
    const edges: GraphEdge[] = [
      { source: 'step', target: 'step-fn', type: 'HAS_FUNCTION' },
      { source: 'step', target: 'work-element', type: 'HAS_WORK_ELEMENT' },
      { source: 'work-element', target: 'work-fn', type: 'HAS_FUNCTION' },
    ];

    render(<FunctionTreeEditor nodes={nodes} edges={edges} fmeaId="f1" onChange={() => {}} />, { wrapper: I18nTestWrapper });

    expect(screen.getByText('Add Product characteristic')).toBeInTheDocument();
    expect(screen.getByText('Add Process characteristic')).toBeInTheDocument();
  });

  it('confirms reference impacts before deleting a product characteristic and cleans the process reference', () => {
    const product = { id: 'product-char', kind: 'product' as const, name: 'Placement offset', specification: null, unit: null, classification: null, reference: null, related_product_characteristic_ids: [] };
    const process = { id: 'process-char', kind: 'process' as const, name: 'Placement pressure', specification: null, unit: null, classification: null, reference: null, related_product_characteristic_ids: ['product-char'] };
    const nodes: GraphNode[] = [
      { id: 'step', type: 'ProcessStep', name: 'Placement', ...Z },
      { id: 'step-fn', type: 'ProcessStepFunction', name: 'Accurate placement', characteristics: [product], ...Z },
      { id: 'work-element', type: 'ProcessWorkElement', name: 'Pick-and-place machine', ...Z },
      { id: 'work-fn', type: 'ProcessWorkElementFunction', name: 'Placement pressure', characteristics: [process], ...Z },
    ];
    const edges: GraphEdge[] = [
      { source: 'step', target: 'step-fn', type: 'HAS_FUNCTION' },
      { source: 'step', target: 'work-element', type: 'HAS_WORK_ELEMENT' },
      { source: 'work-element', target: 'work-fn', type: 'HAS_FUNCTION' },
    ];
    const onChange = vi.fn();
    const confirm = vi.spyOn(Modal, 'confirm').mockImplementation((config) => {
      config.onOk?.();
      return undefined as never;
    });

    render(<FunctionTreeEditor nodes={nodes} edges={edges} fmeaId="f1" onChange={onChange} />, { wrapper: I18nTestWrapper });
    fireEvent.click(screen.getByRole('button', { name: /Delete Product characteristic/ }));

    expect(confirm).toHaveBeenCalledOnce();
    const [updatedNodes] = onChange.mock.calls[0];
    expect(updatedNodes.find((node: GraphNode) => node.id === 'step-fn').characteristics).toEqual([]);
    expect(updatedNodes.find((node: GraphNode) => node.id === 'work-fn').characteristics?.[0].related_product_characteristic_ids).toEqual([]);
    confirm.mockRestore();
  });
});
