/**
 * Tests for the FilamentHoverCard component.
 * Focuses on fill level display and Spoolman source indicator.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '../utils';
import { act } from '@testing-library/react';
import { FilamentHoverCard, EmptySlotHoverCard } from '../../components/FilamentHoverCard';
import { setColorCatalog, __resetColorCatalogForTests } from '../../utils/colors';
import { __resetPointerTypeForTests } from '../../utils/touchUi';

const baseFilamentData = {
  vendor: 'Bambu Lab' as const,
  profile: 'PLA Basic',
  colorName: 'Red',
  colorHex: 'FF0000',
  kFactor: '0.030',
  fillLevel: 75,
  trayUuid: 'A1B2C3D4E5F6A1B2C3D4E5F6A1B2C3D4',
};

function renderWithHover(ui: React.ReactElement) {
  const result = render(ui);
  // Trigger hover to show the card
  const trigger = result.container.firstElementChild as HTMLElement;
  fireEvent.mouseEnter(trigger);
  return result;
}

describe('FilamentHoverCard', () => {
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
  });

  describe('fill level display', () => {
    it('shows fill percentage when fillLevel is set', async () => {
      renderWithHover(
        <FilamentHoverCard data={{ ...baseFilamentData, fillLevel: 75 }}>
          <div>trigger</div>
        </FilamentHoverCard>
      );

      vi.advanceTimersByTime(100);

      await waitFor(() => {
        expect(screen.getByText('75%')).toBeInTheDocument();
      });
    });

    it('shows dash when fillLevel is null', async () => {
      renderWithHover(
        <FilamentHoverCard data={{ ...baseFilamentData, fillLevel: null }}>
          <div>trigger</div>
        </FilamentHoverCard>
      );

      vi.advanceTimersByTime(100);

      await waitFor(() => {
        expect(screen.getByText('—')).toBeInTheDocument();
      });
    });

    it('shows 0% when fillLevel is zero', async () => {
      renderWithHover(
        <FilamentHoverCard data={{ ...baseFilamentData, fillLevel: 0 }}>
          <div>trigger</div>
        </FilamentHoverCard>
      );

      vi.advanceTimersByTime(100);

      await waitFor(() => {
        expect(screen.getByText('0%')).toBeInTheDocument();
      });
    });
  });

  describe('remaining grams (#3738)', () => {
    const spoolAt = (grams: number) => ({
      id: 7, material: 'PLA', subtype: null, brand: 'eSun', color_name: 'Black', remainingWeightGrams: grams,
    });

    it('shows the spool record grams next to its own fill', async () => {
      renderWithHover(
        <FilamentHoverCard data={{ ...baseFilamentData, fillLevel: 40, fillSource: 'inventory' }} inventory={{ assignedSpool: spoolAt(400) }}>
          <div>trigger</div>
        </FilamentHoverCard>
      );
      vi.advanceTimersByTime(100);

      await waitFor(() => expect(screen.getByText('• 400g')).toBeInTheDocument());
    });

    it('leaves them out next to an AMS reading they contradict', async () => {
      renderWithHover(
        <FilamentHoverCard data={{ ...baseFilamentData, fillLevel: 100, fillSource: 'ams' }} inventory={{ assignedSpool: spoolAt(0) }}>
          <div>trigger</div>
        </FilamentHoverCard>
      );
      vi.advanceTimersByTime(100);

      await waitFor(() => expect(screen.getByText('100%')).toBeInTheDocument());
      expect(screen.queryByText('• 0g')).not.toBeInTheDocument();
    });
  });

  describe('fill source badge transparency (#11)', () => {
    it('never shows a Spoolman-source badge — UI stays mode-agnostic', async () => {
      renderWithHover(
        <FilamentHoverCard data={{ ...baseFilamentData, fillLevel: 80, fillSource: 'spoolman' }}>
          <div>trigger</div>
        </FilamentHoverCard>
      );
      vi.advanceTimersByTime(100);
      await waitFor(() => {
        expect(screen.getByText('80%')).toBeInTheDocument();
        expect(screen.queryByText('(Spoolman)')).not.toBeInTheDocument();
      });
    });

    it('never shows an inventory-source badge — UI stays mode-agnostic', async () => {
      renderWithHover(
        <FilamentHoverCard data={{ ...baseFilamentData, fillLevel: 80, fillSource: 'inventory' }}>
          <div>trigger</div>
        </FilamentHoverCard>
      );
      vi.advanceTimersByTime(100);
      await waitFor(() => {
        expect(screen.getByText('80%')).toBeInTheDocument();
        expect(screen.queryByText('(Inv)')).not.toBeInTheDocument();
      });
    });

    it('does not render an empty source-label span when fillLevel is null', async () => {
      renderWithHover(
        <FilamentHoverCard data={{ ...baseFilamentData, fillLevel: null, fillSource: 'spoolman' }}>
          <div>trigger</div>
        </FilamentHoverCard>
      );
      vi.advanceTimersByTime(100);
      await waitFor(() => {
        expect(screen.getByText('—')).toBeInTheDocument();
        expect(screen.queryByText('(Spoolman)')).not.toBeInTheDocument();
        expect(screen.queryByText('(Inv)')).not.toBeInTheDocument();
      });
    });
  });

  describe('hover behavior', () => {
    it('does not show card when disabled', () => {
      renderWithHover(
        <FilamentHoverCard data={baseFilamentData} disabled>
          <div>trigger</div>
        </FilamentHoverCard>
      );

      vi.advanceTimersByTime(100);

      // Card should not be visible
      expect(screen.queryByText('PLA Basic')).not.toBeInTheDocument();
    });

    it('shows filament details on hover', async () => {
      renderWithHover(
        <FilamentHoverCard data={baseFilamentData}>
          <div>trigger</div>
        </FilamentHoverCard>
      );

      vi.advanceTimersByTime(100);

      await waitFor(() => {
        expect(screen.getByText('Red')).toBeInTheDocument();
        expect(screen.getByText('PLA Basic')).toBeInTheDocument();
        expect(screen.getByText('0.030')).toBeInTheDocument();
      });
    });
  });

  // The inventory section was previously hidden for `vendor === 'Bambu Lab'`
  // because BL spools were assumed to be managed entirely via RFID. #1133
  // removed that gate so users who don't want to scan via SpoolBuddy NFC
  // can still pick a BL spool from inventory the same way they pick a
  // third-party one.
  // Paired with the EmptySlotHoverCard assertion below (#2791) — together
  // they pin the two render paths to the same Assign-then-Configure order.
  it('lists Assign Spool above Configure (#2791)', async () => {
    renderWithHover(
      <FilamentHoverCard
        data={baseFilamentData}
        inventory={{ assignedSpool: null, onAssignSpool: vi.fn() }}
        configureSlot={{ enabled: true, onConfigure: vi.fn() }}
      >
        <div>trigger</div>
      </FilamentHoverCard>
    );
    vi.advanceTimersByTime(100);
    await waitFor(() => expect(screen.getByText(/assign spool/i)).toBeInTheDocument());

    const assign = screen.getByText(/assign spool/i);
    const configure = screen.getByText(/^configure$/i);
    expect(assign.compareDocumentPosition(configure)).toBe(
      Node.DOCUMENT_POSITION_FOLLOWING
    );
  });

  describe('inventory section vendor visibility (#1133)', () => {
    it('shows the assign-spool button on a Bambu Lab slot when the spool is unassigned', async () => {
      const onAssign = vi.fn();
      renderWithHover(
        <FilamentHoverCard
          data={{ ...baseFilamentData, vendor: 'Bambu Lab' }}
          inventory={{ assignedSpool: null, onAssignSpool: onAssign }}
        >
          <div>trigger</div>
        </FilamentHoverCard>
      );
      vi.advanceTimersByTime(100);
      await waitFor(() => {
        expect(screen.getByText(/assign/i)).toBeInTheDocument();
      });
    });

    it('shows the unassign button on a Bambu Lab slot when an inventory spool is already assigned', async () => {
      // Regression guard: the original gate hid BOTH the assign and unassign
      // buttons for BL slots. A user who'd already assigned an inventory
      // spool to a BL slot couldn't undo it without dropping into the
      // inventory page directly.
      const onUnassign = vi.fn();
      renderWithHover(
        <FilamentHoverCard
          data={{ ...baseFilamentData, vendor: 'Bambu Lab' }}
          inventory={{
            assignedSpool: {
              id: 1,
              material: 'PLA',
              subtype: null,
              brand: 'Devil Design',
              color_name: 'Black',
            },
            onUnassignSpool: onUnassign,
          }}
        >
          <div>trigger</div>
        </FilamentHoverCard>
      );
      vi.advanceTimersByTime(100);
      await waitFor(() => {
        expect(screen.getByText(/unassign/i)).toBeInTheDocument();
      });
    });

    it('still shows the assign-spool button for a non-Bambu vendor (no behaviour change)', async () => {
      const onAssign = vi.fn();
      renderWithHover(
        <FilamentHoverCard
          data={{ ...baseFilamentData, vendor: 'Polymaker' as unknown as 'Bambu Lab' }}
          inventory={{ assignedSpool: null, onAssignSpool: onAssign }}
        >
          <div>trigger</div>
        </FilamentHoverCard>
      );
      vi.advanceTimersByTime(100);
      await waitFor(() => {
        expect(screen.getByText(/assign/i)).toBeInTheDocument();
      });
    });

    it('shows the assign-spool button as disabled when isAssigned=true', async () => {
      const onAssign = vi.fn();
      renderWithHover(
        <FilamentHoverCard
          data={{ ...baseFilamentData, vendor: 'Bambu Lab' }}
          inventory={{ assignedSpool: null, onAssignSpool: onAssign, isAssigned: true }}
        >
          <div>trigger</div>
        </FilamentHoverCard>
      );
      vi.advanceTimersByTime(100);
      await waitFor(() => {
        expect(screen.getByText(/assign/i)).toBeInTheDocument();
        expect(screen.getByText(/assign/i).closest('button')).toBeDisabled();
      });
    });

    it('does not call onAssignSpool when the button is disabled via isAssigned', async () => {
      const onAssign = vi.fn();
      renderWithHover(
        <FilamentHoverCard
          data={{ ...baseFilamentData, vendor: 'Bambu Lab' }}
          inventory={{ assignedSpool: null, onAssignSpool: onAssign, isAssigned: true }}
        >
          <div>trigger</div>
        </FilamentHoverCard>
      );
      vi.advanceTimersByTime(100);
      await waitFor(() => expect(screen.getByText(/assign/i)).toBeInTheDocument());
      const btn = screen.getByText(/assign/i).closest('button')!;
      btn.click();
      expect(onAssign).not.toHaveBeenCalled();
    });
  });

  // For RFID-synced BL spools, both spoolman.linkedSpoolId and
  // inventory.assignedSpool.id point to the same Spoolman spool. Rendering
  // both branches gave two identical "Open in Inventory" buttons. The
  // inventory-side button is suppressed when it would duplicate the
  // spoolman-side link.
  describe('"Open in Inventory" deduplication', () => {
    const inventorySpool = {
      id: 42,
      material: 'PLA',
      subtype: null,
      brand: 'eSun',
      color_name: 'Black',
    };

    it('shows only one Open in Inventory button when spoolman linkedSpoolId matches assignedSpool id', async () => {
      renderWithHover(
        <FilamentHoverCard
          data={baseFilamentData}
          spoolman={{ enabled: true, linkedSpoolId: 42 }}
          inventory={{ assignedSpool: inventorySpool }}
        >
          <div>trigger</div>
        </FilamentHoverCard>
      );
      vi.advanceTimersByTime(100);
      await waitFor(() => {
        expect(screen.getByText(/assigned/i)).toBeInTheDocument();
      });
      expect(screen.queryAllByTitle('Open in Inventory')).toHaveLength(1);
    });

    it('shows two Open in Inventory buttons when spoolman and inventory point to different spools', async () => {
      renderWithHover(
        <FilamentHoverCard
          data={baseFilamentData}
          spoolman={{ enabled: true, linkedSpoolId: 99 }}
          inventory={{ assignedSpool: inventorySpool }}
        >
          <div>trigger</div>
        </FilamentHoverCard>
      );
      vi.advanceTimersByTime(100);
      await waitFor(() => {
        expect(screen.getByText(/assigned/i)).toBeInTheDocument();
      });
      expect(screen.queryAllByTitle('Open in Inventory')).toHaveLength(2);
    });

    it('shows one Open in Inventory button when spoolman is absent but inventory spool is assigned', async () => {
      renderWithHover(
        <FilamentHoverCard
          data={baseFilamentData}
          inventory={{ assignedSpool: inventorySpool }}
        >
          <div>trigger</div>
        </FilamentHoverCard>
      );
      vi.advanceTimersByTime(100);
      await waitFor(() => {
        expect(screen.getByText(/assigned/i)).toBeInTheDocument();
      });
      expect(screen.queryAllByTitle('Open in Inventory')).toHaveLength(1);
    });

    it('shows the spool ID in the assigned-spool block', async () => {
      renderWithHover(
        <FilamentHoverCard
          data={baseFilamentData}
          inventory={{ assignedSpool: inventorySpool }}
        >
          <div>trigger</div>
        </FilamentHoverCard>
      );
      vi.advanceTimersByTime(100);
      await waitFor(() => {
        expect(screen.getByText('#42')).toBeInTheDocument();
      });
    });
  });

  // The card is portaled at z-[60] — above ConfigureAmsSlotModal and
  // LinkSpoolModal at z-50 — so a card left standing draws OVER the dialog its
  // own button just opened. Mouseleave is the only thing that used to hide it,
  // and a touch device never sends one after the tap that opened the card, so on
  // a tablet it hung there indefinitely: two overlapping layers, competing focus.
  describe('dismissal when an action opens a dialog (#2631)', () => {
    it('closes the card when Configure is pressed, and still configures', async () => {
      const onConfigure = vi.fn();
      renderWithHover(
        <FilamentHoverCard
          data={baseFilamentData}
          configureSlot={{ enabled: true, onConfigure }}
        >
          <div>trigger</div>
        </FilamentHoverCard>
      );
      vi.advanceTimersByTime(100);
      await waitFor(() => expect(screen.getByText(/configure/i)).toBeInTheDocument());

      fireEvent.click(screen.getByText(/configure/i));

      expect(onConfigure).toHaveBeenCalledTimes(1);
      await waitFor(() => expect(screen.queryByText('PLA Basic')).not.toBeInTheDocument());
    });

    it('stays closed with no mouseleave, which is all a tablet ever gives us', async () => {
      renderWithHover(
        <FilamentHoverCard
          data={baseFilamentData}
          configureSlot={{ enabled: true, onConfigure: vi.fn() }}
        >
          <div>trigger</div>
        </FilamentHoverCard>
      );
      vi.advanceTimersByTime(100);
      await waitFor(() => expect(screen.getByText(/configure/i)).toBeInTheDocument());

      fireEvent.click(screen.getByText(/configure/i));
      await waitFor(() => expect(screen.queryByText('PLA Basic')).not.toBeInTheDocument());

      // A pending show timer would resurrect the card on top of the dialog.
      vi.advanceTimersByTime(1000);
      expect(screen.queryByText('PLA Basic')).not.toBeInTheDocument();
    });

    it('closes the card when Assign Spool is pressed', async () => {
      const onAssignSpool = vi.fn();
      renderWithHover(
        <FilamentHoverCard
          data={baseFilamentData}
          inventory={{ assignedSpool: null, onAssignSpool }}
        >
          <div>trigger</div>
        </FilamentHoverCard>
      );
      vi.advanceTimersByTime(100);
      await waitFor(() => expect(screen.getByText(/assign/i)).toBeInTheDocument());

      fireEvent.click(screen.getByText(/assign/i));

      expect(onAssignSpool).toHaveBeenCalledTimes(1);
      await waitFor(() => expect(screen.queryByText('PLA Basic')).not.toBeInTheDocument());
    });

    it('closes the card when Unassign Spool is pressed', async () => {
      const onUnassignSpool = vi.fn();
      renderWithHover(
        <FilamentHoverCard
          data={baseFilamentData}
          inventory={{
            assignedSpool: { id: 7, material: 'PLA', subtype: null, brand: 'eSun', color_name: 'Black' },
            onUnassignSpool,
          }}
        >
          <div>trigger</div>
        </FilamentHoverCard>
      );
      vi.advanceTimersByTime(100);
      await waitFor(() => expect(screen.getByText(/unassign/i)).toBeInTheDocument());

      fireEvent.click(screen.getByText(/unassign/i));

      expect(onUnassignSpool).toHaveBeenCalledTimes(1);
      await waitFor(() => expect(screen.queryByText('PLA Basic')).not.toBeInTheDocument());
    });
  });
});

// EmptySlotHoverCard is the hover wrapper rendered for a physically empty
// AMS slot. #1133 removed its inventory affordance: a slot with nothing
// loaded has no spool to attach an inventory record to, and offering the
// action there only led to users assigning the wrong spool to a slot the
// printer hadn't actually loaded yet. The configure-slot affordance is
// kept, since "preset for the next spool to land here" is still a sensible
// thing to do on an empty slot.
describe('EmptySlotHoverCard (#1133)', () => {
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
  });

  it('does not render an assign-spool button when onAssignSpool is not provided', async () => {
    const result = render(
      <EmptySlotHoverCard configureSlot={{ enabled: true, onConfigure: vi.fn() }}>
        <div>trigger</div>
      </EmptySlotHoverCard>
    );
    fireEvent.mouseEnter(result.container.firstElementChild as HTMLElement);
    vi.advanceTimersByTime(100);
    await waitFor(() => {
      // The card itself is showing — guard the negative assertion against
      // a card that simply never opened.
      expect(screen.getByText(/empty/i)).toBeInTheDocument();
    });
    expect(screen.queryByText(/assign spool/i)).not.toBeInTheDocument();
  });

  it('still shows the configure button on an empty slot', async () => {
    const onConfigure = vi.fn();
    const result = render(
      <EmptySlotHoverCard configureSlot={{ enabled: true, onConfigure }}>
        <div>trigger</div>
      </EmptySlotHoverCard>
    );
    fireEvent.mouseEnter(result.container.firstElementChild as HTMLElement);
    vi.advanceTimersByTime(100);
    await waitFor(() => {
      expect(screen.getByText(/configure/i)).toBeInTheDocument();
    });
  });

  it('shows Assign Spool button when onAssignSpool is provided', async () => {
    const onAssign = vi.fn();
    const result = render(
      <EmptySlotHoverCard onAssignSpool={onAssign}>
        <div>trigger</div>
      </EmptySlotHoverCard>
    );
    fireEvent.mouseEnter(result.container.firstElementChild as HTMLElement);
    vi.advanceTimersByTime(100);
    await waitFor(() => {
      expect(screen.getByText(/assign spool/i)).toBeInTheDocument();
    });
  });

  it('calls onAssignSpool when Assign Spool button is clicked', async () => {
    const onAssign = vi.fn();
    const result = render(
      <EmptySlotHoverCard onAssignSpool={onAssign}>
        <div>trigger</div>
      </EmptySlotHoverCard>
    );
    fireEvent.mouseEnter(result.container.firstElementChild as HTMLElement);
    vi.advanceTimersByTime(100);
    await waitFor(() => expect(screen.getByText(/assign spool/i)).toBeInTheDocument());
    fireEvent.click(screen.getByText(/assign spool/i));
    expect(onAssign).toHaveBeenCalledTimes(1);
  });

  // #2791: the empty-slot and filled-slot cards are separate render paths
  // that had drifted into opposite orders, so the menu reshuffled itself
  // depending on whether the slot happened to hold filament. Both now put
  // the spool action above the slot action; assert it on both paths so the
  // two can't drift apart again.
  it('lists Assign Spool above Configure, matching the filled-slot card (#2791)', async () => {
    const result = render(
      <EmptySlotHoverCard
        configureSlot={{ enabled: true, onConfigure: vi.fn() }}
        onAssignSpool={vi.fn()}
      >
        <div>trigger</div>
      </EmptySlotHoverCard>
    );
    fireEvent.mouseEnter(result.container.firstElementChild as HTMLElement);
    vi.advanceTimersByTime(100);
    await waitFor(() => expect(screen.getByText(/assign spool/i)).toBeInTheDocument());

    const assign = screen.getByText(/assign spool/i);
    const configure = screen.getByText(/^configure$/i);
    expect(assign.compareDocumentPosition(configure)).toBe(
      Node.DOCUMENT_POSITION_FOLLOWING
    );
  });

  // Same z-[60]-over-a-z-50-dialog problem as FilamentHoverCard (#2631).
  describe('dismissal when an action opens a dialog (#2631)', () => {
    it('closes the card when Configure is pressed, and still configures', async () => {
      const onConfigure = vi.fn();
      const result = render(
        <EmptySlotHoverCard configureSlot={{ enabled: true, onConfigure }}>
          <div>trigger</div>
        </EmptySlotHoverCard>
      );
      fireEvent.mouseEnter(result.container.firstElementChild as HTMLElement);
      vi.advanceTimersByTime(100);
      await waitFor(() => expect(screen.getByText(/configure/i)).toBeInTheDocument());

      fireEvent.click(screen.getByText(/configure/i));

      expect(onConfigure).toHaveBeenCalledTimes(1);
      await waitFor(() => expect(screen.queryByText(/empty/i)).not.toBeInTheDocument());
    });

    it('closes the card when Assign Spool is pressed', async () => {
      const onAssign = vi.fn();
      const result = render(
        <EmptySlotHoverCard onAssignSpool={onAssign}>
          <div>trigger</div>
        </EmptySlotHoverCard>
      );
      fireEvent.mouseEnter(result.container.firstElementChild as HTMLElement);
      vi.advanceTimersByTime(100);
      await waitFor(() => expect(screen.getByText(/assign spool/i)).toBeInTheDocument());

      fireEvent.click(screen.getByText(/assign spool/i));

      expect(onAssign).toHaveBeenCalledTimes(1);
      await waitFor(() => expect(screen.queryByText(/empty/i)).not.toBeInTheDocument());
    });
  });
});

describe('FilamentHoverCard colour name (#2875)', () => {
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    __resetColorCatalogForTests();
  });

  const whiteMatte = {
    ...baseFilamentData,
    profile: 'Bambu PLA Matte',
    colorHex: 'FFFFFFFF',
    // What PrintersPage now resolves with the slot's own tray_sub_brands.
    colorName: 'Ivory White',
  };

  async function showCard(ui: React.ReactElement) {
    renderWithHover(ui);
    vi.advanceTimersByTime(100);
  }

  it('shows the resolved catalogue name for the slot', async () => {
    await showCard(
      <FilamentHoverCard data={whiteMatte}>
        <div>trigger</div>
      </FilamentHoverCard>
    );

    await waitFor(() => expect(screen.getByText('Ivory White')).toBeInTheDocument());
    expect(screen.queryByText('Jade White')).not.toBeInTheDocument();
  });

  it('prefers the assigned spool name, which is what the user put in the slot', async () => {
    await showCard(
      <FilamentHoverCard
        data={{ ...whiteMatte, colorName: 'Jade White' }}
        inventory={{
          isAssigned: true,
          assignedSpool: { id: 17, material: 'PLA', subtype: null, brand: 'Bambu Lab', color_name: 'Matte Ivory White' },
        }}
      >
        <div>trigger</div>
      </FilamentHoverCard>
    );

    await waitFor(() => expect(screen.getByText('Matte Ivory White')).toBeInTheDocument());
    expect(screen.queryByText('Jade White')).not.toBeInTheDocument();
  });

  it('ignores a Bambu internal colour code on the assigned spool', async () => {
    // "A06-D0" is not a name, and is not unique across material families
    // (#857) -- the catalogue answer stands.
    await showCard(
      <FilamentHoverCard
        data={whiteMatte}
        inventory={{
          isAssigned: true,
          assignedSpool: { id: 17, material: 'PLA', subtype: null, brand: 'Bambu Lab', color_name: 'A06-D0' },
        }}
      >
        <div>trigger</div>
      </FilamentHoverCard>
    );

    await waitFor(() => expect(screen.getByText('Ivory White')).toBeInTheDocument());
    expect(screen.queryByText('A06-D0')).not.toBeInTheDocument();
  });

  it.each([
    ['an empty colour name', ''],
    ['a whitespace-only colour name', '   '],
  ])('keeps the catalogue answer for a spool with %s', async (_label, colorName) => {
    await showCard(
      <FilamentHoverCard
        data={whiteMatte}
        inventory={{
          isAssigned: true,
          assignedSpool: { id: 17, material: 'PLA', subtype: null, brand: 'Bambu Lab', color_name: colorName },
        }}
      >
        <div>trigger</div>
      </FilamentHoverCard>
    );

    await waitFor(() => expect(screen.getByText('Ivory White')).toBeInTheDocument());
  });

  it('keeps the catalogue answer when a spool is assigned with no colour recorded', async () => {
    setColorCatalog({ ffffff: 'Jade White' }, { 'pla matte|ffffff': 'Ivory White' });

    await showCard(
      <FilamentHoverCard
        data={whiteMatte}
        inventory={{
          isAssigned: true,
          assignedSpool: { id: 17, material: 'PLA', subtype: null, brand: 'Bambu Lab', color_name: null },
        }}
      >
        <div>trigger</div>
      </FilamentHoverCard>
    );

    await waitFor(() => expect(screen.getByText('Ivory White')).toBeInTheDocument());
  });
});

// A spool's subtype is part of its name. Dropping it made a wood-filled roll
// read as plain PLA on the slot card, which is the display-side version of
// the mistake #2902 fixed on the backend -- and the printer, the inventory
// page and Studio all named it correctly at the same time, so the card was
// the only thing saying otherwise.
describe('FilamentHoverCard assigned spool name', () => {
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    __resetColorCatalogForTests();
  });

  function showAssigned(assignedSpool: {
    id: number;
    material: string;
    subtype: string | null;
    brand: string | null;
    color_name: string | null;
  }) {
    renderWithHover(
      <FilamentHoverCard data={baseFilamentData} inventory={{ isAssigned: true, assignedSpool }}>
        <div>trigger</div>
      </FilamentHoverCard>
    );
    vi.advanceTimersByTime(100);
  }

  it('names a filled filament by its subtype, not by its base material', async () => {
    showAssigned({
      id: 77,
      material: 'PLA',
      subtype: 'Wood',
      brand: 'Bambu Lab',
      color_name: 'Classic Birch',
    });

    await waitFor(() =>
      expect(screen.getByText('Bambu Lab PLA Wood - Classic Birch')).toBeInTheDocument()
    );
  });

  it('omits the subtype entirely for a spool that has none', async () => {
    showAssigned({
      id: 78,
      material: 'PLA',
      subtype: null,
      brand: 'Bambu Lab',
      color_name: 'Jade White',
    });

    await waitFor(() =>
      expect(screen.getByText('Bambu Lab PLA - Jade White')).toBeInTheDocument()
    );
  });
});

/**
 * The header swatch (#2967).
 *
 * A tray record carries one `tray_color` hex and nothing else, so telemetry can
 * never describe a gradient or a surface effect. The reporter's Ziro "Colorful
 * Mist" -- yellow, cyan and pink, effect Tri Color -- painted the header as one
 * flat band of the single hex the slot happened to be configured with. The
 * spool knows better, and the header now paints the spool's own swatch through
 * the same builder the Inventory swatches use.
 */
