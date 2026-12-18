import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { MapPin } from 'lucide-react';
import { api } from '../api/client';
import type { Printer } from '../api/client';
import { useAuth } from '../contexts/AuthContext';
import { useToast } from '../contexts/ToastContext';
import { ConfirmModal } from './ConfirmModal';

interface PrinterAddressSightingProps {
  printer: Pick<Printer, 'id' | 'name' | 'ip_address'>;
}

/**
 * Shown on an offline printer's card when the printer was heard announcing
 * itself at another address, as one on DHCP does after a power cycle (#3598).
 * Updating is the same printer edit as changing the address by hand; keeping
 * the address stops the question for the address seen.
 */
export function PrinterAddressSighting({ printer }: PrinterAddressSightingProps) {
  const { t } = useTranslation();
  const { hasPermission } = useAuth();
  const { showToast } = useToast();
  const queryClient = useQueryClient();
  const [open, setOpen] = useState(false);

  // Refreshed by the printer_address_seen WebSocket event, not polled.
  const { data } = useQuery({
    queryKey: ['printerAddressSighting', printer.id],
    queryFn: () => api.getPrinterAddressSighting(printer.id),
    staleTime: Infinity,
  });
  const seenAt = data?.ip_address ?? null;

  const settle = () => {
    setOpen(false);
    queryClient.invalidateQueries({ queryKey: ['printerAddressSighting', printer.id] });
  };

  const update = useMutation({
    mutationFn: (ipAddress: string) => api.updatePrinter(printer.id, { ip_address: ipAddress }),
    onSuccess: (_updated, ipAddress) => {
      showToast(t('printers.addressSighting.updated', { name: printer.name, ip: ipAddress }));
      queryClient.invalidateQueries({ queryKey: ['printers'] });
      settle();
    },
    onError: (error: Error) => showToast(error.message || t('printers.addressSighting.updateFailed'), 'error'),
  });

  const keep = useMutation({
    mutationFn: () => api.dismissPrinterAddressSighting(printer.id),
    onSuccess: settle,
    onError: (error: Error) => showToast(error.message || t('printers.addressSighting.updateFailed'), 'error'),
  });

  if (!seenAt || !hasPermission('printers:update')) return null;

  return (
    <>
      <button
        type="button"
        data-testid="printer-address-sighting"
        onClick={() => setOpen(true)}
        className="flex items-center gap-1 px-2 py-1 rounded-full text-xs cursor-pointer bg-status-warning/20 text-status-warning hover:opacity-80 transition-opacity"
        title={t('printers.addressSighting.title')}
      >
        <MapPin className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)]" />
        {t('printers.addressSighting.pill', { ip: seenAt })}
      </button>
      {open && (
        // React events bubble through the portal to the card's onClick.
        <div onClick={(e) => e.stopPropagation()}>
          <ConfirmModal
            title={t('printers.addressSighting.title')}
            message={t('printers.addressSighting.message', {
              name: printer.name,
              ip: seenAt,
              current: printer.ip_address,
            })}
            confirmText={t('printers.addressSighting.update')}
            cancelText={t('printers.addressSighting.keep', { current: printer.ip_address })}
            cancelVariant="secondary"
            isLoading={update.isPending || keep.isPending}
            // Keeping the address is an answer too: a stray click must not give it.
            dismissible={false}
            onConfirm={() => update.mutate(seenAt)}
            onCancel={() => keep.mutate()}
          />
        </div>
      )}
    </>
  );
}
