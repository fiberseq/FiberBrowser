import { create } from 'zustand';

/**
 * Floating quick-ask Copilot dialog bubble (⌘J / Ctrl+J).
 * Opened from anywhere in the browser to ask "how do I ...?" (launches an
 * interactive spotlight walkthrough immediately) or run a quick action.
 */
interface CopilotBubbleState {
  open: boolean;
  initialPrompt: string;
  openCount: number;
  mcpOpenRequest: number;
  copilotTabRequest: number;
}

export const useCopilotBubbleStore = create<CopilotBubbleState>(() => ({
  open: false,
  initialPrompt: '',
  openCount: 0,
  mcpOpenRequest: 0,
  copilotTabRequest: 0,
}));

export function openCopilotBubble(prompt = ''): void {
  useCopilotBubbleStore.setState(s => ({
    open: true,
    initialPrompt: prompt,
    openCount: s.openCount + 1,
  }));
}

export function closeCopilotBubble(): void {
  useCopilotBubbleStore.setState({ open: false });
}

export function toggleCopilotBubble(): void {
  if (useCopilotBubbleStore.getState().open) closeCopilotBubble();
  else openCopilotBubble();
}

export function requestOpenCopilotMcp(): void {
  useCopilotBubbleStore.setState(s => ({
    open: false,
    mcpOpenRequest: s.mcpOpenRequest + 1,
    copilotTabRequest: s.copilotTabRequest + 1,
  }));
}

export function requestOpenCopilotTab(): void {
  useCopilotBubbleStore.setState(s => ({
    open: false,
    copilotTabRequest: s.copilotTabRequest + 1,
  }));
}
