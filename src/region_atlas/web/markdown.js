"use strict";
// Markdown for card bodies and dig narration. Bodies come from an agent that read web pages and
// notes, so they are untrusted: raw HTML is escaped, DOMPurify keeps a small tag list, and links
// are limited to http(s) and the app's own relative links. Vendored: marked 18.2.0, DOMPurify 3.4.17.

const MD_TAGS = ["p", "br", "strong", "em", "del", "code", "pre", "ul", "ol", "li", "a", "blockquote",
  "h1", "h2", "h3", "h4", "h5", "h6", "hr", "table", "thead", "tbody", "tr", "th", "td"];
const SAFE_HREF = /^(https?:\/\/|\/(?!\/)|#)/i;

marked.use({
  gfm: true,
  renderer: {
    // Raw HTML in the source is shown as text, never passed through.
    html({ text }) {
      return text.replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
    },
  },
});

DOMPurify.addHook("afterSanitizeAttributes", (node) => {
  if (node.tagName !== "A") return;
  const href = node.getAttribute("href") || "";
  if (!SAFE_HREF.test(href)) node.removeAttribute("href");
  node.setAttribute("target", "_blank");
  node.setAttribute("rel", "noopener noreferrer");
});

function renderMarkdown(text) {
  const html = marked.parse(String(text ?? ""), { async: false });
  return DOMPurify.sanitize(html, { ALLOWED_TAGS: MD_TAGS, ALLOWED_ATTR: ["href", "title", "start", "align"] });
}
