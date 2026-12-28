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
    <html lang="en" data-theme="dark" suppressHydrationWarning>
      <head>
        <script
          dangerouslySetInnerHTML={{
            __html: `try { const saved = localStorage.getItem("mailbox_theme"); document.documentElement.dataset.theme = saved === "light" || saved === "holiday" ? "light" : "dark"; } catch { document.documentElement.dataset.theme = "dark"; }`,
          }}
        />
      </head>
      <body>{children}</body>
    </html>
  );
}