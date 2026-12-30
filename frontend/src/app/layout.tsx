import type { Metadata } from "next";
import "./globals.css";
import { PlaygroundPresence } from "@/components/playground-presence";

export const metadata: Metadata = {
  title: "ML Studio",
  description: "Visual ML. Real code. Reproducible experiments.",
};

export default function RootLayout({
  children,
}: Readonly<{ children: React.ReactNode }>) {
  return (
    <html lang="en">
      <body>
        <PlaygroundPresence />
        {children}
      </body>
    </html>
  );
}
