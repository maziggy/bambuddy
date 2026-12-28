import { test, expect, type Page } from '@playwright/test';
import { installIosFixture, PORTRAIT_INSETS, LANDSCAPE_INSETS, IPAD_INSETS } from './iosFixture';

/**
 * iOS-shaped WebKit checks for the installed home-screen app: safe areas
 * (status bar / Dynamic Island / home indicator), the bottom tab bar and
 * dialog geometry. env(safe-area-inset-*) is 0 outside a device, so the
 * fixture overrides the shared --safe-* variables with realistic values.
 *
 * Runs in the opt-in `ios-webkit` project (IOS_E2E=1) and, because it is
 * engine-agnostic, also in the regular chromium project.
 */

const OPERATOR_PERMISSIONS = [
  'stats:read', 'queue:read', 'archives:read', 'projects:read', 'library:read',
  'inventory:read', 'orders:read', 'customers:read', 'calculations:read',
  'commercial_documents:read', 'payments:read', 'settings:read',
  'printers:control', 'maintenance:read', 'kprofiles:read', 'notifications:user_email',
];

async function openPrinters(page: Page, dark = false) {
  await installIosFixture(page, { dark, permissions: OPERATOR_PERMISSIONS });
  await page.goto('/printers');
  await expect(page.getByText('Workshop X1C').first()).toBeVisible({ timeout: 20_000 });
}

for (const [name, viewport] of [
  ['iphone-390x844', { width: 390, height: 844 }],
  ['iphone-402x874', { width: 402, height: 874 }],
  ['iphone-440x956', { width: 440, height: 956 }],
] as const) {
  test(`safe areas and tab bar: ${name}`, async ({ page }) => {
    await page.setViewportSize(viewport);
    await openPrinters(page);

    // The header content starts below the status bar / Dynamic Island.
    const menu = page.getByRole('button', { name: 'Open menu' });
    const menuBox = await menu.boundingBox();
    expect(menuBox).not.toBeNull();
    expect(menuBox!.y).toBeGreaterThanOrEqual(PORTRAIT_INSETS.top - 1);

    // The bottom tab bar keeps its touch targets above the home indicator.
    const tabBar = page.getByRole('navigation', { name: 'More' });
    const queueTab = tabBar.getByRole('link', { name: /queue/i });
    await expect(queueTab).toBeVisible();
    const tabBarBox = await queueTab.boundingBox();
    expect(tabBarBox).not.toBeNull();
    expect(tabBarBox!.y + tabBarBox!.height).toBeLessThanOrEqual(viewport.height - PORTRAIT_INSETS.bottom + 1);

    // Navigation via the tab bar reaches the queue without the drawer.
    await queueTab.click();
    await expect(page).toHaveURL(/\/queue/);
    await expect(page.getByText('Bracket.3mf').first()).toBeVisible();

    // "More" opens the existing sidebar drawer, safe-area aware.
    await page.getByRole('button', { name: 'More' }).click();
    const drawer = page.locator('aside');
    await expect(drawer).toBeVisible();
    const drawerHeader = drawer.locator('img, svg').first();
    const drawerBox = await drawerHeader.boundingBox();
    expect(drawerBox).not.toBeNull();
    expect(drawerBox!.y).toBeGreaterThanOrEqual(PORTRAIT_INSETS.top - 1);
  });
}

test('long dialog stays clear of the home indicator (queue print dialog)', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await installIosFixture(page, { permissions: [...OPERATOR_PERMISSIONS, 'queue:update_own'] });
  await page.goto('/queue');
  await expect(page.getByText('Bracket.3mf').first()).toBeVisible({ timeout: 20_000 });
  await page.getByTitle('Edit').first().click();
  const overlay = page.locator('.fixed.inset-x-0').first();
  await expect(overlay).toBeVisible({ timeout: 5_000 });
  // The backdrop may cover the full screen; the dialog card itself must
  // clear the home-indicator zone (overlay padding-bottom is 1rem + inset).
  const card = overlay.locator('> *').first();
  const box = await card.boundingBox();
  expect(box).not.toBeNull();
  expect(box!.y + box!.height).toBeLessThanOrEqual(844 - PORTRAIT_INSETS.bottom + 1);
  // The card's own content must also start below the Dynamic Island.
  expect(box!.y).toBeGreaterThanOrEqual(PORTRAIT_INSETS.top - 1);
});

test('landscape honors the side notch', async ({ page }) => {
  await page.setViewportSize({ width: 874, height: 402 });
  await installIosFixture(page, { insets: LANDSCAPE_INSETS, permissions: OPERATOR_PERMISSIONS });
  await page.goto('/printers');
  await expect(page.getByText('Workshop X1C').first()).toBeVisible({ timeout: 20_000 });

  const menu = page.getByRole('button', { name: 'Open menu' });
  const menuBox = await menu.boundingBox();
  expect(menuBox).not.toBeNull();
  expect(menuBox!.x).toBeGreaterThanOrEqual(LANDSCAPE_INSETS.left - 1);

  await menu.click();
  const drawer = page.locator('aside');
  await expect(drawer).toBeVisible();
  // The drawer slides in over 300ms; measure position after it settles.
  await page.waitForTimeout(450);
  const first = drawer.locator('nav a').first();
  const firstBox = await first.boundingBox();
  expect(firstBox).not.toBeNull();
  expect(firstBox!.x).toBeGreaterThanOrEqual(LANDSCAPE_INSETS.left - 1);
});

test('iPad size: drawer navigation without the phone tab bar', async ({ page }) => {
  await page.setViewportSize({ width: 820, height: 1180 });
  await installIosFixture(page, { insets: IPAD_INSETS, permissions: OPERATOR_PERMISSIONS });
  await page.goto('/printers');
  await expect(page.getByText('Workshop X1C').first()).toBeVisible({ timeout: 20_000 });

  // The tab bar is a phone affordance; tablets keep the drawer.
  await expect(page.getByRole('navigation', { name: /more/i })).toHaveCount(0);

  await page.getByRole('button', { name: 'Open menu' }).click();
  const drawer = page.locator('aside');
  await expect(drawer).toBeVisible();
  const drawerHeader = drawer.locator('img, svg').first();
  const drawerBox = await drawerHeader.boundingBox();
  expect(drawerBox).not.toBeNull();
  expect(drawerBox!.y).toBeGreaterThanOrEqual(IPAD_INSETS.top - 1);

  // Reaching the queue through the drawer still works.
  await drawer.locator('nav a', { hasText: /queue/i }).first().click();
  await expect(page).toHaveURL(/\/queue/);
  await expect(page.getByText('Bracket.3mf').first()).toBeVisible();
});

test('dark theme keeps the same geometry', async ({ page }) => {
  await page.setViewportSize({ width: 402, height: 874 });
  await openPrinters(page, true);
  const menuBox = await page.getByRole('button', { name: 'Open menu' }).boundingBox();
  expect(menuBox).not.toBeNull();
  expect(menuBox!.y).toBeGreaterThanOrEqual(PORTRAIT_INSETS.top - 1);
});
