import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "NETON v7 — Orbital World Model & Intelligence Globe",
  description:
    "Bitemporal (T_v, T_k) orbital & multi-source intelligence network with real-time satellite tracking, physical EO diffs, surprise residuals, and causal supply-chain simulation.",
};

export default function RootLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  return (
    <html lang="en" className="dark">
      <body className="bg-obsidian text-slate-100 antialiased font-sans">
        {children}
      </body>
    </html>
  );
}
