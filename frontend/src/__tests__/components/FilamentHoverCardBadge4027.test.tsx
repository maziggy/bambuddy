/**
 * The card's BBL/GEN badge without a read tag (#4027).
 *
 * The external slot has no tag reader, so a Bambu Lab spool there read GEN
 * next to its Bambu preset. Without a tag, the assigned spool's brand
 * (inventory or Spoolman) decides; the preset does not.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '../utils';
import { FilamentHoverCard } from '../../components/FilamentHoverCard';
import { isBambuLabBrand } from '../../utils/amsHelpers';

const untagged = {
  vendor: 'Generic' as const,
  profile: 'Bambu TPU 90A',
  colorName: 'Black',
  colorHex: '000000',
  kFactor: '0.020',
  fillLevel: null,
  trayUuid: null,
};

function spool(brand: string | null) {
  return { id: 41, material: 'TPU', subtype: '90A', brand, color_name: 'Black', rgba: '000000FF' };
}

async function badge(data: Record<string, unknown>, brand: string | null | undefined) {
  const result = render(
    <FilamentHoverCard
      data={{ ...untagged, ...data } as typeof untagged}
      inventory={brand === undefined ? { assignedSpool: null } : { assignedSpool: spool(brand) }}
    >
      <div>trigger</div>
    </FilamentHoverCard>,
  );
  fireEvent.mouseEnter(result.container.firstElementChild as HTMLElement);
  vi.advanceTimersByTime(100);
  await waitFor(() => expect(screen.queryByText(/^(BBL|GEN)$/)).toBeInTheDocument());
  return screen.getByText(/^(BBL|GEN)$/).textContent;
}

describe('FilamentHoverCard badge (#4027)', () => {
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
  });

  it.each([
    ['Bambu Lab', 'BBL'],
    ['bambulab', 'BBL'],
    ['Bambu', 'BBL'],
    ['Polymaker', 'GEN'],
    [null, 'GEN'],
  ])('an untagged slot with a %s spool reads %s', async (brand, expected) => {
    expect(await badge({}, brand)).toBe(expected);
  });

  it('an untagged slot with no spool reads GEN, whatever the preset', async () => {
    expect(await badge({}, undefined)).toBe('GEN');
  });

  it('a read tag reads BBL whatever the assigned spool says', async () => {
    expect(await badge({ vendor: 'Bambu Lab', trayUuid: 'A1B2C3D4E5F6A1B2C3D4E5F6A1B2C3D4' }, 'Polymaker')).toBe('BBL');
  });
});

describe('isBambuLabBrand', () => {
  it('matches the brand, not a word that starts like it', () => {
    expect(['Bambu Lab', ' BAMBU LAB ', 'BambuLab', 'Bambu'].map(isBambuLabBrand)).toEqual([true, true, true, true]);
    expect(['Bambuddy spools', 'Sunlu', '', null, undefined].map(isBambuLabBrand)).toEqual([false, false, false, false, false]);
  });
});
