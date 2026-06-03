import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "TastyAgent",
  description: "AI options-trading agent — monitor & manage",
};

export default function RootLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  return (
    <html lang="en" className="dark">
      <body>{children}</body>
    </html>
  );
}
