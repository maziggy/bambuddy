interface AirPurifierIconProps {
  className?: string;
}

/**
 * Air purifier icon (#4064): a purifier with a round intake and clean air
 * flowing out of its side. An outline redraw of Material Design Icons'
 * air-purifier (Apache-2.0), the symbol Home Assistant uses, on lucide's
 * 24-unit grid and stroke so it sits with the other controls. Lucide has no
 * purifier, and its Wind icon already stands for the auxiliary fans. The color
 * comes from currentColor.
 */
export function AirPurifierIcon({ className = 'w-5 h-5' }: AirPurifierIconProps) {
  return (
    <svg
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="2"
      strokeLinecap="round"
      strokeLinejoin="round"
      className={className}
      aria-hidden="true"
    >
      <path d="M16 8.5V8a3 3 0 0 0-3-3H7a3 3 0 0 0-3 3v13h12v-3.5" />
      <circle cx="10" cy="13" r="3" />
      <path d="M16 11.5c2-.1 2-2 4-2" />
      <path d="M16 15.5c2-.1 2-2 4-2" />
    </svg>
  );
}
