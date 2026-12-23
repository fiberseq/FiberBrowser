/**
 * The hub's parity table (HUB_32 P7), shared with the Python tests: one row per registered hub tab, naming its
 * BrowserClient methods, its Python twin or its refusal. A tab registered without a row fails hubParity.test.ts.
 */
import table from './hubParity.json';

export interface HubParityRow { methods?: string[]; twin?: string; refusal?: string; figure?: string; deltaq?: string }
export const HUB_PARITY: Record<string, HubParityRow> = Object.fromEntries(
  Object.entries(table as Record<string, unknown>).filter(([k]) => !k.startsWith('_')) as Array<[string, HubParityRow]>,
);
