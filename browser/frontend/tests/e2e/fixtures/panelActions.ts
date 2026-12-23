import { expect, type Locator, type Page } from '@playwright/test';

/** The Find panels and their hub tabs (3.2, HUB_32 P4). */
export const FIND_HUB_TABS: Record<string, string> = { 'footprint-analysis': 'footprints', accessibility: 'nfrs', nucleosomes: 'nucleosomes' };

/**
 * Whether the page runs with the hub workspace on: the 3.2 default. Off only with the 3.2.x escape hatch: `?hub_workspace=0`
 * in the URL, or its remembered choice (`fiberbrowser_hub_workspace_off` = 'off', which the URL and the setting write).
 * The 3.1 experimental key (`fiberbrowser_experimental_hub_workspace`) is ignored, as the app ignores it.
 */
export async function hubFlagOn(page: Page): Promise<boolean> {
  return page.evaluate(() => {
    try {
      const url = new URLSearchParams(window.location.search).get('hub_workspace');
      if (url && /^(1|true|on)$/i.test(url)) return true;
      if (url && /^(0|false|off)$/i.test(url)) return false;
      return localStorage.getItem('fiberbrowser_hub_workspace_off') !== 'off';
    } catch { return true; }
  });
}

/** An init script that turns the hub workspace off for a page (the 3.2.x escape hatch, as `?hub_workspace=0` leaves it). */
export const HUB_OFF_INIT = (): void => { try { localStorage.setItem('fiberbrowser_hub_workspace_off', 'off'); } catch { /* private mode */ } };

/**
 * Open a Find panel where this build keeps it: with the hub workspace flag on, the docked Feature hub at its tab
 * (Footprint classes, NFR families, Nucleosomes: the hub tile, then the tab in its strip); off, the panel's rail tile
 * (3.1.1). Returns the body, `[data-panel-content-type="<panel type>"]` either way.
 */
export async function openHubTab(page: Page, panelType: string): Promise<Locator> {
  const body = page.locator(`[data-panel-content-type="${panelType}"]`).first();
  if (!(await hubFlagOn(page))) {
    await openRailTile(page, panelType);
    await body.waitFor({ state: 'visible' });
    return body;
  }
  const tab = FIND_HUB_TABS[panelType] ?? panelType;
  // As ⌘K, a link or a script does: the retired panel type opens the docked hub at its tab (revealed if it was open
  // behind something). Without the test store: the hub's rail tile, unless the hub is open (the tile would close it).
  const hub = page.getByTestId('hub-panel').first();
  const viaStore = await page.evaluate(t => {
    const s = (window as unknown as { __FIBERBROWSER_STORE__?: { getState: () => { openAnalysisPanel: (x: string) => void } } }).__FIBERBROWSER_STORE__;
    if (!s) return false;
    s.getState().openAnalysisPanel(t);
    return true;
  }, panelType);
  if (!viaStore) {
    const open = await page.evaluate(() => Boolean(document.querySelector('[data-panel-content-type="feature-hub"]')));
    if (!open) await openRailTile(page, 'feature-hub');
  }
  await hub.waitFor({ state: 'visible' });
  const strip = page.locator(`[data-analysis-tab="${tab}"]`).first();
  if (await strip.count() && (await strip.getAttribute('aria-current')) !== 'page') await strip.click();
  await page.getByTestId(`hub-tab-${tab}`).first().waitFor({ state: 'visible' });
  await body.waitFor({ state: 'visible' });
  return body;
}

/** Put a Find panel away: its rail tile closes the panel (flag off); in the hub (flag on) another tab (Sets) shows,
 * which unmounts the body as closing the panel did. */
export async function closeHubTab(page: Page, panelType: string): Promise<void> {
  if (!(await hubFlagOn(page))) { await openRailTile(page, panelType); return; }
  await page.locator('[data-testid="hub-panel"] [data-analysis-tab="sets"], [data-analysis-tab="sets"]').first().click();
  await page.locator(`[data-panel-content-type="${panelType}"]`).first().waitFor({ state: 'detached' });
}

/** The Find tools by their hub tab id (the panel types they retired). */
export type FindTool = 'footprints' | 'nfrs' | 'nucleosomes';
const FIND_TOOL_PANEL: Record<FindTool, string> = { footprints: 'footprint-analysis', nfrs: 'accessibility', nucleosomes: 'nucleosomes' };

/**
 * Open a Find tool wherever this run keeps it: its rail tile (flag off, 3.1.1) or the docked hub's Find tab (flag on).
 * Returns its body, `[data-panel-content-type="<panel type>"]` either way ({@link openHubTab}).
 */
export async function openFindTool(page: Page, tool: FindTool): Promise<Locator> {
  return openHubTab(page, FIND_TOOL_PANEL[tool]);
}

