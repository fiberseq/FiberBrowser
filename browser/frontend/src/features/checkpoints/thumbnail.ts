/**
 * Lightweight preview thumbnail capture for checkpoints (Checkpoints Phase 2).
 *
 * Composites visible read/plot canvases into a compact WebP (or PNG fallback)
 * data URL bounded to <= 480px wide and <= 240 KiB. Gracefully returns null
 * in headless/jsdom environments or when no visible canvas is rendered.
 */

const MAX_WIDTH = 480;
const MAX_HEIGHT = 270;
const MAX_DATA_URL_CHARS = 320_000; // ~240 KiB decoded

export function captureWorkspaceThumbnail(maxWidth = MAX_WIDTH): string | null {
  if (typeof document === 'undefined') return null;
  try {
    const root =
      (document.querySelector('[data-testid="tracks-region"]') as HTMLElement | null)
      ?? (document.querySelector('[data-export-container]') as HTMLElement | null)
      ?? document.body;
    if (!root) return null;

    const candidates = Array.from(root.querySelectorAll('canvas')).filter(canvas => {
      if (canvas.width <= 0 || canvas.height <= 0) return false;
      const rect = canvas.getBoundingClientRect();
      return rect.width >= 40 && rect.height >= 24;
    });
    if (candidates.length === 0) return null;

    // Sort top-to-bottom, left-to-right and sample up to 3 largest visible canvases.
    const sorted = candidates
      .map(c => ({ canvas: c, rect: c.getBoundingClientRect() }))
      .sort((a, b) => (a.rect.top - b.rect.top) || (a.rect.left - b.rect.left))
      .slice(0, 3);

    let minLeft = Infinity;
    let minTop = Infinity;
    let maxRight = -Infinity;
    let maxBottom = -Infinity;
    for (const { rect } of sorted) {
      if (rect.left < minLeft) minLeft = rect.left;
      if (rect.top < minTop) minTop = rect.top;
      if (rect.right > maxRight) maxRight = rect.right;
      if (rect.bottom > maxBottom) maxBottom = rect.bottom;
    }
    const srcW = Math.max(1, maxRight - minLeft);
    const srcH = Math.max(1, maxBottom - minTop);
    const scale = Math.min(1, maxWidth / srcW, MAX_HEIGHT / srcH);
    const outW = Math.max(32, Math.round(srcW * scale));
    const outH = Math.max(20, Math.round(srcH * scale));

    const out = document.createElement('canvas');
    out.width = outW;
    out.height = outH;
    const ctx = out.getContext('2d');
    if (!ctx) return null;

    const dark = document.documentElement.classList.contains('dark');
    ctx.fillStyle = dark ? '#0f172a' : '#ffffff';
    ctx.fillRect(0, 0, outW, outH);

    for (const { canvas, rect } of sorted) {
      const dx = (rect.left - minLeft) * scale;
      const dy = (rect.top - minTop) * scale;
      const dw = rect.width * scale;
      const dh = rect.height * scale;
      try {
        ctx.drawImage(canvas, dx, dy, dw, dh);
      } catch {
        // Ignore cross-origin / tainted canvas without failing capture
      }
    }

    for (const [mime, quality] of [['image/webp', 0.72], ['image/jpeg', 0.72], ['image/png', undefined]] as const) {
      const url = quality !== undefined ? out.toDataURL(mime, quality) : out.toDataURL(mime);
      if (url && url.startsWith(`data:${mime};base64,`) && url.length <= MAX_DATA_URL_CHARS) {
        return url;
      }
    }
    return null;
  } catch {
    return null;
  }
}
