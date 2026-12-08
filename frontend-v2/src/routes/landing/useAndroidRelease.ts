import { useQuery } from "@tanstack/react-query"

import { androidDistribution, parseAndroidRelease } from "./androidRelease"

export function useAndroidRelease() {
  const release = useQuery({
    queryKey: ["public-android-release"],
    queryFn: async ({ signal }) => {
      const response = await fetch(`${androidDistribution}/latest.json`, { signal, cache: "no-cache" })
      if (!response.ok) throw new Error("Android release unavailable")
      return parseAndroidRelease(await response.json())
    },
    retry: false,
    staleTime: 60_000,
  })
  const metadata = release.data
  return {
    release,
    metadata,
    href: metadata && `${androidDistribution}/BossIP-${metadata.version}-${metadata.build}.${metadata.format}`,
  }
}
