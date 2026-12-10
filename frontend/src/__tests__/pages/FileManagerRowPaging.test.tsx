/**
 * The grid and list draw a large library a page at a time. Drawing every card
 * of a 9,000-file "All Files" view at once blocked the page for seconds.
 */

import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { act, fireEvent, screen, waitFor } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { render } from '../utils';
import { FileManagerPage } from '../../pages/FileManagerPage';
import { server } from '../mocks/server';

const files = Array.from({ length: 450 }, (_, i) => ({
  id: i + 1,
  filename: `part-${String(i + 1).padStart(3, '0')}.3mf`,
  file_type: '3mf',
  file_path: `/library/part-${i + 1}.3mf`,
  file_size: 4096,
  folder_id: null,
  thumbnail_path: null,
  print_name: null,
  print_time_seconds: null,
  print_count: 0,
  duplicate_count: 0,
  created_at: '2026-01-01T00:00:00Z',
}));

// Records each observer so a test can report its target as in view. When
// markerInView is set, observe() reports the target at once, as a real
// observer does for a target that is already in view.
let observers: { callback: IntersectionObserverCallback }[] = [];
let markerInView = false;
let viewMode = 'grid';
class RecordingObserver {
  callback: IntersectionObserverCallback;
  constructor(callback: IntersectionObserverCallback) {
    this.callback = callback;
    observers.push(this);
  }
  observe = vi.fn(() => {
    if (markerInView) this.callback([{ isIntersecting: true } as IntersectionObserverEntry], {} as IntersectionObserver);
  });
  unobserve = vi.fn();
  disconnect = vi.fn();
}

function cardCount() {
  return document.querySelectorAll('[data-file-id]').length;
}

function scrollToEnd() {
  act(() => {
    observers.at(-1)!.callback([{ isIntersecting: true } as IntersectionObserverEntry], {} as IntersectionObserver);
  });
}

describe('FileManagerPage row paging', () => {
  beforeEach(() => {
    observers = [];
    markerInView = false;
    viewMode = 'grid';
    vi.stubGlobal('IntersectionObserver', RecordingObserver);
    (localStorage.getItem as ReturnType<typeof vi.fn>).mockImplementation((key: string) =>
      key === 'library-view-mode' ? viewMode : null,
    );
    server.use(
      http.get('/api/v1/library/folders', () => HttpResponse.json([])),
      http.get('/api/v1/library/files', () => HttpResponse.json(files)),
      http.get('/api/v1/settings/', () => HttpResponse.json({ check_updates: false })),
      http.get('/api/v1/projects/', () => HttpResponse.json([])),
      http.get('/api/v1/archives/', () => HttpResponse.json([])),
    );
  });

  afterEach(() => {
    window.history.pushState({}, '', '/');
  });

  it.each(['grid', 'list'])('%s view: draws one page, then the next page when the end scrolls into view', async (mode) => {
    viewMode = mode;
    render(<FileManagerPage />);

    await screen.findByText('part-001.3mf');
    expect(cardCount()).toBe(200);
    expect(screen.queryByText('part-201.3mf')).toBeNull();

    scrollToEnd();
    await waitFor(() => expect(cardCount()).toBe(400));
    scrollToEnd();
    await waitFor(() => expect(cardCount()).toBe(450));
  });

  it('starts again at one page when a tag filter is set', async () => {
    const tagged = files.map((f, i) => (i === 0 ? { ...f, tags: [{ id: 7, name: 'bracket', color: null }] } : f));
    server.use(http.get('/api/v1/library/files', () => HttpResponse.json(tagged)));
    render(<FileManagerPage />);

    await screen.findByText('part-001.3mf');
    scrollToEnd();
    await waitFor(() => expect(cardCount()).toBe(400));

    fireEvent.click(screen.getByTitle('bracket'));
    await waitFor(() => expect(cardCount()).toBe(200));
  });

  it('draws the page of a highlighted file so it can scroll to it', async () => {
    server.use(http.get('/api/v1/library/files/440', () => HttpResponse.json(files[439])));
    window.history.pushState({}, '', '/files?highlight=440');
    render(<FileManagerPage />);

    await screen.findByText('part-440.3mf', undefined, { timeout: 3000 });
    expect(cardCount()).toBe(440);
  });

  it('draws the next page when the end is still in view after a page is added', async () => {
    markerInView = true;
    render(<FileManagerPage />);

    await waitFor(() => expect(cardCount()).toBe(450), { timeout: 3000 });
  });
});
