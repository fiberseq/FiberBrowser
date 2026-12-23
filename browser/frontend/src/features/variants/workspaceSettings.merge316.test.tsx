/** 3.1.5 merge-up (Codex 321 #3): Find's, Inspect's and Inspect's graph-carrier request identities carry the workspace
 *  read settings as the server confirmed them, so a change made in another window (3.1.5 readSettingsJoin) asks again
 *  instead of keeping counts of the old rows. */
import '../testSetup';
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { expect, it } from 'vitest';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { useConfirmedQualityFilters } from '../../hooks/useQualityFilterSync';
import { useConfirmedReadSettings } from '../../hooks/useReadSettingsSync';
import { useWorkspaceSettingsKey } from './workspaceSettingsKey';

it('the key moves when the confirmed quality filters or read settings move', async () => {
  const keys: string[] = [];
  function Probe() { keys.push(useWorkspaceSettingsKey()); return null; }
  const host = document.createElement('div');
  const root = createRoot(host);
  await act(async () => root.render(<Probe />));
  const first = keys.at(-1);
  await act(async () => useConfirmedQualityFilters.setState(s => ({ revision: s.revision + 1 })));
  const second = keys.at(-1);
  expect(second).not.toBe(first);
  await act(async () => useConfirmedReadSettings.setState(s => ({ revision: s.revision + 1 })));
  expect(keys.at(-1)).not.toBe(second);
  await act(async () => root.unmount());
});

it('each Variants request identity that reads graph or BAM rows carries it', () => {
  const src = (rel: string) => readFileSync(join(__dirname, rel), 'utf8');
  const find = src('FindTab.tsx');
  expect(find).toMatch(/findIdentity = `\$\{identity\}\|ws:\$\{workspaceKey\}`/);
  expect(find).toMatch(/identity: findIdentity/);                 // Find's request
  expect(find).toMatch(/linkageIdentity = JSON\.stringify\(\[scopeKey, policy, findIdentity/);
  expect(find).toMatch(/usePoolSnpScans\(\{[^}]*qcfail, identity: findIdentity,/);  // scans follow workspace filters too
  expect(src('inspect/useInspectData.ts')).toMatch(/policyKey = JSON\.stringify\(\[[^\]]*workspaceKey\]/);
  expect(src('inspect/InspectGraphView.tsx')).toMatch(/refKey = ref \? JSON\.stringify\(\[[^\]]*cohortKey, workspaceKey\]/);
});
