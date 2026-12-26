/**
 * Tests for the VirtualPrinterDiagnosticModal component.
 */

import { describe, it, expect, vi } from 'vitest';
import { screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { server } from '../mocks/server';
import { render } from '../utils';
import { VirtualPrinterDiagnosticModal } from '../../components/VirtualPrinterDiagnosticModal';
import type { VPDiagnosticResult } from '../../api/client';

const problemResult: VPDiagnosticResult = {
  vp_id: 3,
  vp_name: 'Garage VP',
  mode: 'archive',
  overall: 'problems',
  checks: [
    { id: 'enabled', status: 'pass', params: {} },
    { id: 'running', status: 'fail', params: {} },
    { id: 'port_mqtt', status: 'fail', params: { port: 8883 } },
  ],
};

/** Stub the diagnostic endpoint and count how often it is hit. */
function setupDiagnostic(result: VPDiagnosticResult): { calls: () => number } {
  let count = 0;
  server.use(
    http.get('*/virtual-printers/:id/diagnostic', () => {
      count += 1;
      return HttpResponse.json(result);
    }),
  );
  return { calls: () => count };
}

describe('VirtualPrinterDiagnosticModal', () => {
  it('runs the diagnostic on mount and renders the checks', async () => {
    const probe = setupDiagnostic(problemResult);

    render(<VirtualPrinterDiagnosticModal vpId={3} vpName="Garage VP" onClose={() => {}} />);

    expect(await screen.findByText(/Found problems that explain/)).toBeInTheDocument();
    expect(probe.calls()).toBe(1);
    // Per-check titles render; the port param is interpolated into the title.
    expect(screen.getByText('Services running')).toBeInTheDocument();
    expect(screen.getByText('Control service (port 8883)')).toBeInTheDocument();
  });

  it('re-runs the diagnostic when "Run again" is clicked', async () => {
    const probe = setupDiagnostic(problemResult);
    const user = userEvent.setup();

    render(<VirtualPrinterDiagnosticModal vpId={3} vpName="Garage VP" onClose={() => {}} />);

    await screen.findByText(/Found problems that explain/);
    expect(probe.calls()).toBe(1);

    await user.click(screen.getByText('Run again'));
    await waitFor(() => expect(probe.calls()).toBe(2));
  });

  it('calls onClose when the Close button is clicked', async () => {
    setupDiagnostic({ ...problemResult, overall: 'ok' });
    const onClose = vi.fn();
    const user = userEvent.setup();

    render(<VirtualPrinterDiagnosticModal vpId={3} vpName="Garage VP" onClose={onClose} />);

    await screen.findByText(/set up correctly/);
    await user.click(screen.getByText('Close'));
    expect(onClose).toHaveBeenCalled();
  });

  describe('whether the slicer trusts the certificate (#4030)', () => {
    const withTrust = (status: 'pass' | 'fail' | 'skip', params: Record<string, string> = {}): VPDiagnosticResult => ({
      ...problemResult,
      overall: status === 'fail' ? 'problems' : 'ok',
      checks: [
        { id: 'certificate', status: 'pass', params: {} },
        { id: 'slicer_trust', status, params },
      ],
    });

    it('names the slicer that refused the certificate and offers the CA and the guide', async () => {
      setupDiagnostic(withTrust('fail', { client: '192.168.1.20', at: '2026-12-17T13:02:00+00:00' }));
      server.use(
        http.get('*/virtual-printers/ca-certificate', () =>
          HttpResponse.json({ pem: 'PEM', fingerprint_sha256: 'AA:BB' }),
        ),
      );

      render(<VirtualPrinterDiagnosticModal vpId={3} vpName="Garage VP" onClose={() => {}} />);

      expect(await screen.findByText('Slicer trusts the certificate')).toBeInTheDocument();
      const detail = screen.getByText(/The slicer at 192\.168\.1\.20 refused the certificate/);
      expect(detail).toHaveTextContent('code=-1');
      // The UTC time is shown in the user's format, not as the raw ISO string.
      expect(detail).not.toHaveTextContent('2026-12-17T13:02');
      expect(detail).toHaveTextContent('2026');
      expect(screen.getByText('Server certificate')).toBeInTheDocument();
      await waitFor(() => expect(screen.getByRole('button', { name: /Download CA certificate/ })).toBeEnabled());
      expect(screen.getByRole('link', { name: /Setup guide/ })).toHaveAttribute(
        'href',
        'https://wiki.bambuddy.cool/features/virtual-printer/#tls-connection-failed-error-1',
      );
    });

    it('confirms trust once a slicer connected, without the CA actions', async () => {
      setupDiagnostic(withTrust('pass', { client: '192.168.1.20', at: '2026-12-17T13:05:00+00:00' }));

      render(<VirtualPrinterDiagnosticModal vpId={3} vpName="Garage VP" onClose={() => {}} />);

      expect(await screen.findByText(/connected securely/)).toBeInTheDocument();
      expect(screen.queryByRole('button', { name: /Download CA certificate/ })).not.toBeInTheDocument();
    });

    it('says it cannot tell before any slicer connected, and offers the CA', async () => {
      setupDiagnostic(withTrust('skip'));

      render(<VirtualPrinterDiagnosticModal vpId={3} vpName="Garage VP" onClose={() => {}} />);

      expect(await screen.findByText(/No slicer has connected since Bambuddy started/)).toBeInTheDocument();
      expect(screen.getByRole('button', { name: /Download CA certificate/ })).toBeInTheDocument();
      // The overall line only vouches for Bambuddy's side.
      expect(screen.getByText(/Bambuddy's side of this virtual printer is set up correctly/)).toBeInTheDocument();
    });
  });
});
