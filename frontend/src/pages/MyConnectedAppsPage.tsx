import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { AppWindow, Info, Loader2, Unplug } from 'lucide-react';
import { api, type ConnectedAppGrant } from '../api/client';
import { Card, CardContent } from '../components/Card';
import { ConfirmModal } from '../components/ConfirmModal';
import { useAuth } from '../contexts/AuthContext';
import { useToast } from '../contexts/ToastContext';
import { formatDate } from '../utils/date';

/**
 * Connected apps (#3293): the apps the signed-in user let in with their
 * Bambuddy account, and revoking one. Every user's own, not only an admin's;
 * reached from the account menu. Revoking signs the app out of their account
 * at once and asks again at its next sign-in. Registering apps stays in
 * Settings > API Keys > Connected Apps.
 */
export function MyConnectedAppsPage() {
  const { t } = useTranslation();
  const { authEnabled, user } = useAuth();
  const { showToast } = useToast();
  const queryClient = useQueryClient();
  const [confirm, setConfirm] = useState<ConnectedAppGrant | null>(null);

  // Per user: what they let in is theirs.
  const queryKey = ['my-connected-apps', user?.id ?? null];
  const { data: grants = [], isLoading, isError } = useQuery({
    queryKey,
    queryFn: api.listMyConnectedApps,
    enabled: authEnabled,
  });

  const revoke = useMutation({
    mutationFn: (grant: ConnectedAppGrant) => api.revokeMyConnectedApp(grant.app_id),
    onSuccess: (_, grant) => {
      showToast(t('myConnectedApps.toast.revoked', { app: grant.app_name }));
      queryClient.invalidateQueries({ queryKey });
    },
    onError: (err: unknown) =>
      showToast(err instanceof Error ? err.message : t('myConnectedApps.toast.failed'), 'error'),
    onSettled: () => setConfirm(null),
  });

  return (
    <div className="p-4 md:p-8 space-y-4 max-w-5xl">
      <div className="flex items-start gap-3">
        <AppWindow className="w-6 h-6 text-bambu-green flex-shrink-0 mt-1" />
        <div>
          <h1 className="text-2xl font-bold text-white">{t('myConnectedApps.title')}</h1>
          <p className="text-sm text-bambu-gray mt-1">{t('myConnectedApps.subtitle')}</p>
        </div>
      </div>

      {!authEnabled ? (
        <Card>
          <CardContent className="py-3 px-4">
            <div className="flex items-start gap-2 text-sm text-bambu-gray">
              <Info className="w-4 h-4 text-blue-600 dark:text-blue-400 flex-shrink-0 mt-0.5" />
              <p>{t('myConnectedApps.requiresAuth')}</p>
            </div>
          </CardContent>
        </Card>
      ) : isLoading ? (
        <div className="flex justify-center py-8">
          <Loader2 className="w-6 h-6 animate-spin text-bambu-green" />
        </div>
      ) : isError ? (
        <Card>
          <CardContent className="py-4 text-sm text-red-600 dark:text-red-400">
            {t('myConnectedApps.loadFailed')}
          </CardContent>
        </Card>
      ) : grants.length === 0 ? (
        <Card>
          <CardContent className="py-4 text-sm text-bambu-gray">{t('myConnectedApps.empty')}</CardContent>
        </Card>
      ) : (
        <div className="space-y-3">
          {grants.map((grant) => (
            <Card key={grant.app_id}>
              <CardContent className="py-3 px-4">
                <div className="flex flex-col sm:flex-row sm:items-start gap-3">
                  <div className="flex-1 min-w-0 space-y-1">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="text-white font-medium break-words">{grant.app_name}</span>
                      <span className="px-2 py-0.5 text-xs rounded bg-bambu-dark-tertiary text-bambu-gray">
                        {grant.client_type === 'native'
                          ? t('myConnectedApps.typeNative')
                          : t('myConnectedApps.typeServer')}
                      </span>
                      {!grant.enabled && (
                        <span className="px-2 py-0.5 text-xs rounded bg-bambu-dark-tertiary text-bambu-gray">
                          {t('myConnectedApps.disabledBadge')}
                        </span>
                      )}
                    </div>
                    <p className="text-sm text-bambu-gray-light">
                      {grant.acts_as_user ? t('myConnectedApps.actsAsUser') : t('myConnectedApps.identityOnly')}
                    </p>
                    <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-0.5 text-xs text-bambu-gray">
                      <dt>{t('myConnectedApps.allowed')}</dt>
                      <dd>
                        {grant.granted_at
                          ? formatDate(grant.granted_at)
                          : grant.client_type === 'native'
                            ? t('myConnectedApps.asksEveryTime')
                            : '—'}
                      </dd>
                      <dt>{t('myConnectedApps.lastSignIn')}</dt>
                      <dd>{grant.last_sign_in_at ? formatDate(grant.last_sign_in_at) : '—'}</dd>
                      {grant.signed_in_until && (
                        <>
                          <dt>{t('myConnectedApps.signedInUntil')}</dt>
                          <dd>{formatDate(grant.signed_in_until)}</dd>
                        </>
                      )}
                    </dl>
                  </div>
                  <button
                    type="button"
                    onClick={() => setConfirm(grant)}
                    disabled={revoke.isPending}
                    className="inline-flex items-center justify-center gap-1 px-3 py-1.5 text-sm rounded-md text-red-700 dark:text-red-400 border border-red-500/40 hover:bg-red-500/10 disabled:opacity-50"
                    aria-label={t('myConnectedApps.revokeApp', { app: grant.app_name })}
                  >
                    <Unplug className="w-4 h-4" />
                    {t('myConnectedApps.revoke')}
                  </button>
                </div>
              </CardContent>
            </Card>
          ))}
        </div>
      )}

      {confirm && (
        <ConfirmModal
          variant="danger"
          title={t('myConnectedApps.confirm.title', { app: confirm.app_name })}
          message={
            confirm.acts_as_user
              ? t('myConnectedApps.confirm.bodyActsAsUser', { app: confirm.app_name })
              : t('myConnectedApps.confirm.bodyIdentityOnly', { app: confirm.app_name })
          }
          confirmText={t('myConnectedApps.revoke')}
          isLoading={revoke.isPending}
          onConfirm={() => revoke.mutate(confirm)}
          onCancel={() => setConfirm(null)}
        />
      )}
    </div>
  );
}
