/**
 * A MakerWorld link handed over in the address (#3517): from a deep link, a
 * bookmark or the share sheet. It opens the MakerWorld tab and is resolved,
 * nothing more, and leaves the address so a refresh doesn't resolve it again.
 */

import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, it, expect, beforeEach, vi } from 'vitest';
import { screen, waitFor } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { render } from '../utils';
import { server } from '../mocks/server';
import { ModelSourcesPage } from '../../pages/ModelSourcesPage';
import { sharedLinkFrom } from '../../utils/sharedLink';

const LINK = 'https://makerworld.com/en/models/1400373';

const resolved = {
  model_id: 1400373,
  profile_id: null,
  design: { id: 1400373, title: 'Seed Starter', designCreator: { name: 'Meyui', avatar: '' }, coverUrl: '', license: 'Standard', downloadCount: 1, summary: '' },
  instances: [{ id: 1, profileId: 2, title: '9 cells', cover: '', materialCnt: 1, needAms: false, downloadCount: 1 }],
  already_imported_library_ids: [],
};

let resolvedUrls: string[];
let imports: number;

function serve() {
  resolvedUrls = [];
  imports = 0;
  server.use(
    http.get('*/makerworld/status', () => HttpResponse.json({ has_cloud_token: true, can_download: true })),
    http.get('*/makerworld/recent-imports', () => HttpResponse.json([])),
    http.get('*/library/folders', () => HttpResponse.json([])),
    http.get('*/settings/', () => HttpResponse.json({ preferred_slicer: 'bambu_studio' })),
    http.get('*/manyfold/status', () => HttpResponse.json({ configured: true, url: 'http://mf' })),
    http.get('*/manyfold/models', () =>
      HttpResponse.json({ total: 0, page: 1, has_next: false, has_previous: false, models: [] }),
    ),
    http.post('*/makerworld/resolve', async ({ request }) => {
      resolvedUrls.push(((await request.json()) as { url: string }).url);
      return HttpResponse.json(resolved);
    }),
    http.post('*/makerworld/import', () => {
      imports += 1;
      return HttpResponse.json({});
    }),
  );
}

describe('ModelSourcesPage: a shared MakerWorld link (#3517)', () => {
  beforeEach(() => {
    URL.createObjectURL = vi.fn(() => 'blob:preview');
    URL.revokeObjectURL = vi.fn();
    serve();
  });

  it('resolves a link given as url, once, and takes it out of the address', async () => {
    window.history.replaceState({}, '', `/model-sources?url=${encodeURIComponent(LINK)}`);
    render(<ModelSourcesPage />);

    expect(await screen.findByText('Seed Starter')).toBeInTheDocument();
    expect(screen.getByPlaceholderText(/https:\/\/makerworld\.com/i)).toHaveValue(LINK);
    expect(window.location.search).toBe('?tab=makerworld');
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(resolvedUrls).toEqual([LINK]);
    expect(imports).toBe(0);
  });

  it('finds the link in shared text and opens MakerWorld over another tab', async () => {
    const text = `Check out this model on MakerWorld! ${LINK}.`;
    window.history.replaceState({}, '', `/model-sources?tab=manyfold&text=${encodeURIComponent(text)}`);
    render(<ModelSourcesPage />);

    expect(await screen.findByText('Seed Starter')).toBeInTheDocument();
    expect(screen.getByRole('tab', { name: 'MakerWorld' })).toHaveAttribute('aria-selected', 'true');
    expect(resolvedUrls).toEqual([LINK]);
  });

  it('only clears a share without a link', async () => {
    window.history.replaceState({}, '', '/model-sources?tab=manyfold&text=nothing%20here');
    render(<ModelSourcesPage />);

    await waitFor(() => expect(window.location.search).toBe('?tab=manyfold'));
    expect(screen.getByRole('tab', { name: 'Manyfold' })).toHaveAttribute('aria-selected', 'true');
    expect(resolvedUrls).toEqual([]);
  });
});

describe('sharedLinkFrom', () => {
  const from = (query: string) => sharedLinkFrom(new URLSearchParams(query));

  it('takes url before text', () => {
    expect(from(`text=${encodeURIComponent('see https://a.example/1')}&url=${encodeURIComponent(LINK)}`)).toBe(LINK);
  });

  it('drops the punctuation a sentence puts after a link', () => {
    expect(from(`text=${encodeURIComponent(`(${LINK}).`)}`)).toBe(LINK);
  });

  it('keeps a profile anchor', () => {
    expect(from(`url=${encodeURIComponent(`${LINK}#profileId-1452154`)}`)).toBe(`${LINK}#profileId-1452154`);
  });

  it('ignores what is not an http link', () => {
    expect(from(`url=${encodeURIComponent('javascript:alert(1)')}&text=hello`)).toBeNull();
  });
});

describe('the web app manifest (#3517)', () => {
  it('offers Bambuddy in the share sheet, handing the share to Model Sources', () => {
    const manifest = JSON.parse(readFileSync(resolve(__dirname, '../../../public/manifest.json'), 'utf8'));

    expect(manifest.share_target).toEqual({
      action: '/model-sources',
      method: 'GET',
      params: { title: 'title', text: 'text', url: 'url' },
    });
  });
});
