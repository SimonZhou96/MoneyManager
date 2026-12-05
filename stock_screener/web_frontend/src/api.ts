export class ApiError extends Error {
  constructor(message: string, readonly status: number) {
    super(message)
  }
}

export async function api<T>(path: string, options: RequestInit = {}): Promise<T> {
  const response = await fetch(path, {
    credentials: 'include',
    headers: { 'Content-Type': 'application/json', ...(options.headers || {}) },
    ...options
  })
  const payload = await response.json().catch(() => null)
  if (payload?.error_code === 'AUTH_REQUIRED' || response.status === 401) {
    window.dispatchEvent(new Event('auth-required'))
  }
  if (payload?.ok === false) {
    throw new ApiError(payload.message || '请求失败，请稍后重试', response.status)
  }
  if (!response.ok) {
    throw new ApiError(payload?.detail || payload?.message || `${response.status} ${response.statusText}`, response.status)
  }
  return payload as T
}