/**
 * Pin the hub workspace flag for this page, over the run's default (FIBERBROWSER_E2E_HUB_FLAG) and a spec's
 * localStorage.clear(): call it after the spec's own addInitScript, as session-migration does with the stored key.
 */
export async function pinHubFlag(page: Page, on: boolean): Promise<void> {
  // The escape hatch's stored choice ('off' = the 3.1 layout); any other value keeps the hub on over a run default.
  await page.addInitScript(v => { localStorage.setItem('fiberbrowser_hub_workspace_off', v); }, on ? 'on' : 'off');
}

/** The hub's non-Find tabs: All feature sets (3.1.1 'Hits'), Combinations, Associate, Overlay. */
export type HubSection = 'sets' | 'combos' | 'assoc' | 'overlay';
const CLASSIC_HUB_TAB: Record<HubSection, { key: string; label: string }> = {
  sets: { key: 'hits', label: 'Hits' }, combos: { key: 'combos', label: 'Combinations' },
  assoc: { key: 'assoc', label: 'Associate' }, overlay: { key: 'overlay', label: 'Overlay' },
};

/**
 * Click a tab of the docked hub's tab bar by its label: the tab itself, or, when the panel is too narrow for every
 * tab, the bar's More menu and its item (as a user does; AnalysisTabBar).
 */
async function clickHubBarTab(page: Page, key: string, label: string): Promise<void> {
  const shell = page.locator('[data-panel-content-type="feature-hub"]').first();
  const tab = shell.locator(`button[data-analysis-tab="${key}"]`).filter({ hasText: label }).first();
  if (await tab.isVisible()) { await tab.click(); return; }
  await shell.getByTestId('analysis-tab-more').first().click();
  await page.getByTestId('analysis-tab-more-menu').getByRole('menuitem', { name: label }).click();
}

/**
 * Show one of the hub's own tabs in the open hub panel:
 * - flag off (the 3.1.1 docked hub): its tab (Hits, Combinations, Associate, Overlay);
 * - flag on, docked: Sets, or Compare and then the tab in Compare's strip (Combinations, Associate, Overlay);
 * - flag on, full window: its entry in the hub's nav.
 */
export async function openHubSection(page: Page, id: HubSection): Promise<void> {
  const hub = page.getByTestId('hub-panel').first();
  await hub.waitFor({ state: 'visible' });
  const mode = await hub.getAttribute('data-hub-mode');
  if (mode === 'full') {
    await page.getByTestId(`hub-nav-${id}`).click();
  } else if (mode === 'classic') {
    const c = CLASSIC_HUB_TAB[id];
    await clickHubBarTab(page, c.key, c.label);
  } else if (id === 'sets') {
    await clickHubBarTab(page, 'sets', 'Sets');
  } else {
    if (!(await page.getByTestId('hub-strip-compare').isVisible())) await clickHubBarTab(page, 'compare', 'Compare');
    await page.getByTestId('hub-strip-compare').locator(`button[data-analysis-tab="${id}"]`).filter({ hasText: CLASSIC_HUB_TAB[id].label }).first().click();
  }
  await page.getByTestId(`hub-tab-${id}`).first().waitFor({ state: 'visible' });
}

/** Show Find › State rules in the open docked hub (its strip tab, or the bar's More menu when the panel is narrow). */
export async function openHubStateRules(page: Page): Promise<Locator> {
  await page.getByTestId('hub-panel').first().waitFor({ state: 'visible' });
  await clickHubBarTab(page, 'state-rules', 'State rules');
  const tab = page.getByTestId('hub-tab-state-rules').first();
  await tab.waitFor({ state: 'visible' });
  return tab;
}

/** Close the docked hub panel (its rail tile, the hub alone beside the reads), as closing a Find panel did (flag off). */
export async function closeHubPanel(page: Page): Promise<void> {
  await openRailTile(page, 'feature-hub');
  await page.locator('[data-panel-content-type="feature-hub"]').first().waitFor({ state: 'detached' });
}

/**
 * A dataset panel header action (fb-n11-tracks): shown as a button when the
 * header has room, else in its "…" menu. Clicks it either way, in the first
 * dataset panel (or `header`).
 */
export async function clickPanelAction(page: Page, tour: string, header?: Locator): Promise<void> {
  const scope = header ?? page.locator('[data-testid^="dataset-header-"]').first();
  const direct = scope.locator(`[data-tour="${tour}"]`);
  if (await direct.count()) {
    await direct.first().click();
    return;
  }
  await scope.locator('[data-testid^="panel-actions-"]').first().click();
  await page.locator(`[role="menu"] [data-tour="${tour}"]`).first().click();
}

/**
 * Show an analysis panel's launcher (rail layout A, 3.2): in the rail, a tile in a folded group is not drawn until
 * its group unfolds, so click the group's colour strip first. The strip launcher has no folds. Returns the launcher.
 */
