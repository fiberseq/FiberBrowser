/** State rules' icon and colour landmark: reads crossing an anchor, with a state mark on each. */
import { iconDefaults, type IconProps } from '../../components/ui/iconBase';

/** Dark ochre: ΔE00 ≥ 16 from every rail tile and hub tab colour (checked with the design's colours.py), white text 5.9:1. */
export const STATE_RULES_COLOUR = '#8a5a00';

export const StateRulesIcon = ({ size, ...p }: IconProps) => (
  <svg {...iconDefaults(size)} {...p}>
    <path d="M12 3v18" strokeDasharray="2 2" />
    <path d="M3 7h18M3 12h18M3 17h18" />
    <rect x="13.5" y="5.5" width="3" height="3" rx="0.8" fill="currentColor" stroke="none" />
    <rect x="7" y="10.5" width="3" height="3" rx="0.8" fill="currentColor" stroke="none" />
    <rect x="16" y="15.5" width="3" height="3" rx="0.8" fill="currentColor" stroke="none" />
  </svg>
);
