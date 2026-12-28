import React from 'react';
import { describe, it, expect, vi } from 'vitest';
import { fireEvent, screen } from '@testing-library/react';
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
  globalLowStockThreshold: 20,
};

describe('AdditionalSection', () => {
  it('renders SpoolWeightPicker when spoolmanMode is false', () => {
    render(<AdditionalSection {...baseProps} spoolmanMode={false} />);
    // SpoolWeightPicker renders the 'inventory.coreWeight' label
    expect(screen.getByText('inventory.coreWeight')).toBeTruthy();
    // Info notice must NOT be present
    expect(screen.queryByText('inventory.spoolWeightManagedBySpoolman')).toBeNull();
  });

  it('allows overriding the tare on an individual Spoolman spool', () => {
    render(<AdditionalSection {...baseProps} spoolmanMode={true} />);
    expect(screen.getByText('inventory.coreWeight')).toBeTruthy();
    expect(screen.queryByText('inventory.spoolWeightManagedBySpoolman')).toBeNull();
  });

  it('lists the selected brand first without hiding alternatives or changing the selected tare', () => {
    const updateField = vi.fn();
    const spoolCatalog = [
      { id: 1, name: 'Other brand reuse', weight: 150 },
      { id: 2, name: 'Bambu Laboratory', weight: 200 },
      { id: 3, name: 'Bambu-Lab reusable', weight: 250 },
      { id: 4, name: 'Bambu Lab refill', weight: 210 },
    ];
    render(<AdditionalSection {...baseProps} updateField={updateField} spoolCatalog={spoolCatalog}
      formData={{ ...defaultFormData, brand: 'bambu lab', core_weight: 150, core_weight_catalog_id: 1 }} />);

    const picker = screen.getByPlaceholderText('inventory.searchSpoolWeight');
    expect(picker).toHaveValue('Other brand reuse');
    fireEvent.focus(picker);
    expect(screen.getAllByRole('button', { name: /g$/ }).map(button => button.textContent)).toEqual([
      'Bambu-Lab reusable250g', 'Bambu Lab refill210g', 'Other brand reuse150g', 'Bambu Laboratory200g',
    ]);
    expect(updateField).not.toHaveBeenCalled();

    fireEvent.change(picker, { target: { value: '150' } });
    expect(screen.getByRole('button', { name: /^Other brand reuse\s*150g$/ })).toBeVisible();
    expect(screen.queryByRole('button', { name: /Bambu-Lab reusable/ })).not.toBeInTheDocument();
  });

  it('defaults to spoolmanMode=false when prop is omitted', () => {
    render(<AdditionalSection {...baseProps} />);
    // SpoolWeightPicker present by default
    expect(screen.getByText('inventory.coreWeight')).toBeTruthy();
  });
});