export async function showRailTile(page: Page, id: string): Promise<Locator> {
  const launcher = id === 'library'
    ? page.locator('[data-testid="panel-rail-library"], [data-testid="analysis-strip-library"]')
    : page.locator(`[data-testid="panel-rail-${id}"], [data-testid="analysis-strip-button-${id}"]`);
  if (await launcher.count()) return launcher.first();
  const strip = page.locator(`[data-rail-group-panels~="${id}"]`);
  if (await strip.count()) {
    await strip.first().click();
    await launcher.first().waitFor({ state: 'visible' });
  }
  return launcher.first();
}

/** Click an analysis panel's launcher (its rail tile, unfolding its group first, or its strip chip). */
export async function openRailTile(page: Page, id: string): Promise<void> {
  await (await showRailTile(page, id)).click();
}

/** Open the Settings sidebar (via the single gear icon) and switch to the requested section tab. */
export async function openSettingsTab(page: Page, section: 'file' | 'genome' | 'view' | 'analysis'): Promise<void> {
  const sidebar = page.getByTestId('settings-sidebar');
  if (!(await sidebar.isVisible().catch(() => false))) {
    await page.getByTestId('settings-rail-toggle').click();
    await sidebar.waitFor({ state: 'visible' });
  }
  await page.getByTestId(`settings-tab-${section}`).click();
}

/**
 * Show or hide the Tutorial panel as the Help menu does (3.2: it has no rail tile or strip chip; the ⋮ menu, the
 * Help menu and ⌘K open it). `viaMenu: true` uses the ⋮ menu's Tutorial item (opens, never closes).
 */
export async function toggleTutorial(page: Page, opts: { viaMenu?: boolean } = {}): Promise<void> {
  if (opts.viaMenu) {
    await page.getByTestId('toolbar-more-button').click();
    await page.getByTestId('tutorial-menu-button').click();
    return;
  }
  await page.evaluate(() => (window as unknown as { fiberbrowserCommand: (name: string) => unknown }).fiberbrowserCommand('toggle-tutorial'));
}

/** A locator's box once it stops moving (two equal reads 100 ms apart; a drawer slides in, a row scrolls). */
export async function stableBox(loc: Locator, timeout = 10_000): Promise<{ x: number; y: number; width: number; height: number }> {
  await loc.waitFor({ state: 'visible', timeout });
  const end = Date.now() + timeout;
  let prev = await loc.boundingBox();
  for (;;) {
    await loc.page().waitForTimeout(100);
    const box = await loc.boundingBox();
    if (box && prev && box.x === prev.x && box.y === prev.y && box.width === prev.width && box.height === prev.height) return box;
    if (Date.now() > end) throw new Error(`stableBox: ${loc} kept moving for ${timeout} ms`);
    prev = box;
  }
}

/**
 * Drag a panel by its header grip (HTML5 drag and drop) to a point, with explicit pointer steps: down on the grip,
 * a few short moves that start the drag, the way to the target, then small moves there so the browser's dragover
 * settles the drop target. `armed` says the drop target is shown (the row's "Dock here" line, the drawer's drop zone).
 * Under load the browser sometimes doesn't start the drag: then the pointer goes back to the grip and lets go there
 * (nothing was dragged, so nothing drops) and the drag is redone, up to `tries` times. `during` runs, with the button
 * still held, on the last try whatever `armed` said, so its assertions decide. Returns the try that dropped.
 */
export async function dragPanelGrip(page: Page, grip: Locator, to: { x: number; y: number }, opts: {
  armed: () => Promise<boolean>; during?: () => Promise<void>; tries?: number; armTimeout?: number;
}): Promise<number> {
  const tries = opts.tries ?? 3;
  for (let attempt = 1; ; attempt++) {
    const g = await stableBox(grip);
    const from = { x: g.x + g.width / 2, y: g.y + g.height / 2 };
    await page.mouse.move(from.x, from.y);
    await page.mouse.down();
    for (const d of [3, 6, 10]) await page.mouse.move(from.x + d, from.y + d, { steps: 2 });
    await page.mouse.move(to.x, to.y, { steps: 12 });
    for (let k = 1; k <= 4; k++) { await page.mouse.move(to.x + k, to.y + k, { steps: 2 }); await page.waitForTimeout(100); }
    const armed = await expect.poll(opts.armed, { timeout: opts.armTimeout ?? 3_000 }).toBe(true).then(() => true, () => false);
    if (armed || attempt >= tries) {
      if (opts.during) await opts.during();
      await page.mouse.up();
      return attempt;
    }
    await page.mouse.move(from.x, from.y, { steps: 6 });
    await page.mouse.up();
    await page.waitForTimeout(300);
  }
}
