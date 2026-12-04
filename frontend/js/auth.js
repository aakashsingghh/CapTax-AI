/**
 * CapTax AI — Auth Client Utility
 * Handles session management, route guarding, and authenticated fetch.
 *
 * Usage:
 *   import { requireAuth, authFetch, login, logout, getTheme, applyTheme } from './auth.js';
 *
 * All API calls include credentials (session cookie) and target AUTH_API,
 * which can be overridden by setting window.CAPTAX_API_BASE before this
 * module is imported.
 */

/** @type {string} Base URL for the CapTax AI backend API. */
function resolveAuthApi() {
  if (window.CAPTAX_API_BASE && window.CAPTAX_API_BASE.trim()) return window.CAPTAX_API_BASE.trim();
  const saved = localStorage.getItem('captax_api_base');
  if (saved && saved.trim()) return saved.trim();
  if (window.location.port === '3000') {
    return `${window.location.protocol}//${window.location.hostname}:8001`;
  }
  if (window.location.origin && window.location.origin.startsWith('http')) {
    return window.location.origin;
  }
  return 'http://localhost:8001';
}

const AUTH_API = resolveAuthApi();

/**
 * Check if the current session is valid.
 * @returns {Promise<{authenticated: boolean, id: string|null}>}
 */
export async function getSession() {
  try {
    const res = await fetch(`${AUTH_API}/auth/me`, {
      credentials: 'include',
      headers: { 'Accept': 'application/json' },
    });
    if (res.ok) return await res.json();
    return { authenticated: false, id: null };
  } catch {
    return { authenticated: false, id: null };
  }
}

/**
 * Log in with email and password.
 * @param {string} email
 * @param {string} password
 * @returns {Promise<{ok: boolean, error: string|null, retryAfter: number|null, user?: object}>}
 */
export async function login(email, password) {
  try {
    const res = await fetch(`${AUTH_API}/auth/login`, {
      method: 'POST',
      credentials: 'include',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ email, password }),
    });
    if (res.ok) {
      const data = await res.json().catch(() => ({}));
      return { ok: true, error: null, retryAfter: null, user: data.user };
    }
    const body = await res.json().catch(() => ({}));
    const retryAfter = res.status === 429
      ? parseInt(res.headers.get('Retry-After') || '60', 10)
      : null;
    return { ok: false, error: body.detail || 'Invalid email or password.', retryAfter };
  } catch {
    return { ok: false, error: 'Cannot reach server — please try again shortly.', retryAfter: null };
  }
}

/**
 * Create a new customer account.
 * @param {string} fullName
 * @param {string} email
 * @param {string} password
 * @returns {Promise<{ok: boolean, error: string|null, user?: object}>}
 */
export async function signup(fullName, email, password) {
  try {
    const res = await fetch(`${AUTH_API}/auth/signup`, {
      method: 'POST',
      credentials: 'include',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ full_name: fullName, email, password }),
    });
    if (res.ok) {
      const data = await res.json().catch(() => ({}));
      return { ok: true, error: null, user: data.user };
    }
    const body = await res.json().catch(() => ({}));
    return { ok: false, error: body.detail || 'Could not create account.' };
  } catch {
    return { ok: false, error: 'Cannot reach server — please try again shortly.' };
  }
}

/**
 * Query configured auth providers (Google OAuth, email delivery).
 * @returns {Promise<{google_enabled: boolean, email_delivery_configured: boolean}>}
 */
export async function getProviders() {
  try {
    const res = await fetch(`${AUTH_API}/auth/providers`, { credentials: 'include' });
    if (res.ok) return await res.json();
  } catch { /* ignore */ }
  return { google_enabled: false, email_delivery_configured: false };
}

/**
 * Request a password reset email.
 */
export async function forgotPassword(email) {
  try {
    const res = await fetch(`${AUTH_API}/auth/forgot-password`, {
      method: 'POST',
      credentials: 'include',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ email }),
    });
    const body = await res.json().catch(() => ({}));
    return { ok: res.ok && body.ok !== false, ...body };
  } catch {
    return { ok: false, message: 'Cannot reach server — please try again shortly.' };
  }
}

/**
 * Complete password reset with a recovery token.
 */
