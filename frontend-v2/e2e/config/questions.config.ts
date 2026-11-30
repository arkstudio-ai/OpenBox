import { isolated } from "./isolated"

export default isolated("durable-question.spec.ts", 4318, {
  timeout: 20_000,
})
