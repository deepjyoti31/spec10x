import { expect, test } from '@playwright/test';

import { mockApi } from './support/mocks';

test.describe('Theme merge suggestions', () => {
  test.beforeEach(async ({ page }) => {
    await mockApi(page);
    await page.goto('/insights');
    await expect(page.getByRole('heading', { name: '3 Active Themes' })).toBeVisible();
  });

  test('merging counts two themes as one', async ({ page }) => {
    const suggestions = page.getByRole('region', { name: 'Suggested merges' });
    await expect(suggestions.getByText('Both are about the price being too high')).toBeVisible();

    await suggestions
      .getByRole('button', { name: 'Merge "Too Expensive" into "Pricing Concerns"' })
      .click();

    await expect(page.getByText('Merged into "Pricing Concerns"')).toBeVisible();
    await expect(page.getByRole('heading', { name: '2 Active Themes' })).toBeVisible();
    await expect(page.getByText('Too Expensive')).toHaveCount(0);
    await expect(suggestions).toHaveCount(0);
  });

  test('keeping themes separate changes nothing else', async ({ page }) => {
    const suggestions = page.getByRole('region', { name: 'Suggested merges' });
    await suggestions.getByRole('button', { name: /^Keep "Too Expensive"/ }).click();

    await expect(suggestions).toHaveCount(0);
    await expect(page.getByRole('heading', { name: '3 Active Themes' })).toBeVisible();
    await expect(page.getByText('Too Expensive').first()).toBeVisible();
  });
});
