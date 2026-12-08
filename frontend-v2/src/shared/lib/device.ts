/** WeChat's in-app browser blocks package downloads and Alipay checkout. */
export const inWeChat = () => /MicroMessenger/i.test(navigator.userAgent)

export const onApplePhone = () => /iPhone|iPad|iPod/i.test(navigator.userAgent)
