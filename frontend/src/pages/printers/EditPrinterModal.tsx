import { useCallback, useEffect, useRef, useState } from 'react';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { Checkbox, Select, TextField } from '../../components/ui';
import { AlertTriangle, Wrench } from 'lucide-react';
import { api } from '../../api/client';
import type { Printer, PrinterCreate, PrinterDiagnosticResult } from '../../api/client';
import { Card, CardContent } from '../../components/Card';
import { Button } from '../../components/Button';
import { useAuth } from '../../contexts/AuthContext';
import { useToast } from '../../contexts/ToastContext';
import { DiagnosticChecklist } from '../../components/ConnectionDiagnostic';
import { PrinterModelFields } from '../../components/PrinterModelFields';

export function EditPrinterModal({
  printer,
  onClose,
}: {
  printer: Printer;
  onClose: () => void;
}) {
  const { t: translateInterface } = useTranslation();
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const { showToast } = useToast();
  const { hasPermission } = useAuth();
  const canConfigurePlateClear = hasPermission('printers:clear_plate');
  const [form, setForm] = useState({
    name: printer.name,
    ip_address: printer.ip_address,
    access_code: '',
    model: printer.model || '',
    model_code: printer.model_code || '',
    location: printer.location || '',
    auto_archive: printer.auto_archive,
    is_active: printer.is_active,
    require_plate_clear: printer.require_plate_clear ?? null,
  });

  // Setup-time pre-flight — same warn-on-save as the Add-Printer dialog, so an
  // edit that breaks connectivity (e.g. a mistyped IP) is caught before save.
  const [checkingSave, setCheckingSave] = useState(false);
  const [saveWarning, setSaveWarning] = useState<PrinterDiagnosticResult | null>(null);
  const pendingCheck = useRef<symbol | null>(null);

  const updateMutation = useMutation({
    mutationFn: (data: Partial<PrinterCreate>) => api.updatePrinter(printer.id, data),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['printers'] });
      queryClient.invalidateQueries({ queryKey: ['printerStatus', printer.id] });
      onClose();
    },
    onError: (error: Error) => showToast(error.message || t('printers.toast.failedToUpdate'), 'error'),
  });

  const isSaving = updateMutation.isPending;
  const isBusy = checkingSave || isSaving;

  useEffect(() => () => { pendingCheck.current = null; }, []);

  const handleClose = useCallback(() => {
    if (isSaving) return;
    pendingCheck.current = null;
    onClose();
  }, [isSaving, onClose]);

  // Close on Escape key
  useEffect(() => {
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') handleClose();
    };
    window.addEventListener('keydown', handleKeyDown);
    return () => window.removeEventListener('keydown', handleKeyDown);
  }, [handleClose]);

  const doSave = () => {
    const data: Partial<PrinterCreate> = {
      name: form.name,
      ip_address: form.ip_address,
      model: form.model || undefined,
      model_code: form.model === 'H2C' ? form.model_code || undefined : undefined,
      location: form.location || undefined,
      auto_archive: form.auto_archive,
      is_active: form.is_active,
    };
    if (canConfigurePlateClear && form.require_plate_clear !== (printer.require_plate_clear ?? null)) {
      data.require_plate_clear = form.require_plate_clear;
    }
    // Only include access_code if it was changed
    if (form.access_code) {
      data.access_code = form.access_code;
    }
    updateMutation.mutate(data);
  };

  const updateConnection = (field: 'ip_address' | 'access_code', value: string) => {
    setSaveWarning(null);
    setForm((current) => ({ ...current, [field]: value }));
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (isBusy || pendingCheck.current !== null) return;

    const check = Symbol();
    pendingCheck.current = check;
    const previousWarning = saveWarning;
    setSaveWarning(null);
    setCheckingSave(true);
    const warning = await api.diagnoseConnection({
      ip_address: form.ip_address.trim(),
      serial_number: printer.serial_number,
      access_code: form.access_code || undefined,
    })
      .then((result) => result.checks.some((entry) => entry.status === 'fail') ? result : null)
      .catch(() => previousWarning);

    if (pendingCheck.current !== check) return;
    pendingCheck.current = null;
    setCheckingSave(false);
    if (warning) {
      setSaveWarning(warning);
      return;
    }
    doSave();
  };

  return (
    <div
      className="fixed inset-0 bg-black/50 flex items-start sm:items-center justify-center z-50 p-4 overflow-y-auto"
      onClick={handleClose}
    >
      <Card className="w-full max-w-md my-auto max-h-[calc(100dvh-2rem)] overflow-y-auto" onClick={(e: React.MouseEvent) => e.stopPropagation()}>
        <CardContent>
          <h2 className="text-xl font-semibold mb-4">{t('printers.editPrinter')}</h2>
          <form onSubmit={handleSubmit} className="space-y-4">
            <div>
              <label className="block text-sm text-bambu-gray mb-1">{t('printers.name')}</label>
              <TextField
                type="text"
                required
                className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white focus:border-bambu-green focus:outline-none"
                value={form.name}
                disabled={isBusy}
                onChange={(e) => setForm({ ...form, name: e.target.value })}
                placeholder={t('printers.modal.myPrinter')}
              />
            </div>
            <div>
              <label className="block text-sm text-bambu-gray mb-1">{t('printers.ipAddress')}</label>
              <TextField
                type="text"
                required
                pattern="(\d{1,3}(\.\d{1,3}){3}|[a-zA-Z0-9]([a-zA-Z0-9\-]{0,61}[a-zA-Z0-9])?(\.[a-zA-Z0-9]([a-zA-Z0-9\-]{0,61}[a-zA-Z0-9])?)*)"
                className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white focus:border-bambu-green focus:outline-none"
                value={form.ip_address}
                disabled={isBusy}
                onChange={(e) => updateConnection('ip_address', e.target.value)}
                placeholder="192.168.1.100 or printer.local"
              />
            </div>
            <div>
              <label className="block text-sm text-bambu-gray mb-1">{t('printers.serialNumber')}</label>
              <TextField
                type="text"
                disabled
                className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-bambu-gray cursor-not-allowed"
                value={printer.serial_number}
              />
              <p className="text-xs text-bambu-gray mt-1">{t('printers.serialCannotBeChanged')}</p>
            </div>
            <div>
              <label className="block text-sm text-bambu-gray mb-1">{t('printers.accessCode')}</label>
              <TextField
                type="password"
                className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white focus:border-bambu-green focus:outline-none"
                value={form.access_code}
                disabled={isBusy}
                onChange={(e) => updateConnection('access_code', e.target.value)}
                placeholder={t('printers.accessCodePlaceholder')}
              />
            </div>
            <PrinterModelFields
              label={t('printers.model')}
              model={form.model}
              modelCode={form.model_code}
              disabled={isBusy}
              onChange={(selection) => setForm((current) => ({ ...current, ...selection }))}
            />
            <div>
              <label className="block text-sm text-bambu-gray mb-1">{translateInterface("orders.runtimeInterface.locationGroup")}</label>
              <TextField
                type="text"
                className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white focus:border-bambu-green focus:outline-none"
                value={form.location}
                disabled={isBusy}
                onChange={(e) => setForm({ ...form, location: e.target.value })}
                placeholder={t('printers.modal.locationPlaceholder')}
              />
              <p className="text-xs text-bambu-gray mt-1">{t('printers.locationHelp')}</p>
            </div>
            <div className="flex items-center gap-2">
              <Checkbox
                id="edit_auto_archive"
                checked={form.auto_archive}
                disabled={isBusy}
                onChange={(e) => setForm({ ...form, auto_archive: e.target.checked })}
              />
              <label htmlFor="edit_auto_archive" className="text-sm text-bambu-gray">
                {t('printers.modal.autoArchiveLabel')}
              </label>
            </div>
            {canConfigurePlateClear && <Select
              label={t('settings.requirePlateClear')}
              value={form.require_plate_clear === null ? 'inherit' : String(form.require_plate_clear)}
              onValueChange={(value) => setForm((current) => ({
                ...current,
                require_plate_clear: value === 'inherit' ? null : value === 'true',
              }))}
              disabled={isBusy}
              options={[
                { value: 'inherit', label: t('settings.plateClearUseAppSetting') },
                { value: 'true', label: t('common.enabled') },
                { value: 'false', label: t('common.disabled') },
              ]}
            />}
            {/* Maintenance Mode toggle (#1476) — checkbox is the inverse of
                is_active because the user-facing concept is "is this printer
                in maintenance" not "is it active". */}
            <div>
              <div className="flex items-center gap-2">
                <Checkbox
                  id="edit_maintenance_mode"
                  checked={!form.is_active}
                  disabled={isBusy}
                  onChange={(e) => setForm({ ...form, is_active: !e.target.checked })}
                />
                <label htmlFor="edit_maintenance_mode" className="text-sm text-bambu-gray flex items-center gap-1.5">
                  <Wrench className="w-3.5 h-3.5 text-amber-600 dark:text-amber-400" />
                  {t('printers.maintenance.editFieldLabel')}
                </label>
              </div>
              <p className="text-xs text-bambu-gray/70 mt-1 ml-6">
                {t('printers.maintenance.editFieldHelp')}
              </p>
            </div>
            {saveWarning ? (
              <div className="rounded-lg bg-amber-50 dark:bg-amber-500/10 border border-amber-300 dark:border-amber-500/30 p-3 space-y-3">
                <div className="flex items-start gap-2">
                  <AlertTriangle className="w-4 h-4 mt-0.5 flex-shrink-0 text-amber-600 dark:text-amber-400" />
                  <p role="status" className="text-sm text-amber-700 dark:text-amber-300">{t('printers.addPreflight.warning')}</p>
                </div>
                <DiagnosticChecklist result={saveWarning} />
                <div className="flex gap-3">
                  <Button
                    type="submit"
                    variant="secondary"
                    disabled={updateMutation.isPending}
                    className="flex-1"
                  >
                    {t('common.retry')}
                  </Button>
                  <Button
                    type="button"
                    onClick={(event) => {
                      if (event.currentTarget.form?.reportValidity()) doSave();
                    }}
                    className="flex-1"
                    disabled={updateMutation.isPending}
                  >
                    {t('printers.addPreflight.saveAnyway')}
                  </Button>
                </div>
              </div>
            ) : (
              <div className="flex gap-3 pt-4">
                <Button type="button" variant="secondary" onClick={handleClose} disabled={isSaving} className="flex-1">
                  {t('common.cancel')}
                </Button>
                <Button
                  type="submit"
                  className="flex-1"
                  disabled={isBusy}
                >
                  {checkingSave
                    ? t('printers.addPreflight.checking')
                    : updateMutation.isPending
                      ? t('common.saving')
                      : t('printers.modal.saveChanges')}
                </Button>
              </div>
            )}
          </form>
        </CardContent>
      </Card>
    </div>
  );
}
