/**
 * The default maintenance tasks are stored by their English name and
 * translated in the UI (#4052); a custom task keeps the name it was given.
 */

import { describe, it, expect, beforeAll } from 'vitest';
import i18n from '../../i18n';
import { maintenanceTypeLabel } from '../../utils/maintenanceTypeNames';

describe('maintenanceTypeLabel', () => {
  // Only English is bundled (#3175)
  beforeAll(async () => {
    await i18n.loadLanguages(['de', 'zh-CN']);
  });

  it('translates a default task', () => {
    expect(maintenanceTypeLabel('Clean Build Plate', i18n.getFixedT('de'))).toBe('Druckplatte reinigen');
    expect(maintenanceTypeLabel('Clean Carbon Rods', i18n.getFixedT('zh-CN'))).toBe('清洁碳杆');
    expect(maintenanceTypeLabel('AMS 3H: Inlets & Gears', i18n.getFixedT('de'))).toBe('AMS 3H: Einlässe & Zahnräder');
  });

  it('keeps the English name in English', () => {
    expect(maintenanceTypeLabel('Check PTFE Tube', i18n.getFixedT('en'))).toBe('Check PTFE Tube');
  });

  it('keeps the name of a custom task', () => {
    expect(maintenanceTypeLabel('Wipe the enclosure', i18n.getFixedT('de'))).toBe('Wipe the enclosure');
  });
});
