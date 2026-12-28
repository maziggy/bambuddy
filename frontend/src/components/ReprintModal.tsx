import { useQuery } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { api, type Archive, type PrintQueueItem } from '../api/client';
import { getAuthSessionId } from '../api/client/core';
import { printerPreviews, rawGcodeConfigurationKey } from '../api/client/printer-previews';
import { useAuth } from '../contexts/AuthContext';
import { queueItemDisplayName } from '../utils/queueItemName';
import { PrintModal } from './PrintModal';
import { RawGcodeQueueForm } from './PrintModal/RawGcodeQueueForm';
import { Modal } from './ui';

type ArchiveSource = Pick<Archive, 'id' | 'filename' | 'print_name' | 'plate_id'>;

function RawArchiveReprint({ archive, onClose, initialOrderLabel }: {
  archive: ArchiveSource; onClose: () => void; initialOrderLabel?: string | null;
}) {
  const { t } = useTranslation();
  const { authEnabled, hasPermission } = useAuth();
  const canStage = authEnabled && hasPermission('printers:read') && hasPermission('queue:create');
  const sessionId = getAuthSessionId();
  const beta = useQuery({
    queryKey: [...rawGcodeConfigurationKey, sessionId],
    queryFn: printerPreviews.rawGcodeConfiguration,
    enabled: canStage,
    retry: false,
  });
  const source = useQuery({
    queryKey: ['raw-archive-source', archive.id, sessionId],
    queryFn: () => api.getArchive(archive.id),
    enabled: canStage && beta.data?.enabled === true,
    retry: false,
  });
  const loading = canStage && (beta.isPending || (beta.data?.enabled && source.isPending));
  const contentHash = source.data?.extra_data?.raw_gcode && source.data.content_hash;
  return (
    <Modal open onClose={onClose} title={t('rawGcodeBeta.queue')} description={archive.print_name || archive.filename}
      closeLabel={t('common.close')}>
      {canStage && beta.data?.enabled && typeof contentHash === 'string'
        ? <RawGcodeQueueForm source={{ archive_id: archive.id }} sha256={contentHash}
            canAttest={hasPermission('printers:update')} onQueued={onClose} initialOrderLabel={initialOrderLabel} />
        : <p role={loading ? 'status' : 'alert'}>{t(loading ? 'common.loading' : 'rawGcodeBeta.refused')}</p>}
    </Modal>
  );
}

export function ArchiveReprintModal({ archive, onClose, projectId }: {
  archive: ArchiveSource; onClose: () => void; projectId?: number;
}) {
  if (archive.filename.toLowerCase().endsWith('.gcode')) return <RawArchiveReprint archive={archive} onClose={onClose} />;
  return <PrintModal mode="create" archiveId={archive.id} archiveName={archive.print_name || archive.filename}
    preselectPlateId={archive.plate_id} projectId={projectId} onClose={onClose} />;
}

export function QueueReprintModal({ item, onClose }: { item: PrintQueueItem; onClose: () => void }) {
  const { t } = useTranslation();
  const name = queueItemDisplayName(item, (n) => t('common.plusNMore', { count: n }));
  if (item.raw_gcode_staged && item.archive_id !== null) {
    return <RawArchiveReprint archive={{ id: item.archive_id, filename: name, print_name: name, plate_id: null }}
      onClose={onClose} initialOrderLabel={item.label} />;
  }
  return <PrintModal mode="create" archiveId={item.archive_id ?? undefined} libraryFileId={item.library_file_id ?? undefined}
    archiveName={name} initialOrderLabel={item.label}
    preselectPlateId={item.plate_id} onClose={onClose} />;
}
