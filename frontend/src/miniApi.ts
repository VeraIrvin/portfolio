export type TelegramApp = { initData: string; ready: () => void };
declare global { interface Window { Telegram?: { WebApp?: TelegramApp } } }
const BASE = '/schedule/api/owner';
export class MiniSession {
  private token: string;
  private deadline: number;
  private controller = new AbortController();
  constructor(token: string, seconds: number, private expired: () => void) {
    this.token = token; this.deadline = Date.now() + seconds * 1000;
  }
  close() { this.token = ''; this.controller.abort(); }
  async request<T>(path: string, body?: unknown, pdf = false): Promise<T> {
    if (!this.token || Date.now() >= this.deadline) { this.expired(); throw new Error('Session expired'); }
    const response = await fetch(`${BASE}${path}`, {
      method: body === undefined ? 'GET' : 'POST', credentials: 'omit', cache: 'no-store',
      signal: this.controller.signal,
      headers: { Authorization: `Bearer ${this.token}`, ...(body === undefined ? {} : { 'Content-Type': pdf ? 'application/pdf' : 'application/json' }) },
      body: body === undefined ? undefined : pdf ? body as Blob : JSON.stringify(body),
    });
    if (response.status === 401 || response.status === 403 || Date.now() >= this.deadline) {
      this.expired(); throw new Error('Session expired');
    }
    if (!response.ok) throw new Error('Operation unavailable. Refresh and review your input.');
    return response.json() as Promise<T>;
  }
}
export async function exchange(initData: string, signal: AbortSignal): Promise<{ token: string; expires_in: number }> {
  const response = await fetch(`${BASE}/auth/telegram`, {
    method: 'POST', credentials: 'omit', cache: 'no-store', signal,
    headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ init_data: initData }),
  });
  if (!response.ok) throw new Error('Authentication unavailable');
  const value = await response.json();
  if (typeof value.token !== 'string' || !value.token || !Number.isFinite(value.expires_in) || value.expires_in <= 0) throw new Error('Authentication unavailable');
  return value;
}
