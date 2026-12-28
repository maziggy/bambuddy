import type { MixedRecipeEdit } from '../api/client/types/settings-slicer';
import type { MixedRecipe } from '../types/plates';

export function mixedRecipeEdits(
  recipes: MixedRecipe[],
  drafts: Record<number, string[]>,
): MixedRecipeEdit[] | null {
  const edits: MixedRecipeEdit[] = [];
  for (const recipe of recipes) {
    const draft = drafts[recipe.slot_id];
    if (!draft) continue;
    if (draft.some(value => !/^\d{1,3}(?:\.\d{0,2})?$/.test(value))) return null;
    const shares = draft.map(value => Math.round(Number(value) * 100));
    if (shares.some(share => share > 10_000)) return null;
    if (recipe.gradient_range) {
      if (shares.length !== 2) return null;
      edits.push({ slot_id: recipe.slot_id, gradient_range: [shares[0], shares[1]] });
    } else {
      if (
        shares.length !== recipe.components.length ||
        shares.includes(0) ||
        shares.reduce((total, share) => total + share, 0) !== 10_000
      ) return null;
      edits.push({ slot_id: recipe.slot_id, ratios: shares });
    }
  }
  return edits;
}