describe('FilamentHoverCard — assigned spool swatch (#2967)', () => {
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
  });

  const triColorSpool = {
    id: 191,
    material: 'PLA',
    subtype: 'Matte',
    brand: 'Ziro',
    color_name: 'Colorful Mist',
    rgba: 'FFB6C1FF',
    extra_colors: 'ffff00,00ffff,ffb6c1',
    effect_type: 'tri-color',
  };

  // The swatch header is the card's first child: a fixed-height block carrying
  // the colour and the name. Queried off `document` rather than the render
  // container because the card is portaled into document.body.
  function header(): HTMLElement {
    const el = document.querySelector('.h-12') as HTMLElement | null;
    expect(el, 'header block not found').not.toBeNull();
    return el as HTMLElement;
  }

  it('paints the gradient for a multi-colour spool', async () => {
    renderWithHover(
      <FilamentHoverCard data={baseFilamentData} inventory={{ assignedSpool: triColorSpool }}>
        <div>trigger</div>
      </FilamentHoverCard>
    );
    vi.advanceTimersByTime(100);
    await waitFor(() => expect(screen.getByText('Colorful Mist')).toBeInTheDocument());
    expect(header().style.backgroundImage).toContain('gradient');
  });

  it('carries every stop the spool declared', async () => {
    renderWithHover(
      <FilamentHoverCard data={baseFilamentData} inventory={{ assignedSpool: triColorSpool }}>
        <div>trigger</div>
      </FilamentHoverCard>
    );
    vi.advanceTimersByTime(100);
    await waitFor(() => expect(screen.getByText('Colorful Mist')).toBeInTheDocument());
    const image = header().style.backgroundImage.toLowerCase();
    expect(image).toContain('#ffff00');
    expect(image).toContain('#00ffff');
    expect(image).toContain('#ffb6c1');
  });

  it('leaves a plain single-colour spool on the flat slot colour', async () => {
    // The common case must not go anywhere near the gradient machinery.
    renderWithHover(
      <FilamentHoverCard
        data={baseFilamentData}
        inventory={{
          assignedSpool: { ...triColorSpool, extra_colors: null, effect_type: null },
        }}
      >
        <div>trigger</div>
      </FilamentHoverCard>
    );
    vi.advanceTimersByTime(100);
    await waitFor(() => expect(screen.getByText('Colorful Mist')).toBeInTheDocument());
    expect(header().style.backgroundImage).toBe('');
  });

  it('paints the swatch for an effect with no extra colours', async () => {
    // A silk roll is one colour with a surface the hex cannot express.
    renderWithHover(
      <FilamentHoverCard
        data={baseFilamentData}
        inventory={{ assignedSpool: { ...triColorSpool, extra_colors: null, effect_type: 'silk' } }}
      >
        <div>trigger</div>
      </FilamentHoverCard>
    );
    vi.advanceTimersByTime(100);
    await waitFor(() => expect(screen.getByText('Colorful Mist')).toBeInTheDocument());
    expect(header().style.backgroundImage).not.toBe('');
  });

  it('puts the name on a scrim when the background has several bands', async () => {
    // One hex cannot decide legibility across yellow, cyan and pink, and the
    // label sits dead centre where the background is most likely to change.
    renderWithHover(
      <FilamentHoverCard data={baseFilamentData} inventory={{ assignedSpool: triColorSpool }}>
        <div>trigger</div>
      </FilamentHoverCard>
    );
    vi.advanceTimersByTime(100);
    await waitFor(() => expect(screen.getByText('Colorful Mist')).toBeInTheDocument());
    expect(screen.getByText('Colorful Mist').className).toContain('bg-black/60');
  });

  it('does not scrim a single-colour spool', async () => {
    renderWithHover(
      <FilamentHoverCard
        data={baseFilamentData}
        inventory={{
          assignedSpool: { ...triColorSpool, extra_colors: null, effect_type: null },
        }}
      >
        <div>trigger</div>
      </FilamentHoverCard>
    );
    vi.advanceTimersByTime(100);
    await waitFor(() => expect(screen.getByText('Colorful Mist')).toBeInTheDocument());
    expect(screen.getByText('Colorful Mist').className).not.toContain('bg-black/60');
  });

  it('keeps a slot with no assigned spool exactly as it was', async () => {
    renderWithHover(
      <FilamentHoverCard data={baseFilamentData} inventory={{ assignedSpool: null }}>
        <div>trigger</div>
      </FilamentHoverCard>
    );
    vi.advanceTimersByTime(100);
    await waitFor(() => expect(screen.getByText('Red')).toBeInTheDocument());
    expect(header().style.backgroundImage).toBe('');
  });

  it('tolerates a spool that predates the swatch fields', async () => {
    // Older callers send neither rgba nor extra_colors; the optional fields
    // must not turn that into a blank or a crash.
    renderWithHover(
      <FilamentHoverCard
        data={baseFilamentData}
        inventory={{
          assignedSpool: { id: 1, material: 'PLA', subtype: null, brand: 'Ziro', color_name: 'Mist' },
        }}
      >
        <div>trigger</div>
      </FilamentHoverCard>
    );
    vi.advanceTimersByTime(100);
    await waitFor(() => expect(screen.getByText('Mist')).toBeInTheDocument());
    expect(header().style.backgroundImage).toBe('');
  });
});