export async function resetPassword(token, newPassword) {
  try {
    const res = await fetch(`${AUTH_API}/auth/reset-password`, {
      method: 'POST',
      credentials: 'include',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ token, new_password: newPassword }),
    });
    const body = await res.json().catch(() => ({}));
    if (res.ok) return { ok: true, message: body.message };
    return { ok: false, message: body.detail || 'Reset link is invalid or expired.' };
  } catch {
    return { ok: false, message: 'Cannot reach server — please try again shortly.' };
  }
}

/**
 * Log out and clear session cookie.
 */
export async function logout() {
  try {
    await fetch(`${AUTH_API}/auth/logout`, {
      method: 'POST',
      credentials: 'include',
    });
  } catch { /* ignore */ }
}

/**
 * Route guard for protected pages.
 * Call on /app pages: if not authenticated, redirects to /login?next=<currentPath>.
 * @returns {Promise<string|null>} user_id if authenticated, null if redirected
 */
export async function requireAuth() {
  const session = await getSession();
  if (!session.authenticated) {
    const next = encodeURIComponent(window.location.pathname + window.location.search);
    window.location.replace(`/login?next=${next}`);
    return null;
  }
  return session.id;
}

/**
 * Authenticated fetch — adds credentials, handles 401 globally.
 * On 401: shows an optional toast notification, then redirects to /login
 * after a short delay so the user sees the message.
 *
 * Throws on 401 so callers can bail out early. All other non-OK responses
 * are returned as-is so callers can inspect status/body as appropriate.
 *
 * @param {string} url - Endpoint URL (absolute or relative).
 * @param {RequestInit} [options={}] - Standard fetch options (method, headers, body, …).
 *   Credentials are always forced to 'include'; do not override.
 * @returns {Promise<Response>} Resolved fetch Response (non-401).
 * @throws {Error} If the server returns HTTP 401 (session expired/missing).
 */
export async function authFetch(url, options = {}) {
  const res = await fetch(url, {
    ...options,
    credentials: 'include',
    headers: {
      'Accept': 'application/json',
      ...(options.headers || {}),
    },
  });

  if (res.status === 401) {
    // Show toast if available
    if (typeof window.showToast === 'function') {
      window.showToast('Session expired — please log in again.', 'error');
    }
    const next = encodeURIComponent(window.location.pathname);
    setTimeout(() => window.location.replace(`/login?next=${next}`), 1200);
    throw new Error('Unauthorized — session expired');
  }

  return res;
}

/**
 * Theme helpers — shared across landing, login, and app pages.
 *
 * Theme preference is persisted in localStorage under the key 'captax-theme'.
 * Valid values are 'light', 'dark', or 'system' (follows OS preference).
 */

/**
 * Read the effective (resolved) theme from localStorage or OS preference.
 *
 * @returns {'light'|'dark'} The currently active visual theme.
 */
export function getTheme() {
  const saved = localStorage.getItem('captax-theme') || 'system';
  if (saved === 'system') {
    return window.matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark';
  }
  return saved;
}

/**
 * Apply a theme choice to the document and persist it.
 *
 * Sets the `data-theme` attribute on `<html>`, updates `color-scheme`,
 * and syncs the `<meta name="theme-color">` tag for mobile browsers.
 * A brief CSS transition class is added (unless the user prefers reduced
 * motion) so the colour switch animates smoothly.
 *
 * @param {'light'|'dark'|'system'} theme - The theme to apply.
 *   'system' resolves to 'light' or 'dark' based on the OS media query.
 */
export function applyTheme(theme) {
  const effective = theme === 'system'
    ? (window.matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark')
    : theme;

  const prefersReduced = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  if (!prefersReduced) {
    document.documentElement.classList.add('theme-transitioning');
    setTimeout(() => document.documentElement.classList.remove('theme-transitioning'), 220);
  }

  document.documentElement.setAttribute('data-theme', effective);
  document.documentElement.style.colorScheme = effective;
  localStorage.setItem('captax-theme', theme);

  const meta = document.getElementById('metaThemeColor');
  if (meta) meta.setAttribute('content', effective === 'light' ? '#F3F1EE' : '#0c0c0e');
}

