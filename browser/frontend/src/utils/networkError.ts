/**
 * Human-readable network / timeout error formatting so users see a clear retry
 * message rather than raw "TypeError: Failed to fetch".
 */
const NETWORK_ERROR_RE = new RegExp(
  'failed to fetch|load failed|networkerror|network request failed|timed?\\s*out|err_connection|econnrefused|fetch failed',
  'i',
);

export function isNetworkOrTimeoutError(error: unknown): boolean {
  if (!error) return false;
  if (error instanceof DOMException && (error.name === 'TimeoutError' || error.name === 'NetworkError')) return true;
  const msg = error instanceof Error ? error.message : String(error);
  return NETWORK_ERROR_RE.test(msg);
}

export function formatRequestError(error: unknown, fallback = 'The request failed.'): string {
  if (isNetworkOrTimeoutError(error)) {
    return 'Could not reach the FiberBrowser server (connection failed or timed out). Check that the server is running and click Retry.';
  }
  if (error instanceof Error && error.message) {
    const clean = error.message.replace(/^API error \d+:\s*/i, '').trim();
    if (clean) return clean;
  }
  return fallback;
}
