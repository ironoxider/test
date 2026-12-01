// Writing emails to requesters: a small formatting toolbar and a preview of the email as it will be sent.
// Used on textareas with data-compose="reply" | "ack" | "close" and data-preview-url.
// data-preview="live" shows the preview all the time (Email setup); otherwise a Preview button shows it.
(function () {
  "use strict";
  const previews = [];

  function edit(box, fn) {
    const start = box.selectionStart, end = box.selectionEnd;
    const result = fn(box.value.slice(start, end));
    box.setRangeText(result.text, start, end, "end");
    if (result.select) {
      box.selectionStart = start + result.select[0];
      box.selectionEnd = start + result.select[1];
    }
    box.focus();
    box.dispatchEvent(new Event("input", { bubbles: true }));
  }
  function wrap(mark, placeholder) {
    return function (selected) {
      const inner = selected || placeholder;
      return { text: mark + inner + mark, select: [mark.length, mark.length + inner.length] };
    };
  }
  function list(numbered) {
    return function (selected) {
      const lines = (selected || "First item\nSecond item").split("\n");
      return { text: lines.map(function (line, i) {
        return (numbered ? (i + 1) + ". " : "- ") + line.replace(/^\s*([-*•]|\d+[.)])\s+/, "");
      }).join("\n") };
    };
  }
  function link(selected) {
    const url = window.prompt("Link address (starting with https://)", "https://");
    if (!url || url === "https://") return { text: selected };
    const label = selected || "link text";
    return { text: "[" + label + "](" + url.trim() + ")", select: [1, 1 + label.length] };
  }
  const TOOLS = [
    ["B", "Bold (**text**)", wrap("**", "bold text"), "tool-bold"],
    ["I", "Italic (*text*)", wrap("*", "italic text"), "tool-italic"],
    ["Link", "Add a link", link, ""],
    ["• List", "Bulleted list", list(false), ""],
    ["1. List", "Numbered list", list(true), ""],
  ];

  function setup(box) {
    const bar = document.createElement("div");
    bar.className = "compose-tools";
    TOOLS.forEach(function (tool) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "chip " + tool[3];
      btn.textContent = tool[0];
      btn.title = tool[1];
      btn.addEventListener("click", function () { edit(box, tool[2]); });
      bar.appendChild(btn);
    });
    const live = box.dataset.preview === "live";
    let toggle = null;
    if (!live) {
      toggle = document.createElement("button");
      toggle.type = "button";
      toggle.className = "chip preview-toggle";
      toggle.textContent = "Preview";
      bar.appendChild(toggle);
    }
    box.parentNode.insertBefore(bar, box);

    const holder = document.createElement("div");
    holder.className = "email-preview";
    holder.hidden = !live;
    holder.innerHTML = '<p class="muted small-note preview-note"></p><iframe title="Email preview" sandbox="allow-same-origin"></iframe><pre class="preview-text" hidden></pre>';
    const anchor = box.closest("label") || box;
    anchor.parentNode.insertBefore(holder, anchor.nextSibling);
    const frame = holder.querySelector("iframe"), note = holder.querySelector(".preview-note"),
      textOut = holder.querySelector(".preview-text");
    const form = box.form;
    let timer = null, asked = 0;

    async function render() {
      if (holder.hidden) return;
      const data = new FormData();
      data.set("kind", box.dataset.compose);
      data.set("text", box.value);
      const author = form && form.querySelector('[name="author"]');
      if (author) data.set("name", author.value);
      const sig = form && form.querySelector('[name="mail_signature"]');
      if (sig) {
        data.set("signature", sig.value);
        data.set("signature_on", form.querySelector('[name="mail_signature_on"]').checked ? "1" : "");
        data.set("html", form.querySelector('[name="mail_html"]').checked ? "1" : "");
      }
      const mine = ++asked;
      try {
        const resp = await fetch(box.dataset.previewUrl, { method: "POST", body: data });
        if (!resp.ok) throw new Error(resp.status);
        const result = await resp.json();
        if (mine !== asked) return;
        frame.hidden = !result.html_on;
        textOut.hidden = result.html_on;
        note.textContent = result.html_on ? "How the email will look:" : "Emails are sent as plain text:";
        textOut.textContent = result.text;
        if (result.html_on) {
          frame.srcdoc = '<!doctype html><html><head><meta charset="utf-8"><style>body{margin:12px;background:#fff}</style></head><body>' + result.html + "</body></html>";
        }
      } catch (e) {
        note.textContent = "The preview isn't available right now.";
      }
    }
    frame.addEventListener("load", function () {
      try { frame.style.height = (frame.contentDocument.documentElement.scrollHeight + 4) + "px"; } catch (e) { /* ignore */ }
    });
    function later() { clearTimeout(timer); timer = setTimeout(render, 350); }
    box.addEventListener("input", later);
    if (form) form.addEventListener("change", later);
    if (toggle) {
      toggle.addEventListener("click", function () {
        holder.hidden = !holder.hidden;
        toggle.classList.toggle("on", !holder.hidden);
        toggle.textContent = holder.hidden ? "Preview" : "Hide preview";
        render();
      });
    }
    previews.push({ render: later });
    render();
  }

  document.querySelectorAll("textarea[data-compose]").forEach(setup);
  // Editing the signature (Email setup) updates every preview on the page.
  const sig = document.querySelector('textarea[name="mail_signature"]');
  if (sig) sig.addEventListener("input", function () { previews.forEach(function (p) { p.render(); }); });
})();
