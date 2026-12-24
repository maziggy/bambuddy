/**
 * Printer selection for a farm (#2590): printers of a G-code compatible model
 * are listed and marked, a long list has a search and a location filter, and a
 * job for any printer of a model may name more models of its family.
 */

import { describe, it, expect, afterEach, vi } from 'vitest';
import { screen, fireEvent, cleanup, within } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { render } from '../utils';
import { server } from '../mocks/server';
import { PrinterSelector } from '../../components/PrintModal/PrinterSelector';
import type { Printer } from '../../api/client';

const printer = (id: number, model: string, location: string | null = null) =>
  ({ id, name: `${model}-${id}`, model, location, ip_address: `192.0.2.${id}`, is_active: true }) as unknown as Printer;

function serveIdleStatus() {
  server.use(
    http.get('/api/v1/printers/:id/status', () => HttpResponse.json({ connected: true, state: 'IDLE', ams: [], vt_tray: [] })),
  );
}

const names = () => screen.queryAllByText(/^(X1C|P1S|P1P|H2D)-\d+$/).map((el) => el.textContent);

describe('PrinterSelector in printer mode (#2590)', () => {
  afterEach(() => cleanup());

  it('lists the printers of a compatible model, marked, and hides the others', () => {
    serveIdleStatus();
    render(
      <PrinterSelector
        printers={[printer(1, 'X1C'), printer(2, 'P1S'), printer(3, 'H2D')]}
        selectedPrinterIds={[]}
        onMultiSelect={() => {}}
        allowMultiple
        slicedForModel="X1C"
      />,
    );

    expect(names()).toEqual(['X1C-1', 'P1S-2']);
    expect(screen.getAllByText(/runs X1C G-code/)).toHaveLength(1);
    expect(screen.getByText(/1 other printer hidden/)).toBeInTheDocument();
  });

  it('shows the hidden count above the list', () => {
    serveIdleStatus();
    render(
      <PrinterSelector
        printers={[printer(1, 'X1C'), printer(3, 'H2D')]}
        selectedPrinterIds={[]}
        onMultiSelect={() => {}}
        slicedForModel="X1C"
      />,
    );

    const hidden = screen.getByText(/1 other printer hidden/).closest('button')!;
    const first = screen.getByText('X1C-1');
    expect(hidden.compareDocumentPosition(first) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it('searches a long list by name and keeps a selected printer listed', () => {
    serveIdleStatus();
    const printers = [1, 2, 3, 4, 5, 6].map((id) => printer(id, id === 6 ? 'P1S' : 'X1C'));
    render(
      <PrinterSelector printers={printers} selectedPrinterIds={[2]} onMultiSelect={() => {}} allowMultiple slicedForModel="X1C" />,
    );

    fireEvent.change(screen.getByPlaceholderText('Search printers'), { target: { value: 'p1s' } });

    expect(names()).toEqual(['X1C-2', 'P1S-6']);
  });

  it('has no search for a short list', () => {
    serveIdleStatus();
    render(
      <PrinterSelector printers={[printer(1, 'X1C'), printer(2, 'X1C')]} selectedPrinterIds={[]} onMultiSelect={() => {}} />,
    );

    expect(screen.queryByPlaceholderText('Search printers')).not.toBeInTheDocument();
  });

  it('filters by location, and select all takes only what is listed', () => {
    serveIdleStatus();
    const onMultiSelect = vi.fn();
    render(
      <PrinterSelector
        printers={[printer(1, 'X1C', 'Hall A'), printer(2, 'X1C', 'Hall B'), printer(3, 'X1C', 'Hall A')]}
        selectedPrinterIds={[]}
        onMultiSelect={onMultiSelect}
        allowMultiple
      />,
    );

    fireEvent.change(screen.getByLabelText('Location Filter (optional)'), { target: { value: 'Hall A' } });
    expect(names()).toEqual(['X1C-1', 'X1C-3']);

    fireEvent.click(screen.getByText('Select all'));
    expect(onMultiSelect).toHaveBeenLastCalledWith([1, 3]);
  });
});

describe('PrinterSelector in model mode: more models (#2590)', () => {
  afterEach(() => cleanup());

  const renderModelMode = (props: Partial<Parameters<typeof PrinterSelector>[0]> = {}) => {
    serveIdleStatus();
    const onExtraModelsChange = vi.fn();
    render(
      <PrinterSelector
        printers={[printer(1, 'X1C'), printer(2, 'P1S'), printer(3, 'P1P'), printer(4, 'H2D')]}
        selectedPrinterIds={[]}
        onMultiSelect={() => {}}
        assignmentMode="model"
        onAssignmentModeChange={() => {}}
        targetModel="X1C"
        onTargetModelChange={() => {}}
        slicedForModel="X1C"
        extraModels={[]}
        onExtraModelsChange={onExtraModelsChange}
        {...props}
      />,
    );
    return onExtraModelsChange;
  };

  it('offers the other models of the family, not the rest', () => {
    renderModelMode();

    const group = screen.getByText('Also print on').parentElement!;
    expect(within(group).getAllByRole('checkbox').map((c) => c.parentElement!.textContent)).toEqual(['P1P', 'P1S']);
  });

  it('adds a ticked model', () => {
    const onChange = renderModelMode({ extraModels: ['P1P'] });

    fireEvent.click(screen.getByRole('checkbox', { name: 'P1S' }));

    expect(onChange).toHaveBeenCalledWith(['P1P', 'P1S']);
  });

  it('names every chosen model in the scheduler note', () => {
    renderModelMode({ extraModels: ['P1S'] });

    expect(screen.getByText('Scheduler will assign to first available idle X1C / P1S printer')).toBeInTheDocument();
  });

  it('drops the more models when the target model changes', () => {
    const onChange = renderModelMode({ extraModels: ['P1S'] });

    fireEvent.change(screen.getAllByRole('combobox')[0], { target: { value: 'P1S' } });

    expect(onChange).toHaveBeenCalledWith([]);
  });

  it('keeps to the family when the file does not say its model', () => {
    renderModelMode({ slicedForModel: null });

    const group = screen.getByText('Also print on').parentElement!;
    expect(within(group).getAllByRole('checkbox').map((c) => c.parentElement!.textContent)).toEqual(['P1P', 'P1S']);
  });

  it('offers nothing for a model without a family', () => {
    renderModelMode({ targetModel: 'H2D', slicedForModel: 'H2D' });

    expect(screen.queryByText('Also print on')).not.toBeInTheDocument();
  });
});
