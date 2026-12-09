import type { PropsWithChildren } from "react"
import { renderHook } from "@testing-library/react"
import { I18nextProvider } from "react-i18next"
import { beforeEach, expect, it } from "vitest"
import { ApiError } from "@/shared/api/http"
import i18n from "@/shared/i18n"
import { useAuthErrorMessage } from "./errors"

const wrapper = ({ children }: PropsWithChildren) => <I18nextProvider i18n={i18n}>{children}</I18nextProvider>
beforeEach(async () => {
  await i18n.changeLanguage("zh-CN")
  await i18n.loadNamespaces("errors")
})

it("says which part of the sign-up is taken, and keeps the status copy for uncoded replies", () => {
  const { result } = renderHook(() => useAuthErrorMessage(), { wrapper })
  const message = result.current
  expect(message(new ApiError(409, "AUTH_EMAIL_EXISTS", "This e-mail address already has an account")))
    .toBe("这个邮箱已经注册过，请直接登录。")
  expect(message(new ApiError(409, "AUTH_USER_EXISTS", "Username already taken"))).toBe("该账号已存在。")
  expect(message(new ApiError(403, "AUTH_REGISTRATION_DISABLED", "Registration is disabled")))
    .toBe("本站暂未开放注册，请使用已有账号登录。")
  expect(message(new ApiError(409, "HTTP_409", "Username already taken"))).toBe("该账号已存在。")
  expect(message(new ApiError(401, "AUTH_INVALID_CREDENTIALS", "Invalid credentials"))).toBe("账号或密码不正确。")
  expect(message(new ApiError(401, "HTTP_401", "Invalid credentials"))).toBe("账号或密码不正确。")
})
