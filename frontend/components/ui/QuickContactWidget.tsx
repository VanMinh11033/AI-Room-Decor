"use client";

import { ExternalLink, Mail, MessageCircle, Phone, ShieldAlert, X } from "lucide-react";
import { usePathname } from "next/navigation";
import { useEffect, useRef, useState } from "react";
import { OFFICIAL_CONTACT } from "@/lib/contact";

export function QuickContactWidget() {
  const pathname = usePathname();
  const [open, setOpen] = useState(false);
  const containerRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    setOpen(false);
  }, [pathname]);

  useEffect(() => {
    if (!open) return;

    function handleKeyDown(event: KeyboardEvent) {
      if (event.key === "Escape") {
        setOpen(false);
      }
    }

    function handleClickOutside(event: MouseEvent) {
      if (containerRef.current && !containerRef.current.contains(event.target as Node)) {
        setOpen(false);
      }
    }

    document.addEventListener("keydown", handleKeyDown);
    document.addEventListener("mousedown", handleClickOutside);
    return () => {
      document.removeEventListener("keydown", handleKeyDown);
      document.removeEventListener("mousedown", handleClickOutside);
    };
  }, [open]);

  if (pathname?.startsWith("/admin")) {
    return null;
  }

  return (
    <div
      ref={containerRef}
      className="fixed bottom-4 right-4 z-40 flex flex-col items-end gap-3 sm:bottom-6 sm:right-6"
    >
      {open && (
        <section
          id="quick-contact-panel"
          role="dialog"
          aria-label="Liên hệ tư vấn AI Room Decor"
          className="w-[min(22rem,calc(100vw-2rem))] max-h-[calc(100dvh-6rem)] overflow-y-auto rounded-3xl border border-[#DDD7CD] bg-white/95 p-5 shadow-card backdrop-blur-md"
        >
          <div className="flex items-start justify-between gap-3 border-b border-[#DDD7CD]/80 pb-3.5">
            <div>
              <p className="text-[10px] font-semibold uppercase tracking-[0.2em] text-[#8A6B4E]">
                Tư vấn trực tiếp
              </p>
              <h2 className="mt-0.5 font-serif text-lg font-medium text-[#242B23]">
                Liên hệ AI Room Decor
              </h2>
            </div>
            <button
              type="button"
              onClick={() => setOpen(false)}
              aria-label="Đóng khung liên hệ"
              className="flex h-8 w-8 shrink-0 items-center justify-center rounded-full border border-[#DDD7CD] bg-[#FBF9F5] text-[#5A6258] transition-colors hover:border-[#8A6B4E] hover:text-[#242B23] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#8A6B4E]"
            >
              <X size={15} />
            </button>
          </div>

          <p className="mt-3 text-xs leading-5 text-[#5A6258]">
            Hỗ trợ tư vấn phối cảnh không gian AI, lựa chọn sản phẩm catalog và theo dõi đơn hàng COD.
          </p>

          <div className="mt-4 space-y-2.5">
            {/* Hotline (hiển thị dạng ẩn một phần, không tạo liên kết gọi) */}
            <div className="flex items-center gap-3 rounded-2xl border border-[#DDD7CD] bg-[#FBF9F5] p-3">
              <span className="flex h-10 w-10 shrink-0 items-center justify-center rounded-xl border border-[#8A6B4E]/25 bg-white text-[#5A6258]">
                <Phone size={16} />
              </span>
              <div className="min-w-0 flex-1">
                <span className="block text-[11px] font-semibold uppercase tracking-wider text-[#8A6B4E]">
                  Đường dây tư vấn
                </span>
                <span className="block text-sm font-semibold tabular-nums text-[#242B23]">
                  {OFFICIAL_CONTACT.hotlineLabel}
                </span>
              </div>
            </div>

            {OFFICIAL_CONTACT.zaloGroupUrl && (
              <div className="space-y-1.5">
                <a
                  href={OFFICIAL_CONTACT.zaloGroupUrl}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="group flex items-center gap-3 rounded-2xl border border-[#8A6B4E]/40 bg-[#FBF9F5] p-3 transition-all duration-200 hover:border-[#8A6B4E] hover:bg-white focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#8A6B4E]"
                >
                  <span className="flex h-10 w-10 shrink-0 items-center justify-center rounded-xl border border-[#8A6B4E]/30 bg-[#242B23] text-[#FBF9F5] transition-colors group-hover:bg-[#343D32]">
                    <MessageCircle size={16} />
                  </span>
                  <span className="min-w-0 flex-1">
                    <span className="flex items-center gap-1.5 text-[11px] font-semibold uppercase tracking-wider text-[#8A6B4E]">
                      <span>Nhóm Zalo · {OFFICIAL_CONTACT.zaloGroupName}</span>
                      <ExternalLink size={11} className="shrink-0" />
                    </span>
                    <span className="block text-sm font-bold text-[#242B23]">
                      {OFFICIAL_CONTACT.zaloGroupActionLabel}
                    </span>
                  </span>
                </a>
                <p className="flex items-start gap-1.5 px-1 text-[11px] leading-4 text-[#5A6258]">
                  <ShieldAlert size={13} className="mt-0.5 shrink-0 text-[#8A6B4E]" />
                  <span>{OFFICIAL_CONTACT.zaloPrivacyNotice}</span>
                </p>
              </div>
            )}

            <a
              href={OFFICIAL_CONTACT.emailHref}
              className="group flex items-center gap-3 rounded-2xl border border-[#DDD7CD] bg-[#FBF9F5] p-3 transition-all duration-200 hover:border-[#8A6B4E] hover:bg-white focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#8A6B4E]"
            >
              <span className="flex h-10 w-10 shrink-0 items-center justify-center rounded-xl border border-[#8A6B4E]/30 bg-white text-[#8A6B4E] transition-colors group-hover:border-[#8A6B4E]">
                <Mail size={16} />
              </span>
              <span className="min-w-0 flex-1">
                <span className="block text-[11px] font-semibold uppercase tracking-wider text-[#8A6B4E]">
                  {OFFICIAL_CONTACT.emailLabel}
                </span>
                <span className="block break-all text-sm font-semibold text-[#242B23]">
                  {OFFICIAL_CONTACT.email}
                </span>
              </span>
            </a>
          </div>
        </section>
      )}

      <button
        type="button"
        onClick={() => setOpen((prev) => !prev)}
        aria-expanded={open}
        aria-controls="quick-contact-panel"
        className="inline-flex max-w-[calc(100vw-2rem)] items-center gap-2 rounded-full border border-[#8A6B4E]/50 bg-[#242B23] px-4 py-2.5 text-xs font-semibold tracking-wide text-[#FBF9F5] shadow-card transition-all duration-200 hover:-translate-y-0.5 hover:bg-[#343D32] hover:shadow-soft active:scale-[0.98] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#8A6B4E] focus-visible:ring-offset-2 sm:px-5 sm:py-3 sm:text-sm"
      >
        <MessageCircle size={16} className="shrink-0 text-[#C9A77A]" />
        <span className="whitespace-nowrap">Liên hệ tư vấn</span>
      </button>
    </div>
  );
}
