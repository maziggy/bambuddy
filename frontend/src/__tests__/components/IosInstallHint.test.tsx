import { describe, expect, it, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, cleanup } from '@testing-library/react';
import React from 'react';
import { IosInstallHint } from '../../components/IosInstallHint';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, opts?: { defaultValue?: string }) => opts?.defaultValue ?? key,
  }),
}));

function stubEnv({ ios, standalone }: { ios: boolean; standalone: boolean }) {
  vi.stubGlobal('navigator', {
    userAgent: ios ? 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X)' : 'Mozilla/5.0 (Macintosh; Intel Mac OS X)',
    maxTouchPoints: ios ? 5 : 1,
    standalone,
  });
  vi.stubGlobal('matchMedia', vi.fn().mockReturnValue({ matches: standalone }));
}

describe('IosInstallHint', () => {
  // The global test setup replaces localStorage with bare vi.fn()s; back
  // them with a real map so the dismissal actually persists in this file.
  const store = new Map<string, string>();

  beforeEach(() => {
    store.clear();
    vi.mocked(localStorage.getItem).mockImplementation((key: string) => store.get(key) ?? null);
    vi.mocked(localStorage.setItem).mockImplementation((key: string, value: string) => {
      store.set(key, value);
    });
  });
  afterEach(() => {
    cleanup();
    store.clear();
    vi.unstubAllGlobals();
  });

  it('shows the share-sheet instructions on iOS Safari', () => {
    stubEnv({ ios: true, standalone: false });
    render(<IosInstallHint />);
    expect(screen.getByText(/nav.installAppIosHint/)).toBeVisible();
  });

  it('stays hidden once the app runs standalone (installed)', () => {
    stubEnv({ ios: true, standalone: true });
    render(<IosInstallHint />);
    expect(screen.queryByText(/nav.installAppIosHint/)).toBeNull();
  });

  it('stays hidden on other platforms', () => {
    stubEnv({ ios: false, standalone: false });
    render(<IosInstallHint />);
    expect(screen.queryByText(/nav.installAppIosHint/)).toBeNull();
  });

  it('does not return after being dismissed', () => {
    stubEnv({ ios: true, standalone: false });
    const { unmount } = render(<IosInstallHint />);
    fireEvent.click(screen.getByTitle('Dismiss'));
    expect(screen.queryByText(/nav.installAppIosHint/)).toBeNull();
    unmount();

    render(<IosInstallHint />);
    expect(screen.queryByText(/nav.installAppIosHint/)).toBeNull();
  });
});
