import { afterEach, expect, it } from 'vitest';
import { beginRenderWork } from './renderWork';

afterEach(() => {
  delete window.__FIBERBROWSER_RENDER_MODE;
  delete window.__FIBERBROWSER_PENDING_WORK;
  delete window.__FIBERBROWSER_WORK_DONE;
});

it('counts pending work in render mode, and ending twice counts once', () => {
  window.__FIBERBROWSER_RENDER_MODE = true;
  const endA = beginRenderWork();
  const endB = beginRenderWork();
  expect(window.__FIBERBROWSER_PENDING_WORK).toBe(2);
  endA();
  endA();
  expect(window.__FIBERBROWSER_PENDING_WORK).toBe(1);
  endB();
  expect(window.__FIBERBROWSER_PENDING_WORK).toBe(0);
  expect(window.__FIBERBROWSER_WORK_DONE).toBe(2);
});

it('does nothing outside render mode', () => {
  const end = beginRenderWork();
  end();
  expect(window.__FIBERBROWSER_PENDING_WORK).toBeUndefined();
  expect(window.__FIBERBROWSER_WORK_DONE).toBeUndefined();
});
