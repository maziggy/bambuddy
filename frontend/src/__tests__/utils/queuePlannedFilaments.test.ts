/**
 * A queued job's planned filaments include a support filament the slicer
 * weighs at 0.00 g (#3939): the plate lists it because the print uses it,
 * and the job needs a tray for it.
 */
import { describe, expect, it } from "vitest";
import { plannedColorName, plannedQueueFilaments, plansAgree } from "../../utils/queuePlannedFilaments";
import type { PlateMetadata } from "../../types/plates";

const plate = {
  index: 1,
  filaments: [
    {
      slot_id: 1,
      type: "PLA",
      color: "#FFFFFF",
      used_grams: 5.6,
      used_meters: 1.76,
    },
    {
      slot_id: 6,
      type: "PLA-S",
      color: "#FFFFFF",
      used_grams: 0,
      used_meters: 0,
    },
  ],
} as unknown as PlateMetadata;

describe("plannedQueueFilaments", () => {
  it("keeps a support filament the slice weighs at 0 g", () => {
    const planned = plannedQueueFilaments(1, null, [plate]);

    expect(planned?.map((f) => [f.slotId, f.type])).toEqual([
      [1, "PLA"],
      [6, "PLA-S"],
    ]);
  });

  it("still drops a slot the plate does not use", () => {
    const unused = {
      ...plate,
      filaments: [
        ...plate.filaments,
        {
          slot_id: 2,
          type: "PETG",
          color: "#000000",
          used_grams: 0,
          used_meters: 0,
          used_in_plate: false,
        },
      ],
    } as unknown as PlateMetadata;

    expect(
      plannedQueueFilaments(1, null, [unused])?.map((f) => f.slotId),
    ).toEqual([1, 6]);
  });
});

describe("approved colours (#3721)", () => {
  const white = {
    slot_id: 1,
    type: "PLA",
    color: "#FFFFFF",
    color_name: "White",
    force_color_match: true,
    alt_colors: [{ color: "#8E9089", color_name: "Grey" }],
  };

  it("lists them with the plate's filaments and without a plate", () => {
    const altColors = [{ color: "#8E9089", colorName: "Grey" }];
    const [slot1, slot6] = plannedQueueFilaments(1, [white], [plate]) ?? [];
    expect(slot1.altColors).toEqual(altColors);
    expect(slot6).not.toHaveProperty("altColors");
    expect(plannedQueueFilaments(1, [white], [])?.[0].altColors).toEqual(altColors);
    expect(plannedColorName(slot1, "or")).toBe("White or Grey");
  });

  it("leaves them out when the colour is not forced", () => {
    const loose = { ...white, force_color_match: false };
    expect(plannedQueueFilaments(1, [loose], [plate])?.[0]).not.toHaveProperty("altColors");
  });

  it("tells two versions with different lists apart", () => {
    const plan = (override: typeof white) => ({
      model: "X1C",
      plateLabel: null,
      filaments: plannedQueueFilaments(1, [override], []) ?? [],
    });
    expect(plansAgree([plan(white), plan(white)])).toBe(true);
    expect(plansAgree([plan(white), plan({ ...white, alt_colors: [] })])).toBe(false);
  });
});
