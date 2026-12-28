import { useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { api } from '../../api/client';
import { ApiError, getAuthSessionId } from '../../api/client/core';
import { printerPreviews, rawGcodeTargetsKey } from '../../api/client/printer-previews';
import { useToast } from '../../contexts/ToastContext';
import { Button } from '../Button';
import { Checkbox, Select, TextField } from '../ui';

export function RawGcodeQueueForm({ source, sha256, canAttest, onQueued, initialOrderLabel }: {
  source: { library_file_id: number } | { archive_id: number };
  sha256: string;
  canAttest: boolean;
  onQueued: () => void;
  initialOrderLabel?: string | null;
}) {
  const { t } = useTranslation();
  const { showToast } = useToast();
  const queryClient = useQueryClient();
  const [printerId, setPrinterId] = useState(0);
  const [material, setMaterial] = useState('');
  const [orderLabel, setOrderLabel] = useState(initialOrderLabel ?? '');
  const [plateReady, setPlateReady] = useState(false);
  const [missingMetadata, setMissingMetadata] = useState(false);
  const [attested, setAttested] = useState(false);
  const previews = useQuery({
    queryKey: [...rawGcodeTargetsKey, getAuthSessionId()],
    queryFn: printerPreviews.rawGcodeTargets,
    retry: false,
  });
  const targets = previews.data?.filter((printer) => printer.raw_gcode_profile) ?? [];
  const profile = targets.find((printer) => printer.id === printerId)?.raw_gcode_profile;
  const stage = useMutation({
    mutationFn: (profileSha: string) => api.stageRawGcode({
      printer_id: printerId,
      ...source,
      source_sha256: sha256,
      profile_sha256: profileSha,
      material: material.trim(),
      label: orderLabel.trim() || undefined,
      plate_ready: plateReady,
      confirm_missing_metadata: attested,
    }),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ['queue'] });
      showToast(t('rawGcodeBeta.staged'), 'success');
      onQueued();
    },
    onError: (error) => {
      setMissingMetadata(error instanceof ApiError && error.code === 'raw_gcode_metadata_missing');
      setAttested(false);
    },
  });

  function resetConfirmation() {
    stage.reset();
    setMissingMetadata(false);
    setAttested(false);
  }

  return (
    <fieldset className="space-y-3 rounded-lg border border-bambu-dark-tertiary p-3" disabled={stage.isPending}>
      <legend className="px-1 text-sm font-medium">{t('rawGcodeBeta.queue')}</legend>
      {previews.isPending && <p role="status">{t('common.loading')}</p>}
      {previews.isError && <p role="alert">{t('common.error')}</p>}
      {previews.isSuccess && targets.length === 0 && <p>{t('rawGcodeBeta.noProfile')}</p>}
      {targets.length > 0 && <>
        <Select label={t('rawGcodeBeta.target')} value={printerId} options={targets.map((printer) => ({
          value: printer.id,
          label: `${printer.name} (${printer.raw_gcode_profile?.name})`,
        }))} onValueChange={(id) => {
          setPrinterId(id);
          setPlateReady(false);
          resetConfirmation();
        }} />
        <TextField label={t('rawGcodeBeta.material')} value={material} maxLength={64}
          onValueChange={(value) => { setMaterial(value); resetConfirmation(); }} />
        <TextField label={t('queue.orderLabel')} value={orderLabel} maxLength={100} onValueChange={setOrderLabel} />
        <Checkbox label={t('rawGcodeBeta.plateReady')} checked={plateReady} onCheckedChange={setPlateReady} />
        {missingMetadata && canAttest && (
          <Checkbox label={t('rawGcodeBeta.attest')} checked={attested} onCheckedChange={setAttested} />
        )}
        {stage.isError && (!missingMetadata || !canAttest) && (
          <p role="alert" className="text-sm text-red-500">
            {t(missingMetadata ? 'rawGcodeBeta.needsAttestation' : 'rawGcodeBeta.refused')}
          </p>
        )}
        <Button type="button" disabled={!profile || !material.trim() || !plateReady || stage.isPending || (missingMetadata && !attested)}
          onClick={() => profile && stage.mutate(profile.sha256)}>
          {t('rawGcodeBeta.queue')}
        </Button>
      </>}
    </fieldset>
  );
}
