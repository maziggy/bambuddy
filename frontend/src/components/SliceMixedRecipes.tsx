import { useTranslation } from 'react-i18next';
import type { MixedRecipe } from '../types/plates';
import { mixedRecipeEdits } from '../utils/sliceMixedRecipes';
import { NumberField } from './ui';

interface SliceMixedRecipesProps {
  recipes: MixedRecipe[];
  drafts: Record<number, string[]>;
  disabled: boolean;
  onChange: (slot: number, values: string[]) => void;
}

export function SliceMixedRecipes({ recipes, drafts, disabled, onChange }: SliceMixedRecipesProps) {
  const { t } = useTranslation();
  return (
    <section className="space-y-3">
      <h4 className="font-medium text-white">{t('slice.mixedRecipes.title')}</h4>
      <p className="text-sm text-bambu-gray">{t('slice.mixedRecipes.hint')}</p>
      {recipes.map(recipe => {
        const values = drafts[recipe.slot_id] ?? (recipe.gradient_range ?? recipe.ratios).map(share => String(share / 100));
        const invalid = mixedRecipeEdits([recipe], drafts) === null;
        const fields = recipe.gradient_range
          ? [t('slice.mixedRecipes.start', { slot: recipe.components[0] }), t('slice.mixedRecipes.end', { slot: recipe.components[0] })]
          : recipe.components.map(slot => t('slice.mixedRecipes.component', { slot }));
        return (
          <fieldset key={recipe.slot_id} disabled={disabled} className="min-w-0 rounded-md border border-bambu-dark-tertiary p-3">
            <legend className="px-1 text-sm font-medium text-white">
              {t('slice.mixedRecipes.recipe', { slot: recipe.slot_id })}
            </legend>
            <div className="grid gap-3 sm:grid-cols-2">
              {fields.map((label, index) => (
                <NumberField
                  key={label}
                  label={label}
                  inputMode="decimal"
                  min={recipe.gradient_range ? 0 : 0.01}
                  max={100}
                  step={0.01}
                  stepperTabIndex={-1}
                  value={values[index]}
                  disabled={disabled}
                  aria-invalid={invalid || undefined}
                  onValueChange={value => {
                    const next = [...values];
                    next[index] = value;
                    onChange(recipe.slot_id, next);
                  }}
                  className="max-[768px]:min-h-[44px]!"
                />
              ))}
            </div>
            {invalid && (
              <p className="mt-2 text-sm text-red-700 dark:text-red-400" role="alert">
                {t(recipe.gradient_range ? 'slice.mixedRecipes.invalidGradient' : 'slice.mixedRecipes.invalidShares')}
              </p>
            )}
          </fieldset>
        );
      })}
    </section>
  );
}
