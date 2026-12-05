import React, { useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { Info } from 'lucide-react';

/**
 * Sleek frosted-dark Tooltip rendered via portal so it never clips inside scroll/overflow containers.
 * Use selectively only where a control or concept genuinely benefits from extra explanation.
 */
export function Tooltip({ content, children, side = 'auto', delay = 220, className = '' }) {
  const triggerRef = useRef(null);
  const tipRef = useRef(null);
  const timerRef = useRef(null);
  const [open, setOpen] = useState(false);
  const [pos, setPos] = useState({ left: -9999, top: -9999 });

  const hide = () => {
    clearTimeout(timerRef.current);
    setOpen(false);
  };

  const show = () => {
    if (!content) return;
    clearTimeout(timerRef.current);
    timerRef.current = setTimeout(() => setOpen(true), delay);
  };

  useEffect(() => {
    if (!open || !triggerRef.current || !tipRef.current) return;
    const place = () => {
      if (!triggerRef.current || !tipRef.current) return;
      const anchor = triggerRef.current.getBoundingClientRect();
      const box = tipRef.current.getBoundingClientRect();
      const margin = 8;

      let resolved = side;
      if (resolved === 'auto') {
        resolved = anchor.top - box.height - 10 > margin ? 'top' : 'bottom';
      }

      let left = anchor.left + (anchor.width - box.width) / 2;
      let top = resolved === 'top' ? anchor.top - box.height - 8 : anchor.bottom + 8;

      if (resolved === 'right') {
        left = anchor.right + 10;
        top = anchor.top + (anchor.height - box.height) / 2;
      }

      left = Math.max(margin, Math.min(window.innerWidth - box.width - margin, left));
      top = Math.max(margin, Math.min(window.innerHeight - box.height - margin, top));
      setPos({ left, top });
    };

    place();
    window.addEventListener('scroll', hide, true);
    window.addEventListener('resize', hide);
    return () => {
      window.removeEventListener('scroll', hide, true);
      window.removeEventListener('resize', hide);
    };
  }, [open, side, content]);

  useEffect(() => () => clearTimeout(timerRef.current), []);

  if (!content) return children;

  return (
    <span
      ref={triggerRef}
      onMouseEnter={show}
      onMouseLeave={hide}
      onFocus={show}
      onBlur={hide}
      className={`inline-flex items-center ${className}`}
    >
      {children}
      {open &&
        createPortal(
          <div
            ref={tipRef}
            role="tooltip"
            className="t2y-tooltip"
            style={{ left: `${pos.left}px`, top: `${pos.top}px` }}
          >
            {content}
          </div>,
          document.body
        )}
    </span>
  );
}

/**
 * Compact subtle (i) icon trigger for fields/options that benefit from a hover explanation.
 */
export function InfoTip({ content, side = 'auto' }) {
  if (!content) return null;
  return (
    <Tooltip content={content} side={side}>
      <button
        type="button"
        tabIndex={0}
        aria-label="查看说明"
        className="inline-flex items-center justify-center w-4 h-4 rounded-full text-[var(--subtle)] hover:text-[var(--text)] hover:bg-[var(--hover)] transition-colors"
      >
        <Info className="w-3.5 h-3.5" />
      </button>
    </Tooltip>
  );
}

export default Tooltip;
