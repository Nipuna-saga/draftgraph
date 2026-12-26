import { useState, type ReactNode } from "react";

/** A section that can be folded away — the article, task graph, and timeline
 * are all long once a job has real content, and not every viewing needs all
 * three open at once. Plain <details>/<summary> under the hood so it works
 * without JS and gets free keyboard/accessibility behavior. */
export function Collapsible({
  title,
  right,
  defaultOpen = true,
  children,
}: {
  title: string;
  right?: ReactNode;
  defaultOpen?: boolean;
  children: ReactNode;
}) {
  const [open, setOpen] = useState(defaultOpen);

  return (
    <details className="collapsible" open={open} onToggle={(e) => setOpen(e.currentTarget.open)}>
      <summary>
        <span className="collapsible-arrow">▸</span>
        <h3>{title}</h3>
        {right}
      </summary>
      <div className="collapsible-body">{children}</div>
    </details>
  );
}
