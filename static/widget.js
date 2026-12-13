/* Our Own AI embed widget (design section 4).
   <script src="https://<platform>/widget.js" data-agent="<slug>" async></script>
   Injects a chat button + iframe. No tenant code runs in the host
   page and no host-page data is read. postMessage uses a fixed
   schema and is origin-checked both ways. */
(function () {
  var script = document.currentScript;
  if (!script) return;
  var slug = script.getAttribute("data-agent");
  if (!slug) return;
  var base = new URL(script.src).origin;
  var label = script.getAttribute("data-label") || "Chat with us";

  var button = document.createElement("button");
  button.type = "button";
  button.textContent = label;
  button.setAttribute("aria-label", label);
  button.setAttribute("aria-expanded", "false");
  button.setAttribute("aria-controls", "our-own-ai-widget-frame");
  button.style.cssText =
    "position:fixed;right:16px;bottom:16px;z-index:2147483000;" +
    "padding:12px 18px;border:0;border-radius:999px;cursor:pointer;" +
    "background:#8F001A;color:#fff;font:600 15px system-ui,sans-serif;" +
    "box-shadow:0 4px 16px rgba(0,0,0,.25)";

  var frame = document.createElement("iframe");
  frame.id = "our-own-ai-widget-frame";
  frame.src = base + "/embed/" + encodeURIComponent(slug);
  frame.title = label;
  frame.style.cssText =
    "position:fixed;right:16px;bottom:76px;z-index:2147483000;" +
    "width:min(380px,calc(100vw - 32px));height:min(560px,calc(100vh - 110px));" +
    "border:1px solid #E3BE8F;border-radius:12px;background:#fff;" +
    "box-shadow:0 8px 32px rgba(0,0,0,.25);display:none";

  var open = false;
  function setOpen(next) {
    open = next;
    frame.style.display = open ? "block" : "none";
    button.textContent = open ? "Close chat" : label;
    button.setAttribute("aria-expanded", open ? "true" : "false");
    button.setAttribute("aria-label", open ? "Close chat" : label);
    if (frame.contentWindow) {
      frame.contentWindow.postMessage(
        { type: "our-own-ai", action: open ? "open" : "close" },
        base
      );
    }
  }
  button.addEventListener("click", function () {
    setOpen(!open);
  });
  window.addEventListener("message", function (event) {
    if (event.origin !== base) return;
    var data = event.data || {};
    if (data.type !== "our-own-ai") return;
    if (data.action === "close") setOpen(false);
    if (data.action === "height" && typeof data.height === "number") {
      var height = Math.max(320, Math.min(720, data.height));
      frame.style.height = height + "px";
    }
  });

  document.body.appendChild(frame);
  document.body.appendChild(button);
})();
