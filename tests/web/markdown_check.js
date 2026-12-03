// Assert-based check of web/markdown.js. Run it in the console of the served app (it needs the
// page's marked, DOMPurify, and renderMarkdown); it throws on the first failure and returns "ok".
(() => {
  const assert = (cond, msg) => { if (!cond) throw new Error("markdown check failed: " + msg); };
  const box = document.createElement("div");
  box.innerHTML = renderMarkdown([
    "**Answer:** *Title* with `code`",
    "",
    "- one",
    "- two",
    "",
    "<script>window.__pwned = 1</script>",
    "",
    '<img src=x onerror="window.__pwned = 2">',
    "",
    "[bad](javascript:alert(1)) [data](data:text/html,x) [ok](https://example.org/a) [app](/api/meta)",
  ].join("\n"));
  assert(box.querySelector("strong")?.textContent === "Answer:", "bold");
  assert(box.querySelector("em")?.textContent === "Title", "italic");
  assert(box.querySelector("code")?.textContent === "code", "inline code");
  assert(box.querySelectorAll("li").length === 2, "list");
  assert(!box.querySelector("script, img, [onerror]"), "raw HTML must not pass through");
  assert(box.textContent.includes("<script>"), "raw HTML is shown as text");
  const links = [...box.querySelectorAll("a")];
  const href = (text) => links.find((a) => a.textContent === text)?.getAttribute("href");
  assert(!links.some((a) => /^\s*(javascript|data|vbscript):/i.test(a.getAttribute("href") || "")), "unsafe link protocols are dropped");
  assert(href("ok") === "https://example.org/a" && href("app") === "/api/meta", "safe links kept");
  assert(links.every((a) => a.target === "_blank" && a.rel === "noopener noreferrer"), "links open safely");
  assert(window.__pwned === undefined, "nothing executed");
  return "ok";
})();
