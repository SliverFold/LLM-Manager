'use client';

import { useState, useEffect } from 'react';
import { ChevronLeft, ChevronRight, Maximize2, X } from 'lucide-react';
import { getApiUrl } from '@/lib/api-config';

interface ScreenshotCarouselProps {
  title: string;
  category: string; // 'llm-manager' | 'hermes'
}

export function ScreenshotCarousel({ title, category }: ScreenshotCarouselProps) {
  const [images, setImages] = useState<string[]>([]);
  const [index, setIndex] = useState(0);
  const [enlarged, setEnlarged] = useState(false);

  // Dynamically load images from the backend (so new screenshots added to
  // the folder are picked up automatically on the next page load).
  useEffect(() => {
    fetch(getApiUrl(`/api/screenshots/${category}`))
      .then((r) => r.json())
      .then((d) => setImages(d.images || []))
      .catch(() => setImages([]));
  }, [category]);

  if (images.length === 0) return null;

  const goPrev = () => setIndex((i) => (i - 1 + images.length) % images.length);
  const goNext = () => setIndex((i) => (i + 1) % images.length);

  return (
    <div className="space-y-2">
      <h3 className="text-sm font-medium">{title}</h3>
      <div className="relative group">
        <img
          src={images[index]}
          alt={`${title} screenshot ${index + 1}`}
          className="w-full rounded-lg border border-border cursor-pointer"
          onClick={goNext}
        />
        <button
          onClick={goPrev}
          aria-label="Previous screenshot"
          className="absolute left-2 top-1/2 -translate-y-1/2 rounded-full bg-background/80 p-1 hover:bg-background"
        >
          <ChevronLeft className="h-4 w-4" />
        </button>
        <button
          onClick={goNext}
          aria-label="Next screenshot"
          className="absolute right-2 top-1/2 -translate-y-1/2 rounded-full bg-background/80 p-1 hover:bg-background"
        >
          <ChevronRight className="h-4 w-4" />
        </button>
        <button
          onClick={() => setEnlarged(true)}
          aria-label="Enlarge screenshot"
          className="absolute bottom-2 left-2 rounded-full bg-background/80 p-1 hover:bg-background"
        >
          <Maximize2 className="h-4 w-4" />
        </button>
        <span className="absolute bottom-2 right-2 rounded-full bg-background/80 px-2 py-0.5 text-xs">
          {index + 1}/{images.length}
        </span>
      </div>

      {enlarged && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-background/90"
          onClick={() => setEnlarged(false)}
        >
          <button
            onClick={() => setEnlarged(false)}
            aria-label="Close"
            className="absolute top-4 right-4 rounded-full bg-background/80 p-1 hover:bg-background"
          >
            <X className="h-4 w-4" />
          </button>
          <img
            src={images[index]}
            alt={`${title} screenshot ${index + 1} (enlarged)`}
            className="max-w-full max-h-full rounded-lg border border-border"
          />
        </div>
      )}
    </div>
  );
}
