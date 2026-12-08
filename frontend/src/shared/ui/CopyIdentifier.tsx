import { useState } from "react";

async function copyText(value: string) {
  if (navigator.clipboard && window.isSecureContext) {
    await navigator.clipboard.writeText(value);
    return;
  }
  const input = document.createElement("textarea");
  input.value = value;
  input.style.position = "fixed";
  input.style.opacity = "0";
  const focused = document.activeElement;
  document.body.appendChild(input);
  try {
    input.select();
    if (!document.execCommand("copy")) throw new Error("Copy unavailable");
  } finally {
    input.remove();
    if (focused instanceof HTMLElement) focused.focus();
  }
}

export function CopyIdentifier({ value, label = "复制完整标识" }: { value: string; label?: string }) {
  const [message, setMessage] = useState("");
  return <span className="inline"><button className="link" onClick={async () => {
    try { await copyText(value); setMessage("已复制"); }
    catch { setMessage("复制失败，可手动选择并复制"); }
  }}>{label}</button><small role="status">{message}</small></span>;
}