// A phone has no hover: the tile is a button that opens its card on a tap
// (#3577). jsdom has no PointerEvent, so the press carries its device by hand.
function press(el: Element, pointerType: 'touch' | 'mouse' | 'pen') {
  const ev = new Event('pointerdown', { bubbles: true, cancelable: true });
  Object.defineProperty(ev, 'pointerType', { value: pointerType });
  el.dispatchEvent(ev);
}

function tap(el: Element, pointerType: 'touch' | 'mouse' | 'pen' = 'touch') {
  press(el, pointerType);
  fireEvent.click(el);
}

describe('slot cards on a touch screen (#3577)', () => {
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
  });
  // A tap records a touch, which gives the cards their touch layout (#3984).
  afterEach(() => __resetPointerTypeForTests());

  function renderSlot(props: Partial<React.ComponentProps<typeof FilamentHoverCard>> = {}) {
    render(
      <FilamentHoverCard data={baseFilamentData} configureSlot={{ enabled: true, onConfigure: vi.fn() }} {...props}>
        <div>PLA</div>
      </FilamentHoverCard>,
    );
    return screen.getByTestId('filament-slot');
  }

  it('is a button for the whole tile, closed at first', () => {
    const tile = renderSlot();
    expect(tile).toHaveAttribute('role', 'button');
    expect(tile).toHaveAttribute('tabindex', '0');
    expect(tile).toHaveAttribute('aria-expanded', 'false');
  });

  it('opens on a tap on the material text and closes on a second tap', async () => {
    const tile = renderSlot();

    tap(screen.getByText('PLA'));
    expect(screen.getByText('PLA Basic')).toBeInTheDocument();
    expect(tile).toHaveAttribute('aria-expanded', 'true');

    tap(screen.getByText('PLA'));
    expect(screen.queryByText('PLA Basic')).not.toBeInTheDocument();
  });

  it("is not reopened by the mouseenter a browser emulates for the tap", async () => {
    const tile = renderSlot();

    fireEvent.mouseEnter(tile);
    tap(tile);
    vi.advanceTimersByTime(200);
    expect(screen.getByText('PLA Basic')).toBeInTheDocument();

    tap(tile);
    vi.advanceTimersByTime(200);
    expect(screen.queryByText('PLA Basic')).not.toBeInTheDocument();
  });

  it('toggles on a pen too', () => {
    const tile = renderSlot();
    tap(tile, 'pen');
    expect(screen.getByText('PLA Basic')).toBeInTheDocument();
    tap(tile, 'pen');
    expect(screen.queryByText('PLA Basic')).not.toBeInTheDocument();
  });

  it('stays open for a mouse click on a card its hover opened', async () => {
    const tile = renderSlot();
    fireEvent.mouseEnter(tile);
    vi.advanceTimersByTime(100);
    await waitFor(() => expect(screen.getByText('PLA Basic')).toBeInTheDocument());

    tap(tile, 'mouse');
    expect(screen.getByText('PLA Basic')).toBeInTheDocument();
  });

  it('closes on a tap outside, not on a tap inside the card', async () => {
    renderSlot();
    tap(screen.getByText('PLA'));

    press(screen.getByText('PLA Basic'), 'touch');
    // The close would land asynchronously, from a document listener.
    await act(async () => {
      vi.advanceTimersByTime(50);
    });
    expect(screen.getByText('PLA Basic')).toBeInTheDocument();

    press(document.body, 'touch');
    await waitFor(() => expect(screen.queryByText('PLA Basic')).not.toBeInTheDocument());
  });

  it('keeps one card open at a time', () => {
    render(
      <>
        <FilamentHoverCard data={baseFilamentData}>
          <div>first</div>
        </FilamentHoverCard>
        <FilamentHoverCard data={{ ...baseFilamentData, profile: 'PETG HF' }}>
          <div>second</div>
        </FilamentHoverCard>
      </>,
    );
    tap(screen.getByText('first'));
    tap(screen.getByText('second'));

    expect(screen.queryByText('PLA Basic')).not.toBeInTheDocument();
    expect(screen.getByText('PETG HF')).toBeInTheDocument();
  });

  it('opens with Enter, moves into the card, and Escape returns to the tile', async () => {
    const tile = renderSlot();
    tile.focus();

    fireEvent.keyDown(tile, { key: 'Enter' });
    expect(screen.getByText('PLA Basic')).toBeInTheDocument();
    vi.advanceTimersByTime(50);
    await waitFor(() => expect(document.activeElement?.closest('.fixed')).not.toBeNull());

    fireEvent.keyDown(document.activeElement!, { key: 'Escape' });
    expect(screen.queryByText('PLA Basic')).not.toBeInTheDocument();
    expect(document.activeElement).toBe(tile);
  });

  it('closes with Space', () => {
    const tile = renderSlot();
    fireEvent.keyDown(tile, { key: ' ' });
    expect(screen.getByText('PLA Basic')).toBeInTheDocument();
    fireEvent.keyDown(tile, { key: ' ' });
    expect(screen.queryByText('PLA Basic')).not.toBeInTheDocument();
  });

  it('is no button when disabled, and a tap opens nothing', () => {
    const tile = renderSlot({ disabled: true });
    expect(tile).not.toHaveAttribute('role');
    tap(tile);
    fireEvent.keyDown(tile, { key: 'Enter' });
    expect(screen.queryByText('PLA Basic')).not.toBeInTheDocument();
  });

  it('opens an empty slot on a tap too, and closes it on a tap outside', async () => {
    render(
      <EmptySlotHoverCard configureSlot={{ enabled: true, onConfigure: vi.fn() }}>
        <div>Empty</div>
      </EmptySlotHoverCard>,
    );
    const tile = screen.getByTestId('empty-slot');
    expect(tile).toHaveAttribute('role', 'button');

    tap(screen.getByText('Empty'));
    // Opened with a finger: the touch layout's Change filament (#3984).
    expect(screen.getByText('Change filament')).toBeInTheDocument();

    press(document.body, 'touch');
    await waitFor(() => expect(screen.queryByText('Change filament')).not.toBeInTheDocument());
  });
});

