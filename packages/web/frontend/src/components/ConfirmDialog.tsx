import { createContext, useCallback, useContext, useRef, useState } from "react";

type ConfirmOptions = {
  title?: string;
  confirmLabel?: string;
  /** Styles the confirm button red — for destructive actions (delete, stop). */
  danger?: boolean;
};

type PendingConfirm = ConfirmOptions & {
  message: string;
  resolve: (ok: boolean) => void;
};

const ConfirmContext = createContext<((message: string, options?: ConfirmOptions) => Promise<boolean>) | null>(
  null,
);

/** Promise-based confirmation modal, replacing window.confirm() — mount
 * <ConfirmProvider> once near the app root, then call useConfirm() from any
 * descendant. Resolves false on Cancel, backdrop click, or Escape. */
export function ConfirmProvider({ children }: { children: React.ReactNode }) {
  const [pending, setPending] = useState<PendingConfirm | null>(null);
  const confirmButtonRef = useRef<HTMLButtonElement>(null);

  const confirm = useCallback((message: string, options: ConfirmOptions = {}) => {
    return new Promise<boolean>((resolve) => {
      setPending({ message, resolve, ...options });
    });
  }, []);

  const settle = (ok: boolean) => {
    pending?.resolve(ok);
    setPending(null);
  };

  return (
    <ConfirmContext.Provider value={confirm}>
      {children}
      {pending && (
        <div
          className="dialog-backdrop"
          onClick={() => settle(false)}
          onKeyDown={(e) => e.key === "Escape" && settle(false)}
        >
          <div
            className="dialog"
            role="alertdialog"
            aria-modal="true"
            aria-label={pending.title ?? "Confirm"}
            onClick={(e) => e.stopPropagation()}
          >
            {pending.title && <h3 className="dialog-title">{pending.title}</h3>}
            <p className="dialog-message">{pending.message}</p>
            <div className="dialog-actions">
              <button className="secondary" onClick={() => settle(false)}>
                Cancel
              </button>
              <button
                ref={confirmButtonRef}
                autoFocus
                className={pending.danger ? "danger" : "primary"}
                onClick={() => settle(true)}
              >
                {pending.confirmLabel ?? "Confirm"}
              </button>
            </div>
          </div>
        </div>
      )}
    </ConfirmContext.Provider>
  );
}

/** Returns a confirm(message, options) function resolving to true/false —
 * `if (!(await confirm("Delete this?"))) return;` in place of window.confirm. */
export function useConfirm() {
  const confirm = useContext(ConfirmContext);
  if (!confirm) throw new Error("useConfirm() must be used inside <ConfirmProvider>");
  return confirm;
}
