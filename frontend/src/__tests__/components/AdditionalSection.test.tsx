import React from 'react';
import { describe, it, expect, vi } from 'vitest';
import { screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { render } from '../utils';
import { AdditionalSection } from '../../components/spool-form/AdditionalSection';
import { defaultFormData } from '../../components/spool-form/types';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string) => key,
  }),
}));

const baseProps = {
  formData: defaultFormData,
  updateField: vi.fn(),
  spoolCatalog: [],
  currencySymbol: '$',
  availableCategories: [],
  availableMaterialNumbers: [],
  globalLowStockThreshold: 20,
};

describe('AdditionalSection', () => {
  it('renders SpoolWeightPicker', () => {
    render(<AdditionalSection {...baseProps} />);
    // SpoolWeightPicker renders the 'inventory.coreWeight' label
    expect(screen.getByText('inventory.coreWeight')).toBeTruthy();
  });

  it('renders the material number field in internal mode (#2870)', () => {
    render(<AdditionalSection {...baseProps} spoolmanMode={false} />);
    expect(screen.getByText('inventory.materialNumber')).toBeTruthy();
  });

  it('hides the material number field in Spoolman mode (#2870)', () => {
    // In Spoolman mode the number is the filament-level article_number,
    // maintained in Spoolman itself — the form must not offer an input
    // whose value would be silently dropped.
    render(<AdditionalSection {...baseProps} spoolmanMode={true} />);
    expect(screen.queryByText('inventory.materialNumber')).toBeNull();
  });

  describe('storage location picker', () => {
    const locations = [
      { id: 1, name: 'Drybox 1', max_spools: 4, spool_count: 2 },
      { id: 2, name: 'Drybox 2', max_spools: 2, spool_count: 2 },
      { id: 3, name: 'Shelf A', max_spools: null, spool_count: 7 },
    ];

    it('labels each location with its free slots and marks full ones without disabling them', () => {
      render(<AdditionalSection {...baseProps} availableLocations={locations} />);
      expect(screen.getByRole('option', { name: 'Drybox 1 · locations.slotsFree' })).toBeEnabled();
      const full = screen.getByRole('option', { name: 'Drybox 2 · locations.slotsFull' });
      expect(full).toBeEnabled();
      // No limit set: just the name.
      expect(screen.getByRole('option', { name: 'Shelf A' })).toBeEnabled();
    });

    it('does not count the edited spool in the location it already sits in', () => {
      render(<AdditionalSection {...baseProps} availableLocations={locations} savedLocationId={2} />);
      // Drybox 2 holds 2 of 2, one of them is this spool, so one slot is free for it.
      expect(screen.getByRole('option', { name: 'Drybox 2 · locations.slotsFree' })).toBeInTheDocument();
    });

    it('sends the optional max spools with the new location', async () => {
      const onCreateLocation = vi.fn().mockResolvedValue({ id: 9, name: 'Drawer', max_spools: 6, spool_count: 0 });
      const user = userEvent.setup();
      render(<AdditionalSection {...baseProps} availableLocations={[]} onCreateLocation={onCreateLocation} />);
      await user.type(screen.getByPlaceholderText('locations.createPlaceholder'), 'Drawer');
      await user.type(screen.getByLabelText('locations.maxSpools'), '6');
      await user.click(screen.getByRole('button', { name: 'locations.addShort' }));
      await waitFor(() => expect(onCreateLocation).toHaveBeenCalledWith('Drawer', 6));
    });

    it('creates a location without limit when the max field stays empty', async () => {
      const onCreateLocation = vi.fn().mockResolvedValue({ id: 9, name: 'Drawer', max_spools: null, spool_count: 0 });
      const user = userEvent.setup();
      render(<AdditionalSection {...baseProps} availableLocations={[]} onCreateLocation={onCreateLocation} />);
      await user.type(screen.getByPlaceholderText('locations.createPlaceholder'), 'Drawer');
      await user.click(screen.getByRole('button', { name: 'locations.addShort' }));
      await waitFor(() => expect(onCreateLocation).toHaveBeenCalledWith('Drawer', null));
    });

    it('blocks Add while max spools is out of range', async () => {
      const onCreateLocation = vi.fn();
      const user = userEvent.setup();
      render(<AdditionalSection {...baseProps} availableLocations={[]} onCreateLocation={onCreateLocation} />);
      await user.type(screen.getByPlaceholderText('locations.createPlaceholder'), 'Drawer');
      await user.type(screen.getByLabelText('locations.maxSpools'), '0');
      expect(screen.getByRole('button', { name: 'locations.addShort' })).toBeDisabled();
    });
  });
});
