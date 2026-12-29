import { useState } from "react";
import { ADM, Btn } from "../AdminLayout";

interface Props {
  label: string;
  /** Shown with Cancel before running; without one it runs right away. */
  warning?: string | null;
  disabled?: boolean;
  onConfirm: () => void;
}

/** A button that says what it might send, and waits for a second click. */
export default function ConfirmButton({ label, warning, disabled, onConfirm }: Props) {
  const [asking, setAsking] = useState(false);
  if (!asking || disabled) {
    return (
      <Btn size="xs" disabled={disabled} onClick={() => (warning ? setAsking(true) : onConfirm())}>
        {label}
      </Btn>
    );
  }
  return (
    <div role="group" aria-label={`Confirm ${label}`} style={{ maxWidth: 260 }}>
      <p style={{ margin: "0 0 6px", fontFamily: ADM.sans, fontSize: 12, color: ADM.amber }}>{warning}</p>
      <div style={{ display: "flex", gap: 6, justifyContent: "flex-end" }}>
        <Btn size="xs" color="ghost" onClick={() => setAsking(false)}>
          Cancel
        </Btn>
        <Btn
          size="xs"
          color="amber"
          onClick={() => {
            setAsking(false);
            onConfirm();
          }}
        >
          {label} anyway
        </Btn>
      </div>
    </div>
  );
}
