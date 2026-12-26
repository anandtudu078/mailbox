import type { Metadata } from "next";
import "./globals.css";
import "./dashboard-responsive.css";

export const metadata: Metadata = {
  title: "Mailbox — Voice-first inbox",
  description: "A focused inbox dashboard for triaging and listening to email.",
};

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  return (
    <html lang="en" data-theme="light">
      <body>{children}</body>
    </html>
  );
}