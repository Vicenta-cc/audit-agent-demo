import { useRef, useState } from "react";
import { Loader2, UserSearch } from "lucide-react";

export function ProfileInvestigationButton({ onInvestigate, label = "分析该用户主页", className }: {
  onInvestigate: () => Promise<void>;
  label?: string;
  className?: string;
}) {
  const [opening, setOpening] = useState(false);
  const [error, setError] = useState("");
  const openingRef = useRef(false);
  const start = async () => {
    if (openingRef.current) return;
    openingRef.current = true;
    setOpening(true);
    setError("");
    try {
      await onInvestigate();
    } catch (error) {
      setError(error instanceof Error && error.message ? error.message : "新调查创建失败，请重试。");
    } finally {
      openingRef.current = false;
      setOpening(false);
    }
  };
  return <>
    <button type="button" className={className} onClick={() => void start()} disabled={opening} aria-busy={opening}>
      {opening ? <Loader2 className="spin" size={15} /> : <UserSearch size={15} />}
      <span>{opening ? "正在创建调查…" : label}</span>
    </button>
    {error && <span role="alert" className="card-heading-helper">{error}</span>}
  </>;
}