describe('FilamentHoverCard RFID tag actions (#3658)', () => {
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
  });

  it('offers to link an unassigned RFID slot instead of the disabled Assign button', async () => {
    const onLink = vi.fn();
    renderWithHover(
      <FilamentHoverCard
        data={baseFilamentData}
        inventory={{ assignedSpool: null, onAssignSpool: vi.fn(), isAssigned: true, onLinkExistingSpool: onLink }}
      >
        <div>trigger</div>
      </FilamentHoverCard>
    );
    vi.advanceTimersByTime(100);

    const button = await screen.findByRole('button', { name: 'Link to existing spool…' });
    expect(screen.queryByText('Assign Spool')).not.toBeInTheDocument();
    fireEvent.click(button);
    expect(onLink).toHaveBeenCalledTimes(1);
  });

  it('offers to move the tag of an automatically linked spool', async () => {
    const onMove = vi.fn();
    renderWithHover(
      <FilamentHoverCard
        data={baseFilamentData}
        inventory={{
          assignedSpool: { id: 61, material: 'PETG', subtype: 'HF', brand: 'Bambu Lab', color_name: 'Teal' },
          onMoveTag: onMove,
        }}
      >
        <div>trigger</div>
      </FilamentHoverCard>
    );
    vi.advanceTimersByTime(100);

    fireEvent.click(await screen.findByRole('button', { name: 'Wrong spool? Move tag…' }));
    expect(onMove).toHaveBeenCalledTimes(1);
  });

  it('shows neither action without the handlers', async () => {
    renderWithHover(
      <FilamentHoverCard
        data={baseFilamentData}
        inventory={{ assignedSpool: { id: 61, material: 'PETG', subtype: null, brand: null, color_name: null } }}
      >
        <div>trigger</div>
      </FilamentHoverCard>
    );
    vi.advanceTimersByTime(100);

    await screen.findByText('#61');
    expect(screen.queryByText(/move tag/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/link to existing/i)).not.toBeInTheDocument();
  });
});

// A spool assigned to an empty slot (#3892) is drawn with its whole RRGGBBAA,
// as the filled slot's card does: a clear spool (alpha 00) must not turn black.
describe('EmptySlotHoverCard assigned swatch (#1545)', () => {
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
  });

  async function swatchFor(colorHex: string) {
    const result = render(
      <EmptySlotHoverCard assigned={{ label: 'PETG Clear', colorHex }}>
        <div>trigger</div>
      </EmptySlotHoverCard>
    );
    fireEvent.mouseEnter(result.container.firstElementChild as HTMLElement);
    vi.advanceTimersByTime(100);
    const label = await screen.findByText('PETG Clear');
    return label.querySelector('span') as HTMLElement;
  }

  it('keeps a clear spool see-through', async () => {
    const swatch = await swatchFor('FFFFFF00');
    expect(swatch.style.backgroundColor).toBe('rgba(255, 255, 255, 0)');
  });

  it('draws an opaque spool in its colour', async () => {
    const swatch = await swatchFor('FF0000FF');
    expect(swatch.style.backgroundColor).toBe('rgb(255, 0, 0)');
  });
});
