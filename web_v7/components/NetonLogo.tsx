import Image from "next/image";

export interface NetonLogoProps {
  className?: string;
  size?: number;
}

export function NetonLogo({ className = "", size = 28 }: NetonLogoProps) {
  const height = Math.round(size * 0.9);
  return (
    <Image
      src="/neton-logo.png"
      alt="Neton"
      width={584}
      height={339}
      unoptimized
      priority
      className={className}
      style={{ height, width: "auto" }}
    />
  );
}
