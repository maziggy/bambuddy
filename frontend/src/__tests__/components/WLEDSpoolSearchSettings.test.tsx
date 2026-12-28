import { describe, expect, it } from 'vitest';
import { fireEvent, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { WLEDSpoolSearchSettings } from '../../components/WLEDSpoolSearchSettings';
import {
  emptyWledSpoolSearchConfig,
  validateWledSpoolSearchConfig,
} from '../../utils/wledSpoolSearch';
import type { WLEDSpoolSearchConfig } from '../../api/client';
import { render } from '../utils';
import { server } from '../mocks/server';

const configUrl = '/api/v1/inventory/wled-search/config';
const testUrl = '/api/v1/inventory/wled-search/test-connection';

function shelf(over: Partial<WLEDSpoolSearchConfig['shelves'][number]> = {}) {
  return {
    name: 'Billy-01',
    enabled: false,
    url: 'http://wled.local',
    segment_id: 0,
    rows: 4,
    cols: 5,
    pixels_per_spool: 2,
    ...over,
  };
}

function config(over: Partial<WLEDSpoolSearchConfig> = {}): WLEDSpoolSearchConfig {
  return { ...emptyWledSpoolSearchConfig(), shelves: [shelf()], ...over };
}

describe('validateWledSpoolSearchConfig', () => {
  it('accepts the default settings', () => {
    expect(validateWledSpoolSearchConfig(emptyWledSpoolSearchConfig())).toBeNull();
  });

  it('requires {shelf}, {row} and {col} exactly once', () => {
    const base = emptyWledSpoolSearchConfig();
    expect(validateWledSpoolSearchConfig({ ...base, location_format: '{shelf} {row}' })).toBe('wled.spoolSearch.formatInvalid');
    expect(validateWledSpoolSearchConfig({ ...base, location_format: '{shelf} {row} {col} {col}' })).toBe('wled.spoolSearch.formatInvalid');
    expect(validateWledSpoolSearchConfig({ ...base, location_format: '{shelf} {row} {col} {other}' })).toBe('wled.spoolSearch.formatInvalid');
    expect(validateWledSpoolSearchConfig({ ...base, location_format: 'Regal {shelf} Reihe {row} Spalte {col}' })).toBeNull();
  });

  it('checks shelf names, URLs and the LED limit', () => {
    expect(validateWledSpoolSearchConfig(config({ shelves: [shelf({ name: ' ' })] }))).toBe('wled.spoolSearch.nameRequired');
    expect(validateWledSpoolSearchConfig(config({ shelves: [shelf(), shelf({ name: 'billy-01' })] }))).toBe('wled.spoolSearch.nameDuplicate');
    expect(validateWledSpoolSearchConfig(config({ shelves: [shelf({ enabled: true, url: null })] }))).toBe('wled.spoolSearch.urlRequired');
    expect(validateWledSpoolSearchConfig(config({ shelves: [shelf({ enabled: false, url: null })] }))).toBeNull();
    expect(validateWledSpoolSearchConfig(config({ shelves: [shelf({ rows: 12, cols: 12, pixels_per_spool: 8 })] }))).toBe('wled.spoolSearch.tooManyLeds');
  });
});

describe('WLEDSpoolSearchSettings', () => {
  it('loads the saved configuration and saves edits including a new shelf', async () => {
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
    expect(await screen.findByLabelText('Shelf 1 name')).toHaveValue('Billy-01');
    expect(screen.getByLabelText('Shelf 1 WLED URL')).toHaveValue('http://wled.local');
    expect(screen.getByText('40 LEDs')).toBeInTheDocument();

    await userEvent.click(screen.getByLabelText('Enable spool search highlighting'));
    await userEvent.click(screen.getByRole('button', { name: 'Add shelf' }));
    await userEvent.type(screen.getByLabelText('Shelf 2 name'), 'Billy-02');
    const shelfTwo = screen.getByTestId('wled-spool-shelf-2');
    await userEvent.click(within(shelfTwo).getByLabelText('Enable shelf 2'));
    await userEvent.type(within(shelfTwo).getByLabelText('Shelf 2 WLED URL'), 'http://wled2.local');
    await userEvent.clear(within(shelfTwo).getByLabelText('Shelf 2 WLED segment'));
    await userEvent.type(within(shelfTwo).getByLabelText('Shelf 2 WLED segment'), '1');

    await userEvent.click(screen.getByRole('button', { name: 'Save' }));

    await waitFor(() => expect(savedBody).not.toBeNull());
    expect(savedBody).toEqual(expect.objectContaining({
      enabled: true,
      shelves: [
        expect.objectContaining({ name: 'Billy-01', enabled: false, url: 'http://wled.local' }),
        expect.objectContaining({ name: 'Billy-02', enabled: true, url: 'http://wled2.local', segment_id: 1 }),
      ],
    }));
    expect(await screen.findByText('Spool search settings saved')).toBeInTheDocument();
  });

  it('shows validation problems and keeps Save disabled until they are fixed', async () => {
    server.use(http.get(configUrl, () => HttpResponse.json(config({ shelves: [shelf({ name: '', enabled: true, url: null })] }))));
    render(<WLEDSpoolSearchSettings />);

    const save = await screen.findByRole('button', { name: 'Save' });
    expect(save).toBeDisabled();
    expect(screen.getByText('Every shelf needs a name.')).toBeInTheDocument();

    await userEvent.type(screen.getByLabelText('Shelf 1 name'), 'Shelf A');
    expect(screen.getByText('Enabled shelves need a WLED URL.')).toBeInTheDocument();
    expect(save).toBeDisabled();

    await userEvent.type(screen.getByLabelText('Shelf 1 WLED URL'), 'http://wled.local');
    expect(save).toBeEnabled();

    const rows = screen.getByLabelText('Shelf 1 rows');
    await userEvent.clear(rows);
    await userEvent.type(rows, '12');
    const cols = screen.getByLabelText('Shelf 1 columns');
    await userEvent.clear(cols);
    await userEvent.type(cols, '12');
    const pixels = screen.getByLabelText('Shelf 1 pixels per spool');
    await userEvent.clear(pixels);
    await userEvent.type(pixels, '8');
    expect(screen.getByText('A shelf can have at most 300 LEDs.')).toBeInTheDocument();
    expect(save).toBeDisabled();

    const format = screen.getByLabelText('Location format');
    fireEvent.change(format, { target: { value: '{shelf} {row}' } });
    expect(screen.getByText('The location format must contain {shelf}, {row} and {col} exactly once.')).toBeInTheDocument();
  });

  it('caps the shelf count at four and removes shelves', async () => {
    server.use(http.get(configUrl, () => HttpResponse.json(config({
      shelves: [
        shelf({ name: 'A' }),
        shelf({ name: 'B', segment_id: 1 }),
        shelf({ name: 'C', segment_id: 2 }),
        shelf({ name: 'D', segment_id: 3 }),
      ],
    }))));
    render(<WLEDSpoolSearchSettings />);

    expect(await screen.findByRole('button', { name: 'Add shelf' })).toBeDisabled();
    await userEvent.click(screen.getByRole('button', { name: 'Remove shelf 2' }));
    expect(screen.queryByLabelText('Shelf 4 name')).toBeNull();
    expect(screen.getByLabelText('Shelf 2 name')).toHaveValue('C');
    expect(screen.getByLabelText('Shelf 3 name')).toHaveValue('D');
    expect(screen.getByRole('button', { name: 'Add shelf' })).toBeEnabled();
  });

  it('tests the WLED connection and shows identity, version and LED count', async () => {
    const testedUrls: string[] = [];
    server.use(
      http.get(configUrl, () => HttpResponse.json(config())),
      http.post(testUrl, async ({ request }) => {
        const body = await request.json() as { url: string };
        testedUrls.push(body.url);
        return HttpResponse.json({ name: 'Shelf LEDs', version: '0.15.0', leds: 40, max_segments: 16 });
      }),
    );
    render(<WLEDSpoolSearchSettings />);

    const button = await screen.findByRole('button', { name: 'Test connection' });
    await userEvent.click(button);
    expect(await screen.findByText('Connected to WLED (Shelf LEDs) · v0.15.0 · 40 LEDs')).toBeInTheDocument();
    expect(testedUrls).toEqual(['http://wled.local']);
  });

  it('shows the backend 422 message and a generic failure for connection tests', async () => {
    let calls = 0;
    server.use(
      http.get(configUrl, () => HttpResponse.json(config())),
      http.post(testUrl, () => {
        calls += 1;
        if (calls === 1) return HttpResponse.json({ detail: 'Invalid WLED URL' }, { status: 422 });
        return HttpResponse.json({}, { status: 502 });
      }),
    );
    render(<WLEDSpoolSearchSettings />);

    await userEvent.click(await screen.findByRole('button', { name: 'Test connection' }));
    expect((await screen.findAllByText('Invalid WLED URL')).length).toBeGreaterThan(0);

    await userEvent.click(screen.getByRole('button', { name: 'Test connection' }));
    expect(await screen.findByText('Unable to connect to WLED.')).toBeInTheDocument();
  });

  it('shows the 422 save message without discarding the draft', async () => {
    server.use(
      http.get(configUrl, () => HttpResponse.json(config())),
      http.put(configUrl, () => HttpResponse.json({ detail: 'Shelf name is already used' }, { status: 422 })),
    );
    render(<WLEDSpoolSearchSettings />);

    const name = await screen.findByLabelText('Shelf 1 name');
    await userEvent.clear(name);
    await userEvent.type(name, 'Billy-02');
    await userEvent.click(screen.getByRole('button', { name: 'Save' }));
    expect(await screen.findByText('Shelf name is already used')).toBeInTheDocument();
    expect(name).toHaveValue('Billy-02');
  });

  it('shows a load error and retries', async () => {
    let calls = 0;
    server.use(
      http.get(configUrl, () => {
        calls += 1;
        if (calls === 1) return HttpResponse.json({ detail: 'boom' }, { status: 500 });
        return HttpResponse.json(config());
      }),
    );
    render(<WLEDSpoolSearchSettings />);

    expect(await screen.findByText('Could not load spool search settings.')).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Try again' }));
    expect(await screen.findByLabelText('Shelf 1 name')).toHaveValue('Billy-01');
  });
});
