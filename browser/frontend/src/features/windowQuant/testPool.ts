/** Tests: publish a profile pool as the read track does, stamped with the read policy its reads were drawn under (the
 *  store's current one here; production stamps the policy of the fetch: Codex r4 H5). */
import { setProfileReadPool as publish, type ProfileReadPool } from '../../utils/profileReadPool';
import { readPolicyKeyOf } from '../../utils/readPolicyKey';
import { useBrowserStore } from '../../stores/browserStore';

export function setProfileReadPool(stateKey: string, p: Omit<ProfileReadPool, 'version'>): void {
  publish(stateKey, { policy: readPolicyKeyOf(useBrowserStore.getState()), ...p });
}
