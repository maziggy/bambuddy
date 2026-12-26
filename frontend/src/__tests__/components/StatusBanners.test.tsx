import { describe, expect, it, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, act, cleanup } from '@testing-library/react';
import React from 'react';
import { OfflineBanner, SwUpdateBanner } from '../../components/StatusBanners';
import { useOnlineStatus } from '../../hooks/useOnlineStatus';
import { renderHook } from '@testing-library/react';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string, opts?: { defaultValue?: string }) => opts?.defaultValue ?? key, i18n: {} }),
}));

describe('SwUpdateBanner', () => {
  beforeEach(() => {
    sessionStorage.clear();
  });
  afterEach(() => {
    cleanup();
    sessionStorage.clear();
  });

  it('is hidden until the service worker announces an update', () => {
    render(<SwUpdateBanner />);
    expect(screen.queryByRole('status')).toBeNull();

    act(() => {
      window.dispatchEvent(new CustomEvent('printops:update-ready'));
    });
    expect(screen.getByText('A new app version is ready.')).toBeVisible();
  });

  it('reloads the app when the user accepts the update', () => {
    const reload = vi.fn();
    vi.stubGlobal('location', { ...window.location, reload });
    render(<SwUpdateBanner />);
    act(() => {
      window.dispatchEvent(new CustomEvent('printops:update-ready'));
    });
    fireEvent.click(screen.getByText('Reload'));
    expect(reload).toHaveBeenCalled();
    vi.unstubAllGlobals();
  });

  it('catches up on an update that was announced before the Layout mounted', () => {
    sessionStorage.setItem('printopsUpdateReady', '1');
    render(<SwUpdateBanner />);
    expect(screen.getByText('A new app version is ready.')).toBeVisible();
    // The flag is consumed so a reload does not re-prompt.
    expect(sessionStorage.getItem('printopsUpdateReady')).toBeNull();
  });

  it('stays dismissed for the session after the user closes it', () => {
    const { unmount } = render(<SwUpdateBanner />);
    act(() => {
      window.dispatchEvent(new CustomEvent('printops:update-ready'));
    });
    fireEvent.click(screen.getByTitle('Dismiss'));
    expect(screen.queryByText('A new app version is ready.')).toBeNull();
    unmount();

    render(<SwUpdateBanner />);
    act(() => {
      window.dispatchEvent(new CustomEvent('printops:update-ready'));
    });
    expect(screen.queryByText('A new app version is ready.')).toBeNull();
  });
});

describe('OfflineBanner', () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it('renders only while the browser reports offline', () => {
    const onlineSpy = vi.spyOn(navigator, 'onLine', 'get').mockReturnValue(true);
    const { rerender } = render(<OfflineBanner />);
    expect(screen.queryByText(/No connection/)).toBeNull();

    onlineSpy.mockReturnValue(false);
    act(() => {
      window.dispatchEvent(new Event('offline'));
    });
    rerender(<OfflineBanner />);
    expect(screen.getByText(/No connection/)).toBeVisible();

    onlineSpy.mockReturnValue(true);
    act(() => {
      window.dispatchEvent(new Event('online'));
    });
    rerender(<OfflineBanner />);
    expect(screen.queryByText(/No connection/)).toBeNull();
  });
});

describe('useOnlineStatus', () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it('flips with the online/offline events', () => {
    const onlineSpy = vi.spyOn(navigator, 'onLine', 'get').mockReturnValue(true);
    const { result } = renderHook(() => useOnlineStatus());
    expect(result.current).toBe(true);

    onlineSpy.mockReturnValue(false);
    act(() => {
      window.dispatchEvent(new Event('offline'));
    });
    expect(result.current).toBe(false);
  });
});
