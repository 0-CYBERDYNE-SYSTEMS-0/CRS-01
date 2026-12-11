import type { Metadata } from "next";
import "@fontsource/inter/400.css";
import "@fontsource/inter/500.css";
import "@fontsource/eb-garamond/400.css";
import "@fontsource/eb-garamond/500.css";
import "@fontsource/eb-garamond/400-italic.css";
import "@fontsource/eb-garamond/500-italic.css";
import { TRUST_TIER_META } from "@/lib/types";
import "@/styles/globals.css";

const FAVICON = `data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'><rect width='32' height='32' rx='6' fill='%230F2A1F'/><text x='16' y='22' text-anchor='middle' font-size='18' fill='${TRUST_TIER_META.VERIFIED.color.replace("#", "%23")}'>S</text></svg>`;

export const metadata: Metadata = {
  title: "CRS-01 — Cannabis Research Sentinel",
  description:
    "Graph-first intelligence layer for cannabis breeding knowledge. Every lineage is traceable to a public source — a missing connection is more honest than a false one.",
  icons: { icon: [{ url: FAVICON, type: "image/svg+xml" }] },
};

export default function RootLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  return (
    <html
      lang="en"
      className="dark"
      suppressHydrationWarning
    >
      <head>
        <style>{`html { background-color: #0F2A1F; } body { background-color: #0F2A1F; }`}</style>
      </head>
      <body className="bg-[#0F2A1F] text-[#EDE6D8]">{children}</body>
    </html>
  );
}
