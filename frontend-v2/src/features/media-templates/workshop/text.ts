import { useMediaText } from "../shared"

export function useWorkshopText() {
  const { tx } = useMediaText()
  return (key: string, values?: Record<string, string | number>) => tx(`workshop.${key}`, values)
}
