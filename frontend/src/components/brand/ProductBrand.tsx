import { useId } from "react";
import { Link } from "react-router-dom";

export function ProductBrand({ compact = false, to = "/analyze" }: { compact?: boolean; to?: string }) {
  const backgroundId = useId();
  const lineId = useId();
  return (
    <Link to={to} className="group flex min-w-0 items-center gap-3 rounded-[10px]">
      <svg viewBox="0 0 64 64" aria-hidden="true" className="h-9 w-9 shrink-0 rounded-[10px] shadow-panel">
        <defs>
          <linearGradient id={backgroundId} x1="0" y1="0" x2="1" y2="1">
            <stop offset="0%" stopColor="#173026" />
            <stop offset="100%" stopColor="#0B1612" />
          </linearGradient>
          <linearGradient id={lineId} x1="0" y1="1" x2="1" y2="0">
            <stop offset="0%" stopColor="#2FA674" />
            <stop offset="100%" stopColor="#7EE4B6" />
          </linearGradient>
        </defs>
        <rect x="2" y="2" width="60" height="60" rx="14" fill={`url(#${backgroundId})`} stroke="#2F7A5B" strokeWidth="1.8" />
        <circle cx="32" cy="34" r="21" fill="none" stroke="#45C48D" strokeOpacity="0.22" strokeWidth="1.4" />
        <circle cx="32" cy="34" r="12" fill="none" stroke="#45C48D" strokeOpacity="0.34" strokeWidth="1.4" />
        <path d="M32 34 L48 16 A22 22 0 0 1 53 34 Z" fill="#45C48D" fillOpacity="0.16" />
        <path d="M13 43 L25 32 L34 38 L49 19" fill="none" stroke={`url(#${lineId})`} strokeWidth="4.6" strokeLinecap="round" strokeLinejoin="round" />
        <circle cx="49" cy="19" r="7.5" fill="#F2B94B" fillOpacity="0.26" />
        <circle cx="49" cy="19" r="4.2" fill="#F5C257" />
      </svg>
      <span className="min-w-0 leading-tight">
        <span className="block truncate text-sm font-semibold text-text-primary">個股研究台</span>
        {!compact && (
          <span className="mt-1 block text-[0.625rem] font-medium tracking-[0.16em] text-text-faint uppercase">
            Taiwan Research Desk
          </span>
        )}
      </span>
    </Link>
  );
}
