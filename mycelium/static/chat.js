(function () {
  "use strict";
  var root = document.getElementById("chat");
  if (!root) return;
  var msgs = document.getElementById("msgs");
  var form = document.getElementById("send");
  var input = form && form.elements.text;
  var notice = document.getElementById("notice");
  var conv = root.dataset.conv || "";
  var timer = null;

  function url() { return "/journal/chat?c=" + encodeURIComponent(conv); }
  function atBottom() { return msgs.scrollHeight - msgs.scrollTop - msgs.clientHeight < 80; }
  function toBottom() { msgs.scrollTop = msgs.scrollHeight; }

  function refresh() {
    fetch(url(), { credentials: "same-origin", headers: { "X-Requested-With": "chat" } })
      .then(function (r) { return r.ok ? r.text() : null; })
      .then(function (t) {
        if (!t) return;
        var d = new DOMParser().parseFromString(t, "text/html");
        var stick = atBottom();
        ["side", "msgs", "title"].forEach(function (id) {
          var a = document.getElementById(id), b = d.getElementById(id);
          if (a && b) a.innerHTML = b.innerHTML;
        });
        if (stick) toBottom();
      }).catch(function () {});
  }
  function soon() { clearTimeout(timer); timer = setTimeout(refresh, 150); }

  toBottom();
  if (input) input.focus();

  if (window.EventSource) {
    var es = new EventSource("/v1/stream");
    ["letter.new", "letter.read", "ask.updated", "ask.expired"].forEach(function (n) {
      es.addEventListener(n, soon);
    });
  }
  if (root.dataset.readonly) setInterval(refresh, 15000);

  if (form) {
    form.addEventListener("submit", function (ev) {
      ev.preventDefault();
      var text = input.value;
      if (!text.trim()) return;
      var body = new URLSearchParams({ c: conv, text: text });
      fetch("/journal/chat/send", {
        method: "POST", credentials: "same-origin", body: body,
        headers: { Accept: "application/json" }
      }).then(function (r) { return r.json(); }).then(function (j) {
        notice.textContent = j.notice || "";
        notice.hidden = !j.notice;
        if (j.ok) input.value = "";
        if (j.conv != null && j.conv !== conv) {
          conv = j.conv;
          form.elements.c.value = conv;
          history.replaceState(null, "", url());
        }
        refresh();
        setTimeout(toBottom, 300);
      }).catch(function () { notice.textContent = "network error"; notice.hidden = false; });
    });
  }
})();
