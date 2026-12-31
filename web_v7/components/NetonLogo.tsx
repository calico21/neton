/**
 * Exact Neton brand mark: gently curved horizon arc with 5 sharp tapered rays
 * fanning symmetrically upward. Pure inline SVG in #FFFFFF — no gradients, no drop-shadow.
 */

import React from "react";

export interface NetonLogoProps {
  className?: string;
  size?: number;
}

export function NetonLogo({ className = "", size = 28 }: NetonLogoProps) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      viewBox="0 0 64 40"
      width={Math.round(size * 1.45)}
      height={Math.round(size * 0.9)}
      fill="none"
      aria-hidden="true"
      className={className}
    >
      {/* Subtle curved horizon arc */}
      <path
        d="M6 34.5 Q32 29.8 58 34.5 L57.7 36.2 Q32 31.8 6.3 36.2 Z"
        fill="#FFFFFF"
      />
      {/* 5 symmetrical sharp tapered rays fanning upward from the horizon center */}
      <path
        d="
          M32 33.0
          L31.1 5.0 L32.9 5.0 Z
          M31.6 33.1
          L17.9 8.7 L19.5 7.9 Z
          M32.4 33.1
          L44.5 7.9 L46.1 8.7 Z
          M30.8 33.2
          L9.1 18.8 L10.1 17.3 Z
          M33.2 33.2
          L53.9 17.3 L54.9 18.8 Z
        "
        fill="#FFFFFF"
      />
      {/* Unified crisp base hub sitting cleanly on the horizon arc */}
      <path
        d="M25.5 33.2 Q32 29.2 38.5 33.2 Z"
        fill="#FFFFFF"
      />
    </svg>
  );
}
