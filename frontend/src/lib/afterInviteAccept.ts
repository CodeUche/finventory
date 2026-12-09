import { orgApi } from '@/services/api'
import { useAuthStore } from '@/store/authStore'
import type { Organisation } from '@/types'

/**
 * After someone accepts an invitation, bring the app up to date at once: re-read the person's businesses and,
 * if they had none selected (a brand-new user), open the one they just joined. Without this a new user was
 * sent to "create your business" until they signed in again.
 */
export async function refreshAfterInviteAccept(joined?: { organisation?: string; org_name?: string }): Promise<void> {
  const { data } = await orgApi.list()
  const orgs: Organisation[] = data?.results ?? data ?? []
  if (!orgs.length) return
  const store = useAuthStore.getState()
  store.setOrganisations(orgs)
  const joinedOrg = orgs.find((o) => o.id === joined?.organisation)
    ?? orgs.find((o) => !!joined?.org_name && o.name === joined.org_name)
  const current = store.organisation
  const stillValid = !!current?.id && orgs.some((o) => o.id === current.id)
  if (!stillValid) store.setOrganisation(joinedOrg ?? orgs[0])
}
