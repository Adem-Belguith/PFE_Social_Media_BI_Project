"use client";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { cn } from "@/lib/utils";

// Shared Markdown renderer for chat replies + studio long-form articles.
// Tailwind-styled to match the brand palette. remark-gfm enables tables,
// strikethrough, task lists, and autolinks — all useful for LLM output.

type Props = {
  children: string;
  className?: string;
  // `compact` shrinks vertical spacing — good for chat bubbles where
  // every line break should feel tight.
  compact?: boolean;
};

export function Markdown({ children, className, compact = false }: Props) {
  const space = compact ? "space-y-1.5" : "space-y-3";
  return (
    <div className={cn("text-sm text-ey-black leading-relaxed", space, className)}>
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        components={{
          // Headings — keep them tight; LLM output tends to over-use H1.
          h1: ({ children }) => (
            <h2 className="text-base font-semibold text-ey-black mt-3 mb-1">
              {children}
            </h2>
          ),
          h2: ({ children }) => (
            <h3 className="text-sm font-semibold text-ey-black mt-3 mb-1 uppercase tracking-wide">
              {children}
            </h3>
          ),
          h3: ({ children }) => (
            <h4 className="text-sm font-semibold text-ey-black mt-2 mb-1">
              {children}
            </h4>
          ),
          // Paragraphs — modest line spacing.
          p: ({ children }) => (
            <p className="text-sm leading-relaxed">{children}</p>
          ),
          // Lists — tighter than browser defaults.
          ul: ({ children }) => (
            <ul className="list-disc pl-5 space-y-1 marker:text-ey-yellow">
              {children}
            </ul>
          ),
          ol: ({ children }) => (
            <ol className="list-decimal pl-5 space-y-1 marker:text-ey-grey-700">
              {children}
            </ol>
          ),
          li: ({ children }) => <li className="text-sm">{children}</li>,
          // Strong / em / code.
          strong: ({ children }) => (
            <strong className="font-semibold text-ey-black">{children}</strong>
          ),
          em: ({ children }) => (
            <em className="italic text-ey-grey-700">{children}</em>
          ),
          code: ({ children, ...props }) => {
            const isInline = !("className" in props);
            return isInline ? (
              <code className="px-1 py-0.5 rounded bg-ey-grey-100 font-mono text-[12px] text-ey-black">
                {children}
              </code>
            ) : (
              <pre className="my-2 p-3 rounded-md bg-ey-grey-100 overflow-x-auto">
                <code className="font-mono text-xs text-ey-black">
                  {children}
                </code>
              </pre>
            );
          },
          // Blockquote — left yellow border, italic.
          blockquote: ({ children }) => (
            <blockquote className="border-l-2 border-ey-yellow pl-3 my-2 italic text-ey-grey-700">
              {children}
            </blockquote>
          ),
          // Tables (remark-gfm).
          table: ({ children }) => (
            <div className="overflow-x-auto my-2">
              <table className="min-w-full border text-xs">
                {children}
              </table>
            </div>
          ),
          th: ({ children }) => (
            <th className="bg-ey-grey-100 px-2 py-1.5 text-left font-semibold border">
              {children}
            </th>
          ),
          td: ({ children }) => (
            <td className="px-2 py-1.5 border">{children}</td>
          ),
          // Links — yellow underline.
          a: ({ children, href }) => (
            <a
              href={href}
              target="_blank"
              rel="noreferrer"
              className="text-ey-black underline underline-offset-2 decoration-ey-yellow decoration-2 hover:decoration-ey-black"
            >
              {children}
            </a>
          ),
          // Horizontal rules.
          hr: () => <hr className="my-3 border-ey-grey-100" />,
        }}
      >
        {children}
      </ReactMarkdown>
    </div>
  );
}
