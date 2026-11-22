import type { Metadata, Viewport } from "next";
import { DEFAULT_THEME, THEME_KEY, THEME_META_COLOR, THEMES } from "@/lib/theme";
import "./globals.css";

export const metadata: Metadata = {
  title: "BA行为激活教练 · BA Coach",
  description: "Psychology AI workflow, migrated from Coze to a standalone app.",
  appleWebApp: { capable: true, title: "BA Coach", statusBarStyle: "default" },
  icons: { apple: "/manifest-icon/180" },
};

export const viewport: Viewport = {
  themeColor: THEME_META_COLOR[DEFAULT_THEME],
};

/**
 * Runs before paint to restore an explicit choice without a theme flash.
 * Missing, invalid, or unavailable storage retains the server's light default.
 * It has to be a blocking inline script —
 * anything deferred to React would land a paint too late, which is the flash
 * every theme switcher is trying to avoid.
 */
const themeScript = `try{var ids=${JSON.stringify(THEMES.map(theme => theme.id))};var theme=localStorage.getItem(${JSON.stringify(THEME_KEY)});if(!ids.includes(theme))theme=${JSON.stringify(DEFAULT_THEME)};ids.forEach(function(id){document.documentElement.classList.toggle('theme-'+id,id===theme)});var meta=document.querySelector('meta[name="theme-color"]');if(meta)meta.setAttribute('content',${JSON.stringify(THEME_META_COLOR)}[theme])}catch(e){}`;

/**
 * Older phone browsers (e.g. in-app browsers on an older Chromium) lack
 * AbortSignal.any (Chrome 116 / Safari 17.4) and AbortSignal.timeout
 * (Chrome 103 / Safari 16). Fill both in before React hydrates, since every
 * caller runs from effects or event handlers after hydration.
 */
const abortSignalPolyfill = `try{var S=window.AbortSignal,C=window.AbortController;if(S&&C){var abortWith=function(c,r){try{c.abort(r)}catch(e){c.abort()}};if(typeof S.timeout!=='function'){S.timeout=function(ms){var c=new C();setTimeout(function(){var r;try{r=new DOMException('signal timed out','TimeoutError')}catch(e){}abortWith(c,r)},ms);return c.signal}}if(typeof S.any!=='function'){S.any=function(signals){var c=new C(),list=Array.prototype.slice.call(signals);for(var i=0;i<list.length;i++){if(list[i].aborted){abortWith(c,list[i].reason);return c.signal}}list.forEach(function(s){s.addEventListener('abort',function(){if(!c.signal.aborted)abortWith(c,s.reason)},{once:true})});return c.signal}}}}catch(e){}`;

export default function RootLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  return (
    // The script above edits <html>'s class list before hydration, which React
    // would otherwise report as a server/client mismatch.
    <html lang="zh-CN" className="theme-warm" suppressHydrationWarning>
      {/* Browser extensions (e.g. Monica) inject their own attributes into
          <body> — monica-id, monica-version — before React hydrates. That's
          a mismatch React can't do anything about and isn't this app's bug;
          suppress the warning here rather than let it surface as a visible
          error to every user who happens to have that extension installed. */}
      <body suppressHydrationWarning>
        <script dangerouslySetInnerHTML={{ __html: abortSignalPolyfill }} />
        <script dangerouslySetInnerHTML={{ __html: themeScript }} />
        {children}
      </body>
    </html>
  );
}
