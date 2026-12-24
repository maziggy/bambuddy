/** The To do list's build plate swaps (#1306). */

import { beforeEach, describe, expect, it, vi } from 'vitest';
import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { render } from '../utils';
import { server } from '../mocks/server';
import type { QueueTodo } from '../../api/client';

const perms = vi.hoisted(() => ({ canControl: true }));
vi.mock('../../contexts/AuthContext', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../contexts/AuthContext')>();
  return {
    ...actual,
    useAuth: () => ({
      ...actual.useAuth(),
      hasPermission: (p: string) => p !== 'printers:control' || perms.canControl,
      hasAnyPermission: () => true,
    }),
  };
});

import { QueueTodoList } from '../../components/QueueTodoList';

function todo(printers: { id: number; name: string }[]): QueueTodo {
  const single = printers.length === 1;
  return {
    count: 1,
    groups: [{
      printer_id: single ? printers[0].id : null,
      printer_name: single ? printers[0].name : 'X1C',
      target_model: single ? null : 'X1C',
      entries: [{
        kind: 'swap_plate',
        jobs: [{ id: 1, name: 'Bracket', can_start: false }],
        filaments: [],
        printers,
        detail: null,
        plate: {
          base_type: 'smooth_pei', pattern: 'Carbon Fiber', label: 'Smooth PEI Plate · Carbon Fiber',
          fitted: single ? 'Textured PEI Plate' : null,
        },
      }],
    }],
  };
}

const A = { id: 1, name: 'Alpha' };
const B = { id: 2, name: 'Beta' };

describe('a build plate to swap', () => {
  const recorded = vi.fn();
  beforeEach(() => {
    vi.clearAllMocks();
    perms.canControl = true;
    server.use(
      http.put('/api/v1/printers/:id/installed-plate', async ({ params, request }) => {
        recorded(params.id, await request.json());
        return HttpResponse.json({ id: Number(params.id) });
      }),
    );
  });

  it('names both plates and records the swap', async () => {
    render(<QueueTodoList todo={todo([A])} />);
    const row = screen.getByTestId('todo-entry-swap_plate');
    expect(row).toHaveTextContent('Swap the build plate to Smooth PEI Plate · Carbon Fiber');
    expect(row).toHaveTextContent('Fitted now: Textured PEI Plate');
    expect(row).toHaveTextContent('Bracket');
    await userEvent.click(within(row).getByRole('button', { name: 'Plate swapped' }));
    await waitFor(() =>
      expect(recorded).toHaveBeenCalledWith('1', { plate_type: 'smooth_pei', pattern: 'Carbon Fiber' }),
    );
  });

  it('asks which printer when several would do', async () => {
    render(<QueueTodoList todo={todo([A, B])} />);
    const row = screen.getByTestId('todo-entry-swap_plate');
    expect(row).toHaveTextContent('Swap the build plate to Smooth PEI Plate · Carbon Fiber on Alpha or Beta');
    await userEvent.click(within(row).getByRole('button', { name: 'Swapped on Beta' }));
    await waitFor(() => expect(recorded).toHaveBeenCalledWith('2', expect.anything()));
    expect(recorded).toHaveBeenCalledTimes(1);
  });

  it('needs the permission of the printer card (printers:control)', () => {
    perms.canControl = false;
    render(<QueueTodoList todo={todo([A])} />);
    expect(screen.getByRole('button', { name: 'Plate swapped' })).toBeDisabled();
  });
});
