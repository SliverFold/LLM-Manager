'use client';

import { useState } from 'react';
import { ChevronLeft, ChevronRight } from 'lucide-react';

interface ScreenshotCarouselProps {
  title: string;
  images: string[];
}

export function ScreenshotCarousel({ title, images }: ScreenshotCarouselProps) {
  const [index, setIndex] = useState(0);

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
          className="w-full rounded-lg border border-border"
          onClick={images.length > 1 ? goNext : undefined}
        />
        {images.length > 1 && (
          <>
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
            <span className="absolute bottom-2 right-2 rounded-full bg-background/80 px-2 py-0.5 text-xs">
              {index + 1}/{images.length}
            </span>
          </>
        )}
      </div>
    </div>
  );
}
