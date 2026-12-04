"use client";

/* eslint-disable @next/next/no-img-element -- Keep screenshots at their native resolution for the actual-size view. */
import { ChevronDown, Maximize2, X } from "lucide-react";
import type { StaticImageData } from "next/image";
import { useId, useRef, useState } from "react";

export type PlatformCapture = {
  image: StaticImageData;
  title: string;
  description: string;
};

export default function PlatformScreenshot({ image, title, description }: PlatformCapture) {
  const dialog = useRef<HTMLDialogElement>(null);
  const titleId = useId();
  const [actualSize, setActualSize] = useState(false);

  return (
    <details className="run-stats-screenshot">
      <summary><ChevronDown size={16} aria-hidden="true" /> Captured platform screenshot</summary>
      <button className="run-stats-screenshot-preview" type="button" aria-haspopup="dialog" onClick={() => {
        setActualSize(false);
        dialog.current?.showModal();
      }}>
        <span>{title}<span><Maximize2 size={16} aria-hidden="true" /> Full screen</span></span>
        <img src={image.src} width={image.width} height={image.height} alt="" loading="lazy" decoding="async" />
      </button>
      <dialog ref={dialog} className="run-stats-screenshot-dialog" aria-labelledby={titleId} onClick={(event) => {
        if (event.target === event.currentTarget) event.currentTarget.close();
      }}>
        <header>
          <h2 id={titleId}>{title}</h2>
          <div>
            <button className="secondary-button" type="button" aria-pressed={actualSize} onClick={() => setActualSize(value => !value)}>Actual size</button>
            <button className="secondary-button" type="button" onClick={() => dialog.current?.close()}><X size={16} aria-hidden="true" /> Close</button>
          </div>
        </header>
        <div className="run-stats-screenshot-view" data-actual-size={actualSize} role="region" aria-label="Screenshot" tabIndex={0}>
          <img src={image.src} width={image.width} height={image.height} alt={description} loading="lazy" decoding="async" />
        </div>
      </dialog>
    </details>
  );
}
