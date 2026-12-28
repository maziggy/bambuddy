import { test, expect } from '@playwright/test';
import { installIosFixture } from './iosFixture';

/**
 * On-demand before/after screenshot harness for the iOS PWA work.
 * Not part of any regular test run. Run it explicitly:
 *
 *   IOS_E2E=1 SHOTS_STATE=before SHOTS_DIR=<dir> \
 *     PLAYWRIGHT_SKIP_WEB_SERVER=1 npx playwright test ios-screenshots.spec.ts --project=ios-webkit
 *
 * Requires a server on the configured baseURL that serves the build to
 * compare (spa_server.py against ../static for "before", the rebuilt
 * static/ for "after").
 */
const state = process.env.SHOTS_STATE || '';
const outDir = process.env.SHOTS_DIR || '';
test.skip(!state || !outDir, 'Screenshot harness runs only with SHOTS_STATE and SHOTS_DIR');

// iPhone with Dynamic Island (16 Pro / 17 class).
const VIEWPORT = { width: 402, height: 874 };

const OPERATOR_PERMISSIONS = [
  'stats:read', 'queue:read', 'archives:read', 'projects:read', 'library:read',
  'inventory:read', 'orders:read', 'customers:read', 'calculations:read',
  'commercial_documents:read', 'payments:read', 'settings:read',
  'printers:control', 'maintenance:read', 'kprofiles:read', 'notifications:user_email',
];

async function shot(page: import('@playwright/test').Page, name: string) {
  await page.screenshot({ path: `${outDir}/${state}/${name}.png`, fullPage: false });
}

for (const dark of [false, true]) {
  const theme = dark ? 'dark' : 'light';

  test(`printers-${theme}`, async ({ page }) => {
    await page.setViewportSize(VIEWPORT);
    await installIosFixture(page, { dark, permissions: OPERATOR_PERMISSIONS });
    await page.goto('/printers');
    await expect(page.getByText('Workshop X1C').first()).toBeVisible({ timeout: 20_000 });
    await page.waitForTimeout(1_500);
    await shot(page, `printers-${theme}`);
  });

  test(`queue-${theme}`, async ({ page }) => {
    await page.setViewportSize(VIEWPORT);
    await installIosFixture(page, { dark, permissions: OPERATOR_PERMISSIONS });
    await page.goto('/queue');
    await expect(page.getByText('Bracket.3mf').first()).toBeVisible({ timeout: 20_000 });
    await page.waitForTimeout(1_500);
    await shot(page, `queue-${theme}`);
  });

  test(`queue-dialog-${theme}`, async ({ page }) => {
    await page.setViewportSize(VIEWPORT);
    await installIosFixture(page, { dark, permissions: [...OPERATOR_PERMISSIONS, 'queue:update_own'] });
    await page.goto('/queue');
    await expect(page.getByText('Bracket.3mf').first()).toBeVisible({ timeout: 20_000 });
    // Open the queue item's print/edit dialog via its pencil button.
    await page.getByTitle('Edit').first().click();
    await expect(page.locator('.fixed.inset-x-0').first()).toBeVisible({ timeout: 5_000 });
    await page.waitForTimeout(600);
    // Focus a text control inside the dialog so the capture shows the
    // focused-field state (on WebKit the on-screen keyboard is not rendered,
    // but focus rings and dialog geometry are).
    const field = page.locator('.fixed.inset-x-0 input, .fixed.inset-x-0 textarea, .fixed.inset-x-0 select').first();
    if (await field.count()) {
      await field.click().catch(() => {});
      await page.waitForTimeout(400);
    }
    await shot(page, `queue-dialog-${theme}`);
  });

  test(`camera-${theme}`, async ({ page }) => {
    await page.setViewportSize(VIEWPORT);
    await installIosFixture(page, { dark, permissions: OPERATOR_PERMISSIONS });
    await page.goto('/camera/1');
    // The MSE socket has no backend; wait for the MJPEG fallback to take over.
    await page.waitForTimeout(12_000);
    await shot(page, `camera-${theme}`);
  });

  test(`login-${theme}`, async ({ page }) => {
    await page.setViewportSize(VIEWPORT);
    await installIosFixture(page, { dark, signedOut: true });
    await page.goto('/login');
    await expect(page.locator('input').first()).toBeVisible({ timeout: 20_000 });
    await page.waitForTimeout(600);
    await shot(page, `login-${theme}`);
  });
}
