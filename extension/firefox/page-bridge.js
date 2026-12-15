// Main-world bridge. Runs in the page's own JS context (manifest `world:
// "MAIN"`) because CodeMirror keeps the real document on a JavaScript
// property (`cmTile.root.view.state.doc` or `cmView.rootView...`) that
// isolated content scripts cannot see. The visible `.cm-content` DOM only
// contains the lines near the viewport, so large tool blocks look truncated
// to the content script.
//
// On request, copy each editor's full document into a DOM attribute. The
// isolated content script dispatches the event synchronously and reads the
// attribute before the page can re-render, so no postMessage handshake is
// needed. This script has no WebExtension APIs; it only touches the DOM.

(() => {
  "use strict";

  const REQUEST = "hoseki:cm-extract";
  const ATTRIBUTE = "data-hoseki-full-text";
  const TARGET_ATTRIBUTE = "data-hoseki-cm-target";

  // CodeMirror 6 has changed its private DOM-to-view expando over time
  // (`cmView`, then `cmTile`), so walk a few known links instead of
  // hardcoding one shape. Bounded and cycle-safe: it only follows these
  // properties and stops as soon as it finds an editor state.
  const LINKS = ["root", "rootView", "view", "editorView", "cmView", "cmTile"];

  function docText(node, seen, depth) {
    if (!node || typeof node !== "object" || seen.has(node) || depth > 6) {
      return null;
    }
    seen.add(node);

    try {
      const doc = node.state && node.state.doc;
      if (doc && typeof doc.toString === "function") return doc.toString();
    } catch (_) { /* keep looking */ }

    for (const key of LINKS) {
      let next;
      try { next = node[key]; } catch (_) { continue; }
      const text = docText(next, seen, depth + 1);
      if (text !== null) return text;
    }
    return null;
  }

  function editorText(el) {
    const seen = new Set();
    for (const start of [el.cmTile, el.cmView]) {
      const text = docText(start, seen, 0);
      if (text !== null) return text;
    }

    // Some builds attach the view to the wrapper rather than the content
    // element; try the nearest editor ancestor too.
    try {
      const wrapper = el.closest && el.closest(".cm-editor");
      if (wrapper) {
        const text = docText(wrapper.cmTile || wrapper.cmView, seen, 0);
        if (text !== null) return text;
      }
    } catch (_) { /* ignore */ }

    // CodeMirror 5 fallback, for sites that still ship the old editor.
    try {
      const old = el.closest && el.closest(".CodeMirror");
      const cm5 = (old && old.CodeMirror) || el.CodeMirror;
      if (cm5 && typeof cm5.getValue === "function") return cm5.getValue();
    } catch (_) { /* ignore */ }

    return null;
  }

  function extract() {
    let editors;
    try {
      const targets = document.querySelectorAll(`[${TARGET_ATTRIBUTE}]`);
      // Fall back to every editor if the content script did not mark any
      // (e.g. an older content script during an in-place extension reload).
      editors = targets.length
        ? targets
        : document.querySelectorAll(".cm-content");
    } catch (_) {
      return;
    }
    editors.forEach((el) => {
      const text = editorText(el);
      if (text !== null) el.setAttribute(ATTRIBUTE, text);
      el.removeAttribute(TARGET_ATTRIBUTE);
    });
  }

  document.addEventListener(REQUEST, extract, false);

  // Lets the content script report whether the bridge is actually running.
  // At document_start the root element may not exist yet, so wait for it.
  const markReady = () => {
    if (document.documentElement) {
      document.documentElement.setAttribute("data-hoseki-bridge", "1");
    }
  };
  if (document.documentElement) markReady();
  else document.addEventListener("DOMContentLoaded", markReady, { once: true });
})();
