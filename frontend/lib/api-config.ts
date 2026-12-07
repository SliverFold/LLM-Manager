// API configuration
// Use relative URLs - Next.js API routes will proxy to backend
export const getApiUrl = (path: string) => {
  // Ensure path starts with /
  return path.startsWith('/') ? path : `/${path}`;
};

/**
 * Parse an API response as JSON, but never hand a JSON-syntax error to the UI.
 *
 * The browser talks to the Flask backend through the Next.js (:3000) proxy. When
 * the backend is down, restarting, or the proxied request is dropped mid-flight
 * (a Start that keeps the request open while a model loads, a backend that gets
 * restarted), the proxy answers with an HTML error page or an empty body — and
 * `res.json()` then throws `SyntaxError: ... "<!DOCTYPE" is not valid JSON`.
 * That syntax error used to surface verbatim in the error toast ("Start failed:
 * Unexpected token '<' ..."), which read like a broken config file instead of
 * what actually happened: the manager backend did not answer. This turns those
 * responses into a plain, actionable message.
 */
export async function readJson<T = Record<string, unknown>>(res: Response): Promise<T> {
  let text = '';
  try {
    text = await res.text();
  } catch {
    // The connection itself died (backend restarted under the request).
    throw new Error('the manager backend stopped answering mid-request — it is probably restarting');
  }
  if (!text.trim()) {
    throw new Error(
      res.ok
        ? 'the manager backend answered with an empty body'
        : `the manager backend answered HTTP ${res.status}`,
    );
  }
  try {
    return JSON.parse(text) as T;
  } catch {
    // HTML/plain-text error page: the proxy could not reach a live backend.
    const why = res.status === 502 || res.status === 504
      ? 'the backend is not running or is restarting'
      : `HTTP ${res.status}`;
    throw new Error(`the manager backend did not answer with JSON (${why})`);
  }
}

