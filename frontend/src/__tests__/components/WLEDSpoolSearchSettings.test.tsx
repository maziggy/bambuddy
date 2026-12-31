import { describe, expect, it } from 'vitest';
import { fireEvent, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { WLEDSpoolSearchSettings } from '../../components/WLEDSpoolSearchSettings';
import { emptyWledSpoolSearchConfig } from '../../utils/wledSpoolSearch';
import type { WLEDSpoolSearchConfig } from '../../api/client';
import { render } from '../utils';
import { server } from '../mocks/server';

const configUrl = '/api/v1/inventory/wled-search/config';

function config(over: Partial<WLEDSpoolSearchConfig> = {}): WLEDSpoolSearchConfig {
  return { ...emptyWledSpoolSearchConfig(), ...over };
}

describe('WLEDSpoolSearchSettings', () => {
  it('loads the saved configuration and saves edits', async () => {
    let savedBody: WLEDSpoolSearchConfig | null = null;
    server.use(
      http.get(configUrl, () => HttpResponse.json(config())),
      http.put(configUrl, async ({ request }) => {
        savedBody = await request.json() as WLEDSpoolSearchConfig;
        return HttpResponse.json(savedBody);
      }),
    );
    render(<WLEDSpoolSearchSettings />);

    expect(await screen.findByRole('heading', { name: 'Spool search highlighting' })).toBeInTheDocument();
    expect(await screen.findByText(/Set up the LEDs per storage location/)).toBeInTheDocument();
    expect(screen.getByLabelText('Enable spool search highlighting')).not.toBeChecked();
    expect(screen.getByLabelText('Brightness')).toHaveValue('100');
    expect(screen.getByLabelText('Highlight colour')).toHaveValue('#00e676');
    expect(screen.getByLabelText('Use spool colour')).not.toBeChecked();

    await userEvent.click(screen.getByLabelText('Enable spool search highlighting'));
    fireEvent.change(screen.getByLabelText('Brightness'), { target: { value: '60' } });
    fireEvent.change(screen.getByLabelText('Highlight colour'), { target: { value: '#ff0000' } });
    await userEvent.click(screen.getByLabelText('Use spool colour'));
    expect(screen.getByText('60%')).toBeInTheDocument();
    expect(screen.getByText('#FF0000')).toBeInTheDocument();

    await userEvent.click(screen.getByRole('button', { name: 'Save' }));

    await waitFor(() => expect(savedBody).not.toBeNull());
    expect(savedBody).toEqual({ enabled: true, brightness: 60, color: '#FF0000', spool_color: true });
    expect(await screen.findByText('Spool search settings saved')).toBeInTheDocument();
  });

  it('shows the backend 422 message without discarding the draft', async () => {
    server.use(
      http.get(configUrl, () => HttpResponse.json(config())),
      http.put(configUrl, () => HttpResponse.json({ detail: 'Highlight colour must be in #RRGGBB format' }, { status: 422 })),
    );
    render(<WLEDSpoolSearchSettings />);

    await screen.findByLabelText('Enable spool search highlighting');
    await userEvent.click(screen.getByLabelText('Enable spool search highlighting'));
    await userEvent.click(screen.getByRole('button', { name: 'Save' }));
    expect(await screen.findByText('Highlight colour must be in #RRGGBB format')).toBeInTheDocument();
    expect(screen.getByLabelText('Enable spool search highlighting')).toBeChecked();
  });

  it('shows a load error and retries', async () => {
    let calls = 0;
    server.use(
      http.get(configUrl, () => {
        calls += 1;
        if (calls === 1) return HttpResponse.json({ detail: 'boom' }, { status: 500 });
        return HttpResponse.json(config({ enabled: true, brightness: 40, spool_color: true }));
      }),
    );
    render(<WLEDSpoolSearchSettings />);

    expect(await screen.findByText('Could not load spool search settings.')).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Try again' }));
    await waitFor(() => expect(screen.getByLabelText('Enable spool search highlighting')).toBeChecked());
    expect(screen.getByLabelText('Brightness')).toHaveValue('40');
    expect(screen.getByLabelText('Use spool colour')).toBeChecked();
  });
});
