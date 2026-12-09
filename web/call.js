(() => {
  "use strict";
  const data = new URLSearchParams(location.hash.slice(1));
  const number = data.get("phone") || "";
  const button = document.getElementById("call-button");
  const hint = document.getElementById("call-hint");
  // Never run an automatic navigation or interpret dial codes/extensions.
  // The number is visible before a separate user tap invokes iOS Phone.
  if (!/^\+[1-9][0-9]{7,14}$/.test(number)) {
    hint.textContent = "Ссылка на номер повреждена. Попроси помощника найти телефон ещё раз.";
    return;
  }
  document.getElementById("call-name").textContent = (data.get("name") || "Организация").slice(0, 160);
  document.getElementById("call-address").textContent = (data.get("address") || "").slice(0, 240);
  document.getElementById("call-number").textContent = number;
  button.href = "tel:" + number;
  button.hidden = false;
  hint.textContent = "Нажми «Позвонить». iPhone попросит подтвердить звонок.";
  try {
    const url = new URL(data.get("source_url"));
    if (!["https:", "http:"].includes(url.protocol) || url.username || url.password) return;
    const source = document.getElementById("call-source");
    source.href = url.href; source.hidden = false;
  } catch (_) { /* A missing source must never create a new destination. */ }
})();
