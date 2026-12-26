// Only carry the Plus confirmation intent across authentication.
import { useEffect, useState } from 'react'

// Read the query after hydration, never pass arbitrary redirect URLs.
export function useUpgradeIntent() {
  const [upgrade, setUpgrade] = useState(false)
  useEffect(() => {
    setUpgrade(new URLSearchParams(window.location.search).get('next') === '/pricing')
  }, [])
  return upgrade
}
