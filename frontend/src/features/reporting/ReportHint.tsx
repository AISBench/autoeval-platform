import { useEffect, useId, useRef, type CSSProperties } from "react";
import { Info } from "lucide-react";

export function ReportHint({ label, children }: { label: string; children: string }) {
  const id = useId();
  const trigger = useRef<HTMLButtonElement>(null);
  const bubble = useRef<HTMLSpanElement>(null);
  const pinned = useRef(false);
  const timer = useRef<number | undefined>(undefined);
  const cancelClose = () => window.clearTimeout(timer.current);
  const close = () => {
    cancelClose();
    bubble.current?.hidePopover();
    pinned.current = false;
  };
  const leave = () => {
    if (!pinned.current && document.activeElement !== trigger.current) {
      cancelClose();
      timer.current = window.setTimeout(close, 150);
    }
  };
  const show = () => {
    cancelClose();
    bubble.current?.showPopover();
  };
  useEffect(() => () => window.clearTimeout(timer.current), []);

  return <span className="report-hint" style={{ "--hint-anchor": "--hint-" + id.replace(/[^\w-]/g, "") } as CSSProperties}>
    <button type="button" ref={trigger} className="report-hint-trigger" aria-label={label + "说明"}
      aria-describedby={id} popoverTarget={id}
      onPointerEnter={event => { if (event.pointerType === "mouse") show(); }}
      onPointerLeave={leave} onFocus={show} onBlur={close}
      onClick={event => {
        event.preventDefault();
        if (pinned.current) close();
        else { show(); pinned.current = true; }
      }}><Info size={15} aria-hidden="true" /></button>
    <span ref={bubble} id={id} role="tooltip" popover="auto" className="report-hint-bubble"
      onToggle={event => { if (event.newState === "closed") pinned.current = false; }}
      onPointerEnter={cancelClose} onPointerLeave={leave}>{children}</span>
  </span>;
}
