import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { Link, MemoryRouter } from 'react-router-dom';
import { LivePrintWindowProvider, useOpenLivePrintWindow } from '../../contexts/LivePrintWindowContext';

const { status, plates, access, permission, gcode } = vi.hoisted(() => ({
  status: vi.fn(), plates: vi.fn(), access: vi.fn(), permission: vi.fn(),
  gcode: vi.fn((archive: number) => `/archives/${archive}/gcode`),
}));

vi.mock('../../api/client', () => ({ api: {
  getPrinterStatus: status, getArchivePlates: plates, getCameraAccess: access, getArchiveGcode: gcode,
} }));
vi.mock('../../contexts/AuthContext', () => ({ useAuth: () => ({ hasPermission: permission }) }));
vi.mock('../../components/PrintPlaybackModal', () => ({ default: ({ title, url, awaitingSource, onClose }: {
  title: string; url: string | null; awaitingSource: boolean; onClose: () => void;
}) => <section aria-label={title}>
  <span>{url ?? (awaitingSource ? 'loading' : 'unavailable')}</span>
  <button onClick={onClose}>Close {title}</button>
</section> }));

function showPrinters() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  function Cards() {
    const open = useOpenLivePrintWindow();
    return <>
      <button onClick={() => open?.({ printerId: 1, title: 'Printer one', archiveId: 10, plate: 2 })}>Open one</button>
      <button onClick={() => open?.({ printerId: 2, title: 'Printer two', archiveId: 20, plate: null })}>Open two</button>
      <button onClick={() => open?.({ printerId: 3, title: 'Printer three', archiveId: null, plate: null })}>Open three</button>
      <Link to="/projects">Projects</Link>
      <Link to="/">Printers</Link>
    </>;
  }
  render(<MemoryRouter><QueryClientProvider client={queryClient}><LivePrintWindowProvider><Cards /></LivePrintWindowProvider></QueryClientProvider></MemoryRouter>);
  return queryClient;
}

describe('live print windows', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    permission.mockImplementation((name: string) => ['camera:view', 'archives:read_all'].includes(name));
    status.mockImplementation(async (id: number) => ({
      state: 'RUNNING', connected: true, current_archive_id: id === 3 ? null : id * 10,
      current_plate_id: id === 1 ? 2 : null, layer_num: 1, total_layers: 4, stg_cur: 0,
    }));
    plates.mockImplementation(async (archive: number) => ({ plates: [{ index: archive === 10 ? 2 : 3 }] }));
    access.mockResolvedValue({ allowed: false });
  });

  it('loads on demand and keeps a separate window for each printer', async () => {
    showPrinters();
    expect(plates).not.toHaveBeenCalled();
    expect(status).not.toHaveBeenCalled();
    fireEvent.click(screen.getByText('Open one'));
    fireEvent.click(screen.getByText('Open two'));
    expect(await screen.findByText('/archives/10/gcode?plate=2')).toBeInTheDocument();
    expect(await screen.findByText('/archives/20/gcode?plate=3')).toBeInTheDocument();
    fireEvent.click(screen.getByText('Close Printer one'));
    expect(screen.queryByText('/archives/10/gcode?plate=2')).not.toBeInTheDocument();
    expect(screen.getByText('/archives/20/gcode?plate=3')).toBeInTheDocument();
  });

  it('never opens another plate when the reported archive or plate is missing', async () => {
    plates.mockResolvedValue({ plates: [{ index: 1 }] });
    showPrinters();
    fireEvent.click(screen.getByText('Open one'));
    fireEvent.click(screen.getByText('Open three'));
    await waitFor(() => expect(plates).toHaveBeenCalledExactlyOnceWith(10));
    await waitFor(() => expect(screen.getAllByText('unavailable')).toHaveLength(2));
    expect(gcode).not.toHaveBeenCalled();
  });

  it('only shows live windows on the Printers page and restores them on return', async () => {
    showPrinters();
    fireEvent.click(screen.getByText('Open one'));
    expect(await screen.findByText('/archives/10/gcode?plate=2')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('link', { name: 'Projects' }));
    expect(screen.queryByRole('region', { name: 'Printer one' })).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('link', { name: 'Printers' }));
    expect(await screen.findByText('/archives/10/gcode?plate=2')).toBeInTheDocument();
  });

  it('reads the active print status again when no push arrives', async () => {
    showPrinters();
    fireEvent.click(screen.getByText('Open one'));
    expect(await screen.findByText('/archives/10/gcode?plate=2')).toBeInTheDocument();
    await waitFor(() => expect(status).toHaveBeenCalledTimes(2), { timeout: 3500 });
  });

  it('waits for own-print access before requesting archive data', async () => {
    permission.mockImplementation((name: string) => ['camera:view_own', 'archives:read_own'].includes(name));
    showPrinters();
    fireEvent.click(screen.getByText('Open one'));
    await waitFor(() => expect(access).toHaveBeenCalledExactlyOnceWith(1));
    expect(await screen.findByText('unavailable')).toBeInTheDocument();
    expect(plates).not.toHaveBeenCalled();
    expect(gcode).not.toHaveBeenCalled();
  });

  it('removes the toolpath when an own-print window sees a different job', async () => {
    permission.mockImplementation((name: string) => ['camera:view_own', 'archives:read_own'].includes(name));
    access.mockResolvedValue({ allowed: true });
    const queryClient = showPrinters();
    fireEvent.click(screen.getByText('Open one'));
    expect(await screen.findByText('/archives/10/gcode?plate=2')).toBeInTheDocument();
    act(() => queryClient.setQueryData(['printerStatus', 1], {
      connected: true, state: 'RUNNING', current_archive_id: 11, current_plate_id: 1,
    }));
    expect(await screen.findByText('unavailable')).toBeInTheDocument();
    expect(screen.queryByText('/archives/10/gcode?plate=2')).not.toBeInTheDocument();
    expect(plates).toHaveBeenCalledExactlyOnceWith(10);
  });
});
