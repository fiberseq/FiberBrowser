/**
 * Navigation with the insertion lens on too (its "Insertions in view": 3.2.1 Variants › Find › Insertions; the classic
 * layout's lens panel tab): its background requests are not duplicated either, and the reads load first
 * (fixtures/navperf.ts).
 */
import { test, expect, panelButton } from './fixtures/server';
import { openVariantsAt, variantsClassicOn } from './fixtures/panelActions';
import { BAM, MEASURE, runNavperf } from './fixtures/navperf';

test.use({ fixtureBam: BAM || 'demo' });

test('navigation with the insertion lens: background requests are not duplicated and reads load first', async ({ page, server }) => {
  test.setTimeout(MEASURE ? 1_500_000 : 240_000);
  await runNavperf(page, server, {
    // (Classic: the lens panel's list; 3.2.1: Find's pooled merge, which lists the insertions in view.)
    background: ['/api/insertions/clusters', '/api/variants/find'],
    setup: async (p, inflight) => {
      // Insertions in view: Variants › Find › Insertions (classic: the lens panel's tab).
      if (await variantsClassicOn(p)) {
        await panelButton(p, 'insertion-lens').first().click();
        await p.locator('[data-analysis-tab="insertions"]').first().click();
      } else {
        await openVariantsAt(p, { tab: 'find', kind: 'insertions' });
        await expect(p.getByTestId('insertion-lens-list')).toBeVisible();
      }
      await expect.poll(() => inflight('/api/insertions/clusters') + inflight('/api/variants/find'), { timeout: 180_000 }).toBe(0);
    },
  });
});
