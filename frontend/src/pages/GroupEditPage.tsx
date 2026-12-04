import { useState, useMemo } from 'react';
import { Link, useParams, useNavigate } from 'react-router-dom';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { ArrowLeft, Save, Loader2, Search, Check, Minus, Shield, AlertTriangle, Printer as PrinterIcon } from 'lucide-react';
import { ADMIN_ONLY_PERMISSIONS, api } from '../api/client';
import type { FilamentRule, FilamentRuleMode, GroupCreate, GroupUpdate, Permission, PermissionCategory } from '../api/client';
import { Button } from '../components/Button';
import { Card } from '../components/Card';
import { FilamentAccessCard } from '../components/FilamentAccessCard';
import { useToast } from '../contexts/ToastContext';

export function GroupEditPage() {
  const { id } = useParams<{ id: string }>();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const { t } = useTranslation();
  const { showToast } = useToast();
  const isEditing = Boolean(id);

  const [name, setName] = useState('');
  const [description, setDescription] = useState('');
  const [permissions, setPermissions] = useState<Permission[]>([]);
  const [search, setSearch] = useState('');
  const [initialized, setInitialized] = useState(false);
  const [restrictFilaments, setRestrictFilaments] = useState(false);
  const [filamentMode, setFilamentMode] = useState<FilamentRuleMode>('block');
  const [filamentRules, setFilamentRules] = useState<FilamentRule[]>([]);
  // The rules plus one typed in the card but not added yet, which Save keeps (#3522).
  const [filamentRulesToSave, setFilamentRulesToSave] = useState<FilamentRule[] | null>(null);

  const { data: groupData, isLoading: groupLoading } = useQuery({
    queryKey: ['group', id],
    queryFn: () => api.getGroup(Number(id)),
    enabled: isEditing,
  });

  const { data: permissionsData, isLoading: permissionsLoading } = useQuery({
    queryKey: ['permissions'],
    queryFn: () => api.getPermissions(),
  });

  // Initialize form from fetched group data (once)
  if (isEditing && groupData && !initialized) {
    setName(groupData.name);
    setDescription(groupData.description || '');
    setPermissions(groupData.permissions);
    setRestrictFilaments(groupData.restrict_filaments ?? false);
    setFilamentMode(groupData.filament_rule_mode ?? 'block');
    setFilamentRules(groupData.filament_rules ?? []);
    setInitialized(true);
  }

  const createMutation = useMutation({
    mutationFn: (data: GroupCreate) => api.createGroup(data),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['groups'] });
      queryClient.invalidateQueries({ queryKey: ['group'] });
      showToast(t('groups.toast.created'));
      navigate('/settings?tab=users');
    },
    onError: (error: Error) => {
      showToast(error.message, 'error');
    },
  });

  const updateMutation = useMutation({
    mutationFn: (data: GroupUpdate) => api.updateGroup(Number(id), data),
    onSuccess: (updatedGroup) => {
      queryClient.invalidateQueries({ queryKey: ['groups'] });
      // Prime the single-group detail cache with the PATCH response body so
      // reopening the editor within the 60s default staleTime shows the
      // newly-saved permissions instead of the stale pre-update snapshot
      // (#1083). setQueryData alone is enough — we intentionally do NOT also
      // invalidate ['group', id] because that would trigger an immediate
      // background refetch that could race with / overwrite this primed value
      // in test environments where the GET handler is a static mock; in
      // production the server's GET would match this payload anyway.
      if (updatedGroup) {
        queryClient.setQueryData(['group', id], updatedGroup);
      }
      showToast(t('groups.toast.updated'));
      navigate('/settings?tab=users');
    },
    onError: (error: Error) => {
      showToast(error.message, 'error');
    },
  });

  const isSaving = createMutation.isPending || updateMutation.isPending;
  // Administrators see every printer regardless
  const isAdministrators = isEditing && groupData?.is_system === true && groupData.name === 'Administrators';

  const handleSave = () => {
    if (!name.trim()) {
      showToast(t('groups.toast.enterGroupName'), 'error');
      return;
    }
    if (isEditing) {
      // System groups refuse any permissions payload, so only send it when it
      // changed -- otherwise their description couldn't be saved at all.
      const permissionsChanged =
        !groupData ||
        permissions.length !== groupData.permissions.length ||
        permissions.some((p) => !groupData.permissions.includes(p));
      updateMutation.mutate({
        name: name !== groupData?.name ? name : undefined,
        description,
        permissions: groupData?.is_system && !permissionsChanged ? undefined : permissions,
        ...(isAdministrators
          ? {}
          : {
              restrict_filaments: restrictFilaments,
              filament_rule_mode: filamentMode,
              filament_rules: filamentRulesToSave ?? filamentRules,
            }),
      });
    } else {
      createMutation.mutate({
        name,
        description: description || undefined,
        permissions,
        restrict_filaments: restrictFilaments,
        filament_rule_mode: filamentMode,
        filament_rules: filamentRulesToSave ?? filamentRules,
      });
    }
  };

  const togglePermission = (perm: Permission) => {
    setPermissions((prev) =>
      prev.includes(perm) ? prev.filter((p) => p !== perm) : [...prev, perm]
    );
  };

  const toggleCategoryPermissions = (category: PermissionCategory, checked: boolean) => {
    const categoryPerms = category.permissions.map((p) => p.value);
    setPermissions((prev) => {
      const otherPerms = prev.filter((p) => !categoryPerms.includes(p));
      return checked ? [...otherPerms, ...categoryPerms] : otherPerms;
    });
  };

  const isCategoryFullySelected = (category: PermissionCategory) =>
    category.permissions.every((p) => permissions.includes(p.value));

  const isCategoryPartiallySelected = (category: PermissionCategory) => {
    const count = category.permissions.filter((p) => permissions.includes(p.value)).length;
    return count > 0 && count < category.permissions.length;
  };

  const selectAll = () => {
    if (permissionsData) {
      setPermissions(permissionsData.all_permissions);
    }
  };

  const clearAll = () => {
    setPermissions([]);
  };

  const searchLower = search.toLowerCase();

  const filteredCategories = useMemo(() => {
    if (!permissionsData) return [];
    if (!searchLower) return permissionsData.categories;
    return permissionsData.categories
      .map((cat) => ({
        ...cat,
        permissions: cat.permissions.filter((p) =>
          p.label.toLowerCase().includes(searchLower)
        ),
      }))
      .filter((cat) => cat.permissions.length > 0);
  }, [permissionsData, searchLower]);

  const totalPermissions = permissionsData?.all_permissions.length ?? 0;

  if (groupLoading || permissionsLoading) {
    return (
      <div className="flex items-center justify-center py-16">
        <Loader2 className="w-8 h-8 text-bambu-green animate-spin" />
      </div>
    );
  }

  return (
    <div className="space-y-6 max-w-5xl mx-auto">
      {/* Header */}
      <div className="flex items-center gap-3">
        <button
          onClick={() => navigate('/settings?tab=users')}
          className="p-2 rounded-lg hover:bg-bambu-dark-tertiary text-bambu-gray hover:text-white transition-colors"
        >
          <ArrowLeft className="w-5 h-5" />
        </button>
        <h1 className="text-xl font-bold text-white">
          {isEditing ? t('groups.editor.title') : t('groups.editor.createTitle')}
        </h1>
      </div>

      {/* System group warning */}
      {isEditing && groupData?.is_system && (
        <div className="flex items-center gap-3 px-4 py-3 rounded-lg bg-yellow-50 dark:bg-yellow-500/10 border border-yellow-300 dark:border-yellow-500/20 text-yellow-700 dark:text-yellow-400 text-sm">
          <AlertTriangle className="w-4 h-4 shrink-0" />
          {t('groups.form.systemGroupWarning')}
        </div>
      )}

      {/* Name + Description */}
      <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
        <div>
          <label className="block text-sm font-medium text-white mb-2">{t('groups.form.groupName')}</label>
          <input
            type="text"
            value={name}
            onChange={(e) => setName(e.target.value)}
            disabled={isEditing && groupData?.is_system}
            className="w-full px-4 py-3 bg-bambu-dark-secondary border border-bambu-dark-tertiary rounded-lg text-white placeholder-bambu-gray focus:outline-none focus:ring-2 focus:ring-bambu-green/50 focus:border-bambu-green transition-colors disabled:opacity-50"
            placeholder={t('groups.form.groupNamePlaceholder')}
          />
        </div>
        <div>
          <label className="block text-sm font-medium text-white mb-2">{t('groups.form.description')}</label>
          <input
            type="text"
            value={description}
            onChange={(e) => setDescription(e.target.value)}
            className="w-full px-4 py-3 bg-bambu-dark-secondary border border-bambu-dark-tertiary rounded-lg text-white placeholder-bambu-gray focus:outline-none focus:ring-2 focus:ring-bambu-green/50 focus:border-bambu-green transition-colors"
            placeholder={t('groups.form.descriptionPlaceholder')}
          />
        </div>
      </div>

      {/* Printer access (#1727) is managed on its own page */}
      <Card>
        <div className="p-4 flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-2 min-w-0">
            <PrinterIcon className="w-4 h-4 text-bambu-gray shrink-0" />
            <span className="text-white font-medium text-sm">{t('groups.editor.printerAccess')}</span>
            <span className="text-sm text-bambu-gray">
              {isAdministrators
                ? t('groups.editor.adminsSeeAllPrinters')
                : !isEditing
                ? t('groups.editor.printerAccessAfterCreate')
                : groupData?.restrict_printers
                ? t('groups.editor.printerAccessLimited', {
                    printers: groupData.printer_ids.length,
                    locations: groupData.locations?.length ?? 0,
                  })
                : t('groups.editor.printerAccessOpen')}
            </span>
          </div>
          {isEditing && !isAdministrators && (
            <Link
              to={`/settings?tab=users&sub=printer-access&group=${id}`}
              className="text-sm text-bambu-green hover:underline shrink-0"
            >
              {t('groups.editor.managePrinterAccess')}
            </Link>
          )}
        </div>
      </Card>

      {/* Filament access (#3522) */}
      <FilamentAccessCard
        enabled={restrictFilaments}
        mode={filamentMode}
        rules={filamentRules}
        disabled={isAdministrators}
        onChange={({ enabled, mode, rules }) => {
          setRestrictFilaments(enabled);
          setFilamentMode(mode);
          setFilamentRules(rules);
        }}
        onPendingRulesChange={setFilamentRulesToSave}
      />

      {/* Toolbar */}
      <div className="flex items-center justify-between flex-wrap gap-3">
        <div className="flex items-center gap-3">
          <span className="text-sm text-bambu-gray">
            {t('groups.editor.permissionsSelected', { count: permissions.length })} / {totalPermissions}
          </span>
          <Button size="sm" variant="ghost" onClick={selectAll}>
            {t('groups.editor.selectAll')}
          </Button>
          <Button size="sm" variant="ghost" onClick={clearAll}>
            {t('groups.editor.clearAll')}
          </Button>
        </div>
        <div className="relative">
          <Search className="w-4 h-4 absolute left-3 top-1/2 -translate-y-1/2 text-bambu-gray" />
          <input
            type="text"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder={t('groups.editor.search')}
            className="pl-9 pr-4 py-2 text-sm bg-bambu-dark-secondary border border-bambu-dark-tertiary rounded-lg text-white placeholder-bambu-gray focus:outline-none focus:ring-2 focus:ring-bambu-green/50 focus:border-bambu-green transition-colors w-64"
          />
        </div>
      </div>

      {/* Permission grid */}
      {filteredCategories.length === 0 ? (
        <div className="text-center py-12 text-bambu-gray">
          {t('groups.editor.noResults')}
        </div>
      ) : (
        <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
          {filteredCategories.map((category) => {
            // Use the full (unfiltered) category for selection logic
            const fullCategory = permissionsData!.categories.find((c) => c.name === category.name)!;
            const selectedCount = fullCategory.permissions.filter((p) => permissions.includes(p.value)).length;
            const totalCount = fullCategory.permissions.length;
            const fullySelected = isCategoryFullySelected(fullCategory);
            const partiallySelected = isCategoryPartiallySelected(fullCategory);

            return (
              <Card key={category.name}>
                <div className="sticky top-0 z-10 flex items-center justify-between px-4 py-3 bg-bambu-dark-secondary border-b border-bambu-dark-tertiary rounded-t-xl">
                  <div className="flex items-center gap-3">
                    <button
                      type="button"
                      onClick={() => toggleCategoryPermissions(fullCategory, !fullySelected)}
                      className={`w-5 h-5 rounded border flex items-center justify-center transition-colors shrink-0 ${
                        fullySelected
                          ? 'bg-bambu-green border-bambu-green'
                          : partiallySelected
                          ? 'bg-bambu-green/50 border-bambu-green'
                          : 'border-bambu-gray hover:border-white'
                      }`}
                    >
                      {fullySelected && <Check className="w-3 h-3 text-white" />}
                      {partiallySelected && !fullySelected && <Minus className="w-3 h-3 text-white" />}
                    </button>
                    <Shield className="w-4 h-4 text-bambu-gray shrink-0" />
                    <span className="text-white font-medium text-sm">{category.name}</span>
                  </div>
                  <span className="text-xs text-bambu-gray tabular-nums">
                    {selectedCount}/{totalCount}
                  </span>
                </div>
                <div className="p-3 space-y-1">
                  {category.permissions.map((perm) => (
                    <label
                      key={perm.value}
                      className="flex items-center gap-3 px-2 py-1.5 rounded hover:bg-bambu-dark-secondary cursor-pointer"
                    >
                      <input
                        type="checkbox"
                        checked={permissions.includes(perm.value)}
                        onChange={() => togglePermission(perm.value)}
                        className="w-4 h-4 shrink-0 rounded border-bambu-gray text-bambu-green focus:ring-bambu-green focus:ring-offset-0 bg-bambu-dark-secondary"
                      />
                      <span className="flex flex-col">
                        <span className="text-sm text-bambu-gray">{perm.label}</span>
                        {perm.value === 'websocket:connect' && (
                          <span className="text-xs text-bambu-gray/60">
                            {t('groups.editor.websocketHint')}
                          </span>
                        )}
                        {perm.value === 'camera:view_own' && (
                          <span className="text-xs text-bambu-gray/60">
                            {t('groups.editor.cameraViewOwnHint')}
                          </span>
                        )}
                        {ADMIN_ONLY_PERMISSIONS.has(perm.value) && (
                          <span className="text-xs text-bambu-gray/60">
                            {t('groups.editor.adminOnlyHint')}
                          </span>
                        )}
                      </span>
                    </label>
                  ))}
                </div>
              </Card>
            );
          })}
        </div>
      )}

      {/* Spacer for fixed bottom bar */}
      <div className="h-16" />

      {/* Fixed bottom bar */}
      <div className="fixed bottom-0 left-0 right-0 z-20 px-6 py-3 bg-bambu-dark-secondary border-t border-bambu-dark-tertiary flex items-center justify-center gap-3">
        <Button variant="secondary" onClick={() => navigate('/settings?tab=users')}>
          {t('common.cancel')}
        </Button>
        <Button onClick={handleSave} disabled={isSaving || !name.trim()}>
          {isSaving ? (
            <>
              <Loader2 className="w-4 h-4 animate-spin" />
              {t('common.saving')}
            </>
          ) : (
            <>
              <Save className="w-4 h-4" />
              {t('common.save')}
            </>
          )}
        </Button>
      </div>
    </div>
  );
}
