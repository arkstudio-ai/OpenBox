import { isolated } from "./isolated"

export default isolated("admin-skills.spec.ts", 4321, {
  timeout: 25_000,
})
